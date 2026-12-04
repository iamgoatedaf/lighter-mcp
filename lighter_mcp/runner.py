"""Subprocess runner for lighter-agent-kit scripts.

The runner shells out to the kit's ``scripts/{query,paper,trade}.py`` entrypoints
using the kit's own pinned virtual environment. It captures stdout, parses the
JSON response, and normalizes failures into a single ``RunnerError`` shape so
callers can rely on the result type.

Why subprocess over importing the SDK directly:
    - The kit ships pinned, vendored dependencies and signer logic that have
      been audited end-to-end by elliottech. Reusing that path avoids redoing
      tx-signing work and keeps wire formats identical.
    - Errors and JSON shapes from the kit are already documented in
      ``references/schemas-*.md`` of the kit; we inherit that contract.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from pathlib import Path

from filelock import AsyncFileLock, Timeout

from .config import DEPLOYMENTS, Config, Profile


class RunnerError(RuntimeError):
    """Wraps a non-zero exit, stderr, or invalid JSON output from a kit script."""

    def __init__(
        self,
        message: str,
        *,
        script: str,
        argv: list[str],
        exit_code: int | None = None,
        stdout: str = "",
        stderr: str = "",
        not_started: bool = False,
    ) -> None:
        super().__init__(message)
        self.script = script
        self.argv = argv
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr
        self.not_started = not_started

    def to_payload(self) -> dict:
        """Render as a JSON-serializable payload for the audit log / tool error envelope."""
        return {
            "error": str(self),
            "script": self.script,
            "argv": self.argv,
            "exit_code": self.exit_code,
            "not_started": self.not_started,
            "stderr": (self.stderr or "")[-2000:],
        }


@dataclass(frozen=True)
class RunResult:
    """Successful run of a kit script."""

    data: dict | list
    raw_stdout: str
    argv: list[str]


class KitRunner:
    """Run kit scripts as subprocesses and parse JSON responses."""

    def __init__(self, config: Config) -> None:
        self._config = config
        self._python = config.kit_python()

    @property
    def python(self) -> Path:
        return self._python

    def _build_argv(self, script: str, args: list[str]) -> list[str]:
        script_path = self._config.kit_script(script)
        if script in {"orders_read.py", "paper_margin.py"}:
            script_path = Path(__file__).with_name(script)
        return [str(self._python), str(script_path), *args]

    def _build_env(
        self, profile: Profile | None = None, account_index: int | None = None
    ) -> dict[str, str]:
        env = os.environ.copy()
        env["LIGHTER_HOST"] = self._config.host
        if account_index is not None:
            env["LIGHTER_ACCOUNT_INDEX"] = str(account_index)
        if profile:
            env["LIGHTER_HOST"] = DEPLOYMENTS[profile.deployment]
            env["LIGHTER_ACCOUNT_INDEX"] = str(profile.account_index)
            if profile.private_key_env:
                env["LIGHTER_API_PRIVATE_KEY"] = env.get(profile.private_key_env, "")
                env["LIGHTER_API_KEY_INDEX"] = str(profile.api_key_index)
        env.setdefault("PYTHONUNBUFFERED", "1")
        return env

    async def run(
        self,
        script: str,
        args: list[str],
        *,
        timeout_s: float = 60.0,
        profile: Profile | None = None,
        account_index: int | None = None,
    ) -> RunResult:
        """Run ``script`` with ``args`` and return parsed JSON output.

        Raises ``RunnerError`` on non-zero exit, missing JSON, or timeout.
        """
        argv = self._build_argv(script, args)

        env = self._build_env(profile, account_index)
        if script in {"paper.py", "paper_margin.py"}:
            # Every CLI and MCP process can touch the same simulated account.
            # Serialize the whole Kit read/modify/write, including price refreshes.
            default_dir = (
                Path(env.get("APPDATA") or Path.home() / "AppData/Roaming") / "lighter-agent-kit"
                if os.name == "nt"
                else Path.home() / ".lighter/lighter-agent-kit"
            )
            state = Path(env.get("LIGHTER_PAPER_STATE_PATH") or default_dir / "paper-state.json")
            if not state.is_absolute():
                state = self._config.kit_path / state
            try:
                state.parent.mkdir(parents=True, exist_ok=True)
                async with AsyncFileLock(str(state) + ".lock", timeout=timeout_s):
                    return await self._invoke(script, argv, env, timeout_s)
            except (Timeout, OSError) as exc:
                raise RunnerError(
                    f"Cannot lock paper account: {exc}", script=script, argv=argv, not_started=True
                ) from exc
        return await self._invoke(script, argv, env, timeout_s)

    async def _invoke(self, script: str, argv: list[str], env: dict, timeout_s: float) -> RunResult:
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
                cwd=str(self._config.kit_path),
            )
        except OSError as exc:
            raise RunnerError(
                f"could not start Kit: {exc}",
                not_started=True,
                script=script,
                argv=argv,
            ) from exc

        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(), timeout=timeout_s
            )
        except asyncio.CancelledError:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise
        except asyncio.TimeoutError as exc:
            if proc.returncode is None:
                proc.kill()
            await proc.wait()
            raise RunnerError(
                f"kit script {script} timed out after {timeout_s}s",
                script=script,
                argv=argv,
                exit_code=None,
            ) from exc

        stdout = stdout_bytes.decode(errors="replace")
        stderr = stderr_bytes.decode(errors="replace")

        if proc.returncode != 0:
            data = _try_parse_json(stdout)
            err_msg = data.get("error") if isinstance(data, dict) and "error" in data else None
            raise RunnerError(
                err_msg or f"kit script {script} exited with code {proc.returncode}",
                script=script,
                argv=argv,
                exit_code=proc.returncode,
                stdout=stdout,
                stderr=stderr,
            )

        data = _try_parse_json(stdout)
        if data is None:
            raise RunnerError(
                f"kit script {script} returned non-JSON output",
                script=script,
                argv=argv,
                exit_code=proc.returncode,
                stdout=stdout,
                stderr=stderr,
            )

        # The kit also signals errors via {"error": ...} with exit code 0 in some
        # diagnostics paths; normalize that into RunnerError too.
        if isinstance(data, dict) and "error" in data and len(data) == 1:
            raise RunnerError(
                str(data["error"]),
                script=script,
                argv=argv,
                exit_code=0,
                stdout=stdout,
                stderr=stderr,
            )

        return RunResult(data=data, raw_stdout=stdout, argv=argv)


def _try_parse_json(text: str) -> dict | list | None:
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None

"""Exercise the installed wheel through the stdio protocol from a clean client."""

import asyncio
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    with TemporaryDirectory() as tmp:
        root = Path(tmp)
        config = root / "config.toml"
        config.write_text(
            f"mode='readonly'\nkit_path='{root.as_posix()}'\naudit_log='{root.as_posix()}/audit.jsonl'\n"
        )
        command = Path(sys.executable).with_name("lighter-mcp")
        params = StdioServerParameters(
            command=str(command),
            args=["stdio"],
            env={**os.environ, "LIGHTER_MCP_CONFIG": str(config)},
            cwd=tmp,
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            await session.initialize()
            names = {tool.name for tool in (await session.list_tools()).tools}
            assert {
                "lighter_market_quote",
                "lighter_account_snapshot",
                "lighter_order_status",
            } <= names
            assert not any(name.startswith(("lighter_live_", "lighter_funds_")) for name in names)
            print(f"Installed wheel registered {len(names)} read-only tools")


if __name__ == "__main__":
    asyncio.run(main())

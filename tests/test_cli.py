"""Exercise separate CLI requests against the same HTTP MCP application."""

import json

import httpx
import pytest
from mcp.client.streamable_http import streamable_http_client

from lighter_mcp import cli
from lighter_mcp.runner import RunResult
from lighter_mcp.server import build_app
from tests.test_live_safety_integration import _live_config


@pytest.mark.asyncio
async def test_cli_over_http(tmp_path, kit_path, monkeypatch):
    app, ctx = build_app(_live_config(kit_path, tmp_path, require_confirmation=True))
    submitted = []

    async def run(script, args, **kwargs):
        if args == ["auth", "status"]:
            data = {"account_index": 7}
        elif script == "trade.py":
            submitted.append(args)
            data = {"status": "submitted"}
        elif args == ["account", "info", "--account_index", "7"]:
            data = {"accounts": [{"index": 7, "positions": []}]}
        elif args == ["market", "book", "BTC", "--limit", "1"]:
            data = {"bids": [], "asks": []}
        else:
            raise AssertionError(args)
        return RunResult(data=data, raw_stdout="", argv=args)

    monkeypatch.setattr(ctx.runner, "run", run)
    asgi = app.streamable_http_app()
    transport = httpx.ASGITransport(app=asgi)

    async def request(req):
        # The SDK's optional notification stream stays open indefinitely.
        if req.method == "GET":
            return httpx.Response(405)
        return await transport.handle_async_request(req)

    async with (
        app.session_manager.run(),
        httpx.AsyncClient(transport=httpx.MockTransport(request)) as client,
    ):
        monkeypatch.setattr(
            cli,
            "streamable_http_client",
            lambda url: streamable_http_client(url, http_client=client),
        )

        async def invoke(*words):
            return await cli.execute(cli.parser().parse_args(words))

        tools = await invoke("tools")
        assert "lighter_market_book" in {t["name"] for t in tools}
        assert await invoke("orderbook", "BTC", "--depth", "1") == {"bids": [], "asks": []}
        assert await invoke("positions", "--account-index", "7") == [
            {"account_index": 7, "positions": []}
        ]
        assert "error" in await invoke("call", "no_such_tool")
        order = ("order", "limit", "BTC", "--amount", "1", "--price", "5", "--side", "buy")
        preview = await invoke(*order)
        assert preview["stage"] == "preview"
        assert not submitted
        confirm = (*order, "--confirmation-id", preview["confirmation_id"])
        assert (await invoke(*confirm))["status"] == "submitted"
        assert (await invoke(*confirm))["category"] == "confirmation"
        assert len(submitted) == 1


def test_invalid_cli_input_is_json(capsys):
    assert cli.main(["call", "lighter_health", "[]"]) == 2
    assert json.loads(capsys.readouterr().out)["category"] == "usage"

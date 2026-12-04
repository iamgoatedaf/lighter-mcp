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
            return await cli.execute(
                cli.parser().parse_args(["--url", "http://127.0.0.1:8791/mcp", *words])
            )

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


async def test_public_commands_without_server(monkeypatch):
    from lighter_mcp import market_cli

    async def get(self, endpoint, **params):
        from lighter_mcp.public_api import Snapshot

        exchange = {
            "orderBooks": {
                "order_books": [
                    {"status": "active", "symbol": "ETH", "market_type": "perp", "market_id": 0}
                ]
            },
            "orderBookOrders": {"code": 200, "bids": [], "asks": []},
            "funding-rates": {
                "funding_rates": [{"exchange": "lighter", "market_id": 0, "rate": 0.001}]
            },
        }
        if endpoint == "orderBookOrders":
            assert params == {"market_id": 0, "limit": 2}
        return Snapshot(exchange[endpoint], "now")

    monkeypatch.setattr(market_cli.PublicAPI, "get", get)
    monkeypatch.setattr(market_cli, "market_host", lambda: "https://example.test")
    monkeypatch.delenv("LIGHTER_MCP_URL", raising=False)
    for argv, expected in [
        (
            ["markets", "--search", "th"],
            {"code": 200, "markets": [{"symbol": "ETH", "market_type": "perp", "market_index": 0}]},
        ),
        (["orderbook", "ETH", "--depth", "2"], {"code": 200, "bids": [], "asks": []}),
        (["funding", "ETH"], {"exchange": "lighter", "market_id": 0, "rate": 0.001}),
    ]:
        assert await cli.execute(cli.parser().parse_args(argv)) == expected


@pytest.mark.parametrize(
    ("words", "name", "args"),
    [
        (
            "paper order ioc ETH --amount 1 --side buy --price 2",
            "lighter_paper_ioc_order",
            {"symbol": "ETH", "amount": 1, "side": "buy", "price": 2},
        ),
        ("order cancel BTC 42", "lighter_live_cancel_order", {"symbol": "BTC", "order_index": 42}),
        (
            "order status BTC 42 --cursor more",
            "lighter_order_status",
            {"symbol": "BTC", "client_order_index": 42, "cursor": "more"},
        ),
    ],
)
def test_cli_order_routes(words, name, args):
    assert cli.tool_request(cli.parser().parse_args(words.split())) == (name, {"input": args})

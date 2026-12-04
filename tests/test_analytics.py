import asyncio

import httpx
import pytest
from mcp.server.fastmcp.exceptions import ToolError

from lighter_mcp.analytics import LLP_ACCOUNT_INDEX, Analytics, trade_row
from lighter_mcp.analytics_server import HTTPRequestLimit, build_app
from lighter_mcp.public_api import BASE_URL, DataError, PublicAPI

FIRST = "0x" + "a" * 40
SECOND = "0x" + "b" * 40


def upstream(handler):
    return httpx.AsyncClient(base_url=BASE_URL, transport=httpx.MockTransport(handler))


def success(**values):
    return httpx.Response(200, json={"code": 200, **values})


def market():
    return {"market_id": 1, "symbol": "BTC", "status": "active", "mark_price": "100"}


def account(index, size, sign, price):
    return {
        "account_index": index,
        "l1_address": FIRST,
        "positions": [
            {
                "position": size,
                "position_value": str(abs(int(size)) * 100),
                "sign": sign,
                "symbol": "BTC",
                "market_id": 1,
                "avg_entry_price": "95",
                "liquidation_price": price,
            }
        ],
    }


async def test_cohort_combines_subaccounts_and_discloses_incomplete_coverage():
    def respond(req):
        assert req.method == "GET" and "authorization" not in req.headers
        params = req.url.params
        if req.url.path.endswith("pnlLeaderboard"):
            assert dict(params) == dict(
                time_window="30d", sort_by="pnl", sort_dir="desc", limit="2", offset="0"
            )
            return success(
                entries=[{"l1_address": FIRST, "rank": 1}, {"l1_address": SECOND, "rank": 2}],
                updated_at=1234,
            )
        if req.url.path.endswith("orderBookDetails"):
            return success(order_book_details=[market()])
        assert params["active_only"] == "true" and params["by"] == "l1_address"
        if params["value"] == SECOND:
            return httpx.Response(429)
        if "cursor" in params:
            return success(accounts=[account(2, "-1", -1, "105"), account(3, "0", 0, "")])
        return success(accounts=[account(1, "3", 1, "90")], next_cursor="sub2")

    async with upstream(respond) as client:
        service = Analytics(PublicAPI(client))
        output = await service.positioning("btc", "30d", 2)
    assert output["checked_addresses"] == 1 and output["requested_addresses"] == 2
    assert output["checked_subaccounts"] == 3 and output["open_positions"] == 2
    assert output["complete"] is False and output["failed_addresses"][0]["address"] == SECOND
    assert (output["long_usd"], output["short_usd"], output["net_usd"]) == ("300", "100", "200")
    assert output["ranking_updated_at_unix_s"] == 1234
    assert output["positions_observed_from"] <= output["positions_observed_to"]
    assert [r["account_index"] for r in output["nearest_estimated_liquidations"]] == [2, 1]
    assert output["nearest_estimated_liquidations"][0]["distance_pct"] == "5.000000"


async def test_incomplete_pages_never_report_zero_exposure():
    def respond(req):
        if req.url.path.endswith("pnlLeaderboard"):
            return success(entries=[{"l1_address": FIRST, "rank": 1}], updated_at=1234)
        if req.url.path.endswith("orderBookDetails"):
            return success(order_book_details=[market()])
        return success(accounts=[], next_cursor="repeated")

    async with upstream(respond) as client:
        service = Analytics(PublicAPI(client))
        result = await service.positioning("BTC", "24h", 1)
        assert result["checked_addresses"] == 0 and result["long_usd"] is None
        assert result["open_positions"] is None and result["complete"] is False


async def test_scoped_liquidations_and_cursor():
    def respond(req):
        if req.url.path.endswith("orderBookDetails"):
            return success(order_book_details=[market()])
        assert dict(req.url.params) == {
            "limit": "4",
            "market_id": "1",
            "sort_by": "trade_id",
            "sort_dir": "desc",
            "type": "liquidation",
            "cursor": "page2",
        }
        return success(trades=[], next_cursor="page3")

    async with upstream(respond) as client:
        service = Analytics(PublicAPI(client))
        result = await service.liquidations("btc", 4, "page2")
        assert result["events"] == [] and result["next_cursor"] == "page3"


async def test_cache_coalesces_readers_recovers_on_failure_and_expires():
    calls = 0

    async def respond(request):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return httpx.Response(503) if calls == 1 else success(total=0)

    async with upstream(respond) as client:
        api = PublicAPI(client)
        with pytest.raises(DataError, match="503"):
            await api.get("account", value="1")
        snapshots = await asyncio.gather(*(api.get("account", value="1") for _ in range(12)))
        assert calls == 2
        assert all(s is snapshots[0] for s in snapshots)
        assert await api.get("account", value="1") is snapshots[0]
        key = next(iter(api.cache))
        api.cache[key] = (0, snapshots[0])
        await api.get("account", value="1")
        assert calls == 3


async def test_public_catalog_and_input_bounds(monkeypatch, tmp_path):
    monkeypatch.setenv("LIGHTER_MCP_CONFIG", str(tmp_path / "missing"))
    async with upstream(lambda req: pytest.fail("unexpected Lighter request")) as client:
        app = build_app(PublicAPI(client))
        tools = await app.list_tools()
        assert {t.name for t in tools} == {
            "market_overview",
            "account_positions",
            "recent_liquidations",
            "top_trader_positioning",
            "market_screener",
            "market_history",
            "trader_profile",
            "trader_leaderboard",
            "cross_venue_funding",
            "equity_research",
            "order_book_impact",
            "trade_activity",
            "data_freshness",
            "exchange_statistics",
            "binary_markets",
            "public_pools",
            "trade_flow",
            "trader_scores",
            "liquidation_heatmap",
            "cohort_positioning",
            "cohort_trade_flows",
        }
        assert {p.name for p in await app.list_prompts()} == {
            "daily_market_brief",
            "liquidation_risk",
        }
        assert all(t.annotations.readOnlyHint and t.outputSchema for t in tools)
        with pytest.raises(ToolError):
            await app.call_tool("top_trader_positioning", {"limit": 26})
        with pytest.raises(ToolError):
            await app.call_tool("account_positions", {"account": "fake"})


async def test_truncated_address_page_is_reported():
    async with upstream(
        lambda req: success(total=2, accounts=[account(1, "1", 1, "90")])
    ) as client:
        service = Analytics(PublicAPI(client))
        with pytest.raises(DataError, match="fewer accounts"):
            await service.positions(FIRST)


async def test_open_position_without_estimate_keeps_exposure():
    def respond(req):
        if req.url.path.endswith("pnlLeaderboard"):
            return success(entries=[{"rank": 1, "l1_address": FIRST}], updated_at=1234)
        if req.url.path.endswith("orderBookDetails"):
            return success(order_book_details=[market()])
        return success(accounts=[account(1, "3", 1, "")])

    async with upstream(respond) as client:
        group = await Analytics(PublicAPI(client)).positioning("BTC", "7d", 1)
        assert group["complete"] and group["long_usd"] == "300"
        assert group["open_positions"] == 1 and group["positions_with_liquidation_price"] == 0


@pytest.mark.parametrize(
    ("maker_ask", "before", "kind", "side", "victim"),
    [
        (True, "-3", "perps", "short", 22),
        (False, "3", "perps", "long", 11),
        (False, None, "perps", "long", 11),
        (True, "4", "perps", None, 22),
        (True, None, "spot", None, 22),
    ],
)
def test_liquidation_fields(maker_ask, before, kind, side, victim):
    row = {
        "type": "liquidation",
        "trade_id": 123,
        "timestamp": 1,
        "market_id": 1,
        "price": "15",
        "size": "1",
        "usd_amount": "15",
        "bid_account_id": 22,
        "ask_account_id": 11,
        "is_maker_ask": maker_ask,
        "market_kind": kind,
        "taker_position_size_before": before,
    }
    event = trade_row(row)
    assert event["liquidated_side"] == side and event["liquidated_account_id"] == victim
    assert event["taker_position_size_before"] == before
    assert "liquidated_account_id" not in trade_row({**row, "type": "trade"})


async def test_leverage_uses_percentage_and_preserves_missing_values():
    row = account(1, "1", 1, "90")
    row["total_asset_value"] = "1234.56"
    row["positions"][0].update(
        initial_margin_fraction="5.00", margin_mode=0, unrealized_pnl="-1.25"
    )
    async with upstream(lambda r: success(accounts=[row])) as client:
        service = Analytics(PublicAPI(client))
        result = (await service.positions(FIRST))["accounts"][0]
        assert result["account_value_usd"] == "1234.56"
        position = result["positions"][0]
        assert position["configured_leverage_x"] == "20"
        assert position["margin_mode"] == "cross" and position["unrealized_pnl_usd"] == "-1.25"
    row["positions"][0].update(initial_margin_fraction="0.00", margin_mode=1)
    async with upstream(lambda r: success(accounts=[row])) as client:
        position = (await Analytics(PublicAPI(client)).positions(FIRST))["accounts"][0][
            "positions"
        ][0]
        assert position["configured_leverage_x"] is None and position["margin_mode"] == "isolated"


@pytest.mark.parametrize("network", ["core-mainnet", "rh-mainnet"])
async def test_only_reserved_subaccount_gets_llp_label(network):
    address = "0x" + "0" * 40
    pools = [
        dict(account(idx, "1", 1, "90"), l1_address=address, account_type=3, name="")
        for idx in (str(LLP_ACCOUNT_INDEX), 281474976680784)
    ]
    async with upstream(lambda r: success(accounts=pools)) as client:
        result = await Analytics(PublicAPI(client, network)).positions(address)
    llp, other_pool = result["accounts"]
    assert llp["label"] == "LLP" and "label" not in other_pool
    assert "label" not in result


@pytest.mark.parametrize("maker_ask", [True, False])
@pytest.mark.parametrize("llp_leg", ["ask", "bid"])
def test_llp_label_follows_trade_leg_and_liquidation_role(maker_ask, llp_leg):
    event = dict(
        trade_id=1,
        timestamp=1,
        market_id=1,
        price="1",
        size="1",
        usd_amount="1",
        ask_account_id=12,
        bid_account_id=34,
        is_maker_ask=maker_ask,
    )
    event[llp_leg + "_account_id"] = LLP_ACCOUNT_INDEX
    participant = trade_row(event, "rh-mainnet")
    assert participant[llp_leg + "_account_label"] == "LLP"
    assert not {"liquidated_account_label", "counterparty_label"}.intersection(participant)
    liquidation = trade_row(dict(event, type="liquidation"))
    role = "counterparty_label" if (llp_leg == "ask") == maker_ask else "liquidated_account_label"
    assert {k: v for k, v in liquidation.items() if k.endswith("_label")} == {
        llp_leg + "_account_label": "LLP",
        role: "LLP",
    }


async def test_bad_market_does_not_fetch_ranking_and_errors_are_concise():
    def markets(request):
        assert request.url.path.endswith("/orderBookDetails")
        return success(order_book_details=[market()])

    async with upstream(markets) as client:
        app = build_app(PublicAPI(client))
        with pytest.raises(ToolError, match="No active FOO"):
            await app.call_tool("top_trader_positioning", {"symbol": "FOO"})
        with pytest.raises(ToolError, match="Invalid input.*limit") as exc:
            await app.call_tool("top_trader_positioning", {"limit": 26})
        assert "errors.pydantic" not in str(exc.value)


@pytest.mark.parametrize(
    ("endpoint", "params", "code", "msg"),
    [
        ("account", {"value": FIRST}, 21100, "No Lighter account"),
        ("trades", {"cursor": "bad"}, 20009, "Invalid pagination cursor"),
        ("trades", {"cursor": "bad"}, 12345, "HTTP 400"),
    ],
)
async def test_exchange_errors(endpoint, params, code, msg):
    async with upstream(lambda r: httpx.Response(400, json={"code": code})) as client:
        with pytest.raises(DataError, match=msg):
            await PublicAPI(client).get(endpoint, **params)


async def test_market_reads_can_complete_during_bulk_account_reads():
    entered = 0
    full = asyncio.Event()
    finish = asyncio.Event()

    async def respond(req):
        nonlocal entered
        if req.url.path.endswith("/account"):
            entered += 1
            if entered == 4:
                full.set()
            await finish.wait()
        return success()

    async with upstream(respond) as client:
        api = PublicAPI(client)
        batch = asyncio.gather(*(api.get("account", value=str(i)) for i in range(10)))
        try:
            await asyncio.wait_for(full.wait(), 2)
            await asyncio.wait_for(api.get("trades"), 2)
            assert entered == 4
        finally:
            finish.set()
            await batch


async def test_rate_limited_upstream_returns_retry_hint_and_can_recover():
    responses = iter([httpx.Response(429, headers={"Retry-After": "5"}), success(trades=[])])
    async with upstream(lambda _: next(responses)) as client:
        api = PublicAPI(client)
        with pytest.raises(
            DataError,
            match=r"Lighter rate-limited trades on core-mainnet \(HTTP 429\)\. Retry in 5 seconds\.",
        ):
            await api.get("trades")
        assert (await api.get("trades")).data["trades"] == []


async def test_repeated_account_scans_use_cached_results_until_expiry(monkeypatch):
    from types import SimpleNamespace

    now = 100.0
    requests = []
    monkeypatch.setattr("lighter_mcp.public_api.time", SimpleNamespace(monotonic=lambda: now))

    def respond(req):
        requests.append(req.url)
        return success()

    async with upstream(respond) as client:
        api = PublicAPI(client)
        for offset, expected in [(0, 25), (22, 25), (44, 25), (60, 50)]:
            now = 100.0 + offset
            await asyncio.gather(*(api.get("account", value=i) for i in range(25)))
            assert len(requests) == expected


async def test_prompt_coverage_and_symbol_validation():
    async with upstream(lambda _: pytest.fail("no API reads expected")) as client:
        app = build_app(PublicAPI(client))
        for name in ("daily_market_brief", "liquidation_risk"):
            prompt = await app.get_prompt(
                name, {"symbol": " btc "} if name == "liquidation_risk" else {}
            )
            message = prompt.messages[0].content.text
            assert "observed subaccounts" in message and "only to that sample" in message
            if name == "liquidation_risk":
                assert "Analyze BTC" in message
        with pytest.raises(ValueError):
            await app.get_prompt("liquidation_risk", {"symbol": "two words"})


async def test_metric_period_error_and_market_specific_errors():
    def respond(req):
        if req.url.path.endswith("orderBookDetails"):
            return success(order_book_details=[dict(market(), price_decimals=1)])
        if req.url.path.endswith("exchangeMetrics"):
            assert (
                req.url.params["kind"] != "volume"
            )  # Known invalid volume periods fail before upstream.
            return httpx.Response(
                400,
                json={
                    "code": 20001,
                    "message": "invalid param : invalid period for the requested metric kind",
                },
            )
        return httpx.Response(400, json={"code": 29404, "message": "not found"})

    async with upstream(respond) as client:
        app = build_app(PublicAPI(client), rh_api=PublicAPI(client, "rh-mainnet"))
        for name, args, msg in [
            (
                "exchange_statistics",
                {"metric": "volume", "period": "d"},
                "Choose w, m, q, y or all",
            ),
            (
                "exchange_statistics",
                {"metric": "buyback", "period": "h"},
                "period 'h' for metric 'buyback'",
            ),
            (
                "account_positions",
                {"account": "192878", "network": "rh-mainnet"},
                "192878 on rh-mainnet",
            ),
            (
                "equity_research",
                {"kind": "financials", "symbol": "BTC"},
                "BTC has no listed-stock financials",
            ),
            ("liquidation_heatmap", {"price_bin_width": 1e-12}, "at least 0.1"),
        ]:
            with pytest.raises(ToolError, match=msg):
                await app.call_tool(name, args)


async def test_http_request_limit_is_per_client_and_does_not_cap_upstream_reads(monkeypatch):
    upstream_limits = []
    now = 100.0
    monkeypatch.setattr("lighter_mcp.analytics_server.monotonic", lambda: now)

    def respond(req):
        upstream_limits.append(int(req.url.params["limit"]))
        return success(trades=[])

    async with upstream(respond) as exchange:
        mcp = build_app(PublicAPI(exchange))
        http = mcp.streamable_http_app(cloudflared=True)
        async with (
            mcp.session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=http),
                base_url="http://localhost:8792",
                headers={"accept": "application/json, text/event-stream"},
            ) as client,
        ):
            assert (await client.get("/health")).json()["status"] == "ok"
            client.headers["cf-connecting-ip"] = "192.0.2.1"
            for i in range(120):
                if i == 60:
                    now += 12
                size = i % 75 + 1
                body = dict(
                    jsonrpc="2.0",
                    id=i,
                    method="tools/call",
                    params=dict(name="recent_liquidations", arguments={"limit": size}),
                )
                reply = await client.post("/mcp", json=body)
                assert reply.status_code == 200 and not reply.json()["result"]["isError"]
            assert upstream_limits == list(range(1, 76))

            ping = dict(jsonrpc="2.0", id="retry-id", method="ping")
            limited = await client.post("/mcp", json=ping)
            assert limited.status_code == 429 and limited.headers["retry-after"] == "48"
            assert limited.json() == dict(
                jsonrpc="2.0",
                id="retry-id",
                error=dict(
                    code=-32029, message="Request limit reached.", data={"retry_after_s": 48}
                ),
            )
            assert (await client.get("/health")).status_code == 200
            other = await client.post("/mcp", json=ping, headers={"cf-connecting-ip": "192.0.2.2"})
            assert other.status_code == 200 and other.json()["result"] == {}
            now = 159.25
            assert (await client.post("/mcp", json=ping)).headers["retry-after"] == "1"
            now = 160.0
            assert (await client.post("/mcp", json=ping)).status_code == 200


async def test_http_protocol_errors():
    async with upstream(lambda _: pytest.fail("unexpected upstream request")) as exchange:
        mcp = build_app(PublicAPI(exchange))
        http = mcp.streamable_http_app()
        async with (
            mcp.session_manager.run(),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=http),
                base_url="http://localhost:8792",
                headers={"accept": "application/json, text/event-stream"},
            ) as client,
        ):
            unknown = dict(jsonrpc="2.0", id="x", method="example/unknown")
            reply = await client.post("/mcp", json=unknown)
            assert reply.json() == dict(
                jsonrpc="2.0", id="x", error=dict(code=-32601, message="Method not found")
            )
            batch = await client.post("/mcp", json=[dict(jsonrpc="2.0", id=5, method="ping")])
            assert batch.status_code == 400 and batch.json()["error"]["code"] == -32600
            assert "Send one MCP message" in batch.json()["error"]["message"]
            invalid_params = await client.post(
                "/mcp", json=dict(jsonrpc="2.0", id=3, method="tools/call", params={})
            )
            assert invalid_params.json()["error"]["code"] == -32602


@pytest.mark.parametrize(
    ("tunnel", "peer", "header", "expected"),
    [
        (False, "127.0.0.1", "192.0.2.2", "127.0.0.1"),
        (True, "192.0.2.1", "192.0.2.2", "192.0.2.1"),
        (True, "127.0.0.1", "invalid", "127.0.0.1"),
        (True, "::1", "2001:db8::1", "2001:db8::1"),
    ],
)
def test_http_limit_identifies_peer_and_local_tunnel(tunnel, peer, header, expected):
    from starlette.requests import Request

    request = Request(
        {
            "type": "http",
            "client": (peer, 1234),
            "headers": [(b"cf-connecting-ip", header.encode())],
        }
    )
    assert HTTPRequestLimit(None, cloudflared=tunnel).client_ip(request) == expected

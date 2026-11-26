from __future__ import annotations

import asyncio
import multiprocessing
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from lighter_mcp import installer
from lighter_mcp.config import Config, FundsConfig, LiveConfig, Profile, load_config
from lighter_mcp.runner import KitRunner, RunResult
from lighter_mcp.safety import DailyNotional, SafetyError
from lighter_mcp.server import build_app
from lighter_mcp.tools_workflows import summarize_order


def reserve_once(path):
    try:
        DailyNotional(path).reserve(60, 100, "order", {})
        return True
    except SafetyError:
        return False


def test_separate_processes_share_one_budget(tmp_path):
    path = tmp_path / "state.json"
    with multiprocessing.get_context("spawn").Pool(2) as processes:
        assert sorted(processes.map(reserve_once, [path, path])) == [False, True]
    assert DailyNotional(path).value() == 60


def test_legacy_update_preserves_data(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    legacy = tmp_path / ".lighter/lighter-agent-kit"
    legacy.mkdir(parents=True)
    (legacy / "credentials").write_text("fixture")
    (legacy / "paper-state.json").write_text("fixture")
    target = tmp_path / "code"
    monkeypatch.setattr(installer, "_DEFAULT_KIT_PATH", target)
    monkeypatch.setattr(installer, "_has_git", lambda: True)

    def clone(url, checkout):
        (checkout / "scripts").mkdir(parents=True)
        (checkout / "scripts/query.py").touch()

    monkeypatch.setattr(installer, "_git_clone", clone)
    assert installer.install_kit(legacy, force=True) == target
    assert (legacy / "credentials").read_text() == "fixture"
    assert (legacy / "paper-state.json").read_text() == "fixture"


def test_configured_host_used_in_child_and_profiles(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text(
        f"kit_path='{tmp_path}'\nhost='https://example.test'\n"
        "[profiles.rh]\ndeployment='rh-testnet'\naccount_index=44\n"
    )
    monkeypatch.setenv("LIGHTER_HOST", "https://example.invalid")
    config = load_config(path)
    runner = KitRunner(config)
    assert runner._build_env()["LIGHTER_HOST"] == config.host
    assert (
        runner._build_env(config.profiles["rh"])["LIGHTER_HOST"]
        == "https://api.rh-testnet.lighter.xyz"
    )


@pytest.fixture
def setup_app(tmp_path):
    cfg = Config(
        mode="funds",
        kit_path=tmp_path,
        audit_log=tmp_path / "log",
        live=LiveConfig(enabled=True, max_daily_notional_usd=100, require_confirmation=False),
        funds=FundsConfig(withdrawals_enabled=True, max_withdrawal_usd=50),
        profiles={"rh": Profile("rh-testnet", 44, None, None)},
    )
    app, ctx = build_app(cfg)
    ctx.runner.run = AsyncMock(return_value=RunResult({"account_index": 1}, "", []))

    async def call(tool, **kwargs):
        return await app._tool_manager.call_tool(tool, {"input": kwargs})

    return call, ctx


async def test_market_price_and_concurrent_limit(setup_app):
    call, ctx = setup_app
    sent = []

    async def run(tool, script, args, **kwargs):
        sent.append(args)
        await asyncio.sleep(0)
        return {"status": "submitted"}

    ctx.runner.run.side_effect = lambda script, args: RunResult(
        {"order_book_stats": [{"symbol": "BTC", "last_trade_price": "60"}]}
        if args[0] == "market"
        else {"account_index": 1},
        "",
        [],
    )
    ctx.run_kit = run
    results = await asyncio.gather(
        *(call("lighter_live_market_order", symbol="BTC", side="buy", amount=1) for _ in range(2))
    )
    assert len(sent) == 1 and "--client_order_index" in sent[0]
    assert sum(r.get("status") == "submitted" for r in results) == 1
    assert ctx.safety.daily_used_usd == 60


async def test_timeout_checks_order_and_keeps_budget(setup_app):
    call, ctx = setup_app
    ctx.run_kit = AsyncMock(side_effect=[{"error": "timeout"}, {"order": None}])
    result = await call("lighter_live_limit_order", symbol="BTC", side="buy", amount=1, price=50)
    lookup_id = str(result["client_order_index"])
    assert result["submission_status"] == "unknown" and result["retry_safe"] is False
    assert ctx.run_kit.await_args_list[0].kwargs["args"][-1] == lookup_id
    assert lookup_id in ctx.run_kit.await_args_list[1].kwargs["args"]
    assert len(ctx.safety.snapshot()["live"]["pending_submissions"]) == 1
    assert ctx.safety.daily_used_usd == 50


async def test_withdraw_revalues_at_confirmation(setup_app):
    call, ctx = setup_app
    ctx.run_kit = AsyncMock(side_effect=[{"index_price": "20"}, {"index_price": "60"}])
    args = dict(asset="ETH", route="spot", amount=1)
    preview = await call("lighter_funds_withdraw", **args)
    assert Decimal(preview["plan"]["estimated_usd"]) == 20
    result = await call(
        "lighter_funds_withdraw", **args, confirmation_id=preview["confirmation_id"]
    )
    assert result["category"] == "safety"
    assert all(c.kwargs["script"] != "trade.py" for c in ctx.run_kit.await_args_list)


async def test_kill_always_previews_and_rechecks_account(setup_app):
    call, ctx = setup_app
    ctx.run_kit = AsyncMock(return_value={"preview": True, "would_close": []})
    preview = await call("lighter_live_close_all", with_cancel_all=True)
    assert preview["plan"]["account_index"] == 1
    ctx.runner.run.return_value = RunResult({"account_index": 2}, "", [])
    rejected = await call(
        "lighter_live_close_all", with_cancel_all=True, confirmation_id=preview["confirmation_id"]
    )
    assert rejected["category"] == "confirmation"
    assert all("--preview" in c.kwargs["args"] for c in ctx.run_kit.await_args_list)


async def test_quote_partial_depth_and_known_fees(setup_app):
    call, ctx = setup_app
    book = {
        "bids": [
            {"price": "9", "remaining_base_amount": "2"},
            {"price": "10", "remaining_base_amount": "1"},
        ]
    }
    ctx.run_kit = AsyncMock(side_effect=[book, {"current_taker_fee_tick": 100}])
    result = await call("lighter_market_quote", symbol="ETH", amount=5, side="sell")
    assert Decimal(result["covered_amount"]) == 3 and Decimal(result["uncovered_amount"]) == 2
    assert Decimal(result["quote_notional"]) == 28
    assert Decimal(result["estimated_fee_quote"]) == Decimal("0.0028")
    assert result["complete"] is False


async def test_snapshot_public_profile_distinguishes_unknown_orders(setup_app):
    call, ctx = setup_app
    ctx.run_kit = AsyncMock(
        return_value={
            "accounts": [
                {
                    "index": 44,
                    "positions": [],
                    "total_asset_value": "110",
                    "available_balance": "90",
                }
            ]
        }
    )
    result = (await call("lighter_account_snapshot", profiles=["rh"]))["accounts"][0]
    assert result["deployment"] == "rh-testnet" and result["account_index"] == 44
    assert result["equity"] == "110" and result["open_orders"] is None
    assert ctx.run_kit.await_count == 1


def test_order_status_uses_executed_quantities():
    result = summarize_order(
        {
            "order": {
                "status": "canceled",
                "filled_base_amount": "2",
                "filled_quote_amount": "7",
                "remaining_base_amount": "3",
                "updated_at": 42,
                "market_index": 1,
                "owner_account_index": 2,
            }
        },
        9,
    )
    assert result["status"] == "canceled" and result["average_fill_price"] == "3.5"
    assert result["remaining_base_amount"] == "3" and result["updated_at"] == 42
    assert summarize_order({"order": None, "next_cursor": "more"}, 9)["status"] == "unobserved"


async def test_lookup_reads_second_page_with_same_account_and_market(monkeypatch):
    import sys
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from lighter_mcp.orders_read import read

    row = SimpleNamespace(client_order_index=22, to_dict=lambda: {"client_order_index": 22})
    api = SimpleNamespace(
        account_active_orders=AsyncMock(return_value=SimpleNamespace(orders=[])),
        account_inactive_orders=AsyncMock(
            side_effect=[
                SimpleNamespace(orders=[], next_cursor="page2"),
                SimpleNamespace(orders=[row], next_cursor=None),
            ]
        ),
    )

    @asynccontextmanager
    async def client(configuration):
        yield object()

    sdk = SimpleNamespace(
        ApiClient=client, Configuration=lambda host: host, OrderApi=lambda client: api
    )
    monkeypatch.setitem(
        sys.modules,
        "query",
        SimpleNamespace(
            _load_sdk=lambda: sdk,
            get_auth_token=AsyncMock(return_value="fixture"),
            require_self_account_index=lambda: 7,
            resolve_symbol=AsyncMock(return_value=(1, "perp", "BTC")),
        ),
    )
    monkeypatch.setenv("LIGHTER_HOST", "https://example.test")
    monkeypatch.setattr(sys, "path", list(sys.path))
    result = await read(SimpleNamespace(action="lookup", symbol="BTC", index=22, cursor=None))
    assert result["order"] == {"client_order_index": 22}
    assert api.account_inactive_orders.await_args.kwargs == {
        "authorization": "fixture",
        "account_index": 7,
        "market_id": 1,
        "cursor": "page2",
        "limit": 100,
    }


async def test_missing_price_prevents_withdrawal(setup_app):
    call, ctx = setup_app
    ctx.run_kit = AsyncMock(return_value={"error": "no quote"})
    result = await call("lighter_funds_withdraw", asset="ETH", amount=1, route="spot")
    assert result["category"] == "safety"
    ctx.run_kit.assert_awaited_once()


async def test_failure_before_dispatch_releases_reservation(setup_app):
    call, ctx = setup_app
    ctx.run_kit = AsyncMock(return_value={"error": "could not start", "not_started": True})
    await call("lighter_live_limit_order", symbol="ETH", price=10, amount=1, side="sell")
    assert ctx.safety.daily_used_usd == 0
    assert ctx.safety.snapshot()["live"]["pending_submissions"] == {}

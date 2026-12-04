import curses

import pytest

from lighter_mcp.terminal import button, clicked
from lighter_mcp.terminal_account import pnl, positions


def test_live_short_and_flat_positions():
    rows = positions(
        [
            {
                "account_index": 7,
                "positions": [
                    {
                        "symbol": "ETH",
                        "sign": -1,
                        "position": "0.5",
                        "avg_entry_price": "100",
                        "unrealized_pnl": "3",
                    },
                    {"symbol": "BTC", "sign": 1, "position": "0.0"},
                ],
            }
        ]
    )
    assert len(rows) == 1
    assert pnl(rows[0], "ETH", 90) == (5, True)
    assert pnl(rows[0], "BTC", 90) == (3, False)
    assert pnl(rows[0], "ETH", None) == (3, False)


def test_paper_long_estimate():
    row = positions(
        {"positions": [{"symbol": "BTC", "side": "long", "size": 2, "avg_entry_price": 45}]}
    )[0]
    assert pnl(row, "BTC", 50) == (10, True)


@pytest.mark.parametrize(
    ("x", "y", "flag", "expected"),
    [
        (4, 3, curses.BUTTON1_PRESSED, "buy"),
        (4, 4, curses.BUTTON1_PRESSED, None),
        (8, 3, curses.BUTTON1_PRESSED, None),
        (4, 3, curses.BUTTON1_RELEASED, None),
    ],
)
def test_mouse_targets(x, y, flag, expected, monkeypatch):
    class Screen:
        def getmaxyx(self):
            return 24, 80

        def addstr(self, *args):
            pass

    targets = []
    button(Screen(), targets, 3, 2, "Buy", "buy", 0)
    monkeypatch.setattr(curses, "getmouse", lambda: (0, x, y, 0, flag))
    assert clicked(targets) == expected


def test_margin_budget_rounds_down_to_market_increment():
    from lighter_mcp.terminal import margin_quantity

    assert margin_quantity("25", 5, "1999", 3) == "0.062"
    with pytest.raises(ValueError):
        margin_quantity("0.01", 1, 100, 2)


def test_liquidation_is_visible_after_a_fill_and_after_reopening_positions():
    from lighter_mcp.terminal import fill_receipt, report_lines
    from lighter_mcp.terminal_account import AccountView

    portfolio = {
        "initialized": True,
        "positions": [],
        "equity": 8830.44,
        "available_balance": 8830.44,
        "last_trade_was_liquidation": True,
        "last_liquidation": {"symbol": "ETH", "size": 1000.0000000000002, "price": 1555.425},
    }
    view = AccountView()
    view.apply(portfolio, live=False)
    assert "1000 ETH at 1,555.425" in view.liquidation
    assert view.liquidation in report_lines(portfolio)
    assert view.available == view.equity == 8830.44
    result = {
        "filled_size": 1000.0000000000002,
        "avg_price": 1556.158833479,
        "liquidated": True,
        "position_size": 0,
    }
    assert fill_receipt(result, "ETH", "buy").startswith("LIQUIDATED after fill · Filled 1000 ETH")


def test_live_available_uses_configured_account_and_preserves_zero():
    from lighter_mcp.terminal_account import AccountView

    view = AccountView()
    data = {"index": 12, "positions": [], "total_asset_value": "123.45", "available_balance": "0"}
    view.apply({"accounts": [data]}, live=True)
    assert view.available == 0
    assert view.equity == 123.45
    with pytest.raises(ValueError, match="configured trading account"):
        view.apply({"accounts": [data, data]}, live=True)


async def test_older_portfolio_read_cannot_hide_new_fill():
    import asyncio

    from lighter_mcp.terminal_account import AccountView

    view = AccountView()
    started, release = asyncio.Event(), asyncio.Event()

    async def call(*args):
        started.set()
        await release.wait()
        return {"positions": [], "equity": 1000}

    task = asyncio.create_task(view.watch(call, live=False))
    try:
        await started.wait()
        view.apply(
            {"positions": [{"symbol": "ETH", "side": "long", "size": 1}], "equity": 999}, live=False
        )
        release.set()
        await asyncio.sleep(0)
        assert view.rows[0]["size"] == 1
        assert view.equity == 999
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

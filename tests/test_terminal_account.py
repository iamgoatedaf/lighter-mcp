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

        def addnstr(self, *args):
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

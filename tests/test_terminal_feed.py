import pytest

from lighter_mcp.public_api import DataError
from lighter_mcp.terminal_feed import TerminalFeed


def test_book_requires_snapshot_then_contiguous_updates():
    feed = TerminalFeed("1m")
    snapshot = {"nonce": 10, "asks": [{"price": "1.20", "size": "3"}], "bids": []}
    feed.update_book(snapshot, snapshot=True)
    feed.update_book(
        {
            "begin_nonce": 10,
            "nonce": 15,
            "asks": [{"price": "1.2", "size": "0.00"}, {"price": "1.22", "size": "1"}],
        },
        snapshot=False,
    )
    assert feed.book["asks"] == [{"price": "1.22", "remaining_base_amount": "1"}]
    with pytest.raises(DataError, match="sequence gap"):
        feed.update_book({"begin_nonce": 16, "nonce": 20}, snapshot=False)
    feed.update_book({"nonce": 100, "asks": [], "bids": []}, snapshot=True)
    assert feed.book == {"asks": [], "bids": []}


def test_trades_update_and_roll_candles_once():
    feed = TerminalFeed("1m")
    trades = [
        {"trade_id": "10", "timestamp": 60001, "price": 2},
        {"trade_id": "11", "timestamp": 60002, "price": 1},
        {"trade_id": "12", "timestamp": 120000, "price": 4},
    ]
    feed.update_trades(list(reversed(trades)))
    feed.update_trades(trades)
    assert feed.candles == [
        {"t": 60000, "o": 2, "h": 2, "l": 1, "c": 1},
        {"t": 120000, "o": 4, "h": 4, "l": 4, "c": 4},
    ]

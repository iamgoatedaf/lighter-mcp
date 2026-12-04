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


async def test_book_and_pong_do_not_wait_for_candle_history(monkeypatch):
    import asyncio
    import json
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from lighter_mcp import terminal_feed

    frames = asyncio.Queue()
    pong = asyncio.Event()
    release_history = asyncio.Event()

    class Socket:
        async def send(self, data):
            if json.loads(data)["type"] == "pong":
                pong.set()

        async def recv(self):
            return json.dumps(await frames.get())

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield Socket()

    class API:
        async def get(self, *args, **kwargs):
            await release_history.wait()
            return SimpleNamespace(
                data={"c": [{"t": 60000, "o": 4, "h": 4, "l": 4, "c": 4, "i": 10}]}
            )

    monkeypatch.setattr(terminal_feed, "connect", connect)
    feed = TerminalFeed("1m")
    events = [
        {
            "type": "subscribed/trade",
            "channel": "trade:0",
            "liquidation_trades": [{"trade_id": 1, "timestamp": 2, "price": 99}],
            "trades": [
                {"trade_id": 10, "timestamp": 60001, "price": 80},
                {"trade_id": 11, "timestamp": 60005, "price": 5},
            ],
        },
        {
            "type": "subscribed/order_book",
            "channel": "order_book:0",
            "order_book": {"nonce": 5, "bids": [{"price": "3", "size": "1"}]},
        },
        {"type": "ping"},
    ]
    for frame in events:
        frames.put_nowait(frame)
    task = asyncio.create_task(feed.listen(API(), "https://example.test", 0))
    try:
        await asyncio.wait_for(pong.wait(), 2)
        assert feed.book["bids"][0]["price"] == "3"
        assert len(feed.candles) == 1
        assert not feed.history_loaded
        assert feed.candles[-1]["c"] == 5
        release_history.set()
        await asyncio.sleep(0)
        assert feed.history_loaded
        assert feed.candles[-1] == {"t": 60000, "o": 4, "h": 5, "l": 4, "c": 5, "i": 10}
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

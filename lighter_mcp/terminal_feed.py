"""Maintain a sequenced Lighter book and trade-driven candles for the terminal."""

from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from .analytics import rows
from .market_cli import resolve_market
from .public_api import DataError, PublicAPI

INTERVAL_SECONDS = {"1m": 60, "5m": 300, "1h": 3600}


class TerminalFeed:
    def __init__(self, interval):
        self.interval = interval
        self.book = {}
        self.candles = []
        self.updated = 0.0
        self.notice = "Connecting…"
        self.size_decimals = None
        self.price_decimals = None
        self.revision = 0
        self.candle_revision = 0
        self.history_loaded = False
        self._levels = {"asks": {}, "bids": {}}
        self._nonce = None
        self._last_trade = -1

    def update_book(self, data, snapshot):
        if snapshot:
            self._levels = {"asks": {}, "bids": {}}
        elif self._nonce is None or data["begin_nonce"] != self._nonce:
            raise DataError("Order book sequence gap")
        for side, levels in self._levels.items():
            changes = data.get(side, [])
            if not changes and not snapshot:
                continue
            for row in changes:
                price = Decimal(row["price"])
                if Decimal(row["size"]) == 0:
                    levels.pop(price, None)
                else:
                    levels[price] = {"price": row["price"], "remaining_base_amount": row["size"]}
            prices = sorted(levels, reverse=side == "bids")[:12]
            self.book[side] = [levels[p] for p in prices]
        self._nonce = data["nonce"]
        self.updated = time.monotonic()
        self.revision += 1
        self.notice = "WebSocket"

    def update_trades(self, trades):
        step = INTERVAL_SECONDS[self.interval] * 1000
        for row in sorted(trades, key=lambda r: int(r["trade_id"])):
            trade_id = int(row["trade_id"])
            if trade_id <= self._last_trade:
                continue
            self._last_trade = trade_id
            self.candle_revision += 1
            bucket = int(row["timestamp"]) // step * step
            price = float(row["price"])
            if not self.candles or bucket > self.candles[-1]["t"]:
                self.candles.append(dict(t=bucket, o=price, h=price, l=price, c=price))
                self.candles = self.candles[-64:]
            elif bucket == self.candles[-1]["t"]:
                candle = self.candles[-1]
                candle.update(
                    h=max(float(candle["h"]), price), l=min(float(candle["l"]), price), c=price
                )

    async def history(self, api, market_id):
        end = int(time.time())
        data = await api.get(
            "candles",
            market_id=market_id,
            resolution=self.interval,
            start_timestamp=end - 64 * INTERVAL_SECONDS[self.interval],
            end_timestamp=end,
            count_back=64,
        )
        self.candles = sorted(rows(data.data, "c"), key=lambda row: row["t"])[-64:]
        self.history_loaded = True
        self.candle_revision += 1
        self._last_trade = int(self.candles[-1].get("i") or -1) if self.candles else -1

    async def listen(self, api, host, market_id):
        url = host.replace("https://", "wss://").replace("http://", "ws://") + "/stream"
        async with connect(url, open_timeout=8, close_timeout=1, max_size=8_000_000) as socket:
            for channel in ("order_book", "trade"):
                await socket.send(
                    json.dumps({"type": "subscribe", "channel": f"{channel}/{market_id}"})
                )
            self._nonce = None
            queued = []

            async def bootstrap():
                # Subscribe before fetching history so the snapshot and buffered trades overlap.
                # Keep consuming book deltas and responding to pings during the HTTP request.
                retry = 1
                while True:
                    try:
                        await self.history(api, market_id)
                        break
                    except DataError:
                        # A slow or unavailable history endpoint must not interrupt a healthy book.
                        await asyncio.sleep(retry)
                        retry = min(10, retry * 2)
                self.update_trades(queued)
                queued.clear()

            history_task = asyncio.create_task(bootstrap())
            try:
                while True:
                    frame = json.loads(await asyncio.wait_for(socket.recv(), 30))
                    if history_task.done():
                        history_task.result()
                    kind = frame.get("type")
                    if "error" in frame:
                        raise DataError(str(frame["error"]))
                    if kind == "ping":
                        await socket.send('{"type":"pong"}')
                    elif frame.get("channel") == f"order_book:{market_id}" and kind in (
                        "subscribed/order_book",
                        "update/order_book",
                    ):
                        self.update_book(frame["order_book"], kind == "subscribed/order_book")
                    elif frame.get("channel") == f"trade:{market_id}" and kind in (
                        "subscribed/trade",
                        "update/trade",
                    ):
                        trades = (frame.get("trades") or []) + (
                            frame.get("liquidation_trades") or []
                        )
                        if not history_task.done():
                            queued.extend(trades)
                            if len(queued) > 50_000:
                                raise DataError("Candle bootstrap backlog exceeded")
                        if not self.history_loaded and kind == "subscribed/trade" and trades:
                            # Recent liquidation samples can be hours apart. Show just the
                            # latest bucket until REST supplies the consecutive chart history.
                            step = INTERVAL_SECONDS[self.interval] * 1000
                            newest = max(int(row["timestamp"]) for row in trades) // step * step
                            trades = [row for row in trades if int(row["timestamp"]) >= newest]
                        self.update_trades(trades)
            finally:
                history_task.cancel()
                await asyncio.gather(history_task, return_exceptions=True)

    async def run(self, host, symbol):
        async with httpx.AsyncClient(base_url=host + "/api/v1/", timeout=12) as client:
            delay = 1
            market_id = None
            while True:
                api = PublicAPI(client)
                revision = self.revision
                try:
                    if market_id is None:
                        catalog = rows((await api.get("orderBooks")).data, "order_books")
                        market_id = resolve_market(catalog, symbol)
                        market = next(m for m in catalog if m["market_id"] == market_id)
                        self.size_decimals = market.get("supported_size_decimals")
                        self.price_decimals = market.get("supported_price_decimals")
                    await self.listen(api, host, market_id)
                except (
                    DataError,
                    OSError,
                    WebSocketException,
                    ValueError,
                    KeyError,
                    asyncio.TimeoutError,
                ) as exc:
                    self.updated = 0.0
                    self.notice = f"Reconnecting: {exc}"
                    if market_id is not None:
                        try:
                            snapshot = await api.get(
                                "orderBookOrders", market_id=market_id, limit=12
                            )
                            self.book = {
                                side: sorted(
                                    snapshot.data.get(side) or [],
                                    key=lambda row: Decimal(str(row["price"])),
                                    reverse=side == "bids",
                                )[:12]
                                for side in ("asks", "bids")
                            }
                            self.updated = time.monotonic()
                            self.revision += 1
                            self.notice = "REST snapshot · reconnecting WebSocket"
                            await self.history(api, market_id)
                        except DataError:
                            pass
                finally:
                    await api.close()
                delay = 1 if self.revision != revision else min(delay * 2, 10)
                await asyncio.sleep(delay)

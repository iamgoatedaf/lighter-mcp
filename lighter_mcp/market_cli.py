"""Direct public reads and streaming for the shell and interactive terminal."""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path

import httpx
from websockets.asyncio.client import connect

from .analytics import rows
from .config import DEPLOYMENTS, load_config
from .public_api import DataError, PublicAPI


def market_host():
    path = Path(os.getenv("LIGHTER_MCP_CONFIG", "~/.lighter/lighter-mcp/config.toml")).expanduser()
    if path.exists() or os.getenv("LIGHTER_MCP_CONFIG"):
        return load_config(path).host.rstrip("/")
    return os.getenv("LIGHTER_HOST", DEPLOYMENTS["core-mainnet"]).rstrip("/")


async def market_read(
    command, symbol="", *, search="", depth=10, interval="1m", count=None, host=None
):
    host = host or market_host()
    async with httpx.AsyncClient(base_url=host + "/api/v1/", timeout=12) as client:
        api = PublicAPI(client)
        catalog = rows((await api.get("orderBooks")).data, "order_books")
        if command == "markets":
            return {
                "code": 200,
                "markets": [
                    {
                        "symbol": row["symbol"],
                        "market_index": row["market_id"],
                        "market_type": row["market_type"],
                    }
                    for row in catalog
                    if search.upper() in row["symbol"].upper()
                ],
            }
        matches = [
            row
            for row in catalog
            if row["status"] == "active"
            and symbol.upper() in (row["symbol"].upper(), str(row["market_id"]))
        ]
        if len(matches) != 1:
            raise DataError(f"Expected one active market for {symbol}. Check lighter markets.")
        market_id = matches[0]["market_id"]
        if command == "funding":
            rates = rows((await api.get("funding-rates")).data, "funding_rates")
            for rate in rates:
                if rate["market_id"] == market_id and rate["exchange"] == "lighter":
                    return rate
            raise DataError(f"No Lighter funding rate for {symbol}.")
        if command == "stream":
            return await stream_trades(host, market_id, count)
        if not 1 <= depth <= 200:
            raise ValueError("Depth must be between 1 and 200.")
        if command == "orderbook":
            return (await api.get("orderBookOrders", market_id=market_id, limit=depth)).data
        end = int(time.time())
        step = {"1m": 60, "5m": 300, "1h": 3600}[interval]
        book, candles = await asyncio.gather(
            api.get("orderBookOrders", market_id=market_id, limit=depth),
            api.get(
                "candles",
                market_id=market_id,
                resolution=interval,
                start_timestamp=end - 64 * step,
                end_timestamp=end,
                count_back=64,
            ),
        )
        return book.data, sorted(rows(candles.data, "c"), key=lambda row: row["t"])


async def stream_trades(host, market_id, count):
    if count is not None and count < 1:
        raise ValueError("--count must be positive")
    url = host.replace("https://", "wss://").replace("http://", "ws://") + "/stream"
    sent = 0
    async with connect(url, open_timeout=12, close_timeout=2) as socket:
        await socket.send(json.dumps({"type": "subscribe", "channel": f"trade/{market_id}"}))
        async for raw in socket:
            frame = json.loads(raw)
            if frame.get("type") == "ping":
                await socket.send('{"type":"pong"}')
            if frame.get("type") == "error":
                raise DataError(str(frame))
            if frame.get("type") != "update/trade" or frame.get("channel") != f"trade:{market_id}":
                continue
            for row in (frame.get("trades") or []) + (frame.get("liquidation_trades") or []):
                print(json.dumps(row), flush=True)
                sent += 1
                if sent == count:
                    return
    raise DataError("Trade stream disconnected. Restart to resume new trades.")

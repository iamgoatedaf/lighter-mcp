"""Bounded, shared reads of the public Lighter mainnet REST API."""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from .config import DEPLOYMENTS

BASE_URL = DEPLOYMENTS["core-mainnet"] + "/api/v1/"


class DataError(ValueError):
    """An upstream read could not provide usable data."""


class FinancialsUnavailable(DataError):
    """The public stock financials service has no record for this market."""


class PublicAccessUnavailable(DataError):
    """The deployment denied public access to this data source."""


@dataclass
class Snapshot:
    data: dict
    observed_at: str


class PublicAPI:
    def __init__(self, client: httpx.AsyncClient, network: str = "core-mainnet"):
        self.network = network
        self.sources: dict[str, str] = {}
        self.client = client
        self.cache: OrderedDict[tuple, tuple[float, Snapshot]] = OrderedDict()
        self.pending: dict[tuple, asyncio.Task[Snapshot]] = {}
        self.account_slots = asyncio.Semaphore(4)
        self.slots = asyncio.Semaphore(6)

    async def get(self, endpoint: str, **params) -> Snapshot:
        key = (endpoint, tuple(sorted(params.items())))
        cached = self.cache.get(key)
        if cached and cached[0] > time.monotonic():
            self.cache.move_to_end(key)
            return cached[1]
        if key not in self.pending:
            if len(self.pending) >= 64:
                raise DataError("Public API queue is full. Retry shortly.")
            task = asyncio.create_task(self._fetch(key, endpoint, params))
            # A disconnected caller must not cancel another reader's request.
            # Observe completion even if all readers have since disconnected.
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            self.pending[key] = task
        return await asyncio.shield(self.pending[key])

    async def _fetch(self, key: tuple, endpoint: str, params: dict) -> Snapshot:
        try:
            account_read = endpoint == "account"
            account_gate = self.account_slots if account_read else nullcontext()
            async with account_gate, self.slots:
                if endpoint in ("market_stats/all", "spot_market_stats/all"):
                    body = await asyncio.wait_for(self._quotes(endpoint), 12)
                    response = httpx.Response(200, json=body)
                else:
                    url = (
                        DEPLOYMENTS[self.network] + "/api/v2/pnl"
                        if endpoint == "portfolioReturns"
                        else endpoint
                    )
                    response = await self.client.get(url, params=params)
            try:
                body = response.json()
            except ValueError:
                body = None
            code = body.get("code") if isinstance(body, dict) else None
            if response.status_code in (200, 400, 404):
                if endpoint == "account" and code in (21100, 29404):
                    raise DataError(
                        f"No Lighter account was found for {params['value']} on {self.network}."
                    )
                if endpoint == "stockFinancials" and code == 29404:
                    raise FinancialsUnavailable("No listed-stock financials for this market.")
                if (
                    endpoint == "exchangeMetrics"
                    and code == 20001
                    and "invalid period" in str(body.get("message", "")).lower()
                ):
                    raise DataError(
                        f"Lighter does not support period '{params['period']}' for metric '{params['kind']}' on {self.network}."
                    )
                if "cursor" in params and code == 20009:
                    raise DataError(
                        "Invalid pagination cursor. Use next_cursor from the previous page."
                    )
            if response.status_code == 429:
                retry = response.headers.get("Retry-After", "")
                hint = (
                    f" Retry in {retry} seconds." if retry.isascii() and retry.isdecimal() else ""
                )
                raise DataError(
                    f"Lighter rate-limited {endpoint} on {self.network} (HTTP 429).{hint}"
                )
            if response.status_code == 403:
                raise PublicAccessUnavailable(
                    f"Lighter denied public access to {endpoint} on {self.network} (HTTP 403)."
                )
            if response.status_code != 200:
                raise DataError(f"Lighter {endpoint} returned HTTP {response.status_code}.")
            if not isinstance(body, dict) or not (
                code == 200 or (endpoint == "boExecuteStats" and code is None and "rounds" in body)
            ):
                raise DataError(f"Lighter {endpoint} returned an unsuccessful response.")
            snapshot = Snapshot(body, datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
            self.sources[endpoint] = snapshot.observed_at
            ttl = 60 if endpoint in ("pnlLeaderboard", "account") else 20
            self.cache[key] = (time.monotonic() + ttl, snapshot)
            self.cache.move_to_end(key)
            if len(self.cache) > 256:
                self.cache.popitem(last=False)
            return snapshot
        except (httpx.RequestError, WebSocketException, OSError, asyncio.TimeoutError) as exc:
            raise DataError(f"Lighter {endpoint} is unavailable ({type(exc).__name__}).") from exc
        finally:
            self.pending.pop(key, None)

    async def _quotes(self, channel: str) -> dict:
        url = DEPLOYMENTS[self.network].replace("https://", "wss://") + "/stream"
        async with connect(url, max_size=8_000_000, open_timeout=6, close_timeout=1) as socket:
            await socket.send(json.dumps({"type": "subscribe", "channel": channel}))
            async for raw in socket:
                msg = json.loads(raw)
                if msg.get("type") == "ping":
                    await socket.send('{"type":"pong"}')
                if msg.get("channel") == channel.replace("/", ":") and msg.get(
                    "type", ""
                ).startswith("subscribed/"):
                    return {
                        "code": 200,
                        "markets": list(msg[channel.split("/")[0]].values()),
                        "timestamp": msg.get("timestamp"),
                    }
            raise DataError("Lighter closed the market snapshot stream.")

    async def close(self) -> None:
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

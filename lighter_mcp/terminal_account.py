"""Normalize paper and live account snapshots for the terminal."""

from __future__ import annotations

import asyncio
import math
import time


def numeric(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def positions(payload):
    accounts = payload if isinstance(payload, list) else [payload]
    output = []
    for account in accounts:
        for pos in account["positions"]:
            qty = numeric(pos.get("size", pos.get("position")))
            if not qty:
                continue
            row = dict(pos)
            row["size"] = abs(qty)
            row["side"] = pos.get("side") or {1: "long", -1: "short"}.get(pos.get("sign"), "—")
            row["account_index"] = account.get("account_index")
            output.append(row)
    return output


def pnl(row, active_symbol, midpoint):
    entry = numeric(row.get("avg_entry_price"))
    if (
        midpoint is not None
        and row.get("symbol") == active_symbol
        and entry
        and row["side"] in ("short", "long")
    ):
        direction = -1 if row["side"] == "short" else 1
        return direction * row["size"] * (midpoint - entry), True
    return numeric(row.get("unrealized_pnl")), False


class AccountView:
    def __init__(self):
        self.rows = []
        self.leverages = {}
        self.modes = {}
        self.message = "Loading account…"
        self.updated = 0.0
        self.refresh = asyncio.Event()

    async def watch(self, call, live):
        while True:
            self.refresh.clear()
            try:
                payload = await call("positions") if live else await call("paper", "portfolio")
                if isinstance(payload, dict) and "error" in payload:
                    raise ValueError(payload["error"])
                new_rows = positions(payload)
                if live:
                    lev, modes = {}, {}
                    for account in payload:
                        for p in account["positions"]:
                            fraction = numeric(p.get("initial_margin_fraction"))
                            if fraction and fraction > 0:
                                lev[p["symbol"]] = 100 / fraction
                            modes[p["symbol"]] = {0: "cross", 1: "isolated"}.get(
                                p.get("margin_mode")
                            )
                else:
                    lev, modes = payload.get("leverage", {}), {}
                self.rows, self.leverages, self.modes = new_rows, lev, modes
                self.updated = time.monotonic()
                self.message = (
                    "Initialize your paper account [I]"
                    if isinstance(payload, dict) and payload.get("initialized") is False
                    else "Some marks are stale"
                    if isinstance(payload, dict) and payload.get("warnings")
                    else ""
                )
            except Exception as exc:
                self.message = f"Account update failed: {exc}"
            try:
                await asyncio.wait_for(self.refresh.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass

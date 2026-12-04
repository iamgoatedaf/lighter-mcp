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


def money(value):
    return "—" if value is None else f"{value:,.2f}"


def liquidation_message(payload):
    event = payload.get("last_liquidation")
    if event:
        return f"Last paper liquidation: {event['size']:.10g} {event['symbol']} at {event['price']:,.6f}".rstrip(
            "0"
        ).rstrip(".")
    return ""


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
        self.available = None
        self.equity = None
        self.liquidation = ""
        self.rows = []
        self.leverages = {}
        self.modes = {}
        self.message = "Loading account…"
        self.updated = 0.0
        self.refresh = asyncio.Event()

    def apply(self, payload, live):
        if isinstance(payload, dict) and "error" in payload:
            raise ValueError(payload["error"])
        if live:
            accounts = payload.get("accounts") or []
            if len(accounts) != 1:
                raise ValueError("Cannot identify the configured trading account.")
            snapshot = dict(accounts[0], account_index=accounts[0]["index"])
            equity = numeric(snapshot.get("total_asset_value"))
            lev, modes = {}, {}
            for pos in snapshot["positions"]:
                fraction = numeric(pos.get("initial_margin_fraction"))
                if fraction and fraction > 0:
                    lev[pos["symbol"]] = 100 / fraction
                modes[pos["symbol"]] = {0: "cross", 1: "isolated"}.get(pos.get("margin_mode"))
        else:
            snapshot = payload
            equity = numeric(snapshot.get("equity"))
            lev, modes = snapshot.get("leverage", {}), {}
        new_rows = positions(snapshot)
        self.available = numeric(snapshot.get("available_balance"))
        self.equity = equity
        self.liquidation = (
            liquidation_message(snapshot) if snapshot.get("last_trade_was_liquidation") else ""
        )
        self.rows, self.leverages, self.modes = new_rows, lev, modes
        self.updated = time.monotonic()
        self.message = (
            "Initialize your paper account [I]"
            if isinstance(payload, dict) and payload.get("initialized") is False
            else "Some marks are stale"
            if isinstance(payload, dict) and payload.get("warnings")
            else ""
        )

    async def watch(self, call, live):
        while True:
            self.refresh.clear()
            started = time.monotonic()
            try:
                payload = (
                    await call("call", "lighter_account_info", '{"input":{}}')
                    if live
                    else await call("paper", "portfolio")
                )
                if started >= self.updated:
                    self.apply(payload, live)
            except Exception as exc:
                if started >= self.updated:
                    self.available = self.equity = None
                    self.message = f"Account update failed: {exc}"
            try:
                await asyncio.wait_for(self.refresh.wait(), timeout=10)
            except asyncio.TimeoutError:
                pass

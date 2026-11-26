"""Read-only account and execution workflows."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from .config import DEPLOYMENTS
from .schemas import OrderStatusInput, QuoteInput, SnapshotInput


def decimal_value(raw):
    value = Decimal(str(raw))
    if not value.is_finite() or value < 0:
        raise ValueError("invalid exchange amount")
    return value


def summarize_order(result, index):
    if "error" in result:
        return result
    row = result.get("order")
    if row is None:
        return {
            "client_order_index": index,
            "status": "unobserved",
            "next_cursor": result.get("next_cursor"),
        }
    base = decimal_value(row["filled_base_amount"])
    quote = decimal_value(row["filled_quote_amount"])
    return {
        "client_order_index": index,
        "market_index": row["market_index"],
        "account_index": row["owner_account_index"],
        "status": row["status"],
        "filled_base_amount": str(base),
        "filled_quote_amount": str(quote),
        "average_fill_price": str(quote / base) if base else None,
        "remaining_base_amount": row["remaining_base_amount"],
        "updated_at": row.get("updated_at"),
    }


def book_quote(book, inputs):
    rows = book["asks" if inputs.side == "buy" else "bids"]
    levels = [
        (decimal_value(row["price"]), decimal_value(row["remaining_base_amount"])) for row in rows
    ]
    if any(price <= 0 for price, _ in levels):
        raise ValueError("invalid book price")
    levels = sorted(((p, q) for p, q in levels if q), reverse=inputs.side == "sell")
    requested = Decimal(str(inputs.amount))
    remaining, cost = requested, Decimal(0)
    for price, size in levels:
        take = min(size, remaining)
        cost += take * price
        remaining -= take
        if remaining == 0:
            break
    filled = requested - remaining
    avg = cost / filled if filled else None
    best = levels[0][0] if levels else None
    slip = abs(avg / best - 1) * 10000 if avg else None
    return {
        "symbol": inputs.symbol,
        "side": inputs.side,
        "requested_amount": str(requested),
        "covered_amount": str(filled),
        "uncovered_amount": str(remaining),
        "complete": remaining == 0,
        "best_price": str(best) if best else None,
        "average_price": str(avg) if avg else None,
        "slippage_bps": str(slip) if slip is not None else None,
        "quote_notional": str(cost),
    }


def register_workflows(app, ctx):
    def profile_for(name):
        if name is None:
            return None
        if name not in ctx.config.profiles:
            raise ValueError(f"Unknown account profile: {name}")
        return ctx.config.profiles[name]

    def auth_available(profile):
        return profile is None or bool(
            profile.private_key_env and os.getenv(profile.private_key_env)
        )

    @app.tool(
        name="lighter_order_status",
        description="Look up an order by client_order_index in open orders and paginated history. Pass next_cursor to continue an unfinished search.",
    )
    async def order_status(input: OrderStatusInput) -> dict:
        try:
            profile = profile_for(input.profile)
            if not auth_available(profile):
                return {"error": "Profile requires read credentials for order lookup"}
            args = ["lookup", "--index", str(input.client_order_index)]
            if input.symbol:
                args.extend(["--symbol", input.symbol])
            if input.cursor:
                args.extend(["--cursor", input.cursor])
            result = await ctx.run_kit(
                tool="lighter_order_status", script="orders_read.py", args=args, profile=profile
            )
            summary = summarize_order(result, input.client_order_index)
            if "account_index" in summary:
                host = DEPLOYMENTS[profile.deployment] if profile else ctx.config.host
                ctx.safety.confirm_observed_order(
                    host, summary["account_index"], input.client_order_index
                )
            return summary
        except (KeyError, TypeError, InvalidOperation, ValueError) as exc:
            return {"error": f"Order lookup failed: {exc}"}

    @app.tool(
        name="lighter_account_snapshot",
        description="Get equity, available balance, open positions and all-market orders for the active account or named Core/RH profiles.",
    )
    async def snapshot(input: SnapshotInput) -> dict:
        snapshots = []
        for name in dict.fromkeys(input.profiles or [None]):
            try:
                profile = profile_for(name)
            except ValueError as exc:
                return {"error": str(exc)}
            host = DEPLOYMENTS[profile.deployment] if profile else ctx.config.host
            deployment = next(
                (k for k, v in DEPLOYMENTS.items() if v == host.rstrip("/")), "custom"
            )
            entry = {"profile": name, "deployment": deployment, "host": host}
            snapshots.append(entry)
            result = await ctx.run_kit(
                tool="lighter_account_snapshot",
                script="query.py",
                args=["account", "info"],
                profile=profile,
            )
            accounts = result.get("accounts", [])
            if len(accounts) != 1:
                entry["error"] = result.get("error", "Account unavailable")
                continue
            account = accounts[0]
            entry.update(
                account_index=account["index"],
                equity=account.get("total_asset_value"),
                free_collateral=account.get("available_balance"),
                positions=account["positions"],
            )
            if not auth_available(profile):
                entry.update(open_orders=None, orders_error="Profile has no read credentials")
                continue
            orders = await ctx.run_kit(
                tool="lighter_account_snapshot",
                script="orders_read.py",
                args=["open"],
                profile=profile,
                account_index=account["index"],
            )
            entry["open_orders"] = orders.get("orders")
            if entry["open_orders"] is None:
                entry["orders_error"] = orders.get("error", "Open orders unavailable")
        return {"accounts": snapshots}

    @app.tool(
        name="lighter_market_quote",
        description="Estimate execution from visible depth: covered size, VWAP, slippage from best price and estimated taker fee. Read-only.",
    )
    async def quote(input: QuoteInput) -> dict:
        book = await ctx.run_kit(
            tool="lighter_market_quote",
            script="query.py",
            args=["market", "book", input.symbol, "--limit", str(input.depth)],
        )
        received = datetime.now(timezone.utc).isoformat()
        if "error" in book:
            return book
        try:
            result = book_quote(book, input)
        except (KeyError, ValueError, TypeError, InvalidOperation) as exc:
            return {"error": f"Invalid order book: {exc}"}
        rate = input.taker_fee_bps
        source = "supplied_effective_rate" if rate is not None else None
        if rate is None:
            limits = await ctx.run_kit(
                tool="lighter_market_quote", script="query.py", args=["account", "limits"]
            )
            ticks = limits.get("current_taker_fee_tick")
            if type(ticks) is int and ticks >= 0:
                rate = Decimal(ticks) / 100
                source = "account_tier_estimate"
        fee = (
            Decimal(result["quote_notional"]) * Decimal(str(rate)) / 10000
            if rate is not None
            else None
        )
        return {
            **result,
            "book_received_at": received,
            "host": ctx.config.host,
            "taker_fee_bps": str(rate) if rate is not None else None,
            "estimated_fee_quote": str(fee) if fee is not None else None,
            "fee_source": source,
        }

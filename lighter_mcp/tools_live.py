"""Live trading MCP tools.

Each write tool runs through:
    1. ``Safety`` validation (mode, allowlist, leverage cap, notional caps).
    2. Optional two-step confirmation via ``ConfirmationStore``.
    3. ``KitRunner`` invocation of ``trade.py``.
    4. ``AuditLog`` envelope including the canonical args and confirmation id.

A failed gate or a missing confirmation always returns a structured payload
(no exceptions cross the MCP boundary) so the caller can render the preview
to the user and re-issue the call with the token.
"""

from __future__ import annotations

import secrets
from typing import TYPE_CHECKING, Any

from .confirmations import ConfirmationError
from .price_watcher import market_prices
from .runner import RunnerError
from .safety import SafetyError
from .schemas import (
    AdjustMarginInput,
    CancelAllInput,
    CancelOrderInput,
    CloseAllInput,
    LimitOrderInput,
    MarketOrderInput,
    ModifyOrderInput,
    SetLeverageInput,
)

if TYPE_CHECKING:  # pragma: no cover
    from mcp.server.fastmcp import FastMCP

    from .server import ServerContext


def _safety_envelope(error: SafetyError) -> dict[str, Any]:
    return {"ok": False, "error": str(error), "category": "safety"}


def _confirmation_envelope(error: ConfirmationError) -> dict[str, Any]:
    return {"ok": False, "error": str(error), "category": "confirmation"}


async def _estimate_notional_usd(
    ctx: ServerContext, *, symbol: str, amount: float, price_hint: float | None
) -> float | None:
    """Best-effort notional estimate for risk gates.

    Uses ``price_hint`` when provided (e.g. limit orders). Otherwise queries
    market_stats to grab a recent price. Returns ``None`` if no price is
    available; callers must decide whether that's a hard block or a soft skip.
    """
    if price_hint is not None:
        return abs(amount * price_hint)
    try:
        result = await ctx.runner.run("query.py", ["market", "stats", "--symbol", symbol])
    except RunnerError:
        return None
    price = market_prices(result.data).get(symbol)
    return amount * price if price is not None else None


def register_live_tools(app: FastMCP, ctx: ServerContext) -> None:
    safety = ctx.safety
    require_confirmation = ctx.config.live.require_confirmation

    async def submit(tool: str, args: list[str], notional: float, plan: dict) -> dict:
        symbol = plan["symbol"]
        modifying = args[1] == "modify"
        if modifying:
            index = plan["order_index"]
        else:
            index = secrets.randbelow(2**47 - 1) + 1
            args.extend(["--client_order_index", str(index)])
        try:
            target = plan if "account_index" in plan else await ctx.trade_target()
        except ConfirmationError as exc:
            return _confirmation_envelope(exc)
        account = target["account_index"]
        details = {
            "tool": tool,
            "symbol": symbol,
            "client_order_index": index,
            "host": ctx.config.host,
            "account_index": account,
        }
        try:
            key = safety.reserve_order(notional, details)
        except SafetyError as exc:
            return _safety_envelope(exc)
        result = await ctx.run_kit(tool=tool, script="trade.py", args=args, account_index=account)
        if (
            isinstance(result, dict)
            and result.get("status") == "submitted"
            and "error" not in result
        ):
            safety.settle_order(key)
            return result if modifying else {**result, "client_order_index": index}
        if isinstance(result, dict) and result.get("not_started"):
            safety.settle_order(key, release=True)
            return result
        # A timeout or malformed reply may follow a successful submission.
        # Keep the reservation and query the exchange using the preassigned ID.
        lookup = await ctx.run_kit(
            tool="lighter_order_status",
            script="orders_read.py",
            args=["lookup", "--symbol", symbol, "--index", str(index)],
            account_index=account,
        )
        found = isinstance(lookup, dict) and isinstance(lookup.get("order"), dict)
        if found and not modifying:
            safety.settle_order(key)
        return {
            **details,
            "submission_status": "observed" if found and not modifying else "unknown",
            "submission_error": result,
            "exchange_observation": lookup,
            "retry_safe": False,
        }

    # ------------------------------------------------------------------
    # order limit
    # ------------------------------------------------------------------
    @app.tool(
        name="lighter_live_limit_order",
        description=(
            "Place a live limit order on Lighter. First call returns a preview "
            "and confirmation_id; second call (with the same args plus the id) "
            "executes."
        ),
    )
    async def lighter_live_limit_order(input: LimitOrderInput) -> Any:
        try:
            safety.require_live_enabled()
            safety.check_symbol_allowed(input.symbol)
            notional = abs(input.amount * input.price)
            safety.check_order_notional(notional)
            safety.check_daily_room(notional)
        except SafetyError as exc:
            return _safety_envelope(exc)

        plan = {
            "action": "place_limit_order",
            "symbol": input.symbol,
            "side": input.side,
            "amount": input.amount,
            "price": input.price,
            "estimated_notional_usd": notional,
            "reduce_only": input.reduce_only,
            "post_only": input.post_only,
        }
        try:
            preview = await ctx.confirm_plan(
                "lighter_live_limit_order", input, plan, required=require_confirmation
            )
        except ConfirmationError as exc:
            return _confirmation_envelope(exc)
        if preview is not None:
            return preview

        argv = [
            "order",
            "limit",
            input.symbol,
            "--side",
            input.side,
            "--amount",
            str(input.amount),
            "--price",
            str(input.price),
        ]
        if input.reduce_only:
            argv.append("--reduce_only")
        if input.post_only:
            argv.append("--post_only")
        return await submit("lighter_live_limit_order", argv, notional, plan)

    # ------------------------------------------------------------------
    # order market
    # ------------------------------------------------------------------
    @app.tool(
        name="lighter_live_market_order",
        description=(
            "Place a live market order with a slippage budget. Two-step "
            "confirmation when require_confirmation=true."
        ),
    )
    async def lighter_live_market_order(input: MarketOrderInput) -> Any:
        try:
            safety.require_live_enabled()
            safety.check_symbol_allowed(input.symbol)
        except SafetyError as exc:
            return _safety_envelope(exc)

        notional = await _estimate_notional_usd(
            ctx, symbol=input.symbol, amount=input.amount, price_hint=None
        )
        if notional is None:
            return {
                "ok": False,
                "category": "safety",
                "error": (
                    "Cannot estimate notional for market order: price feed unavailable. "
                    "Refusing to place order without a notional check (fail-closed)."
                ),
            }
        try:
            safety.check_order_notional(notional)
            safety.check_daily_room(notional)
        except SafetyError as exc:
            return _safety_envelope(exc)

        plan = {
            "action": "place_market_order",
            "symbol": input.symbol,
            "side": input.side,
            "amount": input.amount,
            "slippage": input.slippage if input.slippage is not None else 0.01,
            "estimated_notional_usd": notional,
        }
        try:
            preview = await ctx.confirm_plan(
                "lighter_live_market_order", input, plan, required=require_confirmation
            )
        except ConfirmationError as exc:
            return _confirmation_envelope(exc)
        if preview is not None:
            return preview

        argv = [
            "order",
            "market",
            input.symbol,
            "--side",
            input.side,
            "--amount",
            str(input.amount),
        ]
        if input.slippage is not None:
            argv += ["--slippage", str(input.slippage)]
        return await submit("lighter_live_market_order", argv, notional, plan)

    # ------------------------------------------------------------------
    # order modify
    # ------------------------------------------------------------------
    @app.tool(
        name="lighter_live_modify_order",
        description="Modify an open order's price and/or amount. Confirmation required.",
    )
    async def lighter_live_modify_order(input: ModifyOrderInput) -> Any:
        # We can't know the previous order's notional without an extra round-trip
        # to the kit, so we treat the *new* notional as fully fresh exposure for
        # both per-order and daily caps. This may double-count vs the original
        # order but it's the conservative (fail-closed) default. The day's
        # rolling cap therefore correctly limits how much ammo a modify can add.
        try:
            safety.require_live_enabled()
            safety.check_symbol_allowed(input.symbol)
            notional = abs(input.amount * input.price)
            safety.check_order_notional(notional)
            safety.check_daily_room(notional)
        except SafetyError as exc:
            return _safety_envelope(exc)

        plan = {
            "action": "modify_order",
            "symbol": input.symbol,
            "order_index": input.order_index,
            "new_price": input.price,
            "new_amount": input.amount,
            "estimated_notional_usd": notional,
        }
        try:
            preview = await ctx.confirm_plan(
                "lighter_live_modify_order", input, plan, required=require_confirmation
            )
        except ConfirmationError as exc:
            return _confirmation_envelope(exc)
        if preview is not None:
            return preview

        return await submit(
            "lighter_live_modify_order",
            [
                "order",
                "modify",
                input.symbol,
                "--order_index",
                str(input.order_index),
                "--price",
                str(input.price),
                "--amount",
                str(input.amount),
            ],
            notional,
            plan,
        )

    # ------------------------------------------------------------------
    # order cancel (single)
    # ------------------------------------------------------------------
    @app.tool(
        name="lighter_live_cancel_order",
        description="Cancel a single open order. Low-risk; no confirmation required.",
    )
    async def lighter_live_cancel_order(input: CancelOrderInput) -> Any:
        try:
            safety.require_live_enabled()
            safety.check_symbol_allowed(input.symbol)
        except SafetyError as exc:
            return _safety_envelope(exc)
        return await ctx.run_kit(
            tool="lighter_live_cancel_order",
            script="trade.py",
            args=[
                "order",
                "cancel",
                input.symbol,
                "--order_index",
                str(input.order_index),
            ],
        )

    # ------------------------------------------------------------------
    # order cancel_all
    # ------------------------------------------------------------------
    @app.tool(
        name="lighter_live_cancel_all",
        description="Cancel every open order across all markets. Confirmation required.",
    )
    async def lighter_live_cancel_all(input: CancelAllInput) -> Any:
        try:
            safety.require_live_enabled()
        except SafetyError as exc:
            return _safety_envelope(exc)

        plan = {
            "action": "cancel_all_orders",
            "scope": "all markets",
            "warning": "TP/SL bracket orders will also be cancelled.",
        }
        try:
            preview = await ctx.confirm_plan(
                "lighter_live_cancel_all", input, plan, required=require_confirmation
            )
        except ConfirmationError as exc:
            return _confirmation_envelope(exc)
        if preview is not None:
            return preview

        return await ctx.run_kit(
            tool="lighter_live_cancel_all",
            script="trade.py",
            args=["order", "cancel_all"],
            account_index=plan.get("account_index"),
        )

    # ------------------------------------------------------------------
    # order close_all (uses kit's --preview for the plan body)
    # ------------------------------------------------------------------
    @app.tool(
        name="lighter_live_close_all",
        description=(
            "Flatten every open position via reduce-only market orders. ALWAYS "
            "previewed first using the kit's own --preview path. Confirmation "
            "required to execute."
        ),
    )
    async def lighter_live_close_all(input: CloseAllInput) -> Any:
        try:
            safety.require_live_enabled()
        except SafetyError as exc:
            return _safety_envelope(exc)

        preview_argv = ["order", "close_all", "--preview"]
        if input.slippage is not None:
            preview_argv += ["--slippage", str(input.slippage)]
        if input.with_cancel_all:
            preview_argv.append("--with_cancel_all")
        try:
            target = await ctx.trade_target()
        except ConfirmationError as exc:
            return _confirmation_envelope(exc)
        kit_preview = await ctx.run_kit(
            tool="lighter_live_close_all_preview",
            script="trade.py",
            args=preview_argv,
            account_index=target["account_index"],
        )
        if (
            not isinstance(kit_preview, dict)
            or kit_preview.get("preview") is not True
            or not isinstance(kit_preview.get("would_close"), list)
        ):
            return {"error": "Kit close-all preview unavailable", "details": kit_preview}

        plan = {
            "action": "close_all_positions",
            "with_cancel_all": input.with_cancel_all,
            "slippage": input.slippage if input.slippage is not None else 0.01,
            "kit_preview": kit_preview,
            **target,
        }
        try:
            preview = await ctx.confirm_plan("lighter_live_close_all", input, plan)
        except ConfirmationError as exc:
            return _confirmation_envelope(exc)
        if preview is not None:
            return preview

        argv = ["order", "close_all"]
        if input.slippage is not None:
            argv += ["--slippage", str(input.slippage)]
        if input.with_cancel_all:
            argv.append("--with_cancel_all")
        return await ctx.run_kit(
            tool="lighter_live_close_all",
            script="trade.py",
            args=argv,
            account_index=plan.get("account_index"),
        )

    # ------------------------------------------------------------------
    # position leverage
    # ------------------------------------------------------------------
    @app.tool(
        name="lighter_live_set_leverage",
        description="Set leverage for a perp market. Confirmation required.",
    )
    async def lighter_live_set_leverage(input: SetLeverageInput) -> Any:
        try:
            safety.require_live_enabled()
            safety.check_symbol_allowed(input.symbol)
            safety.check_leverage(input.leverage)
        except SafetyError as exc:
            return _safety_envelope(exc)

        plan = {
            "action": "set_leverage",
            "symbol": input.symbol,
            "leverage": input.leverage,
            "margin_mode": input.margin_mode or "cross",
        }
        try:
            preview = await ctx.confirm_plan(
                "lighter_live_set_leverage", input, plan, required=require_confirmation
            )
        except ConfirmationError as exc:
            return _confirmation_envelope(exc)
        if preview is not None:
            return preview

        argv = [
            "position",
            "leverage",
            input.symbol,
            "--leverage",
            str(input.leverage),
        ]
        if input.margin_mode:
            argv += ["--margin_mode", input.margin_mode]
        return await ctx.run_kit(
            tool="lighter_live_set_leverage",
            script="trade.py",
            args=argv,
            account_index=plan.get("account_index"),
        )

    # ------------------------------------------------------------------
    # position margin
    # ------------------------------------------------------------------
    @app.tool(
        name="lighter_live_adjust_margin",
        description=(
            "Add or remove isolated margin collateral for a perp market. Confirmation required."
        ),
    )
    async def lighter_live_adjust_margin(input: AdjustMarginInput) -> Any:
        try:
            safety.require_live_enabled()
            safety.check_symbol_allowed(input.symbol)
        except SafetyError as exc:
            return _safety_envelope(exc)

        plan = {
            "action": "adjust_margin",
            "symbol": input.symbol,
            "amount": input.amount,
            "direction": input.direction,
        }
        try:
            preview = await ctx.confirm_plan(
                "lighter_live_adjust_margin", input, plan, required=require_confirmation
            )
        except ConfirmationError as exc:
            return _confirmation_envelope(exc)
        if preview is not None:
            return preview

        return await ctx.run_kit(
            tool="lighter_live_adjust_margin",
            account_index=plan.get("account_index"),
            script="trade.py",
            args=[
                "position",
                "margin",
                input.symbol,
                "--amount",
                str(input.amount),
                "--direction",
                input.direction,
            ],
        )

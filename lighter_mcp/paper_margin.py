"""Extra paper account operations executed by the pinned Agent Kit interpreter."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path


def portfolio(client, failures):
    account = client.account
    health = client.get_health()
    last_trade = account.trades[-1] if account.trades else None
    last_liquidation = None
    event = next((trade for trade in reversed(account.trades) if trade.is_liquidation), None)
    if event:
        last_liquidation = {
            "symbol": client.market_configs[event.market_id].symbol,
            "size": event.size,
            "price": event.price,
        }
    return {
        "initialized": True,
        "equity": health.total_account_value,
        "available_balance": max(0, health.total_account_value - health.initial_margin_requirement),
        "last_liquidation": last_liquidation,
        "last_trade_was_liquidation": bool(last_trade and last_trade.is_liquidation),
        "leverage": {
            c.symbol: 10000 / c.default_initial_margin_fraction
            for c in client.market_configs.values()
            if c.default_initial_margin_fraction
        },
        "positions": [
            {
                "symbol": client.market_configs[mid].symbol,
                "side": "long" if pos.size > 0 else "short",
                "size": abs(pos.size),
                "avg_entry_price": pos.avg_entry_price,
                "mark_price": pos.mark_price,
                "unrealized_pnl": pos.unrealized_pnl,
            }
            for mid, pos in account.positions.items()
            if pos.size
        ],
        "warnings": failures,
    }


async def place_order(client, market_id, args, kit):
    from lighter.paper_client.accounting import apply_fill
    from lighter.paper_client.matching import simulate_match, validate_order
    from lighter.paper_client.risk import compute_health

    cfg = client.market_configs[market_id]
    normalized = kit.normalize_side(args.side, "perp")
    side = kit.PaperOrderSide.BUY if normalized in ("buy", "long") else kit.PaperOrderSide.SELL
    request = kit.PaperOrderRequest(
        market_id=market_id,
        side=side,
        base_amount=args.amount,
        price=args.price or 0,
        order_type=kit.PaperOrderType.MARKET if args.action == "market" else kit.PaperOrderType.IOC,
    )
    validate_order(request, cfg)
    book = client.order_books[market_id]
    fills, _ = simulate_match(request, list(book.asks), list(book.bids), cfg)
    # Price the executable part against the same snapshot the order will use.
    # The runner holds the paper account lock until the kit persists the result.
    projected = client.get_account()
    before = projected.positions.get(market_id)
    old_size = before.size if before else 0
    for fill in fills:
        apply_fill(projected, market_id, side, fill.size, fill.price, fill.fee)
    after = projected.positions.get(market_id)
    new_size = after.size if after else 0
    if abs(new_size) > abs(old_size) or old_size * new_size < 0:
        health = compute_health(projected, client._get_mark_prices(), client.market_configs)
        if health.total_account_value < health.initial_margin_requirement:
            return {
                "status": "rejected",
                "error": f"Insufficient paper margin. Required {health.initial_margin_requirement:,.2f} USDC. "
                f"equity after estimated fills and fees {health.total_account_value:,.2f} USDC.",
            }

    trades_before = len(client.account.trades)
    result = await client.create_paper_order(request)
    pos = client.get_position(market_id)
    response = {
        "status": "ok",
        "symbol": cfg.symbol,
        "market_id": market_id,
        "side": normalized,
        "order_type": args.action,
        "filled_size": result.filled_size,
        "avg_price": result.avg_price,
        "total_fee": result.total_fee,
        "quote_amount": result.quote_amount,
        "unfilled": result.unfilled,
        "liquidated": kit._liquidated_requested_market(client, market_id, trades_before),
        "fills_count": len(result.fills),
        "position_size": pos.size if pos else 0,
        "portfolio": portfolio(client, {}),
    }
    if args.action == "ioc":
        response["limit_price"] = args.price
    return response


async def run(args):
    sys.path.insert(0, str(Path.cwd() / "scripts"))
    import paper

    if args.action in ("market", "ioc"):

        async def order(client, market_id):
            return await place_order(client, market_id, args, paper)

        _, _, result = await paper._run_with_paper_market(args.symbol, order)
        return result

    if args.action == "portfolio":
        if not paper._state_path().exists():
            return {"initialized": False, "positions": [], "leverage": {}}

        async def read(client):
            return portfolio(client, {})

        _, _, _, result, failures = await paper._run_read(read)
        result["warnings"] = failures
        return result

    async def apply(client, market_id):
        cfg = client.market_configs[market_id]
        if not 1 <= args.leverage <= 100 or args.leverage * cfg.min_initial_margin_fraction > 10000:
            raise ValueError("Leverage exceeds the market limit")
        fraction = (10000 + args.leverage - 1) // args.leverage
        client.market_configs[market_id] = replace(cfg, default_initial_margin_fraction=fraction)
        health = client.get_health()
        if health.initial_margin_requirement > health.total_account_value:
            raise ValueError("Insufficient paper equity for this margin requirement")
        return {"symbol": cfg.symbol, "leverage": 10000 / fraction, "status": "applied"}

    _, _, result = await paper._run_with_paper_market(args.symbol, apply)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("portfolio")
    for kind in ("market", "ioc"):
        order = sub.add_parser(kind)
        order.add_argument("symbol")
        order.add_argument("--side", required=True, choices=("buy", "sell", "long", "short"))
        order.add_argument("--amount", type=float, required=True)
        order.add_argument("--price", type=float, required=kind == "ioc")
    lev = sub.add_parser("leverage")
    lev.add_argument("symbol")
    lev.add_argument("leverage", type=int)
    try:
        print(json.dumps(asyncio.run(run(parser.parse_args()))))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}))
        sys.exit(1)

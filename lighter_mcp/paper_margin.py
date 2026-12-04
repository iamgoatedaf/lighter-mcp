"""Extra paper account operations executed by the pinned Agent Kit interpreter."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path


async def run(args):
    sys.path.insert(0, str(Path.cwd() / "scripts"))
    import paper

    if args.action == "portfolio":
        if not paper._state_path().exists():
            return {"initialized": False, "positions": [], "leverage": {}}

        async def read(client):
            return client.get_account()

        _, _, client, account, failures = await paper._run_read(read)
        return {
            "initialized": True,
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
    lev = sub.add_parser("leverage")
    lev.add_argument("symbol")
    lev.add_argument("leverage", type=int)
    try:
        print(json.dumps(asyncio.run(run(parser.parse_args()))))
    except Exception as exc:
        print(json.dumps({"error": str(exc)}))
        sys.exit(1)

"""Read-only SDK queries missing from the Kit CLI. Run with the Kit interpreter."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path


async def read(args):
    sys.path.insert(0, str(Path.cwd() / "scripts"))
    import query

    sdk = query._load_sdk()
    host = os.environ["LIGHTER_HOST"]
    async with sdk.ApiClient(configuration=sdk.Configuration(host=host)) as client:
        api = sdk.OrderApi(client)
        if args.action == "asset-price":
            result = await api.asset_details()
            for asset in result.asset_details:
                if asset.symbol.upper() == args.symbol:
                    return {"symbol": asset.symbol, "index_price": asset.index_price}
            return {"error": "asset price unavailable"}

        auth = await query.get_auth_token(host)
        params = {"account_index": query.require_self_account_index(), "authorization": auth}
        if args.symbol:
            market, _, _ = await query.resolve_symbol(args.symbol, host, client)
            params["market_id"] = market
        if args.action == "open":
            return (await api.account_active_orders(**params)).to_dict()

        if not args.cursor:
            active = await api.account_active_orders(**params)
            for order in active.orders:
                if order.client_order_index == args.index:
                    return {"order": order.to_dict()}
        cursor = args.cursor
        for _ in range(5):
            page = await api.account_inactive_orders(**params, limit=100, cursor=cursor)
            for order in page.orders:
                if order.client_order_index == args.index:
                    return {"order": order.to_dict()}
            cursor = page.next_cursor
            if not cursor:
                break
        return {"order": None, "next_cursor": cursor}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("open", "lookup", "asset-price"))
    parser.add_argument("--symbol")
    parser.add_argument("--index", type=int)
    parser.add_argument("--cursor")
    try:
        print(json.dumps(asyncio.run(read(parser.parse_args()))))
    except Exception as exc:
        # SDK exceptions can contain HTTP headers. Return only the error type/status.
        print(
            json.dumps(
                {"error": f"SDK read failed ({type(exc).__name__}, {getattr(exc, 'status', None)})"}
            )
        )
        sys.exit(1)

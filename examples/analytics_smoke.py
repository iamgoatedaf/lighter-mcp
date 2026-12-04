"""Exercise public analytics and its MCP catalog via Streamable HTTP."""

import argparse
import asyncio
import json

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def main(url):
    async with (
        streamable_http_client(url) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        tools = await session.list_tools()
        print([tool.name for tool in tools.tools])

        prompts = await session.list_prompts()
        print([prompt.name for prompt in prompts.prompts])

        async def call(name, **args):
            result = await session.call_tool(name, args)
            if result.isError:
                raise RuntimeError(result.content)
            return result.structuredContent

        screen = await call("market_screener", limit=3)
        print("Top perpetuals by volume:", [row["symbol"] for row in screen["markets"]])
        print("Index coverage:", (await call("data_freshness"))["index"])
        market = await call("market_overview", symbol="BTC")
        events = await call("recent_liquidations", limit=3)
        group = await call("top_trader_positioning", symbol="BTC", window="30d", limit=25)
        print(
            json.dumps(
                {
                    "mark": market["mark_price"],
                    "funding_pct_8h": market["funding_rate_pct_8h_equivalent"],
                    "observed_at": market["observed_at"]["market"],
                    "liquidation_events": len(events["events"]),
                    "cohort": {
                        k: v for k, v in group.items() if k != "nearest_estimated_liquidations"
                    },
                },
                indent=2,
            )
        )
        if not group["checked_addresses"]:
            raise RuntimeError("No addresses could be checked.")
        if events["events"]:
            account = str(events["events"][0]["ask_account_id"])
            wallet = await call("account_positions", account=account)
            print("Account lookup:", [a["account_index"] for a in wallet["accounts"]])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8792/mcp")
    asyncio.run(main(parser.parse_args().url))

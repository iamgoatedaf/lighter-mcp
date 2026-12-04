"""JSON command-line client for a running Lighter MCP server."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import CallToolResult


class Parser(argparse.ArgumentParser):
    def print_help(self, file=None):
        print(json.dumps({"help": self.format_help()}), file=file)

    def error(self, message):
        raise ValueError(message)


def json_object(value: str) -> dict:
    try:
        obj = json.loads(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("arguments must be valid JSON") from exc
    if not isinstance(obj, dict):
        raise argparse.ArgumentTypeError("arguments must be a JSON object")
    return obj


def parser() -> Parser:
    root = Parser(prog="lighter", description="Call trading tools on your Lighter MCP daemon.")
    root.add_argument("--url", default=os.getenv("LIGHTER_MCP_URL", "http://127.0.0.1:8791/mcp"))
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("tools", help="Discover available tools and their input schemas.")
    call = commands.add_parser("call", help="Invoke a tool with its exact MCP arguments.")
    call.add_argument("tool")
    call.add_argument("arguments", type=json_object, nargs="?", default={})
    markets = commands.add_parser("markets").add_argument_group("filters")
    markets.add_argument("--search")
    book = commands.add_parser("orderbook")
    book.add_argument("symbol")
    book.add_argument("--depth", dest="limit", type=int)
    positions = commands.add_parser("positions", help="Read positions grouped by account.")
    positions.add_argument("--account-index", type=int)
    order = commands.add_parser("order", help="Live orders under the daemon's configured policy.")
    kinds = order.add_subparsers(dest="kind", required=True)
    for kind in ("limit", "market"):
        place = kinds.add_parser(kind)
        place.add_argument("symbol")
        place.add_argument("--side", choices=("buy", "sell", "long", "short"), required=True)
        place.add_argument("--amount", type=float, required=True, help="Base-asset quantity.")
        place.add_argument("--confirmation-id")
        if kind == "limit":
            place.add_argument("--price", type=float, required=True)
            place.add_argument("--post-only", action="store_true")
            place.add_argument("--reduce-only", action="store_true")
        else:
            place.add_argument("--slippage", type=float)
    return root


def decode(result: CallToolResult) -> Any:
    if result.isError:
        return {
            "error": "\n".join(c.text for c in result.content if c.type == "text")
            or "MCP tool failed"
        }
    if result.structuredContent is not None:
        data = result.structuredContent
        # FastMCP wraps tools annotated with Any under a single result key.
        return data["result"] if set(data) == {"result"} else data
    values = []
    for item in result.content:
        if item.type == "text":
            try:
                values.append(json.loads(item.text))
            except ValueError:
                values.append(item.text)
        else:
            values.append(item.model_dump(mode="json"))
    return values[0] if len(values) == 1 else values


async def execute(args: argparse.Namespace) -> Any:
    async with (
        streamable_http_client(args.url) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        if args.command == "tools":
            catalog = []
            cursor = None
            while True:
                page = await session.list_tools(cursor=cursor)
                catalog.extend(
                    tool.model_dump(mode="json", exclude_none=True) for tool in page.tools
                )
                cursor = page.nextCursor
                if not cursor:
                    return catalog
        if args.command == "call":
            tool, arguments = args.tool, args.arguments
        else:
            names = {
                "markets": "lighter_list_markets",
                "orderbook": "lighter_market_book",
                "positions": "lighter_account_info",
            }
            tool = (
                f"lighter_live_{args.kind}_order"
                if args.command == "order"
                else names[args.command]
            )
            fields = {
                k: v
                for k, v in vars(args).items()
                if k not in {"command", "kind", "url"} and v is not None
            }
            arguments = {"input": fields}
        data = decode(await session.call_tool(tool, arguments))
        if args.command == "positions" and isinstance(data, dict) and "accounts" in data:
            return [
                {"account_index": account["index"], "positions": account["positions"]}
                for account in data["accounts"]
            ]
        return data


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "category": "usage"}))
        return 2
    try:
        payload = asyncio.run(execute(args))
    except Exception as exc:
        while getattr(exc, "exceptions", ()):
            exc = exc.exceptions[0]
        payload = {"error": str(exc) or type(exc).__name__, "category": "client"}
    print(json.dumps(payload, ensure_ascii=False))
    failed = isinstance(payload, dict) and (
        "error" in payload
        or payload.get("ok") is False
        or payload.get("submission_status") == "unknown"
    )
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())

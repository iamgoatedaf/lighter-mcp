"""JSON command-line client for a running Lighter MCP server."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import sys
from pathlib import Path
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
    root.add_argument("--url", default=os.getenv("LIGHTER_MCP_URL"))
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("tools", help="Discover available tools and their input schemas.")
    call = commands.add_parser("call", help="Invoke a tool with its exact MCP arguments.")
    call.add_argument("tool")
    call.add_argument("arguments", type=json_object, nargs="?", default={})
    markets = commands.add_parser("markets").add_argument_group("filters")
    markets.add_argument("--search")
    book = commands.add_parser("orderbook")
    book.add_argument("symbol")
    book.add_argument("--depth", dest="limit", type=int, default=10)
    commands.add_parser("funding").add_argument("symbol")
    stream = commands.add_parser("stream").add_subparsers(dest="kind", required=True)
    trades = stream.add_parser("trades")
    trades.add_argument("symbol")
    trades.add_argument("--count", type=int)
    terminal = commands.add_parser("terminal", help="Interactive market chart and order ticket.")
    terminal.add_argument("symbol", nargs="?", default="BTC")
    terminal.add_argument("--live", action="store_true", help="Use the configured live daemon.")
    paper = commands.add_parser("paper").add_subparsers(dest="kind", required=True)
    paper.add_parser("init").add_argument("--collateral", type=float)
    paper.add_parser("positions").add_argument("--symbol")
    paper.add_parser("portfolio")
    leverage = paper.add_parser("leverage")
    leverage.add_argument("symbol")
    leverage.add_argument("leverage", type=int)
    paper.add_parser("status")
    paper_orders = paper.add_parser("order").add_subparsers(dest="order_type", required=True)
    for kind in ("market", "ioc"):
        place = paper_orders.add_parser(kind)
        place.add_argument("symbol")
        place.add_argument("--side", choices=("buy", "sell", "long", "short"), required=True)
        place.add_argument("--amount", type=float, required=True)
        if kind == "ioc":
            place.add_argument("--price", type=float, required=True)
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
    status = kinds.add_parser("status")
    status.add_argument("symbol")
    status.add_argument("client_order_index", type=int)
    status.add_argument("--cursor")
    cancel = kinds.add_parser("cancel")
    cancel.add_argument("symbol")
    cancel.add_argument("order_index", type=int)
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
    from .market_cli import market_read

    if args.command == "stream" or (
        not args.url and args.command in ("markets", "orderbook", "funding")
    ):
        host = None
        if args.url:
            version = await execute(
                argparse.Namespace(
                    command="call", tool="lighter_version", arguments={}, url=args.url
                )
            )
            if "host" not in version:
                raise ValueError(version.get("error", "Daemon did not identify its exchange host."))
            host = version["host"].rstrip("/")
        return await market_read(
            args.command,
            getattr(args, "symbol", ""),
            host=host,
            depth=getattr(args, "limit", 10),
            search=getattr(args, "search", None) or "",
            count=getattr(args, "count", None),
        )
    if args.command == "paper" and not args.url:
        return await local_paper(args)
    async with (
        streamable_http_client(args.url or "http://127.0.0.1:8791/mcp") as (read, write, _),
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
        tool, arguments = tool_request(args)
        data = decode(await session.call_tool(tool, arguments))
        if args.command == "positions" and isinstance(data, dict) and "accounts" in data:
            return [
                {"account_index": account["index"], "positions": account["positions"]}
                for account in data["accounts"]
            ]
        if args.command == "order" and args.kind in ("market", "limit") and isinstance(data, dict):
            index = data.get("client_order_index")
            if index is not None:
                prefix = ["lighter", "--url", args.url] if args.url else ["lighter"]
                data["status_command"] = shlex.join(
                    [*prefix, "order", "status", args.symbol, str(index)]
                )
        return data


def tool_request(args):
    if args.command == "call":
        return args.tool, args.arguments
    fields = {
        k: v
        for k, v in vars(args).items()
        if k not in {"command", "kind", "order_type", "url"} and v is not None
    }
    if args.command == "paper":
        name = f"{args.order_type}_order" if args.kind == "order" else args.kind
        return f"lighter_paper_{name}", {} if name in ("status","portfolio") else {"input": fields}
    if args.command == "order":
        if args.kind == "status":
            name = "lighter_order_status"
        elif args.kind == "cancel":
            name = "lighter_live_cancel_order"
        else:
            name = f"lighter_live_{args.kind}_order"
    else:
        name = {
            "positions": "lighter_account_info",
            "orderbook": "lighter_market_book",
            "markets": "lighter_list_markets",
            "funding": "lighter_market_funding",
        }[args.command]
    return name, {"input": fields}


def _local_paper_app(args):
    from filelock import FileLock

    from .config import Config, load_config
    from .installer import install_kit
    from .server import build_app

    path = Path(os.getenv("LIGHTER_MCP_CONFIG", "~/.lighter/lighter-mcp/config.toml")).expanduser()
    if path.exists() or os.getenv("LIGHTER_MCP_CONFIG"):
        from dataclasses import replace

        config = replace(load_config(path), mode="paper")
    else:
        root = Path.home() / ".lighter/lighter-mcp"
        kit_path = Path(os.getenv("LIGHTER_KIT_PATH", str(root / "kit"))).expanduser()
        if not (kit_path / "scripts/query.py").is_file():
            if args.kind == "portfolio":
                return None
            root.mkdir(parents=True, exist_ok=True)
            with FileLock(str(root / "paper-install.lock"), timeout=120):
                kit_path = install_kit(kit_path)
        config = Config(
            mode="paper",
            kit_path=kit_path,
            python_executable=sys.executable,
            host=os.getenv("LIGHTER_HOST", Config().host),
        )
    return build_app(config)[0]


async def local_paper(args):
    # Setup can acquire an installation lock or download the kit on first use.
    app = await asyncio.to_thread(_local_paper_app, args)
    if app is None:
        return {"initialized": False, "positions": [], "leverage": {}}
    name, arguments = tool_request(args)
    return await app._tool_manager.call_tool(name, arguments)


def main(argv: list[str] | None = None) -> int:
    try:
        args = parser().parse_args(argv)
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "category": "usage"}))
        return 2
    try:
        if args.command == "terminal":
            from .terminal import run

            return run(args)
        payload = asyncio.run(execute(args))
        if args.command == "stream":
            return 0
    except KeyboardInterrupt:
        return 130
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

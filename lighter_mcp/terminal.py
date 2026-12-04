"""Interactive exchange terminal. Market data is public; orders use the CLI's existing tools."""

from __future__ import annotations

import asyncio
import curses
import json
import math
import sys
import textwrap
import time
from decimal import Decimal

from .cli import execute, parser
from .market_cli import market_host, market_read


def put(screen, y, x, value, style=0):
    height, width = screen.getmaxyx()
    if 0 <= y < height and 0 <= x < width - 1:
        screen.addnstr(y, x, str(value), width - x - 1, style)


def chart(screen, candles, width, height, colors):
    bars = candles[-max(1, (width - 12) // 2) :]
    if not bars:
        put(screen, 4, 1, "Waiting for candles")
        return
    bottom = min(float(c["l"]) for c in bars)
    top = max(float(c["h"]) for c in bars)

    def y(price):
        return 4 + round((top - float(price)) / (top - bottom or 1) * (height - 1))

    for offset in range(height):
        value = top - offset * (top - bottom) / (height - 1)
        put(screen, 4 + offset, 1, f"{value:>10.6g}", curses.A_DIM)
    start, end = (
        time.strftime("%H:%M", time.localtime(float(c["t"]) / 1000)) for c in (bars[0], bars[-1])
    )
    put(screen, height + 4, 12, start, curses.A_DIM)
    if len(bars) > 5:
        put(screen, height + 4, 12 + 2 * len(bars) - 5, end, curses.A_DIM)
    for i, c in enumerate(bars):
        x = 12 + i * 2
        color = colors[float(c["c"]) < float(c["o"])]
        for line in range(y(c["h"]), y(c["l"]) + 1):
            put(screen, line, x, "│", color)
        for line in range(min(y(c["o"]), y(c["c"])), max(y(c["o"]), y(c["c"])) + 1):
            put(screen, line, x, "┃", color | curses.A_BOLD)


def prompt(screen, label):
    """Editable single-line field. Escape cancels before dispatch."""
    value = ""
    while True:
        y = screen.getmaxyx()[0] - 1
        screen.move(y, 0)
        screen.clrtoeol()
        put(screen, y, 0, label + value + "▏", curses.A_REVERSE)
        screen.refresh()
        key = screen.getch()
        if key in (10, 13):
            return value.strip()
        if key == 27:
            return ""
        if key in (8, 127, curses.KEY_BACKSPACE):
            value = value[:-1]
        elif 32 <= key < 127 and len(value) < 180:
            value += chr(key)


def report_lines(payload):
    if isinstance(payload, list) and all(isinstance(a, dict) and "positions" in a for a in payload):
        lines = []
        for account in payload:
            lines += [
                f"Account {account['account_index']}",
                *report_lines({"positions": account["positions"]}),
                "",
            ]
        return lines or ["No accounts."]
    if isinstance(payload, dict) and "error" not in payload and "positions" in payload:
        lines = [f"{'MARKET':<12} {'SIDE':<6} {'SIZE':>12} {'ENTRY':>12} {'UNREALIZED PNL':>16}"]
        for pos in payload["positions"] or []:
            direction = pos.get("side") or {1: "long", -1: "short"}.get(pos.get("sign"), "—")
            lines.append(
                f"{str(pos.get('symbol', '—')):<12} {direction:<6} "
                f"{str(pos.get('size', pos.get('position', '—'))):>12} "
                f"{str(pos.get('avg_entry_price', '—')):>12} {str(pos.get('unrealized_pnl', '—')):>16}"
            )
        if len(lines) == 1:
            lines.append("No open positions.")
        if payload.get("warnings"):
            lines.append(str(payload["warnings"]))
        return lines
    if isinstance(payload, dict):
        return [
            f"{key.replace('_', ' ').capitalize():<23} {json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value}"
            for key, value in payload.items()
        ]
    return json.dumps(payload, ensure_ascii=False, indent=2).splitlines()


def report(screen, title, payload):
    offset = 0
    while True:
        h, w = screen.getmaxyx()
        screen.erase()
        lines = [
            s
            for line in report_lines(payload)
            for s in textwrap.wrap(line, max(1, w - 4), replace_whitespace=False) or [""]
        ]
        put(screen, 0, 1, title, curses.A_BOLD)
        for i, line in enumerate(lines[offset : offset + max(1, h - 3)]):
            put(screen, i + 2, 1, line)
        put(screen, h - 1, 1, "↑ ↓ scroll    Enter / Esc back", curses.A_REVERSE)
        key = screen.getch()
        if key in (10, 13, 27, ord("q")):
            return
        if key == curses.KEY_DOWN:
            offset = min(max(0, len(lines) - max(1, h - 3)), offset + 1)
        elif key == curses.KEY_UP:
            offset = max(0, offset - 1)


async def terminal(screen, args):
    curses.noecho()
    screen.keypad(True)
    try:
        curses.curs_set(0)
    except curses.error:
        pass
    colors = (0, curses.A_DIM)
    if curses.has_colors():
        curses.start_color()
        curses.init_pair(1, curses.COLOR_GREEN, curses.COLOR_BLACK)
        curses.init_pair(2, curses.COLOR_RED, curses.COLOR_BLACK)
        colors = (curses.color_pair(1), curses.color_pair(2))
    host = None
    prefix = ["--url", args.url] if args.url else []

    async def call(*words):
        return await execute(parser().parse_args([*prefix, *words]))

    if args.live or args.url:
        version = await call("call", "lighter_version")
        if "host" not in version:
            raise ValueError(version.get("error", "Daemon did not identify its exchange host."))
        host = version["host"].rstrip("/")
    else:
        host = market_host()
    symbol = args.symbol.upper()
    interval = "1m"
    candles, book = [], {}
    updated, next_read = 0.0, 0.0
    pending = None
    notice = "Loading market data…"
    mode = "LIVE" if args.live else "PAPER"
    try:
        while True:
            now = time.monotonic()
            if pending and pending.done():
                try:
                    book, candles = pending.result()
                    updated = time.time()
                    notice = ""
                except Exception as exc:
                    notice = str(exc)
                pending, next_read = None, now + 3
            if pending is None and now >= next_read:
                pending = asyncio.create_task(
                    market_read("terminal", symbol, host=host, interval=interval, depth=12)
                )
            h, w = screen.getmaxyx()
            split = max(28, int(w * 0.62))
            screen.erase()
            put(
                screen,
                0,
                1,
                f"LIGHTER   {symbol}   {mode}   {host}",
                curses.A_REVERSE | curses.A_BOLD,
            )
            if w < 70 or h < 18:
                put(screen, 3, 1, "Resize to at least 70 columns × 18 rows. Q quits.")
            else:
                last = candles[-1]["c"] if candles else "—"
                put(screen, 2, 1, f"{interval} candles    Last {last}", curses.A_BOLD)
                chart(screen, candles, split - 1, h - 11, colors)
                put(screen, 2, split, "ORDER BOOK", curses.A_BOLD)
                put(screen, 3, split, "        PRICE          SIZE", curses.A_DIM)
                n = min(8, (h - 10) // 2)
                for side, start, color in (("asks", 4, colors[1]), ("bids", 5 + n, colors[0])):
                    levels = sorted(
                        book.get(side) or [],
                        key=lambda r: float(r["price"]),
                        reverse=side == "bids",
                    )[:n]
                    if side == "asks":
                        levels.reverse()
                    for i, row in enumerate(levels):
                        put(
                            screen,
                            start + i,
                            split,
                            f"{row['price']:>13} {row['remaining_base_amount']:>13}",
                            color,
                        )
                spread = "Spread —"
                if book.get("asks") and book.get("bids"):
                    ask = min(Decimal(str(r["price"])) for r in book["asks"])
                    bid = max(Decimal(str(r["price"])) for r in book["bids"])
                    spread = f"Spread {ask - bid:f}"
                put(screen, 4 + n, split, spread, curses.A_REVERSE)
                age = (
                    f"Updated {int(time.time() - updated)}s ago"
                    if updated
                    else "Awaiting first update"
                )
                put(screen, h - 5, 1, age + "   " + notice)
                put(
                    screen,
                    h - 3,
                    1,
                    "B Buy   S Sell   P Positions   "
                    + (
                        "L Orders   O Status   X Cancel"
                        if args.live
                        else "I Initialize paper account"
                    ),
                )
                put(screen, h - 2, 1, "M Market   T Timeframe   Q Quit", curses.A_BOLD)
            screen.refresh()
            screen.nodelay(True)
            key = screen.getch()
            screen.nodelay(False)
            if key in (ord("q"), 27):
                break
            if key in (ord("t"), ord("m")):
                if key == ord("m"):
                    new = prompt(screen, "Market symbol: ")
                    if not new:
                        continue
                    symbol = new.upper()
                else:
                    options = ("1m", "5m", "1h")
                    interval = options[(options.index(interval) + 1) % len(options)]
                if pending:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                pending, next_read, candles, book, updated = None, 0.0, [], {}, 0.0
            try:
                if key in (ord("b"), ord("s")):
                    if not updated or time.time() - updated > 60:
                        report(
                            screen,
                            "Order ticket",
                            {"error": "Waiting for a fresh market snapshot."},
                        )
                        continue
                    side = "buy" if key == ord("b") else "sell"
                    amount = prompt(screen, f"{mode} {side.upper()} {symbol} | Base quantity: ")
                    if not amount:
                        continue
                    if not math.isfinite(float(amount)) or float(amount) <= 0:
                        raise ValueError("Quantity must be positive and finite.")
                    kind = prompt(
                        screen, "Order type (market / " + ("limit" if args.live else "ioc") + "): "
                    )
                    if kind not in ("market", "limit" if args.live else "ioc"):
                        continue
                    words = ([] if args.live else ["paper"]) + [
                        "order",
                        kind,
                        symbol,
                        "--side",
                        side,
                        "--amount",
                        amount,
                    ]
                    if kind != "market":
                        price = prompt(screen, "Limit price: ")
                        if not price:
                            continue
                        words += ["--price", price]
                    summary = f"{side.upper()} {amount} {symbol} " + (
                        f"@ {price}" if kind != "market" else "at market"
                    )
                    if prompt(screen, f"{summary} | Type {mode}: ") != mode:
                        continue
                    result = await call(*words)
                    if args.live and result.get("stage") == "preview":
                        report(screen, "Review live order preview", result["plan"])
                        if prompt(screen, "Submit displayed order? Type SUBMIT: ") != "SUBMIT":
                            continue
                        result = await call(*words, "--confirmation-id", result["confirmation_id"])
                    report(screen, "Order result", result)
                elif key == ord("p"):
                    report(
                        screen,
                        mode + " positions",
                        await call(*([] if args.live else ["paper"]), "positions"),
                    )
                elif key == ord("i") and not args.live:
                    report(screen, "Initialize paper account", await call("paper", "init"))
                elif key == ord("l") and args.live:
                    report(
                        screen,
                        "Open orders",
                        await call(
                            "call", "lighter_orders_open", json.dumps({"input": {"symbol": symbol}})
                        ),
                    )
                elif key in (ord("o"), ord("x")) and args.live:
                    index = prompt(screen, "Client order index: ")
                    if index.isdecimal():
                        action = "status" if key == ord("o") else "cancel"
                        if (
                            action == "status"
                            or prompt(screen, f"Cancel {symbol} #{index}? Type CANCEL: ")
                            == "CANCEL"
                        ):
                            report(screen, action, await call("order", action, symbol, index))
            except Exception as exc:
                notice = str(exc)
                report(screen, "Command failed", {"error": notice})
            await asyncio.sleep(0.08)
    finally:
        if pending:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


def run(args):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Run lighter terminal in an interactive terminal.")
    curses.wrapper(lambda screen: asyncio.run(terminal(screen, args)))
    return 0

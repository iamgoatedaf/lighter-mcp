"""Interactive exchange terminal. Market data is public; orders use the CLI's existing tools."""

from __future__ import annotations

import asyncio
import curses
import json
import math
import sys
import textwrap
import time
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from urllib.parse import urlsplit

from .cli import execute, parser
from .market_cli import market_host
from .terminal_account import AccountView, numeric, pnl
from .terminal_feed import TerminalFeed


def put(screen, y, x, value, style=0):
    height, width = screen.getmaxyx()
    if 0 <= y < height and 0 <= x < width - 1:
        screen.addnstr(y, x, str(value), width - x - 1, style)


def margin_quantity(budget, leverage, price, decimals):
    try:
        budget, leverage, price = (Decimal(str(v)) for v in (budget, leverage, price))
        if not all(v.is_finite() and v > 0 for v in (budget, leverage, price)):
            raise ValueError("Margin, leverage and price must be positive.")
        if not isinstance(decimals, int) or not 0 <= decimals <= 18:
            raise ValueError("Market size precision unavailable.")
        amount = (budget * leverage / price).quantize(
            Decimal(1).scaleb(-decimals), rounding=ROUND_DOWN
        )
    except InvalidOperation as exc:
        raise ValueError("Enter a valid margin amount and price.") from exc
    if not amount:
        raise ValueError("Margin is below one size increment.")
    return format(amount, "f")


def chart(screen, candles, width, height, colors, entry=None):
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
    if entry and bottom <= entry <= top:
        put(screen, y(entry), 12, "┄" * max(0, width - 12), curses.A_DIM)
        put(screen, y(entry), 1, "   Entry  ›", curses.A_BOLD)
    for i, c in enumerate(bars):
        x = 12 + i * 2
        color = colors[float(c["c"]) < float(c["o"])]
        for line in range(y(c["h"]), y(c["l"]) + 1):
            put(screen, line, x, "│", color)
        for line in range(min(y(c["o"]), y(c["c"])), max(y(c["o"]), y(c["c"])) + 1):
            put(screen, line, x, "█", color | curses.A_BOLD)


def button(screen, targets, y, x, label, action, style):
    text = f" {label} "
    if x + len(text) >= screen.getmaxyx()[1]:
        return x
    put(screen, y, x, text, style | curses.A_REVERSE)
    targets.append((y, x, x + len(text), action))
    return x + len(text) + 1


def clicked(targets):
    try:
        _, x, y, _, state = curses.getmouse()
    except curses.error:
        return None
    if state & (curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED):
        return next(
            (action for line, start, end, action in targets if line == y and start <= x < end), None
        )
    return None


async def prompt(screen, label, draw, choices=()):
    value = ""
    while True:
        draw()
        h, w = screen.getmaxyx()
        for y in range(max(0, h - 3), h):
            screen.move(y, 0)
            screen.clrtoeol()
        put(screen, h - 3, 1, label, curses.A_BOLD)
        put(screen, h - 2, 1, value + "▏", curses.A_REVERSE)
        targets = []
        x = 1
        for caption, choice in choices:
            x = button(screen, targets, h - 1, x, caption, choice, curses.A_BOLD)
        x = button(screen, targets, h - 1, x, "Enter", True, 0)
        button(screen, targets, h - 1, x, "Cancel", False, 0)
        screen.refresh()
        key = screen.getch()
        if key == curses.KEY_MOUSE:
            hit = clicked(targets)
            if hit is True:
                return value.strip()
            if hit is False:
                return ""
            if isinstance(hit, str):
                return hit
        elif key == -1:
            await asyncio.sleep(0.05)
        elif key in (10, 13):
            return value.strip()
        elif key == 27:
            return ""
        elif key in (8, 127, curses.KEY_BACKSPACE):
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


async def report(screen, title, payload):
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
        targets = []
        button(screen, targets, h - 1, 1, "Back", True, 0)
        put(screen, h - 1, 10, "↑ ↓ scroll", curses.A_DIM)
        key = screen.getch()
        if key == -1:
            await asyncio.sleep(0.05)
            continue
        if key == curses.KEY_MOUSE and clicked(targets):
            return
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
    accent = curses.A_BOLD
    colors = (0, curses.A_DIM)
    try:
        curses.mousemask(curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED)
        curses.mouseinterval(0)
    except curses.error:
        pass
    if curses.has_colors():
        curses.start_color()
        try:
            curses.use_default_colors()
            bg = -1
        except curses.error:
            bg = curses.COLOR_BLACK
        palette = (
            (79, 203, 75)
            if curses.COLORS >= 256
            else (curses.COLOR_GREEN, curses.COLOR_RED, curses.COLOR_CYAN)
        )
        for i, fg in enumerate(palette, 1):
            curses.init_pair(i, fg, bg)
        colors = (curses.color_pair(1), curses.color_pair(2))
        accent = curses.color_pair(3) | curses.A_BOLD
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
    mode = "LIVE" if args.live else "PAPER"
    feed = TerminalFeed(interval)
    pending = asyncio.create_task(feed.run(host, symbol))
    screen.nodelay(True)

    account = AccountView()
    account_task = asyncio.create_task(account.watch(call, args.live))
    targets = []
    receipt = ""

    def draw():
        book = feed.book
        h, w = screen.getmaxyx()
        split = int(w * 0.59)
        targets.clear()
        screen.erase()
        put(screen, 0, 0, " " * max(0, w - 1), accent | curses.A_REVERSE)
        put(screen, 0, 1, f" LIGHTER   /   {symbol} ", accent | curses.A_REVERSE)
        badge = f" {mode}  •  {urlsplit(host).hostname} "
        put(
            screen,
            0,
            max(w - len(badge) - 1, 20),
            badge,
            curses.A_REVERSE | (colors[1] if args.live else accent),
        )
        if w < 70 or h < 18:
            put(screen, 3, 1, "Resize to 70 × 18 or larger. Q quits.")
        else:
            capacity = min(4, max(1, (h - 17) // 3))
            divider = h - 6 - capacity
            midpoint = None
            last = feed.candles[-1]["c"] if feed.candles else "—"
            put(screen, 2, 1, f"{interval} candles    Last {last}", curses.A_BOLD)
            entry = next(
                (numeric(r.get("avg_entry_price")) for r in account.rows if r["symbol"] == symbol),
                None,
            )
            chart(screen, feed.candles, split - 2, divider - 5, colors, entry)
            for line in range(2, divider):
                put(screen, line, split - 1, "│", curses.A_DIM)
            put(screen, 2, split + 1, "DEPTH", accent)
            put(screen, 3, split, "        PRICE          SIZE", curses.A_DIM)
            n = min(8, (divider - 5) // 2)
            max_qty = max(
                (
                    float(row["remaining_base_amount"])
                    for side in ("asks", "bids")
                    for row in (book.get(side) or [])[:n]
                ),
                default=0.0,
            )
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
                    bar_width = min(16, max(0, w - split - 30))
                    if bar_width and max_qty:
                        length = max(
                            1,
                            min(
                                bar_width,
                                round(bar_width * float(row["remaining_base_amount"]) / max_qty),
                            ),
                        )
                        put(screen, start + i, split + 28, "▰" * length, color | curses.A_DIM)
            spread = "Spread —"
            if book.get("asks") and book.get("bids"):
                ask = min(Decimal(str(r["price"])) for r in book["asks"])
                bid = max(Decimal(str(r["price"])) for r in book["bids"])
                spread = f"Spread  {ask - bid:f}"
                if feed.updated and time.monotonic() - feed.updated < 60:
                    midpoint = float((bid + ask) / 2)
            put(screen, 4 + n, split, spread, curses.A_REVERSE)
            age = (
                f"Updated {time.monotonic() - feed.updated:.1f}s ago"
                if feed.updated
                else "Awaiting first update"
            )
            line = "─" * (w - 3)
            put(screen, divider, 1, line, curses.A_DIM)
            put(screen, divider, 2, f" POSITIONS  {len(account.rows)} ", accent)
            put(
                screen,
                divider + 1,
                2,
                "MARKET        SIDE        SIZE          ENTRY     LEV       uPnL USD",
                curses.A_DIM,
            )
            visible = sorted(account.rows, key=lambda row: row["symbol"] != symbol)[:capacity]
            for i, row in enumerate(visible, divider + 2):
                pair = row["symbol"]
                amount, is_mid = pnl(row, symbol, midpoint)
                lev = account.leverages.get(pair)
                cells = f"{pair[:12]:<12}  {row['side'].upper():<5} {row['size']:>10.6g}  {str(row.get('avg_entry_price', '—'))[:13]:>13}  {f'{lev:.2g}x' if lev else '—':>6}"
                put(screen, i, 2, cells)
                usd = f"{'~' if is_mid else ''}{amount:+,.3f}" if amount is not None else "—"
                put(
                    screen,
                    i,
                    55,
                    f"{usd:>13}",
                    colors[amount < 0] if amount is not None else curses.A_DIM,
                )
            if not visible:
                put(screen, divider + 2, 2, account.message or "No open positions", curses.A_DIM)
            else:
                put(screen, divider, w - 22, " ~ midpoint estimate ", curses.A_DIM)
            lev = account.leverages.get(symbol)
            leverage_label = f"G {lev:.2g}x" if lev else "G Leverage"
            toolbar = [
                (
                    h - 3,
                    [
                        ("B Buy", "b", colors[0]),
                        ("S Sell", "s", colors[1]),
                        (leverage_label, "g", accent),
                        ("P Positions", "p", 0),
                    ],
                ),
                (
                    h - 2,
                    [("M Market", "m", 0), (f"T {interval}", "t", 0)]
                    + (
                        [("L Orders", "l", 0), ("O Status", "o", 0), ("X Cancel", "x", 0)]
                        if args.live
                        else [("I Paper init", "i", 0)]
                    )
                    + [("Q Quit", "q", 0)],
                ),
            ]
            for y, buttons in toolbar:
                x = 1
                for label, action, style in buttons:
                    x = button(screen, targets, y, x, label, ord(action), style)
            put(screen, h - 4, 1, (account.message if visible else "") or receipt, accent)
            put(screen, h - 1, 1, f"{feed.notice}  ·  {age}", curses.A_DIM)

    async def ask(label, choices=()):
        return await prompt(screen, label, draw, choices)

    def confirm(word):
        return [(f"Confirm {word}", word)]

    try:
        while True:
            if pending.done():
                pending.result()
            draw()
            screen.refresh()
            key = screen.getch()
            if key == curses.KEY_MOUSE:
                key = clicked(targets)
            if key in (ord("q"), 27):
                break
            if key in (ord("t"), ord("m")):
                if key == ord("m"):
                    new = await ask("Market symbol: ")
                    if not new:
                        continue
                    symbol = new.upper()
                    receipt = ""
                else:
                    options = ("1m", "5m", "1h")
                    interval = options[(options.index(interval) + 1) % len(options)]
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                feed = TerminalFeed(interval)
                pending = asyncio.create_task(feed.run(host, symbol))
            try:
                if key in (ord("b"), ord("s")):
                    if not feed.updated or time.monotonic() - feed.updated > 60:
                        await report(
                            screen,
                            "Order ticket",
                            {"error": "Waiting for a fresh market snapshot."},
                        )
                        continue
                    side = "buy" if key == ord("b") else "sell"
                    amount = await ask(
                        f"{mode} {side.upper()} {symbol} | Base quantity: ",
                        [("USDC margin", "margin")],
                    )
                    budget = None
                    leverage = account.leverages.get(symbol)
                    if amount == "margin":
                        if not leverage:
                            raise ValueError("Choose leverage with G first.")
                        budget = await ask(f"Margin budget in USDC at {leverage:.3g}x")
                        if not budget:
                            continue
                        amount = budget
                    if not amount:
                        continue
                    if not math.isfinite(float(amount)) or float(amount) <= 0:
                        raise ValueError("Quantity must be positive and finite.")
                    kind = await ask(
                        "Order type (market / " + ("limit" if args.live else "ioc") + "): ",
                        [("Market", "market"), ("Limit", "limit") if args.live else ("IOC", "ioc")],
                    )
                    if kind not in ("market", "limit" if args.live else "ioc"):
                        continue
                    if kind != "market":
                        price = await ask("Limit price: ")
                        if not price:
                            continue
                    if budget is not None:
                        levels = feed.book.get("asks" if side == "buy" else "bids") or []
                        reference = (
                            price if kind != "market" else levels[0]["price"] if levels else None
                        )
                        amount = margin_quantity(budget, leverage, reference, feed.size_decimals)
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
                        words += ["--price", price]
                    summary = f"{side.upper()} {amount} {symbol} " + (
                        f"@ {price}" if kind != "market" else "at market"
                    )
                    if budget is not None:
                        summary += f" · ~{budget} USDC margin at {leverage:.3g}x"
                    if await ask(f"{summary} | Type {mode}: ", confirm(mode)) != mode:
                        continue
                    if not feed.updated or time.monotonic() - feed.updated > 60:
                        raise ValueError("Market data became stale. Reopen the order ticket.")
                    result = await call(*words)
                    if args.live and result.get("stage") == "preview":
                        await report(screen, "Review live order preview", result["plan"])
                        if (
                            await ask("Submit displayed order? Type SUBMIT: ", confirm("SUBMIT"))
                            != "SUBMIT"
                        ):
                            continue
                        result = await call(*words, "--confirmation-id", result["confirmation_id"])
                    account.refresh.set()
                    if result.get("status") == "ok" and "filled_size" in result:
                        receipt = f"Filled {result['filled_size']} {symbol} at {result.get('avg_price', '—')}  ·  {side.upper()}"
                    elif result.get("status") == "submitted":
                        receipt = f"Submitted {side.upper()} {symbol}  ·  #{result.get('client_order_index', '—')}"
                    else:
                        await report(screen, "Order result", result)
                elif key == ord("g"):
                    mode_name = account.modes.get(symbol) or "cross"
                    raw = await ask(
                        f"{mode} {symbol} leverage  ·  {mode_name} margin",
                        [(f"{n}x", str(n)) for n in (1, 2, 3, 5, 10, 20)],
                    )
                    if not raw:
                        continue
                    if not raw.isdecimal() or not 1 <= int(raw) <= 100:
                        raise ValueError("Choose an integer from 1 to 100.")
                    leverage = int(raw)
                    if args.live:
                        if (
                            await ask(
                                f"Set LIVE {symbol} to {leverage}x in {mode_name} mode?",
                                confirm("LIVE"),
                            )
                            != "LIVE"
                        ):
                            continue
                        fields = {"symbol": symbol, "leverage": leverage, "margin_mode": mode_name}

                        async def change(values):
                            return await call(
                                "call", "lighter_live_set_leverage", json.dumps({"input": values})
                            )

                        result = await change(fields)
                        if result.get("stage") == "preview":
                            await report(screen, "Review leverage change", result["plan"])
                            if (
                                await ask("Apply displayed leverage change?", confirm("SUBMIT"))
                                != "SUBMIT"
                            ):
                                continue
                            fields["confirmation_id"] = result["confirmation_id"]
                            result = await change(fields)
                    else:
                        result = await call("paper", "leverage", symbol, str(leverage))
                    if result.get("status") == "applied" and result.get("leverage"):
                        account.leverages[symbol] = result["leverage"]
                    if result.get("status") in ("submitted", "applied") and "error" not in result:
                        receipt = f"{symbol} leverage {leverage}x  ·  {result['status']}"
                    else:
                        await report(screen, "Leverage", result)
                    account.refresh.set()

                elif key == ord("p"):
                    await report(
                        screen,
                        mode + " positions",
                        await call(*([] if args.live else ["paper"]), "positions"),
                    )
                elif key == ord("i") and not args.live:
                    result = await call("paper", "init")
                    account.refresh.set()
                    await report(screen, "Initialize paper account", result)
                elif key == ord("l") and args.live:
                    await report(
                        screen,
                        "Open orders",
                        await call(
                            "call", "lighter_orders_open", json.dumps({"input": {"symbol": symbol}})
                        ),
                    )
                elif key in (ord("o"), ord("x")) and args.live:
                    index = await ask("Client order index: ")
                    if index.isdecimal():
                        action = "status" if key == ord("o") else "cancel"
                        if (
                            action == "status"
                            or await ask(f"Cancel {symbol} #{index}? Type CANCEL: ") == "CANCEL"
                        ):
                            await report(screen, action, await call("order", action, symbol, index))
            except Exception as exc:
                await report(screen, "Command failed", {"error": str(exc)})
            await asyncio.sleep(0.05)
    finally:
        pending.cancel()
        account_task.cancel()
        await asyncio.gather(pending, account_task, return_exceptions=True)
        curses.mousemask(0)


def run(args):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Run lighter terminal in an interactive terminal.")
    curses.wrapper(lambda screen: asyncio.run(terminal(screen, args)))
    return 0

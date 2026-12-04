"""Interactive exchange terminal. Market data is public; orders use the CLI's existing tools."""

from __future__ import annotations

import asyncio
import curses
import json
import math
import os
import sys
import textwrap
import time
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from urllib.parse import urlsplit

from .cli import execute, parser
from .market_cli import market_host
from .terminal_account import AccountView, liquidation_message, money
from .terminal_feed import TerminalFeed
from .terminal_view import button, draw_desk, put, theme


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


def fill_receipt(result, symbol, side):
    filled = float(result["filled_size"])
    if not filled:
        return f"No fill · {side.upper()} {symbol}"
    prefix = f"Filled {filled:.10g} {symbol} at {float(result['avg_price']):,.8g}"
    if result.get("liquidated"):
        return f"LIQUIDATED after fill · {prefix}"
    size = result.get("position_size")
    if size == 0:
        return f"{prefix} · Position closed"
    if size is not None:
        return f"{prefix} · {'LONG' if size > 0 else 'SHORT'} {abs(size):.10g} {symbol}"
    return f"{prefix} · {side.upper()}"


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
    force = True
    while True:
        draw(force=force)
        force = False
        h, w = screen.getmaxyx()
        for y in range(max(0, h - 3), h):
            screen.move(y, 0)
            screen.clrtoeol()
        put(screen, h - 3, 1, label, curses.A_BOLD)
        put(screen, h - 2, 1, value + "▏", curses.A_REVERSE)
        targets = []
        x = 1
        for caption, choice in choices:
            x = button(screen, targets, h - 1, x, caption, choice, curses.A_REVERSE | curses.A_BOLD)
        x = button(screen, targets, h - 1, x, "Enter", True, curses.A_REVERSE)
        button(screen, targets, h - 1, x, "Cancel", False, curses.A_REVERSE)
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
        elif key in (curses.KEY_RESIZE, 12):
            screen.clearok(True)
            force = True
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
        if "equity" in payload:
            lines.insert(
                0,
                f"Available {money(payload.get('available_balance'))} USDC    Equity {money(payload.get('equity'))} USDC",
            )
        if payload.get("last_liquidation"):
            lines.append(liquidation_message(payload))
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
        button(screen, targets, h - 1, 1, "Back", True, curses.A_REVERSE)
        put(screen, h - 1, 10, "↑ ↓ scroll", curses.A_DIM)
        screen.refresh()
        key = screen.getch()
        while key == -1:
            await asyncio.sleep(0.03)
            key = screen.getch()
        if key in (curses.KEY_RESIZE, 12):
            screen.clearok(True)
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
    colors = theme(screen)
    curses.typeahead(-1)
    screen.leaveok(True)
    try:
        curses.mousemask(curses.BUTTON1_PRESSED | curses.BUTTON1_CLICKED)
        curses.mouseinterval(0)
    except curses.error:
        pass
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

    previous = None
    last_paint = 0.0
    hostname = urlsplit(host).hostname or host
    busy_message = ""

    def draw(force=False):
        nonlocal previous, last_paint
        now = time.monotonic()
        size = screen.getmaxyx()
        resized = previous is None or previous[0] != size
        if not (force or resized) and now - last_paint < 1 / 12:
            return
        state = (
            size,
            symbol,
            interval,
            feed.revision,
            feed.candle_revision,
            feed.notice,
            int(now - feed.updated) if feed.updated else None,
            account.updated,
            account.message,
            account.leverages.get(symbol),
            receipt,
            busy_message,
        )
        if force or resized or state != previous:
            if resized:
                screen.clearok(True)
            draw_desk(
                screen,
                targets,
                feed,
                account,
                symbol,
                mode,
                hostname,
                busy_message or receipt,
                colors,
            )
            last_paint, previous = now, state

    async def ask(label, choices=()):
        nonlocal previous
        try:
            return await prompt(screen, label, draw, choices)
        finally:
            previous = None

    async def show(title, payload):
        nonlocal previous
        try:
            await report(screen, title, payload)
        finally:
            previous = None

    async def request(*words):
        # Continue presenting market updates while the exchange/daemon processes a command.
        nonlocal busy_message, previous
        busy_message = "Waiting for command response…"
        job = asyncio.create_task(call(*words))
        try:
            while not job.done():
                draw()
                screen.refresh()
                key = screen.getch()
                if key == curses.KEY_MOUSE:
                    clicked(())  # Drain the mouse event along with its key.
                elif key in (curses.KEY_RESIZE, 12):
                    previous = None
                await asyncio.wait({job}, timeout=0.04)
            return job.result()
        finally:
            busy_message = ""
            previous = None
            if not job.done():
                job.cancel()
                await asyncio.gather(job, return_exceptions=True)

    def confirm(word):
        return [(f"Confirm {word}", word)]

    async def choose_leverage(for_order=False):
        nonlocal receipt
        mode_name = account.modes.get(symbol) or "cross"
        raw = await ask(
            f"{mode} {symbol} leverage  ·  {mode_name} margin",
            [(f"{n}x", str(n)) for n in (1, 2, 3, 5, 10, 20)],
        )
        if not raw:
            return None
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
                return None
            fields = {"symbol": symbol, "leverage": leverage, "margin_mode": mode_name}

            async def change(values):
                return await request(
                    "call", "lighter_live_set_leverage", json.dumps({"input": values})
                )

            result = await change(fields)
            if result.get("stage") == "preview":
                await show("Review leverage change", result["plan"])
                if await ask("Apply displayed leverage change?", confirm("SUBMIT")) != "SUBMIT":
                    return None
                fields["confirmation_id"] = result["confirmation_id"]
                result = await change(fields)
        else:
            result = await request("paper", "leverage", symbol, str(leverage))
        if result.get("status") == "applied" and result.get("leverage"):
            account.leverages[symbol] = result["leverage"]
        if result.get("status") in ("submitted", "applied") and "error" not in result:
            receipt = f"{symbol} leverage {leverage}x  ·  {result['status']}"
        else:
            await show("Leverage", result)
            return None
        account.refresh.set()
        if result.get("status") == "applied":
            return account.leverages.get(symbol)
        if for_order:
            # A live submission is asynchronous. Use the exchange-reported value
            # for sizing once the account snapshot reflects this change.
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                actual = account.leverages.get(symbol)
                if actual and math.isclose(actual, leverage, rel_tol=0.01):
                    return actual
                await asyncio.sleep(0.2)
                draw()
                screen.refresh()
            await show(
                "Leverage submitted",
                {
                    "message": "Waiting for the exchange to confirm leverage. Reopen the order ticket once it appears."
                },
            )
        return None

    try:
        while True:
            if pending.done():
                pending.result()
            draw()
            screen.refresh()
            key = screen.getch()
            if key == curses.KEY_MOUSE:
                key = clicked(targets)
            if key in (curses.KEY_RESIZE, 12):
                previous = None
                continue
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
                        await show(
                            "Order ticket",
                            {"error": "Waiting for a fresh market snapshot."},
                        )
                        continue
                    side = "buy" if key == ord("b") else "sell"
                    unit = await ask(
                        f"{mode} {side.upper()} {symbol} · Size in USDC margin [1] or {symbol} quantity [2]?",
                        [("1  USDC margin", "1"), (f"2  {symbol} quantity", "2")],
                    )
                    if not unit:
                        continue
                    budget = None
                    leverage = account.leverages.get(symbol)
                    if unit == "1":
                        if not leverage:
                            leverage = await choose_leverage(for_order=True)
                            if not leverage:
                                continue
                        budget = await ask(
                            f"Margin in USDC at {leverage:g}x   ·   Available {money(account.available)} USDC"
                        )
                        amount = budget
                    elif unit == "2":
                        amount = await ask(
                            f"Base quantity in {symbol}   ·   Available {money(account.available)} USDC"
                        )
                    else:
                        raise ValueError(f"Choose 1 for USDC margin or 2 for {symbol} quantity.")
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
                    levels = feed.book.get("asks" if side == "buy" else "bids") or []
                    reference = (
                        price if kind != "market" else levels[0]["price"] if levels else None
                    )
                    if budget is not None:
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
                    if reference is not None:
                        summary += f" (~{Decimal(amount) * Decimal(str(reference)):,.2f} USDC)"
                    if budget is not None:
                        summary += f" · ~{budget} USDC margin at {leverage:.3g}x"
                    if await ask(f"{summary} | Type {mode}: ", confirm(mode)) != mode:
                        continue
                    if not feed.updated or time.monotonic() - feed.updated > 60:
                        raise ValueError("Market data became stale. Reopen the order ticket.")
                    result = await request(*words)
                    if args.live and result.get("stage") == "preview":
                        await show("Review live order preview", result["plan"])
                        if (
                            await ask("Submit displayed order? Type SUBMIT: ", confirm("SUBMIT"))
                            != "SUBMIT"
                        ):
                            continue
                        result = await request(
                            *words, "--confirmation-id", result["confirmation_id"]
                        )
                    if not args.live and "portfolio" in result:
                        account.apply(result["portfolio"], live=False)
                    account.refresh.set()
                    if result.get("status") == "ok" and "filled_size" in result:
                        receipt = fill_receipt(result, symbol, side)
                    elif result.get("status") == "submitted":
                        receipt = f"Submitted {side.upper()} {symbol}  ·  #{result.get('client_order_index', '—')}"
                    else:
                        receipt = result.get("error") or "See order result"
                        await show("Order result", result)
                elif key == ord("g"):
                    await choose_leverage()

                elif key == ord("p"):
                    await show(
                        mode + " positions",
                        await request("positions")
                        if args.live
                        else await request("paper", "portfolio"),
                    )
                elif key == ord("i") and not args.live:
                    result = await request("paper", "init")
                    account.refresh.set()
                    await show("Initialize paper account", result)
                elif key == ord("l") and args.live:
                    await show(
                        "Open orders",
                        await request(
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
                            await show(action, await request("order", action, symbol, index))
            except Exception as exc:
                await show("Command failed", {"error": str(exc)})
            await asyncio.sleep(0.025)
    finally:
        pending.cancel()
        account_task.cancel()
        await asyncio.gather(pending, account_task, return_exceptions=True)
        curses.mousemask(0)


def run(args):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Run lighter terminal in an interactive terminal.")
    # ncurses diffs against its last physical screen. A library log sent to the
    # same tty scrolls that screen behind its back. Preserve redirected stderr.
    stderr_fd = sys.stderr.fileno()
    shared_tty = (
        sys.stderr.isatty() and os.fstat(stderr_fd).st_rdev == os.fstat(sys.stdout.fileno()).st_rdev
    )
    if shared_tty:
        sys.stderr.flush()
        original = os.dup(stderr_fd)
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), stderr_fd)
    try:
        curses.wrapper(lambda screen: asyncio.run(terminal(screen, args)))
    finally:
        if shared_tty:
            sys.stderr.flush()
            os.dup2(original, stderr_fd)
            os.close(original)
    return 0

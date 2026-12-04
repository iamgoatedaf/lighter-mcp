"""Cell-based layout for the exchange terminal."""

from __future__ import annotations

import curses
import time
from dataclasses import dataclass
from decimal import Decimal

from .terminal_account import money, numeric, pnl


@dataclass
class Theme:
    ink: int = 0
    muted: int = curses.A_DIM
    line: int = curses.A_DIM
    up: int = curses.A_BOLD
    down: int = curses.A_DIM
    bid_depth: int = curses.A_REVERSE
    ask_depth: int = curses.A_REVERSE
    buy: int = curses.A_REVERSE
    sell: int = curses.A_REVERSE
    control: int = curses.A_REVERSE


def theme(screen):
    if not curses.has_colors():
        return Theme()
    curses.start_color()
    if curses.COLORS >= 256 and curses.COLOR_PAIRS >= 11:
        # Matte canvas, quiet dividers, mint bids and rose asks.
        pairs = [
            (254, 233),
            (246, 233),
            (238, 233),
            (85, 233),
            (210, 233),
            (158, 235),
            (224, 235),
            (16, 85),
            (16, 204),
            (254, 237),
        ]
    else:
        if curses.COLOR_PAIRS < 11:
            return Theme()
        pairs = [(7, 0), (7, 0), (7, 0), (2, 0), (1, 0), (7, 2), (7, 1), (0, 2), (7, 1), (0, 7)]
    for i, (fg, bg) in enumerate(pairs, 1):
        curses.init_pair(i, fg, bg)
    styles = Theme(*(curses.color_pair(i) for i in range(1, 11)))
    screen.bkgd(" ", styles.ink)
    return styles


def put(screen, y, x, value, style=0):
    height, width = screen.getmaxyx()
    if 0 <= y < height and 0 <= x < width - 1:
        # Slice text before encoding. addnstr's byte limit can split UTF-8 box glyphs.
        text = str(value).expandtabs(1).replace("\n", " ").replace("\r", " ")
        try:
            screen.addstr(y, x, text[: width - x - 1], style)
        except curses.error:
            # A SIGWINCH may land between measuring the screen and writing the row.
            pass


def button(screen, targets, y, x, label, action, style):
    text = f" {label} "
    h, w = screen.getmaxyx()
    if not 0 <= y < h or x + len(text) > w - 1:
        return x
    put(screen, y, x, text, style)
    targets.append((y, x, x + len(text), action))
    return x + len(text) + 1


def chart(screen, candles, right, stop, styles, entry, decimals):
    # The price axis lives to the right of the plot, time labels below it.
    top, base = 5, stop - 2
    plot_end = right - 13
    bars = candles[-max(1, plot_end // 2) :]
    if not bars:
        put(screen, top, 2, "Waiting for candles", styles.muted)
        return
    low = min(float(c["l"]) for c in bars)
    high = max(float(c["h"]) for c in bars)
    if high == low:
        padding = abs(high) * 0.001 or 1
        high, low = high + padding, low - padding

    def y(price):
        return top + round((high - float(price)) / (high - low) * (base - top))

    def axis(value):
        label = (
            f"{value:.{decimals}f}"
            if isinstance(decimals, int) and 0 <= decimals <= 18
            else f"{value:.7g}"
        )
        return f"{label:>10}" if len(label) <= 10 else f"{value:>10.4g}"

    last = float(bars[-1]["c"])
    last_y = y(last)
    for line in range(top, base + 1, max(2, (base - top) // 4)):
        put(screen, line, 2, "─" * (plot_end - 1), styles.line)
        if abs(line - last_y) > 1:
            tick = high - (line - top) / max(1, base - top) * (high - low)
            put(screen, line, plot_end + 2, axis(tick), styles.muted)
    if entry is not None and low <= entry <= high:
        put(screen, y(entry), 2, "┄" * (plot_end - 1), styles.muted)
        if y(entry) != last_y:
            put(screen, y(entry), plot_end + 2, "     Entry", styles.muted)
    last_style = styles.up if last >= float(bars[-1]["o"]) else styles.down
    put(screen, last_y, plot_end + 2, axis(last), last_style | curses.A_BOLD)
    first_x = plot_end - (len(bars) - 1) * 2
    for i, candle in enumerate(bars):
        x = first_x + i * 2
        o, c = float(candle["o"]), float(candle["c"])
        style = styles.up if c >= o else styles.down
        body_top, body_base = sorted((y(o), y(c)))
        for line in range(y(candle["h"]), y(candle["l"]) + 1):
            if body_top <= line <= body_base:
                put(screen, line, x, " ", style | curses.A_REVERSE)
            else:
                put(screen, line, x, "│", style)
    for index in sorted({0, len(bars) - 1}):
        if index and index < 4:
            continue
        stamp = time.strftime("%H:%M", time.localtime(float(bars[index]["t"]) / 1000))
        put(
            screen, stop - 1, max(2, first_x + index * 2 - (4 if index else 0)), stamp, styles.muted
        )


def order_book(screen, book, left, right, stop, styles):
    x, width = left + 2, right - left - 3
    columns = 3 if width >= 27 else 2
    column_width = width // columns

    def cells(values):
        # Right-align size and cumulative total, keep the price edge fixed.
        return "".join(
            f"{v:<{column_width}}" if i == 0 else f"{v:>{column_width}}"
            for i, v in enumerate(values[:columns])
        )[:width]

    put(screen, 2, x, "Order book", styles.ink | curses.A_BOLD)
    put(screen, 3, x, cells(["Price", "Size", "Total"]), styles.muted)
    count = min(12, (stop - 5) // 2)
    sides = []
    for side in ("asks", "bids"):
        total = Decimal(0)
        levels = []
        for row in (book.get(side) or [])[:count]:
            size = row["remaining_base_amount"]
            total += Decimal(str(size))
            levels.append((str(row["price"]), str(size), total))
        sides.append(levels)
    maximum = max((levels[-1][2] for levels in sides if levels), default=0)
    mid_y = 4 + count
    for index, levels in enumerate(sides):
        for i, (price, size, total) in enumerate(levels):
            y = mid_y + (i + 1 if index else -i - 1)
            # Abbreviate only when the exchange precision won't fit the column.
            values = [price, size, format(total, "f")]
            text = cells([v if len(v) <= column_width else f"{Decimal(v):.3g}" for v in values])
            fill = round(len(text) * total / maximum) if maximum else 0
            put(screen, y, x, text[:fill], styles.bid_depth if index else styles.ask_depth)
            put(screen, y, x + fill, text[fill:], styles.ink)
            if fill < column_width:
                put(
                    screen,
                    y,
                    x + fill,
                    text[fill:column_width],
                    styles.up if index else styles.down,
                )
    if sides[0] and sides[1]:
        ask, bid = (Decimal(levels[0][0]) for levels in sides)
        spread = ask - bid
        label = f"Spread  {spread:f}"
        if width >= 27 and ask + bid:
            label += f"  ({200 * spread / (ask + bid):.3f}%)"
        put(screen, mid_y, x, label[:width], styles.ink | curses.A_BOLD)
        return float((ask + bid) / 2)
    put(screen, mid_y, x, "Spread  —", styles.muted)
    return None


def draw_desk(screen, targets, feed, account, symbol, mode, host, receipt, styles):
    h, w = screen.getmaxyx()
    targets.clear()
    screen.erase()
    put(screen, 0, 1, "Lighter", styles.ink | curses.A_BOLD)
    if w < 70 or h < 18:
        put(screen, 2, 1, "Resize to 70 × 18 or larger. Q quits.", styles.muted)
        return
    last = feed.candles[-1] if feed.candles else {}
    put(screen, 0, 11, "Trade", styles.muted)
    put(screen, 0, 19, f"{symbol}   {last.get('c', '—')}", styles.ink | curses.A_BOLD)
    badge = f"{host}   {mode}" if w >= 105 else mode
    put(screen, 0, w - len(badge) - 2, badge, styles.ink | curses.A_BOLD)
    put(screen, 1, 0, "─" * (w - 1), styles.line)
    wide = w >= 120 and h >= 21
    if not wide:
        put(
            screen,
            1,
            1,
            f" Available {money(account.available)} USDC   Equity {money(account.equity)} USDC ",
            styles.ink,
        )
    ticket = w - 27 if wide else w
    split = ticket - min(42, max(27, ticket // 3))
    capacity = min(4, max(1, len(account.rows)), max(1, (h - 17) // 3))
    stop = h - 6 - capacity
    for x in [split, ticket] if wide else [split]:
        for row in range(2, stop):
            put(screen, row, x, "│", styles.line)
    put(screen, 2, 2, f"{symbol}   /   Chart", styles.ink | curses.A_BOLD)
    button(screen, targets, 2, split - 9, feed.interval + " T", ord("t"), styles.control)
    if last:
        quotes = "   ".join(f"{field.upper()} {last[field]}" for field in ("o", "h", "l", "c"))
        put(screen, 3, 2, quotes[: split - 3], styles.muted)
    if last and not feed.history_loaded:
        put(screen, 4, 2, "Loading candle history…", styles.muted)
    entry = next(
        (numeric(r.get("avg_entry_price")) for r in account.rows if r["symbol"] == symbol), None
    )
    chart(screen, feed.candles, split, stop, styles, entry, feed.price_decimals)
    mid = order_book(screen, feed.book, split, ticket, stop, styles)
    age = int(time.monotonic() - feed.updated) if feed.updated else None
    midpoint = mid if age is not None and age < 60 else None
    lev = account.leverages.get(symbol)
    leverage_label = f"G {lev:g}x" if lev else "G Leverage"
    actions = [
        ("B Buy", "b", styles.buy),
        ("S Sell", "s", styles.sell),
        (leverage_label, "g", styles.control),
    ]
    if wide:
        x = ticket + 2
        put(screen, 2, x, "Order entry", styles.ink | curses.A_BOLD)
        field_width = w - x - 2
        put(screen, 4, x, "Margin mode", styles.muted)
        put(screen, 4, x + field_width - 8, "Leverage", styles.muted)
        put(
            screen,
            5,
            x,
            (account.modes.get(symbol) or ("cross" if mode == "PAPER" else "—")).capitalize(),
            styles.ink,
        )
        lev_value = f"{lev:g}x" if lev else "Set"
        button(
            screen, targets, 5, w - len(lev_value) - 6, f"G {lev_value}", ord("g"), styles.control
        )
        for y, title, value in ((7, "Available", account.available), (8, "Equity", account.equity)):
            amount = f"{money(value)} USDC"
            put(screen, y, x, title, styles.muted)
            put(
                screen,
                y,
                max(x + len(title) + 1, x + field_width - len(amount)),
                amount,
                styles.ink,
            )
        button(
            screen, targets, 10, x, "B   Buy / Long".center(field_width - 2), ord("b"), styles.buy
        )
        button(
            screen,
            targets,
            12,
            x,
            "S   Sell / Short".center(field_width - 2),
            ord("s"),
            styles.sell,
        )
        actions = []
    put(screen, stop, 0, "─" * (w - 1), styles.line)
    button(
        screen,
        targets,
        stop,
        1,
        f"Positions ({len(account.rows)})",
        ord("p"),
        styles.ink | curses.A_BOLD,
    )
    put(
        screen,
        stop + 1,
        2,
        "Market       Side           Size          Entry     Lev       uPnL USD",
        styles.muted,
    )
    visible = sorted(account.rows, key=lambda row: row["symbol"] != symbol)[:capacity]
    for i, row in enumerate(visible, stop + 2):
        pair = row["symbol"]
        amount, estimated = pnl(row, symbol, midpoint)
        lev = account.leverages.get(pair)
        put(screen, i, 2, pair[:12], styles.ink)
        put(
            screen, i, 15, row["side"].upper(), styles.down if row["side"] == "short" else styles.up
        )
        put(
            screen,
            i,
            21,
            f"{row['size']:>13.6g} {str(row.get('avg_entry_price', '—'))[:13]:>13} {f'{lev:g}x' if lev else '—':>6}",
            styles.ink,
        )
        usd = f"{'~' if estimated else ''}{amount:+,.3f}" if amount is not None else "—"
        put(
            screen,
            i,
            55,
            f"{usd:>13}",
            (styles.down if amount < 0 else styles.up) if amount is not None else styles.muted,
        )
    if not visible:
        put(
            screen,
            stop + 2,
            2,
            account.message or account.liquidation or "No open positions",
            styles.muted,
        )
    elif w >= 92:
        put(screen, stop, w - 22, " ~ midpoint estimate ", styles.muted)
    put(screen, h - 4, 1, receipt or (account.message if visible else ""), styles.ink)
    if not wide:
        actions.append(("P Positions", "p", styles.control))
    extra = (
        [("L Orders", "l"), ("O Status", "o"), ("X Cancel", "x")]
        if mode == "LIVE"
        else [("I Paper init", "i")]
    )
    navigation = [
        (label, key, styles.control)
        for label, key in [("M Market", "m"), (f"T {feed.interval}", "t"), *extra, ("Q Quit", "q")]
    ]
    for y, buttons in [(h - 3, actions), (h - 2, navigation)]:
        x = 1
        for label, key, style in buttons:
            x = button(screen, targets, y, x, label, ord(key), style)
    freshness = f"Updated {age}s ago" if age is not None else "Awaiting first update"
    put(screen, h - 1, 1, f"{feed.notice}   ·   {freshness}", styles.muted)

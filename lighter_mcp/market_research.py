"""Bounded public research queries. All ranges are UTC and half-open."""

from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from decimal import Decimal

from .analytics import (
    Analytics,
    DataError,
    funding_percent,
    identity,
    llp_fields,
    number,
    oi_amounts,
    rows,
    trade_row,
)
from .public_api import PublicAccessUnavailable

INTERVAL = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "12h": 43200,
    "1d": 86400,
}


def ranked(items, field, direction, limit):
    valid = [r for r in items if r.get(field) is not None]
    return sorted(valid, key=lambda r: number(r[field]), reverse=direction == "desc")[:limit]


def window(start, end, seconds):
    if end is None:
        end = int(time.time())
        if start is None:
            end -= end % 20
    start = end - seconds if start is None else start
    if not 0 <= start < end <= int(time.time()) + 1:
        raise DataError("Supply a past UTC interval [start_s, end_s) in Unix seconds.")
    return start, end


class Research:
    def __init__(self, analytics: Analytics):
        self.analytics = analytics
        self.api = analytics.api

    async def screener(self, kind, sort, direction, limit, archived_oi=None, min_volume=None):
        if min_volume is None:
            min_volume = 1 if sort in ("rate_pct_1h", "funding_current_pct") else 0
        categories = ["perp", "spot"] if kind == "all" else [kind]
        calls = [
            self.api.get("market_stats/all" if k == "perp" else "spot_market_stats/all")
            for k in categories
        ]
        snapshots = await asyncio.gather(*calls)
        entries = []
        for k, snapshot in zip(categories, snapshots, strict=True):
            for m in rows(snapshot.data, "markets"):
                bid, ask = (
                    number(m.get("best_bid_price") or 0),
                    number(m.get("best_ask_price") or 0),
                )
                spread = (ask - bid) * 20000 / (ask + bid) if ask >= bid > 0 else None
                oi = m.get("open_interest_usd")
                oi_source = "live_quote" if oi is not None else None
                oi_time = snapshot.observed_at if oi is not None else None
                if (
                    k == "perp"
                    and oi is None
                    and archived_oi
                    and m["symbol"].upper() in archived_oi
                ):
                    oi, oi_time = archived_oi[m["symbol"].upper()]
                    oi_source = "hourly_oi_archive"
                entries.append(
                    dict(
                        symbol=m["symbol"],
                        market_id=m["market_id"],
                        market_type=k,
                        volume_24h_quote=m["daily_quote_token_volume"],
                        **oi_amounts(oi),
                        open_interest_source=oi_source,
                        open_interest_as_of=oi_time,
                        rate_pct_1h=m.get("current_funding_rate"),
                        funding_current_pct=m.get("current_funding_rate"),
                        change_24h_pct=m["daily_price_change"],
                        spread_bps=str(spread) if spread is not None else None,
                    )
                )
        eligible = [
            r
            for r in entries
            if not min_volume or number(r["volume_24h_quote"] or 0) >= number(min_volume)
        ]
        return dict(
            network=self.api.network,
            markets_observed=len(entries),
            min_volume_24h_quote=min_volume,
            markets_after_volume_filter=len(eligible),
            markets_with_metric=sum(r[sort] is not None for r in eligible),
            observed_at=[s.observed_at for s in snapshots],
            sort=sort,
            direction=direction,
            markets=ranked(eligible, sort, direction, limit),
        )

    async def funding(self, symbol):
        market, _ = await self.analytics.market(symbol)
        snap = await self.api.get("funding-rates")
        values = [
            dict(venue=r["exchange"], rate_pct_8h=funding_percent(r["rate"]))
            for r in rows(snap.data, "funding_rates")
            if r["symbol"].upper() == market["symbol"].upper()
        ]
        values = ranked(values, "rate_pct_8h", "desc", len(values))
        spread = (
            number(values[0]["rate_pct_8h"]) - number(values[-1]["rate_pct_8h"])
            if len(values) > 1
            else None
        )
        return dict(
            symbol=market["symbol"],
            network=self.api.network,
            observed_at=snap.observed_at,
            rates=values,
            gross_spread_pct_points_8h=str(spread) if spread is not None else None,
        )

    async def history(self, symbol, kind, market_type, resolution, start, end, limit):
        market, _ = await self.analytics.market(symbol, market_type)
        if kind != "candles" and market_type == "spot":
            raise DataError("This series requires a perpetual market.")
        if kind in ("open_interest", "liquidation_volume"):
            if resolution != "1d":
                raise DataError("Exchange metrics use daily points. Select resolution 1d.")
            start, end = window(start, end, limit * 86400)
            age = int(time.time()) - start
            period = "w" if age <= 7 * 86400 else "m" if age <= 28 * 86400 else "all"
            snap = await self.api.get(
                "exchangeMetrics",
                kind=kind,
                period=period,
                filter="byMarket",
                value=market["symbol"],
            )
            data = [r for r in rows(snap.data, "metrics") if start <= r["timestamp"] < end]
            if kind == "open_interest":
                data = [dict(r, **oi_amounts(r["data"])) for r in data]
        else:
            if kind == "funding" and resolution not in ("1h", "1d"):
                raise DataError("Funding history supports 1h and 1d.")
            step = INTERVAL[resolution]
            start, end = window(start, end, limit * step)
            if end - start > limit * step:
                raise DataError(
                    "Requested range exceeds limit; increase resolution or shorten the window."
                )
            snap = await self.api.get(
                "candles" if kind == "candles" else "fundings",
                market_id=market["market_id"],
                resolution=resolution,
                start_timestamp=start,
                end_timestamp=end,
                count_back=limit,
            )
            if kind == "candles":
                data = [
                    dict(
                        timestamp=r["t"] // 1000,
                        open=r["o"],
                        high=r["h"],
                        low=r["l"],
                        close=r["c"],
                        base_volume=r["v"],
                        quote_volume=r["V"],
                    )
                    for r in rows(snap.data, "c")
                    if start <= r["t"] // 1000 < end
                ]
            else:
                data = []
                for r in rows(snap.data, "fundings"):
                    if not start <= r["timestamp"] < end:
                        continue
                    payer = r.get("direction")
                    if payer not in ("long", "short"):
                        raise DataError("Lighter returned an unknown funding direction.")
                    signed = abs(number(r["rate"])) * (1 if payer == "long" else -1)
                    data.append(
                        dict(
                            timestamp=r["timestamp"],
                            rate_pct_1h=str(signed),
                            payment_usd_per_base_1h=str(abs(number(r["value"]))),
                            payer_side=payer,
                        )
                    )
        data.sort(key=lambda r: r["timestamp"])
        return dict(
            network=self.api.network,
            symbol=market["symbol"],
            kind=kind,
            resolution=resolution,
            start_s=start,
            end_s=end,
            observed_at=snap.observed_at,
            **(
                {
                    "rate_period": "1h",
                    "rate_unit": "percent; positive means longs pay",
                    "sampling": "hourly settlement"
                    if resolution == "1h"
                    else "one hourly settlement sampled daily",
                }
                if kind == "funding"
                else {}
            ),
            truncated=len(data) > limit,
            points=data[-limit:],
        )

    async def leaderboard(self, window, sort, direction, offset, limit, min_value=0):
        entries = []
        cursor = offset
        page_limit = 100 if min_value else limit
        scanned = 0
        updated = None
        for _ in range(5 if min_value else 1):
            s = await self.api.get(
                "pnlLeaderboard",
                time_window=window,
                sort_by=sort,
                sort_dir=direction,
                offset=cursor,
                limit=page_limit,
            )
            if updated is not None and updated != s.data["updated_at"]:
                raise DataError("Leaderboard updated during pagination. Retry the query.")
            updated = s.data["updated_at"]
            total = s.data["total"]
            page = rows(s.data, "entries")
            for row in page:
                cursor += 1
                scanned += 1
                if min_value and (
                    row.get("account_value") is None
                    or number(row["account_value"]) < number(min_value)
                ):
                    continue
                entries.append(row)
                if len(entries) == limit:
                    break
            if (
                len(entries) == limit
                or not page
                or cursor >= total
                or cursor > 1_000_000
                or len(page) < page_limit
            ):
                break
        more = (
            bool(page)
            and cursor < total
            and cursor <= 1_000_000
            and (len(entries) == limit or len(page) == page_limit)
        )
        return dict(
            network=self.api.network,
            window=window,
            sort=sort,
            direction=direction,
            offset=offset,
            min_account_value_usd=min_value,
            entries=entries,
            total=total,
            total_basis="all venue entries before filtering",
            updated_at=updated,
            scanned_entries=scanned,
            next_offset=cursor if more else None,
            scan_limited=more and len(entries) < limit,
        )

    async def impact(self, symbol, market_type, side, notional):
        m, _ = await self.analytics.market(symbol, market_type)
        s = await self.api.get("orderBookOrders", market_id=m["market_id"], limit=250)
        book = {}
        for k in ("bids", "asks"):
            levels = [
                (number(r["price"]), number(r["remaining_base_amount"])) for r in rows(s.data, k)
            ]
            book[k] = sorted([(p, q) for p, q in levels if p > 0 and q > 0], reverse=k == "bids")
        if not all(book.values()):
            raise DataError("Two-sided depth is unavailable for this market.")
        bid, ask = book["bids"][0][0], book["asks"][0][0]
        mid = (bid + ask) / 2
        if bid > ask:
            raise DataError("Crossed book snapshot; retry.")
        depth = {}
        for key, levels in book.items():
            boundary = mid * (Decimal("0.99") if key == "bids" else Decimal("1.01"))
            in_band = [
                p * q for p, q in levels if (p >= boundary if key == "bids" else p <= boundary)
            ]
            depth[key] = {
                "visible_quote": str(sum(in_band)),
                "complete": len(in_band) < len(levels)
                or s.data.get("total_" + key, 251) <= len(levels),
            }
        spent = base = Decimal(0)
        for p, q in book["asks" if side == "buy" else "bids"]:
            take = min(p * q, notional - spent)
            spent += take
            base += take / p
            if spent >= notional:
                break
        avg = spent / base if base else None
        return dict(
            network=self.api.network,
            symbol=m["symbol"],
            side=side,
            requested_quote=str(notional),
            filled_quote=str(spent),
            filled_base=str(base),
            fully_filled=spent == notional,
            vwap=str(avg) if avg else None,
            mid=str(mid),
            adverse_slippage_bps_vs_mid=str(
                (avg - mid) / mid * 10000 * (1 if side == "buy" else -1)
            )
            if avg
            else None,
            depth_within_1pct_of_mid=depth,
            observed_at=s.observed_at,
        )

    async def scan(self, start, end, max_pages, **params):
        data = {}
        cursor = None
        seen = set()
        reason = "page_limit"
        page_count = 0
        for _ in range(max_pages):
            page_count += 1
            q = dict(sort_by="trade_id", sort_dir="desc", limit=100, **params)
            if cursor:
                q["cursor"] = cursor
            else:
                q.update({"from": end * 1000, "sort_by": "timestamp"})
            page = await self.api.get("trades", **q)
            trades = rows(page.data, "trades")
            for t in trades:
                if start * 1000 <= t["timestamp"] < end * 1000:
                    data[t["trade_id"]] = t
            cursor = page.data.get("next_cursor")
            if trades and min(r["timestamp"] for r in trades) < start * 1000:
                reason = "reached_start"
                break
            if not cursor or not trades:
                reason = "source_exhausted"
                break
            if cursor in seen:
                reason = "repeated_cursor"
                break
            seen.add(cursor)
        return sorted(data.values(), key=lambda t: (t["timestamp"], t["trade_id"])), dict(
            start_s=start,
            end_s=end,
            pages=page_count,
            truncated=reason in ("repeated_cursor", "page_limit"),
            earliest_fill_ms=min((t["timestamp"] for t in data.values()), default=None),
            stop_reason=reason,
            reached_start=reason == "reached_start",
            matching_fills=len(data),
            next_cursor=cursor,
        )

    async def recent_flow(self, market, start, end, step, width, limit, pages):
        trades, coverage = await self.scan(start, end, pages, market_id=market["market_id"])

        def bucket():
            return dict(buy_usd=Decimal(0), sell_usd=Decimal(0), delta_base=Decimal(0), fills=0)

        series = defaultdict(bucket)
        prices = defaultdict(bucket)
        width = number(width)
        for t in trades:
            if t["type"] not in ("trade", "liquidation"):
                continue
            buy = t["is_maker_ask"]
            price_bin = number(t["price"]) // width * width
            time_bin = (t["timestamp"] // 1000) // step * step
            for b in (series[time_bin], prices[price_bin]):
                b["buy_usd" if buy else "sell_usd"] += number(t["usd_amount"])
                b["delta_base"] += number(t["size"]) * (1 if buy else -1)
                b["fills"] += 1
        base = usd = Decimal(0)
        points = []
        for t, b in sorted(series.items()):
            base += b["delta_base"]
            usd += b["buy_usd"] - b["sell_usd"]
            points.append(dict(time_s=t, cvd_base=base, cvd_usd=usd, **b))
        top = sorted(
            prices, key=lambda p: prices[p]["buy_usd"] + prices[p]["sell_usd"], reverse=True
        )[:limit]
        return dict(
            coverage=dict(coverage, source="public trades API"),
            bucket_seconds=step,
            price_bin_width=width,
            series=points,
            footprint=[dict(price_low=p, **prices[p]) for p in top],
        )

    async def activity(self, kind, symbol, start, end, pages, limit, burst_seconds, side_filter):
        start, end = window(start, end, 3600)
        m, _ = await self.analytics.market(symbol)
        data, coverage = await self.scan(
            start,
            end,
            pages,
            market_id=m["market_id"],
            type="liquidation" if kind == "cascades" else "trade",
        )
        result = []
        if kind == "cascades":
            for t in data:
                if t["type"] != "liquidation":
                    continue
                if not result or t["timestamp"] - result[-1]["end_ms"] > burst_seconds * 1000:
                    result.append(
                        dict(
                            start_ms=t["timestamp"], end_ms=t["timestamp"], fills=0, usd=Decimal(0)
                        )
                    )
                b = result[-1]
                b["end_ms"] = t["timestamp"]
                b["fills"] += 1
                b["usd"] += number(t["usd_amount"])
            result = [dict(b, usd=str(b["usd"])) for b in result if b["fills"] >= 2]
        else:
            for t in data:
                if t.get("type") != "trade" or t.get("market_kind") != "perps":
                    continue
                for leg, role in (
                    ("ask", "maker" if t["is_maker_ask"] else "taker"),
                    ("bid", "taker" if t["is_maker_ask"] else "maker"),
                ):
                    before = t.get(role + "_position_size_before")
                    if before is None:
                        continue
                    old = number(before)
                    size = number(t["size"])
                    sign = 1 if leg == "bid" else -1
                    new = old + size * sign
                    side = "long" if new > 0 else "short"
                    if (
                        new * sign <= 0
                        or old * sign > 0
                        or (side_filter != "all" and side_filter != side)
                    ):
                        continue
                    result.append(
                        dict(
                            trade_id=str(t["trade_id"]),
                            timestamp_ms=t["timestamp"],
                            account_index=t[leg + "_account_id"],
                            **llp_fields(self.api.network, t[leg + "_account_id"]),
                            side=side,
                            opened_base=str(abs(new)),
                            usd=str(number(t["usd_amount"]) * abs(new) / size),
                        )
                    )
        return dict(
            network=self.api.network,
            symbol=m["symbol"],
            kind=kind,
            coverage=coverage,
            results=ranked(result, "usd", "desc", limit),
        )

    async def trader(self, account, days, pages, detail="summary"):
        by, value = identity(account)
        pos = await self.analytics.positions(value)
        wallets = pos["accounts"]
        addr = wallets[0]["address"]
        # Identical requests in a live cache interval use the same chart and fill bounds.
        end = int(time.time()) // 20 * 20
        start = end - 86400 * days
        profile_error = None
        try:
            profile = await self.api.get("publicProfiles", l1_addresses=addr)
            profiles = rows(profile.data, "profiles")
        except PublicAccessUnavailable as exc:
            profiles = []
            profile_error = str(exc)
        reports = []
        wallet_closes = []
        for acct in wallets[:10]:
            idx = acct["account_index"]
            report = {"account_index": idx, **llp_fields(self.api.network, idx)}
            try:
                s = await self.api.get(
                    "pnl",
                    by="index",
                    value=str(idx),
                    resolution="1d",
                    start_timestamp=start,
                    end_timestamp=end,
                    count_back=days,
                    ignore_transfers="true",
                )
                chart = sorted(rows(s.data, "pnl"), key=lambda p: p["timestamp"])
                report["pnl_points_available"] = len(chart)
                if detail == "summary":
                    if len(chart) > 2:
                        chart = [chart[0], chart[-1]]
                    chart = [
                        {
                            k: r[k]
                            for k in ("timestamp", "trade_pnl", "pool_pnl", "staking_pnl")
                            if k in r
                        }
                        for r in chart
                    ]
                report["pnl_chart"] = chart
            except DataError as e:
                report["pnl_error"] = str(e)
            try:
                data, coverage = await self.scan(start, end, pages, account_index=idx)
                fills = []
                for t in data:
                    legs = [k for k in ("ask", "bid") if t[k + "_account_id"] == idx]
                    values = []
                    for leg in legs:
                        role = "maker" if (leg == "ask") == t["is_maker_ask"] else "taker"
                        before = t.get(role + "_position_size_before")
                        reported = t.get(leg + "_account_pnl")
                        if before is None or reported is None or t.get("market_kind") != "perps":
                            continue
                        if number(before) * (1 if leg == "ask" else -1) > 0:
                            values.append(number(reported))
                    pnl = str(sum(values)) if values else None
                    fill = trade_row(t, self.api.network)
                    if detail == "summary":
                        keep = {"trade_id", "timestamp_ms", "symbol", "price", "size"}
                        for leg in ("ask", "bid"):
                            if leg + "_account_label" in fill:
                                keep.update((leg + "_account_id", leg + "_account_label"))
                        keep.update(("liquidated_account_label", "counterparty_label"))
                        fill = {k: v for k, v in fill.items() if k in keep}
                    fills.append(dict(fill, realized_pnl_usd=pnl))
                closed = [f for f in fills if f["realized_pnl_usd"] is not None]
                wallet_closes.extend(
                    dict(f, account_index=idx, **llp_fields(self.api.network, idx)) for f in closed
                )
                report.update(
                    coverage=coverage
                    if detail == "full"
                    else {
                        k: coverage[k]
                        for k in ("truncated", "stop_reason", "matching_fills", "earliest_fill_ms")
                    },
                    recent_fills=fills[-(1 if detail == "summary" else 20) :][::-1],
                    fills_with_reported_pnl=len(closed),
                    win_rate=sum(number(f["realized_pnl_usd"]) > 0 for f in closed) / len(closed)
                    if closed
                    else None,
                )
                if detail == "full":
                    report["best_fill"] = next(
                        iter(ranked(closed, "realized_pnl_usd", "desc", 1)), None
                    )
                    report["worst_fill"] = next(
                        iter(ranked(closed, "realized_pnl_usd", "asc", 1)), None
                    )
            except DataError as e:
                report["trades_error"] = str(e)
            reports.append(report)
        return dict(
            network=self.api.network,
            address=addr,
            **(
                {
                    "account_index": wallets[0]["account_index"],
                    **llp_fields(self.api.network, value),
                }
                if by == "index"
                else {}
            ),
            detail=detail,
            profiles=profiles,
            **({"profile_error": profile_error} if profile_error else {}),
            start_s=start,
            end_s=end,
            best_closing_fill=next(
                iter(ranked(wallet_closes, "realized_pnl_usd", "desc", 1)), None
            ),
            worst_closing_fill=next(
                iter(ranked(wallet_closes, "realized_pnl_usd", "asc", 1)), None
            ),
            sampled_closing_legs=len(wallet_closes),
            win_rate=sum(number(f["realized_pnl_usd"]) > 0 for f in wallet_closes)
            / len(wallet_closes)
            if wallet_closes
            else None,
            subaccounts_total=len(wallets),
            subaccounts_analyzed=len(reports),
            subaccounts=reports,
        )

"""Read-only MCP tools for public market research."""

from __future__ import annotations

import asyncio
import time
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field

from .analytics import DataError, MarketType, Network, Window, llp_fields, oi_amounts, rows
from .market_research import Research, window
from .public_api import FinancialsUnavailable
from .schemas import SymbolInput
from .trade_archive import archived_activity, archived_profile

Limit = Annotated[int, Field(ge=1, le=100)]
Count = Annotated[int, Field(ge=1, le=500)]
Offset = Annotated[int, Field(ge=0, le=1_000_000)]
Pages = Annotated[int, Field(ge=1, le=10)]
Symbol = Annotated[str, Field(min_length=1, max_length=32)]
Timestamp = Annotated[int, Field(ge=0, le=4_999_999_999)]
Days = Annotated[int, Field(ge=1, le=365)]
Metric = Literal[
    "volume",
    "open_interest",
    "active_account_count",
    "account_count",
    "trade_count",
    "liquidation_count",
    "liquidation_volume",
    "maker_fee",
    "taker_fee",
    "liquidation_fee",
    "buyback",
    "buyback_usdc",
    "inflow",
    "outflow",
    "transfer_fee",
    "withdraw_fee",
    "tps",
    "attribution_maker_fee",
    "attribution_taker_fee",
]
Period = Literal["h", "d", "w", "m", "q", "y", "all"]
Order = Literal["asc", "desc"]


def register_research(app, services, annotation, index):
    tool = app.tool(annotations=annotation, structured_output=True)

    archive_slots = asyncio.Semaphore(2)

    def research(network):
        return Research(services[network])

    @tool
    async def market_screener(
        sort: Literal[
            "volume_24h_quote",
            "open_interest_usd",
            "funding_current_pct",
            "rate_pct_1h",
            "open_interest_usd_one_side",
            "open_interest_usd_both_sides",
            "change_24h_pct",
            "spread_bps",
        ] = "volume_24h_quote",
        market_type: Literal["perp", "spot", "all"] = "perp",
        direction: Order = "desc",
        limit: Limit = 20,
        network: Network = "core-mainnet",
        min_volume_24h_quote: Annotated[float, Field(ge=0, le=1e15, allow_inf_nan=False)]
        | None = None,
    ) -> dict[str, Any]:
        """Rank markets by live quotes. Funding sorts default to at least one quote unit of 24h volume. Set zero to include inactive markets."""
        oi = None
        if index and market_type != "spot" and sort.startswith("open_interest_usd"):
            with index.db() as db:
                oi = {
                    r["symbol"]: (r["usd"], r["at"])
                    for r in db.execute(
                        "SELECT symbol,usd,at FROM hourly_oi WHERE net=? AND at=(SELECT max(at) FROM hourly_oi WHERE net=?)",
                        (network, network),
                    )
                }
        return await research(network).screener(
            market_type, sort, direction, limit, oi, min_volume_24h_quote
        )

    @tool
    async def market_history(
        symbol: Symbol = "BTC",
        kind: Literal["candles", "funding", "open_interest", "liquidation_volume"] = "candles",
        resolution: Literal["1m", "5m", "15m", "30m", "1h", "4h", "12h", "1d"] | None = None,
        start_s: Timestamp | None = None,
        end_s: Timestamp | None = None,
        limit: Count = 48,
        market_type: MarketType = "perp",
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Return historical UTC candles, funding, or daily USD open interest / liquidation volume."""
        res = resolution or ("1d" if kind in ("open_interest", "liquidation_volume") else "1h")
        if kind == "open_interest" and res == "1h" and market_type == "perp" and index:
            m, _ = await services[network].market(symbol)
            end = int(time.time()) // 86400 * 86400 if end_s is None else end_s
            start, end = window(start_s, end, limit * 3600)
            with index.db() as db:
                data = db.execute(
                    "SELECT at AS timestamp,base AS open_interest,mark AS mark_price,usd AS open_interest_usd FROM hourly_oi WHERE net=? AND symbol=? AND at>=? AND at<? ORDER BY at DESC LIMIT ?",
                    (network, m["symbol"].upper(), start, end, limit + 1),
                ).fetchall()
            return dict(
                network=network,
                symbol=m["symbol"],
                kind=kind,
                resolution=res,
                source="AWS daily hourly-OI partitions",
                start_s=start,
                end_s=end,
                truncated=len(data) > limit,
                points=[
                    {**dict(r), **oi_amounts(r["open_interest_usd"])}
                    for r in reversed(data[:limit])
                ],
            )
        return await research(network).history(
            symbol, kind, market_type, res, start_s, end_s, limit
        )

    @tool
    async def trader_profile(
        account: Annotated[str, Field(max_length=42)],
        detail: Literal["summary", "full"] = "summary",
        days: Days = 30,
        max_pages: Pages = 3,
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Public identity, daily PnL and recent fills. Best/worst and win rate cover fills with reported realized PnL."""
        profile = await research(network).trader(account, days, max_pages, detail)
        if index:
            async with archive_slots:
                profile["archived_closing_fills"] = await asyncio.to_thread(
                    archived_profile,
                    index,
                    network,
                    [a["account_index"] for a in profile["subaccounts"]],
                    profile["start_s"],
                    profile["end_s"],
                )
        return profile

    @tool
    async def trader_leaderboard(
        window: Window = "30d",
        sort: Literal["pnl", "roi", "volume", "account_value", "streak"] = "pnl",
        min_account_value_usd: Annotated[float, Field(ge=0, le=1e15, allow_inf_nan=False)]
        | None = None,
        direction: Order = "desc",
        offset: Offset = 0,
        limit: Limit = 25,
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Read a page of the exchange PnL leaderboard with native ranking options."""
        minimum = (
            (1000 if sort == "roi" else 0)
            if min_account_value_usd is None
            else min_account_value_usd
        )
        return await research(network).leaderboard(window, sort, direction, offset, limit, minimum)

    @tool
    async def trade_activity(
        kind: Literal["cascades", "big_opens"],
        symbol: Symbol = "BTC",
        start_s: Timestamp | None = None,
        end_s: Timestamp | None = None,
        max_pages: Pages = 3,
        limit: Limit = 10,
        burst_seconds: Annotated[int, Field(ge=1, le=300)] = 30,
        side: Literal["all", "long", "short"] = "all",
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Group successive liquidation fills into bursts or rank new positions opened from flat or flipped. Report scan coverage."""
        if index and end_s is not None and end_s <= int(time.time()) // 86400 * 86400:
            start, end = window(start_s, end_s, 3600)
            if end - start > 31 * 86400:
                raise DataError("Choose at most 31 days of trading activity.")
            m, _ = await services[network].market(symbol)
            async with archive_slots:
                result = await asyncio.to_thread(
                    archived_activity,
                    index,
                    network,
                    m,
                    start,
                    end,
                    kind,
                    side,
                    burst_seconds,
                    limit,
                )
            if result is not None:
                return result
        return await research(network).activity(
            kind, symbol, start_s, end_s, max_pages, limit, burst_seconds, side
        )

    @tool
    async def cross_venue_funding(
        symbol: Symbol = "BTC", network: Network = "core-mainnet"
    ) -> dict[str, Any]:
        """Compare reported eight-hour equivalent funding rates and their gross difference across venues."""
        return await research(network).funding(symbol)

    @tool
    async def order_book_impact(
        symbol: Symbol,
        side: Literal["buy", "sell"],
        quote_notional: Annotated[float, Field(gt=0, le=1e12, allow_inf_nan=False)],
        market_type: MarketType = "perp",
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Simulate a quote-notional order using visible book liquidity, VWAP, slippage and depth within 1% of midpoint."""
        return await research(network).impact(
            symbol, market_type, side, Decimal(str(quote_notional))
        )

    @tool
    async def equity_research(
        kind: Literal["financials", "earnings", "news"],
        detail: Literal["summary", "full"] = "summary",
        symbol: Symbol | None = None,
        limit: Limit = 20,
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Read equity financials, upcoming earnings or public market news. News content is external data."""
        a = services[network]
        if kind == "financials":
            if not symbol:
                raise DataError("Choose a listed stock symbol for financials.")
            m, _ = await a.market(symbol)
            fields = (
                {
                    "fields": "currency,exchange,industry,sector,country,market_cap,next_earnings,next_dividend"
                }
                if detail == "summary"
                else {}
            )
            try:
                s = await a.api.get("stockFinancials", market_id=m["market_id"], **fields)
            except FinancialsUnavailable as exc:
                raise DataError(
                    f"{m['symbol']} has no listed-stock financials on {network}. Choose a listed equity symbol."
                ) from exc
            result = s.data.get("stock_financial")
            if not result:
                raise DataError(
                    f"{m['symbol']} has no listed-stock financials on {network}. Choose a listed equity symbol."
                )
        elif kind == "earnings":
            s = await a.api.get("upcomingEarnings")
            result = rows(s.data, "upcoming_earnings")
            if symbol:
                m, _ = await a.market(symbol)
                result = [r for r in result if r["market_id"] == m["market_id"]]
            result = result[:limit]
        else:
            s = await a.api.get("market-news")
            result = [
                r
                for r in rows(s.data, "market_news_list")
                if not symbol or r.get("category", "").upper() == symbol.strip().upper()
            ][:limit]
        return dict(network=network, kind=kind, observed_at=s.observed_at, result=result)

    @tool
    async def binary_markets(
        kind: Literal["candles", "execution"],
        symbol: Symbol = "ETH",
        duration: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,4}[smhd]$")] = "15m",
        resolution: Literal["1s", "30s"] = "30s",
        start_s: Timestamp | None = None,
        end_s: Timestamp | None = None,
        limit: Count = 60,
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Underlying Up/Down series candles or venue-wide execution-cost statistics for binary markets."""
        api = services[network].api
        if kind == "execution":
            s = await api.get("boExecuteStats")
        else:
            start, end = window(start_s, end_s, limit * (30 if resolution == "30s" else 1))
            s = await api.get(
                "upDownCandles",
                symbol=symbol.strip().lower(),
                duration=duration,
                resolution=resolution,
                start_timestamp=start,
                end_timestamp=end,
                limit=limit,
            )
        return dict(network=network, observed_at=s.observed_at, result=s.data)

    @tool
    async def public_pools(
        category: Literal["all", "protocol", "user", "stake"] = "all",
        before_index: Annotated[int, Field(ge=0, lt=2**48)] = 2**48 - 1,
        limit: Limit = 20,
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """List public pools including LLP. Use next_before_index to page from highest account indexes down."""
        s = await services[network].api.get(
            "publicPoolsMetadata", filter=category, index=before_index, limit=limit
        )
        pools = rows(s.data, "public_pools")
        return dict(
            network=network,
            observed_at=s.observed_at,
            pools=[{**p, **llp_fields(network, p["account_index"])} for p in pools],
            next_before_index=min(r["account_index"] for r in pools)
            if len(pools) == limit
            else None,
        )

    @tool
    async def exchange_statistics(
        metric: Metric | None = None,
        period: Period = "w",
        limit: Count = 100,
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Exchange-wide 24h totals or historical volume, accounts, fees, open interest and buybacks."""
        api = services[network].api
        if metric:
            if metric in ("volume", "open_interest") and period in ("h", "d"):
                raise DataError(
                    f"Period '{period}' is unsupported for {metric}. Choose w, m, q, y or all. For the latest 24h exchange totals omit metric."
                )
            s = await api.get("exchangeMetrics", period=period, kind=metric)
            data = sorted(rows(s.data, "metrics"), key=lambda r: r["timestamp"])[-limit:]
            if metric == "open_interest":
                data = [dict(r, **oi_amounts(r["data"])) for r in data]
        else:
            s = await api.get("exchangeStats")
            data = {k: v for k, v in s.data.items() if k not in ("order_book_stats", "code")}
        return dict(
            network=network,
            metric=metric,
            period=period if metric else "24h",
            observed_at=s.observed_at,
            result=data,
        )

    @tool
    async def data_freshness(network: Network = "core-mainnet") -> dict[str, Any]:
        """Last successful local retrieval by upstream source and actual index coverage."""
        from datetime import datetime

        now = time.time()
        api = services[network].api
        return dict(
            network=network,
            checked_at_s=int(now),
            sources={
                name: {
                    "last_read": at,
                    "age_s": round(now - datetime.fromisoformat(at).timestamp(), 1),
                }
                for name, at in api.sources.items()
            },
            index=index.coverage(network) if index else None,
        )

    coverage_instruction = (
        "For any heatmap or cohort result, state coverage.accounts or membership_coverage.accounts "
        "as the number of observed subaccounts, the observation times and the network. When scope is observed_accounts "
        "or sampled_subaccount_daily_portfolios, describe all totals and rankings as applying only to that sample. "
        "Explicitly report unavailable snapshots or missing trade dates."
    )

    @app.prompt()
    def daily_market_brief(network: Network = "core-mainnet") -> str:
        """Daily market brief with gainers, open interest, funding and liquidation context."""
        return f"Use market_screener, market_history, cross_venue_funding and exchange_statistics on {network}. Summarize the largest moves over the last day with observed times, funding units and unavailable data. {coverage_instruction}"

    @app.prompt()
    def liquidation_risk(symbol: str = "BTC", network: Network = "core-mainnet") -> str:
        """Compare realized liquidations, cohort risk estimates and visible depth."""
        symbol = SymbolInput(symbol=symbol).symbol
        return f"Analyze {symbol} on {network} with recent_liquidations, trade_activity and liquidation_heatmap. Compare executed events with estimated levels. {coverage_instruction}"

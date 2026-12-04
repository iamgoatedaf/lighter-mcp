"""Public queries on locally indexed market observations."""

from __future__ import annotations

import asyncio
import time
from datetime import date, datetime, timezone
from decimal import ROUND_CEILING, Decimal
from typing import Annotated, Any, Literal

from pydantic import Field

from .analytics import DataError, MarketType, Network, number
from .market_research import Research
from .position_index import PositionIndex
from .research_tools import Limit, Pages, Symbol, Timestamp
from .trade_archive import archive_flow, cohort_flow, scores


def utc_day(value: str) -> int:
    try:
        day = date.fromisoformat(value)
    except ValueError as exc:
        raise DataError("Supply a UTC date in YYYY-MM-DD format.") from exc
    return int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp())


def register_index_tools(app, services, annotations, index):
    tool = app.tool(annotations=annotations, structured_output=True)
    slots = asyncio.Semaphore(2)

    async def read(func, *args):
        if index is None:
            raise DataError("Start the local analytics server with --index-db to enable the index.")
        async with slots:
            return await asyncio.to_thread(func, *args)

    @tool
    async def liquidation_heatmap(
        symbol: Symbol = "BTC",
        price_bin_width: Annotated[float, Field(gt=0, le=1e9, allow_inf_nan=False)] | None = None,
        limit: Limit | None = None,
        max_age_hours: Annotated[int, Field(ge=1, le=168)] = 24,
        network: Network = "core-mainnet",
        detail: Literal["summary", "full"] = "summary",
        bin_limit: Annotated[int, Field(ge=1, le=500)] | None = None,
    ) -> dict[str, Any]:
        """Summary shows 12 highest-notional bins and 3 nearest/largest positions. Full allows up to 500 bins. Cite account coverage and time."""
        m, at = await services[network].market(symbol)
        mark = float(number(m["mark_price"]))
        if mark <= 0:
            raise DataError("The market needs a positive mark.")
        tick = Decimal(1).scaleb(-int(m["price_decimals"]))
        minimum = max(
            tick,
            (number(m["mark_price"]) / 10000 / tick).to_integral_value(rounding=ROUND_CEILING)
            * tick,
        )
        if price_bin_width is None:
            price_bin_width = float(
                max(
                    minimum,
                    (number(m["mark_price"]) / 1000 / tick).to_integral_value(
                        rounding=ROUND_CEILING
                    )
                    * tick,
                )
            )
        elif number(price_bin_width) < minimum:
            raise DataError(
                f"price_bin_width must be at least {minimum:f} for {m['symbol']} (one basis point of mark, rounded up to the price tick)."
            )
        result = await read(
            PositionIndex.heatmap,
            index,
            network,
            m["symbol"],
            mark,
            price_bin_width,
            limit or (3 if detail == "summary" else 10),
            max_age_hours * 3600,
            bin_limit or (12 if detail == "summary" else 500),
            detail,
        )
        return dict(
            result,
            mark_observed_at=at,
            price_bin_width=price_bin_width,
            min_price_bin_width=float(minimum),
        )

    @tool
    async def cohort_positioning(
        symbol: Symbol = "BTC",
        group_by: Literal["equity", "pnl"] = "equity",
        as_of_s: Timestamp | None = None,
        compare_s: Timestamp | None = None,
        max_age_hours: Annotated[int, Field(ge=1, le=168)] = 24,
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Long/short exposure, directional consensus and matched-account changes for equity or 24h wallet PnL cohorts."""
        m, _ = await services[network].market(symbol)
        at = int(time.time()) if as_of_s is None else as_of_s
        if at > int(time.time()) or (compare_s is not None and compare_s >= at):
            raise DataError("Use past observation times with compare_s earlier than as_of_s.")
        return await read(
            PositionIndex.compare,
            index,
            network,
            m["symbol"],
            group_by,
            at,
            compare_s,
            max_age_hours * 3600,
        )

    @tool
    async def cohort_trade_flows(
        symbol: Symbol = "BTC",
        day: str | None = None,
        group_by: Literal["equity", "pnl"] = "equity",
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Net executed buy/sell USD by cohort using membership observed before the selected UTC trading day."""
        tomorrow = int(time.time()) // 86400 * 86400
        start = utc_day(day) if day else tomorrow - 86400
        if start >= tomorrow:
            raise DataError("Select a completed UTC day.")
        m, _ = await services[network].market(symbol)
        return await read(cohort_flow, index, network, m["market_id"], start, group_by)

    @tool
    async def trade_flow(
        symbol: Symbol = "BTC",
        start_s: Timestamp | None = None,
        end_s: Timestamp | None = None,
        source: Literal["archive", "recent"] = "archive",
        max_pages: Pages = 3,
        interval: Literal["1m", "5m", "1h", "1d"] = "1h",
        price_bin_width: Annotated[float, Field(ge=1e-12, le=1e9, allow_inf_nan=False)] = 100,
        limit: Limit = 25,
        market_type: MarketType = "perp",
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Taker buy/sell USD, cumulative volume delta and highest-volume price bins. Archive defaults to yesterday UTC. Recent uses the last five completed minutes."""
        boundary = 60 if source == "recent" else 86400
        end = int(time.time()) // boundary * boundary if end_s is None else end_s
        start = end - (300 if source == "recent" else 86400) if start_s is None else start_s
        step = {"1m": 60, "5m": 300, "1h": 3600, "1d": 86400}[interval]
        if (
            start < 0
            or end > time.time()
            or end <= start
            or start % 60
            or end % 60
            or end - start > step * 1500
            or end - start > 366 * 86400
        ):
            raise DataError(
                "Use past minute-aligned bounds, at most 1,500 time buckets and 366 days."
            )
        m, _ = await services[network].market(symbol, market_type)
        if source == "recent":
            result = await Research(services[network]).recent_flow(
                m, start, end, step, price_bin_width, limit, max_pages
            )
        else:
            result = await read(
                archive_flow, index, network, m, start, end, step, price_bin_width, limit
            )
        return dict(result, network=network, symbol=m["symbol"])

    @tool
    async def trader_scores(
        first_day: str | None = None,
        last_day: str | None = None,
        group_by: Literal["account", "wallet"] = "account",
        sort: Literal[
            "copy_score", "win_rate", "realized_usd", "execution_sharpe", "equity_sharpe"
        ] = "copy_score",
        min_volume_usd: Annotated[float, Field(ge=0, le=1e15, allow_inf_nan=False)] | None = None,
        max_maker_volume_share: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]
        | None = None,
        min_closed_fills: Annotated[int, Field(ge=1, le=1000000)] = 10,
        limit: Limit = 25,
        network: Network = "core-mainnet",
    ) -> dict[str, Any]:
        """Rank traders for inclusive UTC dates. Report fill win rate alongside distinct closing orders and fills that flattened or flipped exposure when available. These counts cannot establish whether a trader is a bot."""
        last = utc_day(last_day) if last_day else int(time.time()) // 86400 * 86400 - 86400
        first = utc_day(first_day) if first_day else last - 6 * 86400
        if first > last or last + 86400 > time.time() or last - first >= 366 * 86400:
            raise DataError("Choose up to 366 completed UTC days in chronological order.")
        return await read(
            scores,
            index,
            network,
            first,
            last + 86400,
            min_closed_fills,
            limit,
            sort,
            group_by,
            min_volume_usd,
            max_maker_volume_share,
        )

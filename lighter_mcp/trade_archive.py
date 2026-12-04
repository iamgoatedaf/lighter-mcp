"""Build daily aggregates from a Lighter public trade Parquet. Raw files stay operator-side."""

from __future__ import annotations

import shutil
import tempfile
from contextlib import ExitStack
from datetime import date, datetime, timezone
from pathlib import Path

import duckdb
from filelock import FileLock

from .analytics import LLP_ACCOUNT_INDEX, llp_fields
from .public_api import DataError


def query(conn, sql, args=()):
    result = conn.execute(sql, args)
    fields = [x[0] for x in result.description]
    return [dict(zip(fields, row, strict=True)) for row in result.fetchall()]


TABLES = ("accounts", "flow", "events", "maker", "closing_orders")


def write_score_partitions(raw_path, folder, day, expected_rows):
    maker = folder / "maker.parquet"
    orders = folder / "closing_orders.parquet"
    if maker.is_file() and orders.is_file():
        return
    with (
        tempfile.TemporaryDirectory(dir=folder) as work,
        duckdb.connect(config={"threads": 2}) as db,
    ):
        stage = Path(work)
        raw = db.read_parquet(str(raw_path))
        raw.create_view("raw_trades")
        start = (
            int(
                datetime.combine(
                    date.fromisoformat(day), datetime.min.time(), timezone.utc
                ).timestamp()
            )
            * 1000
        )
        count, unique, low, high = db.execute(
            "SELECT count(*),count(distinct id),min(timestamp),max(timestamp) FROM raw_trades"
        ).fetchone()
        if (
            not count
            or count != expected_rows
            or unique != count
            or low < start
            or high >= start + 86400000
        ):
            raise ValueError(
                "Score input must match the date and distinct trade count of the imported partition."
            )
        if not maker.is_file():
            db.execute(
                """COPY (SELECT if(is_maker_ask,ask_account_id,bid_account_id) AS idx,
            sum(usdc_amount)/1000000.0 AS maker_usd FROM raw_trades
            WHERE lower(trade_type) IN ('trade','liquidation') GROUP BY 1 ORDER BY idx)
            TO ? (FORMAT parquet,COMPRESSION zstd)""",
                [str(stage / maker.name)],
            )
            (stage / maker.name).replace(maker)
        if not orders.is_file():
            # Older exports may omit order IDs. Their fills still describe changes in exposure.
            ask = "ask_id" if "ask_id" in raw.columns else "NULL::BIGINT"
            bid = "bid_id" if "bid_id" in raw.columns else "NULL::BIGINT"
            db.execute(
                f"""COPY (WITH closing_legs AS (
                  SELECT public_market_index AS market, size, leg.*
                  FROM raw_trades, LATERAL (VALUES
                    (ask_account_id, true, {ask}, ask_account_pnl,
                     if(is_maker_ask,maker_position_size_before,taker_position_size_before)),
                    (bid_account_id, false, {bid}, bid_account_pnl,
                     -if(is_maker_ask,taker_position_size_before,maker_position_size_before))
                  ) leg(idx,seller,oid,pnl,exposure_before)
                  WHERE lower(trade_type) IN ('trade','liquidation') AND market_id BETWEEN 0 AND 254
                    AND exposure_before > 0 AND pnl IS NOT NULL
                ) SELECT idx,market,seller,if(oid>0,oid,NULL) AS order_id,
                    count(*) AS fills, sum(pnl)::DECIMAL(38,0) AS pnl_units,
                    countif(size<exposure_before) AS partial_reductions,
                    countif(size=exposure_before) AS flattened,
                    countif(size>exposure_before) AS flipped
                  FROM closing_legs GROUP BY ALL ORDER BY idx,market,seller,order_id)
                  TO ? (FORMAT parquet,COMPRESSION zstd)""",
                [str(stage / orders.name)],
            )
            (stage / orders.name).replace(orders)


def import_day(index, net, day, path):
    if net not in ("core-mainnet", "rh-mainnet") or date.fromisoformat(day).isoformat() != day:
        raise ValueError("Invalid partition.")
    with FileLock(str(index.path.parent / f"{net}-{day}.lock")), ExitStack() as cleanup:
        return _import_day(index, net, day, path, cleanup)


def _import_day(index, net, day, path, cleanup):
    """Validate, aggregate, then atomically publish a partition by updating its manifest."""
    if net not in ("core-mainnet", "rh-mainnet"):
        raise ValueError("Unknown deployment.")
    start = int(
        datetime.combine(date.fromisoformat(day), datetime.min.time(), timezone.utc).timestamp()
    )
    with index.db() as db:
        existing = db.execute(
            "SELECT rows,folder FROM days WHERE net=? AND day=?", (net, day)
        ).fetchone()
        if existing and all(
            (Path(existing["folder"]) / (t + ".parquet")).is_file()
            for t in ("accounts", "flow", "events")
        ):
            write_score_partitions(path, Path(existing["folder"]), day, existing["rows"])
            return {
                "day": day,
                "source_trades": existing["rows"],
                "network": net,
                "already_imported": True,
            }
    path = Path(path).resolve(strict=True)
    root = index.path.parent / "trade-aggregates" / net
    root.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=day + "-", dir=root))
    cleanup.callback(shutil.rmtree, folder, ignore_errors=True)
    with duckdb.connect(config={"threads": 4}) as c:
        c.execute("SET TimeZone='UTC'")
        # public_market_index is deployment-wide (market_id is the internal index).
        c.read_parquet(str(path)).create_view("raw")
        n, lo, hi, unique = c.execute(
            "SELECT count(*),min(timestamp),max(timestamp),count(distinct id) FROM raw"
        ).fetchone()
        if not n or unique != n or lo < start * 1000 or hi >= (start + 86400) * 1000:
            raise ValueError(
                "Expected a complete single UTC date with unique trade ids in milliseconds."
            )
        c.execute("""CREATE TEMP VIEW fills AS SELECT *, usdc_amount/1000000.0 AS quote,
            (timestamp//60000)*60 AS minute_s FROM raw WHERE lower(trade_type) IN ('trade','liquidation')""")
        c.execute(
            """COPY (SELECT public_market_index AS market,minute_s,price AS ticks,
            sum(if(is_maker_ask,quote,0)) AS buy_usd,sum(if(is_maker_ask,0,quote)) AS sell_usd,
            sum(if(is_maker_ask,size,0)) AS buy_lots,sum(if(is_maker_ask,0,size)) AS sell_lots,count(*) AS fills
            FROM fills GROUP BY ALL ORDER BY market,minute_s,ticks) TO ? (FORMAT parquet,COMPRESSION zstd)""",
            [str(folder / "flow.parquet")],
        )
        c.execute("""CREATE TEMP VIEW legs AS
            SELECT id,timestamp,market_id,minute_s,public_market_index market,ask_account_id idx, quote, true seller,
            ask_account_pnl AS pnl, market_id BETWEEN 0 AND 254 AND if(is_maker_ask,maker_position_size_before,taker_position_size_before)>0 closed
            FROM fills UNION ALL
            SELECT id,timestamp,market_id,minute_s,public_market_index,bid_account_id,quote,false,bid_account_pnl,
            market_id BETWEEN 0 AND 254 AND if(is_maker_ask,taker_position_size_before,maker_position_size_before)<0 FROM fills""")
        c.execute(
            """COPY (SELECT CAST(to_timestamp(minute_s) AS DATE) AS day,idx,market,sum(quote) turnover_usd,
            sum(if(seller,-quote,quote)) signed_quote_usd,
            sum(CASE WHEN closed THEN pnl END)/1000000.0 realized_usd,
            count(*) FILTER (WHERE closed AND pnl IS NOT NULL) closed_fills,
            count(*) FILTER (WHERE closed AND pnl>0) wins,
            arg_max(struct_pack(trade_id:=id,timestamp_ms:=timestamp,realized_usd:=pnl/1000000.0),pnl) FILTER (WHERE closed) best_fill,
            arg_min(struct_pack(trade_id:=id,timestamp_ms:=timestamp,realized_usd:=pnl/1000000.0),pnl) FILTER (WHERE closed) worst_fill FROM legs GROUP BY ALL ORDER BY idx,market)
            TO ? (FORMAT parquet,COMPRESSION zstd)""",
            [str(folder / "accounts.parquet")],
        )
        c.execute(
            """COPY (WITH opening AS (
            SELECT id,timestamp,public_market_index AS market,leg.idx,leg.side,
                leg.signed_before+size AS opened_lots,quote*(leg.signed_before+size)/nullif(size,0) AS usd
            FROM fills, LATERAL (VALUES
              (bid_account_id,'long',if(is_maker_ask,taker_position_size_before,maker_position_size_before)),
              (ask_account_id,'short',-if(is_maker_ask,maker_position_size_before,taker_position_size_before))
            ) leg(idx,side,signed_before)
            WHERE market_id BETWEEN 0 AND 254 AND lower(trade_type)='trade'
                AND leg.signed_before<=0 AND leg.signed_before+size>0)
            SELECT *, 'big_opens' AS kind FROM opening
            UNION ALL SELECT id,timestamp,public_market_index,NULL,NULL,NULL,quote,'cascades' FROM fills
                WHERE lower(trade_type)='liquidation' ORDER BY market,timestamp)
            TO ? (FORMAT parquet,COMPRESSION zstd)""",
            [str(folder / "events.parquet")],
        )
        identities = c.execute("SELECT DISTINCT idx FROM legs").fetchall()
        if not c.execute("SELECT count(*) FROM fills").fetchone()[0]:
            raise ValueError("No supported trade types found.")
    write_score_partitions(path, folder, day, n)
    with index.db() as db:
        db.executemany(
            "INSERT INTO traders(net,idx,last_day) VALUES(?,?,?) ON CONFLICT(net,idx) DO UPDATE SET last_day=max(last_day,excluded.last_day)",
            ((net, idx, day) for (idx,) in identities),
        )
        db.execute(
            "INSERT OR REPLACE INTO days VALUES(?,?,?,?)", (net, day, n, str(folder.resolve()))
        )
    cleanup.pop_all()
    return {"day": day, "source_trades": n, "network": net}


def archive_flow(index, net, market, start, end, step, width, limit):
    paths, days = index.partition_paths(net, start, end, "flow")
    coverage = dict(
        imported_days=days,
        complete_days=len(days) == (end - 1) // 86400 - start // 86400 + 1,
        start_s=start,
        end_s=end,
        source="completed UTC trade partitions",
    )
    if not paths:
        return dict(coverage=coverage, series=[], footprint=[])
    tick_scale = 10 ** int(market["price_decimals"])
    lot_scale = 10 ** int(market["size_decimals"])
    with duckdb.connect(config={"threads": 2}) as c:
        c.read_parquet(paths).create_view("flow")
        c.execute(
            """CREATE TEMP TABLE scoped AS SELECT * FROM flow WHERE market=? AND minute_s>=? AND minute_s<?""",
            [market["market_id"], start, end],
        )
        data = query(
            c,
            """WITH s AS (SELECT minute_s//?*? AS time_s,sum(buy_usd) buy_usd,sum(sell_usd) sell_usd,
            sum(buy_lots-sell_lots)/? delta_base,sum(fills)::BIGINT fills FROM scoped GROUP BY 1)
            SELECT *,sum(delta_base) OVER(ORDER BY time_s) cvd_base,sum(buy_usd-sell_usd) OVER(ORDER BY time_s) cvd_usd FROM s ORDER BY time_s""",
            [step, step, lot_scale],
        )
        footprint = query(
            c,
            """SELECT floor(ticks/?/?) * ? AS price_low,sum(buy_usd) buy_usd,sum(sell_usd) sell_usd,
            sum(fills)::BIGINT fills FROM scoped GROUP BY 1 ORDER BY sum(buy_usd+sell_usd) DESC LIMIT ?""",
            [tick_scale, width, width, limit],
        )
    return dict(
        coverage=coverage,
        bucket_seconds=step,
        price_bin_width=width,
        series=data,
        footprint=footprint,
    )


def scores(
    index, net, start, end, min_fills, limit, sort, group, min_volume_usd=None, max_maker_share=None
):
    paths, days = index.partition_paths(net, start, end, "accounts")
    if min_volume_usd is None:
        min_volume_usd = 10_000 if sort == "copy_score" else 0
    if max_maker_share is None:
        max_maker_share = 0.8 if sort == "copy_score" else 1.0
    maker_files = [Path(p).with_name("maker.parquet") for p in paths]
    maker_paths = [str(p) for p in maker_files if p.is_file()]
    maker_complete = bool(paths) and len(maker_paths) == len(paths)
    order_files = [Path(p).with_name("closing_orders.parquet") for p in paths]
    order_coverage = bool(paths) and all(p.is_file() for p in order_files)
    output = dict(
        network=net,
        min_volume_usd=min_volume_usd,
        max_maker_volume_share=max_maker_share,
        maker_data_complete_for_imported_days=maker_complete,
        requested_days=(end - start) // 86400,
        imported_day_count=len(days),
        imported_days=days,
        start_s=start,
        end_s=end,
        group_by=group,
        complete_days=len(days) == (end - start) // 86400,
        win_rate_basis="closing fills with reported realized PnL",
        closing_activity_complete_for_imported_days=order_coverage,
        closing_activity_basis=(
            "Each execution reducing exposure counts as a closing fill. Orders combine closing fills "
            "in the imported dates by subaccount, market, side and venue order ID. An order wins when "
            "their summed realized PnL is positive. Order counts omit unknown IDs. Flattened and flipped "
            "count executions ending the prior position, without measuring its lifetime PnL. "
            "Fill win rate does not identify automated trading."
        ),
        execution_sharpe_basis="sqrt(365) * mean/stdev of consecutive active UTC daily realized PnL / turnover, zero risk-free rate",
        equity_sharpe_basis="daily venue ROI or operator-provided daily portfolio returns; consecutive dates required",
        copy_score_basis="100 * (wins+1)/(closed_fills+2) * (profitable_days+1)/(active_days+2) * profit_weight. profit_weight = positive realized USD / (positive realized USD + 1000), zero for losses. Descriptive only.",
    )
    if not paths:
        return dict(
            output,
            results=[],
            coverage_message="No trade partitions imported for the selected dates.",
        )
    if not maker_complete and max_maker_share < 1:
        raise DataError(
            "Maker turnover is unavailable for some imported days. Re-sync those dates or use max_maker_volume_share=1 for an unfiltered ranking."
        )
    with duckdb.connect(config={"threads": 2}) as c, index.db() as db:
        c.read_parquet(paths).create_view("legs")
        c.execute("CREATE TEMP TABLE wallets(idx BIGINT PRIMARY KEY,address VARCHAR)")
        wallets = [
            tuple(r)
            for r in db.execute(
                "SELECT idx,min(address) FROM accounts a JOIN captures b ON b.id=a.batch WHERE net=? GROUP BY idx HAVING count(DISTINCT address)=1",
                (net,),
            )
        ]
        if wallets:
            c.executemany("INSERT INTO wallets VALUES(?,?)", wallets)
        c.execute("CREATE TEMP TABLE returns(address VARCHAR,day DATE,roi DOUBLE)")
        returns = [
            tuple(r)
            for r in db.execute(
                "SELECT address,day,roi FROM returns WHERE net=? AND day>=date(?,'unixepoch') AND day<=date(?,'unixepoch')",
                (net, start, end - 1),
            )
        ]
        if returns:
            c.executemany("INSERT INTO returns VALUES(?,?,?)", returns)
        if group == "wallet":
            key = "w.address"
            join = "JOIN wallets w USING(idx)"
        else:
            key = "CAST(l.idx AS VARCHAR)"
            join = ""
        c.execute(f"""CREATE TEMP TABLE daily AS SELECT {key} AS trader,day,sum(closed_fills) closed,
            sum(wins) wins,sum(realized_usd) pnl,sum(turnover_usd) turnover FROM legs l {join} GROUP BY 1,2""")
        output["observed_traders"] = c.execute(
            "SELECT count(distinct trader) FROM daily"
        ).fetchone()[0]
        output["unmapped_account_indices"] = (
            c.execute(
                "SELECT count(distinct idx) FROM legs ANTI JOIN wallets USING(idx)"
            ).fetchone()[0]
            if group == "wallet"
            else None
        )
        if sort not in (
            "copy_score",
            "win_rate",
            "realized_usd",
            "execution_sharpe",
            "equity_sharpe",
        ):
            raise ValueError("Unknown score")
        c.execute("CREATE TEMP TABLE role_totals(trader VARCHAR,maker_usd DOUBLE)")
        if maker_complete:
            c.read_parquet(maker_paths).create_view("maker")
            c.execute(
                f"INSERT INTO role_totals SELECT {key}, sum(maker_usd) FROM maker l {join} GROUP BY 1"
            )
        data = query(
            c,
            f"""WITH stats AS (SELECT trader,sum(closed)::BIGINT closed_fills,sum(wins)::BIGINT wins,
            sum(pnl) realized_usd,sum(turnover) AS volume_usd,count(*) active_days, count(*) FILTER(WHERE pnl>0) profitable_days,
            CASE WHEN count(pnl/NULLIF(turnover,0))=date_diff('day',min(day),max(day))+1
                THEN sqrt(365)*avg(pnl/nullif(turnover,0))/nullif(stddev_samp(pnl/nullif(turnover,0)),0) END execution_sharpe
            FROM daily GROUP BY trader HAVING sum(closed)>=? AND sum(turnover)>=?),
            eq AS (SELECT address,count(*) AS equity_return_days, CASE WHEN count(*)=date_diff('day',min(day),max(day))+1 THEN sqrt(365)*avg(roi)/nullif(stddev_samp(roi),0) END equity_sharpe FROM returns GROUP BY address),
            sc AS (SELECT stats.*,CASE WHEN ? THEN coalesce(role_totals.maker_usd,0)/nullif(volume_usd,0) END AS maker_volume_share,wins/nullif(closed_fills,0) win_rate,
            greatest(realized_usd,0)/(greatest(realized_usd,0)+1000) AS profit_weight,
            100*(wins+1)/(closed_fills+2)*(profitable_days+1)/(active_days+2)*profit_weight AS copy_score,eq.equity_sharpe,eq.equity_return_days
            FROM stats LEFT JOIN role_totals USING(trader) LEFT JOIN eq ON stats.trader=eq.address)
            SELECT * FROM sc WHERE {sort} IS NOT NULL AND (?=1 OR maker_volume_share<=?) ORDER BY {sort} DESC,trader LIMIT ?""",
            [min_fills, min_volume_usd, maker_complete, max_maker_share, max_maker_share, limit],
        )
        if order_coverage and data:
            ranked_ids = {r["trader"] for r in data}
            if group == "wallet":
                members = [(idx, addr) for idx, addr in wallets if addr in ranked_ids]
            else:
                members = [(int(key), key) for key in ranked_ids]
            c.execute("CREATE TEMP TABLE ranked_accounts(idx BIGINT PRIMARY KEY,trader VARCHAR)")
            c.executemany("INSERT INTO ranked_accounts VALUES (?,?)", members)
            c.read_parquet([str(p) for p in order_files]).create_view("order_parts")
            by_trader = query(
                c,
                """
                WITH orders AS (
                    SELECT trader,idx,market,seller,order_id,sum(pnl_units) pnl,
                           sum(fills) fills,sum(partial_reductions) partial_reductions,
                           sum(flattened) flattened,sum(flipped) flipped
                    FROM order_parts JOIN ranked_accounts USING(idx) GROUP BY ALL
                ) SELECT trader,count(order_id) AS distinct_closing_orders,
                         countif(order_id IS NOT NULL AND pnl>0) AS profitable_closing_orders,
                         profitable_closing_orders/nullif(distinct_closing_orders,0) AS known_order_win_rate,
                         sum(if(order_id IS NULL,fills,0))::BIGINT AS fills_without_order_id,
                         sum(partial_reductions)::BIGINT AS partial_reductions,
                         sum(flattened)::BIGINT AS flattened,sum(flipped)::BIGINT AS flipped
                  FROM orders GROUP BY trader""",
            )
            activity = {r.pop("trader"): r for r in by_trader}
        else:
            activity = {}
        for row in data:
            if group == "account":
                row.update(llp_fields(net, row["trader"]))
            row["closing_activity"] = activity.get(row["trader"])
    return dict(output, results=data)


def cohort_flow(index, net, market, start, group_by):
    members, coverage = index.snapshot(net, start, 86400)
    if not members:
        with index.db() as db:
            members = db.execute(
                "SELECT idx,equity,pnl FROM historical_equity WHERE net=? AND at=?", (net, start)
            ).fetchall()
        if members:
            coverage = dict(
                scope="sampled_subaccount_daily_portfolios",
                accounts=len(members),
                llp_observed=any(r["idx"] == LLP_ACCOUNT_INDEX for r in members),
                observed_from_s=start,
                observed_to_s=start,
                pnl_basis="venue subaccount total PnL during the previous UTC day",
            )
    paths, days = index.partition_paths(net, start, start + 86400, "accounts")
    output = dict(
        network=net,
        market_id=market,
        start_s=start,
        end_s=start + 86400,
        group_by=group_by,
        membership_coverage=coverage,
        imported_days=days,
        groups=[],
    )
    day = datetime.fromtimestamp(start, timezone.utc).date().isoformat()
    if not paths:
        raise DataError(
            f"No trade archive imported for {net} on {day} UTC. See data_freshness for imported days."
        )
    if not members:
        raise DataError(
            f"No historical cohort membership for {net} at the start of {day} UTC. Trade data exists for this day."
        )
    with duckdb.connect(config={"threads": 2}) as c:
        c.read_parquet(paths).create_view("legs")
        c.execute("CREATE TEMP TABLE cohorts(idx BIGINT,cohort VARCHAR)")
        c.executemany(
            "INSERT INTO cohorts VALUES(?,?)",
            [(r["idx"], index.cohort(r, group_by)) for r in members],
        )
        output["groups"] = query(
            c,
            """SELECT cohort,count(distinct idx) AS trading_accounts,
            sum((turnover_usd+signed_quote_usd)/2) AS bought_usd,sum((turnover_usd-signed_quote_usd)/2) AS sold_usd,
            sum(signed_quote_usd) AS net_bought_usd FROM legs JOIN cohorts USING(idx) WHERE market=? GROUP BY cohort ORDER BY cohort""",
            [market],
        )
    return output


def archived_activity(index, network, market, start, end, kind, side, burst, limit):
    paths, days = index.partition_paths(network, start, end, "events")
    if len(days) != (end - 1) // 86400 - start // 86400 + 1 or not all(
        Path(p).is_file() for p in paths
    ):
        return None
    with duckdb.connect(config={"threads": 2}) as c:
        c.read_parquet(paths).create_view("all_events")
        c.execute(
            "CREATE TEMP TABLE events AS SELECT * FROM all_events WHERE kind=? AND market=? AND timestamp>=? AND timestamp<?",
            [kind, market["market_id"], start * 1000, end * 1000],
        )
        if kind == "big_opens":
            results = query(
                c,
                """SELECT CAST(id AS VARCHAR) AS trade_id,timestamp AS timestamp_ms,idx AS account_index,side,
                opened_lots/? AS opened_base,usd FROM events WHERE ?='all' OR side=?
                ORDER BY usd DESC,timestamp,id,idx LIMIT ?""",
                [10 ** int(market["size_decimals"]), side, side, limit],
            )
            for r in results:
                r.update(llp_fields(network, r["account_index"]))
        else:
            results = query(
                c,
                """WITH gaps AS (SELECT *,timestamp-lag(timestamp) OVER(ORDER BY timestamp,id) AS gap FROM events),
                groups AS (SELECT *,sum(if(gap IS NULL OR gap>?,1,0)) OVER(ORDER BY timestamp,id) AS grp FROM gaps)
                SELECT min(timestamp) AS start_ms,max(timestamp) AS end_ms,count(*) AS fills,sum(usd) AS usd FROM groups
                GROUP BY grp HAVING count(*)>=2 ORDER BY usd DESC,start_ms LIMIT ?""",
                [burst * 1000, limit],
            )
    return dict(
        network=network,
        symbol=market["symbol"],
        kind=kind,
        coverage=dict(
            source="AWS trade partitions",
            start_s=start,
            end_s=end,
            imported_days=days,
            truncated=False,
        ),
        results=results,
    )


def archived_profile(index, network, indices, start, end):
    # Whole completed days only. The live result separately describes its moving window.
    start = (start + 86399) // 86400 * 86400
    end = end // 86400 * 86400
    if start >= end:
        return None
    paths, days = index.partition_paths(network, start, end, "accounts")
    if not paths:
        return dict(imported_days=days, closing_fills=None)
    with duckdb.connect(config={"threads": 2}) as c:
        c.read_parquet(paths, union_by_name=True).create_view("legs")
        if "best_fill" not in c.table("legs").columns:
            return None
        scoped = c.execute(
            """SELECT sum(closed_fills),sum(wins),sum(realized_usd) FROM legs WHERE idx IN (SELECT unnest(?))""",
            [indices],
        ).fetchone()
        extrema = {}
        for key, order in (("best_fill", "DESC"), ("worst_fill", "ASC")):
            found = query(
                c,
                f"""SELECT idx AS account_index,market AS market_id,CAST({key}.trade_id AS VARCHAR) AS trade_id,
                {key}.timestamp_ms AS timestamp_ms,{key}.realized_usd AS realized_usd FROM legs WHERE idx IN (SELECT unnest(?))
                AND {key} IS NOT NULL ORDER BY realized_usd {order},trade_id LIMIT 1""",
                [indices],
            )
            extrema[key] = (
                {**found[0], **llp_fields(network, found[0]["account_index"])} if found else None
            )
    return dict(
        first_utc_s=start,
        end_exclusive_s=end,
        imported_days=days,
        complete_days=len(days) == (end - start) // 86400,
        accounts=len(indices),
        closing_fills=scoped[0] or 0,
        win_rate=scoped[1] / scoped[0] if scoped[0] else None,
        realized_usd=scoped[2],
        **extrema,
    )

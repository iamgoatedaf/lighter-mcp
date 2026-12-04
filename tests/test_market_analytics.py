import json
import time
from decimal import Decimal

import duckdb
import pytest

from lighter_mcp.analytics import LLP_ACCOUNT_INDEX, Analytics
from lighter_mcp.index_tools import utc_day
from lighter_mcp.market_research import Research
from lighter_mcp.position_index import PositionIndex
from lighter_mcp.public_api import Snapshot
from lighter_mcp.trade_archive import (
    archive_flow,
    archived_activity,
    archived_profile,
    cohort_flow,
    import_day,
    scores,
)

NET = "core-mainnet"
DAY = "2026-01-01"
START = utc_day(DAY)
MARKET = dict(market_id=1, symbol="BTC", size_decimals=2, price_decimals=1)
ADDRESS = "0x" + "a" * 40


def observation(idx, size, side="long", price="90"):
    return dict(
        account_index=idx,
        address=ADDRESS,
        account_value_usd=50_000,
        ranking_pnl=200,
        positions=[
            dict(
                symbol="BTC",
                size=str(size),
                side=side,
                value_usd=str(size * 100),
                estimated_liquidation_price=price,
            )
        ],
    )


def test_dated_snapshots_and_fixed_membership(tmp_path):
    db = PositionIndex(tmp_path / "index.db")
    at = int(time.time()) - 100
    db.record(NET, at, "local", [observation(1, 2)])
    db.record(NET, at + 10, "local", [observation(1, 1, "short", "102"), observation(2, 2)])
    old, coverage = db.snapshot(NET, at, 60)
    assert coverage["scope"] == "observed_accounts" and len(old) == 1
    comparison = db.compare(NET, "BTC", "equity", at + 20, at, 60)
    group = comparison["comparison"]["groups"]["10k_to_1m"]
    assert group == dict(matched_accounts=1, change_net_base=-3)
    assert db.heatmap(NET, "BTC", 100, 10, 1, 3600)["nearest"][0]["account_index"] == 1
    with pytest.raises(ValueError, match="incomplete"):
        db.record(NET, at, "full", [observation(1, 1)], expected=2, full=True)
    exported = tmp_path / "snapshot.json"
    exported.write_text(
        json.dumps(
            dict(
                as_of_s=at,
                network=NET,
                complete=True,
                expected_accounts=1,
                accounts=[observation(3, 4)],
            )
        )
    )
    db.import_snapshot(exported)
    db.import_snapshot(exported)
    result, cov = db.snapshot(NET, at + 20, 60)
    assert cov["scope"] == "operator_full_export" and [r["idx"] for r in result] == [3]
    assert not db.snapshot("rh-mainnet", at + 20, 60)[0]


@pytest.fixture
def archive(tmp_path):
    index = PositionIndex(tmp_path / "test.db")
    parquet = tmp_path / "input.parquet"
    with duckdb.connect() as c:
        c.execute("""CREATE TABLE raw(id BIGINT,timestamp BIGINT,market_id INT,public_market_index BIGINT,
            price BIGINT,size BIGINT,usdc_amount BIGINT,trade_type VARCHAR,is_maker_ask BOOLEAN,
            ask_account_id BIGINT,bid_account_id BIGINT,maker_position_size_before BIGINT,
            taker_position_size_before BIGINT,ask_account_pnl BIGINT,bid_account_pnl BIGINT)""")
        c.executemany(
            "INSERT INTO raw VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    1,
                    START * 1000,
                    1,
                    1,
                    1000,
                    100,
                    100_000_000,
                    "trade",
                    True,
                    4,
                    7,
                    0,
                    -50,
                    0,
                    5_000_000,
                ),
                (
                    2,
                    START * 1000 + 500,
                    1,
                    1,
                    1000,
                    20,
                    20_000_000,
                    "liquidation",
                    False,
                    7,
                    4,
                    -100,
                    50,
                    -3_000_000,
                    1_000_000,
                ),
                (
                    3,
                    START * 1000 + 2000,
                    1,
                    1,
                    1000,
                    10,
                    10_000_000,
                    "liquidation",
                    True,
                    4,
                    7,
                    -80,
                    -10,
                    0,
                    -1_000_000,
                ),
            ],
        )
        c.execute("COPY raw TO ? (FORMAT PARQUET)", [str(parquet)])
    assert import_day(index, NET, DAY, parquet)["source_trades"] == 3
    assert import_day(index, NET, DAY, parquet)["already_imported"]
    return index


def test_trade_units_opening_flips_and_closing_legs(archive):
    flow = archive_flow(archive, NET, MARKET, START, START + 86400, 3600, 10, 2)
    row = flow["series"][0]
    assert (row["buy_usd"], row["sell_usd"], row["cvd_base"], row["cvd_usd"]) == (110, 20, 0.9, 90)
    assert flow["footprint"][0]["price_low"] == 100
    opens = archived_activity(
        archive, NET, MARKET, START, START + 86400, "big_opens", "long", 10, 2
    )
    assert [(e["opened_base"], e["usd"]) for e in opens["results"]] == [(0.5, 50)]
    bursts = archived_activity(archive, NET, MARKET, START, START + 86400, "cascades", "all", 10, 5)
    assert bursts["results"][0]["fills"] == 2 and bursts["results"][0]["usd"] == 30
    assert (
        archived_activity(
            archive, NET, MARKET, START - 86400, START + 86400, "big_opens", "all", 10, 1
        )
        is None
    )
    profile = archived_profile(archive, NET, [7], START, START + 86400)
    assert profile["closing_fills"] == 3 and profile["best_fill"]["trade_id"] == "1"
    assert profile["win_rate"] == pytest.approx(1 / 3)
    score = scores(archive, NET, START, START + 86400, 1, 5, "realized_usd", "account")
    acct = next(r for r in score["results"] if r["trader"] == "7")
    assert acct["realized_usd"] == 1 and acct["execution_sharpe"] is None
    assert score["observed_traders"] == 2 and score["complete_days"]
    assert not scores(archive, "rh-mainnet", START, START + 86400, 1, 5, "realized_usd", "account")[
        "results"
    ]


def test_flow_cohort_uses_historical_membership(archive):
    archive.record(NET, START - 1, "observed", [observation(7, 1)])
    outcome = cohort_flow(archive, NET, 1, START, "equity")
    data = outcome["groups"][0]
    assert data["trading_accounts"] == 1 and data["net_bought_usd"] == 90
    archive.record(NET, START + 30, "future", [observation(4, 1)])
    assert cohort_flow(archive, NET, 1, START, "equity") == outcome


class Quotes:
    network = "rh-mainnet"

    async def get(self, name, **params):
        if name == "orderBookDetails":
            return Snapshot({"order_book_details": [dict(MARKET, status="active")]}, "2026-01-01")
        if name == "orderBookOrders":
            return Snapshot(
                dict(
                    asks=[dict(price="110", remaining_base_amount="1")],
                    bids=[dict(price="100", remaining_base_amount="2")],
                ),
                "2026-01-01",
            )
        assert name == "market_stats/all"
        item = dict(symbol="BTC", market_id=1, daily_quote_token_volume="100", daily_price_change=1)
        return Snapshot(
            dict(
                markets=[
                    dict(item, best_bid_price="", best_ask_price=""),
                    dict(
                        item, symbol="ETH", market_id=0, best_bid_price="99", best_ask_price="101"
                    ),
                ]
            ),
            "2026-01-01",
        )


async def test_missing_quote_book_exhaustion_and_oi_source():
    research = Research(Analytics(Quotes()))
    result = await research.screener("perp", "spread_bps", "desc", 10)
    assert result["markets_observed"] == 2 and result["markets_with_metric"] == 1
    assert result["markets"][0]["spread_bps"] == "200"
    oi = await research.screener("perp", "open_interest_usd", "desc", 10, {"BTC": (500, START)})
    assert oi["markets"][0]["open_interest_source"] == "hourly_oi_archive"
    result = await research.impact("btc", "perp", "buy", Decimal(150))
    assert (
        result["vwap"] == "110" and not result["fully_filled"] and result["filled_quote"] == "110"
    )


async def test_real_time_flow_and_empty_trade_tape():
    from lighter_mcp.analytics import DataError, rows

    assert rows({"trades": None}, "trades") == []
    with pytest.raises(DataError):
        rows({}, "trades")

    class TradeTape:
        network = "core-mainnet"

        async def get(self, endpoint, **args):
            assert endpoint == "trades" and args["from"] == (START + 60) * 1000
            events = [
                dict(
                    type="trade",
                    trade_id=1,
                    timestamp=START * 1000 + 5,
                    is_maker_ask=True,
                    price="100",
                    size="1",
                    usd_amount="100",
                ),
                dict(
                    type="trade",
                    trade_id=2,
                    timestamp=START * 1000 + 6,
                    is_maker_ask=False,
                    price="90",
                    size="2",
                    usd_amount="180",
                ),
            ]
            return Snapshot(dict(trades=events), "time")

    report = await Research(Analytics(TradeTape())).recent_flow(
        MARKET, START, START + 60, 60, 10, 2, 1
    )
    assert report["series"][0]["cvd_base"] == -1 and report["series"][0]["cvd_usd"] == -80
    assert report["footprint"][0]["price_low"] == 90 and not report["coverage"]["truncated"]


def test_maker_share_exclusion_turnover_and_partition_upgrade(archive):
    # Account 4 makes both buys and sells. On the other side, account 7 always takes.
    def rank(**filters):
        return scores(archive, NET, START, START + 86400, 1, 5, "copy_score", "account", **filters)

    assert rank()["min_volume_usd"] == 10_000 and not rank()["results"]
    report = rank(min_volume_usd=0)
    assert report["max_maker_volume_share"] == 0.8 and report["imported_day_count"] == 1
    assert [(r["trader"], r["maker_volume_share"]) for r in report["results"]] == [("7", 0)]
    complete = rank(max_maker_share=1, min_volume_usd=0)
    assert {r["trader"]: r["volume_usd"] for r in complete["results"]} == {"7": 130, "4": 130}
    assert not rank(min_volume_usd=131)["results"]
    from pathlib import Path

    maker = Path(archive.partition_paths(NET, START, START + 86400, "maker")[0][0])
    maker.unlink()
    assert not rank(max_maker_share=1)["maker_data_complete_for_imported_days"]
    with pytest.raises(ValueError, match="Maker turnover is unavailable"):
        rank()
    import_day(archive, NET, DAY, archive.path.parent / "input.parquet")
    assert rank(min_volume_usd=0) == report
    row = report["results"][0]
    assert row["profit_weight"] == pytest.approx(1 / 1001)
    assert row["copy_score"] == pytest.approx(100 * 2 / 5 * 2 / 3 / 1001)


async def test_filtered_leaderboard_skips_dust_and_resumes_at_first_unread_rank():
    class Ranking:
        network = NET

        async def get(self, name, **q):
            start = q["offset"]
            page = [
                dict(rank=i + 1, account_value=2000 if i in (0, 101, 103) else 0.001)
                for i in range(start, min(105, start + q["limit"]))
            ]
            return Snapshot(dict(entries=page, total=105, updated_at=42), "time")

    research = Research(Analytics(Ranking()))
    one = await research.leaderboard("7d", "roi", "desc", 0, 2, 1000)
    assert [r["rank"] for r in one["entries"]] == [1, 102] and one["next_offset"] == 102
    two = await research.leaderboard("7d", "roi", "desc", 102, 2, 1000)
    assert [r["rank"] for r in two["entries"]] == [104] and two["next_offset"] is None


async def test_hourly_funding_magnitude_sign_and_daily_sampling():
    class Funding(Quotes):
        async def get(self, name, **params):
            if name == "fundings":
                return Snapshot(
                    {
                        "fundings": [
                            dict(timestamp=START, value="0.420", rate="0.0007", direction="short")
                        ]
                    },
                    "time",
                )
            return await super().get(name, **params)

    m = Research(Analytics(Funding()))
    for period in ("1h", "1d"):
        report = await m.history("btc", "funding", "perp", period, START, START + 3600, 1)
        assert report["rate_period"] == "1h"
        row = report["points"][0]
        assert not {"rate", "value", "direction"}.intersection(row)
        assert row["rate_pct_1h"] == "-0.0007" and row["payer_side"] == "short"
        assert row["payment_usd_per_base_1h"] == "0.420"


def test_missing_observations_are_distinct_from_zero_trades(archive):
    from lighter_mcp.public_api import DataError

    with pytest.raises(DataError, match="No indexed position snapshot"):
        archive.compare(NET, "BTC", "equity", START, None, 86400)
    with pytest.raises(DataError, match="No trade archive imported"):
        cohort_flow(archive, NET, 1, START - 86400, "equity")
    with pytest.raises(DataError, match="No historical cohort membership"):
        cohort_flow(archive, NET, 1, START, "equity")
    archive.record(NET, START, "observed", [observation(10, 2)])
    assert cohort_flow(archive, NET, 1, START, "equity")["groups"] == []


async def test_funding_screen_volume_filter_and_decimal_formatting():
    from lighter_mcp.analytics import funding_percent, oi_amounts

    class FundingQuotes(Quotes):
        async def get(self, name, **params):
            if name == "funding-rates":
                return Snapshot(
                    dict(
                        funding_rates=[
                            dict(symbol="BTC", exchange="one", rate=0.000047999999999999994),
                            dict(symbol="BTC", exchange="two", rate=-0.000001),
                        ]
                    ),
                    "time",
                )
            snap = await super().get(name, **params)
            if name == "market_stats/all":
                btc, eth = snap.data["markets"]
                btc.update(current_funding_rate=0.3, daily_quote_token_volume=0)
                eth.update(current_funding_rate=0.1, daily_quote_token_volume=12)
            return snap

    research = Research(Analytics(FundingQuotes()))
    for field in ("funding_current_pct", "rate_pct_1h"):
        screen = await research.screener("perp", field, "desc", 2)
        assert [r["symbol"] for r in screen["markets"]] == ["ETH"]
        screen = await research.screener("perp", field, "desc", 2, min_volume=0)
        assert [r["symbol"] for r in screen["markets"]] == ["BTC", "ETH"]
    rate = await research.funding("BTC")
    assert rate["rates"][0]["rate_pct_8h"] == "0.0048"
    assert rate["gross_spread_pct_points_8h"] == "0.0049"
    assert funding_percent("0.000000000000000012345") == "0.0000000000000012345"
    for data in (oi_amounts(200), oi_amounts(None, 100)):
        assert data["open_interest_usd"] == data["open_interest_usd_one_side"] == "100"
        assert data["open_interest_usd_both_sides"] == "200"


def test_heatmap_summary_keeps_totals_and_orders_bins_by_notional(tmp_path):
    index = PositionIndex(tmp_path / "coverage.sqlite")
    index.record(
        NET, int(time.time()), "local", [observation(i, i, price=str(i * 10)) for i in range(1, 21)]
    )
    summary = index.heatmap(NET, "BTC", 100, 10, 3, 3600, 12, "summary")
    full = index.heatmap(NET, "BTC", 100, 10, 10, 3600)
    assert summary["bins_truncated"] and len(summary["bins"]) == 12
    assert summary["bins"] == full["bins"][-12:]
    assert len(summary["nearest"]) == 3 and "address" not in summary["nearest"][0]
    assert full["nearest"][0]["address"] == ADDRESS
    assert summary["total_bins"] == full["total_bins"] == 20
    assert summary["coverage"] == full["coverage"]


def test_archived_snapshot_labels_llp_by_index_in_heatmap_and_cohorts(tmp_path):
    index = PositionIndex(tmp_path / "positions.sqlite")
    now = int(time.time())
    index.record(NET, now, "local", [observation(LLP_ACCOUNT_INDEX, 3), observation(1, 2)])
    for detail in ("full", "summary"):
        result = index.heatmap(NET, "BTC", 100, 10, 2, 3600, detail=detail)
        assert result["coverage"]["llp_observed"]
        for field in ("largest", "nearest"):
            assert [
                (p["account_index"], p.get("label"))
                for p in sorted(result[field], key=lambda p: p["account_index"])
            ] == [(1, None), (LLP_ACCOUNT_INDEX, "LLP")]
    group = index.cohorts(NET, "BTC", "equity", now, 3600)["groups"]["10k_to_1m"]
    assert group["accounts"] == 2 and group["long_usd"] == 500
    assert group["llp_member"] == {"account_index": LLP_ACCOUNT_INDEX, "label": "LLP"}


async def test_trader_profile_keeps_account_data_if_public_identity_is_unavailable():
    from lighter_mcp.public_api import PublicAccessUnavailable

    class RestrictedIdentity:
        network = "rh-mainnet"

        async def get(self, endpoint, **params):
            if endpoint == "publicProfiles":
                raise PublicAccessUnavailable("Public identity unavailable on rh-mainnet.")
            if endpoint == "pnl":
                return Snapshot({"pnl": [dict(timestamp=i, trade_pnl=i) for i in range(7)]}, "test")
            assert endpoint == "trades"
            return Snapshot({"trades": []}, "test")

    class Account:
        api = RestrictedIdentity()

        async def positions(self, value):
            return {"accounts": [dict(account_index=123, address=ADDRESS)]}

    report = await Research(Account()).trader("123", 7, 1)
    assert not report["profiles"] and "rh-mainnet" in report["profile_error"]
    assert report["address"] == ADDRESS
    part = report["subaccounts"][0]
    assert part["pnl_points_available"] == 7
    assert [row["timestamp"] for row in part["pnl_chart"]] == [0, 6]
    assert part["recent_fills"] == [] and part["coverage"]["matching_fills"] == 0


def test_closing_order_outcomes_across_days_and_wallet_subaccounts(archive, tmp_path):
    index = PositionIndex(tmp_path / "orders.sqlite")
    original = archive.path.parent / "input.parquet"
    with duckdb.connect() as db:
        db.read_parquet(str(original)).create_view("source")
        for offset, day in enumerate([DAY, "2026-01-02"]):
            raw = tmp_path / f"orders-{day}.parquet"
            db.sql(
                """
                SELECT * REPLACE (timestamp + ? AS timestamp,
                         if(id=1 AND ?, -7000000, bid_account_pnl) AS bid_account_pnl),
                         if(id=2 AND ?, 0, 42)::BIGINT AS ask_id, 42::BIGINT AS bid_id
                      FROM source""",
                params=[offset * 86400000, bool(offset), bool(offset)],
            ).write_parquet(str(raw))
            import_day(index, NET, day, raw)
    index.record(NET, START, "test", [observation(4, 1), observation(7, 1)])

    def get(group):
        return scores(index, NET, START, START + 2 * 86400, 1, 5, "realized_usd", group)

    report = get("account")
    a = next(r for r in report["results"] if r["trader"] == "7")
    assert a["closed_fills"] == 6
    assert a["closing_activity"] == dict(
        distinct_closing_orders=2,
        profitable_closing_orders=0,
        known_order_win_rate=0,
        fills_without_order_id=1,
        partial_reductions=2,
        flattened=2,
        flipped=2,
    )
    wallet = get("wallet")["results"][0]["closing_activity"]
    assert (
        wallet["distinct_closing_orders"] == 3
    )  # Same ID on another subaccount is a distinct order.
    assert wallet["profitable_closing_orders"] == 1
    assert wallet["known_order_win_rate"] == pytest.approx(1 / 3)
    assert wallet["fills_without_order_id"] == 1

    parts, _ = index.partition_paths(NET, START, START + 86400, "closing_orders")
    from pathlib import Path

    Path(parts[0]).unlink()
    incomplete = get("account")
    assert not incomplete["closing_activity_complete_for_imported_days"]
    assert all(r["closing_activity"] is None for r in incomplete["results"])
    import_day(index, NET, DAY, tmp_path / f"orders-{DAY}.parquet")
    assert get("account") == report


def test_closing_exposure_counts_survive_missing_order_ids(archive):
    report = scores(archive, NET, START, START + 86400, 1, 5, "realized_usd", "account")
    a = next(r for r in report["results"] if r["trader"] == "7")["closing_activity"]
    assert a["distinct_closing_orders"] == 0 and a["known_order_win_rate"] is None
    assert a["fills_without_order_id"] == 3
    assert (a["partial_reductions"], a["flattened"], a["flipped"]) == (1, 1, 1)

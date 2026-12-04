"""Transactional position snapshots and pre-aggregated trade history, partitioned by deployment."""

from __future__ import annotations

import asyncio
import json
import math
import sqlite3
import time
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .analytics import ADDRESS, LLP_ACCOUNT_INDEX, DataError, llp_fields, number


class PositionIndex:
    def __init__(self, path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as c:
            c.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS captures(id INTEGER PRIMARY KEY,net TEXT,at INTEGER,source TEXT,
                    full INTEGER,expected INTEGER,failed INTEGER);
                CREATE INDEX IF NOT EXISTS captures_time ON captures(net,at);
                CREATE TABLE IF NOT EXISTS accounts(batch INTEGER,idx INTEGER,address TEXT,equity REAL,pnl REAL,
                    positions TEXT, PRIMARY KEY(batch,idx));
                CREATE TABLE IF NOT EXISTS checkpoints(net TEXT PRIMARY KEY,rank_offset INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS traders(net TEXT,idx INTEGER,last_day TEXT,PRIMARY KEY(net,idx));
                CREATE TABLE IF NOT EXISTS archive_cursor(net TEXT PRIMARY KEY,last_idx INTEGER);
                CREATE TABLE IF NOT EXISTS historical_equity(net TEXT,idx INTEGER,at INTEGER,equity REAL,pnl REAL,
                   PRIMARY KEY(net,at,idx));
                CREATE TABLE IF NOT EXISTS hourly_oi(net TEXT,symbol TEXT,at INTEGER,base REAL,mark REAL,usd REAL, PRIMARY KEY(net,symbol,at));
                CREATE TABLE IF NOT EXISTS days(net TEXT,day TEXT, rows INTEGER, folder TEXT, PRIMARY KEY(net,day));
                CREATE TABLE IF NOT EXISTS returns(net TEXT,address TEXT,day TEXT,roi REAL, PRIMARY KEY(net,address,day));
            """)

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as c:
            c.row_factory = sqlite3.Row
            with c:
                yield c

    def record(
        self,
        net,
        at,
        source,
        accounts,
        expected=None,
        full=False,
        failed=0,
        offset=None,
        daily_returns=None,
    ):
        if (
            at <= 0
            or at > time.time() + 60
            or (full and (expected != len(accounts) or failed or not accounts))
        ):
            raise ValueError("Invalid snapshot timestamp or incomplete authoritative export.")
        values = []
        for a in accounts:
            address = a["address"].lower()
            if not ADDRESS.fullmatch(address):
                raise ValueError("Invalid snapshot L1 address.")
            idx = int(a["account_index"])
            if idx < 0 or idx >= 2**48:
                raise ValueError("Invalid account index.")
            positions = a["positions"]
            for p in positions:
                if (
                    p["side"] not in ("long", "short")
                    or number(p["size"]) < 0
                    or number(p["value_usd"]) < 0
                    or not isinstance(p["symbol"], str)
                ):
                    raise ValueError("Invalid position.")
                if p.get("estimated_liquidation_price") is not None:
                    number(p["estimated_liquidation_price"])
            values.append(
                (
                    idx,
                    address,
                    float(number(a["account_value_usd"]))
                    if a.get("account_value_usd") is not None
                    else None,
                    float(number(a["ranking_pnl"])) if a.get("ranking_pnl") is not None else None,
                    json.dumps(positions),
                )
            )
        with self.db() as c:
            # A retry replaces an identical source-time snapshot atomically.
            old = c.execute(
                "SELECT id FROM captures WHERE net=? AND at=? AND source=?", (net, at, source)
            ).fetchall()
            for r in old:
                c.execute("DELETE FROM accounts WHERE batch=?", (r[0],))
                c.execute("DELETE FROM captures WHERE id=?", (r[0],))
            batch = c.execute(
                "INSERT INTO captures(net,at,source,full,expected,failed) VALUES(?,?,?,?,?,?)",
                (net, at, source, int(full), expected, failed),
            ).lastrowid
            c.executemany("INSERT INTO accounts VALUES(?,?,?,?,?,?)", [(batch, *v) for v in values])
            if offset is not None:
                c.execute("INSERT OR REPLACE INTO checkpoints VALUES(?,?)", (net, offset))
            if daily_returns:
                c.executemany(
                    "INSERT OR REPLACE INTO returns VALUES(?,?,?,?)",
                    [(net, *r) for r in daily_returns],
                )

    def coverage(self, net):
        with self.db() as c:
            sample = c.execute(
                """SELECT count(*) snapshots,max(at) last_observation_s,max(CASE WHEN full THEN at END)
                last_full_export_s FROM captures WHERE net=?""",
                (net,),
            ).fetchone()
            days = c.execute(
                "SELECT day,rows FROM days WHERE net=? ORDER BY day", (net,)
            ).fetchall()
            traders = c.execute("SELECT count(*) FROM traders WHERE net=?", (net,)).fetchone()[0]
            oi = c.execute(
                "SELECT min(at) first_s,max(at) last_s,count(*) market_hours FROM hourly_oi WHERE net=?",
                (net,),
            ).fetchone()
        return dict(
            sample,
            archive_days=[dict(d) for d in days],
            archived_trader_indices=traders,
            hourly_open_interest=dict(oi),
        )

    def snapshot(self, net, at, age):
        with self.db() as c:
            full = c.execute(
                "SELECT id,at FROM captures WHERE net=? AND full=1 AND at BETWEEN ? AND ? ORDER BY at DESC,id DESC LIMIT 1",
                (net, at - age, at),
            ).fetchone()
            sql = """SELECT a.*,b.at,row_number() OVER(PARTITION BY idx ORDER BY b.at DESC,b.id DESC) n
                   FROM accounts a JOIN captures b ON b.id=a.batch WHERE net=? AND b.at BETWEEN ? AND ?"""
            params = (net, at - age, at)
            if full:
                # Use a coherent authoritative export; partial refreshes have different timestamps.
                sql += " AND b.id=?"
                params += (full["id"],)
            data = c.execute("SELECT * FROM (" + sql + ") WHERE n=1", params).fetchall()
        return data, dict(
            scope="operator_full_export" if full else "observed_accounts",
            accounts=len(data),
            llp_observed=any(r["idx"] == LLP_ACCOUNT_INDEX for r in data),
            observed_from_s=min((r["at"] for r in data), default=None),
            observed_to_s=max((r["at"] for r in data), default=None),
        )

    def require_snapshot(self, net, at, age):
        data, coverage = self.snapshot(net, at, age)
        if not data:
            raise DataError(
                f"No indexed position snapshot for {net} within {age // 3600}h before {at} UTC (Unix seconds). Check data_freshness for available observation times."
            )
        return data, coverage

    def heatmap(self, net, symbol, mark, width, limit, age, bin_limit=500, detail="full"):
        data, coverage = self.require_snapshot(net, int(time.time()), age)
        levels = []
        buckets = defaultdict(lambda: dict(long_usd=0.0, short_usd=0.0, positions=0))
        allpos = []
        for r in data:
            for p in json.loads(r["positions"]):
                if p["symbol"].upper() != symbol.upper():
                    continue
                item = (
                    dict(p, account_index=r["idx"], address=r["address"])
                    if detail == "full"
                    else {
                        "account_index": r["idx"],
                        "side": p["side"],
                        "value_usd": p["value_usd"],
                        "estimated_liquidation_price": p.get("estimated_liquidation_price"),
                    }
                )
                item.update(llp_fields(net, r["idx"]))
                allpos.append(item)
                liq = p.get("estimated_liquidation_price")
                if liq is None or float(liq) <= 0:
                    continue
                price = float(liq)
                b = buckets[math.floor(price / width)]
                b[p["side"] + "_usd"] += float(p["value_usd"])
                b["positions"] += 1
                levels.append(dict(item, distance_pct=abs(price - mark) * 100 / mark))
        visible = sorted(
            buckets, key=lambda k: (-(buckets[k]["long_usd"] + buckets[k]["short_usd"]), k)
        )[:bin_limit]
        return dict(
            network=net,
            symbol=symbol,
            mark=mark,
            total_bins=len(buckets),
            detail=detail,
            bins_truncated=len(visible) < len(buckets),
            bin_selection="highest combined long and short USD, shown in price order",
            coverage=coverage,
            positions=len(allpos),
            priced_positions=len(levels),
            bins=[dict(low=k * width, high=(k + 1) * width, **buckets[k]) for k in sorted(visible)],
            nearest=sorted(levels, key=lambda p: p["distance_pct"])[:limit],
            largest=sorted(allpos, key=lambda p: float(p["value_usd"]), reverse=True)[:limit],
        )

    @staticmethod
    def cohort(row, by):
        v = row["equity"] if by == "equity" else row["pnl"]
        if v is None:
            return "unknown"
        if v < 0:
            return "loss"
        if v < 10000:
            return "0_to_10k"
        if v < 1000000:
            return "10k_to_1m"
        return "1m_plus"

    def compare(self, net, symbol, by, at, previous, age):
        current = self.cohorts(net, symbol, by, at, age)
        result = dict(network=net, symbol=symbol, group_by=by, current=current)
        if previous is None:
            return result
        before, coverage = self.require_snapshot(net, previous, age)
        after = {r["idx"]: r for r in self.snapshot(net, at, age)[0]}
        changes = {}
        for old in before:
            new = after.get(old["idx"])
            if not new or new["address"] != old["address"] or new["at"] <= old["at"]:
                continue
            group = changes.setdefault(
                self.cohort(old, by), dict(matched_accounts=0, change_net_base=0.0)
            )

            def base(row):
                return sum(
                    float(p["size"]) * (1 if p["side"] == "long" else -1)
                    for p in json.loads(row["positions"])
                    if p["symbol"].upper() == symbol.upper()
                )

            group["matched_accounts"] += 1
            group["change_net_base"] += base(new) - base(old)
        return dict(
            result,
            comparison=dict(
                as_of_s=previous,
                coverage=coverage,
                groups=changes,
                membership="earlier snapshot, same subaccounts with a newer observation",
            ),
        )

    def cohorts(self, net, symbol, by, at, age):
        data, coverage = self.require_snapshot(net, at, age)
        groups = {}
        for r in data:
            label = self.cohort(r, by)
            g = groups.setdefault(
                label,
                dict(
                    accounts=0,
                    long_usd=0.0,
                    short_usd=0.0,
                    net_base=0.0,
                    net_long_accounts=0,
                    net_short_accounts=0,
                ),
            )
            g["accounts"] += 1
            if r["idx"] == LLP_ACCOUNT_INDEX:
                g["llp_member"] = {"account_index": r["idx"], "label": "LLP"}
            net_base = 0.0
            for p in json.loads(r["positions"]):
                if p["symbol"].upper() != symbol.upper():
                    continue
                g[p["side"] + "_usd"] += float(p["value_usd"])
                net_base += float(p["size"]) * (1 if p["side"] == "long" else -1)
            g["net_base"] += net_base
            g["net_long_accounts"] += net_base > 0
            g["net_short_accounts"] += net_base < 0
        for group in groups.values():
            gross = group["long_usd"] + group["short_usd"]
            group["gross_long_share"] = group["long_usd"] / gross if gross else None
            directional = group["net_long_accounts"] + group["net_short_accounts"]
            group["directional_long_account_share"] = (
                group["net_long_accounts"] / directional if directional else None
            )
        return dict(as_of_s=at, coverage=coverage, groups=groups)

    def archive_candidates(self, net, limit):
        with self.db() as db:
            cursor = db.execute(
                "SELECT last_idx FROM archive_cursor WHERE net=?", (net,)
            ).fetchone()
            data = db.execute(
                "SELECT idx FROM traders WHERE net=? AND idx>? ORDER BY idx LIMIT ?",
                (net, cursor[0] if cursor else -1, limit),
            ).fetchall()
            if not data:
                data = db.execute(
                    "SELECT idx FROM traders WHERE net=? ORDER BY idx LIMIT ?", (net, limit)
                ).fetchall()
        return [r[0] for r in data]

    async def collect(self, services, net, batch_size=8):
        a = services[net]
        with self.db() as c:
            r = c.execute("SELECT rank_offset FROM checkpoints WHERE net=?", (net,)).fetchone()
        offset = r[0] if r else 0
        board = await a.api.get(
            "pnlLeaderboard",
            time_window="24h",
            sort_by="pnl",
            sort_dir="desc",
            limit=batch_size,
            offset=offset,
        )
        entries = list(board.data["entries"])
        page_count = len(entries)
        if offset:
            leaders = await a.api.get(
                "pnlLeaderboard",
                time_window="24h",
                sort_by="pnl",
                sort_dir="desc",
                limit=2,
                offset=0,
            )
            seen = {r["l1_address"].lower() for r in entries}
            entries.extend(
                r for r in leaders.data["entries"] if r["l1_address"].lower() not in seen
            )

        async def one(e):
            try:
                w = await a.positions(e["l1_address"])
                return [dict(ac, ranking_pnl=e["pnl"]) for ac in w["accounts"]]
            except DataError:
                return None

        wallets = await asyncio.gather(*(one(e) for e in entries))
        accounts = [ac for w in wallets if w for ac in w]
        failed = sum(w is None for w in wallets)
        candidates = await asyncio.to_thread(self.archive_candidates, net, 6)
        by_index = {ac["account_index"]: ac for ac in accounts}
        for idx in candidates:
            if idx in by_index:
                continue
            try:
                matched = await a.positions(str(idx))
                for ac in matched["accounts"]:
                    by_index[ac["account_index"]] = ac
            except DataError:
                failed += 1
        accounts = list(by_index.values())
        t = int(board.data["updated_at"])
        # One non-overlapping 24h venue ROI observation near each UTC day boundary.
        daily = [
            (
                e["l1_address"].lower(),
                datetime.fromtimestamp(t - 86400, timezone.utc).date().isoformat(),
                e["roi"] / 100,
            )
            for e in entries
            if e.get("roi") is not None and t % 86400 == 0
        ]
        # Venue daily account ROI uses cash-flow-adjusted changes in equity.
        now = int(time.time())
        history = []
        for acct in accounts[:3] + accounts[-3:]:
            idx = str(acct["account_index"])
            try:
                chart = await a.api.get(
                    "portfolioReturns",
                    by="index",
                    value=idx,
                    resolution="1d",
                    start_timestamp=now - 32 * 86400,
                    end_timestamp=now,
                )
            except DataError:
                continue
            for point in chart.data.get("pnl", []):
                begin = point["interval_start_timestamp"]
                if point.get("is_final") and point["timestamp"] - begin == 86400:
                    history.append(
                        (
                            net,
                            int(idx),
                            point["timestamp"],
                            point["total_equity"],
                            point["total_pnl"],
                        )
                    )
                    daily.append(
                        (
                            idx,
                            datetime.fromtimestamp(begin, timezone.utc).date().isoformat(),
                            point["total_roi"],
                        )
                    )
        self.record(
            net,
            int(time.time()),
            "rolling_leaderboard_and_archived_traders",
            accounts,
            failed=failed,
            offset=(offset + page_count) % max(1, board.data["total"]) if page_count else 0,
            daily_returns=daily,
        )

        with self.db() as db:
            db.executemany("INSERT OR REPLACE INTO historical_equity VALUES(?,?,?,?,?)", history)
            if candidates:
                db.execute(
                    "INSERT OR REPLACE INTO archive_cursor VALUES(?,?)", (net, candidates[-1])
                )

    def import_snapshot(self, file):
        body = json.loads(Path(file).read_text())
        net = body["network"]
        if net not in ("core-mainnet", "rh-mainnet"):
            raise ValueError("Unknown deployment.")
        self.record(
            net,
            body["as_of_s"],
            "operator_export",
            body["accounts"],
            body["expected_accounts"],
            full=body.get("complete") is True,
            daily_returns=body.get("daily_returns"),
        )

    def partition_paths(self, net, start, end, table):
        with self.db() as c:
            data = c.execute(
                "SELECT day,folder FROM days WHERE net=? AND day>=date(?,'unixepoch') AND day<=date(?,'unixepoch') ORDER BY day",
                (net, start, end - 1),
            ).fetchall()
        return [str(Path(r["folder"]) / (table + ".parquet")) for r in data], [
            r["day"] for r in data
        ]

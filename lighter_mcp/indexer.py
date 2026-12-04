"""Local ingestion CLI for the public Lighter AWS archive and position snapshots."""

import argparse
import asyncio
import logging
import tempfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import duckdb
import httpx

from .position_index import PositionIndex
from .trade_archive import TABLES, import_day

NETWORKS = {"core-mainnet": "core", "rh-mainnet": "robinhood"}
BUCKET = "https://aws-public-blockchain.s3.amazonaws.com/v1.1/lighter"
log = logging.getLogger(__name__)


async def sync_trades(index, network, day):
    iso = day.isoformat()
    if day >= datetime.now(timezone.utc).date():
        raise ValueError("The daily trade archive requires a completed UTC day.")
    with index.db() as db:
        found = db.execute(
            "SELECT rows,folder FROM days WHERE net=? AND day=?", (network, iso)
        ).fetchone()
    if found and all((Path(found["folder"]) / (table + ".parquet")).is_file() for table in TABLES):
        return {"day": iso, "source_trades": found["rows"], "already_imported": True}
    url = f"{BUCKET}/{NETWORKS[network]}/mainnet/trades/date={iso}/trades.parquet"
    with tempfile.NamedTemporaryFile(dir=index.path.parent, suffix=".parquet") as file:
        async with httpx.AsyncClient(timeout=60) as client, client.stream("GET", url) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes(1024 * 1024):
                file.write(chunk)
        file.flush()
        return await asyncio.to_thread(import_day, index, network, iso, file.name)


def import_oi(index, network, iso, path):
    with duckdb.connect(config={"threads": 1}) as c:
        c.read_parquet(str(path)).create_view("oi")
        rows = c.execute(
            "SELECT upper(symbol),epoch(hour)::BIGINT,open_interest,mark_price,open_interest_usd FROM oi"
        ).fetchall()
    start = int(
        datetime.combine(date.fromisoformat(iso), datetime.min.time(), timezone.utc).timestamp()
    )
    if not rows or any(at % 3600 or not start <= at < start + 86400 for _, at, *_ in rows):
        raise ValueError("Unexpected hourly open-interest partition.")
    with index.db() as db:
        db.executemany(
            "INSERT OR REPLACE INTO hourly_oi VALUES(?,?,?,?,?,?)", [(network, *r) for r in rows]
        )


async def sync_day(index, network, day):
    info = await sync_trades(index, network, day)
    iso = day.isoformat()
    with index.db() as db:
        found = db.execute(
            "SELECT 1 FROM hourly_oi WHERE net=? AND at>=unixepoch(?) AND at<unixepoch(?)+86400 LIMIT 1",
            (network, iso, iso),
        ).fetchone()
    if not found:
        url = f"{BUCKET}/{NETWORKS[network]}/mainnet/open_interest_hourly/date={iso}/oi.parquet"
        with tempfile.NamedTemporaryFile(dir=index.path.parent, suffix=".parquet") as file:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.get(url)
                response.raise_for_status()
                file.write(response.content)
            file.flush()
            await asyncio.to_thread(import_oi, index, network, iso, file.name)
    return info


async def collect_forever(index, services, network):
    while True:
        try:
            await index.collect(services, network)
        except Exception:
            log.exception("Position refresh failed on %s", network)
        await asyncio.sleep(180)


async def archive_forever(index, network):
    while True:
        today = datetime.now(timezone.utc).date()
        for age in range(1, 8):
            day = today - timedelta(days=age)
            try:
                await sync_day(index, network, day)
            except Exception as exc:
                log.warning("Daily archive on %s for %s: %s", network, day, exc)
        await asyncio.sleep(3600)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=".analytics-data/index.sqlite3")
    sub = parser.add_subparsers(dest="action", required=True)
    snapshot = sub.add_parser("snapshot", help="Import a dated operator position export.")
    snapshot.add_argument("path", type=Path)
    for action in ("sync", "parquet"):
        cmd = sub.add_parser(action)
        cmd.add_argument("--network", choices=NETWORKS, default="core-mainnet")
        if action == "sync":
            cmd.add_argument("first_day", type=date.fromisoformat)
            cmd.add_argument("last_day", nargs="?", type=date.fromisoformat)
        else:
            cmd.add_argument("day", type=date.fromisoformat)
            cmd.add_argument("path", type=Path)
    args = parser.parse_args()
    index = PositionIndex(args.db)
    if args.action == "snapshot":
        index.import_snapshot(args.path)
    elif args.action == "parquet":
        print(import_day(index, args.network, args.day.isoformat(), args.path))
    else:

        async def run():
            last = args.last_day or args.first_day
            if last < args.first_day or last >= datetime.now(timezone.utc).date():
                parser.error("Select completed UTC days in chronological order.")
            for i in range((last - args.first_day).days + 1):
                print(
                    await sync_day(index, args.network, args.first_day + timedelta(days=i)),
                    flush=True,
                )

        asyncio.run(run())


if __name__ == "__main__":
    main()

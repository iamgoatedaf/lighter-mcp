"""Public-market analytics. All monetary calculations use decimal arithmetic."""

from __future__ import annotations

import asyncio
import re
from decimal import Decimal, InvalidOperation
from typing import Literal

from .public_api import DataError, PublicAPI
from .schemas import SymbolInput

Window = Literal["24h", "7d", "30d", "all"]
ADDRESS = re.compile(r"0x[0-9a-fA-F]{40}")


def rows(body: dict, name: str) -> list[dict]:
    value = body.get(name)
    if name == "trades" and name in body and value is None:
        return []  # The venue encodes an empty trade history as JSON null.
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise DataError(f"Lighter returned an invalid {name} collection.")
    return value


def number(value) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise DataError("Missing or invalid numeric value from Lighter.") from exc
    if not result.is_finite():
        raise DataError("Non-finite numeric value from Lighter.")
    return result


def oi_amounts(gross=None, single=None):
    """The venue publishes gross long plus short notional. One side is half that amount."""
    if single is None and gross is not None:
        single = number(gross) / 2
    if gross is None and single is not None:
        gross = number(single) * 2
    return {
        "open_interest_usd": str(single) if single is not None else None,
        "open_interest_usd_both_sides": str(gross) if gross is not None else None,
        "open_interest_usd_one_side": str(single) if single is not None else None,
    }


def funding_percent(rate):
    """Format an eight-hour decimal ratio as percent, to 12 significant digits."""
    pct = Decimal(format(number(rate) * 100, ".12g"))
    return format(pct.normalize(), "f") if pct else "0"


def identity(value: str) -> tuple[str, str]:
    if ADDRESS.fullmatch(value):
        return "l1_address", value.lower()
    if re.fullmatch(r"[0-9]{1,15}", value) and int(value) < 2**48:
        return "index", str(int(value))
    raise ValueError("Supply a 0x L1 address or a decimal Lighter account index.")


# The reserved LLP subaccount on each supported mainnet. Other type-3 pools
# (including XLP on Core) and other accounts at the zero L1 address are distinct.
LLP_ACCOUNT_INDEX = 281474976710654


def llp_fields(network: str, account_index: int | str, field: str = "label") -> dict[str, str]:
    if network in ("core-mainnet", "rh-mainnet") and str(account_index) == str(LLP_ACCOUNT_INDEX):
        return {field: "LLP"}
    return {}


def trade_row(row: dict, network="core-mainnet") -> dict:
    trade = {
        "trade_id": str(row["trade_id"]),
        "timestamp_ms": row["timestamp"],
        "market_id": row["market_id"],
        "symbol": row.get("market_symbol"),
        "price": row["price"],
        "size": row["size"],
        "usd_amount": row["usd_amount"],
        "ask_account_id": row["ask_account_id"],
        "bid_account_id": row["bid_account_id"],
        **llp_fields(network, row["ask_account_id"], "ask_account_label"),
        **llp_fields(network, row["bid_account_id"], "bid_account_label"),
        "is_maker_ask": row["is_maker_ask"],
        "tx_hash": row.get("tx_hash"),
    }
    if row.get("type") == "liquidation":
        # The liquidation engine submits the closing IOC on the user's behalf.
        # When the maker sells, the taker buys back a short (and vice versa).
        maker_sells = row["is_maker_ask"]
        before = row.get("taker_position_size_before")
        side = None
        if row.get("market_kind") == "perps":
            expected = "short" if maker_sells else "long"
            if before in (None, ""):
                side = expected
            else:
                signed = number(before)
                if (maker_sells and signed < 0) or (not maker_sells and signed > 0):
                    side = expected
        victim, counterparty = (
            (row["bid_account_id"], row["ask_account_id"])
            if maker_sells
            else (row["ask_account_id"], row["bid_account_id"])
        )
        trade.update(
            liquidated_account_id=victim,
            **llp_fields(network, victim, "liquidated_account_label"),
            **llp_fields(network, counterparty, "counterparty_label"),
            liquidated_side=side,
            taker_position_size_before=before,
            market_kind=row.get("market_kind"),
        )
    return trade


MarketType = Literal["perp", "spot"]
Network = Literal["core-mainnet", "rh-mainnet"]


class Analytics:
    def __init__(self, api: PublicAPI):
        self.api = api

    async def market(self, symbol: str, market_type: MarketType = "perp") -> tuple[dict, str]:
        symbol = SymbolInput(symbol=symbol).symbol
        snapshot = await self.api.get("orderBookDetails", filter=market_type)
        matches = [
            m
            for m in rows(
                snapshot.data,
                "spot_order_book_details" if market_type == "spot" else "order_book_details",
            )
            if m["symbol"].upper() == symbol and m["status"] == "active"
        ]
        if len(matches) != 1:
            if not matches:
                if market_type == "spot" and "/" not in symbol:
                    pairs = sorted(
                        m["symbol"]
                        for m in rows(snapshot.data, "spot_order_book_details")
                        if m["status"] == "active" and m["symbol"].upper().startswith(symbol + "/")
                    )
                    if pairs:
                        raise DataError(
                            f"Choose a spot pair for {symbol} on {self.api.network}: {', '.join(pairs)}."
                        )
                raise DataError(f"No active {symbol} {market_type} market was found on Lighter.")
            raise DataError(f"Multiple active markets matched {symbol}.")
        return matches[0], snapshot.observed_at

    async def overview(self, symbol: str, market_type: MarketType = "perp") -> dict:
        market, observed_at = await self.market(symbol, market_type)
        market_id = market["market_id"]
        funding, book, trades = await asyncio.gather(
            self.api.get("funding-rates")
            if market_type == "perp"
            else asyncio.sleep(0, result=None),
            self.api.get("orderBookOrders", market_id=market_id, limit=5),
            self.api.get("recentTrades", market_id=market_id, limit=5),
        )
        rate = next(
            (
                r["rate"]
                for r in (rows(funding.data, "funding_rates") if funding else [])
                if r["exchange"] == "lighter" and r["market_id"] == market_id
            ),
            None,
        )
        single = None
        if (
            market_type == "perp"
            and market.get("open_interest") is not None
            and market.get("mark_price") is not None
        ):
            single = number(market["open_interest"]) * number(market["mark_price"])
        return {
            "network": self.api.network,
            "symbol": market["symbol"],
            "market_id": market_id,
            "market_type": market_type,
            "mark_price": market.get("mark_price"),
            "index_price": market.get("index_price"),
            "last_trade_price": market["last_trade_price"],
            "volume_24h_quote": market["daily_quote_token_volume"],
            **oi_amounts(
                market.get("open_interest_usd") if market_type == "perp" else None, single
            ),
            "funding_rate_pct_8h_equivalent": funding_percent(rate) if rate is not None else None,
            "book": {
                side: [
                    {"price": r["price"], "size": r["remaining_base_amount"]}
                    for r in rows(book.data, side)
                ]
                for side in ("bids", "asks")
            },
            "recent_trades": [trade_row(r, self.api.network) for r in rows(trades.data, "trades")],
            "observed_at": {
                "market": observed_at,
                "funding": funding.observed_at if funding else None,
                "book": book.observed_at,
                "trades": trades.observed_at,
            },
        }

    async def liquidations(self, symbol: str | None, limit: int, cursor: str | None) -> dict:
        params = {"type": "liquidation", "sort_by": "trade_id", "sort_dir": "desc", "limit": limit}
        if symbol is not None:
            market, _ = await self.market(symbol)
            params["market_id"] = market["market_id"]
        if cursor:
            params["cursor"] = cursor
        snapshot = await self.api.get("trades", **params)
        events = rows(snapshot.data, "trades")
        if any(
            r.get("type") != "liquidation"
            or ("market_id" in params and r["market_id"] != params["market_id"])
            for r in events
        ):
            raise DataError("Lighter returned trades outside the requested liquidation filter.")
        return {
            "network": self.api.network,
            "observed_at": snapshot.observed_at,
            "events": [trade_row(r, self.api.network) for r in events],
            "next_cursor": snapshot.data.get("next_cursor"),
        }

    async def positions(
        self, account: str, symbol: str | None = None, include_spot: bool = False
    ) -> dict:
        by, value = identity(account)
        if symbol is not None:
            symbol = SymbolInput(symbol=symbol).symbol
        params = {"by": by, "value": value, "active_only": "true"}
        accounts = {}
        observations = []
        seen_cursors = set()
        for _ in range(10):
            page = await self.api.get("account", **params)
            observations.append(page.observed_at)
            for row in rows(page.data, "accounts"):
                idx = row["account_index"]
                if by == "index" and str(idx) != value:
                    raise DataError("Account index mismatch.")
                address = row["l1_address"].lower()
                if by == "l1_address" and address != value:
                    raise DataError("Account address mismatch.")
                if idx in accounts:
                    raise DataError("Account pages overlap. Retry this lookup.")
                open_positions = []
                for pos in rows(row, "positions"):
                    if symbol is not None and pos["symbol"].upper() != symbol:
                        continue
                    size = abs(number(pos["position"]))
                    if not size:
                        continue
                    if pos["sign"] not in (1, -1):
                        raise DataError("Invalid open position direction.")
                    estimate = pos.get("liquidation_price")
                    if estimate in (None, "") or number(estimate) <= 0:
                        estimate = None
                    fraction = pos.get("initial_margin_fraction")
                    margin_pct = number(fraction) if fraction not in (None, "") else None
                    open_positions.append(
                        {
                            "symbol": pos["symbol"],
                            "market_id": pos["market_id"],
                            "side": "long" if pos["sign"] == 1 else "short",
                            "size": str(size),
                            "value_usd": str(abs(number(pos["position_value"]))),
                            "entry_price": pos["avg_entry_price"],
                            "initial_margin_pct": fraction,
                            "configured_leverage_x": format(Decimal(100) / margin_pct, "f")
                            if margin_pct is not None and margin_pct > 0
                            else None,
                            "margin_mode": {0: "cross", 1: "isolated"}.get(pos.get("margin_mode")),
                            "unrealized_pnl_usd": pos.get("unrealized_pnl"),
                            "estimated_liquidation_price": estimate,
                        }
                    )
                accounts[idx] = {
                    "account_index": idx,
                    **llp_fields(self.api.network, idx),
                    "address": address,
                    "account_value_usd": row.get("total_asset_value"),
                    "positions": open_positions,
                }
                if include_spot:
                    accounts[idx]["spot_assets"] = rows(row, "assets") if "assets" in row else None
            cursor = page.data.get("next_cursor")
            if not cursor:
                if not accounts:
                    raise DataError(f"No Lighter account was found for {value}.")
                if page.data.get("total", len(accounts)) > len(accounts):
                    raise DataError("Lighter returned fewer accounts than its reported total.")
                return {
                    "network": self.api.network,
                    "accounts": list(accounts.values()),
                    "observed_from": min(observations),
                    "observed_to": max(observations),
                }
            if cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
            params["cursor"] = cursor
        raise DataError("Account pagination was incomplete. Retry with a subaccount index.")

    async def positioning(self, symbol: str, window: Window, limit: int) -> dict:
        market, mark_time = await self.market(symbol)
        board = await self.api.get(
            "pnlLeaderboard",
            time_window=window,
            sort_by="pnl",
            sort_dir="desc",
            limit=limit,
            offset=0,
        )
        mark = number(market["mark_price"])
        if mark <= 0:
            raise DataError("A positive mark price is required.")
        entries = rows(board.data, "entries")[:limit]
        addresses = [r["l1_address"].lower() for r in entries]
        if len(set(addresses)) != len(addresses) or not all(
            ADDRESS.fullmatch(a) for a in addresses
        ):
            raise DataError("Leaderboard returned duplicated or invalid addresses.")

        async def read_wallet(address):
            try:
                return await self.positions(address, market["symbol"])
            except (DataError, KeyError, TypeError) as exc:
                return {"error": str(exc)}

        wallets = await asyncio.gather(*(read_wallet(a) for a in addresses))
        totals = {"long": Decimal(0), "short": Decimal(0)}
        levels = []
        failures = []
        observed_from, observed_to = [], []
        positions_count = subaccounts = 0
        for entry, address, wallet in zip(entries, addresses, wallets, strict=True):
            if "error" in wallet:
                failures.append({"address": address, "reason": wallet["error"]})
                continue
            observed_from.append(wallet["observed_from"])
            observed_to.append(wallet["observed_to"])
            for account in wallet["accounts"]:
                subaccounts += 1
                for pos in account["positions"]:
                    if pos["market_id"] != market["market_id"]:
                        continue
                    positions_count += 1
                    totals[pos["side"]] += number(pos["value_usd"])
                    price = pos["estimated_liquidation_price"]
                    if price is not None:
                        distance = abs(number(price) - mark) / mark * 100
                        levels.append(
                            (
                                distance,
                                {
                                    **pos,
                                    "rank": entry["rank"],
                                    "address": address,
                                    "account_index": account["account_index"],
                                    **llp_fields(self.api.network, account["account_index"]),
                                    "distance_pct": str(round(distance, 6)),
                                },
                            )
                        )
        checked = len(addresses) - len(failures)
        return {
            "network": self.api.network,
            "scope": "ranked L1 addresses and their subaccounts",
            "symbol": market["symbol"],
            "ranked_by": "pnl",
            "ranking_window": window,
            "ranking_updated_at_unix_s": board.data["updated_at"],
            "mark_price": str(mark),
            "mark_observed_at": mark_time,
            "positions_observed_from": min(observed_from, default=None),
            "positions_observed_to": max(observed_to, default=None),
            "requested_addresses": limit,
            "ranked_addresses": len(entries),
            "checked_addresses": checked,
            "failed_addresses": failures,
            "complete": checked == limit,
            "checked_subaccounts": subaccounts,
            "open_positions": positions_count if checked else None,
            "long_usd": str(totals["long"]) if checked else None,
            "short_usd": str(totals["short"]) if checked else None,
            "net_usd": str(totals["long"] - totals["short"]) if checked else None,
            "positions_with_liquidation_price": len(levels) if checked else None,
            "nearest_estimated_liquidations": [
                row for _, row in sorted(levels, key=lambda pair: pair[0])[:10]
            ],
        }

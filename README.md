# Lighter MCP Toolkit

[![CI](https://github.com/iamgoatedaf/lighter-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/iamgoatedaf/lighter-mcp/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/lighter-mcp.svg)](https://pypi.org/project/lighter-mcp/)
[![Python](https://img.shields.io/pypi/pyversions/lighter-mcp.svg)](https://pypi.org/project/lighter-mcp/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![MCP](https://img.shields.io/badge/MCP-1.2%2B-purple.svg)](https://modelcontextprotocol.io)

> **Read this first:** live orders and withdrawals on Lighter are
> irreversible. Read [DISCLAIMER.md](DISCLAIMER.md) before flipping
> `mode = "live"` or `mode = "funds"`.

A portable Model Context Protocol server that exposes Lighter trading to
any MCP-capable agent — Cursor, Claude Code, Claude Desktop, Codex,
OpenClaw, and generic MCP clients — with **safety as a first-class
concern**, not an afterthought.

## Trading terminal and CLI

Install the development branch on macOS or Linux with pipx:

```bash
pipx install 'git+https://github.com/iamgoatedaf/lighter-mcp.git@codex/lighter-mcp-0.1.1'
lighter terminal ETH
```

![Lighter terminal showing the ETH chart, order book, paper order ticket and position](docs/terminal.png)

Candles follow trades and the order book shows cumulative depth. At 120 columns and
21 rows, the order ticket appears beside the book. Smaller windows keep the trading
buttons below the positions. Click a control or use its hotkey.

The terminal starts in paper mode. Press **I** to initialize a simulation, **B** or **S**
to open an order ticket. Choose **USDC margin** or a quantity in the base asset, then review the estimated USDC value before confirming. Available margin and account equity appear on the trading screen. Press **G** to select leverage, **T** to change timeframe and **M**
to switch markets. Positions and unrealized PnL stay below the chart. A **~** marks an
estimate using the midpoint of the selected market. For live trading, configure and
start the MCP server and open `lighter terminal ETH --live`.

```bash
lighter orderbook ETH --depth 3
lighter funding BTC
lighter stream trades BTC --count 5
lighter paper init
lighter paper order market BTC --side buy --amount 0.001
lighter paper positions
```

Public reads and local paper commands work immediately after installation. The first
local paper command downloads the pinned Agent Kit if needed. See [Agentic Trading](website/guides/agentic-trading.mdx).

The server wraps the official
[`lighter-agent-kit`](https://github.com/elliottech/lighter-agent-kit)
Python scripts via subprocess and adds:

- **Typed Pydantic input schemas** with regex-validated symbols and
  asset codes (no command-line argument injection).
- **Mode-based safety gates** (`readonly` → `paper` → `live` → `funds`):
  the tool catalog grows monotonically; live and funds tools physically
  do not exist in the catalog until you opt in.
- **Two-step confirmations** for every fund-loss path: first call returns
  a preview + single-use token, second call with the token executes.
  Tokens are bound to tool name + argument digest and TTL-limited.
- **Atomic, UTC-keyed daily-notional ledger** that fail-safes to
  `cap exhausted` if its file is corrupt — never silently resets to 0.
- **Append-only audit log** with sanitized argv/result, intra-process
  lock + POSIX `flock`, and soft-fail on disk errors.
- **Streamable-HTTP transport** that refuses to bind non-loopback hosts
  unless `--allow-remote` is passed (the server has no built-in auth).

## Why not just use the kit directly?

The kit is a CLI for a human. This server is the safety harness for a
**non-human caller**. Every call is schema-validated, gate-checked,
audited, and (for write paths) preview-confirmed before any subprocess
runs against the exchange. The agent literally cannot reach the kit
without going through these layers.

## Quick start

### Public market analytics

Start a local read-only analytics server for Lighter Core and Robinhood Chain.

```bash
python3.11 -m venv .venv
.venv/bin/pip install -e '.[http]'
.venv/bin/lighter-mcp analytics --index-db .analytics-data/index.sqlite3 --collect
```

Connect a local MCP client to `http://127.0.0.1:8792/mcp` using Streamable HTTP.
For a stdio client, use the absolute path to `.venv/bin/lighter-mcp` as its
command and `["analytics", "--stdio"]` as its arguments. Add `--index-db` with an absolute database path to query a shared local index over stdio. This entry point reads
the public exchange API directly and runs without a wallet, agent kit or trading
configuration. Pass `network="core-mainnet"` (default) or `"rh-mainnet"` on any analytics call.

| Question | Tool | What the result covers |
| --- | --- | --- |
| What is happening on BTC? | `market_overview` | Mark, index and last price, 24h volume, open interest, 8h-equivalent funding in percent, best orders and five recent fills. |
| What got liquidated recently? | `recent_liquidations` | Executed trades with the liquidated taker's account, closed perpetual side and signed taker size before the fill when available. Pass the returned cursor for older events. |
| What positions does this address have? | `account_positions` | Each subaccount's value and open positions, including configured leverage, cross or isolated margin, and unrealized PnL. |
| How are the top 25 positioned on BTC? | `top_trader_positioning` | Current gross long/short and net USD exposure for the top addresses by period PnL, plus up to ten nearest estimated liquidation prices in that group. |
| Which markets moved? | `market_screener`, `market_history` | Rank spot or perpetual markets by 24h volume, move, spread, funding or available OI. Read candles, funding, liquidation volume and historical OI. For hourly OI, select `resolution="1h"`. |
| Where is funding highest? How far would an order move the price? | `cross_venue_funding`, `order_book_impact` | Compare eight-hour equivalent rates. Simulate a buy or sell against up to 250 visible orders per side. Check `fully_filled` and depth coverage. |
| Who made money? | `trader_leaderboard`, `trader_profile`, `trader_scores` | Page through the venue rankings, look up a wallet's public identity and PnL, and compare closing fills. The profile reports recent samples separately from imported full days. |
| Where are the liquidation levels and largest positions? | `liquidation_heatmap`, `cohort_positioning`, `cohort_trade_flows` | Estimated price bands, gross exposure and changes for matched accounts. Executed net buying uses cohort membership observed by the start of the trading day. |
| Was that liquidation a cascade? Who opened new shorts? | `trade_activity`, `trade_flow` | Group nearby liquidation fills, rank fresh or flipped positions, and calculate taker volumes, footprint and cumulative volume delta. Select `source="recent"` for current flow. |
| What else trades on Lighter? | `equity_research`, `binary_markets`, `public_pools`, `exchange_statistics` | Stock fundamentals, earnings and news, Up/Down candles and execution stats, LLP and public pools, exchange fees, volume and buybacks. |

Availability varies by deployment. If Lighter denies public access to a dataset, the tool names the source and network. A trader profile can still return available PnL and fills when public usernames are unavailable.

On Core and Robinhood Chain, account index `281474976710654` carries the label `LLP` (Lighter Liquidity Provider). Liquidation events identify its role with `counterparty_label` or `liquidated_account_label`. Wallet addresses alone can refer to multiple subaccounts.

Use the MCP prompts `daily_market_brief` and `liquidation_risk` for example queries. `data_freshness` lists the last successful retrieval from each source, archived dates, hourly OI coverage and the latest indexed position snapshot.

The cohort result reports the leaderboard update time, the observed range of
position reads, and the number of addresses successfully checked. A 30-day window
selects the cohort by 30-day PnL. Exposure describes the positions observed
during the lookup. Failed address lookups are listed and excluded from totals.
The distance to a liquidation estimate is the absolute price difference divided
by the current mark, expressed in percent.

`configured_leverage_x` is 100 divided by the position's initial margin percentage.
`account_value_usd` is the exchange's `total_asset_value` for that subaccount.
For a liquidation, a taker buy closes a short and a taker sell closes a long.
`liquidated_side` is null for other market types or inconsistent pre-trade position data.

#### Historical data and coverage

The collector refreshes public positions every three minutes while the process runs. It rotates through the leaderboard and account indexes discovered in the trade archive. A wallet lookup includes its subaccounts. Position results carry the range of observation times and the number of accounts checked. A timed export from the exchange can supply a whole-market snapshot.

Lighter publishes daily trade and hourly open-interest Parquet files on AWS. Each hour the collector checks the last seven completed UTC days and fills gaps on each deployment. Local SQLite stores the positions and coverage. DuckDB builds minute-by-price flow, daily account totals and opening or liquidation events. Raw downloads expire after import. Historical tick and L3 order-book archives remain with data providers. [Lighter historical data](https://docs.lighter.xyz/developers/integration-guides/historical-data)

Import a date range to answer longer historical queries. Both dates are inclusive UTC. The same command can resume an interrupted import.

```bash
.venv/bin/python -m lighter_mcp.indexer sync --network core-mainnet 2026-11-29 2026-11-30
.venv/bin/python -m lighter_mcp.indexer sync --network rh-mainnet 2026-11-29 2026-11-30
```

`trader_scores` ranks subaccounts from the imported trading days. Wallet rankings require observed address mappings. Win rate uses perpetual fills that closed some exposure. Equity Sharpe uses finalized daily returns where available. Execution Sharpe uses realized PnL divided by turnover for consecutive active days. Copy score combines a smoothed closing-fill win fraction with the fraction of profitable active days. The result is multiplied by positive realized profit divided by that profit plus $1,000. Nonpositive realized PnL receives a zero score. By default the copy-score ranking requires $10,000 of turnover in the selected window and excludes traders with more than 80% of turnover as maker. Automated traders can also qualify under these filters. Set `max_maker_volume_share=1` to include maker-heavy accounts and `min_volume_usd=0` to include low-turnover accounts. Each query includes its formula and date coverage.

`trader_scores.closing_activity` groups realized closing fills by subaccount, market, side and venue order ID across the imported dates. It gives the number of distinct closing orders and their win rate, alongside counts of partial reductions, fills reaching flat and fills crossing into the opposite position. A missing order ID contributes to `fills_without_order_id` and exposure counts. If an imported day lacks the order data file, the tool returns null for closing activity until that day is synced. A position may have opened before the selected window.

ROI leaderboards default to `min_account_value_usd=1000`. Set it to zero for the original exchange ranking. Pass `next_offset` to continue a filtered search. Trader profiles show the endpoints of the PnL chart and the latest fill per analyzed subaccount in summary mode. Stock financials also default to summaries. The heatmap defaults to the 12 bins with the most notional and three nearest and three largest positions. Coverage and totals always describe the full observed sample. Use `bin_limit`, `limit` or `detail="full"` to expand the result. Request `detail="full"` for daily chart fields, additional fills or full financial statements.

The MCP field `open_interest_usd` now equals `open_interest_usd_one_side`. For the venue's original gross long plus short figure, use `open_interest_usd_both_sides`. Funding sorts in `market_screener` default to a minimum 24h quote volume of 1. Pass `min_volume_24h_quote=0` to include idle markets. Funding history returns `rate_pct_1h` (positive when longs pay) and the absolute USD payment per unit of the base asset. Daily funding points sample one hourly settlement. `cross_venue_funding` uses eight-hour equivalents.

To import a position export locally, run `.venv/bin/python -m lighter_mcp.indexer snapshot positions.json`. Supply `network`, Unix seconds in `as_of_s`, `expected_accounts`, `complete` and `accounts`. Each account uses the `account_positions` response format, with optional `ranking_pnl` for its wallet's 24h PnL. Set `complete` only for an authoritative, single-time export of the whole deployment. A complete export must contain the expected number of distinct subaccounts. Without it, the heatmap reports `scope="observed_accounts"`.


With the server running, exercise the tools from a second terminal:

```bash
.venv/bin/python examples/analytics_smoke.py
```

The process caches market data for 20 seconds and positions and rankings for 60 seconds.
The HTTP endpoint `/mcp` accepts 120 requests per client IP per rolling minute. Each incoming MCP request counts once, including cache hits. A request over the limit returns HTTP 429 with `Retry-After` in seconds and JSON-RPC error `-32029`. The health endpoint and stdio are outside this quota.
Concurrent identical reads share an upstream request. Lighter enforces its own [API rate limits](https://docs.lighter.xyz/developers/reference/rate-limits). The tool reports an upstream HTTP 429 and the retry delay in seconds when supplied. Concurrent connections and the pending queue are bounded.
Check liveness at `/health`. For a local Cloudflare Tunnel, pass `--public-host <tunnel-hostname> --cloudflared` so each visitor gets a separate IP quota. The public endpoint accepts browser requests from `https://claude.ai` and `https://chatgpt.com`.
For a local container build, use the dedicated analytics target:

```bash
docker build --target analytics -t lighter-analytics .
docker run --rm -v lighter-analytics-data:/data -p 127.0.0.1:8792:8792 lighter-analytics
```

### Trading toolkit

One command, end to end:

```bash
pipx install lighter-mcp && lighter-mcp init
```

`lighter-mcp init` clones the upstream `lighter-agent-kit` into
`~/.lighter/lighter-mcp/kit`, writes a default **readonly** config to
`~/.lighter/lighter-mcp/config.toml`, and auto-wires every MCP-capable
agent it finds locally — Cursor, Claude Code, Claude Desktop, Codex —
including slash-commands, the `lighter-trader` sub-agent, and the
post-trade hook. Restart your agent and try:

> /lighter-status

That's it. Live trading stays OFF until you flip it on in the config and
re-run `lighter-mcp doctor`.

### Other ways to install

<details>
<summary><b>uvx (zero install, ephemeral)</b></summary>

```bash
uvx lighter-mcp init
```

`uvx` runs the published wheel from a cached venv. Good for one-off
exploration; for steady-state use prefer `pipx install` so the agent
config can point at a stable executable path.

</details>

<details>
<summary><b>Docker (GHCR)</b></summary>

```bash
docker pull ghcr.io/iamgoatedaf/lighter-mcp:0.1.1
docker run --rm -it -v ~/.lighter:/data \
    ghcr.io/iamgoatedaf/lighter-mcp:0.1.1 \
    init --no-scaffolds
```

The image ships with the kit pre-cloned at `/opt/lighter-agent-kit` and
runs `lighter-mcp serve` on `:8791` by default.

</details>

<details>
<summary><b>From source (development)</b></summary>

```bash
git clone https://github.com/iamgoatedaf/lighter-mcp
cd lighter-mcp
python3 -m venv .venv && .venv/bin/pip install -e ".[dev,http]"
.venv/bin/lighter-mcp init
```

</details>

After any path above, `lighter-mcp doctor` should print a green health envelope.

## Modes and tools

| Mode      | Reads | Paper trading | Live trading | Transfers / Withdrawals | Tools |
|-----------|:-----:|:-------------:|:------------:|:-----------------------:|:-----:|
| readonly  | ✅    | —             | —            | —                       | 21    |
| paper     | ✅    | ✅            | —            | —                       | 32    |
| live      | ✅    | ✅            | gated        | —                       | 40    |
| funds     | ✅    | ✅            | gated        | gated                   | 42    |

`live` and `funds` additionally require explicit `[live]` / `[funds]`
config blocks with allowlists, notional caps, leverage caps, and
confirmation flags. See [`docs/configuration.md`](docs/configuration.md).

### Read-only workflows

| Tool | Example request |
| --- | --- |
| `lighter_order_status` | “What filled on client order 123?” Returns exchange status, filled amount, average execution price, remainder and update time. Continue with the returned cursor for older orders. |
| `lighter_account_snapshot` | “Show my Core and RH accounts.” Returns equity, free collateral, positions and open orders for the selected profiles. |
| `lighter_market_quote` | “Estimate a market buy of 0.1 BTC.” Reports visible coverage, average price, slippage from the best level, fee estimate and book receipt time. |

Configure named profiles in the [configuration reference](docs/configuration.md#named-accounts-for-read-only-tools). The quote uses the account tier when available. Pass the known effective `taker_fee_bps` for market-specific pricing. An unknown fee is returned as null.

## Slash commands and sub-agent (Cursor / Claude Code / Codex)

The adapters ship a pre-built UI layer driven by the same MCP tools:

| Command              | What it does |
|----------------------|--------------|
| `/lighter-status`    | Active mode, daily-notional remaining, equity, open orders. |
| `/lighter-positions` | Positions with entry / mark / PnL / liq distance. |
| `/lighter-kill`      | Panic close: `close_all(with_cancel_all=true)`, two-step confirm with the literal word `confirm`. |
| `/lighter-paper`     | Switch active mode to paper. Prompts before editing config. |
| `/lighter-audit`     | Tail the audit log with filters (last N hours, only failures, by tool). |

Plus a dedicated **`lighter-trader` sub-agent** with a narrow
`lighter_*`-only tool budget that cannot edit source files and refuses to
chain a kill without an explicit confirmation word.

The single source of truth for these prompts lives in
[`adapters/_shared/`](adapters/_shared/). Per-platform folders are
symlinks back into it.

## Agent adapters

| Platform        | MCP tools | SKILL / system prompt | Slash commands | Sub-agent | Hook | Auto-install |
|-----------------|:--:|:--:|:--:|:--:|:--:|---|
| Cursor          | ✅ | rule (`.mdc`) | ✅ | ✅ | ✅ | `lighter-mcp init --agents cursor` |
| Claude Code     | ✅ | SKILL.md | ✅ | ✅ | ✅ | `lighter-mcp init --agents claude-code` |
| Claude Desktop  | ✅ | SKILL paste | ❌ | ❌ | ❌ | `lighter-mcp init --agents claude-desktop` |
| Codex           | ✅ | SKILL.md | ✅ | ✅ | ✅ | `lighter-mcp init --agents codex` |
| OpenClaw / Telegram | ✅ | mapping doc | bot-side | ❌ | bot-side | manual — see [`adapters/openclaw/`](adapters/openclaw/) |
| Generic MCP     | ✅ | by hand | — | — | — | see [`adapters/generic/`](adapters/generic/) |

`lighter-mcp init` (no `--agents`) detects all installed agents at once.
Per-platform READMEs explain exactly which UI surfaces exist for that
agent and which require workarounds.

## Examples

End-to-end walkthroughs in [`examples/`](examples/):

- [`paper-demo.md`](examples/paper-demo.md) — first paper trade,
  step-by-step.
- [`guarded-live-order.md`](examples/guarded-live-order.md) — full
  two-step confirm flow on `lighter_live_market_order`.
- [`funding-scan.md`](examples/funding-scan.md) — read-only scan of
  funding rates across symbols.
- [`live-pnl-watcher/`](examples/live-pnl-watcher/) — two-pane
  terminal workflow: a WebSocket-driven PnL view that hot-reloads on
  `paper-state.json` changes, plus a `trade.sh` CLI wrapper for
  long/short/status while the watcher is running.

**Hosted documentation site** — [`website/`](website/) is a Mintlify
project. Push to GitHub and Mintlify auto-deploys the site at
`https://lighter-mcp.mintlify.app` (or your custom domain). Local
preview: `cd website && npm run dev`.

Markdown deep-dives in [`docs/`](docs/) (legacy / source material for
the site):

- [`getting-started.md`](docs/getting-started.md)
- [`configuration.md`](docs/configuration.md) — every key in the TOML.
- [`audit-log.md`](docs/audit-log.md) — record format, redaction rules,
  retention strategy.
- [`security.md`](docs/security.md) — companion to top-level
  [`SECURITY.md`](SECURITY.md).

## Development

```bash
python3.11 -m venv .venv
.venv/bin/pip install -e ".[dev,http]"
.venv/bin/ruff check .
.venv/bin/pytest -q   # 53 tests, fully hermetic by default
```

Tests that need a real `lighter-agent-kit` checkout are auto-skipped
unless `LIGHTER_KIT_PATH` is set. See [`CONTRIBUTING.md`](CONTRIBUTING.md)
for the contribution workflow and the bar for changes that touch
`safety.py`, `confirmations.py`, or any `lighter_live_*` /
`lighter_funds_*` tool.

## Compatibility notes

- The installer pins Agent Kit to `9798b37`. On macOS/Linux, credentials and paper state stay in `~/.lighter/lighter-agent-kit`. Existing installations can keep their configured Kit path.
- Python ≥ 3.10. Built and tested on macOS and Ubuntu; Windows works for
  the server itself, but the per-platform adapters use symlinks — run
  [`adapters/_shared/sync.sh`](adapters/_shared/sync.sh) to materialize
  them as real files.

## Project status

**Alpha (`0.1.1`).** Tool surface is stable enough to use, but expect
schema-level breaking changes between minor versions until `1.0`. See
[`CHANGELOG.md`](CHANGELOG.md).

## License

MIT — see [LICENSE](LICENSE).

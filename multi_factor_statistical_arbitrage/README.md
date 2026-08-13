# Multi-Factor Statistical Arbitrage Hummingbot V2 controller

This directory is the complete submission bundle. Copy its contents into the
root of a Hummingbot repository while preserving the directory structure.

Submission contents:

- `strategy.md`: required strategy description;
- `controllers/generic/multi_factor_statistical_arbitrage_controller.py`: conventional V2 entry point;
- `controllers/generic/multi_factor_statistical_arbitrage/`: complete controller implementation;
- `conf/controllers/conf_generic.multi_factor_statistical_arbitrage.yml`: Gate-ready controller settings,
  with the alternative Bitget profile documented in comments;
- `conf/scripts/conf_v2_multi_factor_statistical_arbitrage.yml`: V2 launcher settings;
- `test/controllers/generic/multi_factor_statistical_arbitrage/`: automated unit tests.

The bundle intentionally excludes databases, logs, API credentials, internal
specifications, connector changes, and unrelated Hummingbot core changes.

Multi-Factor Statistical Arbitrage is a cross-sectional statistical-arbitrage controller for USDT
perpetuals. Public Binance USDT-M data drives the signal; the connector and
explicit instrument mappings in YAML define the execution venue.

The conventional Hummingbot entry point is
`controllers/generic/multi_factor_statistical_arbitrage_controller.py`. Numerical logic is kept in small,
testable modules:

- `binance_feed.py`: public hourly candles and funding settlements;
- `signal_engine.py`: robust PCA residuals, OU scores, lagged market beta, and
  funding orthogonalization;
- `portfolio.py`: four sleeves, hysteresis, capped-alpha sizing, beta balancing,
  aggregation, and portfolio limits;
- `execution.py`: venue-neutral target-to-delta conversion and order staging;
- `state_store.py`: SQLite cache, durable strategy state, and telemetry;
- `controller.py`: Hummingbot lifecycle, account reconciliation, and executors.

## Start-up

Preload the versioned research cache before starting Hummingbot:

```bash
python -m controllers.generic.multi_factor_statistical_arbitrage.bootstrap \
  --state-db-path data/multi_factor_statistical_arbitrage_gate_state.sqlite \
  --universe-version binance-usdt-perpetual-v1
```

Then start the V2 script configuration:

```text
start --v2 conf_v2_multi_factor_statistical_arbitrage.yml
```

The execution connector, mapping version, position mode, order type, and every
instrument mapping are configured only in `conf/controllers/conf_generic.multi_factor_statistical_arbitrage.yml`.
Validate that mapping against current connector metadata before deployment and
increment `execution_mapping_version` when it changes. `contract_multiplier`
converts connector quantity into economic base units; `price_scale` is needed only
when the execution contract uses a verified price denomination different from the
Binance signal contract.

Set `dry_run: true` to calculate signals, targets, and quantized order plans without
creating executors or changing account leverage/position mode. Dry-run sizing uses
`total_amount_quote` as paper NAV. Set `dry_run: false` only after validating the
account, mappings, order type, and position mode.

## Execution behavior

At each closed UTC hour the controller updates the Binance cache, checks 90-day
history and liquidity, calculates multi-factor signals, updates due sleeves, and reconciles
the aggregate target against venue positions. Openings use balanced long/short
limit tranches and refresh at the configured cadence. After the 60-second deadline,
remaining deltas may use the bounded market fallback. A one-sided partial fill
pauses new exposure and prioritizes the missing hedge. Hard exits and other
risk-reducing actions use aggressive execution.

The kill switch is persistent. After investigating its cause, set
`reset_kill_switch: true` for one controlled restart and immediately return it to
`false`.

## Telemetry

Telemetry is stored in the SQLite `telemetry` table. Every status payload contains
`schema_version`, `severity`, and a user-facing `message`; blocking states also
include a `required_action`. Repeated identical status callbacks are deduplicated.

Principal events:

- `TARGET_READY`: signal timestamps, funding diagnostics, target weights, venue
  basis, planned deltas, and a compact portfolio summary;
- `ORDERS_SUBMITTED`: counts of create/cancel actions sent to executors;
- `FIRST_FILL` / `FILL_PROGRESS`: quantities, price, fee, decision mid, and slippage;
- `AGGRESSIVE_FALLBACK`: reason and attempt number for market execution;
- `HARD_EXIT`: symbols removed from the research/execution intersection;
- `VENUE_ECONOMIC_SNAPSHOT`: connector-independent unrealized PnL and fees;
- `RESEARCH_CACHE_*`, `SIGNAL_ERROR`, `SKIP_STALE_SIGNAL`, and risk statuses:
  actionable diagnostics for skipped cycles.

The common Hummingbot connector interface does not expose authenticated funding
payments and realized PnL consistently. Those fields remain explicitly unsupported
in the generic economic snapshot rather than being inferred from Binance signal
funding.

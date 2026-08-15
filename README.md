# Multi-Factor Statistical Arbitrage Hummingbot V2 controller

This directory is the complete submission bundle. Copy its contents into the
root of a Hummingbot repository while preserving the directory structure.

Documentation is centralized in the repository root. Submission structure:

- `README.md`: installation, configuration, operation, and testing guide;
- `strategy.md`: strategy description;
- `controllers/generic/multi_factor_statistical_arbitrage_controller.py`: V2 entry point;
- `controllers/generic/multi_factor_statistical_arbitrage/`: controller and numerical modules;
- `conf/controllers/conf_generic.multi_factor_statistical_arbitrage.yml`: Gate snapshot;
- `conf/controllers/conf_generic.multi_factor_statistical_arbitrage_bitget.yml`: Bitget snapshot;
- `conf/controllers/*_mapping_report.json`: venue coverage reports;
- `scripts/generate_multi_factor_execution_mappings.py`: optional Gate/Bitget generator;
- `conf/scripts/conf_v2_multi_factor_statistical_arbitrage*.yml`: venue launchers;
- `test/controllers/generic/multi_factor_statistical_arbitrage/`: automated tests.

Multi-Factor Statistical Arbitrage is a cross-sectional statistical-arbitrage controller for USDT
perpetuals. Public Binance USDT-M data drives the signal; the selected connector
and its versioned mapping snapshot define the execution universe.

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
- `mapping_generator.py`: deterministic public-catalog intersection and YAML rendering;
- `controller.py`: Hummingbot lifecycle, account reconciliation, and executors.

## Start-up

The supplied Gate and Bitget YAML files are versioned execution snapshots. To
rebuild either mapping from current public metadata before a future deployment,
optionally run one of these commands:

```bash
python scripts/generate_multi_factor_execution_mappings.py \
  --execution-connector gate_io_perpetual \
  --output conf/controllers/conf_generic.multi_factor_statistical_arbitrage.yml

python scripts/generate_multi_factor_execution_mappings.py \
  --execution-connector bitget_perpetual \
  --output conf/controllers/conf_generic.multi_factor_statistical_arbitrage_bitget.yml
```

The generator accepts exact base-asset matches only, rejects pre-market,
inactive, delisting, duplicate, and ambiguous contracts, computes a content
hash, and replaces the YAML atomically. It does not change the Binance research
filters or run while the strategy is active. A regenerated snapshot takes effect
on the next controlled restart; regeneration frequency is an operator decision.
The included coverage report records the inputs, exclusions, version, and hash
used for the supplied snapshot.

When an active mapping disappears from the Binance intersection but remains
tradable on the venue, the generator moves it to `exit_only_mappings`. The
controller loads that market, excludes it from signals and openings, and sends
only reduce-only closure orders for positions opened under the removed mapping. Do not remove an
exit-only row until the venue account is confirmed flat. If the venue itself no
longer reports a previously mapped contract as tradable, the generator refuses
to overwrite the YAML because an automatic close can no longer be guaranteed.
Only after confirming that contract is flat may an operator use
`--confirm-unavailable-removals-are-flat`.

Preload the versioned research cache using the state database belonging to the
selected venue. For Gate:

```bash
python -m controllers.generic.multi_factor_statistical_arbitrage.bootstrap \
  --state-db-path data/multi_factor_statistical_arbitrage_gate_state.sqlite \
  --universe-version binance-usdt-perpetual-v1
```

Then start the V2 script configuration:

```text
start --v2 conf_v2_multi_factor_statistical_arbitrage.yml
```

For Bitget, replace the state database with
`data/multi_factor_statistical_arbitrage_bitget_state.sqlite` during bootstrap,
then start:

```text
start --v2 conf_v2_multi_factor_statistical_arbitrage_bitget.yml
```

The execution connector, immutable mapping version/hash, position mode, order
type, and instrument mappings are configured only in the selected venue YAML.
Gate's Hummingbot connector converts exchange contract
size into base-asset amount, while Bitget's connector sends and reports base
amount directly. Exact-base mappings therefore use `contract_multiplier: 1` and
`price_scale: 1` on both venues.

The supplied snapshots register every exact match rather than imposing a fixed
asset cap. Missing trading rules or stale books reduce only the executable
intersection; they never change the Binance research filter or its 30-contract
minimum.

Set `dry_run: true` to calculate signals, targets, and quantized order plans
without creating executors or changing account leverage/position mode. Dry-run
sizing uses `total_amount_quote` as paper NAV. With `dry_run: false`, the same
venue-neutral plan is submitted through the connector selected in YAML.

## Tests

From the Hummingbot repository root, run:

```bash
pytest -q test/controllers/generic/multi_factor_statistical_arbitrage
```

The suite covers market-data boundaries, mapping generation and transitions,
signal calculations, portfolio construction, state persistence, execution
staging, and exit-only reconciliation.

## Gate backtest results

The Gate backtest from 2024-01-01 through 2026-07-31 reported:

- CAGR: **+27.9%**
- Sharpe ratio: **1.37** (annualized risk-adjusted return)
- Maximum drawdown: **14.9%** (peak-to-trough decline)
- Beta vs BTC: **0.037** (directional market sensitivity)

These results are not a forecast. Execution prices, fees, funding, liquidity,
and fills may differ in live trading.

## Execution behavior

At each closed UTC hour the controller updates the Binance cache, checks 90-day
history and liquidity, calculates multi-factor signals, updates due sleeves, and reconciles
the aggregate target against venue positions. Openings use balanced long/short
limit tranches and refresh at the configured cadence. After the 60-second deadline,
remaining deltas may use the bounded market fallback. A one-sided partial fill
pauses new exposure and prioritizes the missing hedge. Hard exits and other
risk-reducing actions use aggressive execution.

Mapping-transition exits are prepared before Binance research updates. A research
API or cache failure therefore cannot suppress a valid exit-only reduction. A
retired contract without a fresh executable market emits the critical
`EXIT_ONLY_MARKET_UNAVAILABLE` event and requires venue-side intervention.

The kill switch is persistent. After investigating its cause, set
`reset_kill_switch: true` for one controlled restart and immediately return it to
`false`.

## Telemetry

Telemetry is stored in the SQLite `telemetry` table. Every status payload contains
`schema_version`, `severity`, and a user-facing `message`; blocking states also
include a `required_action`. Repeated identical status callbacks are deduplicated.

Principal events:

- `TARGET_READY`: signal timestamps, funding diagnostics, target weights, venue
  basis, planned deltas, mapping coverage, and a compact portfolio summary;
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

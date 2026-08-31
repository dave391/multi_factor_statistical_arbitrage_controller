# Multi-Factor Statistical Arbitrage Hummingbot V2 controller

Multi-Factor Statistical Arbitrage is a cross-sectional statistical-arbitrage
controller for Gate USDT perpetuals. Public Binance USDT-M data drives the
signal; the current exact Binance/Gate intersection defines execution coverage.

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

## Condor start-up

This controller is deployed by the Condor strategy
`multi_factor_statistical_arbitrage.gate` after the deterministic
`gate_universe_manager` returns `READY` or `READY_RECOVERY` before deployment.
While the bot is active it audits the catalogs every 24 hours and applies a
changed mapping through a same-container rollover. Orders are cancelled,
positions and SQLite state are preserved, and the venue, model parameters,
leverage, selected capital policy, and risk settings remain fixed after launch.

No V2 launcher YAML or manual bootstrap command is required. The controller
warms its versioned Binance cache inside its bot container and emits
`RESEARCH_CACHE_WARMING` without trading until at least 30 contracts have
complete history.

The supplied Gate bootstrap snapshot registers every exact match rather than
imposing a fixed asset cap. Condor refreshes it immediately before a flat-account
launch. This can initialize hundreds of Gate order books. Validate
connector readiness, quote freshness, rate limits, memory, and signal latency in the target
deployment before enabling live orders. Missing trading rules or stale books
reduce only the executable intersection; they never change the Binance research
filter or its 30-contract minimum.

For a scale acceptance run, keep `dry_run: true`, load the full venue YAML, and
observe at least one complete hourly cycle. Require connector readiness, no
repeating subscription or rate-limit failures, stable process memory, fresh-book
coverage in `TARGET_READY.execution_coverage`, and a signal age below
`max_signal_age_seconds`. This operational check is venue- and account-specific;
unit tests cannot certify it.

Set `dry_run: true` to calculate signals, targets, and quantized order plans without
creating executors or changing account leverage/position mode. Dry-run sizing uses
`total_amount_quote` as paper NAV in both capital modes. In live operation,
`capital_mode: fixed` allocates `min(account NAV, total_amount_quote)`, while
`capital_mode: account_nav` allocates and compounds the full account NAV.
`account_nav` emits a startup warning and requires an account dedicated solely to
this strategy: other activity changes allocation and drawdown. Set `dry_run:
false` only after validating the account, mappings, order type, and position mode.

## Tests

From the Hummingbot repository root, run:

```bash
pytest -q test/controllers/generic/multi_factor_statistical_arbitrage
pytest -q test/condor/test_gate_universe_manager.py
```

The suite covers market-data boundaries, mapping integrity and transitions,
signal calculations, portfolio construction, state persistence, execution
staging, and exit-only reconciliation.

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

Condor also advances a state-continuity token during each universe rollover. If
the controller does not reopen the expected SQLite generation, it emits
`STATE_CONTINUITY_FAILED` and blocks every automatic order, including reductions.

## Telemetry

Telemetry is stored in the SQLite `telemetry` table. Every status payload contains
`schema_version`, `severity`, and a user-facing `message`; blocking states also
include a `required_action`. Repeated identical status callbacks are deduplicated.

Principal events:

- `ACCOUNT_NAV_CAPITAL_MODE_WARNING`: full-NAV compounding is active and the
  account must be dedicated to this strategy;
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

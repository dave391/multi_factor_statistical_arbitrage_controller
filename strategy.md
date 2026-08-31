# Multi-Factor Statistical Arbitrage

## Description

Multi-Factor Statistical Arbitrage is a market-neutral, cross-sectional
mean-reversion controller for USDT perpetuals. It uses public Binance USDT-M
hourly candles and settled funding as a consistent research feed and executes
exclusively through Hummingbot's `gate_io_perpetual` connector.

Every 24 hours, the controller fits five robust principal components to a rolling
960-hour return window. For every asset it constructs the cumulative return not
explained by those common factors and estimates its mean-reversion dynamics with
an Ornstein-Uhlenbeck model. Negative standardized residuals become long
candidates and positive residuals become short candidates. The distance from
equilibrium is scaled by the convergence expected before the next rebalance.

Binance funding is not counted as execution income. Its 72-hour cross-sectional
rank is regressed out of the residual score to reduce crowding bias. Actual
funding economics belong exclusively to the Gate.io account.

Four sleeves diversify selection size and holding horizon:

| Sleeve | Assets per side | Hysteresis band | Rebalance |
| --- | ---: | ---: | ---: |
| A | 8 | 2.5 | 12h |
| B | 12 | 2.5 | 12h |
| C | 8 | 2.0 | 24h |
| D | 12 | 2.0 | 24h |

Each sleeve sizes by capped expected alpha, balances long and short market beta
within a 2x leg-ratio constraint, and contributes to the averaged target.

## Markets

The research universe consists of active Binance linear USDT perpetuals with at
least 2,160 hourly observations and a 30-day median daily quote volume of at
least 5,000,000 USD. At least 30 research instruments must remain eligible.

Execution is fixed to active, direct, non-pre-market Gate.io USDT perpetuals.
Before launch and every 24 hours afterward, the Condor routine refreshes the
one-to-one exact base-symbol intersection between Binance and Gate. Prefixed-token
equivalence is never inferred. Research eligibility remains independent from
venue eligibility; only instruments satisfying both can receive new exposure.

The strategy is best suited to broad, liquid markets with reliable cross-venue
price linkage and temporary relative-value dislocations. It is not intended for
narrow universes, persistent one-way repricing, stale books, or degraded
execution conditions.

## Parameters

- `execution_connector`: fixed to `gate_io_perpetual`.
- `symbol_mappings`: exact Binance signal symbol to Gate trading-pair mappings,
  refreshed before launch and audited every 24 hours.
- `capital_mode`: `fixed` uses the smaller of account NAV and
  `total_amount_quote`; `account_nav` uses the full live NAV and compounds.
- `total_amount_quote`: configurable fixed budget and dry-run paper NAV (800 by
  default).
- **Account warning:** `account_nav` assumes an account dedicated exclusively to
  this strategy; other activity changes sizing and drawdown measurements.
- `dry_run`: when true, computes signals and order plans without creating
  executors or changing account settings.
- `leverage`: fixed to 1.
- `position_mode`: fixed to HEDGE.
- `pca_window_hours`, `pca_refit_hours`, `pca_factors`: 960 hours, 24 hours, and
  five learned common factors.
- `funding_window_hours`: 72-hour funding window for signal orthogonalization.
- `min_history_hours`, `min_dollar_volume_usd`, `min_universe`: research
  eligibility requirements.
- `sleeves`: four selection and rebalance specifications shown above.
- `max_symbol_weight_pct`, `max_gross_pct`: 10% per symbol and 100% gross.
- `drawdown_derisk_pct`, `kill_switch_drawdown_pct`: 8% exposure reduction and
  persistent shutdown at 15%.
- `min_free_collateral_pct`: 30%; lower availability reduces targets to zero.
- `max_order_notional_usd`: 100 USD maximum per staged action.
- `limit_refresh_seconds`, `opening_execution_deadline_seconds`,
  `opening_market_fallback`: limit refresh and bounded fallback controls.
- `state_db_path`: SQLite research cache, state, watermarks, and telemetry.
- `state_continuity_token`, `expected_previous_state_continuity_token`: prove
  that a same-container rollover reopened the expected SQLite generation.

## Risk and execution

Openings are staged as balanced long/short limit tranches. If one leg fills first,
the controller pauses new exposure and prioritizes the missing hedge. After the
configured 60-second deadline, residual deltas may use a bounded market fallback.
Risk reductions, removed instruments, and sign changes are handled before new
openings. A held instrument that loses research or execution eligibility becomes
a hard exit.

The controller rejects stale signals and stale or one-sided Gate books. It
suppresses openings under low free collateral, unknown positions, or an
incomplete hedge. The drawdown kill switch is persisted across restarts and can
only be reset through an explicit controlled configuration change.

## Status and events

The status output reports execution mode, controller state, latest hourly close,
research and execution universe sizes, target count, pending deltas, account NAV,
and current drawdown.

Important events include:

- `TARGET_READY`: a new signal, portfolio target, and execution plan are ready;
- `ORDERS_SUBMITTED`: executor actions were sent to Hummingbot;
- `FIRST_FILL` and `FILL_PROGRESS`: fill price, quantity, fee, and slippage;
- `AGGRESSIVE_FALLBACK`: a residual delta reached bounded market execution;
- `HARD_EXIT`: a held instrument lost eligibility;
- `RESEARCH_CACHE_*`, `SIGNAL_ERROR`, and `SKIP_STALE_SIGNAL`: research or
  freshness prevented a normal rebalance;
- `LOW_FREE_COLLATERAL`: targets were reduced to zero;
- `KILL_SWITCH_LATCHED`: persistent drawdown shutdown was activated;
- `OPENINGS_PAUSED_FOR_HEDGE`: the missing hedge leg was prioritized.

Structured SQLite telemetry stores signal diagnostics, targets, planned orders,
venue basis, fills, fees, slippage, risk status, and Gate economic snapshots.

## Autonomous operation

Condor decides when the controller may launch; it does not trade. Before the
initial deployment it refreshes the exact ticker intersection and validates the
fixed contract. While active, it audits the universe once every 24 hours. A
change triggers an immediate stop/start of the strategy inside the same container:
orders are cancelled, positions remain on Gate, SQLite remains mounted, and the
new mapping is loaded. Active-universe positions continue toward their persisted
targets; removed held instruments become exit-only hard exits. Hummingbot owns
all deterministic research, portfolio, risk, and execution decisions.

## Validation and limitations

Historical research is not a forecast. Binance is the signal source, while live
prices, fills, fees, slippage, funding, and liquidity come from Gate.io. Dry-run
mode validates data, signals, targets, venue eligibility, and quantized order
planning but does not simulate fills or P&L. A complete target-environment dry run
is required before unattended live deployment.

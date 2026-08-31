# Multi-Factor Statistical Arbitrage

An autonomous, market-neutral Hummingbot strategy for Gate.io USDT perpetuals.
Binance USDT-M public data supplies the cross-sectional research universe and
signals; all orders and account risk remain on Gate.io.

This repository contains only the files authored for the strategy:

- `controllers/`: Hummingbot V2 controller and numerical modules;
- `conf/controllers/`: the approved Gate.io configuration and bootstrap mapping;
- `condor/`: the autonomous operator, Gate playbook, and universe-refresh routine;
- `test/`: controller and Condor contract tests;
- `strategy.md`: competition-facing strategy specification.

It intentionally excludes credentials, databases, logs, generated caches,
exchange-specific experiments, and copies of the Hummingbot or Condor source
repositories.

## Division of responsibility

Condor is the lifecycle operator. It checks the account and public catalogs,
rebuilds the exact Binance/Gate ticker intersection, and decides whether
deployment is safe. While the bot runs, it repeats a read-only universe audit
every 24 hours. A changed universe is applied immediately through a same-container
strategy restart that cancels orders but preserves positions and SQLite state.

Hummingbot is the deterministic trading engine. The controller downloads and
caches Binance hourly candles and funding, calculates PCA/OU signals, constructs
the beta-balanced portfolio, applies risk controls, and executes only through
`gate_io_perpetual`.

## Install

Copy the repository overlays into current Hummingbot API and Condor checkouts,
preserving their paths. See [INSTALLATION.md](INSTALLATION.md) for the exact
commands and validation sequence.

The installed Hummingbot API must expose the saved config as:

```text
conf_generic.multi_factor_statistical_arbitrage
```

Configure `gate_io_perpetual` under the Hummingbot API account named
`master_account`, then start the Condor strategy
`multi_factor_statistical_arbitrage.gate` in `dry_run`, `run_once`, and finally
`loop` mode.

## Autonomous launch sequence

1. Condor checks for an already active owned bot.
2. If none exists, it validates the Gate controller and applies the selected
   launch-time capital policy.
3. `gate_universe_manager` reads the current Binance and Gate catalogs.
4. On a flat account, the routine saves a fresh exact-base mapping plus its
   content hash. With open positions it keeps the installed mapping unchanged.
5. Condor deploys only after `READY` or `READY_RECOVERY`.
6. Hummingbot initializes Gate markets and warms its local Binance cache without
   placing orders until the research requirements are satisfied.
7. The controller processes each closed UTC hour, submits balanced long/short
   actions, reconciles fills, and persists telemetry and risk state.
8. Condor monitors status and notifies the operator about blocking conditions.
9. Every 24 hours Condor audits the catalogs. If the mapping changed, it stops
   and starts the strategy in the same container, updates active and exit-only
   mappings, and verifies SQLite state continuity.

## Safety properties

- execution venue fixed to `gate_io_perpetual`;
- leverage fixed to 1 and position mode fixed to HEDGE;
- no speculative aliases between prefixed and unprefixed contracts;
- daily mapping changes are applied without flattening valid Gate positions;
- removed held mappings become exit-only and cannot receive new exposure;
- a continuity-token mismatch blocks every automatic controller action;
- maximum 100% gross exposure and 10% per-symbol weight;
- configurable capital policy: capped `fixed` allocation by default, or full
  compounding `account_nav` allocation for a dedicated strategy account;
- exposure halved at 8% drawdown and persistent shutdown at 15%;
- low collateral, stale signals, stale books, and incomplete hedges suppress new
  exposure;
- all reductions and hard exits take priority over openings.

## Tests

From a compiled Hummingbot repository containing the overlays:

```bash
pytest -q test/controllers/generic/multi_factor_statistical_arbitrage
pytest -q test/condor/test_gate_universe_manager.py
```

The test suite covers data boundaries, PCA/OU calculations, portfolio sizing,
mapping transitions, state persistence, staged execution, exit-only behavior,
and the Condor universe-refresh contract.

The controller integration module is skipped when Hummingbot's compiled native
extensions are unavailable; pure strategy and Condor tests remain runnable from
the standalone repository with its root on `PYTHONPATH`.

## Operational note

The bootstrap YAML contains a versioned mapping snapshot so the artifact can be
validated offline. Condor refreshes it before deployment and audits it every 24
hours. Changed catalogs trigger a same-container rollover because Hummingbot loads
connector markets when the strategy starts. A broad universe may initialize
hundreds of Gate order books; perform a full dry-run acceptance cycle on the
target infrastructure before enabling unattended live operation.

Historical results are research evidence, not a performance guarantee. Live
fees, funding, slippage, liquidity, exchange limits, and connectivity can differ
materially from the simulation.

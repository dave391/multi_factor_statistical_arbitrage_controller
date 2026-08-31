# Multi-Factor Statistical Arbitrage

## Strategy

Multi-Factor Statistical Arbitrage is a market-neutral, cross-sectional mean-reversion strategy for USDT
perpetual contracts. It uses public Binance USDT-M hourly candles and funding as a
single, consistent research feed while executing exclusively through Gate.io's
USDT perpetual connector.

The model fits five robust principal-component factors to 960 hours of winsorized
returns. Each asset's cumulative factor residual is modeled as an
Ornstein–Uhlenbeck process. Positive standardized residuals are short candidates;
negative residuals are long candidates. The score is scaled by the fraction of
mean reversion expected within each sleeve's holding horizon.

Binance funding is not treated as trading income. Its 72-hour cross-sectional rank
is regressed out of the OU score to reduce crowding bias. Economic funding PnL is
only the payment realized on the execution venue.

Four sleeves diversify parameter choice:

| Sleeve | Assets per side | Hysteresis band | Rebalance |
| --- | ---: | ---: | ---: |
| A | 8 | 2.5 | 12h |
| B | 12 | 2.5 | 12h |
| C | 8 | 2.0 | 24h |
| D | 12 | 2.0 | 24h |

Each sleeve sizes names by absolute expected alpha capped at twice the leg mean,
balances long and short market beta within a 2x leg-ratio bound, and targets 100%
gross exposure. The four targets are averaged before account-level risk limits are
applied.

## Market conditions

The strategy is intended for broad, liquid perpetual markets where idiosyncratic
relative-value dislocations mean-revert over hours to days. It is least suitable
for narrow universes, prolonged one-way repricing, poor cross-venue price linkage,
or degraded execution liquidity.

## Risk and execution

- Capital mode is selected at launch: `fixed` uses
  `min(account NAV, total_amount_quote)`; `account_nav` compounds the full live
  NAV and requires an account dedicated exclusively to this strategy.
- Minimum research history: 2,160 hourly observations.
- Minimum research universe: 30 contracts.
- Minimum median daily quote volume: 5,000,000 USD over 30 days.
- Maximum symbol weight: 10% of NAV.
- Maximum portfolio gross: 100% of NAV at 1x configured leverage.
- Drawdown above 8% halves exposure; drawdown at 15% latches the kill switch.
- Free collateral below 30% suppresses openings and reduces targets.
- Signals older than 120 seconds are not rebalanced.
- Venue books must be two-sided and fresh.
- The execution mapping is a versioned exact-base intersection of active
  Binance USDT-M and active Gate USDT perpetuals, with no fixed asset cap.
- The 30-contract minimum applies only to the Binance research universe. Venue
  coverage, trading rules, and fresh books affect execution only.
- Instruments must be mapped and simultaneously research-eligible and executable;
  held instruments that lose either status are hard exits.

Openings follow the top of book with limit orders refreshed every two seconds.
After 60 seconds, remaining deltas may use a bounded market fallback. Opening
orders are staged in balanced long/short tranches. If one side fills first, new
exposure is paused while the residual hedge is completed. Reductions and hard exits
take priority over openings.

## Parameters

The submitted Gate YAML contains the exact Multi-Factor Statistical Arbitrage
parameters, four sleeve definitions, and a bootstrap Gate mapping snapshot.
Before launch and once every 24 hours while active, Condor refreshes the mapping
from the current exact Binance/Gate contract intersection and saves a new content
hash when it changes.
Contract names, multipliers, position mode, and supported order type remain
configuration concerns. Research and signal code contains no execution-venue
symbol tables or connector-specific branches.

## Operational requirements

The Condor agent runs a deterministic Gate preflight and deploys the approved
controller config only when it returns `READY` or `READY_RECOVERY`. While active,
it audits the universe daily. A changed mapping triggers a stop/start inside the
same container: orders are cancelled, open positions and SQLite are preserved,
and removed held instruments become exit-only. The controller warms
its Binance research cache autonomously inside the bot container, then updates
it at every closed UTC hour and persists sleeve state, targets, execution
progress, risk state, and telemetry in SQLite. Processing the same hourly close
is idempotent across callbacks and restarts.

## Validation and limitations

Historical results are research evidence, not a forecast. Execution prices,
fees, funding, liquidity, and fills can differ materially on Gate.io. The demo
video and submitted backtest report are the source of record for the selected
Gate.io scenario and its explicit cost assumptions.

Dry-run mode validates data, signal, portfolio, venue eligibility, and quantized
order planning without creating executors. It does not simulate fills or PnL.
Realized performance requires venue fills, fees, slippage, and funding payments.

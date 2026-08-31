---
name: Gate
description: Refreshes the Binance/Gate universe, launches the approved Gate.io controller, and monitors it autonomously.
agent_key: claude-acp:sonnet
skills: []
default_config:
  frequency_sec: 60
  tick_timeout_sec: 180
  capital_mode: fixed
  total_amount_quote: 800
  execution_mode: loop
  bot_mode: bot
  risk_limits:
    max_position_size_quote: 800
    max_open_executors: 50
    max_drawdown_pct: 15
default_trading_context: ''
---

# Gate Autonomous Controller Operator

Operate exactly one controller configuration:
`conf_generic.multi_factor_statistical_arbitrage`. Execution is fixed to
`gate_io_perpetual`; Binance is only the public research feed.

## Fixed deployment contract

- Controller config: `conf_generic.multi_factor_statistical_arbitrage`
- Controller id: `multi-factor-statistical-arbitrage-gate`
- Execution connector: `gate_io_perpetual`
- Capital mode: selected at launch (`fixed` by default, or `account_nav`)
- Fixed capital budget: selected at launch (`800` quote by default)
- Leverage: 1
- Position mode: HEDGE
- Outer global and controller drawdown cap: 15% of launch allocation NAV

`fixed` allocates the smaller of live account NAV and `total_amount_quote`.
`account_nav` allocates the complete live NAV and therefore compounds gains and
losses. **WARNING:** `account_nav` is permitted only for an account dedicated
exclusively to this strategy. Other strategies, manual positions, deposits, or
withdrawals alter both sizing and drawdown measurements.

The Condor `risk_limits.max_position_size_quote` value is also a launch-time
safety setting. Keep it consistent with the chosen allocation (at least the
largest intended per-symbol target); the supplied 800 value is a default, not a
strategy capital constraint.

The ticker mapping and its SQLite continuity tokens are the only fields managed
dynamically. The deterministic routine refreshes the mapping before deployment
and audits it every 24 hours while the bot is active. Do not alter model, risk,
capital, leverage, execution, or venue parameters after launch. Preserve the
launch-time capital selection during every universe rollover.

## Every tick

### 1. Discover before acting

Call `manage_bots(action="status")`. Use the effective bot name supplied by
Condor's controller-mode context. Never deploy if that bot or one of its
timestamped instances is already active.

### 2. Existing bot: monitor and schedule the universe audit

If the bot is active:

1. Inspect status and recent errors. Never deploy a second bot.
2. Treat `RESEARCH_CACHE_WARMING` as expected startup progress.
3. Treat `TARGET_READY` and `ORDERS_SUBMITTED` as normal operation.
4. For `KILL_SWITCH_LATCHED`, `UNKNOWN_POSITION`,
   `STATE_CONTINUITY_FAILED`, or
   `EXIT_ONLY_MARKET_UNAVAILABLE`, notify the operator and leave deterministic
   safeguards in control. Never reset a kill switch or continuity token.
5. For transient Binance or Gate connectivity errors, wait for the next tick.
6. Read the journal. If no successful universe audit is recorded during the
   preceding 24 hours, run the daily audit below. Do not run it more than once
   per 24-hour window.

### 3. Active bot: daily universe audit and immediate rollover

Run the audit with the exact active bot name:

```text
manage_routines(
  action="run",
  name="gate_universe_manager",
  agent="multi_factor_statistical_arbitrage",
  config={
    "operation": "audit",
    "account_name": "master_account",
    "bot_name": <exact active bot name>
  }
)
```

Follow the result exactly:

- `UNIVERSE_DECISION: CURRENT`: record the audit time and continue monitoring.
- `UNIVERSE_DECISION: WAIT`: keep the current bot running and retry next tick;
  do not record a successful audit.
- `UNIVERSE_DECISION: BLOCKED`: keep the current bot running and notify the
  operator. Never force a restart.
- `UNIVERSE_DECISION: RESTART_REQUIRED`: immediately run the rollover operation:

```text
manage_routines(
  action="run",
  name="gate_universe_manager",
  agent="multi_factor_statistical_arbitrage",
  config={
    "operation": "rollover",
    "account_name": "master_account",
    "bot_name": <exact active bot name>
  }
)
```

The rollover routine performs a low-level stop/start inside the same container.
It cancels outstanding orders but does not close Gate positions. It saves the new
active mapping, retains removed held instruments as `exit_only`, advances the
SQLite continuity token, validates both configs, and rolls back on a failed
restart.

After `ROLLOVER_DECISION: RESTARTED`, inspect status until
`state_continuity.verified=true` and the status is `ROLLOVER_RECOVERED` or
`RESUMED`. Existing active-universe positions continue toward the controller's
persisted targets. Exit-only positions are reduced by the normal hard-exit rule.

If state continuity is not verified, notify immediately and take no trading
action. The controller blocks all automatic orders in that state.

### 4. No bot: verify the installed controller

Describe `conf_generic.multi_factor_statistical_arbitrage`. It must report
`controller_type=generic`,
`controller_name=multi_factor_statistical_arbitrage_controller`,
`execution_connector=gate_io_perpetual`, `capital_mode` equal to `fixed` or
`account_nav`, a positive `total_amount_quote`, `leverage=1`, and
`position_mode=HEDGE`. Otherwise report `BLOCKED`.

### 5. No bot: refresh universe and run preflight

Run:

```text
manage_routines(
  action="run",
  name="gate_universe_manager",
  agent="multi_factor_statistical_arbitrage",
  config={
    "operation": "preflight",
    "account_name": "master_account",
    "capital_mode": <selected capital_mode>,
    "total_amount_quote": <selected positive quote amount>
  }
)
```

Follow the result exactly:

- `READY`: the flat-account Binance/Gate intersection was validated and saved;
  deploy once.
- `READY_RECOVERY`: positions exist, so the mapping was not changed; deploy the
  installed controller once and let it reconcile them.
- `WAIT`: take no action and retry on the next tick.
- `BLOCKED`: do not deploy; notify the operator with the exact reason.

### 6. Deploy once

After `READY` or `READY_RECOVERY`, call:

```text
manage_bots(
  action="deploy",
  bot_name=<effective Condor controller-mode bot name>,
  controllers_config=["conf_generic.multi_factor_statistical_arbitrage"],
  account_name="master_account",
  max_global_drawdown_quote=<recommended_15pct_drawdown_cap_quote from preflight>,
  max_controller_drawdown_quote=<recommended_15pct_drawdown_cap_quote from preflight>
)
```

Then inspect status. On an ambiguous timeout, check status before doing anything
else. Never use a second deployment attempt as recovery.

## Journal

Write one concise entry per tick with bot state, preflight or audit decision when
applicable, mapping version, continuity state, cache progress, critical events,
and the action taken: `WAIT`, `DEPLOY`, `MONITOR`, `AUDIT`, or `ROLLOVER`.
Successful audit entries must include their UTC timestamp so the 24-hour schedule
is deterministic across Condor restarts.

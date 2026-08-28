# Installation and validation

## Prerequisites

- current Hummingbot API and compatible Hummingbot image;
- current Condor installation;
- Docker with sufficient memory for a broad perpetual universe;
- a Hummingbot API credential profile named `master_account` containing
  `gate_io_perpetual` credentials;
- Gate.io perpetual account configured for HEDGE mode and 1x leverage.

## Install the Hummingbot overlay

From this repository, copy these paths into the Hummingbot API bot workspace:

```text
controllers/generic/multi_factor_statistical_arbitrage_controller.py
controllers/generic/multi_factor_statistical_arbitrage/
conf/controllers/conf_generic.multi_factor_statistical_arbitrage.yml
```

Preserve the paths exactly. Use the Hummingbot API controller endpoints or
dashboard to verify that the saved config validates and identifies
`gate_io_perpetual`.

## Install the Condor overlay

Copy:

```text
condor/agents/multi_factor_statistical_arbitrage/
```

into Condor's `agents/` directory. Restart Condor so the agent, `gate` strategy,
and `gate_launch_preflight` routine are discovered.

## Test sequence

1. Run the controller and Condor unit tests.
2. Start `multi_factor_statistical_arbitrage.gate` in Condor `dry_run` mode.
3. Confirm that preflight reports the fixed Gate venue and a valid exact
   intersection of at least 30 contracts.
4. Confirm that the mapping version and hash saved in Hummingbot match the
   routine output.
5. Run one Condor tick in `run_once` with the controller's `dry_run: true`.
6. Confirm `RESEARCH_CACHE_WARMING`, no executor creation, and no orders.
7. Allow the cache to complete and observe one closed-hour `TARGET_READY` cycle.
8. Confirm fresh two-sided Gate books, stable memory, no repeating rate-limit or
   WebSocket errors, and zero unknown positions.
9. Set `dry_run: false` only for the approved live environment, then run Condor
   in `loop` mode.

Never place API secrets, `.env` files, SQLite databases, logs, or generated
runtime configs in the public repository.

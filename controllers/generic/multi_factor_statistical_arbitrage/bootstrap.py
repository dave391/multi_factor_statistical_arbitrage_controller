"""Preload the versioned Binance research cache before starting the controller.

Run this with the same Python environment used by Hummingbot.  It intentionally
does not create orders or load any execution-venue connector.
"""

import argparse
import asyncio
import time

from controllers.generic.multi_factor_statistical_arbitrage.binance_feed import BinancePublicDataFeed, last_closed_hour
from controllers.generic.multi_factor_statistical_arbitrage.state_store import MultiFactorStateStore


async def preload(args) -> None:
    if args.batch_size <= 0:
        raise ValueError("--batch-size must be positive")
    store = MultiFactorStateStore(args.state_db_path)
    feed = BinancePublicDataFeed(store, request_timeout=args.request_timeout, concurrency=args.concurrency)
    try:
        configured = sorted(set(symbol.strip().upper() for symbol in args.symbol if symbol.strip()))
        existing_manifest = store.get_json("research_universe_manifest", {})
        cached_symbols = (
            existing_manifest.get("symbols", [])
            if existing_manifest.get("version") == args.universe_version
            else []
        )
        # Resume from a persisted candidate manifest before touching the public
        # endpoint again. This makes a completed data download recoverable even
        # if Binance exchangeInfo is temporarily unavailable or malformed.
        symbols = configured or sorted(set(cached_symbols))
        if not symbols:
            symbols = sorted(await feed.trading_usdt_perpetual_symbols())
        close_ts = last_closed_hour()
        required_rows = args.history_hours + 1
        missing = store.symbols_missing_candle_history(
            symbols, close_ts - args.history_hours * 3600, close_ts, required_rows
        )
        ready_symbols = sorted(set(symbols) - set(missing))
        # A prior interrupted run may already have a complete, valid wide
        # universe. Finalize its manifest immediately instead of redownloading
        # every candidate contract.
        if len(ready_symbols) >= args.min_universe and not args.refresh:
            store.set_json(
                "research_universe_manifest",
                {"version": args.universe_version, "symbols": ready_symbols, "created_ts": int(time.time())},
            )
            print(
                f"Research cache ready: version={args.universe_version}, eligible_symbols={len(ready_symbols)}, "
                f"candidates_excluded={len(missing)}, close_ts={close_ts}", flush=True,
            )
            return
        total_batches = (len(symbols) + args.batch_size - 1) // args.batch_size
        print(
            f"Starting research-cache preload: version={args.universe_version}, "
            f"symbols={len(symbols)}, history_hours={args.history_hours}, batches={total_batches}",
            flush=True,
        )
        batch_errors = []
        for batch_number, start in enumerate(range(0, len(symbols), args.batch_size), start=1):
            batch = symbols[start:start + args.batch_size]
            started_at = time.monotonic()
            print(
                f"Preload batch {batch_number}/{total_batches}: symbols {start + 1}-{start + len(batch)} "
                f"of {len(symbols)}",
                flush=True,
            )
            errors = await feed.update(batch, close_ts, args.history_hours + 48, update_funding=True)
            batch_errors.extend(errors)
            print(
                f"Completed batch {batch_number}/{total_batches} in {time.monotonic() - started_at:.1f}s "
                f"(failed requests: {len(errors)})",
                flush=True,
            )
        missing = store.symbols_missing_candle_history(
            symbols, close_ts - args.history_hours * 3600, close_ts, required_rows
        )
        ready_symbols = sorted(set(symbols) - set(missing))
        if len(ready_symbols) < args.min_universe:
            raise RuntimeError(
                f"Preload incomplete: only {len(ready_symbols)} symbols have {args.history_hours}h complete history; "
                f"{args.min_universe} required"
            )
        store.set_json(
            "research_universe_manifest",
            {"version": args.universe_version, "symbols": ready_symbols, "created_ts": int(time.time())},
        )
        print(
            f"Research cache ready: version={args.universe_version}, eligible_symbols={len(ready_symbols)}, "
            f"candidates_excluded={len(missing)}, failed_requests={len(batch_errors)}, close_ts={close_ts}",
            flush=True,
        )
    finally:
        await feed.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state-db-path", default="data/multi_factor_statistical_arbitrage_state.sqlite")
    parser.add_argument("--universe-version", default="binance-usdt-perpetual-v1")
    parser.add_argument("--history-hours", type=int, default=2160)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--request-timeout", type=float, default=20.0)
    parser.add_argument("--min-universe", type=int, default=30)
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="Refresh every candidate instead of finalizing cached data",
    )
    parser.add_argument("--symbol", action="append", default=[], help="Optional explicit Binance symbol; repeatable")
    asyncio.run(preload(parser.parse_args()))


if __name__ == "__main__":
    main()

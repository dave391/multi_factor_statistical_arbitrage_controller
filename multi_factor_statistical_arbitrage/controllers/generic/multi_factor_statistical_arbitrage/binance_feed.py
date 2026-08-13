import asyncio
import time
from typing import Iterable, Optional

import aiohttp

from controllers.generic.multi_factor_statistical_arbitrage.state_store import MultiFactorStateStore


class BinancePublicDataFeed:
    BASE_URL = "https://fapi.binance.com"
    EXCHANGE_INFO_PATH = "/fapi/v1/exchangeInfo"
    KLINES_PATH = "/fapi/v1/klines"
    FUNDING_PATH = "/fapi/v1/fundingRate"

    def __init__(
        self,
        store: MultiFactorStateStore,
        request_timeout: float = 20.0,
        concurrency: int = 8,
        session: Optional[aiohttp.ClientSession] = None,
    ):
        self.store = store
        self.request_timeout = request_timeout
        self._semaphore = asyncio.Semaphore(concurrency)
        self._session = session
        self._owns_session = session is None

    async def close(self) -> None:
        if self._owns_session and self._session is not None:
            await self._session.close()
            self._session = None

    async def trading_usdt_perpetual_symbols(self) -> set[str]:
        await self._ensure_session()
        payload = await self._get_json(self.EXCHANGE_INFO_PATH, {})
        if not isinstance(payload, dict):
            raise RuntimeError("Unexpected Binance exchangeInfo response; expected an object with symbols")
        return {
            item["symbol"]
            for item in payload.get("symbols", [])
            if item.get("contractType") == "PERPETUAL"
            and item.get("quoteAsset") == "USDT"
            and item.get("status") == "TRADING"
        }

    async def update(
        self, symbols: Iterable[str], close_ts: int, history_hours: int, update_funding: bool = True
    ) -> list[str]:
        symbols = list(symbols)
        await self._ensure_session()
        tasks = [self._update_symbol(symbol, close_ts, history_hours, update_funding) for symbol in symbols]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        errors = [f"{symbol}: {result}" for symbol, result in zip(symbols, results) if isinstance(result, Exception)]
        if errors and len(errors) == len(symbols):
            raise RuntimeError("Binance data update failed for every symbol: " + "; ".join(errors[:5]))
        return errors

    async def _update_symbol(
        self, symbol: str, close_ts: int, history_hours: int, update_funding: bool = True
    ) -> None:
        latest_candle = self.store.latest_candle_ts(symbol)
        # Binance paginates by candle *open* time, while the cache key is the
        # following decision-close boundary. The next unseen candle opens at
        # the latest cached close boundary.
        candle_start = latest_candle if latest_candle is not None else close_ts - (history_hours + 1) * 3600
        if candle_start <= close_ts:
            candles = await self._fetch_klines(symbol, candle_start, close_ts)
            self.store.upsert_candles(symbol, candles)

        if update_funding:
            latest_funding = self.store.latest_funding_ts(symbol)
            funding_start = (
                latest_funding + 1
                if latest_funding is not None
                else close_ts - max(history_hours, 168) * 3600
            )
            if funding_start <= close_ts:
                funding = await self._fetch_funding(symbol, funding_start, close_ts)
                self.store.upsert_funding(symbol, funding)

    async def _fetch_klines(self, symbol: str, start_ts: int, end_ts: int) -> list[tuple[int, float, float]]:
        rows = []
        cursor_ms = start_ts * 1000
        end_ms = end_ts * 1000 - 1
        while cursor_ms <= end_ms:
            payload = await self._get_json(
                self.KLINES_PATH,
                {"symbol": symbol, "interval": "1h", "startTime": cursor_ms, "endTime": end_ms, "limit": 1500},
            )
            if not payload:
                break
            for row in payload:
                decision_close_ts = int(row[6]) // 1000 + 1
                if decision_close_ts <= end_ts:
                    rows.append((decision_close_ts, float(row[4]), float(row[7])))
            next_cursor = int(payload[-1][0]) + 3_600_000
            if next_cursor <= cursor_ms:
                break
            cursor_ms = next_cursor
        return rows

    async def _fetch_funding(self, symbol: str, start_ts: int, end_ts: int) -> list[tuple[int, float]]:
        rows = []
        cursor_ms = start_ts * 1000
        end_ms = end_ts * 1000
        while cursor_ms <= end_ms:
            payload = await self._get_json(
                self.FUNDING_PATH,
                {"symbol": symbol, "startTime": cursor_ms, "endTime": end_ms, "limit": 1000},
            )
            if not payload:
                break
            for row in payload:
                settlement_ts = int(row["fundingTime"]) // 1000
                if settlement_ts <= end_ts:
                    rows.append((settlement_ts, float(row["fundingRate"])))
            next_cursor = int(payload[-1]["fundingTime"]) + 1
            if next_cursor <= cursor_ms:
                break
            cursor_ms = next_cursor
        return rows

    async def _get_json(self, path: str, params: dict):
        async with self._semaphore:
            for attempt in range(3):
                try:
                    async with self._session.get(
                        self.BASE_URL + path,
                        params=params,
                        timeout=aiohttp.ClientTimeout(total=self.request_timeout),
                    ) as response:
                        if response.status in {418, 429}:
                            retry_after = min(float(response.headers.get("Retry-After", "1")), 5.0)
                            await asyncio.sleep(retry_after)
                            continue
                        response.raise_for_status()
                        return await response.json()
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.5 * (2 ** attempt))
        return []

    async def _ensure_session(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(headers={"User-Agent": "hummingbot-multi-factor-statistical-arbitrage/1.0"})


def last_closed_hour(now: Optional[float] = None) -> int:
    now = time.time() if now is None else now
    return int(now // 3600) * 3600

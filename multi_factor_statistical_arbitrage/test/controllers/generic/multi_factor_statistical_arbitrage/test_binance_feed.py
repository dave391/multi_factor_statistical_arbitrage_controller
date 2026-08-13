import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

from controllers.generic.multi_factor_statistical_arbitrage.binance_feed import BinancePublicDataFeed, last_closed_hour
from controllers.generic.multi_factor_statistical_arbitrage.state_store import MultiFactorStateStore


class BinanceFeedTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.store = MultiFactorStateStore(str(Path(self.directory.name) / "state.sqlite"))
        self.feed = BinancePublicDataFeed(self.store)
        self.feed._session = AsyncMock()
        self.feed._session.closed = False
        self.feed._owns_session = False

    async def asyncTearDown(self):
        await self.feed.close()
        self.directory.cleanup()

    async def test_kline_close_timestamp_is_next_hour_boundary(self):
        self.feed._get_json = AsyncMock(
            return_value=[
                [0, "100", "110", "90", "105", "10", 3_599_999, "1000"],
                [3_600_000, "105", "115", "95", "110", "11", 7_199_999, "1200"],
            ]
        )

        rows = await self.feed._fetch_klines("BTCUSDT", 0, 7200)

        self.assertEqual([(3600, 105.0, 1000.0), (7200, 110.0, 1200.0)], rows)

    async def test_exchange_info_keeps_only_trading_usdt_perpetuals(self):
        self.feed._get_json = AsyncMock(
            return_value={
                "symbols": [
                    {
                        "symbol": "BTCUSDT",
                        "contractType": "PERPETUAL",
                        "quoteAsset": "USDT",
                        "status": "TRADING",
                    },
                    {
                        "symbol": "OLDUSDT",
                        "contractType": "PERPETUAL",
                        "quoteAsset": "USDT",
                        "status": "CLOSE",
                    },
                    {
                        "symbol": "BTCUSD",
                        "contractType": "PERPETUAL",
                        "quoteAsset": "USD",
                        "status": "TRADING",
                    },
                ]
            }
        )

        symbols = await self.feed.trading_usdt_perpetual_symbols()

        self.assertEqual({"BTCUSDT"}, symbols)

    async def test_incremental_candle_fetch_starts_at_latest_close_boundary(self):
        self.store.upsert_candles("BTCUSDT", [(3600, 100.0, 1000.0)])
        self.feed._fetch_klines = AsyncMock(return_value=[])
        self.feed._fetch_funding = AsyncMock(return_value=[])

        await self.feed._update_symbol("BTCUSDT", close_ts=7200, history_hours=100)

        self.feed._fetch_klines.assert_awaited_once_with("BTCUSDT", 3600, 7200)

    def test_last_closed_hour_uses_utc_epoch_boundary(self):
        self.assertEqual(7200, last_closed_hour(7200.5))
        self.assertEqual(7200, last_closed_hour(10_799.999))


if __name__ == "__main__":
    unittest.main()

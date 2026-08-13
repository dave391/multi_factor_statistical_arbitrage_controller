import unittest

import numpy as np
import pandas as pd

from controllers.generic.multi_factor_statistical_arbitrage.signal_engine import MultiFactorSignalEngine, SignalEngineConfig


class MultiFactorSignalEngineTests(unittest.TestCase):
    def test_funding_orthogonalization_removes_slope_but_not_intercept(self):
        symbols = [f"S{i:02d}" for i in range(30)]
        cumulative = pd.Series(np.linspace(-0.03, 0.03, len(symbols)), index=symbols)
        ranks = cumulative.rank(pct=True)
        factor = ranks - 0.5
        score = 1.25 + 3.0 * factor
        funding = pd.DataFrame(
            [cumulative.to_numpy()],
            index=[pd.Timestamp("2026-08-09 08:00:00", tz="UTC")],
            columns=symbols,
        )

        _, corrected, gamma, fallback = MultiFactorSignalEngine.orthogonalize_funding(
            score, funding, pd.Timestamp("2026-08-09 09:00:00", tz="UTC")
        )

        self.assertFalse(fallback)
        self.assertAlmostEqual(3.0, gamma, places=10)
        np.testing.assert_allclose(corrected.to_numpy(), 1.25, atol=1e-10)

    def test_funding_fallback_preserves_score(self):
        score = pd.Series({"A": -1.0, "B": 2.0})
        ranks, corrected, gamma, fallback = MultiFactorSignalEngine.orthogonalize_funding(
            score, None, pd.Timestamp("2026-08-09", tz="UTC")
        )
        self.assertTrue(fallback)
        self.assertIsNone(gamma)
        self.assertTrue(ranks.isna().all())
        pd.testing.assert_series_equal(score, corrected)

    def test_funding_window_includes_exact_start_boundary(self):
        symbols = [f"S{i:02d}" for i in range(20)]
        index = pd.to_datetime(["2026-01-01 00:00:00", "2026-01-04 00:00:00"], utc=True)
        funding = pd.DataFrame(
            [np.linspace(-0.01, 0.01, 20), np.zeros(20)], index=index, columns=symbols
        )
        score = pd.Series(np.linspace(-1, 1, 20), index=symbols)
        ranks, _, _, fallback = MultiFactorSignalEngine.orthogonalize_funding(
            score, funding, index[-1], window_hours=72, min_assets=20
        )
        self.assertFalse(fallback)
        self.assertTrue(ranks.notna().all())

    def test_ou_estimation_recovers_mean_reverting_process(self):
        rng = np.random.default_rng(7)
        b = 0.85
        values = np.zeros((3000, 1))
        for index in range(1, len(values)):
            values[index] = 0.01 + b * values[index - 1] + rng.normal(0, 0.02)
        engine = MultiFactorSignalEngine(SignalEngineConfig(min_universe=1))

        mean, sigma, half_life, valid = engine._estimate_ou(values)

        self.assertTrue(valid[0])
        self.assertAlmostEqual(0.01 / (1 - b), mean[0], delta=0.01)
        self.assertAlmostEqual(-np.log(2) / np.log(b), half_life[0], delta=0.7)
        self.assertGreater(sigma[0], 0)

    def test_market_beta_is_lagged_one_bar(self):
        index = pd.date_range("2026-01-01", periods=205, freq="1h", tz="UTC")
        base_returns = np.linspace(-0.01, 0.01, 204)
        returns = np.column_stack([base_returns, 1.5 * base_returns, 0.5 * base_returns])
        closes = pd.DataFrame(
            np.exp(np.vstack([np.zeros(3), np.cumsum(returns, axis=0)])),
            index=index,
            columns=["A", "B", "C"],
        )
        beta_before = MultiFactorSignalEngine.rolling_market_beta(closes, window_hours=200, min_observations=160)
        altered = closes.copy()
        altered.iloc[-1, 0] *= 10
        beta_after = MultiFactorSignalEngine.rolling_market_beta(altered, window_hours=200, min_observations=160)
        pd.testing.assert_series_equal(beta_before, beta_after)

    def test_full_signal_pipeline_returns_aligned_snapshot(self):
        rng = np.random.default_rng(13)
        rows, assets = 1005, 32
        factors = rng.normal(0, 0.004, size=(rows - 1, 5))
        loadings = rng.normal(0, 0.5, size=(5, assets))
        residual_state = np.zeros((rows, assets))
        for index in range(1, rows):
            residual_state[index] = 0.92 * residual_state[index - 1] + rng.normal(0, 0.002, assets)
        residual_returns = np.diff(residual_state, axis=0)
        returns = factors @ loadings + residual_returns
        closes = pd.DataFrame(
            np.exp(np.vstack([np.zeros(assets), np.cumsum(returns, axis=0)])),
            index=pd.date_range("2026-01-01", periods=rows, freq="1h", tz="UTC"),
            columns=[f"S{i:02d}" for i in range(assets)],
        )
        engine = MultiFactorSignalEngine(SignalEngineConfig(min_universe=30, funding_min_assets=20))

        snapshot = engine.calculate(closes)

        self.assertEqual(list(closes.columns), list(snapshot.s_score.index))
        self.assertEqual(list(closes.columns), list(snapshot.beta.index))
        self.assertGreater(snapshot.s_score.notna().sum(), 0)
        self.assertTrue(snapshot.funding_fallback)

    def test_refit_excludes_decision_bar_from_estimation_but_consumes_it_once(self):
        rng = np.random.default_rng(4)
        index = pd.date_range("2026-01-01", periods=1002, freq="1h", tz="UTC")
        returns = rng.normal(0, 0.002, size=(1001, 30))
        closes = pd.DataFrame(
            np.exp(np.vstack([np.zeros(30), np.cumsum(returns, axis=0)])), index=index,
            columns=[f"S{i:02d}" for i in range(30)],
        )
        engine = MultiFactorSignalEngine(SignalEngineConfig(min_universe=30))
        engine.calculate(closes)
        model = engine._model
        self.assertEqual(int(index[-1].timestamp()), model.fit_close_ts)
        self.assertEqual(int(index[-1].timestamp()), model.last_close_ts)


if __name__ == "__main__":
    unittest.main()

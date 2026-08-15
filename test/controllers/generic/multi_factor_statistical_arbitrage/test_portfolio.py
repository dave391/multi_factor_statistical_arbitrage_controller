import unittest

import pandas as pd

from controllers.generic.multi_factor_statistical_arbitrage.models import SleeveSpec, SleeveState
from controllers.generic.multi_factor_statistical_arbitrage.portfolio import (
    aggregate_sleeves,
    apply_portfolio_limits,
    build_sleeve_target,
    multi_factor_alpha_score,
    rebalance_due,
)


class PortfolioTests(unittest.TestCase):
    def test_score_sign_is_preserved(self):
        score = multi_factor_alpha_score(
            pd.Series({"LONG": -2.0, "SHORT": 2.0}),
            pd.Series({"LONG": 12.0, "SHORT": 12.0}),
            12,
        )
        self.assertLess(score["LONG"], 0)
        self.assertGreater(score["SHORT"], 0)

    def test_hysteresis_retains_names_inside_band(self):
        symbols = [f"S{i}" for i in range(12)]
        scores = pd.Series(range(12), index=symbols, dtype=float) - 5.5
        state = SleeveState(name="T", held_long_symbols=["S3"], held_short_symbols=["S8"])
        spec = SleeveSpec(name="T", n_per_side=2, band=2.0, rebalance_hours=12)
        beta = pd.Series(1.0, index=symbols)

        weights = build_sleeve_target(spec, state, scores, beta, symbols)

        self.assertIn("S3", state.held_long_symbols)
        self.assertIn("S8", state.held_short_symbols)
        self.assertAlmostEqual(1.0, sum(abs(value) for value in weights.values()), places=10)
        self.assertTrue(all(weights[symbol] > 0 for symbol in state.held_long_symbols))
        self.assertTrue(all(weights[symbol] < 0 for symbol in state.held_short_symbols))

    def test_beta_neutralization_respects_ratio_cap_and_gross(self):
        symbols = [f"S{i}" for i in range(8)]
        scores = pd.Series([-4, -3, -2, -1, 1, 2, 3, 4], index=symbols, dtype=float)
        beta = pd.Series([2, 2, 1, 1, 0.2, 0.2, 0.2, 0.2], index=symbols, dtype=float)
        spec = SleeveSpec(name="T", n_per_side=2, band=1.0, rebalance_hours=12)
        state = SleeveState(name="T")

        weights = build_sleeve_target(spec, state, scores, beta, symbols, beta_max_leg_ratio=2.0)

        self.assertAlmostEqual(1.0, sum(abs(value) for value in weights.values()), places=10)
        long_gross = sum(weights[symbol] for symbol in state.held_long_symbols)
        short_gross = sum(abs(weights[symbol]) for symbol in state.held_short_symbols)
        self.assertLessEqual(short_gross / long_gross, 2.0 + 1e-10)

    def test_invalid_beta_is_not_selected(self):
        symbols = [f"S{i}" for i in range(8)]
        scores = pd.Series([-10, -3, -2, -1, 1, 2, 3, 10], index=symbols, dtype=float)
        beta = pd.Series(1.0, index=symbols)
        beta["S0"] = float("nan")
        spec = SleeveSpec(name="T", n_per_side=2, band=1.0, rebalance_hours=12)
        state = SleeveState(name="T")

        build_sleeve_target(spec, state, scores, beta, symbols)

        self.assertNotIn("S0", state.held_long_symbols)

    def test_sleeve_clears_stale_target_when_symmetric_selection_is_impossible(self):
        state = SleeveState(
            name="T",
            held_long_symbols=["OLD_LONG"],
            held_short_symbols=["OLD_SHORT"],
            theoretical_weights_by_symbol={"OLD_LONG": 0.5, "OLD_SHORT": -0.5},
        )
        spec = SleeveSpec(name="T", n_per_side=2, band=1.0, rebalance_hours=12)

        weights = build_sleeve_target(
            spec,
            state,
            pd.Series({"ONLY": -1.0}),
            pd.Series({"ONLY": 1.0}),
            executable_symbols=["ONLY"],
        )

        self.assertEqual({}, weights)
        self.assertEqual([], state.held_long_symbols)
        self.assertEqual([], state.held_short_symbols)
        self.assertEqual({}, state.theoretical_weights_by_symbol)

    def test_thirty_research_names_and_twenty_executable_names_build_reduced_symmetric_book(self):
        research_symbols = [f"S{i:02d}" for i in range(30)]
        executable_symbols = research_symbols[:20]
        scores = pd.Series(range(-15, 15), index=research_symbols, dtype=float)
        beta = pd.Series(1.0, index=research_symbols)
        state = SleeveState(name="T")
        spec = SleeveSpec(name="T", n_per_side=12, band=2.5, rebalance_hours=12)

        weights = build_sleeve_target(spec, state, scores, beta, executable_symbols)

        self.assertEqual(10, len(state.held_long_symbols))
        self.assertEqual(10, len(state.held_short_symbols))
        self.assertEqual(set(executable_symbols), set(weights))
        self.assertAlmostEqual(1.0, sum(abs(value) for value in weights.values()), places=10)

    def test_aggregate_and_limits(self):
        one = SleeveState(name="A", theoretical_weights_by_symbol={"A": 0.6, "B": -0.4})
        two = SleeveState(name="B", theoretical_weights_by_symbol={"A": 0.2, "C": -0.8})
        aggregate = aggregate_sleeves([one, two])
        limited = apply_portfolio_limits(aggregate, max_symbol_weight=0.25, max_gross=0.5, exposure_multiplier=0.5)
        self.assertEqual({"A", "B", "C"}, set(limited))
        self.assertLessEqual(sum(abs(value) for value in limited.values()), 0.25 + 1e-12)

    def test_rebalance_alignment_and_idempotency(self):
        spec = SleeveSpec(name="A", n_per_side=8, band=2.5, rebalance_hours=12, rebalance_offset_hours=0)
        close_ts = int(pd.Timestamp("2026-08-09 12:00:00", tz="UTC").timestamp())
        self.assertTrue(rebalance_due(spec, close_ts, None))
        self.assertFalse(rebalance_due(spec, close_ts, close_ts))
        self.assertFalse(rebalance_due(spec, close_ts + 3600, None))


if __name__ == "__main__":
    unittest.main()

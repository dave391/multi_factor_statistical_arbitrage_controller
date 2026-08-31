import tempfile
import unittest
from pathlib import Path

from controllers.generic.multi_factor_statistical_arbitrage.execution import (
    LIMIT_EXECUTION,
    MARKET_EXECUTION,
    SKIP_EXECUTION,
    build_delta_plan,
    capital_allocation_nav,
    execution_mode,
    hard_exit_symbols,
    select_balanced_tranche,
    should_reprice_limit,
)
from controllers.generic.multi_factor_statistical_arbitrage.models import SleeveState
from controllers.generic.multi_factor_statistical_arbitrage.state_store import MultiFactorStateStore


class StateAndExecutionTests(unittest.TestCase):
    def test_fixed_capital_uses_budget_or_lower_account_nav(self):
        self.assertEqual(800, capital_allocation_nav(1200, 800, "fixed", False))
        self.assertEqual(500, capital_allocation_nav(500, 800, "fixed", False))

    def test_account_nav_compounds_live_but_uses_paper_budget_in_dry_run(self):
        self.assertEqual(1200, capital_allocation_nav(1200, 800, "account_nav", False))
        self.assertEqual(800, capital_allocation_nav(1200, 800, "account_nav", True))

    def test_state_continuity_accepts_same_container_rollover(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MultiFactorStateStore(str(Path(directory) / "state.sqlite"))

            first = store.advance_continuity_token("generation-1")
            rollover = store.advance_continuity_token("generation-2", "generation-1")
            normal_restart = store.advance_continuity_token("generation-2", "generation-1")

            self.assertEqual("INITIALIZED", first["status"])
            self.assertEqual("ROLLOVER_RECOVERED", rollover["status"])
            self.assertEqual("RESUMED", normal_restart["status"])
            self.assertTrue(all(result["verified"] for result in (first, rollover, normal_restart)))

    def test_state_continuity_fails_closed_when_database_is_replaced(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MultiFactorStateStore(str(Path(directory) / "replacement.sqlite"))

            result = store.advance_continuity_token("generation-2", "generation-1")

            self.assertFalse(result["verified"])
            self.assertEqual("FAILED", result["status"])
            self.assertIsNone(store.get_json("state_continuity_token"))

    def test_state_and_market_data_round_trip(self):
        with tempfile.TemporaryDirectory() as directory:
            store = MultiFactorStateStore(str(Path(directory) / "state.sqlite"))
            sleeve = SleeveState(
                name="A",
                last_rebalance_close_ts=123,
                held_long_symbols=["BTCUSDT"],
                theoretical_weights_by_symbol={"BTCUSDT": 0.1},
            )
            store.save_sleeve(sleeve)
            store.set_json("watermark", {"close_ts": 123})
            store.upsert_candles("BTCUSDT", [(100, 50_000.0, 10_000_000.0), (200, 50_100.0, 11_000_000.0)])
            store.upsert_funding("BTCUSDT", [(150, 0.0001)])

            loaded = store.load_sleeve("A")
            closes, volumes = store.load_candle_matrices(["BTCUSDT"], 0, 300)
            funding = store.load_funding_matrix(["BTCUSDT"], 0, 300)

            self.assertEqual(123, loaded.last_rebalance_close_ts)
            self.assertEqual({"close_ts": 123}, store.get_json("watermark"))
            self.assertEqual(2, len(closes))
            self.assertEqual(11_000_000.0, volumes.iloc[-1, 0])
            self.assertEqual(0.0001, funding.iloc[0, 0])

            self.assertEqual([], store.symbols_missing_candle_history(["BTCUSDT"], 100, 200, 2))
            self.assertEqual(["BTCUSDT"], store.symbols_missing_candle_history(["BTCUSDT"], 100, 300, 3))

    def test_delta_plan_closes_before_opening_and_respects_minimum(self):
        orders = build_delta_plan(
            target_weights={"A": -0.10, "B": 0.001, "C": 0.10},
            symbol_to_pair={"A": "A-USDT", "B": "B-USDT", "C": "C-USDT"},
            reference_prices={"A": 10.0, "B": 10.0, "C": 10.0},
            actual_quantities={"A": 10.0},
            nav=1000.0,
            contract_multipliers={"A": 1.0, "B": 1.0, "C": 1.0},
            quantity_steps={"A": 0.1, "B": 0.1, "C": 0.1},
            minimum_notionals={"A": 5.0, "B": 5.0, "C": 5.0},
            max_order_notional=50.0,
        )

        self.assertEqual("A", orders[0].symbol)
        self.assertTrue(orders[0].reduce_only)
        self.assertNotIn("B", {order.symbol for order in orders})
        self.assertIn("C", {order.symbol for order in orders})
        self.assertTrue(all(abs(order.delta_quantity * order.reference_price) <= 50.0 for order in orders))

    def test_tranche_prioritizes_paired_reductions(self):
        orders = build_delta_plan(
            target_weights={"LONG": 0.0, "SHORT": 0.0, "NEW_LONG": 0.1, "NEW_SHORT": -0.1},
            symbol_to_pair={symbol: f"{symbol}-USDT" for symbol in ["LONG", "SHORT", "NEW_LONG", "NEW_SHORT"]},
            reference_prices={symbol: 10.0 for symbol in ["LONG", "SHORT", "NEW_LONG", "NEW_SHORT"]},
            actual_quantities={"LONG": 2.0, "SHORT": -2.0},
            nav=200.0,
            contract_multipliers={symbol: 1.0 for symbol in ["LONG", "SHORT", "NEW_LONG", "NEW_SHORT"]},
            quantity_steps={symbol: 0.1 for symbol in ["LONG", "SHORT", "NEW_LONG", "NEW_SHORT"]},
            minimum_notionals={symbol: 1.0 for symbol in ["LONG", "SHORT", "NEW_LONG", "NEW_SHORT"]},
            max_order_notional=40.0,
        )

        tranche = select_balanced_tranche(orders)

        self.assertEqual({"LONG", "SHORT"}, {order.symbol for order in tranche})
        self.assertTrue(all(order.reduce_only for order in tranche))

    def test_execution_mode_respects_opening_market_fallback(self):
        self.assertEqual(LIMIT_EXECUTION, execution_mode(10, 90))
        self.assertEqual(LIMIT_EXECUTION, execution_mode(90, 90))
        self.assertEqual(SKIP_EXECUTION, execution_mode(91, 90))
        self.assertEqual(MARKET_EXECUTION, execution_mode(91, 90, allow_opening_market_fallback=True))
        self.assertEqual(MARKET_EXECUTION, execution_mode(91, 90, is_reduction=True))

    def test_single_remaining_opening_leg_is_held_until_unhedged_handler(self):
        orders = build_delta_plan(
            target_weights={"LONG": 0.1, "SHORT": -0.1},
            symbol_to_pair={"LONG": "LONG-USDT", "SHORT": "SHORT-USDT"},
            reference_prices={"LONG": 10.0, "SHORT": 10.0},
            actual_quantities={"LONG": 1.0},
            nav=100.0,
            contract_multipliers={"LONG": 1.0, "SHORT": 1.0},
            quantity_steps={"LONG": 0.1, "SHORT": 0.1},
            minimum_notionals={"LONG": 1.0, "SHORT": 1.0},
            max_order_notional=20.0,
        )

        tranche = select_balanced_tranche(orders)

        self.assertEqual([], tranche)

    def test_missing_quote_still_generates_reduce_only_hard_exit(self):
        orders = build_delta_plan(
            target_weights={}, symbol_to_pair={"A": "A-USDT"}, reference_prices={},
            actual_quantities={"A": 2.0}, nav=100.0, contract_multipliers={"A": 1.0},
            quantity_steps={"A": 0.1}, minimum_notionals={"A": 1.0}, max_order_notional=10.0,
        )
        self.assertEqual(1, len(orders))
        self.assertTrue(orders[0].reduce_only)
        self.assertEqual("HARD_EXIT_NO_QUOTE", orders[0].execution_reason)

    def test_hard_exit_requires_research_and_execution_eligibility(self):
        exits = hard_exit_symbols(
            {"A": 1.0, "B": -1.0, "C": 2.0}, research_eligible={"A", "B"}, execution_executable={"A", "C"}
        )
        self.assertEqual({"B", "C"}, exits)

    def test_limit_reprices_on_timeout_or_price_move(self):
        self.assertTrue(should_reprice_limit("BUY", 100.0, 100.02, 100.03, 1, 5, 0.5))
        self.assertFalse(should_reprice_limit("BUY", 100.0, 100.0, 100.01, 1, 5, 0.5))
        self.assertTrue(should_reprice_limit("SELL", 100.0, 99.97, 99.98, 1, 5, 0.5))
        self.assertTrue(should_reprice_limit("SELL", 100.0, 100.0, 100.01, 5, 5, 0.5))


if __name__ == "__main__":
    unittest.main()

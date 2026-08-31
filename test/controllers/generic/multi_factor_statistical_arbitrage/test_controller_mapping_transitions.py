import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock

from controllers.generic.multi_factor_statistical_arbitrage.mapping_manifest import execution_mapping_hash

try:
    from controllers.generic.multi_factor_statistical_arbitrage.controller import (
        MultiFactorStatisticalArbitrageController,
        MultiFactorStatisticalArbitrageControllerConfig,
    )
    from hummingbot.core.data_type.common import MarketDict
except (ImportError, ModuleNotFoundError) as error:
    raise unittest.SkipTest(
        f"Controller integration tests require a compiled Hummingbot installation: {error}"
    )


def mapping(base: str) -> dict:
    return {
        "canonical_base": base,
        "signal_symbol": f"{base}USDT",
        "execution_trading_pair": f"{base}-USDT",
        "contract_multiplier": 1,
        "price_scale": 1,
    }


class ControllerMappingTransitionTests(unittest.TestCase):
    def config(self):
        active = [mapping("BTC")]
        return MultiFactorStatisticalArbitrageControllerConfig(
            id="mapping-transition-test",
            execution_connector="gate_io_perpetual",
            execution_mapping_version=f"gate-test-{execution_mapping_hash(active)[:12]}",
            execution_mapping_hash=execution_mapping_hash(active),
            symbol_mappings=active,
            exit_only_mappings=[mapping("OLD")],
        )

    def test_exit_only_market_is_loaded_but_cannot_enter_active_universe(self):
        config = self.config()

        markets = config.update_markets(MarketDict())

        self.assertEqual({"BTC-USDT", "OLD-USDT"}, markets[config.execution_connector])

    def test_empty_bot_filesystem_has_autonomous_cache_warmup_status(self):
        descriptor = MultiFactorStatisticalArbitrageController._status_descriptor("RESEARCH_CACHE_WARMING")
        self.assertEqual("info", descriptor["severity"])

    def test_fixed_capital_uses_configured_budget_or_lower_account_nav(self):
        controller = object.__new__(MultiFactorStatisticalArbitrageController)
        controller.config = SimpleNamespace(capital_mode="fixed", dry_run=False, total_amount_quote=800)
        self.assertEqual(800, controller._allocation_nav(1200))
        self.assertEqual(500, controller._allocation_nav(500))

    def test_account_nav_mode_compounds_full_live_nav(self):
        controller = object.__new__(MultiFactorStatisticalArbitrageController)
        controller.config = SimpleNamespace(capital_mode="account_nav", dry_run=False, total_amount_quote=800)
        self.assertEqual(1200, controller._allocation_nav(1200))

    def test_dry_run_keeps_configured_paper_nav_in_account_nav_mode(self):
        controller = object.__new__(MultiFactorStatisticalArbitrageController)
        controller.config = SimpleNamespace(capital_mode="account_nav", dry_run=True, total_amount_quote=800)
        self.assertEqual(800, controller._allocation_nav(1200))

    def test_exit_only_position_is_known_and_generates_only_a_reduction(self):
        config = self.config()
        connector = MagicMock()
        connector.account_positions = {
            "old-long": SimpleNamespace(trading_pair="OLD-USDT", amount=2.0),
        }
        connector.trading_rules = {
            "BTC-USDT": SimpleNamespace(
                min_base_amount_increment=0.001, min_order_value=0, min_notional_size=0
            ),
            "OLD-USDT": SimpleNamespace(
                min_base_amount_increment=0.001, min_order_value=0, min_notional_size=0
            ),
        }
        controller = object.__new__(MultiFactorStatisticalArbitrageController)
        controller.config = config
        controller.market_data_provider = MagicMock()
        controller.market_data_provider.get_connector.return_value = connector

        self.assertFalse(controller._has_unknown_position())
        plan = controller._build_execution_plan(target={}, prices={"OLDUSDT": 10.0}, nav=100.0)

        self.assertEqual(1, len(plan))
        self.assertTrue(plan[0].reduce_only)
        self.assertEqual(-2.0, plan[0].delta_quantity)

    def test_position_outside_active_and_exit_only_mappings_remains_unknown(self):
        controller = object.__new__(MultiFactorStatisticalArbitrageController)
        controller.config = self.config()
        connector = MagicMock()
        connector.account_positions = {
            "manual": SimpleNamespace(trading_pair="MANUAL-USDT", amount=1.0),
        }
        controller.market_data_provider = MagicMock()
        controller.market_data_provider.get_connector.return_value = connector

        self.assertTrue(controller._has_unknown_position())


if __name__ == "__main__":
    unittest.main()

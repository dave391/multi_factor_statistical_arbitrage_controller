import importlib.util
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch


ROUTINE_PATH = (
    Path(__file__).resolve().parents[2]
    / "condor"
    / "agents"
    / "multi_factor_statistical_arbitrage"
    / "routines"
    / "gate_launch_preflight.py"
)
SPEC = importlib.util.spec_from_file_location("gate_launch_preflight", ROUTINE_PATH)
ROUTINE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ROUTINE)


def _catalogs(count=30):
    binance = {
        "symbols": [
            {
                "baseAsset": f"ASSET{i}",
                "symbol": f"ASSET{i}USDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
            }
            for i in range(count)
        ]
    }
    gate = [
        {
            "name": f"ASSET{i}_USDT",
            "type": "direct",
            "status": "trading",
            "in_delisting": False,
            "is_pre_market": False,
            "quanto_multiplier": "1",
        }
        for i in range(count)
    ]
    return binance, gate


def _client(positions=None):
    config = {
        "controller_type": "generic",
        "controller_name": "multi_factor_statistical_arbitrage_controller",
        "execution_connector": "gate_io_perpetual",
        "leverage": 1,
        "position_mode": "HEDGE",
        "symbol_mappings": [],
    }
    return SimpleNamespace(
        controllers=SimpleNamespace(
            get_controller_config=AsyncMock(return_value=config),
            validate_controller_config=AsyncMock(return_value={"message": "Configuration is valid"}),
            create_or_update_controller_config=AsyncMock(return_value={"success": True}),
        ),
        portfolio=SimpleNamespace(
            get_state=AsyncMock(
                return_value={
                    "master_account": {
                        "gate_io_perpetual": [{"token": "USDT", "value": 800}]
                    }
                }
            )
        ),
        trading=SimpleNamespace(get_open_positions=AsyncMock(return_value=positions or [])),
    )


class GateCatalogTests(unittest.TestCase):
    def test_only_exact_active_contracts_are_mapped(self):
        binance, gate = _catalogs(1)
        binance["symbols"].append(
            {
                "baseAsset": "1000PEPE",
                "symbol": "1000PEPEUSDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
            }
        )
        gate.append(
            {
                "name": "PEPE_USDT",
                "type": "direct",
                "status": "trading",
                "in_delisting": False,
                "is_pre_market": False,
                "quanto_multiplier": "1",
            }
        )

        mappings = ROUTINE.build_exact_mappings(
            ROUTINE.parse_binance_contracts(binance), ROUTINE.parse_gate_contracts(gate)
        )

        self.assertEqual(["ASSET0USDT"], [row["signal_symbol"] for row in mappings])

    def test_mapping_hash_is_order_independent(self):
        binance, gate = _catalogs(2)
        mappings = ROUTINE.build_exact_mappings(
            ROUTINE.parse_binance_contracts(binance), ROUTINE.parse_gate_contracts(gate)
        )
        self.assertEqual(ROUTINE.mapping_hash(mappings), ROUTINE.mapping_hash(list(reversed(mappings))))


class GateLaunchPreflightTests(unittest.IsolatedAsyncioTestCase):
    async def test_flat_account_refreshes_mapping_before_ready(self):
        binance, gate = _catalogs()
        client = _client()
        config_manager = SimpleNamespace(get_client=AsyncMock(return_value=client))

        with patch.dict(sys.modules, {"config_manager": config_manager}):
            with patch.object(ROUTINE, "_fetch_json", AsyncMock(side_effect=[binance, gate])):
                result = await ROUTINE.run(ROUTINE.Config(), SimpleNamespace(_chat_id=1))

        self.assertIn("LAUNCH_DECISION: READY", result)
        saved_name, saved = client.controllers.create_or_update_controller_config.await_args.args
        self.assertEqual(ROUTINE.CONTROLLER_CONFIG_NAME, saved_name)
        self.assertEqual(30, len(saved["symbol_mappings"]))
        self.assertEqual("multi-factor-statistical-arbitrage-gate", saved["id"])
        self.assertTrue(saved["execution_mapping_version"].endswith(saved["execution_mapping_hash"][:12]))
        client.controllers.validate_controller_config.assert_awaited_once()

    async def test_open_positions_skip_catalog_and_mapping_update(self):
        client = _client(positions=[{"amount": "0.1", "trading_pair": "BTC-USDT"}])
        config_manager = SimpleNamespace(get_client=AsyncMock(return_value=client))

        with patch.dict(sys.modules, {"config_manager": config_manager}):
            with patch.object(ROUTINE, "_fetch_json", AsyncMock()) as fetch:
                result = await ROUTINE.run(ROUTINE.Config(), SimpleNamespace(_chat_id=1))

        self.assertIn("LAUNCH_DECISION: READY_RECOVERY", result)
        self.assertIn("mapping_update: skipped", result)
        fetch.assert_not_awaited()
        client.controllers.create_or_update_controller_config.assert_not_awaited()

    async def test_non_gate_controller_is_blocked(self):
        client = _client()
        config = await client.controllers.get_controller_config("ignored")
        config["execution_connector"] = "another_perpetual"
        config_manager = SimpleNamespace(get_client=AsyncMock(return_value=client))

        with patch.dict(sys.modules, {"config_manager": config_manager}):
            result = await ROUTINE.run(ROUTINE.Config(), SimpleNamespace(_chat_id=1))

        self.assertIn("LAUNCH_DECISION: BLOCKED", result)
        self.assertIn("execution_connector", result)

    async def test_malformed_position_response_waits_without_refreshing(self):
        client = _client()
        client.trading.get_open_positions.return_value = {"unexpected": []}
        config_manager = SimpleNamespace(get_client=AsyncMock(return_value=client))

        with patch.dict(sys.modules, {"config_manager": config_manager}):
            result = await ROUTINE.run(ROUTINE.Config(), SimpleNamespace(_chat_id=1))

        self.assertIn("LAUNCH_DECISION: WAIT", result)
        self.assertIn("positions response", result)
        client.controllers.create_or_update_controller_config.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

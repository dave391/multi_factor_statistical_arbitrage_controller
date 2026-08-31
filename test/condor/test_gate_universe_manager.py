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
    / "gate_universe_manager.py"
)
SPEC = importlib.util.spec_from_file_location("gate_universe_manager", ROUTINE_PATH)
ROUTINE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ROUTINE)


def _catalogs(count=30, include_legacy=False):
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
    if include_legacy:
        gate.append(
            {
                "name": "LEGACY_USDT",
                "type": "direct",
                "status": "trading",
                "in_delisting": False,
                "is_pre_market": False,
                "quanto_multiplier": "1",
            }
        )
    return binance, gate


def _mapping(base):
    return {
        "canonical_base": base,
        "signal_symbol": f"{base}USDT",
        "execution_trading_pair": f"{base}-USDT",
        "contract_multiplier": 1,
        "price_scale": 1,
    }


def _base_config(mappings=None):
    mappings = mappings or [_mapping("OLD")]
    return {
        "id": ROUTINE.CONTROLLER_RUNTIME_ID,
        "controller_type": "generic",
        "controller_name": ROUTINE.CONTROLLER_NAME,
        "execution_connector": "gate_io_perpetual",
        "leverage": 1,
        "position_mode": "HEDGE",
        "capital_mode": "fixed",
        "total_amount_quote": 800,
        "symbol_mappings": mappings,
        "exit_only_mappings": [],
        "execution_mapping_hash": ROUTINE.mapping_hash(mappings),
        "execution_mapping_version": f"gate-old-{ROUTINE.mapping_hash(mappings)[:12]}",
        "state_continuity_token": "generation-1",
        "expected_previous_state_continuity_token": "",
    }


def _client(config=None, positions=None, orders=None):
    config = dict(config or _base_config())
    instance = {**config, "_config_name": ROUTINE.CONTROLLER_CONFIG_NAME}
    return SimpleNamespace(
        controllers=SimpleNamespace(
            get_controller_config=AsyncMock(return_value=config),
            get_bot_controller_configs=AsyncMock(return_value=[instance]),
            validate_controller_config=AsyncMock(return_value={"message": "Configuration is valid"}),
            create_or_update_controller_config=AsyncMock(return_value={"success": True}),
            update_bot_controller_config=AsyncMock(return_value={"success": True}),
        ),
        bot_orchestration=SimpleNamespace(
            stop_bot=AsyncMock(return_value={"success": True}),
            start_bot=AsyncMock(return_value={"success": True}),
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
        trading=SimpleNamespace(
            get_open_positions=AsyncMock(return_value={"data": positions or []}),
            get_active_orders=AsyncMock(return_value={"data": orders or []}),
        ),
    )


async def _run(client, config, catalogs=None):
    config_manager = SimpleNamespace(get_client=AsyncMock(return_value=client))
    with patch.dict(sys.modules, {"config_manager": config_manager}):
        if catalogs is None:
            return await ROUTINE.run(config, SimpleNamespace(_chat_id=1))
        with patch.object(ROUTINE, "_fetch_json", AsyncMock(side_effect=list(catalogs))):
            return await ROUTINE.run(config, SimpleNamespace(_chat_id=1))


class GateCatalogTests(unittest.TestCase):
    def test_capital_validation_accepts_modes_and_rejects_invalid_values(self):
        fixed = _base_config()
        self.assertIsNone(ROUTINE._validate_fixed_controller(fixed))
        account_nav = {**fixed, "capital_mode": "account_nav", "total_amount_quote": 250}
        self.assertIsNone(ROUTINE._validate_fixed_controller(account_nav))
        self.assertIn("capital_mode", ROUTINE._validate_fixed_controller({**fixed, "capital_mode": "all"}))
        self.assertIn(
            "positive", ROUTINE._validate_fixed_controller({**fixed, "total_amount_quote": 0})
        )

    def test_account_nav_preflight_lines_include_dedicated_account_warning(self):
        lines = ROUTINE._capital_lines(
            {"capital_mode": "account_nav", "total_amount_quote": 250}, 1250
        )
        self.assertIn("launch_allocation_nav: 1250.00", lines)
        self.assertTrue(any("dedicated exclusively" in line for line in lines))

    def test_fixed_preflight_lines_cap_account_nav(self):
        lines = ROUTINE._capital_lines(
            {"capital_mode": "fixed", "total_amount_quote": 250}, 1250
        )
        self.assertIn("launch_allocation_nav: 250.00", lines)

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

    def test_transition_preserves_removed_held_pair_as_exit_only(self):
        binance, gate = _catalogs(include_legacy=True)
        mappings = ROUTINE.build_exact_mappings(
            ROUTINE.parse_binance_contracts(binance), ROUTINE.parse_gate_contracts(gate)
        )
        current = _base_config([_mapping("ASSET0"), _mapping("LEGACY")])
        candidate = ROUTINE.build_transition_config(
            current,
            mappings,
            [{"trading_pair": "LEGACY-USDT", "amount": "2"}],
            set(ROUTINE.parse_gate_contracts(gate).values()),
            True,
        )
        self.assertEqual(["LEGACY-USDT"], [row["execution_trading_pair"] for row in candidate["exit_only_mappings"]])
        self.assertEqual("generation-1", candidate["expected_previous_state_continuity_token"])
        self.assertNotEqual("generation-1", candidate["state_continuity_token"])

    def test_transition_blocks_held_contract_unavailable_on_gate(self):
        binance, gate = _catalogs()
        mappings = ROUTINE.build_exact_mappings(
            ROUTINE.parse_binance_contracts(binance), ROUTINE.parse_gate_contracts(gate)
        )
        with self.assertRaisesRegex(ValueError, "no longer active"):
            ROUTINE.build_transition_config(
                _base_config([_mapping("LEGACY")]),
                mappings,
                [{"trading_pair": "LEGACY-USDT", "amount": "2"}],
                set(ROUTINE.parse_gate_contracts(gate).values()),
                True,
            )


class GateUniverseManagerTests(unittest.IsolatedAsyncioTestCase):
    async def test_flat_preflight_refreshes_saved_mapping(self):
        catalogs = _catalogs()
        client = _client()
        result = await _run(client, ROUTINE.Config(operation="preflight"), catalogs)

        self.assertIn("LAUNCH_DECISION: READY", result)
        saved_name, saved = client.controllers.create_or_update_controller_config.await_args.args
        self.assertEqual(ROUTINE.CONTROLLER_CONFIG_NAME, saved_name)
        self.assertEqual(30, len(saved["symbol_mappings"]))
        self.assertEqual("generation-1", saved["state_continuity_token"])

    async def test_preflight_applies_launch_time_capital_selection(self):
        catalogs = _catalogs()
        client = _client()
        result = await _run(
            client,
            ROUTINE.Config(
                operation="preflight", capital_mode="account_nav", total_amount_quote=1250
            ),
            catalogs,
        )

        self.assertIn("capital_mode: account_nav", result)
        self.assertIn("dedicated exclusively", result)
        _, saved = client.controllers.create_or_update_controller_config.await_args.args
        self.assertEqual("account_nav", saved["capital_mode"])
        self.assertEqual(1250, saved["total_amount_quote"])

    async def test_daily_audit_requests_restart_without_writing(self):
        catalogs = _catalogs()
        client = _client()
        result = await _run(
            client,
            ROUTINE.Config(operation="audit", bot_name="mfsa-gate"),
            catalogs,
        )

        self.assertIn("UNIVERSE_DECISION: RESTART_REQUIRED", result)
        client.controllers.create_or_update_controller_config.assert_not_awaited()
        client.controllers.update_bot_controller_config.assert_not_awaited()
        client.bot_orchestration.stop_bot.assert_not_awaited()

    async def test_rollover_reuses_container_and_preserves_positions(self):
        catalogs = _catalogs(include_legacy=True)
        current = _base_config([_mapping("ASSET0"), _mapping("LEGACY")])
        positions = [
            {"trading_pair": "ASSET0-USDT", "amount": "1"},
            {"trading_pair": "LEGACY-USDT", "amount": "-2"},
        ]
        client = _client(current, positions=positions)
        result = await _run(
            client,
            ROUTINE.Config(operation="rollover", bot_name="mfsa-gate"),
            catalogs,
        )

        self.assertIn("ROLLOVER_DECISION: RESTARTED", result)
        self.assertIn("positions_preserved: 2", result)
        client.bot_orchestration.stop_bot.assert_awaited_once_with(
            "mfsa-gate", skip_order_cancellation=False, async_backend=False
        )
        client.bot_orchestration.start_bot.assert_awaited_once_with(
            "mfsa-gate", async_backend=False
        )
        _, _, installed = client.controllers.update_bot_controller_config.await_args.args
        self.assertEqual(["LEGACY-USDT"], [row["execution_trading_pair"] for row in installed["exit_only_mappings"]])
        self.assertEqual("generation-1", installed["expected_previous_state_continuity_token"])

    async def test_rollover_rolls_back_when_restart_fails(self):
        catalogs = _catalogs()
        client = _client()
        client.bot_orchestration.start_bot.side_effect = [RuntimeError("start failed"), {"success": True}]
        result = await _run(
            client,
            ROUTINE.Config(operation="rollover", bot_name="mfsa-gate"),
            catalogs,
        )

        self.assertIn("ROLLOVER_DECISION: BLOCKED", result)
        self.assertIn("rollback: complete", result)
        self.assertEqual(2, client.bot_orchestration.start_bot.await_count)
        self.assertEqual(2, client.controllers.create_or_update_controller_config.await_count)
        self.assertEqual(2, client.controllers.update_bot_controller_config.await_count)

    async def test_explicit_restart_rejection_triggers_rollback(self):
        catalogs = _catalogs()
        client = _client()
        client.bot_orchestration.start_bot.side_effect = [
            {"response": {"success": False, "message": "rejected"}},
            {"success": True},
        ]
        result = await _run(
            client,
            ROUTINE.Config(operation="rollover", bot_name="mfsa-gate"),
            catalogs,
        )

        self.assertIn("ROLLOVER_DECISION: BLOCKED", result)
        self.assertIn("rollback: complete", result)
        self.assertEqual(2, client.bot_orchestration.start_bot.await_count)

    async def test_malformed_positions_fail_closed(self):
        client = _client()
        client.trading.get_open_positions.return_value = {"unexpected": []}
        result = await _run(client, ROUTINE.Config(operation="preflight"))

        self.assertIn("LAUNCH_DECISION: BLOCKED", result)
        self.assertIn("positions", result)
        client.controllers.create_or_update_controller_config.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()

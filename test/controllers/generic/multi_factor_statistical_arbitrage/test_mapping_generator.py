import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from controllers.generic.multi_factor_statistical_arbitrage.mapping_generator import (
    build_bitget_mapping,
    build_gate_mapping,
    parse_bitget_contracts,
    parse_binance_candidates,
    parse_gate_contracts,
    preserve_removed_mappings,
    render_execution_yaml,
    write_atomic,
)
from controllers.generic.multi_factor_statistical_arbitrage.mapping_manifest import (
    execution_mapping_hash,
    validate_mapping_transition,
)


def binance_payload(bases):
    return {
        "symbols": [
            {
                "baseAsset": base,
                "symbol": f"{base}USDT",
                "quoteAsset": "USDT",
                "marginAsset": "USDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
            }
            for base in bases
        ]
    }


def gate_contract(base, **overrides):
    contract = {
        "name": f"{base}_USDT",
        "type": "direct",
        "status": "trading",
        "in_delisting": False,
        "is_pre_market": False,
        "quanto_multiplier": "0.001",
    }
    contract.update(overrides)
    return contract


def bitget_contract(base, **overrides):
    contract = {
        "symbol": f"{base}USDT",
        "baseCoin": base,
        "quoteCoin": "USDT",
        "supportMarginCoins": ["USDT"],
        "symbolType": "perpetual",
        "symbolStatus": "normal",
        "deliveryPeriod": "",
        "offTime": "-1",
        "limitOpenTime": "-1",
        "sizeMultiplier": "0.001",
    }
    contract.update(overrides)
    return contract


class MappingGeneratorTests(unittest.TestCase):
    def test_mapping_uses_complete_exact_intersection_without_fixed_cap(self):
        binance = parse_binance_candidates(binance_payload([f"ASSET{i}" for i in range(75)]))
        gate = parse_gate_contracts([gate_contract(f"ASSET{i}") for i in range(70)])

        result = build_gate_mapping(binance, gate, datetime(2026, 8, 14, tzinfo=timezone.utc))

        self.assertEqual(70, len(result.mappings))
        self.assertEqual(75, result.binance_candidates)
        self.assertEqual(70, result.venue_active_contracts)
        self.assertEqual("gate-dynamic-2026-08-14-", result.mapping_version[:24])

    def test_ambiguous_aliases_are_not_inferred(self):
        binance = parse_binance_candidates(binance_payload(["PEPE", "RNDR", "LUNA"]))
        gate = parse_gate_contracts(
            [gate_contract("1000PEPE"), gate_contract("RENDER"), gate_contract("LUNA2")]
        )

        result = build_gate_mapping(binance, gate)

        self.assertEqual([], result.mappings)
        self.assertEqual(["LUNA", "PEPE", "RNDR"], result.unmatched_binance)

    def test_inactive_premarket_and_delisting_contracts_are_rejected(self):
        payload = [
            gate_contract("ACTIVE"),
            gate_contract("PRE", is_pre_market=True),
            gate_contract("DELIST", in_delisting=True),
            gate_contract("OFF", status="delisted"),
            gate_contract("INVERSE", type="inverse"),
        ]

        contracts = parse_gate_contracts(payload)

        self.assertEqual(["ACTIVE"], [contract.base for contract in contracts])

    def test_bitget_mapping_uses_complete_exact_intersection(self):
        binance = parse_binance_candidates(binance_payload([f"ASSET{i}" for i in range(75)]))
        bitget = parse_bitget_contracts({
            "code": "00000",
            "data": [bitget_contract(f"ASSET{i}") for i in range(70)],
        })

        result = build_bitget_mapping(binance, bitget, datetime(2026, 8, 14, tzinfo=timezone.utc))

        self.assertEqual(70, len(result.mappings))
        self.assertEqual("bitget_perpetual", result.execution_connector)
        self.assertTrue(result.mapping_version.startswith("bitget-dynamic-2026-08-14-"))
        self.assertTrue(all(mapping["contract_multiplier"] == "1" for mapping in result.mappings))

    def test_bitget_scheduled_offtime_and_non_normal_contracts_are_rejected(self):
        payload = {
            "code": "00000",
            "data": [
                bitget_contract("ACTIVE"),
                bitget_contract("OFF", offTime="1787122800000"),
                bitget_contract("LIMITED", limitOpenTime="1787112000000"),
                bitget_contract("PAUSED", symbolStatus="restrictedAPI"),
                bitget_contract("DATED", deliveryPeriod="quarterly"),
            ],
        }

        contracts = parse_bitget_contracts(payload)

        self.assertEqual(["ACTIVE"], [contract.base for contract in contracts])

    def test_duplicate_catalog_base_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "duplicate bases"):
            parse_gate_contracts([gate_contract("BTC"), gate_contract("BTC")])

    def test_connector_normalized_amount_keeps_economic_multiplier_one(self):
        bases = ["BTC", "ETH", "DOGE", "WHOLE", "1000PEPE"]
        binance = parse_binance_candidates(binance_payload(bases))
        gate = parse_gate_contracts(
            [gate_contract(base, quanto_multiplier=multiplier) for base, multiplier in zip(
                bases, ["0.0001", "0.001", "1", "10", "1000"]
            )]
        )

        result = build_gate_mapping(binance, gate)

        self.assertTrue(all(mapping["contract_multiplier"] == "1" for mapping in result.mappings))
        for contract in gate:
            exchange_size = 3
            price = 7
            connector_base_amount = exchange_size * float(contract.quanto_multiplier)
            controller_notional = connector_base_amount * price
            venue_notional = exchange_size * float(contract.quanto_multiplier) * price
            self.assertEqual(venue_notional, controller_notional)

    def test_hash_and_yaml_rendering_are_deterministic(self):
        binance = parse_binance_candidates(binance_payload(["ETH", "BTC"]))
        gate = parse_gate_contracts([gate_contract("BTC"), gate_contract("ETH")])
        result = build_gate_mapping(binance, gate, datetime(2026, 8, 14, tzinfo=timezone.utc))
        template = (
            "execution_mapping_version: old\n"
            "symbol_mappings:\n"
            "  - {canonical_base: OLD}\n\n"
            "# Fixed Multi-Factor Statistical Arbitrage research parameters.\n"
            "min_universe: 30\n"
        )

        rendered = render_execution_yaml(template, result)

        self.assertIn(f"execution_mapping_hash: {execution_mapping_hash(result.mappings)}", rendered)
        self.assertLess(rendered.index('canonical_base: "BTC"'), rendered.index('canonical_base: "ETH"'))
        self.assertNotIn("canonical_base: OLD", rendered)
        self.assertIn("exit_only_mappings: []", rendered)

    def test_removed_active_mapping_becomes_exit_only_while_venue_trades_it(self):
        old = [{
            "canonical_base": "OLD", "signal_symbol": "OLDUSDT",
            "execution_trading_pair": "OLD-USDT", "contract_multiplier": 1, "price_scale": 1,
        }]
        result = build_gate_mapping(
            parse_binance_candidates(binance_payload(["BTC"])),
            parse_gate_contracts([gate_contract("BTC"), gate_contract("OLD")]),
        )

        transitioned = preserve_removed_mappings(result, old, [], ["BTC-USDT", "OLD-USDT"])

        self.assertEqual(["OLDUSDT"], [mapping["signal_symbol"] for mapping in transitioned.exit_only_mappings])
        self.assertEqual([], transitioned.unavailable_removed_mappings)

    def test_removed_mapping_is_flagged_when_venue_cannot_execute_exit(self):
        old = [{
            "canonical_base": "OLD", "signal_symbol": "OLDUSDT",
            "execution_trading_pair": "OLD-USDT", "contract_multiplier": 1, "price_scale": 1,
        }]
        result = build_gate_mapping(
            parse_binance_candidates(binance_payload(["BTC"])),
            parse_gate_contracts([gate_contract("BTC")]),
        )

        transitioned = preserve_removed_mappings(result, old, [], ["BTC-USDT"])

        self.assertEqual([], transitioned.exit_only_mappings)
        self.assertEqual(
            ["OLDUSDT"],
            [mapping["signal_symbol"] for mapping in transitioned.unavailable_removed_mappings],
        )

    def test_reusing_mapping_version_for_different_content_fails(self):
        first = [{
            "canonical_base": "BTC", "signal_symbol": "BTCUSDT",
            "execution_trading_pair": "BTC-USDT", "contract_multiplier": 1, "price_scale": 1,
        }]
        second = [{
            "canonical_base": "ETH", "signal_symbol": "ETHUSDT",
            "execution_trading_pair": "ETH-USDT", "contract_multiplier": 1, "price_scale": 1,
        }]
        stored = {"version": "gate-v1", "hash": execution_mapping_hash(first), "mappings": first}
        current = {"version": "gate-v1", "hash": execution_mapping_hash(second), "mappings": second}

        with self.assertRaisesRegex(ValueError, "different mapping content"):
            validate_mapping_transition(stored, current)

    def test_new_mapping_version_is_accepted_and_reported_as_changed(self):
        mappings = [{
            "canonical_base": "BTC", "signal_symbol": "BTCUSDT",
            "execution_trading_pair": "BTC-USDT", "contract_multiplier": 1, "price_scale": 1,
        }]
        mapping_hash = execution_mapping_hash(mappings)

        changed = validate_mapping_transition(
            {"version": "gate-old", "hash": mapping_hash, "mappings": mappings},
            {"version": "gate-new", "hash": mapping_hash, "mappings": mappings},
        )

        self.assertTrue(changed)

    def test_atomic_writer_preserves_existing_file_permissions(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "mapping.yml"
            path.write_text("old\n")
            path.chmod(0o644)

            write_atomic(path, "new\n")

            self.assertEqual("new\n", path.read_text())
            self.assertEqual(0o644, path.stat().st_mode & 0o777)


if __name__ == "__main__":
    unittest.main()

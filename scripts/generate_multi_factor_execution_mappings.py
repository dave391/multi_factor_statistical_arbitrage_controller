"""Generate versioned Gate or Bitget YAML for Multi-Factor Statistical Arbitrage."""

import argparse
import json
from pathlib import Path

import yaml

from controllers.generic.multi_factor_statistical_arbitrage.mapping_generator import (
    BITGET_CONTRACTS_URL,
    BINANCE_EXCHANGE_INFO_URL,
    GATE_CONTRACTS_URL,
    build_bitget_mapping,
    build_gate_mapping,
    fetch_json,
    parse_bitget_contracts,
    parse_binance_candidates,
    parse_gate_contracts,
    preserve_removed_mappings,
    render_execution_yaml,
    write_atomic,
)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build an exact-base Binance USDT-M execution mapping for Gate or Bitget."
    )
    parser.add_argument(
        "--execution-connector",
        choices=["gate_io_perpetual", "bitget_perpetual"],
        default="gate_io_perpetual",
    )
    parser.add_argument(
        "--output",
        help="Controller YAML to update atomically; defaults to the venue-specific supplied file.",
    )
    parser.add_argument("--template", help="Optional YAML template; defaults to --output.")
    parser.add_argument("--report-output", help="Optional path for the JSON coverage report.")
    parser.add_argument("--request-timeout", type=float, default=30.0)
    parser.add_argument("--minimum-matches", type=int, default=30)
    parser.add_argument("--minimum-coverage", type=float, default=0.5)
    parser.add_argument("--check", action="store_true", help="Report coverage without writing files.")
    parser.add_argument(
        "--confirm-unavailable-removals-are-flat",
        action="store_true",
        help=(
            "Allow mappings no longer tradable on the venue to be removed. Use only after confirming "
            "that the account has no position on every reported contract."
        ),
    )
    args = parser.parse_args()

    default_outputs = {
        "gate_io_perpetual": "conf/controllers/conf_generic.multi_factor_statistical_arbitrage.yml",
        "bitget_perpetual": "conf/controllers/conf_generic.multi_factor_statistical_arbitrage_bitget.yml",
    }
    output_path = Path(args.output or default_outputs[args.execution_connector])
    template_path = Path(args.template) if args.template else output_path
    if not 0 < args.minimum_coverage <= 1:
        raise ValueError("--minimum-coverage must be in (0, 1]")

    template = template_path.read_text()
    previous_config = yaml.safe_load(template) or {}
    previous_active = previous_config.get("symbol_mappings") or []
    previous_exit_only = previous_config.get("exit_only_mappings") or []

    binance_payload = fetch_json(BINANCE_EXCHANGE_INFO_URL, args.request_timeout)
    binance_contracts = parse_binance_candidates(binance_payload)
    if args.execution_connector == "gate_io_perpetual":
        venue_payload = fetch_json(GATE_CONTRACTS_URL, args.request_timeout)
        venue_contracts = parse_gate_contracts(venue_payload)
        result = build_gate_mapping(binance_contracts, venue_contracts)
    else:
        venue_payload = fetch_json(BITGET_CONTRACTS_URL, args.request_timeout)
        venue_contracts = parse_bitget_contracts(venue_payload)
        result = build_bitget_mapping(binance_contracts, venue_contracts)
    result = preserve_removed_mappings(
        result,
        previous_active=previous_active,
        previous_exit_only=previous_exit_only,
        active_venue_pairs=(contract.trading_pair for contract in venue_contracts),
    )
    coverage = len(result.mappings) / max(1, result.binance_candidates)
    if len(result.mappings) < args.minimum_matches or coverage < args.minimum_coverage:
        raise RuntimeError(
            f"Refusing to update YAML: {len(result.mappings)} matches, {coverage:.1%} Binance coverage"
        )

    report = result.report()
    report["coverage_ratio"] = coverage
    report["unmatched_binance_symbols"] = result.unmatched_binance
    report["exit_only_symbols"] = [mapping["signal_symbol"] for mapping in result.exit_only_mappings]
    report["unavailable_removed_symbols"] = [
        mapping["signal_symbol"] for mapping in result.unavailable_removed_mappings
    ]
    print(json.dumps(report, indent=2, sort_keys=True), flush=True)
    if args.check:
        return
    if result.unavailable_removed_mappings and not args.confirm_unavailable_removals_are_flat:
        raise RuntimeError(
            "Refusing to update YAML: previously mapped contracts are no longer tradable on the venue. "
            "Close or verify those positions, then rerun with --confirm-unavailable-removals-are-flat."
        )

    write_atomic(output_path, render_execution_yaml(template, result))
    if args.report_output:
        write_atomic(Path(args.report_output), json.dumps(report, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()

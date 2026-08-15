"""Build deterministic execution universes from public perpetual catalogs."""

import json
import os
import re
import tempfile
import urllib.request
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from controllers.generic.multi_factor_statistical_arbitrage.mapping_manifest import (
    canonical_mappings,
    execution_mapping_hash,
)

BINANCE_EXCHANGE_INFO_URL = "https://fapi.binance.com/fapi/v1/exchangeInfo"
GATE_CONTRACTS_URL = "https://api.gateio.ws/api/v4/futures/usdt/contracts"
BITGET_CONTRACTS_URL = "https://api.bitget.com/api/v2/mix/market/contracts?productType=USDT-FUTURES"


@dataclass(frozen=True)
class BinanceContract:
    base: str
    symbol: str


@dataclass(frozen=True)
class GateContract:
    base: str
    trading_pair: str
    quanto_multiplier: str


@dataclass(frozen=True)
class BitgetContract:
    base: str
    trading_pair: str
    size_multiplier: str


@dataclass(frozen=True)
class GenerationResult:
    mappings: list[dict[str, str]]
    mapping_hash: str
    mapping_version: str
    binance_candidates: int
    execution_connector: str
    venue_active_contracts: int
    unmatched_binance: list[str]
    unused_venue: list[str]
    exit_only_mappings: list[dict[str, str]] = field(default_factory=list)
    unavailable_removed_mappings: list[dict[str, str]] = field(default_factory=list)

    def report(self) -> dict[str, Any]:
        return {
            "binance_research_candidates": self.binance_candidates,
            "execution_connector": self.execution_connector,
            "venue_active_usdt_perpetuals": self.venue_active_contracts,
            "exact_matches": len(self.mappings),
            "unmatched_binance": len(self.unmatched_binance),
            "unused_venue": len(self.unused_venue),
            "automatic_aliases_applied": 0,
            "non_exact_or_unmatched_binance_contracts_excluded": len(self.unmatched_binance),
            "duplicate_mappings": 0,
            "mapping_version": self.mapping_version,
            "mapping_hash": self.mapping_hash,
            "exit_only_mappings": len(self.exit_only_mappings),
            "unavailable_removed_mappings": len(self.unavailable_removed_mappings),
        }


def fetch_json(url: str, timeout: float) -> Any:
    request = urllib.request.Request(url, headers={"User-Agent": "hummingbot-mfsa-mapping-generator/1.0"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode())


def parse_binance_candidates(payload: Any) -> list[BinanceContract]:
    if not isinstance(payload, dict) or not isinstance(payload.get("symbols"), list):
        raise ValueError("Binance exchangeInfo must contain a symbols list")
    contracts = []
    for item in payload["symbols"]:
        if not isinstance(item, dict):
            continue
        if not (
            item.get("contractType") == "PERPETUAL"
            and item.get("status") == "TRADING"
            and item.get("quoteAsset") == "USDT"
            and item.get("marginAsset") == "USDT"
        ):
            continue
        base = str(item.get("baseAsset", "")).strip().upper()
        symbol = str(item.get("symbol", "")).strip().upper()
        if not base or symbol != f"{base}USDT":
            continue
        contracts.append(BinanceContract(base=base, symbol=symbol))
    return _unique_by_base(contracts, "Binance")


def parse_gate_contracts(payload: Any) -> list[GateContract]:
    if not isinstance(payload, list):
        raise ValueError("Gate contracts response must be a list")
    contracts = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip().upper()
        if not (
            item.get("type") == "direct"
            and str(item.get("status", "")).lower() == "trading"
            and not bool(item.get("in_delisting", False))
            and not bool(item.get("is_pre_market", False))
            and name.endswith("_USDT")
        ):
            continue
        base = name[:-5]
        quanto_multiplier = str(item.get("quanto_multiplier", "")).strip()
        try:
            if float(quanto_multiplier) <= 0:
                continue
        except (TypeError, ValueError):
            continue
        if not base:
            continue
        contracts.append(
            GateContract(base=base, trading_pair=f"{base}-USDT", quanto_multiplier=quanto_multiplier)
        )
    return _unique_by_base(contracts, "Gate")


def parse_bitget_contracts(payload: Any) -> list[BitgetContract]:
    if not isinstance(payload, dict) or payload.get("code") != "00000" or not isinstance(payload.get("data"), list):
        raise ValueError("Bitget contracts response must contain a successful data list")
    contracts = []
    for item in payload["data"]:
        if not isinstance(item, dict):
            continue
        base = str(item.get("baseCoin", "")).strip().upper()
        quote = str(item.get("quoteCoin", "")).strip().upper()
        symbol = str(item.get("symbol", "")).strip().upper()
        margin_coins = [str(coin).upper() for coin in item.get("supportMarginCoins", [])]
        if not (
            item.get("symbolType") == "perpetual"
            and item.get("symbolStatus") == "normal"
            and quote == "USDT"
            and "USDT" in margin_coins
            and not str(item.get("deliveryPeriod", "")).strip()
            and str(item.get("offTime", "-1")) == "-1"
            and str(item.get("limitOpenTime", "-1")) == "-1"
            and symbol == f"{base}USDT"
        ):
            continue
        size_multiplier = str(item.get("sizeMultiplier", "")).strip()
        try:
            if float(size_multiplier) <= 0:
                continue
        except (TypeError, ValueError):
            continue
        if not base:
            continue
        contracts.append(
            BitgetContract(base=base, trading_pair=f"{base}-USDT", size_multiplier=size_multiplier)
        )
    return _unique_by_base(contracts, "Bitget")


def _unique_by_base(contracts: Iterable[Any], catalog_name: str) -> list[Any]:
    by_base = {}
    duplicates = set()
    for contract in contracts:
        if contract.base in by_base:
            duplicates.add(contract.base)
        by_base[contract.base] = contract
    if duplicates:
        raise ValueError(f"{catalog_name} catalog contains duplicate bases: {sorted(duplicates)}")
    return sorted(by_base.values(), key=lambda contract: contract.base)


def build_gate_mapping(
    binance_contracts: Iterable[BinanceContract],
    gate_contracts: Iterable[GateContract],
    generated_at: Optional[datetime] = None,
) -> GenerationResult:
    return _build_mapping(
        binance_contracts=binance_contracts,
        venue_contracts=gate_contracts,
        execution_connector="gate_io_perpetual",
        version_prefix="gate",
        generated_at=generated_at,
    )


def build_bitget_mapping(
    binance_contracts: Iterable[BinanceContract],
    bitget_contracts: Iterable[BitgetContract],
    generated_at: Optional[datetime] = None,
) -> GenerationResult:
    return _build_mapping(
        binance_contracts=binance_contracts,
        venue_contracts=bitget_contracts,
        execution_connector="bitget_perpetual",
        version_prefix="bitget",
        generated_at=generated_at,
    )


def _build_mapping(
    binance_contracts: Iterable[BinanceContract],
    venue_contracts: Iterable[Any],
    execution_connector: str,
    version_prefix: str,
    generated_at: Optional[datetime],
) -> GenerationResult:
    binance_by_base = {contract.base: contract for contract in binance_contracts}
    venue_by_base = {contract.base: contract for contract in venue_contracts}
    common_bases = sorted(set(binance_by_base) & set(venue_by_base))
    mappings = canonical_mappings(
        {
            "canonical_base": base,
            "signal_symbol": binance_by_base[base].symbol,
            "execution_trading_pair": venue_by_base[base].trading_pair,
            # Supported Hummingbot connectors expose order and position amounts
            # in base-asset units. Exchange size increments are trading rules,
            # not a second economic multiplier at controller level.
            "contract_multiplier": "1",
            "price_scale": "1",
        }
        for base in common_bases
    )
    mapping_hash = execution_mapping_hash(mappings)
    timestamp = generated_at or datetime.now(timezone.utc)
    mapping_version = f"{version_prefix}-dynamic-{timestamp:%Y-%m-%d}-{mapping_hash[:12]}"
    return GenerationResult(
        mappings=mappings,
        mapping_hash=mapping_hash,
        mapping_version=mapping_version,
        binance_candidates=len(binance_by_base),
        execution_connector=execution_connector,
        venue_active_contracts=len(venue_by_base),
        unmatched_binance=sorted(set(binance_by_base) - set(venue_by_base)),
        unused_venue=sorted(set(venue_by_base) - set(binance_by_base)),
    )


def preserve_removed_mappings(
    result: GenerationResult,
    previous_active: Iterable[Any],
    previous_exit_only: Iterable[Any],
    active_venue_pairs: Iterable[str],
) -> GenerationResult:
    """Retain removed mappings for reductions when the venue still trades them.

    Public catalogs cannot reveal whether an account is flat. Consequently a
    previously configured mapping is never silently discarded: an executable
    removal becomes exit-only, while a venue-unavailable removal is reported
    as an unsafe transition for the CLI to reject unless flatness is confirmed.
    """
    current_pairs = {mapping["execution_trading_pair"] for mapping in result.mappings}
    venue_pairs = {str(pair).strip().upper() for pair in active_venue_pairs}
    previous = canonical_mappings([*previous_active, *previous_exit_only])
    removed = [mapping for mapping in previous if mapping["execution_trading_pair"] not in current_pairs]
    exit_only = canonical_mappings(
        mapping for mapping in removed if mapping["execution_trading_pair"] in venue_pairs
    )
    unavailable = canonical_mappings(
        mapping for mapping in removed if mapping["execution_trading_pair"] not in venue_pairs
    )
    return replace(
        result,
        exit_only_mappings=exit_only,
        unavailable_removed_mappings=unavailable,
    )


def render_execution_yaml(template: str, result: GenerationResult) -> str:
    rendered, version_count = re.subn(
        r"(?m)^execution_mapping_version:\s*.*$",
        f"execution_mapping_version: {result.mapping_version}",
        template,
        count=1,
    )
    if version_count != 1:
        raise ValueError("Template must contain exactly one execution_mapping_version field")
    if re.search(r"(?m)^execution_mapping_hash:", rendered):
        rendered = re.sub(
            r"(?m)^execution_mapping_hash:\s*.*$",
            f"execution_mapping_hash: {result.mapping_hash}",
            rendered,
            count=1,
        )
    else:
        rendered = rendered.replace(
            f"execution_mapping_version: {result.mapping_version}\n",
            f"execution_mapping_version: {result.mapping_version}\nexecution_mapping_hash: {result.mapping_hash}\n",
            1,
        )

    def mapping_block(name: str, mappings: Iterable[dict[str, str]]) -> list[str]:
        mappings = list(mappings)
        if not mappings:
            return [f"{name}: []"]
        lines = [f"{name}:"]
        for mapping in mappings:
            lines.append(
                "  - {canonical_base: \"%s\", signal_symbol: \"%s\", "
                "execution_trading_pair: \"%s\", contract_multiplier: %s, price_scale: %s}"
                % (
                    mapping["canonical_base"],
                    mapping["signal_symbol"],
                    mapping["execution_trading_pair"],
                    mapping["contract_multiplier"],
                    mapping["price_scale"],
                )
            )
        return lines

    mapping_lines = mapping_block("symbol_mappings", result.mappings)
    mapping_lines.extend(["", *mapping_block("exit_only_mappings", result.exit_only_mappings)])
    rendered_mapping_block = "\n".join(mapping_lines) + "\n\n"
    rendered, mapping_count = re.subn(
        r"(?ms)^symbol_mappings:\n.*?(?=^# Fixed Multi-Factor Statistical Arbitrage research parameters\.)",
        rendered_mapping_block,
        rendered,
        count=1,
    )
    if mapping_count != 1:
        raise ValueError("Template mapping block or research-parameter marker is missing")
    return rendered


def write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    target_mode = (path.stat().st_mode & 0o777) if path.exists() else 0o644
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
    try:
        with os.fdopen(descriptor, "w") as temporary_file:
            temporary_file.write(content)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.chmod(temporary_name, target_mode)
        os.replace(temporary_name, path)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise

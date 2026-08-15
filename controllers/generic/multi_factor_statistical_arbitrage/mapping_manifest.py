"""Canonical execution-mapping serialization and content hashing."""

import hashlib
import json
from decimal import Decimal
from typing import Any, Iterable


def _decimal_string(value: Any) -> str:
    decimal_value = Decimal(str(value))
    normalized = format(decimal_value.normalize(), "f")
    return "0" if normalized == "-0" else normalized


def canonical_mapping(mapping: Any) -> dict[str, str]:
    """Return the venue-neutral economic fields used by the manifest hash."""
    if hasattr(mapping, "model_dump"):
        mapping = mapping.model_dump(mode="python")
    return {
        "canonical_base": str(mapping["canonical_base"]).strip().upper(),
        "signal_symbol": str(mapping["signal_symbol"]).strip().upper(),
        "execution_trading_pair": str(mapping["execution_trading_pair"]).strip().upper(),
        "contract_multiplier": _decimal_string(mapping.get("contract_multiplier", 1)),
        "price_scale": _decimal_string(mapping.get("price_scale", 1)),
    }


def canonical_mappings(mappings: Iterable[Any]) -> list[dict[str, str]]:
    return sorted(
        (canonical_mapping(mapping) for mapping in mappings),
        key=lambda mapping: (mapping["signal_symbol"], mapping["execution_trading_pair"]),
    )


def execution_mapping_hash(mappings: Iterable[Any]) -> str:
    payload = json.dumps(canonical_mappings(mappings), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def validate_mapping_transition(stored_manifest: dict, current_manifest: dict) -> bool:
    """Reject version reuse and return whether a new snapshot was loaded."""
    if not stored_manifest:
        return False
    stored_hash = stored_manifest.get("hash")
    if not stored_hash and stored_manifest.get("mappings"):
        stored_hash = execution_mapping_hash(stored_manifest["mappings"])
    if (
        stored_manifest.get("version") == current_manifest.get("version")
        and stored_hash != current_manifest.get("hash")
    ):
        raise ValueError("The persisted mapping version identifies different mapping content")
    return stored_manifest.get("version") != current_manifest.get("version")

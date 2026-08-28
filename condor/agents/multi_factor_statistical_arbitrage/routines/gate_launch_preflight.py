"""Refresh the Gate execution universe and perform a launch preflight.

The routine discovers active Binance USDT-M perpetuals, intersects them with
active Gate USDT perpetuals, and refreshes the saved Hummingbot controller
configuration before a flat-account launch. It never calculates alpha, places
orders, or changes the execution venue.

If Gate positions already exist, the routine leaves the saved mapping untouched
and asks Condor to launch the controller in recovery mode. This prevents a
catalog refresh from removing the mapping needed to reconcile an old position.
"""

import asyncio
import hashlib
import json
from typing import Any

from pydantic import BaseModel, Field

CATEGORY = "Monitoring"
BINANCE_EXCHANGE_INFO_URL = "https://fapi.binance.com/fapi/v1/exchangeInfo"
GATE_CONTRACTS_URL = "https://api.gateio.ws/api/v4/futures/usdt/contracts"
EXECUTION_CONNECTOR = "gate_io_perpetual"
CONTROLLER_CONFIG_NAME = "conf_generic.multi_factor_statistical_arbitrage"


class Config(BaseModel):
    """Configuration for the Gate-only universe refresh and launch check."""

    account_name: str = Field(default="master_account", description="Hummingbot API credential profile")
    controller_config_name: str = Field(default=CONTROLLER_CONFIG_NAME)
    request_timeout_seconds: float = Field(default=15.0, gt=0, le=60)
    minimum_exact_intersection: int = Field(default=30, ge=30)
    minimum_coverage_ratio: float = Field(default=0.5, gt=0, le=1)
    minimum_collateral_value: float = Field(default=100.0, ge=0)


def parse_binance_contracts(payload: Any) -> dict[str, str]:
    """Return exact base-to-symbol mappings for active Binance USDT perpetuals."""
    if not isinstance(payload, dict) or not isinstance(payload.get("symbols"), list):
        raise ValueError("Binance exchangeInfo response has no symbols list")
    contracts = {}
    for item in payload["symbols"]:
        if not isinstance(item, dict):
            continue
        base = str(item.get("baseAsset", "")).strip().upper()
        symbol = str(item.get("symbol", "")).strip().upper()
        if (
            item.get("contractType") == "PERPETUAL"
            and item.get("status") == "TRADING"
            and item.get("quoteAsset") == "USDT"
            and item.get("marginAsset") == "USDT"
            and base
            and symbol == f"{base}USDT"
        ):
            contracts[base] = symbol
    return contracts


def parse_gate_contracts(payload: Any) -> dict[str, str]:
    """Return exact base-to-Hummingbot-pair mappings for active Gate contracts."""
    if not isinstance(payload, list):
        raise ValueError("Gate contracts response is not a list")
    contracts = {}
    for item in payload:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", "")).strip().upper()
        try:
            valid_multiplier = float(item.get("quanto_multiplier", 0)) > 0
        except (TypeError, ValueError):
            valid_multiplier = False
        if (
            item.get("type") == "direct"
            and str(item.get("status", "")).lower() == "trading"
            and not bool(item.get("in_delisting", False))
            and not bool(item.get("is_pre_market", False))
            and name.endswith("_USDT")
            and name[:-5]
            and valid_multiplier
        ):
            base = name[:-5]
            contracts[base] = f"{base}-USDT"
    return contracts


def build_exact_mappings(binance: dict[str, str], gate: dict[str, str]) -> list[dict[str, Any]]:
    """Build one-to-one exact-base mappings without speculative token aliases."""
    return [
        {
            "canonical_base": base,
            "signal_symbol": binance[base],
            "execution_trading_pair": gate[base],
            # Hummingbot normalizes Gate order and position amounts to base units.
            "contract_multiplier": 1,
            "price_scale": 1,
        }
        for base in sorted(binance.keys() & gate.keys())
    ]


def mapping_hash(mappings: list[dict[str, Any]]) -> str:
    """Hash mappings with the same canonical representation as the controller."""
    canonical = [
        {
            "canonical_base": str(row["canonical_base"]).strip().upper(),
            "signal_symbol": str(row["signal_symbol"]).strip().upper(),
            "execution_trading_pair": str(row["execution_trading_pair"]).strip().upper(),
            "contract_multiplier": str(row.get("contract_multiplier", 1)),
            "price_scale": str(row.get("price_scale", 1)),
        }
        for row in mappings
    ]
    canonical.sort(key=lambda row: (row["signal_symbol"], row["execution_trading_pair"]))
    payload = json.dumps(canonical, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


def _gate_account(portfolio: Any, account_name: str) -> tuple[bool, float]:
    if not isinstance(portfolio, dict):
        return False, 0.0
    account = portfolio.get(account_name)
    if not isinstance(account, dict):
        return False, 0.0
    rows = account.get(EXECUTION_CONNECTOR)
    if not isinstance(rows, list):
        return False, 0.0
    value = 0.0
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            value += max(0.0, float(row.get("value", 0) or 0))
        except (TypeError, ValueError):
            continue
    return True, value


def _open_positions(payload: Any) -> list[dict]:
    rows = payload
    if isinstance(payload, dict):
        if "data" in payload:
            rows = payload["data"]
        elif "positions" in payload:
            rows = payload["positions"]
        else:
            raise ValueError("Gate positions response has no data or positions list")
    if not isinstance(rows, list):
        raise ValueError("Gate positions response is not a list")
    open_rows = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Gate positions response contains a non-object row")
        amount_found = False
        for key in ("amount", "position_amt", "positionAmt", "base_amount", "size"):
            if key not in row:
                continue
            amount_found = True
            try:
                if abs(float(row[key])) > 0:
                    open_rows.append(row)
            except (TypeError, ValueError):
                raise ValueError(f"Gate position has an invalid {key} value")
            break
        if not amount_found:
            raise ValueError("Gate position row has no recognized amount field")
    return open_rows


def _unwrap_config(payload: Any) -> dict[str, Any]:
    """Accept both direct and wrapped Hummingbot API config responses."""
    if not isinstance(payload, dict):
        return {}
    for key in ("config", "data"):
        nested = payload.get(key)
        if isinstance(nested, dict) and "controller_name" in nested:
            return dict(nested)
    return dict(payload)


def _validate_fixed_controller(config: dict[str, Any]) -> str | None:
    required = {
        "controller_type": "generic",
        "controller_name": "multi_factor_statistical_arbitrage_controller",
        "execution_connector": EXECUTION_CONNECTOR,
        "leverage": 1,
        "position_mode": "HEDGE",
    }
    for field, expected in required.items():
        actual = config.get(field)
        if str(actual).upper() != str(expected).upper():
            return f"controller field {field} is {actual!r}; expected {expected!r}"
    return None


async def _fetch_json(url: str, timeout_seconds: float) -> Any:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    headers = {"User-Agent": "hummingbot-mfsa-condor-gate-preflight/1.0"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(url) as response:
            response.raise_for_status()
            return await response.json()


async def _portfolio_state(client: Any) -> Any:
    try:
        return await client.portfolio.get_state()
    except Exception:
        return await client.portfolio.get_portfolio_state()


async def run(config: Config, context: Any) -> str:
    """Refresh the flat-account mapping and return a deterministic decision."""
    from config_manager import get_client

    chat_id = getattr(context, "_chat_id", None)
    client = await get_client(chat_id, context=context)
    if not client:
        return "LAUNCH_DECISION: BLOCKED\nreason: Hummingbot API server is unavailable"

    try:
        installed = _unwrap_config(
            await client.controllers.get_controller_config(config.controller_config_name)
        )
    except Exception as error:
        return (
            "LAUNCH_DECISION: BLOCKED\n"
            f"reason: approved controller config is unavailable ({type(error).__name__})"
        )
    fixed_error = _validate_fixed_controller(installed)
    if fixed_error:
        return f"LAUNCH_DECISION: BLOCKED\nreason: {fixed_error}"

    try:
        portfolio, positions = await asyncio.gather(
            _portfolio_state(client),
            client.trading.get_open_positions(config.account_name, EXECUTION_CONNECTOR),
        )
    except Exception as error:
        return (
            "LAUNCH_DECISION: WAIT\n"
            "venue: gate_io_perpetual (fixed)\n"
            f"reason: Gate account state is temporarily unreadable ({type(error).__name__})"
        )

    connected, collateral_value = _gate_account(portfolio, config.account_name)
    if not connected:
        return (
            "LAUNCH_DECISION: BLOCKED\n"
            "venue: gate_io_perpetual (fixed)\n"
            f"reason: {EXECUTION_CONNECTOR} is not present in account {config.account_name}"
        )
    try:
        open_positions = _open_positions(positions)
    except ValueError as error:
        return (
            "LAUNCH_DECISION: WAIT\n"
            "venue: gate_io_perpetual (fixed)\n"
            f"reason: {error}"
        )
    if open_positions:
        return (
            "LAUNCH_DECISION: READY_RECOVERY\n"
            "venue: gate_io_perpetual (fixed)\n"
            f"reason: {len(open_positions)} pre-existing Gate position(s) require reconciliation\n"
            "mapping_update: skipped while positions are open\n"
            "action: deploy only the installed controller config; never send manual recovery orders"
        )
    if collateral_value < config.minimum_collateral_value:
        return (
            "LAUNCH_DECISION: BLOCKED\n"
            "venue: gate_io_perpetual (fixed)\n"
            f"reason: Gate collateral value {collateral_value:.2f} is below "
            f"{config.minimum_collateral_value:.2f}"
        )

    public_results = await asyncio.gather(
        _fetch_json(BINANCE_EXCHANGE_INFO_URL, config.request_timeout_seconds),
        _fetch_json(GATE_CONTRACTS_URL, config.request_timeout_seconds),
        return_exceptions=True,
    )
    if any(isinstance(result, Exception) for result in public_results):
        errors = [type(result).__name__ for result in public_results if isinstance(result, Exception)]
        return (
            "LAUNCH_DECISION: WAIT\n"
            "venue: gate_io_perpetual (fixed)\n"
            f"reason: public market catalog unavailable ({', '.join(errors)})\n"
            "action: retry the preflight; do not deploy a new bot"
        )

    try:
        binance = parse_binance_contracts(public_results[0])
        gate = parse_gate_contracts(public_results[1])
    except ValueError as error:
        return f"LAUNCH_DECISION: WAIT\nvenue: gate_io_perpetual (fixed)\nreason: {error}"

    mappings = build_exact_mappings(binance, gate)
    coverage = len(mappings) / max(1, len(binance))
    if len(mappings) < config.minimum_exact_intersection or coverage < config.minimum_coverage_ratio:
        return (
            "LAUNCH_DECISION: BLOCKED\n"
            "venue: gate_io_perpetual (fixed)\n"
            f"reason: exact Binance/Gate intersection is {len(mappings)} with {coverage:.1%} coverage; "
            f"minimums are {config.minimum_exact_intersection} and {config.minimum_coverage_ratio:.1%}"
        )

    digest = mapping_hash(mappings)
    updated = dict(installed)
    # Hummingbot API uses `id` as response metadata when reading a saved config.
    # Restore the controller's stable runtime id before writing it back.
    updated["id"] = "multi-factor-statistical-arbitrage-gate"
    updated["symbol_mappings"] = mappings
    updated["exit_only_mappings"] = []
    updated["execution_mapping_hash"] = digest
    updated["execution_mapping_version"] = f"gate-auto-{digest[:12]}"
    try:
        await client.controllers.validate_controller_config(
            "generic", "multi_factor_statistical_arbitrage_controller", updated
        )
        await client.controllers.create_or_update_controller_config(
            config.controller_config_name, updated
        )
    except Exception as error:
        return (
            "LAUNCH_DECISION: BLOCKED\n"
            "venue: gate_io_perpetual (fixed)\n"
            f"reason: refreshed controller mapping could not be validated or saved ({type(error).__name__})"
        )

    return "\n".join(
        [
            "LAUNCH_DECISION: READY",
            "venue: gate_io_perpetual (fixed)",
            f"account: {config.account_name}",
            f"gate_collateral_value: {collateral_value:.2f}",
            f"binance_research_candidates: {len(binance)}",
            f"gate_active_usdt_perpetuals: {len(gate)}",
            f"current_exact_intersection: {len(mappings)}",
            f"mapping_coverage: {coverage:.1%}",
            f"mapping_version: gate-auto-{digest[:12]}",
            f"mapping_hash: {digest}",
            "mapping_update: saved to the approved Hummingbot controller config",
            "controller_cache: warms autonomously inside the bot container",
            "action: deploy only the approved Gate controller config",
        ]
    )

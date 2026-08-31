"""Manage the Gate execution universe and same-container controller rollover.

Operations:

* ``preflight`` refreshes the saved mapping before the first deployment;
* ``audit`` compares the running bot with current Binance and Gate catalogs;
* ``rollover`` stops and starts the strategy inside the same bot container,
  preserving Gate positions and the bot-local SQLite state.

The routine never calculates alpha, places orders, closes positions, changes
leverage, or selects an execution venue. During rollover Hummingbot cancels open
orders, while existing positions remain on Gate and are reconciled after restart.
"""

import asyncio
import hashlib
import json
import time
from typing import Any, Literal

from pydantic import BaseModel, Field

CATEGORY = "Monitoring"
BINANCE_EXCHANGE_INFO_URL = "https://fapi.binance.com/fapi/v1/exchangeInfo"
GATE_CONTRACTS_URL = "https://api.gateio.ws/api/v4/futures/usdt/contracts"
EXECUTION_CONNECTOR = "gate_io_perpetual"
CONTROLLER_CONFIG_NAME = "conf_generic.multi_factor_statistical_arbitrage"
CONTROLLER_RUNTIME_ID = "multi-factor-statistical-arbitrage-gate"
CONTROLLER_NAME = "multi_factor_statistical_arbitrage_controller"


class Config(BaseModel):
    """Gate-only universe audit, initial preflight, or safe rollover."""

    operation: Literal["preflight", "audit", "rollover"] = "preflight"
    account_name: str = Field(default="master_account", description="Hummingbot API credential profile")
    bot_name: str = Field(default="", description="Required for audit and rollover")
    controller_config_name: str = Field(default=CONTROLLER_CONFIG_NAME)
    request_timeout_seconds: float = Field(default=15.0, gt=0, le=60)
    restart_timeout_seconds: float = Field(default=45.0, gt=5, le=120)
    minimum_exact_intersection: int = Field(default=30, ge=30)
    minimum_coverage_ratio: float = Field(default=0.5, gt=0, le=1)
    minimum_collateral_value: float = Field(default=100.0, ge=0)
    capital_mode: Literal["fixed", "account_nav"] | None = Field(
        default=None,
        description="Optional launch-time capital policy; omitted during audit and rollover",
    )
    total_amount_quote: float | None = Field(
        default=None,
        gt=0,
        description="Optional fixed budget and dry-run paper NAV selected before launch",
    )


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
    """Hash mappings with the controller's canonical representation."""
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


def _rows(payload: Any, names: tuple[str, ...], label: str) -> list[dict]:
    rows = payload
    if isinstance(payload, dict):
        for name in names:
            if name in payload:
                rows = payload[name]
                break
        else:
            raise ValueError(f"{label} response has no recognized list")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError(f"{label} response is not a list of objects")
    return rows


def _open_positions(payload: Any) -> list[dict]:
    open_rows = []
    for row in _rows(payload, ("data", "positions"), "Gate positions"):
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


def _active_orders(payload: Any) -> list[dict]:
    return _rows(payload, ("data", "orders"), "Gate active-orders")


def _position_pair(row: dict) -> str:
    for key in ("trading_pair", "tradingPair", "symbol"):
        value = str(row.get(key, "")).strip().upper()
        if value:
            if value.endswith("_USDT"):
                value = f"{value[:-5]}-USDT"
            return value
    raise ValueError("Gate position row has no trading pair")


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


def _unwrap_config(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    for key in ("config", "data"):
        nested = payload.get(key)
        if isinstance(nested, dict) and "controller_name" in nested:
            return dict(nested)
    return dict(payload)


def _clean_config(config: dict[str, Any]) -> dict[str, Any]:
    cleaned = {key: value for key, value in config.items() if not key.startswith("_")}
    cleaned["id"] = CONTROLLER_RUNTIME_ID
    return cleaned


def _require_command_success(result: Any, action: str) -> None:
    """Fail closed when Hummingbot API explicitly rejects a bot command."""
    if not isinstance(result, dict):
        return
    if result.get("success") is False:
        raise RuntimeError(f"{action} was rejected: {result}")
    response = result.get("response")
    if isinstance(response, dict) and response.get("success") is False:
        raise RuntimeError(f"{action} was rejected: {response}")


def _validate_fixed_controller(config: dict[str, Any]) -> str | None:
    required = {
        "controller_type": "generic",
        "controller_name": CONTROLLER_NAME,
        "execution_connector": EXECUTION_CONNECTOR,
        "leverage": 1,
        "position_mode": "HEDGE",
    }
    for field, expected in required.items():
        actual = config.get(field)
        if str(actual).upper() != str(expected).upper():
            return f"controller field {field} is {actual!r}; expected {expected!r}"
    capital_mode = str(config.get("capital_mode", "fixed")).lower()
    if capital_mode not in {"fixed", "account_nav"}:
        return f"controller field capital_mode is {capital_mode!r}; expected 'fixed' or 'account_nav'"
    try:
        if float(config.get("total_amount_quote", 0)) <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return "controller field total_amount_quote must be a positive number"
    return None


def _capital_lines(config: dict[str, Any], account_nav: float) -> list[str]:
    mode = str(config.get("capital_mode", "fixed")).lower()
    fixed_budget = float(config["total_amount_quote"])
    allocation = account_nav if mode == "account_nav" else min(account_nav, fixed_budget)
    lines = [
        f"capital_mode: {mode}",
        f"configured_fixed_capital: {fixed_budget:.2f}",
        f"launch_allocation_nav: {allocation:.2f}",
        f"recommended_15pct_drawdown_cap_quote: {allocation * 0.15:.2f}",
    ]
    if mode == "account_nav":
        lines.append(
            "warning: account_nav compounds on the full balance and requires an account "
            "dedicated exclusively to this strategy"
        )
    return lines


def _apply_launch_capital(config: dict[str, Any], routine_config: Config) -> dict[str, Any]:
    updated = dict(config)
    if routine_config.capital_mode is not None:
        updated["capital_mode"] = routine_config.capital_mode
    if routine_config.total_amount_quote is not None:
        updated["total_amount_quote"] = routine_config.total_amount_quote
    return updated


def build_transition_config(
    current: dict[str, Any],
    mappings: list[dict[str, Any]],
    open_positions: list[dict],
    active_gate_pairs: set[str],
    advance_state_token: bool,
) -> dict[str, Any]:
    """Build active and exit-only mappings while preserving every held pair."""
    updated = _clean_config(current)
    active_by_pair = {row["execution_trading_pair"]: row for row in mappings}
    previous_by_pair = {
        row["execution_trading_pair"]: row
        for row in [*(current.get("symbol_mappings") or []), *(current.get("exit_only_mappings") or [])]
    }
    held_pairs = {_position_pair(position) for position in open_positions}
    unknown = sorted(held_pairs - set(previous_by_pair))
    if unknown:
        raise ValueError(f"open Gate positions are absent from the installed mapping: {', '.join(unknown)}")
    unavailable = sorted(pair for pair in held_pairs - set(active_by_pair) if pair not in active_gate_pairs)
    if unavailable:
        raise ValueError(
            "held Gate contracts are no longer active and cannot be safely restarted: "
            + ", ".join(unavailable)
        )
    exit_only = [previous_by_pair[pair] for pair in sorted(held_pairs - set(active_by_pair))]
    digest = mapping_hash(mappings)
    updated["symbol_mappings"] = mappings
    updated["exit_only_mappings"] = exit_only
    updated["execution_mapping_hash"] = digest
    updated["execution_mapping_version"] = f"gate-auto-{digest[:12]}"
    updated["manual_kill_switch"] = False
    if advance_state_token:
        previous_token = str(current.get("state_continuity_token") or "mfsa-state-bootstrap-v1")
        updated["expected_previous_state_continuity_token"] = previous_token
        updated["state_continuity_token"] = f"mfsa-state-{digest[:12]}-{int(time.time())}"
    return updated


async def _fetch_json(url: str, timeout_seconds: float) -> Any:
    import aiohttp

    timeout = aiohttp.ClientTimeout(total=timeout_seconds)
    headers = {"User-Agent": "hummingbot-mfsa-condor-gate-universe/1.0"}
    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        async with session.get(url) as response:
            response.raise_for_status()
            return await response.json()


async def _portfolio_state(client: Any) -> Any:
    try:
        return await client.portfolio.get_state()
    except Exception:
        return await client.portfolio.get_portfolio_state()


async def _catalogs(config: Config) -> tuple[dict[str, str], dict[str, str], list[dict[str, Any]], float]:
    results = await asyncio.gather(
        _fetch_json(BINANCE_EXCHANGE_INFO_URL, config.request_timeout_seconds),
        _fetch_json(GATE_CONTRACTS_URL, config.request_timeout_seconds),
        return_exceptions=True,
    )
    if any(isinstance(result, Exception) for result in results):
        errors = [type(result).__name__ for result in results if isinstance(result, Exception)]
        raise RuntimeError(f"public market catalog unavailable ({', '.join(errors)})")
    binance = parse_binance_contracts(results[0])
    gate = parse_gate_contracts(results[1])
    mappings = build_exact_mappings(binance, gate)
    coverage = len(mappings) / max(1, len(binance))
    if len(mappings) < config.minimum_exact_intersection or coverage < config.minimum_coverage_ratio:
        raise ValueError(
            f"exact Binance/Gate intersection is {len(mappings)} with {coverage:.1%} coverage; "
            f"minimums are {config.minimum_exact_intersection} and {config.minimum_coverage_ratio:.1%}"
        )
    return binance, gate, mappings, coverage


async def _account_state(client: Any, config: Config) -> tuple[float, list[dict]]:
    portfolio, positions = await asyncio.gather(
        _portfolio_state(client),
        client.trading.get_open_positions(config.account_name, EXECUTION_CONNECTOR),
    )
    connected, collateral = _gate_account(portfolio, config.account_name)
    if not connected:
        raise ValueError(f"{EXECUTION_CONNECTOR} is not present in account {config.account_name}")
    if collateral < config.minimum_collateral_value:
        raise ValueError(
            f"Gate collateral value {collateral:.2f} is below {config.minimum_collateral_value:.2f}"
        )
    return collateral, _open_positions(positions)


async def _instance_config(client: Any, config: Config) -> tuple[dict[str, Any], str]:
    if not config.bot_name:
        raise ValueError("bot_name is required for audit and rollover")
    configs = await client.controllers.get_bot_controller_configs(config.bot_name)
    if not isinstance(configs, list):
        raise ValueError("running bot controller configs are unavailable")
    candidates = [
        row for row in configs
        if isinstance(row, dict)
        and (
            row.get("id") == CONTROLLER_RUNTIME_ID
            or row.get("controller_name") == CONTROLLER_NAME
            or row.get("_config_name") == config.controller_config_name
        )
    ]
    if len(candidates) != 1:
        raise ValueError(f"expected one controller config in bot {config.bot_name}; found {len(candidates)}")
    selected = dict(candidates[0])
    file_name = str(selected.get("_config_name") or config.controller_config_name)
    return selected, file_name


async def _validate(client: Any, candidate: dict[str, Any]) -> None:
    await client.controllers.validate_controller_config("generic", CONTROLLER_NAME, candidate)


async def _wait_for_no_orders(client: Any, config: Config) -> None:
    deadline = time.monotonic() + config.restart_timeout_seconds
    while True:
        payload = await client.trading.get_active_orders(
            account_names=[config.account_name], connector_names=[EXECUTION_CONNECTOR], limit=100
        )
        if not _active_orders(payload):
            return
        if time.monotonic() >= deadline:
            raise TimeoutError("Gate orders remained active after the strategy stop")
        await asyncio.sleep(1)


async def _preflight(client: Any, config: Config) -> str:
    installed = _clean_config(
        _unwrap_config(await client.controllers.get_controller_config(config.controller_config_name))
    )
    installed = _apply_launch_capital(installed, config)
    fixed_error = _validate_fixed_controller(installed)
    if fixed_error:
        return f"LAUNCH_DECISION: BLOCKED\nreason: {fixed_error}"
    try:
        collateral, positions = await _account_state(client, config)
        if positions:
            await _validate(client, installed)
            await client.controllers.create_or_update_controller_config(
                config.controller_config_name, installed
            )
            return (
                "LAUNCH_DECISION: READY_RECOVERY\n"
                "venue: gate_io_perpetual (fixed)\n"
                + "\n".join(_capital_lines(installed, collateral))
                + "\n"
                f"reason: {len(positions)} pre-existing Gate position(s) require the installed mapping\n"
                "mapping_update: skipped because no same-container state exists before first deployment\n"
                "action: deploy the installed controller config and let Hummingbot reconcile"
            )
        binance, gate, mappings, coverage = await _catalogs(config)
        updated = build_transition_config(installed, mappings, [], set(gate.values()), False)
        await _validate(client, updated)
        await client.controllers.create_or_update_controller_config(config.controller_config_name, updated)
    except RuntimeError as error:
        return f"LAUNCH_DECISION: WAIT\nvenue: gate_io_perpetual (fixed)\nreason: {error}"
    except Exception as error:
        return f"LAUNCH_DECISION: BLOCKED\nvenue: gate_io_perpetual (fixed)\nreason: {error}"
    return "\n".join(
        [
            "LAUNCH_DECISION: READY",
            "venue: gate_io_perpetual (fixed)",
            f"account: {config.account_name}",
            f"gate_collateral_value: {collateral:.2f}",
            *_capital_lines(updated, collateral),
            f"binance_research_candidates: {len(binance)}",
            f"gate_active_usdt_perpetuals: {len(gate)}",
            f"current_exact_intersection: {len(mappings)}",
            f"mapping_coverage: {coverage:.1%}",
            f"mapping_version: {updated['execution_mapping_version']}",
            "mapping_update: saved before initial deployment",
            "action: deploy the approved Gate controller config",
        ]
    )


async def _audit(client: Any, config: Config) -> str:
    try:
        current, _ = await _instance_config(client, config)
        fixed_error = _validate_fixed_controller(current)
        if fixed_error:
            raise ValueError(fixed_error)
        _, positions = await _account_state(client, config)
        binance, gate, mappings, coverage = await _catalogs(config)
        candidate = build_transition_config(current, mappings, positions, set(gate.values()), False)
    except RuntimeError as error:
        return f"UNIVERSE_DECISION: WAIT\nvenue: gate_io_perpetual (fixed)\nreason: {error}"
    except Exception as error:
        return f"UNIVERSE_DECISION: BLOCKED\nvenue: gate_io_perpetual (fixed)\nreason: {error}"
    previous_hash = str(current.get("execution_mapping_hash", ""))
    current_hash = candidate["execution_mapping_hash"]
    decision = "CURRENT" if previous_hash == current_hash else "RESTART_REQUIRED"
    return "\n".join(
        [
            f"UNIVERSE_DECISION: {decision}",
            "venue: gate_io_perpetual (fixed)",
            f"bot: {config.bot_name}",
            f"binance_research_candidates: {len(binance)}",
            f"gate_active_usdt_perpetuals: {len(gate)}",
            f"current_exact_intersection: {len(mappings)}",
            f"mapping_coverage: {coverage:.1%}",
            f"previous_mapping_hash: {previous_hash}",
            f"current_mapping_hash: {current_hash}",
            f"open_positions_preserved: {len(positions)}",
            f"exit_only_after_rollover: {len(candidate['exit_only_mappings'])}",
            "action: no change" if decision == "CURRENT" else "action: run rollover immediately",
        ]
    )


async def _rollover(client: Any, config: Config) -> str:
    """Apply a changed universe by restarting the strategy in the same container."""
    stopped = False
    updated_saved = False
    updated_instance = False
    try:
        saved_backup = _clean_config(
            _unwrap_config(await client.controllers.get_controller_config(config.controller_config_name))
        )
        instance_backup, instance_file = await _instance_config(client, config)
        instance_backup = _clean_config(instance_backup)
        fixed_error = _validate_fixed_controller(instance_backup)
        if fixed_error:
            raise ValueError(fixed_error)
        _, positions_before = await _account_state(client, config)
        _, gate, mappings, coverage = await _catalogs(config)
        preview = build_transition_config(
            instance_backup, mappings, positions_before, set(gate.values()), False
        )
        if preview["execution_mapping_hash"] == instance_backup.get("execution_mapping_hash"):
            return "ROLLOVER_DECISION: CURRENT\nreason: running bot already uses the current universe"

        stop_result = await client.bot_orchestration.stop_bot(
            config.bot_name, skip_order_cancellation=False, async_backend=False
        )
        _require_command_success(stop_result, "strategy stop")
        stopped = True
        await _wait_for_no_orders(client, config)
        _, positions_after = await _account_state(client, config)
        candidate = build_transition_config(
            instance_backup, mappings, positions_after, set(gate.values()), True
        )
        await _validate(client, candidate)

        await client.controllers.create_or_update_controller_config(
            config.controller_config_name, candidate
        )
        updated_saved = True
        await client.controllers.update_bot_controller_config(
            config.bot_name, instance_file, candidate
        )
        updated_instance = True
        start_result = await client.bot_orchestration.start_bot(
            config.bot_name, async_backend=False
        )
        _require_command_success(start_result, "strategy restart")
        stopped = False
    except Exception as error:
        rollback_errors = []
        if updated_saved:
            try:
                await client.controllers.create_or_update_controller_config(
                    config.controller_config_name, saved_backup
                )
            except Exception as rollback_error:
                rollback_errors.append(f"saved_config:{type(rollback_error).__name__}")
        if updated_instance:
            try:
                await client.controllers.update_bot_controller_config(
                    config.bot_name, instance_file, instance_backup
                )
            except Exception as rollback_error:
                rollback_errors.append(f"instance_config:{type(rollback_error).__name__}")
        if stopped:
            try:
                rollback_start = await client.bot_orchestration.start_bot(
                    config.bot_name, async_backend=False
                )
                _require_command_success(rollback_start, "rollback restart")
            except Exception as rollback_error:
                rollback_errors.append(f"restart:{type(rollback_error).__name__}")
        rollback = "complete" if not rollback_errors else "incomplete:" + ",".join(rollback_errors)
        return (
            "ROLLOVER_DECISION: BLOCKED\n"
            "venue: gate_io_perpetual (fixed)\n"
            f"reason: safe rollover failed ({type(error).__name__}: {error})\n"
            f"rollback: {rollback}\n"
            "action: inspect the bot and Gate positions; do not deploy a second instance"
        )

    return "\n".join(
        [
            "ROLLOVER_DECISION: RESTARTED",
            "venue: gate_io_perpetual (fixed)",
            f"bot: {config.bot_name}",
            "container_reused: true",
            "orders_cancelled_before_restart: true",
            f"positions_preserved: {len(positions_after)}",
            f"exit_only_positions: {len(candidate['exit_only_mappings'])}",
            f"mapping_coverage: {coverage:.1%}",
            f"mapping_version: {candidate['execution_mapping_version']}",
            f"state_continuity_token: {candidate['state_continuity_token']}",
            "action: verify controller state_continuity.status is ROLLOVER_RECOVERED or RESUMED",
        ]
    )


async def run(config: Config, context: Any) -> str:
    """Dispatch the requested deterministic universe-management operation."""
    from config_manager import get_client

    chat_id = getattr(context, "_chat_id", None)
    client = await get_client(chat_id, context=context)
    if not client:
        return "DECISION: BLOCKED\nreason: Hummingbot API server is unavailable"
    if config.operation == "preflight":
        return await _preflight(client, config)
    if config.operation == "audit":
        return await _audit(client, config)
    return await _rollover(client, config)

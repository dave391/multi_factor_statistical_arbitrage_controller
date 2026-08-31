import json
import time
from dataclasses import replace
from decimal import Decimal
from typing import Dict, List, Literal, Optional

import pandas as pd
from pydantic import BaseModel, Field, field_validator, model_validator

from .binance_feed import BinancePublicDataFeed, last_closed_hour
from .execution import (
    LIMIT_EXECUTION,
    MARKET_EXECUTION,
    build_delta_plan,
    capital_allocation_nav,
    execution_mode,
    hard_exit_symbols,
    select_balanced_tranche,
    should_reprice_limit,
)
from .mapping_manifest import (
    canonical_mappings,
    execution_mapping_hash,
    validate_mapping_transition,
)
from .models import DeltaOrder, SleeveSpec
from .portfolio import (
    aggregate_sleeves,
    apply_portfolio_limits,
    build_sleeve_target,
    multi_factor_alpha_score,
    rebalance_due,
)
from .signal_engine import MultiFactorSignalEngine, SignalEngineConfig
from .state_store import MultiFactorStateStore
from hummingbot.core.data_type.common import MarketDict, OrderType, PositionAction, PositionMode, PriceType, TradeType
from hummingbot.core.utils.async_utils import safe_ensure_future
from hummingbot.strategy_v2.controllers import ControllerBase, ControllerConfigBase
from hummingbot.strategy_v2.executors.order_executor.data_types import ExecutionStrategy, OrderExecutorConfig
from hummingbot.strategy_v2.models.executor_actions import CreateExecutorAction, ExecutorAction, StopExecutorAction


class SymbolMapping(BaseModel):
    canonical_base: str
    signal_symbol: str
    execution_trading_pair: str
    contract_multiplier: Decimal
    price_scale: Decimal = Decimal("1")

    @field_validator("canonical_base", "signal_symbol", "execution_trading_pair")
    @classmethod
    def uppercase_symbols(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("contract_multiplier", "price_scale")
    @classmethod
    def positive_multiplier(cls, value: Decimal) -> Decimal:
        if value <= 0:
            raise ValueError("contract_multiplier must be positive")
        return value


class SleeveConfig(BaseModel):
    name: str
    n_per_side: int
    band: float
    rebalance_hours: int
    rebalance_offset_hours: int = 0

    def to_spec(self) -> SleeveSpec:
        return SleeveSpec(**self.model_dump())


def _default_sleeves() -> List[SleeveConfig]:
    return [
        SleeveConfig(name="A", n_per_side=8, band=2.5, rebalance_hours=12),
        SleeveConfig(name="B", n_per_side=12, band=2.5, rebalance_hours=12),
        SleeveConfig(name="C", n_per_side=8, band=2.0, rebalance_hours=24),
        SleeveConfig(name="D", n_per_side=12, band=2.0, rebalance_hours=24),
    ]


class MultiFactorStatisticalArbitrageControllerConfig(ControllerConfigBase):
    controller_type: str = "generic"
    controller_name: str = "multi_factor_statistical_arbitrage.controller"

    execution_connector: str = Field(min_length=1)
    execution_mapping_version: str = Field(min_length=1)
    execution_mapping_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    quote_asset: str = "USDT"
    capital_mode: Literal["fixed", "account_nav"] = Field(
        default="fixed",
        description=(
            "Capital sizing mode. 'fixed' uses the smaller of account NAV and "
            "total_amount_quote. 'account_nav' compounds on the full account NAV and "
            "requires an account dedicated exclusively to this strategy."
        ),
        json_schema_extra={
            "prompt": "Capital mode (fixed or account_nav; account_nav requires a dedicated account): ",
            "prompt_on_new": True,
            "is_updatable": False,
        },
    )
    symbol_mappings: List[SymbolMapping] = Field(default_factory=list)
    # Mappings removed from the active execution universe remain subscribed
    # until any legacy position is flat. They can only generate reductions.
    exit_only_mappings: List[SymbolMapping] = Field(default_factory=list)
    # Empty means the complete contemporaneous Binance USDT perpetual universe.
    # This remains intentionally independent from the execution mappings.
    research_symbols: List[str] = Field(default_factory=list)
    research_universe_version: str = "binance-usdt-perpetual-v1"
    # Condor deployments start with an empty bot-local filesystem. The
    # controller builds and persists its own Binance cache before emitting a
    # signal; no host-side bootstrap command or shared SQLite volume is needed.
    dry_run: bool = True
    leverage: int = 1
    position_mode: PositionMode = PositionMode.HEDGE
    configure_position_mode: bool = True
    configure_leverage: bool = True

    pca_window_hours: int = 960
    pca_refit_hours: int = 24
    pca_factors: int = 5
    winsor_quantile: float = 0.01
    funding_window_hours: int = 72
    min_history_hours: int = 2160
    min_dollar_volume_usd: float = 5_000_000
    min_universe: int = 30
    half_life_min_hours: float = 2.0
    half_life_max_hours: float = 120.0
    beta_window_hours: int = 480
    beta_min_observations: int = 160

    gross: float = 1.0
    beta_max_leg_ratio: float = 2.0
    score_cap_multiple: float = 2.0
    sleeves: List[SleeveConfig] = Field(default_factory=_default_sleeves)

    drawdown_derisk_pct: float = 8.0
    drawdown_derisk_factor: float = 0.5
    max_symbol_weight_pct: float = 10.0
    max_gross_pct: float = 100.0
    min_free_collateral_pct: float = 30.0
    max_order_notional_usd: float = 100.0
    kill_switch_drawdown_pct: float = 15.0
    max_signal_age_seconds: int = 120
    limit_refresh_seconds: int = 2
    limit_reprice_threshold_bps: float = 0.5
    limit_price_offset_bps: float = 0.0
    opening_execution_strategy: ExecutionStrategy = ExecutionStrategy.LIMIT
    opening_execution_deadline_seconds: int = 60
    opening_market_fallback: bool = True
    max_market_fallback_attempts: int = 3
    max_pair_imbalance_notional_usd: float = 5.0
    execution_book_staleness_seconds: int = 10
    reset_kill_switch: bool = False

    state_db_path: str = "data/multi_factor_statistical_arbitrage_state.sqlite"
    # Condor advances this token during a controlled same-container rollover.
    # The controller refuses to act if SQLite does not contain either this token
    # or the explicitly expected previous generation.
    state_continuity_token: str = Field(default="mfsa-state-bootstrap-v1", min_length=1)
    expected_previous_state_continuity_token: str = ""
    data_request_timeout_seconds: float = 20.0
    data_request_concurrency: int = 8

    @field_validator("research_symbols")
    @classmethod
    def uppercase_research_symbols(cls, values: List[str]) -> List[str]:
        return [value.strip().upper() for value in values]

    @model_validator(mode="after")
    def validate_strategy_parameters(self):
        fixed = {
            "pca_window_hours": 960, "pca_refit_hours": 24, "pca_factors": 5,
            "winsor_quantile": 0.01, "funding_window_hours": 72,
            "half_life_min_hours": 2.0, "half_life_max_hours": 120.0,
            "beta_window_hours": 480, "beta_min_observations": 160,
            "gross": 1.0, "beta_max_leg_ratio": 2.0, "score_cap_multiple": 2.0,
            "drawdown_derisk_pct": 8.0, "drawdown_derisk_factor": 0.5,
            "max_signal_age_seconds": 120, "limit_refresh_seconds": 2,
            "opening_execution_deadline_seconds": 60, "opening_market_fallback": True,
        }
        for name, expected in fixed.items():
            if getattr(self, name) != expected:
                raise ValueError(f"Multi-Factor Statistical Arbitrage preset requires {name}={expected}")
        expected_sleeves = [("A", 8, 2.5, 12), ("B", 12, 2.5, 12), ("C", 8, 2.0, 24), ("D", 12, 2.0, 24)]
        actual_sleeves = [(s.name, s.n_per_side, s.band, s.rebalance_hours) for s in self.sleeves]
        if actual_sleeves != expected_sleeves:
            raise ValueError("Multi-Factor Statistical Arbitrage preset requires the exact A/B/C/D sleeve definitions")
        if self.min_history_hours < 2160:
            raise ValueError("Multi-Factor Statistical Arbitrage requires at least 2,160 hours of history")
        if self.total_amount_quote <= 0:
            raise ValueError("total_amount_quote must be positive")
        if self.leverage != 1:
            raise ValueError("Multi-Factor Statistical Arbitrage deployment leverage is fixed at 1")
        if any(sleeve.rebalance_hours not in {12, 24} for sleeve in self.sleeves):
            raise ValueError("The submitted Multi-Factor Statistical Arbitrage sleeves must rebalance every 12 or 24 hours")
        if self.limit_refresh_seconds <= 0:
            raise ValueError("Limit refresh must be positive")
        if self.max_market_fallback_attempts <= 0:
            raise ValueError("max_market_fallback_attempts must be positive")
        if self.max_pair_imbalance_notional_usd < 0:
            raise ValueError("max_pair_imbalance_notional_usd must be non-negative")
        if self.execution_book_staleness_seconds <= 0:
            raise ValueError("execution_book_staleness_seconds must be positive")
        if self.limit_reprice_threshold_bps < 0 or self.limit_price_offset_bps < 0:
            raise ValueError("Limit repricing threshold and price offset cannot be negative")
        if not 0 < self.opening_execution_deadline_seconds <= self.max_signal_age_seconds:
            raise ValueError("Opening execution deadline must be positive and no greater than max signal age")
        all_mappings = [*self.symbol_mappings, *self.exit_only_mappings]
        signal_symbols = [mapping.signal_symbol for mapping in all_mappings]
        execution_pairs = [mapping.execution_trading_pair for mapping in all_mappings]
        if len(signal_symbols) != len(set(signal_symbols)) or len(execution_pairs) != len(set(execution_pairs)):
            raise ValueError("Active and exit-only mappings must be one-to-one and disjoint")
        computed_mapping_hash = execution_mapping_hash(self.symbol_mappings)
        if self.execution_mapping_hash != computed_mapping_hash:
            raise ValueError(
                "execution_mapping_hash does not match the canonical symbol_mappings content"
            )
        if not self.execution_mapping_version.endswith(computed_mapping_hash[:12]):
            raise ValueError("execution_mapping_version must end with the first 12 mapping-hash characters")
        if self.opening_execution_strategy not in {ExecutionStrategy.LIMIT, ExecutionStrategy.LIMIT_MAKER}:
            raise ValueError("opening_execution_strategy must be LIMIT or LIMIT_MAKER")
        return self

    def update_markets(self, markets: MarketDict) -> MarketDict:
        for mapping in [*self.symbol_mappings, *self.exit_only_mappings]:
            markets = markets.add_or_update(self.execution_connector, mapping.execution_trading_pair)
        return markets


class MultiFactorStatisticalArbitrageController(ControllerBase):
    """Binance-researched statistical arbitrage executed on Gate.io perpetuals."""

    def __init__(self, config: MultiFactorStatisticalArbitrageControllerConfig, *args, **kwargs):
        super().__init__(config, *args, **kwargs)
        self.config = config
        self.store = MultiFactorStateStore(config.state_db_path)
        self._state_continuity = self.store.advance_continuity_token(
            current_token=config.state_continuity_token,
            expected_previous_token=config.expected_previous_state_continuity_token,
        )
        mapping_manifest = {
            "version": config.execution_mapping_version,
            "hash": config.execution_mapping_hash,
            "connector": config.execution_connector,
            "mappings": canonical_mappings(config.symbol_mappings),
            "exit_only_mappings": canonical_mappings(config.exit_only_mappings),
        }
        stored_mapping_manifest = self.store.get_json("execution_mapping_manifest", {})
        if validate_mapping_transition(stored_mapping_manifest, mapping_manifest):
            self.store.log_event(
                event_ts=int(time.time()),
                event_type="EXECUTION_MAPPING_CHANGED",
                payload={
                    "schema_version": 1,
                    "severity": "info",
                    "message": "A new versioned execution-mapping snapshot was loaded at startup.",
                    "previous_version": stored_mapping_manifest.get("version"),
                    "current_version": config.execution_mapping_version,
                    "current_hash": config.execution_mapping_hash,
                },
            )
        self.store.set_json("execution_mapping_manifest", mapping_manifest)
        if config.capital_mode == "account_nav":
            self.store.log_event(
                event_ts=int(time.time()),
                event_type="ACCOUNT_NAV_CAPITAL_MODE_WARNING",
                payload={
                    "schema_version": 1,
                    "severity": "warning",
                    "message": (
                        "Full account NAV sizing is enabled. This mode compounds gains and losses "
                        "and requires an account dedicated exclusively to this strategy."
                    ),
                    "required_action": (
                        "Do not run other strategies, manual positions, deposits, or withdrawals "
                        "on this account while account_nav mode is active."
                    ),
                },
            )
        self.feed = BinancePublicDataFeed(
            store=self.store,
            request_timeout=config.data_request_timeout_seconds,
            concurrency=config.data_request_concurrency,
        )
        self.signal_engine = MultiFactorSignalEngine(
            SignalEngineConfig(
                pca_window_hours=config.pca_window_hours,
                pca_refit_hours=config.pca_refit_hours,
                pca_factors=config.pca_factors,
                winsor_quantile=config.winsor_quantile,
                half_life_min_hours=config.half_life_min_hours,
                half_life_max_hours=config.half_life_max_hours,
                beta_window_hours=config.beta_window_hours,
                beta_min_observations=config.beta_min_observations,
                funding_window_hours=config.funding_window_hours,
                min_universe=config.min_universe,
            )
        )
        self.sleeve_specs = {sleeve.name: sleeve.to_spec() for sleeve in config.sleeves}
        self.sleeve_states = {name: self.store.load_sleeve(name) for name in self.sleeve_specs}
        self._target_weights: Dict[str, float] = self.store.get_json("target_weights", {})
        stored_decision_mids = self.store.get_json("decision_mid_prices", {})
        self._decision_mid_prices: Dict[str, float] = (
            stored_decision_mids if isinstance(stored_decision_mids, dict) else {}
        )
        stored_quotes = self.store.get_json("last_valid_execution_quotes", {})
        self._last_valid_execution_quotes: Dict[str, dict] = (
            stored_quotes if isinstance(stored_quotes, dict) else {}
        )
        self._exit_only_symbols = {mapping.signal_symbol for mapping in config.exit_only_mappings}
        self._hard_exit_symbols: set[str] = set(self._exit_only_symbols)
        self._execution_coverage: Dict[str, int | str] = {}
        stored_research_eligible = self.store.get_json("research_eligible_symbols", [])
        self._research_eligible_symbols: set[str] = set(stored_research_eligible)
        self._pending_orders: List[DeltaOrder] = []
        self._last_status = "INITIALIZING"
        self._latest_close_ts: Optional[int] = None
        self._latest_snapshot = None
        stored_market_attempts = self.store.get_json("market_fallback_attempts", {})
        self._market_fallback_attempts: Dict[str, int] = (
            stored_market_attempts if isinstance(stored_market_attempts, dict) else {}
        )
        stored_fill_progress = self.store.get_json("executor_fill_progress", {})
        self._executor_fill_progress: Dict[str, float] = (
            stored_fill_progress if isinstance(stored_fill_progress, dict) else {}
        )
        self._kill_switch_latched: bool = bool(self.store.get_json("kill_switch_latched", False))
        if config.reset_kill_switch:
            self._kill_switch_latched = False
            self.store.set_json("kill_switch_latched", False)
        self._last_completed_close_ts: Optional[int] = self.store.get_json("last_processed_close_ts")
        self._last_attempted_close_ts: Optional[int] = None
        self._last_attempt_wall_ts: float = 0.0
        self._last_status_signature: Optional[str] = None
        self._last_economic_snapshot_signature: Optional[str] = None
        self.processed_data = {}

        connector = self.market_data_provider.get_connector(config.execution_connector)
        requested_order_type = (
            OrderType.LIMIT
            if config.opening_execution_strategy is ExecutionStrategy.LIMIT
            else OrderType.LIMIT_MAKER
        )
        if requested_order_type not in connector.supported_order_types():
            raise ValueError(
                f"{config.execution_connector} does not support "
                f"{config.opening_execution_strategy.value} opening orders"
            )
        if not config.dry_run:
            if config.configure_position_mode:
                connector.set_position_mode(config.position_mode)
            if config.configure_leverage:
                for mapping in [*config.symbol_mappings, *config.exit_only_mappings]:
                    connector.set_leverage(mapping.execution_trading_pair, config.leverage)

    async def update_processed_data(self):
        now = self.market_data_provider.time()
        close_ts = last_closed_hour(now)
        self._latest_close_ts = close_ts
        self._pending_orders = []
        self._record_executor_telemetry(now)

        if not self._state_continuity["verified"]:
            self._set_status(
                "STATE_CONTINUITY_FAILED",
                continuity_status=self._state_continuity["status"],
                expected_previous_token=self._state_continuity["expected_previous_token"],
                observed_token=self._state_continuity["stored_token"],
                required_action=(
                    "Restore the previous SQLite state database or perform an explicit account-recovery procedure. "
                    "The controller will not create, modify, or close positions automatically."
                ),
            )
            return

        if close_ts == self._last_completed_close_ts:
            self._refresh_execution_plan(now)
            return
        if close_ts == self._last_attempted_close_ts and now - self._last_attempt_wall_ts < 10:
            self._set_status("WAIT_DATA_RETRY")
            return
        self._last_attempted_close_ts = close_ts
        self._last_attempt_wall_ts = now

        # Mapping transitions are reconciled before research work. A Binance
        # outage or incomplete cache must never prevent a retired contract from
        # producing a reduce-only close plan.
        self._prepare_exit_only_plan()

        if not self.config.symbol_mappings:
            self._set_status("NO_SYMBOL_MAPPINGS")
            return

        try:
            symbols = await self._research_symbols()

            # Once bootstrapped, each live cycle downloads only data newer than
            # each symbol's persisted watermark. This update must precede the
            # completeness check so the newly closed bar can become eligible.
            update_errors = await self.feed.update(
                symbols,
                close_ts,
                self.config.min_history_hours + 48,
                update_funding=(close_ts % (8 * 3600) == 0),
            )
            history_start_ts = close_ts - self.config.min_history_hours * 3600
            missing_history = self.store.symbols_missing_candle_history(
                symbols, history_start_ts, close_ts, self.config.min_history_hours + 1
            )
            available_symbols = sorted(set(symbols) - set(missing_history))
            if len(available_symbols) < self.config.min_universe:
                self._set_status(
                    "RESEARCH_CACHE_WARMING",
                    universe_version=self.config.research_universe_version,
                    configured_symbols=len(symbols),
                    symbols_with_complete_history=len(available_symbols),
                    symbols_missing_history=len(missing_history),
                    update_failures=len(update_errors),
                    required_action="Wait for the autonomous Binance cache warm-up; no manual command is required.",
                )
                return
        except Exception as error:
            self._set_status(
                "RESEARCH_DATA_UPDATE_FAILED",
                error_type=type(error).__name__,
                error=str(error),
                required_action="Check Binance public API connectivity and the research cache.",
            )
            return

        start_ts = close_ts - (self.config.min_history_hours + 24) * 3600
        closes, quote_volumes = self.store.load_candle_matrices(available_symbols, start_ts, close_ts)
        eligible = self._research_universe(closes, quote_volumes, close_ts)
        self._research_eligible_symbols = set(eligible)
        self.store.set_json("research_eligible_symbols", sorted(self._research_eligible_symbols))
        if len(eligible) < self.config.min_universe:
            # The minimum-universe gate is exclusively a Binance research
            # decision. Venue coverage is inspected only afterward so existing
            # positions can still be reduced safely.
            executable, prices = self._execution_executable_universe(eligible, record_coverage=True)
            self._record_execution_coverage_context(symbols, eligible)
            self._hard_exit_symbols = self._exit_only_symbols | hard_exit_symbols(
                self._actual_quantities(), self._research_eligible_symbols, executable
            )
            self._apply_hard_exits(self._hard_exit_symbols)
            self._queue_hard_exit_plan(prices)
            self._set_status(
                "INSUFFICIENT_RESEARCH_UNIVERSE",
                eligible=len(eligible),
                hard_exit_symbols=sorted(self._hard_exit_symbols),
            )
            self._mark_close_completed(close_ts)
            return

        # The signal engine receives the complete eligible Binance universe.
        # Venue availability is applied afterward only to portfolio formation
        # and execution.
        executable, prices = self._execution_executable_universe(eligible, record_coverage=True)
        self._record_execution_coverage_context(symbols, eligible)
        self._hard_exit_symbols = self._exit_only_symbols | hard_exit_symbols(
            self._actual_quantities(), self._research_eligible_symbols, executable
        )
        self._apply_hard_exits(self._hard_exit_symbols)

        # Fit and funding-rank on the wide Binance research universe.  Venue
        # eligibility is applied only when each sleeve selects tradable names.
        closes = closes[eligible].loc[:pd.to_datetime(close_ts, unit="s", utc=True)].dropna()
        funding = self.store.load_funding_matrix(
            eligible,
            close_ts - self.config.funding_window_hours * 3600,
            close_ts,
        )
        try:
            snapshot = self.signal_engine.calculate(closes=closes, funding_rates=funding)
        except Exception as error:
            self._queue_hard_exit_plan(prices)
            self._set_status("SIGNAL_ERROR", error=str(error))
            return
        signal_ready_ts = time.time()
        signal_age = signal_ready_ts - close_ts
        if signal_age > self.config.max_signal_age_seconds:
            self._queue_hard_exit_plan(prices)
            self._set_status("SKIP_STALE_SIGNAL", signal_age_seconds=signal_age)
            self._mark_close_completed(close_ts)
            return
        self._latest_snapshot = snapshot

        rebalanced_sleeves = []
        beta_fallback_sleeves = []
        for name, spec in self.sleeve_specs.items():
            state = self.sleeve_states[name]
            if rebalance_due(spec, close_ts, state.last_rebalance_close_ts):
                rebalanced_sleeves.append(name)
                score = multi_factor_alpha_score(snapshot.s_orth, snapshot.half_life, spec.rebalance_hours)
                build_sleeve_target(
                    spec=spec,
                    state=state,
                    score=score,
                    beta=snapshot.beta,
                    executable_symbols=executable,
                    gross=self.config.gross,
                    score_cap_multiple=self.config.score_cap_multiple,
                    beta_max_leg_ratio=self.config.beta_max_leg_ratio,
                )
                if state.theoretical_weights_by_symbol and not state.beta_neutralization_applied:
                    beta_fallback_sleeves.append(name)
                state.last_rebalance_close_ts = close_ts
                state.last_half_life_by_symbol = {
                    symbol: float(snapshot.half_life[symbol])
                    for symbol in state.theoretical_weights_by_symbol
                    if pd.notna(snapshot.half_life.get(symbol))
                }
                self.store.save_sleeve(state)

        if snapshot.funding_fallback:
            self.store.log_event(
                event_ts=int(signal_ready_ts),
                close_ts=close_ts,
                event_type="FUNDING_ORTHOGONALIZATION_FALLBACK",
                payload={
                    "schema_version": 1,
                    "severity": "warning",
                    "message": "Funding cross-section was unavailable; raw OU scores were retained for this close.",
                },
            )
        if beta_fallback_sleeves:
            self.store.log_event(
                event_ts=int(signal_ready_ts),
                close_ts=close_ts,
                event_type="BETA_NEUTRALIZATION_FALLBACK",
                payload={
                    "schema_version": 1,
                    "severity": "warning",
                    "message": "Dollar-neutral sleeve weights were retained because beta balancing was unavailable.",
                    "sleeves": beta_fallback_sleeves,
                },
            )

        nav, available = self._account_nav()
        peak_nav = max(float(self.store.get_json("peak_nav", nav)), nav)
        self.store.set_json("peak_nav", peak_nav)
        drawdown = 0.0 if peak_nav <= 0 else max(0.0, (peak_nav - nav) / peak_nav)
        exposure_multiplier = (
            self.config.drawdown_derisk_factor
            if drawdown > self.config.drawdown_derisk_pct / 100
            else 1.0
        )
        target = aggregate_sleeves(self.sleeve_states.values())
        # Positions which lose research or execution eligibility are exits, not
        # ordinary ranking changes.  Omitting their target makes their target 0.
        target = {symbol: weight for symbol, weight in target.items() if symbol not in self._hard_exit_symbols}
        target = apply_portfolio_limits(
            target,
            max_symbol_weight=self.config.max_symbol_weight_pct / 100,
            max_gross=self.config.max_gross_pct / 100,
            exposure_multiplier=exposure_multiplier,
        )
        if self.config.manual_kill_switch or drawdown >= self.config.kill_switch_drawdown_pct / 100:
            self._latch_kill_switch()
        if self._kill_switch_latched:
            target = {}
            self._last_status = "KILL_SWITCH_LATCHED"
        elif nav > 0 and available / nav < self.config.min_free_collateral_pct / 100:
            # A zero target is conservative and guarantees that this branch only reduces exposure.
            target = {}
            self._last_status = "LOW_FREE_COLLATERAL"
        else:
            self._last_status = "DRY_RUN_READY" if self.config.dry_run else "LIVE_READY"

        self._target_weights = target
        self.store.set_json("target_weights", target)
        allocation_nav = self._allocation_nav(nav)
        plan_symbols = sorted(set(target) | set(self._actual_quantities()))
        _, plan_prices = self._execution_executable_universe(plan_symbols)
        plan_prices = self._close_reference_prices(plan_symbols, plan_prices)
        self._pending_orders = self._build_execution_plan(target, plan_prices, allocation_nav)
        self._decision_mid_prices = {symbol: float(price) for symbol, price in plan_prices.items()}
        self.store.set_json("decision_mid_prices", self._decision_mid_prices)
        target_ready_ts = time.time()
        self._mark_close_completed(close_ts)
        self.store.log_event(
            event_ts=int(target_ready_ts),
            close_ts=close_ts,
            event_type="TARGET_READY",
            payload={
                "bar_close_ts": close_ts,
                "bar_close_utc": self._utc_iso(close_ts),
                "signal_ready_ts": signal_ready_ts,
                "signal_ready_utc": self._utc_iso(signal_ready_ts),
                "target_ready_ts": target_ready_ts,
                "target_ready_utc": self._utc_iso(target_ready_ts),
                "schema_version": 1,
                "severity": "info",
                "message": "Hourly signal and execution plan are ready.",
                "mode": "dry_run" if self.config.dry_run else "live",
                "execution_connector": self.config.execution_connector,
                "execution_mapping_version": self.config.execution_mapping_version,
                "execution_mapping_hash": self.config.execution_mapping_hash,
                "signal_age_seconds": target_ready_ts - close_ts,
                "funding_fallback": snapshot.funding_fallback,
                "funding_gamma": snapshot.funding_gamma,
                "rebalanced_sleeves": rebalanced_sleeves,
                "beta_fallback_sleeves": beta_fallback_sleeves,
                "nav": nav,
                "allocation_nav": allocation_nav,
                "capital_mode": self.config.capital_mode,
                "peak_nav": peak_nav,
                "drawdown": drawdown,
                "target_weights": target,
                "signals": self._signal_telemetry(snapshot, target),
                "venue_basis": self._venue_basis(closes, prices),
                "hard_exit_symbols": sorted(self._hard_exit_symbols),
                "orders": [order.__dict__ for order in self._pending_orders],
                "summary": self._target_summary(target, self._pending_orders, eligible, executable),
                "execution_coverage": self._execution_coverage,
            },
        )
        self.processed_data = {
            "status": self._last_status,
            "close_ts": close_ts,
            "universe_size": len(eligible),
            "executable_universe_size": len(executable),
            "target_count": len(target),
            "planned_orders": len(self._pending_orders),
            "nav": nav,
            "allocation_nav": allocation_nav,
            "capital_mode": self.config.capital_mode,
            "drawdown": drawdown,
            "funding_fallback": snapshot.funding_fallback,
            "execution_coverage": self._execution_coverage,
        }

    def determine_executor_actions(self) -> List[ExecutorAction]:
        if self.config.dry_run:
            return []
        if not self._state_continuity["verified"]:
            self._set_status("STATE_CONTINUITY_FAILED")
            return []
        if self._has_unknown_position():
            self._set_status("UNKNOWN_POSITION")
            return []

        now = self.market_data_provider.time()
        connector = self.market_data_provider.get_connector(self.config.execution_connector)
        limits_to_refresh = [
            executor
            for executor in self.executors_info
            if executor.is_active
            and executor.connector_name == self.config.execution_connector
            and executor.config.execution_strategy is self.config.opening_execution_strategy
            and self._limit_needs_refresh(executor, connector, now)
        ]
        stop_actions: List[ExecutorAction] = [
            # Repricing cancels the unfilled remainder only.  Any already
            # filled derivative position must remain reconciled by this
            # controller, never be implicitly closed by the executor.
            StopExecutorAction(controller_id=self.config.id, executor_id=executor.id, keep_position=True)
            for executor in limits_to_refresh
        ]
        active_pairs = {
            executor.trading_pair
            for executor in self.executors_info
            if executor.is_active and executor.connector_name == self.config.execution_connector
        }
        orders = [order for order in self._pending_orders if order.trading_pair not in active_pairs]
        actions: List[ExecutorAction] = list(stop_actions)
        current_net_notional = self._current_net_notional()
        tranche = self._balanced_order_tranche(orders)
        # After a one-sided partial fill, the remaining hedge may be the only
        # opening delta left. Submit that hedge as soon as the portfolio exceeds
        # the same small imbalance tolerance used to pair opening tranches.
        materially_unbalanced = abs(current_net_notional) > self.config.max_pair_imbalance_notional_usd
        if not tranche and materially_unbalanced:
            hedges = [order for order in orders if current_net_notional * order.delta_quantity < 0]
            tranche = hedges[:1]
        orders = tranche
        for order in orders:
            attempt_key = f"{self._latest_close_ts}:{order.trading_pair}"
            hedges_excess = current_net_notional * order.delta_quantity < 0
            force_aggressive = order.execution_reason.startswith("HARD_EXIT")
            mode = MARKET_EXECUTION if force_aggressive else execution_mode(
                signal_age_seconds=now - (self._latest_close_ts or 0),
                opening_deadline_seconds=self.config.opening_execution_deadline_seconds,
                is_reduction=order.reduce_only,
                allow_opening_market_fallback=self.config.opening_market_fallback,
            )
            if mode not in {LIMIT_EXECUTION, MARKET_EXECUTION}:
                continue
            if not order.reduce_only and materially_unbalanced and not hedges_excess:
                self._set_status(
                    "OPENINGS_PAUSED_FOR_HEDGE",
                    net_notional_quote=current_net_notional,
                    imbalance_tolerance_quote=self.config.max_pair_imbalance_notional_usd,
                    required_action="No operator action is required; the controller is prioritizing the hedge leg.",
                )
                continue
            if (
                mode == MARKET_EXECUTION
                and not force_aggressive
                and self._market_fallback_attempts.get(attempt_key, 0) >= self.config.max_market_fallback_attempts
            ):
                continue
            side = TradeType.BUY if order.delta_quantity > 0 else TradeType.SELL
            amount = connector.quantize_order_amount(order.trading_pair, Decimal(str(abs(order.delta_quantity))))
            if amount <= 0:
                continue
            price = None
            strategy = ExecutionStrategy.MARKET
            if mode == LIMIT_EXECUTION:
                price = self._limit_price(connector, order.trading_pair, side)
                if price <= 0:
                    continue
                strategy = self.config.opening_execution_strategy
            config = OrderExecutorConfig(
                timestamp=self.market_data_provider.time(),
                connector_name=self.config.execution_connector,
                trading_pair=order.trading_pair,
                side=side,
                amount=amount,
                price=price,
                position_action=PositionAction.CLOSE if order.reduce_only else PositionAction.OPEN,
                execution_strategy=strategy,
                leverage=self.config.leverage,
                level_id=f"mfsa:{self._latest_close_ts}:{order.symbol}",
            )
            actions.append(CreateExecutorAction(controller_id=self.config.id, executor_config=config))
            if mode == MARKET_EXECUTION:
                self._market_fallback_attempts[attempt_key] = self._market_fallback_attempts.get(attempt_key, 0) + 1
                self.store.log_event(
                    event_ts=int(now), close_ts=self._latest_close_ts, event_type="AGGRESSIVE_FALLBACK",
                    payload={
                        "schema_version": 1,
                        "severity": "warning",
                        "message": "Residual delta is using market execution after the limit-order deadline.",
                        "symbol": order.symbol,
                        "trading_pair": order.trading_pair,
                        "reason": "PARTIAL_FILL_HEDGE" if hedges_excess else order.execution_reason,
                        "reduce_only": order.reduce_only,
                        "attempt": self._market_fallback_attempts[attempt_key],
                    },
                )
        if actions:
            self._market_fallback_attempts = {
                key: value
                for key, value in self._market_fallback_attempts.items()
                if key.startswith(f"{self._latest_close_ts}:")
            }
            self.store.set_json("market_fallback_attempts", self._market_fallback_attempts)
            self.store.log_event(
                event_ts=int(time.time()),
                close_ts=self._latest_close_ts,
                event_type="ORDERS_SUBMITTED",
                payload={
                    "schema_version": 1,
                    "severity": "info",
                    "message": "Execution actions were sent to Hummingbot executors.",
                    "first_order_ts": time.time(),
                    "create_actions": len(actions) - len(stop_actions),
                    "cancel_actions": len(stop_actions),
                    "execution_connector": self.config.execution_connector,
                },
            )
        return actions

    def _research_universe(self, closes: pd.DataFrame, quote_volumes: pd.DataFrame, close_ts: int) -> List[str]:
        if closes.empty:
            return []
        required_fit_rows = self.config.pca_window_hours + 1
        eligible = []
        cutoff = pd.to_datetime(close_ts, unit="s", utc=True)
        history_cutoff = cutoff - pd.Timedelta(hours=self.config.min_history_hours)
        expected_fit_index = pd.date_range(end=cutoff, periods=required_fit_rows, freq="1h")
        for symbol in closes.columns:
            valid_prices = closes[symbol].dropna()
            if valid_prices.empty or valid_prices.index[0] > history_cutoff:
                continue
            if closes[symbol].reindex(expected_fit_index).isna().any():
                continue
            daily_volume = quote_volumes[symbol].loc[:cutoff].resample("1D").sum(min_count=20).tail(30)
            if len(daily_volume.dropna()) < 25 or float(daily_volume.median()) < self.config.min_dollar_volume_usd:
                continue
            eligible.append(symbol)
        return sorted(eligible)

    async def _research_symbols(self) -> List[str]:
        """Resolve and persist a versioned point-in-time research manifest."""
        configured = sorted(set(self.config.research_symbols))
        if configured:
            return configured
        manifest = self.store.get_json("research_universe_manifest", {})
        if manifest.get("version") == self.config.research_universe_version:
            symbols = manifest.get("symbols", [])
            if symbols:
                return sorted(set(symbols))
        symbols = sorted(await self.feed.trading_usdt_perpetual_symbols())
        self.store.set_json(
            "research_universe_manifest",
            {"version": self.config.research_universe_version, "symbols": symbols, "created_ts": int(time.time())},
        )
        return symbols

    def _execution_executable_universe(
        self, symbols: List[str], record_coverage: bool = False
    ) -> tuple[set[str], Dict[str, float]]:
        connector = self.market_data_provider.get_connector(self.config.execution_connector)
        active_by_symbol = {mapping.signal_symbol: mapping for mapping in self.config.symbol_mappings}
        by_symbol = {
            mapping.signal_symbol: mapping
            for mapping in [*self.config.symbol_mappings, *self.config.exit_only_mappings]
        }
        configured_pairs = {mapping.execution_trading_pair for mapping in self.config.symbol_mappings}
        trading_rule_pairs = configured_pairs & set(connector.trading_rules)
        executable = set()
        prices = {}
        for symbol in symbols:
            mapping = by_symbol.get(symbol)
            if mapping is None:
                continue
            pair = mapping.execution_trading_pair
            try:
                if pair not in connector.trading_rules:
                    continue
                quote = self._read_fresh_execution_quote(connector, pair)
                if quote is None:
                    continue
            except Exception:
                continue
            if symbol in active_by_symbol:
                executable.add(symbol)
            prices[symbol] = quote
        if prices:
            self.store.set_json("last_valid_execution_quotes", self._last_valid_execution_quotes)
        if record_coverage:
            self._execution_coverage = {
                "configured_execution_mappings": len(self.config.symbol_mappings),
                "connector_trading_rules_available": len(trading_rule_pairs),
                "fresh_execution_books": len(executable),
                "executable_intersection": len(executable),
            }
        return executable, prices

    def _record_execution_coverage_context(self, research_symbols: List[str], eligible: List[str]) -> None:
        self._execution_coverage.update(
            {
                "binance_research_candidates": len(research_symbols),
                "binance_eligible": len(eligible),
                "mapping_version": self.config.execution_mapping_version,
            }
        )

    def _read_fresh_execution_quote(self, connector, trading_pair: str) -> Optional[float]:
        """Validate two-sided book and retain a timestamped quote for emergency exits."""
        bid = float(connector.get_price_by_type(trading_pair, PriceType.BestBid))
        ask = float(connector.get_price_by_type(trading_pair, PriceType.BestAsk))
        mid = float(connector.get_price_by_type(trading_pair, PriceType.MidPrice))
        if bid <= 0 or ask <= 0 or mid <= 0 or bid > ask:
            return None
        tracker = getattr(connector, "order_book_tracker", None)
        if tracker is not None and not bool(getattr(tracker, "ready", True)):
            return None
        now = self.market_data_provider.time()
        source_ts = self._fresh_book_heartbeat(tracker, trading_pair, now)
        if source_ts is None:
            return None
        symbol = next(
            (
                m.signal_symbol
                for m in [*self.config.symbol_mappings, *self.config.exit_only_mappings]
                if m.execution_trading_pair == trading_pair
            ),
            None,
        )
        if symbol is not None:
            self._last_valid_execution_quotes[symbol] = {
                "price": mid, "bid": bid, "ask": ask, "source_ts": source_ts, "observed_ts": now,
            }
        return mid

    def _fresh_book_heartbeat(self, tracker, trading_pair: str, now: float) -> Optional[float]:
        """Use OrderBookTracker's per-pair diff/snapshot heartbeat when available."""
        metrics = getattr(getattr(tracker, "metrics", None), "per_pair_metrics", {}) if tracker is not None else {}
        pair_metrics = metrics.get(trading_pair) if isinstance(metrics, dict) else None
        if pair_metrics is not None:
            heartbeat = max(
                float(getattr(pair_metrics, "last_diff_timestamp", 0) or 0),
                float(getattr(pair_metrics, "last_snapshot_timestamp", 0) or 0),
            )
            # Hummingbot's standard tracker records these fields with
            # perf_counter(). A third-party tracker may instead expose epoch
            # seconds, so detect the clock domain before calculating the age.
            if heartbeat > 1_000_000_000:
                heartbeat_age = now - heartbeat
            else:
                heartbeat_age = time.perf_counter() - heartbeat
            if heartbeat <= 0 or heartbeat_age < 0 or heartbeat_age > self.config.execution_book_staleness_seconds:
                return None
            return now - heartbeat_age
        book = getattr(tracker, "order_books", {}).get(trading_pair) if tracker is not None else None
        source_ts = self._order_book_timestamp(book)
        if source_ts is None or now - source_ts > self.config.execution_book_staleness_seconds:
            return None
        return source_ts

    @staticmethod
    def _order_book_timestamp(book) -> Optional[float]:
        if book is None:
            return None
        for attribute in ("last_update_timestamp", "last_diff_timestamp", "last_trade_timestamp"):
            value = getattr(book, attribute, None)
            if value is None:
                continue
            value = float(value)
            if value > 10_000_000_000:
                value /= 1000
            if value > 1_000_000_000:
                return value
        return None

    def _close_reference_prices(self, symbols: List[str], live_prices: Dict[str, float]) -> Dict[str, float]:
        prices = dict(live_prices)
        for symbol in symbols:
            if symbol in prices:
                continue
            cached = self._last_valid_execution_quotes.get(symbol, {})
            price = float(cached.get("price", 0) or 0)
            if price > 0:
                prices[symbol] = price
        return prices

    def _account_nav(self) -> tuple[float, float]:
        # Dry-run sizing uses the configured paper allocation. Reading an
        # authenticated dust balance here would collapse otherwise valid target
        # weights and make the generated execution plan uninformative.
        if self.config.dry_run:
            paper_nav = float(self.config.total_amount_quote)
            return paper_nav, paper_nav
        connector = self.market_data_provider.get_connector(self.config.execution_connector)
        nav = float(connector.get_balance(self.config.quote_asset))
        available = float(connector.get_available_balance(self.config.quote_asset))
        return nav, available

    def _allocation_nav(self, account_nav: float) -> float:
        """Return the NAV used to size targets under the configured capital policy."""
        return capital_allocation_nav(
            account_nav=account_nav,
            fixed_budget=float(self.config.total_amount_quote),
            capital_mode=self.config.capital_mode,
            dry_run=self.config.dry_run,
        )

    def _actual_quantities(self) -> Dict[str, float]:
        connector = self.market_data_provider.get_connector(self.config.execution_connector)
        pair_to_symbol = {
            mapping.execution_trading_pair: mapping.signal_symbol
            for mapping in [*self.config.symbol_mappings, *self.config.exit_only_mappings]
        }
        quantities = {}
        for position in connector.account_positions.values():
            symbol = pair_to_symbol.get(position.trading_pair)
            if symbol is not None:
                quantities[symbol] = quantities.get(symbol, 0.0) + float(position.amount)
        return quantities

    def _build_execution_plan(
        self, target: Dict[str, float], prices: Dict[str, float], nav: float
    ) -> List[DeltaOrder]:
        connector = self.market_data_provider.get_connector(self.config.execution_connector)
        by_symbol = {
            mapping.signal_symbol: mapping
            for mapping in [*self.config.symbol_mappings, *self.config.exit_only_mappings]
        }
        steps, minimums = {}, {}
        for symbol, mapping in by_symbol.items():
            rule = connector.trading_rules.get(mapping.execution_trading_pair)
            if rule is not None:
                steps[symbol] = float(rule.min_base_amount_increment)
                minimums[symbol] = float(max(rule.min_order_value, rule.min_notional_size))
        plan = build_delta_plan(
            target_weights=target,
            symbol_to_pair={symbol: mapping.execution_trading_pair for symbol, mapping in by_symbol.items()},
            reference_prices=prices,
            actual_quantities=self._actual_quantities(),
            nav=nav,
            contract_multipliers={symbol: float(mapping.contract_multiplier) for symbol, mapping in by_symbol.items()},
            quantity_steps=steps,
            minimum_notionals=minimums,
            max_order_notional=self.config.max_order_notional_usd,
        )
        return [
            replace(
                order,
                execution_reason="HARD_EXIT"
                if order.symbol in self._hard_exit_symbols
                else order.execution_reason,
            )
            for order in plan
        ]

    def _queue_hard_exit_plan(self, live_prices: Dict[str, float]) -> None:
        """Keep hard exits active even when a normal signal cannot be produced."""
        if not self._hard_exit_symbols:
            self._pending_orders = []
            return
        nav, _ = self._account_nav()
        actual = self._actual_quantities()
        symbols = sorted(set(actual) | self._hard_exit_symbols)
        prices = self._close_reference_prices(symbols, live_prices)
        emergency_target = {
            symbol: weight for symbol, weight in self._target_weights.items() if symbol not in self._hard_exit_symbols
        }
        plan = self._build_execution_plan(emergency_target, prices, self._allocation_nav(nav))
        self._pending_orders = [
            order for order in plan if order.symbol in self._hard_exit_symbols and order.reduce_only
        ]

    def _prepare_exit_only_plan(self) -> None:
        """Build immediate reductions for positions retained by a mapping transition."""
        actual = self._actual_quantities()
        held_exit_only = {
            symbol for symbol in self._exit_only_symbols if abs(actual.get(symbol, 0.0)) > 0
        }
        if not held_exit_only:
            return
        self._hard_exit_symbols |= held_exit_only
        _, prices = self._execution_executable_universe(sorted(held_exit_only))
        self._apply_hard_exits(held_exit_only)
        self._queue_hard_exit_plan(prices)
        missing_quotes = sorted(held_exit_only - set(prices))
        if missing_quotes:
            self.store.log_event(
                event_ts=int(time.time()),
                close_ts=self._latest_close_ts,
                event_type="EXIT_ONLY_MARKET_UNAVAILABLE",
                payload={
                    "schema_version": 1,
                    "severity": "critical",
                    "message": "A retired mapping has an open position but no fresh executable market.",
                    "symbols": missing_quotes,
                    "required_action": "Verify venue trading status and close the reported positions manually if necessary.",
                },
            )

    def _refresh_execution_plan(self, now: float) -> None:
        nav, available = self._account_nav()
        peak_nav = max(float(self.store.get_json("peak_nav", nav)), nav)
        self.store.set_json("peak_nav", peak_nav)
        drawdown = 0.0 if peak_nav <= 0 else max(0.0, (peak_nav - nav) / peak_nav)
        risk_target = self._target_weights
        risk_status = None
        if self.config.manual_kill_switch or drawdown >= self.config.kill_switch_drawdown_pct / 100:
            self._latch_kill_switch()
        if self._kill_switch_latched:
            risk_target = {}
            risk_status = "KILL_SWITCH_LATCHED"
        elif nav > 0 and available / nav < self.config.min_free_collateral_pct / 100:
            risk_target = {}
            risk_status = "LOW_FREE_COLLATERAL"
        symbols = sorted(set(risk_target) | set(self._actual_quantities()))
        executable, prices = self._execution_executable_universe(symbols)
        self._hard_exit_symbols = self._exit_only_symbols | hard_exit_symbols(
            self._actual_quantities(), self._research_eligible_symbols, executable
        )
        risk_target = {
            symbol: weight
            for symbol, weight in risk_target.items()
            if symbol not in self._hard_exit_symbols
        }
        prices = self._close_reference_prices(symbols, prices)
        allocation_nav = self._allocation_nav(nav)
        self._pending_orders = self._build_execution_plan(risk_target, prices, allocation_nav)
        signal_stale = now - (self._latest_close_ts or 0) > self.config.max_signal_age_seconds
        if signal_stale:
            self._pending_orders = [order for order in self._pending_orders if order.reduce_only]
        self._last_status = risk_status or ("RECONCILING" if self._pending_orders else "WAIT_NEXT_CLOSE")
        self.processed_data.update(
            {
                "status": self._last_status,
                "close_ts": self._latest_close_ts,
                "planned_orders": len(self._pending_orders),
                "target_count": len(self._target_weights),
                "nav": nav,
                "allocation_nav": allocation_nav,
                "capital_mode": self.config.capital_mode,
                "drawdown": drawdown,
            }
        )

    def _mark_close_completed(self, close_ts: int) -> None:
        self._last_completed_close_ts = close_ts
        self.store.set_json("last_processed_close_ts", close_ts)

    def _latch_kill_switch(self) -> None:
        if not self._kill_switch_latched:
            self._kill_switch_latched = True
            self.store.set_json("kill_switch_latched", True)

    def _venue_basis(self, closes: pd.DataFrame, prices: Dict[str, float]) -> Dict[str, float]:
        import math

        price_scales = {
            mapping.signal_symbol: float(mapping.price_scale) for mapping in self.config.symbol_mappings
        }
        basis = {}
        for symbol, execution_price in prices.items():
            if symbol not in closes or closes[symbol].dropna().empty:
                continue
            binance_close = float(closes[symbol].dropna().iloc[-1])
            normalized_execution_price = execution_price * price_scales.get(symbol, 1.0)
            if binance_close > 0 and normalized_execution_price > 0:
                basis[symbol] = math.log(normalized_execution_price / binance_close)
        return basis

    @staticmethod
    def _signal_telemetry(snapshot, target: Dict[str, float]) -> Dict[str, dict]:
        def optional_float(series: pd.Series, symbol: str):
            value = series.get(symbol)
            return float(value) if value is not None and pd.notna(value) else None

        return {
            symbol: {
                "s_score": optional_float(snapshot.s_score, symbol),
                "s_orth": optional_float(snapshot.s_orth, symbol),
                "half_life": optional_float(snapshot.half_life, symbol),
                "funding_rank": optional_float(snapshot.funding_rank, symbol),
                "beta": optional_float(snapshot.beta, symbol),
                "target_weight": float(target.get(symbol, 0.0)),
            }
            for symbol in snapshot.s_score.index
        }

    def _record_executor_telemetry(self, now: float) -> None:
        changed = False
        for executor in self.executors_info:
            if executor.connector_name != self.config.execution_connector:
                continue
            executed_amount = executor.custom_info.get("executed_amount_base", 0)
            executed_amount = float(executed_amount or 0)
            previous_amount = float(self._executor_fill_progress.get(executor.id, 0.0))
            if executed_amount <= previous_amount:
                continue
            first_fill_ts = executor.custom_info.get("order_last_update") or now
            level_id = executor.custom_info.get("level_id") or ""
            level_parts = level_id.split(":")
            fill_close_ts = (
                int(level_parts[1])
                if len(level_parts) == 3 and level_parts[0] == "mfsa" and level_parts[1].isdigit()
                else self._latest_close_ts
            )
            self.store.log_event(
                event_ts=int(now),
                close_ts=fill_close_ts,
                event_type="FIRST_FILL" if previous_amount == 0 else "FILL_PROGRESS",
                payload={
                    "schema_version": 1,
                    "severity": "info",
                    "message": (
                        "The executor reported its first fill."
                        if previous_amount == 0
                        else "The executor reported additional filled quantity."
                    ),
                    "first_fill_ts": first_fill_ts,
                    "executor_id": executor.id,
                    "trading_pair": executor.trading_pair,
                    "side": str(executor.side),
                    "executed_amount_base": executed_amount,
                    "fill_delta_base": executed_amount - previous_amount,
                    "filled_amount_quote": float(executor.filled_amount_quote),
                    "average_executed_price": float(executor.custom_info.get("average_executed_price", 0)),
                    "cum_fees_quote": float(executor.cum_fees_quote),
                    "decision_mid_price": self._decision_mid_for_pair(executor.trading_pair),
                    "slippage_bps": self._fill_slippage_bps(executor),
                },
            )
            self._executor_fill_progress[executor.id] = executed_amount
            changed = True
        if changed:
            self.store.set_json("executor_fill_progress", self._executor_fill_progress)
        self._record_venue_economic_snapshot(now)

    def _decision_mid_for_pair(self, trading_pair: str) -> Optional[float]:
        symbol = next(
            (
                mapping.signal_symbol
                for mapping in [*self.config.symbol_mappings, *self.config.exit_only_mappings]
                if mapping.execution_trading_pair == trading_pair
            ),
            None,
        )
        value = self._decision_mid_prices.get(symbol) if symbol is not None else None
        return float(value) if value is not None else None

    def _fill_slippage_bps(self, executor) -> Optional[float]:
        decision_mid = self._decision_mid_for_pair(executor.trading_pair)
        executed_price = float(executor.custom_info.get("average_executed_price", 0) or 0)
        if decision_mid is None or decision_mid <= 0 or executed_price <= 0:
            return None
        direction = 1.0 if executor.side is TradeType.BUY else -1.0
        return direction * (executed_price / decision_mid - 1.0) * 10_000.0

    def _record_venue_economic_snapshot(self, now: float) -> None:
        """Connector-independent part of the economic ledger.

        Funding-payment history is not exposed by ConnectorBase; venue adapters
        can extend this event with their authenticated funding ledger without
        changing the controller's signal or execution logic.
        """
        connector = self.market_data_provider.get_connector(self.config.execution_connector)
        unrealized = sum(
            float(getattr(position, "unrealized_pnl", 0) or 0)
            for position in connector.account_positions.values()
        )
        cumulative_fees = sum(
            float(getattr(executor, "cum_fees_quote", 0) or 0)
            for executor in self.executors_info
            if executor.connector_name == self.config.execution_connector
        )
        payload = {
            "schema_version": 1,
            "severity": "info",
            "message": "Execution-venue account economics snapshot.",
            "unrealized_pnl_quote": unrealized,
            "realized_pnl_quote": None,
            "cumulative_fees_quote": cumulative_fees,
            "funding_pnl_quote": None,
            "funding_pnl_supported": False,
            "signal_vs_venue_pnl_quote": None,
        }
        signature = json.dumps(
            {"close_ts": self._latest_close_ts, "payload": payload}, sort_keys=True, default=str
        )
        if signature == self._last_economic_snapshot_signature:
            return
        self._last_economic_snapshot_signature = signature
        self.store.log_event(
            event_ts=int(now), close_ts=self._latest_close_ts, event_type="VENUE_ECONOMIC_SNAPSHOT",
            payload=payload,
        )

    def _balanced_order_tranche(self, orders: List[DeltaOrder]) -> List[DeltaOrder]:
        return select_balanced_tranche(orders, self.config.max_pair_imbalance_notional_usd)

    def _apply_hard_exits(self, symbols: set[str]) -> None:
        if not symbols:
            return
        for state in self.sleeve_states.values():
            state.held_long_symbols = [symbol for symbol in state.held_long_symbols if symbol not in symbols]
            state.held_short_symbols = [symbol for symbol in state.held_short_symbols if symbol not in symbols]
            state.theoretical_weights_by_symbol = {
                symbol: weight
                for symbol, weight in state.theoretical_weights_by_symbol.items()
                if symbol not in symbols
            }
            self.store.save_sleeve(state)
        self.store.log_event(
            event_ts=int(time.time()), close_ts=self._latest_close_ts, event_type="HARD_EXIT",
            payload={
                "schema_version": 1,
                "severity": "warning",
                "message": "Held symbols lost research or execution eligibility and are being closed.",
                "symbols": sorted(symbols),
                "reason": "RESEARCH_OR_EXECUTION_UNAVAILABLE",
            },
        )

    def _current_net_notional(self) -> float:
        quantities = self._actual_quantities()
        net = 0.0
        by_symbol = {
            mapping.signal_symbol: mapping
            for mapping in [*self.config.symbol_mappings, *self.config.exit_only_mappings]
        }
        for symbol, quantity in quantities.items():
            quote = self._last_valid_execution_quotes.get(symbol, {})
            price = float(quote.get("price", 0) or 0)
            mapping = by_symbol.get(symbol)
            if price > 0 and mapping is not None:
                net += quantity * price * float(mapping.contract_multiplier)
        return net

    def _limit_needs_refresh(self, executor, connector, now: float) -> bool:
        try:
            best_bid = float(connector.get_price_by_type(executor.trading_pair, PriceType.BestBid))
            best_ask = float(connector.get_price_by_type(executor.trading_pair, PriceType.BestAsk))
            return should_reprice_limit(
                side=executor.config.side.name,
                placed_price=float(executor.config.price),
                best_bid=best_bid,
                best_ask=best_ask,
                age_seconds=now - executor.timestamp,
                refresh_seconds=self.config.limit_refresh_seconds,
                threshold_bps=self.config.limit_reprice_threshold_bps,
            )
        except Exception:
            return now - executor.timestamp >= self.config.limit_refresh_seconds

    def _limit_price(self, connector, trading_pair: str, side: TradeType) -> Decimal:
        price_type = PriceType.BestBid if side is TradeType.BUY else PriceType.BestAsk
        top_price = connector.get_price_by_type(trading_pair, price_type)
        offset = Decimal(str(self.config.limit_price_offset_bps)) / Decimal("10000")
        multiplier = Decimal("1") - offset if side is TradeType.BUY else Decimal("1") + offset
        return connector.quantize_order_price(trading_pair, top_price * multiplier)

    def _has_unknown_position(self) -> bool:
        connector = self.market_data_provider.get_connector(self.config.execution_connector)
        known_pairs = {
            mapping.execution_trading_pair
            for mapping in [*self.config.symbol_mappings, *self.config.exit_only_mappings]
        }
        return any(position.trading_pair not in known_pairs for position in connector.account_positions.values())

    def _set_status(self, status: str, **details) -> None:
        self._last_status = status
        self.processed_data = {"status": status, **details}
        descriptor = self._status_descriptor(status)
        payload = {"schema_version": 1, **descriptor, **details}
        signature = json.dumps(
            {"status": status, "close_ts": self._latest_close_ts, "payload": payload},
            sort_keys=True,
            default=str,
        )
        # Controller callbacks run every second. Persist state transitions and
        # changed diagnostics, not thousands of identical heartbeat rows.
        if signature == self._last_status_signature:
            return
        self._last_status_signature = signature
        self.store.log_event(
            event_ts=int(time.time()),
            close_ts=self._latest_close_ts,
            event_type=status,
            payload=payload,
        )

    @staticmethod
    def _status_descriptor(status: str) -> Dict[str, str]:
        descriptors = {
            "INITIALIZING": ("info", "Controller is initializing."),
            "WAIT_DATA_RETRY": ("info", "Waiting before retrying research data for the current close."),
            "NO_SYMBOL_MAPPINGS": ("error", "No execution symbol mappings are configured."),
            "RESEARCH_CACHE_WARMING": ("info", "The bot-local Binance research cache is warming autonomously."),
            "STATE_CONTINUITY_FAILED": (
                "critical",
                "The expected SQLite strategy state was not recovered; all automatic actions are blocked.",
            ),
            "RESEARCH_DATA_UPDATE_FAILED": ("error", "The Binance public-data update failed."),
            "INSUFFICIENT_RESEARCH_UNIVERSE": ("warning", "Too few symbols passed the research filters."),
            "SIGNAL_ERROR": ("error", "The multi-factor signal calculation failed."),
            "SKIP_STALE_SIGNAL": ("warning", "The hourly signal exceeded its latency budget and was skipped."),
            "UNKNOWN_POSITION": ("error", "The venue reports a position missing from the configured mappings."),
            "OPENINGS_PAUSED_FOR_HEDGE": ("warning", "New exposure is paused while the residual hedge is completed."),
            "KILL_SWITCH_LATCHED": ("critical", "The persistent drawdown kill switch is active."),
            "LOW_FREE_COLLATERAL": (
                "warning",
                "Free collateral is below the configured threshold; targets are reduced to zero.",
            ),
        }
        severity, message = descriptors.get(status, ("info", status.replace("_", " ").capitalize() + "."))
        return {"severity": severity, "message": message}

    @staticmethod
    def _utc_iso(timestamp: float) -> str:
        return pd.to_datetime(timestamp, unit="s", utc=True).isoformat()

    @staticmethod
    def _target_summary(
        target: Dict[str, float], orders: List[DeltaOrder], eligible: List[str], executable: set[str]
    ) -> Dict[str, float | int]:
        long_weights = [weight for weight in target.values() if weight > 0]
        short_weights = [weight for weight in target.values() if weight < 0]
        return {
            "research_universe_size": len(eligible),
            "execution_universe_size": len(executable),
            "target_assets": len(target),
            "long_assets": len(long_weights),
            "short_assets": len(short_weights),
            "long_gross": sum(long_weights),
            "short_gross": sum(abs(weight) for weight in short_weights),
            "net_weight": sum(target.values()),
            "planned_orders": len(orders),
            "planned_order_notional_quote": sum(order.notional for order in orders),
        }

    def to_format_status(self) -> List[str]:
        data = self.processed_data
        close_ts = data.get("close_ts", self._latest_close_ts)
        close_label = (
            pd.to_datetime(close_ts, unit="s", utc=True).strftime("%Y-%m-%d %H:%M UTC")
            if close_ts is not None
            else "waiting for first close"
        )
        return [
            f"=== Multi-Factor Statistical Arbitrage | Binance signal -> {self.config.execution_connector} execution ===",
            f"Mode: {'DRY RUN' if self.config.dry_run else 'LIVE'} | Status: {data.get('status', self._last_status)}",
            f"State continuity: {self._state_continuity.get('status', 'UNKNOWN')} | "
            f"Verified: {self._state_continuity.get('verified', False)}",
            f"Signal close: {close_label}",
            f"Research universe: {data.get('universe_size', 0)} | "
            f"Executable: {data.get('executable_universe_size', 0)}",
            f"Mappings: {self._execution_coverage.get('configured_execution_mappings', 0)} | "
            f"Trading rules: {self._execution_coverage.get('connector_trading_rules_available', 0)} | "
            f"Fresh books: {self._execution_coverage.get('fresh_execution_books', 0)}",
            f"Target assets: {data.get('target_count', 0)} | Pending deltas: {data.get('planned_orders', 0)}",
            f"NAV: {data.get('nav', 0):.2f} {self.config.quote_asset} | Drawdown: {data.get('drawdown', 0):.2%}",
            f"Capital mode: {self.config.capital_mode} | "
            f"Allocation NAV: {data.get('allocation_nav', 0):.2f} {self.config.quote_asset}",
        ]

    def get_custom_info(self) -> dict:
        return {
            "status": self._last_status,
            "dry_run": self.config.dry_run,
            "capital_mode": self.config.capital_mode,
            "close_ts": self._latest_close_ts,
            "target_count": len(self._target_weights),
            "planned_orders": len(self._pending_orders),
            "execution_coverage": self._execution_coverage,
            "state_continuity": self._state_continuity,
        }

    def on_stop(self):
        safe_ensure_future(self.feed.close())

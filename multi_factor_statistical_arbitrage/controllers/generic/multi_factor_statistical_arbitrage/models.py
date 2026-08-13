from dataclasses import dataclass, field
from typing import Dict, List, Optional

import pandas as pd


@dataclass(frozen=True)
class SleeveSpec:
    name: str
    n_per_side: int
    band: float
    rebalance_hours: int
    rebalance_offset_hours: int = 0


@dataclass
class SleeveState:
    name: str
    last_rebalance_close_ts: Optional[int] = None
    held_long_symbols: List[str] = field(default_factory=list)
    held_short_symbols: List[str] = field(default_factory=list)
    theoretical_weights_by_symbol: Dict[str, float] = field(default_factory=dict)
    last_score_by_symbol: Dict[str, float] = field(default_factory=dict)
    last_half_life_by_symbol: Dict[str, float] = field(default_factory=dict)
    last_beta_by_symbol: Dict[str, float] = field(default_factory=dict)
    last_signal_hash: str = ""
    beta_neutralization_applied: bool = False


@dataclass
class SignalSnapshot:
    close_ts: int
    s_score: pd.Series
    s_orth: pd.Series
    half_life: pd.Series
    beta: pd.Series
    funding_rank: pd.Series
    funding_gamma: Optional[float]
    funding_fallback: bool


@dataclass(frozen=True)
class DeltaOrder:
    symbol: str
    trading_pair: str
    target_weight: float
    target_quantity: float
    actual_quantity: float
    delta_quantity: float
    reference_price: float
    contract_multiplier: float
    reduce_only: bool
    execution_reason: str = "TARGET_REBALANCE"

    @property
    def notional(self) -> float:
        return abs(self.delta_quantity * self.reference_price * self.contract_multiplier)

import hashlib
import json
from typing import Dict, Iterable, Mapping, Optional

import numpy as np
import pandas as pd

from controllers.generic.multi_factor_statistical_arbitrage.models import SleeveSpec, SleeveState


def rebalance_due(spec: SleeveSpec, close_ts: int, last_rebalance_close_ts: Optional[int]) -> bool:
    close_hour = close_ts // 3600
    aligned = (close_hour - spec.rebalance_offset_hours) % spec.rebalance_hours == 0
    return aligned and last_rebalance_close_ts != close_ts


def multi_factor_alpha_score(s_orth: pd.Series, half_life: pd.Series, horizon_hours: int) -> pd.Series:
    aligned_half_life = half_life.reindex(s_orth.index)
    return s_orth * (1.0 - np.power(2.0, -float(horizon_hours) / aligned_half_life))


def build_sleeve_target(
    spec: SleeveSpec,
    state: SleeveState,
    score: pd.Series,
    beta: pd.Series,
    executable_symbols: Iterable[str],
    gross: float = 1.0,
    score_cap_multiple: float = 2.0,
    beta_max_leg_ratio: float = 2.0,
) -> Dict[str, float]:
    executable = set(executable_symbols)
    aligned_beta = beta.reindex(score.index)
    valid = score.index[
        score.notna()
        & aligned_beta.notna()
        & np.isfinite(aligned_beta)
        & score.index.to_series().isin(executable)
    ]
    ranked = score.loc[valid].sort_values(kind="stable")
    n = min(spec.n_per_side, len(ranked) // 2)
    if n == 0:
        _clear_sleeve_target(state)
        return {}

    # Hysteresis keeps existing names while they remain inside the wider band;
    # empty slots are filled from the strict top-N ranking. Both legs are then
    # truncated to the same size so a thin universe cannot create directional
    # gross exposure.
    long_band = set(ranked.head(min(len(ranked), round(spec.n_per_side * spec.band))).index)
    short_band = set(ranked.tail(min(len(ranked), round(spec.n_per_side * spec.band))).index)
    retained_longs = [s for s in state.held_long_symbols if s in long_band]
    retained_shorts = [s for s in state.held_short_symbols if s in short_band and s not in retained_longs]
    longs = _fill_selection(retained_longs, ranked.index, n, excluded=set(retained_shorts))
    shorts = _fill_selection(retained_shorts, reversed(ranked.index), n, excluded=set(longs))
    common_n = min(len(longs), len(shorts))
    longs, shorts = longs[:common_n], shorts[:common_n]
    if common_n == 0:
        _clear_sleeve_target(state)
        return {}

    # Alpha magnitude is capped before normalization independently on each leg.
    long_weights = _leg_weights(score.loc[longs], gross / 2.0, score_cap_multiple)
    short_weights = -_leg_weights(score.loc[shorts], gross / 2.0, score_cap_multiple)
    weights = pd.concat([long_weights, short_weights])

    long_beta = float((long_weights * beta.reindex(longs)).sum(min_count=1))
    short_beta = float((short_weights.abs() * beta.reindex(shorts)).sum(min_count=1))
    beta_valid = np.isfinite(long_beta) and np.isfinite(short_beta) and long_beta > 0 and short_beta > 0
    state.beta_neutralization_applied = bool(beta_valid)
    if beta_valid:
        # Scale the short leg toward matched market beta, bound the leg ratio,
        # then restore the sleeve's requested gross exposure.
        multiplier = float(np.clip(long_beta / short_beta, 1.0 / beta_max_leg_ratio, beta_max_leg_ratio))
        weights.loc[shorts] *= multiplier
        weights *= gross / float(weights.abs().sum())

    state.held_long_symbols = longs
    state.held_short_symbols = shorts
    state.theoretical_weights_by_symbol = {key: float(value) for key, value in weights.items()}
    state.last_score_by_symbol = {key: float(score[key]) for key in longs + shorts}
    state.last_beta_by_symbol = {
        key: float(beta[key]) if pd.notna(beta.get(key)) else float("nan") for key in longs + shorts
    }
    state.last_signal_hash = _signal_hash(state.last_score_by_symbol)
    return state.theoretical_weights_by_symbol.copy()


def _clear_sleeve_target(state: SleeveState) -> None:
    """Remove stale holdings when a sleeve cannot form two symmetric legs."""
    state.held_long_symbols = []
    state.held_short_symbols = []
    state.theoretical_weights_by_symbol = {}
    state.last_score_by_symbol = {}
    state.last_half_life_by_symbol = {}
    state.last_beta_by_symbol = {}
    state.last_signal_hash = ""
    state.beta_neutralization_applied = False


def aggregate_sleeves(states: Iterable[SleeveState]) -> Dict[str, float]:
    states = list(states)
    if not states:
        return {}
    symbols = set().union(*(state.theoretical_weights_by_symbol for state in states))
    return {
        symbol: sum(state.theoretical_weights_by_symbol.get(symbol, 0.0) for state in states) / len(states)
        for symbol in symbols
    }


def apply_portfolio_limits(
    weights: Mapping[str, float],
    max_symbol_weight: float,
    max_gross: float,
    exposure_multiplier: float = 1.0,
) -> Dict[str, float]:
    limited = {
        symbol: float(np.clip(weight, -max_symbol_weight, max_symbol_weight))
        for symbol, weight in weights.items()
    }
    gross = sum(abs(weight) for weight in limited.values())
    if gross > max_gross and gross > 0:
        scale = max_gross / gross
        limited = {symbol: weight * scale for symbol, weight in limited.items()}
    return {symbol: weight * exposure_multiplier for symbol, weight in limited.items() if abs(weight) > 1e-12}


def _fill_selection(retained, candidates, count: int, excluded: set[str]) -> list[str]:
    selected = list(dict.fromkeys(symbol for symbol in retained if symbol not in excluded))[:count]
    for symbol in candidates:
        if len(selected) >= count:
            break
        if symbol not in selected and symbol not in excluded:
            selected.append(symbol)
    return selected


def _leg_weights(scores: pd.Series, leg_gross: float, cap_multiple: float) -> pd.Series:
    alpha = scores.abs().astype(float)
    capped = alpha.clip(upper=cap_multiple * float(alpha.mean()))
    denominator = float(capped.sum())
    if denominator <= 0:
        return pd.Series(leg_gross / len(capped), index=capped.index)
    return leg_gross * capped / denominator


def _signal_hash(scores: Dict[str, float]) -> str:
    payload = json.dumps(scores, sort_keys=True, separators=(",", ":"), allow_nan=True)
    return hashlib.sha256(payload.encode()).hexdigest()

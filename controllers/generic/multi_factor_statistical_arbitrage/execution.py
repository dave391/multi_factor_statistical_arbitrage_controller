from decimal import Decimal
from typing import Iterable, Mapping

from .models import DeltaOrder


LIMIT_EXECUTION = "LIMIT"
MARKET_EXECUTION = "MARKET"
SKIP_EXECUTION = "SKIP"


def capital_allocation_nav(
    account_nav: float, fixed_budget: float, capital_mode: str, dry_run: bool
) -> float:
    """Resolve target-sizing NAV without depending on connector or controller state."""
    if capital_mode == "account_nav" and not dry_run:
        return max(0.0, float(account_nav))
    return max(0.0, min(float(account_nav), float(fixed_budget)))


def build_delta_plan(
    target_weights: Mapping[str, float],
    symbol_to_pair: Mapping[str, str],
    reference_prices: Mapping[str, float],
    actual_quantities: Mapping[str, float],
    nav: float,
    contract_multipliers: Mapping[str, float],
    quantity_steps: Mapping[str, float],
    minimum_notionals: Mapping[str, float],
    max_order_notional: float,
) -> list[DeltaOrder]:
    orders = []
    symbols = set(target_weights) | set(actual_quantities)
    for symbol in symbols:
        if symbol not in symbol_to_pair:
            continue
        price = float(reference_prices.get(symbol, 0.0))
        multiplier = float(contract_multipliers.get(symbol, 1.0))
        step = float(quantity_steps.get(symbol, 0.0))
        actual_quantity = float(actual_quantities.get(symbol, 0.0))
        target_weight = float(target_weights.get(symbol, 0.0))
        # A missing quote must never suppress a required hard exit.  The
        # controller can submit this reduce-only order at market without a
        # synthetic reference price.
        if price <= 0 and actual_quantity != 0 and target_weight == 0.0 and step > 0:
            orders.append(
                DeltaOrder(
                    symbol=symbol,
                    trading_pair=symbol_to_pair[symbol],
                    target_weight=0.0,
                    target_quantity=0.0,
                    actual_quantity=actual_quantity,
                    delta_quantity=-actual_quantity,
                    reference_price=0.0,
                    contract_multiplier=max(multiplier, 1.0),
                    reduce_only=True,
                    execution_reason="HARD_EXIT_NO_QUOTE",
                )
            )
            continue
        if price <= 0 or multiplier <= 0 or step <= 0:
            continue
        target_notional = target_weight * nav
        target_quantity = _truncate_toward_zero(target_notional / (price * multiplier), step)
        delta = _truncate_toward_zero(target_quantity - actual_quantity, step)
        if abs(delta) < step:
            continue
        delta_notional = abs(delta * price * multiplier)
        # A sign-crossing target is split across callbacks: first close the
        # existing position reduce-only, then open the opposite side after the
        # connector reports the flat position.
        reduces = actual_quantity != 0 and (actual_quantity * delta < 0)
        reduction_amount = min(abs(delta), abs(actual_quantity)) if reduces else 0.0
        if not reduces and delta_notional < float(minimum_notionals.get(symbol, 0.0)):
            continue
        max_quantity = max_order_notional / (price * multiplier) if max_order_notional > 0 else abs(delta)
        sized_delta = min(abs(delta), max_quantity)
        if reduces:
            sized_delta = min(sized_delta, reduction_amount)
        sized_delta = _truncate_toward_zero(sized_delta, step)
        if sized_delta < step:
            continue
        sized_delta = sized_delta if delta > 0 else -sized_delta
        orders.append(
            DeltaOrder(
                symbol=symbol,
                trading_pair=symbol_to_pair[symbol],
                target_weight=float(target_weights.get(symbol, 0.0)),
                target_quantity=target_quantity,
                actual_quantity=actual_quantity,
                delta_quantity=sized_delta,
                reference_price=price,
                contract_multiplier=multiplier,
                reduce_only=reduces,
            )
        )
    return sorted(orders, key=lambda order: (not order.reduce_only, order.symbol))


def symmetric_executable_symbols(
    long_symbols: Iterable[str], short_symbols: Iterable[str], executable: Iterable[str]
) -> tuple[list[str], list[str]]:
    executable = set(executable)
    longs = [symbol for symbol in long_symbols if symbol in executable]
    shorts = [symbol for symbol in short_symbols if symbol in executable]
    count = min(len(longs), len(shorts))
    return longs[:count], shorts[:count]


def hard_exit_symbols(
    actual_quantities: Mapping[str, float], research_eligible: Iterable[str], execution_executable: Iterable[str]
) -> set[str]:
    """Held symbols must belong to both the research and execution universes."""
    tradable = set(research_eligible) & set(execution_executable)
    return {symbol for symbol, quantity in actual_quantities.items() if quantity != 0 and symbol not in tradable}


def select_balanced_tranche(
    orders: Iterable[DeltaOrder], max_pair_imbalance_notional: float = 0.0
) -> list[DeltaOrder]:
    """Submit balanced opening pairs; reductions always take precedence."""
    orders = list(orders)
    reductions = [order for order in orders if order.reduce_only]
    if reductions:
        positive = [order for order in reductions if order.delta_quantity > 0]
        negative = [order for order in reductions if order.delta_quantity < 0]
        if positive and negative:
            return [positive[0], negative[0]]
        return [reductions[0]]

    openings = [order for order in orders if not order.reduce_only]
    longs = [order for order in openings if order.delta_quantity > 0]
    shorts = [order for order in openings if order.delta_quantity < 0]
    if not longs or not shorts:
        return []
    candidates = [
        (abs(long.notional - short.notional), long, short)
        for long in longs
        for short in shorts
    ]
    imbalance, long, short = min(candidates, key=lambda candidate: candidate[0])
    if imbalance > max_pair_imbalance_notional:
        return []
    return [long, short]


def execution_mode(
    signal_age_seconds: float,
    opening_deadline_seconds: float,
    is_reduction: bool = False,
    allow_opening_market_fallback: bool = False,
) -> str:
    """Select limit, bounded market fallback, or skip after the deadline."""
    if signal_age_seconds <= opening_deadline_seconds:
        return LIMIT_EXECUTION
    if is_reduction or allow_opening_market_fallback:
        return MARKET_EXECUTION
    return SKIP_EXECUTION


def should_reprice_limit(
    side: str,
    placed_price: float,
    best_bid: float,
    best_ask: float,
    age_seconds: float,
    refresh_seconds: float,
    threshold_bps: float,
) -> bool:
    if age_seconds >= refresh_seconds:
        return True
    threshold = threshold_bps / 10_000.0
    if side.upper() == "BUY":
        return best_bid > placed_price * (1.0 + threshold)
    if side.upper() == "SELL":
        return best_ask < placed_price * (1.0 - threshold)
    raise ValueError(f"Unsupported side: {side}")


def _truncate_toward_zero(value: float, step: float) -> float:
    decimal_value = Decimal(str(value))
    decimal_step = Decimal(str(step))
    units = int(abs(decimal_value) / decimal_step)
    result = Decimal(units) * decimal_step
    return float(result if decimal_value >= 0 else -result)

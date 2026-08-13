"""Conventional Hummingbot V2 entry point for Multi-Factor Statistical Arbitrage."""

from controllers.generic.multi_factor_statistical_arbitrage.controller import (
    MultiFactorStatisticalArbitrageController as _MultiFactorStatisticalArbitrageController,
    MultiFactorStatisticalArbitrageControllerConfig as _MultiFactorStatisticalArbitrageControllerConfig,
)


class MultiFactorStatisticalArbitrageControllerConfig(_MultiFactorStatisticalArbitrageControllerConfig):
    controller_name: str = "multi_factor_statistical_arbitrage_controller"


class MultiFactorStatisticalArbitrageController(_MultiFactorStatisticalArbitrageController):
    pass

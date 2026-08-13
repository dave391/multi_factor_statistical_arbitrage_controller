from dataclasses import dataclass
from typing import Optional, Tuple

import numpy as np
import pandas as pd

from controllers.generic.multi_factor_statistical_arbitrage.models import SignalSnapshot


@dataclass
class SignalEngineConfig:
    pca_window_hours: int = 960
    pca_refit_hours: int = 24
    pca_factors: int = 5
    winsor_quantile: float = 0.01
    half_life_min_hours: float = 2.0
    half_life_max_hours: float = 120.0
    beta_window_hours: int = 480
    beta_min_observations: int = 160
    funding_window_hours: int = 72
    funding_min_assets: int = 20
    min_universe: int = 30


@dataclass
class _FittedModel:
    fit_close_ts: int
    symbols: list[str]
    winsor_low: np.ndarray
    winsor_high: np.ndarray
    factor_weights: np.ndarray
    alpha: np.ndarray
    loadings: np.ndarray
    x_current: np.ndarray
    ou_mean: np.ndarray
    ou_sigma: np.ndarray
    half_life: np.ndarray
    valid_ou: np.ndarray
    last_prices: np.ndarray
    last_close_ts: int


class MultiFactorSignalEngine:
    """Stateful implementation of the PCA residual, OU score and funding correction."""

    def __init__(self, config: Optional[SignalEngineConfig] = None):
        self.config = config or SignalEngineConfig()
        self._model: Optional[_FittedModel] = None

    @property
    def fitted(self) -> bool:
        return self._model is not None

    def calculate(
        self,
        closes: pd.DataFrame,
        funding_rates: Optional[pd.DataFrame] = None,
    ) -> SignalSnapshot:
        closes = self._validate_closes(closes)
        close_ts = self._timestamp_seconds(closes.index[-1])
        refit_due = (
            self._model is None
            or close_ts - self._model.fit_close_ts >= self.config.pca_refit_hours * 3600
            or list(closes.columns) != self._model.symbols
        )
        if refit_due:
            self._fit(closes, close_ts)
        else:
            self._update_residual_state(closes, close_ts)

        model = self._model
        s_score = (model.x_current - model.ou_mean) / model.ou_sigma
        s_score = pd.Series(s_score, index=model.symbols, dtype=float)
        s_score[~model.valid_ou] = np.nan

        funding_rank, s_orth, gamma, fallback = self.orthogonalize_funding(
            s_score=s_score,
            funding_rates=funding_rates,
            close_ts=closes.index[-1],
            window_hours=self.config.funding_window_hours,
            min_assets=self.config.funding_min_assets,
        )
        beta = self.rolling_market_beta(
            closes=closes,
            window_hours=self.config.beta_window_hours,
            min_observations=self.config.beta_min_observations,
        ).reindex(model.symbols)
        return SignalSnapshot(
            close_ts=close_ts,
            s_score=s_score,
            s_orth=s_orth,
            half_life=pd.Series(model.half_life, index=model.symbols).where(model.valid_ou),
            beta=beta,
            funding_rank=funding_rank,
            funding_gamma=gamma,
            funding_fallback=fallback,
        )

    def _fit(self, closes: pd.DataFrame, close_ts: int) -> None:
        # The decision-close return is deliberately excluded from the fit.  The
        # just closed candle is applied exactly once below using the newly fitted
        # parameters, matching the point-in-time research convention.
        all_returns = np.log(closes).diff().dropna()
        returns = all_returns.iloc[:-1].iloc[-self.config.pca_window_hours:]
        if len(returns) < self.config.pca_window_hours:
            raise ValueError(
                f"Insufficient PCA history: {len(returns)} returns, "
                f"{self.config.pca_window_hours} required"
            )
        if returns.shape[1] < self.config.min_universe:
            raise ValueError(
                f"Insufficient universe: {returns.shape[1]} assets, {self.config.min_universe} required"
            )

        raw = returns.to_numpy(dtype=float)
        q = self.config.winsor_quantile
        low = np.quantile(raw, q, axis=0)
        high = np.quantile(raw, 1.0 - q, axis=0)
        winsorized = np.clip(raw, low, high)
        std = winsorized.std(axis=0, ddof=1)
        valid_std = np.isfinite(std) & (std > 1e-12)
        if not valid_std.all():
            raise ValueError("Universe contains assets with degenerate volatility")

        centered = winsorized - winsorized.mean(axis=0)
        standardized = centered / std
        correlation = np.cov(standardized, rowvar=False)
        eigenvalues, eigenvectors = np.linalg.eigh(correlation)
        factor_count = min(self.config.pca_factors, len(eigenvalues))
        components = eigenvectors[:, np.argsort(eigenvalues)[-factor_count:][::-1]]

        factor_weights = components / std[:, None]
        factors = winsorized @ factor_weights
        factor_scales = factors.std(axis=0, ddof=1)
        factor_weights = factor_weights / factor_scales[None, :]
        factors = winsorized @ factor_weights

        design = np.column_stack([np.ones(len(factors)), factors])
        coefficients, _, _, _ = np.linalg.lstsq(design, winsorized, rcond=None)
        alpha = coefficients[0]
        loadings = coefficients[1:]
        residuals = winsorized - design @ coefficients
        cumulative = np.cumsum(residuals, axis=0)
        ou_mean, ou_sigma, half_life, valid_ou = self._estimate_ou(cumulative)

        self._model = _FittedModel(
            fit_close_ts=close_ts,
            symbols=list(returns.columns),
            winsor_low=low,
            winsor_high=high,
            factor_weights=factor_weights,
            alpha=alpha,
            loadings=loadings,
            x_current=cumulative[-1],
            ou_mean=ou_mean,
            ou_sigma=ou_sigma,
            half_life=half_life,
            valid_ou=valid_ou,
            # Start from the last price used in the estimation window, then
            # consume the decision-close return through _update_residual_state.
            last_prices=closes.loc[returns.index[-1]].to_numpy(dtype=float),
            last_close_ts=self._timestamp_seconds(returns.index[-1]),
        )
        self._update_residual_state(closes, close_ts)

    def _update_residual_state(self, closes: pd.DataFrame, close_ts: int) -> None:
        model = self._model
        if close_ts <= model.last_close_ts:
            return
        new_rows = closes.loc[
            [self._timestamp_seconds(index) > model.last_close_ts for index in closes.index],
            model.symbols,
        ]
        previous_prices = model.last_prices.copy()
        for _, prices_row in new_rows.iterrows():
            prices = prices_row.to_numpy(dtype=float)
            returns = np.log(prices / previous_prices)
            # Winsorization is an estimation-only robustness measure.  Live
            # residuals must retain the observed return, including extremes.
            factors = returns @ model.factor_weights
            residual = returns - model.alpha - factors @ model.loadings
            model.x_current = model.x_current + residual
            previous_prices = prices
        model.last_prices = previous_prices
        model.last_close_ts = close_ts

    def _estimate_ou(self, cumulative: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        x0 = cumulative[:-1]
        x1 = cumulative[1:]
        x0_mean = x0.mean(axis=0)
        x1_mean = x1.mean(axis=0)
        denominator = ((x0 - x0_mean) ** 2).sum(axis=0)
        b = ((x0 - x0_mean) * (x1 - x1_mean)).sum(axis=0) / denominator
        a = x1_mean - b * x0_mean
        innovations = x1 - (a + b * x0)
        innovation_sd = innovations.std(axis=0, ddof=2)

        with np.errstate(divide="ignore", invalid="ignore"):
            mean = a / (1.0 - b)
            sigma = innovation_sd / np.sqrt(1.0 - b ** 2)
            half_life = -np.log(2.0) / np.log(b)
        valid = (
            (b > 0.0)
            & (b < 1.0)
            & np.isfinite(mean)
            & np.isfinite(sigma)
            & (sigma > 0.0)
            & np.isfinite(half_life)
            & (half_life >= self.config.half_life_min_hours)
            & (half_life <= self.config.half_life_max_hours)
        )
        return mean, sigma, half_life, valid

    @staticmethod
    def orthogonalize_funding(
        s_score: pd.Series,
        funding_rates: Optional[pd.DataFrame],
        close_ts,
        window_hours: int = 72,
        min_assets: int = 20,
    ) -> Tuple[pd.Series, pd.Series, Optional[float], bool]:
        empty_rank = pd.Series(np.nan, index=s_score.index, dtype=float)
        if funding_rates is None or funding_rates.empty:
            return empty_rank, s_score.copy(), None, True

        cutoff = pd.Timestamp(close_ts)
        if cutoff.tzinfo is None:
            cutoff = cutoff.tz_localize("UTC")
        else:
            cutoff = cutoff.tz_convert("UTC")
        start = cutoff - pd.Timedelta(hours=window_hours)
        rates = funding_rates.copy()
        rates.index = pd.to_datetime(rates.index, utc=True)
        # Research convention: the last 72-hour interval is closed at both
        # ends, including a settlement exactly at t - 72h.
        cumulative = rates.loc[(rates.index >= start) & (rates.index <= cutoff)].sum(min_count=1)
        ranks = cumulative.rank(method="average", pct=True).reindex(s_score.index)
        factor = ranks - 0.5
        valid = s_score.notna() & factor.notna()
        if valid.sum() < min_assets or float(factor[valid].var(ddof=0)) <= 1e-12:
            return ranks, s_score.copy(), None, True

        x = factor[valid].to_numpy(dtype=float)
        y = s_score[valid].to_numpy(dtype=float)
        gamma = float(np.sum((x - x.mean()) * (y - y.mean())) / np.sum((x - x.mean()) ** 2))
        corrected = s_score.copy()
        corrected.loc[valid] = y - gamma * x
        return ranks, corrected, gamma, False

    @staticmethod
    def rolling_market_beta(
        closes: pd.DataFrame,
        window_hours: int = 480,
        min_observations: int = 160,
    ) -> pd.Series:
        returns = np.log(closes).diff().dropna()
        # Deliberate one-bar lag: the return ending at the decision close is excluded.
        returns = returns.iloc[:-1].iloc[-window_hours:]
        if len(returns) < min_observations:
            return pd.Series(np.nan, index=closes.columns, dtype=float)
        market = returns.mean(axis=1)
        market_centered = market - market.mean()
        denominator = float((market_centered ** 2).sum())
        if denominator <= 1e-16:
            return pd.Series(np.nan, index=closes.columns, dtype=float)
        centered = returns - returns.mean(axis=0)
        return centered.mul(market_centered, axis=0).sum(axis=0) / denominator

    def _validate_closes(self, closes: pd.DataFrame) -> pd.DataFrame:
        if closes.empty or closes.shape[1] == 0:
            raise ValueError("Close-price matrix is empty")
        frame = closes.copy().sort_index()
        frame.index = pd.to_datetime(frame.index, utc=True)
        if frame.index.has_duplicates:
            raise ValueError("Close-price timestamps must be unique")
        if frame.isna().any().any() or (frame <= 0).any().any():
            raise ValueError("Close-price matrix must be complete, finite and positive")
        return frame

    @staticmethod
    def _timestamp_seconds(value) -> int:
        return int(pd.Timestamp(value).timestamp())

"""Model adapters for the challenger tournament (Issue #57). Same interface for every model.

``fit_predict(train, test, features, horizon, hourly_series) -> predictions for test rows``.
Hyper-parameters are fixed and documented here (no tuning on test folds). Optional libraries are
imported only inside each adapter.
"""

from __future__ import annotations

import importlib.util
from dataclasses import dataclass

import numpy as np
import pandas as pd

SEED = 57


@dataclass
class ModelSpec:
    model_id: str
    library: str | None  # import name, None = numpy only
    needs_weather = False  # True: only meaningful with as-of weather predictors (weather variants)

    def status(self) -> str:
        return "available" if self.library is None or importlib.util.find_spec(self.library) else "unavailable"

    def fit_predict(self, train: pd.DataFrame, test: pd.DataFrame, feats: list[str], horizon: int,
                    y: pd.Series) -> np.ndarray:
        raise NotImplementedError


def _xy(df: pd.DataFrame, feats: list[str]) -> np.ndarray:
    return df[feats].to_numpy(dtype=float)


def _clip(p: np.ndarray, train: pd.DataFrame) -> np.ndarray:
    return np.clip(p, 0.0, float(train["y"].max()) * 1.1)


class Persistence(ModelSpec):
    def __init__(self):
        super().__init__("persistence", None)

    def fit_predict(self, train, test, feats, horizon, y):
        return test["lag1"].to_numpy(dtype=float)


class RidgeLags(ModelSpec):
    """Ridge on standardised lags/hour features (numpy); missing features imputed with train means."""

    def __init__(self, alpha: float = 1.0):
        super().__init__("ridge", None)
        self.alpha = alpha

    def fit_predict(self, train, test, feats, horizon, y):
        mu = train[feats].mean()
        Xtr, Xte = _xy(train[feats].fillna(mu), feats), _xy(test[feats].fillna(mu), feats)
        m, s = Xtr.mean(0), Xtr.std(0)
        s[s == 0] = 1
        Z, Zt = (Xtr - m) / s, (Xte - m) / s
        yt = train["y"].to_numpy()
        coef = np.linalg.solve(Z.T @ Z + self.alpha * np.eye(Z.shape[1]), Z.T @ (yt - yt.mean()))
        return _clip(Zt @ coef + yt.mean(), train)


class Sarima(ModelSpec):
    """SARIMA(1,0,1)x(1,0,0,24) on the hourly series up to each issue (statsmodels, state-space).

    Fitted once per fold on the training history, then filtered forward with the parameters held
    fixed up to each issue time (no refit on test data). Exogenous weather turns it into SARIMAX
    once as-of weather runs exist for every training hour (not before)."""

    def __init__(self):
        super().__init__("sarima", "statsmodels")

    def fit_predict(self, train, test, feats, horizon, y):
        import warnings

        from statsmodels.tsa.statespace.sarimax import SARIMAX

        warnings.filterwarnings("ignore", module="statsmodels")  # frequency/convergence notices
        cutoff = train["target_start"].max() + pd.Timedelta(hours=1)
        hist = y[y.index < cutoff].iloc[-24 * 21:]
        model = SARIMAX(hist, order=(1, 0, 1), seasonal_order=(1, 0, 0, 24), trend="c",
                        enforce_stationarity=False, enforce_invertibility=False, missing="drop")
        res = model.fit(disp=False, maxiter=50)
        out = []
        for issue in test.index:
            upto = y[(y.index < issue) & (y.index >= hist.index[0])]
            r = res.apply(upto, refit=False)
            out.append(float(r.forecast(horizon).iloc[-1]))
        return _clip(np.array(out), train)


class Xgb(ModelSpec):
    def __init__(self):
        super().__init__("xgboost", "xgboost")

    def fit_predict(self, train, test, feats, horizon, y):
        import xgboost as xgb  # native API: no scikit-learn dependency

        params = dict(max_depth=4, eta=0.05, subsample=0.8, colsample_bytree=0.8, seed=SEED, nthread=2,
                      objective="reg:squarederror")
        booster = xgb.train(params, xgb.DMatrix(_xy(train, feats), label=train["y"].to_numpy()), num_boost_round=300)
        return _clip(booster.predict(xgb.DMatrix(_xy(test, feats))), train)


class Lgbm(ModelSpec):
    def __init__(self):
        super().__init__("lightgbm", "lightgbm")

    def fit_predict(self, train, test, feats, horizon, y):
        import lightgbm as lgb  # native API: no scikit-learn dependency

        params = dict(objective="regression", num_leaves=15, learning_rate=0.05, bagging_fraction=0.8,
                      bagging_freq=1, feature_fraction=0.8, seed=SEED, verbose=-1, num_threads=2)
        booster = lgb.train(params, lgb.Dataset(_xy(train, feats), label=train["y"].to_numpy()), num_boost_round=300)
        return _clip(booster.predict(_xy(test, feats)), train)


class CatBoost(ModelSpec):
    def __init__(self):
        super().__init__("catboost", "catboost")

    def fit_predict(self, train, test, feats, horizon, y):
        from catboost import CatBoostRegressor

        m = CatBoostRegressor(iterations=300, depth=4, learning_rate=0.05, random_seed=SEED, verbose=False,
                              thread_count=2, allow_writing_files=False)
        m.fit(_xy(train, feats), train["y"].to_numpy())
        return _clip(m.predict(_xy(test, feats)), train)


class InsufficientData(ValueError):
    """Not enough complete history for this model in this fold: a data limit, not a failure."""


class Gru(ModelSpec):
    """Small GRU (hidden 16) on the last 48 hourly values, CPU, fixed epochs; torch only."""

    WINDOW, HIDDEN, EPOCHS = 48, 16, 40

    def __init__(self):
        super().__init__("gru", "torch")

    def fit_predict(self, train, test, feats, horizon, y):
        import torch

        torch.manual_seed(SEED)
        scale = float(train["y"].max()) or 1.0
        series = (y / scale)

        def windows(index):
            xs, keep = [], []
            for i, t in enumerate(index):
                w = series[(series.index < t)].iloc[-self.WINDOW:]
                if len(w) == self.WINDOW and not w.isna().any():
                    xs.append(w.to_numpy(dtype=np.float32))
                    keep.append(i)
            return np.array(xs, dtype=np.float32), keep

        Xtr, ktr = windows(train.index)
        Xte, kte = windows(test.index)
        if len(Xtr) < 48 or not len(Xte):
            raise InsufficientData("not enough complete 48-hour windows")
        ytr = (train["y"].to_numpy()[ktr] / scale).astype(np.float32)

        class Net(torch.nn.Module):
            def __init__(s):
                super().__init__()
                s.gru = torch.nn.GRU(1, self.HIDDEN, batch_first=True)
                s.head = torch.nn.Linear(self.HIDDEN, 1)

            def forward(s, x):
                return s.head(s.gru(x.unsqueeze(-1))[0][:, -1]).squeeze(-1)

        net, opt = Net(), None
        opt = torch.optim.Adam(net.parameters(), lr=0.01)
        xt, yt = torch.from_numpy(Xtr), torch.from_numpy(ytr)
        for _ in range(self.EPOCHS):
            opt.zero_grad()
            loss = torch.nn.functional.l1_loss(net(xt), yt)
            loss.backward()
            opt.step()
        with torch.no_grad():
            p = net(torch.from_numpy(Xte)).numpy() * scale
        out = test["lag1"].to_numpy(dtype=float).copy()  # windows with gaps: no GRU value -> NaN below
        out[:] = np.nan
        out[kte] = p
        return _clip(out, train)


class PowerCurve(ModelSpec):
    """Empirical fleet power curve: isotonic (monotone non-decreasing) regression of hourly MW on the
    as-of forecast hub-height wind speed of the farm cells (``wx_hub_mean``), fitted on the most
    recent ``RECENT_DAYS`` of weather-eligible training rows only. One predictor, no tuning: a
    physically motivated reference that cannot over-fit a few days the way 30+ columns can.
    Recent rows only, because fleet output changed while Ruisi was in its test phase (capacity
    registry, entry "ruisi"); this is a modelling choice, documented, not a capacity correction."""

    RECENT_DAYS = 21
    needs_weather = True

    def __init__(self):
        super().__init__("power_curve", None)

    def fit_predict(self, train, test, feats, horizon, y):
        from forecasting.tournament import WX_PRIMARY

        if WX_PRIMARY not in feats:
            raise InsufficientData("power curve needs the as-of hub-height wind predictor")
        start = train["target_start"].max() - pd.Timedelta(days=self.RECENT_DAYS)
        tr = train[(train["target_start"] > start) & train[WX_PRIMARY].notna()]
        if len(tr) < 48:
            raise InsufficientData("fewer than 48 recent rows with as-of wind")
        knots, values = isotonic(tr[WX_PRIMARY].to_numpy(float), tr["y"].to_numpy(float))
        return _clip(np.interp(test[WX_PRIMARY].to_numpy(float), knots, values), train)


def isotonic(x: np.ndarray, y: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Weighted pool-adjacent-violators fit (QA W81-3: invariant to the order of tied x).

    Identical x values are first aggregated into one point weighted by its count (mean y), so the
    fit depends only on the training multiset. Returns strictly increasing knots (the weighted
    centre of each pooled block) and block means; prediction is linear interpolation between knots
    and flat beyond the ends (np.interp)."""
    ux, inv = np.unique(np.asarray(x, dtype=float), return_inverse=True)
    sums = np.bincount(inv, weights=np.asarray(y, dtype=float))
    counts = np.bincount(inv).astype(float)
    blocks: list[list[float]] = []  # [sum y, count, sum x*count]
    for xi, si, ni in zip(ux, sums, counts, strict=True):
        blocks.append([si, ni, xi * ni])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            s_, n_, xs_ = blocks.pop()
            blocks[-1][0] += s_
            blocks[-1][1] += n_
            blocks[-1][2] += xs_
    knots = np.array([b[2] / b[1] for b in blocks])
    return knots, np.array([b[0] / b[1] for b in blocks])


def WEATHER_SPECS() -> list[ModelSpec]:  # noqa: N802 - mirrors registry()
    """Models that can use weather predictors (persistence, SARIMA and the GRU are univariate)."""
    return [RidgeLags(), Xgb(), Lgbm(), CatBoost(), PowerCurve()]


def registry() -> list[ModelSpec]:
    return [Persistence(), RidgeLags(), Sarima(), Xgb(), Lgbm(), CatBoost(), Gru()]

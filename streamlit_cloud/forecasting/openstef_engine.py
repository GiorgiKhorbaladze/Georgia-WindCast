"""OpenSTEF forecasting engine (LF Energy OpenSTEF 4.x, https://github.com/OpenSTEF/openstef).

Two uses, one adapter:

* **Tournament challenger** (``OpenstefXgb``, ``OpenstefLgbm``): same ``ModelSpec`` interface as
  every other challenger, so OpenSTEF is scored on the SAME independent day folds, horizons,
  issue times and as-of weather as the existing models (``forecasting/tournament.py``).
* **48 h issue** (``issue``): one OpenSTEF model per lead hour 1..48, trained on all complete
  history and appended to the forecast ledger with the same contract as the baselines, so the
  live evaluation and the publication gate (``forecasting/gate.py``) treat it like any model.

Leakage rules (unchanged from the tournament): features for an issue time t use only GSE hours
that ended at or before t and the newest weather run with run <= t and retrieved <= t, read at
the target hour. OpenSTEF's own lag transform is NOT used: it assumes a continuous history up to
the forecast start, while our features are already built per horizon from data known at t.

What OpenSTEF contributes: its forecasters (XGBoost / LightGBM multi-quantile regression), its
wind-power feature transform (``WindPowerFeatureAdder``, a power-curve proxy from hub-height wind),
cyclic/datetime features, scaling and quantile post-processing. Quantiles: P10, P50, P90; the
interval is shown only where its empirical coverage has been validated (see ``validated_band``).

Optional dependency: imported lazily; without it the models report "unavailable".
"""

from __future__ import annotations

import importlib.util
import logging
from datetime import timedelta

import numpy as np
import pandas as pd

from forecasting.mlmodels import SEED, InsufficientData, ModelSpec

OPENSTEF_VERSION = "4.7.1"
QUANTILES = (0.1, 0.5, 0.9)
HUB_SPEED = ("wind_speed_80m", "wind_speed_100m", "wind_speed_120m")
FARM_POINTS = ("kartli_ruisi", "zemo")  # forecasting/features.py ids at the wind farms (east)
MIN_TRAIN_ROWS = 72


def available() -> bool:
    return importlib.util.find_spec("openstef_models") is not None


def _quiet() -> None:
    for name in ("openstef_models", "openstef_core", "openstef_beam"):
        logging.getLogger(name).setLevel(logging.ERROR)


def windspeed(df: pd.DataFrame) -> pd.Series:
    """Mean hub-height wind speed at the wind-farm points, as-of columns ``point:variable``.
    NaN where no as-of weather was known (never filled). Callers pass only the eligible feature
    columns, so a column removed by the tournament's coverage filter can never come back here."""
    cols = [f"{p}:{v}" for p in FARM_POINTS for v in HUB_SPEED if f"{p}:{v}" in df.columns]
    if not cols:
        return pd.Series(np.nan, index=df.index)
    return df[cols].mean(axis=1, skipna=True)


def _frame(rows: pd.DataFrame, feats: list[str], with_target: bool) -> pd.DataFrame:
    """OpenSTEF layout: index = target hour (UTC), column ``load`` = target, plus features known at
    the issue time. Rows are on a regular hourly grid; missing hours stay NaN."""
    out = rows[feats].copy()
    out["windspeed"] = windspeed(rows[feats])  # only from columns that passed the coverage filter (W76-2)
    out.index = pd.DatetimeIndex(rows["target_start"]).tz_convert("UTC")
    out["load"] = rows["y"].to_numpy(dtype=float) if with_target else np.nan
    out = out[~out.index.duplicated(keep="last")].sort_index()
    grid = pd.date_range(out.index.min(), out.index.max(), freq="h")
    return out.reindex(grid)


def build_model(kind: str, horizon_h: int, quantiles=QUANTILES):
    """OpenSTEF ForecastingModel: OpenSTEF transforms + OpenSTEF quantile forecaster.

    Hyper-parameters: the OpenSTEF library defaults (pinball loss, multi-quantile), fixed in advance
    with only the seed set; they are NOT tuned on the tournament's test folds."""
    from openstef_core.mixins import TransformPipeline
    from openstef_core.types import LeadTime, Q
    from openstef_models.models import ForecastingModel
    from openstef_models.transforms.energy_domain import WindPowerFeatureAdder
    from openstef_models.transforms.general import EmptyFeatureRemover, Scaler
    from openstef_models.transforms.postprocessing import QuantileSorter
    from openstef_models.transforms.time_domain import CyclicFeaturesAdder
    from openstef_models.utils.data_split import DataSplitter
    from openstef_models.utils.feature_selection import Exclude

    _quiet()
    qs = [Q(q) for q in quantiles]
    horizons = [LeadTime(timedelta(hours=horizon_h))]
    if kind == "xgboost":
        from openstef_models.models.forecasting.xgboost_forecaster import XGBoostForecaster, XGBoostHyperParams

        forecaster = XGBoostForecaster(quantiles=qs, horizons=horizons, verbosity=0, n_jobs=2,
                                       hyperparams=XGBoostHyperParams(random_state=SEED))
    elif kind == "lgbm":
        from openstef_models.models.forecasting.lgbm_forecaster import LGBMForecaster, LGBMHyperParams

        forecaster = LGBMForecaster(quantiles=qs, horizons=horizons, n_jobs=2, verbosity=-1, random_state=SEED,
                                    hyperparams=LGBMHyperParams())
    else:
        raise ValueError(kind)
    pre = [WindPowerFeatureAdder(windspeed_reference_column="windspeed"), CyclicFeaturesAdder(),
           Scaler(selection=Exclude("load"), method="standard"), EmptyFeatureRemover()]
    return ForecastingModel(preprocessing=TransformPipeline(transforms=pre), forecaster=forecaster,
                            postprocessing=TransformPipeline(transforms=[QuantileSorter()]),
                            target_column="load",
                            data_splitter=DataSplitter(val_fraction=0.0, test_fraction=0.0,
                                                       stratification_fraction=0.0))


CALIBRATION_SHARE = 0.25  # chronological tail of the training rows held out for conformal calibration
MIN_CALIBRATION_ROWS = 100


def _quantile_frame(pred: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame({f"q{int(round(q * 100)):02d}": pred[f"quantile_P{int(round(q * 100)):02d}"]
                         for q in QUANTILES if f"quantile_P{int(round(q * 100)):02d}" in pred.columns})


def _fit(kind: str, rows: pd.DataFrame, feats: list[str], horizon: int):
    from openstef_core.datasets import TimeSeriesDataset

    model = build_model(kind, horizon)
    model.fit(TimeSeriesDataset(_frame(rows, feats, True), sample_interval=timedelta(hours=1)))
    return model


def _predict(model, rows: pd.DataFrame, feats: list[str], with_target: bool):
    from openstef_core.datasets import TimeSeriesDataset

    frame = _frame(rows, feats, with_target)
    return model.predict(TimeSeriesDataset(frame, sample_interval=timedelta(hours=1)),
                         forecast_start=frame.index.min().to_pydatetime())


def calibrator(kind: str, train: pd.DataFrame, feats: list[str], horizon: int):
    """Split-conformal P10/P90 correction (OpenSTEF ConformalizedQuantileCalibrator) fitted on a
    chronological hold-out: a model trained on the earlier rows predicts the later ones. Returns
    None when the hold-out would be smaller than MIN_CALIBRATION_ROWS (no correction, reported)."""
    from openstef_core.types import Q
    from openstef_models.transforms.postprocessing.conformalized_quantile_calibrator import (
        ConformalizedQuantileCalibrator,
    )

    n_cal = int(len(train) * CALIBRATION_SHARE)
    if n_cal < MIN_CALIBRATION_ROWS or len(train) - n_cal < MIN_TRAIN_ROWS:
        return None
    head, tail = train.iloc[:-n_cal], train.iloc[-n_cal:]
    held = _predict(_fit(kind, head, feats, horizon), tail, feats, True)
    cal = ConformalizedQuantileCalibrator(quantiles=[Q(0.1), Q(0.9)], min_calibration_samples=MIN_CALIBRATION_ROWS)
    cal.fit(held)
    return cal


def fit_predict_quantiles(kind: str, train: pd.DataFrame, test: pd.DataFrame, feats: list[str],
                          horizon: int, calibrate: bool = True) -> pd.DataFrame:
    """Train on ``train`` rows, predict ``test`` rows (tournament design rows indexed by issue time).
    Returns columns q10, q50, q90 (+ ``calibrated``) aligned to ``test``; NaN where no value."""
    if test.empty:
        return pd.DataFrame(columns=["q10", "q50", "q90", "calibrated"], index=test.index, dtype=float)
    tr = train.dropna(subset=["y"]).sort_values("target_start")
    if len(tr) < MIN_TRAIN_ROWS:
        raise InsufficientData(f"{len(tr)} training rows < {MIN_TRAIN_ROWS}")
    cal = calibrator(kind, tr, feats, horizon) if calibrate else None
    pred = _predict(_fit(kind, tr, feats, horizon), test, feats, False)
    if cal is not None:
        pred = cal.transform(pred)
    out = _quantile_frame(pred.data)
    out = out.reindex(pd.DatetimeIndex(test["target_start"]).tz_convert("UTC"))
    out.index = test.index
    lo, hi = 0.0, float(tr["y"].max()) * 1.1  # same physical clip as the other challengers
    out = out.clip(lower=lo, upper=hi)
    out["q10"] = np.minimum(out["q10"], out["q50"])  # keep the order after the one-sided corrections
    out["q90"] = np.maximum(out["q90"], out["q50"])
    out["calibrated"] = cal is not None
    return out


class _Openstef(ModelSpec):
    kind = ""

    def __init__(self):
        super().__init__(f"openstef_{self.kind}", "openstef_models")
        self.last_quantiles: list[pd.DataFrame] = []  # per-fold P10/P50/P90, for interval validation

    def fit_predict(self, train, test, feats, horizon, y):
        q = fit_predict_quantiles(self.kind, train, test, feats, horizon)
        q = q.assign(horizon_h=horizon, actual=test["y"].to_numpy(dtype=float))
        self.last_quantiles.append(q)
        return q["q50"].to_numpy(dtype=float)


class OpenstefXgb(_Openstef):
    kind = "xgboost"


class OpenstefLgbm(_Openstef):
    kind = "lgbm"


def interval_report(frames: list[pd.DataFrame], nominal: float = 0.8, min_cases: int = 200,
                    tolerance: float = 0.05) -> dict:
    """Empirical P10-P90 coverage per horizon on out-of-sample folds. The band is 'validated' for a
    horizon only with >= min_cases cases and coverage within ``tolerance`` of the nominal 80 %."""
    if not frames:
        return {}
    df = pd.concat(frames).dropna(subset=["q10", "q90", "actual"])
    out = {}
    for h, g in df.groupby("horizon_h"):
        cov = float(((g["actual"] >= g["q10"]) & (g["actual"] <= g["q90"])).mean())
        out[int(h)] = dict(cases=int(len(g)), coverage=cov, mean_width=float((g["q90"] - g["q10"]).mean()),
                           validated=bool(len(g) >= min_cases and abs(cov - nominal) <= tolerance))
    return out


# ------------------------------------------------------------------ Chronos-2 (zero-shot, CPU)

# Pinned HuggingFace revisions of OpenSTEF's published ONNX exports (Apache-2.0), so the weights
# cannot change under the tournament. Small first: it fits the free GitHub runner comfortably.
CHRONOS_REVISIONS = {"chronos-2-small": "d7743f169215d59270490bfc096bc9454821e8ef",
                     "chronos-2": "d3aa45b0acbedadf69d241954ed1b21167937bae"}
CHRONOS_SIZE = "chronos-2-small"
_BACKENDS: dict = {}


def chronos_available() -> bool:
    return available() and importlib.util.find_spec("openstef_foundation_models") is not None \
        and importlib.util.find_spec("onnxruntime") is not None


def _chronos_backend(size: str = CHRONOS_SIZE):
    """Built once per process (the ONNX session is reused across folds)."""
    if size not in _BACKENDS:
        from openstef_foundation_models.inference.providers import SessionOptionsConfig
        from openstef_foundation_models.models.catalog import Chronos2
        from openstef_foundation_models.presets.forecasting_workflow import OnnxBackendConfig

        ckpt = Chronos2(size).checkpoint(revision=CHRONOS_REVISIONS[size])
        cfg = OnnxBackendConfig(session_options=SessionOptionsConfig(intra_op_num_threads=2, inter_op_num_threads=1))
        _BACKENDS[size] = cfg.build(ckpt)
    return _BACKENDS[size]


def chronos_quantiles(history: pd.Series, issues: pd.DatetimeIndex, horizon: int,
                      size: str = CHRONOS_SIZE, context_hours: int = 24 * 21) -> pd.DataFrame:
    """Zero-shot P10/P50/P90 for the hour [t+h-1, t+h) from the hourly series known at each issue t.

    Context for issue t: hourly values whose hour ended at or before t (missing hours stay missing
    and are masked by the model, never filled). One batched ONNX call per fold."""
    from openstef_core.datasets import ForecastInputDataset
    from openstef_core.types import LeadTime, Q
    from openstef_foundation_models.models.forecasting.chronos2_forecaster import Chronos2Forecaster

    _quiet()
    fc = Chronos2Forecaster(backend=_chronos_backend(size), quantiles=[Q(q) for q in QUANTILES],
                            horizons=[LeadTime(timedelta(hours=horizon))])
    batch, keep = [], []
    for i, t in enumerate(issues):
        ctx = history[(history.index < t) & (history.index >= t - pd.Timedelta(hours=context_hours))]
        if ctx.notna().sum() < 48:
            continue
        grid = pd.date_range(t - pd.Timedelta(hours=context_hours), t + pd.Timedelta(hours=horizon - 1), freq="h")
        frame = pd.DataFrame({"load": ctx.reindex(grid)})  # future rows NaN: nothing beyond t is passed
        batch.append(ForecastInputDataset(frame, sample_interval=timedelta(hours=1), target_column="load",
                                          forecast_start=t.to_pydatetime()))
        keep.append(i)
    out = pd.DataFrame(np.nan, index=issues, columns=["q10", "q50", "q90"])
    for start in range(0, len(batch), 64):
        for j, res in zip(keep[start:start + 64], fc.predict_batch(batch[start:start + 64]), strict=True):
            target = issues[j] + pd.Timedelta(hours=horizon - 1)
            q = _quantile_frame(res.data)
            if target in q.index:
                out.iloc[j] = q.loc[target, ["q10", "q50", "q90"]].to_numpy(dtype=float)
    return out


class OpenstefChronos2(ModelSpec):
    """OpenSTEF Chronos-2 (small, ONNX, CPU): zero-shot, univariate GSE history, no training."""

    def __init__(self):
        super().__init__("openstef_chronos2", "openstef_foundation_models")
        self.last_quantiles: list[pd.DataFrame] = []

    def status(self) -> str:
        return "available" if chronos_available() else "unavailable"

    def fit_predict(self, train, test, feats, horizon, y):
        q = chronos_quantiles(y, pd.DatetimeIndex(test.index), horizon)
        hi = float(train["y"].max()) * 1.1
        q = q.clip(lower=0.0, upper=hi)
        q = q.assign(horizon_h=horizon, actual=test["y"].to_numpy(dtype=float), calibrated=False)
        self.last_quantiles.append(q)
        return q["q50"].to_numpy(dtype=float)


def specs() -> list[ModelSpec]:
    return [OpenstefXgb(), OpenstefLgbm(), OpenstefChronos2()]


# ------------------------------------------------------------------ 48 h issue for the live ledger

ISSUE_HORIZONS = tuple(range(1, 49))  # hourly, 48 h; 72 h only once validated weather coverage allows it
MODEL_VERSION = f"openstef-{OPENSTEF_VERSION}/1"
FEATURE_VERSION = "tournament-design/asof-icon-east/1"


def issue(y: pd.Series, issue_t: pd.Timestamp, cutoff, clock, weather=None, kinds=("xgboost", "lgbm", "chronos2"),
          validated: dict | None = None, horizons=ISSUE_HORIZONS, log=lambda m: None, weather_run=None,
          inputs_sha256: str = "", skip: dict | None = None) -> tuple[list, dict]:
    """Forecast records for the hours [issue_t+h-1, issue_t+h), h in ``horizons``, from data known at
    issue_t (the last complete hour ends at issue_t <= cutoff).

    Timing (QA W76-1): ``clock()`` is read AFTER all predictions are computed; that instant is the
    recorded ``issued_at``, and every hour already over (valid_to <= issued_at) or starting before the
    data cutoff is dropped then, so computation time can never make a record look timelier.

    Inputs: features only from the tournament-eligible columns (W76-2); ``weather_run`` is the run the
    features actually used (as-of issue_t), recorded only on records whose inputs contained weather
    (W76-3). ``skip`` = {model_id: {horizon,...}} already in the ledger for this cutoff (retry only the
    missing keys, W76-4). P10/P90 only for validated (model, horizon) pairs."""
    from forecasting import tournament as T
    from forecasting.contract import ForecastRecord

    validated, skip = validated or {}, skip or {}
    preds: list[tuple] = []  # (model_id, h, q, uses_weather)
    report: dict = {"models": {}, "issue_hour": issue_t.isoformat()}
    started = clock()

    def over(h, at) -> bool:  # target hour starts before the data cutoff or has already ended at ``at``
        start = (issue_t + pd.Timedelta(hours=h - 1)).to_pydatetime()
        return start < cutoff or start + timedelta(hours=1) <= at
    for kind in kinds:
        model_id = f"openstef_{kind}"
        notes: list[str] = []
        errored: list[int] = []
        insufficient: list[int] = []
        expired: list[int] = []
        for h in horizons:
            if h in skip.get(model_id, set()):
                continue
            if over(h, started):  # already terminal before any computation: never run (W76-4)
                expired.append(h)
                continue
            try:
                X = T.design(y, h, weather)
                if issue_t not in X.index:
                    insufficient.append(h)
                    notes.append(f"h={h}: no feature row at issue hour")
                    continue
                row = X.loc[[issue_t]]
                if row["lag1"].isna().any():
                    insufficient.append(h)
                    notes.append(f"h={h}: last hour incomplete")
                    continue
                train = X[(X["target_start"] + pd.Timedelta(hours=1) <= issue_t)].dropna(subset=["y", "lag1"])
                feats = eligible_features(X, train)
                if kind == "chronos2":
                    q = chronos_quantiles(y, pd.DatetimeIndex([issue_t]), h).iloc[0]
                    q = q.clip(lower=0.0, upper=float(train["y"].max()) * 1.1)
                    uses_weather = False
                else:
                    q = fit_predict_quantiles(kind, train, row, feats, h).iloc[0]
                    uses_weather = any(c not in T.BASE_FEATURES for c in feats) and \
                        bool(row[[c for c in feats if c not in T.BASE_FEATURES]].notna().any(axis=None))
            except InsufficientData as exc:  # a data limit, not an error; still an unfilled key
                insufficient.append(h)
                notes.append(f"h={h}: {exc}")
                continue
            except Exception as exc:  # one failing horizon never stops the others
                errored.append(h)
                notes.append(f"h={h}: error {type(exc).__name__}")
                log(f"{model_id} h={h}: {exc}")
                continue
            if not np.isfinite(q["q50"]):
                errored.append(h)
                notes.append(f"h={h}: non-finite")
                continue
            preds.append((model_id, h, q, uses_weather))
        report["models"][model_id] = {"notes": notes[:20], "errored": errored,
                                      "insufficient": insufficient, "expired_before_ready": expired}
    issued = clock()  # forecasts are complete only now
    records = []
    for model_id, h, q, uses_weather in preds:
        start = (issue_t + pd.Timedelta(hours=h - 1)).to_pydatetime()
        if start < cutoff or start + timedelta(hours=1) <= issued:
            report["models"][model_id]["expired_before_ready"].append(h)
            continue  # already observed, or already over when the forecast became available
        band = bool(validated.get(model_id, {}).get(str(h), {}).get("validated"))
        records.append(ForecastRecord(model_id, MODEL_VERSION, FEATURE_VERSION, "1h", issued, cutoff,
                                      weather_run if uses_weather else None, start, start + timedelta(hours=1),
                                      round(float(q["q50"]), 4),
                                      round(float(q["q10"]), 4) if band else None,
                                      round(float(q["q90"]), 4) if band else None, "none", inputs_sha256))
    for m in report["models"].values():  # unfilled keys that ended during computation are terminal too
        for key in ("insufficient", "errored"):
            gone = [h for h in m[key] if over(h, issued)]
            m[key] = [h for h in m[key] if h not in gone]
            m["expired_before_ready"].extend(gone)
        m["expired_before_ready"] = sorted(set(m["expired_before_ready"]))
        m["errors"] = len(m["errored"])
    for model_id, m in report["models"].items():
        m["issued_hours"] = sorted(int((r.valid_from_utc - issue_t.to_pydatetime()) / timedelta(hours=1)) + 1
                                   for r in records if r.model_id == model_id)
    report["issued_at"] = issued.isoformat()
    return records, report


def eligible_features(X: pd.DataFrame, train: pd.DataFrame) -> list[str]:
    """The tournament's rule, identical for every model: base features always; a weather column only
    if known for >= WEATHER_MIN_TRAIN_COVERAGE of the training rows."""
    from forecasting import tournament as T

    return [c for c in X.columns if c not in ("y", "target_start")
            and (c in T.BASE_FEATURES or train[c].notna().mean() >= T.WEATHER_MIN_TRAIN_COVERAGE)]

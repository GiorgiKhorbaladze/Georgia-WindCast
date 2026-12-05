"""Challenger tournament (Issue #57, stage II): every model on the same independent day folds.

Target: hourly mean GSE MW (only hours with all 20 periods stored). Issue time t is an hour
boundary; a forecast for horizon h targets the hour [t+h-1, t+h). Features use only data known at
t: GSE hours ending <= t and, when weather is used, a run with run <= t and retrieved <= t.

Rolling origin by local day: for every test day D (after MIN_TRAIN_DAYS), each model is trained
only on rows whose target hour ended before D begins, then predicts every issue of D. Scores are
computed on cases that ALL available models predicted. The unit of independence is the day: a
bucket with N forecasts but d days is reported as d independent days, and the skill interval is a
day-block bootstrap. Below MIN_DAYS the result is "insufficient_evidence" and nothing is ranked.

Optional libraries (statsmodels, xgboost, lightgbm, catboost, torch) are imported lazily; a model
whose library is missing is reported as "unavailable", never silently dropped.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from forecasting.contract import GSE_PERIOD
from forecasting.mlmodels import InsufficientData, ModelSpec, registry

TZ = ZoneInfo("Asia/Tbilisi")
HORIZONS = (1, 3, 6, 24)
LAGS = (1, 2, 3, 6, 12, 24)
MIN_TRAIN_DAYS = 5
MIN_DAYS = 14
BOOTSTRAP = 300


def hourly(obs: pd.Series) -> pd.Series:
    """Mean MW per hour [start, start+1h) from complete hours only (20 of 20 periods)."""
    start = (obs.index - GSE_PERIOD).floor("h")
    g = obs.groupby(start).agg(["mean", "size"])
    s = g.loc[g["size"] == 20, "mean"]
    return s.asfreq("h")  # missing hours stay NaN


def design(y: pd.Series, horizon: int, weather: WeatherFn | None = None) -> pd.DataFrame:
    """One row per issue time t (index). Columns: features known at t, and target 'y'."""
    t = y.index + pd.Timedelta(hours=1)  # the issue time right after hour y.index is complete
    X = pd.DataFrame(index=t)
    for lag in LAGS:
        X[f"lag{lag}"] = y.shift(lag - 1).to_numpy()  # lag1 = the hour that ended at t
    X["mean6"] = y.rolling(6, min_periods=6).mean().to_numpy()
    X["diff1"] = (y - y.shift(1)).to_numpy()
    target_start = t + pd.Timedelta(hours=horizon - 1)
    hours = target_start.tz_convert(TZ).hour
    X["hour_sin"], X["hour_cos"] = np.sin(2 * np.pi * hours / 24), np.cos(2 * np.pi * hours / 24)
    X["y"] = y.reindex(target_start).to_numpy()
    X["target_start"] = target_start
    if weather is not None:
        W = weather(pd.DatetimeIndex(t), pd.DatetimeIndex(target_start))
        X = X.join(W, how="left")
    return X


WeatherFn = Callable[[pd.DatetimeIndex, pd.DatetimeIndex], pd.DataFrame]


RAW_VARIABLES = ("wind_speed_10m", "wind_speed_80m", "wind_speed_100m", "wind_speed_120m",
                 "temperature_2m", "pressure_msl", "precipitation", "relative_humidity_2m")
# Hub-height wind by preference: ICON stores 80/120 m, GFS and ECMWF 100 m, Visual Crossing 10 m only.
HUB_VARIABLES = ("wind_speed_120m", "wind_speed_100m", "wind_speed_80m")
TARGET_POINTS = ("kartli_ruisi", "zemo")  # the farm cells (Kartli and Ruisi share one ICON cell)
WX_PRIMARY = "wx_hub_mean"  # a weather row is "known" when this predictor exists for its target hour
INTERPOLATE_MAX_STEP_H = 3  # time interpolation only between stored steps of ONE run at most 3 h apart
_NO_INTERPOLATION = ("wind_direction", "precipitation", "rain")  # angles and per-step amounts


def _uv(speed: pd.Series, direction: pd.Series) -> tuple[pd.Series, pd.Series]:
    """Meteorological convention: direction is where the wind comes FROM."""
    rad = np.deg2rad(direction)
    return -speed * np.sin(rad), -speed * np.cos(rad)


def run_table(long: pd.DataFrame, max_step_h: int = INTERPOLATE_MAX_STEP_H) -> pd.DataFrame:
    """One stored run as a wide hourly table (index valid_utc, columns (point, variable)).

    Wind components u/v are added wherever speed and direction exist. Sources stored at 3-hourly
    steps (GFS, ECMWF) are interpolated linearly IN TIME between two finite values of the SAME run
    and the SAME (point, variable), only where those two values are at most ``max_step_h`` apart
    (QA W81-2: never judged from other columns' timestamps); never extrapolated. Nothing is taken from another run,
    from observations or from later data; angles and per-step amounts are never interpolated
    (u/v carry the direction), so they stay NaN between steps."""
    w = long.pivot_table(index="valid_utc", columns=["point", "variable"], values="value")
    w.index = pd.DatetimeIndex(w.index)
    w = w.sort_index()
    for point in {c[0] for c in w.columns}:
        for speed in ("wind_speed_10m", *HUB_VARIABLES):
            direction = speed.replace("speed", "direction")
            if (point, speed) in w.columns and (point, direction) in w.columns:
                w[(point, speed.replace("wind_speed", "u"))], w[(point, speed.replace("wind_speed", "v"))] = \
                    _uv(w[(point, speed)], w[(point, direction)])
    if len(w.index) < 2 or (np.diff(w.index.asi8) == 3_600_000_000_000).all():
        return w
    full = pd.date_range(w.index[0], w.index[-1], freq="h")
    out = w.reindex(full)
    limit = max_step_h * 3_600_000_000_000
    t = full.asi8.astype(float)
    for c in out.columns:
        if any(c[1].startswith(x) for x in _NO_INTERPOLATION):
            continue
        v = out[c].to_numpy(dtype=float)
        ok = np.isfinite(v)
        if ok.sum() < 2:
            continue
        # QA W81-2: brackets and gap length per (point, variable) from ITS OWN finite values, so a
        # column missing a stored step is never bridged across more than max_step_h hours.
        ft, fv = t[ok], v[ok]
        pos = np.searchsorted(ft, t, side="right")
        inside = ~ok & (pos > 0) & (pos < len(ft))
        lo, hi = np.clip(pos - 1, 0, len(ft) - 1), np.clip(pos, 0, len(ft) - 1)
        fill = inside & ((ft[hi] - ft[lo]) <= limit)
        if fill.any():
            frac = (t[fill] - ft[lo[fill]]) / (ft[hi[fill]] - ft[lo[fill]])
            v[fill] = fv[lo[fill]] + frac * (fv[hi[fill]] - fv[lo[fill]])
            out[c] = v
    return out


def weather_features(runs: list, load: Callable, regions: tuple[str, ...]) -> WeatherFn:
    """As-of weather predictors: for issue t, the newest run with run <= t and retrieved <= t,
    read at the target hour. Raw columns ``point:variable`` plus derived, physically motivated
    predictors (``wx_``): hub-height speed and u/v per point, the farm-cell mean hub speed
    (``wx_hub_mean``), its 3-hour change within the same run (``wx_dhub3_mean``, a forecast ramp
    signal) and, with the west, the west-minus-east sea-level pressure difference."""
    from forecasting.features import POINTS, asof

    cache: dict = {}
    pts = [p for p in POINTS if p.region in regions]
    west = [p.id for p in POINTS if p.region == "west"]
    east = [p.id for p in POINTS if p.region == "east"]

    def wide(run):
        if run not in cache:
            cache[run] = run_table(load(run.run_utc))
        return cache[run]

    def hub(rec, point):
        for var in HUB_VARIABLES:
            v = rec.get((point, var), np.nan)
            if np.isfinite(v):
                return v, var.replace("wind_speed", "")
        return np.nan, None

    def fn(issues: pd.DatetimeIndex, targets: pd.DatetimeIndex) -> pd.DataFrame:
        rows = []
        for t, v in zip(issues, targets, strict=True):
            run = asof(runs, t.to_pydatetime())
            row: dict = {}
            if run is not None:
                w = wide(run)
                if v in w.index:
                    rec = w.loc[v]
                    before = w.loc[v - pd.Timedelta(hours=3)] if v - pd.Timedelta(hours=3) in w.index else None
                    for p in pts:
                        for var in RAW_VARIABLES:
                            row[f"{p.id}:{var}"] = rec.get((p.id, var), np.nan)
                        speed, suffix = hub(rec, p.id)
                        row[f"wx_hub:{p.id}"] = speed
                        if suffix:
                            row[f"wx_u:{p.id}"] = rec.get((p.id, f"u{suffix}"), np.nan)
                            row[f"wx_v:{p.id}"] = rec.get((p.id, f"v{suffix}"), np.nan)
                    farm = [hub(rec, i)[0] for i in TARGET_POINTS if any(p.id == i for p in pts)]
                    if farm and np.isfinite(farm).any():
                        row[WX_PRIMARY] = float(np.nanmean(farm))
                        if before is not None:
                            prior = [hub(before, i)[0] for i in TARGET_POINTS if any(p.id == i for p in pts)]
                            if np.isfinite(prior).any():
                                row["wx_dhub3_mean"] = row[WX_PRIMARY] - float(np.nanmean(prior))
                    if "west" in regions:
                        wp = [rec.get((i, "pressure_msl"), np.nan) for i in west]
                        ep = [rec.get((i, "pressure_msl"), np.nan) for i in east]
                        if np.isfinite(wp).any() and np.isfinite(ep).any():
                            row["dp_west_east"] = float(np.nanmean(wp) - np.nanmean(ep))
                        pw = [rec.get((i, "precipitation"), np.nan) for i in west]
                        if np.isfinite(pw).any():
                            row["precip_west"] = float(np.nansum(pw))
            rows.append(row)
        return pd.DataFrame(rows, index=issues)

    return fn


@dataclass
class Fold:
    day: object
    train: pd.DataFrame
    test: pd.DataFrame


def folds(X: pd.DataFrame, min_train_days: int = MIN_TRAIN_DAYS) -> list[Fold]:
    days = sorted(set(pd.DatetimeIndex(X.index).tz_convert(TZ).date))
    out = []
    for d in days[min_train_days:]:
        start = pd.Timestamp(d).tz_localize(TZ).tz_convert("UTC")
        test = X[(X.index >= start) & (X.index < start + pd.Timedelta(days=1))]
        train = X[X["target_start"] + pd.Timedelta(hours=1) <= start]  # target ended before D: no leakage
        out.append(Fold(d, train, test))
    return out


BASE_FEATURES = {f"lag{lag}" for lag in LAGS} | {"mean6", "diff1", "hour_sin", "hour_cos"}
WEATHER_MIN_TRAIN_COVERAGE = 0.8  # a weather column is used only if known for >= 80 % of training rows
# Weather variants train on the weather-eligible window (rows whose as-of run existed) and need at
# least this many distinct target days there; the 80 % column rule then applies INSIDE that window.
WEATHER_MIN_TRAIN_DAYS = 7
MIN_MODEL_COVERAGE = 0.5  # a model enters the common cohort only with predictions for >= 50 % of cases


def run(obs: pd.Series, specs: list[ModelSpec] | None = None, weather: pd.DataFrame | None = None,
        horizons: tuple[int, ...] = HORIZONS, log: Callable[[str], None] = lambda m: None) -> dict:
    """Failure isolation: an exception, a non-finite prediction or missing training weather of one
    model never stops the others or the report; each is recorded in ``status``/``notes``."""
    specs = specs if specs is not None else registry()
    y = hourly(obs)
    status = {s.model_id: s.status() for s in specs}
    notes: dict[str, list[str]] = {}
    available = [s for s in specs if status[s.model_id] == "available"]
    preds = []
    weather_used: dict[int, dict[str, int]] = {}  # horizon -> column -> number of folds that used it
    for h in horizons:
        X = design(y, h, weather)
        feats = [c for c in X.columns if c not in ("y", "target_start")]
        for fold in folds(X):
            train = fold.train.dropna(subset=["y", "lag1"])
            test = fold.test.dropna(subset=["y", "lag1"])
            if len(train) < 48 or test.empty:
                continue
            # Weather columns only when the TRAINING rows actually had them (never filled with zeros
            # or with statistics of later rows); columns without coverage are dropped for this fold.
            fold_feats = [c for c in feats if c in BASE_FEATURES
                          or train[c].notna().mean() >= WEATHER_MIN_TRAIN_COVERAGE]
            # Every fold counts (the first fold alone would always report no weather: QA audit 04.12.2026).
            used_h = weather_used.setdefault(h, {})
            for c in fold_feats:
                if c not in BASE_FEATURES:
                    used_h[c] = used_h.get(c, 0) + 1
            for spec in available:
                try:
                    p = np.asarray(spec.fit_predict(train, test, fold_feats, h, y), dtype=float)
                except InsufficientData as exc:  # data limit in this fold: a note, not an error status
                    notes.setdefault(spec.model_id, []).append(f"h={h} {fold.day}: skipped, {exc}")
                    continue
                except Exception as exc:  # a failing challenger is reported, the others continue
                    status[spec.model_id] = f"error: {type(exc).__name__}"
                    log(f"{spec.model_id} h={h} {fold.day}: {exc}")
                    continue
                bad = ~np.isfinite(p)
                if bad.any():
                    notes.setdefault(spec.model_id, []).append(f"h={h} {fold.day}: {int(bad.sum())} non-finite predictions dropped")
                for issue, target_start, actual, pred, b in zip(test.index, test["target_start"], test["y"], p, bad, strict=True):
                    if not b:
                        preds.append((spec.model_id, h, fold.day, issue, target_start, float(actual), float(pred)))
    df = pd.DataFrame(preds, columns=["model_id", "horizon_h", "day", "issue", "target_start", "actual", "pred"])
    scores, excluded = score(df, models=[s.model_id for s in available], with_excluded=True)
    return {"status": status, "notes": notes, "excluded": excluded, "weather_features": weather_used,
            "predictions": df, "scores": scores}


def run_weather(obs: pd.Series, weather: WeatherFn, base: pd.DataFrame, specs: list[ModelSpec] | None = None,
                horizons: tuple[int, ...] = HORIZONS, log: Callable[[str], None] = lambda m: None,
                require: tuple[str, ...] = ()) -> dict:
    """Weather ablation on the weather-eligible window (forecast-accuracy audit, 04.12.2026).

    Why: the archive's GSE history starts 30.10.2026 and as-of weather runs start weeks later, so
    with an expanding training window the 80 % rule over ALL training rows could not pass before
    weather history was >= 80 % of the GSE history (about February 2027): every weather column was
    dropped in every fold. Here, per fold:

    * training rows = rows whose as-of weather exists (``WX_PRIMARY`` known) and whose target ended
      before the test day; at least ``WEATHER_MIN_TRAIN_DAYS`` distinct target days, else skipped;
    * a weather column is used only if known for >= 80 % of THOSE rows (threshold unchanged);
    * the scored cohort is the test issues that had as-of weather; every model is scored on exactly
      these cases: the GSE-only models from ``base`` (trained on the full history, identical to the
      gse_only variant), ``<id>@wxwin`` (GSE-only features on the weather window: isolates the
      effect of the shorter, more recent window) and ``<id>+wx`` (GSE + weather on the window).
    ``require``: further predictors a row must have to belong to the window (the spatial ablation
    requires the west-east pressure difference, so it is not silently the local variant on runs
    that lack the western points). Never filled with zeros or with later statistics; a row
    without weather is not scored here."""
    from forecasting.mlmodels import WEATHER_SPECS

    specs = specs if specs is not None else WEATHER_SPECS()
    y = hourly(obs)
    status = {s.model_id: s.status() for s in specs}
    notes: dict[str, list[str]] = {}
    available = [s for s in specs if status[s.model_id] == "available"]
    preds, cohort = [], []
    used: dict[int, dict[str, int]] = {}
    folds_info: dict[int, dict] = {}
    for h in horizons:
        X = design(y, h, weather)
        info = folds_info.setdefault(h, {"folds": 0, "folds_with_weather": 0, "skipped": {}, "train_days": []})
        need = [WX_PRIMARY, *require]
        if any(c not in X.columns for c in need):
            info["skipped"]["no as-of weather at any target hour"] = len(folds(X))
            continue
        known = X[need].notna().all(axis=1)
        feats = [c for c in X.columns if c not in ("y", "target_start")]
        base_feats = [c for c in feats if c in BASE_FEATURES]
        for fold in folds(X):
            info["folds"] += 1
            train = fold.train.dropna(subset=["y", "lag1"])
            test = fold.test.dropna(subset=["y", "lag1"])
            tw, te = train[known.reindex(train.index).to_numpy()], test[known.reindex(test.index).to_numpy()]
            days = len(set(pd.DatetimeIndex(tw["target_start"]).tz_convert(TZ).date))
            reason = ("no test issue with as-of weather" if te.empty else
                      f"< {WEATHER_MIN_TRAIN_DAYS} weather training days" if days < WEATHER_MIN_TRAIN_DAYS else
                      "< 48 weather training rows" if len(tw) < 48 else None)
            if reason:
                info["skipped"][reason] = info["skipped"].get(reason, 0) + 1
                continue
            info["folds_with_weather"] += 1
            info["train_days"].append(days)
            fold_feats = [c for c in feats if c in BASE_FEATURES or tw[c].notna().mean() >= WEATHER_MIN_TRAIN_COVERAGE]
            used_h = used.setdefault(h, {})
            for c in fold_feats:
                if c not in BASE_FEATURES:
                    used_h[c] = used_h.get(c, 0) + 1
            cohort.extend((h, issue) for issue in te.index)
            for spec in available:
                runs_ = [("+wx", fold_feats)] + ([("@wxwin", base_feats)] if not spec.needs_weather else [])
                for suffix, fs in runs_:
                    mid = spec.model_id + suffix
                    try:
                        p = np.asarray(spec.fit_predict(tw, te, fs, h, y), dtype=float)
                    except InsufficientData as exc:
                        notes.setdefault(mid, []).append(f"h={h} {fold.day}: skipped, {exc}")
                        continue
                    except Exception as exc:
                        status[spec.model_id] = f"error: {type(exc).__name__}"
                        log(f"{mid} h={h} {fold.day}: {exc}")
                        continue
                    bad = ~np.isfinite(p)
                    if bad.any():
                        notes.setdefault(mid, []).append(f"h={h} {fold.day}: {int(bad.sum())} non-finite predictions dropped")
                    for issue, ts, actual, pred, b in zip(te.index, te["target_start"], te["y"], p, bad, strict=True):
                        if not b:
                            preds.append((mid, h, fold.day, issue, ts, float(actual), float(pred)))
    cols = ["model_id", "horizon_h", "day", "issue", "target_start", "actual", "pred"]
    wx = pd.DataFrame(preds, columns=cols)
    keys = pd.DataFrame(cohort, columns=["horizon_h", "issue"])
    b = base.merge(keys, on=["horizon_h", "issue"], how="inner")[cols] if len(keys) and len(base) else base.iloc[0:0]
    df = pd.concat([b, wx], ignore_index=True)
    models = sorted(set(b["model_id"])) + sorted(set(wx["model_id"]))
    scores, excluded = score(df, models=models, with_excluded=True)
    for info in folds_info.values():
        td = info.pop("train_days")
        info["weather_train_days"] = [min(td), max(td)] if td else None
    return {"status": status, "notes": notes, "excluded": excluded, "weather_features": used,
            "weather_folds": folds_info, "predictions": df, "scores": scores}


def score(df: pd.DataFrame, reference: str = "persistence", seed: int = 57, models: list[str] | None = None,
          with_excluded: bool = False):
    """Common-cohort scores. A model is eligible for a horizon if it predicted >= MIN_MODEL_COVERAGE of
    that horizon's cases; ineligible or absent models are listed in ``excluded`` instead of dropping
    the cohort (or raising). Eligible models are compared on exactly the same cases."""
    out: list[dict] = []
    excluded: list[dict] = []
    if df.empty:
        if models:
            excluded = [dict(model_id=m, reason="no predictions") for m in models]
        return (out, excluded) if with_excluded else out
    rng = np.random.default_rng(seed)
    for h, g in df.groupby("horizon_h"):
        cases = g.drop_duplicates(["issue"]).set_index("issue")
        n_cases = len(cases)
        counts = g.groupby("model_id")["issue"].nunique()
        candidates = sorted(set(models or []) | set(counts.index))
        eligible = [m for m in candidates if counts.get(m, 0) >= MIN_MODEL_COVERAGE * n_cases]
        for m in candidates:
            if m not in eligible:
                excluded.append(dict(horizon_h=int(h), model_id=m, predicted=int(counts.get(m, 0)), cases=n_cases,
                                     reason="insufficient prediction coverage"))
        if not eligible:
            continue
        wide = g[g["model_id"].isin(eligible)].pivot_table(index=["issue", "day"], columns="model_id", values="pred")
        wide = wide.reindex(columns=eligible).dropna()  # common cases of the eligible models only
        if wide.empty:
            excluded.extend(dict(horizon_h=int(h), model_id=m, reason="no common cases") for m in eligible)
            continue
        a = cases["actual"].reindex(wide.index.get_level_values("issue")).to_numpy()
        days = wide.index.get_level_values("day")
        n_days = len(set(days))
        err = {m: wide[m].to_numpy() - a for m in eligible}
        for m in eligible:
            e = err[m]
            row = dict(horizon_h=int(h), model_id=m, cases=int(len(e)), independent_days=n_days,
                       mae=float(np.abs(e).mean()), rmse=float(math.sqrt((e**2).mean())), bias=float(e.mean()))
            if m != reference and reference in err:
                ref = np.abs(err[reference])
                row["skill"] = float(1 - np.abs(e).mean() / ref.mean()) if ref.mean() > 0 else None
                row["skill_90ci"] = _day_bootstrap(np.abs(e), ref, np.asarray(days), rng)
            else:
                row["skill"], row["skill_90ci"] = None, None
            row["evidence"] = "sufficient" if n_days >= MIN_DAYS else "insufficient_evidence"
            out.append(row)
    out = sorted(out, key=lambda r: (r["horizon_h"], r["mae"]))
    return (out, excluded) if with_excluded else out


def _day_bootstrap(abs_e: np.ndarray, abs_ref: np.ndarray, days: np.ndarray, rng) -> list[float] | None:
    uniq = np.unique(days)
    if len(uniq) < 2:
        return None
    idx = {d: np.where(days == d)[0] for d in uniq}
    vals = []
    for _ in range(BOOTSTRAP):
        pick = np.concatenate([idx[d] for d in rng.choice(uniq, size=len(uniq), replace=True)])
        r = abs_ref[pick].mean()
        if r > 0:
            vals.append(1 - abs_e[pick].mean() / r)
    return [float(np.quantile(vals, 0.05)), float(np.quantile(vals, 0.95))] if vals else None

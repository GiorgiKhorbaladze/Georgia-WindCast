"""Day-Ahead forecast contract ``day-ahead/1`` (forecast-accuracy assignment, 04.12.2026).

Definition
----------
* Issue: once a day at the fixed reference time 12:00 Asia/Tbilisi (UTC+4, no DST): 08:00 UTC.
* Delivery day: the next local calendar day, 00:00-24:00 Asia/Tbilisi = 24 hourly intervals
  [start, start + 1 h), i.e. 20:00 UTC on the issue day to 20:00 UTC on the delivery day.
  Leads from the issue: 12 h (first interval start) to 36 h (last interval end).
* Value: hourly mean MW. Daily energy MWh = sum of the 24 hourly means x 1 h.
* Data cutoff: the end of the last complete GSE hour (20 of 20 three-minute periods) at or before
  the issue. Weather: the newest as-of run with run <= issue AND retrieved <= issue.

Three concepts are never mixed (each has its own file and its own ``kind``):
* ``backtest``: simulated past issue from causally available inputs, recomputed from the archive;
* ``live``: genuinely issued before the delivery day, append-only ledger, never rewritten;
* both follow this same Day-Ahead definition; the rolling 1/3/6/24 h tournament is separate.

A live issue that runs after the reference time keeps its REAL issue time and is classified
``late`` (after 30 minutes) or, once the delivery day has begun, not issued (``expired``). It is
never backdated. Evidence status: ``insufficient_evidence`` / ``experimental`` /
``validated_for_research``; there is no operational status (no approved acceptance standard).

Limits stated explicitly (QA W81, 04.12.2026):
* A backtest is a LATEST-ARCHIVE HINDCAST. GSE values are masked by their interval label (only
  hours ended at or before the cutoff), but the archive keeps no per-value first-retrieval or
  revision history here, so it is NOT verified that each GSE value was already available at the
  simulated issue (late backfill or a revision is possible). Weather inputs ARE as-of (run and
  retrieval time both checked). Live issues use the data actually held at issue time.
* Storage is not private: the forecast-data branch of this repository is public. Backtest
  evaluation files (past hours) are written there by the daily tournament job. Live issues are
  SEALED (forecasting/day_ahead_seal.py, commit-reveal): at issue only a header without MW values,
  the SHA-256 commitment and the encrypted forecast are written there; the MW values reach the
  live ledger only after the delivery day has ended. The recorded issue time is the real one
  (scheduled 12:00 Tbilisi, later if the run was late). PUBLISH_FORECAST only controls the website.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from forecasting import tournament as T
from forecasting.mlmodels import InsufficientData, ModelSpec

CONTRACT = "day-ahead/1"
TZ = ZoneInfo("Asia/Tbilisi")
ISSUE_LOCAL = time(12, 0)
HOURS = 24
LEADS = tuple(range(12, 12 + HOURS))  # hours from the reference issue to each interval START
MAX_CUTOFF_AGE_H = 6  # the last complete GSE hour may end up to 6 h before the issue
DESIGN_LEADS = tuple(range(12, 12 + HOURS + MAX_CUTOFF_AGE_H))  # leads seen in training
LATE_AFTER = timedelta(minutes=30)
LAGS = (1, 2, 3, 6, 12, 24)
BASE_FEATURES = [f"lag{k}" for k in LAGS] + ["mean6", "mean24", "hour_sin", "hour_cos", "lead"]
MIN_TRAIN_DAYS = 5  # as the tournament: first issue day needs this many earlier local days
MIN_DAYS = 14  # independent issue days before a result is "experimental" rather than insufficient
LIVE_MIN_DAYS = 28  # live evidence for "validated_for_research" (same as the publication gate)
ENERGY_PCT_MIN_MWH = 240.0  # % daily energy error only when actual >= 240 MWh (10 MW mean)
LOW_MW, HIGH_MW = 10.0, 150.0  # regime thresholds on the ACTUAL hourly mean (MW), fixed in advance
RAMP_MW = 50.0  # actual change over 3 h that defines a ramp hour
ELIGIBLE_MIN_VALID_HOURS = 20  # an observed delivery day for the evidence count: >= 20 of 24 valid GSE hours
RELEVANT_MEAN_MW = 10.0  # chart days: actual daily mean >= 10 MW (a near-zero day is not "best")
MAX_WEATHER_RUN_AGE_H = 24  # a weather forecast is issued only from a run at most 24 h old at the cutoff
LEDGER = Path("day_ahead") / "live"


def scheduled_issue(issue_day: date) -> pd.Timestamp:
    return pd.Timestamp(datetime.combine(issue_day, ISSUE_LOCAL), tz=TZ).tz_convert("UTC")


def delivery_hours(issue_day: date) -> pd.DatetimeIndex:
    """UTC starts of the 24 hourly intervals of the next local calendar day."""
    start = pd.Timestamp(datetime.combine(issue_day + timedelta(days=1), time(0)), tz=TZ)
    return pd.date_range(start, periods=HOURS, freq="h").tz_convert("UTC")


# ----------------------------------------------------------------------------- design matrix
def design(y: pd.Series, weather: T.WeatherFn | None = None, leads: tuple[int, ...] = DESIGN_LEADS) -> pd.DataFrame:
    """One row per (hourly issue time t, lead L in LEADS). Features known at t only: GSE hours
    that ended at or before t; weather from the as-of run at t read at the target hour.
    Columns: issue, target_start, lead, features, y (actual target, NaN if incomplete)."""
    t = y.index + pd.Timedelta(hours=1)  # issue right after hour y.index is complete
    base = pd.DataFrame(index=t)
    for k in LAGS:
        base[f"lag{k}"] = y.shift(k - 1).to_numpy()
    base["mean6"] = y.rolling(6, min_periods=6).mean().to_numpy()
    base["mean24"] = y.rolling(24, min_periods=24).mean().to_numpy()
    frames = []
    for lead in leads:
        f = base.copy()
        target = t + pd.Timedelta(hours=lead)
        hours = target.tz_convert(TZ).hour
        f["hour_sin"], f["hour_cos"] = np.sin(2 * np.pi * hours / 24), np.cos(2 * np.pi * hours / 24)
        f["lead"] = float(lead)
        f["target_start"] = target
        f["y"] = y.reindex(target).to_numpy()
        frames.append(f)
    X = pd.concat(frames)
    X.index.name = "issue"
    X = X.reset_index()
    if weather is not None:
        W = weather(pd.DatetimeIndex(X["issue"]), pd.DatetimeIndex(X["target_start"]))
        W.index = X.index
        X = X.join(W)
    return X


# ----------------------------------------------------------------------------- forecasts
@dataclass
class Forecast:
    kind: str  # "backtest" | "live"
    model_id: str
    issue_day: date
    issued_at_utc: pd.Timestamp
    scheduled_issue_utc: pd.Timestamp
    data_cutoff_utc: pd.Timestamp
    mw: list[float]
    weather: dict | None
    timing: str  # "simulated" | "on_time" | "late"
    inputs_sha256: str
    completed_at_utc: pd.Timestamp

    @property
    def target_date(self) -> date:
        return self.issue_day + timedelta(days=1)

    @property
    def forecast_id(self) -> str:
        key = f"{CONTRACT}|{self.kind}|{self.model_id}|{self.target_date.isoformat()}"
        return hashlib.sha256(key.encode()).hexdigest()[:24]

    def record(self) -> dict:
        hours = delivery_hours(self.issue_day)
        return {"contract": CONTRACT, "kind": self.kind, "forecast_id": self.forecast_id,
                "model_id": self.model_id, "model_version": f"{CONTRACT}:{self.model_id}",
                "issued_at_utc": self.issued_at_utc.isoformat(),
                "scheduled_issue_utc": self.scheduled_issue_utc.isoformat(),
                "data_cutoff_utc": self.data_cutoff_utc.isoformat(), "timing": self.timing,
                "target_date": self.target_date.isoformat(), "timezone": "Asia/Tbilisi",
                "target_start_utc": hours[0].isoformat(), "target_end_utc": (hours[-1] + pd.Timedelta(hours=1)).isoformat(),
                "resolution": "hourly mean MW", "hours": [
                    {"start_utc": h.isoformat(), "end_utc": (h + pd.Timedelta(hours=1)).isoformat(), "mw": round(v, 4)}
                    for h, v in zip(hours, self.mw, strict=True)],
                "weather": self.weather, "inputs_sha256": self.inputs_sha256,
                "completed_at_utc": self.completed_at_utc.isoformat()}


def inputs_hash(y: pd.Series, cutoff: pd.Timestamp, model_id: str, weather: dict | None) -> str:
    seen = y[y.index + pd.Timedelta(hours=1) <= cutoff].dropna()
    h = hashlib.sha256()
    h.update(f"{CONTRACT}|{model_id}|{cutoff.isoformat()}|{json.dumps(weather, sort_keys=True)}".encode())
    for t, v in seen.items():
        h.update(f"{t.isoformat()}={v!r};".encode())
    return h.hexdigest()


def climatology(y: pd.Series, issue: pd.Timestamp, targets: pd.DatetimeIndex, days: int = 28) -> np.ndarray:
    """Mean of complete past hours at the same local hour of day, from hours ended <= issue."""
    past = y[(y.index + pd.Timedelta(hours=1) <= issue) & (y.index >= issue - pd.Timedelta(days=days))].dropna()
    by = past.groupby(past.index.tz_convert(TZ).hour).mean()
    overall = float(past.mean()) if len(past) else np.nan
    return np.array([float(by.get(h, overall)) for h in targets.tz_convert(TZ).hour])


def cutoff_for(y: pd.Series, at: pd.Timestamp) -> pd.Timestamp | None:
    """End of the last complete GSE hour at or before ``at`` (None if older than MAX_CUTOFF_AGE_H)."""
    done = y.dropna()
    done = done[done.index + pd.Timedelta(hours=1) <= at]
    if done.empty:
        return None
    c = done.index[-1] + pd.Timedelta(hours=1)
    return c if at - c <= pd.Timedelta(hours=MAX_CUTOFF_AGE_H) else None


def forecast_day(X: pd.DataFrame, y: pd.Series, cutoff: pd.Timestamp, targets: pd.DatetimeIndex,
                 specs: list[ModelSpec], wx_specs: list[ModelSpec], notes: dict) -> dict[str, np.ndarray]:
    """All model forecasts for the 24 delivery hours ``targets`` from data up to ``cutoff``.
    Training rows: target interval ended at or before the cutoff (no later observation)."""
    test = X[(X["issue"] == cutoff) & X["target_start"].isin(targets)].sort_values("target_start")
    if len(test) != HOURS or not np.isfinite(test["lag1"].to_numpy(float)).all():
        notes.setdefault("_issue", []).append(f"{cutoff.isoformat()}: delivery hours or last hour unavailable")
        return {}
    train = X[(X["target_start"] + pd.Timedelta(hours=1) <= cutoff) & X["y"].notna() & X["lag1"].notna()]
    out: dict[str, np.ndarray] = {"persistence": test["lag1"].to_numpy(float),
                                  "climatology": climatology(y, cutoff, pd.DatetimeIndex(test["target_start"]))}
    feats = BASE_FEATURES
    if len(train) >= 48:
        for spec in specs:
            try:
                out[spec.model_id] = np.asarray(spec.fit_predict(train, test, feats, 24, y), dtype=float)
            except InsufficientData as exc:
                notes.setdefault(spec.model_id, []).append(f"{cutoff.date()}: {exc}")
    if wx_specs and T.WX_PRIMARY in X.columns and test[T.WX_PRIMARY].notna().all():
        tw = train[train[T.WX_PRIMARY].notna()]
        days = len(set(pd.DatetimeIndex(tw["target_start"]).tz_convert(TZ).date))
        if days >= T.WEATHER_MIN_TRAIN_DAYS and len(tw) >= 48:
            wcols = [c for c in X.columns if c not in BASE_FEATURES and c not in ("issue", "target_start", "y")
                     and tw[c].notna().mean() >= T.WEATHER_MIN_TRAIN_COVERAGE]
            for spec in wx_specs:
                try:
                    out[spec.model_id + "+wx"] = np.asarray(spec.fit_predict(tw, test, feats + wcols, 24, y), dtype=float)
                except InsufficientData as exc:
                    notes.setdefault(spec.model_id + "+wx", []).append(f"{cutoff.date()}: {exc}")
        else:
            notes.setdefault("_weather", []).append(f"{cutoff.date()}: {days} weather training days")
    return {m: p for m, p in out.items() if np.isfinite(p).all()}


def weather_info(weather_runs: list | None, cutoff: pd.Timestamp, source: str | None, notes: dict) -> tuple[dict | None, bool]:
    """The as-of run (run <= cutoff, retrieved <= cutoff) and whether it is fresh enough."""
    from forecasting.features import asof

    run = asof(weather_runs, cutoff.to_pydatetime()) if weather_runs else None
    if run is None:
        return None, False
    age = (cutoff - pd.Timestamp(run.run_utc)) / pd.Timedelta(hours=1)
    info = {"source": source, "run_utc": run.run_utc.isoformat(), "retrieved_utc": run.retrieved_utc.isoformat(),
            "run_age_h": round(float(age), 2)}
    if age > MAX_WEATHER_RUN_AGE_H:
        notes.setdefault("_weather", []).append(f"{cutoff.date()}: newest as-of run is {age:.0f} h old (stale)")
        return info, False
    return info, True


def backtest(obs: pd.Series, specs: list[ModelSpec], wx_specs: list[ModelSpec], weather: T.WeatherFn | None,
             weather_runs: list | None = None, source: str | None = None) -> tuple[list[Forecast], dict]:
    """Simulated issue at 12:00 local on every day with >= MIN_TRAIN_DAYS earlier days, whose
    delivery day lies inside the archive. Deterministic; recomputed from the archive each time."""
    y = T.hourly(obs)
    X = design(y, weather)
    days = sorted(set(y.dropna().index.tz_convert(TZ).date))
    notes: dict = {}
    out: list[Forecast] = []
    for d in days[MIN_TRAIN_DAYS:]:
        issue = scheduled_issue(d)
        if delivery_hours(d)[-1] > y.index[-1]:
            break  # delivery day not yet over in the archive
        cutoff = cutoff_for(y, issue)
        if cutoff is None:
            notes.setdefault("_issue", []).append(f"{d}: no complete GSE hour within {MAX_CUTOFF_AGE_H} h of the issue")
            continue
        winfo, use_wx = weather_info(weather_runs, cutoff, source, notes)
        for m, p in forecast_day(X, y, cutoff, delivery_hours(d), specs, wx_specs if use_wx else [], notes).items():
            w = winfo if m.endswith("+wx") else None
            out.append(Forecast("backtest", m, d, issue, issue, cutoff, [float(v) for v in p], w, "simulated",
                                inputs_hash(y, cutoff, m, w), issue))
    return out, notes


# ----------------------------------------------------------------------------- live issuance
def prepare_live(obs: pd.Series, now: datetime, clock: Callable[[], datetime], specs: list[ModelSpec],
                 wx_specs: list[ModelSpec], weather: T.WeatherFn | None, weather_runs: list | None,
                 source: str | None) -> dict:
    """The live forecasts of the issue due at ``now`` (nothing is written). ``result`` is "ready"
    with ``forecasts`` (one Forecast per model), or "not_due" / "no_recent_complete_hour" /
    "expired". The issue time is read from ``clock`` AFTER computing, so it is the real time."""
    now_ts = pd.Timestamp(now)
    issue_day = now_ts.tz_convert(TZ).date()
    scheduled = scheduled_issue(issue_day)
    if now_ts < scheduled:
        return {"result": "not_due", "scheduled_issue_utc": scheduled.isoformat()}
    y = T.hourly(obs)
    cutoff = cutoff_for(y, now_ts)
    if cutoff is None:
        return {"result": "no_recent_complete_hour"}
    targets = delivery_hours(issue_day)
    needed = range(max(int((targets[0] - cutoff) / pd.Timedelta(hours=1)), 0),
                   int((targets[-1] - cutoff) / pd.Timedelta(hours=1)) + 1)
    X = design(y, weather, tuple(sorted(set(DESIGN_LEADS) | set(needed))))
    notes: dict = {}
    winfo, use_wx = weather_info(weather_runs, cutoff, source, notes)
    preds = forecast_day(X, y, cutoff, targets, specs, wx_specs if use_wx else [], notes)
    issued_at = pd.Timestamp(clock())
    if issued_at >= targets[0]:
        return {"result": "expired", "issued_at_utc": issued_at.isoformat()}
    timing = "on_time" if issued_at <= scheduled + LATE_AFTER else "late"
    forecasts = []
    for m, pr in preds.items():
        w = winfo if m.endswith("+wx") else None
        forecasts.append(Forecast("live", m, issue_day, issued_at, scheduled, cutoff, [float(v) for v in pr], w,
                                  timing, inputs_hash(y, cutoff, m, w), issued_at))
    return {"result": "ready", "issue_day": issue_day, "scheduled": scheduled, "issued_at": issued_at,
            "cutoff": cutoff, "timing": timing, "forecasts": forecasts, "notes": notes, "weather": winfo}


def issue_live(obs: pd.Series, out_dir: Path, now: datetime, clock: Callable[[], datetime],
               specs: list[ModelSpec], wx_specs: list[ModelSpec], weather: T.WeatherFn | None,
               weather_runs: list | None, source: str | None) -> dict:
    """One immutable Day-Ahead issue per model and delivery day. Runs only at/after the reference
    time; the real issue time (read after computing) is recorded; never rewritten (append-only,
    idempotent by forecast_id); after the delivery day has begun nothing is issued.

    PLAINTEXT ledger at issue time: not used by the live workflow, which issues through
    forecasting.day_ahead_seal (commit-reveal) and writes MW values to this ledger only after the
    delivery day has ended (append_ledger)."""
    p = prepare_live(obs, now, clock, specs, wx_specs, weather, weather_runs, source)
    if p["result"] != "ready":
        return p
    existing = {r["forecast_id"] for r in read_ledger(out_dir)}
    issue_day, issued_at, cutoff, timing, notes = p["issue_day"], p["issued_at"], p["cutoff"], p["timing"], p["notes"]
    new = [f.record() for f in p["forecasts"] if f.forecast_id not in existing]
    path = out_dir / LEDGER / f"{issue_day:%Y-%m}.jsonl"
    if new:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:  # append-only
            for r in new:
                fh.write(json.dumps(r, sort_keys=True) + "\n")
    return {"result": "issued" if new else "already_issued", "timing": timing, "records": len(new),
            "issued_at_utc": issued_at.isoformat(), "data_cutoff_utc": cutoff.isoformat(),
            "target_date": (issue_day + timedelta(days=1)).isoformat(), "notes": notes}


def append_ledger(out_dir: Path, records: list[dict]) -> int:
    """Append records not yet in the ledger (idempotent by forecast_id; never rewrites a line)."""
    existing = {r["forecast_id"] for r in read_ledger(out_dir)}
    new = [r for r in records if r["forecast_id"] not in existing]
    for r in new:
        path = out_dir / LEDGER / f"{date.fromisoformat(r['target_date']) - timedelta(days=1):%Y-%m}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(r, sort_keys=True) + "\n")
    return len(new)


def read_ledger(out_dir: Path) -> list[dict]:
    root = out_dir / LEDGER
    recs = []
    for p in sorted(root.glob("*.jsonl")) if root.exists() else []:
        recs.extend(json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip())
    return recs


# ----------------------------------------------------------------------------- evaluation
def hourly_frame(records: list[dict], y: pd.Series) -> pd.DataFrame:
    """One row per (forecast, delivery hour) with the actual hourly mean (NaN when the GSE hour is
    incomplete: never filled or interpolated)."""
    rows = []
    for r in records:
        for k, h in enumerate(r["hours"]):
            start = pd.Timestamp(h["start_utc"])
            a = y.get(start, np.nan)
            rows.append(dict(model_id=r["model_id"], kind=r["kind"], timing=r["timing"], target_date=r["target_date"],
                             issued_at_utc=r["issued_at_utc"], hour_local=k, start_utc=start, forecast_mw=h["mw"],
                             actual_mw=float(a) if a is not None and np.isfinite(a) else np.nan))
    return pd.DataFrame(rows)


def daily_frame(H: pd.DataFrame) -> pd.DataFrame:
    """Per forecast: valid hours, daily MAE, scheduled and actual MWh (only with 24 valid hours)."""
    rows = []
    for (m, d), g in H.groupby(["model_id", "target_date"]):
        valid = g["actual_mw"].notna()
        e = (g["forecast_mw"] - g["actual_mw"])[valid]
        full = int(valid.sum()) == HOURS
        f_mwh = float(g["forecast_mw"].sum())  # 24 x 1 h intervals: MW x 1 h
        a_mwh = float(g["actual_mw"].sum()) if full else None
        net = None if a_mwh is None else f_mwh - a_mwh
        rows.append(dict(model_id=m, target_date=d, valid_hours=int(valid.sum()), invalid_hours=int((~valid).sum()),
                         mae=float(e.abs().mean()) if len(e) else None, bias=float(e.mean()) if len(e) else None,
                         forecast_mwh=f_mwh, actual_mwh=a_mwh, net_energy_mwh=net,
                         abs_energy_mwh=None if net is None else abs(net),
                         energy_pct=None if net is None or a_mwh < ENERGY_PCT_MIN_MWH else 100 * net / a_mwh,
                         actual_mean_mw=None if a_mwh is None else a_mwh / HOURS))
    return pd.DataFrame(rows)


def _ramp_mask(g: pd.DataFrame) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    a, f = g["actual_mw"].to_numpy(float), g["forecast_mw"].to_numpy(float)
    da, df = np.full(len(a), np.nan), np.full(len(a), np.nan)
    da[3:], df[3:] = a[3:] - a[:-3], f[3:] - f[:-3]  # changes over 3 h INSIDE the delivery day
    return np.isfinite(da) & (np.abs(da) >= RAMP_MW), da, df


RAMP_TIMING_TOLERANCE_H = 1  # a forecast change within +-1 h of the actual ramp hour, same delivery day


def ramp_counts(g: pd.DataFrame) -> dict:
    """Ramp evaluation of ONE delivery day (rows sorted by hour_local), QA 19.12.2026 (Issue #57).

    An actual ramp event is an hour whose ACTUAL 3-hour change is at least RAMP_MW in magnitude,
    both hours inside the delivery day and complete (an incomplete GSE hour gives no change, never a
    filled one; negative GSE readings are used as they are). The event uses the observed future
    and is for evaluation only, never an issue-time predictor. Counts per event:

    * ``sign``: the forecast 3-hour change has the same sign (pure direction);
    * ``sign_half``: same sign AND at least half the actual magnitude (the former
      ``direction_hit_rate``, which was not pure direction);
    * ``sign_half_tol``: ``sign_half`` at the event hour or within +-RAMP_TIMING_TOLERANCE_H inside
      the same delivery day;
    * ``magnitude_abs_err``: |forecast change - actual change|.

    A forecast ramp is an hour whose FORECAST 3-hour change is at least RAMP_MW where the actual
    change is defined; it is a false positive when no actual event of the same sign lies within
    +-RAMP_TIMING_TOLERANCE_H."""
    mask, da, df = _ramp_mask(g)
    tol = RAMP_TIMING_TOLERANCE_H
    n = len(da)
    out = dict(events=0, up=0, down=0, sign=0, sign_half=0, sign_half_tol=0, up_sign_half=0, down_sign_half=0,
               magnitude_abs_err=[], event_abs_err=[], forecast_ramps=0, false_positives=0)
    err = (g["forecast_mw"] - g["actual_mw"]).to_numpy(float)

    def near(j):
        return [k for k in range(j - tol, j + tol + 1) if 0 <= k < n]

    for i in np.where(mask)[0]:
        s = np.sign(da[i])
        half = lambda k: np.isfinite(df[k]) and np.sign(df[k]) == s and abs(df[k]) >= 0.5 * abs(da[i])  # noqa: E731
        out["events"] += 1
        out["up" if s > 0 else "down"] += 1
        out["sign"] += int(np.sign(df[i]) == s)
        h = half(i)
        out["sign_half"] += int(h)
        out["up_sign_half" if s > 0 else "down_sign_half"] += int(h)
        out["sign_half_tol"] += int(any(half(k) for k in near(i)))
        out["magnitude_abs_err"].append(abs(df[i] - da[i]))
        out["event_abs_err"].append(abs(err[i]))
    for j in np.where(np.isfinite(df) & np.isfinite(da) & (np.abs(df) >= RAMP_MW))[0]:
        out["forecast_ramps"] += 1
        out["false_positives"] += int(not any(mask[k] and np.sign(da[k]) == np.sign(df[j]) for k in near(j)))
    return out


def ramp_summary(days: list[dict]) -> dict:
    """Sum of ramp_counts over delivery days; every rate is None when its denominator is zero."""
    tot = {k: (sum((d[k] for d in days), []) if isinstance(days[0][k], list) else sum(d[k] for d in days))
           for k in days[0]} if days else {}
    rate = lambda a, b: _f(a / b) if b else None  # noqa: E731
    ev = tot.get("events", 0)
    return dict(
        hours=ev, events=ev, up=tot.get("up", 0), down=tot.get("down", 0),
        mae=_f(np.mean(tot["event_abs_err"])) if ev else None,
        sign_hit_rate=rate(tot.get("sign", 0), ev),
        sign_and_half_magnitude_hit_rate=rate(tot.get("sign_half", 0), ev),
        sign_and_half_magnitude_hit_rate_tol1h=rate(tot.get("sign_half_tol", 0), ev),
        up_sign_and_half_magnitude_hit_rate=rate(tot.get("up_sign_half", 0), tot.get("up", 0)),
        down_sign_and_half_magnitude_hit_rate=rate(tot.get("down_sign_half", 0), tot.get("down", 0)),
        magnitude_mae=_f(np.mean(tot["magnitude_abs_err"])) if ev else None,
        forecast_ramps=tot.get("forecast_ramps", 0), false_positives=tot.get("false_positives", 0),
        false_positive_share=rate(tot.get("false_positives", 0), tot.get("forecast_ramps", 0)),
        definition=f"actual |3 h change| >= {RAMP_MW:g} MW inside the delivery day; sign = direction only; "
                   f"sign_and_half_magnitude = same sign and >= 50% of the actual change; tol1h = within "
                   f"+-{RAMP_TIMING_TOLERANCE_H} h; false positive = forecast |3 h change| >= {RAMP_MW:g} MW "
                   f"without a same-sign actual event within +-{RAMP_TIMING_TOLERANCE_H} h")


def metrics(H: pd.DataFrame, models: list[str], reference: str = "persistence", seed: int = 57,
            min_days: int = MIN_DAYS) -> dict:
    """Common cohort (QA W81-1): delivery days on which EVERY listed model issued AND that were
    actually observed: at least ELIGIBLE_MIN_VALID_HOURS complete GSE hours. Only these eligible
    observed days count as independent days for the evidence thresholds; issued days that are
    still pending or wholly/partly unobserved are reported in ``day_counts`` and never advance
    the 14- or 28-day thresholds. Scores use the valid hours of the eligible days."""
    sub = H[H["model_id"].isin(models)]
    issued = set.intersection(*[set(sub.loc[sub.model_id == m, "target_date"]) for m in models]) if models else set()
    hrs = sub[sub["target_date"].isin(issued)].drop_duplicates(["target_date", "hour_local"])
    valid = hrs.groupby("target_date")["actual_mw"].apply(lambda s: int(s.notna().sum())) if len(hrs) else pd.Series(dtype=int)
    days = {d for d, n in valid.items() if n >= ELIGIBLE_MIN_VALID_HOURS}
    counts = {"issued": len(issued), "eligible_observed": len(days), "complete_24h": int((valid == HOURS).sum()),
              "partial_below_threshold": int(((valid > 0) & (valid < ELIGIBLE_MIN_VALID_HOURS)).sum()),
              "partial_eligible": int(((valid >= ELIGIBLE_MIN_VALID_HOURS) & (valid < HOURS)).sum()),
              "zero_valid_or_pending": int((valid == 0).sum()), "min_valid_hours": ELIGIBLE_MIN_VALID_HOURS}
    sub = sub[sub["target_date"].isin(days) & sub["actual_mw"].notna()]
    if sub.empty:
        return {"models": models, "days": 0, "day_counts": counts, "hours": 0, "scores": [],
                "evidence": "insufficient_evidence"}
    D = daily_frame(H[H["model_id"].isin(models) & H["target_date"].isin(days)])
    rng = np.random.default_rng(seed)
    scores = []
    ref_abs = None
    if reference in models:
        r = sub[sub.model_id == reference].sort_values(["target_date", "hour_local"])
        ref_abs = (r["forecast_mw"] - r["actual_mw"]).abs().to_numpy()
    for m in models:
        g = sub[sub.model_id == m].sort_values(["target_date", "hour_local"])
        e = (g["forecast_mw"] - g["actual_mw"]).to_numpy()
        a = g["actual_mw"].to_numpy()
        f = g["forecast_mw"].to_numpy()
        low, high = a < LOW_MW, a > HIGH_MW
        high_fc = f > HIGH_MW  # issue-time observable: calibration where the forecast itself is high
        ramp_days = [ramp_counts(gd) for _, gd in
                     H[(H.model_id == m) & H.target_date.isin(days)].sort_values("hour_local").groupby("target_date")]
        dm = D[D.model_id == m]
        full = dm[dm["valid_hours"] == HOURS]
        row = dict(model_id=m, hours=int(len(e)), independent_days=len(days), mae=float(np.abs(e).mean()),
                   rmse=float(math.sqrt((e ** 2).mean())), bias=float(e.mean()),
                   low_wind=dict(hours=int(low.sum()), mae=_f(np.abs(e[low]).mean()), bias=_f(e[low].mean())),
                   high_generation=dict(hours=int(high.sum()), mae=_f(np.abs(e[high]).mean()), bias=_f(e[high].mean()),
                                        selection="actual > %g MW (observed future; evaluation only)" % HIGH_MW),
                   high_forecast=dict(hours=int(high_fc.sum()), mae=_f(np.abs(e[high_fc]).mean()),
                                      bias=_f(e[high_fc].mean()),
                                      selection="forecast > %g MW (known at issue; calibration)" % HIGH_MW),
                   ramps=ramp_summary(ramp_days),
                   energy=dict(days_24h=int(len(full)), mean_abs_mwh=_f(full["abs_energy_mwh"].mean()),
                               mean_net_mwh=_f(full["net_energy_mwh"].mean()),
                               mean_abs_pct=_f(full["energy_pct"].dropna().abs().mean())),
                   skill=None, skill_90ci=None)
        if ref_abs is not None and m != reference and len(ref_abs) == len(e) and ref_abs.mean() > 0:
            row["skill"] = float(1 - np.abs(e).mean() / ref_abs.mean())
            row["skill_90ci"] = T._day_bootstrap(np.abs(e), ref_abs, g["target_date"].to_numpy(), rng)
        scores.append(row)
    scores.sort(key=lambda r: r["mae"])
    return {"models": models, "days": len(days), "day_counts": counts, "hours": int(len(sub) // max(len(models), 1)),
            "scores": scores, "evidence": "experimental" if len(days) >= min_days else "insufficient_evidence"}


def _f(v) -> float | None:
    return None if v is None or not np.isfinite(v) else float(v)


def evidence_status(kind: str, cohort: dict) -> str:
    """Backtests are at most "experimental". Live: "validated_for_research" only with >= 28
    independent days, a skill interval above 0 and |bias| <= 0.3 MAE for the best model."""
    if cohort["evidence"] == "insufficient_evidence":
        return "insufficient_evidence"
    if kind != "live" or cohort["days"] < LIVE_MIN_DAYS:
        return "experimental"
    best = next((s for s in cohort["scores"] if s["model_id"] != "persistence"), None)
    ok = best and best["skill_90ci"] and best["skill_90ci"][0] > 0 and abs(best["bias"]) <= 0.3 * best["mae"]
    return "validated_for_research" if ok else "experimental"


def select_days(H: pd.DataFrame, D: pd.DataFrame, top: list[str]) -> dict:
    """Best / typical / worst delivery day, criterion fixed BEFORE selection: among days with 24
    valid hours, all three top models present and actual daily mean >= RELEVANT_MEAN_MW, rank by
    the daily MAE of the top model (lowest cohort MAE). Typical = closest to the median."""
    if not top:
        return {"criterion": "no eligible model", "days": {}}
    lead = D[(D.model_id == top[0]) & (D.valid_hours == HOURS)].set_index("target_date")
    present = set.intersection(*[set(D.loc[D.model_id == m, "target_date"]) for m in top])
    elig = lead[lead.index.isin(present) & (lead["actual_mean_mw"] >= RELEVANT_MEAN_MW)]
    low = int((lead.index.isin(present) & (lead["actual_mean_mw"] < RELEVANT_MEAN_MW)).sum())
    out = {"criterion": f"daily MAE of {top[0]} (lowest cohort MAE); days with 24 valid GSE hours, all of "
                        f"{', '.join(top)} issued, actual daily mean >= {RELEVANT_MEAN_MW:g} MW",
           "eligible_days": int(len(elig)), "excluded_low_generation_days": low, "days": {}}
    if elig.empty:
        return out
    s = elig["mae"].sort_values()
    med = s.median()
    out["days"] = {"best": str(s.index[0]), "typical": str((s - med).abs().idxmin()), "worst": str(s.index[-1])}
    return out


# ----------------------------------------------------------------------------- chart
COLORS = ("#d62728", "#1f77b4", "#2ca02c", "#9467bd")


def svg_chart(day_rows: pd.DataFrame, title: str, subtitle: str, width: int = 900, height: int = 380) -> str:
    """Self-contained SVG line chart: x = 00:00-23:00 Asia/Tbilisi, y = hourly mean MW; actual GSE
    (black) and one line per model. Gaps (invalid actual hours) are left as gaps."""
    pad_l, pad_r, pad_t, pad_b = 56, 230, 70, 40
    pw, ph = width - pad_l - pad_r, height - pad_t - pad_b
    models = [m for m in day_rows["model_id"].unique()]
    actual = day_rows.drop_duplicates("hour_local").set_index("hour_local")["actual_mw"].reindex(range(HOURS))
    vmax = np.nanmax([actual.max(), day_rows["forecast_mw"].max(), 10.0])
    top = math.ceil(vmax / 50) * 50

    def xy(k, v):
        return pad_l + pw * k / (HOURS - 1), pad_t + ph * (1 - v / top)

    def path(vals):
        segs, cur = [], []
        for k, v in enumerate(vals):
            if v is None or not np.isfinite(v):
                if cur:
                    segs.append(cur)
                cur = []
            else:
                cur.append(xy(k, v))
        if cur:
            segs.append(cur)
        return " ".join("M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in s) for s in segs)

    esc = lambda s: str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")  # noqa: E731
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" font-family="sans-serif" font-size="11">',
             f'<rect width="{width}" height="{height}" fill="white"/>',
             f'<text x="{pad_l}" y="18" font-size="13" font-weight="bold">{esc(title)}</text>',
             *[f'<text x="{pad_l}" y="{34 + 15 * i}" fill="#555">{esc(line)}</text>'
               for i, line in enumerate(subtitle.split("\n"))]]
    for v in range(0, top + 1, 50):
        _, y = xy(0, v)
        parts.append(f'<line x1="{pad_l}" x2="{pad_l + pw}" y1="{y:.1f}" y2="{y:.1f}" stroke="#ddd"/>'
                     f'<text x="{pad_l - 6}" y="{y + 4:.1f}" text-anchor="end">{v}</text>')
    for k in range(0, HOURS, 3):
        x, _ = xy(k, 0)
        parts.append(f'<text x="{x:.1f}" y="{pad_t + ph + 16}" text-anchor="middle">{k:02d}:00</text>')
    parts.append(f'<text x="14" y="{pad_t + ph / 2}" transform="rotate(-90 14 {pad_t + ph / 2})" text-anchor="middle">MW (hourly mean)</text>')
    parts.append(f'<path d="{path(actual.to_numpy())}" fill="none" stroke="black" stroke-width="2.5"/>')
    legend = [("GSE actual", "black")]
    for i, m in enumerate(models):
        vals = day_rows[day_rows.model_id == m].set_index("hour_local")["forecast_mw"].reindex(range(HOURS)).to_numpy()
        c = COLORS[i % len(COLORS)]
        parts.append(f'<path d="{path(vals)}" fill="none" stroke="{c}" stroke-width="1.8" stroke-dasharray="5,3"/>')
        mae = (day_rows[day_rows.model_id == m]["forecast_mw"] - day_rows[day_rows.model_id == m]["actual_mw"]).abs().mean()
        legend.append((f"{m} (MAE {mae:.1f} MW)", c))
    for i, (label, c) in enumerate(legend):
        y = pad_t + 14 + 18 * i
        parts.append(f'<line x1="{pad_l + pw + 12}" x2="{pad_l + pw + 32}" y1="{y}" y2="{y}" stroke="{c}" stroke-width="2"/>'
                     f'<text x="{pad_l + pw + 36}" y="{y + 4}">{esc(label)}</text>')
    parts.append("</svg>")
    return "".join(parts)

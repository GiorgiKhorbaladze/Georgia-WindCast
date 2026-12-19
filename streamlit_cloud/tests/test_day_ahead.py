"""Forecast-accuracy assignment (04.12.2026): weather-window eligibility, 3-hourly interpolation within
one run, collector ICON runs, power curve, and the Day-Ahead contract day-ahead/1 (fixed 12:00
Asia/Tbilisi issue, 24 delivery hours, backtest vs live, immutable live ledger, evaluation).
Synthetic fixtures only; numpy models; offline."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from forecasting import day_ahead as da
from forecasting import mlmodels, tournament
from forecasting.features import Run

T0 = datetime(2026, 11, 1, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[2]


def wind(days: int, seed: int = 3) -> pd.Series:
    """Hourly 'true' hub wind (m/s): a slow random walk, so generation is not periodic."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range(T0, periods=days * 24, freq="h", tz="UTC")
    w = np.clip(7 + np.cumsum(rng.normal(0, 0.8, len(idx))) * 0.5, 0, 20)
    return pd.Series(w, index=idx)


def mw_of(w):
    return np.clip((np.asarray(w) - 3) ** 3 / 10, 0, 200)


def obs_from(w: pd.Series, drop_hours=()) -> pd.Series:
    """3-minute GSE-like series (label = end of period) whose hourly mean is mw_of(wind)."""
    idx = pd.date_range(w.index[0] + timedelta(minutes=3), periods=len(w) * 20, freq="3min", tz="UTC")
    vals = np.repeat(mw_of(w.to_numpy()), 20)
    s = pd.Series(vals, index=idx)
    for h in drop_hours:  # remove one 3-minute value: that hour becomes incomplete
        s = s.drop(pd.Timestamp(h) + timedelta(minutes=3))
    return s


def wx_fn(w: pd.Series, known_from: datetime | None = None):
    """As-of weather stub: the true wind at the target hour, known only for issues >= known_from."""
    def fn(issues, targets):
        vals = w.reindex(pd.DatetimeIndex(targets)).to_numpy()
        if known_from is not None:
            vals = np.where(pd.DatetimeIndex(issues) >= pd.Timestamp(known_from), vals, np.nan)
        return pd.DataFrame({tournament.WX_PRIMARY: vals}, index=issues)
    return fn


# ------------------------------------------------------------------ weather tables (interpolation)
def long_table(valid, values, point="kartli_ruisi", var="wind_speed_100m"):
    return pd.DataFrame({"point": point, "valid_utc": valid, "variable": var, "value": values})


def test_three_hourly_steps_are_interpolated_inside_one_run_only():
    valid = pd.DatetimeIndex([T0 + timedelta(hours=h) for h in (0, 3, 6, 12)])
    long = pd.concat([long_table(valid, [3.0, 6.0, 9.0, 12.0]),
                      long_table(valid, [270.0, 270.0, 90.0, 90.0], var="wind_direction_100m"),
                      long_table(valid, [1.0, 1.0, 1.0, 1.0], var="precipitation")])
    w = tournament.run_table(long)
    s = w[("kartli_ruisi", "wind_speed_100m")]
    assert s[T0 + timedelta(hours=1)] == pytest.approx(4.0) and s[T0 + timedelta(hours=5)] == pytest.approx(8.0)
    assert np.isnan(s[T0 + timedelta(hours=9)])  # 6-hour gap between stored steps: never bridged
    assert np.isnan(w[("kartli_ruisi", "wind_direction_100m")][T0 + timedelta(hours=1)])  # angles: no
    assert np.isnan(w[("kartli_ruisi", "precipitation")][T0 + timedelta(hours=1)])  # per-step amounts: no
    u = w[("kartli_ruisi", "u_100m")]  # wind FROM 270 deg (west) blows towards the east: u > 0
    assert u[T0] == pytest.approx(3.0) and np.isfinite(u[T0 + timedelta(hours=1)])


def test_hourly_runs_are_not_resampled():
    valid = pd.date_range(T0, periods=6, freq="h", tz="UTC")
    w = tournament.run_table(long_table(valid, np.arange(6.0)))
    assert list(w.index) == list(valid)


def test_derived_hub_predictors_and_as_of_retrieval():
    valid = pd.date_range(T0, periods=72, freq="h", tz="UTC")
    long = pd.concat([long_table(valid, np.full(72, 8.0), "kartli_ruisi", "wind_speed_120m"),
                      long_table(valid, np.full(72, 6.0), "zemo", "wind_speed_120m")])
    run = Run(T0, T0 + timedelta(hours=5))  # retrieved 05:00
    fn = tournament.weather_features([run], lambda r: long, ("east",))
    issues = pd.DatetimeIndex([T0 + timedelta(hours=4), T0 + timedelta(hours=6)])
    W = fn(issues, issues + pd.Timedelta(hours=24))
    assert W.iloc[0].isna().all()  # retrieved after the issue: never used
    assert W.iloc[1][tournament.WX_PRIMARY] == pytest.approx(7.0)  # farm-cell mean hub speed
    assert W.iloc[1]["wx_dhub3_mean"] == pytest.approx(0.0)


# ------------------------------------------------------------------ weather-window tournament
def test_weather_window_uses_weather_where_80pct_over_all_rows_never_could():
    w = wind(16)
    o = obs_from(w)
    known = T0 + timedelta(days=6)  # weather only for the last 10 of 16 days (< 80 % of all rows)
    specs = [mlmodels.Persistence(), mlmodels.RidgeLags()]
    legacy = tournament.run(o, specs=specs, weather=wx_fn(w, known), horizons=(24,))
    assert legacy["weather_features"][24].get(tournament.WX_PRIMARY, 0) < 3  # the audited root cause
    base = tournament.run(o, specs=specs, horizons=(24,))["predictions"]
    res = tournament.run_weather(o, wx_fn(w, known), base, specs=[mlmodels.RidgeLags(), mlmodels.PowerCurve()],
                                 horizons=(24,))
    info = res["weather_folds"][24]
    assert info["folds_with_weather"] >= 2 and info["weather_train_days"][0] >= tournament.WEATHER_MIN_TRAIN_DAYS
    assert res["weather_features"][24][tournament.WX_PRIMARY] == info["folds_with_weather"]
    rows = {r["model_id"]: r for r in res["scores"]}
    assert {"persistence", "ridge", "ridge@wxwin", "ridge+wx", "power_curve+wx"} <= set(rows)
    assert len({r["cases"] for r in rows.values()}) == 1  # one common cohort for every model
    assert rows["ridge+wx"]["mae"] < rows["ridge"]["mae"] and rows["power_curve+wx"]["mae"] < rows["persistence"]["mae"]
    # GSE-only rows are the gse_only predictions themselves (reused, not retrained)
    p = res["predictions"]
    merged = p[p.model_id == "ridge"].merge(base[base.model_id == "ridge"], on=["issue", "horizon_h"])
    assert np.allclose(merged.pred_x, merged.pred_y)


def test_weather_window_skips_folds_below_min_days_and_never_fills():
    w = wind(12)
    o = obs_from(w)
    base = tournament.run(o, specs=[mlmodels.Persistence()], horizons=(1,))["predictions"]
    res = tournament.run_weather(o, wx_fn(w, T0 + timedelta(days=9)), base, specs=[mlmodels.RidgeLags()],
                                 horizons=(1,))
    assert res["weather_folds"][1]["folds_with_weather"] == 0
    assert res["scores"] == [] and res["predictions"].empty  # nothing scored without eligible weather


def test_power_curve_is_monotone_and_needs_weather():
    knots, values = mlmodels.isotonic(np.array([1, 2, 3, 4, 5.0]), np.array([0, 5, 3, 10, 9.0]))
    assert np.all(np.diff(values) >= 0)
    X = pd.DataFrame({"y": [1.0], "lag1": [1.0], "target_start": [pd.Timestamp(T0)]})
    with pytest.raises(mlmodels.InsufficientData):
        mlmodels.PowerCurve().fit_predict(X, X, ["lag1"], 24, None)


# ------------------------------------------------------------------ collector ICON runs
def test_collector_icon_runs_extend_the_multi_point_archive(tmp_path):
    from forecasting import weather_points as wp

    times = [int((T0 + timedelta(hours=h)).timestamp()) for h in range(4)]
    units = {"time": "unixtime", **wp.COLLECTOR_VARIABLES}
    loc = {"hourly_units": units, "hourly": {"time": times, **{v: [5.0] * 4 if "speed" in v else [180.0] * 4
                                                               for v in wp.COLLECTOR_VARIABLES}}}
    body = json.dumps([loc, loc, loc]).encode()
    sha = hashlib.sha256(body).hexdigest()
    (tmp_path / "weather" / "payloads").mkdir(parents=True)
    (tmp_path / "weather" / "payloads" / f"{sha}.json").write_bytes(body)
    (tmp_path / "weather" / "forecast_runs.json").write_text(json.dumps(
        {"runs": [{"run": T0.isoformat(), "sha256": sha, "retrieved": (T0 + timedelta(hours=4)).isoformat()}]}))
    runs, load, prov = wp.icon_source(tmp_path / "out", tmp_path)
    assert prov == {"multi_point_runs": 0, "collector_runs": 1} and runs[0].retrieved_utc == T0 + timedelta(hours=4)
    df = load(runs[0].run_utc)
    assert set(df.point) == {"zemo", "kartli_ruisi"}  # ruisi shares Kartli's cell: not used twice
    (tmp_path / "weather" / "payloads" / f"{sha}.json").write_bytes(body.replace(b"5.0", b"6.0"))
    with pytest.raises(wp.WeatherSchemaError):
        load(runs[0].run_utc)  # altered payload refused


# ------------------------------------------------------------------ Day-Ahead definition
def test_issue_time_and_delivery_hours_follow_local_midnight():
    assert da.scheduled_issue(date(2026, 12, 5)) == pd.Timestamp("2026-12-05T08:00Z")
    h = da.delivery_hours(date(2026, 12, 5))
    assert len(h) == 24 and h[0] == pd.Timestamp("2026-12-05T20:00Z") and h[-1] == pd.Timestamp("2026-12-06T19:00Z")
    assert list(h.tz_convert(da.TZ).hour) == list(range(24)) and set(h.tz_convert(da.TZ).date) == {date(2026, 12, 6)}


def test_design_features_are_known_at_the_issue():
    y = tournament.hourly(obs_from(wind(4)))
    X = da.design(y)
    t = pd.Timestamp(T0 + timedelta(days=2))
    row = X[(X.issue == t) & (X.lead == 12)].iloc[0]
    assert row.lag1 == y[t - pd.Timedelta(hours=1)] and row.y == y[t + pd.Timedelta(hours=12)]
    assert row.target_start == t + pd.Timedelta(hours=12)


class Spy(mlmodels.RidgeLags):
    def __init__(self):
        super().__init__()
        self.ends = []

    def fit_predict(self, train, test, feats, horizon, y):
        self.ends.append((train["target_start"].max() + pd.Timedelta(hours=1), test["issue"].iloc[0]))
        return super().fit_predict(train, test, feats, horizon, y)


def test_backtest_trains_only_on_targets_ended_before_the_cutoff_and_ignores_the_future():
    w = wind(12)
    o = obs_from(w)
    spy = Spy()
    fc, _ = da.backtest(o, [spy], [], None)
    assert fc and all(end <= cut for end, cut in spy.ends)
    assert {f.kind for f in fc} == {"backtest"} and {f.timing for f in fc} == {"simulated"}
    first = [f for f in fc if f.model_id == "ridge"][0]
    # Changing observations after that cutoff does not change that forecast.
    o2 = o.copy()
    o2[o2.index > first.data_cutoff_utc] += 50
    fc2, _ = da.backtest(o2, [mlmodels.RidgeLags()], [], None)
    again = next(f for f in fc2 if f.model_id == "ridge" and f.issue_day == first.issue_day)
    assert np.allclose(first.mw, again.mw) and first.inputs_sha256 == again.inputs_sha256


def test_weather_model_only_with_as_of_weather_for_all_hours():
    w = wind(16)
    o = obs_from(w)
    runs = [Run(T0 + timedelta(days=d, hours=6), T0 + timedelta(days=d, hours=7)) for d in range(16)]
    fc, notes = da.backtest(o, [mlmodels.RidgeLags()], [mlmodels.RidgeLags()], wx_fn(w, T0 + timedelta(days=5)),
                            runs, "stub")
    wxd = [f for f in fc if f.model_id == "ridge+wx"]
    assert wxd and all(f.weather and f.weather["source"] == "stub" for f in wxd)
    assert all(f.weather is None for f in fc if not f.model_id.endswith("+wx"))
    assert min(f.issue_day for f in wxd) >= (T0 + timedelta(days=5 + tournament.WEATHER_MIN_TRAIN_DAYS - 2)).date()


def test_stale_weather_run_is_not_used():
    notes: dict = {}
    run = [Run(T0, T0 + timedelta(hours=5))]
    info, ok = da.weather_info(run, pd.Timestamp(T0 + timedelta(hours=30)), "icon", notes)
    assert not ok and info["run_age_h"] == 30 and "stale" in notes["_weather"][0]
    assert da.weather_info(run, pd.Timestamp(T0 + timedelta(hours=6)), "icon", {})[1]


# ------------------------------------------------------------------ evaluation
def fake_record(model, day, mw, kind="backtest", timing="simulated"):
    hours = da.delivery_hours(day)
    return {"kind": kind, "model_id": model, "timing": timing, "target_date": (day + timedelta(days=1)).isoformat(),
            "issued_at_utc": da.scheduled_issue(day).isoformat(), "weather": None,
            "hours": [{"start_utc": h.isoformat(), "mw": float(v)} for h, v in zip(hours, mw, strict=True)]}


def test_incomplete_hours_are_invalid_and_daily_energy_needs_24_valid_hours():
    day = date(2026, 11, 3)
    hours = da.delivery_hours(day)
    y = pd.Series(10.0, index=pd.date_range(hours[0] - pd.Timedelta(days=1), hours[-1], freq="h"))
    y[hours[5]] = np.nan  # incomplete GSE hour (never filled)
    y[hours[6]] = -0.1  # negative/near-zero actual stays as published
    H = da.hourly_frame([fake_record("m", day, [10.0] * 24)], y)
    D = da.daily_frame(H)
    assert D.iloc[0].valid_hours == 23 and D.iloc[0].invalid_hours == 1 and D.iloc[0].actual_mwh is None
    assert H.loc[H.hour_local == 6, "actual_mw"].iloc[0] == -0.1
    y[hours[5]] = 10.0
    D = da.daily_frame(da.hourly_frame([fake_record("m", day, [12.0] * 24)], y))
    r = D.iloc[0]
    assert r.forecast_mwh == pytest.approx(288.0) and r.actual_mwh == pytest.approx(229.9)
    assert r.net_energy_mwh == pytest.approx(58.1) and r.energy_pct is None  # actual < 240 MWh: no %
    D = da.daily_frame(da.hourly_frame([fake_record("m", day, [12.0] * 24)], y + 1))
    assert D.iloc[0].energy_pct == pytest.approx(100 * (288 - 253.9) / 253.9)


def test_metrics_use_common_days_regimes_and_ramps():
    days = [date(2026, 11, d) for d in range(3, 6)]
    idx = pd.date_range(da.delivery_hours(days[0])[0], da.delivery_hours(days[-1])[-1], freq="h")
    actual = np.tile(np.r_[np.full(12, 5.0), np.full(12, 200.0)], 3)
    y = pd.Series(actual, index=idx)
    recs = []
    for d in days:
        recs.append(fake_record("persistence", d, [100.0] * 24))
        recs.append(fake_record("good", d, np.r_[np.full(12, 5.0), np.full(12, 190.0)]))
    recs.append(fake_record("partial", days[0], [100.0] * 24))  # only one day
    H = da.hourly_frame(recs, y)
    m = da.metrics(H, ["persistence", "good", "partial"])
    assert m["days"] == 1  # common days only
    m = da.metrics(H, ["persistence", "good"])
    good = next(s for s in m["scores"] if s["model_id"] == "good")
    assert m["days"] == 3 and good["low_wind"]["hours"] == 36 and good["high_generation"]["bias"] == pytest.approx(-10)
    assert good["ramps"]["hours"] == 9 and good["ramps"]["sign_and_half_magnitude_hit_rate"] == 1.0
    pers = next(s for s in m["scores"] if s["model_id"] == "persistence")
    assert pers["ramps"]["sign_and_half_magnitude_hit_rate"] == 0.0 and good["skill"] > 0.8
    assert pers["ramps"]["sign_hit_rate"] == 0.0 and "direction_hit_rate" not in pers["ramps"]
    assert m["evidence"] == "insufficient_evidence" and da.evidence_status("backtest", m) == "insufficient_evidence"


def test_backtest_is_never_validated_and_live_needs_28_days_and_skill():
    ok = {"evidence": "experimental", "days": 30, "scores": [
        {"model_id": "persistence", "skill_90ci": None, "bias": 0, "mae": 10},
        {"model_id": "m", "skill_90ci": [0.1, 0.3], "bias": 1.0, "mae": 8.0}]}
    assert da.evidence_status("backtest", ok) == "experimental"
    assert da.evidence_status("live", ok) == "validated_for_research"
    assert da.evidence_status("live", {**ok, "days": 20}) == "experimental"


def test_day_selection_criterion_excludes_near_zero_days():
    D = pd.DataFrame([dict(model_id="a", target_date=f"2026-11-0{i}", valid_hours=24, mae=m, actual_mean_mw=g)
                      for i, m, g in ((1, 0.5, 1.0), (2, 5.0, 50.0), (3, 9.0, 80.0), (4, 20.0, 120.0))])
    sel = da.select_days(None, D, ["a"])
    assert sel["days"] == {"best": "2026-11-02", "typical": "2026-11-03", "worst": "2026-11-04"}
    assert sel["excluded_low_generation_days"] == 1 and "10 MW" in sel["criterion"]


# ------------------------------------------------------------------ live issuance
def live(tmp_path, now, clock, o=None):
    o = o if o is not None else obs_from(wind(10))
    return da.issue_live(o, tmp_path, now, lambda: clock, [], [], None, None, None)


def test_live_issue_is_immutable_idempotent_and_keeps_the_real_time(tmp_path):
    o = obs_from(wind(10))
    now = datetime(2026, 11, 8, 8, 5, tzinfo=UTC)  # 12:05 Tbilisi
    r = live(tmp_path, now, now + timedelta(minutes=2), o)
    assert r["result"] == "issued" and r["timing"] == "on_time" and r["records"] == 2  # persistence, climatology
    rec = da.read_ledger(tmp_path)
    assert rec[0]["issued_at_utc"] == "2026-11-08T08:07:00+00:00" and rec[0]["scheduled_issue_utc"] == "2026-11-08T08:00:00+00:00"
    assert rec[0]["target_date"] == "2026-11-09" and len(rec[0]["hours"]) == 24 and rec[0]["kind"] == "live"
    before = (tmp_path / da.LEDGER / "2026-11.jsonl").read_bytes()
    o2 = o.copy()
    o2.iloc[-50:] += 30  # new data later the same day: the issued forecast is never rewritten
    r2 = live(tmp_path, now + timedelta(hours=2), now + timedelta(hours=2), o2)
    assert r2["result"] == "already_issued" and (tmp_path / da.LEDGER / "2026-11.jsonl").read_bytes() == before


def test_live_restart_after_partial_write_appends_only_missing_models(tmp_path):
    o = obs_from(wind(10))
    now = datetime(2026, 11, 8, 8, 5, tzinfo=UTC)
    live(tmp_path, now, now, o)
    path = tmp_path / da.LEDGER / "2026-11.jsonl"
    first = path.read_text().splitlines()[0]
    path.write_text(first + "\n")  # simulate a crash after the first record
    r = live(tmp_path, now + timedelta(minutes=10), now + timedelta(minutes=10), o)
    lines = path.read_text().splitlines()
    assert r["records"] == 1 and lines[0] == first and len(lines) == 2


def test_live_issue_late_expired_and_not_due(tmp_path):
    o = obs_from(wind(10))
    assert live(tmp_path, datetime(2026, 11, 8, 7, 59, tzinfo=UTC), None, o)["result"] == "not_due"
    late = live(tmp_path, datetime(2026, 11, 8, 9, 0, tzinfo=UTC), datetime(2026, 11, 8, 9, 1, tzinfo=UTC), o)
    assert late["timing"] == "late" and da.read_ledger(tmp_path)[0]["issued_at_utc"] == "2026-11-08T09:01:00+00:00"
    exp = live(tmp_path / "x", datetime(2026, 11, 8, 19, 50, tzinfo=UTC), datetime(2026, 11, 8, 20, 0, tzinfo=UTC), o)
    assert exp["result"] == "expired" and not da.read_ledger(tmp_path / "x")


def test_forecast_identity_and_input_hash():
    y = tournament.hourly(obs_from(wind(5)))
    c = pd.Timestamp(T0 + timedelta(days=3))
    a = da.inputs_hash(y, c, "ridge", None)
    assert a == da.inputs_hash(y, c, "ridge", None) != da.inputs_hash(y, c, "ridge", {"run_utc": "x"})
    y2 = y.copy()
    y2[y2.index < c - pd.Timedelta(hours=2)] += 1
    assert da.inputs_hash(y2, c, "ridge", None) != a
    f = da.Forecast("live", "ridge", date(2026, 11, 3), c, c, c, [1.0] * 24, None, "on_time", a, c)
    assert f.forecast_id == da.Forecast("live", "ridge", date(2026, 11, 3), c + timedelta(hours=1), c, c, [2.0] * 24,
                                        None, "late", "z", c).forecast_id  # one forecast per model and delivery day


# ------------------------------------------------------------------ governance
def test_day_ahead_workflow_is_disabled_by_default_and_unpublished():
    wf = (ROOT / ".github/workflows/forecast-day-ahead.yml").read_text(encoding="utf-8")
    assert "vars.DAY_AHEAD_ENABLED == 'true'" in wf and "pull_request" not in wf
    assert "day-ahead-issue" in wf and "group: forecast-data" in wf
    assert "OPENSTEF_ENABLED" not in wf and "PUBLISH_FORECAST=" not in wf and "PUBLISH_FORECAST =" not in wf
    assert "forecast-data branch of this repository is PUBLIC" in wf  # QA W81: storage disclosed
    tour = (ROOT / ".github/workflows/forecast-tournament.yml").read_text(encoding="utf-8")
    assert "forecasting.run day-ahead " in tour and "-- gse weather" in tour
    import mwmodel
    assert mwmodel.PUBLISH_FORECAST is False


def test_forecast_page_shows_day_ahead_metrics_only():
    import forecast_page as fp

    assert fp.model_name("ridge+wx", "en") == "Ridge regression + weather forecast"
    assert fp.model_name("power_curve+wx", "ka").startswith("ემპირიული")
    rep = {"kinds": {"backtest": {"status": "insufficient_evidence", "cohorts": {
        "with_weather_days": {"days": 9, "scores": [{"model_id": "ridge+wx", "mae": 30.0}]},
        "gse_models_all_days": {"days": 26, "scores": [{"model_id": "ridge", "mae": 50.0}]}}}}}
    t = fp.day_ahead_table(rep)
    assert t["cohort"] == "with_weather_days" and t["days"] == 9 and "hours" not in t["rows"][0]
    assert fp.day_ahead_table({"kinds": {}}) is None


# ------------------------------------------------------------------ QA W81 (04.12.2026) regressions
def test_w81_1_unobserved_days_never_advance_the_evidence_thresholds():
    days = [date(2026, 11, 1) + timedelta(days=k) for k in range(28)]
    idx = pd.date_range(da.delivery_hours(days[0])[0], da.delivery_hours(days[-1])[-1], freq="h")
    y = pd.Series(np.nan, index=idx)
    for d in days[:2]:
        y[da.delivery_hours(d)] = 100.0  # only the first two delivery days observed
    recs = []
    for d in days:
        recs.append(fake_record("persistence", d, [110.0] * 24))
        recs.append(fake_record("good", d, [99.0, 101.0] * 12))
    m = da.metrics(da.hourly_frame(recs, y), ["persistence", "good"])
    assert m["days"] == 2 and m["day_counts"]["issued"] == 28 and m["day_counts"]["zero_valid_or_pending"] == 26
    assert m["evidence"] == "insufficient_evidence" and da.evidence_status("live", m) == "insufficient_evidence"
    # partial days: below the threshold they do not count; at >= 20 valid hours they do
    y[da.delivery_hours(days[2])[:10]] = 100.0
    y[da.delivery_hours(days[3])[:20]] = 100.0
    m = da.metrics(da.hourly_frame(recs, y), ["persistence", "good"])
    assert m["days"] == 3 and m["day_counts"]["partial_below_threshold"] == 1 and m["day_counts"]["partial_eligible"] == 1
    assert m["scores"][0]["hours"] == 2 * 24 + 20  # valid hours of eligible days only
    # fully observed positive case
    y[:] = 100.0
    m = da.metrics(da.hourly_frame(recs, y), ["persistence", "good"])
    assert m["days"] == 28 and m["day_counts"]["complete_24h"] == 28 and da.evidence_status("live", m) == "validated_for_research"


def test_w81_2_gap_is_judged_per_column_not_from_other_columns():
    v3 = pd.DatetimeIndex([T0 + timedelta(hours=h) for h in (0, 3, 6)])
    long = pd.concat([long_table(v3, [10.0, 11.0, 12.0], var="temperature_2m"),
                      long_table(pd.DatetimeIndex([T0, T0 + timedelta(hours=6)]), [0.0, 12.0])])
    w = tournament.run_table(long)
    wind_ = w[("kartli_ruisi", "wind_speed_100m")]
    assert wind_.loc[T0 + timedelta(hours=1):T0 + timedelta(hours=5)].isna().all()  # 6 h own gap: never bridged
    assert w[("kartli_ruisi", "temperature_2m")][T0 + timedelta(hours=1)] == pytest.approx(10 + 1 / 3)
    # another point's complete 3-hourly steps do not make a 6-hour gap look short
    long2 = pd.concat([long_table(v3, [1.0, 2.0, 3.0], point="zemo"),
                       long_table(pd.DatetimeIndex([T0, T0 + timedelta(hours=6)]), [0.0, 12.0])])
    w2 = tournament.run_table(long2)
    assert w2[("kartli_ruisi", "wind_speed_100m")].loc[T0 + timedelta(hours=1):T0 + timedelta(hours=5)].isna().all()
    assert w2[("zemo", "wind_speed_100m")][T0 + timedelta(hours=4)] == pytest.approx(2 + 1 / 3)
    assert w2.index[-1] == T0 + timedelta(hours=6)  # no extrapolation


def test_w81_3_isotonic_is_invariant_to_tie_order():
    k1, v1 = mlmodels.isotonic(np.array([5.0, 5.0]), np.array([0.0, 10.0]))
    k2, v2 = mlmodels.isotonic(np.array([5.0, 5.0]), np.array([10.0, 0.0]))
    assert np.interp(5.0, k1, v1) == np.interp(5.0, k2, v2) == pytest.approx(5.0)
    rng = np.random.default_rng(0)
    x = np.round(rng.uniform(0, 15, 300), 0)  # provider rounding: many ties
    y = mw_of(x) + rng.normal(0, 5, 300)
    ref = mlmodels.isotonic(x, y)
    for _ in range(5):
        p = rng.permutation(300)
        k, v = mlmodels.isotonic(x[p], y[p])
        assert np.allclose(k, ref[0]) and np.allclose(v, ref[1])
    assert np.all(np.diff(ref[0]) > 0) and np.all(np.diff(ref[1]) >= 0)
    k, v = mlmodels.isotonic(np.array([1.0, 2.0, 2.0, 2.0]), np.array([0.0, 3.0, 6.0, 9.0]))
    assert v[-1] == pytest.approx(6.0)  # weighted mean at the tied x
    assert np.interp(-5, k, v) == 0.0 and np.interp(50, k, v) == pytest.approx(6.0)  # flat beyond the ends


# ------------------------------------------------------------------ Issue #57 (19.12.2026): evaluation semantics
def _day(actual, forecast, d=date(2026, 11, 3)):
    hours = da.delivery_hours(d)
    y = pd.Series(np.asarray(actual, float), index=hours)
    return da.hourly_frame([fake_record("m", d, list(map(float, forecast)))], y).sort_values("hour_local")


def test_57_pure_direction_is_separated_from_direction_plus_magnitude():
    a = np.r_[np.zeros(6), np.full(18, 120.0)]  # one rise of 120 MW (events at hours 6, 7, 8)
    small = np.r_[np.zeros(6), np.full(18, 30.0)]  # right sign, only 25% of the change
    c = da.ramp_counts(_day(a, small))
    assert (c["events"], c["up"], c["down"]) == (3, 3, 0)
    assert c["sign"] == 3 and c["sign_half"] == 0  # pure direction 100 %, direction + magnitude 0 %
    s = da.ramp_summary([c])
    assert s["sign_hit_rate"] == 1.0 and s["sign_and_half_magnitude_hit_rate"] == 0.0
    assert s["magnitude_mae"] == pytest.approx(90.0) and s["down_sign_and_half_magnitude_hit_rate"] is None


def test_57_rise_and_fall_timing_tolerance_and_false_positives():
    a = np.r_[np.zeros(6), np.full(12, 120.0), np.zeros(6)]  # rise at 6..8, fall at 18..20
    early = np.r_[np.zeros(5), np.full(12, 120.0), np.zeros(7)]  # both ramps forecast 1 h early
    c = da.ramp_counts(_day(a, early))
    assert c["up"] == 3 and c["down"] == 3
    assert c["sign_half"] < c["sign_half_tol"] == 6  # exact-hour misses recovered within +-1 h
    fp = np.r_[np.zeros(10), np.full(14, 120.0)]  # a forecast rise at 10..12 where nothing happens
    c = da.ramp_counts(_day(np.zeros(24), fp))
    assert c["events"] == 0 and c["forecast_ramps"] == 3 and c["false_positives"] == 3
    s = da.ramp_summary([c])
    assert s["false_positive_share"] == 1.0 and s["sign_hit_rate"] is None and s["mae"] is None  # no event: None, not 0


def test_57_incomplete_hours_day_boundaries_and_negative_readings():
    a = np.r_[np.full(6, -0.05), np.full(18, 120.0)]  # negative GSE readings are used as they are
    c = da.ramp_counts(_day(a, a))
    assert c["events"] == 3 and c["magnitude_abs_err"] == [0.0, 0.0, 0.0]
    assert c["event_abs_err"] == [0.0, 0.0, 0.0]
    hole = a.copy()
    hole[5] = np.nan  # an incomplete hour gives no change across it, never a filled one
    c = da.ramp_counts(_day(hole, a))
    assert c["events"] == 2
    g = _day(np.r_[200.0, np.zeros(23)], np.zeros(24))
    mask, _, _ = da._ramp_mask(g)
    assert not mask[:3].any() and da.ramp_counts(g)["events"] == 1  # hours 0-2 never reach into the previous day
    assert da.ramp_summary([])["sign_hit_rate"] is None and da.ramp_summary([])["events"] == 0


def test_57_new_rate_equals_the_former_direction_hit_rate_exactly():
    """Regression: the relabelled metric is numerically the old one (no silent redefinition)."""
    rng = np.random.default_rng(7)
    for _ in range(50):
        a = np.cumsum(rng.normal(0, 40, 24)) + 100
        f = a + rng.normal(0, 30, 24)
        a[rng.integers(0, 24)] = np.nan
        g = _day(a, f)
        mask, dA, dF = da._ramp_mask(g)
        old = int((mask & (np.sign(dF) == np.sign(dA)) & (np.abs(dF) >= 0.5 * np.abs(dA))).sum())
        c = da.ramp_counts(g)
        assert c["sign_half"] == old and c["events"] == int(mask.sum())


def test_57_high_forecast_selection_uses_only_issue_time_information():
    """Adversarial: changing the ACTUAL values never changes which hours the calibration regime
    (forecast > 150 MW) selects; the evaluation-only regime (actual > 150 MW) does change."""
    days = [date(2026, 11, d) for d in range(3, 6)]
    idx = pd.date_range(da.delivery_hours(days[0])[0], da.delivery_hours(days[-1])[-1], freq="h")
    f = np.r_[np.full(12, 100.0), np.full(12, 200.0)]
    recs = [fake_record(m, d, f) for d in days for m in ("persistence", "good")]
    y1 = pd.Series(np.tile(f, 3), index=idx)
    y2 = pd.Series(np.tile(f[::-1], 3), index=idx)  # the future swapped around
    s1, s2 = (next(s for s in da.metrics(da.hourly_frame(recs, y), ["persistence", "good"])["scores"]
                   if s["model_id"] == "good") for y in (y1, y2))
    assert s1["high_forecast"]["hours"] == s2["high_forecast"]["hours"] == 36
    assert s1["high_generation"]["hours"] == s2["high_generation"]["hours"] == 36
    assert s1["high_forecast"]["bias"] == 0.0 and s2["high_forecast"]["bias"] == pytest.approx(100.0)
    assert "evaluation only" in s1["high_generation"]["selection"] and "known at issue" in s1["high_forecast"]["selection"]

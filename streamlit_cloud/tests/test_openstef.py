"""OpenSTEF engine: leakage-free issue, ledger contract, interval validation rule, page section and
workflow invariants. The engine itself (OpenSTEF 4.7.1) is exercised only when installed; the CI
Streamlit job does not install it, so the issue logic is tested with stand-in quantile functions."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from forecasting import contract, ledger, openstef_engine as oe, tournament
from forecasting.mlmodels import InsufficientData

ROOT = Path(__file__).resolve().parents[2]
T0 = datetime(2026, 11, 1, tzinfo=UTC)
HAS_OPENSTEF = importlib.util.find_spec("openstef_models") is not None


def hourly(days=10, seed=1):
    rng = np.random.default_rng(seed)
    idx = pd.date_range(T0, periods=days * 24, freq="h", tz="UTC")
    return pd.Series(60 + 40 * np.sin(np.arange(len(idx)) * 2 * np.pi / 24) + rng.normal(0, 3, len(idx)), index=idx)


# ------------------------------------------------------------------ issue: leakage and contract

def test_issue_uses_only_data_known_at_issue_time(monkeypatch):
    y = hourly()
    issue_t = pd.Timestamp(T0 + timedelta(days=8))
    seen = {}

    def fake(kind, train, test, feats, h, calibrate=True):
        seen.setdefault(kind, []).append((train["target_start"].max(), test.index[0], train["y"].notna().all()))
        return pd.DataFrame({"q10": [1.0], "q50": [2.0], "q90": [3.0], "calibrated": [True]}, index=test.index)

    monkeypatch.setattr(oe, "fit_predict_quantiles", fake)
    cutoff = (issue_t + pd.Timedelta(minutes=12)).to_pydatetime()
    recs, rep = oe.issue(y[y.index < issue_t], issue_t, cutoff, lambda: cutoff + timedelta(minutes=20),
                         kinds=("xgboost",), horizons=(1, 2, 3, 24, 48))
    for last_target, test_issue, complete in seen["xgboost"]:
        assert last_target + pd.Timedelta(hours=1) <= issue_t  # every training target ended before t
        assert test_issue == issue_t and complete
    # h=1 (issue_t .. +1h) starts before the cutoff: never issued; the others are
    assert sorted(int((r.valid_from_utc - issue_t.to_pydatetime()) / timedelta(hours=1)) + 1 for r in recs) == [2, 3, 24, 48]
    for r in recs:
        contract.validate(r)
        assert r.cadence == "1h" and r.model_id == "openstef_xgboost" and r.data_cutoff_utc == cutoff
        assert r.q10_mw is None and r.q90_mw is None  # no validated interval: no band written


def test_band_written_only_for_validated_horizons(monkeypatch):
    y = hourly()
    issue_t = pd.Timestamp(T0 + timedelta(days=8))
    monkeypatch.setattr(oe, "fit_predict_quantiles", lambda *a, **k: pd.DataFrame(
        {"q10": [1.0], "q50": [2.0], "q90": [3.0], "calibrated": [True]}, index=a[2].index))
    validated = {"openstef_lgbm": {"2": {"validated": True}, "3": {"validated": False}}}
    recs, _ = oe.issue(y[y.index < issue_t], issue_t, issue_t.to_pydatetime(), lambda: issue_t.to_pydatetime(),
                       kinds=("lgbm",), horizons=(2, 3), validated=validated)
    by_h = {int((r.valid_from_utc - issue_t.to_pydatetime()) / timedelta(hours=1)) + 1: r for r in recs}
    assert (by_h[2].q10_mw, by_h[2].q90_mw) == (1.0, 3.0) and by_h[3].q10_mw is None


def test_one_failing_horizon_does_not_stop_the_issue(monkeypatch, tmp_path):
    y = hourly()
    issue_t = pd.Timestamp(T0 + timedelta(days=8))

    def flaky(kind, train, test, feats, h, calibrate=True):
        if h == 3:
            raise RuntimeError("boom")
        if h == 6:
            raise InsufficientData("few rows")
        return pd.DataFrame({"q10": [0.0], "q50": [float(h)], "q90": [9.0], "calibrated": [False]}, index=test.index)

    monkeypatch.setattr(oe, "fit_predict_quantiles", flaky)
    recs, rep = oe.issue(y[y.index < issue_t], issue_t, issue_t.to_pydatetime(), lambda: issue_t.to_pydatetime(),
                         kinds=("xgboost",), horizons=(2, 3, 6, 12))
    assert len(recs) == 2 and rep["models"]["openstef_xgboost"]["issued_hours"] == [2, 12]
    assert rep["models"]["openstef_xgboost"]["errors"] == 1
    assert any("error RuntimeError" in n for n in rep["models"]["openstef_xgboost"]["notes"])
    assert ledger.append(tmp_path, recs) == 2 and len(ledger.read_all(tmp_path)) == 2
    with pytest.raises(contract.ContractError):  # immutable: the same issue cannot be written twice
        ledger.append(tmp_path, recs)


def test_issue_skips_when_last_hour_is_incomplete(monkeypatch):
    y = hourly()
    issue_t = pd.Timestamp(T0 + timedelta(days=8))
    y = y[y.index < issue_t].copy()
    y.iloc[-1] = np.nan  # the hour ending at issue_t is incomplete: lag1 unknown
    monkeypatch.setattr(oe, "fit_predict_quantiles", lambda *a, **k: pytest.fail("must not train"))
    recs, rep = oe.issue(y, issue_t, issue_t.to_pydatetime(), lambda: issue_t.to_pydatetime(), kinds=("xgboost",),
                         horizons=(2,))
    assert recs == [] and "incomplete" in rep["models"]["openstef_xgboost"]["notes"][0]


# ------------------------------------------------------------------ interval rule

def test_interval_rule_requires_cases_and_coverage_near_nominal():
    rng = np.random.default_rng(3)
    a = rng.normal(0, 1, 400)
    good = pd.DataFrame({"q10": np.full(400, -1.2816), "q90": np.full(400, 1.2816), "actual": a, "horizon_h": 1})
    narrow = good.assign(q10=-0.1, q90=0.1, horizon_h=2)
    few = good.iloc[:50].assign(horizon_h=3)
    rep = oe.interval_report([good, narrow, few])
    assert rep[1]["validated"] and 0.75 <= rep[1]["coverage"] <= 0.85
    assert not rep[2]["validated"] and rep[2]["coverage"] < 0.2
    assert not rep[3]["validated"] and rep[3]["cases"] == 50


def test_windspeed_proxy_never_fills_missing_weather():
    df = pd.DataFrame({"kartli_ruisi:wind_speed_80m": [5.0, np.nan], "zemo:wind_speed_120m": [7.0, np.nan]})
    s = oe.windspeed(df)
    assert s.iloc[0] == 6.0 and np.isnan(s.iloc[1])
    assert oe.windspeed(pd.DataFrame({"x": [1.0]})).isna().all()


def test_empty_test_rows_return_empty_frame():
    q = oe.fit_predict_quantiles("xgboost", pd.DataFrame(columns=["y", "target_start"]),
                                 pd.DataFrame(columns=["y", "target_start"]), [], 1)
    assert q.empty


def test_status_unavailable_without_library(monkeypatch):
    monkeypatch.setattr(importlib.util, "find_spec", lambda name: None)
    assert [s.status() for s in oe.specs()] == ["unavailable"] * 3


# ------------------------------------------------------------------ latest.csv: newest issue per model

def test_latest_csv_keeps_newest_issue_of_every_model(tmp_path):
    from forecasting import run

    obs_idx = pd.date_range(T0 + timedelta(minutes=3), periods=480 * 3, freq="3min", tz="UTC")
    data = tmp_path / "data"
    from store import Record, day_path, render_day_csv
    for d in sorted({t.date() for t in obs_idx}):
        recs = [Record(t.to_pydatetime(), "x", 10.0, "ACT", t.to_pydatetime(), "s", "p") for t in obs_idx if t.date() == d]
        p = data / day_path(d)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(render_day_csv(recs), encoding="utf-8")
    out = tmp_path / "out"
    c1, c2 = T0 + timedelta(days=1), T0 + timedelta(days=1, hours=2)
    mk = lambda m, c, q=None: contract.ForecastRecord(m, "v", "f", "1h", c, c, None, c + timedelta(hours=1),  # noqa: E731
                                                       c + timedelta(hours=2), 5.0, q, None if q is None else q + 2)
    ledger.append(out, [mk("persistence", c2), mk("openstef_lgbm", c1, 1.0), mk("persistence", c1)])
    run.cmd_evaluate(data, out, T0 + timedelta(days=3), force=True)
    latest = pd.read_csv(out / "evaluation" / "latest.csv")
    assert set(latest.model_id) == {"persistence", "openstef_lgbm"}
    assert (pd.to_datetime(latest[latest.model_id == "persistence"].issued) == pd.Timestamp(c2)).all()
    assert latest[latest.model_id == "openstef_lgbm"].q10.iloc[0] == 1.0


# ------------------------------------------------------------------ workflow and dependency invariants

def test_workflow_is_free_cpu_scheduled_and_writes_only_forecast_data():
    wf = (ROOT / ".github/workflows/forecast-openstef.yml").read_text()
    assert "ubuntu-latest" in wf and "gpu" not in wf.lower() and "secrets." in wf  # GITHUB_TOKEN only
    assert [s for s in wf.split("secrets.")[1:] if not s.startswith("GITHUB_TOKEN")] == []
    assert "group: forecast-data" in wf and "push -q origin forecast-data" in wf
    assert "git add -A ledger evaluation" in wf and "PUBLISH_FORECAST" in wf
    assert "pull_request" not in wf
    # fail closed: schedules run only with the explicit opt-in variable; no pause-style default-on switch
    assert "vars.OPENSTEF_ENABLED == 'true'" in wf and "OPENSTEF_PAUSED" not in wf


def test_requirements_keep_existing_pins_and_pin_openstef():
    def pins(name):
        lines = (ROOT / "streamlit_cloud" / name).read_text().splitlines()
        return dict(line.split("==") for line in lines if "==" in line and not line.startswith("#"))
    ml, ost = pins("forecast-ml-requirements.txt"), pins("forecast-openstef-requirements.txt")
    assert {k: v for k, v in ml.items() if k in ost} == {k: ost[k] for k in ml if k in ost}
    assert ost["openstef-models"] == ost["openstef-core"] == ost["openstef-foundation-models"] == oe.OPENSTEF_VERSION
    assert oe.CHRONOS_REVISIONS[oe.CHRONOS_SIZE] and len(oe.CHRONOS_REVISIONS[oe.CHRONOS_SIZE]) == 40


def test_publication_switch_untouched():
    import mwmodel
    assert mwmodel.PUBLISH_FORECAST is False


# ------------------------------------------------------------------ real engine (only when installed)

@pytest.mark.skipif(not HAS_OPENSTEF, reason="OpenSTEF not installed (installed in the OpenSTEF workflow)")
@pytest.mark.parametrize("kind", ["xgboost", "lgbm"])
def test_real_openstef_quantiles_on_tournament_rows(kind):
    y = hourly(22)  # >= 400 training rows, so the 25 % conformal hold-out reaches 100 rows
    X = tournament.design(y, 6)
    fold = [f for f in tournament.folds(X) if len(f.test.dropna(subset=["y", "lag1"])) >= 12][-1]
    tr, te = fold.train.dropna(subset=["y", "lag1"]), fold.test.dropna(subset=["y", "lag1"])
    feats = [c for c in X.columns if c not in ("y", "target_start")]
    q = oe.fit_predict_quantiles(kind, tr, te, feats, 6)
    assert list(q.index) == list(te.index) and q[["q10", "q50", "q90"]].notna().all().all()
    assert (q.q10 <= q.q50).all() and (q.q50 <= q.q90).all() and (q.q10 >= 0).all()
    assert bool(q["calibrated"].iloc[0])  # a conformal hold-out of >= 100 rows exists
    mae = float((q.q50 - te["y"]).abs().mean())
    assert mae < 20  # a regular daily cycle with 3 MW noise is learnable


@pytest.mark.skipif(not HAS_OPENSTEF, reason="OpenSTEF not installed")
def test_real_openstef_in_tournament_same_cases_as_others():
    from forecasting import mlmodels
    obs_idx = pd.date_range(T0 + timedelta(minutes=3), periods=12 * 480, freq="3min", tz="UTC")
    obs = pd.Series(60 + 40 * np.sin(np.arange(len(obs_idx)) * 2 * np.pi / 480), index=obs_idx)
    res = tournament.run(obs, specs=[mlmodels.Persistence(), oe.OpenstefLgbm()], horizons=(1, 6))
    assert res["status"]["openstef_lgbm"] == "available"
    by = pd.DataFrame(res["scores"]).groupby("horizon_h")["cases"].nunique()
    assert (by == 1).all()  # identical case counts per horizon for every model


def test_fixture_report_is_consistent():
    rep = json.loads((Path(__file__).parent / "fixtures" / "forecast" / "openstef.json").read_text())
    assert rep["openstef_version"] == oe.OPENSTEF_VERSION and rep["horizons_h"][-1] == 48
    for v in rep["variants"].values():
        for r in v.get("scores", []):
            assert r["evidence"] in ("sufficient", "insufficient_evidence")


@pytest.mark.parametrize("lang", ["ka", "en"])
def test_page_section_shows_status_accuracy_and_no_forecast_values(lang):
    from test_forecast_page import run
    from i18n import tr
    at, calls = run(lang)
    text = " ".join(m.value for m in at.markdown) + " ".join(s.value for s in at.subheader)
    assert tr("os_title", lang) in text and tr("os_status_experimental", lang) in text
    assert "evaluation/openstef.json" in calls and "evaluation/latest.csv" not in calls
    tables = [d.value for d in at.dataframe]
    comparison = next(t for t in tables if tr("fc_col_indep", lang) in t.columns and
                      any("OpenSTEF" in str(m) for m in t[tr("fc_col_model", lang)]))
    assert {"MAE, MW", "RMSE, MW", "Bias, MW"} <= set(comparison.columns)
    assert any(str(m).startswith("OpenSTEF") for m in comparison[tr("fc_col_model", lang)])
    assert "LightGBM" in set(comparison[tr("fc_col_model", lang)])  # existing model on the same cases (named since 04.12.2026)
    band = next(t for t in tables if tr("os_coverage", lang) in t.columns)
    assert set(band[tr("os_band_ok", lang)]) == {tr("os_no", lang)}  # no interval validated on real data


def test_selected_model_rule_is_lowest_mean_mae_on_common_horizons():
    """Real fixture: no weather column passed the 80 % rule, so the selection uses GSE-only, where all
    three OpenSTEF models (Chronos-2 included) are scored on the same cases."""
    import forecast_page
    rep = json.loads((Path(__file__).parent / "fixtures" / "forecast" / "openstef.json").read_text())
    summ = forecast_page.openstef_summary(rep, None)
    rows = [r for r in rep["variants"]["gse_only"]["scores"] if r["model_id"].startswith("openstef_")]
    df = pd.DataFrame(rows)
    assert summ["selected"]["variant"] == "gse_only"
    assert summ["selected"]["candidates"] == ["openstef_chronos2", "openstef_lgbm", "openstef_xgboost"]
    assert summ["selected"]["model_id"] == df.groupby("model_id")["mae"].mean().idxmin() == "openstef_chronos2"
    assert summ["status"] == "experimental" and summ["validated_bands"] == []


def test_selected_model_uses_the_weather_variant_only_when_weather_was_used():
    import forecast_page
    score = lambda m, mae: {"horizon_h": 1, "model_id": m, "mae": mae}  # noqa: E731
    gse = {"scores": [score("openstef_lgbm", 10.0), score("openstef_chronos2", 9.0)], "weather_features": {"1": []}}
    weather_unused = {"scores": [score("openstef_lgbm", 10.0)], "weather_features": {"1": []}}
    weather_used = {"scores": [score("openstef_lgbm", 8.0)], "weather_features": {"1": ["zemo:wind_speed_80m"]}}
    pick = lambda w: forecast_page.openstef_summary(  # noqa: E731
        {"variants": {"gse_only": gse, "icon_openmeteo_local_weather": w}}, None)["selected"]
    assert pick(weather_unused)["variant"] == "gse_only" and pick(weather_unused)["model_id"] == "openstef_chronos2"
    assert pick(weather_used)["variant"] == "icon_openmeteo_local_weather" and pick(weather_used)["model_id"] == "openstef_lgbm"


@pytest.mark.skipif(not HAS_OPENSTEF or not __import__("os").environ.get("OPENSTEF_CHRONOS_TEST"),
                    reason="needs OpenSTEF and the cached Chronos-2 weights (set OPENSTEF_CHRONOS_TEST=1)")
def test_real_chronos2_uses_only_history_before_issue():
    y = hourly(10)
    issues = pd.DatetimeIndex([pd.Timestamp(T0 + timedelta(days=8, hours=k)) for k in (0, 5)])
    q = oe.chronos_quantiles(y, issues, 6)
    poisoned = y.copy()
    poisoned[poisoned.index >= issues[0]] = 1e4  # values after the first issue must not matter for it
    q2 = oe.chronos_quantiles(poisoned, issues[:1], 6)
    assert q.notna().all().all() and np.allclose(q.iloc[0].to_numpy(), q2.iloc[0].to_numpy(), atol=1e-3)
    assert (q.q10 <= q.q50).all() and (q.q50 <= q.q90).all()



# ------------------------------------------------------------------ QA W76 regressions

class Clock:
    """Fake clock that advances by ``step`` at every model fit and when read."""

    def __init__(self, start, step=timedelta(0)):
        self.t, self.step = start, step

    def tick(self):
        self.t += self.step

    def __call__(self):
        return self.t


def test_w76_1_issued_at_is_read_after_computation_and_expired_hours_are_dropped(monkeypatch):
    y = hourly()
    issue_t = pd.Timestamp(T0 + timedelta(days=8))
    cutoff = (issue_t + pd.Timedelta(minutes=12)).to_pydatetime()
    clock = Clock(cutoff, timedelta(minutes=40))

    def slow(kind, train, test, feats, h, calibrate=True):
        clock.tick()  # every fit costs 40 minutes of wall clock
        return pd.DataFrame({"q10": [1.0], "q50": [2.0], "q90": [3.0], "calibrated": [False]}, index=test.index)

    monkeypatch.setattr(oe, "fit_predict_quantiles", slow)
    recs, rep = oe.issue(y[y.index < issue_t], issue_t, cutoff, clock, kinds=("xgboost",), horizons=(2, 3, 4, 24))
    # 4 fits -> forecasts ready at 02:52 (cutoff 00:12 + 160 min); hour 2 (01:00-02:00) is over by then,
    # hour 3 (02:00-03:00) is still running and is issued with its honest, shorter effective lead
    assert all(r.issued_at_utc == cutoff + timedelta(minutes=160) for r in recs)
    assert sorted(int((r.valid_from_utc - issue_t.to_pydatetime()) / timedelta(hours=1)) + 1 for r in recs) == [3, 4, 24]
    assert rep["models"]["openstef_xgboost"]["expired_before_ready"] == [2]
    assert not any(r.late for r in recs)


def test_w76_2_excluded_weather_never_returns_through_the_proxy():
    rows = pd.DataFrame({"lag1": [1.0, 2.0, 3.0, 4.0], "y": [1.0, 2.0, 3.0, 4.0],
                         "kartli_ruisi:wind_speed_80m": [np.nan, np.nan, np.nan, 8.0],
                         "target_start": pd.date_range(T0, periods=4, freq="h", tz="UTC")})
    assert oe._frame(rows, ["lag1"], True)["windspeed"].isna().all()  # column excluded by the filter
    poisoned = rows.assign(**{"kartli_ruisi:wind_speed_80m": [99.0] * 4})
    assert oe._frame(poisoned, ["lag1"], True).equals(oe._frame(rows, ["lag1"], True))
    eligible = oe._frame(rows, ["lag1", "kartli_ruisi:wind_speed_80m"], True)
    assert eligible["windspeed"].iloc[-1] == 8.0  # an eligible column is still used


def test_w76_2_eligibility_rule_is_the_tournaments():
    X = pd.DataFrame({"lag1": [1.0] * 10, "y": [1.0] * 10, "target_start": pd.date_range(T0, periods=10, freq="h", tz="UTC"),
                      "zemo:wind_speed_80m": [1.0] * 8 + [np.nan] * 2, "zemo:wind_speed_120m": [1.0] * 7 + [np.nan] * 3})
    assert oe.eligible_features(X, X) == ["lag1", "zemo:wind_speed_80m"]  # 80 % kept, 70 % dropped


def _data(tmp_path, days=12):
    from store import Record, day_path, render_day_csv
    idx = pd.date_range(T0 + timedelta(minutes=3), periods=days * 480, freq="3min", tz="UTC")
    vals = 60 + 40 * np.sin(np.arange(len(idx)) * 2 * np.pi / 480)
    data = tmp_path / "data"
    for d in sorted({t.date() for t in idx}):
        recs = [Record(t.to_pydatetime(), "x", float(v), "ACT", t.to_pydatetime(), "s", "p")
                for t, v in zip(idx, vals, strict=True) if t.date() == d]
        p = data / day_path(d)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(render_day_csv(recs), encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    cutoff = idx[-1]
    (out / "state.json").write_text(json.dumps({"last_cutoff": cutoff.isoformat()}))
    return data, out, cutoff.to_pydatetime()


@pytest.fixture
def engine(monkeypatch):
    """Offline stand-ins for the model calls; the orchestration under test is the real cmd_openstef."""
    calls = {"fit": [], "chronos": [], "eval": [], "fail": set(), "short": set()}
    monkeypatch.setattr(oe, "available", lambda: True)

    def fit(kind, train, test, feats, h, calibrate=True):
        calls["fit"].append((kind, h))
        if kind in calls["fail"]:
            raise RuntimeError("model failure")
        if h in calls["short"]:
            raise InsufficientData("not enough history for this horizon")
        return pd.DataFrame({"q10": [1.0], "q50": [2.0], "q90": [3.0], "calibrated": [False]}, index=test.index)

    def chronos(y, issues, h, **k):
        calls["chronos"].append(h)
        if "chronos2" in calls["fail"]:
            raise RuntimeError("onnx failure")
        if h in calls["short"]:
            raise InsufficientData("not enough history for this horizon")
        return pd.DataFrame({"q10": [1.0], "q50": [2.0], "q90": [3.0]}, index=issues)

    def run(obs, specs=None, weather=None, horizons=(), log=None):
        calls["eval"].append(len(calls["fit"]))  # how many issue fits happened before the evaluation
        return {"status": {}, "notes": {}, "excluded": [], "weather_features": {}, "scores": [],
                "predictions": pd.DataFrame(columns=["model_id"])}

    monkeypatch.setattr(oe, "fit_predict_quantiles", fit)
    monkeypatch.setattr(oe, "chronos_quantiles", chronos)
    from forecasting import tournament as T
    monkeypatch.setattr(T, "run", run)
    monkeypatch.setattr(oe, "ISSUE_HORIZONS", (1, 2, 3, 6, 24))
    return calls


def test_w76_1_issue_runs_before_the_daily_evaluation(tmp_path, engine):
    from forecasting import run
    data, out, cutoff = _data(tmp_path)
    now = cutoff + timedelta(minutes=5)
    res = run.cmd_openstef(data, out, now, force_eval=True, clock=lambda: now + timedelta(minutes=2))
    assert res["issue"]["status"] == "success" and engine["eval"] and engine["eval"][0] == len(engine["fit"]) > 0
    rep = json.loads((out / "evaluation" / "openstef.json").read_text())
    assert rep["issue"]["issued_at"] == (now + timedelta(minutes=2)).isoformat()


def test_w76_3_weather_vintage_is_the_one_used_and_manifest_covers_all_inputs(tmp_path, engine):
    from forecasting import run
    data, out, cutoff = _data(tmp_path)
    obs = run.load_obs(data, cutoff.date(), run.EVAL_DAYS)
    issue_t = pd.Timestamp(cutoff).floor("h")
    used = {"run": (issue_t - pd.Timedelta(hours=6)).isoformat(), "retrieved": (issue_t - pd.Timedelta(hours=1)).isoformat(),
            "sha256": "a" * 64}
    late = {"run": issue_t.isoformat(), "retrieved": (issue_t + pd.Timedelta(minutes=27)).isoformat(), "sha256": "b" * 64}
    d1, m1 = run.openstef_input_manifest(obs, cutoff, issue_t, [used, late])
    assert [w["sha256"] for w in m1["weather_runs"]] == ["a" * 64]  # retrieved after issue_t: not an input
    assert run.openstef_input_manifest(obs, cutoff, issue_t, [used, {**late, "sha256": "c" * 64}])[0] == d1
    assert run.openstef_input_manifest(obs, cutoff, issue_t, [{**used, "sha256": "d" * 64}, late])[0] != d1
    older = obs.copy()
    older.iloc[10] += 1.0  # an old value far outside any short window
    assert run.openstef_input_manifest(older, cutoff, issue_t, [used, late])[0] != d1
    from forecasting.features import Run, asof
    runs = [Run(datetime.fromisoformat(used["run"]), datetime.fromisoformat(used["retrieved"])),
            Run(datetime.fromisoformat(late["run"]), datetime.fromisoformat(late["retrieved"]))]
    assert asof(runs, issue_t.to_pydatetime()).run_utc == datetime.fromisoformat(used["run"])


def test_w76_4_all_failed_is_visible_not_advanced_and_retried(tmp_path, engine):
    from forecasting import run
    data, out, cutoff = _data(tmp_path)
    now = cutoff + timedelta(minutes=5)
    engine["fail"] |= {"xgboost", "lgbm", "chronos2"}
    res = run.cmd_openstef(data, out, now, clock=lambda: now)
    rep = json.loads((out / "evaluation" / "openstef.json").read_text())
    assert res["failed"] and res["issue"]["status"] == "failed" and "issue" not in rep
    assert rep["issue_attempt"]["status"] == "failed" and rep["issue_attempt"]["records"] == 0
    assert run.main.__code__  # main() maps result["failed"] to exit code 2 (checked below)
    engine["fail"].clear()
    n = len(engine["fit"])
    later = now + timedelta(hours=6)  # next scheduled run; same cutoff (no new GSE data in this fixture)
    res2 = run.cmd_openstef(data, out, later, clock=lambda: now + timedelta(minutes=1))
    assert len(engine["fit"]) > n and res2["issue"]["status"] == "success"
    assert json.loads((out / "evaluation" / "openstef.json").read_text())["issue"]["status"] == "success"


def test_w76_4_partial_success_retries_only_missing_keys_and_is_idempotent(tmp_path, engine):
    from forecasting import ledger, run
    data, out, cutoff = _data(tmp_path)
    now = cutoff + timedelta(minutes=5)
    engine["fail"].add("lgbm")
    res = run.cmd_openstef(data, out, now, clock=lambda: now)
    assert res["issue"]["status"] == "partial"
    first = {r.key for r in ledger.read_all(out)}
    engine["fail"].clear()
    engine["fit"].clear()
    later = now + timedelta(hours=6)
    res2 = run.cmd_openstef(data, out, later, clock=lambda: now + timedelta(minutes=1))
    assert {k for k, _h in engine["fit"]} == {"lgbm"}  # only the missing model was recomputed
    keys = {r.key for r in ledger.read_all(out)}
    assert first < keys and res2["issue"]["status"] == "success"
    res3 = run.cmd_openstef(data, out, later + timedelta(hours=6), clock=lambda: now + timedelta(minutes=2))
    assert res3["issue"] == "no new cutoff" and {r.key for r in ledger.read_all(out)} == keys


def test_w76_4_main_exits_nonzero_when_no_record_was_produced(monkeypatch, tmp_path):
    from forecasting import run
    monkeypatch.setattr(run, "cmd_openstef", lambda *a, **k: {"result": "openstef", "failed": True})
    assert run.main(["openstef", "--data-dir", str(tmp_path), "--out-dir", str(tmp_path)]) == 2
    monkeypatch.setattr(run, "cmd_openstef", lambda *a, **k: {"result": "openstef", "failed": False})
    assert run.main(["openstef", "--data-dir", str(tmp_path), "--out-dir", str(tmp_path)]) == 0


def test_w76_5_disjoint_horizons_do_not_crash_the_summary():
    import forecast_page
    rep = {"variants": {"gse_only": {"scores": [
        {"horizon_h": 1, "model_id": "openstef_xgboost", "mae": 10.0},
        {"horizon_h": 48, "model_id": "openstef_lgbm", "mae": 50.0}]}}}
    summ = forecast_page.openstef_summary(rep, None)
    assert summ["selected"]["model_id"] is None and summ["selected"]["horizons"] == []
    assert forecast_page.openstef_summary({"variants": {}}, None)["selected"] is None


@pytest.mark.skipif(not HAS_OPENSTEF, reason="OpenSTEF not installed")
def test_real_cmd_openstef_end_to_end(tmp_path, monkeypatch):
    """Exact-HEAD acceptance with the real OpenSTEF models (XGBoost, LightGBM; Chronos-2 too when its
    weights are available): issue -> ledger -> report, on a small synthetic archive."""
    import os

    from forecasting import ledger, run
    data, out, cutoff = _data(tmp_path, days=12)
    monkeypatch.setattr(run, "OPENSTEF_HORIZONS", (1, 6))
    kinds = ("xgboost", "lgbm", "chronos2") if os.environ.get("OPENSTEF_CHRONOS_TEST") else ("xgboost", "lgbm")
    real_issue = oe.issue
    monkeypatch.setattr(oe, "ISSUE_HORIZONS", (2, 6, 24))
    monkeypatch.setattr(oe, "issue", lambda *a, **k: real_issue(*a, **{**k, "kinds": kinds}))
    if not os.environ.get("OPENSTEF_CHRONOS_TEST"):
        monkeypatch.setattr(oe, "specs", lambda: [oe.OpenstefXgb(), oe.OpenstefLgbm()])
    import time
    now = cutoff + timedelta(minutes=3)
    t0 = time.monotonic()
    res = run.cmd_openstef(data, out, now, force_eval=True,  # clock = now + real elapsed computation time
                           clock=lambda: (now + timedelta(seconds=time.monotonic() - t0)).replace(microsecond=0))
    assert res["issue"]["status"] == "success" and not res["failed"]
    recs = ledger.read_all(out)
    assert {r.model_id for r in recs} == {f"openstef_{k}" for k in kinds} and all(not r.late for r in recs)
    assert all(r.issued_at_utc >= now and r.inputs_sha256 for r in recs)
    rep = json.loads((out / "evaluation" / "openstef.json").read_text())
    scored = {r["model_id"] for r in rep["variants"]["gse_only"]["scores"]}
    assert {"persistence", "openstef_xgboost", "openstef_lgbm"} <= scored



def test_w76_4_insufficient_horizon_within_each_model_is_partial_and_recovered(tmp_path, engine):
    from forecasting import ledger, run
    data, out, cutoff = _data(tmp_path)
    now = cutoff + timedelta(minutes=5)
    engine["short"].add(24)  # every model: short horizons fine, 24 h lacks training history
    res = run.cmd_openstef(data, out, now, clock=lambda: now)
    rep = json.loads((out / "evaluation" / "openstef.json").read_text())
    assert res["issue"]["status"] == "partial" and not res["failed"]
    for m in ("openstef_xgboost", "openstef_lgbm", "openstef_chronos2"):
        assert rep["issue"]["missing_keys"][m] == [24]
        assert rep["issue_attempt"]["models"][m]["insufficient"] == [24] and rep["issue_attempt"]["models"][m]["errors"] == 0
    first = {r.key for r in ledger.read_all(out)}
    engine["short"].clear()  # history backfilled, cutoff unchanged
    engine["fit"].clear()
    engine["chronos"].clear()
    res2 = run.cmd_openstef(data, out, now + timedelta(hours=6), clock=lambda: now + timedelta(minutes=1))
    assert res2["issue"]["status"] == "success"
    assert set(engine["fit"]) == {("xgboost", 24), ("lgbm", 24)} and engine["chronos"] == [24]  # only missing keys
    keys = {r.key for r in ledger.read_all(out)}
    assert first < keys and len(keys - first) == 3  # prior rows preserved; one new row per model
    res3 = run.cmd_openstef(data, out, now + timedelta(hours=12), clock=lambda: now + timedelta(minutes=2))
    assert res3["issue"] == "no new cutoff" and {r.key for r in ledger.read_all(out)} == keys


def test_w76_4_retries_are_bounded_and_expired_keys_do_not_cause_retries(tmp_path, engine):
    from forecasting import run
    data, out, cutoff = _data(tmp_path)
    now = cutoff + timedelta(minutes=5)
    engine["short"].add(24)  # never recovers
    results = [run.cmd_openstef(data, out, now + timedelta(hours=6 * k), clock=lambda: now)["issue"]
               for k in range(run.OPENSTEF_MAX_ATTEMPTS + 2)]
    assert [r["status"] for r in results[:run.OPENSTEF_MAX_ATTEMPTS]] == ["partial"] * run.OPENSTEF_MAX_ATTEMPTS
    assert all(str(r).startswith("retry limit reached") for r in results[run.OPENSTEF_MAX_ATTEMPTS:])
    rep = json.loads((out / "evaluation" / "openstef.json").read_text())
    assert rep["issue"]["attempts"] == run.OPENSTEF_MAX_ATTEMPTS and rep["issue"]["missing_keys"]["openstef_lgbm"] == [24]


def test_w76_4_horizon_expired_at_completion_counts_as_accounted(tmp_path, engine):
    from forecasting import run
    data, out, cutoff = _data(tmp_path)
    now = cutoff + timedelta(minutes=5)
    # forecasts ready 2 h 10 min after the cutoff: hours 2 and 3 are over, 6 and 24 still issued
    res = run.cmd_openstef(data, out, now, clock=lambda: cutoff + timedelta(hours=2, minutes=10))
    rep = json.loads((out / "evaluation" / "openstef.json").read_text())
    assert res["issue"]["status"] == "success"
    assert all(set(v) >= {1, 2} for v in rep["issue"]["expired_keys"].values())
    assert all(v == [] for v in rep["issue"]["missing_keys"].values())


def test_w76_4_all_failed_attempts_are_bounded_per_cutoff(tmp_path, engine):
    from forecasting import run
    data, out, cutoff = _data(tmp_path)
    engine["fail"] |= {"xgboost", "lgbm", "chronos2"}
    seen = []
    for k in range(run.OPENSTEF_MAX_ATTEMPTS + 1):
        at = cutoff + timedelta(minutes=5, hours=6 * k)
        before = len(engine["fit"]) + len(engine["chronos"])
        res = run.cmd_openstef(data, out, at, clock=lambda at=at: at)
        seen.append((res["issue"], len(engine["fit"]) + len(engine["chronos"]) - before, res["failed"]))
    rep = json.loads((out / "evaluation" / "openstef.json").read_text())
    assert [s[0]["status"] for s in seen[:4] if isinstance(s[0], dict)] == ["failed"] * 4
    assert rep["attempts_by_cutoff"][cutoff.isoformat()] == run.OPENSTEF_MAX_ATTEMPTS
    assert str(seen[4][0]).startswith("retry limit reached (failed)") and seen[4][1] == 0 and seen[4][2]  # no model run
    assert "issue" not in rep  # no successful ledger rows were invented to hold the counter
    # a genuinely new cutoff gets its own budget
    new_cut = cutoff + timedelta(hours=1)
    (out / "state.json").write_text(json.dumps({"last_cutoff": new_cut.isoformat()}))
    from store import Record, day_path, parse_day_csv, render_day_csv
    p = data / day_path(new_cut.date())
    old = parse_day_csv(p.read_text()) if p.exists() else []
    extra = [Record((cutoff + timedelta(minutes=3 * i)).replace(tzinfo=UTC), "x", 50.0, "ACT", new_cut, "s", "p")
             for i in range(1, 21)]
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(render_day_csv(old + extra), encoding="utf-8")
    engine["fail"].clear()
    late = cutoff + timedelta(hours=31)
    res = run.cmd_openstef(data, out, late, clock=lambda: new_cut + timedelta(minutes=2))
    assert res["issue"]["status"] in ("success", "partial") and res["issue"]["cutoff"] == new_cut.isoformat()


def test_w76_4_expired_missing_key_is_not_run_and_is_recorded_as_expired(tmp_path, engine):
    from forecasting import run
    data, out, cutoff = _data(tmp_path)
    now = cutoff + timedelta(minutes=5)
    engine["short"].add(24)
    run.cmd_openstef(data, out, now, clock=lambda: now)
    engine["short"].clear()
    engine["fit"].clear()
    engine["chronos"].clear()
    later = now + timedelta(hours=25)  # h=24 (cutoff+23 h .. +24 h) is over; the clock really advances
    res = run.cmd_openstef(data, out, later, clock=lambda: later)
    rep = json.loads((out / "evaluation" / "openstef.json").read_text())
    assert engine["fit"] == [] and engine["chronos"] == []  # zero model calls for the expired key
    assert res["issue"]["status"] == "success"
    for m in ("openstef_xgboost", "openstef_lgbm", "openstef_chronos2"):
        assert 24 in rep["issue"]["expired_keys"][m] and rep["issue"]["missing_keys"][m] == []


def test_w76_4_unfilled_key_expiring_during_computation_is_terminal(monkeypatch):
    y = hourly()
    issue_t = pd.Timestamp(T0 + timedelta(days=8))
    cutoff = issue_t.to_pydatetime()
    clock = Clock(cutoff, timedelta(minutes=50))

    def fit(kind, train, test, feats, h, calibrate=True):
        clock.tick()
        if h == 2:
            raise InsufficientData("short")
        if h == 3:
            raise RuntimeError("boom")
        return pd.DataFrame({"q10": [1.0], "q50": [2.0], "q90": [3.0], "calibrated": [False]}, index=test.index)

    monkeypatch.setattr(oe, "fit_predict_quantiles", fit)
    recs, rep = oe.issue(y[y.index < issue_t], issue_t, cutoff, clock, kinds=("xgboost",), horizons=(2, 3, 24))
    m = rep["models"]["openstef_xgboost"]
    # 3 fits x 50 min -> ready at +150 min: hours 2 (ends +2 h) is over; hour 3 (ends +3 h) is not
    assert m["expired_before_ready"] == [2] and m["insufficient"] == [] and m["errored"] == [3]
    assert m["issued_hours"] == [24] and m["errors"] == 1

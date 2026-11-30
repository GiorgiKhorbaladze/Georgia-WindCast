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
    recs, rep = oe.issue(y[y.index < issue_t], issue_t, cutoff, cutoff + timedelta(minutes=20),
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
    recs, _ = oe.issue(y[y.index < issue_t], issue_t, issue_t.to_pydatetime(), issue_t.to_pydatetime(),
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
    recs, rep = oe.issue(y[y.index < issue_t], issue_t, issue_t.to_pydatetime(), issue_t.to_pydatetime(),
                         kinds=("xgboost",), horizons=(2, 3, 6, 12))
    assert len(recs) == 2 and rep["models"]["openstef_xgboost"]["issued_hours"] == 2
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
    recs, rep = oe.issue(y, issue_t, issue_t.to_pydatetime(), issue_t.to_pydatetime(), kinds=("xgboost",),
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
    assert "lightgbm" in set(comparison[tr("fc_col_model", lang)])  # existing model on the same cases
    band = next(t for t in tables if tr("os_coverage", lang) in t.columns)
    assert set(band[tr("os_band_ok", lang)]) == {tr("os_no", lang)}  # no interval validated on real data


def test_selected_model_rule_is_lowest_mean_mae_on_common_horizons():
    import forecast_page
    rep = json.loads((Path(__file__).parent / "fixtures" / "forecast" / "openstef.json").read_text())
    summ = forecast_page.openstef_summary(rep, None)
    rows = [r for r in rep["variants"]["icon_openmeteo_local_weather"]["scores"] if r["model_id"].startswith("openstef_")]
    df = pd.DataFrame(rows)
    assert summ["selected"]["variant"] == "icon_openmeteo_local_weather"
    assert summ["selected"]["model_id"] == df.groupby("model_id")["mae"].mean().idxmin()
    assert summ["status"] == "experimental" and summ["validated_bands"] == []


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

"""Page "ქარის გენერაციის პროგნოზი / Wind Generation Forecast" (Issue #57, stage I, experimental).

Reads the outputs of .github/workflows/forecast.yml from the `forecast-data` branch. While
``mwmodel.PUBLISH_FORECAST`` is False the page shows only the evaluation of past forecasts
(accuracy against GSE observations) and the timing of the latest issue, never the forecast
values themselves.
"""

from __future__ import annotations

import io
import json
import os
from datetime import timedelta

import httpx
import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import forecast_display as fd
import mwmodel
import ui
from forecasting import gate as fgate
from i18n import T, tr

BASE = os.environ.get("WINDCAST_FORECAST_BASE_URL",
                      "https://raw.githubusercontent.com/GiorgiKhorbaladze/Georgia-WindCast/forecast-data/")
CADENCES = ("3m", "15m", "1h", "1d", "1mo")
COLORS = {"persistence": "#8ea4b8", "damped_trend": "#2dd4bf", "climatology": "#f5b84a"}


def fetch(path: str, base: str = BASE) -> str | None:
    with httpx.Client(timeout=10, follow_redirects=False) as client:
        resp = client.get(base + path)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.text


@st.cache_data(ttl=timedelta(minutes=10), show_spinner=False)
def load() -> dict:
    out = {"board": None, "history": None, "day_ahead": None, "tournament": None, "openstef": None, "dayahead": None,
           "error": None}
    try:
        text = fetch("evaluation/leaderboard.json")
        if text:
            out["board"] = json.loads(text)
            tour = fetch("evaluation/tournament.json")
            out["tournament"] = json.loads(tour) if tour else None
            ost = fetch("evaluation/openstef.json")
            out["openstef"] = json.loads(ost) if ost else None
            dah = fetch("evaluation/dayahead.json")
            out["dayahead"] = json.loads(dah) if dah else None
            for key, name in (("history", "history_backtest.csv"), ("history_live", "history_live.csv"),
                              ("day_ahead", "day_ahead_live.csv")):
                body = fetch(f"evaluation/{name}")
                out[key] = _csv(body)
    except (httpx.HTTPError, ValueError) as exc:
        out["error"] = type(exc).__name__
    return out


def _csv(body: str | None) -> pd.DataFrame | None:
    """An evaluation file with no rows yet is written as an empty CSV: treat it as no data."""
    if not body or not body.strip():
        return None
    try:
        return pd.read_csv(io.StringIO(body))
    except pd.errors.EmptyDataError:
        return None


def model_name(mid: str, lang: str) -> str:
    for sfx, key in (("+wx", "fc_sfx_wx"), ("@wxwin", "fc_sfx_wxwin")):
        if mid.endswith(sfx):
            return model_name(mid[: -len(sfx)], lang) + tr(key, lang)
    key = f"fc_m_{mid}"
    return tr(key, lang) if key in T else mid


def horizon_label(minutes: int, lang: str) -> str:
    return f"{minutes} {tr('fc_min', lang)}" if minutes < 60 else f"{minutes // 60} {tr('fc_h', lang)}"


def render(lang: str, reader=None, now=None) -> None:
    ui.hero(tr("page_gen_forecast", lang), tr("fc_subtitle", lang),
            ui.badge(tr("fc_experimental", lang), "unverified"))
    ui.note(tr("fc_withheld", lang) if not mwmodel.PUBLISH_FORECAST else tr("fc_published", lang))
    data = load()
    board = data["board"]
    if mwmodel.PUBLISH_FORECAST:  # release switch: off until the owner approves publication
        _mw_forecast(lang, board, reader, now)
    if data["error"]:
        st.warning(tr("fc_load_error", lang))
    if not board:
        st.info(tr("fc_no_data", lang))
        return
    live = board.get("live", {}).get("coverage", {})
    cards = [ui.card(tr("fc_last_obs", lang), _local(board.get("latest_observation")), "", tr("fc_last_obs_sub", lang)),
             ui.card(tr("fc_evaluated", lang), _local(board.get("generated_at")), ""),
             ui.card(tr("fc_live_count", lang), str(live.get("forecasts", 0)), "",
                     tr("fc_late_share", lang, pct=f"{100 * live.get('late_share', 0):.0f}%"))]
    ui.cards(cards)
    ui.note(tr("fc_late_note", lang))

    cadence = st.radio(tr("fc_cadence", lang), CADENCES, horizontal=True, key="fc_cad",
                       format_func=lambda c: tr(f"fc_c_{c}", lang))
    if cadence == "1mo":
        st.info(tr("fc_monthly_note", lang))
        return
    if cadence == "1d":
        _day_ahead(data["day_ahead"], lang)
        return
    source = st.radio(tr("fc_source", lang), ("backtest", "live"), horizontal=True, key="fc_src",
                      format_func=lambda s: tr(f"fc_src_{s}", lang))
    rows = [r for r in (board.get(source) or {}).get("leaderboard", []) if r["cadence"] == cadence]
    if not rows:
        st.info(tr("fc_no_cases", lang))
        return
    df = pd.DataFrame(rows)
    if (df["evidence"] == "insufficient_evidence").any():
        st.warning(tr("fc_insufficient", lang, days=board.get("min_days"), cases=board.get("min_cases")))
    st.subheader(tr("fc_mae_by_h", lang))
    ui.chart(_mae_chart(df, lang))
    st.subheader(tr("fc_table", lang))
    table = pd.DataFrame({
        tr("fc_col_h", lang): [horizon_label(m, lang) for m in df.horizon_min],
        tr("fc_col_model", lang): [model_name(m, lang) for m in df.model_id],
        "MAE, MW": df.mae.round(2), "RMSE, MW": df.rmse.round(2), "Bias, MW": df.bias.round(2),
        tr("fc_col_skill", lang): [tr("fc_reference", lang) if m == "persistence" else "-" if s is None else f"{s:+.3f}"
                                   for m, s in zip(df.model_id, df.skill, strict=True)],
        tr("fc_col_ci", lang): ["-" if c is None else f"{c[0]:+.2f} ... {c[1]:+.2f}" for c in df.skill_90ci],
        tr("fc_col_cases", lang): df.cases, tr("fc_col_days", lang): df.days,
        tr("fc_col_evidence", lang): [tr(f"fc_ev_{e}", lang) for e in df.evidence],
    })
    st.dataframe(table, hide_index=True, width="stretch")
    st.download_button(tr("wh_csv", lang), df.drop(columns=["skill_90ci"]).to_csv(index=False).encode("utf-8-sig"),
                       f"forecast_scores_{source}_{cadence}.csv", "text/csv", key="fc_csv")
    hist = data["history"] if source == "backtest" else data.get("history_live")
    if hist is not None and len(hist):
        st.subheader(tr("fc_history", lang))
        ui.chart(_history_chart(hist[hist.cadence == cadence], lang))
    _tournament(data.get("tournament"), lang)
    _day_ahead_contract(data.get("dayahead"), lang)
    _openstef(data.get("openstef"), board, lang)
    ui.note(tr("fc_method", lang))


def _local(iso: str | None) -> str:
    if not iso:
        return "-"
    return pd.Timestamp(iso).tz_convert("Asia/Tbilisi").strftime("%d.%m.%Y %H:%M")


def _mae_chart(df: pd.DataFrame, lang: str) -> go.Figure:
    fig = go.Figure()
    for mid, g in df.groupby("model_id"):
        g = g.sort_values("horizon_min")
        fig.add_scatter(x=[horizon_label(m, lang) for m in g.horizon_min], y=g.mae, mode="lines+markers",
                        name=model_name(mid, lang), line=dict(color=COLORS.get(mid)))
    return ui.style(fig, 320, "MAE, MW")


def _history_chart(h: pd.DataFrame, lang: str) -> go.Figure:
    fig = go.Figure()
    first = h.horizon_min.min() if len(h) else None
    for mid, g in h[h.horizon_min == first].groupby("model_id"):
        fig.add_scatter(x=g.day, y=g.mae, mode="lines+markers", name=model_name(mid, lang),
                        line=dict(color=COLORS.get(mid)))
    return ui.style(fig, 280, "MAE, MW")


def _day_ahead(df: pd.DataFrame | None, lang: str) -> None:
    if df is None or df.empty or not df["complete"].any():
        st.info(tr("fc_day_none", lang))
        return
    ok = df[df["complete"]].copy()
    ok["error_mwh"] = ok.forecast_mwh - ok.actual_mwh
    g = ok.groupby("model_id")["error_mwh"]
    st.dataframe(pd.DataFrame({tr("fc_col_model", lang): [model_name(m, lang) for m in g.mean().index],
                               "MAE, MWh": g.apply(lambda e: e.abs().mean()).round(1).values,
                               "Bias, MWh": g.mean().round(1).values, tr("fc_col_days", lang): g.size().values}),
                 hide_index=True, width="stretch")


def _tournament(t: dict | None, lang: str) -> None:
    """Daily challenger tournament: hourly cadence, identical independent day folds for every model."""
    if not t:
        return
    st.subheader(tr("fc_tour", lang))
    ui.note(tr("fc_tour_note", lang))
    variants = list((t.get("variants") or {}).keys())
    if not variants:
        return
    name = st.radio(tr("fc_tour_variant", lang), variants, horizontal=True, key="fc_tour_v",
                    format_func=lambda v: _variant_label(v, lang))
    v = t["variants"][name]
    unavailable = [m for m, s in v.get("status", {}).items() if s != "available"]
    if unavailable:
        st.caption(tr("fc_tour_unavail", lang, models=", ".join(f"{m} ({v['status'][m]})" for m in unavailable)))
    rows = v.get("scores") or []
    if not rows:
        st.info(tr("fc_no_cases", lang))
        return
    df = pd.DataFrame(rows)
    st.dataframe(pd.DataFrame({
        tr("fc_col_h", lang): [f"{h} {tr('fc_h', lang)}" for h in df.horizon_h],
        tr("fc_col_model", lang): [model_name(m, lang) for m in df.model_id],
        "MAE, MW": df.mae.round(2), "RMSE, MW": df.rmse.round(2), "Bias, MW": df.bias.round(2),
        tr("fc_col_skill", lang): [tr("fc_reference", lang) if m == "persistence" else "-" if s is None else f"{s:+.3f}"
                                   for m, s in zip(df.model_id, df.skill, strict=True)],
        tr("fc_col_ci", lang): ["-" if c is None else f"{c[0]:+.2f} ... {c[1]:+.2f}" for c in df.skill_90ci],
        tr("fc_col_cases", lang): df.cases, tr("fc_col_indep", lang): df.independent_days,
        tr("fc_col_evidence", lang): [tr(f"fc_ev_{e}", lang) for e in df.evidence],
    }), hide_index=True, width="stretch")
    for h, info in sorted((v.get("weather_folds") or {}).items(), key=lambda kv: int(kv[0])):
        st.caption(tr("fc_tour_wxfolds", lang, used=info.get("folds_with_weather", 0), total=info.get("folds", 0), h=h))
    if t.get("weather_ablation"):
        st.caption(tr("fc_tour_noweather", lang))


def day_ahead_table(rep: dict | None, kind: str = "backtest") -> dict | None:
    """Metrics of the Day-Ahead evaluation (no forecast MW series: those never reach the site)."""
    k = ((rep or {}).get("kinds") or {}).get(kind) or {}
    cohorts = k.get("cohorts") or {}
    name = "with_weather_days" if (cohorts.get("with_weather_days") or {}).get("days") else "gse_models_all_days"
    c = cohorts.get(name)
    if not c or not c.get("scores"):
        return None
    return {"cohort": name, "status": k.get("status", "insufficient_evidence"), "days": c["days"], "rows": c["scores"]}


def _day_ahead_contract(rep: dict | None, lang: str) -> None:
    """Contract day-ahead/1 (12:00-local issue, next local day): evaluation metrics only."""
    summ = day_ahead_table(rep)
    if not summ:
        return
    st.subheader(tr("fc_da", lang))
    ui.note(tr("fc_da_note", lang))
    st.caption(tr("fc_da_status", lang, status=tr(f"fc_da_st_{summ['status']}", lang), days=summ["days"])
               + " " + tr(f"fc_da_cohort_{summ['cohort']}", lang) + ".")
    fmt = lambda v, d=1: "-" if v is None else f"{v:.{d}f}"  # noqa: E731
    rows = summ["rows"]
    st.dataframe(pd.DataFrame({
        tr("fc_col_model", lang): [model_name(r["model_id"], lang) for r in rows],
        "MAE, MW": [fmt(r["mae"]) for r in rows], "RMSE, MW": [fmt(r["rmse"]) for r in rows],
        "Bias, MW": [fmt(r["bias"]) for r in rows],
        tr("fc_da_col_energy", lang): [fmt(r["energy"]["mean_abs_mwh"], 0) for r in rows],
        tr("fc_da_col_low", lang): [fmt(r["low_wind"]["mae"]) for r in rows],
        tr("fc_da_col_high", lang): [fmt(r["high_generation"]["mae"]) for r in rows],
        tr("fc_da_col_ramp_sign", lang): [fmt(r["ramps"].get("sign_hit_rate"), 2) for r in rows],
        tr("fc_da_col_ramp", lang): [fmt(r["ramps"].get("sign_and_half_magnitude_hit_rate",
                                                        r["ramps"].get("direction_hit_rate")), 2) for r in rows],
        tr("fc_col_ci", lang): ["-" if not r.get("skill_90ci") else f"{r['skill_90ci'][0]:+.2f} ... {r['skill_90ci'][1]:+.2f}"
                                for r in rows],
    }), hide_index=True, width="stretch")
    if not ((rep.get("kinds") or {}).get("live") or {}).get("forecasts"):
        st.caption(tr("fc_da_live_none", lang))


OPENSTEF_VARIANTS = ("icon_openmeteo_local_weather", "gse_only")


def selection_variant(variants: dict) -> str | None:
    """Which comparison the selected model comes from. The weather variant only if weather columns
    were actually used there (it then differs from GSE-only); otherwise GSE-only, which holds ALL
    OpenSTEF models (Chronos-2 included) on the same folds and cases. While no weather column passes
    the tournament's 80 % coverage rule, the weather variant is identical to GSE-only minus
    Chronos-2, so choosing it would silently drop a model from the comparison."""
    weather = variants.get("icon_openmeteo_local_weather") or {}
    used = any(cols for cols in (weather.get("weather_features") or {}).values())
    if used and weather.get("scores"):
        return "icon_openmeteo_local_weather"
    if (variants.get("gse_only") or {}).get("scores"):
        return "gse_only"
    return next((n for n in OPENSTEF_VARIANTS if (variants.get(n) or {}).get("scores")), None)


def openstef_summary(rep: dict | None, board: dict | None) -> dict | None:
    """Everything the OpenSTEF section shows, derived from evaluation/openstef.json and the live
    leaderboard; no MW forecast values (those appear only through the publication gate)."""
    if not rep:
        return None
    gate = fgate.evaluate(board)
    live_rows = [r for r in gate["rows"] if r["model_id"].startswith("openstef_")]
    passing = [r for r in live_rows if r["passes"]]
    variants = {k: v for k, v in (rep.get("variants") or {}).items() if v.get("scores")}
    name = selection_variant(variants)
    selected = None
    rows = [r for r in (variants.get(name) or {}).get("scores", []) if r["model_id"].startswith("openstef_")]
    if rows:  # rule: lowest mean MAE over the horizons ALL OpenSTEF models in that variant were scored on
        df = pd.DataFrame(rows)
        hs = set.intersection(*(set(g.horizon_h) for _, g in df.groupby("model_id")))
        if not hs:  # models scored on disjoint horizons: no fair comparison, nothing selected (W76-5)
            selected = {"model_id": None, "variant": name, "mean_mae": None, "horizons": []}
        else:
            mean = df[df.horizon_h.isin(hs)].groupby("model_id")["mae"].mean()
            selected = {"model_id": mean.idxmin(), "variant": name, "mean_mae": float(mean.min()),
                        "horizons": sorted(int(h) for h in hs), "candidates": sorted(mean.index)}
    intervals = rep.get("intervals") or {}
    return {"rep": rep, "variants": variants, "selected": selected, "live_rows": live_rows,
            "passing": passing, "status": "eligible" if passing else "experimental",
            "validated_bands": sorted({(m, int(h)) for v in intervals.values() for m, hs in v.items()
                                       for h, x in hs.items() if x.get("validated")})}


def _openstef(rep: dict | None, board: dict | None, lang: str) -> None:
    """OpenSTEF engine: status, selected model, update times, out-of-sample accuracy against the
    existing models on identical folds, and interval validation. Forecast values themselves follow
    the same publication gate as every model (``_mw_forecast``)."""
    st.subheader(tr("os_title", lang))
    summ = openstef_summary(rep, board)
    if summ is None:
        st.info(tr("os_none", lang))
        return
    rep, sel = summ["rep"], summ["selected"]
    st.markdown(ui.badge(tr(f"os_status_{summ['status']}", lang), "fresh" if summ["status"] == "eligible" else "unverified"),
                unsafe_allow_html=True)
    issue = rep.get("issue") or {}
    data = rep.get("data") or {}
    ui.cards([
        ui.card(tr("os_selected", lang), model_name(sel["model_id"], lang) if sel and sel["model_id"] else "-", "",
                tr("os_selected_sub", lang, mae=f"{sel['mean_mae']:.1f}") if sel and sel["model_id"]
                else tr("os_no_common", lang) if sel else ""),
        ui.card(tr("os_issued", lang), _local(issue.get("issued_at")), "",
                tr("os_cutoff", lang, t=_local(issue.get("cutoff")))),
        ui.card(tr("os_evaluated", lang), _local(rep.get("evaluated_at")), "", f"OpenSTEF {rep.get('openstef_version', '')}"),
        ui.card(tr("os_data", lang), str(data.get("complete_hours", 0)), tr("os_hours", lang),
                tr("os_icon_runs", lang, n=data.get("icon_runs", 0))),
    ])
    attempt = rep.get("issue_attempt") or {}
    if attempt.get("status") in ("failed", "partial"):
        st.caption(tr(f"os_attempt_{attempt['status']}", lang, t=_local(attempt.get("attempted_at"))))
    ui.note(tr("os_note", lang, days=fgate.MIN_DAYS, cases=fgate.MIN_CASES))
    if not summ["variants"]:
        st.info(tr("fc_no_cases", lang))
        return
    names = [v for v in OPENSTEF_VARIANTS if v in summ["variants"]]
    name = st.radio(tr("fc_tour_variant", lang), names, horizontal=True, key="os_v",
                    format_func=lambda v: _variant_label(v, lang))
    df = pd.DataFrame(summ["variants"][name]["scores"])
    st.dataframe(pd.DataFrame({
        tr("fc_col_h", lang): [f"{h} {tr('fc_h', lang)}" for h in df.horizon_h],
        tr("fc_col_model", lang): [model_name(m, lang) for m in df.model_id],
        "MAE, MW": df.mae.round(2), "RMSE, MW": df.rmse.round(2), "Bias, MW": df.bias.round(2),
        tr("fc_col_skill", lang): [tr("fc_reference", lang) if m == "persistence" else "-" if s is None else f"{s:+.3f}"
                                   for m, s in zip(df.model_id, df.skill, strict=True)],
        tr("fc_col_ci", lang): ["-" if c is None else f"{c[0]:+.2f} ... {c[1]:+.2f}" for c in df.skill_90ci],
        tr("fc_col_cases", lang): df.cases, tr("fc_col_indep", lang): df.independent_days,
        tr("fc_col_evidence", lang): [tr(f"fc_ev_{e}", lang) for e in df.evidence],
    }), hide_index=True, width="stretch")
    iv = (rep.get("intervals") or {}).get(name) or {}
    rows = [(m, int(h), x) for m, hs in iv.items() for h, x in hs.items()]
    if rows:
        st.caption(tr("os_band_title", lang))
        st.dataframe(pd.DataFrame({
            tr("fc_col_model", lang): [model_name(m, lang) for m, _h, _x in rows],
            tr("fc_col_h", lang): [f"{h} {tr('fc_h', lang)}" for _m, h, _x in rows],
            tr("os_coverage", lang): [f"{100 * x['coverage']:.0f}%" for _m, _h, x in rows],
            tr("os_width", lang): [round(x["mean_width"], 1) for _m, _h, x in rows],
            tr("fc_col_cases", lang): [x["cases"] for _m, _h, x in rows],
            tr("os_band_ok", lang): [tr("os_yes" if x["validated"] else "os_no", lang) for _m, _h, x in rows],
        }), hide_index=True, width="stretch")
        ui.note(tr("os_band_rule", lang))
    if summ["live_rows"]:
        reasons = sorted({w for r in summ["live_rows"] for w in r["reasons"] if "days" in w or "cases" in w})
        st.caption(tr("os_gate", lang, n=len(summ["passing"]), total=len(summ["live_rows"]),
                      why="; ".join(reasons[:3]) or "-"))


@st.cache_data(ttl=timedelta(minutes=5), show_spinner=False)
def load_latest() -> str | None:
    """Fetched only while the release switch is on."""
    try:
        return fetch("evaluation/latest.csv")
    except httpx.HTTPError:
        return None


def _mw_forecast(lang: str, board: dict | None, reader, now) -> None:
    """Website MW forecast. Fail closed: only (model, cadence, horizon) keys that passed the live
    publication gate are shown; nothing at all when none passed. The switch alone never exposes
    values that did not pass."""
    now = now or pd.Timestamp.now(tz="UTC").to_pydatetime()
    st.subheader(tr("fcd_title", lang))
    ui.note(tr("fcd_label", lang))
    keys = fd.eligible(fgate.evaluate(board))
    if not keys:
        st.info(tr("fcd_gate_none", lang))
        ui.note(tr("fcd_gate_note", lang, days=fgate.MIN_DAYS, cases=fgate.MIN_CASES))
        return
    latest = fd.parse(load_latest())
    if latest.dropped:
        st.caption(tr("fcd_dropped", lang, n=latest.dropped))
    models = sorted({m for (m, _c) in keys} & set(latest.rows.model_id))
    if not models:
        st.info(tr("fcd_unavailable", lang))
        return
    c1, c2 = st.columns(2)
    model = c1.selectbox(tr("fc_col_model", lang), models, key="fcd_model", format_func=lambda m: model_name(m, lang))
    cadences = [c for c in fd.CADENCES if (model, c) in keys]
    cadence = c2.radio(tr("fc_cadence", lang), cadences, index=len(cadences) - 1, horizontal=True, key="fcd_cad",
                       format_func=lambda c: tr(f"fc_c_{c}", lang))
    s = fd.series(latest.rows, model, cadence)
    state = fd.status(s, now)
    if state == "stale":
        st.warning(tr("fcd_stale", lang, t=fd.local(s["cutoff"].max())))
        return
    if state != "ok":
        st.info(tr("fcd_unavailable", lang))
        return
    s = fd.publishable(s, keys, model, cadence)
    if s.empty:
        st.info(tr("fcd_unavailable", lang))
        return
    first = s.iloc[0]
    ui.cards([ui.card(tr("fcd_issued", lang), fd.local(first.issued), ""),
              ui.card(tr("fcd_cutoff", lang), fd.local(first.cutoff), ""),
              ui.card(tr("fc_col_model", lang), model_name(model, lang), "")])
    actual = _actuals(reader, now)
    if actual is None:  # actuals are context only; the forecast is still shown
        st.caption(tr("fcd_no_actual", lang))
        actual = pd.DataFrame(columns=["t", "mw"])
    ui.chart(_mw_chart(s, actual, lang))
    band = fd.has_band(s)
    table = pd.DataFrame({
        tr("fc_col_h", lang): [horizon_label(int(h), lang) for h in s.horizon_min],
        tr("fcd_lead", lang): [_lead(int(m), lang) for m in s.lead_min],
        tr("fcd_valid", lang): [f"{fd.local(a)} - {fd.local(b)[-5:]}" for a, b in zip(s.valid_from, s.valid_to, strict=True)],
        "MW": s.mw.round(1),
    })
    if band:
        table["q10-q90, MW"] = [f"{a:.1f} - {b:.1f}" for a, b in zip(s.q10, s.q90, strict=True)]
    st.dataframe(table, hide_index=True, width="stretch")
    st.caption(tr("fcd_horizon_note", lang))
    if not band:
        st.caption(tr("fcd_no_band", lang))
    ui.note(tr("fcd_gate_note", lang, days=fgate.MIN_DAYS, cases=fgate.MIN_CASES))


def _lead(minutes: int, lang: str) -> str:
    h, m = divmod(minutes, 60)
    return f"{h} {tr('fc_h', lang)} {m:02d} {tr('fc_min', lang)}" if h else f"{m} {tr('fc_min', lang)}"


def _actuals(reader, now) -> pd.DataFrame | None:
    """Official GSE 3-minute values of the last 24 h from the collector archive (None if unavailable)."""
    if reader is None:
        return None
    try:
        return fd.actual_frame(reader.records(now - timedelta(hours=24), now, now))
    except Exception:
        return None


def _mw_chart(s: pd.DataFrame, actual: pd.DataFrame, lang: str) -> go.Figure:
    fig = go.Figure()
    if not actual.empty:
        t = actual["t"].dt.tz_convert(fd.TZ)
        fig.add_scatter(x=t, y=actual["mw"], mode="lines", name=tr("fcd_actual", lang), line=dict(color="#22d3ee"))
    x = list(s.valid_from.dt.tz_convert(fd.TZ)) + [s.valid_to.iloc[-1].tz_convert(fd.TZ)]
    y = list(s.mw) + [s.mw.iloc[-1]]
    if fd.has_band(s):
        fig.add_scatter(x=x, y=list(s.q90) + [s.q90.iloc[-1]], mode="lines", line=dict(width=0, shape="hv"),
                        showlegend=False, hoverinfo="skip")
        fig.add_scatter(x=x, y=list(s.q10) + [s.q10.iloc[-1]], mode="lines", line=dict(width=0, shape="hv"),
                        fill="tonexty", fillcolor="rgba(167,139,250,0.2)", name="q10-q90")
    fig.add_scatter(x=x, y=y, mode="lines", name=tr("fcd_forecast", lang),
                    line=dict(color="#a78bfa", dash="dash", shape="hv"))
    return ui.style(fig, 340, "MW")


def _variant_label(v: str, lang: str) -> str:
    """'gse_only' or '<source>_<predictor set>' -> readable label (source names stay as in the data)."""
    if f"fc_v_{v}" in T:
        return tr(f"fc_v_{v}", lang)
    for src in ("icon_openmeteo", "gfs", "ecmwf", "visualcrossing"):
        if v.startswith(src + "_") and f"fc_v_{v[len(src) + 1:]}" in T:
            return f"{tr(f'fc_srcname_{src}', lang)}: {tr(f'fc_v_{v[len(src) + 1:]}', lang)}"
    return v

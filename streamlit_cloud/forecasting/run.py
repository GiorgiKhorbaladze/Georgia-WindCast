"""Forecast issuing and evaluation CLI (GitHub Actions; Streamlit only reads the outputs).

``python -m forecasting.run issue --data-dir DATA --out-dir OUT``
    Issues every stage-I baseline from the newest GSE observation in DATA (a ``data`` branch
    checkout) and appends to OUT/ledger (``forecast-data`` branch). Nothing is issued twice for
    the same cutoff; nothing is issued for an older cutoff after the fact.

``python -m forecasting.run backtest --data-dir DATA --out-dir OUT``
    Rolling-origin replay over the stored history into OUT/backtest (simulated issue time =
    cutoff, labelled as such). Models see only observations up to each cutoff.

``python -m forecasting.run weather --data-dir DATA --out-dir OUT``
    One batched multi-point weather request, only when the collector saw a new ICON run.

``python -m forecasting.run sources --data-dir DATA --out-dir OUT``
    Independent NWP sources (GFS, ECMWF IFS from AWS Open Data): store each newly published run
    once, at the seven forecasting points (forecasting/weather_sources.py).
``python -m forecasting.run tournament --data-dir DATA --out-dir OUT``
    Daily challenger tournament (forecasting/tournament.py): all available models on the same
    independent day folds, GSE-only and, once as-of weather runs exist, with weather ablations.

``python -m forecasting.run evaluate --data-dir DATA --out-dir OUT``
    Scores both ledgers against the GSE observations and writes OUT/evaluation/*.

No publication switch is touched here: ``mwmodel.PUBLISH_FORECAST`` stays False.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(HERE), str(HERE.parent / "backend")]

from forecasting import capacity, evaluate, ledger  # noqa: E402
from forecasting.actuals import series  # noqa: E402
from forecasting.contract import CONTRACT_VERSION, HORIZON_STEPS, ForecastRecord  # noqa: E402
from forecasting.models import BASELINES, CANDIDATES  # noqa: E402
from store import day_path, parse_day_csv  # noqa: E402

LOOKBACK_DAYS = 35


def load_obs(data_dir: Path, until: date, days: int = LOOKBACK_DAYS) -> pd.Series:
    recs = []
    for k in range(days + 1):
        p = data_dir / day_path(until - timedelta(days=k))
        if p.exists():
            recs.extend(parse_day_csv(p.read_text(encoding="utf-8")))
    return series(recs)


def _hash(obs: pd.Series) -> str:
    h = hashlib.sha256()
    for t, v in obs.items():
        h.update(f"{t.isoformat()}={v!r};".encode())
    return h.hexdigest()


def issue_at(obs: pd.Series, cutoff: datetime, issued: datetime) -> list[ForecastRecord]:
    """All baselines x cadences x horizons from observations labelled <= cutoff."""
    seen = obs[obs.index <= cutoff]
    if seen.empty:
        return []
    digest = _hash(seen[seen.index > cutoff - timedelta(days=28)])
    out = []
    for model in BASELINES:
        if not model.ready(seen):
            continue
        for cadence in model.cadences:
            for p in model.predict(seen, cutoff, cadence, HORIZON_STEPS[cadence]):
                out.append(ForecastRecord(model.model_id, model.version, model.feature_version, cadence, issued,
                                          cutoff, None, p.valid_from, p.valid_to, round(p.mw, 4), p.q10, p.q90,
                                          "none", digest))
    return out


def cmd_issue(data_dir: Path, out: Path, now: datetime) -> dict:
    obs = load_obs(data_dir, now.date())
    state_path = out / "state.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    if obs.empty:
        return {"result": "no_observations"}
    cutoff = obs.index[-1].to_pydatetime()
    if state.get("last_cutoff") and datetime.fromisoformat(state["last_cutoff"]) >= cutoff:
        return {"result": "no_new_observation", "cutoff": cutoff.isoformat()}
    recs = issue_at(obs, cutoff, now)
    added = ledger.append(out, recs)
    state.update(last_cutoff=cutoff.isoformat(), last_issued_at=now.isoformat(), contract=CONTRACT_VERSION)
    state_path.write_text(json.dumps(state, indent=2) + "\n")
    return {"result": "issued", "cutoff": cutoff.isoformat(), "issued_at": now.isoformat(), "records": added}


def cmd_backtest(data_dir: Path, out: Path, now: datetime, every: timedelta = timedelta(hours=1)) -> dict:
    """Simulated issues at every full hour cutoff (and its 15-minute steps for nowcasts)."""
    obs = load_obs(data_dir, now.date())
    root = out / "backtest"
    done = {r.data_cutoff_utc for r in ledger.read_all(root)} if (root / "ledger").exists() else set()
    added = 0
    cutoffs = [t.to_pydatetime() for t in obs.index if t.minute % 15 == 0]
    for c in cutoffs:
        if c in done or c > obs.index[-1] - timedelta(hours=1):
            continue
        added += ledger.append(root, issue_at(obs, c, c))
    return {"result": "backtest", "records": added, "cutoffs": len(cutoffs)}


EVAL_EVERY = timedelta(minutes=55)
EVAL_DAYS = 400  # score every archived case that still has observations


def cmd_evaluate(data_dir: Path, out: Path, now: datetime, force: bool = False) -> dict:
    board = out / "evaluation" / "leaderboard.json"
    if not force and board.exists():
        last = datetime.fromisoformat(json.loads(board.read_text())["generated_at"])
        if now - last < EVAL_EVERY:
            return {"result": "evaluation_not_due", "last": last.isoformat()}
    obs = load_obs(data_dir, now.date(), EVAL_DAYS)
    constraints = evaluate.parse_constraints((out / "constraints.csv").read_text()
                                             if (out / "constraints.csv").exists() else None)
    report = {"generated_at": now.isoformat(), "contract": CONTRACT_VERSION, "candidates": CANDIDATES,
              "min_days": evaluate.MIN_DAYS, "min_cases": evaluate.MIN_CASES,
              "capacity_factor_enabled": capacity.capacity_factor_enabled(now.date()),
              "capacity_registry": capacity.REGISTRY_VERSION,
              "latest_observation": obs.index[-1].isoformat() if len(obs) else None}
    (out / "evaluation").mkdir(parents=True, exist_ok=True)
    for name, root in (("live", out), ("backtest", out / "backtest")):
        recs = ledger.read_all(root) if (root / "ledger").exists() else []
        df = evaluate.scored_frame(recs, obs, constraints)
        report[name] = dict(coverage=evaluate.coverage(df), leaderboard=evaluate.leaderboard(df),
                            leaderboard_excluding_confirmed_constraints=evaluate.leaderboard(df, True)
                            if constraints else None)
        evaluate.daily_history(df).to_csv(out / "evaluation" / f"history_{name}.csv", index=False)
        evaluate.day_ahead_energy(recs, obs).to_csv(out / "evaluation" / f"day_ahead_{name}.csv", index=False)
        if name == "live" and len(recs):
            newest: dict[str, datetime] = {}  # newest issue of every model (models issue on different schedules)
            for r in recs:
                newest[r.model_id] = max(newest.get(r.model_id, r.issued_at_utc), r.issued_at_utc)
            cur = [r for r in recs if r.issued_at_utc == newest[r.model_id]]
            pd.DataFrame([dict(model_id=r.model_id, cadence=r.cadence, issued=r.issued_at_utc.isoformat(),
                               cutoff=r.data_cutoff_utc.isoformat(), valid_from=r.valid_from_utc.isoformat(),
                               valid_to=r.valid_to_utc.isoformat(), mw=r.prediction_mw, q10=r.q10_mw, q90=r.q90_mw)
                          for r in cur]).to_csv(out / "evaluation" / "latest.csv", index=False)
    (out / "evaluation" / "leaderboard.json").write_text(json.dumps(report, indent=1, default=str) + "\n")
    return {"result": "evaluated", "live_cases": report["live"]["coverage"], "backtest": report["backtest"]["coverage"]}


def cmd_sources(out: Path, now: datetime) -> dict:
    """Each source independently: a failure of one never blocks the other."""
    import httpx

    from forecasting import weather_sources as ws

    results = []
    with httpx.Client(timeout=httpx.Timeout(60.0), follow_redirects=False) as client:
        def get(url: str, headers: dict) -> tuple[int, bytes, dict]:
            r = client.get(url, headers=headers)
            return r.status_code, r.content, {k.lower(): v for k, v in r.headers.items()}
        for source in ("gfs", "ecmwf"):
            try:
                results.append(ws.collect(out, source, ws.Http(get), datetime.now(UTC).replace(microsecond=0),
                                          clock=lambda: datetime.now(UTC).replace(microsecond=0)))
            except Exception as exc:  # reported, never fatal for the other source
                results.append({"source": source, "result": "failed", "error": f"{type(exc).__name__}: {exc}"[:300]})
        import os

        from forecasting import visualcrossing as vc

        # In Actions, requests are made only against this run's reservation, and only if the
        # workflow pushed it first (VC_RESERVATION_PUSHED=true); otherwise "not_reserved".
        run_id = os.environ.get("GITHUB_RUN_ID")
        if run_id and os.environ.get("VC_RESERVATION_PUSHED") != "true":
            run_id = "unpushed"  # matches no reservation: no request is made
        try:  # the key comes from the environment only and is never printed or stored
            results.append(vc.collect(out, os.environ.get("VISUAL_CROSSING_API_KEY"),
                                      lambda u: (lambda r: (r.status_code, r.content))(client.get(u)), now,
                                      run_id=run_id))
        except Exception as exc:
            results.append({"source": "visualcrossing", "result": "failed", "error": type(exc).__name__})
    return {"result": "sources", "sources": results, "health": source_health(out, results, now)}


SOURCE_STALE_HOURS = 18  # 4 runs a day per source plus 4-8 h publication lag: 18 h means >= 2 missed runs
STALE_HOURS_BY_SOURCE = {"visualcrossing": 30}  # pilot: one request set a day


def source_health(out: Path, results: list[dict], now: datetime) -> dict:
    """Per-source health, kept in weather/sources/health.json. One failing source never stops the
    others, but the job must not stay green when every source failed in this attempt or when a
    source has stored no new run for SOURCE_STALE_HOURS: then ``alert`` lists why and main() exits 2."""
    from forecasting import weather_sources as ws

    path = out / ws.ROOT / "health.json"
    try:
        prev = json.loads(path.read_text())
    except (OSError, ValueError):
        prev = {}
    sources, alert = {}, []
    for r in results:
        src = r["source"]
        h = dict(prev.get("sources", {}).get(src, {}))
        failed = r.get("result") == "failed"
        h["last_attempt"], h["last_result"] = now.isoformat(), r.get("result")
        h["consecutive_failures"] = h.get("consecutive_failures", 0) + 1 if failed else 0
        if failed:
            h["last_error"] = r.get("error")
        else:
            h["last_success"] = now.isoformat()
        runs = [x["run"] for x in ws._load(out / ws.ROOT / src / "manifest.json").get("runs", [])]
        h["newest_run"] = max(runs) if runs else None
        age = (now - datetime.fromisoformat(h["newest_run"])).total_seconds() / 3600 if runs else None
        h["newest_run_age_h"] = None if age is None else round(age, 1)
        limit = STALE_HOURS_BY_SOURCE.get(src, SOURCE_STALE_HOURS)
        h["stale"] = age is None or age > limit
        if r.get("result") == "no_key":
            h["stale"] = False  # pilot not configured: reported in the result, not an outage
        if h["stale"]:
            alert.append(f"{src}: no stored run newer than {limit} h")
        sources[src] = h
    configured = [r for r in results if r.get("result") != "no_key"]  # an unconfigured pilot is not a source
    if configured and all(r.get("result") == "failed" for r in configured):
        alert.insert(0, "every source failed in this attempt")
    report = {"checked_at": now.isoformat(), "stale_after_h": SOURCE_STALE_HOURS, "sources": sources, "alert": alert}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=1) + "\n")
    return report
def cmd_tournament(data_dir: Path, out: Path, now: datetime) -> dict:
    """GSE-only, then for every weather source with stored runs: local and local + west predictors.

    Sources: Open-Meteo ICON (forecasting/weather_points.py), NOAA GFS and ECMWF IFS
    (forecasting/weather_sources.py). Every variant uses the same folds, so source x predictor-set
    x model combinations are compared on identical independent days."""
    from forecasting import tournament, weather_points, weather_sources

    obs = load_obs(data_dir, now.date(), EVAL_DAYS)
    report: dict = {"generated_at": now.isoformat(), "independence_unit": "local day",
                    "min_days": tournament.MIN_DAYS, "horizons_h": list(tournament.HORIZONS), "variants": {},
                    "sources": {}}
    loaders = {"icon_openmeteo": (weather_points.available_runs(out), lambda r: weather_points.load_run(out, r))}
    for src in ("gfs", "ecmwf", "visualcrossing"):
        loaders[src] = (weather_sources.available_runs(out, src),
                        lambda r, s=src: weather_sources.load_run(out, s, r))
    variants = {"gse_only": None}
    for src, (runs, load) in loaders.items():
        report["sources"][src] = {"runs": len(runs)}
        if runs:
            for name, regions in (("local_weather", ("east",)), ("local_plus_west", ("east", "central", "west"))):
                variants[f"{src}_{name}"] = tournament.weather_features(runs, load, regions)
    (out / "evaluation").mkdir(parents=True, exist_ok=True)
    for name, fn in variants.items():
        res = tournament.run(obs, weather=fn)
        report["variants"][name] = {"status": res["status"], "scores": res["scores"], "notes": res["notes"],
                                    "excluded": res["excluded"], "weather_features": res["weather_features"]}
        res["predictions"].to_csv(out / "evaluation" / f"tournament_{name}.csv.gz", index=False)
    if len(variants) == 1:
        report["weather_ablation"] = "not run: no as-of weather runs stored yet"
    (out / "evaluation" / "tournament.json").write_text(json.dumps(report, indent=1, default=str) + "\n")
    return {"result": "tournament", "variants": list(variants), "sources": report["sources"]}


OPENSTEF_ISSUE_EVERY = timedelta(hours=5)  # workflow runs every 6 h
OPENSTEF_MAX_ATTEMPTS = 4  # per cutoff: the first issue plus at most 3 retries of still-missing future keys
OPENSTEF_EVAL_EVERY = timedelta(hours=20)
OPENSTEF_HORIZONS = (1, 3, 6, 24, 48)


def openstef_input_manifest(obs: pd.Series, cutoff: datetime, issue_t, weather_entries: list[dict]) -> tuple[str, dict]:
    """Identity of everything an OpenSTEF issue could use (QA W76-3): the full GSE snapshot up to the
    cutoff (every 3-minute value loaded, not a window), every weather run available by issue_t (run,
    retrieved, payload SHA-256 from the manifest), and the model/feature/checkpoint versions."""
    from forecasting import openstef_engine as oe

    used = [e for e in weather_entries if datetime.fromisoformat(e["retrieved"]) <= pd.Timestamp(issue_t)
            and datetime.fromisoformat(e["run"]) <= pd.Timestamp(issue_t)]
    manifest = {"gse_sha256": _hash(obs[obs.index <= pd.Timestamp(cutoff)]),
                "gse_first": obs.index[0].isoformat() if len(obs) else None, "gse_cutoff": cutoff.isoformat(),
                "weather_runs": [{"run": e["run"], "retrieved": e["retrieved"], "sha256": e["sha256"]} for e in used],
                "model_version": oe.MODEL_VERSION, "feature_version": oe.FEATURE_VERSION,
                "openstef": oe.OPENSTEF_VERSION, "chronos": oe.CHRONOS_REVISIONS[oe.CHRONOS_SIZE]}
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest(), manifest


def cmd_openstef(data_dir: Path, out: Path, now: datetime, force_eval: bool = False,
                 clock=lambda: datetime.now(UTC).replace(microsecond=0)) -> dict:
    """OpenSTEF engine (forecasting/openstef_engine.py), GitHub Actions only.

    1. Issue FIRST (QA W76-1), at most every 5 h (the workflow runs every 6 h): a 48 h hourly issue into
       the live ledger at the SAME data cutoff as the baselines (state.json). ``issued_at`` is read from
       ``clock`` after the forecasts are computed; hours already over then are not issued.
       Status per attempt: success / partial / failed (W76-4). Only durable records advance the
       per-cutoff state; a later run at the same cutoff retries only the missing (model, hour) keys.
    2. Then, daily: rolling-origin comparison on the SAME independent day folds and horizons as the
       tournament (GSE-only and with as-of ICON weather), OpenSTEF models next to the fast existing
       challengers, plus the out-of-sample P10-P90 coverage that decides whether an interval may be
       shown. Written to evaluation/openstef.json (+ predictions csv.gz).
    Nothing is shown on the website unless the live gate passes and PUBLISH_FORECAST is on.
    """
    import time

    from forecasting import mlmodels, openstef_engine as oe, tournament, weather_points
    from forecasting.features import asof

    if not oe.available():
        return {"result": "openstef_unavailable", "failed": True}
    obs = load_obs(data_dir, now.date(), EVAL_DAYS)
    y = tournament.hourly(obs)
    runs = weather_points.available_runs(out)
    entries = weather_points._load(out / weather_points.ROOT / "manifest.json").get("runs", [])
    weather = tournament.weather_features(runs, lambda r: weather_points.load_run(out, r), ("east",)) if runs else None
    ev_dir = out / "evaluation"
    ev_dir.mkdir(parents=True, exist_ok=True)
    rep_path = ev_dir / "openstef.json"
    rep = json.loads(rep_path.read_text()) if rep_path.exists() else {}
    result: dict = {"result": "openstef", "failed": False}

    # ---- 1. issue
    state = json.loads((out / "state.json").read_text()) if (out / "state.json").exists() else {}
    prev = rep.get("issue") or {}
    attempt_at = (rep.get("issue_attempt") or {}).get("attempted_at")
    if not state.get("last_cutoff"):
        result["issue"] = "no baseline cutoff yet"
    elif attempt_at and now - datetime.fromisoformat(attempt_at) < OPENSTEF_ISSUE_EVERY:
        result["issue"] = "not due"
    else:
        cutoff = datetime.fromisoformat(state["last_cutoff"])
        seen = y[y.index + pd.Timedelta(hours=1) <= pd.Timestamp(cutoff)]
        issue_t = seen.last_valid_index() + pd.Timedelta(hours=1) if seen.notna().any() else None
        same = prev.get("cutoff") == cutoff.isoformat()
        if issue_t is None:
            result["issue"] = "no complete hour"
        elif same and prev.get("status") == "success":
            result["issue"] = "no new cutoff"
        elif int((rep.get("attempts_by_cutoff") or {}).get(cutoff.isoformat(), 0)) >= OPENSTEF_MAX_ATTEMPTS:
            last = (rep.get("issue_attempt") or {}).get("status")
            result["issue"] = f"retry limit reached ({last})"
            result["failed"] = last == "failed"  # sustained failure stays visible, without new model runs
        elif prev.get("cutoff") and datetime.fromisoformat(prev["cutoff"]) > cutoff:
            result["issue"] = "cutoff older than the last issue"
        else:
            t0 = time.monotonic()
            run = asof(runs, issue_t.to_pydatetime()) if runs else None  # the vintage the features use
            digest, manifest = openstef_input_manifest(obs, cutoff, issue_t, entries)
            validated = dict((rep.get("intervals") or {}).get("icon_openmeteo_local_weather") or {})
            chronos_iv = ((rep.get("intervals") or {}).get("gse_only") or {}).get("openstef_chronos2")
            if chronos_iv:
                validated["openstef_chronos2"] = chronos_iv
            done = {m: set(prev.get("issued_keys", {}).get(m, [])) | set(prev.get("expired_keys", {}).get(m, []))
                    for m in set(prev.get("issued_keys", {})) | set(prev.get("expired_keys", {}))} if same else {}
            horizons = tuple(oe.ISSUE_HORIZONS)
            recs, irep = oe.issue(y[y.index < issue_t], issue_t, cutoff, clock, weather=weather,
                                  validated=validated, weather_run=run.run_utc if run else None,
                                  inputs_sha256=digest, skip=done, horizons=horizons)
            added = ledger.append(out, recs)
            # Outcome per (model, horizon): issued, expired (over before it could be issued: never
            # retried), insufficient data or error (both still missing: retried while in the future).
            issued_keys = {m: sorted(set(prev.get("issued_keys", {}).get(m, []) if same else [])
                                     | set(v["issued_hours"])) for m, v in irep["models"].items()}
            expired_keys = {m: sorted(set(prev.get("expired_keys", {}).get(m, []) if same else [])
                                      | set(v["expired_before_ready"])) for m, v in irep["models"].items()}
            missing = {m: sorted(set(horizons) - set(issued_keys[m]) - set(expired_keys[m])) for m in irep["models"]}
            ever = any(issued_keys.values())
            status = "success" if ever and not any(missing.values()) else ("partial" if ever else "failed")
            # attempt accounting per cutoff, independent of whether any record was written (W76-4)
            counts = dict(rep.get("attempts_by_cutoff") or {})
            attempts = int(counts.get(cutoff.isoformat(), 0)) + 1
            counts[cutoff.isoformat()] = attempts
            rep["attempts_by_cutoff"] = dict(sorted(counts.items())[-20:])
            attempt = {"attempted_at": now.isoformat(), "status": status, "cutoff": cutoff.isoformat(),
                       "records": added, "attempts": attempts, "missing_keys": missing,
                       "seconds": round(time.monotonic() - t0), **irep,
                       "weather_run_used": run.run_utc.isoformat() if run else None,
                       "inputs_sha256": digest, "inputs": manifest}
            rep["issue_attempt"] = attempt
            if ever:  # state advances only with durable records
                rep["issue"] = {**attempt, "issued_keys": issued_keys, "expired_keys": expired_keys}
            result["issue"] = {"status": status, "records": added, "cutoff": cutoff.isoformat()}
            result["failed"] = status == "failed"
        rep_path.write_text(json.dumps(rep, indent=1, default=str) + "\n")  # durable before the long evaluation

    # ---- 2. daily evaluation
    last_eval = rep.get("evaluated_at")
    if force_eval or not last_eval or now - datetime.fromisoformat(last_eval) >= OPENSTEF_EVAL_EVERY:
        t0 = time.monotonic()
        base = [mlmodels.Persistence(), mlmodels.RidgeLags(), mlmodels.Xgb(), mlmodels.Lgbm(), mlmodels.CatBoost()]
        variants, intervals = {}, {}
        for name, fn, extra in (("gse_only", None, oe.specs()),
                                ("icon_openmeteo_local_weather", weather, [oe.OpenstefXgb(), oe.OpenstefLgbm()])):
            if name != "gse_only" and fn is None:
                variants[name] = {"skipped": "no as-of ICON runs stored"}
                continue
            res = tournament.run(obs, specs=[*base, *extra], weather=fn, horizons=OPENSTEF_HORIZONS)
            variants[name] = {"status": res["status"], "scores": res["scores"], "notes": res["notes"],
                              "excluded": res["excluded"], "weather_features": res["weather_features"]}
            res["predictions"].to_csv(ev_dir / f"openstef_{name}.csv.gz", index=False)
            for spec in extra:
                intervals.setdefault(name, {})[spec.model_id] = {
                    str(h): v for h, v in oe.interval_report(spec.last_quantiles).items()}
        rep.update({
            "evaluated_at": now.isoformat(), "openstef_version": oe.OPENSTEF_VERSION,
            "chronos_checkpoint": {"size": oe.CHRONOS_SIZE, "revision": oe.CHRONOS_REVISIONS[oe.CHRONOS_SIZE]},
            "horizons_h": list(OPENSTEF_HORIZONS), "min_days": tournament.MIN_DAYS,
            "independence_unit": "local day", "hyperparameters": "OpenSTEF library defaults, seed fixed",
            "data": {"complete_hours": int(y.notna().sum()), "first_hour": y.first_valid_index(),
                     "last_hour": y.last_valid_index(), "icon_runs": len(runs),
                     "first_icon_run": runs[0].run_utc if runs else None},
            "weather_input": "Same eligibility rule as every model: a weather column (and the windspeed proxy "
                             "derived from it) is used only if known for >= 80 % of the training rows; "
                             "weather_features lists the columns actually used. Chronos-2: GSE history only.",
            "variants": variants, "intervals": intervals,
            "interval_rule": "P10-P90 shown only where out-of-sample coverage is within 0.05 of 0.80 on >= 200 cases",
            "eval_seconds": round(time.monotonic() - t0)})
        result["evaluated"] = True
        rep_path.write_text(json.dumps(rep, indent=1, default=str) + "\n")
    return result


def cmd_weather(data_dir: Path, out: Path, now: datetime) -> dict:
    import os

    import httpx

    from forecasting import weather_points

    headers = {"Accept": "application/json"}
    if ua := os.environ.get("WINDCAST_USER_AGENT"):
        headers["User-Agent"] = ua
    with httpx.Client(timeout=httpx.Timeout(30.0), headers=headers, follow_redirects=False) as client:
        def fetch(u: str) -> weather_points.Response:
            r = client.get(u)
            return weather_points.Response(r.status_code, r.content)
        return weather_points.collect(out, data_dir, fetch, now)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["issue", "backtest", "evaluate", "weather", "sources", "tournament", "vc-reserve",
                                    "openstef"])
    ap.add_argument("--data-dir", type=Path)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--force", action="store_true", help="evaluate even if the last run is recent")
    a = ap.parse_args(argv)
    now = datetime.now(UTC).replace(microsecond=0)
    if a.cmd == "vc-reserve":
        import os

        from forecasting import visualcrossing as vc

        print(json.dumps(vc.reserve(a.out_dir, os.environ.get("VISUAL_CROSSING_API_KEY"), now,
                                    os.environ.get("GITHUB_RUN_ID", "local"))))
        return 0
    if a.cmd != "sources" and a.data_dir is None:
        ap.error("--data-dir is required")
    if a.cmd == "sources":
        result = cmd_sources(a.out_dir, now)
    elif a.cmd == "tournament":
        result = cmd_tournament(a.data_dir, a.out_dir, now)
    elif a.cmd == "openstef":
        result = cmd_openstef(a.data_dir, a.out_dir, now, a.force)
    elif a.cmd == "weather":
        result = cmd_weather(a.data_dir, a.out_dir, now)
    elif a.cmd == "evaluate":
        result = cmd_evaluate(a.data_dir, a.out_dir, now, a.force)
    else:
        result = {"issue": cmd_issue, "backtest": cmd_backtest}[a.cmd](a.data_dir, a.out_dir, now)
    print(json.dumps(result, default=str))
    if a.cmd == "openstef" and result.get("failed"):
        print("ALERT: OpenSTEF issue produced no forecast records", file=sys.stderr)
        return 2  # the workflow still commits the attempt status, then the run is marked failed
    if a.cmd == "sources" and result["health"]["alert"]:
        print("ALERT: " + "; ".join(result["health"]["alert"]), file=sys.stderr)
        return 2  # partial results are still committed by the workflow; the run is then marked failed
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

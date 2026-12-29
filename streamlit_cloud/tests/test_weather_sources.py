"""Independent NWP sources (GFS, ECMWF IFS) - Issue #57. Index parsing uses REAL index lines from
the AWS Open Data files (20.11.2026 12 UTC run); GRIB decoding uses synthetic messages built with
ecCodes' own GRIB2 sample (no network)."""

from __future__ import annotations

import gzip
import json
import math
from datetime import timezone, UTC, datetime, timedelta
from pathlib import Path

import pytest

from forecasting import weather_sources as ws
from forecasting.features import POINTS, Run, asof

FIX = Path(__file__).resolve().parent / "fixtures" / "weather_sources"
RUN = datetime(2026, 11, 20, 12, tzinfo=UTC)


def test_gfs_idx_selects_fields_and_byte_ranges_from_real_index():
    msgs = ws.parse_gfs_idx((FIX / "gfs_f003_fields.idx").read_text(), "u", 3)
    keys = {m.key for m in msgs}
    assert {"t2", "rh2", "sp", "u10", "v10", "u100", "v100", "tp", "tcc"} <= keys
    t2 = next(m for m in msgs if m.key == "t2")
    lines = (FIX / "gfs_f003_fields.idx").read_text().splitlines()
    i = next(k for k, ln in enumerate(lines) if ":TMP:2 m above ground:" in ln)
    nxt = int(lines[i + 1].split(":")[1])  # the record right after TMP in the real file
    assert (t2.offset, t2.length) == (411653623, nxt - 411653623)
    assert all(m.period == (0, 3) for m in msgs if m.key == "tp")
    assert not any(m.key == "tcc" and m.period for m in msgs)  # instantaneous cloud cover only


def test_ecmwf_index_selects_surface_fields_from_real_index():
    msgs = ws.parse_ecmwf_index((FIX / "ecmwf_3h.index").read_text(), "u", 3)
    assert {m.key for m in msgs} == {"msl", "sp", "t2", "td2", "u10", "v10", "u100", "v100", "gust", "tp", "tcc"}
    assert all(m.length > 0 for m in msgs)
    assert next(m for m in msgs if m.key == "tp").period == (0, 3)  # accumulated from the run start


def test_unit_conversions():
    assert ws.rh_from_dewpoint(20.0, 20.0) == pytest.approx(100.0)
    assert 40 < ws.rh_from_dewpoint(20.0, 6.0) < 45
    speed, direction = ws.wind(0.0, -5.0)  # air moving south = wind FROM the north
    assert speed == pytest.approx(5.0) and direction == pytest.approx(0.0)
    assert ws.wind(-5.0, 0.0)[1] == pytest.approx(90.0)  # moving west = from the east


def test_precipitation_is_de_accumulated_without_inventing_values():
    # GFS style: windows resetting every 6 h; IFS style: cumulative from the start
    gfs = {(0, 3): 1.0, (0, 6): 2.5, (6, 9): 0.4}
    assert ws.interval_precip(gfs, [0, 3, 6, 9]) == {3: 1.0, 6: 1.5, 9: 0.4}
    ifs = {(0, 3): 0.001, (0, 6): 0.003}
    out = ws.interval_precip(ifs, [0, 3, 6, 9], tol=0.00005)
    assert out[3] == pytest.approx(0.001) and out[6] == pytest.approx(0.002) and 9 not in out  # no value at 9 h


def test_normalise_refuses_out_of_range_values():
    raw = {("t2", 0, i): 400.0 for i in range(len(POINTS))}  # 126.85 degC
    with pytest.raises(ws.SourceError, match="outside"):
        ws.normalise("gfs", raw, {}, RUN, [0])


def test_http_retries_slowdown_then_fails_cleanly():
    calls = []

    def get(url, headers):
        calls.append(headers)
        return (503, b"", {}) if len(calls) < 3 else (206, b"ok", {})
    http = ws.Http(get, sleep=lambda s: None)
    assert http.fetch("u", (0, 1))[0] == b"ok" and calls[0] == {"Range": "bytes=0-1"}
    with pytest.raises(ws.SourceError, match="404"):
        ws.Http(lambda u, h: (404, b"", {}), sleep=lambda s: None).fetch("u")


eccodes = pytest.importorskip("eccodes")


def meta(source, key, step, run=RUN, period=None):
    """GRIB metadata that a real message of this field/step/run carries (ws.GRIB_IDENTITY)."""
    d, c, n, tol, lev, st = ws.GRIB_IDENTITY[source][key]
    start, end = period if period else (max(0, step - 1) if st == "max" else step, step)
    return [("centre", ws.GRIB_CENTRE[source]), ("dataDate", int(f"{run:%Y%m%d}")), ("dataTime", int(f"{run:%H%M}")),
            ("discipline", d), ("parameterCategory", c), ("parameterNumber", n), ("typeOfLevel", tol),
            ("level", lev), ("stepType", st), ("startStep", start), ("endStep", end)]


def grib(value_fn, keys=()):
    """A real GRIB2 message (ecCodes sample, regular lat/lon over Georgia) with given values and
    metadata ``keys`` (see meta)."""
    gid = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    for k, v in keys:
        eccodes.codes_set(gid, k, v)
    eccodes.codes_set_key_vals(gid, {"Ni": 21, "Nj": 13, "latitudeOfFirstGridPointInDegrees": 44.0,
                                     "longitudeOfFirstGridPointInDegrees": 40.0, "latitudeOfLastGridPointInDegrees": 41.0,
                                     "longitudeOfLastGridPointInDegrees": 45.0, "iDirectionIncrementInDegrees": 0.25,
                                     "jDirectionIncrementInDegrees": 0.25})
    lats = [44.0 - 0.25 * j for j in range(13)]
    lons = [40.0 + 0.25 * i for i in range(21)]
    eccodes.codes_set_values(gid, [value_fn(la, lo) for la in lats for lo in lons])
    body = eccodes.codes_get_message(gid)
    eccodes.codes_release(gid)
    return body


def test_decode_reads_the_nearest_grid_point():
    body = grib(lambda la, lo: la * 100 + lo)
    vals = ws.decode_points(body)
    for p, (v, la, lo) in zip(POINTS, vals):
        assert abs(la - p.lat) <= 0.125 + 1e-9 and abs(lo - p.lon) <= 0.125 + 1e-9
        assert v == pytest.approx(la * 100 + lo, abs=1e-3)


class FakeS3:
    """Serves an ECMWF-style index + GRIB for each step; values per field are constants."""

    VALUES = {"msl": 101300.0, "sp": 92000.0, "2t": 283.15, "2d": 278.15, "10u": 3.0, "10v": 4.0,
              "100u": 6.0, "100v": 8.0, "10fg": 9.0, "tcc": 0.5}

    def __init__(self, steps, run=RUN):
        self.steps, self.files = steps, {}
        for step in steps:
            parts, index, off = [], [], 0
            for param, val in {**self.VALUES, "tp": 0.001 * step}.items():
                key = ws.ECMWF_FIELDS[param]
                b = grib(lambda la, lo, v=val: v, meta("ecmwf", key, step, run, (0, step) if key == "tp" else None))
                index.append(json.dumps({"param": param, "levtype": "sfc", "_offset": off, "_length": len(b)}))
                parts.append(b)
                off += len(b)
            self.files[ws.ecmwf_file(run, step, "grib2")] = b"".join(parts)
            self.files[ws.ecmwf_file(run, step, "index")] = "\n".join(index).encode()
        self.requests = 0

    etag = '"v1"'  # S3 object version of every file (changed by tests that republish)

    def get(self, url, headers):
        self.requests += 1
        if url not in self.files:
            return 404, b"", {}
        body = self.files[url]
        if headers.get("If-Match") and headers["If-Match"] != self.etag:
            return 412, b"", {}
        if "Range" in headers:
            a, b = (int(x) for x in headers["Range"].split("=")[1].split("-"))
            return 206, body[a:b + 1], {"last-modified": "Fri, 20 Nov 2026 19:34:01 GMT", "etag": self.etag,
                                        "content-range": f"bytes {a}-{min(b, len(body) - 1)}/{len(body)}"}
        return 200, body, {"etag": self.etag}


def test_collect_stores_canonical_table_once_with_provenance(tmp_path):
    steps = (0, 3, 6)
    s3 = FakeS3(steps)
    now = RUN + timedelta(hours=8)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    assert res["result"] == "stored"
    n = s3.requests
    assert ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), now, steps)["result"] == "unchanged"
    assert s3.requests - n <= 3  # mirror probe + availability probe, no data download
    df = ws.load_run(tmp_path, "ecmwf", RUN)
    k = df[(df.point == "kartli_ruisi") & (df.valid_utc == RUN + timedelta(hours=3))].set_index("variable")["value"]
    assert k["temperature_2m"] == pytest.approx(10.0) and k["pressure_msl"] == pytest.approx(1013.0)
    assert k["wind_speed_10m"] == pytest.approx(5.0) and k["wind_speed_100m"] == pytest.approx(10.0)
    assert k["cloud_cover"] == pytest.approx(50.0) and k["precipitation"] == pytest.approx(3.0)  # 3 mm in 0-3 h
    assert 70 < k["relative_humidity_2m"] < 72
    first = df[(df.valid_utc == RUN)]
    assert "wind_gusts_10m" not in set(first["variable"]) and "precipitation" not in set(first["variable"])
    entry = json.loads((tmp_path / ws.ROOT / "ecmwf" / "manifest.json").read_text())["runs"][0]
    assert entry["retrieved"] == now.isoformat() and entry["published"] == "2026-11-20T19:34:01+00:00"
    runs = ws.available_runs(tmp_path, "ecmwf")
    assert asof(runs, now - timedelta(minutes=1)) is None and asof(runs, now) == Run(RUN, now)


def test_missing_last_step_means_run_not_complete(tmp_path):
    s3 = FakeS3((0, 3))  # step 6 not yet published
    res = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), RUN + timedelta(hours=8), (0, 3, 6))
    assert res["result"] == "no_complete_run"


def test_sources_workflow_is_isolated_keyless_and_unpublished():
    root = Path(__file__).resolve().parents[2]
    wf = (root / ".github/workflows/weather-sources.yml").read_text(encoding="utf-8")
    assert "group: forecast-data" in wf and "pull_request" not in wf and "secrets." in wf
    assert "push -q origin forecast-data" in wf and "origin data" not in wf
    keys = {w for w in wf.replace("{", " ").replace("}", " ").split() if w.endswith("API_KEY")}
    assert keys <= {"VISUAL_CROSSING_API_KEY:", "secrets.VISUAL_CROSSING_API_KEY"}  # GFS/IFS need no key
    import mwmodel
    assert mwmodel.PUBLISH_FORECAST is False


def test_tournament_builds_a_variant_per_source_and_predictor_set(tmp_path, monkeypatch):
    from forecasting import run as frun
    from forecasting import tournament

    calls = []
    empty = {"status": {}, "scores": [], "notes": [], "excluded": [], "weather_features": {},
             "predictions": __import__("pandas").DataFrame()}  # full run() shape, incl. #67 keys
    monkeypatch.setattr(tournament, "run", lambda obs, weather=None: calls.append(weather) or empty)
    # weather variants reuse the GSE-only predictions (forecast-accuracy audit 04.12.2026)
    monkeypatch.setattr(tournament, "run_weather", lambda obs, fn, base, **k: calls.append(fn) or
                        {**empty, "weather_folds": {}})
    monkeypatch.setattr(frun, "load_obs", lambda *a, **k: __import__("pandas").Series(dtype=float))
    s3 = FakeS3((0, 3, 6))
    ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), RUN + timedelta(hours=8), (0, 3, 6))
    res = frun.cmd_tournament(tmp_path, tmp_path, RUN + timedelta(days=1))
    assert res["variants"] == ["gse_only", "ecmwf_local_weather", "ecmwf_local_plus_west"]
    assert calls[0] is None and len(calls) == 3  # GSE-only computed once, then one call per variant
    assert res["sources"]["ecmwf"]["runs"] == 1 and res["sources"]["gfs"]["runs"] == 0
    report = json.loads((tmp_path / "evaluation" / "tournament.json").read_text())
    assert "weather_ablation" not in report


def test_variant_labels_name_the_source():
    import forecast_page
    assert forecast_page._variant_label("gfs_local_plus_west", "en").startswith("NOAA GFS: ")
    assert forecast_page._variant_label("gse_only", "ka") == "მხოლოდ ფაქტობრივი გენერაცია"



# --- QA W1/W2/provenance (#65 audit, 21.11.2026) -------------------------------------------
def test_W1_missing_or_inconsistent_precipitation_is_never_dry():
    assert ws.interval_precip({(0, 3): math.nan}, [0, 3]) == {}  # NaN is missing, not 0 mm
    assert ws.interval_precip({}, [0, 3]) == {}  # no accumulation at all: no value
    assert ws.interval_precip({(0, 6): 2.0}, [0, 3, 6]) == {}  # base (0,3) missing: no value
    flags = []
    assert ws.interval_precip({(0, 3): 10.0, (0, 6): 2.0}, [0, 3, 6], tol=0.05, flags=flags) == {3: 10.0}
    assert flags and "negative" in flags[0]  # -8 mm is flagged, not hidden as 0
    assert ws.interval_precip({(0, 3): 1.0, (0, 6): 0.98}, [0, 3, 6], tol=0.05) == {3: 1.0, 6: 0.0}  # packing noise
    assert ws.interval_precip({(0, 3): 0.001, (0, 6): 0.003}, [0, 3, 6], tol=0.00005)[6] == pytest.approx(0.002)


def test_W2_run_becomes_available_only_after_retrieval_completes(tmp_path):
    steps = (0, 3, 6)
    start = RUN + timedelta(hours=8)
    done = start + timedelta(minutes=5)
    ws.collect(tmp_path, "ecmwf", ws.Http(FakeS3(steps).get, sleep=lambda s: None), start, steps, clock=lambda: done)
    entry = json.loads((tmp_path / ws.ROOT / "ecmwf" / "manifest.json").read_text())["runs"][0]
    assert entry["started"] == start.isoformat() and entry["retrieved"] == done.isoformat()
    runs = ws.available_runs(tmp_path, "ecmwf")
    assert asof(runs, start + timedelta(minutes=2)) is None  # issue during the download: excluded
    assert asof(runs, done) is not None


def test_W2_each_source_gets_its_own_completion_time(tmp_path):
    from forecasting import run as frun
    times = iter([RUN + timedelta(hours=8, minutes=m) for m in (3, 9)])
    import types
    stub = types.SimpleNamespace()

    def fake_collect(out, source, http, now, steps=ws.STEPS, clock=None):
        return {"source": source, "retrieved": clock().isoformat()}
    orig = ws.collect
    ws.collect = fake_collect
    try:
        frun_dt = frun.datetime
        class Clock(frun_dt):
            @classmethod
            def now(cls, tz=None):
                return next(times)
        frun.datetime = Clock
        res = frun.cmd_sources(tmp_path, RUN)
    finally:
        ws.collect, frun.datetime = orig, frun_dt
    r = {x["source"]: x.get("retrieved") for x in res["sources"] if x["source"] in ("gfs", "ecmwf")}
    assert r["gfs"] != r["ecmwf"]


def test_provenance_keeps_every_message_and_parses_publication_dates(tmp_path):
    steps = (0, 3)
    now = RUN + timedelta(hours=8)
    ws.collect(tmp_path, "ecmwf", ws.Http(FakeS3(steps).get, sleep=lambda s: None), now, steps, clock=lambda: now)
    root = tmp_path / ws.ROOT / "ecmwf"
    entry = json.loads((root / "manifest.json").read_text())["runs"][0]
    import gzip, hashlib
    raw = gzip.decompress((root / entry["evidence"]).read_bytes())
    assert hashlib.sha256(raw).hexdigest() == entry["evidence_sha256"]
    msgs = json.loads(raw)
    assert len(msgs) == entry["messages"] == 2 * 11
    assert all(m["sha256"] and m["offset"] >= 0 and m["length"] > 0 and m["last_modified"] for m in msgs)
    assert {(m["field"], m["step"]) for m in msgs} >= {("t2", 0), ("tp", 3)}
    assert ws._http_date("Sat, 21 Nov 2026 00:27:03 GMT") > ws._http_date("Fri, 20 Nov 2026 23:59:59 GMT")


def _sources_with(monkeypatch, tmp_path, outcome):
    from forecasting import run as frun

    def fake_collect(out, source, http, now, steps=ws.STEPS, clock=None):
        if outcome[source] == "fail":
            raise TimeoutError("read timeout")
        return {"source": source, "result": outcome[source]}
    monkeypatch.setattr(ws, "collect", fake_collect)
    return frun


def _manifest(tmp_path, source, run):
    p = tmp_path / ws.ROOT / source
    p.mkdir(parents=True, exist_ok=True)
    (p / "manifest.json").write_text(json.dumps({"source": source, "runs": [{"run": run.isoformat()}]}))


def test_one_failing_source_is_recorded_but_does_not_fail_the_job(tmp_path, monkeypatch):
    now = RUN + timedelta(hours=8)
    for s in ("gfs", "ecmwf"):
        _manifest(tmp_path, s, RUN)
    frun = _sources_with(monkeypatch, tmp_path, {"gfs": "fail", "ecmwf": "unchanged"})
    monkeypatch.setattr(frun, "datetime", type("D", (datetime,), {"now": classmethod(lambda c, tz=None: now)}))
    assert frun.main(["sources", "--data-dir", str(tmp_path), "--out-dir", str(tmp_path)]) == 0
    h = json.loads((tmp_path / ws.ROOT / "health.json").read_text())
    assert h["sources"]["gfs"]["consecutive_failures"] == 1 and "timeout" in h["sources"]["gfs"]["last_error"]
    assert h["sources"]["ecmwf"]["consecutive_failures"] == 0 and h["alert"] == []


def test_all_sources_failing_or_stale_is_never_green(tmp_path, monkeypatch):
    now = RUN + timedelta(hours=8)
    _manifest(tmp_path, "gfs", RUN)
    _manifest(tmp_path, "ecmwf", RUN - timedelta(hours=24))  # stale: last stored run 32 h old
    frun = _sources_with(monkeypatch, tmp_path, {"gfs": "fail", "ecmwf": "fail"})
    monkeypatch.setattr(frun, "datetime", type("D", (datetime,), {"now": classmethod(lambda c, tz=None: now)}))
    args = ["sources", "--data-dir", str(tmp_path), "--out-dir", str(tmp_path)]
    assert frun.main(args) == 2
    h = json.loads((tmp_path / ws.ROOT / "health.json").read_text())
    assert h["alert"][0] == "every source failed in this attempt" and any("ecmwf" in a for a in h["alert"])
    assert frun.main(args) == 2
    assert json.loads((tmp_path / ws.ROOT / "health.json").read_text())["sources"]["gfs"]["consecutive_failures"] == 2


def test_sources_workflow_commits_partial_results_then_fails_on_alert():
    wf = (Path(__file__).resolve().parents[2] / ".github/workflows/weather-sources.yml").read_text(encoding="utf-8")
    assert 'echo "rc=$rc" >> "$GITHUB_OUTPUT"' in wf
    assert wf.index("Commit and push") < wf.index("steps.collect.outputs.rc == '2'")


def test_scheduled_collection_is_off_until_the_owner_enables_it():
    wf = (Path(__file__).resolve().parents[2] / ".github/workflows/weather-sources.yml").read_text(encoding="utf-8")
    assert "if: github.event_name == 'workflow_dispatch' || vars.WEATHER_SOURCES_ENABLED == 'true'" in wf


class MultiRunS3(FakeS3):
    """The same fake files published for several runs (each run complete)."""

    def __init__(self, steps, runs):
        super().__init__(steps, runs[0])
        for run in runs[1:]:  # each run's messages carry that run's own reference time
            self.files.update(FakeS3(steps, run).files)


def test_skipped_schedule_runs_are_backfilled_newest_first_with_real_retrieval_times(tmp_path):
    steps = (0, 3, 6)
    older, mid, new = RUN - timedelta(hours=12), RUN - timedelta(hours=6), RUN
    s3 = MultiRunS3(steps, [older])
    t0 = older + timedelta(hours=8)
    assert ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), t0, steps, clock=lambda: t0)["result"] == "stored"
    # the schedule skipped the next cycle; by the next run two newer runs are complete
    s3 = MultiRunS3(steps, [older, mid, new])
    clock = iter([new + timedelta(hours=8, minutes=1), new + timedelta(hours=8, minutes=2)])
    res = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), new + timedelta(hours=8), steps,
                     clock=lambda: next(clock))
    assert res["run"] == new.isoformat() and res["backfilled"] == [mid.isoformat()]
    runs = {r.run_utc: r.retrieved_utc for r in ws.available_runs(tmp_path, "ecmwf")}
    assert set(runs) == {older, mid, new}
    # the backfilled run is available only from its real retrieval time: no look-ahead for as-of use
    assert runs[mid] == new + timedelta(hours=8, minutes=2) and runs[mid] > runs[new]
    entry = {e["run"]: e for e in json.loads((tmp_path / ws.ROOT / "ecmwf" / "manifest.json").read_text())["runs"]}
    assert entry[mid.isoformat()]["backfilled"] is True and entry[new.isoformat()]["backfilled"] is False
    n = s3.requests
    again = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), new + timedelta(hours=8), steps)
    assert again["result"] == "unchanged" and s3.requests - n <= 3  # + the mirror probe


def test_backfill_is_bounded_and_never_reaches_before_the_first_stored_run(tmp_path):
    steps = (0, 3, 6)
    runs = [RUN - timedelta(hours=6 * k) for k in range(6)]
    s3 = MultiRunS3(steps, runs)
    first = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), RUN + timedelta(hours=8), steps)
    assert first["backfilled"] == [] and len(ws.available_runs(tmp_path, "ecmwf")) == 1  # nothing historical
    oldest = RUN
    s3 = MultiRunS3(steps, runs + [RUN + timedelta(hours=6 * k) for k in range(1, 5)])
    res = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), RUN + timedelta(hours=32), steps)
    assert len(res["backfilled"]) == ws.MAX_HISTORICAL_PER_CALL and res["run"] == (RUN + timedelta(hours=24)).isoformat()
    assert all(r.run_utc >= oldest for r in ws.available_runs(tmp_path, "ecmwf"))


def test_sources_job_also_follows_the_collector_and_is_throttled():
    wf = (Path(__file__).resolve().parents[2] / ".github/workflows/weather-sources.yml").read_text(encoding="utf-8")
    assert 'workflows: ["Collect GSE wind data"]' in wf and 'cron: "35 * * * *"' in wf
    assert 'THROTTLE_MINUTES: "55"' in wf and "health.json" in wf
    # the throttle runs before any install or provider request; every later step honours it
    assert wf.index("Throttle") < wf.index("Install pinned dependencies") < wf.index("Reserve the Visual Crossing")
    after = wf[wf.index("Throttle"):]
    for step in ("Install pinned dependencies", "Reserve the Visual Crossing", "Collect new runs", "Commit and push"):
        block = after[after.index(step):after.index(step) + 120]
        assert "if: env.SKIP != '1'" in block, step
    assert "if: github.event_name == 'workflow_dispatch' || vars.WEATHER_SOURCES_ENABLED == 'true'" in wf


def test_keep_awake_job_is_throttled_read_only_and_pausable():
    root = Path(__file__).resolve().parents[2]
    wf = (root / ".github/workflows/keep-app-awake.yml").read_text(encoding="utf-8")
    assert 'workflows: ["Collect GSE wind data"]' in wf and "schedule:" in wf
    assert 'THROTTLE_HOURS: "3"' in wf and "vars.KEEP_AWAKE_PAUSED != 'true'" in wf
    assert "contents: write" not in wf and "secrets." not in wf and "push" not in wf
    assert "playwright@1.65.1" in wf and "keep_awake_gate.py" in wf
    # the visit is its own job named "visit", run only when the gate allows it (W78-1)
    assert "\n  visit:\n    needs: gate\n    if: needs.gate.outputs.visit == 'true'" in wf
    assert wf.index("run: python3 streamlit_cloud/tools/keep_awake_gate.py") < wf.index("run: node streamlit_cloud/tools/wake_app.cjs")
    script = (root / "streamlit_cloud/tools/wake_app.cjs").read_text(encoding="utf-8")
    assert "get this app back up" in script and "process.exit(ready ? 0 : 1)" in script


def _gate():
    import importlib.util
    path = Path(__file__).resolve().parents[1] / "tools" / "keep_awake_gate.py"
    spec = importlib.util.spec_from_file_location("keep_awake_gate", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _simulate(hours=24, every_min=15, fail_at=(), cron_every_h=None, manual_at=()):
    """GitHub-like history: each trigger runs the gate; a visit job runs only if allowed. Only
    successful runs are listed by the API (status=success), newest first, as in the gate."""
    g = _gate()
    t0 = datetime(2026, 12, 3, tzinfo=timezone.utc)
    history, visits = [], []  # history: dicts {conclusion, jobs}
    events = [(t0 + timedelta(minutes=m), "workflow_run") for m in range(0, hours * 60, every_min)]
    if cron_every_h:
        events += [(t0 + timedelta(hours=h, minutes=41), "schedule") for h in range(0, hours, cron_every_h)]
    events += [(t0 + timedelta(minutes=m), "workflow_dispatch") for m in manual_at]
    for now, event in sorted(events):
        successes = [r for r in reversed(history) if r["conclusion"] == "success"]
        last = g.last_verified_visit(successes, lambda r: r["jobs"])
        if g.should_visit(now, last, event, 3):
            ok = (now - t0).total_seconds() // 60 not in fail_at
            history.append({"conclusion": "success" if ok else "failure",
                            "jobs": [{"name": "gate", "conclusion": "success"},
                                     {"name": "visit", "conclusion": "success" if ok else "failure",
                                      "completed_at": (now + timedelta(minutes=2)).isoformat()}]})
            visits.append(((now - t0).total_seconds() / 3600, ok, event))
        else:  # throttled: the run succeeds, but its visit job is skipped
            history.append({"conclusion": "success", "jobs": [{"name": "gate", "conclusion": "success"},
                                                             {"name": "visit", "conclusion": "skipped"}]})
    return visits


def test_w78_1_frequent_triggers_still_visit_about_every_3_hours():
    visits = _simulate()
    hours = [h for h, ok, _ in visits if ok]
    assert len(hours) == 8 and hours[0] == 0  # 24 h / 3 h, starting at the first trigger
    gaps = [b - a for a, b in zip(hours, hours[1:])]
    assert all(3 <= g <= 3.25 + 1e-9 for g in gaps)  # the next 15-minute trigger after 3 h


def test_w78_1_skipped_checks_never_advance_and_failed_visits_do_not_count():
    visits = _simulate(fail_at={195})  # the second visit (03:15, 3 h after the 00:02 completion) fails
    assert (3.25, False, "workflow_run") in visits
    assert visits[visits.index((3.25, False, "workflow_run")) + 1][:2] == (3.5, True)  # retried at the next trigger
    assert all(ok for h, ok, _ in visits if h != 3.25)


def test_w78_1_cron_fallback_and_manual_bypass():
    only_cron = _simulate(every_min=24 * 60, cron_every_h=4)  # collector silent: the 4-hourly cron visits
    assert len([1 for _h, ok, e in only_cron if ok and e == "schedule"]) >= 5
    manual = _simulate(manual_at=(30,))
    assert (0.5, True, "workflow_dispatch") in manual  # manual dispatch always visits, despite the throttle
    g = _gate()
    now = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
    assert g.should_visit(now, None, "schedule", 3)  # no verified visit yet
    assert not g.should_visit(now, now - timedelta(hours=1), "workflow_run", 3)


# ---------------------------------------------------------------- W78-2 acceptance (provenance by age)

def _seed(tmp_path, runs, steps=(0, 3, 6)):
    """Store each run once, oldest first, as a normal on-time collection."""
    for run in sorted(runs):
        s3 = MultiRunS3(steps, [run])
        t = run + timedelta(hours=8)
        assert ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), t, steps, clock=lambda t=t: t)["result"] == "stored"


def _entries(tmp_path):
    return {e["run"]: e for e in json.loads((tmp_path / ws.ROOT / "ecmwf" / "manifest.json").read_text())["runs"]}


class TickClock:
    def __init__(self, start):
        self.t = start

    def __call__(self):
        self.t += timedelta(minutes=1)
        return self.t


def test_w78_2_newest_already_stored_one_older_gap_is_marked_backfilled(tmp_path):
    steps = (0, 3, 6)
    a, gap, newest = RUN - timedelta(hours=12), RUN - timedelta(hours=6), RUN
    _seed(tmp_path, [a, newest])
    s3 = MultiRunS3(steps, [a, gap, newest])
    now = newest + timedelta(hours=8)
    clock = TickClock(now)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), now, steps, clock=clock)
    m = _entries(tmp_path)
    assert res["backfilled"] == [gap.isoformat()] and res["newest_complete"] == newest.isoformat()
    assert m[gap.isoformat()]["backfilled"] is True and m[newest.isoformat()]["backfilled"] is False
    assert m[gap.isoformat()]["retrieved"] == (now + timedelta(minutes=1)).isoformat()  # its own real time


def test_w78_2_newest_stored_two_older_gaps_fetch_only_one_per_call(tmp_path):
    steps = (0, 3, 6)
    a, g1, g2, newest = (RUN - timedelta(hours=18), RUN - timedelta(hours=12), RUN - timedelta(hours=6), RUN)
    _seed(tmp_path, [a, newest])
    s3 = MultiRunS3(steps, [a, g1, g2, newest])
    now = newest + timedelta(hours=8)
    first = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), now, steps, clock=TickClock(now))
    assert first["backfilled"] == [g2.isoformat()]  # newest gap first, and only one historical download
    assert g1.isoformat() not in _entries(tmp_path)
    second = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), now + timedelta(hours=1), steps,
                        clock=TickClock(now + timedelta(hours=1)))
    m = _entries(tmp_path)
    assert second["backfilled"] == [g1.isoformat()] and m[g1.isoformat()]["backfilled"] is True
    assert m[g1.isoformat()]["retrieved"] > m[g2.isoformat()]["retrieved"]  # each keeps its real retrieval time


def test_w78_2_newest_missing_plus_older_gap(tmp_path):
    steps = (0, 3, 6)
    a, gap, newest = RUN - timedelta(hours=12), RUN - timedelta(hours=6), RUN
    _seed(tmp_path, [a])
    s3 = MultiRunS3(steps, [a, gap, newest])
    now = newest + timedelta(hours=8)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), now, steps, clock=TickClock(now))
    m = _entries(tmp_path)
    assert res["run"] == newest.isoformat() and res["backfilled"] == [gap.isoformat()]
    assert m[newest.isoformat()]["backfilled"] is False and m[gap.isoformat()]["backfilled"] is True


def test_w78_2_first_ever_collection_stores_only_the_newest(tmp_path):
    steps = (0, 3, 6)
    s3 = MultiRunS3(steps, [RUN - timedelta(hours=6), RUN])
    res = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), RUN + timedelta(hours=8), steps)
    assert res["run"] == RUN.isoformat() and res["backfilled"] == []
    assert list(_entries(tmp_path)) == [RUN.isoformat()] and _entries(tmp_path)[RUN.isoformat()]["backfilled"] is False


def test_w78_2_retry_after_partial_failure_keeps_the_stored_run_and_recovers_the_rest(tmp_path, monkeypatch):
    steps = (0, 3, 6)
    a, gap, newest = RUN - timedelta(hours=12), RUN - timedelta(hours=6), RUN
    _seed(tmp_path, [a])
    s3 = MultiRunS3(steps, [a, gap, newest])
    real = ws.fetch_run

    def flaky(source, run, http, steps, **kw):
        if run == gap:
            raise ws.SourceError("gave up after retries")
        return real(source, run, http, steps, **kw)

    monkeypatch.setattr(ws, "fetch_run", flaky)
    now = newest + timedelta(hours=8)
    with pytest.raises(ws.SourceError):
        ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), now, steps, clock=TickClock(now))
    assert newest.isoformat() in _entries(tmp_path)  # written before the failure, not lost
    monkeypatch.setattr(ws, "fetch_run", real)
    later = now + timedelta(hours=1)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), later, steps, clock=TickClock(later))
    m = _entries(tmp_path)
    assert res["backfilled"] == [gap.isoformat()] and m[gap.isoformat()]["backfilled"] is True
    assert m[newest.isoformat()]["backfilled"] is False and m[gap.isoformat()]["retrieved"] > m[newest.isoformat()]["retrieved"]


# --- Resume after S3 throttling (05.12.2026: ECMWF missed 04.12 00/06/12Z) ---------------------
class Throttled(FakeS3):
    """Answers 503 for every GRIB range request after ``ok`` successful ones (index files pass)."""

    def __init__(self, steps, ok):
        super().__init__(steps)
        self.ok, self.ranges = ok, 0

    def get(self, url, headers):
        if "Range" in headers and url.endswith(".grib2") and headers["Range"] != "bytes=0-0":
            self.ranges += 1
            if self.ranges > self.ok:
                self.requests += 1
                return 503, b"", {}
        return super().get(url, headers)


def test_throttled_run_resumes_and_is_available_only_when_complete(tmp_path):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    first = Throttled(steps, ok=12)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(first.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    assert res["result"] == "partial" and res["messages_kept"] == 12 and res["new_messages"] == 12
    assert ws.available_runs(tmp_path, "ecmwf") == []  # an incomplete run is never usable
    part = tmp_path / ws.ROOT / "ecmwf" / "partial" / f"{RUN:%Y%m%dT%H%MZ}.json"
    assert part.exists() and part.stat().st_size < 50_000  # decoded points only, no GRIB bytes
    later = now + timedelta(hours=1)
    second = FakeS3(steps)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(second.get, sleep=lambda s: None), later, steps, clock=lambda: later)
    assert res["result"] == "stored" and not part.exists()
    entry = json.loads((tmp_path / ws.ROOT / "ecmwf" / "manifest.json").read_text())["runs"][0]
    assert entry["attempts"] == 2 and entry["resumed_messages"] == 12 and entry["retrieved"] == later.isoformat()
    assert entry["first_started"] == now.isoformat()
    n_msgs = 3 * (len(FakeS3.VALUES) + 1)
    assert entry["messages"] == n_msgs
    # identical table to an uninterrupted download
    fresh = tmp_path / "fresh"
    ws.collect(fresh, "ecmwf", ws.Http(FakeS3(steps).get, sleep=lambda s: None), later, steps, clock=lambda: later)
    a, b = ws.load_run(tmp_path, "ecmwf", RUN), ws.load_run(fresh, "ecmwf", RUN)
    import pandas as pd

    pd.testing.assert_frame_equal(a.sort_values(list(a.columns)).reset_index(drop=True),
                                  b.sort_values(list(b.columns)).reset_index(drop=True))


def test_no_progress_still_fails_visibly_and_stale_partials_are_dropped(tmp_path):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    with pytest.raises(ws.SourceError):
        ws.collect(tmp_path, "ecmwf", ws.Http(Throttled(steps, ok=0).get, sleep=lambda s: None), now, steps)
    old = tmp_path / ws.ROOT / "ecmwf" / "partial" / "20261101T0000Z.json"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("{}")
    ws.collect(tmp_path, "ecmwf", ws.Http(FakeS3(steps).get, sleep=lambda s: None), now, steps, clock=lambda: now)
    assert not old.exists()


def test_time_budget_stops_cleanly_with_progress(tmp_path):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    ticks = iter(range(10_000))
    res = ws.collect(tmp_path, "ecmwf", ws.Http(FakeS3(steps).get, sleep=lambda s: None), now, steps,
                     clock=lambda: now, budget_s=7, monotonic=lambda: float(next(ticks)))  # 2 ticks: mirror probe
    assert res["result"] == "partial" and 0 < res["messages_kept"] < 33 and "time budget" in res["error"]


def test_transport_errors_are_retried_like_throttling():
    import httpx

    calls = []

    def get(url, headers):
        calls.append(url)
        if len(calls) < 3:
            raise httpx.ConnectError("reset")
        return 200, b"ok", {}

    assert ws.Http(get, sleep=lambda s: None).fetch("https://x/y")[0] == b"ok" and len(calls) == 3

    def bug(url, headers):
        raise KeyError("programming error")  # not a transport failure: surfaces at once

    with pytest.raises(KeyError):
        ws.Http(bug, sleep=lambda s: None).fetch("https://x/y")


# --- QA W82 (05.12.2026) counterexamples -------------------------------------------------------
class Republish(FakeS3):
    """Version B: same URLs and byte layout, different values and ETag."""

    def __init__(self, steps, values, etag):
        self.VALUES = {**FakeS3.VALUES, **values}
        super().__init__(steps)
        self.etag = etag


def _table(out):
    df = ws.load_run(out, "ecmwf", RUN)
    return df.sort_values(list(df.columns)).reset_index(drop=True)


def test_w82_1_republished_object_never_mixes_versions(tmp_path):
    import pandas as pd

    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(Throttled(steps, ok=12).get, sleep=lambda s: None), now, steps)
    assert res["result"] == "partial"
    b = Republish(steps, {"10u": 1.0, "2t": 290.15}, '"v2"')  # same URLs/ranges, new bytes and ETag
    res = ws.collect(tmp_path, "ecmwf", ws.Http(b.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    entry = json.loads((tmp_path / ws.ROOT / "ecmwf" / "manifest.json").read_text())["runs"][0]
    assert res["result"] == "stored" and entry["resumed_messages"] == 0  # all of version A discarded
    clean = tmp_path / "clean"
    ws.collect(clean, "ecmwf", ws.Http(Republish(steps, {"10u": 1.0, "2t": 290.15}, '"v2"').get,
                                       sleep=lambda s: None), now, steps, clock=lambda: now)
    pd.testing.assert_frame_equal(_table(tmp_path), _table(clean))  # exactly version B
    assert {m["etag"] for m in json.loads(gzip_read(tmp_path / ws.ROOT / "ecmwf" / entry["evidence"]))} == {'"v2"'}


def gzip_read(path):
    import gzip as _gz

    return _gz.decompress(path.read_bytes()).decode()


def test_w82_1_overwrite_during_the_attempt_fails_closed(tmp_path):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)

    class Overwrite(FakeS3):
        def get(self, url, headers):
            if "Range" in headers and url.endswith(".grib2") and headers["Range"] != "bytes=0-0":
                self.n = getattr(self, "n", 0) + 1
                if self.n == 15:
                    self.etag = '"v2"'  # provider overwrites the object mid-run
            return super().get(url, headers)

    s3 = Overwrite(steps)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    assert res["result"] == "partial" and "changed" in res["error"]
    assert ws.available_runs(tmp_path, "ecmwf") == []  # nothing mixed was published
    part = json.loads((tmp_path / ws.ROOT / "ecmwf" / "partial" / f"{RUN:%Y%m%dT%H%MZ}.json").read_text())
    assert all(v["validator"] == '"v1"' for v in part["messages"].values())
    changed_url = ws.ecmwf_file(RUN, 3, "grib2")  # the 15th range lies in the 3 h file
    assert not any(v["log"]["url"] == changed_url for v in part["messages"].values())


def test_w82_1_objects_without_validator_are_not_cached(tmp_path):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)

    class NoTag(Throttled):
        def get(self, url, headers):
            st, body, h = super().get(url, headers)
            return st, body, {k: v for k, v in h.items() if k != "etag"}

    with pytest.raises(ws.SourceError):  # nothing could be kept: a failure, not a partial
        ws.collect(tmp_path, "ecmwf", ws.Http(NoTag(steps, ok=12).get, sleep=lambda s: None), now, steps)
    assert not (tmp_path / ws.ROOT / "ecmwf" / "partial").exists() or \
        not list((tmp_path / ws.ROOT / "ecmwf" / "partial").glob("*.json"))


def _swap_index_params(s3, steps, i=0, j=1):
    """Same object bytes and ETag; the index now labels messages i and j with each other's param."""
    for st in steps:
        idx = s3.files[ws.ecmwf_file(RUN, st, "index")].decode().split("\n")
        a, b = json.loads(idx[i]), json.loads(idx[j])
        a["param"], b["param"] = b["param"], a["param"]
        idx[i], idx[j] = json.dumps(a), json.dumps(b)
        s3.files[ws.ecmwf_file(RUN, st, "index")] = "\n".join(idx).encode()


def _cached_messages_match_their_bytes(out, s3):
    """Every message kept in the partial cache decodes (from the served bytes) to what its label says."""
    path = out / ws.ROOT / "ecmwf" / "partial" / f"{RUN:%Y%m%dT%H%MZ}.json"
    if not path.exists():
        return True
    for v in json.loads(path.read_text())["messages"].values():
        lg = v["log"]
        body = s3.files[lg["url"]][lg["offset"]:lg["offset"] + lg["length"]]
        m = ws.Message(lg["field"], lg["url"], lg["offset"], lg["length"], lg["step"],
                       tuple(lg["period"]) if lg["period"] else None)
        ws.decode_points(body, m, "ecmwf", RUN)  # raises on any mismatch
    return True


def _assert_refused(out, res_or_exc, s3):
    msg = res_or_exc["error"] if isinstance(res_or_exc, dict) else str(res_or_exc)
    assert "GRIB/index mismatch" in msg
    assert ws.available_runs(out, "ecmwf") == []  # nothing published from a mislabelled message
    assert _cached_messages_match_their_bytes(out, s3)


def _collect(out, s3, steps, now):
    try:
        return ws.collect(out, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    except ws.SourceError as exc:
        return exc


def test_w82_4_index_relabelling_with_unchanged_bytes_is_refused_even_on_resume(tmp_path):
    """Adversarial index/object mismatch (owner re-review 11.12.2026): the ETag binds byte ranges to one
    object version but says nothing about whether the separately fetched index describes it."""
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    ws.collect(tmp_path, "ecmwf", ws.Http(Throttled(steps, ok=12).get, sleep=lambda s: None), now, steps)
    s3 = FakeS3(steps)
    _swap_index_params(s3, steps)  # msl <-> sp: same units, plausible values, only GRIB metadata differs
    _assert_refused(tmp_path, _collect(tmp_path, s3, steps, now), s3)
    fresh = tmp_path / "fresh"  # and without any cache
    _assert_refused(fresh, _collect(fresh, s3, steps, now), s3)


@pytest.mark.parametrize("swap", [(2, 3), (4, 5), (6, 7), (8, 9)])  # 2t/2d, 10u/10v, 100u/100v, 10fg/tcc
def test_w82_4_every_field_pair_relabelling_is_refused(tmp_path, swap):
    steps = (0, 3, 6)
    s3 = FakeS3(steps)
    _swap_index_params(s3, steps, *swap)
    _assert_refused(tmp_path, _collect(tmp_path, s3, steps, RUN + timedelta(hours=8)), s3)


def test_w82_4_object_of_another_run_or_step_behind_a_valid_index_is_refused(tmp_path):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    other_run = FakeS3(steps, RUN - timedelta(hours=6))
    s3 = FakeS3(steps)
    for st in steps:  # identical byte layout, but the bytes are the previous run's
        s3.files[ws.ecmwf_file(RUN, st, "grib2")] = other_run.files[ws.ecmwf_file(RUN - timedelta(hours=6), st, "grib2")]
    _assert_refused(tmp_path / "run", _collect(tmp_path / "run", s3, steps, now), s3)
    s3 = FakeS3(steps)
    s3.files[ws.ecmwf_file(RUN, 3, "grib2")] = s3.files[ws.ecmwf_file(RUN, 6, "grib2")]  # step 6 behind step 3
    _assert_refused(tmp_path / "step", _collect(tmp_path / "step", s3, steps, now), s3)


@pytest.mark.parametrize("change,needle", [
    (("centre", "kwbc"), "centre"),
    (("level", 100), "field u10"),
    (("stepType", "avg"), "field u10"),
    (("dataTime", 0), "reference time"),
    (("endStep", 9), "step"),
])
def test_w82_4_decode_checks_each_metadata_item(change, needle):
    m = ws.Message("u10", "u", 0, 1, 3)
    keys = [kv for kv in meta("ecmwf", "u10", 3) if kv[0] != change[0]] + [change]
    keys.sort(key=lambda kv: [k for k, _ in meta("ecmwf", "u10", 3)].index(kv[0]))
    with pytest.raises(ws.SourceError, match=needle):
        ws.decode_points(grib(lambda la, lo: 3.0, keys), m, "ecmwf", RUN)
    assert ws.decode_points(grib(lambda la, lo: 3.0, meta("ecmwf", "u10", 3)), m, "ecmwf", RUN)[0][0] == 3.0


def test_w82_4_accumulation_period_must_match_the_index():
    m = ws.Message("tp", "u", 0, 1, 6, (0, 6))
    with pytest.raises(ws.SourceError, match="step"):
        ws.decode_points(grib(lambda la, lo: 0.001, meta("ecmwf", "tp", 6, period=(3, 6))), m, "ecmwf", RUN)
    ws.decode_points(grib(lambda la, lo: 0.001, meta("ecmwf", "tp", 6, period=(0, 6))), m, "ecmwf", RUN)


def test_w82_4_grid_that_does_not_cover_the_points_is_refused():
    gid = eccodes.codes_grib_new_from_samples("regular_ll_sfc_grib2")
    eccodes.codes_set_key_vals(gid, {"Ni": 5, "Nj": 5, "latitudeOfFirstGridPointInDegrees": 10.0,
                                     "longitudeOfFirstGridPointInDegrees": 0.0, "latitudeOfLastGridPointInDegrees": 9.0,
                                     "longitudeOfLastGridPointInDegrees": 1.0, "iDirectionIncrementInDegrees": 0.25,
                                     "jDirectionIncrementInDegrees": 0.25})
    eccodes.codes_set_values(gid, [1.0] * 25)
    body = eccodes.codes_get_message(gid)
    eccodes.codes_release(gid)
    with pytest.raises(ws.SourceError, match="not near"):
        ws.decode_points(body)
    with pytest.raises(ws.SourceError):  # truncated bytes are a source error, never an ecCodes crash
        ws.decode_points(body[: len(body) // 2])


class BadRange(FakeS3):
    """Serves GRIB range requests wrongly in one of several ways (index files and probes pass)."""

    def __init__(self, steps, mode):
        super().__init__(steps)
        self.mode = mode

    def get(self, url, headers):
        st, body, h = super().get(url, headers)
        if not (url.endswith(".grib2") and "Range" in headers and headers["Range"] != "bytes=0-0"):
            return st, body, h
        a, b = (int(x) for x in headers["Range"].split("=")[1].split("-"))
        full = self.files[url]
        if self.mode == "whole_object":  # Range ignored: 200 with the entire object
            return 200, full, {k: v for k, v in h.items() if k != "content-range"}
        if self.mode == "shifted":  # the server answers a different range of the right length
            a2, b2 = a + 1, b + 1
            return 206, full[a2:b2 + 1], {**h, "content-range": f"bytes {a2}-{b2}/{len(full)}"}
        if self.mode == "short":  # truncated body, honest header
            return 206, body[:-10], h
        if self.mode == "two_messages":  # header lies: two messages in one range
            nxt = full[a:b + 1 + (b - a + 1)]
            return 206, nxt, {**h, "content-range": f"bytes {a}-{b}/{len(full)}"}
        if self.mode == "no_content_range":
            return 206, body, {k: v for k, v in h.items() if k != "content-range"}
        raise AssertionError(self.mode)


@pytest.mark.parametrize("mode", ["whole_object", "shifted", "short", "two_messages", "no_content_range"])
def test_w82_4_inconsistent_range_responses_are_refused(tmp_path, mode):
    steps = (0, 3, 6)
    s3 = BadRange(steps, mode)
    res = _collect(tmp_path, s3, steps, RUN + timedelta(hours=8))
    msg = res["error"] if isinstance(res, dict) else str(res)
    assert "bad range response" in msg
    assert ws.available_runs(tmp_path, "ecmwf") == []
    part = tmp_path / ws.ROOT / "ecmwf" / "partial" / f"{RUN:%Y%m%dT%H%MZ}.json"
    assert not part.exists() or not json.loads(part.read_text())["messages"]


def test_w82_4_range_check_unit_cases():
    body = grib(lambda la, lo: 1.0, meta("ecmwf", "u10", 0))
    m = ws.Message("u10", "u", 100, len(body), 0)
    ok = {"content-range": f"bytes 100-{99 + len(body)}/9999"}
    ws.check_range(body, ok, m)
    for bad_body, hdrs, needle in [
        (body, {"content-range": f"bytes 101-{100 + len(body)}/9999"}, "content-range"),
        (body, {}, "content-range"),
        (body[:-1] + b"8", ok, "end marker"),
        (b"XXXX" + body[4:], ok, "GRIB2"),
        (body[:8] + (len(body) + 1).to_bytes(8, "big") + body[16:], ok, "total length"),
    ]:
        with pytest.raises(ws.SourceError, match=needle):
            ws.check_range(bad_body, hdrs, m)


# --- positive controls on REAL source data (recorded 11.12.2026 from AWS Open Data) ------------------
LIVE_META = json.loads((FIX / "grib_meta_live_20261211.json").read_text())


@pytest.mark.parametrize("source", ["gfs", "ecmwf"])
def test_w82_4_real_metadata_of_every_selected_field_matches_the_identity_table(source):
    rec = LIVE_META["sources"][source]
    run = datetime.fromisoformat(rec["run"])
    seen = set()
    for r in rec["messages"]:
        m = ws.Message(r["key"], "u", 0, 1, r["step"], tuple(r["period"]) if r["period"] else None)
        ws.check_meta(r["meta"], source, m, run)  # the real message is accepted for its index label
        seen.add(r["key"])
        for other in set(ws.GRIB_IDENTITY[source]) - {r["key"]}:  # and refused under any other label
            if ws.GRIB_IDENTITY[source][other] != ws.GRIB_IDENTITY[source][r["key"]]:
                with pytest.raises(ws.SourceError, match="field"):
                    ws.check_meta(r["meta"], source, ws.Message(other, "u", 0, 1, r["step"], m.period), run)
        with pytest.raises(ws.SourceError, match="reference time"):
            ws.check_meta(r["meta"], source, m, run - timedelta(hours=6))
        with pytest.raises(ws.SourceError, match="centre"):
            ws.check_meta(r["meta"], "ecmwf" if source == "gfs" else "gfs",
                          ws.Message(r["key"] if r["key"] in ws.GRIB_IDENTITY["gfs"] and r["key"] in
                                     ws.GRIB_IDENTITY["ecmwf"] else "t2", "u", 0, 1, r["step"], m.period), run)
    assert seen == set(ws.GRIB_IDENTITY[source])  # every field the index selects was seen in real data
    periods = {tuple(r["period"]) for r in rec["messages"] if r["period"]}
    assert (6, 12) in periods if source == "gfs" else (0, 12) in periods  # real accumulation windows


def test_w82_4_real_ecmwf_message_bytes_pass_range_and_metadata_checks():
    info = json.loads((FIX / "ecmwf_20261211T06_0h_10fg.json").read_text())
    body = (FIX / "ecmwf_20261211T06_0h_10fg.grib2").read_bytes()
    row = info["index_line"]
    m = ws.parse_ecmwf_index(json.dumps(row), info["url"], 0)[0]
    assert (m.key, m.offset, m.length) == ("gust", 12405220, 224)
    ws.check_range(body, {"content-range": info["content_range"]}, m)
    run = datetime(2026, 12, 11, 6, tzinfo=UTC)
    vals = ws.decode_points(body, m, "ecmwf", run)
    assert len(vals) == len(POINTS) and all(math.isfinite(v) for v, _la, _lo in vals)
    with pytest.raises(ws.SourceError, match="GRIB/index mismatch"):  # same real bytes, wrong label
        ws.decode_points(body, ws.Message("u10", m.url, m.offset, m.length, 0), "ecmwf", run)


def test_w82_4_partials_from_the_unvalidated_cache_format_are_never_reused(tmp_path, monkeypatch):
    """A partial written by the previous decoder (partial/2, no GRIB/index check) must not bypass the
    new checks: its config identity differs, so nothing of it is resumed."""
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    monkeypatch.setattr(ws, "CACHE_VERSION", "partial/2")
    monkeypatch.setattr(ws, "check_meta", lambda *a, **k: None)  # the old decoder: no metadata check
    ws.collect(tmp_path, "ecmwf", ws.Http(Throttled(steps, ok=12).get, sleep=lambda s: None), now, steps)
    part = tmp_path / ws.ROOT / "ecmwf" / "partial" / f"{RUN:%Y%m%dT%H%MZ}.json"
    assert json.loads(part.read_text())["messages"]
    monkeypatch.undo()
    res = ws.collect(tmp_path, "ecmwf", ws.Http(FakeS3(steps).get, sleep=lambda s: None), now, steps,
                     clock=lambda: now)
    entry = json.loads((tmp_path / ws.ROOT / "ecmwf" / "manifest.json").read_text())["runs"][0]
    assert res["result"] == "stored" and entry["resumed_messages"] == 0


def test_w82_4_u_v_swap_reproduction_from_qa_is_refused(tmp_path):
    """QA 11.12.2026 reproduction: only the 10u/10v index labels swapped, bytes and ETags stable.
    Before the fix the run was stored with wind direction 233.13 instead of 216.87 degrees."""
    steps = (0, 3, 6)
    s3 = FakeS3(steps)
    _swap_index_params(s3, steps, 4, 5)
    res = _collect(tmp_path, s3, steps, RUN + timedelta(hours=8))
    assert "field u10" in (res["error"] if isinstance(res, dict) else str(res)) or \
        "field v10" in (res["error"] if isinstance(res, dict) else str(res))
    assert ws.available_runs(tmp_path, "ecmwf") == []


def test_w82_5_weather_job_step_limits_reserve_time_for_persistence():
    import re

    from forecasting import run as frun

    text = (Path(__file__).resolve().parents[2] / ".github/workflows/weather-sources.yml").read_text(encoding="utf-8")
    job_limit = int(re.search(r"^    timeout-minutes: (\d+)", text, re.M).group(1))
    steps = re.split(r"^      - ", text.split("\n    steps:\n", 1)[1], flags=re.M)[1:]
    limits = {st.splitlines()[0]: int(m.group(1)) if (m := re.search(r"^        timeout-minutes: (\d+)", st, re.M))
              else None for st in steps}
    assert job_limit == 30 and None not in limits.values() and sum(limits.values()) <= job_limit, limits
    collect = next(v for k, v in limits.items() if k.startswith("name: Collect new runs"))
    worst = 2 * (ws.ATTEMPT_BUDGET_S + 60) + frun.VC_BUDGET_S  # one 60 s read wait of overshoot per source
    assert worst <= collect * 60
    assert next(v for k, v in limits.items() if k.startswith("name: Commit and push")) >= 3


def test_w82_5_visual_crossing_requests_share_one_total_deadline():
    from forecasting import run as frun

    t = [0.0]

    class Resp:
        status_code = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def iter_bytes(self):
            for _ in range(5):
                t[0] += 30  # a slow trickle: each chunk within any per-read timeout
                yield b"x"

    class Client:
        def stream(self, method, url):
            return Resp()

    get = frun.bounded_get(Client(), deadline=100.0, monotonic=lambda: t[0])
    with pytest.raises(TimeoutError):
        get("https://example.invalid/a")
    with pytest.raises(TimeoutError):  # budget already used: no further request at all
        get("https://example.invalid/b")


def test_w82_6_stored_archive_can_be_reverified_read_only(tmp_path):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    s3 = FakeS3(steps)
    ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    before = {p: p.read_bytes() for p in (tmp_path / ws.ROOT).rglob("*") if p.is_file()}
    rep = ws.verify_stored(tmp_path, "ecmwf", RUN, ws.Http(s3.get, sleep=lambda s: None))
    assert rep["checked"] == rep["ok"] == rep["messages"] == 33 and not rep["mismatch"]
    assert rep["evidence_error"] is None
    # an archive whose (manifest-consistent) provenance labels disagree with the bytes is reported, never "ok"
    root = tmp_path / ws.ROOT / "ecmwf"
    manifest = json.loads((root / "manifest.json").read_text())
    entry = manifest["runs"][0]
    log = json.loads(gzip_read(root / entry["evidence"]))
    u = next(lg for lg in log if lg["field"] == "u10")
    u["field"] = "v10"
    raw = json.dumps(log).encode()
    (root / entry["evidence"]).write_bytes(__import__("gzip").compress(raw))
    entry["evidence_sha256"] = __import__("hashlib").sha256(raw).hexdigest()
    (root / "manifest.json").write_text(json.dumps(manifest))
    rep = ws.verify_stored(tmp_path, "ecmwf", RUN, ws.Http(s3.get, sleep=lambda s: None), every=1)
    assert len(rep["mismatch"]) == 1 and "field v10" in rep["mismatch"][0]
    republished = Republish(steps, {"10u": 1.0}, '"v2"')
    rep = ws.verify_stored(tmp_path, "ecmwf", RUN, ws.Http(republished.get, sleep=lambda s: None))
    assert rep["bytes_changed"] == 3 and rep["ok"] < rep["checked"]  # changed bytes are not "verified"
    after = {p: p.read_bytes() for p in (tmp_path / ws.ROOT).rglob("*") if p.is_file()}
    assert set(after) == set(before)  # read-only: no file added or removed


@pytest.mark.parametrize("tamper", ["drop_record", "rewrite_record", "table"])
def test_w82_6_shortened_or_rewritten_evidence_is_never_reported_verified(tmp_path, tamper):
    """QA 12.12.2026: evidence shortened or rewritten while the manifest stays unchanged must not
    yield ok == checked; it is reported as an evidence error and no source byte is fetched."""
    import gzip as _gz

    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    s3 = FakeS3(steps)
    ws.collect(tmp_path, "ecmwf", ws.Http(s3.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    root = tmp_path / ws.ROOT / "ecmwf"
    entry = json.loads((root / "manifest.json").read_text())["runs"][0]
    log = json.loads(gzip_read(root / entry["evidence"]))
    if tamper == "drop_record":
        log.pop(5)  # a valid, shorter evidence JSON; manifest unchanged
        (root / entry["evidence"]).write_bytes(_gz.compress(json.dumps(log).encode()))
    elif tamper == "rewrite_record":
        log[5]["sha256"] = "0" * 64  # same length, rewritten content
        (root / entry["evidence"]).write_bytes(_gz.compress(json.dumps(log).encode()))
    else:
        (root / entry["file"]).write_bytes(_gz.compress(b"point,valid_utc,variable,value\n"))
    n = s3.requests
    rep = ws.verify_stored(tmp_path, "ecmwf", RUN, ws.Http(s3.get, sleep=lambda s: None))
    assert rep["evidence_error"] and rep["ok"] == 0 and rep["checked"] == 0
    assert s3.requests == n  # nothing fetched from provenance that is not the committed one
    if tamper == "drop_record":
        assert "32 records, manifest says 33" in rep["evidence_error"]


def test_w82_2_cached_but_no_new_progress_is_a_failure(tmp_path):
    from forecasting import run as frun

    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    ws.collect(tmp_path, "ecmwf", ws.Http(Throttled(steps, ok=12).get, sleep=lambda s: None), now, steps)
    part = tmp_path / ws.ROOT / "ecmwf" / "partial" / f"{RUN:%Y%m%dT%H%MZ}.json"
    kept = json.loads(part.read_text())["messages"]
    with pytest.raises(ws.SourceError, match="no progress"):
        ws.collect(tmp_path, "ecmwf", ws.Http(Throttled(steps, ok=0).get, sleep=lambda s: None),
                   now + timedelta(hours=1), steps)
    assert json.loads(part.read_text())["messages"] == kept and json.loads(part.read_text())["attempts"] == 2
    h1 = frun.source_health(tmp_path, [{"source": "ecmwf", "result": "failed", "error": "x"}], now)
    h2 = frun.source_health(tmp_path, [{"source": "ecmwf", "result": "failed", "error": "x"}], now)
    assert h2["sources"]["ecmwf"]["consecutive_failures"] == h1["sources"]["ecmwf"]["consecutive_failures"] + 1
    assert "last_success" not in h2["sources"]["ecmwf"] and "every source failed in this attempt" in h2["alert"]


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


def test_w82_3_budget_bounds_discovery_retries_and_sleeps(tmp_path):
    steps = (0, 3, 6)
    clock = Clock()

    def slow503(url, headers):  # every request takes 60 s and is throttled
        clock.t += 60
        return 503, b"", {}

    http = ws.Http(slow503, sleep=clock.sleep)
    with pytest.raises(ws.BudgetExceeded):
        ws.collect(tmp_path, "ecmwf", http, RUN + timedelta(hours=8), steps, budget_s=300, monotonic=clock.now)
    assert clock.t <= 300 + 60  # at most one request past the budget, discovery included


def test_w82_3_budget_exit_keeps_progress(tmp_path):
    steps = (0, 3, 6)
    clock = Clock()
    s3 = FakeS3(steps)

    def timed(url, headers):
        clock.t += 10
        return s3.get(url, headers)

    res = ws.collect(tmp_path, "ecmwf", ws.Http(timed, sleep=clock.sleep), RUN + timedelta(hours=8), steps,
                     budget_s=200, monotonic=clock.now)
    assert res["result"] == "partial" and res["new_messages"] > 0 and clock.t <= 200 + 10
    assert (tmp_path / ws.ROOT / "ecmwf" / "partial" / f"{RUN:%Y%m%dT%H%MZ}.json").exists()


def test_stale_partial_cleanup_runs_even_when_nothing_is_due(tmp_path):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    ws.collect(tmp_path, "ecmwf", ws.Http(FakeS3(steps).get, sleep=lambda s: None), now, steps, clock=lambda: now)
    old = tmp_path / ws.ROOT / "ecmwf" / "partial" / "20261101T0000Z.json"
    old.parent.mkdir(parents=True, exist_ok=True)
    old.write_text("{}")
    res = ws.collect(tmp_path, "ecmwf", ws.Http(FakeS3(steps).get, sleep=lambda s: None), now, steps)
    assert res["result"] == "unchanged" and not old.exists()


# --- QA W82 residuals (05.12.2026, second review) ----------------------------------------------
def test_w82_1_missing_etag_in_a_successful_attempt_refuses_the_run(tmp_path):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)

    class Unversioned(FakeS3):  # every range succeeds, no ETag, object replaced between ranges
        def get(self, url, headers):
            st, body, h = super().get(url, headers)
            if "Range" in headers and url.endswith(".grib2") and headers["Range"] != "bytes=0-0":
                self.n = getattr(self, "n", 0) + 1
                if self.n == 2:
                    self.VALUES = {**self.VALUES, "10v": 99.0}
            return st, body, {k: v for k, v in h.items() if k != "etag"}

    with pytest.raises(ws.SourceError, match="no progress|ETag"):
        ws.collect(tmp_path, "ecmwf", ws.Http(Unversioned(steps).get, sleep=lambda s: None), now, steps,
                   clock=lambda: now)
    assert ws.available_runs(tmp_path, "ecmwf") == []  # nothing accepted from an unversioned object


class SecondFileChanges(FakeS3):
    """The 3 h file changes after its first range: by 412 (If-Match honoured), by a new ETag that
    ignores If-Match, or by losing its ETag."""

    def __init__(self, steps, mode):
        super().__init__(steps)
        self.mode, self.n = mode, 0

    def get(self, url, headers):
        target = url == ws.ecmwf_file(RUN, 3, "grib2") and "Range" in headers and headers["Range"] != "bytes=0-0"
        if target:
            self.n += 1
            if self.n >= 2:
                if self.mode == "412":
                    return 412, b"", {}
                st, body, h = super().get(url, {k: v for k, v in headers.items() if k != "If-Match"})
                if self.mode == "new-etag":
                    return st, body, {**h, "etag": '"v9"'}
                return st, body, {k: v for k, v in h.items() if k != "etag"}
        return super().get(url, headers)


@pytest.mark.parametrize("mode", ["412", "new-etag", "no-etag"])
def test_w82_2_invalidated_new_messages_are_not_progress(tmp_path, mode):
    from forecasting import run as frun

    steps = (0, 3)
    now = RUN + timedelta(hours=8)
    first = ws.collect(tmp_path, "ecmwf", ws.Http(Throttled(steps, ok=11).get, sleep=lambda s: None), now, steps)
    assert first["result"] == "partial" and first["messages_kept"] == 11  # the whole 0 h file (A)
    part = tmp_path / ws.ROOT / "ecmwf" / "partial" / f"{RUN:%Y%m%dT%H%MZ}.json"
    before = json.loads(part.read_text())["messages"]
    prev = frun.source_health(tmp_path, [{"source": "ecmwf", "result": "stored"}], now)
    with pytest.raises(ws.SourceError, match="no progress"):
        ws.collect(tmp_path, "ecmwf", ws.Http(SecondFileChanges(steps, mode).get, sleep=lambda s: None),
                   now + timedelta(hours=1), steps)
    assert json.loads(part.read_text())["messages"] == before  # A kept, the invalidated B entry gone
    h = frun.source_health(tmp_path, [{"source": "ecmwf", "result": "failed", "error": "no progress"}],
                           now + timedelta(hours=1))
    assert h["sources"]["ecmwf"]["consecutive_failures"] == 1
    assert h["sources"]["ecmwf"]["last_success"] == prev["sources"]["ecmwf"]["last_success"]


def test_w82_3_slow_trickling_body_is_cut_at_the_total_deadline():
    import httpx

    clock = Clock()

    def chunks():
        for _ in range(100):
            clock.t += 20  # each chunk arrives within any read timeout, but the total keeps growing
            yield b"x" * 10

    transport = httpx.MockTransport(lambda request: httpx.Response(206, content=chunks()))
    with httpx.Client(transport=transport) as client:
        http = ws.Http(lambda u, h: (0, b"", {}), sleep=clock.sleep, deadline=100.0, monotonic=clock.now)
        http.get = ws.stream_get(client, lambda: http)
        with pytest.raises(ws.BudgetExceeded):
            http.fetch("https://example.invalid/f.grib2", (0, 999))
    assert clock.t <= 100 + 20  # at most one chunk wait past the deadline


class Mirrored:
    """The same FakeS3 files served under every ECMWF mirror; ``down`` mirrors answer 503."""

    def __init__(self, steps, down=()):
        self.s3, self.down, self.hits = FakeS3(steps), set(down), {}

    def get(self, url, headers):
        base = next(m for m in ws.ECMWF_MIRRORS if url.startswith(m + "/"))
        self.hits[base] = self.hits.get(base, 0) + 1
        if base in self.down:
            return 503, b"", {}
        return self.s3.get(ws.ECMWF_MIRRORS[0] + url[len(base):], headers)


@pytest.mark.parametrize("down,expect", [((), 0), ((ws.ECMWF_MIRRORS[0],), 1), (ws.ECMWF_MIRRORS[:2], 2)])
def test_ecmwf_falls_back_to_the_next_mirror_in_owner_order(tmp_path, down, expect):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    srv = Mirrored(steps, down)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(srv.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    mirror = ws.ECMWF_MIRRORS[expect]
    assert res["result"] == "stored" and res["mirror"] == mirror
    assert len(res.get("mirror_notes", [])) == expect
    entry = json.loads((tmp_path / ws.ROOT / "ecmwf" / "manifest.json").read_text())["runs"][0]
    assert entry["mirror"] == mirror
    log = json.loads(gzip.decompress((tmp_path / ws.ROOT / "ecmwf" / entry["evidence"]).read_bytes()))
    assert log and all(r["url"].startswith(mirror + "/") for r in log)  # every byte from ONE mirror
    for m in down:  # an unavailable mirror costs only the short probe
        assert srv.hits[m] <= ws.MIRROR_PROBE_ATTEMPTS
    assert ws.ecmwf_file(RUN, 0, "index").startswith(ws.ECMWF_MIRRORS[0])  # reset after the call


def test_ecmwf_all_mirrors_down_fails_visibly_on_the_primary(tmp_path):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    srv = Mirrored(steps, ws.ECMWF_MIRRORS)
    with pytest.raises(ws.SourceError) as ei:  # an outage is a failure, never "nothing published" (W87-1)
        ws.collect(tmp_path, "ecmwf", ws.Http(srv.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    msg = str(ei.value)
    assert msg.startswith("gave up after retries") and ws.ECMWF_MIRRORS[0] in msg.split(" [mirrors:")[0]
    assert all(m in msg for m in ws.ECMWF_MIRRORS)


def test_mirror_probe_skips_unpublished_cycles_but_not_the_mirror():
    steps = (0, 3, 6)
    srv = Mirrored(steps)
    now = RUN + timedelta(hours=8)  # newest cycle (RUN+6h) is not published: 404, then RUN answers
    mirror, notes = ws.choose_ecmwf_mirror(ws.Http(srv.get, sleep=lambda s: None), now, steps)
    assert mirror == ws.ECMWF_MIRRORS[0] and notes == []


def test_gfs_is_unaffected_by_ecmwf_mirrors():
    assert ws.gfs_file(RUN, 3).startswith(ws.GFS_BASE)


class IndexOnly(Mirrored):
    """19.12.2026 pattern: the primary answers index requests but every GRIB range gets 503."""

    def get(self, url, headers):
        if url.startswith(ws.ECMWF_MIRRORS[0] + "/") and url.endswith(".grib2") and "Range" in headers:
            self.hits["grib503"] = self.hits.get("grib503", 0) + 1
            return 503, b"", {}
        return super().get(url, headers)


def test_ecmwf_fails_over_during_download_when_the_primary_breaks_mid_run(tmp_path):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    srv = IndexOnly(steps)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(srv.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    assert res["result"] == "stored" and res["mirror"] == ws.ECMWF_MIRRORS[1]
    assert any(n.startswith(ws.ECMWF_MIRRORS[0] + ": unavailable") for n in res["mirror_notes"])
    entry = json.loads((tmp_path / ws.ROOT / "ecmwf" / "manifest.json").read_text())["runs"][0]
    log = json.loads(gzip.decompress((tmp_path / ws.ROOT / "ecmwf" / entry["evidence"]).read_bytes()))
    assert entry["mirror"] == ws.ECMWF_MIRRORS[1] and all(r["url"].startswith(ws.ECMWF_MIRRORS[1]) for r in log)
    assert "unavailable" not in res


def test_ecmwf_reaches_the_third_mirror_when_the_second_breaks_too(tmp_path):
    class TwoBroken(Mirrored):
        def get(self, url, headers):
            if url.endswith(".grib2") and "Range" in headers and not url.startswith(ws.ECMWF_MIRRORS[2]):
                return 503, b"", {}
            return super().get(url, headers)
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(TwoBroken(steps).get, sleep=lambda s: None), now, steps,
                     clock=lambda: now)
    assert res["result"] == "stored" and res["mirror"] == ws.ECMWF_MIRRORS[2]
    assert {n.split(": ")[0] for n in res["mirror_notes"] if ": unavailable" in n} >= set(ws.ECMWF_MIRRORS[:2])


class ProbeThenDown(Mirrored):
    """W87-1: the primary answers its FIRST request (the mirror probe), then 503 on everything."""

    def __init__(self, steps, transport=False, status=503):
        super().__init__(steps)
        self.first, self.transport, self.status = True, transport, status

    def get(self, url, headers):
        if url.startswith(ws.ECMWF_MIRRORS[0] + "/"):
            if self.first:
                self.first = False
                return super().get(url, headers)
            self.hits["primary_after_probe"] = self.hits.get("primary_after_probe", 0) + 1
            if self.transport:
                raise OSError("connection reset")
            return self.status, b"", {}
        return super().get(url, headers)


@pytest.mark.parametrize("kind", ["503", "429", "transport"])
@pytest.mark.parametrize("stored_before", [False, True])
def test_w87_1_discovery_outage_after_probe_falls_back(tmp_path, kind, stored_before):
    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    if stored_before:  # an older run is already stored: the outage must not read as "unchanged"
        old = Mirrored(steps)
        older = RUN - timedelta(hours=6)
        old.s3 = FakeS3(steps, run=older)
        ws.collect(tmp_path, "ecmwf", ws.Http(old.get, sleep=lambda s: None), older + timedelta(hours=8), steps,
                   clock=lambda: now)
    srv = ProbeThenDown(steps, transport=kind == "transport", status=429 if kind == "429" else 503)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(srv.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    assert res["result"] == "stored" and res["mirror"] == ws.ECMWF_MIRRORS[1]
    assert srv.hits.get(ws.ECMWF_MIRRORS[1], 0) > 0 and srv.hits.get("primary_after_probe", 0) > 0
    assert any(n.startswith(ws.ECMWF_MIRRORS[0] + ": unavailable") for n in res["mirror_notes"])


def test_w87_2_second_mirror_unpublished_third_used_primary_progress_kept(tmp_path, monkeypatch):
    calls = []
    outcomes = {ws.ECMWF_MIRRORS[0]: {"result": "partial", "unavailable": True, "error": "503", "run": "r"},
                ws.ECMWF_MIRRORS[1]: {"result": "no_complete_run"},
                ws.ECMWF_MIRRORS[2]: {"result": "stored", "run": "r"}}

    def fake(out, source, http, now, steps, clock, deadline, monotonic, root):
        calls.append(ws._ecmwf_active[0])
        return dict(outcomes[ws._ecmwf_active[0]])
    monkeypatch.setattr(ws, "_collect", fake)
    monkeypatch.setattr(ws, "choose_ecmwf_mirror", lambda http, now, steps: (ws.ECMWF_MIRRORS[0], []))
    res = ws.collect(tmp_path, "ecmwf", ws.Http(lambda u, h: (404, b"", {})), RUN, (0,))
    assert calls == list(ws.ECMWF_MIRRORS) and res["result"] == "stored" and res["mirror"] == ws.ECMWF_MIRRORS[2]
    # every alternative without a usable answer: the primary's partial evidence is what is reported
    outcomes[ws.ECMWF_MIRRORS[2]] = {"result": "partial", "unavailable": True, "error": "503"}
    outcomes[ws.ECMWF_MIRRORS[0]] = {"result": "partial", "unavailable": True, "error": "primary-503", "run": "r"}
    calls.clear()
    res = ws.collect(tmp_path, "ecmwf", ws.Http(lambda u, h: (404, b"", {})), RUN, (0,))
    assert calls == list(ws.ECMWF_MIRRORS) and res["mirror"] == ws.ECMWF_MIRRORS[0] and res["error"] == "primary-503"
    assert "unavailable" not in res and len(res["mirror_notes"]) == 3


def test_ecmwf_mirror_order_owner_28_12_google_primary():
    assert ws.ECMWF_MIRRORS == (ws.ECMWF_GCS, ws.ECMWF_AWS, "https://data.ecmwf.int/forecasts")
    assert ws.ECMWF_BASE == ws.ECMWF_GCS and ws.ecmwf_file(RUN, 0, "index").startswith(ws.ECMWF_GCS + "/")

"""Stage A, criterion A4: forced fallback (negative-path) acceptance scenarios, Issue #18.

Every scenario drives the REAL code path end to end, offline, with faults injected at the HTTP
transport (never by patching the code under test):

* A - public site, GSE live path: app.py (AppTest) -> SourceCache.poll -> http_policy.fetch, through
  503 / 429 + Retry-After / timeout / network error / HTML 200 / malformed XML / empty body, then
  recovery. Checks the visible state badge, the warning and technical code, that the last valid
  reading is kept with its own timestamp (never re-labelled as current, never synthesised), that
  Retry-After and backoff are honoured, and that recovery clears the warning.
* B - public site, Open-Meteo weather forecast: outage with no copy (Unavailable), outage with the
  collector's stored copy (shown as "collector copy" with model-run and retrieval time), an old
  stored copy (Stale, never Current), and recovery to the live run.
* C - independent NWP sources (ECMWF IFS), the 19.12.2026 "stale=true" case, with the mirror order of
  PR #87 (AWS -> Google Cloud -> data.ecmwf.int): AWS answering 503 SlowDown on every GRIB range is
  routed to the Google mirror and the run is stored from ONE mirror; AWS and Google both throttled ->
  data.ecmwf.int; every mirror throttled -> only partial progress, never usable, the previous complete
  run stays the newest, health.json marks ECMWF stale and the job alerts while GFS stays healthy;
  once a mirror recovers, the run completes and the alert clears.

Run with ``-s`` to print the scenario transcript used as acceptance evidence.
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from conftest import CLOCK, page_text

ROOT = Path(__file__).resolve().parents[2]
FIX = ROOT / "backend/tests/fixtures"
ACT = (FIX / "gse/real_act_15112026_0009.xml").read_bytes()
FORECAST_BODY = (FIX / "openmeteo/real_forecast_icon_global_3sites.json").read_bytes()
META = (FIX / "openmeteo/real_meta_dwd_icon_before.json").read_bytes()
APP = str(ROOT / "streamlit_cloud/app.py")
NAME = re.compile(r"_(\d{2})(\d{2})(\d{4})_(\d{2})(\d{2})\.XML$")


def log(*parts):
    print("[A4]", *parts)


class Faults:
    """One mutable transport per provider; ``mode`` is switched between page runs."""

    def __init__(self):
        self.gse, self.weather, self.calls, self.instances = "ok", "ok", [], []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        mode = self.gse if host == "admin.gse.com.ge" else self.weather
        self.calls.append((host, mode))
        if mode == "503":
            return httpx.Response(503, headers={"Retry-After": "120"}, content=b"SlowDown")
        if mode == "429":
            return httpx.Response(429, headers={"Retry-After": "1800"})
        if mode == "timeout":
            raise httpx.ReadTimeout("injected", request=request)
        if mode == "network":
            raise httpx.ConnectError("injected", request=request)
        if mode == "html":  # GSE's SPA answers unknown paths with HTML 200
            return httpx.Response(200, content=b"<html>app</html>", headers={"content-type": "text/html"})
        if mode == "malformed":
            ctype = "application/xml" if host == "admin.gse.com.ge" else "application/json"
            return httpx.Response(200, content=b"<GSE><BLOCKS>truncated", headers={"content-type": ctype})
        if mode == "empty":
            ctype = "application/xml" if host == "admin.gse.com.ge" else "application/json"
            return httpx.Response(200, content=b"", headers={"content-type": ctype})
        if host == "admin.gse.com.ge":
            d, m, y, hh, mm = NAME.search(request.url.path).groups()
            body = ACT.replace(b"15.11.2026 00:09:00", f"{d}.{m}.{y} {hh}:{mm}:00".encode())
            return httpx.Response(200, content=body, headers={"content-type": "application/xml"})
        if request.url.path.endswith("meta.json"):
            return httpx.Response(200, content=META, headers={"content-type": "application/json"})
        return httpx.Response(200, content=FORECAST_BODY, headers={"content-type": "application/json"})


@pytest.fixture
def faults():
    f = Faults()
    transport = httpx.MockTransport(f)

    def client(self):
        return httpx.Client(timeout=10, follow_redirects=False, transport=transport)

    import data

    init = data.SourceCache.__init__

    def record(self, *a, **k):
        init(self, *a, **k)
        f.instances.append(self)

    with patch("data.SourceCache.client", client), patch("data.SourceCache.__init__", record):
        yield f


def _cache(faults):
    """The app's own shared SourceCache instance (st.cache_resource), created in this test."""
    assert len(faults.instances) == 1, faults.instances
    return faults.instances[0]


# ------------------------------------------------------------------------- A: GSE live path, site

GSE_CODES = [("503", "server_error"), ("429", "rate_limited"), ("timeout", "timeout"),
             ("network", "network_error"), ("html", "unexpected_content"),
             ("malformed", "schema_drift"), ("empty", "schema_drift")]


@pytest.mark.parametrize("fault,code", GSE_CODES)
def test_a_gse_outage_keeps_last_reading_marks_it_stale_and_recovers(offline_history, faults, fault, code):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    at.sidebar.radio[0].set_value("English").run()
    assert not at.exception, at.exception
    text = page_text(at)
    assert "Current" in text and not at.warning
    cache = _cache(faults)
    first = max(cache.history)
    log(f"gse/{fault}: healthy t={CLOCK:%H:%M}Z newest label {first:%H:%M}Z badge=Current")

    kept = dict(cache.history[first])  # value, quality, source URL, SHA-256 and retrieval time

    def gse_requests():
        return sum(1 for host, _ in faults.calls if host == "admin.gse.com.ge")

    def run_at(t):
        offline_history.return_value = t
        at.run()
        assert not at.exception, at.exception

    # Only the injected clock and the transport change from here on: the scheduler's own deadlines
    # (cadence, backoff, Retry-After) are never written by the test.
    faults.gse = fault
    t1 = CLOCK + timedelta(minutes=4)
    n0 = gse_requests()
    run_at(t1)
    assert gse_requests() > n0  # the due poll was attempted and failed
    warnings = " ".join(w.value for w in at.warning)
    captions = " ".join(c.value for c in at.caption)
    assert "Georgian State Electrosystem" in warnings or "GSE" in warnings, warnings
    assert code in captions, captions
    assert cache.errors["gse"] == code and max(cache.history) == first  # last valid reading kept, nothing invented
    deadline = cache.next_due["gse"]
    delay = deadline - t1
    assert delay >= timedelta(minutes=3)  # never faster than the 180 s source cadence
    if fault == "429":
        assert delay >= timedelta(minutes=30)  # Retry-After: 1800 is a floor
    log(f"gse/{fault}: t={t1:%H:%M}Z error={code} next poll at {deadline:%H:%M:%S}Z "
        f"(+{delay.total_seconds():.0f} s), kept label {first:%H:%M}Z, warning shown")

    # Reruns before the deadline make no request at all; past the 10-minute freshness window the kept
    # reading is Stale, never Current. Checks run in clock order; the source keeps failing.
    n1 = gse_requests()
    t_stale = CLOCK + timedelta(minutes=14)
    for t in sorted({deadline - timedelta(seconds=1), t_stale}):
        run_at(t)
        if t < deadline:
            assert gse_requests() == n1, f"request sent at {t:%H:%M:%S}Z, before the retry deadline"
            log(f"gse/{fault}: rerun at {t:%H:%M:%S}Z (before deadline) -> 0 requests")
        if t == t_stale:
            text = page_text(at)
            assert "Stale" in text and "Current" not in text, text[:400]
            assert max(cache.history) == first and cache.history[first] == kept
            log(f"gse/{fault}: t={t:%H:%M}Z badge=Stale, latest shown {first:%H:%M}Z ({kept['value_mw']:.2f} MW, "
                f"{kept['quality']}, retrieved {kept['retrieved']:%H:%M}Z, unchanged), "
                f"requests since failure {gse_requests() - n1}")

    # Recovery: the provider is healthy again, but nothing is fetched before the scheduler's deadline.
    faults.gse = "ok"
    deadline = cache.next_due["gse"]
    n2 = gse_requests()
    run_at(deadline - timedelta(seconds=1))
    assert gse_requests() == n2 and cache.errors.get("gse") == code
    run_at(deadline)
    assert gse_requests() > n2
    assert "gse" not in cache.errors and cache.failures["gse"] == 0
    assert max(cache.history) > first and cache.history[first] == kept and not at.warning
    assert "Current" in page_text(at)
    log(f"gse/{fault}: provider healthy, rerun 1 s before {deadline:%H:%M:%S}Z -> 0 requests; at the deadline "
        f"-> recovered, newest label {max(cache.history):%H:%M}Z badge=Current, warning cleared")


def test_a_outage_without_any_reading_is_unavailable_not_zero(offline_history, faults):
    from streamlit.testing.v1 import AppTest

    faults.gse = "503"
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    at.sidebar.radio[0].set_value("English").run()
    assert not at.exception
    assert "Unavailable" in page_text(at)
    assert at.info and at.warning  # "no data yet" instead of a value, plus the source warning
    assert all("MW" not in i.value for i in at.info)
    log("gse/cold-start 503: badge=Unavailable, no MW value rendered")


# ----------------------------------------------------------------------- B: Open-Meteo, site

def _forecast_page(at):
    at.sidebar.radio[0].set_value("English").run()
    at.sidebar.radio[1].set_value("forecast").run()
    assert not at.exception, at.exception
    return page_text(at)


@pytest.mark.parametrize("fault", ["503", "429", "timeout", "malformed", "empty"])
def test_b_weather_outage_without_copy_is_unavailable(offline_history, faults, fault):
    from streamlit.testing.v1 import AppTest

    faults.weather = fault
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    text = _forecast_page(at)
    assert "Unavailable" in text
    assert any("Forecast currently unavailable" in i.value for i in at.info)
    assert any("Open-Meteo" in w.value for w in at.warning)
    log(f"weather/{fault}: no live run and no stored copy -> badge=Unavailable, warning shown")


def _stored_copy(run, retrieved):
    import data

    return data.forecast_packet(FORECAST_BODY, run, retrieved, "stored://forecast", "collector")


def test_b_weather_outage_falls_back_to_collector_copy_then_recovers(offline_history, faults):
    from streamlit.testing.v1 import AppTest
    import data
    from app.ingestion.openmeteo import parse_run_time

    live_run = parse_run_time(META)
    series = data.forecast_packet(FORECAST_BODY, live_run, live_run, "x", "x")["series"]
    first_valid = series[0].by_height[80][0].valid_at
    now = first_valid + timedelta(hours=2)
    offline_history.return_value = now
    stored = _stored_copy(live_run, live_run + timedelta(hours=1))
    faults.weather = "429"
    with patch("history.HistoryReader.weather", return_value=(stored, None)):
        at = AppTest.from_file(APP, default_timeout=30)
        at.run()
        text = _forecast_page(at)
    assert "collector copy" in text and "Unavailable" not in text, text[:600]
    assert not any("Open-Meteo" in w.value for w in at.warning)  # a dated stored copy is shown instead
    log(f"weather/429 with stored copy: shown as collector copy, run {live_run:%d.%m %H:%M}Z")

    # The same stored copy 13 h after its model run is Stale (never Current).
    later = live_run + timedelta(hours=13)
    offline_history.return_value = later
    with patch("history.HistoryReader.weather", return_value=(stored, None)):
        at.run()
    assert "Stale" in page_text(at) and "Current" not in page_text(at)
    log(f"weather/429 copy aged {(later - live_run).total_seconds() / 3600:.0f} h: badge=Stale")


def test_b_weather_recovery_replaces_failure_with_live_run(offline_history, faults):
    from streamlit.testing.v1 import AppTest
    import data
    from app.ingestion.openmeteo import parse_run_time

    live_run = parse_run_time(META)
    series = data.forecast_packet(FORECAST_BODY, live_run, live_run, "x", "x")["series"]
    now = series[0].by_height[80][0].valid_at + timedelta(hours=2)
    offline_history.return_value = now
    faults.weather = "503"
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    assert "Unavailable" in _forecast_page(at)
    cache = _cache(faults)
    faults.weather = "ok"
    deadline = cache.next_due["forecast"]
    assert deadline - now >= timedelta(minutes=15)  # the source cadence, not shortened by the failure
    weather_calls = sum(1 for host, _ in faults.calls if host != "admin.gse.com.ge")
    offline_history.return_value = deadline - timedelta(seconds=1)
    at.run()
    assert sum(1 for host, _ in faults.calls if host != "admin.gse.com.ge") == weather_calls
    assert cache.forecast is None and cache.errors["forecast"] == "server_error"
    offline_history.return_value = deadline  # clock only: the scheduler's deadline is not touched
    at.run()
    text = page_text(at)
    assert cache.forecast is not None and cache.forecast["origin"] == "live" and "forecast" not in cache.errors
    assert "Unavailable" not in text and not any("Open-Meteo" in w.value for w in at.warning)
    log(f"weather/503 -> recovery: live run {cache.forecast['run']:%d.%m %H:%M}Z, warning cleared")


def test_b_combined_gse_and_weather_outage_then_both_recover(offline_history, faults):
    """GSE and Open-Meteo fail at the same time: both are disclosed independently, GSE is
    Unavailable (cold start), weather is Unavailable, and each recovers only at its own deadline."""
    from streamlit.testing.v1 import AppTest
    import data
    from app.ingestion.openmeteo import parse_run_time

    live_run = parse_run_time(META)
    series = data.forecast_packet(FORECAST_BODY, live_run, live_run, "x", "x")["series"]
    t0 = series[0].by_height[80][0].valid_at + timedelta(hours=2, minutes=11)
    offline_history.return_value = t0
    faults.gse, faults.weather = "503", "429"
    at = AppTest.from_file(APP, default_timeout=30)
    at.run()
    text = _forecast_page(at)
    cache = _cache(faults)
    assert cache.errors["gse"] == "server_error" and cache.errors["forecast"] == "rate_limited"
    names = " ".join(w.value for w in at.warning)
    assert "Open-Meteo" in names and ("GSE" in names or "Georgian State Electrosystem" in names), names
    assert "Unavailable" in text
    log(f"combined: t={t0:%H:%M}Z gse=server_error, forecast=rate_limited, both warnings shown, weather=Unavailable")
    faults.gse, faults.weather = "ok", "ok"
    t1 = max(cache.next_due["gse"], cache.next_due["forecast"])
    offline_history.return_value = t1  # clock only
    at.run()
    assert not at.exception, at.exception
    assert "gse" not in cache.errors and "forecast" not in cache.errors and cache.history and cache.forecast
    assert not at.warning and "Unavailable" not in page_text(at)
    log(f"combined: t={t1:%H:%M}Z both deadlines passed -> GSE label {max(cache.history):%H:%M}Z and live run "
        f"{cache.forecast['run']:%d.%m %H:%M}Z, warnings cleared")


# ------------------------------------------------------ C: ECMWF stale=true (19.12.2026 case)

class MirrorSlowDown:
    """FakeS3 files of one run served under every ECMWF mirror. ``throttled`` mirrors answer the
    index and the 1-byte probe but 503 SlowDown to every GRIB data range (the 19.12.2026 pattern)."""

    def __init__(self, steps, run, throttled=()):
        from test_weather_sources import FakeS3

        self.s3, self.throttled, self.data_hits = FakeS3(steps, run=run), set(throttled), {}

    def get(self, url, headers):
        from forecasting import weather_sources as ws

        base = next(m for m in ws.ECMWF_MIRRORS if url.startswith(m + "/"))
        rng = headers.get("Range")
        if rng and url.endswith(".grib2") and rng != "bytes=0-0":
            self.data_hits[base] = self.data_hits.get(base, 0) + 1
            if base in self.throttled:
                return 503, b"<Error><Code>SlowDown</Code></Error>", {}
        return self.s3.get(ws.ECMWF_MIRRORS[0] + url[len(base):], headers)


def _evidence_mirrors(out, run):
    import gzip

    from forecasting import weather_sources as ws

    entry = next(e for e in json.loads((out / ws.ROOT / "ecmwf" / "manifest.json").read_text())["runs"]
                 if e["run"] == run.isoformat())
    log_ = json.loads(gzip.decompress((out / ws.ROOT / "ecmwf" / entry["evidence"]).read_bytes()))
    return entry["mirror"], {next(m for m in ws.ECMWF_MIRRORS if r["url"].startswith(m + "/")) for r in log_}


@pytest.mark.parametrize("n_throttled", [1, 2])
def test_c_ecmwf_slowdown_is_routed_to_the_next_mirror(tmp_path, n_throttled):
    from forecasting import run as frun
    from forecasting import weather_sources as ws
    from test_weather_sources import RUN

    steps = (0, 3, 6)
    now = RUN + timedelta(hours=8)
    srv = MirrorSlowDown(steps, RUN, ws.ECMWF_MIRRORS[:n_throttled])
    res = ws.collect(tmp_path, "ecmwf", ws.Http(srv.get, sleep=lambda s: None), now, steps, clock=lambda: now)
    used = ws.ECMWF_MIRRORS[n_throttled]
    assert res["result"] == "stored" and res["mirror"] == used
    mirror, seen = _evidence_mirrors(tmp_path, RUN)
    assert mirror == used and seen == {used}  # every stored byte from ONE mirror
    assert ws.ecmwf_file(RUN, 0, "index").startswith(ws.ECMWF_MIRRORS[0])  # routing reset after the call
    h = frun.source_health(tmp_path, [{"source": "ecmwf", "result": "stored"}], now)
    assert h["sources"]["ecmwf"]["stale"] is False and h["alert"] == []
    log(f"ecmwf/SlowDown on {n_throttled} mirror(s): run {RUN:%d.%m %H}Z stored from {used}, "
        f"data ranges tried {srv.data_hits}, stale=false, no alert")


def test_c_ecmwf_503_slowdown_marks_stale_alerts_and_recovers(tmp_path):
    from forecasting import run as frun
    from forecasting import weather_sources as ws
    from test_weather_sources import RUN, FakeS3

    steps = (0, 3, 6)
    # A complete run is stored while the provider is healthy.
    t0 = RUN + timedelta(hours=8)
    assert ws.collect(tmp_path, "ecmwf", ws.Http(FakeS3(steps).get, sleep=lambda s: None), t0, steps,
                      clock=lambda: t0)["result"] == "stored"
    # The next run is published, but every mirror answers 503 SlowDown to every GRIB data range.
    run2 = RUN + timedelta(hours=6)
    t1 = run2 + timedelta(hours=8)
    srv = MirrorSlowDown(steps, run2, ws.ECMWF_MIRRORS)
    with pytest.raises(ws.SourceError, match="no progress") as err:  # cmd_sources reports it as "failed"
        ws.collect(tmp_path, "ecmwf", ws.Http(srv.get, sleep=lambda s: None), t1, steps, clock=lambda: t1)
    assert all(f"{m}: unavailable" in str(err.value) for m in ws.ECMWF_MIRRORS)
    assert set(srv.data_hits) == set(ws.ECMWF_MIRRORS)  # every mirror was tried before giving up
    log(f"ecmwf/SlowDown on all mirrors: t={t1:%d.%m %H:%M}Z collect fails visibly (no progress), "
        f"all 3 mirrors named unavailable, data ranges tried {srv.data_hits}")
    assert [r.run_utc for r in ws.available_runs(tmp_path, "ecmwf")] == [RUN]  # nothing incomplete is usable
    log(f"ecmwf/SlowDown on all mirrors: newest usable run stays {RUN:%d.%m %H}Z")

    # 20 h after the last complete run: health says stale and the job alerts; GFS stays healthy.
    t2 = RUN + timedelta(hours=20)
    gfs_dir = tmp_path / ws.ROOT / "gfs"
    gfs_dir.mkdir(parents=True)
    (gfs_dir / "manifest.json").write_text(json.dumps({"runs": [{"run": (t2 - timedelta(hours=6)).isoformat()}]}))
    h = frun.source_health(tmp_path, [{"source": "gfs", "result": "unchanged"},
                                      {"source": "ecmwf", "result": "failed", "error": "all mirrors 503 SlowDown"}], t2)
    e, g = h["sources"]["ecmwf"], h["sources"]["gfs"]
    assert e["stale"] is True and e["newest_run"] == RUN.isoformat() and e["newest_run_age_h"] == 20.0
    assert e["consecutive_failures"] == 1 and "503" in e["last_error"]
    assert g["stale"] is False and h["alert"] == ["ecmwf: no stored run newer than 18 h"]
    log(f"ecmwf/SlowDown on all mirrors: t={t2:%d.%m %H:%M}Z health stale=true age={e['newest_run_age_h']} h, "
        f"alert={h['alert']}, gfs stale={g['stale']}")

    # Recovery: only the last mirror stops throttling; the run completes there and the alert clears.
    t3 = t2 + timedelta(hours=1)
    srv = MirrorSlowDown(steps, run2, ws.ECMWF_MIRRORS[:2])
    res = ws.collect(tmp_path, "ecmwf", ws.Http(srv.get, sleep=lambda s: None), t3, steps, clock=lambda: t3)
    assert res["result"] == "stored" and res["mirror"] == ws.ECMWF_MIRRORS[2]
    mirror, seen = _evidence_mirrors(tmp_path, run2)
    assert seen == {mirror}
    h = frun.source_health(tmp_path, [{"source": "gfs", "result": "unchanged"},
                                      {"source": "ecmwf", "result": "stored"}], t3)
    assert h["sources"]["ecmwf"]["stale"] is False and h["alert"] == []
    assert h["sources"]["ecmwf"]["consecutive_failures"] == 0
    assert [r.run_utc for r in ws.available_runs(tmp_path, "ecmwf")] == [RUN, run2]
    log(f"ecmwf/recovery: t={t3:%d.%m %H:%M}Z run {run2:%d.%m %H}Z stored from {mirror}, stale=false, alert cleared")

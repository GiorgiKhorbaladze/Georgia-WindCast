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
* C - independent NWP sources (ECMWF IFS on S3), the 19.12.2026 "stale=true" case: a newer run that
  answers 503 SlowDown on every GRIB range keeps only partial progress, is never usable, the
  previous complete run stays the newest one, health.json marks ECMWF stale and the job alerts
  while another source stays healthy; a later complete download clears the alert.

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

    # Fault injected 4 min later: the poll fails, the warning names the source and the code.
    faults.gse = fault
    t1 = CLOCK + timedelta(minutes=4)
    offline_history.return_value = t1
    at.run()
    assert not at.exception, at.exception
    warnings = " ".join(w.value for w in at.warning)
    captions = " ".join(c.value for c in at.caption)
    assert "Georgian State Electrosystem" in warnings or "GSE" in warnings, warnings
    assert code in captions, captions
    assert cache.errors["gse"] == code and max(cache.history) == first  # last valid reading kept, nothing invented
    delay = cache.next_due["gse"] - t1
    if fault == "429":
        assert delay >= timedelta(minutes=30)  # Retry-After: 1800 is a floor
    elif fault == "503":
        assert delay >= timedelta(minutes=3)  # never faster than the source cadence
    log(f"gse/{fault}: t={t1:%H:%M}Z error={code} next poll in {delay.total_seconds():.0f} s, "
        f"kept label {first:%H:%M}Z, warning shown")

    # Still failing after the 10-minute freshness window: the kept reading is Stale, not Current.
    t2 = CLOCK + timedelta(minutes=14)
    offline_history.return_value = t2
    cache.next_due["gse"] = t2  # the next scheduled poll is due now (Retry-After already elapsed)
    at.run()
    text = page_text(at)
    assert "Stale" in text and "Current" not in text, text[:400]
    assert max(cache.history) == first
    log(f"gse/{fault}: t={t2:%H:%M}Z still failing, badge=Stale, latest shown {first:%H:%M}Z")

    # Recovery: the next due poll succeeds, the warning disappears and the newest label is Current.
    faults.gse = "ok"
    t3 = CLOCK + timedelta(minutes=17)
    offline_history.return_value = t3
    cache.next_due["gse"] = t3
    at.run()
    assert not at.exception, at.exception
    assert "gse" not in cache.errors and cache.failures["gse"] == 0
    assert max(cache.history) > first and not at.warning
    assert "Current" in page_text(at)
    log(f"gse/{fault}: t={t3:%H:%M}Z recovered, newest label {max(cache.history):%H:%M}Z badge=Current, warning cleared")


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
    cache.next_due["forecast"] = now
    at.run()
    text = page_text(at)
    assert cache.forecast is not None and cache.forecast["origin"] == "live" and "forecast" not in cache.errors
    assert "Unavailable" not in text and not any("Open-Meteo" in w.value for w in at.warning)
    log(f"weather/503 -> recovery: live run {cache.forecast['run']:%d.%m %H:%M}Z, warning cleared")


# ------------------------------------------------------ C: ECMWF stale=true (19.12.2026 case)

def test_c_ecmwf_503_slowdown_marks_stale_alerts_and_recovers(tmp_path):
    from forecasting import run as frun
    from forecasting import weather_sources as ws
    from test_weather_sources import RUN, FakeS3, Throttled

    steps = (0, 3, 6)
    # A complete run is stored while the provider is healthy.
    t0 = RUN + timedelta(hours=8)
    assert ws.collect(tmp_path, "ecmwf", ws.Http(FakeS3(steps).get, sleep=lambda s: None), t0, steps,
                      clock=lambda: t0)["result"] == "stored"
    # The next run is published, but S3 answers 503 SlowDown to every GRIB range request.
    run2 = RUN + timedelta(hours=6)

    class Throttled2(Throttled):
        def __init__(self, ok):
            FakeS3.__init__(self, steps, run=run2)
            self.ok, self.ranges = ok, 0

    t1 = run2 + timedelta(hours=8)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(Throttled2(ok=5).get, sleep=lambda s: None), t1, steps,
                     clock=lambda: t1)
    assert res["result"] == "partial" and "503" in res["error"]
    assert [r.run_utc for r in ws.available_runs(tmp_path, "ecmwf")] == [RUN]  # partial run never usable
    log(f"ecmwf/503: run {run2:%d.%m %H}Z partial ({res['messages_kept']} messages kept), newest usable {RUN:%d.%m %H}Z")

    # 20 h after the last complete run: health says stale and the job alerts; GFS stays healthy.
    t2 = RUN + timedelta(hours=20)
    with pytest.raises(ws.SourceError, match="no progress"):
        ws.collect(tmp_path, "ecmwf", ws.Http(Throttled2(ok=0).get, sleep=lambda s: None), t2, steps,
                   clock=lambda: t2)
    gfs_dir = tmp_path / ws.ROOT / "gfs"
    gfs_dir.mkdir(parents=True)
    (gfs_dir / "manifest.json").write_text(json.dumps({"runs": [{"run": (t2 - timedelta(hours=6)).isoformat()}]}))
    h = frun.source_health(tmp_path, [{"source": "gfs", "result": "unchanged"},
                                      {"source": "ecmwf", "result": "failed", "error": "no progress (last: 503)"}], t2)
    e, g = h["sources"]["ecmwf"], h["sources"]["gfs"]
    assert e["stale"] is True and e["newest_run"] == RUN.isoformat() and e["newest_run_age_h"] == 20.0
    assert e["consecutive_failures"] == 1 and "503" in e["last_error"]
    assert g["stale"] is False and h["alert"] == ["ecmwf: no stored run newer than 18 h"]
    log(f"ecmwf/503: t={t2:%d.%m %H:%M}Z health stale=true age={e['newest_run_age_h']} h, "
        f"alert={h['alert']}, gfs stale={g['stale']}")

    # Recovery: the throttling ends, the run completes from the kept partial and the alert clears.
    t3 = t2 + timedelta(hours=1)
    res = ws.collect(tmp_path, "ecmwf", ws.Http(FakeS3(steps, run=run2).get, sleep=lambda s: None), t3, steps,
                     clock=lambda: t3)
    assert res["result"] == "stored"
    h = frun.source_health(tmp_path, [{"source": "gfs", "result": "unchanged"},
                                      {"source": "ecmwf", "result": "stored"}], t3)
    assert h["sources"]["ecmwf"]["stale"] is False and h["alert"] == []
    assert h["sources"]["ecmwf"]["consecutive_failures"] == 0
    assert [r.run_utc for r in ws.available_runs(tmp_path, "ecmwf")] == [RUN, run2]
    log(f"ecmwf/recovery: t={t3:%d.%m %H:%M}Z run {run2:%d.%m %H}Z stored, stale=false, alert cleared")

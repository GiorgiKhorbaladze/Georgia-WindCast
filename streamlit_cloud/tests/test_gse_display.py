"""Issue #74: GSE website display semantics, archive migration, shared live balance refresh.

Fixtures: authentic GSE files of 28.11.2026 (tests/fixtures/gse_display, hashes in SOURCES.md).
Synthetic variants below are TEST-ONLY edits of one authentic file, used to pin the formula in
directions not seen in the samples (all 11 samples have headline import 0).
"""

from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pandas as pd
import pytest

import balance_view
from app.ingestion.gse_parser import GseSchemaError, GseValueError
from balance import DISPLAY_SEMANTICS, decode_ties, gse_display, parse_balance
from collector import Collector
from data import LIVE_MAX_REQUESTS, SourceCache
from store import (BALANCE_COLUMNS, BALANCE_COLUMNS_V2, BalanceRecord, balance_day_path, balance_record,
                   merge_balance, parse_balance_csv, render_balance_csv)

HERE = Path(__file__).resolve().parent
FIX = HERE / "fixtures" / "gse_display"
X1957 = (FIX / "GSE_EXPORT_NEW_PERIOD_03M_28112026_1957.XML").read_bytes()
X2012 = (FIX / "GSE_EXPORT_NEW_PERIOD_03M_28112026_2012.XML").read_bytes()


# ---------------------------------------------------------------- authentic fixtures

def test_fixture_hashes_match_the_issue():
    assert hashlib.sha256(X1957).hexdigest() == "3203a7f9456c7e016f715e772c64d3d6c233a90869268ea753306c9a8f3df029"
    assert hashlib.sha256(X2012).hexdigest() == "2d022bb94bc77a513b1639adc9138c5f7f414a52eed6c29ca7d507ecac8b1cec"
    listed = (FIX / "SOURCES.md").read_text("utf-8")
    for f in sorted(FIX.glob("*.XML")):
        assert hashlib.sha256(f.read_bytes()).hexdigest() in listed, f.name


@pytest.mark.parametrize("payload,exp", [
    (X1957, dict(hydro=1572.774292, thermal=568.957031, wind=-0.06, solar=0.0, generation=2141.228760,
                 consumption=2162.848633, imports=43.179535, import_gse=0.0, export_gse=21.520815,
                 consumption_gse=2119.707945)),
    (X2012, dict(hydro=1653.105957, thermal=487.557495, wind=-0.056, solar=0.0, generation=2140.607422,
                 consumption=2161.004395, imports=42.600710, import_gse=0.0, export_gse=22.203852,
                 consumption_gse=2118.403570)),
], ids=["19:57", "20:12"])
def test_full_precision_regression(payload, exp):
    _, b = parse_balance(payload)
    for field, value in exp.items():
        assert getattr(b, field) == pytest.approx(value, abs=1e-6), field
    assert b.wind < 0  # negative wind kept, never clipped
    assert b.consumption == exp["consumption"]  # raw XML consumption preserved exactly


def test_2012_rounds_to_the_gse_screenshot_and_1957_to_the_windcast_screenshot():
    _, g = parse_balance(X2012)
    assert [round(v, 2) for v in (g.hydro, g.thermal, g.wind, g.generation, g.consumption_gse, g.import_gse, g.export_gse)] == \
        [1653.11, 487.56, -0.06, 2140.61, 2118.40, 0.00, 22.20]
    _, w = parse_balance(X1957)  # the old WindCast headline: raw consumption and line-based import
    assert [round(v, 2) for v in (w.hydro, w.thermal, w.generation, w.consumption, w.imports, w.exports)] == \
        [1572.77, 568.96, 2141.23, 2162.85, 43.18, 21.52]


def test_the_23_mw_line_is_nakaduli_and_java_keeps_bls():
    _, b = parse_balance(X2012)
    ties = {t.identifier: t for t in decode_ties(b.ties)}
    assert ties["Nakaduli"].mw == pytest.approx(23.300711) and ties["Salkhino"].mw == 0.0
    assert ties["Java"].quality == "BLS"  # raw code kept, meaning not interpreted


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_all_eleven_periods_match_the_gse_mapper_executed_in_node():
    out = subprocess.run([sys.executable, str(FIX / "compare.py")], capture_output=True, text=True, cwd=HERE.parent)
    assert out.returncode == 0, out.stdout + out.stderr
    assert out.stdout.count("max |diff|") == 11


# ---------------------------------------------------------------- synthetic (test-only) variants

def variant(az=None, am=None, ru=None, salk=None, java=None, naka=None, tr=None, extra=b"") -> bytes:
    body = X2012
    for b3, value in (("Azerbaij", az), ("Armenia", am), ("Russia", ru), ("Salkhino", salk), ("Java", java),
                      ("Nakaduli", naka), ("Turkey", tr)):
        if value is not None:
            body, n = re.subn(rf"(B3='{b3}' EL='P' IN='MvAvr03m' VALUE=')[^']*'".encode(),
                              rb"\g<1>" + f"{value:.6f}".encode() + b"'", body)
            assert n == 1
    if extra:
        body = body.replace(b"<BLOCK_AREA Name='TOTAL TURKEY TIE LINES", extra + b"<BLOCK_AREA Name='TOTAL TURKEY TIE LINES", 1)
    return body


def display(**kw):
    _, b = parse_balance(variant(**kw))
    return round(b.import_gse, 6), round(b.export_gse, 6), b


def test_nonzero_russia_subtotal_plus_lines():
    # R = 50 + 0 + 19.3 + 23.3 = 92.6; import operand R - (S + J + N) = 50: genuine Russia import kept
    imp, exp, b = display(ru=50.0, java=19.3, naka=23.3, salk=0.0, az=-10.0)
    assert (imp, exp) == (50.0, 10.0)
    assert b.consumption_gse == pytest.approx(b.generation + 50.0 - 10.0)


def test_legitimate_main_russia_import_is_not_zeroed():
    imp, exp, _ = display(ru=120.0, java=0.0, naka=0.0, salk=0.0, az=0.0)
    assert (imp, exp) == (120.0, 0.0)


@pytest.mark.parametrize("line", ["salk", "java", "naka"])
def test_each_named_line_alone_is_excluded_from_import(line):
    kw = dict(ru=0.0, salk=0.0, java=0.0, naka=0.0, az=0.0)
    kw[line] = 35.0
    assert display(**kw)[:2] == (0.0, 0.0)


def test_export_asymmetry_uses_unadjusted_russia():
    # Nakaduli -30: R = -30; import operand R - N = 0 -> no import; export uses UNADJUSTED R -> 30.
    assert display(ru=0.0, salk=0.0, java=0.0, naka=-30.0, az=0.0)[:2] == (0.0, 30.0)
    # Mixed: Java +19.3 imports, Nakaduli -40 exports; R = -20.7 -> export 20.7, import max(-20.7+20.7, 0) = 0
    assert display(ru=0.0, salk=0.0, java=19.3, naka=-40.0, az=0.0)[:2] == (0.0, 20.7)
    # Mixed with a positive subtotal: R = 10 + 19.3 - 40 = -10.7 -> import max(10, 0) = 10 AND export 10.7
    assert display(ru=10.0, salk=0.0, java=19.3, naka=-40.0, az=0.0)[:2] == (10.0, 10.7)


def test_positive_and_negative_country_blocks():
    assert display(az=25.0, am=-5.0, tr=-100.0, ru=0.0, salk=0.0, java=0.0, naka=0.0)[:2] == (25.0, 105.0)


def test_formula_on_rows_directly_matches_parser():
    _, b = parse_balance(variant(az=-3.0, ru=7.0, java=1.0, naka=2.0, salk=-4.0, tr=5.0))
    assert gse_display(decode_ties(b.ties)) == (b.import_gse, b.export_gse)


@pytest.mark.parametrize("mutate,error", [
    (lambda x: x.replace(b"<BLOCK_AREA Name='TOTAL ARMENIA TIE LINES", b"<BLOCK_AREA Name='TOTAL ARMENIA XX", 1), GseSchemaError),
    (lambda x: x.replace(b"<TA B1='AllGeorg' B2='Intercha' B3='Java'",
                         b"<TA B1='AllGeorg' B2='Intercha' B3='Java' EL='P' IN='MvAvr03m' VALUE='1' QUALITY='ACT'/>"
                         b"<TA B1='AllGeorg' B2='Intercha' B3='Java'", 1), GseSchemaError),  # duplicate line
    (lambda x: x.replace(b"B2='Intercha' B3='Salkhino'", b"B2='Somethin' B3='Salkhino'", 1), GseSchemaError),  # unknown kind
    (lambda x: x.replace(b"B2='IntchSum' B3='Russia'", b"B2='Intercha' B3='Russia'", 1), GseSchemaError),  # no subtotal
    (lambda x: x.replace(b"VALUE='23.300711'", b"VALUE='abc'", 1), GseValueError),
    (lambda x: x.replace(b"VALUE='23.300711'", b"VALUE='nan'", 1), GseValueError),
], ids=["absent-block", "duplicate-line", "unexpected-kind", "missing-subtotal", "non-numeric", "nan"])
def test_unexpected_tie_structure_fails_explicitly(mutate, error):
    with pytest.raises(error):
        parse_balance(mutate(X2012))


def test_duplicate_tie_block_fails():
    block = re.search(rb"<BLOCK_AREA Name='TOTAL TURKEY TIE LINES.*?</BLOCK_AREA>\n", X2012, re.S).group(0)
    with pytest.raises(GseSchemaError):
        parse_balance(X2012.replace(block, block + block, 1))


# ---------------------------------------------------------------- store v3 and migration

def rec_from(payload, retrieved=None):
    label, b = parse_balance(payload)
    return balance_record(label, b, retrieved or label + timedelta(seconds=40), hashlib.sha256(payload).hexdigest())


def test_v3_round_trip_keeps_raw_and_display_separately():
    r = rec_from(X2012)
    text = render_balance_csv([r])
    assert text.splitlines()[0].split(",") == list(BALANCE_COLUMNS)
    back, = parse_balance_csv(text)
    assert back == r
    assert back.consumption_mw == pytest.approx(2161.004395) and back.consumption_gse_mw == pytest.approx(2118.40357)
    assert back.display_semantics == DISPLAY_SEMANTICS and back.import_lines_mw == pytest.approx(42.60071)
    assert render_balance_csv(parse_balance_csv(text)) == text  # idempotent


def test_v2_rows_are_read_as_legacy_never_as_gse_display():
    r = rec_from(X1957)
    v2 = ",".join(BALANCE_COLUMNS_V2) + "\n" + ",".join([
        r.period_label_utc.isoformat(), r.period_label_local, "1572.774292", "568.957031", "-0.06", "0.0",
        "2141.22876", "2162.848633", "43.179535", "21.520815", r.quality, r.retrieved_at_utc.isoformat(),
        r.payload_sha256, "gse-balance-03m/2"]) + "\n"
    old, = parse_balance_csv(v2)
    assert not old.has_display and old.import_mw is None and old.consumption_gse_mw is None
    assert old.import_lines_mw == pytest.approx(43.179535)  # preserved, labelled line-based
    re_read, = parse_balance_csv(render_balance_csv([old]))
    assert re_read == old  # legacy row survives the v3 rewrite unchanged


def test_merge_is_idempotent_and_upgrades_legacy_from_genuine_payload():
    new = rec_from(X1957)
    legacy = replace(new, parser_version="gse-balance-03m/2", import_mw=None, export_mw=None,
                     consumption_gse_mw=None, display_semantics="", ties="")
    merged, changed = merge_balance([legacy], new)
    assert changed and merged == [new]
    again, changed2 = merge_balance(merged, new)
    assert not changed2 and again == merged


def test_v3_display_columns_without_semantics_flag_are_rejected():
    r = rec_from(X2012)
    text = render_balance_csv([replace(r, consumption_gse_mw=None)])
    with pytest.raises(Exception):
        parse_balance_csv(text)


class Gse:
    """Serves the 20:12 file relabelled to each requested period; listed periods 404."""
    NAME = re.compile(r"_(\d\d)(\d\d)(\d{4})_(\d\d)(\d\d)\.XML$")

    def __init__(self, missing=()):
        self.missing, self.requests = set(missing), []

    def handler(self, request):
        name = request.url.path.rsplit("/", 1)[-1]
        self.requests.append(name)
        dd, mm, yyyy, hh, mi = self.NAME.search(name).groups()
        if f"{hh}:{mi}" in self.missing:
            return httpx.Response(404, headers={"content-type": "text/html"})
        body = X2012.replace(b"Time='28.11.2026 20:12:00'", f"Time='{dd}.{mm}.{yyyy} {hh}:{mi}:00'".encode(), 1)
        return httpx.Response(200, content=body, headers={"content-type": "text/xml"})

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def test_collector_migrates_legacy_rows_idempotently_and_labels_unrecoverable_ones(tmp_path):
    now = datetime(2026, 11, 28, 16, 20, 5, tzinfo=UTC)  # newest due label 16:18 UTC = 20:18 Tbilisi
    gse = Gse(missing={"20:15"})  # 20:15 Tbilisi: source file no longer available
    Collector(tmp_path, gse.client, lookback_hours=0.2, deep_per_run=0).run(now)
    path = tmp_path / balance_day_path(now.date())
    rows = parse_balance_csv(path.read_text("utf-8"))
    assert rows and all(r.has_display for r in rows)
    # Downgrade the stored rows to legacy (as stored by parser /2) and add an unrecoverable legacy row.
    lost = replace(rows[-1], period_label_utc=datetime(2026, 11, 28, 16, 15, tzinfo=UTC), period_label_local="28.11.2026 20:15:00")
    legacy = [replace(r, parser_version="gse-balance-03m/2", import_mw=None, export_mw=None,
                      consumption_gse_mw=None, display_semantics="", ties="") for r in [*rows, lost]]
    path.write_text(render_balance_csv(legacy), "utf-8")
    Collector(tmp_path, gse.client, lookback_hours=0.2, deep_per_run=0).run(now + timedelta(seconds=30))
    after = {r.period_label_utc: r for r in parse_balance_csv(path.read_text("utf-8"))}
    for r in rows:
        assert after[r.period_label_utc].has_display  # recovered from the genuine payload
        assert after[r.period_label_utc].import_lines_mw == r.import_lines_mw
    kept = after[lost.period_label_utc]
    assert not kept.has_display and kept.import_lines_mw == lost.import_lines_mw  # labelled legacy, no fixed subtraction
    snapshot = path.read_text("utf-8")
    Collector(tmp_path, gse.client, lookback_hours=0.2, deep_per_run=0).run(now + timedelta(seconds=60))
    assert path.read_text("utf-8") == snapshot  # idempotent


# ---------------------------------------------------------------- projection

def test_projection_never_blends_legacy_with_gse_display():
    new = rec_from(X2012)
    old = replace(rec_from(X1957), parser_version="gse-balance-03m/2", import_mw=None, export_mw=None,
                  consumption_gse_mw=None, display_semantics="", ties="")
    df = balance_view.frame([old, new])
    assert list(df["semantics"]) == ["legacy", DISPLAY_SEMANTICS]
    assert pd.isna(df["consumption"].iloc[0]) and pd.isna(df["imp"].iloc[0]) and pd.isna(df["exp"].iloc[0])
    assert df["consumption_xml"].iloc[0] == pytest.approx(2162.848633)  # raw kept
    assert df["consumption"].iloc[1] == pytest.approx(2118.40357) and df["exp"].iloc[1] == pytest.approx(22.203852)
    # residual is against RAW consumption (never zero by construction): generation + line net - XML consumption
    assert df["residual_raw"].iloc[1] == pytest.approx(2140.607422 + (42.60071 - 22.203852) - 2161.004395)
    out = balance_view.csv_frame(df)
    for col in ("consumption_gse_display_mw", "consumption_xml_mw", "import_gse_display_mw", "export_gse_display_mw",
                "import_lines_mw", "display_semantics", "payload_sha256", "parser_version", "retrieved_at_utc"):
        assert col in out.columns


def test_merge_live_by_exact_label_archive_authoritative():
    a = rec_from(X2012)
    live_same = replace(a, retrieved_at_utc=a.retrieved_at_utc + timedelta(minutes=5), payload_sha256="other")
    live_new = replace(a, period_label_utc=a.period_label_utc + timedelta(minutes=3))
    merged = balance_view.merge_live([a], [live_same, live_new])
    assert [(r.payload_sha256, o) for r, o in merged] == [(a.payload_sha256, "archive"), (live_new.payload_sha256, "live")]
    legacy = replace(a, import_mw=None, export_mw=None, consumption_gse_mw=None, display_semantics="")
    (r, origin), = balance_view.merge_live([legacy], [a])
    assert origin == "live" and r.has_display  # legacy archive row superseded by a genuine live payload


def test_source_state_uses_source_label_not_refresh_time():
    a = rec_from(X2012)  # label 16:12 UTC
    df = balance_view.frame([a])
    label = a.period_label_utc
    assert balance_view.source_state(df, label + timedelta(minutes=4))["state"] == "recent"
    late = balance_view.source_state(df, label + timedelta(minutes=11))
    assert late["state"] == "stale" and late["age"] == pd.Timedelta(minutes=11)
    assert balance_view.source_state(df, label + timedelta(minutes=4), refresh_failed=True)["state"] == "unconfirmed"
    assert balance_view.source_state(df, label - timedelta(minutes=2))["state"] == "unconfirmed"  # future label
    assert balance_view.source_state(df.iloc[0:0], label)["state"] == "unavailable"


def test_local_midnight_label_is_previous_utc_day():
    body = X2012.replace(b"Time='28.11.2026 20:12:00'", b"Time='29.11.2026 00:00:00'", 1)
    label, b = parse_balance(body)
    assert label == datetime(2026, 11, 28, 20, 0, tzinfo=UTC) and b.period_label_local == "29.11.2026 00:00:00"


# ---------------------------------------------------------------- shared live refresh

LIVE_NOW = datetime(2026, 11, 28, 16, 13, 30, tzinfo=UTC)  # due label 16:12 UTC = 20:12 Tbilisi


def live_transport(counter, status=200):
    def handler(request):
        counter.append(request.url)
        if request.url.host != "admin.gse.com.ge":
            raise AssertionError("map refresh must not request weather")
        if status != 200:
            return httpx.Response(status, headers={"Retry-After": "1800"})
        name = request.url.path.rsplit("/", 1)[-1]
        if name == "GSE_EXPORT_NEW_PERIOD_03M_28112026_2012.XML":
            return httpx.Response(200, content=X2012, headers={"content-type": "text/xml"})
        return httpx.Response(404, headers={"content-type": "text/html"})
    return httpx.MockTransport(handler)


def test_live_balance_comes_from_the_same_payload_as_live_wind():
    seen = []
    cache = SourceCache(live_transport(seen))
    out = cache.live_gse(LIVE_NOW)
    rec, = out["balance"]
    assert rec.period_label_utc == datetime(2026, 11, 28, 16, 12, tzinfo=UTC)
    assert rec.payload_sha256 == hashlib.sha256(X2012).hexdigest() == cache.history[rec.period_label_utc]["sha256"]
    assert rec.consumption_gse_mw == pytest.approx(2118.40357) and rec.retrieved_at_utc == LIVE_NOW
    assert len(seen) <= LIVE_MAX_REQUESTS


def test_live_refresh_is_shared_bounded_and_backs_off():
    seen = []
    cache = SourceCache(live_transport(seen))
    cache.live_gse(LIVE_NOW)
    n = len(seen)
    for user in range(5):  # other sessions within the 180 s cadence: no new requests, no duplicates
        out = cache.live_gse(LIVE_NOW + timedelta(seconds=10 * user))
        assert len(out["balance"]) == 1
    assert len(seen) == n
    cache.transport = live_transport(seen, status=429)
    out = cache.live_gse(LIVE_NOW + timedelta(minutes=3))
    assert out["errors"]["gse"] and len(out["balance"]) == 1  # old row kept, never made fresh
    assert cache.next_due["gse"] >= LIVE_NOW + timedelta(minutes=33)  # Retry-After respected


def test_late_publication_is_picked_up_on_a_later_poll():
    state = {"published": False}
    seen = []

    def handler(request):
        seen.append(request.url)
        name = request.url.path.rsplit("/", 1)[-1]
        if state["published"] and name == "GSE_EXPORT_NEW_PERIOD_03M_28112026_2012.XML":
            return httpx.Response(200, content=X2012, headers={"content-type": "text/xml"})
        return httpx.Response(404, headers={"content-type": "text/html"})

    cache = SourceCache(httpx.MockTransport(handler))
    assert cache.live_gse(LIVE_NOW)["balance"] == []
    state["published"] = True
    assert len(cache.live_gse(LIVE_NOW + timedelta(minutes=3, seconds=5))["balance"]) == 1

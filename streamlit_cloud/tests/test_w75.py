"""QA W75-1/2/3 acceptance (PR #75 review): common interval bounds for archive + live rows,
unavailable (not zero) totals for all-legacy ranges, and a recoverable mixed-version CSV archive."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pandas as pd
import pytest

import balance_view
from balance import DISPLAY_SEMANTICS
from store import (BALANCE_COLUMNS_V1, BALANCE_COLUMNS_V2, BalanceRecord, parse_balance_csv,
                   render_balance_csv)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


def rec(label, display=True, imp=10.0, exp=0.0):
    extra = dict(import_mw=imp, export_mw=exp, consumption_gse_mw=2010.0, display_semantics=DISPLAY_SEMANTICS) \
        if display else dict(import_lines_mw=imp, export_lines_mw=exp)
    return BalanceRecord(label, "x", 1500.0, 300.0, 200.0, 0.0, 2000.0, 2050.0, "hydro:SUB", label, "h", "p", **extra)


# ---------------------------------------------------------------- W75-1

def test_w75_1_live_cache_rows_outside_the_selected_interval_are_excluded():
    recent, old = NOW - timedelta(minutes=3), NOW - timedelta(hours=36)
    archive = [rec(recent)]
    live = [rec(recent), rec(old), rec(NOW + timedelta(minutes=3))]  # 48 h cache + a future label
    day = balance_view.merge_live(archive, live, NOW - timedelta(hours=24), NOW)
    assert [r.period_label_utc for r, _ in day] == [recent]
    two_days = balance_view.merge_live(archive, live, NOW - timedelta(hours=48), NOW)
    assert [r.period_label_utc for r, _ in two_days] == [old, recent]  # a 48 h view keeps it


def test_w75_1_boundaries_are_inclusive_and_archive_stays_authoritative():
    start = NOW - timedelta(hours=24)
    at_start, at_end = rec(start), rec(NOW)
    live_dup = replace(at_end, payload_sha256="live")
    out = balance_view.merge_live([at_start, at_end], [live_dup, rec(start - timedelta(minutes=3))], start, NOW)
    assert [(r.period_label_utc, o) for r, o in out] == [(start, "archive"), (NOW, "archive")]


def test_w75_1_balance_page_and_map_use_the_requested_interval():
    import test_pages
    from test_pages import run
    old = rec(test_pages.NOW - timedelta(hours=36))
    recent = rec(test_pages.NOW - timedelta(minutes=3))
    live = dict(balance=[old, recent], errors={}, checked={})
    with patch("history.HistoryReader.balance", side_effect=lambda s, e, n: []), patch("system_snapshot.MAP") as mount:
        run("system_map", "en", live=live)
    labels = [p["time"] for p in mount.call_args.kwargs["periods"]]
    assert labels == [int(recent.period_label_utc.timestamp())]  # 24 h map: the 36 h cache row is excluded
    import importlib.util
    spec = importlib.util.spec_from_file_location("streamlit_app_w75", Path(__file__).resolve().parents[1] / "app.py")
    app = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(app)  # main() runs only under __main__
    reader = type("R", (), {"balance": lambda self, s, e, n: []})()
    rows = app.balance_rows(reader, {"balance": [old, recent]}, test_pages.NOW - timedelta(hours=24), test_pages.NOW)
    assert [r.period_label_utc for r, _ in rows] == [recent.period_label_utc]  # balance page, totals and CSV frame
    rows48 = app.balance_rows(reader, {"balance": [old, recent]}, test_pages.NOW - timedelta(hours=48), test_pages.NOW)
    assert len(rows48) == 2


# ---------------------------------------------------------------- W75-2

def _totals(rows):
    """The balance page's aggregate expressions (app.balance_page)."""
    df = balance_view.frame(rows)
    current = balance_view.is_current(df)
    cons = df.loc[current, "consumption"].sum(min_count=1)
    imp, exp = df["imp"].sum(min_count=1), df["exp"].sum(min_count=1)
    return cons, imp, exp


def test_w75_2_all_legacy_totals_are_unavailable_not_zero():
    rows = [rec(NOW - timedelta(minutes=3 * k), display=False) for k in range(1, 3)]
    assert all(pd.isna(x) for x in _totals(rows))


def test_w75_2_a_real_zero_flow_stays_zero_and_mixed_sums_current_only():
    zero = [rec(NOW - timedelta(minutes=3), imp=0.0, exp=0.0)]
    cons, imp, exp = _totals(zero)
    assert imp == 0.0 and exp == 0.0 and cons == pytest.approx(2010.0)
    mixed = [rec(NOW - timedelta(minutes=3), imp=5.0), rec(NOW - timedelta(minutes=6), display=False, imp=99.0)]
    cons, imp, exp = _totals(mixed)
    assert imp == 5.0 and cons == pytest.approx(2010.0)  # legacy line-based 99 MW never enters the display sum


@pytest.mark.parametrize("lang", ["ka", "en"])
def test_w75_2_all_legacy_page_shows_unavailable_totals(lang):
    import re

    import test_pages
    from conftest import page_text
    from i18n import tr
    from test_pages import run
    rows = [rec(test_pages.NOW - timedelta(minutes=3 * k), display=False) for k in range(1, 30)]
    with patch("history.HistoryReader.balance", side_effect=lambda s, e, n: [r for r in rows if s <= r.period_label_utc <= e]):
        at = run("balance", lang)
    html = " ".join(m.value for m in at.markdown)
    value = lambda label: re.search(  # noqa: E731
        r'wc-label">' + re.escape(label) + r'</div><div class="wc-value">([^<]*)<small>MWh', html).group(1)
    assert value(tr("consumption", lang)) == "-" and value(tr("src_import", lang)) == "-"
    assert value(tr("generation", lang)) != "-"  # generation is measured for legacy periods too
    assert ("ჯერ არ არის დამუშავებული" if lang == "ka" else "not yet been reprocessed") in page_text(at)


# ---------------------------------------------------------------- W75-3

def _v1(rows):
    return "\n".join([",".join(BALANCE_COLUMNS_V1)] + [",".join([
        r.period_label_utc.isoformat(), r.period_label_local,
        *(repr(x) for x in (r.hydro_mw, r.thermal_mw, r.wind_mw, r.solar_mw, r.generation_mw, r.consumption_mw)),
        r.quality, r.retrieved_at_utc.isoformat(), r.payload_sha256, "gse-balance-03m/1"]) for r in rows]) + "\n"


def _v2(rows):
    return "\n".join([",".join(BALANCE_COLUMNS_V2)] + [",".join([
        r.period_label_utc.isoformat(), r.period_label_local,
        *(repr(x) for x in (r.hydro_mw, r.thermal_mw, r.wind_mw, r.solar_mw, r.generation_mw, r.consumption_mw)),
        repr(r.import_lines_mw), repr(r.export_lines_mw),
        r.quality, r.retrieved_at_utc.isoformat(), r.payload_sha256, "gse-balance-03m/2"]) for r in rows]) + "\n"


def test_w75_3_mixed_archive_migrate_fail_and_recover_without_loss(tmp_path):
    """Rehearsal: a v1 day, a v2 day and a v3 day; one day migrated and later observations added; an
    update fails mid-write; history stays readable and collection continues without losing the later
    records or relabelling line-based flows as display values."""
    from collector import Collector
    day1, day2, day3 = (datetime(2026, 11, d, 10, tzinfo=UTC) for d in (10, 11, 12))
    paths = {d: tmp_path / f"balance/2026/11/{d.date().isoformat()}.csv" for d in (day1, day2, day3)}
    for p in paths.values():
        p.parent.mkdir(parents=True, exist_ok=True)
    paths[day1].write_text(_v1([rec(day1, display=False, imp=None, exp=None)]))
    paths[day2].write_text(_v2([rec(day2, display=False, imp=43.2, exp=21.5)]))
    paths[day3].write_text(render_balance_csv([rec(day3)]))
    # migrate day 2: a genuine re-fetch replaces the legacy row; a later observation is added
    migrated = replace(rec(day2), parser_version="gse-balance-03m/3", import_lines_mw=43.2, export_lines_mw=21.5)
    later = rec(day2 + timedelta(minutes=3))
    paths[day2].write_text(render_balance_csv([migrated, later]))
    before = paths[day2].read_text()
    # a failed update: the writer dies before the replace; the previous complete file must survive
    with patch("os.replace", side_effect=OSError("disk full")), pytest.raises(OSError):
        Collector._write(paths[day2], render_balance_csv([migrated]))  # would drop `later` if it were applied
    assert paths[day2].read_text() == before and not list(paths[day2].parent.glob("*.tmp"))
    # recovery: the current reader (which any rollback build must keep) reads every version
    all_rows = {p: parse_balance_csv(p.read_text()) for p in paths.values()}
    assert [len(v) for v in all_rows.values()] == [1, 2, 1]
    v2_row = all_rows[paths[day2]][0]
    assert v2_row.has_display and v2_row.import_lines_mw == 43.2  # line-based value kept, labelled as lines
    legacy = parse_balance_csv(_v2([rec(day2, display=False, imp=43.2, exp=21.5)]))[0]
    assert not legacy.has_display and legacy.import_mw is None and legacy.import_lines_mw == 43.2
    # collection continues: a new observation is merged and written atomically, nothing is lost
    from store import merge_balance
    newer = rec(day2 + timedelta(minutes=6))
    merged, changed = merge_balance(all_rows[paths[day2]], newer)
    Collector._write(paths[day2], render_balance_csv(merged))
    assert changed and [r.period_label_utc for r in parse_balance_csv(paths[day2].read_text())] == \
        [day2, day2 + timedelta(minutes=3), day2 + timedelta(minutes=6)]


def test_w75_3_recovery_procedure_is_documented():
    doc = (Path(__file__).resolve().parents[2] / "docs/sources/balance-semantics.md").read_text(encoding="utf-8")
    assert "Recovery and rollback" in doc and "v1, v2 and v3" in doc


# ---------------------------------------------------------------- W75-3 rollback rehearsal

ROOT = Path(__file__).resolve().parents[2]
PRE75 = Path(__file__).resolve().parent / "fixtures" / "rollback_pre75"
ACT_XML = ROOT / "backend/tests/fixtures/gse/real_act_15112026_0009.xml"
RB_NOW = datetime(2026, 11, 14, 20, 20, tzinfo=UTC)

DRIVER = r"""
import json, re, sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
root, data, now, mode = Path(sys.argv[1]), Path(sys.argv[2]), datetime.fromisoformat(sys.argv[3]), sys.argv[4]
revise = sys.argv[6] if len(sys.argv) > 6 else ""  # local "HH:MM" whose file GSE revised (wind value)
sys.path.insert(0, str(root / "streamlit_cloud"))
import httpx
import collector
act = Path(sys.argv[5]).read_bytes()
NAME = re.compile(r"_(\d\d)(\d\d)(\d{4})_(\d\d)(\d\d)\.XML$")
def handler(request):
    dd, mm, yyyy, hh, mi = NAME.search(request.url.path.rsplit("/", 1)[-1]).groups()
    body = act.replace(b"Time='15.11.2026 00:09:00'", f"Time='{dd}.{mm}.{yyyy} {hh}:{mi}:00'".encode(), 1)
    if revise == f"{hh}:{mi}":
        body = body.replace(b"VALUE='73.599297'", b"VALUE='70.100000'", 1)
    return httpx.Response(200, content=body, headers={"content-type": "text/xml"})
client = lambda: httpx.Client(transport=httpx.MockTransport(handler))
c = collector.Collector(data, client, lookback_hours=1, deep_per_run=0)
real = Path.write_text
def flaky(self, text, *a, **k):
    if "balance" in str(self):
        raise OSError("injected failure before the write")
    return real(self, text, *a, **k)
out = {}
try:
    if mode == "fail":
        with patch.object(Path, "write_text", flaky):
            c.run(now)
    else:
        report, code = c.run(now)
        out.update(balance_stored=report.balance_stored, balance_errors=report.balance_errors)
except OSError as exc:
    out["failed"] = str(exc)
if mode == "project":  # the retained presentation path, loaded INSIDE the rollback build
    import importlib.util
    import balance, balance_view, store, system_snapshot
    spec = importlib.util.spec_from_file_location("rollback_app", root / "streamlit_cloud" / "app.py")
    app = importlib.util.module_from_spec(spec); spec.loader.exec_module(app)
    rows = [r for p in sorted((data / "balance").rglob("*.csv")) for r in store.parse_balance_csv(p.read_text())]
    frame = app.balance_frame(rows)
    csv = balance_view.csv_frame(frame)
    csv["period_label_utc"] = csv["period_label_utc"].map(lambda t: t.isoformat())
    csv["retrieved_at_utc"] = csv["retrieved_at_utc"].map(lambda t: t.isoformat())
    out["modules"] = {m.__name__: m.__file__ for m in (collector, balance, balance_view, store, system_snapshot, app)}
    out["projection"] = json.loads(csv.to_json(orient="records"))
    end = max(r.period_label_utc for r in rows)
    out["map_periods"] = len(system_snapshot.period_payload(rows, end, False))
print(json.dumps(out))
"""


def _payload(label_utc):
    local = (label_utc + timedelta(hours=4)).strftime("%d.%m.%Y %H:%M:00")
    return ACT_XML.read_bytes().replace(b"Time='15.11.2026 00:09:00'", f"Time='{local}'".encode(), 1)


def _rollback_tree(tmp_path):
    """The documented rollback build: this revision's streamlit_cloud with ONLY collector.py reverted
    to the exact pre-#75 version (fed7221); parser, store and presentation stay current."""
    import shutil
    tree = tmp_path / "rollback"
    (tree).mkdir()
    (tree / "backend").symlink_to(ROOT / "backend")
    shutil.copytree(ROOT / "streamlit_cloud", tree / "streamlit_cloud",
                    ignore=shutil.ignore_patterns("tests", "__pycache__", ".streamlit", "*.pyc"))
    (tree / "streamlit_cloud/collector.py").write_bytes((PRE75 / "collector.py.txt").read_bytes())
    return tree


def _run(tree, data, now, fail=False, revise="", project=False):
    import json as _json
    import os
    import subprocess
    import sys
    mode = "fail" if fail else ("project" if project else "ok")
    env = {**os.environ, "PYTHONPATH": ""}  # nothing from the forward build leaks into the rollback build
    out = subprocess.run([sys.executable, "-c", DRIVER, str(tree), str(data), now.isoformat(), mode, str(ACT_XML),
                          revise], capture_output=True, text=True, timeout=300, cwd=tree, env=env)
    assert out.returncode == 0, out.stderr[-2000:]
    return _json.loads(out.stdout.strip().splitlines()[-1])


def test_w75_3_fixtures_are_exact_pre75_copies():
    import hashlib
    assert hashlib.sha256((PRE75 / "collector.py.txt").read_bytes()).hexdigest() == \
        "8c3bc3972f165b2b9666cd2a80da5089e8facacbe511e4b7b2bf45ae6a90154c"


def test_w75_3_rollback_build_keeps_collecting_without_loss_and_forward_build_recovers(tmp_path):
    import hashlib
    from balance import parse_balance
    from store import balance_record
    data = tmp_path / "data"
    bdir = data / "balance/2026/11"
    bdir.mkdir(parents=True)
    # mixed archive: a v1 day, a v2 day, and a migrated v3 day with a later observation
    d12, d13 = datetime(2026, 11, 12, 10, tzinfo=UTC), datetime(2026, 11, 13, 10, tzinfo=UTC)
    (bdir / "2026-11-12.csv").write_text(_v2([rec(d12, display=False, imp=43.2, exp=21.5)]))
    (bdir / "2026-11-13.csv").write_text(_v1([rec(d13, display=False, imp=None, exp=None)]))
    l1, l2 = datetime(2026, 11, 14, 19, 30, tzinfo=UTC), datetime(2026, 11, 14, 19, 33, tzinfo=UTC)
    migrated = [balance_record(t, parse_balance(_payload(t))[1], t + timedelta(seconds=40),
                               hashlib.sha256(_payload(t)).hexdigest()) for t in (l1, l2)]
    later = rec(datetime(2026, 11, 14, 21, 0, tzinfo=UTC))  # after the rollback window: must survive
    (bdir / "2026-11-14.csv").write_text(render_balance_csv([*migrated, later]))
    before = {p.name: p.read_text() for p in bdir.iterdir()}
    tree = _rollback_tree(tmp_path)

    # 1) the rollback build's update fails before writing: every file is left as it was
    assert "failed" in _run(tree, data, RB_NOW, fail=True)
    assert {p.name: p.read_text() for p in bdir.iterdir()} == before

    # 2) the rollback build collects again with recorded payloads: no ImportError/AttributeError
    res = _run(tree, data, RB_NOW)
    assert res["balance_errors"] == 0 and res["balance_stored"] > 0
    day = {r.period_label_utc: r for r in parse_balance_csv((bdir / "2026-11-14.csv").read_text())}
    for m in migrated:  # same bytes re-read by the old parser: display data and provenance preserved
        kept = day[m.period_label_utc]
        assert kept.has_display and kept == m
    assert day[later.period_label_utc] == later  # the later observation survived
    new = [r for t, r in day.items() if t not in {l1, l2, later.period_label_utc}]
    assert new and all(not r.has_display and r.import_mw is None and r.import_lines_mw is not None
                       for r in new)  # the old collector's flows are line-based, never display
    assert (bdir / "2026-11-12.csv").read_text() == before["2026-11-12.csv"]
    assert (bdir / "2026-11-13.csv").read_text() == before["2026-11-13.csv"]

    # 3) back to the forward build: everything is readable, and legacy rows are upgraded from payloads
    from collector import Collector
    import httpx
    def handler(request):
        import re as _re
        dd, mm, yyyy, hh, mi = _re.search(r"_(\d\d)(\d\d)(\d{4})_(\d\d)(\d\d)\.XML$", request.url.path).groups()
        t = datetime(int(yyyy), int(mm), int(dd), int(hh), int(mi), tzinfo=UTC) - timedelta(hours=4)
        return httpx.Response(200, content=_payload(t), headers={"content-type": "text/xml"})
    Collector(data, lambda: httpx.Client(transport=httpx.MockTransport(handler)), lookback_hours=1,
              deep_per_run=0).run(RB_NOW + timedelta(seconds=30))
    after = {r.period_label_utc: r for r in parse_balance_csv((bdir / "2026-11-14.csv").read_text())}
    assert set(after) >= set(day) and after[later.period_label_utc] == later
    assert all(after[r.period_label_utc].has_display for r in new)  # re-parsed from genuine payloads
    assert all(after[r.period_label_utc].import_lines_mw == r.import_lines_mw for r in new)
    assert len(parse_balance_csv((bdir / "2026-11-12.csv").read_text())) == 1
    assert len(parse_balance_csv((bdir / "2026-11-13.csv").read_text())) == 1


def _forward_collect(data, now, revise_label=None):
    import httpx

    from collector import Collector

    def handler(request):
        import re as _re
        dd, mm, yyyy, hh, mi = _re.search(r"_(\d\d)(\d\d)(\d{4})_(\d\d)(\d\d)\.XML$", request.url.path).groups()
        lt = datetime(int(yyyy), int(mm), int(dd), int(hh), int(mi), tzinfo=UTC) - timedelta(hours=4)
        body = _payload(lt)
        if lt == revise_label:
            body = body.replace(b"VALUE='73.599297'", b"VALUE='70.100000'", 1)
        return httpx.Response(200, content=body, headers={"content-type": "text/xml"})
    Collector(data, lambda: httpx.Client(transport=httpx.MockTransport(handler)), lookback_hours=1,
              deep_per_run=0).run(now)


def test_w75_3_revised_payload_during_rollback_is_a_source_revision_and_is_restored_forward(tmp_path):
    """QA observation (PR #79), run with the ACTUAL documented rollback build (pre-#75 collector, current
    parser) on the changed bytes: if
    GSE revises a file while the rollback build runs, the revised payload replaces the stored row as an
    honestly labelled line-based legacy row (newer source data; the earlier display row stays in the
    data branch's git history). The forward build re-parses the revised genuine payload, while GSE
    still serves it, into a display row under the NEW digest; stale display values are never restored."""
    import hashlib

    from balance import parse_balance
    from store import balance_record
    t = datetime(2026, 11, 14, 19, 30, tzinfo=UTC)
    data = tmp_path / "data"
    path = data / "balance/2026/11/2026-11-14.csv"
    path.parent.mkdir(parents=True)
    original = _payload(t)
    display = balance_record(t, parse_balance(original)[1], t + timedelta(seconds=40), hashlib.sha256(original).hexdigest())
    path.write_text(render_balance_csv([display]))
    revised = original.replace(b"VALUE='73.599297'", b"VALUE='70.100000'", 1)
    tree = _rollback_tree(tmp_path)
    assert _run(tree, data, RB_NOW, revise="23:30")["balance_errors"] == 0
    row = {r.period_label_utc: r for r in parse_balance_csv(path.read_text())}[t]
    assert row.payload_sha256 == hashlib.sha256(revised).hexdigest() and row.wind_mw == pytest.approx(70.1)
    assert not row.has_display and row.import_mw is None and row.import_lines_mw is not None  # legacy, line-based
    _forward_collect(data, RB_NOW + timedelta(seconds=30), revise_label=t)
    row = {r.period_label_utc: r for r in parse_balance_csv(path.read_text())}[t]
    assert row.has_display and row.payload_sha256 == hashlib.sha256(revised).hexdigest()
    assert row.wind_mw == pytest.approx(70.1) and row.wind_mw != display.wind_mw  # revised data, not the stale row


def test_w75_3_supported_rollback_app_projection_is_semantically_consistent(tmp_path):
    """A FRESH subprocess runs exactly the documented rollback build (only collector.py reverted):
    it collects with recorded payloads, then imports the retained app/presentation path from that
    tree and projects v1/v2/v3 rows, migrated rows, a later observation and the new legacy rows.
    Headline consumption/import/export are GSE-display or unavailable; raw XML consumption and
    line-based flows stay in their own labelled columns; provenance kept; forward build recovers."""
    import hashlib
    from balance import parse_balance
    from store import balance_record
    data = tmp_path / "data"
    bdir = data / "balance/2026/11"
    bdir.mkdir(parents=True)
    d12, d13 = datetime(2026, 11, 12, 10, tzinfo=UTC), datetime(2026, 11, 13, 10, tzinfo=UTC)
    (bdir / "2026-11-12.csv").write_text(_v2([rec(d12, display=False, imp=40.0, exp=10.0)]))
    (bdir / "2026-11-13.csv").write_text(_v1([rec(d13, display=False, imp=None, exp=None)]))
    l1 = datetime(2026, 11, 14, 19, 30, tzinfo=UTC)
    migrated = balance_record(l1, parse_balance(_payload(l1))[1], l1 + timedelta(seconds=40),
                              hashlib.sha256(_payload(l1)).hexdigest())
    later = rec(datetime(2026, 11, 14, 21, 0, tzinfo=UTC))
    (bdir / "2026-11-14.csv").write_text(render_balance_csv([migrated, later]))
    tree = _rollback_tree(tmp_path)
    res = _run(tree, data, RB_NOW, project=True)
    assert res["balance_errors"] == 0 and res["balance_stored"] > 0
    # every module of the retained presentation path was loaded from the rollback build itself
    assert all(str(tree) in path for path in res["modules"].values())
    assert res["modules"]["collector"].endswith("rollback/streamlit_cloud/collector.py")
    rows = {r.period_label_utc: r for p in sorted(bdir.iterdir()) for r in parse_balance_csv(p.read_text())}
    proj = {datetime.fromisoformat(x["period_label_utc"]): x for x in res["projection"]}
    assert set(proj) == set(rows) and res["map_periods"] >= 1
    for t, r in rows.items():
        x = proj[t]
        assert x["consumption_xml_mw"] == r.consumption_mw  # raw XML consumption, always as published
        assert x["payload_sha256"] == r.payload_sha256 and x["parser_version"] == r.parser_version
        if r.has_display:
            assert x["display_semantics"] == DISPLAY_SEMANTICS
            assert x["consumption_gse_display_mw"] == pytest.approx(r.generation_mw + r.import_mw - r.export_mw)
            assert (x["import_gse_display_mw"], x["export_gse_display_mw"]) == (r.import_mw, r.export_mw)
        else:  # v1/v2 and rows written by the rollback collector: no headline values, lines as lines
            assert x["display_semantics"] == "legacy"
            assert x["consumption_gse_display_mw"] is None and x["import_gse_display_mw"] is None
            assert x["import_lines_mw"] == r.import_lines_mw and x["export_lines_mw"] == r.export_lines_mw
    assert (proj[d12]["import_lines_mw"], proj[d12]["export_lines_mw"]) == (40.0, 10.0)  # gross lines still there
    assert proj[l1]["display_semantics"] == DISPLAY_SEMANTICS and later.period_label_utc in proj
    new = [r for t, r in rows.items() if t.day == 14 and not r.has_display]
    assert new and all(r.import_mw is None and r.import_lines_mw is not None for r in new)
    # forward build: the same files, legacy rows of the day upgraded from genuine payloads, nothing lost
    _forward_collect(data, RB_NOW + timedelta(seconds=30))
    after = {r.period_label_utc: r for p in sorted(bdir.iterdir()) for r in parse_balance_csv(p.read_text())}
    assert set(after) >= set(rows) and after[later.period_label_utc] == later
    assert all(after[r.period_label_utc].has_display for r in new)
    assert all(after[r.period_label_utc].import_lines_mw == r.import_lines_mw for r in new)


def test_w75_3_docs_restrict_the_rollback_set():
    doc = (Path(__file__).resolve().parents[2] / "docs/sources/balance-semantics.md").read_text(encoding="utf-8")
    assert "Any other modules may be reverted" not in doc and "only `collector.py`" in doc
    for module in ("balance.py", "store.py", "balance_view.py", "app.py", "system_snapshot.py", "i18n.py"):
        assert module in doc

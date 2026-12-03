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

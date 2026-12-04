"""One projection of stored/live balance rows for every view (Issue #74): map, balance page,
overview chart, renewable KPIs and the CSV download all read this frame.

Columns (MW):
* hydro, thermal, wind, solar, generation - as published (wind never clipped);
* consumption - the HEADLINE figure: GSE website display semantics (``balance.DISPLAY_SEMANTICS``),
  i.e. generation + import - export, DERIVED; NaN on legacy rows (semantics unavailable);
* consumption_xml - raw XML TOTAL CONSUMPTION, always as published;
* imp / exp - GSE website display import/export; NaN on legacy rows. Legacy line-based flows are
  NOT substituted and no fixed value is subtracted;
* imp_lines / exp_lines - parser /2 line-based gross flows (diagnostic only);
* residual_raw - published difference generation + line-based net ties - consumption_xml. It is
  computed against RAW consumption only; against the derived consumption it would be zero by
  construction and is never shown as a validation;
* semantics - DISPLAY_SEMANTICS or "legacy"; origin - "archive" or "live".
"""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from balance import DISPLAY_SEMANTICS, decode_ties, line_net

LEGACY = "legacy"
FRESH_WITHIN = timedelta(seconds=600)  # same rule as the wind reading (data.FRESH_WITHIN)


def merge_live(durable, live, start=None, end=None):
    """Archive rows plus live rows for labels the archive does not hold yet, by EXACT source label.

    The archive is authoritative: for a label it holds, its row is used, except a legacy archive row
    is superseded by a live row parsed from the genuine payload under the current semantics. No
    interpolation, no fill. Both sources are bounded to the same interval start <= label <= end
    (QA W75-1): the live cache keeps two days, so without it a 24 h view would include older rows,
    and labels after ``end`` (the page's "now") are never taken from either source."""
    def inside(r):
        t = r.period_label_utc
        return (start is None or t >= start) and (end is None or t <= end)

    by_label = {r.period_label_utc: (r, "archive") for r in durable if inside(r)}
    for r in (x for x in live if inside(x)):
        held = by_label.get(r.period_label_utc)
        if held is None or (not held[0].has_display and r.has_display):
            by_label[r.period_label_utc] = (r, "live")
    return [by_label[k] for k in sorted(by_label)]


def _residual_raw(r) -> float:
    if r.ties:
        try:
            return r.generation_mw + line_net(decode_ties(r.ties)) - r.consumption_mw
        except ValueError:
            return np.nan
    if r.import_lines_mw is not None and r.export_lines_mw is not None:
        return r.generation_mw + r.import_lines_mw - r.export_lines_mw - r.consumption_mw
    return np.nan


def frame(rows) -> pd.DataFrame:
    """rows: BalanceRecord or (BalanceRecord, origin) pairs. Index: UTC period-end label."""
    items = [x if isinstance(x, tuple) else (x, "archive") for x in rows]
    na = lambda v: np.nan if v is None else v  # noqa: E731
    df = pd.DataFrame([dict(
        time=r.period_label_utc, hydro=r.hydro_mw, thermal=r.thermal_mw, wind=r.wind_mw, solar=r.solar_mw,
        generation=r.generation_mw, consumption=na(r.consumption_gse_mw) if r.has_display else np.nan,
        consumption_xml=r.consumption_mw, imp=na(r.import_mw) if r.has_display else np.nan,
        exp=na(r.export_mw) if r.has_display else np.nan, imp_lines=na(r.import_lines_mw),
        exp_lines=na(r.export_lines_mw), residual_raw=_residual_raw(r),
        semantics=r.display_semantics if r.has_display else LEGACY, origin=origin,
        quality=r.quality, retrieved_at_utc=r.retrieved_at_utc, payload_sha256=r.payload_sha256,
        parser_version=r.parser_version, period_label_local=r.period_label_local,
    ) for r, origin in items], columns=COLUMNS)
    df['time'] = pd.to_datetime(df['time'], utc=True)
    return df.set_index('time').sort_index()


COLUMNS = ['time', 'hydro', 'thermal', 'wind', 'solar', 'generation', 'consumption', 'consumption_xml', 'imp', 'exp',
           'imp_lines', 'exp_lines', 'residual_raw', 'semantics', 'origin', 'quality', 'retrieved_at_utc',
           'payload_sha256', 'parser_version', 'period_label_local']
# CSV names: explicit about semantics; raw source fields and provenance kept.
CSV_NAMES = {'hydro': 'hydro_mw', 'thermal': 'thermal_mw', 'wind': 'wind_mw', 'solar': 'solar_mw',
             'generation': 'generation_mw', 'consumption': 'consumption_gse_display_mw',
             'consumption_xml': 'consumption_xml_mw', 'imp': 'import_gse_display_mw', 'exp': 'export_gse_display_mw',
             'imp_lines': 'import_lines_mw', 'exp_lines': 'export_lines_mw',
             'residual_raw': 'published_difference_raw_mw', 'semantics': 'display_semantics'}


def csv_frame(df: pd.DataFrame) -> pd.DataFrame:
    out = df.rename(columns=CSV_NAMES).rename_axis('period_label_utc').reset_index()
    out['retrieved_at_utc'] = pd.to_datetime(out['retrieved_at_utc'], utc=True)
    return out


def source_state(df: pd.DataFrame, now: datetime, refresh_failed: bool = False) -> dict:
    """Latest source period, its age and state; computed from the SOURCE label, never from the
    retrieval or page-refresh time, so a refresh cannot make old data fresh."""
    if df.empty:
        return dict(state='unavailable', label=None, age=None, retrieved=None)
    label = df.index[-1]
    age = pd.Timestamp(now) - label
    if label > pd.Timestamp(now):
        state = 'unconfirmed'
    elif age > pd.Timedelta(FRESH_WITHIN):
        state = 'stale'
    elif refresh_failed:
        state = 'unconfirmed'
    else:
        state = 'recent'
    return dict(state=state, label=label, age=age, retrieved=df['retrieved_at_utc'].iloc[-1],
                semantics=df['semantics'].iloc[-1], origin=df['origin'].iloc[-1])


def is_current(df: pd.DataFrame) -> pd.Series:
    return df['semantics'] == DISPLAY_SEMANTICS

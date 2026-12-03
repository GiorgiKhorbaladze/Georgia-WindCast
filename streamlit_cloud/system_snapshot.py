"""Prepare validated collector periods for the fullscreen map component."""

import json
from datetime import timedelta
from math import isfinite
from pathlib import Path
from zoneinfo import ZoneInfo

import streamlit.components.v1 as components

import balance_view
from balance import BLOCKS
from data import FRESH_WITHIN, SITES

HERE = Path(__file__).resolve().parent
ASSETS = HERE / 'assets'
OUTLINE = json.loads((ASSETS / 'georgia-natural-earth.geojson').read_text(encoding='utf-8'))['geometry']['coordinates']
PLACES = json.loads((ASSETS / 'georgia-natural-earth-places.json').read_text(encoding='utf-8'))
TZ = ZoneInfo('Asia/Tbilisi')
MAP = components.declare_component('system_map', path=str(HERE / 'system_map_frontend'))
# Line-level exchange panels (contract v1, docs/contracts/cross_border_flow_v1.md) stay off until
# source rights and the owner's go-ahead exist (Issue #18). Production never sends a document.
CROSS_BORDER_ENABLED = False


def snapshot_badge(row, now, refresh_failed):
    if row is None:
        return 'unavailable'
    if now - row.period_label_utc > FRESH_WITHIN:
        return 'stale'
    quality = dict(item.split(':', 1) for item in row.quality.split(';') if ':' in item)
    if refresh_failed or row.period_label_utc > now or any(quality.get(block) != 'ACT' for block in BLOCKS):
        return 'unconfirmed'
    return 'recent'


def period_payload(rows, now, refresh_failed):
    """One payload per source period; every value of a period comes from the same file. Headline
    consumption/import/export follow GSE's website display (balance_view); legacy rows carry None
    there (semantics unavailable) rather than a substitute. The published difference is computed
    against the RAW XML consumption only."""
    items = [x if isinstance(x, tuple) else (x, 'archive') for x in rows]
    df = balance_view.frame(items)
    periods = []
    for (row, origin), (_, rec) in zip(items, df.iterrows(), strict=True):
        values = {key: rec[src] for key, src in (('hydro', 'hydro'), ('thermal', 'thermal'), ('wind', 'wind'),
                                                   ('solar', 'solar'), ('generation', 'generation'),
                                                   ('consumption', 'consumption'), ('import', 'imp'), ('export', 'exp'))}
        values = {key: float(val) if val is not None and isfinite(val) else None for key, val in values.items()}
        residual = rec['residual_raw']
        quality = dict(item.split(':', 1) for item in row.quality.split(';') if ':' in item)
        periods.append(dict(
            label=row.period_label_local, clock=row.period_label_utc.astimezone(TZ).strftime('%H:%M'),
            time=int(row.period_label_utc.timestamp()), values=values,
            residual=float(residual) if isfinite(residual) else None,
            consumption_xml=row.consumption_mw, semantics=rec['semantics'], origin=origin,
            retrieved=row.retrieved_at_utc.astimezone(TZ).strftime('%d.%m.%Y %H:%M:%S'),
            status=snapshot_badge(row, now, refresh_failed), wind_confirmed=quality.get('wind') == 'ACT',
        ))
    return periods


def render(lang, reader, now, live=None):
    """live: SourceCache.live_gse() result (shared bounded GSE poll) or None."""
    start = now - timedelta(hours=24)
    durable = reader.balance(start, now, now)
    rows = balance_view.merge_live(durable, (live or {}).get('balance', []), start, now)
    failed = bool(getattr(reader, 'balance_error', None)) and not (live or {}).get('balance')
    failed = failed or bool((live or {}).get('errors', {}).get('gse'))
    sites = [
        dict(lon=site.longitude, lat=site.latitude, name=getattr(site, f'name_{lang}'),
             uncertainty=site.coordinate_uncertainty_km)
        for site in SITES if site.coordinates_verified and site.longitude is not None and site.latitude is not None
    ]
    MAP(lang=lang, periods=period_payload(rows, now, failed),
        refresh_failed=failed, cross_border=None,
        outline=OUTLINE, cities=PLACES, sites=sites, key='immersive-system-map')

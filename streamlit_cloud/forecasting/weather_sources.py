"""Independent NWP sources for the forecasting models (Issue #57, owner decision 21.11.2026).

Sources (no API key, no cost; AWS Open Data mirrors of the official model output):

* ``gfs`` - NOAA GFS 0.25 deg, ``noaa-gfs-bdp-pds`` bucket (``.idx`` byte index per file).
* ``ecmwf`` - ECMWF IFS open data 0.25 deg (CC BY 4.0), Google Cloud ``ecmwf-open-data`` mirror (JSON index); fallback
  to the AWS ``ecmwf-forecasts`` bucket, then data.ecmwf.int (ECMWF_MIRRORS, owner 19.12/28.12.2026).

Only the needed GRIB2 messages are downloaded (HTTP Range from the index offsets), decoded with
ecCodes and read at the grid point nearest to each of forecasting.features.POINTS. The result is
the same long table as weather_points.py (point, valid_utc, variable, value), so all sources can
be compared with the same models. Open-Meteo ICON stays as it is; these do not replace it.

As-of: each run records its initialisation time, the S3 LastModified of every file used (when it
was published) and the time it was retrieved here. A model issued at T may use a run only if
run <= T and retrieved <= T. Units are converted to the canonical units of features.UNITS;
values outside features.RANGES are refused. Nothing is interpolated in time: a source with
3-hourly steps has values only at those hours.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd

from forecasting.features import POINTS, RANGES, UNITS

ROOT = Path("weather") / "sources"
STEPS = tuple(range(0, 73, 3))  # native 3-hourly steps to 72 h for both sources
CANONICAL = ("temperature_2m", "relative_humidity_2m", "pressure_msl", "surface_pressure", "precipitation",
             "cloud_cover", "wind_speed_10m", "wind_direction_10m", "wind_speed_100m", "wind_direction_100m",
             "wind_gusts_10m")
UNITS_EXT = {**UNITS, "wind_speed_100m": "m/s", "wind_direction_100m": "°"}


class SourceError(ValueError):
    pass


@dataclass
class Message:
    key: str  # canonical field id, e.g. "u10", "tp"
    url: str
    offset: int
    length: int
    step: int
    period: tuple[int, int] | None = None  # accumulation period (start_h, end_h) when relevant


class BudgetExceeded(SourceError):
    """The per-source time budget of this call is used up (checked before every request and sleep)."""


class Unavailable(SourceError):
    """Retries ran out on throttling / server errors / transport failures (429, 500, 503, OSError):
    the provider endpoint is unavailable now, as opposed to a definite answer such as 404."""


class VersionChanged(SourceError):
    """The provider object changed while we were reading it (If-Match failed or a new validator)."""


@dataclass
class Http:
    """Range GET with retry/backoff (S3 answers 503 SlowDown under load).

    ``deadline`` (monotonic seconds, set by collect for one source call) bounds the WHOLE call: it is
    checked before every request attempt and every back-off sleep is shortened to the time left, so
    one call overruns its budget by at most one request timeout (QA W82-3)."""

    get: Callable[[str, dict], tuple[int, bytes, dict]]
    sleep: Callable[[float], None] = time.sleep
    requests: int = 0
    bytes: int = 0
    deadline: float | None = None
    monotonic: Callable[[], float] = time.monotonic
    attempts: int = 8

    def fetch(self, url: str, rng: tuple[int, int] | None = None, headers: dict | None = None) -> tuple[bytes, dict]:
        h = dict(headers or {})
        if rng:
            h["Range"] = f"bytes={rng[0]}-{rng[1]}"
        last = None
        for attempt in range(self.attempts):
            if self.deadline is not None and self.monotonic() > self.deadline:
                raise BudgetExceeded(f"time budget for this call used before {url}")
            try:
                status, body, hdrs = self.get(url, h)
            except Exception as exc:  # noqa: BLE001 - only transport failures are retried
                if not isinstance(exc, OSError) and type(exc).__module__.split(".")[0] not in ("httpx", "httpcore"):
                    raise
                status, body, hdrs = 503, b"", {"x-error": type(exc).__name__}
            self.requests += 1
            if status in (200, 206):
                self.bytes += len(body)
                return body, hdrs
            if status == 412:
                raise VersionChanged(f"object changed since it was first read: {url}")
            if status in (429, 500, 503):
                last = hdrs.get("x-error") or status  # kept as evidence of WHY retries ran out
                wait = min(30, 2 ** attempt)  # S3 SlowDown: back off up to ~2 minutes in total
                if self.deadline is not None:
                    wait = min(wait, max(0.0, self.deadline - self.monotonic()))
                self.sleep(wait)
                continue
            raise SourceError(f"http {status} for {url}")
        raise Unavailable(f"gave up after retries (last: {last}): {url}")


def stream_get(client, http_ref: Callable[[], Http]) -> Callable[[str, dict], tuple[int, bytes, dict]]:
    """``Http.get`` for an httpx client that enforces the call's TOTAL deadline while a body streams
    (QA W82-3 residual): httpx's timeout bounds each network wait, not the whole download, so a body
    trickling in within the read timeout could run far past the budget. The deadline is checked after
    every chunk; overshoot is at most one read wait (the client's read timeout)."""
    def get(url: str, headers: dict) -> tuple[int, bytes, dict]:
        http = http_ref()
        with client.stream("GET", url, headers=headers) as r:
            chunks = []
            for chunk in r.iter_bytes():
                chunks.append(chunk)
                if http.deadline is not None and http.monotonic() > http.deadline:
                    raise BudgetExceeded(f"time budget for this call used while downloading {url}")
            return r.status_code, b"".join(chunks), {k.lower(): v for k, v in r.headers.items()}
    return get


# --- GFS ------------------------------------------------------------------------------------
GFS_BASE = "https://noaa-gfs-bdp-pds.s3.amazonaws.com"
GFS_FIELDS = {  # idx "VAR:level" -> canonical field id
    "PRMSL:mean sea level": "msl", "PRES:surface": "sp", "TMP:2 m above ground": "t2",
    "RH:2 m above ground": "rh2", "UGRD:10 m above ground": "u10", "VGRD:10 m above ground": "v10",
    "UGRD:100 m above ground": "u100", "VGRD:100 m above ground": "v100", "GUST:surface": "gust",
    "APCP:surface": "tp", "TCDC:entire atmosphere": "tcc",
}


def gfs_file(run: datetime, step: int) -> str:
    return f"{GFS_BASE}/gfs.{run:%Y%m%d}/{run:%H}/atmos/gfs.t{run:%H}z.pgrb2.0p25.f{step:03d}"


def parse_gfs_idx(text: str, url: str, step: int, total_size: int | None = None) -> list[Message]:
    lines = [ln for ln in text.splitlines() if ln.strip()]
    rows = [ln.split(":") for ln in lines]
    out = []
    for i, r in enumerate(rows):
        var, level, desc = r[3], r[4], r[5]
        key = GFS_FIELDS.get(f"{var}:{level}")
        if key is None:
            continue
        period = None
        if key == "tp":
            m = re.match(r"(\d+)-(\d+) hour acc", desc)
            if not m:
                continue
            period = (int(m.group(1)), int(m.group(2)))
        elif key == "tcc" and "ave" in desc:
            continue  # instantaneous cloud cover only
        start = int(r[1])
        end = int(rows[i + 1][1]) - 1 if i + 1 < len(rows) else (total_size - 1 if total_size else None)
        if end is None:
            raise SourceError("last idx record needs the file size")
        out.append(Message(key, url, start, end - start + 1, step, period))
    return out


# --- ECMWF ----------------------------------------------------------------------------------
ECMWF_AWS = "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com"
ECMWF_GCS = "https://storage.googleapis.com/ecmwf-open-data"
# Official distribution points of the SAME ECMWF open-data files (CC BY 4.0), in order of preference.
# Owner decisions: 19.12.2026 added the fallbacks after the AWS bucket answered 503 on every GET;
# 28.12.2026 made the Google Cloud mirror primary, since AWS still answered 503 on most requests nine
# days later and every run since 26.12 had come from Google. AWS stays second, then ECMWF's own server,
# which ECMWF asks heavy users to spare. All three were checked on 19.12.2026 to serve identical paths,
# byte ranges, ETag and If-Match (412). Runs stored earlier keep their recorded URLs.
ECMWF_BASE = ECMWF_GCS
ECMWF_MIRRORS = (ECMWF_GCS, ECMWF_AWS, "https://data.ecmwf.int/forecasts")
_ecmwf_active = [ECMWF_BASE]  # the mirror of the current collect call (set and reset by collect)
ECMWF_FIELDS = {"msl": "msl", "sp": "sp", "2t": "t2", "2d": "td2", "10u": "u10", "10v": "v10", "100u": "u100",
                "100v": "v100", "10fg": "gust", "tp": "tp", "tcc": "tcc"}


def ecmwf_file(run: datetime, step: int, ext: str, base: str | None = None) -> str:
    return (f"{base or _ecmwf_active[0]}/{run:%Y%m%d}/{run:%H}z/ifs/0p25/oper/"
            f"{run:%Y%m%d%H}0000-{step}h-oper-fc.{ext}")


def parse_ecmwf_index(text: str, url: str, step: int) -> list[Message]:
    out = []
    for line in text.splitlines():
        if not line.strip():
            continue
        d = json.loads(line)
        key = ECMWF_FIELDS.get(d.get("param", ""))
        if key is None or d.get("levtype") != "sfc":
            continue
        period = (0, step) if key == "tp" else None  # IFS tp accumulates from the run start
        out.append(Message(key, url, int(d["_offset"]), int(d["_length"]), step, period))
    return out


# --- decoding and normalisation -------------------------------------------------------------
# What each canonical field must be INSIDE the GRIB message, independent of the index that pointed
# to it: (discipline, parameterCategory, parameterNumber, typeOfLevel, level, stepType), WMO GRIB2
# codes as published on the two buckets (checked on the 11.12.2026 runs). The index is fetched
# separately from the object, and ETag binding proves only that all byte ranges come from ONE
# object version, not that the index describes that object; this table closes that gap.
GRIB_IDENTITY = {
    "gfs": {"msl": (0, 3, 1, "meanSea", 0, "instant"), "sp": (0, 3, 0, "surface", 0, "instant"),
            "t2": (0, 0, 0, "heightAboveGround", 2, "instant"), "rh2": (0, 1, 1, "heightAboveGround", 2, "instant"),
            "u10": (0, 2, 2, "heightAboveGround", 10, "instant"), "v10": (0, 2, 3, "heightAboveGround", 10, "instant"),
            "u100": (0, 2, 2, "heightAboveGround", 100, "instant"),
            "v100": (0, 2, 3, "heightAboveGround", 100, "instant"), "gust": (0, 2, 22, "surface", 0, "instant"),
            "tp": (0, 1, 8, "surface", 0, "accum"), "tcc": (0, 6, 1, "atmosphere", 0, "instant")},
    "ecmwf": {"msl": (0, 3, 0, "meanSea", 0, "instant"), "sp": (0, 3, 0, "surface", 0, "instant"),
              "t2": (0, 0, 0, "heightAboveGround", 2, "instant"), "td2": (0, 0, 6, "heightAboveGround", 2, "instant"),
              "u10": (0, 2, 2, "heightAboveGround", 10, "instant"),
              "v10": (0, 2, 3, "heightAboveGround", 10, "instant"),
              "u100": (0, 2, 2, "heightAboveGround", 100, "instant"),
              "v100": (0, 2, 3, "heightAboveGround", 100, "instant"),
              "gust": (0, 2, 22, "heightAboveGround", 10, "max"), "tp": (0, 1, 193, "surface", 0, "accum"),
              "tcc": (0, 6, 192, "entireAtmosphere", 0, "instant")},
}
GRIB_CENTRE = {"gfs": "kwbc", "ecmwf": "ecmf"}
_IDENTITY_KEYS = ("discipline", "parameterCategory", "parameterNumber", "typeOfLevel", "level", "stepType")


GRIB_META_KEYS = ("centre", *_IDENTITY_KEYS, "dataDate", "dataTime", "startStep", "endStep")


def grib_meta(gid) -> dict:
    """The metadata of a decoded message that check_meta compares (ecCodes handle -> plain dict)."""
    import eccodes

    return {k: eccodes.codes_get(gid, k) for k in GRIB_META_KEYS}


def check_meta(meta: dict, source: str, m: Message, run: datetime) -> None:
    """Refuse a GRIB message whose own metadata does not match what the index said it is: centre,
    parameter, level, statistical type, reference time and forecast step / accumulation period."""
    want_id = GRIB_IDENTITY[source].get(m.key)
    got_id = tuple(meta[k] for k in _IDENTITY_KEYS)
    start, end = (m.period if m.period else (None, m.step))
    problems = []
    if want_id is None or got_id != want_id:
        problems.append(f"field {m.key}: expected {want_id}, got {got_id}")
    if meta["centre"] != GRIB_CENTRE[source]:
        problems.append(f"centre {meta['centre']} != {GRIB_CENTRE[source]}")
    if (meta["dataDate"], meta["dataTime"]) != (int(f"{run:%Y%m%d}"), int(f"{run:%H%M}")):
        problems.append(f"reference time {meta['dataDate']} {meta['dataTime']:04d} != run {run:%Y%m%d %H%M}")
    if meta["endStep"] != end or (start is not None and meta["startStep"] != start):
        problems.append(f"step {meta['startStep']}-{meta['endStep']} != expected {start}-{end}")
    if problems:
        raise SourceError(f"GRIB/index mismatch at {m.url}#{m.offset}+{m.length}: " + "; ".join(problems))


def check_range(body: bytes, hdrs: dict, m: Message) -> None:
    """The range response is exactly the requested bytes and exactly ONE GRIB2 message: Content-Range
    names the requested range, the length matches, the bytes start with 'GRIB' edition 2, the
    message's own total length (section 0) equals the range and it ends with '7777'. A 200 with the
    whole object, a shifted or short range, or a range spanning two messages is refused."""
    first, last = m.offset, m.offset + m.length - 1
    cr = hdrs.get("content-range", "")
    got = re.match(r"bytes (\d+)-(\d+)/(\d+|\*)$", cr.strip())
    problems = []
    if not got or (int(got.group(1)), int(got.group(2))) != (first, last):
        problems.append(f"content-range {cr or 'missing'!r} != bytes {first}-{last}")
    if len(body) != m.length:
        problems.append(f"{len(body)} bytes != requested {m.length}")
    if body[:4] != b"GRIB" or len(body) < 16 or body[7] != 2:
        problems.append("not a GRIB2 message start")
    elif int.from_bytes(body[8:16], "big") != len(body):
        problems.append(f"GRIB total length {int.from_bytes(body[8:16], 'big')} != range length {len(body)}")
    if body[-4:] != b"7777":
        problems.append("no GRIB end marker")
    if problems:
        raise SourceError(f"bad range response for {m.url}#{m.offset}+{m.length}: " + "; ".join(problems))


def decode_points(grib: bytes, expect: Message | None = None, source: str | None = None,
                  run: datetime | None = None) -> list[tuple[float, float, float]]:
    """(value, grid_lat, grid_lon) at the grid point nearest to each of POINTS (ecCodes).

    With ``expect`` (the index entry), ``source`` and ``run``, the message's own metadata is checked
    against it first (check_meta). The nearest grid point must lie within one 0.25 deg cell of
    every point, so a regional or shifted grid is refused rather than read far away."""
    import eccodes

    try:
        gid = eccodes.codes_new_from_message(grib)
    except eccodes.CodesInternalError as exc:  # corrupt or truncated bytes: a source error, never a crash
        raise SourceError(f"undecodable GRIB message ({exc})") from exc
    try:
        if expect is not None:
            check_meta(grib_meta(gid), source, expect, run)
        out = []
        for p in POINTS:
            try:
                near = eccodes.codes_grib_find_nearest(gid, p.lat, p.lon)[0]
            except eccodes.CodesInternalError as exc:
                raise SourceError(f"grid does not cover {p.id} ({exc}): not near the point") from exc
            la, lo = float(near["lat"]), float(near["lon"])
            if abs(la - p.lat) > 0.25 or abs((lo - p.lon + 180.0) % 360.0 - 180.0) > 0.25:
                raise SourceError(f"nearest grid point {la},{lo} is not near {p.id} ({p.lat},{p.lon})")
            out.append((float(near["value"]), la, lo))
        missing = eccodes.codes_get(gid, "missingValue") if eccodes.codes_is_defined(gid, "missingValue") else None
    finally:
        eccodes.codes_release(gid)
    return [(math.nan if missing is not None and v == missing else v, la, lo) for v, la, lo in out]


def rh_from_dewpoint(t_c: float, td_c: float) -> float:
    """Relative humidity (%) from 2 m temperature and dew point (Magnus, over water)."""
    e = lambda t: math.exp(17.625 * t / (t + 243.04))  # noqa: E731
    return max(0.0, min(100.0, 100.0 * e(td_c) / e(t_c)))


def wind(u: float, v: float) -> tuple[float, float]:
    """Speed (m/s) and meteorological direction (degrees the wind blows FROM)."""
    return math.hypot(u, v), (math.degrees(math.atan2(-u, -v)) + 360.0) % 360.0


# Largest negative step change accepted as GRIB packing noise, in native units (GFS kg/m2 = mm,
# IFS metres). Anything more negative is an inconsistent source, never clipped to dry weather.
PACKING_TOL = {"gfs": 0.05, "ecmwf": 0.00005}


def interval_precip(acc: dict[tuple[int, int], float], steps: list[int], tol: float = 0.05,
                    flags: list | None = None) -> dict[int, float]:
    """Precipitation in (previous step, step] from accumulations over (start, end] periods.

    Missing or non-finite inputs give NO value (never 0). A difference below -tol is reported in
    ``flags`` and gives no value; only -tol <= v < 0 (packing noise) is set to 0."""
    def ok(v):
        return v is not None and math.isfinite(v)

    out: dict[int, float] = {}
    for prev, step in zip(steps, steps[1:]):
        value = None
        if (prev, step) in acc:
            value = acc[(prev, step)] if ok(acc[(prev, step)]) else None
        else:
            for (s0, e), v in acc.items():
                if e != step:
                    continue
                if s0 == prev:
                    value = v if ok(v) else None
                    break
                base = acc.get((s0, prev)) if prev != s0 else 0.0
                if (s0, prev) in acc or prev == s0:
                    value = (v - base) if ok(v) and ok(base) else None
                    break
        if value is None:
            continue
        if value < -tol:
            if flags is not None:
                flags.append(f"negative accumulation change {value:.4g} at step {step}")
            continue
        out[step] = max(0.0, value)
    return out


def normalise(source: str, raw: dict[tuple[str, int, int], float], acc: dict[int, dict], run: datetime,
              steps: list[int], flags: list | None = None) -> pd.DataFrame:
    """raw[(field, step, point_index)] (native units) -> canonical long table."""
    flags = [] if flags is None else flags
    rows = []
    for i, p in enumerate(POINTS):
        precip = interval_precip(dict(acc.get(i, {})), steps, PACKING_TOL.get(source, 0.05), flags)
        for step in steps:
            g = lambda k: raw.get((k, step, i), math.nan)  # noqa: E731
            valid = run + timedelta(hours=step)
            vals: dict[str, float] = {}
            if not math.isnan(g("t2")):
                vals["temperature_2m"] = g("t2") - 273.15
            if not math.isnan(g("rh2")):
                vals["relative_humidity_2m"] = g("rh2")
            elif not math.isnan(g("td2")) and not math.isnan(g("t2")):
                vals["relative_humidity_2m"] = rh_from_dewpoint(g("t2") - 273.15, g("td2") - 273.15)
            if not math.isnan(g("msl")):
                vals["pressure_msl"] = g("msl") / 100.0
            if not math.isnan(g("sp")):
                vals["surface_pressure"] = g("sp") / 100.0
            if not math.isnan(g("tcc")):
                vals["cloud_cover"] = g("tcc") * (100.0 if source == "ecmwf" else 1.0)
            for h in (10, 100):
                u, v = g(f"u{h}"), g(f"v{h}")
                if not (math.isnan(u) or math.isnan(v)):
                    vals[f"wind_speed_{h}m"], vals[f"wind_direction_{h}m"] = wind(u, v)
            if not math.isnan(g("gust")) and not (source == "ecmwf" and step == 0):
                vals["wind_gusts_10m"] = g("gust")  # IFS 10fg is a max over the previous period: none at step 0
            if step in precip:
                vals["precipitation"] = precip[step] * (1000.0 if source == "ecmwf" else 1.0)  # m -> mm
            for var, value in vals.items():
                lo, hi = RANGES[UNITS_EXT[var]]
                if not lo - 1e-6 <= value <= hi + 1e-6:
                    raise SourceError(f"{source} {p.id} {var} step {step}: {value} outside {lo}..{hi}")
                rows.append((p.id, valid, var, round(value, 3)))
    return pd.DataFrame(rows, columns=["point", "valid_utc", "variable", "value"])


# --- collection -----------------------------------------------------------------------------
@dataclass
class RunResult:
    source: str
    run: datetime
    frame: pd.DataFrame
    published: str  # newest S3 LastModified among the files used
    messages: list[dict] = field(default_factory=list)
    cells: list[dict] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    new: int = 0  # messages downloaded in this attempt (the rest came from earlier attempts)


def _messages(source: str, http: Http, run: datetime, step: int) -> list[Message]:
    if source == "gfs":
        url = gfs_file(run, step)
        idx, _ = http.fetch(url + ".idx")
        head, hdrs = http.fetch(url, (0, 0))
        size = int(hdrs.get("content-range", "/0").split("/")[-1] or 0) or None
        return parse_gfs_idx(idx.decode(), url, step, size)
    idx, _ = http.fetch(ecmwf_file(run, step, "index"))
    return parse_ecmwf_index(idx.decode(), ecmwf_file(run, step, "grib2"), step)


class Incomplete(SourceError):
    """A run could not be completed in this attempt. ``new`` = messages newly obtained in THIS attempt
    (cached ones and invalidated ones do not count)."""

    def __init__(self, msg: str, new: int = 0):
        super().__init__(msg)
        self.new = new


CACHE_VERSION = "partial/3"  # bump when the decoder or the message semantics change (3: GRIB/index check)


def cache_config(source: str) -> str:
    """Identity of everything a cached decoded value depends on besides the object bytes: format
    version, source and the exact point coordinates the decoder reads (QA W82-1)."""
    pts = ";".join(f"{p.id}:{p.lat:.6f},{p.lon:.6f}" for p in POINTS)
    return hashlib.sha256(f"{CACHE_VERSION}|{source}|{pts}".encode()).hexdigest()


def _key(m: Message) -> str:
    return f"{m.url}#{m.offset}+{m.length}|{m.key}|{list(m.period) if m.period else None}|{m.step}"


def _validator(hdrs: dict) -> str | None:
    return hdrs.get("etag") or None  # S3 object version; no ETag = not cacheable (fail closed)


def fetch_run(source: str, run: datetime, http: Http, steps: tuple[int, ...] = STEPS, cache: dict | None = None,
              objects: dict | None = None, deadline: float | None = None,
              monotonic: Callable[[], float] = time.monotonic) -> RunResult:
    """All needed messages of one run.

    ``cache`` holds messages decoded in an EARLIER attempt (key: URL, byte range, field, period and
    step from the CURRENT index); ``objects`` maps each GRIB URL to the S3 ETag those messages were
    read from. Before a cached message of a URL is reused, the URL's current ETag is checked; if it
    differs (republished) every cached message of that URL is discarded. New range requests carry
    If-Match with the URL's ETag, so an object overwritten during the attempt answers 412 and the
    URL's messages are discarded instead of mixing versions (QA W82-1). A range response without an
    ETag refuses the run: the coherence of an unversioned multi-range object cannot be shown (W82-1
    residual). Any failure or the deadline raises Incomplete with the cache updated; ``new`` counts
    only messages obtained in this attempt that are still valid after invalidations (W82-2)."""
    cache = {} if cache is None else cache
    objects = {} if objects is None else objects
    raw: dict = {}
    acc: dict[int, dict] = {}
    log, cells, published = [], None, None
    checked: set[str] = set()
    new_keys: set[str] = set()  # messages obtained in THIS attempt and still valid (W82-2 residual)

    def drop(url: str) -> None:
        for k in [k for k, v in cache.items() if v["log"]["url"] == url]:
            del cache[k]
            new_keys.discard(k)
        objects.pop(url, None)

    try:
        for step in steps:
            for m in _messages(source, http, run, step):
                k = _key(m)
                if m.url not in checked:
                    checked.add(m.url)
                    if any(v["log"]["url"] == m.url for v in cache.values()):
                        _b, hdrs = http.fetch(m.url, (0, 0))
                        if objects.get(m.url) is None or _validator(hdrs) != objects.get(m.url):
                            drop(m.url)  # republished (or unverifiable): never reuse old bytes
                hit = cache.get(k)
                if hit is None or hit.get("validator") is None or hit["validator"] != objects.get(m.url):
                    if deadline is not None and monotonic() > deadline:
                        raise BudgetExceeded("time budget for this attempt used")
                    known = objects.get(m.url)
                    try:
                        body, hdrs = http.fetch(m.url, (m.offset, m.offset + m.length - 1),
                                                {"If-Match": known} if known else None)
                    except VersionChanged:
                        drop(m.url)
                        raise
                    check_range(body, hdrs, m)  # exactly the requested bytes, exactly one message (W82-4)
                    v = _validator(hdrs)
                    if v is None:  # no object version: coherence of a multi-range object is unprovable
                        drop(m.url)
                        raise SourceError(f"no ETag for {m.url}: object version unverifiable, run refused")
                    if known is not None and v != known:  # a server that ignored If-Match
                        drop(m.url)
                        raise VersionChanged(f"object changed since it was first read: {m.url}")
                    objects[m.url] = v
                    lm = _http_date(hdrs.get("last-modified", ""))
                    hit = cache[k] = dict(validator=v, values=[list(x) for x in decode_points(body, m, source, run)], log=dict(
                        field=m.key, step=step, period=list(m.period) if m.period else None, url=m.url,
                        offset=m.offset, length=m.length, sha256=hashlib.sha256(body).hexdigest(),
                        last_modified=lm.isoformat() if lm else None, etag=v))
                    new_keys.add(k)
                lm = datetime.fromisoformat(hit["log"]["last_modified"]) if hit["log"]["last_modified"] else None
                if lm is not None and (published is None or lm > published):
                    published = lm
                values = [tuple(x) for x in hit["values"]]
                if cells is None:
                    cells = [dict(point=p.id, grid_latitude=la, grid_longitude=lo)
                             for p, (_v, la, lo) in zip(POINTS, values)]
                for i, (val, _la, _lo) in enumerate(values):
                    if m.period:
                        acc.setdefault(i, {})[m.period] = val
                    else:
                        raw[(m.key, step, i)] = val
                log.append(hit["log"])
    except SourceError as exc:
        kept = sum(1 for v in cache.values() if v.get("validator"))
        n = len(new_keys & set(cache))
        raise Incomplete(f"{exc} ({n} new valid this attempt, {kept} cacheable messages kept)", new=n) from exc
    if not log:
        raise SourceError(f"{source}: no messages found for {run:%Y-%m-%d %HZ}")
    flags: list = []
    frame = normalise(source, raw, acc, run, list(steps), flags)
    res = RunResult(source, run, frame, published.isoformat() if published else "", log, cells or [])
    res.flags = flags
    res.new = len(new_keys)
    return res


def _http_date(value: str) -> datetime | None:
    from email.utils import parsedate_to_datetime

    try:
        return parsedate_to_datetime(value).astimezone(UTC) if value else None
    except (TypeError, ValueError):
        return None


def latest_complete_run(source: str, http: Http, now: datetime, steps: tuple[int, ...] = STEPS) -> datetime | None:
    """Newest 6-hourly run whose LAST needed step file already exists (fully published)."""
    base = now.replace(minute=0, second=0, microsecond=0)
    base -= timedelta(hours=base.hour % 6)
    for k in range(8):
        run = base - timedelta(hours=6 * k)
        url = gfs_file(run, steps[-1]) + ".idx" if source == "gfs" else ecmwf_file(run, steps[-1], "index")
        try:
            http.fetch(url, (0, 0))
            return run
        except BudgetExceeded:
            raise
        except SourceError:
            continue
    return None


def _load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


BACKFILL_CYCLES = 8  # look back 48 h (8 six-hourly cycles) for complete runs missed by skipped schedules
MAX_HISTORICAL_PER_CALL = 1  # at most one run older than the newest complete run per source and call


def _complete(source: str, run: datetime, http: Http, steps: tuple[int, ...]) -> bool:
    url = gfs_file(run, steps[-1]) + ".idx" if source == "gfs" else ecmwf_file(run, steps[-1], "index")
    try:
        http.fetch(url, (0, 0))
        return True
    except BudgetExceeded:  # out of time is not "not published": the call stops (W82-3)
        raise
    except Unavailable:
        if source == "ecmwf":  # an outage is not "not published": the mirror fallback must see it (W87-1)
            raise
        return False
    except SourceError:
        return False


MIRROR_PROBE_ATTEMPTS = 3  # ~3 s of back-off before a mirror counts as unavailable


def choose_ecmwf_mirror(http: Http, now: datetime, steps: tuple[int, ...] = STEPS) -> tuple[str, list[str]]:
    """The first mirror in ECMWF_MIRRORS that answers. Each is probed on the newest cycles' last-step
    index with a short retry budget: an answer (200/206) selects it, a definite miss (e.g. 404, not yet
    published there) tries the next older cycle, and Unavailable (503/429/500/transport) skips the
    mirror. Returns (mirror, notes); if none answers, the primary is returned so the normal path
    reports the failure exactly as before. All files of one call come from ONE mirror, so every
    object's ETag binding and the recorded URLs stay exact."""
    notes = []
    base = now.replace(minute=0, second=0, microsecond=0)
    base -= timedelta(hours=base.hour % 6)
    for mirror in ECMWF_MIRRORS:
        probe = Http(http.get, http.sleep, deadline=http.deadline, monotonic=http.monotonic,
                     attempts=MIRROR_PROBE_ATTEMPTS)
        verdict = "nothing published in the backfill window"
        try:
            for k in range(BACKFILL_CYCLES):
                try:
                    probe.fetch(ecmwf_file(base - timedelta(hours=6 * k), steps[-1], "index", mirror), (0, 0))
                    verdict = None
                    break
                except Unavailable as exc:
                    verdict = f"unavailable ({exc})"[:200]
                    break
                except BudgetExceeded:
                    raise
                except SourceError:
                    continue
        finally:
            http.requests += probe.requests
            http.bytes += probe.bytes
        if verdict is None:
            return mirror, notes
        notes.append(f"{mirror}: {verdict}")
    return ECMWF_MIRRORS[0], notes


def missing_runs(source: str, http: Http, now: datetime, stored: set[str],
                 steps: tuple[int, ...] = STEPS) -> tuple[datetime | None, list[datetime]]:
    """(newest complete run, complete runs not yet stored, newest first).

    The newest complete run is the newest cycle that is stored or fully published, so it is known
    independently of which runs are missing; anything older than it is historical. Before the first
    stored run only the newest complete run counts (no historical download); afterwards every
    complete cycle within BACKFILL_CYCLES that a skipped schedule missed is a candidate."""
    base = now.replace(minute=0, second=0, microsecond=0)
    base -= timedelta(hours=base.hour % 6)
    oldest = min((datetime.fromisoformat(r) for r in stored), default=None)
    newest, out = None, []
    for k in range(BACKFILL_CYCLES):
        run = base - timedelta(hours=6 * k)
        if oldest is not None and run < oldest:
            break
        if run.isoformat() in stored:
            newest = newest or run
            continue
        if _complete(source, run, http, steps):
            newest = newest or run
            out.append(run)
            if oldest is None:
                break  # nothing stored yet: only the newest complete run
    return newest, out


ATTEMPT_BUDGET_S = 6 * 60  # per source and call, discovery included; overshoot <= one 60 s read wait.
# A full unthrottled run took 89-124 s (11.12.2026), so 6 min leaves ~3x margin; a throttled run keeps
# its progress in the partial cache and resumes on the next call. Whole job: 2 x (6 + 1) min + the
# Visual Crossing pilot (90 s total) <= 15.5 min, inside the 16-minute collect step limit of
# weather-sources.yml, whose step limits sum to the 30-minute job limit (persistence keeps its time).


def collect(out: Path, source: str, http: Http, now: datetime, steps: tuple[int, ...] = STEPS,
            clock: Callable[[], datetime] | None = None, budget_s: float | None = ATTEMPT_BUDGET_S,
            monotonic: Callable[[], float] = time.monotonic) -> dict:
    """Store the newest fully published run of ``source`` once if it is missing, plus at most
    MAX_HISTORICAL_PER_CALL older complete runs that a skipped schedule missed; nothing if all are
    stored. A run is marked ``backfilled`` exactly when it is older than the newest complete run.

    ``retrieved`` (the as-of availability time) is taken from ``clock`` AFTER the last byte of each
    run was downloaded and validated, not at the job start, so a backfilled run is available only
    from its real retrieval time (no look-ahead); ``started`` records the attempt start.

    Resume (05.12.2026): S3 throttling made single messages fail after all retries, and the whole
    ~150 MB run was then discarded and started over every hour (ECMWF missed 04.12 00/06/12Z). Now
    the decoded point values of every message already obtained are kept in partial/<run>.json
    (a few kB; no GRIB bytes; committed to the PUBLIC forecast-data branch like the runs), bound to
    the S3 ETag of the object they came from, and the next call fetches only the rest; a republished
    object invalidates its cached messages (fetch_run). A run enters the manifest only when complete,
    and its ``retrieved`` is the time the LAST message arrived, so a resumed run is never available
    earlier than it really was. An attempt that obtained and kept new messages reports "partial";
    an attempt with no new kept message raises (a failure for source health, QA W82-2). The
    ``budget_s`` deadline starts at entry and bounds discovery, indices, data and sleeps (W82-3).
    Diagnosis of 04-05.12: retries ran out on random steps; the error now records the last status
    or transport error, so the cause (throttling vs. other) is evidenced rather than assumed."""
    clock = clock or utcnow
    root = out / ROOT / source
    deadline = monotonic() + budget_s if budget_s else None
    http.deadline, http.monotonic = deadline, monotonic  # bounds discovery, indices, data and sleeps (W82-3)
    for old in (root / "partial").glob("*.json") if (root / "partial").exists() else []:
        try:  # progress of runs that left the backfill window can never complete: drop it
            if datetime.strptime(old.stem, "%Y%m%dT%H%MZ").replace(tzinfo=UTC) < now - timedelta(hours=6 * BACKFILL_CYCLES):
                old.unlink()
        except ValueError:
            continue
    if source == "ecmwf":
        return _collect_ecmwf(out, http, now, steps, clock, deadline, monotonic, root)
    res = _collect(out, source, http, now, steps, clock, deadline, monotonic, root)
    res.pop("unavailable", None)
    return res


def _unavailable(exc: BaseException | None) -> bool:
    while exc is not None:
        if isinstance(exc, Unavailable):
            return True
        exc = exc.__cause__
    return False


def _collect_ecmwf(out: Path, http: Http, now: datetime, steps: tuple[int, ...], clock: Callable[[], datetime],
                   deadline: float | None, monotonic: Callable[[], float], root: Path) -> dict:
    """ECMWF with mirror fallback. The first answering mirror is chosen by a short probe; if it then
    becomes unavailable DURING the download (seen 19.12.2026: the AWS index answered while every GRIB
    range got 503), the call continues on the next mirror in ECMWF_MIRRORS while the time budget lasts.
    Each attempt reads all files of a run from ONE mirror; progress cached from another mirror is not
    mixed in (cache keys carry the full URL), so recorded URLs and ETag bindings stay exact."""
    mirror, notes = choose_ecmwf_mirror(http, now, steps)
    order = list(ECMWF_MIRRORS[ECMWF_MIRRORS.index(mirror):])
    tried: list[tuple[dict, SourceError | None, str]] = []
    res, err, usable = {}, None, False
    for i, m in enumerate(order):
        _ecmwf_active[0] = m
        try:
            res, err = _collect(out, "ecmwf", http, now, steps, clock, deadline, monotonic, root), None
        except BudgetExceeded:
            raise
        except SourceError as exc:
            res, err = {}, exc
        finally:
            _ecmwf_active[0] = ECMWF_BASE
        mirror = m
        unavailable = (err is not None and _unavailable(err)) or bool(res.get("unavailable"))
        if i == 0:
            usable = not unavailable  # first mirror: any non-outage outcome is reported exactly as before
        else:  # a fallback counts only if it stored, progressed or confirms nothing is missing
            usable = not unavailable and err is None and res.get("result") in ("stored", "partial", "unchanged")
        if usable:
            break
        tried.append((res, err, m))
        what = "unavailable" if unavailable else "no usable answer"
        notes.append(f"{m}: {what} ({str(err or res.get('error') or res.get('result'))[:160]})")
        if deadline is not None and monotonic() > deadline:
            break  # out of time: the remaining mirrors are tried on the next call
    if not usable:
        # no mirror gave a usable answer (W87-2): report progress if any mirror made some, else the
        # FIRST mirror's own outcome, so the primary evidence is kept
        res, err, mirror = next(((r, e, m) for r, e, m in tried if r.get("result") == "partial"), tried[0])
    if err is not None:
        if notes:
            raise SourceError(f"{err} [mirrors: {'; '.join(notes)}]"[:900]) from err
        raise err
    res.pop("unavailable", None)
    res["mirror"] = mirror
    if notes:
        res["mirror_notes"] = notes
    return res


def _collect(out: Path, source: str, http: Http, now: datetime, steps: tuple[int, ...],
             clock: Callable[[], datetime], deadline: float | None, monotonic: Callable[[], float],
             root: Path) -> dict:
    manifest_path = root / "manifest.json"
    manifest = _load(manifest_path)
    stored = {r["run"] for r in manifest.get("runs", [])}
    newest, missing = missing_runs(source, http, now, stored, steps)
    current = [r for r in missing if r == newest]  # the newest complete run, if not yet stored
    historical = [r for r in missing if newest is not None and r < newest][:MAX_HISTORICAL_PER_CALL]
    todo = current + historical
    if not todo:
        return {"source": source, "result": "unchanged" if stored else "no_complete_run"}
    done = []
    for run in todo:
        part_path = root / "partial" / f"{run:%Y%m%dT%H%MZ}.json"
        part = _load(part_path)
        if part.get("config") != cache_config(source):  # other decoder/points/format: start clean
            part = {"run": run.isoformat(), "first_started": now.isoformat(), "attempts": 0,
                    "config": cache_config(source), "objects": {}, "messages": {}}
        part["attempts"] += 1
        try:
            res = fetch_run(source, run, http, steps, cache=part["messages"], objects=part["objects"],
                            deadline=deadline, monotonic=monotonic)
        except Incomplete as exc:
            part["messages"] = {k: v for k, v in part["messages"].items() if v.get("validator")}
            part["last_error"] = str(exc)[:300]
            if part["messages"]:
                part_path.parent.mkdir(parents=True, exist_ok=True)
                part_path.write_text(json.dumps(part) + "\n")  # resumable progress (decoded points only)
            else:
                part_path.unlink(missing_ok=True)
            if exc.new == 0 or not part["messages"]:  # nothing new and kept in THIS attempt: a failure (W82-2)
                raise SourceError(f"no progress this attempt: {part['last_error']}") from exc
            if done:
                break  # the newest run is stored; the historical one resumes next time
            return {"source": source, "result": "partial", "run": run.isoformat(), "attempts": part["attempts"],
                    "new_messages": exc.new, "messages_kept": len(part["messages"]), "error": part["last_error"],
                    "bytes": http.bytes, "requests": http.requests, "unavailable": _unavailable(exc)}
        reused = len(res.messages) - res.new  # messages taken from earlier attempts, still version-valid
        retrieved = clock()  # after the LAST message of the run: the run is available only from now
        root.mkdir(parents=True, exist_ok=True)
        (root / "runs").mkdir(exist_ok=True)
        csv = res.frame.to_csv(index=False).encode()
        name = f"{run:%Y%m%dT%H%MZ}.csv.gz"
        with gzip.GzipFile(root / "runs" / name, "wb", mtime=0) as fh:
            fh.write(csv)
        evidence = json.dumps(res.messages, indent=0).encode()
        ev_name = f"{run:%Y%m%dT%H%MZ}.messages.json.gz"
        with gzip.GzipFile(root / "runs" / ev_name, "wb", mtime=0) as fh:
            fh.write(evidence)
        entry = dict(run=run.isoformat(), started=now.isoformat(), retrieved=retrieved.isoformat(),
                     published=res.published, file=f"runs/{name}", sha256=hashlib.sha256(csv).hexdigest(),
                     evidence=f"runs/{ev_name}", evidence_sha256=hashlib.sha256(evidence).hexdigest(),
                     steps=list(steps), cells=res.cells, messages=len(res.messages), flags=res.flags,
                     values=int(len(res.frame)), bytes=http.bytes, requests=http.requests,
                     backfilled=run < newest,  # historical: older than the newest complete run
                     attempts=part["attempts"], resumed_messages=reused, first_started=part["first_started"])
        if source == "ecmwf":
            entry["mirror"] = _ecmwf_active[0]  # where every byte of this run came from
        runs = [r for r in _load(manifest_path).get("runs", []) if r["run"] != entry["run"]] + [entry]
        manifest_path.write_text(json.dumps({"source": source, "runs": sorted(runs, key=lambda r: r["run"])},
                                            indent=1) + "\n")  # written per run: a later failure keeps it
        part_path.unlink(missing_ok=True)
        done.append(entry)
    first = done[0]
    return {"source": source, "result": "stored", "run": first["run"], "values": first["values"],
            "flags": len(first["flags"]), "newest_complete": newest.isoformat(),
            "backfilled": [e["run"] for e in done if e["backfilled"]],
            "bytes": http.bytes, "requests": http.requests}


def verify_stored(out: Path, source: str, run: datetime, http: Http, every: int = 1) -> dict:
    """READ-ONLY re-check of a stored run (owner request 11.12.2026): for every ``every``-th message in
    the run's provenance, the recorded byte range is fetched again and (1) its SHA-256 compared with
    the recorded one, so the check is about the very bytes that were decoded, then (2) its own GRIB
    metadata compared with the label it was stored under (check_meta). Nothing is written; a run
    whose provider object was republished or removed is reported as unverifiable, never as correct."""
    root = out / ROOT / source
    entry = next(r for r in _load(root / "manifest.json")["runs"] if r["run"] == run.isoformat())
    raw = gzip.decompress((root / entry["evidence"]).read_bytes())
    log = json.loads(raw)
    report = dict(source=source, run=run.isoformat(), messages=entry.get("messages"), checked=0, ok=0, mismatch=[],
                  bytes_changed=0, unavailable=0, evidence_error=None)
    # The provenance itself must be the one the manifest committed to, before any source byte is
    # fetched: a shortened or rewritten evidence log could otherwise hide records (QA 12.12.2026).
    problems = []
    if hashlib.sha256(raw).hexdigest() != entry.get("evidence_sha256"):
        problems.append("evidence digest differs from manifest evidence_sha256")
    if not isinstance(log, list) or len(log) != entry.get("messages"):
        problems.append(f"evidence has {len(log) if isinstance(log, list) else '?'} records, manifest says "
                        f"{entry.get('messages')}")
    table = root / entry["file"]
    if not table.exists() or hashlib.sha256(gzip.decompress(table.read_bytes())).hexdigest() != entry.get("sha256"):
        problems.append("stored table digest differs from manifest sha256")
    if problems:
        report["evidence_error"] = "; ".join(problems)
        return report  # nothing is reported as verified from provenance that is not the committed one
    for lg in log[::max(1, every)]:
        m = Message(lg["field"], lg["url"], lg["offset"], lg["length"], lg["step"],
                    tuple(lg["period"]) if lg["period"] else None)
        report["checked"] += 1
        try:
            body, hdrs = http.fetch(m.url, (m.offset, m.offset + m.length - 1))
        except SourceError:
            report["unavailable"] += 1
            continue
        if hashlib.sha256(body).hexdigest() != lg["sha256"]:
            report["bytes_changed"] += 1  # republished or removed: these bytes are not what was decoded
            continue
        try:
            check_range(body, hdrs, m)
            decode_points(body, m, source, run)
        except SourceError as exc:
            report["mismatch"].append(str(exc)[:300])
            continue
        report["ok"] += 1
    return report


def available_runs(out: Path, source: str):
    from forecasting.features import Run

    return [Run(datetime.fromisoformat(r["run"]), datetime.fromisoformat(r["retrieved"]))
            for r in _load(out / ROOT / source / "manifest.json").get("runs", [])]


def load_run(out: Path, source: str, run: datetime) -> pd.DataFrame:
    root = out / ROOT / source
    entry = next(r for r in _load(root / "manifest.json")["runs"] if r["run"] == run.isoformat())
    body = gzip.decompress((root / entry["file"]).read_bytes())
    if hashlib.sha256(body).hexdigest() != entry["sha256"]:
        raise SourceError("stored source table altered")
    df = pd.read_csv(pd.io.common.BytesIO(body))
    df["valid_utc"] = pd.to_datetime(df["valid_utc"], utc=True)
    return df


def utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)

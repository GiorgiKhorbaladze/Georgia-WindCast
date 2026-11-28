"""Power-system balance blocks of the GSE 3-minute export (same file as the wind aggregate).

Verified on a recorded file (15.11.2026 00:09): hydro + thermal + wind + solar = total generation.

Two interchange figures are derived from the same tie-line rows; both keep the raw rows:

* **GSE website display** (``import_gse`` / ``export_gse``, semantics ``DISPLAY_SEMANTICS``): the
  presentation algorithm of GSE's public website, read from its JavaScript on 28.11.2026
  (``PowerGrid-DM9clxfu.js``, Issue #74, fixtures in ``tests/fixtures/gse_display``). Per country
  block the value is the SUM of all P/MvAvr03m rows (subtotal and individual lines). The Russia
  import operand excludes the rows named Salkhino, Java and Nakaduli; the export side uses the
  UNADJUSTED Russia value. Displayed consumption = generation + import - export, a DERIVED figure,
  not the XML TOTAL CONSUMPTION. This is observed website behaviour, not a GSE settlement rule or
  a statement about physical national coverage.
* **Line-based gross flows** (``imports`` / ``exports``, parser /2): individual lines preferred
  over the subtotal. CORRECTION (28.11.2026): an earlier version of this docstring said this
  matches GSE's website (16.11.2026 22:39 comparison). The inspected site does not use it; on
  28.11.2026 19:57 it gives import 43.18 MW where the site shows 0. It is kept only as a
  diagnostic and for the published-difference check against the raw XML consumption.

Strict like the wind parser: defusedxml, embedded period checked by the caller, every required
block exactly once, every tie row of a known kind, the named Russia lines at most once each,
finite values within broad bounds. Missing tie blocks fail; nothing is treated as zero by default.
Quality codes are kept verbatim; their meaning is unpublished and not interpreted.
"""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from pathlib import Path

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
from app.ingestion.gse_parser import GseSchemaError, GseValueError, parse_export_time  # noqa: E402

BLOCKS = {  # field -> block name prefix (GSE pads names with spaces)
    "hydro": "TOTAL HYDRO STATIONS",
    "thermal": "TOTAL TERMAL STATIONS",
    "wind": "TOTAL WIND PLANTS",
    "solar": "TOTAL SUN PLANTS",
    "generation": "TOTAL GENERATION",
    "consumption": "TOTAL CONSUMPTION",
}
SOURCES = ("hydro", "thermal", "wind", "solar")
MIN_MW, MAX_MW = -500.0, 10000.0
BALANCE_PARSER_VERSION = "gse-balance-03m/3"  # /2 gross line flows; /3 raw tie rows + GSE display
DISPLAY_SEMANTICS = "gse-site-display/1"  # PowerGrid-DM9clxfu.js, 28.11.2026
TIE_BLOCKS = {  # country -> block name prefix; each exactly once
    "azerbaijan": "TOTAL AZERBAIJAN TIE LINES",
    "armenia": "TOTAL ARMENIA TIE LINES",
    "russia": "TOTAL RUSSIA TIE LINES",
    "turkey": "TOTAL TURKEY TIE LINES",
}
RUSSIA_EXCLUDED = ("Salkhino", "Java", "Nakaduli")  # excluded from the site's Russia IMPORT operand


@dataclass(frozen=True, slots=True)
class Balance:
    period_label_local: str
    hydro: float
    thermal: float
    wind: float
    solar: float
    generation: float
    consumption: float
    imports: float  # line-based gross import (diagnostic, parser /2 rule; NOT the GSE site figure)
    exports: float
    quality: str  # e.g. "hydro:SUB;thermal:SUB;wind:ACT;solar:SUB;generation:SUB;consumption:SUB"
    import_gse: float = 0.0  # GSE website display import (DISPLAY_SEMANTICS)
    export_gse: float = 0.0
    ties: str = ""  # raw tie rows, see encode_ties

    @property
    def consumption_gse(self) -> float:
        """DERIVED as on GSE's website: generation + import - export (not measured)."""
        return self.generation + self.import_gse - self.export_gse

    @property
    def net_interchange(self) -> float:
        """Derived: consumption - total generation (positive = net import)."""
        return self.consumption - self.generation


def parse_balance(payload: bytes):
    """Returns (label_utc, Balance). Raises GseSchemaError/GseValueError on any surprise."""
    try:
        root = SafeET.fromstring(payload)
    except DefusedXmlException as exc:
        raise GseSchemaError(f"forbidden XML construct: {type(exc).__name__}") from exc
    except SafeET.ParseError as exc:
        raise GseSchemaError(f"not well-formed XML: {exc}") from exc
    export = root.find("Export") if root.tag == "GSE" else None
    if export is None or (export.get("Period") or "").strip() != "03M":
        raise GseSchemaError("unexpected export header")
    label_local = (export.get("Time") or "").strip()
    label_utc = parse_export_time(label_local)

    values: dict[str, float] = {}
    quality: list[str] = []
    areas = list(root.iterfind("BLOCKS/BLOCK_AREA"))
    for field, prefix in BLOCKS.items():
        matches = [b for b in areas if (b.get("Name") or "").strip().startswith(prefix)]
        if len(matches) != 1:
            raise GseSchemaError(f"expected one {prefix!r} block, found {len(matches)}")
        rows = [ta for ta in matches[0].iterfind("TA")
                if (ta.get("EL") or "").strip() == "P" and (ta.get("IN") or "").strip() == "MvAvr03m"]
        if len(rows) != 1:
            raise GseSchemaError(f"expected one P/MvAvr03m row in {prefix!r}, found {len(rows)}")
        raw = (rows[0].get("VALUE") or "").strip()
        try:
            v = float(raw)
        except ValueError as exc:
            raise GseValueError(f"non-numeric {field} {raw!r}") from exc
        if not math.isfinite(v) or not MIN_MW <= v <= MAX_MW:
            raise GseValueError(f"implausible {field} {v}")
        values[field] = 0.0 if v == 0.0 else v
        quality.append(f"{field}:{(rows[0].get('QUALITY') or '').strip() or '?'}")
    imports, exports = _tie_flows(areas)
    ties = tuple(_reported_ties(areas))
    import_gse, export_gse = gse_display(ties)
    return label_utc, Balance(period_label_local=label_local, quality=";".join(quality),
                              imports=imports, exports=exports, import_gse=import_gse,
                              export_gse=export_gse, ties=encode_ties(ties), **values)


def gse_display(ties) -> tuple[float, float]:
    """(import, export) as GSE's public website computes them (observed 28.11.2026), from strict rows.

    A, M, R, T = sum of all rows of each country block; S, J, N = the Russia rows named Salkhino,
    Java, Nakaduli. import = sum(max(x, 0) for x in [A, M, R - (N + S + J), T]);
    export = sum(max(-x, 0) for x in [A, M, R, T]) with the UNADJUSTED R (asymmetry kept on purpose).
    """
    blocks = {c: 0.0 for c in TIE_BLOCKS}
    named = dict.fromkeys(RUSSIA_EXCLUDED, 0.0)
    for t in ties:
        country = t.country
        blocks[country] += t.mw
        if country == "russia" and not t.is_subtotal:
            key = next((n for n in RUSSIA_EXCLUDED if n.lower() == t.identifier.lower()), None)
            if key is not None:
                named[key] = t.mw
    a, m, r, tr = (blocks[c] for c in ("azerbaijan", "armenia", "russia", "turkey"))
    imp = sum(max(x, 0.0) for x in (a, m, r - sum(named.values()), tr))
    exp = sum(max(-x, 0.0) for x in (a, m, r, tr))
    return float(imp) + 0.0, float(exp) + 0.0


def encode_ties(ties) -> str:
    """Compact, lossless text of the raw tie rows: country/kind/B3=value@quality;..."""
    return ";".join(f"{t.country}/{'IntchSum' if t.is_subtotal else 'Intercha'}/{t.identifier}={t.mw!r}@{t.quality}"
                    for t in ties)


def decode_ties(text: str):
    out = []
    for item in filter(None, (text or "").split(";")):
        head, _, rest = item.partition("=")
        country, kind, ident = head.split("/", 2)
        value, _, quality = rest.rpartition("@")
        if country not in TIE_BLOCKS or kind not in ("IntchSum", "Intercha"):
            raise ValueError(f"bad tie record {item!r}")
        out.append(TieReading(TIE_BLOCKS[country], ident, kind == "IntchSum", float(value), quality, country))
    return tuple(out)


def line_net(ties) -> float:
    """Net tie flow with individual lines preferred over the subtotal (parser /2 rule), for the
    published-difference check against the RAW XML consumption only."""
    total = 0.0
    for country in TIE_BLOCKS:
        rows = [t for t in ties if t.country == country]
        lines = [t.mw for t in rows if not t.is_subtotal]
        total += sum(lines) if lines else sum(t.mw for t in rows)
    return total


@dataclass(frozen=True, slots=True)
class TieReading:
    block: str
    identifier: str
    is_subtotal: bool
    mw: float
    quality: str
    country: str = ""


def inspect_interchange(payload: bytes):
    """Return a source label and tie records for offline verification of authorized XML.

    The block and identifier are source strings, not a verified line-to-country registry.
    This diagnostic does not change the public collector or archive.
    """
    label, _ = parse_balance(payload)
    root = SafeET.fromstring(payload)
    return label, tuple(_reported_ties(list(root.iterfind("BLOCKS/BLOCK_AREA"))))


def _reported_ties(areas):
    """Every P/MvAvr03m row of the four tie blocks, strictly: each block exactly once, one subtotal
    per block, only IntchSum/Intercha rows, no repeated line names."""
    for country, prefix in TIE_BLOCKS.items():
        matches = [b for b in areas if (b.get("Name") or "").strip().startswith(prefix)]
        if len(matches) != 1:
            raise GseSchemaError(f"expected one {prefix!r} block, found {len(matches)}")
        name = (matches[0].get("Name") or "").strip()
        seen: set[str] = set()
        subtotals = 0
        for row in matches[0].iterfind("TA"):
            if (row.get("EL") or "").strip() != "P" or (row.get("IN") or "").strip() != "MvAvr03m":
                continue
            kind = (row.get("B2") or "").strip()
            if kind not in ("Intercha", "IntchSum"):
                raise GseSchemaError(f"unexpected tie row kind {kind!r} in {prefix!r}")
            ident = (row.get("B3") or "").strip()
            subtotals += kind == "IntchSum"
            if kind == "Intercha":
                if ident.lower() in seen:
                    raise GseSchemaError(f"duplicate tie line {ident!r} in {prefix!r}")
                seen.add(ident.lower())
            raw = (row.get("VALUE") or "").strip()
            try:
                value = float(raw)
            except ValueError as exc:
                raise GseValueError(f"non-numeric tie flow {raw!r}") from exc
            if not math.isfinite(value) or abs(value) > MAX_MW:
                raise GseValueError(f"implausible tie flow {value}")
            yield TieReading(name, ident, kind == "IntchSum", 0.0 if value == 0.0 else value,
                             (row.get("QUALITY") or "").strip(), country)
        if subtotals != 1:
            raise GseSchemaError(f"expected one IntchSum row in {prefix!r}, found {subtotals}")


def _tie_flows(areas) -> tuple[float, float]:
    """Gross import and export (MW) over all tie-line blocks; individual lines preferred."""
    blocks = [b for b in areas if "TIE LINES" in (b.get("Name") or "")]
    if not blocks:
        raise GseSchemaError("no tie-line blocks")
    flows: list[float] = []
    for b in blocks:
        rows = [ta for ta in b.iterfind("TA")
                if (ta.get("EL") or "").strip() == "P" and (ta.get("IN") or "").strip() == "MvAvr03m"]
        lines = [ta for ta in rows if (ta.get("B2") or "").strip() == "Intercha"]
        sums = [ta for ta in rows if (ta.get("B2") or "").strip() == "IntchSum"]
        for ta in (lines or sums):
            raw = (ta.get("VALUE") or "").strip()
            try:
                v = float(raw)
            except ValueError as exc:
                raise GseValueError(f"non-numeric tie flow {raw!r}") from exc
            if not math.isfinite(v) or abs(v) > MAX_MW:
                raise GseValueError(f"implausible tie flow {v}")
            flows.append(v)
    return float(sum(v for v in flows if v > 0)), float(-sum(v for v in flows if v < 0))

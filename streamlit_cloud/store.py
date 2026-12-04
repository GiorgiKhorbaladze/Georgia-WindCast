"""Durable GSE history as daily CSV files (the ``data`` branch), shared by collector and app.

Layout: ``gse/YYYY/MM/YYYY-MM-DD.csv`` keyed by the UTC date of the source label, plus
``status/gse_collector.json``. One row per 3-minute period. Rows are written only from payloads
that passed the production parser and label validation; nothing is interpolated or estimated.
"""

from __future__ import annotations

import csv
import io
from dataclasses import asdict, dataclass, fields
from datetime import UTC, date, datetime

COLUMNS = (
    "period_label_utc",
    "period_label_local",
    "value_mw",
    "quality",
    "retrieved_at_utc",
    "payload_sha256",
    "parser_version",
    "revision",
)


@dataclass(frozen=True, slots=True)
class Record:
    period_label_utc: datetime
    period_label_local: str
    value_mw: float
    quality: str
    retrieved_at_utc: datetime
    payload_sha256: str
    parser_version: str
    revision: int = 0


class StoreFormatError(ValueError):
    code = "store_format_error"


def day_path(day: date) -> str:
    return f"gse/{day:%Y}/{day:%m}/{day.isoformat()}.csv"


def _ts(raw: str) -> datetime:
    value = datetime.fromisoformat(raw)
    if value.tzinfo is None:
        raise StoreFormatError(f"naive timestamp {raw!r}")
    return value.astimezone(UTC)


def parse_day_csv(text: str) -> list[Record]:
    reader = csv.DictReader(io.StringIO(text))
    if tuple(reader.fieldnames or ()) != COLUMNS:
        raise StoreFormatError(f"unexpected columns {reader.fieldnames!r}")
    out = []
    for row in reader:
        try:
            out.append(
                Record(
                    period_label_utc=_ts(row["period_label_utc"]),
                    period_label_local=row["period_label_local"],
                    value_mw=float(row["value_mw"]),
                    quality=row["quality"],
                    retrieved_at_utc=_ts(row["retrieved_at_utc"]),
                    payload_sha256=row["payload_sha256"],
                    parser_version=row["parser_version"],
                    revision=int(row["revision"]),
                )
            )
        except (KeyError, ValueError) as exc:
            raise StoreFormatError(f"bad row {row!r}: {exc}") from exc
    labels = [r.period_label_utc for r in out]
    if len(labels) != len(set(labels)):
        raise StoreFormatError("duplicate period labels")
    return sorted(out, key=lambda r: r.period_label_utc)


def render_day_csv(records: list[Record]) -> str:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator="\n")
    writer.writeheader()
    for r in sorted(records, key=lambda r: r.period_label_utc):
        row = asdict(r)
        row["period_label_utc"] = r.period_label_utc.isoformat()
        row["retrieved_at_utc"] = r.retrieved_at_utc.isoformat()
        row["value_mw"] = repr(r.value_mw)
        writer.writerow(row)
    return buf.getvalue()


def merge(existing: list[Record], new: Record) -> tuple[list[Record], str]:
    """Idempotent upsert by label. Returns (records, "inserted" | "unchanged" | "revised")."""
    by_label = {r.period_label_utc: r for r in existing}
    old = by_label.get(new.period_label_utc)
    if old is None:
        by_label[new.period_label_utc] = new
        outcome = "inserted"
    elif old.payload_sha256 == new.payload_sha256:
        return existing, "unchanged"
    else:  # GSE republished different bytes for a period: keep the latest, count the revision
        by_label[new.period_label_utc] = Record(
            **{f.name: getattr(new, f.name) for f in fields(Record) if f.name != "revision"},
            revision=old.revision + 1,
        )
        outcome = "revised"
    return sorted(by_label.values(), key=lambda r: r.period_label_utc), outcome


# ---------------------------------------------------------------------------- system balance

BALANCE_COLUMNS_V1 = (
    "period_label_utc", "period_label_local", "hydro_mw", "thermal_mw", "wind_mw", "solar_mw",
    "generation_mw", "consumption_mw", "quality", "retrieved_at_utc", "payload_sha256", "parser_version",
)
BALANCE_COLUMNS_V2 = BALANCE_COLUMNS_V1[:8] + ("import_mw", "export_mw") + BALANCE_COLUMNS_V1[8:]
# v3 (Issue #74): column names say which semantics they carry. consumption_xml_mw is the raw XML
# TOTAL CONSUMPTION; *_gse_display_mw follow GSE's public website (balance.DISPLAY_SEMANTICS), the
# consumption there being DERIVED; *_lines_mw are the parser /2 line-based gross flows (diagnostic).
# v1/v2 rows are read unchanged: their import/export are line-based, never relabelled as GSE display.
BALANCE_COLUMNS = (
    "period_label_utc", "period_label_local", "hydro_mw", "thermal_mw", "wind_mw", "solar_mw",
    "generation_mw", "consumption_xml_mw", "import_gse_display_mw", "export_gse_display_mw",
    "consumption_gse_display_mw", "display_semantics", "import_lines_mw", "export_lines_mw", "ties",
    "quality", "retrieved_at_utc", "payload_sha256", "parser_version",
)
_SOURCE = ("hydro_mw", "thermal_mw", "wind_mw", "solar_mw", "generation_mw")
_OPTIONAL = ("import_mw", "export_mw", "consumption_gse_mw", "import_lines_mw", "export_lines_mw")


@dataclass(frozen=True, slots=True)
class BalanceRecord:
    period_label_utc: datetime
    period_label_local: str
    hydro_mw: float
    thermal_mw: float
    wind_mw: float
    solar_mw: float
    generation_mw: float
    consumption_mw: float  # RAW XML TOTAL CONSUMPTION, as published
    quality: str
    retrieved_at_utc: datetime
    payload_sha256: str
    parser_version: str
    import_mw: float | None = None  # GSE website display; None = semantics unavailable (legacy row)
    export_mw: float | None = None
    consumption_gse_mw: float | None = None  # DERIVED: generation + import - export (GSE website)
    display_semantics: str = ""  # balance.DISPLAY_SEMANTICS, or "" for legacy rows
    import_lines_mw: float | None = None  # parser /2 line-based gross flows (diagnostic)
    export_lines_mw: float | None = None
    ties: str = ""  # raw tie rows (balance.encode_ties); "" when not stored

    def __post_init__(self) -> None:
        """Compatibility adapter (QA W75-3): a writer from before #75 (pre-v3 collector) passes its
        line-based gross flows as import_mw/export_mw without display semantics. Such values are
        line-based, never GSE-display: they are moved to import_lines_mw/export_lines_mw."""
        if not self.display_semantics and (self.import_mw is not None or self.export_mw is not None):
            if self.import_lines_mw is None and self.export_lines_mw is None:
                object.__setattr__(self, "import_lines_mw", self.import_mw)
                object.__setattr__(self, "export_lines_mw", self.export_mw)
            object.__setattr__(self, "import_mw", None)
            object.__setattr__(self, "export_mw", None)
            object.__setattr__(self, "consumption_gse_mw", None)

    @property
    def has_display(self) -> bool:
        return bool(self.display_semantics) and self.import_mw is not None and self.export_mw is not None


def balance_day_path(day: date) -> str:
    return f"balance/{day:%Y}/{day:%m}/{day.isoformat()}.csv"


def _opt(row: dict, key: str) -> float | None:
    v = row.get(key)
    return float(v) if v not in (None, "") else None


def parse_balance_csv(text: str) -> list[BalanceRecord]:
    reader = csv.DictReader(io.StringIO(text))
    cols = tuple(reader.fieldnames or ())
    if cols not in (BALANCE_COLUMNS, BALANCE_COLUMNS_V2, BALANCE_COLUMNS_V1):
        raise StoreFormatError(f"unexpected balance columns {reader.fieldnames!r}")
    out = []
    for row in reader:
        try:
            if cols == BALANCE_COLUMNS:
                extra = dict(consumption_mw=float(row["consumption_xml_mw"]),
                             import_mw=_opt(row, "import_gse_display_mw"), export_mw=_opt(row, "export_gse_display_mw"),
                             consumption_gse_mw=_opt(row, "consumption_gse_display_mw"),
                             display_semantics=row["display_semantics"], import_lines_mw=_opt(row, "import_lines_mw"),
                             export_lines_mw=_opt(row, "export_lines_mw"), ties=row["ties"])
                if extra["display_semantics"] and None in (extra["import_mw"], extra["export_mw"], extra["consumption_gse_mw"]):
                    raise ValueError("display semantics without display values")
            else:  # v1/v2: legacy, line-based flows only
                extra = dict(consumption_mw=float(row["consumption_mw"]),
                             import_lines_mw=_opt(row, "import_mw"), export_lines_mw=_opt(row, "export_mw"))
            out.append(BalanceRecord(
                period_label_utc=_ts(row["period_label_utc"]), period_label_local=row["period_label_local"],
                **{k: float(row[k]) for k in _SOURCE},
                quality=row["quality"], retrieved_at_utc=_ts(row["retrieved_at_utc"]),
                payload_sha256=row["payload_sha256"], parser_version=row["parser_version"], **extra))
        except (KeyError, ValueError) as exc:
            raise StoreFormatError(f"bad balance row {row!r}: {exc}") from exc
    labels = [r.period_label_utc for r in out]
    if len(labels) != len(set(labels)):
        raise StoreFormatError("duplicate balance labels")
    return sorted(out, key=lambda r: r.period_label_utc)


def render_balance_csv(records: list[BalanceRecord]) -> str:
    """Always the current (v3) layout; legacy rows keep empty display columns."""
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=BALANCE_COLUMNS, lineterminator="\n")
    writer.writeheader()
    for r in sorted(records, key=lambda r: r.period_label_utc):
        f = lambda v: "" if v is None else repr(v)  # noqa: E731
        writer.writerow({
            "period_label_utc": r.period_label_utc.isoformat(), "period_label_local": r.period_label_local,
            **{k: repr(getattr(r, k)) for k in _SOURCE}, "consumption_xml_mw": repr(r.consumption_mw),
            "import_gse_display_mw": f(r.import_mw), "export_gse_display_mw": f(r.export_mw),
            "consumption_gse_display_mw": f(r.consumption_gse_mw), "display_semantics": r.display_semantics,
            "import_lines_mw": f(r.import_lines_mw), "export_lines_mw": f(r.export_lines_mw), "ties": r.ties,
            "quality": r.quality, "retrieved_at_utc": r.retrieved_at_utc.isoformat(),
            "payload_sha256": r.payload_sha256, "parser_version": r.parser_version})
    return buf.getvalue()


def balance_record(label: datetime, b, retrieved: datetime, digest: str) -> BalanceRecord:
    """One stored row from a parsed balance.Balance (same payload, same label as the wind record).

    Accepts a pre-#75 Balance too (no GSE-display fields): it is stored as a legacy, line-based row
    under that parser's version, so a rollback build that keeps this store.py stays writable."""
    import balance as _balance

    version = getattr(_balance, "BALANCE_PARSER_VERSION", "")
    display = getattr(_balance, "DISPLAY_SEMANTICS", None)
    if display is None or not hasattr(b, "import_gse"):
        return BalanceRecord(label, b.period_label_local, b.hydro, b.thermal, b.wind, b.solar, b.generation,
                             b.consumption, b.quality, retrieved, digest, version,
                             import_lines_mw=getattr(b, "imports", None), export_lines_mw=getattr(b, "exports", None))
    return BalanceRecord(label, b.period_label_local, b.hydro, b.thermal, b.wind, b.solar, b.generation,
                         b.consumption, b.quality, retrieved, digest, version,
                         import_mw=b.import_gse, export_mw=b.export_gse, consumption_gse_mw=b.consumption_gse,
                         display_semantics=display, import_lines_mw=b.imports, export_lines_mw=b.exports,
                         ties=b.ties)


def merge_balance(existing: list[BalanceRecord], new: BalanceRecord) -> tuple[list[BalanceRecord], bool]:
    """Upsert by label; returns (records, changed). Same bytes and parser = unchanged (idempotent);
    new bytes or a newer parser replace the row. Replaced rows stay in the data branch's git history;
    a legacy row is only ever replaced from a genuinely re-fetched payload, never recomputed."""
    by_label = {r.period_label_utc: r for r in existing}
    old = by_label.get(new.period_label_utc)
    same_bytes = old is not None and old.payload_sha256 == new.payload_sha256
    if same_bytes and old.parser_version == new.parser_version and old.has_display == new.has_display:
        return existing, False
    # (a legacy row written by a rollback collector under the current parser version is upgraded
    # when the forward collector re-parses the same bytes with display semantics)
    if old is not None and old.payload_sha256 == new.payload_sha256 and old.has_display and not new.has_display:
        return existing, False  # same bytes parsed by an older parser (rollback build): never drop display data
    by_label[new.period_label_utc] = new
    return sorted(by_label.values(), key=lambda r: r.period_label_utc), True

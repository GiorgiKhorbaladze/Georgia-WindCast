"""Commit-reveal storage for live Day-Ahead forecasts (owner decision 18.12.2026).

Problem: forecast-data is a PUBLIC branch. Live Day-Ahead forecasts must be fixed and provably
unaltered from their issue time (12:00 Asia/Tbilisi), yet their MW values for future hours must not
be public before the delivery day has ended. No private repository and no paid service is used.

Mechanism (details and trust model: docs/forecasting/day-ahead-commit-reveal.md)

* Issue (12:00 local): the 24 hourly MW values of every model, with all provenance, form one
  CANONICAL plaintext (sorted-key compact JSON, fixed 4-decimal MW strings, a 32-byte random salt).
  Published at once in ``day_ahead/sealed/<target>.json``: a header WITHOUT any MW value (issue
  time, cutoff, models, target hours, provenance, ``commitment_sha256`` = SHA-256 of the plaintext)
  and the plaintext encrypted with AES-256-GCM, the header bound as associated data.
* The encryption key of a day is derived, never stored: ``HMAC-SHA256(master, label | target)``.
  ``master`` is the GitHub Actions secret ``DAY_AHEAD_SEAL_KEY`` (64 hex characters). Publishing one
  day's key therefore reveals that day only, never the master or another day.
* Reveal (after the delivery day has ended, + ``REVEAL_GRACE``): the day key is derived, the
  ciphertext decrypted (AES-GCM authenticates ciphertext AND header), the plaintext's SHA-256
  checked against the commitment published at issue, and only then are the exact plaintext
  (``day_ahead/revealed/<target>.json``), the day key (``day_ahead/keys/<target>.json``) and the
  ledger records (``day_ahead/live/``, read by the evaluation) written.
* Anyone can verify without the master (``verify``): SHA-256(revealed) == commitment, decrypt with
  the published day key == revealed bytes, ledger records == revealed records.

Nothing here is ever rewritten: a sealed file exists at most once per target day, the first one
that reached the remote is the forecast; reveal is idempotent and refuses on any mismatch.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd

from forecasting import day_ahead as da

SEAL_CONTRACT = "day-ahead-sealed/1"
SEALED = Path("day_ahead") / "sealed"
REVEALED = Path("day_ahead") / "revealed"
KEYS = Path("day_ahead") / "keys"
KEY_ENV = "DAY_AHEAD_SEAL_KEY"
KDF_LABEL = "windcast/day-ahead-key/1"
KEY_ID_LABEL = b"windcast/day-ahead-key-id/1|"
REVEAL_GRACE = timedelta(hours=1)  # after the end of the delivery day (local midnight)
CIPHER = "AES-256-GCM"


class SealError(RuntimeError):
    pass


# ----------------------------------------------------------------------------- keys
def load_master(environ: dict | None = None) -> bytes | None:
    """The master secret from the environment (64 hex characters = 32 bytes), else None.
    A malformed value is an error, never silently replaced."""
    raw = (environ if environ is not None else os.environ).get(KEY_ENV)
    if not raw:
        return None
    raw = raw.strip()
    try:
        key = bytes.fromhex(raw)
    except ValueError as exc:
        raise SealError(f"{KEY_ENV} is not hexadecimal") from exc
    if len(key) != 32:
        raise SealError(f"{KEY_ENV} must be 32 bytes (64 hex characters), got {len(key)}")
    return key


def key_id(master: bytes) -> str:
    """A public identifier of the master (detects a lost or rotated key; reveals nothing usable)."""
    return hashlib.sha256(KEY_ID_LABEL + master).hexdigest()[:16]


def day_key(master: bytes, target_date: str) -> bytes:
    return hmac.new(master, f"{KDF_LABEL}|{target_date}".encode(), hashlib.sha256).digest()


# ----------------------------------------------------------------------------- canonical form
def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode()


def canonical_record(rec: dict) -> dict:
    """A ledger record with MW values as fixed 4-decimal strings (no float formatting ambiguity)."""
    out = dict(rec)
    out["hours"] = [{**h, "mw": f"{float(h['mw']):.4f}"} for h in rec["hours"]]
    return out


def ledger_record(rec: dict) -> dict:
    """The canonical record as the evaluation reads it (MW back to float)."""
    out = dict(rec)
    out["hours"] = [{**h, "mw": float(h["mw"])} for h in rec["hours"]]
    return out


def reveal_not_before(target_date: str) -> pd.Timestamp:
    end = pd.Timestamp(date.fromisoformat(target_date) + timedelta(days=1), tz=da.TZ).tz_convert("UTC")
    return end + pd.Timedelta(REVEAL_GRACE)


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _header_aad(sealed: dict) -> bytes:
    return canonical({k: v for k, v in sealed.items() if k != "ciphertext_b64"})


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


# ----------------------------------------------------------------------------- issue
def seal(prepared: dict, out_dir: Path, master: bytes | None, provenance: dict,
         rng=os.urandom) -> dict:
    """Seal the forecasts of ``prepared`` (day_ahead.prepare_live result "ready").

    Fail closed: without a master key nothing is written. Never overwrites: if the target day
    already has a sealed file, the existing one stands ("already_issued")."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    if prepared.get("result") != "ready":
        return {k: v for k, v in prepared.items() if k in ("result", "scheduled_issue_utc", "issued_at_utc")}
    if master is None:
        return {"result": "refused_no_key", "detail": f"{KEY_ENV} is not set; nothing was written"}
    issue_day: date = prepared["issue_day"]
    target = (issue_day + timedelta(days=1)).isoformat()
    path = out_dir / SEALED / f"{target}.json"
    if path.exists():
        return {"result": "already_issued", "target_date": target}
    forecasts = prepared["forecasts"]
    if not forecasts:
        return {"result": "no_forecast", "target_date": target, "notes": prepared.get("notes")}
    records = [canonical_record(f.record()) for f in sorted(forecasts, key=lambda f: f.model_id)]
    plaintext = canonical({"contract": SEAL_CONTRACT, "target_date": target, "salt_b64": _b64(rng(32)),
                           "records": records})
    hours = da.delivery_hours(issue_day)
    header = {
        "contract": SEAL_CONTRACT, "forecast_contract": da.CONTRACT, "target_date": target,
        "issue_day": issue_day.isoformat(), "timezone": "Asia/Tbilisi",
        "scheduled_issue_utc": prepared["scheduled"].isoformat(),
        "issued_at_utc": prepared["issued_at"].isoformat(), "timing": prepared["timing"],
        "data_cutoff_utc": prepared["cutoff"].isoformat(),
        "target_hours_utc": [h.isoformat() for h in hours], "resolution": "hourly mean MW",
        "models": [{"model_id": r["model_id"], "model_version": r["model_version"], "forecast_id": r["forecast_id"],
                    "inputs_sha256": r["inputs_sha256"], "weather": r["weather"]} for r in records],
        "provenance": provenance,
        "commitment_sha256": hashlib.sha256(plaintext).hexdigest(),
        "key_id": key_id(master), "kdf": f"HMAC-SHA256(master, '{KDF_LABEL}|<target_date>')",
        "cipher": CIPHER, "nonce_b64": _b64(rng(12)),
        "reveal_not_before_utc": reveal_not_before(target).isoformat(),
    }
    ct = AESGCM(day_key(master, target)).encrypt(base64.b64decode(header["nonce_b64"]), plaintext, canonical(header))
    sealed = {**header, "ciphertext_b64": _b64(ct)}
    _write_atomic(path, json.dumps(sealed, indent=1, sort_keys=True).encode() + b"\n")
    return {"result": "sealed", "target_date": target, "timing": prepared["timing"], "models": len(records),
            "issued_at_utc": header["issued_at_utc"], "data_cutoff_utc": header["data_cutoff_utc"],
            "commitment_sha256": header["commitment_sha256"], "path": str(path.relative_to(out_dir))}


# ----------------------------------------------------------------------------- reveal
def _open(sealed: dict, key: bytes) -> bytes:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    try:
        return AESGCM(key).decrypt(base64.b64decode(sealed["nonce_b64"]), base64.b64decode(sealed["ciphertext_b64"]),
                                   _header_aad(sealed))
    except InvalidTag as exc:
        raise SealError("authentication failed: ciphertext or header changed, or wrong key") from exc


def _check_plaintext(sealed: dict, plaintext: bytes) -> list[dict]:
    if hashlib.sha256(plaintext).hexdigest() != sealed["commitment_sha256"]:
        raise SealError("plaintext SHA-256 differs from the commitment published at issue")
    body = json.loads(plaintext)
    recs = body["records"]
    if body.get("target_date") != sealed["target_date"] or body.get("contract") != SEAL_CONTRACT:
        raise SealError("plaintext target or contract differs from the header")
    want = {m["forecast_id"] for m in sealed["models"]}
    if {r["forecast_id"] for r in recs} != want:
        raise SealError("plaintext models differ from the header")
    for r in recs:
        if (r["issued_at_utc"] != sealed["issued_at_utc"] or r["data_cutoff_utc"] != sealed["data_cutoff_utc"]
                or r["target_date"] != sealed["target_date"] or r["kind"] != "live"
                or [h["start_utc"] for h in r["hours"]] != sealed["target_hours_utc"]):
            raise SealError(f"record {r['forecast_id']} differs from the header")
    return recs


def _ledger_conflicts(out_dir: Path, recs: list[dict]) -> str | None:
    """A ledger record that already exists for one of these forecast_ids with different content
    (written without a reveal): never accepted, never overwritten; the day is refused."""
    want = {r["forecast_id"]: ledger_record(r) for r in recs}
    bad = sorted({r["forecast_id"] for r in da.read_ledger(out_dir) if r["forecast_id"] in want and r != want[r["forecast_id"]]})
    return f"ledger already holds different records for {', '.join(bad)}" if bad else None


def reveal(out_dir: Path, master: bytes | None, now: datetime) -> dict:
    """Reveal every sealed day whose delivery day has ended. Idempotent; refuses on any mismatch and
    then writes nothing for that day (the sealed file is never altered or replaced)."""
    now_ts = pd.Timestamp(now)
    results = []
    for path in sorted((out_dir / SEALED).glob("*.json")):
        sealed = json.loads(path.read_text(encoding="utf-8"))
        target = sealed["target_date"]
        rev, keyf = out_dir / REVEALED / f"{target}.json", out_dir / KEYS / f"{target}.json"
        if now_ts < pd.Timestamp(sealed["reveal_not_before_utc"]):
            results.append({"target_date": target, "result": "not_yet"})
            continue
        if rev.exists() and keyf.exists():
            # finish a reveal interrupted after the plaintext and key were written (ledger is idempotent)
            recs = _check_plaintext(sealed, rev.read_bytes())
            clash = _ledger_conflicts(out_dir, recs)
            if clash:
                results.append({"target_date": target, "result": "refused", "detail": clash})
                continue
            n = da.append_ledger(out_dir, [ledger_record(r) for r in recs])
            results.append({"target_date": target, "result": "already_revealed" if n == 0 else "completed",
                            "records": n})
            continue
        if master is None:
            results.append({"target_date": target, "result": "no_key"})
            continue
        if sealed["key_id"] != key_id(master):
            results.append({"target_date": target, "result": "key_mismatch",
                            "detail": "sealed with another master key (lost or rotated): cannot be revealed"})
            continue
        k = day_key(master, target)
        try:
            plaintext = _open(sealed, k)
            recs = _check_plaintext(sealed, plaintext)
            clash = _ledger_conflicts(out_dir, recs)
            if clash:
                raise SealError(clash)
        except SealError as exc:
            results.append({"target_date": target, "result": "refused", "detail": str(exc)})
            continue
        _write_atomic(rev, plaintext)
        _write_atomic(keyf, json.dumps({"target_date": target, "key_id": sealed["key_id"], "day_key_hex": k.hex(),
                                        "commitment_sha256": sealed["commitment_sha256"],
                                        "revealed_at_utc": now_ts.isoformat()}, indent=1, sort_keys=True).encode() + b"\n")
        n = da.append_ledger(out_dir, [ledger_record(r) for r in recs])
        results.append({"target_date": target, "result": "revealed", "records": n})
    counts: dict = {}
    for r in results:
        counts[r["result"]] = counts.get(r["result"], 0) + 1
    return {"result": "reveal", "counts": counts, "days": results}


# ----------------------------------------------------------------------------- public verification
def verify(out_dir: Path, now: datetime, overdue_after: timedelta = timedelta(hours=48)) -> dict:
    """What anyone can check WITHOUT the master key. ``ok`` is False on any of:

    * a revealed plaintext, day key or ledger record of a day BEFORE its reveal time (premature);
    * a day key without a revealed plaintext, a plaintext without its key, or a revealed day
      whose ledger records are missing (partial reveal: reported, completed by the next reveal);
    * a revealed plaintext that does not hash to the commitment or that the published key does
      not decrypt to, or any ledger record that differs from the revealed plaintext;
    * a live ledger record that does not belong to a successfully verified revealed day (a header
      listing its forecast_id is NOT enough), or the same forecast_id more than once;
    * a sealed day still unrevealed ``overdue_after`` after its reveal time."""
    now_ts = pd.Timestamp(now)
    problems, days = [], []
    lines = da.read_ledger(out_dir)
    by_id: dict[str, list[dict]] = {}
    for r in lines:
        by_id.setdefault(r["forecast_id"], []).append(r)
    for fid, rs in by_id.items():
        if len(rs) > 1:
            problems.append(f"forecast_id {fid} appears {len(rs)} times in the live ledger"
                            + ("" if all(x == rs[0] for x in rs) else " with conflicting content"))
    verified_ids: set[str] = set()
    for path in sorted((out_dir / SEALED).glob("*.json")):
        sealed = json.loads(path.read_text(encoding="utf-8"))
        target = sealed["target_date"]
        ids = [m["forecast_id"] for m in sealed["models"]]
        rev, keyf = out_dir / REVEALED / f"{target}.json", out_dir / KEYS / f"{target}.json"
        allowed = pd.Timestamp(sealed["reveal_not_before_utc"])
        in_ledger = [fid for fid in ids if fid in by_id]
        day_problems = []
        if now_ts < allowed and (rev.exists() or keyf.exists() or in_ledger):
            day_problems.append("published before its reveal time "
                                + ", ".join(n for n, x in (("plaintext", rev.exists()), ("day key", keyf.exists()),
                                                           ("ledger records", bool(in_ledger))) if x))
        if not rev.exists():
            if keyf.exists():
                day_problems.append("day key published without the revealed plaintext")
            if in_ledger:
                day_problems.append(f"{len(in_ledger)} ledger records without a revealed plaintext")
            overdue = now_ts >= allowed + pd.Timedelta(overdue_after)
            state = "failed" if day_problems else ("overdue" if overdue else "sealed")
            if overdue:
                day_problems.append(f"not revealed {overdue_after} after its reveal time")
        else:
            try:
                plaintext = rev.read_bytes()
                recs = _check_plaintext(sealed, plaintext)
                if not keyf.exists():
                    raise SealError("partial reveal: plaintext published, day key missing")
                k = bytes.fromhex(json.loads(keyf.read_text(encoding="utf-8"))["day_key_hex"])
                if _open(sealed, k) != plaintext:
                    raise SealError("decrypted ciphertext differs from the revealed plaintext")
                for r in recs:
                    got = by_id.get(r["forecast_id"], [])
                    if not got:
                        raise SealError(f"partial reveal: ledger record {r['forecast_id']} missing")
                    if any(x != ledger_record(r) for x in got):
                        raise SealError(f"ledger record {r['forecast_id']} differs from the revealed plaintext")
            except (SealError, ValueError, KeyError) as exc:
                day_problems.append(str(exc))
            else:
                if not day_problems:
                    verified_ids |= set(ids)
            state = "failed" if day_problems else "verified"
        days.append({"target_date": target, "state": state, **({"detail": "; ".join(day_problems)} if day_problems else {})})
        problems += [f"{target}: {p}" for p in day_problems]
    unverified = sorted({r["forecast_id"] for r in lines if r.get("kind") == "live"} - verified_ids)
    if unverified:
        problems.append(f"{len(unverified)} live ledger records not backed by a verified revealed commitment")
    return {"ok": not problems, "problems": problems, "days": days, "unverified_live_records": len(unverified)}

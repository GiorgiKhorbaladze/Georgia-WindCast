"""Commit-reveal storage of live Day-Ahead forecasts (owner decision 18.12.2026).

Covers the owner's acceptance list: early disclosure, altered files, lost key, repeated runs, late
issue, failed push and recovery, plus provenance and public verification. Synthetic GSE fixtures
(test_day_ahead), numpy baselines only; offline. The master keys below are TEST constants."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

pytest.importorskip("cryptography")

from forecasting import day_ahead as da  # noqa: E402
from forecasting import day_ahead_seal as ds  # noqa: E402

from test_day_ahead import ROOT, obs_from, wind  # noqa: E402

MASTER = bytes(range(32))  # test only
OTHER = bytes(range(1, 33))  # test only
ISSUE = datetime(2026, 11, 8, 8, 5, tzinfo=UTC)  # 12:05 Tbilisi
TARGET = "2026-11-09"
REVEAL_AT = datetime(2026, 11, 9, 21, 17, tzinfo=UTC)  # 01:17 Tbilisi on 10.11
PROV = {"code_sha": "test", "data_branch_commit": "abc", "workflow_run_id": None}


def prepared(now=ISSUE, clock=None, o=None):
    o = o if o is not None else obs_from(wind(10))
    return da.prepare_live(o, now, lambda: clock or now, [], [], None, None, None)


def issue(out, now=ISSUE, clock=None, master=MASTER, o=None, rng=None):
    kw = {"rng": rng} if rng else {}
    return ds.seal(prepared(now, clock, o), out, master, PROV, **kw)


def files(out: Path) -> dict:
    return {str(p.relative_to(out)): p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file()}


def sealed_path(out):
    return out / ds.SEALED / f"{TARGET}.json"


# ------------------------------------------------------------------ issue: what is public at once
def test_sealed_file_has_provenance_and_commitment_but_no_mw(tmp_path):
    r = issue(tmp_path)
    assert r["result"] == "sealed" and r["timing"] == "on_time" and r["models"] == 2  # persistence, climatology
    raw = sealed_path(tmp_path).read_text()
    s = json.loads(raw)
    assert '"mw"' not in raw and "hours" not in s  # no MW value and no hourly record before the reveal
    assert s["issued_at_utc"] == "2026-11-08T08:05:00+00:00" and s["scheduled_issue_utc"] == "2026-11-08T08:00:00+00:00"
    assert s["data_cutoff_utc"] and len(s["target_hours_utc"]) == 24 and s["target_hours_utc"][0] == "2026-11-08T20:00:00+00:00"
    assert {m["model_version"] for m in s["models"]} == {"day-ahead/1:persistence", "day-ahead/1:climatology"}
    assert all(len(m["inputs_sha256"]) == 64 for m in s["models"]) and s["provenance"] == PROV
    assert s["reveal_not_before_utc"] == "2026-11-09T21:00:00+00:00"  # end of 09.11 Tbilisi + 1 h
    assert s["cipher"] == "AES-256-GCM" and s["key_id"] == ds.key_id(MASTER)
    assert not (tmp_path / da.LEDGER).exists() and not (tmp_path / ds.REVEALED).exists()


def test_ciphertext_does_not_open_without_the_day_key(tmp_path):
    issue(tmp_path)
    s = json.loads(sealed_path(tmp_path).read_text())
    for wrong in (ds.day_key(OTHER, TARGET), ds.day_key(MASTER, "2026-11-10"), MASTER):
        with pytest.raises(ds.SealError, match="authentication failed"):
            ds._open(s, wrong)


def test_plaintext_is_salted_so_the_commitment_cannot_be_guessed(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    issue(a)
    issue(b)  # identical forecasts, fresh salt
    sa, sb = (json.loads(sealed_path(x).read_text()) for x in (a, b))
    assert sa["commitment_sha256"] != sb["commitment_sha256"]


# ------------------------------------------------------------------ early disclosure
def test_no_reveal_before_the_delivery_day_has_ended(tmp_path):
    issue(tmp_path)
    before = files(tmp_path)
    for t in (ISSUE + timedelta(hours=1), datetime(2026, 11, 9, 19, 59, tzinfo=UTC),  # last delivery hour running
              datetime(2026, 11, 9, 20, 30, tzinfo=UTC)):  # day over, grace not yet
        rep = ds.reveal(tmp_path, MASTER, t)
        assert rep["days"] == [{"target_date": TARGET, "result": "not_yet"}]
    assert files(tmp_path) == before and da.read_ledger(tmp_path) == []
    v = ds.verify(tmp_path, datetime(2026, 11, 9, 20, 30, tzinfo=UTC))
    assert v["ok"] and v["days"] == [{"target_date": TARGET, "state": "sealed"}]


# ------------------------------------------------------------------ reveal and public verification
def test_reveal_restores_the_exact_forecast_and_anyone_can_verify(tmp_path):
    p = prepared()
    ds.seal(p, tmp_path, MASTER, PROV)
    rep = ds.reveal(tmp_path, MASTER, REVEAL_AT)
    assert rep["days"] == [{"target_date": TARGET, "result": "revealed", "records": 2}]
    s = json.loads(sealed_path(tmp_path).read_text())
    plain = (tmp_path / ds.REVEALED / f"{TARGET}.json").read_bytes()
    assert hashlib.sha256(plain).hexdigest() == s["commitment_sha256"]
    led = {r["model_id"]: r for r in da.read_ledger(tmp_path)}
    for f in p["forecasts"]:
        assert [h["mw"] for h in led[f.model_id]["hours"]] == [round(v, 4) for v in f.mw]
        assert led[f.model_id]["issued_at_utc"] == f.issued_at_utc.isoformat() and led[f.model_id]["kind"] == "live"
    key = json.loads((tmp_path / ds.KEYS / f"{TARGET}.json").read_text())
    assert bytes.fromhex(key["day_key_hex"]) == ds.day_key(MASTER, TARGET) and key["key_id"] == ds.key_id(MASTER)
    v = ds.verify(tmp_path, REVEAL_AT)  # no master needed
    assert v["ok"] and v["days"] == [{"target_date": TARGET, "state": "verified"}]


def test_published_day_key_opens_only_its_own_day(tmp_path):
    issue(tmp_path)
    ds.reveal(tmp_path, MASTER, REVEAL_AT)
    k = bytes.fromhex(json.loads((tmp_path / ds.KEYS / f"{TARGET}.json").read_text())["day_key_hex"])
    other_day = tmp_path / "next"
    issue(other_day, now=ISSUE + timedelta(days=1), o=obs_from(wind(11)))
    s2 = json.loads((other_day / ds.SEALED / "2026-11-10.json").read_text())
    with pytest.raises(ds.SealError):
        ds._open(s2, k)


# ------------------------------------------------------------------ altered files
@pytest.mark.parametrize("what", ["ciphertext", "header_time", "commitment", "models"])
def test_altered_sealed_file_is_refused_and_nothing_is_revealed(tmp_path, what):
    issue(tmp_path)
    p = sealed_path(tmp_path)
    s = json.loads(p.read_text())
    if what == "ciphertext":
        ct = bytearray(base64.b64decode(s["ciphertext_b64"]))
        ct[10] ^= 1
        s["ciphertext_b64"] = base64.b64encode(bytes(ct)).decode()
    elif what == "header_time":
        s["issued_at_utc"] = "2026-11-08T07:59:00+00:00"  # back-dated issue
    elif what == "commitment":
        s["commitment_sha256"] = "0" * 64
    else:
        s["models"] = s["models"][:1]
    p.write_text(json.dumps(s))
    altered = p.read_bytes()
    rep = ds.reveal(tmp_path, MASTER, REVEAL_AT)
    assert rep["days"][0]["result"] == "refused"
    assert p.read_bytes() == altered and not (tmp_path / ds.REVEALED).exists() and da.read_ledger(tmp_path) == []


def test_verify_detects_altered_revealed_plaintext_key_or_ledger(tmp_path):
    issue(tmp_path)
    ds.reveal(tmp_path, MASTER, REVEAL_AT)
    good = files(tmp_path)

    def restore():
        for k, v in good.items():
            (tmp_path / k).write_bytes(v)

    rev = tmp_path / ds.REVEALED / f"{TARGET}.json"
    rev.write_bytes(rev.read_bytes().replace(b'"mw":"', b'"mw":"1', 1))
    assert not ds.verify(tmp_path, REVEAL_AT)["ok"]
    restore()
    led = next((tmp_path / da.LEDGER).glob("*.jsonl"))
    rows = [json.loads(x) for x in led.read_text().splitlines()]
    rows[0]["hours"][3]["mw"] += 5.0
    led.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
    v = ds.verify(tmp_path, REVEAL_AT)
    assert not v["ok"] and "ledger record" in v["problems"][0]
    restore()
    keyf = tmp_path / ds.KEYS / f"{TARGET}.json"
    keyf.write_text(json.dumps({**json.loads(keyf.read_text()), "day_key_hex": "00" * 32}))
    assert not ds.verify(tmp_path, REVEAL_AT)["ok"]
    restore()
    assert ds.verify(tmp_path, REVEAL_AT)["ok"]


def test_verify_flags_live_records_without_commitment_and_overdue_reveals(tmp_path):
    o = obs_from(wind(10))
    da.issue_live(o, tmp_path, ISSUE, lambda: ISSUE, [], [], None, None, None)  # plaintext, never sealed
    v = ds.verify(tmp_path, REVEAL_AT)
    assert not v["ok"] and v["unsealed_live_records"] == 2
    other = tmp_path / "o"
    issue(other)
    v = ds.verify(other, REVEAL_AT + timedelta(hours=49))
    assert not v["ok"] and v["days"][0]["state"] == "overdue"


# ------------------------------------------------------------------ lost or wrong key
def test_lost_or_rotated_key_never_reveals_or_fabricates(tmp_path):
    issue(tmp_path)
    before = files(tmp_path)
    assert ds.reveal(tmp_path, None, REVEAL_AT)["days"][0]["result"] == "no_key"
    r = ds.reveal(tmp_path, OTHER, REVEAL_AT)["days"][0]
    assert r["result"] == "key_mismatch" and "lost or rotated" in r["detail"]
    assert files(tmp_path) == before
    v = ds.verify(tmp_path, REVEAL_AT + timedelta(hours=49))
    assert not v["ok"] and v["days"][0]["state"] == "overdue"  # visible, not silently dropped


def test_missing_or_malformed_key_fails_closed_before_any_write(tmp_path):
    assert issue(tmp_path, master=None)["result"] == "refused_no_key" and files(tmp_path) == {}
    with pytest.raises(ds.SealError, match="hexadecimal"):
        ds.load_master({ds.KEY_ENV: "not-hex"})
    with pytest.raises(ds.SealError, match="32 bytes"):
        ds.load_master({ds.KEY_ENV: "ab" * 16})
    assert ds.load_master({}) is None and ds.load_master({ds.KEY_ENV: MASTER.hex()}) == MASTER
    from forecasting import run as frun

    r = frun.cmd_day_ahead_issue(tmp_path / "data", tmp_path, ISSUE, environ={})
    assert r["result"] == "refused_no_key" and files(tmp_path) == {}


# ------------------------------------------------------------------ repeated runs, late issue
def test_repeated_issue_never_replaces_the_first_commitment(tmp_path):
    issue(tmp_path)
    first = sealed_path(tmp_path).read_bytes()
    o2 = obs_from(wind(10, seed=9))  # different data later the same day
    r = issue(tmp_path, now=ISSUE + timedelta(hours=2), o=o2)
    assert r["result"] == "already_issued" and sealed_path(tmp_path).read_bytes() == first
    from forecasting import run as frun

    r = frun.cmd_day_ahead_issue(tmp_path / "data", tmp_path, ISSUE + timedelta(hours=3),
                                 environ={ds.KEY_ENV: MASTER.hex()})
    assert r["result"] == "already_issued" and sealed_path(tmp_path).read_bytes() == first


def test_repeated_reveal_is_idempotent(tmp_path):
    issue(tmp_path)
    ds.reveal(tmp_path, MASTER, REVEAL_AT)
    after = files(tmp_path)
    rep = ds.reveal(tmp_path, MASTER, REVEAL_AT + timedelta(days=1))
    assert rep["days"][0]["result"] == "already_revealed" and files(tmp_path) == after


def test_late_issue_keeps_its_real_time_and_expired_issue_seals_nothing(tmp_path):
    late = ds.seal(prepared(datetime(2026, 11, 8, 9, 0, tzinfo=UTC), datetime(2026, 11, 8, 9, 1, tzinfo=UTC)),
                   tmp_path, MASTER, PROV)
    s = json.loads(sealed_path(tmp_path).read_text())
    assert late["timing"] == "late" == s["timing"] and s["issued_at_utc"] == "2026-11-08T09:01:00+00:00"
    exp = ds.seal(prepared(datetime(2026, 11, 8, 19, 50, tzinfo=UTC), datetime(2026, 11, 8, 20, 0, tzinfo=UTC)),
                  tmp_path / "x", MASTER, PROV)
    assert exp["result"] == "expired" and files(tmp_path / "x") == {}
    assert ds.seal(prepared(datetime(2026, 11, 8, 7, 59, tzinfo=UTC)), tmp_path / "y", MASTER, PROV)["result"] == "not_due"


# ------------------------------------------------------------------ failed push and recovery
def test_failed_push_the_unpushed_forecast_is_never_the_forecast(tmp_path):
    """The runner sealed 12:05 but the push failed: the remote never saw it. A re-run issues a NEW
    commitment with its own, later issue time (late); only what reached the remote is revealed."""
    runner, remote = tmp_path / "runner", tmp_path / "remote"
    issue(runner)  # lost with the runner
    lost = json.loads(sealed_path(runner).read_text())
    retry = ds.seal(prepared(ISSUE + timedelta(minutes=40)), remote, MASTER, PROV)
    s = json.loads(sealed_path(remote).read_text())
    assert retry["result"] == "sealed" and s["timing"] == "late" and s["issued_at_utc"] == "2026-11-08T08:45:00+00:00"
    assert s["commitment_sha256"] != lost["commitment_sha256"]
    ds.reveal(remote, MASTER, REVEAL_AT)
    assert {r["issued_at_utc"] for r in da.read_ledger(remote)} == {"2026-11-08T08:45:00+00:00"}
    assert ds.verify(remote, REVEAL_AT)["ok"]


def test_reveal_interrupted_before_the_ledger_is_completed_by_the_next_run(tmp_path, monkeypatch):
    issue(tmp_path)

    def crash(*a, **k):
        raise OSError("runner lost after writing the plaintext and the key")

    monkeypatch.setattr(da, "append_ledger", crash)
    with pytest.raises(OSError):
        ds.reveal(tmp_path, MASTER, REVEAL_AT)
    monkeypatch.undo()
    assert (tmp_path / ds.REVEALED / f"{TARGET}.json").exists() and da.read_ledger(tmp_path) == []
    rep = ds.reveal(tmp_path, None, REVEAL_AT)  # completes from the published plaintext, even without the key
    assert rep["days"][0] == {"target_date": TARGET, "result": "completed", "records": 2}
    assert ds.verify(tmp_path, REVEAL_AT)["ok"]


def test_interrupted_seal_write_leaves_no_partial_file(tmp_path, monkeypatch):
    import os as _os

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(_os, "replace", boom)
    with pytest.raises(OSError):
        issue(tmp_path)
    monkeypatch.undo()
    assert not sealed_path(tmp_path).exists()
    assert issue(tmp_path)["result"] == "sealed"  # the next run issues normally


# ------------------------------------------------------------------ governance
def test_workflow_stays_off_and_seals_instead_of_publishing():
    wf = (ROOT / ".github/workflows/forecast-day-ahead.yml").read_text(encoding="utf-8")
    assert "if: vars.DAY_AHEAD_ENABLED == 'true'" in wf and "pull_request" not in wf
    assert wf.count("DAY_AHEAD_SEAL_KEY: ${{ secrets.DAY_AHEAD_SEAL_KEY }}") == 2  # reveal and issue steps only
    assert "day-ahead-reveal" in wf and "day-ahead-issue" in wf and '"17 21 * * *"' in wf
    assert "DATA_COMMIT=" in wf and "OPENSTEF_ENABLED" not in wf and "PUBLISH_FORECAST=" not in wf
    run_src = (ROOT / "streamlit_cloud/forecasting/run.py").read_text(encoding="utf-8")
    body = run_src[run_src.index("def cmd_day_ahead_issue"):run_src.index("def _library_versions")]
    assert "issue_live" not in body and "ds.seal(" in body  # the live command never writes plaintext MW
    import mwmodel

    assert mwmodel.PUBLISH_FORECAST is False
    assert "cryptography==50.0.2" in (ROOT / "streamlit_cloud/forecast-ml-requirements.txt").read_text()

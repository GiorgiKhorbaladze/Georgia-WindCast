# Day-Ahead commit-reveal: security architecture

Status: **prepared, not active**. Nothing runs until the owner, after independent QA:
1. merges the PR;
2. creates the secret;
3. sets `DAY_AHEAD_ENABLED=true`.

`OPENSTEF_ENABLED` and `PUBLISH_FORECAST` are untouched.

## Goal and constraints

Live Day-Ahead forecasts (contract `day-ahead/1`: issue at 12:00 Asia/Tbilisi, 24 hourly MW values for the next local day) must meet four conditions:

1. **Fixed at its recorded issue time and provably unaltered later.** The issue time is scheduled for 12:00 Tbilisi; a late run keeps its later, real time. Evaluation must use exactly what was issued.
2. **Not public before the delivery day has ended.** No MW value for a future hour may appear on the public `forecast-data` branch.
3. **No private repository and no paid service.** This is a standing owner rule.
4. **Verifiable by anyone.** After the reveal, verification needs no secret.

## Files on the public `forecast-data` branch

| Path | Written | Contains | MW values |
|---|---|---|---|
| `day_ahead/sealed/<target>.json` | at issue, once | header + `commitment_sha256` + AES-256-GCM ciphertext | none (encrypted only) |
| `day_ahead/revealed/<target>.json` | after the delivery day | the exact canonical plaintext | yes, past hours only |
| `day_ahead/keys/<target>.json` | after the delivery day | that day's key, `key_id`, commitment | - |
| `day_ahead/live/<YYYY-MM>.jsonl` | after the delivery day | ledger records read by the evaluation | yes, past hours only |

### Sealed header (public at issue)

The header carries:
- contract;
- target date;
- scheduled and **real** issue time;
- `timing` (`on_time` / `late`);
- data cutoff;
- the 24 target hours (UTC);
- per model: `model_id`, `model_version`, `forecast_id`, `inputs_sha256` and the as-of weather run;
- provenance: code commit, workflow run, `data` branch commit, actual-data source and look-back, library versions;
- `key_id`, KDF and cipher names, nonce, `reveal_not_before_utc`.

### Canonical plaintext

The plaintext is compact JSON with sorted keys, ASCII only, and no NaN. MW values are fixed 4-decimal strings. It holds:
- a 32-byte random salt, so the commitment cannot be guessed by hashing candidate forecasts;
- all model records.

`commitment_sha256 = SHA-256(plaintext)`.

## Key management

- **Master secret.** The repository Actions secret `DAY_AHEAD_SEAL_KEY` holds 32 random bytes as 64 hex characters. GitHub secrets are free. Only the issue and reveal steps of `forecast-day-ahead.yml` receive it. The workflow runs only on schedule or manual dispatch from the default branch, never on pull requests, so a fork PR cannot obtain it.
- **Per-day key.** `K_d = HMAC-SHA256(master, "windcast/day-ahead-key/1|<target_date>")`.
  - The key is derived in memory and never stored before the reveal.
  - Publishing `K_d` after day *d* reveals day *d* only. HMAC is one-way, so neither the master nor another day's key can be derived from it.
- **Key identifier.** `key_id = SHA-256("windcast/day-ahead-key-id/1|" + master)[:16]` is stored in every sealed file. It lets a lost or rotated master be detected (`key_mismatch`) rather than producing garbage.
- **Encryption.** AES-256-GCM (`cryptography==50.0.2`, pinned) with a random 96-bit nonce. The whole header is the associated data, so changing any header field (for example back-dating the issue time) makes decryption fail.

### Owner setup (only when activating)

1. Generate the key locally: `python -c "import secrets; print(secrets.token_hex(32))"`.
2. Store it in **Settings → Secrets and variables → Actions → New repository secret** as `DAY_AHEAD_SEAL_KEY`.
3. Keep an **offline backup**. GitHub cannot show a secret again, and without the master no sealed day can be revealed (see Lost key).
4. Never paste it into an issue, chat or commit.

## Lifecycle

### Issue (12:03 Tbilisi)

1. `day-ahead-issue` refuses at once without the secret: no computation, nothing written, the run fails visibly.
2. If `sealed/<target>.json` already exists, the result is `already_issued` and nothing changes. There is at most one commitment per day.
3. The forecasts are computed exactly as in `day-ahead/1` (`prepare_live`). The issue time is read after computing.
4. The plaintext, commitment and ciphertext are built. The sealed file is written atomically (temporary file, then rename).
5. It is committed and pushed. Only the sealed file is new; no MW value is in it.

### Reveal (01:17 Tbilisi the next day)

The reveal runs only when `now >= reveal_not_before` (end of the delivery day + 1 h). For each day, everything is validated **before any write** (QA W83-3):
1. The day key comes from the master, or, for recovery without the master, from an already published key file. When both exist they must agree, and the key file's target, `key_id` and commitment must match the header.
2. The key must authenticate the ciphertext and header (AES-GCM), and `SHA-256(plaintext)` must equal the commitment.
3. Every record must match the header: issue time, cutoff, target hours, models, `kind=live`.
4. Every artifact that already exists must equal the expected content exactly: plaintext byte for byte, ledger records record for record. A `forecast_id` of the day may occur at most once in the ledger, even as an identical duplicate (the same uniqueness rule as `verify`, QA W83-4). Nothing existing is ever overwritten.
5. Only then are the missing artifacts created: `revealed/`, `keys/`, and the ledger records (append, idempotent by `forecast_id`).
6. On any mismatch nothing is written for that day, so the workflow's persistence step has nothing to commit for it, and the run fails visibly.

An interrupted reveal is completed by the next run (`completed`), even without the master once the day key is published. A repeated run changes no byte (`already_revealed`).

### Public verification

`python -m forecasting.run day-ahead-verify --out-dir <forecast-data>` needs no secret. `ok` is false if any of these holds:

- **Premature publication.** A plaintext, day key or ledger record of a day exists before its `reveal_not_before_utc`.
- **Partial reveal.** A day key exists without the plaintext, a plaintext without its key, or a revealed day lacks ledger records. The state is reported, and the next reveal completes it idempotently.
- **Mismatch.** The revealed plaintext does not hash to the commitment, the published key does not decrypt the ciphertext to exactly that plaintext, or a ledger record differs from it.
- **Unbacked record.** A live ledger record does not belong to a successfully verified revealed day. A sealed header listing its `forecast_id` is not enough.
- **Duplicate record.** A `forecast_id` occurs more than once; conflicting duplicates are reported as such and never collapsed.
- **Overdue reveal.** A day is still unrevealed 48 h after its reveal time.

A reveal also refuses a day if the ledger already holds a different record for one of its `forecast_id`s. Such a record is never accepted or overwritten.

The reveal step runs `verify` too. The commands exit with code 2 on any refusal or failed verification, so the workflow run fails visibly.

## Failure cases (each has a test in `streamlit_cloud/tests/test_day_ahead_seal.py`)

| Case | Behaviour |
|---|---|
| Reveal attempted early | `not_yet`; nothing written. The grace hour counts as early. |
| Sealed file changed: ciphertext, header field, commitment or model list | `refused`; the sealed file is not touched; nothing revealed. |
| Revealed plaintext, day key or ledger changed later | `verify` reports `ok=false` with the reason. |
| Secret missing or malformed | The issue fails closed before any write. A malformed value is an error, never replaced. |
| Lost or rotated master | `no_key` / `key_mismatch`. The day is never fabricated and becomes `overdue` in `verify`. Those days cannot be evaluated: this is the main operational risk; keep the offline backup. |
| Repeated issue | `already_issued`; the first commitment stands byte for byte. |
| Repeated reveal | `already_revealed`; no file changes. |
| Late issue | Real issue time kept, `timing=late`. At or after the start of the delivery day: `expired`, nothing sealed. |
| Push fails after sealing | The runner's file never reached the public branch, so it is not the forecast. A later run seals a new commitment with its own later time (`late`). Only what reached the remote is revealed. |
| Reveal interrupted (any subset of plaintext, key file and ledger written) | The next run validates what exists against the authenticated content, creates only what is missing, and verifies. Any existing artifact that differs (wrong key, altered ciphertext or plaintext) is refused and left unchanged. |
| Write interrupted while sealing | Atomic rename: no partial sealed file; the next run issues normally. |

## Trust model and limits

- **Integrity** rests on the commitment being public on GitHub before the delivery day. The evidence of *when* it became public is GitHub's server-side record of the push and of the workflow run (Actions run log, branch activity). Git commit dates alone can be set by the committer and are not proof. Every sealed header names its workflow run.
- **Confidentiality before the reveal** rests on GitHub Actions secret handling. Anyone with admin rights on the repository (today the owner) could run a workflow that derives a day key early. Commit-reveal does not protect against the key holder. It guarantees that a revealed forecast is exactly the committed one, and that nobody without the secret sees MW values early.
- Ciphertext length shows the number of models, which the header states anyway. Nothing about the MW values leaks.
- If AES-GCM or SHA-256 were broken, sealed future-hour values could leak before the reveal. Integrity would still be checkable from the commitment.
- Encrypted data on a public branch stays there permanently. After the reveal it is public by design, and it holds only forecasts.

## What is not changed

- The `day-ahead/1` forecasting, the backtest and the evaluation code paths.
- Existing forecast records.
- `DAY_AHEAD_ENABLED`, `OPENSTEF_ENABLED`, `PUBLISH_FORECAST`.
- The website, which shows Day-Ahead metrics only.

`issue_live` (plaintext ledger at issue time) remains for tests but is no longer called by the live command.

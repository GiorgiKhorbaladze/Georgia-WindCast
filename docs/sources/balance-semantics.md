# Balance figures: semantics and the published arithmetic difference (20.11.2026, corrected 28.11.2026)

## Correction of 28.11.2026 (Issue #74): headline figures follow GSE's website

The earlier statement below, that line-based gross import/export match GSE's website, is
**disproven** for the site inspected on 28.11.2026. The evidence is GSE's public JavaScript plus 11
authentic files. Fixtures, hashes and a Node comparison harness are in
`streamlit_cloud/tests/fixtures/gse_display/`.

**What the website does** (`PowerGrid-DM9clxfu.js`, `useGseData-EDXHyi4_.js`):

- Each block value is the sum of **all** `P`/`MvAvr03m` rows, both the subtotal and individual
  lines.
- With A, M, R, T the Azerbaijan, Armenia, Russia and Turkey block values, and S, J, N the
  Russia rows named Salkhino, Java and Nakaduli:
  - import = Σ max(x, 0) over [A, M, R − (N + S + J), T];
  - export = Σ max(−x, 0) over [A, M, R, T], using the **unadjusted** R. The asymmetry is
    deliberate on the site and is reproduced, not "fixed".
- Displayed consumption = generation + import − export. This is a **derived** figure, not the XML
  `TOTAL CONSUMPTION`.

**Effect:** on 28.11.2026 19:57 Tbilisi, the old headline showed:
- consumption 2162.85 MW (raw XML);
- import 43.18 MW (Java 19.30 + Nakaduli 23.88).

The site method gives consumption 2119.71, import 0 and export 21.52 MW. The 20:12 file rounds
exactly to the owner's GSE screenshot. The remaining hydro/thermal differences between the two
screenshots came from **different source periods** (19:57 vs 20:12), not from classification.

**What WindCast stores and shows now** (parser `gse-balance-03m/3`, semantics `gse-site-display/1`):

- Raw values are kept unchanged:
  - every tie row, with its kind, name and quality code;
  - raw XML consumption (`consumption_xml_mw`).
- GSE-display import, export and consumption are stored in separately named columns.
- The line-based gross flows stay as a diagnostic (`import_lines_mw`, `export_lines_mw`).
- One projection (`streamlit_cloud/balance_view.py`) feeds the map, balance page, overview chart,
  renewable shares and the CSV.
- **Legacy rows** are archive rows stored by parser /1 or /2:
  - they are re-parsed from the genuine XML wherever GSE still serves it, through the collector's
    bounded recovery window and gap repair;
  - otherwise they stay labelled `legacy`, and their display import/export/consumption are shown
    as unavailable;
  - no fixed value is subtracted, and net consumption − generation is never used as a substitute.
- The published difference (below) is computed only against the **raw** XML consumption. Against
  the derived consumption it would be zero by construction.
- **Freshness:** the map and balance page merge the archive with a shared, bounded live poll of the
  same XML the live wind value uses:
  - 180 s cadence, at most 4 requests per poll, backoff and Retry-After respected, no weather
    requests;
  - rows are merged by exact source label, and the archive is authoritative;
  - the source period (UTC+4) and its age are shown, and refreshing the page never makes an old
    period fresh.

**Limits:** this is the website's presentation algorithm as observed on 28.11.2026. It is not
evidence of a GSE settlement rule, of physical national coverage, or of why those lines are
excluded. The site may change; re-check its current asset names from the HTML.

## Recovery and rollback of the balance CSV archive (QA W75-3)

- **Versions:** the data branch can hold balance day files in **v1, v2 and v3** layouts side by
  side.
  - v1 and v2 rows are legacy, with line-based flows only.
  - v3 rows carry raw, GSE-display and line-based columns.
  - `store.parse_balance_csv` reads all three versions.
  - `render_balance_csv` always writes v3, and legacy rows keep empty display columns.
- **Atomic writes:** the collector writes each day file atomically (temporary file plus
  `os.replace`). An interrupted run leaves the previous complete file, never a truncated one.
- **Rollback rule (concrete, rehearsed):** the supported rollback build reverts only `collector.py`, for example to the pre-#75 version at `fed7221`.
  - Everything else stays at this revision or later: the parser `balance.py`, `store.py` (reader,
    writer and adapter), and the semantics-aware presentation path `balance_view.py`, `app.py`,
    `system_snapshot.py`, `i18n.py`, `data.py` and `interchange.py`.
  - Reverting the parser or the presentation path is **not supported**:
    - `balance_view.py` needs `DISPLAY_SEMANTICS`, `decode_ties` and `line_net` from the current
      `balance.py`;
    - the pre-#75 `app.py` mixes raw XML consumption with GSE-display flows and ignores line columns
      (QA reproductions on PR #79).
  - The old collector builds records as `import_mw=b.imports` without display semantics. The
    `store.py` adapter stores them as **line-based legacy rows**: the values move to
    `import_lines_mw`/`export_lines_mw` and are never relabelled as GSE display.
  - `merge_balance` never replaces a GSE-display row with a legacy row parsed from the same bytes.
  - When the forward collector re-parses those bytes with display semantics, it upgrades the legacy
    row.
  - In that rollback build, the retained presentation path shows legacy rows' headline values as
    unavailable. Raw XML consumption and line-based flows stay in their own labelled CSV columns
    (`test_w75_3_supported_rollback_app_projection_is_semantically_consistent`).
  - If GSE **revises** a file while the rollback build runs (different bytes), the revised payload
    replaces the stored row. This is a genuine source revision, newer data, stored honestly as
    line-based legacy.
    - The earlier display row stays in the data branch's git history.
    - After the return to the forward build, the collector re-parses the revised genuine payload
      into a display row while GSE still serves it.
    - No label is lost.
    - Stale display values are never restored under the new digest.
    - Forward recovery needs the genuine revised payload to still be served.
    - Rehearsed with the actual rollback build (pre-#75 collector, current parser) on the changed
      bytes by
      `test_w75_3_revised_payload_during_rollback_is_a_source_revision_and_is_restored_forward`.
  - Reverting `store.py` itself below #75 is **not supported**: older readers reject v3 day files.
- **Recovery after a failed or partial update:**
  1. Do not rewrite the data branch. Its git history keeps every earlier version of every day
     file.
  2. Leave existing day files as they are. Mixed v1/v2/v3 days are valid input.
  3. Run the collector again. It merges new observations by exact label (`merge_balance`). It
     re-fetches legacy rows only from genuine payloads and never relabels line-based flows as
     display values.
  4. Only if a day file is unreadable, restore that one file from the previous data-branch commit.
     Then let the collector re-add later observations from GSE while they are still served
     (about 10-14 days).
- **Rehearsal:**
  - `tests/test_w75.py::test_w75_3_rollback_build_keeps_collecting_without_loss_and_forward_build_recovers`
    runs the **actual rollback build** in a fresh subprocess: this revision with only `collector.py`
    replaced by the exact pre-#75 version, vendored in `tests/fixtures/rollback_pre75` and
    hash-checked. Using recorded GSE
    payloads, it:
    1. injects a failed update, after which every file is unchanged;
    2. collects again: the migrated rows and the later observation are preserved, and new rows are
       line-based legacy;
    3. returns to the forward build, which reads every file and re-parses the legacy rows from
       genuine payloads.
  - `test_w75_3_mixed_archive_migrate_fail_and_recover_without_loss` covers the forward build's
    side:
  - a mixed v1/v2/v3 archive;
  - a migrated day with a later observation;
  - a failed write, which keeps the previous file;
  - continued collection without loss.

## Historical findings (20.11.2026, kept for the record)

Evidence base: the `data` branch (5,547 stored wind/balance periods, 08.11-20.11.2026) and 84
authentic GSE files sampled 12.11-20.11 (analysis only; see `docs/contracts/cross_border_flow_v1.md`).

## Signs and units
- **Power:** all values are 3-minute average active power in MW (`P`, `MvAvr03m`). Energy (MWh) =
  sum × 0.05 h over stored periods only.
- **Ties:** positive = flow into Georgia (import), negative = out (export). Verified by exact
  closure in SUB-coded files (below).
- **Gross figures (parser /2, now diagnostic only):**
  - gross import = sum of positive tie flows, gross export = sum of |negative| flows;
  - individual lines are used where the block publishes them, otherwise the block subtotal (the
    RUSSIA subtotal reads 0 while its lines carry flow);
  - this is **not** the GSE website method; see the correction above.

## Time
- A label marks the **end** of its 3-minute interval. Labels are stored in UTC; GSE file names and
  `period_label_local` are Tbilisi time (UTC+4, no DST).
- Wind, balance and ties come from the **same file**, so they always share one period. The app never
  mixes periods in one figure (tested in `test_system_snapshot.py`).

## Zero vs missing
- **No file** (HTTP 404 / not yet published) = no record for that period. It is never written as 0,
  and the app leaves a gap. GSE appears to retain files for about 10-12 days (scattered 404s on
  08-10.11 as of 20.11).
- **0.000000 in a file** = a published zero. Armenia's subtotal and the RUSSIA subtotal read 0 in all
  sampled files; Salkhino reads `-0.000000` (normalised to 0).

## Negative near-zero wind
- National wind occasionally reads slightly negative (minimum −0.18 MW), only at near-zero output.
  It is stored and shown as published. A plausible reading is station auxiliary consumption under
  net metering, but **GSE has not confirmed this**; values are not clipped.

## Quality codes
- Raw codes (ACT, NRE, SUB, BLS, INV) are kept in every record and in the CSV downloads, used
  internally (freshness "unconfirmed" state, revalidation), and not shown in the public UI (owner
  decision of 19.11.2026). Their meaning is unpublished and is not guessed.

## The published arithmetic difference
- **Definition:** `residual = (consumption − generation) − (sum of tie flows)`, all as published.
- **Observation (84 files):**
  - in all 35 files where `generation` and `consumption` carry code SUB, the residual is 0
    (< 0.01 MW);
  - in all 49 files where either carries NRE, it is non-zero (mean 9.15 MW, max 27.54 MW);
  - the archive shows the same pattern (owner audit of 18.11: up to ~50 MW when NRE-coded).
- **Interval-end labels and quality-code meanings** remain inferences or unpublished. They are not
  confirmed facts.
- **Interpretation limits:** the difference is a property of the published totals, coinciding
  exactly with the NRE code on the totals. It is **not** a measured physical system imbalance,
  network loss or unmetered flow, and the project does not label it as such. The original values
  are preserved unchanged; the app discloses the difference as a published difference.
- **Open:** cause and meaning of NRE on the totals, which requires GSE.

## Observation affecting displayed imports
- The `Java` line reported 18.299999 MW with code BLS in all 84 sampled files and was included in
  the parser /2 gross import. (Correction 28.11.2026: GSE's website excludes it from the displayed
  import, as it excludes Salkhino and Nakaduli; see above.) When the other import flows are zero, the displayed
  national import (e.g. 18.3 MW on the live map at 20.11.2026 16:27 UTC) consists entirely of this
  persistent value. Whether to annotate or exclude it is an **owner decision** pending GSE's
  explanation; nothing has been changed.

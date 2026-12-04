# Forecast accuracy audit and Day-Ahead contract (December 2026)

This report answers the owner's assignment of 04.12.2026 (Issue #57). It covers four things:

- why the 24 h forecasts were inaccurate;
- why weather predictors never took part;
- what changed;
- how the results were obtained.

Every number below comes from a local, author-executed run on the real archive (`data` and
`forecast-data` branches, snapshot 04.12.2026 ~17:30 UTC) unless it is marked otherwise. These
are **backtests**. They are not live accuracy.

## 1. Data actually available

| Item | Evidence | Consequence |
|---|---|---|
| GSE 3-minute archive | 30.10.2026 10:33 to 04.12.2026 17:27 UTC (16 439 values) | **5 weeks** of target history. No longer GSE history exists at this resolution; `data/history` is monthly. |
| Complete hours (20/20) | 774 of 848; 74 partial; gap 07.11-10.11 (0-14 complete hours per day) | Hourly targets exist only for complete hours; nothing is filled. |
| Value distribution (hourly) | median 28 MW, 25 % of hours ≤ 0.8 MW, 99th percentile 230 MW, max 242 MW; 21 % of 3-minute values are slightly negative (min −0.18 MW) | Strongly bimodal output with long near-zero spells and fast ramps. Negative values are kept as published. |
| Fleet change | weekly mean 34 MW (early Nov) to 100 MW (early Dec). Ruisi (secondary sources: 206.25 MW) is in its test phase. Capacity registry entries are all `unverified` | The series is not stationary. Capacity factor cannot be used because no verified denominator exists. |
| ICON as-of runs | multi-point archive: 39 runs, 21.11 00Z to 30.11 12Z. The collector stored 17 more farm-cell runs from 16.11 18Z. **No run after 30.11 12Z** | See §2, item 1. |
| GFS / ECMWF | 23 / 18 runs from 27.11. Stored at **3-hourly** steps, 72 h | Before this change only 1/3 of target hours could match. |
| Visual Crossing | 6 runs, 10 m wind only | Too short to evaluate. |

## 2. Root causes

| # | Issue | Evidence | Severity | Module | Correction | Acceptance test |
|---|---|---|---|---|---|---|
| 1 | **ICON collection stopped on 30.11.2026** | `data/weather/status.json`: `forecast: failed: client_error` on every run since 30.11 17:30. Open-Meteo answers `/data/dwd_icon/static/meta.json` with **307** to `/data/dwd_icon_global_native/...`, and the fetch never follows redirects | P1: about 4 days of as-of ICON history lost for ever | `backend/app/ingestion/openmeteo.py`, `forecasting/weather_points.py` | New path. **Separate PR #80**, so the fix is not held up by this review | `test_icon_meta_moved_path_regression` |
| 2 | **Weather never used** | Each fold applies the 80 % rule to *all* training rows. Training starts 30.10 and weather starts 16-21.11, so coverage per fold was 0-37 % at 24 h. 80 % would be reached only around February 2027. On `main`, the same snapshot gives `weather_features = {24: []}` and ridge 58.16 MW, identical to GSE-only | P1 | `tournament.py` | `run_weather`: train on the **weather-eligible window** (rows whose as-of run existed, ≥ 7 distinct target days). The 80 % column rule is kept unchanged *inside* that window. Score on the issues that had weather | `test_weather_window_uses_weather_where_80pct_over_all_rows_never_could` |
| 3 | Weather report always empty | `weather_used.setdefault(h, …)` recorded only the **first** fold, which never has weather | P2 (misleading evidence) | `tournament.py` | Count every fold per column | same test, legacy path |
| 4 | GFS/ECMWF could not pass any coverage rule | 3-hourly steps, exact-hour lookup: at most 33 % coverage | P2 | `tournament.py` | `run_table`: linear interpolation **in time, inside one run**, only between two finite values of the same (point, variable) ≤ 3 h apart (QA W81-2). Never applied to angles or per-step amounts, which use u/v instead | `test_three_hourly_steps_are_interpolated_inside_one_run_only`, `test_w81_2_gap_is_judged_per_column_not_from_other_columns` |
| 5 | 24 h GSE-only models regress to the mean | 24 h common cases (533, 24 days, tournament 04.12): prediction std 28-35 MW against actual 71.5 MW. Bias **+37 MW below 10 MW** actual, **−138 MW above 150 MW** actual. Corr(MW, last hour) at 24 h lead = 0.18, but corr(MW, as-of forecast wind) = **0.83** | P1 (the physical cause of poor 24 h skill) | model inputs | Weather predictors (items 2 and 4), physically motivated derived predictors (`wx_hub_mean`, u/v, 3 h change) and an empirical power curve | §4 |
| 6 | 19.11.2026 "best day" | Actual daily mean 2.49 MW. A near-zero day looks good on absolute error while the models are biased high at low output (item 5) | P3 (selection) | presentation | Day selection criterion fixed in advance and limited to days with a mean ≥ 10 MW (§5) | `test_day_selection_criterion_excludes_near_zero_days` |
| 7 | No real Day-Ahead | The 24 h rolling horizon is one hour 24 h ahead, not a next-day schedule. OpenSTEF has 1 live issue (30.11), and the baseline live ledger covers horizons up to 6 h only | P2 | new `day_ahead.py` | Contract `day-ahead/1` (§5) | `tests/test_day_ahead.py` |
| 8 | Training window and non-stationarity | Ruisi ramp-up means old rows under-represent current output. Every weather model is still biased low at high output (−17 to −34 MW at 24 h) | P2 (open) | data | Recent-window power curve (21 days). Documented. A verified capacity registry is still needed | open issue |
| 9 | Leakage | **Label-level and weather leakage: not found.** Folds train on targets ended before the test day. Weather uses run ≤ issue and retrieved ≤ issue. The historical-forecast and ERA5 archives are **not** used as as-of inputs. **Not verified (QA W81):** GSE values are masked by interval label from the *latest* archive, and the archive keeps no per-value first-retrieval or revision history, so a value backfilled or revised after a simulated issue cannot be excluded. Backtests are therefore latest-archive hindcasts | limitation | `run.load_obs`, `actuals.series` | Stated in the report, the UI and `dayahead.json` (`gse_availability`). An as-of GSE archive would be follow-up work | `test_backtest_trains_only_on_targets_ended_before_the_cutoff_and_ignores_the_future` |

Curtailment is not inferred. No documented curtailment exists in the archive, and a drop in
output is treated as observed low generation.

## 3. Changes

- **`forecasting/tournament.py`**
  - `run_table`: hourly table per run; u/v components; interpolation of 3-hourly sources within one run.
  - `weather_features`: derived predictors `wx_hub:<point>`, `wx_u/v:<point>`, `wx_hub_mean`, `wx_dhub3_mean`.
  - `run_weather`: the weather-window ablation. GSE-only predictions are reused from `gse_only`, so they are identical and not retrained. Suffixes:
    - `+wx`: GSE and weather, weather window;
    - `@wxwin`: GSE only, same window. This separates the effect of the shorter, more recent window from the effect of weather.
  - `require`: the spatial variant requires the west-east pressure difference, so it cannot silently duplicate the local variant on collector runs without western points.
  - Per-fold weather report.
- **`forecasting/mlmodels.py`**: `PowerCurve`, an isotonic fleet curve on `wx_hub_mean` using the last 21 days, with no tuning. Tied wind values are aggregated with weights before pool-adjacent-violators, so the fit does not depend on input order (QA W81-3). Also `WEATHER_SPECS` and `needs_weather`.
- **`forecasting/weather_points.py`**: `icon_source` uses the collector's ICON runs (SHA-256 verified) for runs the multi-point archive lacks. This adds +17 runs, from 16.11.
- **`forecasting/day_ahead.py`** (new): the contract, backtest, live issue, evaluation, day selection and SVG chart.
- **`forecasting/run.py`**
  - `tournament` computes GSE-only once. Locally the full tournament dropped from the 17-33 min CI runtime to about 5 min (without the GRU).
  - New `day-ahead` command: backtest and evaluation.
  - New `day-ahead-issue` command: live issue, gated.
- **Workflows**
  - `forecast-tournament.yml` also checks out `data/weather` and runs `day-ahead`. That step evaluates only and issues nothing.
  - New `forecast-day-ahead.yml` runs **only when `vars.DAY_AHEAD_ENABLED == 'true'`**, for both the schedule and manual dispatch.
- **`forecast_page.py`**: the Day-Ahead block shows **metrics only**. No forecast MW series is sent to the site, and `PUBLISH_FORECAST` stays `False`.
- **Storage disclosure (QA W81)**: the `forecast-data` branch is **public**.
  - The daily job writes the backtest evaluation there (past hours: JSON, hourly CSV, HTML/SVG, 24-row CSVs).
  - If the owner enables `DAY_AHEAD_ENABLED`, the live ledger appends **next-day hourly MW in plain text** there.
  - `PUBLISH_FORECAST` only controls the website. Enabling the live issue is a separate release decision.

The OpenSTEF evaluation is unchanged. It still uses the legacy `tournament.run` path, so its
weather variant still cannot use weather. That is a follow-up item.

## 4. Before / after (same snapshot, same cases)

Rolling tournament, ICON local weather variant. These are the final run's numbers
(`evaluation/tournament.json`, local).

**24 h horizon**: 197 common cases, 9 independent days, `insufficient_evidence` (< 14 days):

| Model | MAE, MW | Bias, MW | Skill vs persistence, 90 % day-block CI |
|---|---:|---:|---|
| Persistence | 75.1 | +11.0 | reference |
| *Before*: best GSE-only (LightGBM) | 58.5 | −27.6 | [−0.03, +0.45] |
| Ridge, GSE only, weather window (`ridge@wxwin`) | 67.0 | −19.7 | [−0.23, +0.38] |
| **After**: XGBoost + weather | **32.4** | −13.4 | **[+0.34, +0.76]** |
| **After**: Ridge + weather | 32.9 | +2.0 | [+0.32, +0.72] |
| **After**: power curve + weather | 33.9 | −17.9 | [+0.37, +0.71] |

**6 h horizon**: 239 cases, 10 days. Ridge + weather 37.6 against persistence 43.6. The CI
[−0.19, +0.36] crosses 0, so there is no established gain.

**1-3 h horizons**: persistence remains best. Weather adds no skill at very short leads.

**What this does and does not show**

- At 24 h the gain comes from weather, not from the window: `ridge@wxwin` is no better than `ridge`.
- The interval lies above 0 on these 9 days, but 9 days are below the 14-day evidence threshold.
- The cohort is 23.11-30.11 only, because ICON stopped on 30.11.
- It is **not** an established superiority and not live accuracy.

**Spatial ablation** (`local_plus_west`, rows with western points only): 5 days at 24 h. Power
curve 42.0 MW, ridge + weather 47.7 MW (more than 50 columns over-fit), persistence 88.7 MW.
On this evidence, adding western predictors is **not supported**.

GFS / ECMWF: at most 1 eligible fold, because the history starts 27.11. Visual Crossing: none.

## 5. Day-Ahead contract `day-ahead/1`

### Definition

| Item | Value |
|---|---|
| Issue | Every day at 12:00 Asia/Tbilisi (08:00 UTC). |
| Delivery | The next local calendar day, 00:00-24:00, as 24 hourly intervals. For example, issue 05.12 12:00 means delivery 06.12, from 05.12 20:00 UTC to 06.12 20:00 UTC. |
| Value | Hourly mean MW. Daily energy MWh = Σ MW × 1 h. |
| Data cutoff | End of the last complete GSE hour at or before the issue, at most 6 h old. |
| Weather | Newest run with run ≤ cutoff and retrieved ≤ cutoff, at most 24 h old (a stale run is noted and not used). |

### Record fields

- issue, scheduled issue, cutoff and completion times;
- target date, timezone and interval bounds;
- model id/version;
- 24 MW values;
- weather source, run, retrieval time and run age;
- stable `forecast_id` (contract | kind | model | target date);
- `inputs_sha256` (GSE hours up to the cutoff, weather identity, model).

### Three concepts, never mixed

- **Backtest**: recomputed from the archive, `timing = simulated`.
- **Live**: append-only `forecast-data/day_ahead/live/YYYY-MM.jsonl`, idempotent by `forecast_id` and never rewritten.
  - A run after 12:30 local keeps its real time and is marked `late`.
  - Late issues are counted but never scored together with on-time ones.
  - Once the delivery day has begun, nothing is issued (`expired`).
- **Rolling 1/3/6/24 h tournament**: separate.

### Evaluation

- A delivery hour is valid only if its GSE hour is complete. Daily energy requires 24/24 valid hours.
- The % energy error is reported only when actual ≥ 240 MWh, to avoid near-zero denominators. MAPE is not used.
- Regimes are on actual MW: low < 10, high > 150.
- Ramp hours: |Δ actual over 3 h| ≥ 50 MW, with the direction hit rate.
- Models are compared on common days only, with day-block bootstrap skill against persistence.
- Evidence counts only **eligible observed days** (QA W81-1): the days every model issued that have ≥ 20 of 24 valid GSE hours. Issued but pending, unobserved or barely observed days are reported in `day_counts` and never advance the 14- or 28-day thresholds.
- Status:
  - `insufficient_evidence` below 14 days;
  - a backtest is at most `experimental`;
  - `validated_for_research` only for live data with ≥ 28 days, skill CI > 0 and |bias| ≤ 0.3 MAE.
- No operational status exists.

### Backtest result

Final run after the QA W81 fixes (`evaluation/dayahead.json`, local, same snapshot). Common
delivery days. Only eligible observed days count: one issued day had too few valid GSE hours and
one had none, so 24 of 26 count in the GSE-only cohort:

| Cohort | Model | MAE, MW | Bias, MW | Mean abs. daily energy error, MWh (%) | MAE low / high, MW | Ramp direction hit | Skill CI |
|---|---|---:|---:|---:|---:|---:|---|
| Weather days (9) | LightGBM + weather | 38.4 | −28.9 | 742 (31 %) | 5.4 / 82.2 | 0.27 | [+0.34, +0.73] |
| Weather days (9) | Ridge + weather | 39.6 | −17.4 | 684 (28 %) | 16.2 / 55.6 | 0.30 | [+0.29, +0.72] |
| Weather days (9) | Power curve + weather | 38.8 | −29.0 | 760 (34 %) | see JSON | see JSON | [+0.35, +0.70] |
| Weather days (9) | Best GSE-only (CatBoost) | 60.0 | −37.5 | 1 144 (44 %) | 24.6 / 132.4 | 0.05 | [−0.01, +0.55] |
| Weather days (9) | Persistence | 85.9 | −39.7 | 2 010 (80 %) | 62.8 / 145.3 | 0.00 | reference |
| All days (24 observed of 26 issued), GSE only | CatBoost | 55.4 | −26.6 | 1 043 (54 %) | see JSON | see JSON | [+0.03, +0.33] |
| All days (24 observed of 26 issued), GSE only | Persistence | 69.9 | −25.9 | 1 590 (80 %) | see JSON | see JSON | reference |

Weather roughly halves the error at high output and cuts the low-output error by a factor of
4-5. Large errors remain:

- every model is biased low at high output (Ruisi ramp-up, §2 item 8);
- ramp direction is caught in fewer than one ramp hour in three.

Status: `insufficient_evidence` (the weather cohort has 9 days). No live record exists, so
**live accuracy is not established**.

### Charts

`evaluation/dayahead_report.html` contains one SVG per selected day: actual GSE and the top three
models, issue time, cutoff, weather run and per-model daily MAE. `evaluation/dayahead_days/*.csv`
holds the exact 24 rows for each selected day.

**Selection criterion, fixed before selection**

- Rank by the daily MAE of the model with the lowest cohort MAE.
- Consider only days with 24 valid hours, all three models issued, and actual daily mean ≥ 10 MW.
- Best = minimum, typical = closest to the median, worst = maximum.
- Low-generation days that were excluded are counted in the report.

Final run: 7 eligible days, 2 low-generation days excluded. The selected delivery days are
best 29.11.2026, typical 24.11.2026 and worst 25.11.2026. On the worst day, actual output was
about 200-230 MW for 12 hours, and every model stayed at 70-140 MW.

## 6. Open issues (what still prevents reliable forecasting)

1. **History length**: 5 weeks of GSE data and about 2 weeks of as-of weather. Every weather result is below the 14-day evidence threshold. Evidence grows by one day per day once PR #80 restores ICON collection.
2. **Non-stationary fleet**: Ruisi's test phase and unverified capacity. Every model under-forecasts high output.
3. **No live Day-Ahead record**. The gated workflow needs the owner's decision (`DAY_AHEAD_ENABLED`).
4. **OpenSTEF** weather variant: still the legacy path (see §3).
5. **GRU / SARIMA** are not part of the Day-Ahead comparison (univariate, horizon-specific). They are still in the rolling tournament.

## 7. Reproduce

```
uv venv -p 3.12 venv && uv pip install -p venv -r streamlit_cloud/forecast-ml-requirements.txt
git worktree add ../data origin/data && git worktree add ../out origin/forecast-data
cd streamlit_cloud
../venv/bin/python -m forecasting.run tournament --data-dir ../../data --out-dir ../../out
../venv/bin/python -m forecasting.run day-ahead  --data-dir ../../data --out-dir ../../out
```

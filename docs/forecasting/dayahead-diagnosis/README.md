# Day-Ahead diagnosis, 19.12.2026 (Issue #57 follow-up)

This is an offline, read-only analysis. It does not change any serving model.

## Inputs (exact)

| Item | Value |
|---|---|
| Code | `main` `b6fa32c877af3bd69f336a6f5100ca19f811e8e0` |
| `data` branch | `2d418578f7c60f9a69f22acfa8b82b2a0215403a` (`gse/`, `weather/`) |
| `forecast-data` branch | `730ae39bd7c27ac36098f41a161f0db4569dbfa9` |
| Report under review | `evaluation/dayahead.json`, generated 2026-12-19T08:06:29Z |
| Weather | ICON via Open-Meteo, as-of: 91 multi-point runs and 17 collector runs |
| Environment | Python 3.12, `forecast-ml-requirements.txt` |

**Reproduction.** `cmd_day_ahead(data, copy_of_forecast_data, 2026-12-19T08:06:29Z)` on the inputs above reproduces the published report exactly. Every cohort, day count, MAE and high-generation bias matches to at least 6 decimals: 22 days and 528 hours in the weather cohort, 39 days in the GSE-only cohort.

**Hindcast limitation.** GSE hours are masked by their label time. The archive does not prove when each value was first retrieved or whether it was later revised. These results are therefore **not** live evidence (live Day-Ahead = 0).

Scripts in this folder, run with `PYTHONPATH=streamlit_cloud`:
- `diag_build.py <data> <forecast-data copy> <out>`
- `diag_analyse.py <out>`
- `ramps.py <out>`
- `challengers.py <data> <copy> <out>`
- `evaluate.py <out>`

## 1. High-generation underprediction (Power Curve + ICON, 22 days)

| Selection | Hours | MAE | Bias |
|---|---:|---:|---:|
| Actual < 10 MW | 208 | 7.9 | +7.8 |
| Actual 10-150 MW | 181 | 36.4 | -7.2 |
| **Actual > 150 MW** (observed future, evaluation only) | 139 | 47.9 | **-44.7** |
| **Forecast > 150 MW** (known at issue) | 86 | 26.9 | **-5.2** |
| Forecast 100-150 MW | 81 | 59.7 | -45.5 |

### Evidence

**E1. Selection effect.** Selecting hours by the observed high actual makes any imperfect forecast look low. Where the forecast itself is high, it is nearly unbiased. The real deficit is in forecasts of 100-150 MW that turned into actuals near 165 MW.

**E2. Consistency check on NWP wind (not a causal exclusion).** In the >150 MW hours, the issue-time ICON hub wind (10.67 m/s) equals the near-target ICON run (10.64 m/s), and 37% of those hours were forecast lower. The exception is 14.12, where the issue wind was 9.0 m/s against 10.9 m/s near target. Both are ICON runs, not measured hub-height wind. Agreement between two runs of one model cannot rule out shared bias, spatial representativeness or hourly errors that cancel in the mean, so weather error stays **unresolved**.

**E3. Fleet output at the same wind changed over time.** Actual MW for near-target ICON hub wind ≥ 12 m/s:

| Week | Hours | Median actual |
|---|---:|---:|
| 16-22.11 | 4 | 128 MW |
| 23-29.11 | 8 | 223 MW |
| 07-13.12 | 24 | 228 MW |

At 9-12 m/s the median was 91 MW in 16-22.11 and 198-216 MW from late November. This step coincides with Ruisi's test phase, which per the capacity registry started 24-27.09 and is still unverified.

**E4. The 21-day training window carried the low-output weeks.** For hours with issue wind ≥ 8 m/s:

| Target days | Actual / forecast |
|---|---:|
| 24.11-07.12 | 1.52 |
| 08.12-18.12 | 0.99 |

On the high hours, the bias was -73.9 MW (71 h) on target days up to 07.12 and -14.3 MW (68 h) from 08.12. Training exposure to >150 MW hours was not lacking: there were 43 or more such GSE hours in each window. So the problem was not saturation or extrapolation. The curve was learned partly on hours when the fleet produced less at the same wind.

**E5. Lead time.** The high-hour bias grows with lead: -23.5 MW for local hours 0-5 and -55.3 MW for hours 11-17.

### Hypotheses, not proven

- **Ruisi availability limits during testing.** Curtailment or partial availability is consistent with E3 but undocumented.
- **GSE revisions.** These are not testable without a retrieval history.

## 2. Ramp semantics (75 actual events: 43 rises, 32 falls; 15 days)

| Model | Sign only | Sign + ≥50% (former `direction_hit_rate`) | Same, ±1 h | Rise / fall (sign + ≥50%) | Magnitude MAE | Forecast ramps | False positives |
|---|---:|---:|---:|---|---:|---:|---:|
| Power Curve + ICON | 0.893 | 0.373 | 0.493 | 0.326 / 0.438 | 60.6 | 38 | 7 (18%) |
| LightGBM + ICON | 0.840 | 0.347 | 0.600 | 0.349 / 0.344 | 62.6 | 60 | 22 (37%) |
| XGBoost + ICON | 0.853 | 0.373 | 0.587 | 0.395 / 0.344 | 60.2 | 67 | 25 (37%) |
| Persistence | 0 | 0 | 0 | 0 / 0 | 92.0 | 0 | - |

**Reading.** Direction is mostly right. The weaknesses are magnitude, which is too smooth, and timing. Tree models gain on timing tolerance but issue twice as many false ramps.

**Selection checks:**
- Events use the target-day actuals, for evaluation only.
- Events are confined to the delivery day (hours 3-23).
- Incomplete hours give no event.
- The threshold of 50 MW per 3 h is unchanged between runs.
- Event counts rose from 71 to 75 because the cohort grew from 21 to 22 days (18.12 added). No threshold or definition changed.

## 3. Challengers (rolling origin, past-only, same 22 days and 528 hours)

Selection and calibration use only delivery days ending at least 2 days before the target, which are fully observed at the issue. The first days fall back to the baseline, so coverage is identical.

| Model | MAE | RMSE | Bias | High MAE | High bias | Low MAE | Ramp sign | Sign + ≥50% | Abs MWh | Net MWh | Abs % | ΔMAE vs B0, 90% CI (paired day bootstrap) | Days better |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---:|
| B0 Power Curve + ICON, 21 d (current) | 28.21 | 40.94 | -11.19 | 47.94 | -44.70 | 7.91 | 0.893 | 0.373 | 482 | -268 | 31.0 | - | - |
| C1 nested window (7/10/14/21/28 d) | 29.68 | 42.53 | -8.95 | 48.25 | -42.52 | 9.61 | 0.867 | 0.360 | 522 | -215 | 31.8 | +1.47 [-0.68, +3.82] | 8/22 |
| C2 linear recalibration, past 14 d | 30.01 | 42.25 | +4.56 | 34.71 | **-13.84** | 14.37 | 0.867 | 0.453 | 496 | +109 | 35.6 | +1.81 [-3.66, +6.63] | 4/22 |
| LightGBM + ICON (existing) | 28.40 | 43.86 | -13.66 | 53.20 | -50.55 | 6.23 | 0.840 | 0.347 | 479 | -328 | 29.2 | +0.20 [-1.95, +2.33] | 11/22 |
| Fixed 14 d (chosen after the fact, information only) | 28.71 | 41.58 | -10.12 | 48.54 | -42.31 | 8.14 | 0.893 | 0.333 | 491 | -243 | 29.8 | +0.50 [-0.32, +1.49] | 5/22 |

**Result:** no challenger robustly beats the current model.
- C2 removes most of the high-generation bias, but it worsens overall MAE, low-wind MAE and daily energy percentage, and over-corrects once the fleet stabilised (positive net MWh).
- Shorter or adaptively chosen windows do not help.
- Twenty-two days cannot separate these candidates.

**Decision:** the serving model is unchanged. Recommended next steps:
1. **Re-evaluate after Ruisi's test phase.** The test phase ends about 23-26.12 according to the owner. Then use the common GFS/ECMWF/ICON intersection cohort.
2. **Monitor the high-forecast calibration.** Watch the `high_forecast` metric and the 100-150 MW forecast bin rather than the actual-selected regime.
3. **Wait for an independent capacity record.** A registry-based availability adjustment can be considered only once Ruisi's available capacity is officially documented.

## 4. Restriction-aware evaluation and the curtailment-free scenario (owner clarification, 19.12.2026)

**Scenario.** The owner asks for forecasts of **unconstrained delivered wind MW**, assuming no dispatch restriction of wind in future delivery periods. This is a **working forecasting assumption, not a verified guarantee**. It needs no change to forecast-time inputs: no model uses restriction information. Historical restriction tags are used **only** for training-sample eligibility and evaluation strata, never as a forecast feature.

**Source and its limits.**
- The source is one owner-supplied document version: a summary of **planned** proportional generation restrictions on 17-30.11.2026, covering 13 days with planned percentages of 10-40%.
- Hours are in local Tbilisi time and treated as `[start, end)`. **Provenance of the 140 h:**
  - In this version, the per-row windows add up to 140 h. That equals the per-day hour column and the document's own total.
  - Other owner materials gave a different headline count (136 h) and different windows for some days. These have not been reconciled with this version.
  - 140 h is therefore the planned count **in the version used**, not an independently verified schedule.
- Four quantities are kept distinct; only (a) and (c) are used, and none is substituted for another:
  - (a) planned restriction windows;
  - (b) dispatcher-implemented events, which are not available;
  - (c) measured national wind MW;
  - (d) counterfactual unconstrained wind MW, which is unobserved and never imputed.
- The summary is a planned schedule, not dispatcher-implemented times. The actual restricted energy exceeded the plan, and implemented times and percentages may differ. Every result is therefore also shown with each window widened by ±1 h.
- The restriction covered all generation proportionally, not wind alone. The summary contains no plant-level or wind-specific values.
- The GSE series used here is the national wind total. **No energy is attributed to Ruisi, Kartli or Zemo, nor to wind as a whole.**
- December restriction hours were not supplied, so December labels have unknown status.
- The tag file is not committed. Only the aggregate results below are published.

**Observed signature, national wind only.** Analysis-time ICON hub wind was mapped through a power curve fitted on 08-18.12. Hours with an expected output above 40 MW give:

| Hours | Hours, days | Actual / curve |
|---|---|---:|
| Planned restriction hours | 70 h, 9 days | 0.78 |
| Same days, outside restriction ±1 h | 56 h, 10 days | 0.99 |

This is **consistent with** reduced wind injection during the planned windows. It is not a measurement of curtailed wind energy, and no counterfactual MW is derived from it.

**Training-eligibility experiment.**
- **Model.** Power Curve + ICON, 21-day window, same backtest. Test days 24.11-18.12: 22 days and 528 h.
- **Evaluation hours.** All variants are scored on the **same 446 h: hours outside the identified November planned restriction windows ±1 h**.
  - These are **not** verified physically uncurtailed hours.
  - 240 of them (10 target days, 01-13.12) fall in a period for which owner materials indicate restrictions, but no reconciled hour-level schedule was used here.
- **Variants.** Each one drops a different set of restriction hours from training only:
  - `full`: no exclusion;
  - `excl_planned`: the planned hours;
  - `excl_pm1h`: the planned hours ±1 h;
  - `excl_days`: all hours of every restriction day.
- **Training window (QA W84-1).** Every variant keeps the baseline's 21-day boundary. That boundary is computed from the unmasked training rows, and the mask is applied inside it. The clip bound is the unmasked training maximum, as in the baseline.
  - **Fixture check:** with constant wind, MW equal to the day of month and 24-30.11 excluded, the baseline predicts 20.0 MW. Exclusion inside the frozen window predicts 16.5 MW, and the earliest training row is 10.11.
  - A no-exclusion variant equals the baseline.
  - The evaluation-hour keys are identical across variants: 528, with 0 fallbacks.
  - The earlier combined intervention (mask first, then recompute the window) is kept as `excl_days_shifted`. On these data, its predictions are identical to `excl_days` (maximum difference 0.0 MW), so the boundary did not move for any issue here. All figures below are unchanged by the fix.

| Segment | Hours | full MAE / bias | excl_planned | excl_pm1h | excl_days |
|---|---:|---|---|---|---|
| All | 446 | 28.6 / -10.5 | 29.0 / -6.8 | 28.0 / -5.1 | 40.3 / -22.6 |
| Forecast > 150 MW (known at issue) | 86 | 26.9 / -5.2 | 28.0 / +4.1 | 27.8 / +6.5 | 29.0 / +8.8 |
| Actual > 150 MW (evaluation only) | 132 | 47.2 / -43.8 | 44.0 / -37.1 | 40.6 / -33.3 | 79.5 / -72.5 |
| Actual > 150 MW, target ≤ 07.12 | 64 | 75.1 / -75.1 | 67.6 / -67.6 | 61.2 / -61.1 | 139.8 / -137.8 |
| Actual > 150 MW, target ≥ 08.12 | 68 | 20.9 / -14.3 | 21.8 / -8.5 | 21.3 / -7.1 | 22.7 / -11.1 |

ΔMAE vs `full`, with a 95% paired day-block bootstrap CI over the 22 days:

| Variant | ΔMAE (MW) | 95% CI |
|---|---:|---|
| `excl_planned` | +0.41 | [-2.01, +2.46] |
| `excl_pm1h` | -0.59 | [-3.67, +1.99] |
| `excl_days` | +11.74 | [+2.25, +24.73] |

**December sensitivity (conservative).** This drops all target days 01-13.12. 206 h and 12 days remain.

| Variant | ΔMAE vs `full` (MW) | 95% CI |
|---|---:|---|
| `excl_planned` | +1.33 | [+0.16, +2.79] |
| `excl_pm1h` | +0.07 | [-1.00, +0.94] |

On the same 206 h:

| Variant | MAE | Bias | High-actual bias (60 h) |
|---|---:|---:|---:|
| `full` | 31.9 | -15.1 | -47.9 |
| `excl_pm1h` | 32.0 | -12.6 | -45.4 |

The conclusion does not change: excluding restriction labels from training gives no robust gain.

**Reading.**
These are consistency checks, not causal attribution. A non-significant ablation does not attribute the bias.
1. **Excluding the tagged hours moves the high-hour bias by about 7-14 MW, but MAE does not change significantly.** About -61 MW of bias remains on target days up to 07.12. The actual contribution of restrictions is **unresolved**, because the tags are incomplete planned windows and no implemented or plant-availability record is available.
2. **`excl_days` is a sample-depletion artefact, not regime evidence.**
   - The frozen window retains so few windy hours that the isotonic curve's ceiling collapses: the maximum daily forecast is 30-34 MW on 29.11-02.12, against 117-129 MW for `full`.
   - An earlier version of this section read it as support for a fleet-regime cause. That reading is withdrawn.
   - Restricted hours inside the evaluation would lower the actuals and so push toward overprediction. The observed sign is underprediction.
3. **Ruisi's phased commissioning stays a hypothesis.** It cannot be separated plant by plant with the national series.
   - Untagged hours on 17-23.11 still ran at 0.77 of the December curve (19 h, a small sample).
   - Untagged hours on 24-30.11 ran at 1.06, and all hours on 01-07.12 at 1.04.
   - This is consistent with a fleet-level step change, but not proof of one. A capacity or availability record is needed to attribute it.

**Decision.**
- The serving model is unchanged. The best variant (`excl_pm1h`) is not a robust improvement.
- If dispatcher-implemented, timestamped restriction records become available, use them for confirmed hours:
  - drop those hours from training;
  - report them as missing for the unconstrained target, never imputed.
- This cohort is a hindcast and is **not** operational validation.

**Reproduce.** Run `curtail.py <data> <forecast-data copy> <tags.csv> <out>`, then `curtail_eval.py <out>` and `curtail_signature.py <out>`. Inputs are as listed under "Inputs (exact)" above. The tags CSV has the columns `date,start_local,end_local,pct`.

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

**E2. NWP wind is not the driver.** In the >150 MW hours, the issue-time ICON hub wind (10.67 m/s) equals the near-target ICON run (10.64 m/s), and 37% of those hours were forecast lower. The exception is 14.12, where the issue wind was 9.0 m/s against 10.9 m/s near target.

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

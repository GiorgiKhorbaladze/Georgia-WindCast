# OpenSTEF forecasting engine (experimental)

OpenSTEF (LF Energy, https://github.com/OpenSTEF/openstef) is integrated as an additional engine
in the existing forecasting architecture. It does not replace any model.

**Off by default:** merging starts nothing. Scheduled runs begin only after the owner sets the
repository variable `OPENSTEF_ENABLED=true`. A manual `workflow_dispatch` is a separate,
owner-initiated run. `PUBLISH_FORECAST` stays `False` in either case.

| Item | Value |
|---|---|
| Version | OpenSTEF **4.7.1**, released 13.11.2026. It is the newest release that is at least two weeks old, which is the repository pin rule; 4.7.2 and 4.8.0 were newer. |
| Packages | `openstef-core`, `openstef-models[xgb-cpu,lgbm]`, `openstef-foundation-models[cpu]` (`streamlit_cloud/forecast-openstef-requirements.txt`). The lock is constrained to `forecast-ml-requirements.txt`, so no shared pin changes. |
| Models | `openstef_xgboost`: XGBoostForecaster, multi-quantile pinball loss. `openstef_lgbm`: LGBMForecaster. `openstef_chronos2`: Chronos-2 small, ONNX, CPU, zero-shot. |
| Hyper-parameters | OpenSTEF library defaults, fixed before evaluation; only the seed is set. Nothing is tuned on test folds. |
| Code | `streamlit_cloud/forecasting/openstef_engine.py`, `forecasting/run.py` (`openstef` command). |
| Schedule | `.github/workflows/forecast-openstef.yml`, every 6 h on a free `ubuntu-latest` runner, **only when `vars.OPENSTEF_ENABLED == 'true'`**. |

## How it fits the existing design

### Same evaluation as every model

`tournament.run` is used unchanged:

- the same independent local-day folds (rolling origin);
- the same issue times and hourly targets (complete hours only);
- the same common-cases rule and day-block bootstrap.

Horizons are 1, 3, 6, 24 and **48 h**. The comparison includes the fast existing challengers
(persistence, ridge, XGBoost, LightGBM, CatBoost) on the same data snapshot. SARIMA and GRU stay
in the daily tournament only, because of runtime.

### No leakage

- **Features for issue time t:**
  - GSE hours that ended at or before t;
  - the newest ICON run with run ≤ t and retrieved ≤ t, read at the target hour.
- **Training rows:** only rows whose target ended before the test day.
- **OpenSTEF's own lag transform is not used.** It assumes a continuous history up to the
  forecast start; our lags are built per horizon from data known at t.
- **Chronos-2** receives only values before t. A test checks that values after t do not change
  its output.

### Weather input

`windspeed` is the mean as-of ICON hub-height wind (80/120 m) at the Kartli/Ruisi and Zemo points.
It goes through OpenSTEF's `WindPowerFeatureAdder` and is used where known, never filled.

### Live issue

- **When:** every 6 h, for hours 1-48. The issue runs before the daily evaluation.
- **Timing (QA W76-1):** `issued_at` is read after the forecasts are computed. Hours already over
  by then are dropped and reported.
- **Inputs (W76-3):** `weather_run_utc` is the as-of run the features actually used.
  `inputs_sha256` hashes a manifest of:
  - the full GSE snapshot up to the cutoff;
  - every weather run available by the issue hour (run, retrieved, payload SHA-256);
  - the model, feature, OpenSTEF and Chronos versions.
- **Outcomes (W76-4):** every (model, hour) is recorded as issued, expired, insufficient data or
  error. An attempt is:
  - success, when every hour is issued or expired;
  - partial, when hours are still missing;
  - failed, when no record was written. This exits 2; the workflow still commits the status.
- **Retries (W76-4):** at the same cutoff, up to 4 attempts retry only the missing, still-future
  hours.
  - Attempts are counted per cutoff, including attempts that wrote nothing.
  - After the limit, no model runs and a failed status stays failed.
  - Hours that are over before or during computation are terminal, whether or not a prediction
    existed.
  - Existing ledger rows are never rewritten.
- **Data cutoff:** the same cutoff as the baselines (`state.json`), so live scoring has common
  cases with persistence.
- **Records:** written to the append-only ledger under the existing contract (`1h` cadence). Hours
  already started at the cutoff are never issued.
- **Evaluation:** the existing live evaluation and publication gate (`forecasting/gate.py`)
  then treat the OpenSTEF models like any model.
- **Eligibility:** automatic once the live record meets the gate:
  - at least 28 independent days and 500 cases;
  - skill CI above 0;
  - |bias| ≤ 0.3 MAE;
  - operational completeness.
- **Fixes:** `latest.csv` now holds the newest issue of *every* model, with q10/q90 when present.
  Before, it held only the globally newest issue time, which would have hidden models that
  issue on a different schedule.

### Website

The Forecast page gains an OpenSTEF section showing:

- status;
- the selected model: lowest mean MAE over the horizons where all OpenSTEF models were scored.
  The comparison is GSE-only, where all three models, Chronos-2 included, are scored on the same
  cases. The weather variant is used only once a weather column actually passes the 80 % rule.
  (Corrected 30.11.2026: the first rule preferred the weather variant even when it used no
  weather. That silently dropped Chronos-2 and showed LightGBM.)
- forecast update time and data cutoff;
- historical validation;
- comparison with the existing models;
- the P10-P90 interval check.

MW values appear only through the existing fail-closed path: `PUBLISH_FORECAST` must be on (it
stays **False**) and the (model, horizon) must pass the live gate.

### Intervals

P10/P90 come from OpenSTEF quantile regression, plus OpenSTEF's `ConformalizedQuantileCalibrator`
fitted on a chronological hold-out (the last 25 % of training rows, at least 100 rows). OpenSTEF's
default fits post-processing on in-sample predictions, which is invalid for conformal
calibration.

An interval is written to the ledger and shown only where the out-of-sample coverage is within
0.05 of 0.80 on at least 200 cases.

## Results (local run on the real archive, 30.11.2026, after QA fixes W76-1..5)

**Data:**

- GSE: 656 complete hours, 30.10-29.11.2026.
- Folds: 24 independent test days at 1-6 h, 23 at 24 h and 20 at 48 h.
- ICON as-of runs: 35, from 21.11.2026 only.

All values below are MAE in MW, with skill against persistence and its 90 % day-block CI.

| Horizon | Persistence | Best existing | OpenSTEF LightGBM | OpenSTEF XGBoost | OpenSTEF Chronos-2 |
|---|---|---|---|---|---|
| 1 h | 11.6 | ridge 11.9 (−0.02) | 14.0 (−0.20 [−0.37, −0.05]) | 15.9 (−0.37) | 15.5 (−0.34 [−0.58, −0.13]) |
| 3 h | 26.2 | ridge 27.3 | 32.5 (−0.24) | 38.9 (−0.49) | **25.9** (+0.01 [−0.11, +0.11]) |
| 6 h | 42.2 | ridge 42.3 | 48.6 (−0.15) | 54.9 (−0.30) | **37.9** (+0.10 [−0.04, +0.22]) |
| 24 h | 60.0 | ridge 54.9 (+0.09) | 71.3 (−0.19) | 71.6 (−0.19) | **53.9** (+0.10 [−0.04, +0.24]) |
| 48 h | 80.7 | **LightGBM 51.9** (+0.36 [+0.15, +0.52]) | 66.0 (+0.18 [−0.02, +0.37]) | 67.0 (+0.17) | 60.1 (+0.26 [+0.06, +0.44]) |

**Weather.** The tournament uses a weather column only if it is known for at least 80 % of the
training rows. With 9 of 31 days covered, no column passes. OpenSTEF now obeys the same rule
(QA W76-2), so its "+ weather" variant is identical to GSE-only today.

An earlier draft reported a weather benefit, for example LightGBM at 24 h: 57.8 MW against 71.3 MW
without weather. That figure bypassed this rule, so it was not a like-for-like comparison and has
been withdrawn. Weather columns enter automatically once they cover 80 % of the training rows.
Because the training window grows with the archive, this needs a long as-of weather record.

Bias (MW), from the same run:

- Chronos-2: −11 to −35, consistently low.
- OpenSTEF LightGBM: −7 to +0.4.
- Existing tree models at 24-48 h: about −20.

**P10-P90 coverage** (target 80 %):

| Model | Coverage |
|---|---|
| OpenSTEF XGBoost | 13-35 % |
| OpenSTEF LightGBM | 30-51 % |
| Chronos-2 | 51-57 % |

No interval is validated, so none is written or shown.

**Reading:**

- No OpenSTEF model has a skill interval above 0 at 1-24 h.
- At 48 h, Chronos-2 beats persistence (CI above 0), but the existing LightGBM and CatBoost are
  better.
- Chronos-2 has the lowest MAE at 3-24 h, but its CI includes 0 and its bias is large.
- These are backtest numbers, which never count for the publication gate. Live evidence starts
  with the first scheduled run.

## Resources

All on the free GitHub runner (4 vCPU); no GPU and no paid API.

| Resource | Measurement |
|---|---|
| Install | about 640 MB virtual environment; with `onnxruntime` about 770 MB |
| Chronos-2 small weights | 112 MB from the public HuggingFace Hub, Apache-2.0, pinned revision |
| 48 h issue (runs first) | about 85 s |
| Daily comparison (local, 4 cores) | about 10-11 min |
| Workflow timeout | 50 min |
| Streamlit | runs nothing; it reads one JSON file |

## Limitations

- **History:** 31 days of GSE data and 9 days of as-of weather. The model is experimental and no
  forecast values are published.
- **Weather source:** only ICON (Open-Meteo) as-of runs are used. The GFS, ECMWF and Visual
  Crossing variants remain in the daily tournament.
- **72 h:** not issued. ICON as-of runs cover 4 days, but there is no validated evidence beyond
  48 h.
- **Chronos-2:** only the small checkpoint, univariate. Covariates and the base checkpoint were
  not evaluated, because of CPU time.

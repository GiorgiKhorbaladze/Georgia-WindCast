"""Build the diagnostic table for the Day-Ahead weather cohort (read-only inputs)."""
import sys, json
from datetime import datetime, UTC
from pathlib import Path
import numpy as np, pandas as pd
from forecasting import run as R, day_ahead as da, tournament as T, weather_points as wp

data, out, dst = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
now = datetime(2026, 12, 19, 8, 6, 29, tzinfo=UTC)
obs = R.load_obs(data, now.date(), R.EVAL_DAYS)
y = T.hourly(obs)
runs, load, prov = wp.icon_source(out, data)
wx = T.weather_features(runs, load, ("east",))
H = pd.read_csv(out / "evaluation" / "dayahead_backtest_hourly.csv.gz", parse_dates=["start_utc", "issued_at_utc"])
rep = json.load(open(out / "evaluation" / "dayahead.json"))
days = set()
for d in rep["kinds"]["backtest"]["daily"]:
    pass
H = H[H.model_id.isin(["power_curve+wx", "lightgbm+wx", "xgboost+wx", "persistence", "climatology", "lightgbm"])]
# issue-time forecast wind at each target (same as-of rule as the model): cutoff = data cutoff per target_date
fc = H.drop_duplicates(["target_date", "hour_local"])[["target_date", "hour_local", "start_utc"]].copy()
# reconstruct cutoff per target day: issue day = target - 1, cutoff = da.cutoff_for(y, scheduled issue)
cut = {}
for t in sorted(fc.target_date.unique()):
    issue_day = (pd.Timestamp(t) - pd.Timedelta(days=1)).date()
    cut[t] = da.cutoff_for(y, da.scheduled_issue(issue_day))
fc["cutoff"] = fc.target_date.map(cut)
fc = fc.dropna(subset=["cutoff"])
W = wx(pd.DatetimeIndex(fc["cutoff"]), pd.DatetimeIndex(fc["start_utc"]))
fc["wx_issue"] = W[T.WX_PRIMARY].to_numpy()
# analysis proxy: newest run available at the target hour itself (lead ~0-6 h)
A = wx(pd.DatetimeIndex(fc["start_utc"]), pd.DatetimeIndex(fc["start_utc"]))
fc["wx_analysis"] = A[T.WX_PRIMARY].to_numpy()
fc["actual_mw"] = y.reindex(pd.DatetimeIndex(fc["start_utc"])).to_numpy()
fc.to_csv(dst / "diag_targets.csv", index=False)
H.to_csv(dst / "diag_hourly.csv", index=False)
y.to_frame("y").to_csv(dst / "y_hourly.csv")
print(len(fc), fc[["wx_issue", "wx_analysis"]].notna().mean().to_dict(), prov)

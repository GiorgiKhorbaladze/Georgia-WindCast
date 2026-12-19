"""Rolling-origin challengers for Day-Ahead (offline). Every forecast for target day d uses only data
available at its issue (d-1 12:00 local): GSE hours ended <= cutoff, as-of weather. Selection and
calibration use only delivery days <= d-2 (fully observed before the issue)."""
import sys, json
from datetime import datetime, UTC, date, timedelta
from pathlib import Path
import numpy as np, pandas as pd
from forecasting import run as R, day_ahead as da, tournament as T, weather_points as wp, mlmodels as ML

data, out, dst = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
now = datetime(2026, 12, 19, 8, 6, 29, tzinfo=UTC)
obs = R.load_obs(data, now.date(), R.EVAL_DAYS)
y = T.hourly(obs)
runs, load, _ = wp.icon_source(out, data)
wx = T.weather_features(runs, load, ("east",))

class PCw(ML.PowerCurve):
    def __init__(self, w):
        super().__init__(); self.RECENT_DAYS = w; self.model_id = f"pc{w}"

rows = []
for w in (7, 10, 14, 21, 28):
    fc, notes = da.backtest(obs, [], [PCw(w)], wx, runs, "icon_openmeteo")
    for f in fc:
        if not f.model_id.endswith("+wx"):
            continue
        r = f.record()
        for k, h in enumerate(r["hours"]):
            rows.append(dict(model=f"pc{w}", target_date=r["target_date"], hour_local=k, start_utc=h["start_utc"], f=h["mw"]))
P = pd.DataFrame(rows)
P["start_utc"] = pd.to_datetime(P.start_utc)
P["a"] = y.reindex(pd.DatetimeIndex(P.start_utc)).to_numpy()
P.to_csv(dst / "pc_windows.csv", index=False)
print(P.groupby("model").target_date.nunique().to_dict())

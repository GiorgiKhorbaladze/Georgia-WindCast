"""Curtailment-aware offline evaluation (Issue #57, 19.12.2026). Read-only.
Tags: owner-supplied planned restriction windows, local Asia/Tbilisi, [start,end) hours.
Tags are used only for training-sample eligibility and evaluation strata, never as forecast input."""
import sys
from datetime import datetime, UTC
from pathlib import Path
import numpy as np, pandas as pd
from forecasting import run as R, day_ahead as da, tournament as T, weather_points as wp, mlmodels as ML

data, out, tagf, dst = map(Path, sys.argv[1:5])
now = datetime(2026, 12, 19, 8, 6, 29, tzinfo=UTC)
obs = R.load_obs(data, now.date(), R.EVAL_DAYS)
y = T.hourly(obs)
runs, load, _ = wp.icon_source(out, data)
wx = T.weather_features(runs, load, ("east",))

tg = pd.read_csv(tagf, dtype=str)
def hours(pad):
    s = set()
    for r in tg.itertuples():
        a = pd.Timestamp(f"{r.date} {r.start_local}:00", tz="Asia/Tbilisi") - pd.Timedelta(hours=pad)
        b = pd.Timestamp(f"{r.date} {r.end_local}:00", tz="Asia/Tbilisi") + pd.Timedelta(hours=pad)
        s |= set(pd.date_range(a, b, freq="h", inclusive="left").tz_convert("UTC"))
    return s
TAG0, TAG1 = hours(0), hours(1)
cdays = sorted({pd.Timestamp(r.date) for r in tg.itertuples()})
TAGD = set()
for d in cdays:
    TAGD |= set(pd.date_range(pd.Timestamp(d, tz="Asia/Tbilisi"), periods=24, freq="h").tz_convert("UTC"))

class PCx(ML.PowerCurve):
    def __init__(self, name, excl):
        super().__init__(); self.model_id = name; self.excl = excl
    def fit_predict(self, train, test, feats, horizon, y):
        if self.excl:
            train = train[~train["target_start"].isin(self.excl)]
        return super().fit_predict(train, test, feats, horizon, y)

rows = []
for name, ex in (("full", None), ("excl_planned", TAG0), ("excl_pm1h", TAG1), ("excl_days", TAGD)):
    fc, _ = da.backtest(obs, [], [PCx(name, ex)], wx, runs, "icon_openmeteo")
    for f in fc:
        if not f.model_id.endswith("+wx"):
            continue
        r = f.record()
        for k, h in enumerate(r["hours"]):
            rows.append(dict(variant=name, target_date=r["target_date"], start_utc=h["start_utc"], f=h["mw"]))
P = pd.DataFrame(rows); P["start_utc"] = pd.to_datetime(P.start_utc, utc=True)
P["a"] = y.reindex(pd.DatetimeIndex(P.start_utc)).to_numpy()
P["tag0"] = P.start_utc.isin(TAG0); P["tag1"] = P.start_utc.isin(TAG1)
P.to_csv(dst / "curt_backtest.csv", index=False)

# observed signature: actual vs a December-fitted wind curve, on Nov hours (analysis wind, lead ~0-6 h)
idx = y.dropna().index
A = wx(idx, idx)[T.WX_PRIMARY]
S = pd.DataFrame({"y": y.reindex(idx), "w": A}).dropna()
S["tag0"] = S.index.isin(TAG0); S["tag1"] = S.index.isin(TAG1)
S.to_csv(dst / "curt_signature.csv")
print(P.groupby("variant").target_date.nunique().to_dict(), len(S))

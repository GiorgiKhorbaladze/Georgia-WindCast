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
    """Eligibility mask applied INSIDE the frozen pre-exclusion window (QA W84-1): the 21-day boundary
    is computed from the unmasked training rows, exactly as the baseline, and the clip bound uses the
    unmasked training maximum (same as the baseline). Excluding recent hours can never admit older rows.
    shift=True reproduces the earlier, combined intervention (mask first, window recomputed after)."""
    def __init__(self, name, excl, shift=False):
        super().__init__(); self.model_id = name; self.excl = excl or set(); self.shift = shift
        self.fallbacks = 0; self.earliest = []
    def fit_predict(self, train, test, feats, horizon, y):
        from forecasting.tournament import WX_PRIMARY
        if self.shift:
            return super().fit_predict(train[~train["target_start"].isin(self.excl)], test, feats, horizon, y)
        start = train["target_start"].max() - pd.Timedelta(days=self.RECENT_DAYS)
        tr = train[(train["target_start"] > start) & train[WX_PRIMARY].notna()]
        tr = tr[~tr["target_start"].isin(self.excl)]
        if len(tr) < 48:
            self.fallbacks += 1
            raise ML.InsufficientData("fewer than 48 eligible rows in the frozen window")
        self.earliest.append(tr["target_start"].min())
        knots, values = ML.isotonic(tr[WX_PRIMARY].to_numpy(float), tr["y"].to_numpy(float))
        return ML._clip(np.interp(test[WX_PRIMARY].to_numpy(float), knots, values), train)

def _fixture():
    """QA W84-1 synthetic fixture: 1-30.11 hourly, wind 10 m/s, MW = day of month; exclude 24-30.11."""
    from forecasting.tournament import WX_PRIMARY
    t = pd.date_range("2026-11-01", "2026-12-01", freq="h", tz="UTC", inclusive="left")
    tr = pd.DataFrame({"target_start": t, WX_PRIMARY: 10.0, "y": t.day.astype(float)})
    te = pd.DataFrame({WX_PRIMARY: [10.0]})
    ex = set(t[t.day >= 24])
    base = ML.PowerCurve().fit_predict(tr, te, [WX_PRIMARY], 24, None)[0]
    m0 = PCx("f0", None); assert m0.fit_predict(tr, te, [WX_PRIMARY], 24, None)[0] == base  # (3)
    m1 = PCx("f1", ex); p1 = m1.fit_predict(tr, te, [WX_PRIMARY], 24, None)[0]
    assert m1.earliest[0] >= pd.Timestamp("2026-11-10", tz="UTC"), m1.earliest  # (1), (2)
    print(f"fixture: baseline {base:.1f}, frozen-window exclusion {p1:.1f}, earliest {m1.earliest[0]}")
_fixture()

rows = []
models = {}
for name, ex, sh in (("full", None, False), ("excl_planned", TAG0, False), ("excl_pm1h", TAG1, False),
                     ("excl_days", TAGD, False), ("excl_days_shifted", TAGD, True)):
    models[name] = m = PCx(name, ex, sh)
    fc, _ = da.backtest(obs, [], [m], wx, runs, "icon_openmeteo")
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
keys = {v: set(map(tuple, g.dropna(subset=["f", "a"])[["target_date", "start_utc"]].astype(str).to_numpy())) for v, g in P.groupby("variant")}
assert all(k == keys["full"] for k in keys.values()), {v: len(k) for v, k in keys.items()}  # (4)
print("evaluation keys identical across variants:", len(keys["full"]), "; fallbacks:", {n: m.fallbacks for n, m in models.items()})

# observed signature: actual vs a December-fitted wind curve, on Nov hours (analysis wind, lead ~0-6 h)
idx = y.dropna().index
A = wx(idx, idx)[T.WX_PRIMARY]
S = pd.DataFrame({"y": y.reindex(idx), "w": A}).dropna()
S["tag0"] = S.index.isin(TAG0); S["tag1"] = S.index.isin(TAG1)
S.to_csv(dst / "curt_signature.csv")
print(P.groupby("variant").target_date.nunique().to_dict(), len(S))

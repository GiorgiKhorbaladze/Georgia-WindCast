import sys
import numpy as np, pandas as pd
D = sys.argv[1]
H = pd.read_csv(f"{D}/diag_hourly.csv", parse_dates=["start_utc"])
F = pd.read_csv(f"{D}/diag_targets.csv", parse_dates=["start_utc", "cutoff"])
y = pd.read_csv(f"{D}/y_hourly.csv", index_col=0, parse_dates=True)["y"]
M = ["power_curve+wx", "lightgbm+wx", "xgboost+wx", "persistence"]
days = sorted(set.intersection(*[set(H[H.model_id == m].target_date) for m in M]))
valid = H[H.model_id == "persistence"].groupby("target_date").actual_mw.apply(lambda s: s.notna().sum())
days = [d for d in days if valid.get(d, 0) >= 20]
print("cohort days", len(days), days[0], days[-1])
H = H[H.target_date.isin(days)].merge(F[["target_date", "hour_local", "wx_issue", "wx_analysis", "cutoff"]], on=["target_date", "hour_local"], how="left")
H["e"] = H.forecast_mw - H.actual_mw
P = H[(H.model_id == "power_curve+wx") & H.actual_mw.notna()].copy()
L = H[(H.model_id == "lightgbm+wx") & H.actual_mw.notna()].copy()
def tab(g, by):
    return g.groupby(by, observed=True).agg(n=("e", "size"), mae=("e", lambda x: x.abs().mean()), bias=("e", "mean"),
                                           f=("forecast_mw", "mean"), a=("actual_mw", "mean")).round(1)
print("\n[1] actual regime"); 
for m, g in (("PC", P), ("LGB", L)):
    g = g.assign(reg=pd.cut(g.actual_mw, [-np.inf, 10, 150, np.inf], labels=["<10", "10-150", ">150"]))
    print(m); print(tab(g, "reg").to_string())
print("\n[2] forecast regime (calibration, issue-time observable)")
for m, g in (("PC", P), ("LGB", L)):
    g = g.assign(reg=pd.cut(g.forecast_mw, [-np.inf, 10, 50, 100, 150, 200, np.inf]))
    print(m); print(tab(g, "reg").to_string())
print("\n[3] NWP wind: issue-time forecast vs near-target analysis proxy (m/s), by actual regime")
P["dwx"] = P.wx_issue - P.wx_analysis
P["reg"] = pd.cut(P.actual_mw, [-np.inf, 10, 150, np.inf], labels=["<10", "10-150", ">150"])
print(P.groupby("reg", observed=True).agg(n=("dwx", "count"), wx_issue=("wx_issue", "mean"), wx_analysis=("wx_analysis", "mean"), d=("dwx", "mean"), dabs=("dwx", lambda x: x.abs().mean())).round(2).to_string())
hi = P[P.actual_mw > 150]
print("high hours: share with issue wind < analysis wind:", round((hi.dwx < 0).mean(), 3), "corr(e, dwx) all:", round(P[["e", "dwx"]].corr().iloc[0, 1], 3))
print("\n[4] high-hour bias by issue-time training exposure (hours >150 MW in the 21 days before cutoff)")
def exposure(c):
    w = y[(y.index + pd.Timedelta(hours=1) <= c) & (y.index > c - pd.Timedelta(days=21))]
    return int((w > 150).sum()), float(w.max())
ex = {d: exposure(P[P.target_date == d].cutoff.iloc[0]) for d in days}
P["exp_hi"] = P.target_date.map(lambda d: ex[d][0]); P["train_max"] = P.target_date.map(lambda d: ex[d][1])
hi = P[P.actual_mw > 150]
print(hi.groupby("target_date").agg(n=("e", "size"), bias=("e", "mean"), fmax=("forecast_mw", "max"), amax=("actual_mw", "max"),
      exp_hi=("exp_hi", "first"), train_max=("train_max", "first"), wx_i=("wx_issue", "mean"), wx_a=("wx_analysis", "mean")).round(1).to_string())
print("\n[5] bias by lead (hour_local)")
print(tab(P.assign(lb=pd.cut(P.hour_local, [-1, 5, 11, 17, 23])), "lb").to_string())
print("\n[6] high-hour bias by lead"); print(tab(hi.assign(lb=pd.cut(hi.hour_local, [-1, 5, 11, 17, 23])), "lb").to_string())
print("\n[7] timing: per day best shift (h) minimising MAE, shifts -3..3")
sh = []
for d, g in P.sort_values("hour_local").groupby("target_date"):
    a, f = g.actual_mw.to_numpy(), g.forecast_mw.to_numpy()
    best = min(range(-3, 4), key=lambda k: np.nanmean(np.abs(np.roll(f, k)[max(k,0):24+min(k,0)] - a[max(k,0):24+min(k,0)])))
    sh.append(best)
print(pd.Series(sh).value_counts().sort_index().to_dict())
print("\n[8] daily energy (MWh)")
E = P.groupby("target_date").agg(f=("forecast_mw", "sum"), a=("actual_mw", "sum"), n=("e", "size"))
E = E[E.n == 24]; E["d"] = E.f - E.a
print("days", len(E), "mean abs", round(E.d.abs().mean(), 1), "mean net", round(E.d.mean(), 1), "abs % (a>=240)", round((E.d.abs() / E.a)[E.a >= 240].mean() * 100, 1))

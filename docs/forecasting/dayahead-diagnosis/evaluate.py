import sys, json, numpy as np, pandas as pd
D = sys.argv[1]
P = pd.read_csv(f"{D}/pc_windows.csv", parse_dates=["start_utc"])
Hh = pd.read_csv(f"{D}/diag_hourly.csv", parse_dates=["start_utc"])
base_prod = Hh[Hh.model_id == "power_curve+wx"][["target_date", "hour_local", "forecast_mw"]]
chk = P[P.model == "pc21"].merge(base_prod, on=["target_date", "hour_local"])
print("pc21 == production power_curve+wx:", np.allclose(chk.f.round(4), chk.forecast_mw, atol=1e-3), len(chk))
lgb = Hh[Hh.model_id == "lightgbm+wx"].rename(columns={"forecast_mw": "f", "actual_mw": "a"})[["target_date", "hour_local", "start_utc", "f", "a"]].assign(model="lgb_wx")
W = P.pivot_table(index=["target_date", "hour_local"], columns="model", values="f")
A = P.drop_duplicates(["target_date", "hour_local"]).set_index(["target_date", "hour_local"])["a"]
days = sorted(set(P.target_date))
valid = A.groupby(level=0).apply(lambda s: s.notna().sum())
days = [d for d in days if valid[d] >= 20]
dd = lambda d: pd.Timestamp(d)
def past_days(d):  # delivery days fully observed before the issue of d (issue = d-1 12:00 local)
    return [p for p in days if dd(p) <= dd(d) - pd.Timedelta(days=2)]
def day_mae(col, p):
    s = (W.loc[p, col] - A.loc[p]).abs(); return s.mean()
# C1 nested window selection
sel = {}
for d in days:
    pd_ = past_days(d)[-7:]
    if len(pd_) >= 3:
        sel[d] = min(["pc7", "pc10", "pc14", "pc21", "pc28"], key=lambda c: np.nanmean([day_mae(c, p) for p in pd_]))
    else:
        sel[d] = "pc21"
C1 = pd.concat([W.loc[d, sel[d]].rename("f").to_frame().assign(target_date=d) for d in days])
# C2 linear residual calibration on pc21, past days only
cal = []
for d in days:
    pd_ = past_days(d)[-14:]
    f = W.loc[d, "pc21"].to_numpy(float)
    if len(pd_) >= 5:
        X = np.concatenate([W.loc[p, "pc21"].to_numpy(float) for p in pd_]); Y = np.concatenate([A.loc[p].to_numpy(float) for p in pd_])
        m = np.isfinite(X) & np.isfinite(Y); b, a0 = np.polyfit(X[m], Y[m], 1)
        f = np.clip(a0 + b * f, 0, np.nanmax(Y[m]))
    cal.append(pd.DataFrame({"target_date": d, "hour_local": range(24), "f": f}))
C2 = pd.concat(cal)
def frame(name, df):
    df = df.reset_index() if "hour_local" not in df.columns else df
    if "hour_local" not in df.columns: df = df.rename(columns={"level_1": "hour_local"})
    return df.merge(A.rename("a").reset_index(), on=["target_date", "hour_local"]).assign(model=name)
C1f = C1.reset_index().rename(columns={"index": "hour_local"})
cands = {"B0 power_curve+wx (21 d)": frame("B0", W["pc21"].rename("f").reset_index()),
         "C1 nested window": frame("C1", C1f[["target_date", "hour_local", "f"]]),
         "C2 linear recal (past 14 d)": frame("C2", C2),
         "lightgbm+wx": lgb[lgb.target_date.isin(days)][["target_date", "hour_local", "f", "a"]],
         "S: fixed pc14 (ex post, info only)": frame("S", W["pc14"].rename("f").reset_index())}
def metrics(df):
    df = df[df.target_date.isin(days)].sort_values(["target_date", "hour_local"])
    v = df[df.a.notna()]; e = v.f - v.a; hi = v.a > 150; low = v.a < 10
    up = dn = upc = dnc = n_ev = s_hit = cur = t1 = 0; mag = []; fcr = fp = 0
    for d, g in df.groupby("target_date"):
        a = g.a.to_numpy(float); f = g.f.to_numpy(float)
        da_ = np.full(24, np.nan); df_ = np.full(24, np.nan); da_[3:] = a[3:] - a[:-3]; df_[3:] = f[3:] - f[:-3]
        for i in np.where(np.isfinite(da_) & (np.abs(da_) >= 50))[0]:
            s = np.sign(da_[i]); n_ev += 1; s_hit += np.sign(df_[i]) == s
            c = np.sign(df_[i]) == s and abs(df_[i]) >= .5 * abs(da_[i]); cur += c
            t1 += any(np.sign(df_[j]) == s and abs(df_[j]) >= .5 * abs(da_[i]) for j in range(i - 1, i + 2) if 3 <= j < 24)
            mag.append(abs(df_[i] - da_[i]))
            if s > 0: up += 1; upc += c
            else: dn += 1; dnc += c
        for j in np.where(np.isfinite(df_) & (np.abs(df_) >= 50) & np.isfinite(da_))[0]:
            fcr += 1; fp += not any(np.isfinite(da_[k]) and abs(da_[k]) >= 50 and np.sign(da_[k]) == np.sign(df_[j]) for k in range(j - 1, j + 2) if 3 <= k < 24)
    E = df.groupby("target_date").apply(lambda g: pd.Series({"n": g.a.notna().sum(), "fd": g.f.sum(), "ad": g.a.sum()}), include_groups=False)
    E = E[E.n == 24]; de = E.fd - E.ad
    return {"MAE": e.abs().mean(), "RMSE": np.sqrt((e ** 2).mean()), "bias": e.mean(), "hi_MAE": e[hi].abs().mean(), "hi_bias": e[hi].mean(),
            "low_MAE": e[low].abs().mean(), "ramp_sign": s_hit / n_ev, "ramp_sign+50%": cur / n_ev, "ramp_±1h": t1 / n_ev,
            "up_cur": upc / up, "down_cur": dnc / dn, "ramp_magMAE": np.mean(mag), "fc_ramps": fcr, "false_pos": fp,
            "E_absMWh": de.abs().mean(), "E_netMWh": de.mean(), "E_abs%": (de.abs() / E.ad)[E.ad >= 240].mean() * 100, "days": len(E), "hours": len(v)}
res = {k: metrics(v) for k, v in cands.items()}
T = pd.DataFrame(res).T
pd.set_option("display.width", 250)
print(T.round(3).to_string())
# paired day-block bootstrap of MAE difference vs B0
rng = np.random.default_rng(57)
def dayerr(df):
    v = df[df.target_date.isin(days) & df.a.notna()]; return v.assign(ae=(v.f - v.a).abs()).groupby("target_date").ae.agg(["sum", "count"])
b = dayerr(cands["B0 power_curve+wx (21 d)"])
print("\npaired day-block bootstrap (2000), MAE(candidate) - MAE(B0), 90% CI; per-day wins")
for k in list(cands)[1:]:
    c = dayerr(cands[k]).reindex(b.index); diffs = []
    idx = np.arange(len(b))
    for _ in range(2000):
        s = rng.choice(idx, len(idx)); diffs.append(c["sum"].iloc[s].sum() / c["count"].iloc[s].sum() - b["sum"].iloc[s].sum() / b["count"].iloc[s].sum())
    pdm = c["sum"] / c["count"] - b["sum"] / b["count"]
    print(f"{k:38s} d={pdm.mean():+.2f}  CI90=[{np.percentile(diffs,5):+.2f},{np.percentile(diffs,95):+.2f}]  better days {int((pdm<0).sum())}/{len(pdm)}  worst day {pdm.max():+.1f} ({pdm.idxmax()})")
print("\nC1 selected windows:", pd.Series(sel).value_counts().to_dict())
pd.DataFrame({k: dayerr(v)["sum"] / dayerr(v)["count"] for k, v in cands.items()}).round(1).to_csv(f"{D}/per_day_mae.csv")
T.round(4).to_csv(f"{D}/eval_table.csv")

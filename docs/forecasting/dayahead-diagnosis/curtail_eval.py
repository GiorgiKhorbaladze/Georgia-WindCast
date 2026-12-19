import sys, numpy as np, pandas as pd
d = sys.argv[1]
P = pd.read_csv(f"{d}/curt_backtest.csv", parse_dates=["start_utc"]).dropna(subset=["a"])
W = P.pivot_table(index=["target_date","start_utc","a","tag0","tag1"], columns="variant", values="f").reset_index()
print("test days", W.target_date.min(), W.target_date.max(), W.target_date.nunique(), "hours", len(W), "tag0 in test", W.tag0.sum(), "tag1", W.tag1.sum())
E = W[~W.tag1]
print("eval set (not tagged ±1h):", len(E), "h,", E.target_date.nunique(), "days")
V = ["full","excl_planned","excl_pm1h","excl_days","excl_days_shifted"]
def seg(name, m):
    s = E[m]; out = [name, len(s), s.target_date.nunique()]
    for v in V: e = s[v]-s.a; out += [round(e.abs().mean(),1), round(e.mean(),1)]
    print(*out, sep="\t")
print("seg\th\tdays\t" + "\t".join(f"{v}_MAE\t{v}_bias" for v in V))
seg("all", E.a==E.a)
seg("fc>150 (full)", E.full>150)
seg("act>150", E.a>150)
seg("fc100-150", (E.full>=100)&(E.full<=150))
seg("days<=12-07", E.target_date<="2026-12-07")
seg("days>=12-08", E.target_date>="2026-12-08")
seg("act>150 <=12-07", (E.a>150)&(E.target_date<="2026-12-07"))
seg("act>150 >=12-08", (E.a>150)&(E.target_date>="2026-12-08"))
rng = np.random.default_rng(57)
days = E.target_date.unique()
for v in V[1:]:
    g = E.assign(d=(E[v]-E.a).abs()-(E.full-E.a).abs()).groupby("target_date").d.agg(["sum","size"])
    bs = [g.loc[rng.choice(days,len(days))].pipe(lambda x: x["sum"].sum()/x["size"].sum()) for _ in range(5000)]
    print(v, "dMAE vs full", round(g["sum"].sum()/g["size"].sum(),2), "95% CI", np.round(np.percentile(bs,[2.5,97.5]),2))

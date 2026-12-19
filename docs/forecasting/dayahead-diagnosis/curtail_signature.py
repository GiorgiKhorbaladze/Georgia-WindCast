import sys, numpy as np, pandas as pd
sys.path.insert(0, "."); from forecasting.mlmodels import isotonic
S = pd.read_csv(sys.argv[1]+"/curt_signature.csv", index_col=0, parse_dates=True)
ref = S[(S.index >= "2026-12-08")]
k, v = isotonic(ref.w.to_numpy(float), ref.y.to_numpy(float))
S["ref"] = np.interp(S.w, k, v)
N = S[(S.index >= "2026-11-10") & (S.index < "2026-12-01") & (S.ref > 40)]
N = N.assign(day=N.index.tz_convert("Asia/Tbilisi").date)
cd = set(pd.to_datetime(["2026-11-%02d" % d for d in [17,18,20,21,22,23,24,25,26,27,28,29,30]]).date)
N["cday"] = N.day.isin(cd)
def r(m):
    s = N[m]
    if s.empty: return "h=0"
    return f"h={len(s)} days={s.day.nunique()} sum(actual)/sum(ref)={s.y.sum()/s.ref.sum():.2f} median ratio={np.median(s.y/s.ref):.2f}"
print("ref curve fitted on 08-18.12 (Dec restriction status unknown), hours with ref>40 MW")
print("tagged planned hours      ", r(N.tag0))
print("same days, untagged ±1h   ", r(N.cday & ~N.tag1))
print("10-16.11 (before)         ", r((~N.cday) & (N.index < "2026-11-17")))
print("19.11 (no restriction)    ", r(N.day == pd.Timestamp("2026-11-19").date()))
for a,b in [("2026-11-10","2026-11-17"),("2026-11-17","2026-11-24"),("2026-11-24","2026-12-01")]:
    m=(N.index>=a)&(N.index<b)&~N.tag1; print(f"untagged {a}..{b}", r(m))
D = S[(S.index>="2026-12-01")&(S.index<"2026-12-08")&(S.ref>40)]
print("01-07.12 all hours        ", f"h={len(D)} ratio={D.y.sum()/D.ref.sum():.2f}")

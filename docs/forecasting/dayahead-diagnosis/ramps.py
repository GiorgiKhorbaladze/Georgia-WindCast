import sys, numpy as np, pandas as pd
D=sys.argv[1]
H=pd.read_csv(f"{D}/diag_hourly.csv",parse_dates=["start_utc"])
M=["power_curve+wx","lightgbm+wx","xgboost+wx","persistence"]
days=sorted(set.intersection(*[set(H[H.model_id==m].target_date) for m in M]))
valid=H[H.model_id=="persistence"].groupby("target_date").actual_mw.apply(lambda s:s.notna().sum())
days=[d for d in days if valid.get(d,0)>=20]
def ramp_stats(m, thr=50.0):
    rows=[]; fp=0; fcount=0
    for d,g in H[(H.model_id==m)&H.target_date.isin(days)].sort_values("hour_local").groupby("target_date"):
        a=g.actual_mw.to_numpy(float); f=g.forecast_mw.to_numpy(float)
        da=np.full(24,np.nan); df=np.full(24,np.nan); da[3:]=a[3:]-a[:-3]; df[3:]=f[3:]-f[:-3]
        ev=np.isfinite(da)&(np.abs(da)>=thr)
        for i in np.where(ev)[0]:
            s=np.sign(da[i]); win=lambda k:[j for j in range(i-k,i+k+1) if 3<=j<24 and np.isfinite(df[j])]
            rows.append(dict(day=d,i=i,dir="up" if s>0 else "down",da=da[i],df=df[i],
                sign=np.sign(df[i])==s, sign_mag=(np.sign(df[i])==s) and abs(df[i])>=0.5*abs(da[i]),
                sign_mag_t1=any(np.sign(df[j])==s and abs(df[j])>=0.5*abs(da[i]) for j in win(1)),
                sign_mag_t2=any(np.sign(df[j])==s and abs(df[j])>=0.5*abs(da[i]) for j in win(2)),
                magerr=abs(df[i]-da[i])))
        fev=np.isfinite(df)&(np.abs(df)>=thr)&np.isfinite(da)
        for j in np.where(fev)[0]:
            fcount+=1
            if not any(np.isfinite(da[k]) and abs(da[k])>=thr and np.sign(da[k])==np.sign(df[j]) for k in range(j-1,j+2) if 3<=k<24): fp+=1
    R=pd.DataFrame(rows)
    out={"model":m,"events":len(R),"up":int((R.dir=="up").sum()),"down":int((R.dir=="down").sum()),
         "sign_hit":R.sign.mean(),"sign_and_50pct(current)":R.sign_mag.mean(),"sign_50pct_+-1h":R.sign_mag_t1.mean(),"sign_50pct_+-2h":R.sign_mag_t2.mean(),
         "up_sign":R[R.dir=="up"].sign.mean(),"down_sign":R[R.dir=="down"].sign.mean(),
         "up_current":R[R.dir=="up"].sign_mag.mean(),"down_current":R[R.dir=="down"].sign_mag.mean(),
         "mag_mae":R.magerr.mean(),"fc_ramps":fcount,"false_pos":fp,"fp_share":fp/fcount if fcount else np.nan,
         "event_days":R.day.nunique()}
    return {k:(round(v,3) if isinstance(v,float) else v) for k,v in out.items()}
for m in M: print(ramp_stats(m))

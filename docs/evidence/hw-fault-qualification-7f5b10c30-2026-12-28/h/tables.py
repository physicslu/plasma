"""tables.py : FAULT-MATRIX.md and RECOVERY-TIMING.csv from runs/*/record.json. Reads only; every run is listed, also the ones that did not hit or did not go as expected."""
import csv,glob,json,os,statistics as S
X=os.path.dirname(os.path.dirname(os.path.abspath(__file__))); R=[json.load(open(p)) for p in sorted(glob.glob(X+"/runs/*/record.json"))]; rows=[]
j=lambda d:"; ".join(f"S{k} {v}" for k,v in (d or {}).items())
def back(r):
    """Injection until the PPU stays idle, unreserved and unsealed, from the raw one-second reads (record.json also counted waits of the tool)."""
    it=r.get("injected_at"); end=None
    if not it: return ""
    for l in open(f"{X}/runs/{r['scenario']['id']}/status.jsonl"):
        t,ok,_,v=json.loads(l)
        if t<it: continue
        rest=ok and v["op"]=="IDLE" and v["res"]=="NONE" and not v["busy"] and not v["sealed"] and all(q[0]=="idle" for q in v["sites"].values())
        end=None if not rest else end or t
    return round(end-it,1) if end else ""
first=lambda l:min([x for x in (l or []) if x>=0],default="")
for r in R:
    s=r["scenario"]; seal=r.get("seal_changes_after_s") or []; on=[t for t,v in seal if v and t>=-0.5]; off=[t for t,v in seal if not v and t>0]; m=r.get("manager") or {}
    rows.append(dict(id=s["id"],fault=s["kind"],site=s["site"],sites="+".join(map(str,s["sites"])),stage=s.get("stage") or "",hit=r.get("hit"),ok=r.get("ok"),outcomes=j(r.get("outcomes")),reasons=j(r.get("reasons")),job_states=j(r.get("job_states")),safe_off=j(r.get("safe_off")),release=(r.get("release") or {}).get("result"),
      ppu_first_job_end_s=first(r.get("ppu_job_end_after_s")),manager_first_run_end_s=first(r.get("manager_run_end_after_s")),seals_clear_s=off[-1] if off else "",recovered_s=back(r),tool_recovered_s=r.get("recovered_after_s",""),status_failed=(r.get("status") or {}).get("failed"),status_max_ms=(r.get("status") or {}).get("max"),write_state_max_ms=max(r.get("write_state_ms") or [0]),next_batch=j((r.get("next") or {}).get("outcomes")),manager_api_ready_s=m.get("api_ready_s",""),manager_peak_rss_mib=round(m["startup_peak_rss_kb"]/1024,1) if m.get("startup_peak_rss_kb") else "",not_as_expected="; ".join(k for k,v in (r.get("verdict") or {}).items() if not v)))
if rows:
    with open(X+"/RECOVERY-TIMING.csv","w",newline="") as f: w=csv.DictWriter(f,rows[0]); w.writeheader(); w.writerows(rows)
    c=["id","fault","site","stage","hit","ok","outcomes","safe_off","recovered_s","next_batch","not_as_expected"]
    with open(X+"/FAULT-MATRIX.md","w") as f:
        f.write("# Fault matrix\n\nOne line per run, nothing left out. `recovered_s` counts from the injection until the PPU stayed idle, unreserved and unsealed (raw reads, one per second; includes the length of an injected interruption).\n\n|"+"|".join(c)+"|\n|"+"---|"*len(c)+"\n"+"".join("|"+"|".join(str(r[k]) for k in c)+"|\n" for r in rows))
    for g in sorted({r["id"].split("-")[0] for r in rows}):
        q=[r for r in rows if r["id"].startswith(g+"-")]; t=[r["recovered_s"] for r in q if r["recovered_s"]!=""]; print(g,"runs",len(q),"hit",sum(bool(r["hit"]) for r in q),"ok",sum(bool(r["ok"]) for r in q),"recovery median/max",(round(S.median(t),1),max(t)) if t else "-")
t=sorted(r["recovered_s"] for r in rows if r["id"].startswith("F09-") and r["recovered_s"]!="")
if t:   # nearest rank; with 10 samples P95 is the maximum
    import math
    out=dict(samples=len(t),mean=round(S.mean(t),1),p50=t[math.ceil(.5*len(t))-1],p95=t[math.ceil(.95*len(t))-1],min=t[0],max=t[-1],values=t); json.dump(out,open(X+"/F09-RECOVERY.json","w"),indent=1); print("F09",out)

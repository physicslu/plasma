"""Formal Production Batches on Z2 Site 1, strictly one after another, never resent.
usage: run_sites.py OUTDIR ORDER PREVIOUS_BUNDLE SITES(1 or 1,2)   Same gates as run_seq.py, per Site. Every old check is still written to *-gate.json.
Readiness Report v2 section 7 (policy.py) decides CONTINUE / WAIT / PAUSE / STOP. A PAUSE waits for OUTDIR/RESUME (or OUTDIR/STOP); nothing is ever sent again by this script."""
import csv,json,os,re,subprocess,sys,time,urllib.request
from datetime import datetime as T, timezone
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__)))
import policy
R="$PROJECT/evidence/shared/bsw-01-20261223"; W=os.environ.get("HWV_W","$PROJECT/worktrees/deploy-895b20bcd"); M=os.environ.get("HWV_M","http://127.0.0.1:18280"); G=os.environ.get("HWV_G","http://LAN_ADDRESS:18080")   # overridden only by the offline test
MC=os.path.expanduser("~/.config/plasma/local-control-station/manager.yaml"); STATE=os.path.expanduser("~/.local/state/plasma/local-control-station")
BOOT=open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),"boot-id.txt")).read().strip()
FA=("z2-swd-opp-v1-cd216fca3509","c48624ec4eaa45efb8ea508d9a93d6481bbe7bddbf0e1a5d9d790d3e33ba60e0","060abac302d77ae4b3355a7c17dce559c7672e5eb3762f0cfa67b70472e5b818")
FB=("z2-independent-swd-v5-d0add58c","0d99ecafcb570c39217aa39723ccfcf593ae2021158599085a01436665374bc7","4e33fee583611f70c60d30f971cc8499c165486b4621119a6b219da6fd3f1d78")
V1=("8d3ffb02b80f779758829ff5c3727f5ade466652806d9124fa17c39fc48d841d",18768); V2=("e691ab23b835bfe0b4ec5e2ae6f8ddb913d84be502c4065e985c5ad2ba72682c",62800)
E={"A":(FA,V1,"72eb21d88c8733fc8c8d13f23224d826775ef6c6b8a56d20ebc026750f30fa74"),"B":(FB,V2,"0a92822c33116588753acf0ddd4d4e7c2a2bf25543f57b99684e89486d9f9abd"),
   "C":(FA,V2,"75cdce6da8b38efc108d35830e15c99688c6892f7f2a2230db73ca413dddc33e"),"D":(FB,V1,"79f50adb82c78ecc46878248a46e6296e9b09a318e4a895a8157c77103eabaf8")}
def get(u,limit=60):   # read-only GET, repeated within a bound
    end=time.monotonic()+limit
    while True:
        try: return json.load(urllib.request.urlopen(M+u,timeout=30))
        except Exception:
            if time.monotonic()>end: raise
            time.sleep(2)
def dump(o,p): json.dump(o,open(p,"w"),indent=1)
def status():
    p=subprocess.run(["scripts/plasmactl","ppu","status","--ppu","z2","--timeout","10","--manager-config",MC],cwd=W,capture_output=True,text=True,timeout=60)
    return json.loads(p.stdout)["bootstrap"]
def status_wait(limit=300):
    end=time.monotonic()+limit
    while True:
        try: return status()
        except Exception:
            if time.monotonic()>end: raise
            time.sleep(2)
def tree(p):
    fs=[os.path.join(d,f) for d,_,n in os.walk(p) for f in n]; return len(fs),sum(os.path.getsize(f) for f in fs if os.path.exists(f))
def ts(s): return T.fromisoformat(s)
def guard(o):
    """Reasons to stop between Batches: Owner STOP file, ext4 error, RECOVERY, OOM, low memory, stale sampler."""
    r=[]
    if os.path.exists(o+"/STOP"): r.append("STOP file")
    st=[json.loads(l.split(" STATE ")[1]) for l in open(o+"/z2-watch.txt") if " STATE " in l]
    if not st or st[-1][2]!="0" or any(x[2]!="0" for x in st): r.append("ext4 error count %s"%(st[-1:]))
    v=[l.split(",") for l in subprocess.run(["tail","-n","30",o+"/z2-samples.csv"],capture_output=True,text=True).stdout.splitlines() if l.startswith("S,") and l.count(",")==15]
    if not v or abs(time.time()-float(v[-1][1]))>60: r.append("sampler stale")
    else:
        if v[-1][15].strip()!="0": r.append("OOM "+v[-1][15])
        if int(v[-1][4])<100*1024: r.append("MemAvailable kB "+v[-1][4])
    return r
out,order,prev=sys.argv[1:4]; out=os.path.abspath(out); SITES=[int(x) for x in sys.argv[4].split(",")]; RL=int(os.environ.get("RETRY_LIMIT","0")); STRICT=os.environ.get("STRICT")=="1"   # strict: warm-up, switching and pre Batches stop at the first mismatch
jrows=[]; os.makedirs(out,exist_ok=True); rows=[]; jobs=set(); pre=status_wait(); streak=0; LET={v[2]:k for k,v in E.items()}
def log(kind,n,**k):
    with open(out+"/policy.jsonl","a") as fh: fh.write(json.dumps(dict(at=T.now(timezone.utc).isoformat(),kind=kind,batch=n,**k),default=str)+"\n")
def halt(n,why): log("STOP",n,why=why); print("STOP:",n,why,flush=True); sys.exit(1)
def pause(n,why):
    log("PAUSE",n,why=why); print("PAUSE:",n,why,flush=True)
    if STRICT: sys.exit(3)
    while not os.path.exists(out+"/RESUME"):
        if os.path.exists(out+"/STOP"): halt(n,"STOP file")
        time.sleep(5)
    os.rename(out+"/RESUME",f"{out}/RESUME.done-{n}-{int(time.time())}"); log("RESUMED",n); print("RESUMED",n,flush=True)
def settle(n,after,limit=300):
    """Wait, read-only and bounded, until the PPU is released again. Returns (first status, last status, fleet, seconds)."""
    t=time.monotonic(); first=None
    while True:
        why=[]
        try:
            st=status(); first=first or st; op=st["operation"]; end=time.monotonic()+15
            if op["operation_state"]=="RECOVERY" and "site_safety" in ((op.get("post") or {}).get("failed") or []): halt(n,"Site safety: PPU RECOVERY "+str(op.get("post"))[:400])
            while True:
                f=get("/api/fleet")
                if ts(f["observed_at"])>after: break
                if time.monotonic()>end: raise TimeoutError("no fresh fleet observation")
                time.sleep(.3)
            row=next(x for x in f["ppus"] if x["alias"]=="z2").get("ppu")
            if row is None: why.append("z2 not observed")
            else:
                rs=row["resource_reservation"]["state"]
                if rs=="RECOVERY_REQUIRED": halt(n,"PPU isolated: "+json.dumps(row["resource_reservation"])[:400])
                if row["execution"]["busy"] or rs!="NONE": why.append("busy or reserved "+rs)
                sealed=json.load(urllib.request.urlopen(G+"/api/status",timeout=15))["ppu"]["sealed_sites"]   # new in this version: a sealed Site no longer puts the PPU in RECOVERY
                if sealed: halt(n,"Site sealed: "+json.dumps(sealed)[:400])
            if op["operation_state"] not in("IDLE","PROGRAMMING"): why.append("state "+op["operation_state"])
            if not why: return first,st,f,round(time.monotonic()-t,1)
        except SystemExit: raise
        except Exception as e: why.append(type(e).__name__+": "+str(e)[:120])
        log("WAIT",n,why=why)
        if time.monotonic()-t>limit: halt(n,"PPU not released in %d s: %s"%(limit,why))
        time.sleep(3)
def submit(B,L):
    """One submission. Returns (rc, receipt, batch or None, note)."""
    cmd=["scripts/plasmactl","program","submit","--target","z2:"+sys.argv[4],"--icpn","STM32F103C8T6","--operations","erase,program,verify","--bundle",f"{R}/bundles/bsw01-{B}.zip","--retry-limit",str(RL),"--quiet","--journal",L+"-journal.json"]
    try: p=subprocess.run(cmd,cwd=W,capture_output=True,text=True,timeout=900); rc,o,e=p.returncode,p.stdout,p.stderr
    except subprocess.TimeoutExpired as x: rc,o,e=-1,"","client timeout "+str(x)
    open(L+"-submit.json","w").write(o); open(L+"-submit.err","w").write(e)
    try: s=json.loads(o)
    except ValueError: s=json.load(open(L+"-journal.json"))   # the client's durable record of what it sent
    end=time.monotonic()+900; k=0
    while not s.get("batch_id") and s.get("submission")=="UNKNOWN":   # lost answer: ask, never send again
        q=subprocess.run(["scripts/plasmactl","program","reconcile","--journal",L+"-journal.json"],cwd=W,capture_output=True,text=True,timeout=60); k+=1
        open(f"{L}-reconcile-{k:02d}.json","w").write(q.stdout+q.stderr)
        try: v=json.loads(q.stdout)
        except ValueError: v={}
        i=v.get("batch_id") or (v.get("batch") or {}).get("batch_id") or ((v.get("reconciliation") or {}).get("batch") or {}).get("batch_id")
        if i: s["batch_id"]=i
        elif time.monotonic()>end-600: return rc,s,None,"UNKNOWN"
        else: time.sleep(5)
    if not s.get("batch_id"): return rc,s,None,"REFUSED"
    while True:
        b=get(f"/api/programming/batches/{s['batch_id']}",300)["batch"]
        if b.get("finished_at") and b.get("outcome"): return rc,s,b,"FINISHED"
        if any((u.get("cycle") or {}).get("state")=="AWAITING_CONTINUE" for u in b["units"]): return rc,s,b,"AWAITING_OPERATOR"
        if time.monotonic()>end: return rc,s,b,"UNKNOWN"
        time.sleep(2)
def run_of(i): return get(f"/api/registry/z2/bootstrap/programming/runs/{i}")["run"]
SELF=os.path.dirname(os.path.abspath(__file__)); dp=lambda p:next((l.split()[0] for l in open(p) if l.rstrip().endswith("/var/log/dpkg.log") and len(l.split()[0])==64),None) if os.path.exists(p) else None
for n,B in enumerate(order,1):
    L=f"{out}/{n:03d}-{B}"; fpga,fw,aset=E[B]; same=B==prev; sw=E[prev][0]!=fpga
    want="same-bundle" if same else "switch" if sw else "reuse"
    pre_state=pre["operation"]["operation_state"]; pre_tx=(pre.get("deployment") or {}).get("transaction_id"); now=T.now(timezone.utc)
    t0=time.time(); rc,s,b,note=submit(B,L); t1=time.time()
    if note=="AWAITING_OPERATOR":
        dump({"batch":b,"runs":[],"submission":s},L+"-result-waiting.json"); pause(n,"the product waits for an operator: "+str([(u["site_id"],(u.get("cycle") or {}).get("wait_reason")) for u in b["units"]]))
        b=get(f"/api/programming/batches/{s['batch_id']}",300)["batch"]
        if not (b.get("finished_at") and b.get("outcome")): halt(n,"Batch still open after the operator's answer")
    if note=="UNKNOWN": pause(n,"submission or Batch result unknown; reconcile the original Batch "+str(s.get("batch_id")))
    if b is None or note=="UNKNOWN":   # nothing accepted, or cleared by the Owner: the logical Batch is not repeated
        o="BLOCKED" if note=="REFUSED" else "OUTCOME_UNKNOWN"; dump({"batch":b,"runs":[],"submission":s},L+"-result.json"); dump({"accepted by the Manager":False},L+"-gate.json"); log("BATCH",n,bundle=B,outcome=o,reason=s.get("reason"),units=[],decision=note); streak+=1
        rows.append(dict({k:v if k.startswith("prodlog") else "" for k,v in rows[-1].items()} if rows else {},started_at=now.isoformat(),finished_at=T.now(timezone.utc).isoformat(),batch=n,bundle=B,previous=prev,expected=want,outcome=o,reason=str(s.get("reason")),gate="FAIL",batch_id=str(s.get("batch_id")),batch_s="") if rows else {}); rows=[x for x in rows if x]
        if streak>=3: halt(n,"3 consecutive logical Batches without PASS")
        _,pre,_,_=settle(n,now); prev=LET.get({x["id"]:x for x in pre["inventory"]["components"]}["active-asset-set"]["version"]) or halt(n,"unknown active AssetSet"); print(f"{n:3d} {B} {o} {s.get('reason')}",flush=True); continue
    units=sorted(b["units"],key=lambda u:u["site_id"]); ats=[(u["attempts"] or [{}])[-1] for u in units]
    allruns=[[run_of(a["run_id"]) if a.get("run_id") else None for a in u["attempts"]] for u in units]
    pend=lambda:[x["receipt"]["job_id"] for v in allruns for x in v if x and x.get("outcome") in("PASS","FAIL") and (x.get("receipt") or {}).get("job_id") and x["receipt"].get("evidence_ack")!="ACKNOWLEDGED"]
    late=pend(); t=time.monotonic()   # Owner 2026-12-25: every Job must still end ACKNOWLEDGED; one early read is no verdict, wait at most 90 s
    while pend() and time.monotonic()-t<float(os.environ.get("ACK_WAIT","90")): time.sleep(.5); allruns=[[run_of(x["run_id"]) if x else None for x in v] for v in allruns]
    if late: log("ACK_LATE",n,jobs=late,waited_s=round(time.monotonic()-t,2),still_pending=pend())
    runs=[(v or [None])[-1] for v in allruns]
    dump({"batch":b,"runs":runs,"all_attempts":allruns},L+"-result.json"); fin=ts(b["finished_at"])
    if b["outcome"]=="OUTCOME_UNKNOWN": pause(n,"OUTCOME_UNKNOWN "+str(b.get("reason")))
    post,last,f,waited=settle(n,fin); dump(post,L+"-status.json"); dump(f,L+"-fleet.json"); ppu=next(x for x in f["ppus"] if x["alias"]=="z2")["ppu"]
    if waited>20 or last is not post: dump(last,L+"-status-settled.json")
    rs=[(x or {}).get("receipt") or {} for x in runs]; c={x["id"]:x for x in last["inventory"]["components"]}; img=c["fpga-image"]; li=img.get("loaded_image") or {}; im=img.get("image") or {}
    ra=(b.get("resource_activation") or {}).get("z2"); st=(ra or {}).get("steps") or []; seq=[(x["step"],x["result"]) for x in st]; tx=last.get("deployment") or {}
    act=[("B1_UPLOAD","PASS"),("B2_ADMIT","PASS"),("B3_SUBMIT","QUEUED"),("B3_ACTIVATE","PASS")]
    good={"same-bundle":seq in([],[("FPGA_RESOLVE","PASS")]),"reuse":seq==act+[("FPGA_RESOLVE","PASS")],"switch":seq==act+[("FPGA_RESOLVE","PLANNED"),("FPGA_SWITCH_SUBMIT","QUEUED"),("FPGA_RESOLVE","PASS")]}[want]
    load=((tx.get("result") or {}).get("fpga_load") or {})
    loadok={"same-bundle":tx.get("transaction_id")==pre_tx,"reuse":tx.get("transaction_id")!=pre_tx and load.get("result")=="NOT_RUN","switch":tx.get("transaction_id")!=pre_tx and load.get("result")=="fpga_loaded" and load.get("identity")=="IDENTITY_PASS" and load.get("fpga_bin_sha256")==fpga[1] and load.get("boot_id")==BOOT}[want]
    chk={"submit rc 0":rc==0,"one Batch POST":s.get("batch_post_count")==1,"Batch PASS":b["outcome"]=="PASS","exact Sites":[u["site_id"] for u in units]==SITES and [x.get("site_id") for x in rs]==SITES,
     "active AssetSet":c["active-asset-set"]["version"]==aset,
     "FPGA of set":(img["version"],im.get("bin_sha256"),im.get("manifest_sha256"))==fpga,"FPGA loaded":(li.get("status"),li.get("image_id"),li.get("firmware_sha256"),li.get("boot_id"))==("IMAGE",fpga[0],fpga[1],BOOT),
     "decision steps "+want:good,"FPGA load evidence "+want:loadok,"never RECOVERY":pre_state in("IDLE","PROGRAMMING") and post["operation"]["operation_state"] in("IDLE","PROGRAMMING"),
     "idle, no reservation":not ppu["execution"]["busy"] and ppu["resource_reservation"]["state"]=="NONE"}
    ids=[x.get("job_id") for x in rs]; chk["new distinct job ids"]=all(ids) and len(set(ids))==len(SITES) and not set(ids)&jobs
    for u,r in zip(units,rs):
        k=f"site{u['site_id']} "
        chk.update({k+"PASS":u["outcome"]=="PASS",k+"one attempt":len(u["attempts"])==1,k+"receipt AssetSet":r.get("active_asset_set_sha256")==aset,k+"firmware":r.get("expected_image_sha256")==r.get("observed_image_sha256")==fw[0],k+"readback":(r.get("readback_sha256"),r.get("bytes_verified"))==fw,
         k+"bindings":all(r.get("expected_"+q)==r.get("observed_"+q) is not None for q in("resource_set_sha256","execution_plan_sha256","profile_snapshot_sha256","job_binding_sha256","image_asset_sha256")),
         k+"SAFE_OFF":r.get("safe_off") is True and r.get("safe_off_state")=="VERIFIED",k+"ACK":r.get("evidence_ack")=="ACKNOWLEDGED"})
    jobs.update(ids); dump(chk,L+"-gate.json"); a=lambda k,res=None:next((ts(x["at"]) for x in st if x["step"]==k and (res is None or x["result"]==res)),None)
    d=lambda x,y:round((y-x).total_seconds(),3) if x and y else ""
    start=ts(b["started_at"]); up=a("B1_UPLOAD"); ad=a("B2_ADMIT"); b3=a("B3_SUBMIT"); ac=a("B3_ACTIVATE")
    pl,pb=tree(STATE+"/production-log"); hb=tree(STATE+"/production-history")[1]
    rows.append(dict(batch=n,bundle=B,previous=prev,expected=want,outcome=b["outcome"],reason=b.get("reason") or "",gate="PASS" if all(chk.values()) else "FAIL",batch_id=s["batch_id"],asset_set_sha256=c["active-asset-set"]["version"],fpga_image=li.get("image_id",""),fpga_bin_sha256=li.get("firmware_sha256",""),op_state_before=pre_state,op_state_after=post["operation"]["operation_state"],started_at=b["started_at"],finished_at=b["finished_at"],upload_s=d(start,up),admit_s=d(up,ad),b3_submit_s=d(ad,b3),activate_s=d(b3,ac),
      fpga_resolve_s=d(ac,a("FPGA_RESOLVE")),fpga_switch_s=d(a("FPGA_SWITCH_SUBMIT"),a("FPGA_RESOLVE","PASS")) if want=="switch" else "",jobs_span_s=d(min(ts(u["attempts"][0]["started_at"]) for u in units),max(ts(a_["finished_at"]) for a_ in ats)) if all(a_.get("finished_at") and a_.get("started_at") for a_ in ats) else "",batch_s=d(start,fin),client_s=round(t1-t0,3),
      uploaded_bytes=sum(x.get("size",0) for x in st if x["step"]=="B1_UPLOAD" and not x.get("reused")),reused=next((bool(x.get("reused")) for x in st if x["step"]=="B1_UPLOAD"),""),prodlog_files=pl,prodlog_bytes=pb,prodlog_history_bytes=hb))
    for u,r,a_ in zip(units,rs,ats):
        jrows.append(dict(batch=n,bundle=B,previous=prev,expected=want,site=u["site_id"],outcome=u["outcome"],reason=u.get("reason") or "",run_id=a_.get("run_id",""),job_id=r.get("job_id",""),asset_set_sha256=r.get("active_asset_set_sha256",""),firmware_sha256=r.get("observed_image_sha256",""),readback_sha256=r.get("readback_sha256",""),bytes=r.get("bytes_verified",""),
          safe_off=r.get("safe_off",""),started_at=a_.get("started_at",""),finished_at=a_.get("finished_at",""),run_s=d(ts(a_["started_at"]),ts(a_["finished_at"])) if a_.get("finished_at") and a_.get("started_at") else "",attempts=len(u["attempts"]),first_outcome=(u["attempts"] or [{}])[0].get("outcome",""),elapsed_ms=r.get("elapsed_ms","")))
    with open(out+"/jobs.csv","w",newline="") as fh: w=csv.DictWriter(fh,jrows[0]); w.writeheader(); w.writerows(jrows)
    with open(out+"/batches.csv","w",newline="") as fh: w=csv.DictWriter(fh,rows[0]); w.writeheader(); w.writerows(rows)
    bad=[k for k,v in chk.items() if not v]
    known=next((k for k,v in E.items() if v[2]==c["active-asset-set"]["version"]),None)
    act,why=policy.decide(b,allruns,chk,known is not None and (img["version"],im.get("bin_sha256"),im.get("manifest_sha256"))==E[known][0] and (li.get("status"),li.get("image_id"),li.get("firmware_sha256"),li.get("boot_id"))==("IMAGE",*E[known][0][:2],BOOT),RL)
    streak=0 if b["outcome"]=="PASS" else streak+1
    log("BATCH",n,bundle=B,outcome=b["outcome"],reason=b.get("reason"),decision=act,why=why,settle_s=waited,units=[dict(site=u["site_id"],outcome=u["outcome"],reason=u.get("reason"),attempts=[{k:a_.get(k) for k in("attempt","run_id","job_id","outcome","reason","safe_off_state","retry","started_at","finished_at")} for a_ in u["attempts"]]) for u in units])
    print(f"{T.now(timezone.utc):%H:%M:%S} {n:3d} {prev}->{B} {want:11s} {b['outcome']} {rows[-1]['gate']} batch {rows[-1]['batch_s']}s job {[x.get('elapsed_ms') for x in rs]}ms",("NOTE: "+act+" "+", ".join(bad)+" "+str(b.get("reason"))) if bad else "",flush=True)
    if act=="STOP" or (STRICT and bad): halt(n,why or bad)
    if act=="PAUSE" and b["outcome"]!="OUTCOME_UNKNOWN": pause(n,why)
    if streak>=3: halt(n,"3 consecutive logical Batches without PASS")
    if os.environ.get("GUARD"):   # local sampler files only, no extra load on the PPU
        g=guard(out)
        if g==["sampler stale"]: pause(n,g)
        elif g: halt(n,g)
    if n%20==0 and os.environ.get("HWV_OFFLINE")!="1":
        subprocess.run(["bash",SELF+"/storage.sh",out,f"{n:03d}"],timeout=120); x,y=dp(out+"/pkg-before.txt"),dp(f"{out}/storage/z2-{n:03d}.txt")
        if x and y and x!=y: halt(n,"system packages changed on the Z2")
    prev,pre=known,last
print("ALL DONE",len(rows),"not PASS",sum(x["outcome"]!="PASS" for x in rows))

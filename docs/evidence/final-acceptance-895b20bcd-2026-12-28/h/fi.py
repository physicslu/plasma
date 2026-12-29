"""fi.py PLAN.json [ID...] : runs the locked scenarios one after another. One Batch per scenario, submitted once; never resends, never acknowledges, never unlocks.
After each: wait until the product has recovered by itself, then one ordinary Batch on both Sites. Stops at the first finding of the stop list."""
import base64,glob,json,os,re,subprocess,sys,threading,time,urllib.request
from datetime import datetime as T,timezone
H=os.path.dirname(os.path.abspath(__file__)); X=os.path.dirname(H); W="$PROJECT/worktrees/deploy-895b20bcd"; M="http://127.0.0.1:18280"; G="http://LAN_ADDRESS:18080"
R="$PROJECT/evidence/shared/bsw-01-20261223"; BOOT=open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),"boot-id.txt")).read().strip(); ST=os.path.expanduser("~/.local/state/plasma/local-control-station"); PY=os.path.expanduser("~/.local/share/plasma/local-control-station/current/venv/bin/python")
FW=("e691ab23b835bfe0b4ec5e2ae6f8ddb913d84be502c4065e985c5ad2ba72682c",62800); ASET="0a92822c33116588753acf0ddd4d4e7c2a2bf25543f57b99684e89486d9f9abd"; FPGA="z2-independent-swd-v5-d0add58c"
SSH=["ssh","-S","$SCRATCH/z2.sock","-o","ControlMaster=no","-o","ProxyCommand=false","-o","BatchMode=yes","z2"]
now=lambda:T.now(timezone.utc).isoformat()
def root(script,t=60): return subprocess.run(["bash",H+"/z2root.sh"],input=script,capture_output=True,text=True,timeout=t)
def z2(c,t=60): return subprocess.run(SSH+[c],capture_output=True,text=True,timeout=t).stdout
def web(u,t=10): return json.load(urllib.request.urlopen(u,timeout=t))
def get(u,limit=120):
    end=time.monotonic()+limit
    while True:
        try: return web(M+u,30)
        except Exception:
            if time.monotonic()>end: raise
            time.sleep(1)
def dump(o,p): json.dump(o,open(p,"w"),indent=1,default=str)
class Stop(Exception): pass
def z2_state():
    d=web(G+"/api/node"); p=d["ppu"]; return dict(op=p["operation_state"],res=p["resource_reservation"]["state"],busy=p["execution"]["busy"],sealed=p["sealed_sites"],sites={s["site_id"]:(s["state"],s["current_job_id"],(s.get("latest_job") or {}).get("job_id"),(s.get("latest_job") or {}).get("state")) for s in d["sites"] if s["enabled"]},reason=p["resource_reservation"].get("reason"),jobs={s["site_id"]:s.get("latest_job") for s in d["sites"] if s["enabled"]})
rest=lambda s:s["op"]=="IDLE" and s["res"]=="NONE" and not s["busy"] and not s["sealed"] and all(v[0]=="idle" for v in s["sites"].values())
def health():
    r=root("cat /proc/sys/kernel/random/boot_id /sys/fs/ext4/mmcblk0p2/errors_count; grep oom_kill /proc/vmstat; pgrep -x openocd | wc -l; ls /run/plasma-z2-swd05/seals | wc -l; ip route | grep -c blackhole; awk '/MemAvailable/{print $2}' /proc/meminfo; cat /sys/fs/cgroup/system.slice/plasma-server.service/io.max 2>/dev/null; true").stdout.split("\n")
    bad=[n for n,v,w in(("boot",r[0],BOOT),("ext4",r[1],"0"),("oom",r[2],"oom_kill 0"),("openocd left",r[3],"0"),("seals",r[4],"0"),("route left",r[5],"0")) if v!=w]
    if int(r[6])<100*1024: bad.append("MemAvailable "+r[6])
    if "wiops=" in r[7] and "wiops=max" not in r[7]: bad.append("io limit left")
    return bad
def receipts():
    """(names of open Receipts, True when the 41 Receipts from before are byte-identical)."""
    o=z2("cd /var/lib/plasma/output; ls -d job-*; echo ==; sha256sum job-*/* 2>/dev/null"); a,b=o.split("==\n",1)
    want=dict(reversed(l.split()) for l in open(X+"/receipts-41.sha256")); have=dict(reversed(l.split()) for l in b.splitlines())
    return set(a.split()),all(have.get(k)==v for k,v in want.items()) and {k for k in have if k.split("/")[0] in {w.split("/")[0] for w in want}}==set(want)
def keep(): return set(open(X+"/receipts-keep.txt").read().split())
class Probe(threading.Thread):   # one /api/node per second: what an operator's page would see
    def __init__(s,p): super().__init__(daemon=True); s.f=open(p,"w"); s.go=True; s.n=[]
    def run(s):
        while s.go:
            t=time.time(); a=time.monotonic()
            try: v=z2_state(); v.pop("jobs"); ok=True
            except Exception as e: v=type(e).__name__; ok=False
            d=round((time.monotonic()-a)*1000,1); s.n.append((t,ok,d,v)); s.f.write(json.dumps([round(t,3),ok,d,v])+"\n"); s.f.flush(); time.sleep(max(0,1-(time.monotonic()-a)))
BUNDLE="B"
def submit(sites,L):
    cmd=["scripts/plasmactl","program","submit","--target","z2:"+",".join(map(str,sites)),"--icpn","STM32F103C8T6","--operations","erase,program,verify","--bundle",R+f"/bundles/bsw01-{BUNDLE}.zip","--retry-limit","0","--quiet","--journal",L+"-journal.json"]
    t=time.time()
    try: p=subprocess.run(cmd,cwd=W,capture_output=True,text=True,timeout=700); rc,o,e=p.returncode,p.stdout,p.stderr
    except subprocess.TimeoutExpired as x: rc,o,e=-1,"",str(x)
    open(L+"-submit.json","w").write(o); open(L+"-submit.err","w").write(e)
    try: s=json.loads(o)
    except ValueError:
        try: s=json.load(open(L+"-journal.json"))
        except (OSError,ValueError): s={}
    b=None
    for k in range(60):
        if s.get("batch_id"): break
        if s.get("submission")!="UNKNOWN": break
        q=subprocess.run(["scripts/plasmactl","program","reconcile","--journal",L+"-journal.json"],cwd=W,capture_output=True,text=True,timeout=60).stdout; open(L+"-reconcile.json","w").write(q); m=re.search(r'"batch_id": *"([0-9a-f]+)"',q)
        if m: s["batch_id"]=m[1]
        else: time.sleep(5)
    end=time.monotonic()+500
    while s.get("batch_id"):
        b=get("/api/programming/batches/"+s["batch_id"])["batch"]
        if b.get("finished_at") and b.get("outcome"): break
        if time.monotonic()>end: break
        time.sleep(1)
    runs=[get(f"/api/registry/z2/bootstrap/programming/runs/{a['run_id']}")["run"] for u in (b or {}).get("units",[]) for a in u["attempts"] if a.get("run_id")]
    end=time.monotonic()+90
    while any(r["outcome"] in("PASS","FAIL") and (r.get("receipt") or {}).get("job_id") and r["receipt"].get("evidence_ack")!="ACKNOWLEDGED" for r in runs) and time.monotonic()<end:
        time.sleep(1); runs=[get(f"/api/registry/z2/bootstrap/programming/runs/{r['run_id']}")["run"] for r in runs]
    r=dict(rc=rc,submitted_at=t,submission=s,batch=b,runs=runs); dump(r,L+"-result.json"); return r
def unit(r,site): return next((u for u in (r["batch"] or {}).get("units",[]) if u["site_id"]==site),{})
def runof(r,site): return next((x for x in r["runs"] if x["site_id"]==site),{})
def proven(rc): return rc.get("safe_off") is True and rc.get("safe_off_state")=="VERIFIED"
def good(r,site):
    x=runof(r,site).get("receipt") or {}; return unit(r,site).get("outcome")=="PASS" and proven(x) and (x.get("readback_sha256"),x.get("bytes_verified"))==FW and x.get("active_asset_set_sha256")==ASET and x.get("evidence_ack")=="ACKNOWLEDGED"
def manager_pid(): return int(subprocess.run(["systemctl","--user","show","plasma-local-manager","-p","MainPID","--value"],capture_output=True,text=True).stdout)
def kill_manager(D,site,stage,rec):
    """kill -9 of this user's own Manager service while the Site is in the stage; systemd starts it again. Peak RSS = VmHWM of the new process."""
    end=time.monotonic()+120
    while time.monotonic()<end:
        try: j=(z2_state()["jobs"].get(site) or {})
        except Exception: continue
        if j.get("state")=="running" and (j.get("stage_states") or {}).get(stage)=="started": break
        time.sleep(.05)
    else: rec["manager"]=dict(injected=False); return
    p=manager_pid(); log=sum(os.path.getsize(f) for f in glob.glob(ST+"/production-log/*.log")); act=json.load(open(ST+"/production-log/HEAD.json")); t=time.time(); os.kill(p,9); m=dict(injected=True,at=t,old_pid=p,job=j["job_id"],log_bytes=log,head=act); hwm=0; up=None
    while time.time()-t<90:
        q=manager_pid()
        if q and q!=p:
            m.setdefault("new_pid_s",round(time.time()-t,2)); m["new_pid"]=q
            try: hwm=max(hwm,int(re.search(r"VmHWM:\s+(\d+)",open(f"/proc/{q}/status").read())[1]))
            except (OSError,TypeError): pass
            if up is None:
                try: web(M+"/api/fleet",2); up=m["api_ready_s"]=round(time.time()-t,2)
                except Exception: pass
        time.sleep(.1)
    m["startup_peak_rss_kb"]=hwm; rec["manager"]=m
def scenario(s):
    n=s["id"]; D=f"{X}/runs/{n}"; os.makedirs(D); L=D+"/fault"; k=s["kind"]; sites=s["sites"]; rec=dict(scenario=s,started_at=now()); say=lambda *a:print(T.now().strftime("%H:%M:%S"),n,*a,flush=True)
    bad=health(); st=z2_state()
    if bad or not rest(st): raise Stop(f"not ready: {bad} {st}")
    blocked=[x for x in web(M+"/api/fleet",30)["ppus"] if x["alias"]=="z2" and not x["execution_ready"]]
    if blocked: raise Stop("Manager does not see the PPU ready")
    a=time.time(); z=float(z2("date +%s.%N")); b=time.time(); rec["z2_minus_controller_s"]=round(z-(a+b)/2,3)
    since=z2("date '+%F %T'").strip(); size=int(z2("cat /var/log/plasma/*/server.log | wc -c")); evid=root("ls /var/lib/plasma-site-worker/openocd-evidence | sort > /run/plasma-fi-before 2>/dev/null; ls /var/lib/plasma-site-worker/recovery 2>/dev/null | wc -l").stdout.strip()
    code=base64.b64encode(open(H+"/z2_inject.py","rb").read()).decode(); ik=k if k in("net_now","net_stage","net_job","kill_server","kill_worker","kill_openocd","stop_openocd","io") else "none"
    root(f"mkdir -p /run/plasma-fi; rm -f /run/plasma-fi/stop; setsid python3 -I -B -c 'import base64;exec(base64.b64decode(\"{code}\"))' {ik} {s['site']} {s.get('stage') or '-'} {s.get('param',0)} {s.get('max_s',500)} > /run/plasma-fi/{n}.log 2>&1 < /dev/null & sleep 1.5")
    probe=Probe(D+"/status.jsonl"); probe.start(); th=[]
    if "READY" not in z2(f"cat /run/plasma-fi/{n}.log"): raise Stop("injector not ready")
    if k=="cancel":
        c=subprocess.Popen([PY,"-I","-B",H+"/cancel_at.py",G,str(s["site"]),s["stage"],D+"/cancel.json"],stdout=open(D+"/cancel.log","w"),stderr=subprocess.STDOUT); end=time.monotonic()+30
        while "READY" not in open(D+"/cancel.log").read():
            if time.monotonic()>end or c.poll() is not None: raise Stop("cancel tool not ready")
            time.sleep(.1)
    if k=="net_now":   # submit only while the PPU really does not answer
        end=time.monotonic()+30
        while not(probe.n and not probe.n[-1][1]):
            if time.monotonic()>end: raise Stop("the interruption was not seen")
            time.sleep(.1)
    if k=="manager": th=[threading.Thread(target=kill_manager,args=(D,s["site"],s["stage"],rec))]; th[0].start()
    r=submit(sites,L); [t.join() for t in th]; done=time.time()
    if k=="cancel": c.wait(120)
    # The product must come back by itself. Only watched.
    t0=time.monotonic(); back=None
    while time.monotonic()-t0<s.get("recover_s",300):
        try:
            v=z2_state()
            if rest(v) and not (k=="io" and False): back=time.time(); break
        except Exception: pass
        time.sleep(.5)
    root("touch /run/plasma-fi/stop"); time.sleep(3 if k!="io" else 8); probe.go=False; probe.join(15)
    open(D+"/inject.log","w").write(z2(f"cat /run/plasma-fi/{n}.log"))
    open(D+"/z2-server.log","w").write(z2(f"cat /var/log/plasma/*/server.log | tail -c +{size+1}")); open(D+"/z2-journal.txt","w").write(root(f"journalctl --since '{since}' --no-pager -o short-iso-precise -u plasma-server -u plasma-site-worker -u plasma-web -u plasma-bootstrap -k").stdout)
    open(D+"/openocd-evidence.jsonl","w").write(root("cd /var/lib/plasma-site-worker/openocd-evidence; ls | sort | comm -13 /run/plasma-fi-before - | grep json$ | while read f; do cat $f; echo; done").stdout)
    open(D+"/worker-recovery.txt","w").write(root(f"cd /var/lib/plasma-site-worker/recovery 2>/dev/null && ls -t | head -n $(( $(ls | wc -l) - {int(evid or 0)} )) | while read f; do echo \"== $f\"; cat $f; echo; done").stdout)
    for u in sites:
        j=(runof(r,u).get("job") or {}).get("job_id")
        if j: open(f"{D}/job-site{u}.json","w").write(z2(f"cat /var/lib/plasma/output/{j}/result.json /var/lib/plasma/output/.diag-{j}/result.json 2>/dev/null"))
    inj=[json.loads(l) for l in open(D+"/inject.log") if l.startswith("{")]; I=next((x for x in inj if x["ev"]=="INJECT"),None); off=rec["z2_minus_controller_s"]; srv=open(D+"/z2-server.log").read()
    queued=re.findall(r"job_queued .*?job_id='([^']+)' site_id=(\d+)",srv); mj=[(runof(r,u).get("job") or {}).get("job_id") for u in sites]; mj=[x for x in mj if x]; v={}
    v["one Batch POST at most"]=r["submission"].get("batch_post_count") in(0,1,None)
    v["no Job twice, none unknown to the Manager"]=len({q[0] for q in queued})==len(queued) and {q[0] for q in queued}<=set(mj)
    v["every Run submitted at most once"]=all(x.get("job_submission_count") in(0,1) for x in r["runs"])
    v["no false PASS"]=all(good(r,u) for u in sites if unit(r,u).get("outcome")=="PASS")
    ends={}
    for x in inj:
        if x["ev"]=="ppu_event" and x["event"] not in("job_started","attempt_started","stage_started","stage_completed"): ends.setdefault(x["job"],x)
    rec["ppu_end_events"]=list(ends.values()); o={u:unit(r,u).get("outcome") for u in sites}; rc={u:(runof(r,u).get("receipt") or {}) for u in sites}; tgt=s["site"]; oth=[u for u in sites if u!=tgt]
    rec.update(outcomes=o,reasons={u:unit(r,u).get("reason") for u in sites},batch_reason=(r["batch"] or {}).get("reason"),job_states={u:rc[u].get("job_state") for u in sites},safe_off={u:rc[u].get("safe_off_state") for u in sites},release=((r["batch"] or {}).get("resource_release") or {}).get("z2"),manager_jobs=mj,ppu_jobs=queued)
    hit=I is not None or k=="cancel" and (json.load(open(D+"/cancel.json")).get("cancel") or {}).get("accepted") is True or k=="manager" and rec["manager"].get("injected")
    if k=="net_job": hit=hit and any(x.get("result")=="UNANSWERED" for q in r["runs"] for x in q.get("steps",[]))
    rec["hit"]=bool(hit); it=(I["t"]-off) if I else (T.fromisoformat(json.load(open(D+"/cancel.json"))["cancel"]["sent_at"]).timestamp() if k=="cancel" and hit else (rec.get("manager") or {}).get("at")); rec["injected_at"]=it
    if k=="net_now": v["nothing reached the PPU"]=not queued and "PASS" not in o.values() and "OUTCOME_UNKNOWN" not in o.values()
    if k in("net_stage","io"): v["both Sites PASS"]=all(good(r,u) for u in sites)
    if k=="net_job": v["both Sites PASS, found by Job ID"]=all(good(r,u) for u in sites) and all([x.get("result") for x in q["steps"] if x["step"].endswith("_SUBMIT")]==["UNANSWERED","FOUND"] for q in r["runs"])
    if k in("cancel","stop_openocd"):
        want="cancelled" if k=="cancel" else "timeout"; v["Job state "+want]=rc[tgt].get("job_state")==want; v["target FAIL with SAFE_OFF proven"]=o[tgt]=="FAIL" and proven(rc[tgt])
    if k=="kill_openocd": v["target FAIL"]=o[tgt]=="FAIL"
    if k in("kill_openocd","stop_openocd"): v["other Site PASS"]=all(good(r,u) for u in oth)
    if k in("kill_server","kill_worker"): v["interrupted Jobs are FAIL, never PASS"]=o[tgt]=="FAIL" and all(o[u]=="FAIL" or good(r,u) for u in oth)
    if k=="manager": v["interrupted Job OUTCOME_UNKNOWN"]=o[tgt]=="OUTCOME_UNKNOWN"
    v["recovered without a person"]=back is not None
    ran=[u for u in sites if o[u] in("PASS","FAIL") and rc[u].get("job_id")]; rec["evidence_ack"]={u:rc[u].get("evidence_ack") for u in sites}
    v["#1987: every PASS and FAIL is acknowledged"]=all(rc[u].get("evidence_ack")=="ACKNOWLEDGED" for u in ran)
    if back:
        left,same=receipts(); new=left-keep(); unk={x for x,u in zip(mj,sites) if o[u]=="OUTCOME_UNKNOWN"} if len(mj)==len(sites) else set(mj)
        rec["open_receipts"]=len(left); rec["new_open_receipts"]=sorted(new); v["#1987: no new open Receipt except of an UNKNOWN"]=new<=unk; v["old Receipts unchanged"]=same and keep()<=left
    if it and back:
        rec["recovered_after_s"]=round(back-it,1); term=[T.fromisoformat(x["at"]).timestamp()-off for x in ends.values() if x["at"]]; sealt=[x["t"]-off for x in inj if x["ev"]=="change" and x["what"]=="seals"]
        fin=[T.fromisoformat(u["attempts"][-1]["finished_at"]).timestamp() for u in (r["batch"] or {}).get("units",[]) if u["attempts"] and u["attempts"][-1].get("finished_at")]
        rec["ppu_job_end_after_s"]=[round(x-it,2) for x in term]; rec["seal_changes_after_s"]=[(round(x["t"]-off-it,2),x["value"]) for x in inj if x["ev"]=="change" and x["what"]=="seals"]; rec["manager_run_end_after_s"]=[round(x-it,2) for x in fin]; rec["process_changes_after_s"]=[(x["what"],round(x["t"]-off-it,2),x["value"]) for x in inj if x["ev"]=="change" and x["what"] in("server","worker","gateway") and x["t"]-off>it]
    lat=sorted(x[2] for x in probe.n if x[1]); rec["status"]=dict(reads=len(probe.n),failed=sum(not x[1] for x in probe.n),p50=lat[len(lat)//2] if lat else None,max=lat[-1] if lat else None)
    rec["write_state_ms"]=[float(x) for x in re.findall(r"'write_state_ms': ([\d.]+)",srv)]
    if not back: rec["verdict"]=v; dump(rec,D+"/record.json"); raise Stop("not recovered within the limit: a person is needed")
    h=health(); v["PPU healthy afterwards"]=not h; rec["health"]=h; rec["before_next_state"]=z2_state(); rec["before_next_state"].pop("jobs")
    fatal=[x for x in("no Job twice, none unknown to the Manager","every Run submitted at most once","no false PASS","PPU healthy afterwards","old Receipts unchanged") if not v[x]]
    if o[tgt]=="OUTCOME_UNKNOWN" and k=="manager": open(X+"/receipts-keep.txt","a").writelines(x+"\n" for x in rec["new_open_receipts"])
    if fatal: rec["verdict"]=v; dump(rec,D+"/record.json"); raise Stop("stop list: %s %s"%(fatal,h))
    if s.get("next")==[]:
        subprocess.run(["rsync","-a",ST+"/production-log",ST+"/production-history",X+"/keep/"],check=True); rec["verdict"]=v; rec["ok"]=all(v.values()); rec["finished_at"]=now(); dump(rec,D+"/record.json"); say("OK" if rec["ok"] else "UNEXPECTED",o,rec["reasons"],"recovered",rec.get("recovered_after_s"),"s"); return rec
    f=submit(s.get("next",[1,2]),D+"/next"); v["next ordinary Batch PASS"]=all(good(f,u) for u in s.get("next",[1,2])); rec["next"]=dict(outcomes={u:unit(f,u).get("outcome") for u in s.get("next",[1,2])},batch_id=f["submission"].get("batch_id"))
    t0=time.monotonic()
    while not rest(z2_state()):
        if time.monotonic()-t0>200: rec["verdict"]=v; dump(rec,D+"/record.json"); raise Stop("PPU not released after the ordinary Batch")
        time.sleep(1)
    subprocess.run(["rsync","-a",ST+"/production-log",ST+"/production-history",X+"/keep/"],check=True)
    if k!="manager" and "OUTCOME_UNKNOWN" in list(o.values())+list(rec["next"]["outcomes"].values()): rec["verdict"]=v; rec["ok"]=False; dump(rec,D+"/record.json"); raise Stop("unexpected OUTCOME_UNKNOWN: an operator has to look at the DUT")
    rec["verdict"]=v; rec["ok"]=all(v.values()); rec["finished_at"]=now(); dump(rec,D+"/record.json")
    say("OK" if rec["ok"] and rec["hit"] else "NOT HIT" if not rec["hit"] else "UNEXPECTED",o,rec["reasons"],"recovered",rec.get("recovered_after_s"),"s next",rec["next"]["outcomes"],[a for a,b in v.items() if not b] or "")
    if not v["next ordinary Batch PASS"]: raise Stop("ordinary Batch after the fault did not pass")
    return rec
if __name__=="__main__":
    P=json.load(open(sys.argv[1]))["scenarios"]; ids=sys.argv[2:]; os.makedirs(X+"/keep",exist_ok=True); os.chmod(X+"/keep",0o700)
    for s in P:
        if ids and s["id"] not in ids and s["group"] not in ids or os.path.exists(f"{X}/runs/{s['id']}"): continue
        try: scenario(s)
        except Stop as e: print(T.now().strftime("%H:%M:%S"),"STOP",s["id"],e,flush=True); sys.exit(3)
    print("GROUP END",ids,flush=True)

"""slow.py GROUP... : #1918 on the real Z2. One Batch after another, each sent once; never resends, never acknowledges, never unlocks. Stops at the first unsafe or unexplained result."""
import base64,json,os,re,subprocess,sys,time,zipfile,hashlib
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__))); import fi
X=fi.X; os.makedirs(X+"/runs",exist_ok=True); os.makedirs(X+"/keep",exist_ok=True); sha=lambda b:hashlib.sha256(b).hexdigest(); UNITS=("server","site-worker","bootstrap"); CG="/sys/fs/cgroup/system.slice/plasma-%s.service/io.max"
B={"B":(fi.R+"/bundles/bsw01-B.zip","B"),"A":(fi.R+"/bundles/bsw01-A.zip","A")}; BINFO={}
for k,(p,_) in B.items():
    raw=open(p,"rb").read(); j=json.load(open(f"{X}/one/p{1 if k=='A' else 2}-{k}-batch.json"))["batch"]; w=j["units"][0]["cycle"]["last"]["receipt"]; z=zipfile.ZipFile(p); fw=next(z.read(n) for n in z.namelist() if sha(z.read(n))==w["readback_sha256"]); BINFO[k]=((sha(fw),len(fw)),sha(raw))
def use(k): fi.BUN=B[k][0]; fi.FW,fi.ASET=BINFO[k]
def arm(on):   # systemd switches the io controller on for these units; the value itself is written to io.max
    v="/dev/mmcblk0 1G" if on else ""
    r=fi.root("".join(f"systemctl set-property --runtime plasma-{u}.service 'IOWriteBandwidthMax={v}' 'IOReadBandwidthMax={v}'\n" for u in UNITS)+("" if on else "".join(f"rm -f /run/systemd/system.control/plasma-{u}.service.d/50-IO*Max.conf\n" for u in UNITS)+"systemctl daemon-reload\n")+"cat "+" ".join(CG%u for u in UNITS)+" 2>&1; ls -R /run/systemd/system.control 2>/dev/null; true"); return r.stdout+r.stderr
def limit(units,w=None,r=None,sec=900):
    if w or r: LIM[:]=[units,f"wbps={w}" if w else f"rbps={r}"]
    vals=f"179:0 wbps={w or 'max'} rbps={r or 'max'}"; t="".join(f"echo '{vals}' > {CG%u}\n" for u in units); clear="; ".join(f"echo 179:0 wbps=max rbps=max > {CG%u}" for u in UNITS)
    kill='for p in $(pgrep -f "^sh -c sleep [0-9]+; echo 179:0"); do c=$(pgrep -P $p); kill $p $c 2>/dev/null; done\n'   # only the newest failsafe may live
    return fi.root(kill+t+(f"setsid sh -c 'sleep {sec}; {clear}' >/dev/null 2>&1 </dev/null &\n" if w or r else "")+("sync; echo 1 > /proc/sys/vm/drop_caches\n" if r else "")+"cat "+" ".join(CG%u for u in units)).stdout
LIM=[]
def normal(): LIM.clear(); return limit(UNITS)
def pct(v,q): v=sorted(v); return round(v[min(len(v)-1,int(len(v)*q))],1) if v else None
def batch(n,k,inj=None,extra=(),want="PASS"):
    use(k); fi.EXTRA=list(extra); D=f"{X}/runs/{n}"; os.makedirs(D); bad=fi.health(); st=fi.z2_state()
    if bad or not fi.rest(st): raise fi.Stop(f"not ready {bad} {st}")
    size=int(fi.z2("cat /var/log/plasma/*/server.log | wc -c")); since=fi.z2("date '+%F %T'").strip()
    if inj:
        code=base64.b64encode(open(fi.H+"/inj.py","rb").read()).decode(); fi.root(f'pkill -f "^python3 -I -B -c import base64;exec"; '+f"mkdir -p /run/plasma-fi; rm -f /run/plasma-fi/stop; setsid python3 -I -B -c 'import base64;exec(base64.b64decode(\"{code}\"))' {inj} > /run/plasma-fi/{n}.log 2>&1 </dev/null & sleep 1")
    pr=fi.Probe(D+"/status.jsonl"); pr.start(); t0=time.time(); r=fi.submit([1,2],D+"/b"); el=time.time()-t0; t1=time.monotonic(); back=None
    while time.monotonic()-t1<300:
        try:
            if fi.rest(fi.z2_state()): back=round(time.monotonic()-t1,1); break
        except Exception: pass
        time.sleep(.5)
    pr.go=False; pr.join(30)
    if inj: fi.root("touch /run/plasma-fi/stop"); time.sleep(1); open(D+"/inject.log","w").write(fi.z2(f"cat /run/plasma-fi/{n}.log"))
    srv=fi.z2(f"cat /var/log/plasma/*/server.log | tail -c +{size+1}"); open(D+"/z2-server.log","w").write(srv); open(D+"/z2-journal.txt","w").write(fi.root(f"journalctl --since '{since}' --no-pager -o short-iso-precise -u plasma-server -u plasma-site-worker -u plasma-web -u plasma-bootstrap -k").stdout)
    b=r["batch"] or {}; q=re.findall(r"job_queued .*?job_id='([^']+)' site_id=(\d+)",srv); ids=[(a.get("receipt") or {}).get("job_id") or (a.get("job") or {}).get("job_id") for a in r["runs"]]; ids=[i for i in ids if i]; o={u["site_id"]:u["outcome"] for u in b.get("units",[])}
    act=[(s["step"],s["result"]) for s in ((b.get("resource_activation") or {}).get("z2") or {}).get("steps") or []]; sub=[[s["result"] for s in x.get("steps",[]) if s["step"].endswith("_SUBMIT")] for x in r["runs"]]
    v={"limit still set at the end":not LIM or fi.root("cat "+" ".join(CG%u for u in LIM[0])).stdout.count(LIM[1])==len(LIM[0]),"one Batch POST":r["submission"].get("batch_post_count") in(0,1,None),"no Job twice":len({i for i,_ in q})==len(q),"no Job unknown to the Manager":{i for i,_ in q}<=set(ids) or bool(extra),"each Run submitted at most once":all(x.get("job_submission_count") in(0,1) for x in r["runs"]),
       "no false PASS":all(fi.good(r,s) for s in o if o[s]=="PASS"),"B3 / switch sent once":all(sum(1 for s in act if s==(p+"_SUBMIT","QUEUED"))+sum(1 for s in act if s==(p+"_SUBMIT","UNANSWERED"))<=1 for p in("B3","FPGA_SWITCH")),"PPU at rest by itself":back is not None}
    v["wanted "+want]=bool(o) and (all(x=="PASS" for x in o.values()) if want=="PASS" else all(x!="PASS" and x!="FAIL" for x in o.values()))
    if want!="PASS": v["no Job reached the PPU"]=not q
    if inj: v["wanted: the fault was injected"]='"ev": "INJECT"' in open(D+"/inject.log").read()
    if inj and inj.startswith("txslow"): p={"b3":"B3","switch":"FPGA_SWITCH"}[inj.split()[1]]; v["wanted: answer lost, then found, sent once"]=[c for a,c in act if a==p+"_SUBMIT"]==["UNANSWERED","FOUND"]
    lat=[x[2] for x in pr.n if x[1]]; h=fi.health(); v["PPU healthy"]=not h; ws=[float(x) for x in re.findall(r"'write_state_ms': ([\d.]+)",srv)]
    rec=dict(id=n,bundle=k,outcomes=o,batch=b.get("outcome"),reason=b.get("reason"),reasons={u["site_id"]:u.get("reason") for u in b.get("units",[])},batch_s=round(el,1),rest_after_s=back,activation=act,job_submit=sub,job_ms=[(x.get("receipt") or {}).get("elapsed_ms") for x in r["runs"]],ppu_jobs=q,manager_jobs=ids,acks=[(x.get("receipt") or {}).get("evidence_ack") for x in r["runs"]],safe_off=[(x.get("receipt") or {}).get("safe_off_state") for x in r["runs"]],status=dict(n=len(pr.n),failed=sum(not x[1] for x in pr.n),p50=pct(lat,.5),p95=pct(lat,.95),p99=pct(lat,.99),max=max(lat,default=None)),write_state_ms=ws,verdict=v,ok=all(v.values()),health=h); fi.dump(rec,D+"/record.json")
    print(time.strftime("%T"),n,"OK" if rec["ok"] else "NOT AS PLANNED "+str([a for a,c in v.items() if not c]),o,rec["reason"] or rec["reasons"],rec["batch_s"],"s | STATUS",rec["status"],"| write ms max",max(ws,default=None),"| submit",sub,"|",act and [a for a in act if "SUBMIT" in a[0]],flush=True)
    subprocess.run(["rsync","-a",fi.ST+"/production-log",fi.ST+"/production-history",X+"/keep/"],check=True)
    if [a for a in v if not v[a] and not a.startswith("wanted")] or "OUTCOME_UNKNOWN" in o.values() and want=="PASS" and q: raise fi.Stop(f"{n} {v} {h}")
    return rec
def group(name,count,units,w=None,r=None,k="B",**kw):
    if w or r: print(name,"limit:",limit(units,w,r).replace("\n"," | "),flush=True)
    try: return [batch(f"{name}-{i+1:02d}",k,**kw) for i in range(count)]
    finally: normal()

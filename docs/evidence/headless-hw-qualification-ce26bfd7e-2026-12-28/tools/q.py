"""q.py: submit only through the product's plasmactl (this host or GOS) and check each Batch read-only. Nothing is ever sent twice by this file."""
import json,os,subprocess,sys,time,urllib.request
E=os.path.dirname(os.path.dirname(os.path.abspath(__file__))); W="<plasma>/worktrees/deploy-ce26bfd7e"; M="http://127.0.0.1:18280"; G="http://<z2-address>:18080"
GD="<client>/headless-hw-895b20bcd"; URL="https://controller.example:8444"; BD="<evidence>/bsw-01-20261223/bundles"
SOCK="<tmp>/z2.sock"
FW={"D":("8d3ffb02b80f779758829ff5c3727f5ade466652806d9124fa17c39fc48d841d",18768),"B":("e691ab23b835bfe0b4ec5e2ae6f8ddb913d84be502c4065e985c5ad2ba72682c",62800)}
AS={"D":"79f50adb82c78ecc46878248a46e6296e9b09a318e4a895a8157c77103eabaf8","B":"0a92822c33116588753acf0ddd4d4e7c2a2bf25543f57b99684e89486d9f9abd"}
FPGA="z2-independent-swd-v5-d0add58c"; KEEP=set(open(E+"/receipts-keep.txt").read().split())
def get(u):
    for k in range(30):
        try: return json.load(urllib.request.urlopen(u,timeout=30))
        except urllib.error.HTTPError: raise
        except Exception: time.sleep(1)
    raise SystemExit("no answer "+u)
def dump(o,p): json.dump(o,open(E+"/"+p,"w"),indent=1)
def z2(c): return subprocess.run(["ssh","-S",SOCK,"-o","ControlMaster=no","-o","ProxyCommand=false","-o","BatchMode=yes","z2",c],capture_output=True,text=True,timeout=60).stdout
def cli(L,args,remote=False,cred="cell-a",tmo=1500):
    """One plasmactl call. Returns (exit code, stdout JSON or text, stderr)."""
    a=["scripts/plasmactl"]+args
    if remote:
        a+=["--manager-url",URL,"--credential-file",cred+".token"]
        cmd=["ssh","-o","BatchMode=yes","gos",f"cd {GD} && SSL_CERT_FILE=ca.crt "+" ".join(a)]; cwd=E
    else: cmd=a; cwd=W
    t=time.time(); p=subprocess.run(cmd,cwd=cwd,capture_output=True,text=True,timeout=tmo)
    open(f"{E}/{L}.cli.txt","w").write(f"$ {'[GOS] SSL_CERT_FILE=ca.crt ' if remote else '[SWPC] '}{' '.join(a)}\nexit {p.returncode}  {time.time()-t:.1f} s\n--- stdout\n{p.stdout}\n--- stderr\n{p.stderr}")
    try: o=json.loads(p.stdout)
    except ValueError: o=p.stdout
    return p.returncode,o,p.stderr
def bundle(B,remote): return f"bundles/bsw01-{B}.zip" if remote else f"{BD}/bsw01-{B}.zip"
def submit(L,B,sites,remote=False,extra=()):
    j=(f"out/{os.path.basename(L)}-journal.json" if remote else f"{E}/{L}-journal.json")
    return cli(L,["program","submit","--target","z2:"+",".join(map(str,sites)),"--icpn","STM32F103C8T6","--operations","erase,program,verify","--bundle",bundle(B,remote),"--quiet","--journal",j,*extra],remote)
def node(): return get(G+"/api/node")
def rest():
    for k in range(120):
        d=node(); p=d["ppu"]
        if p["operation_state"]=="IDLE" and not p["execution"]["busy"] and p["resource_reservation"]["state"]=="NONE": return d
        if p["operation_state"]=="RECOVERY" or p["sealed_sites"]: raise SystemExit("STOP: PPU isolated "+json.dumps(p)[:600])
        time.sleep(1)
    raise SystemExit("STOP: the PPU did not become idle")
def collect(L,bid,B,sites,blocked=(),rc=None,want_rc=0,who=None,cycles=1,reused=False,first=True):
    """The Manager's record, every Run, the PPU's own Receipts and the sync of one Batch. Prints one line; False = a check failed."""
    b=get(f"{M}/api/programming/batches/{bid}")["batch"]; units={u["site_id"]:u for u in b["units"]}; runs=[]
    cyc=[]
    while True:
        c=get(f"{M}/api/programming/batches/{bid}/cycles?limit=100&offset={len(cyc)}"); cyc+=c["records"]
        if not c["records"] or len(cyc)>=c["total"]: break
    att=[(s,a["run_id"]) for s,u in units.items() for a in u["attempts"] if a.get("run_id")]
    end=time.time()+90
    for s,i in att:
        while True:
            r=get(f"{M}/api/registry/z2/bootstrap/programming/runs/{i}")["run"]
            if (r.get("receipt") or {}).get("evidence_ack")=="ACKNOWLEDGED" or time.time()>end: break
            time.sleep(.5)
        runs.append(r)
    d=rest(); dump({"batch":b,"runs":runs,"cycles":cyc},L+"-result.json"); y=(b.get("time_sync") or {}).get("z2") or {}
    R=[r["receipt"] for r in runs]; ids=[x["job_id"] for x in R]; open_=set(z2("cd /var/lib/plasma/output; for d in job-*; do [ -e $d/manager-evidence-ack.json -o -e $d/retired-receipt.json ] || echo $d; done").split())
    good=[s for s in sites if s not in blocked]; k={}
    if rc is not None: k[f"exit code {want_rc}"]=rc==want_rc
    k["outcome"]=(b["outcome"]=="PASS") if not blocked else all(units[s]["outcome"]=="BLOCKED" for s in blocked)
    k["exact Sites"]=sorted(units)==sorted(sites) and all(units[s]["outcome"]=="PASS" for s in good)
    k["one Job for each unit"]=len(ids)==len(set(ids))==len(good)
    k["firmware and readback"]=all(x["expected_image_sha256"]==x["observed_image_sha256"]==FW[B][0] and (x["readback_sha256"],x["bytes_verified"])==FW[B] for x in R)
    k["Bundle identity"]=all(x["active_asset_set_sha256"]==AS[B] for x in R)
    k["SAFE_OFF proved"]=all(x["safe_off"] is True and x["safe_off_state"]=="VERIFIED" for x in R)
    k["Receipt acknowledged"]=all(x.get("evidence_ack")=="ACKNOWLEDGED" for x in R)
    k["old Receipts only"]=open_==KEEP
    k["time sync"]=y.get("status") in("SYNCED","CORRECTED") and bool(y.get("reused"))==reused
    k["submitter"]=b.get("submitted_by")==who
    k["ICPN"]=b["icpn"]=="STM32F103C8T6"
    dump(k,L+"-gate.json"); bad=[n for n,v in k.items() if not v]
    st=[(x["step"],x["result"]) for x in ((b.get("resource_activation") or {}).get("z2") or {}).get("steps") or []]
    print(time.strftime("%H:%M:%S"),L,b["outcome"],"exit",rc,"batch",bid[:8],"jobs",[x["job_id"][-8:] for x in R],"ms",[x.get("elapsed_ms") for x in R],"sync",y.get("status"),"reused" if y.get("reused") else "new",f"{y.get('before_offset_ms')} ms","fpga load" if any("SWITCH" in a for a,_ in st) else "no fpga load","GATE","PASS" if not bad else "FAIL "+str(bad),flush=True)
    return not bad

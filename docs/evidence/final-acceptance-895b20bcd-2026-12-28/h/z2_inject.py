"""z2_inject.py KIND SITE STAGE PARAM MAX_S : one bounded fault on the PPU, as root, from memory; log on stdout (a file in /run, never the SD card).
KIND  net_now (PARAM = seconds) | net_stage | net_job (first new Job directory: the POST has arrived, its answer has not left) | kill_server | kill_worker |
      kill_openocd | stop_openocd (one Site) | reboot_now | reboot_stage | io (PARAM = write I/Os per second for the Runtime's cgroup) | none (watch only)
It never touches seals, records, Receipts or product files. After the fault it only watches until /run/plasma-fi/stop exists or MAX_S is over."""
import json,os,signal,subprocess,sys,time
kind,site,stage,param,maxs=sys.argv[1],int(sys.argv[2]),sys.argv[3],float(sys.argv[4]),float(sys.argv[5])
OUT="/var/lib/plasma/output"; SEAL="/run/plasma-z2-swd05/seals"; CG="/sys/fs/cgroup/system.slice/"; PEER="LAN_ADDRESS/32"; STOP="/run/plasma-fi/stop"; DEV="/dev/mmcblk0"
def log(ev,**k): print(json.dumps(dict(t=round(time.time(),4),ev=ev,**k)),flush=True)
def procs(u):
    try: return sorted(int(x) for x in open(CG+u+".service/cgroup.procs"))
    except OSError: return []
def cmd(p):
    try: return open("/proc/%d/cmdline"%p,"rb").read().split(b"\0")
    except OSError: return []
def ocd(s=None):   # OpenOCD children of the Site Worker, of one Site
    r=[]
    for p in procs("plasma-site-worker"):
        c=cmd(p)
        if c and c[0].endswith(b"openocd") and (s is None or any(a.endswith(b" site %d"%s) for a in c)): r.append(p)
    return r
def main(u): return int(subprocess.run(["systemctl","show",u,"-p","MainPID","--value"],capture_output=True,text=True).stdout or 0)
base={e.name for e in os.scandir(OUT)}; jobs={}; pos={}
def scan():
    """New Jobs and their stage events, read from the Runtime's own files."""
    ev=[]
    for e in os.scandir(OUT):
        if e.name.startswith("job-") and e.name not in base and e.name not in jobs: jobs[e.name]={}; pos[e.name]=0; ev.append(("dir",e.name,None,None)); log("job_dir",job=e.name)
    for j in jobs:
        try:
            with open(f"{OUT}/{j}/events.jsonl","rb") as f:
                f.seek(pos[j]); d=f.read(); n=d.rfind(b"\n")+1; pos[j]+=n
        except OSError: continue
        for l in d[:n].splitlines():
            try: x=json.loads(l)
            except ValueError: continue
            if x.get("event") in("stage_started","stage_completed","stage_failed"): jobs[j][x["stage"]]=x["event"][6:]; ev.append((x["event"],j,x["site_id"],x["stage"]))
            if x.get("event")!="stage_timing": log("ppu_event",at=x.get("timestamp"),event=x.get("event"),job=j,site=x.get("site_id"),stage=x.get("stage"),state=x.get("state"))
    return ev
ipb=subprocess.Popen(["ip","-force","-batch","-"],stdin=subprocess.PIPE,text=True,bufsize=1) if kind.startswith("net") else None   # started before the fault: no delay for a new process
def failsafe(sec,c): subprocess.Popen(["/bin/sh","-c","sleep %d; %s"%(sec,c)],start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
undo=[]
def inject(ctx):
    others={j:v for j,v in jobs.items()}
    if kind.startswith("net"):
        failsafe(param+15,"ip route del blackhole "+PEER); ipb.stdin.write("route add blackhole %s\n"%PEER); ipb.stdin.flush(); log("INJECT",kind=kind,seconds=param,trigger=ctx,jobs=others)
        undo.append((time.monotonic()+param,"net"))
    elif kind in("reboot_now","reboot_stage"):   # an ordinary Linux restart: services are stopped in order
        log("INJECT",kind=kind,trigger=ctx,jobs=others); subprocess.run(["systemctl","reboot"])
    elif kind in("kill_server","kill_worker"):
        u="plasma-server" if kind=="kill_server" else "plasma-site-worker"; p=main(u); o=ocd()
        if not p: log("NOT_INJECTED",why="no main pid"); return
        os.kill(p,signal.SIGKILL); log("INJECT",kind=kind,pid=p,openocd=o,trigger=ctx,jobs=others)
    elif kind in("kill_openocd","stop_openocd"):
        p=ocd(site)
        if len(p)!=1: log("NOT_INJECTED",why="openocd of the Site: %s"%p); return
        os.kill(p[0],signal.SIGKILL if kind=="kill_openocd" else signal.SIGSTOP); log("INJECT",kind=kind,site=site,pid=p[0],all_openocd=ocd(),trigger=ctx,jobs=others)
    elif kind=="io":
        failsafe(maxs+30,"systemctl set-property --runtime plasma-server.service IOWriteIOPSMax=; rm -f /run/systemd/system.control/plasma-server.service.d/50-IOWriteIOPSMax.conf; systemctl daemon-reload")
        r=subprocess.run(["systemctl","set-property","--runtime","plasma-server.service","IOWriteIOPSMax=%s %d"%(DEV,param)],capture_output=True,text=True)
        try: lim=open(CG+"plasma-server.service/io.max").read().strip()
        except OSError as e: lim=str(e)
        log("INJECT" if "wiops=%d"%param in lim else "NOT_INJECTED",kind=kind,limit=lim,err=r.stderr.strip()[:200]); undo.append((time.monotonic()+maxs,"io"))
def revert(k):
    if k=="net": ipb.stdin.write("route del blackhole %s\n"%PEER); ipb.stdin.flush(); time.sleep(.05); log("REVERTED",route=subprocess.run(["ip","route"],capture_output=True,text=True).stdout.strip())
    if k=="io":
        subprocess.run(["systemctl","set-property","--runtime","plasma-server.service","IOWriteIOPSMax="]); subprocess.run("rm -f /run/systemd/system.control/plasma-server.service.d/50-IOWriteIOPSMax.conf; systemctl daemon-reload",shell=True)
        try: lim=open(CG+"plasma-server.service/io.max").read().strip()
        except OSError as e: lim=str(e)
        log("REVERTED",limit=lim)
done=kind=="none"; end=time.monotonic()+maxs; last={}; slow=0; log("READY",kind=kind,site=site,stage=stage,param=param,boot=open("/proc/sys/kernel/random/boot_id").read().strip(),seals=os.listdir(SEAL))
if kind in("net_now","io","reboot_now"):
    if kind=="net_now": time.sleep(6)   # the SSH command that started this has to return first
    inject("at once"); done=True
try:
    while time.monotonic()<end and not os.path.exists(STOP):
        for what,j,s,st in scan():
            if done: continue
            if kind=="net_job" and what=="dir" or kind!="net_job" and what=="stage_started" and s==site and st==stage: done=True; inject([what,j,s,st])
        for u in [x for x in undo if time.monotonic()>=x[0]]: undo.remove(u); revert(u[1])
        if time.monotonic()>=slow:
            slow=time.monotonic()+.25
            now=dict(seals=sorted(os.listdir(SEAL)),openocd=len(ocd()))
            for k,u in(("server","plasma-server"),("worker","plasma-site-worker"),("gateway","plasma-web")):   # the oldest process of the unit; short-lived children are no change
                v=last.get(k); now[k]=v if v and v[0] in procs(u) else [p for p in procs(u) if not (cmd(p) or [b""])[0].endswith(b"openocd")][:1]
            for k,v in now.items():
                if last.get(k)!=v: log("change",what=k,value=v)
            last=now
        time.sleep(.02 if not done or undo else .1)
finally:
    for u in undo: revert(u[1])
    log("END",injected=done)

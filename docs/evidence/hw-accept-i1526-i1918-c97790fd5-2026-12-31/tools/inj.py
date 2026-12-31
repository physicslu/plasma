"""inj.py MODE ARGS.. (root, in memory, log on /run): watch|txslow PHASE WBPS SECONDS|txnet PHASE SECONDS|netat DELAY SECONDS . Slows the Bootstrap's own SD writes, or cuts the route to the Controller, at one exact point; always undone, also by a separate failsafe."""
import json,os,subprocess,sys,time
m,a=sys.argv[1],sys.argv[2:]; F="/var/lib/plasma-bootstrap/deployment-api.json"; IO="/sys/fs/cgroup/system.slice/plasma-bootstrap.service/io.max"; PEER="<CONTROLLER>/32"
def log(ev,**k): print(json.dumps(dict(t=round(time.time(),3),ev=ev,**k)),flush=True)
sh=lambda c: subprocess.run(c,shell=True,capture_output=True,text=True)
def later(s,c): subprocess.Popen(["/bin/sh","-c","sleep %s; %s"%(s,c)],start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
def slow(w,sec): w,sec=300,30; later(sec+20,"echo '179:0 wbps=max' > "+IO); open(IO,"w").write("179:0 wbps=%d"%w); log("INJECT",io=open(IO).read().strip()); time.sleep(sec); open(IO,"w").write("179:0 wbps=max"); log("REVERTED")
def cut(sec): later(sec+15,"ip route del blackhole "+PEER); sh("ip route add blackhole "+PEER); log("INJECT",net=sec); time.sleep(sec); sh("ip route del blackhole "+PEER); log("REVERTED",route=sh("ip route").stdout.strip())
log("READY",mode=m,args=a); end=time.monotonic()+200
if m=="netat": time.sleep(float(a[0])); cut(float(a[1])); sys.exit()
if m=="rdstall":   # when the first new Job is 3 s old: the Runtime reads its SD card at 2048 B/s, for a[0] seconds
    O="/var/lib/plasma/output"; S=IO.replace("bootstrap","server"); base=set(os.listdir(O))
    while time.monotonic()<end and not [x for x in os.listdir(O) if x.startswith("job-") and x not in base]: time.sleep(.02)
    time.sleep(3); sec=float(a[0]); later(sec+20,"echo '179:0 rbps=max' > "+S); open(S,"w").write("179:0 rbps=2048"); sh("sync; echo 1 > /proc/sys/vm/drop_caches"); log("INJECT",io=open(S).read().strip()); time.sleep(sec); open(S,"w").write("179:0 rbps=max"); log("REVERTED"); sys.exit()
last=None; first=True; done=False
while time.monotonic()<end and not os.path.exists("/run/plasma-fi/stop"):
    try: st=os.stat(F).st_mtime_ns; r=json.load(open(F)) if st!=last else None
    except (OSError,ValueError): r=None; st=last
    if r is not None:
        last=st; k={x:r.get(x) for x in ("kind","mode","state","transaction_id","admission_transaction_id","plan_transaction_id","fpga_load","error_code")}
        if not first: log("record",**k)
        # the record that the B3 / the switch request will replace
        hit=not first and bool(a) and r.get("state")=={"b3":"admitted","switch":"fpga_planned"}[a[0]]
        first=False
        if hit and not done: done=True; pid=os.fork();
        if hit and done and pid==0:
            slow(float(a[1]),float(a[2])) if m=="txslow" else cut(float(a[1])); os._exit(0)
    time.sleep(.005)
log("END",injected=done)

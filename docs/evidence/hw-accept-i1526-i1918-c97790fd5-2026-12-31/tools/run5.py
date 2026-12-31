import sys,json,threading,subprocess; sys.path.insert(0,"h"); from slow import *
class TTL(threading.Thread):   # the PPU's own view of the Reservation, once a second
    def __init__(s): super().__init__(daemon=True); s.go=True; s.v=[]
    def run(s):
        while s.go:
            t=time.time()
            try: r=fi.web(fi.G+"/api/node",3)["ppu"]["resource_reservation"]; s.v.append((round(t,2),r["state"],r.get("ttl_remaining_s")))
            except Exception as e: s.v.append((round(t,2),type(e).__name__,None))
            time.sleep(max(0,1-(time.time()-t)))
try:
    print(limit(("server",),w=4096).strip(),flush=True)
    for i in (1,2):
        n=f"renewttl-{i:02d}"; T=TTL(); T.start()
        try: batch(n,"B","netat 18 25",extra=("--repeat","4","--replace-ic","no"))
        finally: T.go=False; T.join(5); fi.dump(T.v,f"runs/{n}/ttl.json")
        a=[x[2] for x in T.v if x[1]=="ACTIVE" and x[2] is not None]; print("   lowest remaining time",round(min(a or [0]),1),"s; normal renewal every 30 s keeps it above about 60 s",flush=True)
    # over the limit: cut 100 s while both Sites wait for the IC change (no Job runs); after it one Continue per Site, then stop what is left
    normal(); n="renewover-01"; T=TTL(); T.start(); log=[]; go=[True]
    def op():
        t=None
        while go[0]:
            time.sleep(2)
            try:
                bid=json.load(open(f"runs/{n}/b-journal.json"))["batch_id"]; B=json.loads(subprocess.run(["scripts/plasmactl","program","status","--batch-id",bid],cwd=fi.W,capture_output=True,text=True,timeout=60).stdout)["batch"]
                log.append([round(time.time(),2),B.get("execution_status"),B.get("outcome"),B.get("reason"),B.get("awaiting_continue")])
                if B.get("finished_at"): break
                if t is None and "REVERTED" in fi.z2(f"cat /run/plasma-fi/{n}.log"):
                    t=time.time(); time.sleep(5)
                    for w in B.get("awaiting_continue") or []:
                        c=subprocess.run(["scripts/plasmactl","program","continue","--batch-id",bid,"--site",f"z2:{w['site_id']}"],cwd=fi.W,capture_output=True,text=True,timeout=60); log.append([round(time.time(),2),"CONTINUE",w,c.returncode,(c.stdout+c.stderr)[:900]])
                elif t and time.time()-t>60: c=subprocess.run(["scripts/plasmactl","program","stop","--batch-id",bid],cwd=fi.W,capture_output=True,text=True,timeout=60); log.append([round(time.time(),2),"STOP",c.returncode]); t=time.time()
            except Exception as e: log.append([round(time.time(),2),repr(e)[:200]])
    O=threading.Thread(target=op,daemon=True); O.start()
    try: batch(n,"B","netat 35 100",extra=("--repeat","2","--replace-ic","yes"),want="PASS")
    finally: go[0]=False; O.join(65); T.go=False; T.join(5); fi.dump(T.v,f"runs/{n}/ttl.json"); fi.dump(log,f"runs/{n}/operator.json")
    batch("renewttl-next","B"); print("RUN5 END")
except fi.Stop as e: print("STOP",e)
finally: print(normal())

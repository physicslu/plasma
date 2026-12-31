import sys,json,threading,subprocess; sys.path.insert(0,"h"); from slow import *
class Op(threading.Thread):   # the operator of this test: presses Continue once per pause, after the storage is normal again
    def __init__(s,n): super().__init__(daemon=True); s.n=n; s.go=True; s.log=[]
    def run(s):
        done=set()
        while s.go:
            time.sleep(2)
            try:
                j=json.load(open(f"runs/{s.n}/b-journal.json")); bid=j.get("batch_id") or j["start"]["batch_id"]
                o=subprocess.run(["scripts/plasmactl","program","status","--batch-id",bid],cwd=fi.W,capture_output=True,text=True,timeout=60).stdout; w=json.loads(o)["batch"].get("awaiting_continue") or []
                if not w or "REVERTED" not in fi.z2(f"cat /run/plasma-fi/{s.n}.log"): continue
                for x in w:
                    key=(x["site_id"],x["continue_seq"])
                    if key in done: continue
                    done.add(key); c=subprocess.run(["scripts/plasmactl","program","continue","--batch-id",bid,"--site",f"z2:{x['site_id']}"],cwd=fi.W,capture_output=True,text=True,timeout=60); s.log.append([round(time.time(),2),x,c.returncode,(c.stdout+c.stderr)[:600]])
            except Exception as e: s.log.append([round(time.time(),2),repr(e)[:200]])
try:
    for i in (1,2,3):
        n=f"rjob-{i:02d}"; O=Op(n); O.start()
        try: batch(n,"B","rdstall 25",extra=("--repeat","3","--replace-ic","no"),want="PASS")
        finally: O.go=False; O.join(65); fi.dump(O.log,f"runs/{n}/operator.json")
        b=json.load(open(f"runs/{n}/b-result.json"))["batch"]
        print("   units",[(u["site_id"],u["outcome"],u["reason"],{k:v for k,v in u["cycle"].items() if k in("pass","fail","settled","planned","state")}) for u in b["units"]],"| Continue",[(x[1]["site_id"],x[1]["wait_reason"],x[2]) if len(x)>2 else x[1] for x in O.log],flush=True)
    batch("rjob-next","B"); print("RUN4 END")
except fi.Stop as e: print("STOP",e)
finally: print(normal())

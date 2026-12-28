"""phase4.py : after 08:00 Taiwan time one ordinary Site 2 Batch as the first write of the new UTC day, watched from the Manager and the PPU; then F08 on Site 2.
Nothing is rotated, deleted or acknowledged by hand."""
import json,os,subprocess,sys,threading,time
sys.argv=[sys.argv[0]]; sys.path.insert(0,os.path.dirname(os.path.abspath(__file__))); import fi
from datetime import datetime as T
D=fi.X+"/runs/ROT-01"; end=T(2026,12,28,8,0,30).timestamp()
while time.time()<end: time.sleep(5)
def ls(): return {d:{f:os.stat(f"{fi.ST}/{d}/{f}").st_size for f in sorted(os.listdir(f"{fi.ST}/{d}")) if f.endswith(".log")} for d in("production-log","production-history")}
bad=fi.health(); st=fi.z2_state()
if bad or not fi.rest(st): sys.exit(f"not ready {bad} {st}")
os.makedirs(D); before=ls(); rows=[]; go=[True]
def watch(url,name):
    while go[0]:
        t=time.time(); a=time.monotonic()
        try: fi.web(url,30); ok=True
        except Exception as e: ok=type(e).__name__
        rows.append((round(t,3),name,ok,round((time.monotonic()-a)*1000,1))); time.sleep(.2)
th=[threading.Thread(target=watch,args=x,daemon=True) for x in((fi.M+"/api/fleet","manager fleet"),(fi.G+"/api/status","ppu status"))]; [t.start() for t in th]; time.sleep(5)
r=fi.submit([2],D+"/next"); r2=fi.submit([2],D+"/fault"); time.sleep(10); go[0]=False; [t.join(35) for t in th]; after=ls()
subprocess.run(["rsync","-a",fi.ST+"/production-log",fi.ST+"/production-history",fi.X+"/keep/"],check=True)
with open(D+"/latency.csv","w") as f: f.writelines(",".join(map(str,x))+"\n" for x in rows)
s={n:dict(reads=len(q),failed=sum(x[2] is not True for x in q),max_ms=max(x[3] for x in q),p50_ms=sorted(x[3] for x in q)[len(q)//2]) for n in("manager fleet","ppu status") for q in[[x for x in rows if x[1]==n]]}
o=dict(before=before,after=after,new=[f for f in after["production-log"] if f not in before["production-log"]],gone=[f for f in before["production-log"] if f not in after["production-log"]],latency=s,pass_=[fi.good(r,2),fi.good(r2,2)],submit_s=[r["runs"] and [(x["step"],x.get("result"),x.get("elapsed_ms")) for x in q["runs"][0]["steps"]] for q in(r,r2)],acks=[(q["runs"][0]["receipt"] or {}).get("evidence_ack") for q in(r,r2)]); fi.dump(o,D+"/rotation.json"); print(json.dumps(o,indent=1),flush=True)
if not all(o["pass_"]) or fi.health(): sys.exit("ordinary Batch did not pass: F08-02 not run")
subprocess.run([sys.executable,"-B",fi.H+"/fi.py","scenarios.json","F08-02"],cwd=fi.X)

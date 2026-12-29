"""p4_stats.py : resources of both ends before (60 s) and during the 100-Job Batch. Read only. P = nearest rank."""
import csv,json,os,sys
from datetime import datetime
E=os.path.dirname(os.path.dirname(os.path.abspath(__file__)))+"/"; a,b=(datetime.fromisoformat(open(E+f"p4/{x}.txt").read().strip()).timestamp() for x in("start","end")); a0=a-60
q=lambda v,p: sorted(v)[max(0,-(-p*len(v)//100)-1)]
def st(n,v,f="%.1f"): print(f"{n}: n {len(v)} "+" ".join(f"{k} {f%x}" for k,x in(("P50",q(v,50)),("P95",q(v,95)),("P99",q(v,99)),("max",max(v)))) if v else n+": none")
Z={"S":[],"D":[],"R":[],"P":[]}
for l in open(E+"samplers/z2-samples.csv"):
    x=l.strip().split(",")
    if x[0] in Z: Z[x[0]].append([x[0],float(x[1]),*x[2:]])
for n,(s,e) in {"idle, 60 s before":(a0,a),"during the Batch":(a,b)}.items():
    I=lambda r: s<=r[1]<e
    print("==",n,"%.0f s"%(e-s)); S=[r for r in Z["S"] if I(r)]; st("Z2 CPU % of both cores",[float(r[2]) for r in S]); print("Z2 MemAvailable MiB: first %.0f min %.0f last %.0f"%(int(S[0][4])/1024,min(int(r[4]) for r in S)/1024,int(S[-1][4])/1024),"| swap used MiB first %.1f last %.1f"%tuple((int(r[11])-int(r[12]))/1024 for r in(S[0],S[-1])),"| oom",S[-1][15])
    for k,nm in(("R","read"),("D","written")):
        r=[x for x in Z[k] if I(x)]; i=3; o=2 if k=="R" else 3
        print(f"SD {nm}: {(int(r[-1][o+1])-int(r[0][o+1]))*512/2**20:.1f} MiB, {int(r[-1][o])-int(r[0][o])} requests, {(int(r[-1][o+2])-int(r[0][o+2]))/1000:.1f} s of request time")
    P={}
    for r in Z["P"]:
        if I(r): P.setdefault(r[2],[]).append((int(r[5]),float(r[4]),r[3]))
    for k,v in P.items(): print(f"  Z2 {k}: RSS MiB first {v[0][0]/1024:.1f} max {max(x[0] for x in v)/1024:.1f} last {v[-1][0]/1024:.1f}, processes {len({x[2] for x in v})}")
    L=[r for r in csv.DictReader(open(E+"samplers/extra-node-latency.csv")) if s<=float(r["wall"])<e]; st("STATUS GET /api/node ms",[float(r["ms"]) for r in L]); print("  not 200:",sum(r["http"]!="200" for r in L))
    c=[r for r in csv.DictReader(open(E+"samplers/controller-system.csv")) if s<=float(r["wall_s"])<e]; st("SWPC CPU % of all cores",[float(r["cpu_pct_of_all_cores"]) for r in c])
    for k in("manager","console"):
        p=[r for r in csv.DictReader(open(E+"samplers/controller-process.csv")) if r["name"]==k and s<=float(r["wall_s"])<e]; f=[r for r in csv.DictReader(open(E+"samplers/extra-fd-threads.csv")) if r["name"]==k and s<=float(r["wall"])<e]
        if p: print(f"  {k}: PSS MiB first {int(p[0]['pss_kb'])/1024:.1f} max {max(int(r['pss_kb']) for r in p)/1024:.1f} last {int(p[-1]['pss_kb'])/1024:.1f}, CPU {float(p[-1]['cpu_s'])-float(p[0]['cpu_s']):.1f} s, PIDs {len({r['pid'] for r in p})}, FDs max {max(int(r['fds']) for r in f)}, threads max {max(int(r['threads']) for r in f)}")
r=json.load(open(E+"p4/batch100-result.json")); st("Job ms",[c["receipt"]["elapsed_ms"] for c in r["cycles"]],"%.0f"); t=sorted(datetime.fromisoformat(c["settled_at"]).timestamp() for c in r["cycles"]); print("first to last Cycle end %.0f s, first 20 / last 20 Jobs mean ms %.0f / %.0f"%(t[-1]-t[0],*(sum(c["receipt"]["elapsed_ms"] for c in sorted(r["cycles"],key=lambda c:c["settled_at"])[k])/20 for k in(slice(0,20),slice(-20,None)))))

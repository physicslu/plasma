import json,glob,os,re
def pct(v,q): v=sorted(v); return round(v[min(len(v)-1,int(len(v)*q))],1) if v else None
R={os.path.basename(os.path.dirname(p)):json.load(open(p)) for p in glob.glob("runs/*/record.json")}
def lat(n): return [x for x in (json.loads(l) for l in open(f"runs/{n}/status.jsonl"))]
G=[("baseline","base"),("Runtime 4 KiB/s","s4k"),("Runtime 1 KiB/s","s1k"),("all services 4 KiB/s","all4kb"),("final baseline","end"),("B3 answer lost","lost-b3"),("switch answer lost","swslow|lost-switch"),("read stall in a Job","rjob-0"),("renewal lost, inside the limit","renewttl-0")]
print("| Group | Batches | Site results | Batch s (min-max) | longest Job ms | longest write ms | STATUS n / failed | P50 | P95 | P99 | max |\n|---|---|---|---|---|---|---|---|---|---|---|")
for t,p in G:
    N=sorted(n for n in R if re.match(rf"({p})",n) and not n.endswith("next"))
    if not N: print("|",t,"| 0 |"); continue
    r=[R[n] for n in N]; L=[x for n in N for x in lat(n)]; v=[x[2] for x in L if x[1]]; o=[y for x in r for y in x["outcomes"].values()]; w=[y for x in r for y in x["write_state_ms"]]; j=[y for x in r for y in x["job_ms"] if y]
    print(f"| {t} | {len(N)} | {o.count('PASS')}/{len(o)} PASS | {min(x['batch_s'] for x in r)}-{max(x['batch_s'] for x in r)} | {max(j)} | {max(w):.0f} | {len(L)} / {sum(not x[1] for x in L)} | {pct(v,.5)} | {pct(v,.95)} | {pct(v,.99)} | {max(v):.0f} |")
b=[x for x in R.values() if "manager_jobs" in x]; jobs=[i[0] for x in b for i in x["ppu_jobs"]]
print("\nrecords",len(b),"| Jobs on the PPU",len(jobs),"different",len(set(jobs))); nx=[x["next"] for x in b if "next" in x]; print("follow-up Batches of the kill/cancel cases",len(nx),[list(x["outcomes"].values()) for x in nx])
a=[y for x in b for y in x.get("acks",[])]; print("ACK",{k:a.count(k) for k in set(a)}); print("submissions UNANSWERED then FOUND:",[n for n,x in sorted(R.items()) if any(s==["UNANSWERED","FOUND"] for s in x.get("job_submit",[]))])
print("not ok:",{n:[k for k,c in x["verdict"].items() if not c] for n,x in sorted(R.items()) if not x.get("ok")})

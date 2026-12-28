"""history_check.py MIRROR BASE_SHA256 STAGE_DIR... : permanent record (#1957) against what the test saw at the Manager's API. Read-only.
MIRROR holds copies of production-log/ and production-history/. BASE_SHA256 lists the files that existed before the deployment."""
import collections,glob,hashlib,json,os,sys
M,base,stages=sys.argv[1],sys.argv[2],sys.argv[3:]; bad=[]
def check(n,ok,d=""): print("OK  " if ok else "FAIL",n,d); None if ok else bad.append(n)
old={l.split()[1]:l.split()[0] for l in open(base) if l.split()[1].endswith(".log")}
sha=lambda p:hashlib.sha256(open(p,"rb").read()).hexdigest() if os.path.exists(p) else None
check("the %d files from before are byte-identical"%len(old),all(sha(f"{M}/production-log/{n}")==h for n,h in old.items()))
def lines(p):
    for l in open(p,"rb").read().split(b"\n")[:-1]:
        t,j=l.split(b"\t",1); a,s,sev,cat,ev,summ=t.split(b" ",5); yield t,int(s),ev.decode(),json.loads(j)
hist=sorted(glob.glob(M+"/production-history/*.log")); H=[(os.path.basename(p),*x) for p in hist for x in lines(p)]; seq=[x[2] for x in H]
check("permanent record: sequence without gap or repeat",bool(seq) and seq==list(range(seq[0],seq[0]+len(seq))),f"{len(seq)} events, {len(hist)} files")
full={}; same=True; n=0
for p in hist:
    b=os.path.basename(p); q=f"{M}/production-log/{b}"
    if not os.path.exists(q): same=False; continue
    full[b]=list(lines(q)); a=[x[1] for x in H if x[0]==b]; c=[x[0] for x in full[b]]; k=min(len(a),len(c)); same&=a[:k]==c[:k] and abs(len(a)-len(c))<50; n+=k   # the mirror copies the two folders one after the other
check("text equal to the full log, line by line",same,n)
cyc=collections.defaultdict(list)
for x in H:   # a file from before the deployment holds older Cycles: the new version writes its permanent record too
    if x[3]=="CYCLE.SETTLED" and x[0] not in old: r=x[4]["record"]; cyc[(r["batch_id"],r["site_id"])].append(r)
want={}; hashes=True
for d in stages:
    for p in sorted(glob.glob(d+"/*-result.json")):
        r=json.load(open(p)); b=r["batch"]
        if b:
            for u,runs in zip(sorted(b["units"],key=lambda u:u["site_id"]),r.get("all_attempts") or []): want[(b["batch_id"],u["site_id"])]=(u,[x for x in runs if x])
settled={k:v for k,v in want.items() if v[0]["outcome"] in("PASS","FAIL")}
check("every Cycle of the run is there exactly once",set(settled)<=set(cyc) and all(len(v)==1 for v in cyc.values()),f"{len(settled)} expected, {len(cyc)} in the record")
check("no Cycle that the run does not know",not set(cyc)-set(want),len(set(cyc)-set(want)))
def eq(k):
    u,runs=settled[k]; c=cyc[k][0]; a=[x["receipt"] for x in runs if x.get("receipt")]
    if c["outcome"]!=u["outcome"] or [x["job_id"] for x in c["attempts"]]!=[x["job_id"] for x in u["attempts"]]: return False
    return not a or all(c["receipt"].get(q)==a[-1].get(q) for q in("job_id","readback_sha256","bytes_verified","safe_off","safe_off_state","elapsed_ms"))
ok=[k for k in settled if k in cyc and eq(k)]; check("outcome, Job IDs, SAFE_OFF, readback and bytes equal the API",len(ok)==len(settled),len(ok))
check("every PASS holds the image hash and it equals the readback",all(cyc[k][0]["receipt"].get("image_sha256")==cyc[k][0]["receipt"]["readback_sha256"]!=None for k in settled if k in cyc and settled[k][0]["outcome"]=="PASS"))
jobs=[a["job_id"] for k in settled if k in cyc for a in cyc[k][0]["attempts"]]; check("no Job twice",len(jobs)==len(set(jobs)),len(jobs))
ev=collections.Counter(x[3]["evidence"]["job_id"] for b,v in full.items() if b not in old for x in v if x[2]=="RUN.EVIDENCE"); check("full PPU evidence of every Job once in the copied log",all(ev[j]==1 for j in jobs))
tot=collections.Counter()
for b in old:
    for x in lines(f"{M}/production-log/{b}"):
        r=x[3].get("record") or {}
        if r.get("type")=="cycle": tot["before "+r["outcome"]]+=1
tot.update("new "+v[0]["outcome"] for v in cyc.values()); print("Cycles",dict(tot)); print("rotations",sum(x[3]=="LOG.OPEN" for x in H),"| reclaimed",[x[1].split(b" ",5)[5].decode() for x in H if x[3]=="LOG.RECLAIMED"] or "none")
print("RESULT","PASS" if not bad else "FAIL "+str(bad)); sys.exit(bool(bad))

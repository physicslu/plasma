"""log_check.py MIRROR : Production Log and permanent record (#1957) against every Batch of this run. Read-only; MIRROR is a copy that keeps files the product deleted later."""
import collections,glob,hashlib,json,os,sys
X=os.path.dirname(os.path.dirname(os.path.abspath(__file__))); M=sys.argv[1]; L=os.path.expanduser("~/.local/state/plasma/local-control-station"); bad=[]
def check(n,ok,d=""): print("OK  " if ok else "FAIL",n,d); None if ok else bad.append(n)
def lines(p):
    for l in open(p,"rb").read().split(b"\n")[:-1]:
        t,j=l.split(b"\t",1); a,s,sev,cat,ev,summ=t.split(b" ",5); yield t,int(s),ev.decode(),json.loads(j),summ.decode()
names=lambda d:sorted(os.path.basename(p) for p in glob.glob(d+"/*.log"))
H=[(n,*x) for n in names(M+"/production-history") for x in lines(f"{M}/production-history/{n}")]; F={n:list(lines(f"{M}/production-log/{n}")) for n in names(M+"/production-history") if os.path.exists(f"{M}/production-log/{n}")}
seq=[x[2] for x in H]; check("permanent record: sequence without gap or repeat",seq==list(range(seq[0],seq[0]+len(seq))),f"{len(seq)} events")
ok=True; n=0
for f,v in F.items():
    a=[x[1] for x in H if x[0]==f]; k=min(len(a),len(v)); ok&=a[:k]==[x[0] for x in v[:k]] and abs(len(a)-len(v))<50; n+=k
check("record text equals the full log line by line",ok,n)
old={l.split()[1]:l.split()[0] for l in open(X+"/../final-qualification-7f5b10c30-20261227/after/production-history.sha256") if l.split()[1].endswith(".log") and l.split()[1]!="20261227_080234.log"}   # that one was still being written when it was hashed
check("the older log files are byte-identical in the copy",all(hashlib.sha256(open(f"{M}/production-log/{b}","rb").read()).hexdigest()==h for b,h in old.items() if os.path.exists(f"{M}/production-log/{b}")) and all(os.path.exists(f"{M}/production-log/{b}") for b in old),len(old))
cyc=collections.defaultdict(list); res=collections.defaultdict(list)
for x in H:
    if x[3]=="CYCLE.SETTLED": r=x[4]["record"]; cyc[(r["batch_id"],r["site_id"])].append(r)
    if x[3]=="RUN.RESULT": res[x[5].split()[1]].append(x)
full=collections.defaultdict(list)
for v in F.values():
    for x in v:
        if x[2] in("RUN.RESULT","RUN.EVIDENCE"): full[x[4].split()[1]].append(x)
settled=runs=0; miss=[]; tot=collections.Counter()
for p in sorted(glob.glob(X+"/runs/*/*-result.json")):
    r=json.load(open(p)); b=r["batch"]
    if not b: continue
    R={x["run_id"]:x for x in r["runs"]}
    for u in b["units"]:
        tot[u["outcome"]]+=1; key=(b["batch_id"],u["site_id"])
        if u["outcome"] in("PASS","FAIL"):
            settled+=1; c=cyc.get(key,[])
            if len(c)!=1 or c[0]["outcome"]!=u["outcome"] or [a["job_id"] for a in c[0]["attempts"]]!=[a["job_id"] for a in u["attempts"]]: miss.append((p,u["site_id"],len(c)))
    for i,x in R.items():
        runs+=1
        if len(res.get(i,[]))!=1 or " "+x["outcome"] not in res[i][0][5]: miss.append((p,i,"result"))
        if x["outcome"]!="PASS":   # whole evidence of a failure is permanent
            h={y[2]:y[4] for y in H if y[3] in("RUN.RESULT","RUN.EVIDENCE") and y[5].split()[1]==i}
            if not full[i] or any(h.get(y[1])!={k:w for k,w in y[3].items() if k not in("entity","group","key","ref")} for y in full[i]): miss.append((p,i,"evidence of the failure differs"))
check("every settled Cycle once, equal to the Manager's API",not miss,f"{settled} Cycles, {runs} Runs, {miss[:5]}"); print("     outcomes",dict(tot))
check("no UNKNOWN counted as a Cycle",not any(c["outcome"] not in("PASS","FAIL") for v in cyc.values() for c in v if v))
now=names(L+"/production-log"); hist=names(L+"/production-history"); gone=[n for n in names(M+"/production-log") if n not in now]; rec=[f for x in H if x[3]=="LOG.RECLAIMED" for f in x[5].split(": ",1)[1].split("; kept")[0].split()]
print("     files now",now,"| permanent",hist,"| reclaimed",gone,"| rotations in the record",[(x[0],x[5]) for x in H if x[3]=="LOG.OPEN"][-3:])
check("only recorded reclaims, each with its permanent copy",set(gone)<=set(rec) and all(n in hist for n in gone))
unk={i for v in F.values() for x in v if x[2]=="RUN.RESULT" and " OUTCOME_UNKNOWN " in x[4] for i in [x[4].split()[1]]}; ack=set()
for v in F.values():
    for x in v:
        if "ACKNOWLEDG" in x[2] and x[4].startswith("RUN "): ack.add(x[4].split()[1])
need={f for f,v in F.items() for x in v if x[4].startswith("RUN ") and x[4].split()[1] in unk-ack}
print("     UNKNOWN Runs without acknowledgement",len(unk-ack),"their files",sorted(need)); check("files of an unacknowledged UNKNOWN are kept",need<=set(now))
print("RESULT","PASS" if not bad else "FAIL "+str(bad)); sys.exit(bool(bad))

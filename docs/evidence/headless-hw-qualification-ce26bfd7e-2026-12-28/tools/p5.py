"""Phase 5: every Job of this qualification, compared between the Manager API, the Web UI's path (Console), the local CLI, the machine's REST and remote CLI view, the permanent files and the PPU's own log. Read only."""
import sys; sys.dont_write_bytecode=True
from q import *
import collections,glob,re
bad=0; D="2026-12-28"; C="http://127.0.0.1:18190/api/manager"
def say(n,ok,*x):
    global bad; bad+=not ok; print("OK  " if ok else "FAIL",n,*x)
def pages(f):
    r=[]; off=0
    while True:
        j=f(off); r+=j["records"]
        if not j["records"] or j["next_offset"]>=j["total"]: return r
        off=j["next_offset"]
want={}
for p in sorted(glob.glob(E+"/p*/*-result.json")):
    if "/batch100-result" in p: continue
    b=json.load(open(p))["batch"]; want[b["batch_id"]]=(os.path.relpath(p,E)[:-12],b)
b=json.load(open(E+"/p4/batch100-result.json"))["batch"]; want[b["batch_id"]]=("p4/batch100",b)
key=lambda r:(r["batch_id"],r["site_id"],r.get("cycle_index"))   # a BLOCKED unit has no Cycle
mine=lambda R: {key(r):r for r in R if r["batch_id"] in want}
api=mine(pages(lambda o:get(f"{M}/api/programming/history?date={D}&limit=1000&offset={o}"))); web=mine(pages(lambda o:get(f"{C}/programming/history?date={D}&limit=1000&offset={o}")))
cli_=mine(pages(lambda o:cli(f"p5/cli-history-{o}",["program","history","--date",D,"--limit","1000","--offset",str(o)])[1]))
say("Batches",len(want)==24,len(want)); jobs=[a["job_id"] for r in api.values() for a in r.get("attempts") or []]; cnt=collections.Counter(r["outcome"] for r in api.values())
say("permanent record: units and Jobs",len(jobs)==len(set(jobs)),"units",len(api),dict(cnt),"Jobs",len(jobs)); say("Manager = Web UI path = local CLI, every field",api==web==cli_)
m=mine(json.load(open(E+"/p5/history-rest.json"))["records"]); rc=mine(json.load(open(E+"/p5/history-remote-cli.json"))["records"]); own={k:v for k,v in api.items() if want[v["batch_id"]][1].get("submitted_by")}; cut=lambda X:{k:{f:v for f,v in r.items() if f!="seq"} for k,r in X.items()}  # seq is the position in the caller's own list
say("machine REST = remote CLI = the machine's part of the Manager's record",m==rc and cut(m)==cut(own),len(m))
f=[]; 
for p in sorted(glob.glob(os.path.expanduser("~/.local/state/plasma/local-control-station/production-history/*.log"))):
    for l in open(p,"rb"):
        if b" CYCLE.SETTLED " in l:
            r=json.loads(l.split(b"\t",1)[1])["record"]
            if r["batch_id"] in want: f.append(r)
say("history files on disk: every Cycle exactly once",sorted(map(key,f))==sorted(k for k,r in api.items() if r["outcome"]!="BLOCKED") and all(r["receipt"]==api[key(r)]["receipt"] for r in f),len(f))
ppu=z2("grep -a -E ' (job_queued|job_[a-z]+) ' /var/log/plasma/2026-12-28/server.log"); q=collections.Counter(re.findall(r" job_queued .*?job_id='([^']+)'",ppu)); open(E+"/p5/ppu-server-log.txt","w").write(ppu)
say("PPU log: every Job queued once",all(q[j]==1 for j in jobs),sum(q[j] for j in jobs)); T0="20261228-132"; extra=[j for j in q if j[4:]>=T0 and j not in jobs]; say("PPU log: no Job that the Manager does not know",not extra,extra[:4])
ev=collections.defaultdict(set)
for l in ppu.splitlines():
    x=re.match(r"\S+ \w+\s+(job_\w+) .*?job_id='([^']+)'",l)
    if x: ev[x[2]].add(x[1])
print("     PPU event kinds",dict(collections.Counter(tuple(sorted(ev[j])) for j in jobs)))
ok=[r for r in api.values() if r["outcome"]=="PASS"]; fw={v[0] for v in FW.values()}
say("PASS: image = readback = one of the two firmwares, SAFE_OFF proved",all(r["receipt"]["image_sha256"]==r["receipt"]["readback_sha256"] in fw and r["receipt"]["safe_off"] is True and r["receipt"]["safe_off_state"]=="VERIFIED" for r in ok),len(ok))
say("ICPN of every Batch",all(v[1]["icpn"]=="STM32F103C8T6" for v in want.values()))
nd={s["site_id"]:s["latest_job"] for s in node()["sites"] if s["enabled"]}; last={}
for r in sorted(ok,key=lambda r:r["settled_at"]): last[r["site_id"]]=r
say("the PPU's latest Job of each Site = the Manager's",all(nd[s]["job_id"]==last[s]["receipt"]["job_id"] for s in(1,2)),{s:(nd[s]["job_id"],nd[s].get("state")) for s in nd})
say("open Receipts: only the 56 old ones",set(z2("cd /var/lib/plasma/output; for d in job-*; do [ -e $d/manager-evidence-ack.json -o -e $d/retired-receipt.json ] || echo $d; done").split())==KEEP,len(KEEP))
ot=[(o["work_order_id"],o["counts"]["pass"]) for o in (get(f"{M}/api/programming/work-orders/{i}")["work_order"] for i in("HWQ-CLI-20261228","HWQ-REST-20261228"))]
for i,n in ot: k=[r for r in api.values() if (want[r["batch_id"]][1].get("work_order") or {}).get("work_order_id")==i and r["outcome"]=="PASS"]; say(f"order {i}: count = PASS units in the record",len(k)==n==9,len(k),n)
SY=collections.Counter()
for l in open(max(glob.glob(os.path.expanduser("~/.local/state/plasma/local-control-station/production-log/*.log"))),"rb"):
    if b" BATCH.TIME_SYNC " in l:
        k=next((v for i,v in want.items() if i.encode() in l),None)
        if k: SY[(k[1].get("work_order") or {}).get("work_order_id") or k[0], b"REUSED" in l.split(b"\t")[0]]+=1
real={k:sum(v for (a,re_),v in SY.items() if a==k and not re_) for k in {a for a,_ in SY}}; say("one real time sync for each Batch, and one for each whole order",set(real.values())=={1},len(real),"syncs; reused",sum(v for (a,r),v in SY.items() if r))
E_=collections.Counter("remote CLI" if v[0].startswith("p1/remote") else "REST" if v[1].get("submitted_by") else "Web UI" if v[0]=="p5/ui" else "local CLI" for v in want.values()); print("Batches by entry",dict(E_)); print("failed",bad)

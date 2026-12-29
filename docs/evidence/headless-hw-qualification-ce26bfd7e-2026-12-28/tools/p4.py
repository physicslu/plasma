"""Phase 4: ONE Batch, 2 Sites, 50 Cycles = 100 programming operations on the same two ICs (no IC is replaced: --replace-ic no)."""
import sys; sys.dont_write_bytecode=True
from q import *
import threading,collections
D="p4/batch100"; un=[]; stop=threading.Event()
UN="cd /var/lib/plasma/output; for d in job-*; do [ -e $d/manager-evidence-ack.json -o -e $d/retired-receipt.json ] || echo $d; done"
def watch():
    while not stop.wait(20): s=set(z2(UN).split()); un.append((time.time(),len(s),len(s-KEEP)))
rest(); threading.Thread(target=watch,daemon=True).start(); t=time.time()
rc,o,e=cli(D,["program","submit","--target","z2:1,2","--icpn","STM32F103C8T6","--operations","erase,program,verify","--bundle",bundle("D",0),"--repeat","50","--replace-ic","no","--quiet","--journal",f"{E}/{D}-journal.json","--wait-timeout","3000"],tmo=3300)
el=time.time()-t; print("exit",rc,"elapsed %.0f s"%el,flush=True); bid=o["batch_id"]; time.sleep(5); stop.set(); d=rest()
b=get(f"{M}/api/programming/batches/{bid}")["batch"]; cyc=[]
while True:
    c=get(f"{M}/api/programming/batches/{bid}/cycles?limit=100&offset={len(cyc)}"); cyc+=c["records"]
    if not c["records"] or len(cyc)>=c["total"]: break
dump({"batch":b,"cycles":cyc,"receipts_open_during":un},D+"-result.json"); k={}
R=[c["receipt"] for c in cyc]; ids=[a["job_id"] for c in cyc for a in c["attempts"]]
k["Batch PASS, exit 0"]=rc==0 and b["outcome"]=="PASS"; k["100 Cycles, 50 for each Site"]=collections.Counter(c["site_id"] for c in cyc)=={1:50,2:50} and all(sorted(c["cycle_index"] for c in cyc if c["site_id"]==s)==list(range(1,51)) for s in(1,2))
k["100 different Jobs, first try"]=len(ids)==len(set(ids))==100; k["all PASS"]=all(c["outcome"]=="PASS" for c in cyc)
k["firmware and readback"]=all(x["image_sha256"]==x["readback_sha256"]==FW["D"][0] and x["bytes_verified"]==FW["D"][1] for x in R); k["SAFE_OFF proved"]=all(x["safe_off"] is True and x["safe_off_state"]=="VERIFIED" for x in R)
k["open Receipts at the end: only the 56 old ones"]=set(z2(UN).split())==KEEP
SD=os.path.expanduser("~/.local/state/plasma/local-control-station"); ev=collections.Counter(); hist=[]; import glob
for f in glob.glob(SD+"/production-log/*.log"):
    for l in open(f,"rb"):
        if bid.encode() in l: ev[l.split(b"\t",1)[0].split(b" ",5)[4].decode()]+=1
for f in glob.glob(SD+"/production-history/*.log"):
    for l in open(f,"rb"):
        if bid.encode() in l and b" CYCLE.SETTLED " in l: hist.append(json.loads(l.split(b"\t",1)[1])["record"])
k["one time sync for the Batch"]=ev["BATCH.TIME_SYNC"]==1; k["permanent history: every Job once"]=sorted(a["job_id"] for r in hist for a in r["attempts"])==sorted(ids) and len(hist)==100
dump(k,D+"-gate.json"); print("time sync",b.get("time_sync")); print("resource steps",[(x["step"],x["result"]) for x in ((b.get("resource_activation") or {}).get("z2") or {}).get("steps") or []]); print("log events",dict(ev)); print("open Receipts of this Batch during the run: max",max([x[2] for x in un] or [0]),"samples",len(un))
for n,v in k.items(): print("OK  " if v else "FAIL",n)

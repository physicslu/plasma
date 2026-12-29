"""Phase 3, local CLI: one order of 9 good units, 5 two-Site Batches (the last has one unit left), and what the order must refuse."""
import sys; sys.dont_write_bytecode=True
from q import *
ID="HWQ-CLI-20261228"; B="D"; D="p3/cli"; bad=0
def jobs(): return [s["latest_job"]["job_id"] for s in node()["sites"] if s["enabled"]]
def say(n,ok,*x):
    global bad; bad+=not ok; print("OK  " if ok else "FAIL",n,*x,flush=True)
def order(n,rev=1,target=9,b=B,icpn="STM32F103C8T6",lot="LOT-HWQ-1"): return cli(f"{D}-{n}",["work-order","submit","--work-order",ID,"--revision",str(rev),"--lot",lot,"--target-quantity",str(target),"--max-makeup","0","--target","z2:1,2","--icpn",icpn,"--operations","erase,program,verify","--bundle",bundle(b,0)])
def show(n="show"): return cli(f"{D}-{n}",["work-order","show","--work-order",ID])
def batch(n,seq,b=B,sites="1,2",rev=1): return cli(f"{D}-{n}",["program","submit","--target","z2:"+sites,"--icpn","STM32F103C8T6","--operations","erase,program,verify","--bundle",bundle(b,0),"--quiet","--work-order",ID,"--work-order-revision",str(rev),"--load-seq",str(seq),"--journal",f"{E}/{D}-{n}-journal.json"])
rc,o,e=order("create"); say("order created",rc==0,rc); w=o["work_order"]
say("lot, ICPN, Bundle",(w["lot"],w["icpn"],w["source_sha256"])==("LOT-HWQ-1","STM32F103C8T6",AS[B]),w["source_sha256"])  # corrected after the first run: the order holds the hash of the Bundle file, not of the firmware in it
rc,o,e=order("create-again"); say("same order again: same order, no second one",rc==0 and o["work_order"]["created_at"]==w["created_at"])
rc,o,e=order("other-firmware",b="B"); say("same ID with other firmware refused",rc==4,rc,o.get("reason"))
j0=jobs(); rc,o,e=batch("wrong-firmware",1,b="B"); say("Batch with other firmware refused",rc==4,rc,o.get("reason"))
say("no Job by the refused calls",jobs()==j0); tot=0
for n in range(1,6):
    rc,o,e=batch(f"batch-{n}",n)
    if not isinstance(o,dict) or not o.get("batch_id"): say(f"batch {n} accepted",False,rc,o,e); break
    b=get(f"{M}/api/programming/batches/{o['batch_id']}")["batch"]; bl=[u["site_id"] for u in b["units"] if u["outcome"]=="BLOCKED"]
    ok=collect(f"{D}-batch-{n}",o["batch_id"],B,[1,2],blocked=bl,rc=rc,want_rc=0 if n<5 else rc,reused=n>1); tot+=2-len(bl)
    s=show(f"show-{n}")[1]["work_order"]; say(f"Batch {n}: gate, count {tot}",ok and s["counts"]["pass"]==tot and len(bl)==(n==5),s["counts"],s["status"],"blocked Sites",bl,[u.get("reason") for u in b["units"] if u["outcome"]=="BLOCKED"],"exit",rc)
    if not ok: sys.exit("STOP gate")
    if n==2: j=jobs(); rc,o,e=batch("same-load-again",2); say("same load again refused, no Job",rc==4 and jobs()==j,rc,o.get("reason"))
j=jobs(); rc,o,e=batch("after-end",6); say("Batch after the target refused, no Job",rc==4 and jobs()==j,rc,o.get("reason") if isinstance(o,dict) else e)
rc,o,e=show("final"); w=o["work_order"]; say("final result",rc==0 and w["state"]=="COMPLETED" and w["counts"]["pass"]==9 and w["counts"]["attempts"]==9,rc,w["state"],w["counts"],"missing",w["missing"])
say("Machine view equals CLI view",get(f"{M}/api/programming/work-orders/{ID}")["work_order"]==w)
print("failed",bad); sys.exit(bool(bad))

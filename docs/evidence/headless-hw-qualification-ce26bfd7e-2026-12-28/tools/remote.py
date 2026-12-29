"""remote.py : the parts sent from GOS. Phase 1 remote CLI (3), Phase 2 REST (3), Phase 3 REST order (5). Checks run here, read-only."""
import sys; sys.dont_write_bytecode=True
from q import *
WHO="machine:hwq2-cell-a"; bad=0; ID="HWQ-REST-20261228"
def say(n,ok,*x):
    global bad; bad+=not ok; print(time.strftime("%H:%M:%S"),"OK  " if ok else "FAIL",n,*x,flush=True)
def rest_(L,*a):
    p=subprocess.run(["ssh","-o","BatchMode=yes","gos",f"cd {GD} && python3 rest.py "+" ".join(map(str,a))],capture_output=True,text=True,timeout=300); open(f"{E}/{L}.rest.txt","w").write(f"$ [GOS] python3 rest.py {' '.join(map(str,a))}\nexit {p.returncode}\n{p.stdout}\n{p.stderr}")
    return json.loads(p.stdout) if p.returncode==0 else {"tool_error":p.stderr[-300:]}
def jobs(): return [s["latest_job"]["job_id"] for s in node()["sites"] if s["enabled"]]
def gate(ok):
    if not ok: sys.exit("STOP gate")
def need(o,n):
    if not o.get("batch_id"): say(n+" accepted",False,o); sys.exit("STOP")
for n,B in enumerate(("D","B","D"),1):
    L=f"p1/remote-{n}"; rc,o,e=submit(L,B,[1,2],remote=True)
    if not isinstance(o,dict) or not o.get("batch_id"): sys.exit(f"STOP {L} {rc} {o} {e}")
    gate(collect(L,o["batch_id"],B,[1,2],rc=rc,who=WHO)); r=cli(L+"-receipt",["program","receipt","--batch-id",o["batch_id"]],remote=True)[0]; say(f"remote CLI {n}: receipt over HTTPS",r==0,"exit",r)
rc,o,e=cli("p1/remote-refuse-icpn",["program","submit","--target","z2:1","--icpn","STM32F103C8T9","--operations","erase,program,verify","--bundle",bundle("D",1),"--quiet","--journal","out/remote-refuse-icpn-journal.json"],remote=True); say("remote CLI: wrong ICPN refused",rc==4,rc)
rc,o,e=cli("p1/remote-refuse-site",["program","submit","--target","z2:2","--icpn","STM32F103C8T6","--operations","erase,program,verify","--bundle",bundle("D",1),"--quiet","--journal","out/remote-refuse-site-journal.json"],remote=True,cred="cell-b"); say("remote CLI: Site 2 with a credential for Site 1 refused",rc==4,rc,(o.get("reason") if isinstance(o,dict) else o or e)[:120])
o=rest_("p2/rest-1","batch","D","1,2"); need(o,"REST 1"); gate(collect("p2/rest-1",o["batch_id"],"D",[1,2],who=WHO)); say("REST 1",o["outcome"]=="PASS" and o["http"] in(200,202),"submit ms",o["submit_ms"])
j=jobs(); d=rest_("p2/rest-1-dup","dup",o["start_id"],"D","1,2"); time.sleep(2); say("same request again: no second Batch, no Job",jobs()==j and (d.get("http",0)>=400 or d.get("batch_id")==o["batch_id"]),d.get("http"),d.get("error"))
o=rest_("p2/rest-2-lost","lost","B","1,2"); need(o,"REST 2 lost answer"); gate(collect("p2/rest-2-lost",o["batch_id"],"B",[1,2],who=WHO)); say("REST 2: answer lost, original Batch found by its start ID, nothing resent",o["outcome"]=="PASS",o["reconcile"])
j=jobs(); d=rest_("p2/rest-2-dup","dup",o["start_id"],"B","1,2"); time.sleep(2); say("a blind resend would not program again",jobs()==j and (d.get("http",0)>=400 or d.get("batch_id")==o["batch_id"]),d.get("http"),d.get("error"))
o=rest_("p2/rest-3","batch","D","1,2"); need(o,"REST 3"); gate(collect("p2/rest-3",o["batch_id"],"D",[1,2],who=WHO)); say("REST 3",o["outcome"]=="PASS")
w=rest_("p3/rest-create","order",ID,9,"D"); say("REST order created",w.get("http") in(200,201),w.get("http"),w.get("error")); c0=(w.get("work_order") or {}).get("created_at")
w=rest_("p3/rest-create-again","order",ID,9,"D"); say("same order again: same order",(w.get("work_order") or {}).get("created_at")==c0!=None)
w=rest_("p3/rest-create-other","order",ID,9,"B"); say("same ID with another Bundle refused",w.get("http")==409,(w.get("error") or {}).get("code"))
tot=0
for n in range(1,6):
    L=f"p3/rest-batch-{n}"; o=rest_(L,"batch","D","1,2",ID,1,n); need(o,L); b=get(f"{M}/api/programming/batches/{o['batch_id']}")["batch"]; bl=[u["site_id"] for u in b["units"] if u["outcome"]=="BLOCKED"]
    ok=collect(L,o["batch_id"],"D",[1,2],blocked=bl,who=WHO,reused=n>1); tot+=2-len(bl); s=rest_(f"p3/rest-show-{n}","show",ID)["work_order"]
    say(f"REST order Batch {n}: count {tot}",ok and s["counts"]["pass"]==tot and len(bl)==(n==5),s["counts"],s["status"],"blocked",bl); gate(ok)
    if n==2: j=jobs(); d=rest_("p3/rest-same-load","batch","D","1,2",ID,1,2); say("same load again refused, no Job",d.get("http")==409 and jobs()==j,(d.get("error") or {}).get("code"))
j=jobs(); d=rest_("p3/rest-after-end","batch","D","1,2",ID,1,6); say("Batch after the target refused, no Job",d.get("http")==409 and jobs()==j,(d.get("error") or {}).get("code"))
r=rest_("p3/rest-final","show",ID)["work_order"]; rc,o,e=cli("p3/rest-final-by-local-cli",["work-order","show","--work-order",ID]); rc2,o2,e=cli("p3/rest-final-by-remote-cli",["work-order","show","--work-order",ID],remote=True)
say("order COMPLETED with 9, 9 attempts",r["state"]=="COMPLETED" and r["counts"]["pass"]==r["counts"]["attempts"]==9,r["counts"]); say("REST, local CLI and remote CLI show the same order",r==o["work_order"]==o2["work_order"],rc,rc2)
d=rest_("p3/rest-owner-order","show","HWQ-CLI-20261228"); say("the Owner's order is not visible to the machine",d.get("http")==404,d.get("http"))
print("failed",bad); sys.exit(bool(bad))

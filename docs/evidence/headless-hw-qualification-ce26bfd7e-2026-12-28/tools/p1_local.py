"""Phase 1, local CLI: what must be refused, then 3 Batches on one Site and 3 on two."""
import sys; sys.dont_write_bytecode=True
from q import *
def latest(): return [s["latest_job"]["job_id"] for s in node()["sites"] if s["enabled"]]
base=["program","submit","--operations","erase,program,verify","--bundle",bundle("D",0),"--quiet"]
b0=latest()
big=E+"/p1/too-large.bin"; open(big,"wb").write(b"\x5a"*70000)  # Flash of the IC: 65536 bytes
rc,o,e=cli("p1/refuse-too-large",["program","submit","--operations","erase,program,verify","--image",big,"--quiet","--target","z2:1,2","--icpn","STM32F103C8T6","--journal",E+"/p1/refuse-too-large-journal.json"]); print("refuse too-large exit",rc,str(o)[:200],e.strip()[:200],flush=True)
for n,a in (("wrong-icpn",["--target","z2:1","--icpn","STM32F103C8T9"]),("disabled-site",["--target","z2:3","--icpn","STM32F103C8T6"]),("unknown-ppu",["--target","z9:1","--icpn","STM32F103C8T6"]),("unknown-profile",["--target","z2:1","--icpn","STM32F103C8T6","--profile","nosuch:1"])):
    rc,o,e=cli("p1/refuse-"+n,base+a+["--journal",f"{E}/p1/refuse-{n}-journal.json"]); print("refuse",n,"exit",rc,(o.get("submission"),o.get("reason"),(o.get("batch") or {}).get("outcome")) if isinstance(o,dict) else (o+e)[:200],flush=True)
print("no Job made by refused calls:",latest()==b0,flush=True)
if latest()!=b0: sys.exit("STOP")
for n,(B,s) in enumerate([("D",[1]),("B",[2]),("D",[1]),("D",[1,2]),("B",[1,2]),("D",[1,2])],1):
    L=f"p1/local-{n}"; rc,o,e=submit(L,B,s)
    if not isinstance(o,dict) or not o.get("batch_id"): sys.exit(f"STOP {L} {rc} {o} {e}")
    ok=collect(L,o["batch_id"],B,s,rc=rc)
    r1,_,_=cli(L+"-receipt",["program","receipt","--batch-id",o["batch_id"]]); print("   program receipt exit",r1)
    if not ok or r1: sys.exit("STOP gate")
rc,o,e=submit("p1/local-6",D:="D",[1,2]) if False else cli("p1/same-journal-again",base+["--target","z2:1,2","--icpn","STM32F103C8T6","--journal",f"{E}/p1/local-6-journal.json"]); print("same journal again: exit",rc,e.strip()[:160])

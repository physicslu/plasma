"""short.py CASE : one case of the #1904 short test, then one ordinary Batch on both Sites, sent once.
normal | slow (Z2 clock set 52 min back) | fast (1 h ahead) | restart (Z2 restarted) | after-power (the Owner cut and restored the power).
The Z2 clock is measured over SSH before and after, independent of the product. Any deviation stops it."""
import json,os,subprocess,sys,time
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__))); import fi,manual,auto
C=sys.argv[1]; WANT={"normal":"SYNCED","slow":"CORRECTED","fast":"CORRECTED","restart":None,"after-power":None}[C]
D=f"{fi.X}/runs/time-{C}"; os.makedirs(D); fi.BUNDLE="B"; rec=dict(case=C,started_at=fi.now())
def offset():   # ms, best of five by round trip
    v=[]
    for _ in range(5):
        a=time.time(); z=float(fi.z2("date +%s.%N")); b=time.time(); v.append(((b-a)/2*1000,(z-(a+b)/2)*1000))
    u,o=min(v); return dict(offset_ms=round(o,1),uncertainty_ms=round(u,1))
def ready():
    n,same=fi.receipts(); h=fi.health(); s=fi.z2_state()
    if h or not same or n!=fi.keep() or not fi.rest(s): sys.exit(f"STOP not ready: {h} {same} {sorted(n^fi.keep())} {s}")
if C in("restart","after-power"):
    if C=="restart": ready(); fi.root("sync; systemctl reboot",20); time.sleep(25)
    t=time.time(); end=t+900
    while time.time()<end:
        s=manual.web(fi.G+"/api/node")
        if s and s["ppu"]["operation_state"]=="IDLE": break
        time.sleep(2)
    else: sys.exit("STOP the Z2 is not IDLE after 15 minutes")
    manual.say("Z2 is IDLE."); auto.connect(); new=fi.z2("cat /proc/sys/kernel/random/boot_id").strip(); k=manual.golden()
    if new==fi.BOOT or not k or k[0][1]!="base.bin": sys.exit(f"STOP {fi.BOOT} {new} {k}")
    rec.update(boot_before=fi.BOOT,boot_after=new); fi.BOOT=new; open(fi.X+"/boot-id.txt","w").write(new+"\n")
if C in("slow","fast"):
    ready(); fi.root(f"python3 -I -c 'import time; time.clock_settime_ns(time.CLOCK_REALTIME, time.time_ns()+({-3120 if C=='slow' else 3600})*10**9)'")
ready(); rec["before"]=offset(); manual.say("before",rec["before"])
f=fi.submit([1,2],D+"/batch"); rec["after"]=offset(); y=(f["batch"].get("time_sync") or {}).get("z2") or {}; rec["product"]=y; n,same=fi.receipts()
rec["ntp"]=fi.root("systemctl is-active chrony systemd-timesyncd; true").stdout.split(); moved=abs(rec["before"]["offset_ms"])>400
v={"both Sites PASS, proved, acknowledged":all(fi.good(f,u) for u in(1,2)),"each Job submitted once":all(r.get("job_submission_count")==1 for r in f["runs"]) and len(f["runs"])==2,
 "status":y.get("status")==(WANT or ("CORRECTED" if moved else "SYNCED")),"source is the Controller":y.get("source")=="controller","clock right afterwards (SSH)":abs(rec["after"]["offset_ms"])<=400+rec["after"]["uncertainty_ms"] and (not moved or abs(rec["after"]["offset_ms"])<=150+rec["after"]["uncertainty_ms"]),
 "product offset agrees with SSH":y.get("before_offset_ms") is not None and abs(y["before_offset_ms"]-rec["before"]["offset_ms"])<=y["uncertainty_ms"]+rec["before"]["uncertainty_ms"]+20,
 "no NTP client":rec["ntp"]==["inactive","inactive"],"Receipts unchanged":same and n==fi.keep(),"healthy, idle":not fi.health() and fi.rest(fi.z2_state())}
rec.update(checks=v,finished_at=fi.now()); fi.dump(rec,D+"/record.json"); manual.say(json.dumps(y)); manual.say("after",rec["after"],"OK" if all(v.values()) else "STOP "+str([k for k,x in v.items() if not x])); sys.exit(0 if all(v.values()) else 1)

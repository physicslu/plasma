"""manual.py ID : one restart or power-cut run (F10-F13). Run by the operator, in a terminal at the bench. One Batch at most, never sent again.
It tells when to act, reopens the SSH connection (asks for the password), and checks the result. It never acknowledges an UNKNOWN and never unlocks anything."""
import json,os,re,subprocess,sys,threading,time,unicodedata
sys.path.insert(0,os.path.dirname(os.path.abspath(__file__))); import fi
PLAN={f"F10-0{n}":("reboot_now",None) for n in(1,2,3)}; PLAN.update({f"F11-0{n}":("reboot_stage",s) for n,s in enumerate(("erase","program","verify"),1)})
PLAN.update({f"F12-0{n}":("power",s) for n,s in enumerate(("erase","program","verify"),1)}); PLAN.update({f"F13-0{n}":("fpga",d) for n,d in enumerate((0,7,11),1)})   # F13: seconds after the load was sent
PLAN["F12-02"]=("power","erase")   # F12-01 aimed at erase and hit program: the two are exchanged
# Event and delay (s) of the signal. Measured in F12-01: the power is gone 2.0 to 2.9 s after the signal; erase lasts 1.45 s, program 1.9 to 2.0 s.
CUE={"erase":(("attempt_started",None),2.3),"program":(("stage_started","erase"),0),"verify":(("stage_started","program"),.2)}
SOCK=fi.SSH[2]; say=lambda *a:print(time.strftime("%H:%M:%S"),*a,flush=True)
def ask(t):
    if unicodedata.normalize("NFKC",input(t+"  [type ok] ")).strip().lower()!="ok": sys.exit("Ended by the operator. Nothing was done.")
def cue(t): print("\a\n"+"#"*60+"\n###   "+t+"\n"+"#"*60,flush=True)
def connected(): return subprocess.run(["ssh","-S",SOCK,"-O","check","z2"],capture_output=True).returncode==0 and fi.z2("echo up",15).strip()=="up"
def connect():
    while True:
        try:
            if connected(): return
        except subprocess.TimeoutExpired: pass
        subprocess.run(["ssh","-S",SOCK,"-O","exit","z2"],capture_output=True)
        if os.path.exists(SOCK): os.unlink(SOCK)
        say("Opening the SSH connection to the Z2: enter the password."); subprocess.run(["ssh","-M","-S",SOCK,"-o","ControlPersist=14h","-o","ConnectTimeout=10","-fN","z2"]); time.sleep(2)
def web(u,t=4):
    try: return fi.web(u,t)
    except Exception: return None
def kernel(): return [(float(m[1]),m[2]) for m in re.finditer(r"^\[ *([\d.]+)\].*fpga_manager fpga0: writing (\S+)",fi.z2("journalctl -k -b --no-pager -o short-monotonic"),re.M)]
WATCH=r"""
import json,time
A,C,F="/var/lib/plasma-bootstrap/deployment-api.json","/var/lib/plasma-bootstrap/deployment.json","/sys/class/fpga_manager/fpga0/state"
def rd(p):
    try: d=json.load(open(p)); return [d.get("kind"),d.get("state"),d.get("transaction_id"),d.get("plan_transaction_id")]
    except Exception: return None
last={"api":rd(A)}; print(json.dumps(dict(ev="READY",t=time.time(),api=last["api"])),flush=True); end=time.time()+900
while time.time()<end:
    for k,v in(("api",rd(A)),("coordinator",rd(C)),("fpga",open(F).read().strip())):
        if v is not None and last.get(k)!=v: last[k]=v; print(json.dumps(dict(ev=k,t=time.time(),v=v)),flush=True)
    time.sleep(.1)
"""
def watch_switch(D):
    """Read-only: the PPU's own record of the FPGA switch, live. The Manager publishes its steps only after the end."""
    p=subprocess.Popen(["bash",fi.H+"/z2root.sh"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True); p.stdin.write("exec python3 -I -B -u - <<'PYEND'\n"+WATCH+"\nPYEND\n"); p.stdin.close(); seen=[]
    def read():
        with open(D+"/switch.jsonl","w") as f:
            for l in p.stdout:
                f.write(l); f.flush()
                if l[0]=="{": seen.append((time.time(),json.loads(l)))
    threading.Thread(target=read,daemon=True).start(); return seen
def switch_sent(seen):
    """Time at which the load itself (not its plan) was first seen, or None."""
    return next((w for w,x in seen if x["ev"]=="api" and x["v"][0]=="fpga-resolve" and x["v"][3] and x["v"][1]!="succeeded"),None)
def golden(limit=240):
    """The board loads its Golden image by itself about 130-170 s after the start, later than IDLE. Wait for the first FPGA load of this boot, whatever it is."""
    end=time.time()+limit; k=kernel()
    if not k: say("Waiting for the first FPGA load of this boot (up to 4 minutes).")
    while not k and time.time()<end: time.sleep(3); k=kernel()
    return k
def main(n):
    kind,arg=PLAN[n]; D=f"{fi.X}/runs/{n}"
    if os.path.exists(D): sys.exit(D+" exists: this run was already made.")
    connect(); bad=fi.health(); st=fi.z2_state(); names,same=fi.receipts()
    if bad or not fi.rest(st) or not same or names!=fi.keep(): sys.exit(f"Not ready: {bad} {st['op']} {st['res']} {st['sealed']} old Receipts same={same} unexpected={sorted(names^fi.keep())}")
    print({"reboot_now":"Restart while idle. The script restarts the Z2.","reboot_stage":f"Restart during {arg}. The script restarts the Z2.","power":f"Power cut, aimed at {arg}. YOU cut the supply of the Z2 (USB) and of both DUTs together at the signal.","fpga":f"Power cut during the FPGA load, {arg} s after it was sent. YOU cut the supply of the Z2 (USB) and of both DUTs together at the signal."}[kind])
    print("SAFE_OFF does not mean that the DUT has no power. Do not touch DUT or wires during the run."); ask("Hand at the switch, instruments recording?" if kind in("power","fpga") else "Ready?")
    os.makedirs(D); rec=dict(id=n,kind=kind,aim=arg,started_at=fi.now(),boot_before=fi.BOOT); old=fi.BOOT; ev=[]; out={}
    code=open(fi.H+"/z2_inject.py").read(); ik=kind if kind.startswith("reboot") else "none"
    p=subprocess.Popen(["bash",fi.H+"/z2root.sh"],stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True); p.stdin.write("mkdir -p /run/plasma-fi; rm -f /run/plasma-fi/stop; exec python3 -I -B -u - %s 1 %s 0 900 <<'PYEND'\n%s\nPYEND\n"%(ik,arg if kind=="reboot_stage" else "-",code)); p.stdin.close()
    def read():
        with open(D+"/events.jsonl","w") as f:
            for l in p.stdout:
                f.write(l); f.flush()
                if l[0]=="{": ev.append((time.time(),json.loads(l)))
    threading.Thread(target=read,daemon=True).start(); end=time.time()+20
    while not any(x["ev"]=="READY" for _,x in ev):
        if time.time()>end: sys.exit("The watcher on the Z2 did not start.")
        time.sleep(.1)
    sw=watch_switch(D) if kind=="fpga" else []; end=time.time()+20
    while kind=="fpga" and not sw:
        if time.time()>end: sys.exit("The switch watcher on the Z2 did not start. Nothing was sent.")
        time.sleep(.1)
    probe=fi.Probe(D+"/status.jsonl"); probe.start(); fi.BUNDLE="A" if kind=="fpga" else "B"
    def go():
        try: out["r"]=fi.submit([1,2],D+"/fault")
        except Exception as e: out["error"]=repr(e)
    t=threading.Thread(target=go)
    if kind!="reboot_now": t.start(); say("Batch sent.")
    cued=None; down=None; end=time.time()+240
    while down is None:
        if time.time()>end: rec["note"]="contact with the PPU was never lost"; break
        if kind=="power" and not cued and any(x["ev"]=="ppu_event" and (x["event"],x["stage"])==CUE[arg][0] and time.time()-w>=CUE[arg][1] for w,x in ev): cued=time.time(); cue("CUT THE POWER NOW")
        if kind=="fpga" and not cued:
            w=switch_sent(sw)
            if w and time.time()-w>=arg: cued=time.time(); rec["switch_seen_at"]=w; cue("CUT THE POWER NOW")
        if len(probe.n)>3 and all(not x[1] for x in probe.n[-3:]): down=probe.n[-3][0]
        time.sleep(.05)
    rec.update(cue_at=cued,contact_lost_at=down); say("Contact lost." if down else "The PPU never went away.")
    if kind in("power","fpga"): cue("Wait 10 seconds, then switch the power ON (Z2 and DUTs together)")
    say("Waiting for the PPU (about 3 minutes).."); lim=time.time()+900; first=idle=None
    while time.time()<lim:
        s=web(fi.G+"/api/node")
        if s and down:
            first=first or time.time()
            if s["ppu"]["operation_state"]=="IDLE": idle=time.time(); break
        time.sleep(1)
    rec.update(answers_after_s=first and round(first-down,1),idle_after_s=idle and round(idle-down,1)); connect(); probe.go=False
    boot=fi.z2("cat /proc/sys/kernel/random/boot_id").strip(); up=float(fi.z2("cat /proc/uptime").split()[0]); idle_uptime=idle and up-(time.time()-idle); k=golden(); rec.update(boot_after=boot,fpga_loads=k,idle_at_uptime_s=idle_uptime and round(idle_uptime,1),z2_minus_controller_s=round(float(fi.z2("date +%s.%N"))-time.time(),1))
    v={}; v["the PPU really restarted"]=boot!=old; v["IDLE again without a person"]=idle is not None
    v["Golden was the first FPGA load"]=bool(k) and k[0][1]=="base.bin"
    if boot!=old: fi.BOOT=boot; open(fi.X+"/boot-id.txt","w").write(boot+"\n")
    if kind!="reboot_now":
        say("Waiting for the Manager to end the Batch (up to 5 minutes)."); t.join(1100); r=out.get("r") or {"batch":None,"runs":[],"submission":{}}
        if "error" in out: rec["submit_error"]=out["error"]
        o={u:fi.unit(r,u).get("outcome") for u in(1,2)}; mj=[(fi.runof(r,u).get("job") or {}).get("job_id") for u in(1,2)]; rc={u:fi.runof(r,u).get("receipt") or {} for u in(1,2)}
        seen=[x for _,x in ev if x["ev"]=="ppu_event"]; ended={x["job"] for x in seen if x["event"] not in("job_started","attempt_started","stage_started","stage_completed")}
        rec.update(outcomes=o,reasons={u:fi.unit(r,u).get("reason") for u in(1,2)},batch_reason=(r["batch"] or {}).get("reason"),jobs=mj,safe_off={u:rc[u].get("safe_off_state") for u in(1,2)},evidence_ack={u:rc[u].get("evidence_ack") for u in(1,2)},last_stage={x["job"]:x["stage"] for x in seen if x["event"]=="stage_started"})
        rec["hit"]=bool(down) and (kind=="fpga" and not seen and bool(cued) and not any(x["ev"]=="api" and x["v"][1] in("succeeded","failed") and x["v"][3] for _,x in sw) or kind!="fpga" and bool(seen) and len(ended)<2)
        v["one Batch POST, each Run submitted at most once"]=r["submission"].get("batch_post_count") in(0,1,None) and all(x.get("job_submission_count") in(0,1) for x in r["runs"])
        v["no false PASS"]=all(fi.good(r,u) and (fi.runof(r,u).get("job") or {}).get("job_id") in ended for u in(1,2) if o[u]=="PASS")
        v["the Batch has an end"]=bool(r["batch"] and r["batch"].get("outcome"))
        unk=[x for x in r["runs"] if x["outcome"]=="OUTCOME_UNKNOWN"]
    else: rec["hit"]=bool(down); mj=[]; unk=[]
    names,same=fi.receipts(); new=names-fi.keep(); uj={(x.get("job") or {}).get("job_id") for x in unk}; rec["new_open_receipts"]=sorted(new); v["old Receipts unchanged"]=same and fi.keep()<=names; v["new open Receipts only of UNKNOWN results"]=new<=uj
    h=fi.health(); rec["health"]=h; v["PPU healthy (ext4, seals, processes)"]=not h; rec["verdict"]=v; fi.dump(rec,D+"/record.json")
    if h or not all(v[x] for x in("old Receipts unchanged","Golden was the first FPGA load","IDLE again without a person")) or not v.get("no false PASS",True): sys.exit("STOP. Nothing more was sent. "+json.dumps({a:b for a,b in v.items() if not b}))
    with open(fi.X+"/receipts-keep.txt","a") as f: f.writelines(x+"\n" for x in sorted(new&uj))
    for x in unk:
        print(f"\nSite {x['site_id']}: result UNKNOWN. Look at the DUT, then run in another terminal:\n  python3 {fi.H}/ack.py {x['run_id']}")
    while any(not fi.get(f"/api/registry/z2/bootstrap/programming/runs/{x['run_id']}")["run"]["acknowledged"] for x in unk): time.sleep(2)
    say("Ordinary Batch on both Sites."); fi.BUNDLE="B"; f=fi.submit([1,2],D+"/next"); v["next ordinary Batch PASS"]=all(fi.good(f,u) for u in(1,2)); rec["fpga_loads_after"]=kernel(); rec["switch_records"]=[x for _,x in sw]; v["no Site image before Golden"]=rec["fpga_loads_after"][0][1]=="base.bin"
    subprocess.run(["rsync","-a",fi.ST+"/production-log",fi.ST+"/production-history",fi.X+"/keep/"],check=True); rec["ok"]=all(v.values()); rec["finished_at"]=fi.now(); fi.dump(rec,D+"/record.json")
    say(n,"OK" if rec["ok"] and rec["hit"] else "NOT HIT (does not count)" if not rec["hit"] else "UNEXPECTED",rec.get("outcomes",""),"IDLE after",rec["idle_after_s"],"s",[a for a,b in v.items() if not b] or "")
if __name__=="__main__":
    if len(sys.argv)!=2 or sys.argv[1] not in PLAN: sys.exit("usage: manual.py "+" | ".join(PLAN))
    if not sys.stdin.isatty(): sys.exit("A person has to run this in a terminal at the bench.")
    os.makedirs(fi.X+"/keep",exist_ok=True); os.chmod(fi.X+"/keep",0o700); main(sys.argv[1])

"""Stage release gate, read-only. usage: gate.py STAGE_DIR EXPECTED_BATCHES SITES(1|1,2) ORDER PREVIOUS ; exit 0 only when every line is True"""
import csv,glob,json,statistics as S,sys,os,re
from datetime import datetime as T
O,N,SITES,order,prev=sys.argv[1],int(sys.argv[2]),[int(x) for x in sys.argv[3].split(",")],sys.argv[4],sys.argv[5]
from collections import Counter
g=[json.load(open(p)) for p in sorted(glob.glob(O+"/*-gate.json"))]; r=[json.load(open(p)) for p in sorted(glob.glob(O+"/*-result.json"))]
rec=[(x or {}).get("receipt") or {} for b in r for x in b["runs"]]; runs=[x or {} for b in r for x in b["runs"]]; c={}
c["all gates pass (%d)"%len(g)]=len(g)==N and all(all(x.values()) for x in g)
c["one result per Batch, all PASS"]=len(r)==N and all(b["batch"]["outcome"]=="PASS" for b in r)
c["expected Jobs, all distinct"]=len(rec)==N*len(SITES)==len({x.get("job_id") for x in rec})
c["each Job submitted once"]=all(x.get("job_submission_count")==1 for x in runs) and all(len(u["attempts"])==1 for b in r for u in b["batch"]["units"])
c["SAFE_OFF verified for every Job"]=all(x.get("safe_off") is True and x.get("safe_off_state")=="VERIFIED" for x in rec)
c["Reservations released"]=all((b["batch"].get("resource_release") or {}).get("z2",{}).get("result")=="RELEASED" for b in r)
FP={"A":1,"C":1,"B":2,"D":2}; exp=0; p=prev
for b in order[:len(r)]: exp+=FP[b]!=FP[p]; p=b
loads=sum(1 for b in r for s in ((b["batch"].get("resource_activation") or {}).get("z2") or {}).get("steps") or [] if s["step"]=="FPGA_SWITCH_SUBMIT")
c["FPGA loads %d == expected %d"%(loads,exp)]=loads==exp
w=[l for l in open(O+"/z2-watch.txt")]; st=[json.loads(l.split("STATE ",1)[1]) for l in w if " STATE " in l]
c["PPU states only IDLE/DEPLOYMENT/BOOTING: "+",".join(sorted({x[0] for x in st}))]={x[0] for x in st}<={"IDLE","DEPLOYMENT","BOOTING","PROGRAMMING"}
c["ext4 errors 0"]={x[2] for x in st}=={"0"}
new={l.split(" + ")[1].strip() for l in w if " + " in l}; gone={l.split(" - ")[1].strip() for l in w if " - " in l}; left={x for x in new-gone if not x.startswith(".diag-")}   # .diag- = acknowledged failures kept for diagnosis
OLD=set(open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),"receipts-keep.txt")).read().split())   # present before this run
c["Receipts: %d ended, left exactly those of before"%len(gone)]=left==OLD
rows=[l.strip().split(",") for l in open(O+"/z2-samples.csv") if l.startswith("S,")]; ev=dict((a.split()[1],T.fromisoformat(a.split(" ",1)[0].replace("Z","+00:00")).timestamp()) for a in open(O+"/events.txt") if a[:2]=="20")
off=float(next(l for l in open(O+"/events.txt") if l.startswith("z2_minus")).split()[1])
c["OOM 0"]=len({x[-1] for x in rows})==1; c["Z2 sampler ran to the end"]="z2-sampler-alive" in ev
a,b=ev["run-begin"]+off,ev["run-end"]+off; run=[x for x in rows if a<=float(x[1])<=b]; q=len(run)//4; k=lambda i,seg:S.median(int(x[i])/1024 for x in seg)
av=[k(4,run[i*q:(i+1)*q]) for i in range(4)]; sl=[k(9,run[i*q:(i+1)*q]) for i in range(4)]; an=[k(10,run[i*q:(i+1)*q]) for i in range(4)]; cp=[S.mean(float(x[2]) for x in run[i*q:(i+1)*q]) for i in range(4)]; sw=[(int(x[11])-int(x[12]))/1024 for x in (run[0],run[q],run[2*q],run[3*q],run[-1])]
print("quarters: available MB",[round(x) for x in av],"unreclaimable slab MB",[round(x,1) for x in sl],"anon MB",[round(x) for x in an],"CPU %",[round(x,1) for x in cp],"swap used MB",[round(x,1) for x in sw],"min available MB",round(min(int(x[4]) for x in run)/1024))
P={}
for l in open(O+"/z2-samples.csv"):
    if l.startswith("P,"):
        x=l.strip().split(","); t=float(x[1])
        if a<=t<=b: P.setdefault(x[2],[]).append((t,x[3],float(x[4]),int(x[5])/1024))
for n,v in P.items():
    if n in("sampler","openocd"): continue
    h=len(v)//4; print("  %-11s RSS MB by quarter"%n,[round(S.median(y[3] for y in v[i*h:(i+1)*h]),1) for i in range(4)],"pids",len({y[1] for y in v})); c["%s not restarted"%n]=len({y[1] for y in v})==1
c["min available RAM > 100 MB"]=min(int(x[4]) for x in run)/1024>100
d=list(csv.DictReader(open(O+"/batches.csv")));
for e in("switch","reuse","same-bundle"):
    v=[float(x["batch_s"]) for x in d if x["expected"]==e]; h=len(v)//2; print("  %-11s first half %.2f s, second half %.2f s"%(e,S.mean(v[:h] or [0]),S.mean(v[h:] or [0])))
for n,v in c.items(): print("OK  " if v else "FAIL",n)
sys.exit(0 if all(c.values()) else 1)

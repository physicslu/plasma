"""resources.py : RESOURCE-METRICS.csv from samplers/: both ends, per phase."""
import csv,glob,json,os,statistics as S
X=os.path.dirname(os.path.dirname(os.path.abspath(__file__))); from datetime import datetime as T
ts=lambda h,m,d=28:T(2026,12,d,h,m).timestamp(); PH=[("faults",ts(23,24,27),ts(1,5)),("idle night",ts(1,10),ts(7,58)),("rotation and F08 Site 2",ts(8,0),ts(8,5))]; out=[]
z=[l.split(",") for l in open(X+"/samplers/z2-samples.csv")]; off=json.load(open(X+"/runs/P-01/record.json"))["z2_minus_controller_s"]
sy=[(float(a[1])-off,float(a[2]),int(a[4])/1024,int(a[13]),int(a[14]),int(a[15])) for a in z if a[0]=="S" and len(a)>15]; pr=[(float(a[1])-off,a[2],a[3],int(a[5])/1024) for a in z if a[0]=="P"]; dk=[(float(a[1])-off,int(a[4])) for a in z if a[0]=="D" and len(a)>4]
mg=[(float(r["wall_s"]),r["name"],r["pid"],int(r["rss_kb"])/1024) for r in csv.DictReader(open(X+"/samplers/controller-process.csv")) if r["rss_kb"].isdigit()]
def add(p,e,m,v): out.append((p,e,m,v))
for n,a,b in PH:
    q=[x for x in sy if a<=x[0]<b]
    if q:
        add(n,"z2","samples",len(q)); add(n,"z2","cpu_pct_mean",round(S.mean(x[1] for x in q),1)); add(n,"z2","mem_available_min_mib",round(min(x[2] for x in q),1)); add(n,"z2","mem_available_first_mib",round(S.median(x[2] for x in q[:60]),1)); add(n,"z2","mem_available_last_mib",round(S.median(x[2] for x in q[-60:]),1)); add(n,"z2","swapped_out_pages",q[-1][4]-q[0][4]); add(n,"z2","oom_kill",q[-1][5])
        w=[x for x in dk if a<=x[0]<b]; add(n,"z2","sd_written_mib_per_h",round((w[-1][1]-w[0][1])*512/2**20/((w[-1][0]-w[0][0])/3600),1))
    for e,P in(("z2",pr),("controller",mg)):
        for k in sorted({(x[1],x[2]) for x in P if a<=x[0]<b and x[1] not in("openocd","sampler")}):
            v=[x[3] for x in P if a<=x[0]<b and (x[1],x[2])==k]
            if len(v)>30: add(n,e,f"{k[0]}_rss_mib pid {k[1]} first/last/max",f"{S.median(v[:5]):.1f}/{S.median(v[-5:]):.1f}/{max(v):.1f}")
csv.writer(open(X+"/RESOURCE-METRICS.csv","w",newline="")).writerows([("phase","end","metric","value"),*out]); [print(*o,sep=" | ") for o in out]

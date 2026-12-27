"""make_statistics.py RAW BASE_520 L3 OUT.md [--check] : (h/compare520.py of the run, reading unpacked archives; --check compares with OUT.md instead of writing it).
RAW, BASE_520 and L3 are the unpacked raw-evidence.tar.xz of this folder, of #1929 and of #1953.
 equal Batches only (same order, same Sites), from recorded files. NEW against #1929 (S1,S2,S3) and #1953 (R1 = S1, R2 = first 80 of S3).
Nearest-rank percentiles. Slope = least squares per 100 Batches over the whole stage. LIMIT: use only the first N Batches of S3 (rehearsal)."""
import csv,glob,io,math,os,re,sys,tarfile
N,B,L,OUT=sys.argv[1:5]; CHECK="--check" in sys.argv; LIM=10**9
rows=lambda p:list(csv.DictReader(open(p))); q=lambda v,p:sorted(v)[max(0,math.ceil(p*len(v))-1)]
def wlog(text):
    o={}
    for l in text.splitlines():
        m=re.search(r"'write_state_ms': ([\d.]+)",l); j=re.search(r"job-\d{8}-\d{6}-[0-9a-f]{8}",l)
        if m and j: o[j.group(0)]=float(m.group(1))
    return o
def tgz(p):
    if not os.path.exists(p): return "".join(open(f,errors="replace").read() for f in sorted(glob.glob(p[:-4]+"/**/*.log",recursive=True)))   # the archive holds it unpacked
    t=tarfile.open(p); return "".join(t.extractfile(m).read().decode(errors="replace") for m in t if m.isfile())
from datetime import datetime as T
ts=lambda s:T.fromisoformat(s).timestamp()
def load(d,log,lim=10**9):
    P={r["batch"]:r for r in rows(d+"/per-batch-resources.csv")}; W=wlog(log); J=rows(d+"/jobs.csv"); A=[(float(r["wall"]),float(r["ms"]),r["http"]) for r in rows(d+"/extra-node-latency.csv")]; o=[]; lp=None
    for r in rows(d+"/batches.csv"):
        n=int(r["batch"])
        if n>lim: break
        p=P.get(r["batch"],{}); a,b=ts(r["started_at"]),ts(r["finished_at"]); g=lambda k:[float(y) for y in str(p.get(k,"")).split("/") if y]
        js=[j for j in J if j["batch"]==r["batch"]]; pb=float(r["prodlog_bytes"] or 0); hb=float(r.get("prodlog_history_bytes") or 0)
        x=dict(n=n,bundle=r["bundle"],kind=r["expected"],ok=r["outcome"]=="PASS",reused=r.get("reused"),batch_s=[float(r["batch_s"])],upload_s=g("upload_s"),fpga_load_s=g("fpga_load_s"),
          job1=[float(j["elapsed_ms"]) for j in js if j["site"]=="1" and j["elapsed_ms"]],job2=[float(j["elapsed_ms"]) for j in js if j["site"]=="2" and j["elapsed_ms"]],write_state=[W[j["job_id"]] for j in js if j["job_id"] in W],status=[v[1] for v in A if a<=v[0]<=b and v[2]=="200"],status_bad=sum(1 for v in A if a<=v[0]<=b and v[2]!="200"),
          log_kib=[(pb-lp[0])/1024] if lp and pb>=lp[0] else [],hist_kib=[(hb-lp[1])/1024] if lp and hb and hb>=lp[1] else [])
        for k in("sd_writes","sd_write_mib","sd_ms_per_write","sd_reads","sd_read_mib","sd_ms_per_read","z2_cpu_avg_pct","z2_ram_avg_mib","z2_ram_available_min_mib","z2_runtime_rss_mib","controller_cpu_avg_pct","controller_ram_avg_mib","controller_manager_rss_mib"): x[k]=g(k)
        lp=(pb,hb); o.append(x)
    return o
M=[("batch_s","Total Batch Time (s)",2),("job1","Job, Site 1 (ms)",0),("job2","Job, Site 2 (ms)",0),("upload_s","Bundle upload step (s)",2),("fpga_load_s","FPGA load (s)",2),("status","STATUS during Batches (ms)",1),("sd_writes","SD write I/Os per Batch",0),("sd_write_mib","SD written per Batch (MiB)",2),("sd_ms_per_write","SD time per write (ms)",1),("sd_reads","SD read I/Os per Batch",0),("sd_read_mib","SD read per Batch (MiB)",2),("sd_ms_per_read","SD time per read (ms)",1),("write_state","Job state write (ms)",1),("z2_cpu_avg_pct","Z2 CPU (%)",1),("z2_ram_avg_mib","Z2 RAM used (MiB)",1),("z2_ram_available_min_mib","Z2 RAM available, minimum (MiB)",0),("z2_runtime_rss_mib","Runtime RSS (MiB)",1),("controller_cpu_avg_pct","Controller CPU (%)",2),("controller_ram_avg_mib","Controller RAM, whole host (MiB)",0),("controller_manager_rss_mib","Manager RSS (MiB)",1),("log_kib","Production Log per Batch (KiB)",1),("hist_kib","Permanent record per Batch (KiB)",1)]
def slope(R,k):
    v=[(r["n"],y) for r in R for y in r[k]]
    if len(v)<10: return None
    a,b=(sum(x[i] for x in v)/len(v) for i in(0,1)); d=sum((x[0]-a)**2 for x in v); return 100*sum((x[0]-a)*(x[1]-b) for x in v)/d
f=lambda R,k:[y for r in R for y in r[k]]; out=["# Comparison of equal Batches",""]
rd=lambda p:open(p,errors="replace").read() if os.path.exists(p) else ""
l3log=rd(L+"/z2-server.log")
for s,name,l in(("S1","Stage 1: Site 1, 20 Batches","R1"),("S2","Stage 2: Site 1, 100 Batches",None),("S3","Stage 3: Sites 1 and 2","R2")):
    lim=LIM if s=="S3" else 10**9; new=load(f"{N}/{s}",rd(f"{N}/{s}/z2-server.log"),lim); base=load(f"{B}/{s}",tgz(f"{B}/{s}/z2-log.tgz"),len(new))
    cmp_=[("#1929",base,new)]
    if l: x=load(f"{L}/{l}",l3log,len(new)); cmp_.append(("#1953",x,new[:len(x)]))
    for tag,o,w in cmp_:
        assert [r["bundle"] for r in o]==[r["bundle"] for r in w],(s,tag); out+=[f"## {name}: {len(w)} Batches against {tag}","","| Measure | n | "+tag+" mean | New mean | Change | New P50 | P95 | P99 | Min | Max | "+tag+" P95 | "+tag+" max |","|---|"+"---|"*11]
        for k,t,d in M:
            a,b=f(o,k),f(w,k)
            if not b: continue
            g=lambda x:f"{x:,.{d}f}"; ma=sum(a)/len(a) if a else None; mb=sum(b)/len(b)
            out.append(f"| {t} | {len(b)} | {g(ma) if a else 'BASELINE UNAVAILABLE'} | {g(mb)} | {f'{100*(mb/ma-1):+.1f}%' if a and ma else '-'} | {g(q(b,.5))} | {g(q(b,.95))} | {g(q(b,.99))} | {g(min(b))} | {g(max(b))} | {g(q(a,.95)) if a else '-'} | {g(max(a)) if a else '-'} |")
        out+=["","| Batch type | n | "+tag+" mean (s) | New mean (s) | Change |","|---|---|---|---|---|"]
        for e in("same-bundle","reuse","switch"):
            a,b=(f([r for r in R if r["kind"]==e],"batch_s") for R in(o,w)); out.append(f"| {e} | {len(b)} | {sum(a)/len(a):.2f} | {sum(b)/len(b):.2f} | {100*(sum(b)/len(b)/(sum(a)/len(a))-1):+.1f}% |")
        out+=["",f"Uploads: new {sum(r['reused']=='False' for r in w if r['upload_s'])} full, {sum(r['reused']=='True' for r in w if r['upload_s'])} reused; {tag} {sum(r['reused']!='True' for r in o if r['upload_s'])} full, {sum(r['reused']=='True' for r in o if r['upload_s'])} reused. FPGA loads: new {len(f(w,'fpga_load_s'))}, {tag} {len(f(o,'fpga_load_s'))}. STATUS failures during Batches: new {sum(r['status_bad'] for r in w)}, {tag} {sum(r['status_bad'] for r in o)}.",""]
    out+=["Growth in this stage, per 100 Batches (least squares); quarter means","","| Measure | #1929 | New | New, by quarter |","|---|---|---|---|"]
    for k,t,_ in M:
        if k in("z2_ram_avg_mib","z2_runtime_rss_mib","controller_manager_rss_mib","controller_ram_avg_mib","batch_s","status"):
            a,b=slope(base,k),slope(new,k); h=max(1,len(new)//4); Q=[f(new[i*h:(i+1)*h if i<3 else None],k) for i in range(4)]; out.append(f"| {t} | {a:+.2f} | {b:+.2f} | {', '.join(f'{sum(v)/len(v):.1f}' for v in Q if v)} |")
    out.append("")
text="\n".join(out)+"\n"
if CHECK: same=open(OUT).read()==text; print("STATISTICS EQUAL" if same else "STATISTICS DIFFER"); sys.exit(not same)
open(OUT,"w").write(text)

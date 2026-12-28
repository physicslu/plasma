"""timesync.py STAGE_DIR : per Batch the product's time sync result -> STAGE_DIR/time-sync.csv, and a summary. Read only."""
import collections,csv,glob,json,os,statistics as S,sys
O=sys.argv[1]; rows=[]
for p in sorted(glob.glob(O+"/*-result.json")):
    b=json.load(open(p)); b=b["batch"] or {}; y=(b.get("time_sync") or {}).get("z2") or {}
    rows.append([os.path.basename(p).split("-result")[0],b.get("outcome"),y.get("status","MISSING"),y.get("before_offset_ms"),y.get("after_offset_ms"),y.get("uncertainty_ms"),y.get("elapsed_ms"),y.get("adjustment_performed"),bool(y.get("reused")),y.get("warning_code"),y.get("observed_at_utc")])
w=csv.writer(open(O+"/time-sync.csv","w")); w.writerow("batch outcome status before_offset_ms after_offset_ms uncertainty_ms elapsed_ms adjusted reused warning observed_at_utc".split()); w.writerows(rows)
q=lambda i:sorted(r[i] for r in rows if r[i] is not None)
def show(n,v): print(f"{n}: n {len(v)} min {v[0]} median {round(S.median(v),1)} P95 {v[max(0,-(-95*len(v)//100)-1)]} max {v[-1]}") if v else print(n,"none")
print(len(rows),"Batches",dict(collections.Counter(r[2] for r in rows)),"not SYNCED/CORRECTED:",[r[0] for r in rows if r[2] not in("SYNCED","CORRECTED")])
for n,i in(("before ms",3),("after ms",4),("uncertainty ms",5),("elapsed ms",6)): show(n,q(i))

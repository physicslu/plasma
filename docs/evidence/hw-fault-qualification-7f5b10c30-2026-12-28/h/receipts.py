"""receipts.py : PPU Receipts left by each scenario and the time a Job admission spends looking at them. Reads only; writes RECEIPTS.csv."""
import csv,glob,json,os,re
X=os.path.dirname(os.path.dirname(os.path.abspath(__file__))); out=[]; left=9   # 9 were there before this run (preflight/)
for p in sorted(glob.glob(X+"/runs/*/record.json"),key=lambda p:json.load(open(p))["started_at"]):
    d=os.path.dirname(p); r=json.load(open(p)); f=json.load(open(d+"/fault-result.json"))
    new=[(x.get("job") or {}).get("job_id") for x in f["runs"] if (x.get("job") or {}).get("job_id") and (x.get("receipt") or {}).get("evidence_ack")!="ACKNOWLEDGED"]
    ms=[float(v) for v in re.findall(r"'receipts_ms': ([\d.]+)",open(d+"/z2-server.log").read())]; out.append(dict(id=r["scenario"]["id"],started_at=r["started_at"],open_before=left,not_acknowledged=len(new),open_after=left+len(new),jobs=" ".join(new),receipts_ms=" ".join(map(str,ms)))); left+=len(new)
w=csv.DictWriter(open(X+"/RECEIPTS.csv","w",newline=""),out[0]); w.writeheader(); w.writerows(out); print("open Receipts expected now:",left); print([(o["id"],o["open_before"],o["receipts_ms"]) for o in out])

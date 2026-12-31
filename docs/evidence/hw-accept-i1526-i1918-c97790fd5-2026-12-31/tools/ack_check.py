import json,re,urllib.request,sys
sys.path.insert(0,"h"); from slow import BINFO
W={1:"b57401140e7b0fb0d98755ca84ceea61",2:"bf1be96d9f10b0799543daf552a2541d"}; fw=BINFO["B"][0][0]
b=json.load(urllib.request.urlopen("http://127.0.0.1:18280/api/programming/batches/6a19c5f2fec5828ff3a383123b6fdeb8",timeout=10)); json.dump(b,open("runs/renewcut-01/manager-before-ack.json","w"),indent=1)
P={}
for l in open("runs/renewcut-01/ppu-results.jsonl"): x=json.loads(l); P[x["job"]]=x["result"]
ok=True
for u in b["batch"]["units"]:
    a=u["attempts"][-1]; run=json.load(urllib.request.urlopen(f"http://127.0.0.1:18280/api/registry/z2/bootstrap/programming/runs/{a['run_id']}",timeout=10))["run"]
    j=(run.get("job") or {}).get("job_id") or run.get("job_id"); r=P[j]; s=json.dumps(r)
    c={"run id":a["run_id"]==W[u["site_id"]],"site":r.get("site_id")==u["site_id"]==run.get("site_id"),"unknown":u["outcome"]==run["outcome"]=="OUTCOME_UNKNOWN","not acknowledged":a.get("acknowledged") is not True,
       "PPU success":(r.get("state") or r.get("status"))=="success","readback":set(re.findall(r'"readback_sha256": "([0-9a-f]{64})"',s))=={fw},"safe off":set(re.findall(r'"safe_off[a-z_]*": ([a-z]+)',s))=={"true"},"sent once":run.get("job_submission_count")==1}
    print(u["site_id"],a["run_id"],j,c); ok&=all(c.values())
print("ALL OK" if ok else "MISMATCH"); sys.exit(not ok)

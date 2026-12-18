import json, os, resource, statistics, tempfile, time
from pathlib import Path
from unittest.mock import patch

from plasma_core.job_logging import OutputManager, atomic_write_json

for historical in (0, 192, 1536):
    with tempfile.TemporaryDirectory() as root:
        out = OutputManager(Path(root) / "receipts")
        for i in range(historical):
            key=f"baseline-{i:05}"
            d=out.job_directory(key)
            s={"job_id":key,"site_id":1,"operation":"programming","state":"success","job_binding":{"ppu_id":"mock-ppu"}}
            atomic_write_json(d/"job_state.json",{**s,"stage_events":[{"stage":"verify","trace":"x"*2600}]})
            atomic_write_json(d/"result.json",{**s,"details":{"note":"y"*1810}})
        start=time.perf_counter_ns()
        startup=out.maintain_receipts()
        startup_ms=(time.perf_counter_ns()-start)/1e6
        cap_reads=[]
        original=OutputManager.receipt_storage_bytes
        def count(manager):
            cap_reads.append(1)
            return original(manager)
        lat=[]
        with patch.object(OutputManager,"receipt_storage_bytes",count):
            for _ in range(128):
                t=time.perf_counter_ns()
                out.maintain_receipts(admission=True,required_bytes=2*1024*1024)
                lat.append((time.perf_counter_ns()-t)/1e6)
        lat.sort()
        print(json.dumps({"history":historical,"fixture":"unacked-only synthetic completed Programming receipts, no Job dispatched",
            "startup_ms":round(startup_ms,3),"p50_ms":round(statistics.median(lat),3),
            "p95_ms":round(lat[121],3),"p99_ms":round(lat[126],3),
            "n":len(lat),"storage_scans_per_admission":len(cap_reads)/len(lat),"counted_bytes":startup["storage_bytes"],
            "peak_rss_kib_process_running_high_water":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}),flush=True)

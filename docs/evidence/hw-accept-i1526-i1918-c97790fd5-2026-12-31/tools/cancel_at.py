"""cancel_at.py ENDPOINT SITE STAGE OUT.json [--unsigned] : waits for ONE new Job on SITE, and when STAGE begins sends ONE cancel, signed by the
Controller's own signer. Read-only until then. Nothing is ever sent twice. Run with the Controller's own Python (-I). The credential is never printed or kept."""
import json, os, sys, time
from datetime import datetime, timezone
from pathlib import Path
from plasma_manager.client import PPUHttpClient

endpoint, site, stage, out = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
MODE = "end" if stage == "end" else "twice" if "--twice" in sys.argv else "once"
rec = dict(site=site, stage=stage, mode=MODE, kind="after_end" if MODE == "end" else "cancel", cancel=None, observations=[])
now = lambda: datetime.now(timezone.utc).isoformat()
client = PPUHttpClient(endpoint, 10.0)
raw_relay, http = client._raw_relay, []


def timed(method, path, **kw):
    t = time.monotonic()
    try:
        reply = raw_relay(method, path, **kw); http.append((method, path, reply[0], round(time.monotonic() - t, 4))); return reply
    except Exception as exc:
        http.append((method, path, type(exc).__name__, round(time.monotonic() - t, 4))); raise


client._raw_relay = timed
if "--unsigned" not in sys.argv:   # the simulated PPU has no enrollment
    from plasma_manager.bootstrap import BootstrapCredentialStore
    from plasma_manager.verified_bootstrap import VerifiedManagerBootstrapCoordinator
    store = BootstrapCredentialStore(Path(os.path.expanduser("~/.local/state/plasma/local-control-station/bootstrap-credentials.json")))
    assert store.paired("z2"); client.write_signer = VerifiedManagerBootstrapCoordinator(None, store, 10.0).gateway_signer("z2")


def save(): Path(out).write_text(json.dumps(rec, indent=1) + "\n")


def look():
    status, _h, raw = raw_relay("GET", "/api/status", headers={"Accept": "application/json"}, body=None, timeout_s=10.0, max_response_bytes=4 << 20)
    assert status == 200, status
    d = json.loads(raw); return d, next(s for s in d["sites"] if s["site_id"] == site)


def note(what, j):
    line = dict(at=now(), what=what, state=j.get("state"), stage=j.get("stage"), stage_states=j.get("stage_states"))
    if not rec["observations"] or {k: v for k, v in rec["observations"][-1].items() if k != "at"} != {k: v for k, v in line.items() if k != "at"}:
        rec["observations"].append(line); print(json.dumps(line), flush=True)


d, s = look()
busy = [x["site_id"] for x in d["sites"] if x["current_job_id"]]
if busy or d["ppu"]["resource_reservation"]["state"] != "NONE" or d["ppu"]["execution"]["busy"]:
    rec["refused"] = "PPU not idle"; save(); sys.exit("PPU not idle: nothing sent")
known = {(x.get("latest_job") or {}).get("job_id") for x in d["sites"]} | {x["job_id"] for x in d["terminal_evidence"]}
rec["receipts_before"] = [x["job_id"] for x in d["terminal_evidence"]]
print("READY", flush=True); save(); end = time.monotonic() + 180; job = None
while time.monotonic() < end:
    d, s = look(); j = s.get("latest_job") or {}
    if j.get("job_id") and j["job_id"] not in known:
        if job is None: job = rec["job_id"] = j["job_id"]
        if j["job_id"] != job or sum(bool(x["current_job_id"]) for x in d["sites"]) > 1:
            rec["refused"] = "more than one new Job"; save(); sys.exit("more than one new Job: nothing sent")
        note("before", j)
        if MODE == "end":
            if j["state"] == "success": rec["state"] = "success"; break
            if j["state"] not in ("queued", "running"): rec["refused"] = "Job did not pass"; save(); sys.exit("Job did not pass: nothing sent")
            time.sleep(0.05); continue
        if j["state"] in ("success", "failed", "error", "cancelled", "timeout") or (j.get("stage_states") or {}).get(stage) == "completed":
            rec["refused"] = "stage already over"; save(); sys.exit("stage already over: nothing sent")
        if (j.get("stage_states") or {}).get(stage) == "started": break
    else: time.sleep(0.05)
else:
    rec["refused"] = "no Job"; save(); sys.exit("no new Job: nothing sent")
def send():
  c = dict(sent_at=now()); http.clear(); t = time.monotonic()
  try:
    status, _h, body = client.relay("POST", f"/api/jobs/{job}/cancel", headers={"Content-Type": "application/json", "Accept": "application/json"},
                                    body=b"{}", timeout_s=10.0, max_response_bytes=1 << 20)
    c.update(http=status, answer=json.loads(body)); c["accepted"] = c["answer"].get("accepted")
    if MODE == "end" and status == 404: c["accepted"] = False   # rule fixed before the run: the Controller already cleared the Receipt, the Job is unknown
  except Exception as exc:   # unknown: never sent again, only observed
    c.update(error=f"{type(exc).__name__}: {str(exc)[:200]}", accepted=None)
  c["total_s"] = round(time.monotonic() - t, 4); c["http_calls"] = list(http)
  c["response_s"] = next((x[3] for x in http if x[0] == "POST"), None); print(json.dumps(c), flush=True); return c


t = time.monotonic(); rec["cancel"] = {"sent_at": now()}; save(); rec["cancel"] = send(); save()
if MODE == "twice":   # the one planned second cancel; only after a clear first answer
    if rec["cancel"]["accepted"] is not True: rec["refused"] = "first cancel not accepted, no second one sent"
    else: time.sleep(0.2); rec["second_cancel"] = send()
    save()
while MODE != "end" and time.monotonic() - t < 60:
    d, s = look(); j = s.get("latest_job") or {}
    if j.get("job_id") == job:
        note("after", j)
        if j["state"] in ("success", "failed", "error", "cancelled", "timeout"):
            rec.update(state=j["state"], end_seen_s=round(time.monotonic() - t, 3), final=j); break
time.sleep(10); d, s = look(); rec["after_10s"] = dict(reservation=d["ppu"]["resource_reservation"], execution=d["ppu"]["execution"], current_job_id=s["current_job_id"],
                                                    receipts=[x["job_id"] for x in d["terminal_evidence"]]); save(); print("DONE", rec.get("state"), flush=True)

"""PAL-01 E0 offline analysis of one linux_e0.py run directory (read-only).

Source classes are frozen from source function names BEFORE the formal E0 runs:
  S1 Fleet observation        fleet:FleetAggregator._poll_one (no programming frame)
  S2 Initial Site gate        programming ... target_block + _site_block
  S3 Pre-submit gate          programming ... _readiness + _execute_run
  S4 Resource preparation     _batch_resource_identity / activate_batch_resource /
                              begin_batch_resource / end_batch_resource
  S5 Evidence ACK             _ack_terminal_evidence
  S6 Job poll fallback        _poll_job
  S7 Non-Manager              supervisor, Bootstrap role, harness probe
  U  Unidentified             no complete chain
Labels N / D0 / D50 / U are measurement labels only, never deletion advice.
"""
import bisect
import collections
import glob
import json
import statistics
import sys
from pathlib import Path

run = Path(sys.argv[1])
meta = json.loads((run / "meta.json").read_text())
rounds = json.loads((run / "rounds.json").read_text())
pids = meta.get("pids", {})
role_of = {v: k for k, v in pids.items()}

events, parse_errors, per_pid = [], collections.Counter(), collections.defaultdict(list)
for path in sorted(glob.glob(str(run / "trace" / "trace-*.jsonl"))):
    for line in open(path, encoding="utf-8"):
        try:
            e = json.loads(line)
        except ValueError:
            parse_errors[Path(path).name] += 1
            continue
        events.append(e); per_pid[e["pid"]].append(e)
events.sort(key=lambda e: e["mono_ns"])
by = collections.defaultdict(list)
for e in events:
    by[e["event"]].append(e)
out = {"run": str(run), "mode": meta["mode"], "kit_sha256": meta.get("kit_sha256"),
       "git_head": meta.get("git_head"), "rounds": [(r["round"], r.get("outcome"), r.get("units_pass"),
                                                    round(r["elapsed_s"], 3), r["failure"]) for r in rounds]}
r_begin = min(r["mono_begin_ns"] for r in rounds); r_end = max(r["mono_end_ns"] for r in rounds)
def in_rounds(t): return r_begin <= t <= r_end
def pct(xs, p):
    xs = sorted(xs); return xs[min(len(xs) - 1, int(p * len(xs)))] if xs else None
def ms(ns): return None if ns is None else round(ns / 1e6, 3)
def tup(t): return (tuple(t[0]), tuple(t[1]))

# ---------------------------------------------------------------- A completeness
comp = {}
for role in ("manager", "gateway", "runtime", "bootstrap", "supervisor"):
    pid = pids.get(role)
    evs = per_pid.get(pid, [])
    hb = [e["mono_ns"] for e in evs if e["event"] == "heartbeat" and in_rounds(e["mono_ns"])]
    gaps = [b - a for a, b in zip(hb, hb[1:])]
    first_round_hb = [e["mono_ns"] for e in evs if e["event"] == "heartbeat"]
    comp[role] = {
        "pid": pid, "events": len(evs), "trace_start": any(e["event"] == "trace_start" for e in evs),
        "last_event_after_last_round_s": round((max(e["mono_ns"] for e in evs) - r_end) / 1e9, 3) if evs else None,
        "max_heartbeat_gap_in_rounds_s": round(max(gaps) / 1e9, 3) if gaps else None,
        "heartbeats_in_rounds": len(hb),
        "drop_total_max": max([e.get("drop_total", 0) for e in evs if e["event"] in ("heartbeat", "trace_loss")] or [0]),
        "clean_exit_trace_loss": any(e["event"] == "trace_loss" for e in evs)}
hb_mismatch = collections.Counter()
for path in sorted(glob.glob(str(run / "trace" / "trace-*.jsonl"))):
    n = 0
    for line in open(path, encoding="utf-8"):
        try: e = json.loads(line)
        except ValueError: continue
        if e["event"] == "heartbeat":
            if e["count"] != n: hb_mismatch[Path(path).name] += 1
        else:
            n += 1
offsets = {role: statistics.median([e["wall_ns"] - e["mono_ns"] for e in per_pid[pid]]) for role, pid in pids.items() if per_pid.get(pid)}
base = min(offsets.values())
drift = {}
for role, pid in pids.items():
    d = [e["wall_ns"] - e["mono_ns"] for e in per_pid.get(pid, [])]
    if d: drift[role] = round((max(d) - min(d)) / 1e6, 3)
starts = {role: next((e["wall_ns"] - e["mono_ns"] for e in per_pid[pid] if e["event"] == "trace_start"), None)
          for role, pid in pids.items() if per_pid.get(pid)}
sv = [v for v in starts.values() if v is not None]
volume = sum(Path(f).stat().st_size for f in glob.glob(str(run / "trace" / "*")))
out["completeness"] = {"per_role": comp, "parse_errors": dict(parse_errors),
                       "heartbeat_count_mismatch": dict(hb_mismatch),
                       "wall_minus_mono_median_spread_ms": round((max(offsets.values()) - base) / 1e6, 3),
                       "wall_minus_mono_start_spread_ms": round((max(sv) - min(sv)) / 1e6, 3) if sv else None,
                       "wall_minus_mono_drift_ms": drift, "trace_bytes": volume}

# ---------------------------------------------------------------- B coverage 8/8
gw_pid, rt_pid, mg_pid = pids.get("gateway"), pids.get("runtime"), pids.get("manager")
listeners = collections.Counter(f"{e['listener'][0]}:{e['listener'][1]}" for e in by["gateway_accept"] if in_rounds(e["mono_ns"]))
rt_status_ppu = collections.Counter(e["tcp"][1][0] for e in by["runtime_status_begin"] if in_rounds(e["mono_ns"]))
mgr_hosts = collections.Counter(e["host"] for e in by["manager_call_begin"] if in_rounds(e["mono_ns"]) and e.get("port") == 18080)
rid_hosts = collections.Counter()
per_round_cov = []
for r in rounds:
    a, b = r["mono_begin_ns"], r["mono_end_ns"]
    if r.get("kind", "full") != "full":
        continue
    per_round_cov.append({"round": r["round"],
        "listeners_with_accept": len({tuple(e["listener"]) for e in by["gateway_accept"] if a <= e["mono_ns"] <= b}),
        "runtime_ppus_with_status": len({e["tcp"][1][0] for e in by["runtime_status_begin"] if a <= e["mono_ns"] <= b}),
        "manager_rid_requests": sum(1 for e in by["manager_begin"] if a <= e["mono_ns"] <= b)})
out["coverage"] = {"gateway_accept_per_listener": dict(sorted(listeners.items())),
                   "runtime_status_per_ppu": dict(sorted(rt_status_ppu.items())),
                   "manager_gateway_calls_per_host": dict(sorted(mgr_hosts.items())),
                   "per_round": per_round_cov,
                   "pass_8_of_8": len(listeners) == 8 and len(rt_status_ppu) == 8 and len(mgr_hosts) == 8
                                  and all(c["listeners_with_accept"] == 8 and c["runtime_ppus_with_status"] == 8 for c in per_round_cov)}

# ---------------------------------------------------------------- C correlation chains
calls = {}
for e in by["manager_call_begin"]:
    calls[e["cid"]] = {"begin": e}
for e in by["manager_call_end"] + by["manager_call_error"]:
    if e["cid"] in calls: calls[e["cid"]]["end"] = e
for name in ("manager_connect_begin", "manager_connect_end", "manager_connect_error", "manager_request_sent",
             "manager_headers_received", "manager_headers_error"):
    for e in by[name]:
        if e.get("cid") in calls: calls[e["cid"]].setdefault(name, e)
rid_to_cid = {e["rid"]: e["cid"] for e in by["manager_connect_end"] if e.get("rid") and e.get("cid")}
accepts = collections.defaultdict(list)    # (listener_host, listener_port, client_port) -> [accept]
for e in by["gateway_accept"]:
    accepts[(e["listener"][0], e["listener"][1], e["client"][1])].append(e)
handlers = {}
for e in by["gateway_handler_begin"]:
    handlers[e["gid"]] = {"begin": e}
for name in ("gateway_request_parsed", "gateway_handler_end"):
    for e in by[name]:
        if e["gid"] in handlers: handlers[e["gid"]][name] = e
hb_by_conn = collections.defaultdict(list)
for gid, h in handlers.items():
    b = h["begin"]; hb_by_conn[(b["listener"][0], b["listener"][1], b["client"][1])].append(h)

def unique_after(items, key, lo, hi):
    c = [x for x in items if lo <= key(x) <= hi]
    return c[0] if len(c) == 1 else ("AMBIGUOUS" if c else None)

mg_gw = collections.Counter(); chain = {}
for cid, c in calls.items():
    b = c["begin"]
    if b.get("port") != 18080:
        continue  # Bootstrap /v1 is not on the PAL-01 Gateway path; counted separately
    ce = c.get("manager_connect_end")
    end_t = (c.get("end") or {}).get("mono_ns")
    if end_t is None:
        mg_gw["incomplete_manager_call"] += 1; continue
    if ce is None:
        mg_gw["no_connect_end"] += 1; continue
    key = (ce["host"], ce["port"], ce["local"][1])
    acc = unique_after(accepts.get(key, []), lambda x: x["mono_ns"], c["manager_connect_begin"]["mono_ns"], end_t)
    hnd = unique_after(hb_by_conn.get(key, []), lambda x: x["begin"]["mono_ns"], c["manager_connect_begin"]["mono_ns"], end_t)
    if acc in (None, "AMBIGUOUS") or hnd in (None, "AMBIGUOUS"):
        mg_gw["accept_" + str(acc if isinstance(acc, str) or acc is None else "ok") + "_handler_" +
              str(hnd if isinstance(hnd, str) or hnd is None else "ok")] += 1; continue
    mg_gw["unique"] += 1
    chain[cid] = {"call": c, "accept": acc, "handler": hnd}
gid_to_cid = {v["handler"]["begin"]["gid"]: k for k, v in chain.items()}

# Gateway PlasmaClient -> Runtime by 4-tuple inside the exchange window
xend = {e["xid"]: e for e in by["client_exchange_end"] + by["client_exchange_error"]}
rt_conn = collections.defaultdict(list)
for e in by["runtime_accept"]:
    rt_conn[tup(e["tcp"])].append(e)
rt_events = collections.defaultdict(list)
for name in ("runtime_connection_task_begin", "runtime_first_data", "runtime_request_received",
             "runtime_request_decoded", "runtime_dispatch_begin", "runtime_dispatch_end",
             "runtime_status_begin", "runtime_status_handler_start", "runtime_status_handler_end",
             "runtime_status_end", "runtime_status_digest"):
    for e in by[name]:
        rt_events[(tup(e["tcp"]), name)].append(e)
gw_rt = collections.Counter(); xchains = {}
for s in by["client_tcp_socket"]:
    x = xend.get(s["xid"])
    if x is None:
        gw_rt["incomplete_exchange"] += 1; continue
    # Runtime peer=(client sockname), local=(server peername): same 4-tuple orientation as Runtime.
    key = (tuple(s["tcp"][0]), tuple(s["tcp"][1]))
    lo = s["mono_ns"] - s.get("connect_ns", 0) - 1_000_000
    acc = unique_after(rt_conn.get(key, []), lambda e: e["mono_ns"], lo, x["mono_ns"])
    if acc in (None, "AMBIGUOUS"):
        gw_rt[str(acc)] += 1; continue
    gw_rt["unique"] += 1
    rec = {"socket": s, "xend": x, "accept": acc}
    for (k, name), lst in ():
        pass
    for name in ("runtime_connection_task_begin", "runtime_first_data", "runtime_request_received",
                 "runtime_request_decoded", "runtime_dispatch_begin", "runtime_dispatch_end", "runtime_status_begin",
                 "runtime_status_handler_start", "runtime_status_handler_end", "runtime_status_end", "runtime_status_digest"):
        cand = [e for e in rt_events.get((key, name), [])
                if acc["mono_ns"] <= e.get("status_done_ns", e["mono_ns"]) <= x["mono_ns"]]
        if cand: rec[name] = cand[0]
    xchains[s["xid"]] = rec
out["correlation"] = {"manager_to_gateway": dict(mg_gw), "gateway_to_runtime": dict(gw_rt)}

# causal order (same-host perf_counter / CLOCK_MONOTONIC)
viol = collections.Counter(); checked = collections.Counter()
# gateway_exit is emitted after the response is already on the wire, so the Manager may
# legitimately finish first; the causal pair is "Gateway starts headers < Manager end".
gw_exit_by_rid = {e["rid"]: e for e in by["gateway_headers_begin"] if e.get("rid")}
mgr_end_by_rid = {e["rid"]: e for e in by["manager_end"] if e.get("rid")}
by_rid_exit = collections.defaultdict(list)
for e in by["gateway_exit"]:
    if e.get("rid"): by_rid_exit[e["rid"]].append(e)
for rid, ge in gw_exit_by_rid.items():
    me = mgr_end_by_rid.get(rid)
    if me is None: continue
    checked["gateway_headers_begin<manager_end"] += 1
    if not ge["mono_ns"] <= me["mono_ns"]: viol["gateway_headers_begin<manager_end"] += 1
    ex = next((x for x in by_rid_exit.get(rid, [])), None)
    if ex is not None:
        checked["info_gateway_exit_after_manager_end"] += 1
        if ex["mono_ns"] > me["mono_ns"]: viol["info_gateway_exit_after_manager_end"] += 1
for cid, ch in chain.items():
    c = ch["call"]
    checked["connect_begin<accept"] += 1
    if not c["manager_connect_begin"]["mono_ns"] <= ch["accept"]["mono_ns"]: viol["connect_begin<accept"] += 1
    checked["accept<handler_begin<call_end"] += 1
    if not ch["accept"]["mono_ns"] <= ch["handler"]["begin"]["mono_ns"] <= c["end"]["mono_ns"]:
        viol["accept<handler_begin<call_end"] += 1
wb = collections.defaultdict(list)
sock_by_rid = collections.defaultdict(list)
for e in by["gateway_tcp_socket"]:
    if e.get("rid") and e.get("tcp"): sock_by_rid[e["rid"]].append(e)
for e in by["gateway_request_write_begin"]:
    socks = sock_by_rid.get(e.get("rid"), [])
    if len(socks) == 1:  # one Runtime exchange per RID: unambiguous
        t = socks[0]["tcp"]; wb[(tuple(t[0]), tuple(t[1]))].append(e["mono_ns"])
for xid, rec in xchains.items():
    if "runtime_first_data" in rec:
        key = (tuple(rec["socket"]["tcp"][0]), tuple(rec["socket"]["tcp"][1]))
        ws = [t for t in wb.get(key, []) if rec["accept"]["mono_ns"] - 1_000_000_000 <= t <= rec["xend"]["mono_ns"]]
        if len(ws) == 1:
            checked["gateway_write_begin<runtime_first_data"] += 1
            if not ws[0] <= rec["runtime_first_data"]["mono_ns"]: viol["gateway_write_begin<runtime_first_data"] += 1
    if "runtime_status_end" in rec:
        checked["status_end<exchange_end"] += 1
        if not rec["runtime_status_end"]["mono_ns"] <= rec["xend"]["mono_ns"]: viol["status_end<exchange_end"] += 1
out["causal"] = {"checked": dict(checked), "violations": dict(viol)}
# 7.3(6): per listener, Manager Gateway calls == accepts whose client port is a Manager socket
mgr_ports = {(e["host"], e["local"][1]) for e in by["manager_connect_end"]
             if e["pid"] == mg_pid and e.get("local") and e.get("port") == 18080}
per_l = {}
for host in sorted(mgr_hosts):
    n_calls = sum(1 for c in calls.values() if c["begin"].get("host") == host and c["begin"].get("port") == 18080
                  and "end" in c)  # complete window only (7.3-6)
    # Unique (listener, client port, time window) matches; port reuse by other clients is excluded.
    n_acc = sum(1 for ch in chain.values() if ch["accept"]["listener"][0] == host)
    per_l[host] = {"manager_calls": n_calls, "manager_accepts": n_acc, "equal": n_calls == n_acc}
out["per_listener_requests_vs_accepts"] = per_l
# 7.4 negative control: liveness never reaches Runtime
live_gids = {h["begin"]["gid"] for h in handlers.values() if h.get("gateway_request_parsed", {}).get("path") == "/api/health/live"}
out["negative_control_liveness"] = {"liveness_requests": len(live_gids),
    "liveness_with_runtime_exchange": sum(1 for x in by["client_tcp_socket"] if x.get("gid") in live_gids)}

# ---------------------------------------------------------------- D STATUS source classification
def classify_caller(caller):
    if not caller: return None
    if "_ack_terminal_evidence" in caller: return "S5"
    if "_poll_job" in caller: return "S6"
    if any(k in caller for k in ("_batch_resource_identity", "activate_batch_resource",
                                 "begin_batch_resource", "end_batch_resource")): return "S4"
    if "target_block" in caller and "_site_block" in caller: return "S2"
    if "_readiness" in caller and "_execute_run" in caller: return "S3"
    if "programming" not in caller and "FleetAggregator._poll_one" in caller: return "S1"
    return "S?:" + caller.split("|")[-1]
probe_after = r_end
status_rows = []
rt_status_all = [e for e in by["runtime_status_begin"]]
claimed = set()
for xid, rec in xchains.items():
    sb = rec.get("runtime_status_begin")
    if sb is None: continue
    claimed.add((tup(sb["tcp"]), sb["mono_ns"]))
    s = rec["socket"]; gid = s.get("gid")
    cls, path = None, s.get("gw_path")
    cid = gid_to_cid.get(gid)
    if cid is not None:
        cls = classify_caller(chain[cid]["call"]["begin"].get("caller"))
    elif gid is not None and sb["mono_ns"] > probe_after:
        cls = "S7"  # harness flush probe after the last round
    elif gid is None and s.get("caller"):
        cls = "S7"
    if gid is not None and cid is None and cls is None:
        # Gateway request not from a traced Manager call (supervisor readiness wait etc.)
        h = handlers.get(gid, {}); cl = h.get("begin", {}).get("client")
        conn = [e for e in by["manager_connect_end"] if e.get("local") and e["local"][1] == (cl or [None, None])[1]
                and e["pid"] != mg_pid]
        cls = "S7" if conn else None
    dg = rec.get("runtime_status_digest") or {}
    status_rows.append({"t": sb["mono_ns"], "end": (rec.get("runtime_status_end") or {}).get("mono_ns"),
                        "ppu": sb["tcp"][1][0], "path": path, "cls": cls or "U",
                        "args": (dg.get("site_id"), dg.get("job_id")), "stable": dg.get("stable"),
                        "rec": rec, "cid": cid})
for e in rt_status_all:
    if (tup(e["tcp"]), e["mono_ns"]) not in claimed:
        status_rows.append({"t": e["mono_ns"], "end": None, "ppu": e["tcp"][1][0], "path": None, "cls": "U",
                            "args": (None, None), "stable": None, "rec": None, "cid": None})
status_rows.sort(key=lambda r: r["t"])
# D0 / D50 per PPU and arguments
last = {}
for r in status_rows:
    k = (r["ppu"], r["args"])
    label = "N" if r["cls"] != "U" else "U"
    prev = last.get(k)
    if prev is not None:
        if prev["end"] is None or r["t"] < prev["end"]:
            label = "D0"
        elif r["t"] - prev["end"] <= 50_000_000 and r["stable"] is not None and r["stable"] == prev["stable"]:
            label = "D50"
    r["label"] = label
    if r["end"] is not None: last[k] = r
table = collections.Counter((r["cls"], r["label"]) for r in status_rows if in_rounds(r["t"]))
out["status_classification"] = {
    "total_runtime_status": len(status_rows),
    "in_rounds": sum(1 for r in status_rows if in_rounds(r["t"])),
    "in_full_rounds_per_round": [sum(1 for r in status_rows if x["mono_begin_ns"] <= r["t"] <= x["mono_end_ns"])
                                 for x in rounds if x.get("kind", "full") == "full"],
    "by_class": dict(collections.Counter(r["cls"] for r in status_rows)),
    "class_x_label_in_rounds": {f"{a}/{b}": n for (a, b), n in sorted(table.items())},
    "by_gateway_path": dict(collections.Counter(f"{r['cls']} {r['path']}" for r in status_rows)),
    "unidentified_fraction": round(sum(r["cls"] == "U" for r in status_rows) / max(1, len(status_rows)), 4),
    "per_ppu_labels": {p: dict(collections.Counter(r["label"] for r in status_rows if r["ppu"] == p and in_rounds(r["t"])))
                       for p in sorted({r["ppu"] for r in status_rows})}}

# ---------------------------------------------------------------- E Runtime wait decomposition
buckets = sorted(by["runtime_loop_bucket"], key=lambda e: e["b0"])
bstarts = [e["b0"] for e in buckets]
def loop_split(a, b):
    busy = idle = 0.0
    i = max(0, bisect.bisect_right(bstarts, a) - 1)
    while i < len(buckets) and buckets[i]["b0"] < b:
        e = buckets[i]; lo, hi = max(a, e["b0"]), min(b, e["b0"] + 50_000_000)
        if hi > lo:
            frac = (hi - lo) / 50_000_000
            busy += e["busy_ns"] * frac; idle += e["idle_ns"] * frac
        i += 1
    return busy, idle
waits = []
for r in status_rows:
    rec = r["rec"]
    if not rec or "runtime_status_begin" not in rec: continue
    a, sb = rec["accept"]["mono_ns"], rec["runtime_status_begin"]["mono_ns"]
    seg = {}
    order = ["runtime_connection_task_begin", "runtime_first_data", "runtime_request_received",
             "runtime_request_decoded", "runtime_status_begin"]
    prev_t = a
    for name in order:
        if name in rec:
            seg[name] = ms(rec[name]["mono_ns"] - prev_t); prev_t = rec[name]["mono_ns"]
    busy, idle = loop_split(a, sb)
    span = max(1, sb - a)
    waits.append({"wait_ms": ms(sb - a), "segments_ms": seg, "busy_frac": round(busy / span, 3),
                  "idle_frac": round(idle / span, 3), "residual_frac": round(max(0, span - busy - idle) / span, 3),
                  "first_data_bytes": (rec.get("runtime_first_data") or {}).get("n"), "cls": r["cls"], "ppu": r["ppu"],
                  "handler_ms": ms(rec["runtime_status_handler_end"]["mono_ns"] - rec["runtime_status_handler_start"]["mono_ns"])
                  if "runtime_status_handler_end" in rec and "runtime_status_handler_start" in rec else None})
w = [x["wait_ms"] for x in waits]
slowest = sorted(waits, key=lambda x: -x["wait_ms"])[:10]
big = [x for x in waits if x["wait_ms"] >= 50]
out["runtime_wait"] = {
    "n": len(waits), "p50_ms": pct(w, .5), "p95_ms": pct(w, .95), "max_ms": max(w) if w else None,
    "waits_ge_50ms": len(big),
    "ge_50ms_busy_dominant_(>=0.8)": sum(1 for x in big if x["busy_frac"] >= 0.8),
    "ge_50ms_residual_flag_(>=0.2)": sum(1 for x in big if x["residual_frac"] >= 0.2),
    "first_frame_in_one_data_received": sum(1 for x in waits if x["first_data_bytes"] is not None),
    "handler_ms_p50_p95": (pct([x["handler_ms"] for x in waits if x["handler_ms"] is not None], .5),
                           pct([x["handler_ms"] for x in waits if x["handler_ms"] is not None], .95)),
    "slowest": slowest}
loop_tot = {k: sum(e[k] for e in buckets if in_rounds(e["b0"])) for k in ("busy_ns", "idle_ns", "cpu_ns", "oversleep_ns")}
span = r_end - r_begin
out["runtime_loop_in_rounds"] = {"busy_frac": round(loop_tot["busy_ns"] / span, 4),
                                 "idle_frac": round(loop_tot["idle_ns"] / span, 4),
                                 "residual_frac": round(1 - (loop_tot["busy_ns"] + loop_tot["idle_ns"]) / span, 4),
                                 "cpu_over_busy": round(loop_tot["cpu_ns"] / max(1, loop_tot["busy_ns"]), 4),
                                 "oversleep_ms": ms(loop_tot["oversleep_ns"]),
                                 "top_callbacks": collections.Counter(e["max_cb"] for e in buckets if e.get("max_cb")).most_common(8)}

# ---------------------------------------------------------------- F per-listener concurrency + Manager phase split
conc = {}
for host in sorted(mgr_hosts):
    pts = []
    for cid, c in calls.items():
        b = c["begin"]
        if b.get("host") != host or b.get("port") != 18080 or "manager_connect_begin" not in c: continue
        t0 = c["manager_connect_begin"]["mono_ns"]
        acc = chain.get(cid, {}).get("accept")
        t1 = acc["mono_ns"] if acc else (c.get("end") or {}).get("mono_ns")
        if t1 is None: continue
        pts.append((t0, 1)); pts.append((t1, -1))
    pts.sort(); cur = peak = 0
    for _, d in pts:
        cur += d; peak = max(peak, cur)
    handlers_l = [(h["begin"]["mono_ns"], h.get("gateway_handler_end", {}).get("mono_ns")) for h in handlers.values()
                  if h["begin"]["listener"][0] == host]
    hp = []
    for a, b in handlers_l:
        if b: hp += [(a, 1), (b, -1)]
    hp.sort(); cur = hpeak = 0
    for _, d in hp:
        cur += d; hpeak = max(hpeak, cur)
    conc[host] = {"peak_connecting_not_accepted": peak, "peak_in_handler": hpeak}
cel = [c["manager_connect_end"]["elapsed_ns"] / 1e6 for c in calls.values() if "manager_connect_end" in c and c["begin"].get("port") == 18080]
hdr = [(c["manager_headers_received"]["mono_ns"] - c["manager_request_sent"]["mono_ns"]) / 1e6 for c in calls.values()
       if "manager_headers_received" in c and "manager_request_sent" in c and c["begin"].get("port") == 18080]
acc_lag = [(ch["handler"]["begin"]["mono_ns"] - ch["accept"]["mono_ns"]) / 1e6 for ch in chain.values()]
cel_hist = collections.Counter(min(int(x // 100) * 100, 2000) for x in cel)
out["listener_concurrency"] = conc
out["manager_phase_ms"] = {"connect_p50_p99_max": (pct(cel, .5), pct(cel, .99), max(cel) if cel else None),
                           "connect_histogram_100ms": dict(sorted(cel_hist.items())),
                           "connect_errors": len(by["manager_connect_error"]),
                           "sent_to_headers_p50_p99_max": (pct(hdr, .5), pct(hdr, .99), max(hdr) if hdr else None),
                           "gateway_accept_to_handler_p50_p99_max": (pct(acc_lag, .5), pct(acc_lag, .99), max(acc_lag) if acc_lag else None)}

# ---------------------------------------------------------------- G slow / timeout chain completeness
gw_calls = [c for c in calls.values() if c["begin"].get("port") == 18080 and "end" in c]
el = {p: [c["end"]["elapsed_ns"] for c in gw_calls if c["begin"]["path"] == p] for p in {c["begin"]["path"] for c in gw_calls}}
p99 = {p: pct(v, .99) for p, v in el.items()}
slow = [cid for cid, c in calls.items() if c["begin"].get("port") == 18080 and "end" in c and
        (c["end"]["elapsed_ns"] >= 200_000_000 or c["end"]["elapsed_ns"] >= p99[c["begin"]["path"]])]
errs = [cid for cid, c in calls.items() if c["begin"].get("port") == 18080 and c.get("end", {}).get("event") == "manager_call_error"]
def complete(cid):
    """slow chain complete = Manager phases + Gateway accept/handler + every Runtime hop present."""
    ch = chain.get(cid)
    if not ch: return False
    path = calls[cid]["begin"]["path"]
    if path in ("/api/health/ready", "/api/status", "/api/node"):
        gid = ch["handler"]["begin"]["gid"]
        xs = [x for x in xchains.values() if x["socket"].get("gid") == gid]
        hops = ("runtime_connection_task_begin", "runtime_first_data", "runtime_request_received",
                "runtime_request_decoded", "runtime_dispatch_begin", "runtime_status_handler_start",
                "runtime_status_handler_end", "runtime_dispatch_end")
        mgr = all(k in calls[cid] for k in ("manager_connect_end", "manager_request_sent"))
        return mgr and bool(xs) and all(all(h in x for h in hops) for x in xs) and "gateway_handler_end" in ch["handler"]
    return "gateway_handler_end" in ch["handler"]
out["slow_timeout_correlation"] = {"slow_definition": ">=200 ms or >= per-path p99 (Gateway-bound Manager calls)",
                                   "slow_n": len(slow), "slow_complete": sum(complete(c) for c in slow),
                                   "timeout_or_error_n": len(errs), "timeout_complete": sum(complete(c) for c in errs),
                                   "slow_incomplete_cids": [c for c in slow if not complete(c)][:20]}
slowc = []
cbeg = {e["cid"]: e for e in by["manager_connect_begin"] if e.get("cid")}
for e in by["manager_connect_end"]:
    if e.get("port") == 18080 and e["elapsed_ns"] >= 200_000_000 and e.get("cid") in cbeg:
        t0 = cbeg[e["cid"]]["mono_ns"]
        burst = sum(1 for x in cbeg.values() if x["host"] == e["host"] and x.get("port") == 18080
                    and t0 - 50_000_000 <= x["mono_ns"] <= t0 + 5_000_000)
        active = sum(1 for h in handlers.values() if h["begin"]["listener"][0] == e["host"]
                     and h["begin"]["mono_ns"] <= t0 <= h.get("gateway_handler_end", {"mono_ns": 1 << 62})["mono_ns"])
        slowc.append({"host": e["host"], "connect_ms": ms(e["elapsed_ns"]), "path": calls[e["cid"]]["begin"]["path"],
                      "round": [r["round"] for r in rounds if r["mono_begin_ns"] <= t0 <= r["mono_end_ns"]],
                      "same_listener_connects_in_-50..+5ms": burst, "gateway_handlers_active": active})
out["slow_connects_ge_200ms"] = slowc
print(json.dumps(out, indent=1, default=str))

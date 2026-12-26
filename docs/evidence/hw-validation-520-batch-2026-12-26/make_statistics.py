"""Rebuild data/*.csv and STATISTICS.md from the raw archive. Read-only on the raw data.

    mkdir raw && tar -xJf raw-evidence.tar.xz -C raw
    python3 make_statistics.py raw            # rewrite the files next to this script
    python3 make_statistics.py raw --check    # fail if they differ from what is committed

Percentiles are nearest rank. A value that was not measured is printed as such, never estimated.
"""
import csv, glob, io, json, math, os, re, statistics, sys
from datetime import datetime

RAW, CHECK = sys.argv[1].rstrip("/"), "--check" in sys.argv
HERE = os.path.dirname(os.path.abspath(__file__))
STAGES = ("S1", "S2", "S3")
NAME = {"S1": "Stage 1 (20, one Site)", "S2": "Stage 2 (100, one Site)", "S3": "Stage 3 (400, two Sites)"}
KIND = {"switch": "Bundle change + FPGA load", "reuse": "Bundle change only", "same-bundle": "Same Bundle"}
SIZE = {"A": 18768, "D": 18768, "B": 62800, "C": 62800}
NM, BU = "NOT MEASURED", "BASELINE UNAVAILABLE"
STAT = ("n", "mean", "p50", "p95", "p99", "min", "max")
HEAD = ("Samples", "Average", "P50", "P95", "P99", "Min", "Max")
ts = lambda s: datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
rows = lambda p: list(csv.DictReader(open(f"{RAW}/{p}")))
load = lambda p: json.load(open(f"{RAW}/{p}"))
num = lambda x: None if x in ("", None) else float(x)


def st(values):
    v = sorted(x for x in values if x is not None)
    if not v:
        return None
    q = lambda p: v[max(0, math.ceil(p * len(v)) - 1)]
    return dict(n=len(v), mean=statistics.mean(v), p50=q(.5), p95=q(.95), p99=q(.99), min=v[0], max=v[-1])


out = []
say = lambda *lines: out.extend(lines)


def table(head, body):
    say("", "| " + " | ".join(head) + " |", "|" + "---|" * len(head))
    say(*("| " + " | ".join(str(c) for c in r) + " |" for r in body), "")


def cells(s, nd=2):
    return [NM] * 7 if s is None else [s["n"]] + [f"{s[k]:.{nd}f}" for k in STAT[1:]]


def stage_events(o):
    if isinstance(o, dict):
        if isinstance(o.get("stage_events"), list):
            yield from o["stage_events"]
        for x in o.values():
            yield from stage_events(x)
    elif isinstance(o, list):
        for x in o:
            yield from stage_events(x)


# ---- one row per Batch, one row per Job
B, J = {}, {}
for s in STAGES:
    res = {r["batch"]: r for r in rows(f"{s}/per-batch-resources.csv")}
    lat = [(float(r["wall"]), float(r["ms"]), r["http"]) for r in rows(f"{s}/extra-node-latency.csv")]
    jobs = rows(f"{s}/jobs.csv")
    B[s], J[s] = [], []
    prev_bytes = None
    for r in rows(f"{s}/batches.csv"):
        a, z, m = ts(r["started_at"]), ts(r["finished_at"]), res[r["batch"]]
        near = [x for x in lat if a <= x[0] <= z]
        mine = [j for j in jobs if j["batch"] == r["batch"]]
        logged = int(r["prodlog_bytes"])
        B[s].append(dict(
            stage=s, batch=int(r["batch"]), bundle=r["bundle"], previous_bundle=r["previous"], kind=r["expected"],
            bin_bytes=SIZE[r["bundle"]], sites=len(mine), started_at=r["started_at"], finished_at=r["finished_at"],
            outcome=r["outcome"], gate=r["gate"], attempts=sum(int(j["attempts"]) for j in mine),
            batch_s=r["batch_s"], upload_s=r["upload_s"], activate_s=r["activate_s"], fpga_load_s=r["fpga_switch_s"],
            status_queries=len(near), status_ok=sum(x[2] == "200" for x in near),
            status_mean_ms=round(statistics.mean(x[1] for x in near), 1), status_max_ms=max(x[1] for x in near),
            **{k: m[k] for k in m if k.startswith(("z2_", "controller_"))},
            sd_write_mib=m["sd_write_mib"], sd_write_ios=m["sd_writes"], sd_ms_per_write=m["sd_ms_per_write"],
            sd_read_mib="NOT_MEASURED",
            controller_record_bytes="" if prev_bytes is None else logged - prev_bytes))
        prev_bytes = logged
        times = {}
        for p in glob.glob(f"{RAW}/{s}/{int(r['batch']):03d}-*-result.json"):
            for e in stage_events(json.load(open(p))["runs"]):
                times.setdefault((e.get("job_id"), e["stage"]), {}).setdefault(e["state"], ts(e["at"]))
        for j in mine:
            step = {}
            for name in ("erase", "program", "verify"):
                t = times.get((j["job_id"], name), {})
                end = [v for k, v in t.items() if k != "started"]
                step[name] = round(end[0] - t["started"], 3) if "started" in t and end else ""
            assert SIZE[r["bundle"]] == int(j["bytes"])
            J[s].append(dict(
                stage=s, batch=int(r["batch"]), site=int(j["site"]), bundle=r["bundle"], bin_bytes=int(j["bytes"]),
                job_id=j["job_id"], outcome=j["outcome"], first_outcome=j["first_outcome"], attempts=int(j["attempts"]),
                safe_off=j["safe_off"], readback_matches=j["readback_sha256"] == j["firmware_sha256"] != "",
                programming_s=int(j["elapsed_ms"]) / 1000, erase_s=step["erase"], program_s=step["program"],
                verify_s=step["verify"]))

allb, allj = [b for s in STAGES for b in B[s]], [j for s in STAGES for j in J[s]]
assert (len(allb), len(allj)) == (520, 920)

say("# Statistics", "",
    "Generated by `make_statistics.py` from `raw-evidence.tar.xz`. Do not edit by hand. Percentiles are nearest rank;",
    "with fewer than 100 samples P99 equals the maximum, and with fewer than 20 so does P95.", "",
    "- **Total Batch Time**: Batch start to Batch finish, from the Manager. Includes upload, activation, FPGA load and the Jobs.",
    "- **Job Programming Time**: the elapsed time the PPU reports for one Job on one Site: erase, program, verify and the other Job steps. "
    "It excludes upload and FPGA load.",
    "- **Upload time**: Batch start until the upload is complete. It includes about 5.2 s of checks before the transfer.",
    "- Bundles A and D carry the 18,768 B BIN, B and C the 62,800 B BIN. A and D differ in the FPGA image, and so do B and C.")

say("", "## 1. Acceptance")
upper = lambda n: f"{100 * (1 - .05 ** (1 / n)):.2f}%"
body = []
for lab, bs, js in [(NAME[s], B[s], J[s]) for s in STAGES] + [("**Total**", allb, allj)]:
    ok = sum(j["first_outcome"] == "PASS" and j["attempts"] == 1 for j in js)
    body.append([lab, f"{sum(b['outcome'] == 'PASS' for b in bs)}/{len(bs)}", f"{ok}/{len(js)}", f"{len(js) - ok}/{len(js)}", upper(len(js)),
                 f"{sum(j['safe_off'] == 'True' for j in js)}/{len(js)}", f"{sum(j['readback_matches'] for j in js)}/{len(js)}",
                 sum(j["attempts"] - 1 for j in js), sum(b["gate"] == "PASS" for b in bs)])
table(["Stage", "Batches PASS", "Jobs PASS first time", "Product errors", "95% upper limit", "SAFE_OFF verified", "Readback = firmware", "Retries", "Batch checks PASS"], body)
say(f"The upper limit is the exact one-sided 95% bound for zero errors, 1 − 0.05^(1/n). Per Batch it is {upper(520)} (0 of 520).",
    "Retry success rate: N/A, NOT EXERCISED.")

say("", "## 2. Total Batch Time (s)")
table(["Stage", "Type of Batch", *HEAD],
      [[s, lab, *cells(st(num(b["batch_s"]) for b in B[s] if k in (None, b["kind"])))] for s in STAGES for k, lab in [(None, "**All**"), *KIND.items()]])
say("By BIN size:")
table(["Stage", "BIN", "Type of Batch", *HEAD],
      [[s, f"{n:,} B", KIND[k], *cells(st(num(b["batch_s"]) for b in B[s] if b["kind"] == k and b["bin_bytes"] == n))]
       for s in STAGES for n in (18768, 62800) for k in KIND])

say("## 3. Job Programming Time (s)")
table(["Stage", "BIN", "Site", *HEAD],
      [[s, f"{n:,} B", i, *cells(st(j["programming_s"] for j in J[s] if j["bin_bytes"] == n and j["site"] == i))]
       for s in STAGES for n in (18768, 62800) for i in ((1, 2) if s == "S3" else (1,))])
say("Steps inside the Job:")
table(["Stage", "BIN", "Step", *HEAD],
      [[s, f"{n:,} B", c[:-2], *cells(st(num(j[c]) for j in J[s] if j["bin_bytes"] == n))]
       for s in STAGES for n in (18768, 62800) for c in ("erase_s", "program_s", "verify_s")])

say("## 4. Upload, activation and FPGA load (s)")
body = []
for s in STAGES:
    for k in ("switch", "reuse"):
        body.append([s, "Bundle upload", KIND[k], *cells(st(num(b["upload_s"]) for b in B[s] if b["kind"] == k))])
    body.append([s, "Bundle upload", "**All uploads**", *cells(st(num(b["upload_s"]) for b in B[s]))])
    body.append([s, "Bundle activation", "All Bundle changes", *cells(st(num(b["activate_s"]) for b in B[s]))])
    fpga = {"A": "FPGA-A", "C": "FPGA-A", "B": "FPGA-B", "D": "FPGA-B"}
    image = {r["bundle"]: r["fpga_image"] for r in rows(f"{s}/batches.csv")}
    assert image["A"] == image["C"] != image["B"] == image["D"]
    for x in ("FPGA-B", "FPGA-A"):
        body.append([s, "FPGA load", f"to {x}", *cells(st(num(b["fpga_load_s"]) for b in B[s] if fpga[b["bundle"]] == x))])
    body.append([s, "FPGA load", "**All loads**", *cells(st(num(b["fpga_load_s"]) for b in B[s]))])
table(["Stage", "Step", "Case", *HEAD], body)
say(f"FPGA loads: {sum(b['fpga_load_s'] != '' for b in allb)} observed, {sum(b['kind'] == 'switch' for b in allb)} expected.")

say("", "## 5. STATUS response latency (ms)", "",
    "The Controller queried the PPU once every 5 s. The first table counts only queries made while a Batch ran; the second also has the gaps between Batches.",
    "The two must not be mixed.")
qs = {}
for s in STAGES:
    lat = [(float(r["wall"]), float(r["ms"]), r["http"]) for r in rows(f"{s}/extra-node-latency.csv")]
    for b in B[s]:
        for x in lat:
            if ts(b["started_at"]) <= x[0] <= ts(b["finished_at"]):
                qs.setdefault(s, []).append((b["kind"], x[1], x[2]))
table(["Stage", "Type of Batch", *HEAD, "HTTP 200"],
      [[s, lab, *cells(st(x[1] for x in qs[s] if k in (None, x[0])), 1), sum(x[2] == "200" for x in qs[s] if k in (None, x[0]))]
       for s in STAGES for k, lab in [(None, "**All**"), *KIND.items()]])
total = [x for s in STAGES for x in qs[s]]
say(f"During Batches: **{sum(x[2] == '200' for x in total)}/{len(total)}** queries answered with HTTP 200.", "", "Whole stage, first Batch start to last Batch finish:")
R = {s: load(f"{s}/report.json") for s in STAGES}
table(["Stage", *HEAD], [[s, *cells(R[s]["node_status_ms"], 1)] for s in STAGES])

say("## 6. CPU and RAM", "", "Weighted by time: one sample per second for the host, one every 10 s for a process, over the whole stage. "
    "CPU is percent of all cores; process CPU is percent of one core.")
body = []
for s in STAGES:
    for side, lab in (("z2", "Z2"), ("controller", "Controller")):
        d = R[s][side]
        body.append([s, f"{lab} CPU (%)", *cells(d["cpu_pct_all_cores"]), "–"])
        body.append([s, f"{lab} RAM used (MiB)", *cells(d["ram_used_mib"], 1), d["ram_used_mib_growth_mib"]["per_batch"]])
        for p in (("server", "Runtime"), ("bootstrap", "Bootstrap"), ("gateway", "Gateway"), ("worker", "Worker"), ("pkg-helper", "Package control"), ("activation", "Activation")) \
                if side == "z2" else (("manager", "Manager"), ("console", "Console")):
            x = d["process"][p[0]]
            body.append([s, f"{lab} {p[1]} RSS (MiB)", *cells(x["rss_mib"], 1), x["rss_growth_mib"]["per_batch"]])
table(["Stage", "Metric", *HEAD, "Slope (MiB/Batch)"], body)
say("Process CPU over the stage:")
table(["Stage", "Process", "CPU time (s)", "Percent of one core", "Threads max"],
      [[s, p, x["cpu_s"], x["cpu_pct_one_core"], x["threads"]["max"] if x.get("threads") else "–"] for s in STAGES for d in ("z2", "controller") for p, x in R[s][d]["process"].items()])
say("Per Batch: the average of each Batch, then statistics over Batches. Short Batches weigh more here, so the averages differ from the table above.")
COL = (("z2_cpu_avg_pct", "Z2 CPU (%)", 2), ("z2_ram_avg_mib", "Z2 RAM used (MiB)", 1), ("z2_runtime_rss_mib", "Z2 Runtime RSS (MiB)", 1),
       ("controller_cpu_avg_pct", "Controller CPU (%)", 2), ("controller_ram_avg_mib", "Controller RAM used (MiB)", 0), ("controller_manager_rss_mib", "Controller Manager RSS (MiB)", 1))
table(["Stage", "Metric", *HEAD], [[s, lab, *cells(st(num(b[c]) for b in B[s]), nd)] for s in STAGES for c, lab, nd in COL])

say("## 7. SD card, whole Z2", "", "Writes come from the per-second disk counters. Milliseconds per write include queueing.")
table(["Stage", "Type of Batch", "Metric", *HEAD],
      [[s, lab, m, *cells(st(num(b[c]) for b in B[s] if k in (None, b["kind"])), nd)] for s in STAGES for k, lab in [(None, "**All**"), *KIND.items()]
       for c, m, nd in (("sd_write_mib", "Written (MiB/Batch)", 2), ("sd_write_ios", "Writes (count/Batch)", 0), ("sd_ms_per_write", "ms per write", 1))])
say(f"**Bytes read per Batch: {NM}.** The per-second sampler did not record reads. Reads were counted every 20 s, which only supports a stage average:")
table(["Stage", "Read (MiB/Batch)", "Read I/Os per Batch", "Written (MiB/Batch)", "Write I/Os per Batch", "Batches covered"],
      [[s, *(R[s]["z2_storage"][k] for k in ("read_mib_per_batch", "read_ios_per_batch", "write_mib_per_batch", "write_ios_per_batch", "batches"))] for s in STAGES])

say("### SD write attribution", "",
    "Z2 timestamps are corrected by the recorded clock offset (`z2_minus_controller_s`, about −6.7 s) before they are matched to Batches. Here MB is 10^6 bytes.",
    "The rows are differences between types of Batch, so they show which step the writes come with, not which process made them.")
MB = 1.048576
rate = []
for d in ("idle-e4c36f0ac", "idle-final-e4c36f0ac"):
    v = [l.strip().split(",") for l in open(f"{RAW}/{d}/z2-samples.csv") if l.startswith("D,")]
    rate.append((int(v[-1][4]) - int(v[0][4])) * 512 / 1e6 / (float(v[-1][1]) - float(v[0][1])))
idle_rate = statistics.mean(rate)
body = []
for s in STAGES:
    w = {k: statistics.mean(num(b["sd_write_mib"]) for b in B[s] if b["kind"] == k) * MB for k in KIND}
    bg = idle_rate * statistics.mean(num(b["batch_s"]) for b in B[s] if b["kind"] == "same-bundle")
    body.append([s, *(f"{x:.2f}" for x in (w["same-bundle"], w["reuse"], w["switch"], w["reuse"] - w["same-bundle"], w["switch"] - w["reuse"], bg, w["same-bundle"] - bg))])
table(["Stage", "Same Bundle (MB)", "Change only (MB)", "Change + FPGA (MB)", "Added by a Bundle change", "Added by an FPGA load", "Same Bundle: idle background share", "Same Bundle: rest"], body)
say(f"The idle background is {idle_rate * 60:.2f} MB/min in the two idle windows of this version. The process behind it is not identified.", "")

say("## 8. Logs and Receipts")
table(["Metric", *STAGES],
      [["Z2 PLASMA log (KiB/Batch)", *(R[s]["z2_storage"]["log_kib_per_batch"] for s in STAGES)],
       ["Z2 PLASMA log (KiB/hour)", *(R[s]["z2_storage"]["log_kib_per_hour"] for s in STAGES)],
       ["Controller production records (bytes/Batch)", *(R[s]["prodlog_bytes_per_batch"] for s in STAGES)],
       ["Controller production record files, first and last Batch", *(R[s]["prodlog_files"] for s in STAGES)],
       ["Receipts at once, max", *(R[s]["z2_storage"]["receipt_dirs_max"] for s in STAGES)],
       ["Receipts size, max (KiB)", *(R[s]["z2_storage"]["receipt_kib_max"] for s in STAGES)],
       *([f"Receipt lifetime, {k} (s)", *(R[s]["receipt_lifetime_s"][k] for s in STAGES)] for k in STAT),
       ["Receipt scans, fsync count and latency, Z2 file descriptors", NM, NM, NM]])

say("## 9. Idle, 10 minutes each")
idle = {}
for d, lab in (("idle-d47958ac6", "Before deployment, `d47958ac6`"), ("idle-e4c36f0ac", "After deployment, `e4c36f0ac`"), ("idle-final-e4c36f0ac", "After all Batches, `e4c36f0ac`")):
    z, p = [], {}
    for l in open(f"{RAW}/{d}/z2-samples.csv"):
        x = l.strip().split(",")
        if x[0] == "S" and len(x) == 16:
            z.append((float(x[2]), (int(x[3]) - int(x[4])) / 1024))
        elif x[0] == "P" and x[2] != "sampler":
            p.setdefault(x[2], []).append(int(x[5]) / 1024)
    c, pr = rows(f"{d}/controller-system.csv"), rows(f"{d}/controller-process.csv")
    idle[lab] = {"Z2 CPU (%)": st(x[0] for x in z[1:]), "Z2 RAM used (MiB)": st(x[1] for x in z), "Z2 Runtime RSS (MiB)": st(p["server"]),
                 "Controller CPU (%)": st(float(r["cpu_pct_of_all_cores"]) for r in c[1:]),
                 "Controller RAM used (MiB)": st((int(r["MemTotal_kb"]) - int(r["MemAvailable_kb"])) / 1024 for r in c),
                 "Controller Manager RSS (MiB)": st(int(r["rss_kb"]) / 1024 for r in pr if r["name"] == "manager" and int(r["rss_kb"]) > 30000),
                 "STATUS (ms)": st(float(r["ms"]) for r in rows(f"{d}/extra-node-latency.csv"))}
    idle[lab]["sum"] = sum(statistics.mean(v) for v in p.values())
table(["Window", "Metric", *HEAD], [[lab, m, *cells(s)] for lab, d in idle.items() for m, s in d.items() if m != "sum"])
table(["Window", "Sum of the average RSS of the six PLASMA processes (MiB)"], [[lab, f"{d['sum']:.1f}"] for lab, d in idle.items()])
say("The Manager was restarted by the deployment shortly before the second window, so its low RSS there is not an improvement.")

say("", "## 10. Before and after", "",
    "Before-1 is the 12-23 build, Before-2 is `d47958ac6`, After is `e4c36f0ac`. Every table compares the same Batch numbers in the same Bundle order. "
    "Delta is After minus Before; the percentage is Delta divided by Before. A negative time, CPU or RAM value is an improvement.",
    "The versions differ by whole groups of PRs, so no difference is proof for a single PR. The runs were sequential on one SD card, not randomised.")


def base(lab, s, lo_hi, skip=None):
    keep = lambda b: b <= lo_hi and not (skip and skip[0] <= b <= skip[1])
    d = f"baseline/{lab}/{s}" if lab else s
    b, j = [r for r in rows(d + "/batches.csv") if keep(int(r["batch"]))], [r for r in rows(d + "/jobs.csv") if keep(int(r["batch"]))]
    m = {f"Total Batch Time, {n} (s)": st(num(r["batch_s"]) for r in b if k in (None, r["expected"])) for k, n in [(None, "all"), *KIND.items()]}
    m["Bundle upload (s)"], m["FPGA load (s)"] = st(num(r["upload_s"]) for r in b), st(num(r["fpga_switch_s"]) for r in b)
    for n in (18768, 62800):
        for i in sorted({r["site"] for r in j}):
            m[f"Job Programming Time, {n:,} B, Site {i} (s)"] = st(int(r["elapsed_ms"]) / 1000 for r in j if int(r["bytes"]) == n and r["site"] == i)
    return [r["bundle"] for r in b], m, (sum(r["outcome"] == "PASS" for r in j), len(j))


def flat(d):
    z, c, k = d["z2"], d["controller"], d["z2_storage"]
    g = lambda x, *p: g(x[p[0]], *p[1:]) if p and x else x
    return {"Jobs per hour": d["jobs_per_hour"], "Z2 CPU, average (%)": g(z, "cpu_pct_all_cores", "mean"), "Z2 CPU, P95 (%)": g(z, "cpu_pct_all_cores", "p95"),
            "Z2 Runtime CPU (% of one core)": z["process"]["server"]["cpu_pct_one_core"], "Z2 Bootstrap CPU (% of one core)": z["process"]["bootstrap"]["cpu_pct_one_core"],
            "Z2 Runtime RSS, average (MiB)": z["process"]["server"]["rss_mib"]["mean"],
            "Z2, sum of average RSS of six processes (MiB)": round(sum(z["process"][p]["rss_mib"]["mean"] for p in ("server", "bootstrap", "gateway", "worker", "pkg-helper", "activation")), 1),
            "Z2 swap used, average (MiB)": g(z, "swap_used_mib", "mean"),
            "Controller CPU, average (%)": g(c, "cpu_pct_all_cores", "mean"), "Controller Manager RSS, average (MiB)": c["process"]["manager"]["rss_mib"]["mean"],
            "Job state write, P50 (ms)": g(d["write_state_ms"], "p50"), "Job state write, P95 (ms)": g(d["write_state_ms"], "p95"),
            "SD written (MiB/Batch)": g(k, "write_mib_per_batch"), "SD write I/Os per Batch": g(k, "write_ios_per_batch"), "SD read (MiB/Batch)": g(k, "read_mib_per_batch"),
            "Z2 PLASMA log (KiB/Batch)": g(k, "log_kib_per_batch"), "Controller records (bytes/Batch)": d["prodlog_bytes_per_batch"],
            "STATUS during the run, P95 (ms)": g(d["node_status_ms"], "p95")}


def delta(b, a, nd=2):
    return [BU, BU] if b is None or a is None else [f"{a - b:+.{nd}f}", f"{100 * (a - b) / b:+.1f}%" if b else "–"]


def compare(title, s, n, bases, after, skip=None, loaded=()):
    say("", f"### {title}")
    ao, am, ap = base(None, s, n, skip)
    for lab, name, js in bases:
        bo, bm, bp = base(lab, s, n, skip)
        assert bo == ao, "the Bundle order differs"
        say("", f"**{name} → After**, {len(ao)} Batches; Jobs PASS {bp[0]}/{bp[1]} → {ap[0]}/{ap[1]}")
        table(["Metric", "Samples", *(f"{h} before → after" for h in HEAD[1:]), "Delta of the average", "Change", "Delta of P95", "Change"],
              [[m, f"{x['n']} → {am[m]['n']}", *(f"{x[k]:.2f} → {am[m][k]:.2f}" for k in STAT[1:]), *delta(x["mean"], am[m]["mean"]), *delta(x["p95"], am[m]["p95"])] for m, x in bm.items()])
        fb, fa = flat(load(f"stats/{js}")), flat(load(after))
        nc = {m for m in fb if m.startswith("Controller") and "records" not in m and lab in loaded}
        table(["Metric", "Before", "After", "Delta", "Change"],
              [[m, BU if fb[m] is None else fb[m], fa[m] if fa[m] is not None else NM, *(["NOT COMPARABLE"] * 2 if m in nc else delta(fb[m], fa[m]))] for m in fb])


compare("Two Sites, first 74 Batches of Stage 3", "S3", 74, [("12-23", "Before-1", "B0-S3-74.json"), ("d47958ac6", "Before-2", "B1-S3-74.json")], "stats/A-S3-74.json")
compare("Two Sites, first 306 Batches of Stage 3", "S3", 306, [("12-23", "Before-1", "B0-S3-306.json")], "stats/A-S3-306.json")
say("Before-1 stopped at Batch 306 in RECOVERY and Before-2 at Batch 75, so no baseline has 400 Batches.")
compare("One Site, 20 Batches", "S1", 20, [("12-23", "Before-1", "B0-S1.json"), ("d47958ac6", "Before-2", "B1-S1.json")], "S1/report.json", loaded=("d47958ac6",))
say("NOT COMPARABLE: the Controller had other load during these 20 Batches of Before-2.")
compare("One Site, 100 Batches", "S2", 100, [("12-23", "Before-1", "B0-S2.json")], "S2/report.json")
compare("One Site, 77 of the 100 Batches", "S2", 100, [("d47958ac6", "Before-2", "B1-S2.json")], "stats/A-S2-77.json", (4, 26))
say("Batches 4–26 are left out on both sides: another measurement ran on the Controller during those Batches of Before-2.")

say("", "## 11. Trend over the 400 Batches")
body = []
for i in range(0, 400, 50):
    w = B["S3"][i:i + 50]
    js = [j for j in J["S3"] if i < j["batch"] <= i + 50]
    avg = lambda c, src=w: statistics.mean(num(x[c]) for x in src if num(x[c]) is not None)
    body.append([f"{i + 1}–{i + 50}", *(f"{statistics.mean(num(b['batch_s']) for b in w if b['kind'] == k):.2f}" for k in KIND), f"{avg('upload_s'):.2f}", f"{avg('fpga_load_s'):.2f}",
                 *(f"{statistics.mean(j['programming_s'] for j in js if j['bin_bytes'] == n):.2f}" for n in (18768, 62800)),
                 f"{sum(b['status_mean_ms'] * b['status_queries'] for b in w) / sum(b['status_queries'] for b in w):.1f}", f"{avg('z2_cpu_avg_pct'):.1f}", f"{avg('z2_ram_avg_mib'):.1f}",
                 f"{avg('z2_runtime_rss_mib'):.1f}", f"{avg('controller_manager_rss_mib'):.1f}", f"{avg('controller_ram_avg_mib'):.0f}", f"{avg('sd_write_mib'):.2f}"])
table(["Batches", "Change + FPGA (s)", "Change only (s)", "Same Bundle (s)", "Upload (s)", "FPGA load (s)", "Job 18,768 B (s)", "Job 62,800 B (s)", "STATUS (ms)", "Z2 CPU (%)", "Z2 RAM (MiB)",
       "Runtime RSS (MiB)", "Manager RSS (MiB)", "Controller RAM (MiB)", "SD written (MiB)"], body)

files = {"STATISTICS.md": re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip("\n") + "\n"}
for name, data in (("data/batches-520.csv", allb), ("data/jobs-920.csv", allj)):
    f = io.StringIO(newline="")
    w = csv.DictWriter(f, data[0], lineterminator="\n")
    w.writeheader()
    w.writerows(data)
    files[name] = f.getvalue()
bad = 0
for name, text in files.items():
    path = os.path.join(HERE, name)
    if CHECK:
        same = open(path, newline="").read() == text
        bad += not same
        print("OK  " if same else "DIFF", name)
    else:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        open(path, "w", newline="").write(text)
        print("wrote", name, len(text))
sys.exit(bool(bad))

"""l3_tables.py RAW DAA E4C OUTDIR [--check] : statistics of the L3 run of 2e0798eb3 against both earlier versions, from recorded files only.
RAW: this run. DAA: raw archive of daa002aa4 (L3, 83 Batches). E4C: raw archive of e4c36f0ac (520 Batches; S1 and the first 80 Batches of S3).
Writes per-batch.csv, jobs.csv, submits.csv and STATISTICS.md. Percentiles are nearest rank. Only equal Batches (same order, same Sites) are compared.
Batches 30 (OUTCOME_UNKNOWN) and 63 (BLOCKED) of daa002aa4 are in no statistic except upload and FPGA load, which had completed; 64 to 80 were not run."""
import csv, io, math, os, statistics as S, sys
from datetime import datetime as T

RAW, DAA, E4C, OUT = [x.rstrip("/") for x in sys.argv[1:5]]
CHECK = "--check" in sys.argv
rows = lambda p: list(csv.DictReader(open(p, newline="")))
ts = lambda s: T.fromisoformat(s).timestamp()
q = lambda v, p: sorted(v)[max(0, math.ceil(p * len(v)) - 1)]
STAGES = (("R1", "S1", "Stage 1: Site 1, 20 Batches"), ("R2", "S3", "Stage 2: Sites 1 and 2, 80 Batches"))
FP = {"A": "A", "C": "A", "B": "B", "D": "B"}


def load(d, log):
    P = {r["batch"]: r for r in rows(d + "/per-batch-resources.csv")}
    L = {r["batch"]: r for r in rows(log)} if os.path.exists(log) else {}
    J, A, out = rows(d + "/jobs.csv"), [(float(r["wall"]), float(r["ms"]), r["http"]) for r in rows(d + "/extra-node-latency.csv")], {}
    for r in rows(d + "/batches.csv"):
        n, p = r["batch"], P.get(r["batch"], {})
        a, b = ts(r["started_at"]), ts(r["finished_at"])
        s = [x for x in A if a <= x[0] <= b]
        good = [x[1] for x in s if x[2] == "200"]
        js = {j["site"]: float(j["elapsed_ms"]) / 1000 for j in J if j["batch"] == n and j["elapsed_ms"]}
        f = lambda k: float(p[k]) if p.get(k) not in (None, "") else None
        lg = L.get(n, {})
        out[int(n)] = dict(bundle=r["bundle"], kind=r["expected"], outcome=r["outcome"], batch_s=float(r["batch_s"]),
            job1_s=js.get("1"), job2_s=js.get("2"),
            upload="none" if not r["upload_s"] else "reused" if r.get("reused") == "True" else "uploaded",
            upload_s=float(r["upload_s"]) if r["upload_s"] else None, fpga_load_s=float(r["fpga_switch_s"]) if r["fpga_switch_s"] else None,
            status_ms=S.mean(good) if good else None, status_max_ms=max(good) if good else None, status_n=len(good), status_failed=len(s) - len(good), _status=good,
            z2_cpu=f("z2_cpu_avg_pct"), z2_ram=f("z2_ram_avg_mib"), runtime_rss=f("z2_runtime_rss_mib"),
            ctl_cpu=f("controller_cpu_avg_pct"), ctl_ram=f("controller_ram_avg_mib"), manager_rss=f("controller_manager_rss_mib"),
            sd_mib=f("sd_write_mib"), sd_ms=f("sd_ms_per_write"),
            ctl_log=float(lg["controller_log_growth"]) / 1024 if lg.get("controller_log_growth") else None,
            z2_log=float(lg["z2_log_growth"]) / 1024 if lg.get("z2_log_growth") else None)
    return out


D = {}
for s, o, _ in STAGES:
    D[s] = dict(new=load(f"{RAW}/{s}", f"{RAW}/{s}/log-growth.csv"), daa=load(f"{DAA}/{s}", f"{DAA}/{s}/log-growth.csv"),
                e4c=load(f"{E4C}/{o}", f"{RAW}/baseline/log-growth-{o}.csv"))
    for n, r in D[s]["new"].items():
        for v in ("daa", "e4c"):
            assert n not in D[s][v] or D[s][v][n]["bundle"] == r["bundle"], (s, n, v)
SUB = {(s, int(n)): [x for x in rows(f"{RAW}/{s}/submits.csv") if x["batch"] == n] for s, *_ in STAGES for n in {x["batch"] for x in rows(f"{RAW}/{s}/submits.csv")}}
METRICS = [  # key, name, digits, usable for 30 and 63 of daa002aa4
    ("batch_s", "Total Batch Time (s)", 2, 0), ("job1_s", "Job Programming Time, Site 1 (s)", 2, 0), ("job2_s", "Job Programming Time, Site 2 (s)", 2, 0),
    ("upload_s", "Upload step (s)", 2, 1), ("fpga_load_s", "FPGA load (s)", 2, 1), ("status_ms", "STATUS, average (ms)", 1, 0), ("status_max_ms", "STATUS, max (ms)", 1, 0),
    ("z2_cpu", "Z2 CPU (%)", 1, 0), ("z2_ram", "Z2 RAM (MiB)", 1, 0), ("runtime_rss", "Z2 Runtime RSS (MiB)", 1, 0), ("ctl_cpu", "Controller CPU (%)", 2, 0),
    ("ctl_ram", "Controller RAM (MiB)", 0, 0), ("manager_rss", "Controller Manager RSS (MiB)", 1, 0), ("sd_mib", "SD writes (MiB)", 2, 0), ("sd_ms", "SD time per write (ms)", 1, 0),
    ("ctl_log", "Controller log growth (KiB)", 1, 1), ("z2_log", "Z2 log growth (KiB, about)", 1, 1)]


def usable(s, v, n, k):
    """May this Batch of version v be compared? Log growth of 30 and 63 is listed, never averaged."""
    r = D[s][v].get(n)
    return r is not None and r.get(k) is not None and not (v == "daa" and s == "R2" and n in (30, 63) and not dict((m[0], m[3]) for m in METRICS)[k])


made, out = {}, []
say = lambda *x: out.extend(x)
head = ["stage", "batch", "bundle", "fpga", "type", "outcome", "submission_timeouts", "submission_found", "upload_new", "upload_daa", "upload_e4c", "status_n", "status_failed"] + [f"{k}_{v}" for k, *_ in METRICS for v in ("new", "daa", "e4c")]
f = io.StringIO(newline=""); w = csv.writer(f); w.writerow(head)
for s, *_ in STAGES:
    for n, r in D[s]["new"].items():
        u = [x for x in SUB[s, n] if x["result"].startswith("UNANSWERED")]
        w.writerow([s, n, r["bundle"], "FPGA-" + FP[r["bundle"]], r["kind"], r["outcome"], len(u), sum(x["result"] == "UNANSWERED_FOUND" for x in u), r["upload"],
                    *[D[s][v][n]["upload"] if n in D[s][v] else "BASELINE UNAVAILABLE" for v in ("daa", "e4c")], r["status_n"], r["status_failed"]]
                   + [(f"{D[s][v][n][k]:.3f}" if usable(s, v, n, k) else "" if v == "new" or (n in D[s][v] and r[k] is None) else "BASELINE UNAVAILABLE") for k, *_ in METRICS for v in ("new", "daa", "e4c")])
made["per-batch.csv"] = f.getvalue()


def upper(k, n):
    lo, hi = 0.0, 1.0
    for _ in range(80):
        p = (lo + hi) / 2
        lo, hi = (p, hi) if sum(math.comb(n, i) * p**i * (1 - p)**(n - i) for i in range(k + 1)) > .05 else (lo, p)
    return 100 * lo


J = [dict(stage=s, **j) for s, *_ in STAGES for j in rows(f"{RAW}/{s}/jobs.csv")]
B = [r for s, *_ in STAGES for r in D[s]["new"].values()]
say("# Statistics", "", "Generated by `make_statistics.py` from the raw archives. **new** is `2e0798eb3`, **daa** is `daa002aa4`, **e4c** is `e4c36f0ac` (520-Batch baseline).",
    "Same Bundle order and Sites. Percentiles are nearest rank. Every value of every Batch is in `data/per-batch.csv`.", "", "## Outcomes", "", "| | Count | Not PASS | Rate | 95% upper limit |", "|---|---|---|---|---|")
for name, n, k in (("Jobs", len(J), sum(j["outcome"] != "PASS" for j in J)), ("Batches", len(B), sum(b["outcome"] != "PASS" for b in B))):
    say(f"| {name} | {n} | {k} | {100*k/n:.2f}% | {upper(k, n):.2f}% |")
say("", f"First-attempt PASS: {sum(j['first_outcome']=='PASS' for j in J)} of {len(J)}. SAFE_OFF verified: {sum(j['safe_off']=='True' for j in J)}. Readback equal to the firmware: {sum(j['firmware_sha256']==j['readback_sha256'] for j in J)}. "
    f"Retries: {sum(int(j['attempts'])-1 for j in J)}. STATUS queries failed during Batches: {sum(b['status_failed'] for b in B)} of {sum(b['status_failed']+b['status_n'] for b in B)}.", "")
X = [dict(stage=s, **x) for s, *_ in STAGES for x in rows(f"{RAW}/{s}/submits.csv")]
say("## Job submission", "", "| Stage | Jobs | Answered | HTTP timeout, found by Job ID | HTTP timeout, not found | Sent more than once |", "|---|---|---|---|---|---|")
for s, *_ in STAGES:
    v = [x for x in X if x["stage"] == s]
    c = lambda r: sum(x["result"] == r for x in v)
    assert c("ANSWERED") + c("UNANSWERED_FOUND") + c("UNANSWERED_NOT_FOUND") == len(v)
    say(f"| {s} | {len(v)} | {c('ANSWERED')} | {c('UNANSWERED_FOUND')} | {c('UNANSWERED_NOT_FOUND')} | {sum(int(x['submissions'])>1 for x in v)} |")
say("")


def table(s, pairs):
    """pairs: (name, digits, {version: values}, note)"""
    say("| Metric | Compared | Version | n | Average | P50 | P95 | P99 | Min | Max | Change of the average |", "|" + "---|" * 11)
    for name, d, old, a, b in pairs:
        if not a or not b:
            say(f"| {name} | {old} | | {len(b)} / {len(a)} | too few | | | | | | |"); continue
        g = lambda z: " | ".join(f"{x:.{d}f}" for x in (S.mean(z), q(z, .5), q(z, .95), q(z, .99), min(z), max(z)))
        m = S.mean(b) - S.mean(a)
        say(f"| {name} | {old} | {old} | {len(a)} | {g(a)} | |", f"| | | new | {len(b)} | {g(b)} | {m:+.{d}f} ({100*m/S.mean(a):+.1f}%) |")


KIND = (("all", None), ("Bundle change + FPGA load", "switch"), ("Bundle change only", "reuse"), ("same Bundle", "same-bundle"))
for s, _, title in STAGES:
    say(f"## {title}", "")
    N = D[s]["new"]
    for v in ("daa", "e4c"):
        O, pairs = D[s][v], []
        ok = lambda n, k: usable(s, v, n, k) and usable(s, "new", n, k) and not (v == "daa" and s == "R2" and n in (30, 63) and k in ("ctl_log", "z2_log"))
        def both(k, cond=lambda n: True):
            c = [n for n in N if ok(n, k) and cond(n)]
            return [O[n][k] for n in c], [N[n][k] for n in c]
        for name, kind in KIND: pairs.append((f"Total Batch Time (s), {name}", 2, v, *both("batch_s", lambda n: kind in (None, N[n]["kind"]))))
        for site in ("1", "2") if s == "R2" else ("1",):
            for size, bs in (("18,768 B", "AD"), ("62,800 B", "BC")): pairs.append((f"Job Programming Time (s), Site {site}, {size}", 2, v, *both(f"job{site}_s", lambda n: N[n]["bundle"] in bs)))
        pairs.append(("Upload step (s), all", 2, v, *both("upload_s")))
        for how in ("reused", "uploaded"): pairs.append((f"Upload step (s), {how} in both", 2, v, *both("upload_s", lambda n: O[n]["upload"] == N[n]["upload"] == how)))
        pairs.append(("FPGA load (s), all", 2, v, *both("fpga_load_s")))
        for im in "AB": pairs.append((f"FPGA load (s), FPGA-{im}", 2, v, *both("fpga_load_s", lambda n: FP[N[n]["bundle"]] == im)))
        c = [n for n in N if ok(n, "status_ms")]
        pairs.append(("STATUS (ms), every sample", 1, v, [x for n in c for x in O[n]["_status"]], [x for n in c for x in N[n]["_status"]]))
        for k, name, d, _ in METRICS[7:]:
            pairs.append((name + (", all" if k == "sd_mib" else ""), d, v, *both(k)))
            if k == "sd_mib": pairs.append(("SD writes (MiB), same upload method in both", 2, v, *both(k, lambda n: O[n]["upload"] == N[n]["upload"])))
        c = [n for n in N if ok(n, "batch_s")]
        say(f"### new against {v}: {len(c)} equal Batches", "")
        table(s, pairs)
        a, b = sum(O[n]["batch_s"] for n in c), sum(N[n]["batch_s"] for n in c)
        say("", f"Sum of Batch times {a:.0f} s → {b:.0f} s ({100*(b/a-1):+.1f}%). Uploads {sum(O[n]['upload']=='uploaded' for n in c)} → {sum(N[n]['upload']=='uploaded' for n in c)}, reused {sum(O[n]['upload']=='reused' for n in c)} → {sum(N[n]['upload']=='reused' for n in c)}. SD writes {sum(O[n]['sd_mib'] for n in c):.0f} → {sum(N[n]['sd_mib'] for n in c):.0f} MiB.", "")
    if s == "R2":
        say("### Trend in this run, average of each 20 Batches", "", "| Metric | 1–20 | 21–40 | 41–60 | 61–80 |", "|---|---|---|---|---|")
        for k, name, d, _ in METRICS:
            if k in ("z2_ram", "runtime_rss", "manager_rss", "sd_ms", "status_ms", "z2_cpu"): say(f"| {name} | " + " | ".join(f"{S.mean(N[n][k] for n in range(i, i+20)):.{d}f}" for i in (1, 21, 41, 61)) + " |")
        say("")
say("## Job state write latency", "", "`write_state_ms` of every Job, from the Z2 log. For daa002aa4 this includes the two Jobs of Batch 30.", "", "| Version | Stage | Jobs | P50 | P95 | P99 | Max | Over 1,000 ms |", "|---|---|---|---|---|---|---|---|")
for v, root in (("daa", DAA), ("new", RAW)):
    W = rows(root + "/write-state-latency.csv")
    for s, *_ in STAGES:
        x = [float(r["write_state_ms"]) for r in W if r["stage"] == s]
        say(f"| {v} | {s} | {len(x)} | {q(x,.5):.1f} | {q(x,.95):.1f} | {q(x,.99):.1f} | {max(x):.1f} | {sum(y>1000 for y in x)} |")
say("| e4c | S1, S3 | | BASELINE UNAVAILABLE here | | | | |", "", "## Idle, 180 s each", "", "The last 32 s of the final window are left out: the Z2 log was copied during them.", "", "| Window | Z2 CPU % | Z2 RAM MiB | Z2 Runtime RSS MiB | Controller CPU % | Controller RAM GiB | Manager RSS MiB | STATUS ms (n) |", "|---|---|---|---|---|---|---|---|")
for d, name in (("idle-before", "before the deployment, `daa002aa4`"), ("idle-after", "after the deployment"), ("idle-final", "after the test")):
    end = ts(open(f"{RAW}/{d}/run.txt").readline().split()[1].replace("Z", "+00:00")) + (155 if d == "idle-final" else 1e6)
    off = -7.3
    raw = [l.strip().split(",") for l in open(f"{RAW}/{d}/z2-samples.csv")]
    z = [x for x in raw if x[0] == "S" and len(x) == 16 and float(x[2]) >= 0 and float(x[1]) - off < end]
    rs = [int(x[5]) / 1024 for x in raw if x[0] == "P" and x[2] == "server" and float(x[1]) - off < end]
    c = [r for r in rows(f"{RAW}/{d}/controller-system.csv") if float(r["wall_s"]) < end]
    L = [float(r["ms"]) for r in rows(f"{RAW}/{d}/extra-node-latency.csv") if float(r["wall"]) < end]
    m = [int(r["rss_kb"]) / 1024 for r in rows(f"{RAW}/{d}/controller-process.csv") if r["name"] == "manager" and int(r["rss_kb"]) > 30000 and float(r["wall_s"]) < end]
    say(f"| {name} | {S.mean(float(x[2]) for x in z):.2f} | {S.mean((int(x[3])-int(x[4]))/1024 for x in z):.1f} | {S.mean(rs):.1f} | {S.mean(float(x['cpu_pct_of_all_cores']) for x in c if x['cpu_pct_of_all_cores']):.2f} | {S.mean((int(x['MemTotal_kb'])-int(x['MemAvailable_kb']))/1048576 for x in c):.2f} | {S.mean(m):.0f} | {S.mean(L):.1f} ({len(L)}) |")
say("")
made["STATISTICS.md"] = "\n".join(out)
for name, data in (("jobs.csv", J), ("submits.csv", X)):
    f = io.StringIO(newline=""); w = csv.DictWriter(f, list(data[0])); w.writeheader(); w.writerows(data); made[name] = f.getvalue()
bad = 0
for name, text in made.items():
    p = os.path.join(OUT, name if name.endswith(".md") else "data/" + name)
    if CHECK:
        same = os.path.exists(p) and open(p, newline="").read() == text
        bad += not same; print("same     " if same else "DIFFERENT", name)
    else:
        os.makedirs(os.path.dirname(p), exist_ok=True); open(p, "w", newline="").write(text); print("wrote", name)
sys.exit(bool(bad))

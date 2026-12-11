#!/usr/bin/env python3
"""CBO impact reporting and bounded active evidence reuse for reviewed jobs."""
import argparse
import csv
import hashlib
import io
import json
import posixpath
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GRAPH = ".github/cbo-impact-graph.json"
OWNER = ".github/component-ownership.json"
MANIFEST = "data/device-catalog/production/icpn-v1-manifest.json"
FIELDS = ("manufacturer","icpn","family","series","base_device","package","pin_count",
          "flash_size","temperature_grade","option_suffix","cmsis_device_name",
          "existing_identifier","existing_identifier_kind","mapping_status",
          "openocd_target_config","source_type","source_reference","source_authority",
          "verification_status")
MANIFEST_KEYS = {"schema_version","catalog_id","catalog_version","status","selection_policy","sources"}
SOURCE_KEYS = {"manufacturer","family","path","row_count","git_blob_sha","sha256"}

def require(ok, message):
    if not ok:
        raise ValueError(message)

def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, stderr=subprocess.PIPE)

def blob(ref, path):
    return git("show", ref + ":" + path)

def object_json(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "duplicate JSON key")
            result[key] = value
        return result
    return json.loads(data, object_pairs_hook=unique)

def manifest(raw):
    data = object_json(raw)
    require(set(data) == MANIFEST_KEYS and data["schema_version"] == 1
            and data["catalog_id"] == "plasma-icpn" and data["status"] == "production"
            and data["selection_policy"] == "admitted_exact_manufacturer_part_number_only",
            "unsupported production manifest")
    sources = {}
    for row in data["sources"]:
        require(set(row) == SOURCE_KEYS and isinstance(row["path"], str), "source contract")
        path = posixpath.normpath(posixpath.join(posixpath.dirname(MANIFEST), row["path"]))
        require(path.startswith("data/device-catalog/") and path.endswith(".csv")
                and "\\" not in row["path"] and not row["path"].startswith("/")
                and path not in sources and type(row["row_count"]) is int
                and row["row_count"] >= 0, "ambiguous source binding")
        sources[path] = row
    require(bool(sources), "empty source set")
    return {k:v for k,v in data.items() if k != "sources"}, sources

def rows(raw, binding):
    require(hashlib.sha256(raw).hexdigest() == binding["sha256"], "source SHA256 mismatch")
    require(hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw,
                         usedforsecurity=False).hexdigest() == binding["git_blob_sha"], "blob identity mismatch")
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8"), newline=""), strict=True)
    require(tuple(reader.fieldnames or ()) == FIELDS, "canonical header mismatch")
    out = {}
    for row in reader:
        require(set(row) == set(FIELDS) and all(isinstance(v,str) for v in row.values()), "invalid CSV row")
        key = (row["manufacturer"],row["icpn"])
        require(all(key) and key not in out and row["manufacturer"] == binding["manufacturer"]
                and row["family"] == binding["family"], "invalid/duplicate identity or family")
        out[key] = row
    require(len(out) == binding["row_count"], "source row count mismatch")
    return out

def catalog_delta(old, new, read_old, read_new, changes):
    labels = {"CATALOG_DATA"}
    reasons = []
    try:
        m0,s0 = old
        m1,s1 = new
        if m0 != m1:
            labels.add("CATALOG_SCHEMA")
        if set(s0) != set(s1):
            labels.add("CATALOG_ADMISSION")
        global_keys = [set(), set()]
        changed_fields = set()
        for path in sorted(set(s0) | set(s1)):
            snapshots = []
            for index, (sources, read) in enumerate(((s0,read_old),(s1,read_new))):
                records = rows(read(path), sources[path]) if path in sources else {}
                require(not global_keys[index].intersection(records), "duplicate cross-source identity")
                global_keys[index].update(records)
                snapshots.append(records)
            a,b = snapshots
            if set(a) != set(b):
                labels.add("CATALOG_ADMISSION")
            if path in s0 and path in s1:
                if any(s0[path][k] != s1[path][k] for k in ("manufacturer","family","path")):
                    labels.add("CATALOG_ADMISSION")
            for key in a.keys() & b.keys():
                changed_fields.update(f for f in FIELDS if a[key][f] != b[key][f])
        sensitive = changed_fields - {"temperature_grade"}
        if sensitive:
            labels.add("CATALOG_ADMISSION")
        if sensitive & {"package","pin_count","flash_size","option_suffix","base_device","series"}:
            labels.add("PROGRAMMING_PROFILE")
        if sensitive & {"cmsis_device_name","existing_identifier","existing_identifier_kind","mapping_status","openocd_target_config"}:
            labels.add("ENGINE")
        reasons.append("changed canonical fields: " + ",".join(sorted(changed_fields)))
        pure = labels == {"CATALOG_DATA"} and changed_fields == {"temperature_grade"} and all(
            status == "M" and path in (set(s0) | {MANIFEST}) for status,path in changes)
        if not pure and labels == {"CATALOG_DATA"}:
            labels.add("UNKNOWN")
        return labels,pure,reasons
    except (ValueError,TypeError,KeyError,UnicodeError,csv.Error,OSError,subprocess.SubprocessError) as exc:
        return labels | {"CATALOG_SCHEMA","UNKNOWN"},False,["catalog semantic evidence unavailable: "+str(exc)]

# RAO M1/M2 physical package roots. One classifier: a relocated Python package
# is classified by its logical package path; ownership still uses the physical path.
PACKAGE_ROOTS = (("controller/manager/src/","software/python/"),
                 ("controller/storage/src/","software/python/"),
                 ("software/mock/src/","software/python/"))

# Original RAO D01-D12 CI domains (docs/architecture/repository-target-architecture.md).
# Shadow projection only: it never selects, skips or suppresses a job.
CI_DOMAIN_PATHS = (
    ("D01",("controller/web/","controller/bff/")),
    ("D02",("controller/manager/",)),
    ("D03",("data/","catalog/tools/","controller/storage/")),
    ("D04",("ps/runtime/","ps/providers/")),
    ("D05",("ps/bootstrap/","ps/utilities/install/")),
    ("D06",("ps/root/",)),
    ("D07",("tools/build/cpython/",)),
    ("D08",("tools/build/openocd/",)),
    ("D09",("pl/","tools/build/pl/")),
    ("D10",("tools/",)),
    ("D11",("demo/","software/mock/")),
    ("D12",("tests/","scripts/tests/","controller/integration/")),
)
# Retained sources outside the target roots follow their ownership component.
CI_DOMAIN_OWNERS = {
    "ppu.ps.runtime":"D04","ppu.ps.providers":"D04","ppu.ps.bootstrap":"D05","ppu.ps.install":"D05",
    "ppu.ps.root":"D06","tools.build.cpython":"D07","tools.build.openocd":"D08","tools.build.pl":"D09",
    "tools.build.native":"D10","tools.engineering":"D10","tools.diagnostics":"D10",
    "tools.diagnostics.target":"D10","tools.qualification":"D10","tools.deployment":"D10",
    "tools.packaging":"D10","ci":"D10","catalog.tools":"D03","demo.tools":"D11","tests":"D12",
}


def ci_domains(path, owner):
    domains = set()
    for domain, prefixes in CI_DOMAIN_PATHS:
        if path.startswith(prefixes) and not (domain == "D10" and path.startswith(
                ("tools/build/cpython/","tools/build/openocd/","tools/build/pl/"))):
            domains.add(domain)
    if owner in CI_DOMAIN_OWNERS:
        domains.add(CI_DOMAIN_OWNERS[owner])
    if "/tests/" in "/" + path:
        domains.add("D12")
    return sorted(domains) or ["UNMAPPED"]


def direct(path, ownership, bound):
    labels = set()
    owner = ownership.get(path)
    physical = path
    for prefix, logical in PACKAGE_ROOTS:
        if path.startswith(prefix):
            path = logical + path[len(prefix):]
            break
    if path == MANIFEST or path in bound:
        labels.add("CATALOG_DATA")
    elif path.startswith("data/device-catalog/"):
        # Research can be consumed by multiple contracts; do not infer harmlessness.
        labels.update(("CATALOG_RESEARCH","UNKNOWN"))
    if path.startswith(("data/ic-support/profiles/","data/ic-support/socket-profiles/",
                        "data/ic-support/bindings/","data/ic-support/execution-ir/",
                        "data/ic-support/schema/","data/opf/programming-routes/")):
        labels.add("PROGRAMMING_PROFILE")
    if path.startswith(("data/ic-support/admission/","release/physical-compatibility/")):
        labels.add("CATALOG_ADMISSION")
    if path.startswith(("data/ic-support/research/","data/ic-support/evidence/","data/ic-support/evidence-pack/","data/ic-support/manufacturer-baseline/")):
        labels.update(("CATALOG_RESEARCH","UNKNOWN"))
    if path in ("release/plasma-openocd-engine.json","release/plasma-openocd-engine-artifacts.json","release/openocd.json","scripts/ci/inject-plasma-openocd5088-native.py") or path.startswith(("release/openocd-qualification/","data/ic-support/target/","software/native/swd/","software/native/pin_router/")):
        labels.add("ENGINE")
    if path.startswith(("software/native/","software/python/plasma_interfaces/","software/python/native/")):
        labels.update(("RUNTIME","PS_PL_ABI"))
    if path.startswith(("software/python/plasma_server/","software/python/plasma_handlers/","software/python/plasma_opf/")):
        labels.add("RUNTIME")
    if path.startswith(("software/python/plasma_manager/","software/python/plasma_client/","software/python/plasma_web/")):
        labels.add("CONTROLLER_API")
    if path.startswith("software/python/plasma_web/"):
        # Flat module or package directory (controller/storage/src/plasma_web/<pkg>/...).
        name = path[len("software/python/plasma_web/"):].split("/",1)[0]
        if name.startswith(("device_catalog","catalog_sqlite","catalog_product_projection","legacy_device_selector")):
            labels.add("CATALOG_SCHEMA")
        if name.startswith(("backend_","catalog_engineering","catalog_promotion","family_ready","programming_qualification","route_evidence","openocd_","stm32","nxp_","microchip_","physical_compatibility","h5_","c5_")):
            labels.add("CATALOG_ADMISSION")
        if name.startswith(("runtime_","site_","controller_admission","gateway","configured_mock","shared_image")):
            labels.add("RUNTIME")
    if path.startswith("catalog/") and not path.startswith("catalog/tools/"):
        # CIDA-B Research / Qualification / Engineering Publisher root: a
        # Catalog admission input, never Controller API or Runtime.
        labels.add("CATALOG_ADMISSION")
        if path.startswith("catalog/research/"):
            labels.add("PROGRAMMING_PROFILE")
    if path.startswith("software/python/plasma_core/"):
        labels.add("SHARED")
        if path.endswith(("/ic_support.py","/manufacturer_device_basic.py")):
            labels.add("PROGRAMMING_PROFILE")
    if physical.startswith(("controller/web/","controller/bff/","controller/integration/")):
        labels.add("WEB")
    if path.startswith("pl/"):
        labels.update(("PL","PS_PL_ABI"))
    if physical.startswith(("controller/packaging/","controller/utilities/")) or path in ("release/product.json","render.yaml"):
        labels.add("DEPLOYMENT")
    if physical.startswith("ps/"):
        # PS control plane (RAO M2-01): installed on the PPU by Bootstrap.
        labels.update(("RUNTIME","DEPLOYMENT"))
    if path.startswith(("utilities/plasmactl/","software/python/config/","controller/manager/config/")) or path == "software/python/pyproject.toml":
        labels.add("SHARED")
    if path.startswith((".github/","scripts/ci/","tools/ci/","docs/archive/ci-workflows/","docs/development/")) or path == "AGENTS.md":
        labels.add("CI_GOVERNANCE")
    if path == "docs/README.md":
        labels.add("DOCUMENTATION")
    if owner:
        if owner.startswith("ppu.ps."):
            labels.update(("RUNTIME","DEPLOYMENT"))
        elif owner in ("tools.packaging","tools.deployment","controller.install"):
            labels.add("DEPLOYMENT")
        elif owner == "tools.build.pl":
            labels.add("PL")
        elif owner == "tools.build.openocd":
            labels.add("ENGINE")
        elif owner == "catalog.tools":
            labels.add("CATALOG_ADMISSION")
        elif owner == "ci":
            labels.add("CI_GOVERNANCE")
        else:
            labels.add("SHARED")
    if not labels:
        labels.add("UNKNOWN")
    return labels,owner

def closure(labels, graph):
    seen = set(labels)
    while True:
        nxt = seen | {v for u in seen for v in graph["edges"][u]}
        if nxt == seen:
            return seen
        seen = nxt


def simple_glob(pattern, value):
    """Supported subset only; slash-aware star and double-star, no negations."""
    require(isinstance(pattern,str) and pattern and not re.search(r"[!+?\[\]{}\\]",pattern),
            "unsupported GitHub glob")
    # GitHub path filters use * within a segment and ** across segments.
    pieces = re.split(r"(\*\*/|\*\*|\*)",pattern)
    return bool(re.fullmatch("".join(
        "(?:.*/)?" if p=="**/" else ".*" if p=="**" else "[^/]*" if p=="*" else re.escape(p)
        for p in pieces),value))

def trigger_eligibility(row,event,branch,action,paths):
    """Bounded static route prediction; never substitutes for Actions observations."""
    if event not in ("pull_request","push") or not branch or not paths or len(paths)>300:
        return "UNKNOWN"
    if row.get("route_parse_errors") or row.get("risks") or row.get("privilege_hints"):
        return "UNKNOWN"
    if event not in row.get("events",[]):
        return "NO_EVENT" if row.get("events") else "UNKNOWN"
    try:
        block=row["routing_yaml"].splitlines()
        require(block and block[0].strip()=="on:", "unsupported on syntax")
        current=None
        field=None
        filters={}
        for raw in block[1:]:
            if not raw.strip() or raw.lstrip().startswith("#"):
                continue
            top=re.fullmatch(r"  ([a-z_]+):\s*",raw)
            if top:
                current=top[1]
                field=None
                continue
            if current!=event:
                continue
            key=re.fullmatch(r"    (paths|branches|types):\s*(.*)",raw)
            if key:
                field=key[1]
                require(field not in filters,"duplicate filter")
                filters[field]=[]
                if key[2]:
                    value=key[2]
                    require(value.startswith("[") and value.endswith("]"),"unsupported inline filter")
                    filters[field]=[part.strip().strip("\"'") for part in value[1:-1].split(",")]
                    field=None
                continue
            item=re.fullmatch(r"      - (.+)",raw)
            require(item and field,"unsupported event filter")
            value=item[1]
            if value.startswith(("'",'"')):
                require(value[-1]==value[0],"invalid quoted filter")
                value=value[1:-1]
            require(value and " #" not in value,"unsupported filter scalar")
            filters[field].append(value)
        require(all(filters.values()),"empty filter")
        if event=="pull_request":
            if not action:
                return "UNKNOWN"
            if action not in filters.get("types",["opened","synchronize","reopened"]):
                return "NO_ACTION"
        elif "types" in filters:
            return "UNKNOWN"
        if "branches" in filters and not any(simple_glob(p,branch) for p in filters["branches"]):
            return "NO_BRANCH"
        if "paths" in filters:
            # A pattern unsupported anywhere makes the result unknown, not false.
            for p in filters["paths"]:
                simple_glob(p,"")
            if not any(simple_glob(p,path) for p in filters["paths"] for path in paths):
                return "NO_PATH"
        return "MATCH"
    except (ValueError,KeyError,TypeError,IndexError):
        return "UNKNOWN"

def active_reuse(previous, current, workflow, jobs):
    """Compare actual tested trees, not the PR merge-base diff.

    Active rollout is intentionally limited to explicitly reviewed job/path
    combinations. The broader shadow graph is not yet a skip authority.
    """
    graph = object_json((ROOT / GRAPH).read_bytes())
    policy = graph.get("active_reuse", {})
    eligible = policy.get("jobs", {}).get(workflow, [])
    if graph.get("mode") != "active" or not jobs or not set(jobs) <= set(eligible):
        return False
    if not all(re.fullmatch(r"[0-9a-f]{40}", ref or "") for ref in (previous, current)):
        return False
    raw = git("diff", "--raw", "-z", "--no-renames", previous, current).split(b"\0")
    if raw[-1] != b"" or (len(raw) - 1) % 2:
        return False
    for i in range(0, len(raw) - 1, 2):
        meta, path = raw[i].decode().split(), raw[i + 1].decode()
        if (len(meta) != 5 or meta[-1] != "M" or meta[0][1:] != "100644"
                or meta[1] != "100644" or path not in policy.get("allowed_delta_paths", {}).get(workflow, [])):
            return False
    return True


def route_comparison(result,inventory,branch,action):
    paths=[p["path"] for p in result["paths"]]
    complete_paths=bool(result.get("effective_base")) and not any(
        reason.startswith("diff or authority unavailable") for reason in result["reasons"])
    reviewed=set(result["proposed_review_only"])
    rows=[]
    for item in inventory["workflows"]:
        workflow=item["workflow"]
        eligibility=trigger_eligibility(item,result["event"],branch,action,paths) if complete_paths else "UNKNOWN"
        # Never count a workflow already excluded by today's native path filter.
        disposition="REVIEW_ONLY" if workflow in reviewed and eligibility=="MATCH" else "PRESERVE"
        rows.append({"workflow":workflow,"static_eligibility":eligibility,"disposition":disposition})
    result["route_comparison"]=rows
    result["proposed_review_only"]=[r["workflow"] for r in rows if r["disposition"]=="REVIEW_ONLY"]
    result["native_filter_exclusions"]=[r["workflow"] for r in rows if r["workflow"] in reviewed and
                                      r["static_eligibility"] in ("NO_EVENT","NO_ACTION","NO_BRANCH","NO_PATH")]
    result["route_prediction_limits"]="Static subset; no proof of GitHub scheduling, 300-file truncation, event-base identity or safe job suppression. Unknown and protected routes remain preserved."
    return result

def analyze(base, head, graph, inventory, event="pull_request", branch=None, action=None):
    result = {"schema":"plasma.cbo-impact-shadow.v1","mode":"shadow","skip_authorized":False,
              "base":base,"head":head,"event":event,"branch":branch,"action":action,"paths":[],"direct":[],"closure":[],"data_only_candidate":False,
              "reasons":[],"proposed_review_only":[],"preserve":[],"required_validation":[]}
    live = {r["workflow"]:r for r in inventory["workflows"]}
    require(len(live)==inventory["total"],"inventory count mismatch")
    require(set(graph["edges"]) == set(graph["evidence"]), "graph evidence coverage")
    require(all(v in graph["edges"] for vs in graph["edges"].values() for v in vs),"invalid edge")
    for routes in graph["routes"].values():
        for workflow, jobs in routes.items():
            require(workflow in live and ("*" in jobs or set(jobs)<=set(live[workflow]["job_ids"])),
                    "unresolved workflow/job mapping: "+workflow)
    labels = set()
    try:
        require(all(re.fullmatch(r"[0-9a-f]{40}",ref or "") for ref in (base,head)), "unavailable SHA")
        for ref in (base,head):
            require(git("rev-parse",ref+"^{commit}").decode().strip()==ref,"unavailable commit")
        require(event in ("pull_request","push"), "unsupported event")
        merge_bases = git("merge-base","--all",base,head).decode().splitlines()
        require(len(merge_bases)==1, "ambiguous merge base")
        effective = merge_bases[0]
        if event=="push":
            require(effective==base, "non-fast-forward push; review full impact")
        result["effective_base"] = effective
        raw = git("diff","--raw","-z","--no-renames",effective,head).split(b"\0")
        require(raw[-1]==b"" and (len(raw)-1)%2==0,"malformed diff")
        changes = []
        for i in range(0,len(raw)-1,2):
            meta = raw[i].decode().split()
            require(len(meta)==5,"malformed diff entry")
            path = raw[i+1].decode("utf-8")
            require(not path.startswith("/") and posixpath.normpath(path)==path,"invalid diff path")
            status = meta[-1]
            changes.append((status,path))
            result["paths"].append({"status":status,"path":path,"owners":[],"labels":["UNKNOWN"]})
            if status not in ("A","D","M") or (status=="M" and meta[0][1:] != meta[1]):
                labels.add("UNKNOWN")
            if any(mode not in ("000000","100644","100755") for mode in (meta[0][1:],meta[1])):
                labels.add("UNKNOWN")
        old,new = manifest(blob(effective,MANIFEST)),manifest(blob(head,MANIFEST))
        bound = set(old[1])|set(new[1])
        owners = []
        for ref in (effective,head):
            source = object_json(blob(ref,OWNER))
            owners.append({r["source"]:r["component"] for r in source["inventory"]})
        for index,(status,path) in enumerate(changes):
            a,owner_a = direct(path,owners[0],bound)
            b,owner_b = direct(path,owners[1],bound)
            # Ownership removal/addition is reviewed, not inferred harmless.
            if owner_a != owner_b:
                a.add("UNKNOWN")
            labels.update(a|b)
            domains = sorted(set(ci_domains(path,owner_a)) | set(ci_domains(path,owner_b)))
            if len(domains) > 1 and "UNMAPPED" in domains:
                domains.remove("UNMAPPED")
            result["paths"][index] = {"status":status,"path":path,"owners":sorted({x for x in (owner_a,owner_b) if x}),
                                    "labels":sorted(a|b),"ci_domains":domains}
        if "CATALOG_DATA" in labels:
            extra,pure,reasons = catalog_delta(old,new,lambda p:blob(effective,p),lambda p:blob(head,p),changes)
            labels.update(extra)
            result["reasons"].extend(reasons)
            result["data_only_candidate"] = pure and labels == {"CATALOG_DATA"}
        if not changes:
            labels.add("UNKNOWN")
    except (ValueError,KeyError,TypeError,UnicodeError,OSError,subprocess.SubprocessError) as exc:
        labels.add("UNKNOWN")
        result["reasons"].append("diff or authority unavailable: "+str(exc))
    expanded = closure(labels,graph)
    result["direct"],result["closure"] = sorted(labels),sorted(expanded)
    # D01-D12 projection is evidence only; routing stays on the contract graph.
    result["ci_domains"] = sorted({d for row in result["paths"] for d in row.get("ci_domains",["UNMAPPED"])})
    full = bool(expanded.intersection(graph["full_validation"]))
    result["full_validation"] = full
    required = {}
    for label in expanded:
        for workflow,jobs in graph["routes"].get(label,{}).items():
            required.setdefault(workflow,set()).update(live[workflow]["job_ids"] if "*" in jobs else jobs)
    if full:
        required = {w:set(r["job_ids"]) for w,r in live.items()}
    result["required_validation"] = [{"workflow":w,"jobs":sorted(j)} for w,j in sorted(required.items())]
    result["preserve"] = sorted(live)
    # Broad shadow candidates remain observational; manual/scheduled, privileged,
    # required, unknown routes and actual job outcomes have not been reconciled.
    if result["data_only_candidate"] and not full:
        for w in sorted(graph["review_only_candidates"]):
            if w in live and w not in required:
                result["proposed_review_only"].append(w)
    result["actual_comparison"] = "NOT_RUN: requires exact event/head observed runner jobs; never infer skips from static paths"
    return route_comparison(result,inventory,branch,action)

def self_test():
    graph = object_json((ROOT/GRAPH).read_bytes())
    require(closure({"CATALOG_DATA"},graph)=={"CATALOG_DATA","CATALOG_CONSUMER","CONTROLLER_PACKAGE"},"data closure")
    require({"ENGINE","RUNTIME","PPU_PACKAGE","CONTROLLER_PACKAGE"}<=closure({"CATALOG_ADMISSION"},graph),"admission closure")
    require({"PL","PS_PL_ABI","RUNTIME"}<=closure({"PL"},graph),"ABI closure")
    require(direct("controller/web/app/page.tsx",{},set())[0]=={"WEB"},"web class")
    require("UNKNOWN" in direct("software/web/app/page.tsx",{},set())[0],"retired web root fails closed")
    domain_regression()
    require("UNKNOWN" in direct("future/new.bin",{},set())[0],"unknown class")
    require("CI_GOVERNANCE" in direct("docs/archive/ci-workflows/a.yml",{},set())[0],"archive class")
    path="data/device-catalog/research/a.csv"
    row={k:"" for k in FIELDS};row.update(manufacturer="ST",family="F",icpn="X",temperature_grade="A")
    def fixture(r):
        stream=io.StringIO(newline="")
        writer=csv.DictWriter(stream,fieldnames=FIELDS);writer.writeheader();writer.writerow(r)
        raw=stream.getvalue().encode()
        binding={"manufacturer":"ST","family":"F","path":"../research/a.csv","row_count":1,
                 "sha256":hashlib.sha256(raw).hexdigest(),
                 "git_blob_sha":hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw,usedforsecurity=False).hexdigest()}
        return raw,({}, {path:binding})
    a,m0=fixture(row)
    b,m1=fixture(dict(row,temperature_grade="B"))
    edits=[("M",path),("M",MANIFEST)]
    require(catalog_delta(m0,m1,lambda p:a,lambda p:b,edits)[1],"valid data correction")
    b,m1=fixture(dict(row,openocd_target_config="changed"))
    require("ENGINE" in catalog_delta(m0,m1,lambda p:a,lambda p:b,edits)[0],"engine mapping")
    b,m1=fixture(dict(row,flash_size="64"))
    require("PROGRAMMING_PROFILE" in catalog_delta(m0,m1,lambda p:a,lambda p:b,edits)[0],"geometry")
    require("UNKNOWN" in catalog_delta(m0,m1,lambda p:a,lambda p:b+b"x",edits)[0],"integrity failure")
    require("PPU_PACKAGE" not in closure({"WEB"},graph),"unrelated PPU package")
    git_regression(graph)
    route_regression()
    print("CBO-1E shadow self-test: PASS (semantic fixtures and real Git diff)")


def git_regression(graph):
    global ROOT
    original = ROOT
    route_jobs = {}
    for routes in graph["routes"].values():
        for workflow,jobs in routes.items():
            route_jobs.setdefault(workflow,set()).update("fixture" if j=="*" else j for j in jobs)
    inventory = {"total":len(route_jobs),"workflows":[{"workflow":w,"job_ids":sorted(j)} for w,j in route_jobs.items()]}
    with tempfile.TemporaryDirectory(prefix="cbo-impact-fixture-") as temp:
        ROOT = Path(temp)
        try:
            git("init","-q")
            git("config","user.name","CBO fixture")
            git("config","user.email","fixture@example.invalid")
            path = "data/device-catalog/research/a.csv"
            def write(relative, data):
                target = ROOT / relative
                target.parent.mkdir(parents=True,exist_ok=True)
                target.write_bytes(data)
            def catalog(grade,extra=False,route=""):
                row={k:"" for k in FIELDS}
                row.update(manufacturer="ST",family="F",icpn="X",temperature_grade=grade,openocd_target_config=route)
                stream=io.StringIO(newline="")
                writer=csv.DictWriter(stream,fieldnames=FIELDS)
                writer.writeheader();writer.writerow(row)
                if extra:
                    writer.writerow(dict(row,icpn="Y"))
                raw=stream.getvalue().encode()
                source={"manufacturer":"ST","family":"F","path":"../research/a.csv","row_count":2 if extra else 1,
                        "sha256":hashlib.sha256(raw).hexdigest(),
                        "git_blob_sha":hashlib.sha1(b"blob "+str(len(raw)).encode()+b"\0"+raw,usedforsecurity=False).hexdigest()}
                m={"schema_version":1,"catalog_id":"plasma-icpn","catalog_version":"1.0.0","status":"production",
                   "selection_policy":"admitted_exact_manufacturer_part_number_only","sources":[source]}
                write(path,raw);write(MANIFEST,json.dumps(m).encode())
            def commit():
                git("add","-A");git("commit","-qm","fixture")
                return git("rev-parse","HEAD").decode().strip()
            write(OWNER,b'{"inventory":[]}')
            catalog("A")
            base=commit()
            catalog("B")
            pure=commit()
            result=analyze(base,pure,graph,inventory)
            require(result["data_only_candidate"] and not result["full_validation"]
                    and "PPU_PACKAGE" not in result["closure"]
                    and "CONTROLLER_PACKAGE" in result["closure"],"real Git data-only")
            require(len(result["paths"])==2 and not result["skip_authorized"],"real Git audit")
            catalog("B",route="new-target")
            mapped=commit()
            require("ENGINE" in analyze(pure,mapped,graph,inventory)["closure"],"mapping delta")
            catalog("B",extra=True,route="new-target")
            added=commit()
            require("CATALOG_ADMISSION" in analyze(mapped,added,graph,inventory)["closure"],"new identity")
            write("controller/web/app/page.tsx",b"export default 1;\n")
            web=commit()
            require("WEB" in analyze(added,web,graph,inventory)["closure"],"web-only")
            require("ENGINE" in analyze(pure,web,graph,inventory)["closure"],"mixed domain")
            write("future/unowned.bin",b"unknown")
            unknown=commit()
            require(analyze(web,unknown,graph,inventory)["full_validation"],"unmapped full validation")
            (ROOT/path).rename(ROOT/"data/device-catalog/research/b.csv")
            renamed=commit()
            result=analyze(unknown,renamed,graph,inventory)
            require(result["full_validation"] and {r["status"] for r in result["paths"]}=={"A","D"},"rename/delete fail closed")
            require(analyze("0"*40,renamed,graph,inventory)["full_validation"],"unavailable base")
            require(analyze(renamed,base,graph,inventory,event="push")["full_validation"],"non-fast-forward push")
        finally:
            ROOT=original


def domain_regression():
    """D01-D12: one positive path per domain, no cross-domain leakage, and relocated
    packages keep their pre-relocation contract labels (RAO M2-07)."""
    owners = {"scripts/z2-python-runtime.py":"ppu.ps.install","scripts/build-z2-python-runtime.sh":"tools.build.cpython",
              "scripts/build-plasma-openocd.sh":"tools.build.openocd","scripts/ppu_site_engine.py":"ppu.ps.runtime",
              "scripts/tests/test-ci-domain-boundaries.py":"tests"}
    positive = {
        "D01":"controller/web/app/page.tsx", "D02":"controller/manager/src/plasma_manager/server.py",
        "D03":"catalog/tools/catalog-family-delta.py", "D04":"ps/runtime/ppu_site_worker.py",
        "D05":"ps/bootstrap/ppu-bootstrap-service.py", "D06":"ps/root/ppu_privileged_source.py",
        "D07":"scripts/build-z2-python-runtime.sh", "D08":"scripts/build-plasma-openocd.sh",
        "D09":"pl/rtl/site/site_top.sv", "D10":"tools/qualification/armv7-barrier-hil-a1.py",
        "D11":"software/mock/src/plasma_server/mock_ppu/__init__.py", "D12":"scripts/tests/test-ci-domain-boundaries.py",
    }
    for domain, path in positive.items():
        got = ci_domains(path, owners.get(path))
        require(got == [domain], f"{domain} positive: {path} -> {got}")
    require(ci_domains("scripts/ppu_site_engine.py","ppu.ps.runtime")==["D04"],"retained PS source follows owner")
    require(ci_domains("controller/manager/tests/test_x.py",None)==["D02","D12"],"component-local tests")
    require(ci_domains("tools/build/pl/plasma_swd_host_build.py","tools.build.pl")==["D09"],"PL build is not D10")
    # M2-DR-01 platform directories stay in D09 with the shared RTL; no platform is a separate domain.
    for path in ("pl/7010/constraints/board_profile.tcl","pl/7020/constraints/board_profile.tcl",
                 "pl/7020/constraints/z2-swd-independent.xdc"):
        require(ci_domains(path,None)==["D09"],f"PL platform resource: {path}")
        require({"PL","PS_PL_ABI"}<=direct(path,{},set())[0],f"PL platform labels: {path}")
    require(ci_domains("future/new.bin",None)==["UNMAPPED"],"unmapped domain")
    require(ci_domains("docs/README.md",None)==["UNMAPPED"],"docs are not a build domain")
    # Relocated packages keep their contract labels; no path falls to UNKNOWN by relocation alone.
    pairs = (("software/python/plasma_manager/server.py","controller/manager/src/plasma_manager/server.py"),
             ("software/python/plasma_web/catalog_sqlite_repository.py","controller/storage/src/plasma_web/catalog_sqlite_repository/__init__.py"),
             ("software/python/plasma_server/mock_ppu.py","software/mock/src/plasma_server/mock_ppu/__init__.py"))
    for logical, physical in pairs:
        require(direct(logical,{},set())[0]==direct(physical,{},set())[0] and
                "UNKNOWN" not in direct(physical,{},set())[0],f"relocated labels: {physical}")
    require({"RUNTIME","DEPLOYMENT"}<=direct("ps/runtime/ppu_site_worker.py",{},set())[0],"PS control plane")
    require("CI_GOVERNANCE" in direct("tools/ci/component-artifact-cache.py",{},set())[0],"relocated CI tools")
    require(direct("controller/packaging/tools/control-station-release.py",{},set())[0]=={"DEPLOYMENT"},"controller packaging")
    require("WEB" not in direct("ps/bootstrap/ppu-bootstrap.py",{},set())[0],"PS is not Console")
    require(direct("controller/manager/config/manager.example.yaml",{},set())[0]=={"SHARED"},"relocated Manager config")


def route_regression():
    row={"workflow":"fpga.yml","events":["pull_request","push"],"route_parse_errors":[],
         "risks":[],"privilege_hints":[],"routing_yaml":"on:\n  pull_request:\n    paths:\n      - 'pl/**'\n  push:\n    branches: [main]\n    paths:\n      - 'pl/**'"}
    require(trigger_eligibility(row,"pull_request","main","synchronize",["data/device-catalog/a.csv"])=="NO_PATH","catalog already excluded")
    require(trigger_eligibility(row,"pull_request","main","synchronize",["pl/rtl/site/a.sv"])=="MATCH","PL path match")
    require(trigger_eligibility(row,"push","agent/x",None,["pl/rtl/a.sv"])=="NO_BRANCH","push branch")
    require(trigger_eligibility(row,"pull_request","main","closed",["pl/rtl/a.sv"])=="NO_ACTION","PR action")
    require(trigger_eligibility(row,"pull_request","main","synchronize",["pl/a"]*301)=="UNKNOWN","diff limit")
    require(trigger_eligibility(dict(row,privilege_hints=["SELF_HOSTED"]),"push","main",None,["pl/a"])=="UNKNOWN","protected")
    require(trigger_eligibility(dict(row,routing_yaml=row["routing_yaml"].replace("pl/**","!pl/**")),"push","main",None,["pl/a"])=="UNKNOWN","negative glob")
    require(simple_glob("pl/**/*.sv","pl/a.sv") and not simple_glob("pl/*.sv","pl/rtl/a.sv"),"glob semantics")
    result={"event":"pull_request","paths":[{"path":"data/device-catalog/a.csv"}],
            "effective_base":"fixture","reasons":[],"proposed_review_only":["fpga.yml"]}
    route_comparison(result,{"workflows":[row]},"main","synchronize")
    require(result["proposed_review_only"]==[] and result["native_filter_exclusions"]==["fpga.yml"],"no fictitious savings")
    # The broad shadow report has no route-control outputs; protected and unresolved
    # candidates must remain preserved even when their path would match.
    result={"event":"pull_request","paths":[{"path":"pl/a"}],"effective_base":"fixture",
            "reasons":[],"proposed_review_only":["fpga.yml"],"skip_authorized":False}
    route_comparison(result,{"workflows":[dict(row,privilege_hints=["SELF_HOSTED"])]},"main","synchronize")
    require(result["proposed_review_only"]==[] and not result["skip_authorized"]
            and result["route_comparison"][0]["disposition"]=="PRESERVE","protected route preserved")

def replay_baseline(directory,graph,inventory):
    cases=[object_json(path.read_bytes()) for path in sorted(directory.glob("pr-*.json"))]
    require({c["pr"] for c in cases}=={1595,1601,1606,1614,1653} and len(cases)==5,"incomplete historical sample")
    output=[]
    for case in cases:
        analysis=analyze(case["base"],case["head"],graph,inventory)
        observed=[]
        total=0
        for run in case["runs"]:
            require(run["head_sha"]==case["head"] and run["event"]=="pull_request" and run["status"]=="completed",
                    "baseline run identity mismatch")
            workflow=run["path"].split("/")[-1]
            candidate=workflow in analysis["proposed_review_only"]
            for job in run["jobs"]:
                elapsed=job["runner_elapsed_seconds"]
                if elapsed is not None:
                    require(type(elapsed) in (int,float) and elapsed>=0,"invalid observed duration")
                    total+=elapsed
                observed.append({"workflow":workflow,"run_id":run["id"],"job_id":job["id"],"name":job["name"],
                                 "conclusion":job["conclusion"],"runner_elapsed_seconds":elapsed,
                                 "disposition":"REVIEW_ONLY" if candidate else "PRESERVE"})
        observed_workflows={r["workflow"] for r in observed}
        output.append({"pr":case["pr"],"domain":case["domain"],"base":case["base"],"head":case["head"],
                       "base_provenance":case["base_provenance"],"analysis":analysis,
                       "observed_jobs":observed,"observed_runner_seconds":total,
                       "required_not_observed":sorted({r["workflow"] for r in analysis["required_validation"]}-observed_workflows)
                           if not analysis["full_validation"] else [],
                       "observed_candidate_seconds":sum(r["runner_elapsed_seconds"] or 0 for r in observed if r["disposition"]=="REVIEW_ONLY"),
                       "measured_saved_seconds":0,"false_skip_assessment":"NOT_VERIFIED: historical event eligibility/base and full dependency proof are not established; no skip activated"})
    return output


def archive_audit():
    """Check executable same-repository workflow references, not prose links."""
    archive=ROOT/"docs/archive/ci-workflows/cbo-1e-2026-12-04"
    live=ROOT/".github/workflows"
    archived={p.name for p in archive.iterdir() if p.suffix in (".yml",".yaml")}
    require(bool(archived),"archive missing")
    require(not archived.intersection(p.name for p in live.iterdir()),"archive/live overlap")
    # Check direct reusable-workflow calls and workflow_run references by display
    # name. Inspect local composite actions too. Dynamic/CLI callers are not
    # proved absent by this check.
    names={}
    for path in archive.iterdir():
        if path.name in archived:
            match=re.search(r"(?m)^name:\s*(.+)$",path.read_text(encoding="utf-8"))
            if match:
                names.setdefault(match[1].strip().strip("\"'"),[]).append(path.name)
    active_names=set()
    files=sorted([*live.glob("*.yml"),*live.glob("*.yaml")])
    for path in files:
        match=re.search(r"(?m)^name:\s*(.+)$",path.read_text(encoding="utf-8"))
        if match:
            active_names.add(match[1].strip().strip("\"'"))
    references=[]
    for path in files+sorted((ROOT/".github/actions").rglob("action.y*ml")):
        source=path.read_text(encoding="utf-8")
        for line in source.splitlines():
            match=re.match(r"^\s*(?:-\s*)?uses:\s*['\"]?(?:\./|physicslu/plasma/)\.github/workflows/([^@'\"\s#]+)",line)
            if match and match[1] in archived:
                references.append([str(path.relative_to(ROOT)),match[1],"reusable_workflow"])
        # A workflow_run trigger may reference a display name, not a filename.
        if re.search(r"(?m)^\s{2}workflow_run:",source):
            block=re.split(r"(?m)^\s{2}workflow_run:",source,maxsplit=1)[1]
            block=re.split(r"(?m)^  \w[\w-]*:|^\w[\w-]*:",block,maxsplit=1)[0]
            for name in sorted(set(names)-active_names):
                if name in block:
                    references.append([str(path.relative_to(ROOT)),name,"workflow_run"])
    print("CBO-1E archive caller audit:",json.dumps({"archived":len(archived),"live":len(files),
          "direct_references":references,"dynamic_cli_external_callers":"NOT_VERIFIED"},sort_keys=True))
    require(not references,"active workflow references archived definitions")

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--archive-audit",action="store_true")
    p.add_argument("--base")
    p.add_argument("--head")
    p.add_argument("--event",default="pull_request")
    p.add_argument("--branch")
    p.add_argument("--action")
    p.add_argument("--baseline-dir",type=Path)
    p.add_argument("--inventory",type=Path)
    p.add_argument("--output",type=Path)
    a=p.parse_args()
    if a.self_test:
        self_test()
        return
    if a.archive_audit:
        archive_audit()
        return
    require(a.inventory and a.output,"inventory and output required")
    graph=object_json((ROOT/GRAPH).read_bytes())
    inventory=object_json(a.inventory.read_bytes())
    result=analyze(a.base,a.head,graph,inventory,event=a.event,branch=a.branch,action=a.action)
    if a.baseline_dir:
        result["historical_replay"]=replay_baseline(a.baseline_dir,graph,inventory)
        print("CBO-1E observed baseline:",json.dumps([{"pr":x["pr"],"seconds":x["observed_runner_seconds"],
               "jobs":len(x["observed_jobs"]),"full_validation":x["analysis"]["full_validation"],
               "candidate_seconds":x["observed_candidate_seconds"],"saved_seconds":0} for x in result["historical_replay"]]))
    result["historical_regression"]="EXECUTED" if a.baseline_dir else "NOT_RUN: ordinary change; frozen baseline retained"
    a.output.write_text(json.dumps(result,indent=2,sort_keys=True)+"\n",encoding="utf-8")
    print("CBO-1E shadow:",json.dumps({k:result[k] for k in ("direct","closure","full_validation","data_only_candidate","skip_authorized","actual_comparison","native_filter_exclusions")}))

if __name__=="__main__":
    main()

#!/usr/bin/env python3
"""SHA-pinned Path 2 operator-cli: Vivado host build or V1-V3 native IP
behavioral simulation (--simulate). No device IO in either mode."""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

REPO=Path(__file__).resolve().parents[1]
PROJECT=REPO/"pl/projects/multi-protocol-native"
SETTINGS=Path("/storage/tools/xilinx/2026.1/Vivado/settings64.sh")
LICENSE=SETTINGS.parents[2]/"xic/Xilinx.lic"
BOARD_SHA="e02d6a3866b5465218f777168cdc51344ac94e07"
def git(*args,cwd=REPO):
    return subprocess.check_output(["git","--no-replace-objects",*args],cwd=cwd,
                                   text=True,timeout=20).strip()

def emit(value):
    print(json.dumps(value,sort_keys=True),flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source-sha",required=True)
    p.add_argument("--target",choices=["pynq-z2","z7-lite"],required=True)
    p.add_argument("--sites",type=int,choices=[1,2,4],required=True)
    p.add_argument("--mask",type=int,choices=range(1,16),required=True)
    p.add_argument("--preflight-only",action="store_true")
    p.add_argument("--simulate",choices=["v1","v2","v3","all","clock"],
                   help="run simulate_native.tcl (xsim, actual AMD IP models) instead of a build")
    a=p.parse_args()
    if os.geteuid()==0:
        emit({"status":"NOT_RUN","error":"ROOT_BUILD_FORBIDDEN"});return 77
    if not re.fullmatch("[a-f0-9]{40}",a.source_sha) or git("rev-parse","HEAD")!=a.source_sha or git("status","--porcelain","--untracked-files=no"):
        emit({"status":"FAIL","error":"SOURCE_PIN_OR_CLEAN_CHECK_FAILED"});return 2
    if not SETTINGS.is_file() or not LICENSE.is_file() or not os.access(LICENSE,os.R_OK):
        emit({"status":"NOT_RUN","error":"VIVADO_OR_LICENSE_UNAVAILABLE"});return 69
    if a.preflight_only:
        emit({"status":"PREFLIGHT_ONLY","source_sha":a.source_sha,"target":a.target,
              "vivado_settings_available":True,"license_file_available":True});return 0
    spec=importlib.util.spec_from_file_location("multi_verify",PROJECT/"verify_hwh.py")
    v=importlib.util.module_from_spec(spec);spec.loader.exec_module(v)
    programmable_spi = bool(a.mask&4)
    namespace = "plasma-multi-v4" if programmable_spi else "plasma-multi-v3"
    image_id=hashlib.sha256(f"{namespace}:{a.target}:{a.sites}:{a.mask}".encode()).hexdigest()[:32]
    base=REPO/"pl/build"
    base.mkdir(parents=True,exist_ok=True)
    if not base.resolve().is_relative_to(REPO.resolve()):
        emit({"status":"FAIL","error":"BUILD_DIR_OUTSIDE_WORKSPACE"});return 2
    kind=f"sim{a.simulate}-" if a.simulate else ""
    out=Path(tempfile.mkdtemp(prefix=f"multi-{kind}{a.target}-{a.sites}-{a.mask}-{a.source_sha[:12]}-",dir=base))
    receipt={"source_sha":a.source_sha,"target":a.target,"sites":a.sites,"mask":a.mask,
             "image_id":image_id,"programmable_spi":programmable_spi,"build_dir":str(out.relative_to(REPO)),"hardware_hil":"NOT_RUN",
             "board_ps_preset_verified":a.target=="pynq-z2","deployment_authorized":False}
    env={"HOME":os.environ.get("HOME","/nonexistent"),"PATH":"/usr/bin:/bin",
         "XILINXD_LICENSE_FILE":str(LICENSE),"PLASMA_TARGET":a.target,
         "PLASMA_SITE_COUNT":str(a.sites),"PLASMA_BUILD_DIR":str(out),
         "PLASMA_SOURCE_SHA":a.source_sha,"PLASMA_IMAGE_ID":image_id}
    for i,k in enumerate(v.PROTOCOLS):env["PLASMA_ENABLE_"+k.upper()]=str((a.mask>>i)&1)
    if a.target=="pynq-z2":
        helper=REPO/"pl/projects/z2-swd-gpio/prepare-board-repository.sh"
        try:
            board=Path(subprocess.check_output(["bash",str(helper)],text=True,timeout=120,stderr=subprocess.PIPE).strip()).resolve()
            if not board.is_relative_to(base.resolve()) or git("rev-parse","HEAD",cwd=board)!=BOARD_SHA or git("status","--porcelain","--untracked-files=no",cwd=board):
                raise ValueError("BOARD_SHA_OR_PATH_MISMATCH")
        except (OSError,ValueError,subprocess.SubprocessError):
            emit(dict(receipt,status="NOT_RUN",error="PINNED_BOARD_REPO_UNAVAILABLE"));return 69
        env["PLASMA_BOARD_REPO"]=str(board);receipt["board_files_sha"]=BOARD_SHA
        receipt["board_file_hashes"]={x:v.sha(board/"pynq-z2/A.0"/x) for x in ("board.xml","preset.xml","part0_pins.xml")}
    else:
        receipt["board_preset_limitation"]="Z7-LITE R11 candidate PL mapping; DDR/MIO preset not validated"
    if a.simulate == "clock":
        if a.sites != 1 or a.mask != 4:
            emit(dict(receipt,status="NOT_RUN",error="CLOCK_POC_REQUIRES_ONE_SPI_SITE"));return 69
        return simulate_clock(out,env,receipt,v)
    if a.simulate:
        env["PLASMA_SIM_SUITE"]=a.simulate
        return simulate(a,out,env,receipt,v,image_id)
    log=out/"vivado.log"
    rc=2
    try:
        with log.open("wb") as stream:
            proc=subprocess.run(["bash","-c",'set -e; source "$1"; exec vivado -mode batch -notrace -nolog -nojournal -source "$2"',
                "plasma-multi",str(SETTINGS),str(PROJECT/"build_bitstream.tcl")],
                cwd=out,env=env,stdout=stream,stderr=subprocess.STDOUT,timeout=1500)
        rc=proc.returncode
    except subprocess.TimeoutExpired:
        receipt["error"]="VIVADO_TIMEOUT_STARTED"
    except OSError:
        receipt["error"]="VIVADO_LAUNCH_FAILED"
    receipt["vivado_exit_code"]=rc
    if log.is_file() and log.stat().st_size:
        receipt["log_sha256"]=v.sha(log)
        lines=log.read_text(errors="replace").splitlines()
        receipt["diagnostics"]=[l[:400] for l in lines if l.startswith(("ERROR:","CRITICAL WARNING:","MULTI_","Vivado v"))][-25:]
    report_dir=out/"reports"
    receipt["report_hashes"]={f.name:v.sha(f) for f in report_dir.glob("*.rpt") if f.stat().st_size}
    for name in ("synth_utilization.rpt","utilization.rpt","timing_summary.rpt"):
        path=report_dir/name
        if path.is_file():
            receipt[name]=[l[:200] for l in path.read_text(errors="replace").splitlines()
                           if any(s in l for s in ("Slice LUTs","Slice Registers","Block RAM Tile","DSPs","Bonded IOB","BUFG","WNS(ns)","TNS(ns)","WHS(ns)","THS(ns)"))][:30]
    if rc!=0:
        emit(dict(receipt,status="FAIL",error=receipt.get("error","VIVADO_BUILD_FAILED")));return 2
    try:
        d=out/"artifacts";bit=d/"system_wrapper.bit";hwh=d/"system.hwh"
        mapped=v.verify(hwh,a.sites,a.mask,image_id,a.source_sha,programmable=programmable_spi)
        binary=d/"system_wrapper.bin";binary.write_bytes(v.bit_to_bin(bit.read_bytes(),a.target))
        receipt["artifact_hashes"]={f.name:v.sha(f) for f in (bit,hwh,binary)}
        receipt["address_map"]={k:{"base":hex(x[0]),"bytes":x[1]} for k,x in mapped.items()}
        receipt["reserved_address_map"]={k:{"base":hex(x[0]),"bytes":x[1],"present":k in mapped}
                                         for k,x in v.address_map(4,15,programmable=programmable_spi).items()}
        receipt["enabled_protocols"]=[k for i,k in enumerate(v.PROTOCOLS) if a.mask&(1<<i)]
        if a.mask&4:
            receipt["spi_clock_plan"]={"fabric_hz":100000000,"local_max_hz":50000000,"upstream_async_converter":True,"spi_async_clk":False,"ratio":2,"divider_range":[1,250],"reset_divider":32,"nominal_sck_hz":781250,"measured":False}
        receipt["fpga_part"]=v.PARTS[a.target];receipt["toolchain_requested"]="Vivado 2026.1"
        receipt["xdc_sha256"]=v.sha(out/"board.xdc")
        # Deliberately non-deployable engineering manifest. Root image schema
        # and runtime admission remain unchanged and out of Phase 1 scope.
        receipt["schema"]="plasma.fpga.multi_protocol.host_build.v1"
        receipt["status"]="HOST_BUILD_OUTPUT_REVIEW_REQUIRED"
        manifest=d/"plasma-image-manifest.json";manifest.write_text(json.dumps(receipt,indent=2,sort_keys=True)+"\n")
        receipt["manifest_sha256"]=v.sha(manifest)
        (d/"SHA256SUMS").write_text("".join(f"{v.sha(x)}  {x.name}\n" for x in (bit,hwh,binary,manifest)))
        receipt["sha256sums_sha256"]=v.sha(d/"SHA256SUMS")
        # Trusted Path 2 already uploads *.rpt; exact hash-index bytes, not a signoff claim.
        (out/"reports"/"artifact_sha256.rpt").write_bytes((d/"SHA256SUMS").read_bytes())
        # Exercise the existing Root/Bundle verifier on actual programmable
        # PYNQ-Z2 build output. This is offline evidence, not load authority.
        if programmable_spi and a.target == "pynq-z2":
            bundle_receipt = v.fpga_bundle(out, a.source_sha, a.sites, a.mask,
                                           d/"host-verified-fpga.bundle")
            if bundle_receipt.get("deployment_authorized") is not False:
                raise ValueError("HOST_BUNDLE_AUTHORITY_INVALID")
            receipt["root_bundle_verification"] = bundle_receipt
            (report_dir/"root_bundle_validation.rpt").write_text(
                json.dumps(bundle_receipt, indent=2, sort_keys=True)+"\n")
    except (OSError,ValueError,IndexError,KeyError) as exc:
        emit(dict(receipt,status="FAIL",error=str(exc)[:500]));return 2
    emit(receipt);return 0
def simulate(a,out,env,receipt,v,image_id):
    """Run the V1-V3 testbench; PASS only on the testbench's own verdict."""
    receipt.update(schema="plasma.fpga.multi_protocol.native_sim.v1",suite=a.simulate,
                   simulator="xsim (Vivado 2026.1)",ps_boundary="AMD processing_system7_vip M_AXI_GP0",
                   hardware_hil="NOT_RUN")
    log=out/"vivado.log"
    rc=2
    try:
        with log.open("wb") as stream:
            proc=subprocess.run(["bash","-c",'set -e; source "$1"; exec vivado -mode batch -notrace -nolog -nojournal -source "$2"',
                "plasma-multi-sim",str(SETTINGS),str(PROJECT/"simulate_native.tcl")],
                cwd=out,env=env,stdout=stream,stderr=subprocess.STDOUT,timeout=1650)
        rc=proc.returncode
    except subprocess.TimeoutExpired:
        receipt["error"]="VIVADO_SIM_TIMEOUT_STARTED"
    except OSError:
        receipt["error"]="VIVADO_LAUNCH_FAILED"
    receipt["vivado_exit_code"]=rc
    sims=list(out.glob("project/*.sim/sim_1/behav/xsim/simulate.log"))
    reports=out/"reports";reports.mkdir(exist_ok=True)
    text=sims[0].read_text(errors="replace") if len(sims)==1 else ""
    lines=text.splitlines()
    if text:
        # Trusted Path 2 uploads *.rpt and *.log; keep the exact simulator log.
        (reports/f"native_sim_{a.simulate}.rpt").write_text(text)
        receipt["simulate_log_sha256"]=v.sha(sims[0])
    if log.is_file():
        receipt["log_sha256"]=v.sha(log)
        vl=log.read_text(errors="replace").splitlines()
        receipt["ip_inventory"]=[l[len("MULTI_SIM_IP "):][:200] for l in vl if l.startswith("MULTI_SIM_IP ")]
        receipt["diagnostics"]=[l[:300] for l in vl if l.startswith(("ERROR:","MULTI_"))][-20:]
    result=[l for l in lines if l.startswith("NATIVE_SIM_RESULT ")]
    summary=[l for l in lines if l.startswith("NATIVE_SIM_SUMMARY ")]
    fails=[l[:300] for l in lines if l.startswith("NATIVE_SIM_FAIL")]
    fatal=[l[:300] for l in lines if l.startswith(("Fatal:","FATAL","ERROR:"))]
    receipt["checks"]=[l[:200] for l in lines if l.startswith(("NATIVE_SIM_CHECK","NATIVE_SIM_SUITE","NATIVE_SIM_CONFIG","NATIVE_SIM_COMMON"))]
    receipt["summary"]=summary[-1] if summary else None
    receipt["failures"]=fails[:40]
    receipt["fatal"]=fatal[:10]
    ids=dict(l.split()[1].split("=",1) for l in lines if l.startswith("NATIVE_SIM_COMMON "))
    identity_ok=ids.get("image_id")==image_id and ids.get("build_id")==a.source_sha[:32]
    receipt["common_identity_matches"]=identity_ok
    ok=(rc==0 and result==["NATIVE_SIM_RESULT PASS"] and not fails and not fatal and identity_ok)
    receipt["status"]="SIM_PASS" if ok else "FAIL"
    if not ok:
        receipt.setdefault("error","NATIVE_SIM_FAILED")
    emit(receipt)
    return 0 if ok else 2

def simulate_clock(out,env,receipt,v):
    """Isolated native AMD clock PoC; no product image or hardware."""
    log=out/"vivado.log"
    rc=2
    try:
        with log.open("wb") as stream:
            proc=subprocess.run(["bash","-c",'set -e; source "$1"; exec vivado -mode batch -notrace -nolog -nojournal -source "$2"',
                "plasma-spi-clock",str(SETTINGS),str(PROJECT/"simulate_spi_clock.tcl")],
                cwd=out,env=env,stdout=stream,stderr=subprocess.STDOUT,timeout=1650)
        rc=proc.returncode
    except (subprocess.TimeoutExpired,OSError) as exc:
        receipt["error"]=type(exc).__name__
    reports=out/"reports";reports.mkdir(exist_ok=True)
    sims=list(out.glob("project/*.sim/sim_1/behav/xsim/simulate.log"))
    text=sims[0].read_text(errors="replace") if len(sims)==1 else ""
    lines=text.splitlines()
    if text:
        (reports/"spi_clock_native.rpt").write_text(text)
        receipt["simulate_log_sha256"]=v.sha(sims[0])
    receipt["vivado_exit_code"]=rc
    if log.is_file():
        receipt["log_sha256"]=v.sha(log)
        receipt["diagnostics"]=[s[:300] for s in log.read_text(errors="replace").splitlines()
                                if s.startswith(("ERROR:","CRITICAL WARNING:","SPI_CLOCK_"))][-20:]
    checks=[s for s in lines if s.startswith("SPI_CLOCK_NATIVE_CHECK ")]
    receipt["checks"]=checks
    expected={(250,0),(32,0),(32,1),(32,2),(32,3),(25,0),(5,0),(1,0),(2,3)}
    observed={(int(m[1]),int(m[2])) for s in checks
              if (m:=re.fullmatch(r"SPI_CLOCK_NATIVE_CHECK div=(\d+) mode=(\d+) jedec=ffef4016 edges=\d+",s))}
    passed=(rc==0 and lines.count("SPI_CLOCK_NATIVE_RESULT PASS")==1
            and observed==expected and len(checks)==10
            and not any(s.startswith(("Fatal:","FATAL","ERROR:")) for s in lines))
    receipt.update(schema="plasma.fpga.spi_clock.native_poc.v1",suite="clock",
                   status="SIM_PASS" if passed else "FAIL")
    emit(receipt)
    return 0 if passed else 2

if __name__=="__main__":
    sys.exit(main())

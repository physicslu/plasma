#!/usr/bin/env python3
"""SHA-pinned Path 2 operator-cli: Vivado host build only, no device IO."""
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
    image_id=hashlib.sha256(f"plasma-multi-v1:{a.target}:{a.sites}:{a.mask}".encode()).hexdigest()[:32]
    base=REPO/"pl/build"
    base.mkdir(parents=True,exist_ok=True)
    if not base.resolve().is_relative_to(REPO.resolve()):
        emit({"status":"FAIL","error":"BUILD_DIR_OUTSIDE_WORKSPACE"});return 2
    out=Path(tempfile.mkdtemp(prefix=f"multi-{a.target}-{a.sites}-{a.mask}-{a.source_sha[:12]}-",dir=base))
    receipt={"source_sha":a.source_sha,"target":a.target,"sites":a.sites,"mask":a.mask,
             "image_id":image_id,"build_dir":str(out.relative_to(REPO)),"hardware_hil":"NOT_RUN",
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
                           if any(s in l for s in ("Slice LUTs","Slice Registers","Block RAM Tile","DSPs","Bonded IOB","WNS(ns)","TNS(ns)","WHS(ns)","THS(ns)"))][:30]
    if rc!=0:
        emit(dict(receipt,status="FAIL",error=receipt.get("error","VIVADO_BUILD_FAILED")));return 2
    try:
        d=out/"artifacts";bit=d/"system_wrapper.bit";hwh=d/"system.hwh"
        mapped=v.verify(hwh,a.sites,a.mask,image_id,a.source_sha)
        binary=d/"system_wrapper.bin";binary.write_bytes(v.bit_to_bin(bit.read_bytes(),a.target))
        receipt["artifact_hashes"]={f.name:v.sha(f) for f in (bit,hwh,binary)}
        receipt["address_map"]={k:{"base":hex(x[0]),"bytes":x[1]} for k,x in mapped.items()}
        receipt["reserved_address_map"]={k:{"base":hex(x[0]),"bytes":x[1],"present":k in mapped}
                                         for k,x in v.address_map(4,15).items()}
        receipt["enabled_protocols"]=[k for i,k in enumerate(v.PROTOCOLS) if a.mask&(1<<i)]
        if a.mask&4:
            receipt["spi_clock_plan"]={"axi_hz":100000000,"reference_hz":50000000,"async_clk_cdc":True,"ratio":64,"nominal_sck_hz":781250,"measured":False}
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
    except (OSError,ValueError,IndexError,KeyError) as exc:
        emit(dict(receipt,status="FAIL",error=str(exc)[:500]));return 2
    emit(receipt);return 0
if __name__=="__main__":
    sys.exit(main())

"""Windows-only dedicated source launch using the shipped native mock supervisor."""
import argparse
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

SHA="e9fa84989c961a63958161c4e19a2eef7addb777"  # E6 A5: accepted local HEAD (P1+P2a)
parser=argparse.ArgumentParser()
parser.add_argument("--repo",type=Path,required=True)
parser.add_argument("--work",type=Path,required=True,help="fresh non-production directory")
parser.add_argument("--catalog",type=Path,required=True,help="Product SQLite published from the pinned source")
parser.add_argument("--manager-port",type=int,default=18180)
args=parser.parse_args()
root=args.repo.resolve()
work=args.work.resolve()
db=args.catalog.resolve(strict=True)
if (sys.platform!="win32" or sys.prefix==sys.base_prefix or
    Path(sys.prefix).name!=".pal-rca-venv"):
    parser.error("requires Windows and disposable .pal-rca-venv")
commit=subprocess.check_output(["git","-C",str(root),"rev-parse","HEAD"],text=True).strip()
if commit!=SHA: parser.error("pin this source launcher to "+SHA)
if work.is_relative_to(Path(os.environ["ProgramData"]).resolve()):
    parser.error("never use installed/ProgramData state")
work.mkdir(parents=True,exist_ok=False)
state=work/"state";state.mkdir()
cfg=work/"manager.yaml"
cfg.write_text(json.dumps({"manager":{"host":"127.0.0.1","port":args.manager_port,
    "request_timeout_s":2.0,"poll_interval_s":2.0,
    "observation_db_path":str(state/"manager-observations.sqlite3"),
    "registry_state_path":str(state/"manager-registry.json")},"ppus":[]}),encoding="utf-8")
(work/"mock-fleet.yaml").write_text("ppus: 8\nsites_per_ppu: 8\n",encoding="utf-8")
spec=importlib.util.spec_from_file_location("pal_rca_stage",root/"scripts"/"ppu-runtime.py")
module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module
spec.loader.exec_module(module)
plane=work/"mock-control-plane"
module.stage_control_plane(root,plane)
os.environ["PLASMA_CATALOG_SQLITE_DB"]=str(db)
os.environ["PLASMA_PROGRAMMING_ROUTES_ROOT"]=str(root/"data"/"opf"/"programming-routes")
from plasma_manager.asgi import main
from plasma_server.mock_ppu._windows_job import run_with_manager
sys.argv=[sys.argv[0],"--config",str(cfg)]
run_with_manager(main,root=work/"mock-ppu",control_plane=plane,config=str(cfg))

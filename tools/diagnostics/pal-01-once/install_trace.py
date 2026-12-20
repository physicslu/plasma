"""Install opt-in instrumentation only in the disposable RCA venv."""
from pathlib import Path
import shutil
import sys
import sysconfig
if sys.platform!="win32" or sys.prefix==sys.base_prefix or Path(sys.prefix).name!=".pal-rca-venv":
    raise SystemExit("Use only the disposable native Windows .pal-rca-venv")
site=Path(sysconfig.get_paths()["purelib"]).resolve(strict=True)
if not site.is_relative_to(Path(sys.prefix).resolve(strict=True)):
    raise SystemExit("Unexpected site-packages location")
for name in ("pal_trace.py","pal_diagnostic.pth"):
    if (site/name).exists(): raise SystemExit(f"Would overwrite {name}; use a fresh environment")
shutil.copyfile(Path(__file__).with_name("pal_trace.py"),site/"pal_trace.py")
(site/"pal_diagnostic.pth").write_text(
    'import os; os.environ.get("PAL_TRACE_DIR") and __import__("pal_trace").install()\n',
    encoding="ascii")
print("Opt-in trace installed in disposable Windows venv")

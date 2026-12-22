"""Install the PAL-01 A5 backlog switch only in the disposable Windows RCA venv (inert unless
PAL_A5_GATEWAY_BACKLOG is set; same opt-in pattern as install_trace.py)."""
from pathlib import Path
import shutil
import sys
import sysconfig
if sys.platform!="win32" or sys.prefix==sys.base_prefix or Path(sys.prefix).name!=".pal-rca-venv":
    raise SystemExit("Use only the disposable native Windows .pal-rca-venv")
site=Path(sysconfig.get_paths()["purelib"]).resolve(strict=True)
if not site.is_relative_to(Path(sys.prefix).resolve(strict=True)):
    raise SystemExit("Unexpected site-packages location")
for name in ("pal_a5_backlog.py","pal_a5_backlog.pth"):
    if (site/name).exists(): raise SystemExit(f"Would overwrite {name}; use a fresh environment")
shutil.copyfile(Path(__file__).with_name("pal_a5_backlog.py"),site/"pal_a5_backlog.py")
(site/"pal_a5_backlog.pth").write_text(
    'import os; os.environ.get("PAL_A5_GATEWAY_BACKLOG") and __import__("pal_a5_backlog").apply()\n',
    encoding="ascii")
print("Opt-in A5 backlog switch installed in disposable Windows venv")

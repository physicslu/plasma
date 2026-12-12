#!/usr/bin/env bash
set -Eeuo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
console_root="${repo_root}/controller/web/dist/standalone"
state_root="${PLASMA_RENDER_STATE_ROOT:-/tmp/plasma-render}"
run_root=""
public_port="${PORT:-10000}"
gateway_port="${PLASMA_RENDER_GATEWAY_PORT:-18080}"
server_port="${PLASMA_RENDER_SERVER_PORT:-18082}"
mock_host="${PLASMA_RENDER_MOCK_HOST:-127.0.80.1}"
manager_port="${PLASMA_RENDER_MANAGER_PORT:-18180}"
ppu_alias="render-demo-ppu"
flash_bytes="${PLASMA_RENDER_FLASH_BYTES:-1048576}"
engineering_enabled="${PLASMA_RENDER_ENGINEERING_MOCK:-1}"
catalog_dir="${PLASMA_RENDER_PRODUCT_CATALOG_DIR:-${repo_root}/controller/web/dist/product-catalog}"
mock_pid=""
manager_pid=""
console_pid=""

for port_name in public_port gateway_port server_port manager_port; do
  port_value="${!port_name}"
  if [[ ! "${port_value}" =~ ^[0-9]+$ ]] || (( port_value < 1 || port_value > 65535 )); then
    printf '[render-start] Invalid %s: %s\n' "${port_name}" "${port_value}" >&2
    exit 64
  fi
done
if [[ ! "${mock_host}" =~ ^127\.0\.80\.([1-9]|[1-9][0-9]|1[0-9][0-9]|2[0-4][0-9]|25[0-4])$ ]]; then
  printf '[render-start] Mock PPU host must stay on dedicated 127.0.80.0/24 loopback\n' >&2
  exit 64
fi
if [[ ! "${flash_bytes}" =~ ^[0-9]+$ ]] || (( flash_bytes < 1 || flash_bytes > 1048576 )); then
  printf '[render-start] Invalid PLASMA_RENDER_FLASH_BYTES: %s\n' "${flash_bytes}" >&2
  exit 64
fi
if [[ "${engineering_enabled}" != "1" ]]; then
  printf '[render-start] Public Mock settings require PLASMA_RENDER_ENGINEERING_MOCK=1\n' >&2
  exit 64
fi
if [[ "${PLASMA_RENDER_PPU_ALIAS:-${ppu_alias}}" != "${ppu_alias}" ]]; then
  printf '[render-start] Public Demo PPU alias is fixed\n' >&2
  exit 64
fi
python - "${state_root}" <<'PY'
import sys
from pathlib import Path
root = Path(sys.argv[1]).resolve()
if not root.is_relative_to(Path("/tmp")) or root == Path("/tmp"):
    raise SystemExit("[render-start] Public Demo state must stay beneath /tmp")
PY
if [[ ! -f "${console_root}/server.js" ]]; then
  printf '[render-start] Missing built Control Station runtime: %s/server.js\n' "${console_root}" >&2
  exit 69
fi
if [[ ! -f "${catalog_dir}/product.sqlite3" || ! -f "${catalog_dir}/product-revision.json" ]]; then
  printf '[render-start] Missing approved Product Catalog artifact: %s\n' "${catalog_dir}" >&2
  exit 69
fi
# Build-time source qualification is independent of runtime.
unset PLASMA_DEVICE_CATALOG_MANIFEST PLASMA_IC_SUPPORT_ROOT PLASMA_RUNTIME_EVIDENCE_ROOT
export PLASMA_PROGRAMMING_ROUTES_ROOT="${repo_root}/data/opf/programming-routes"
mock_host_last="${mock_host##*.}"
if (( mock_host_last > 247 )); then
  printf '[render-start] Eight Mock PPUs require eight consecutive loopback hosts\n' >&2
  exit 64
fi
mock_no_proxy=""
for (( index=0; index<8; index++ )); do
  mock_no_proxy+="127.0.80.$((mock_host_last + index)),"
done
export NO_PROXY="127.0.0.1,${mock_no_proxy}localhost,${NO_PROXY:-}"
export no_proxy="${NO_PROXY}"
export PLASMA_MANAGER_SSE_SERVICE_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export PLASMA_CONTROLLER_SSE_READ_TOKEN="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
if [[ -n "${RENDER_EXTERNAL_URL:-}" ]]; then
  export PLASMA_CONTROL_STATION_PUBLIC_ORIGIN="${RENDER_EXTERNAL_URL}"
fi


cleanup() {
  for pid_name in console_pid mock_pid manager_pid; do
    pid="${!pid_name}"
    if [[ -n "${pid}" ]] && kill -0 "${pid}" 2>/dev/null; then
      kill "${pid}" 2>/dev/null || true
    fi
  done
  wait "${console_pid}" "${mock_pid}" "${manager_pid}" 2>/dev/null || true
  if [[ -n "${run_root}" ]]; then
    python - "${run_root}" <<'PY'
import shutil
import sys
shutil.rmtree(sys.argv[1])
PY
  fi
}
trap cleanup EXIT
trap 'exit 0' INT TERM

mkdir -p "${state_root}"
chmod 700 "${state_root}"
run_root="$(mktemp -d "${state_root}/run.XXXXXXXX")"
mkdir -p "${run_root}/logs" "${run_root}/engineering" "${run_root}/manager-state"
export PLASMA_MOCK_RUNTIME_PROFILE_PATH="${run_root}/engineering/mock-runtime.yaml"
python - <<'PY'
import os
from pathlib import Path
from plasma_web.mock_runtime_settings import initialize_demo_settings

initialize_demo_settings(Path(os.environ["PLASMA_MOCK_RUNTIME_PROFILE_PATH"]))
PY
manager_config="${run_root}/manager.yaml"
observation_db="${run_root}/manager-observations.sqlite3"
# A missing database can be seeded only from the trusted build artifact.
# Existing state is never silently replaced or migrated.
export PLASMA_CATALOG_SQLITE_DB="${run_root}/catalog.sqlite3"
python - "${catalog_dir}" <<'PY'
import json
import os
import sys
from pathlib import Path
from plasma_web.catalog_sqlite_repository import CatalogSqliteShadowRepository
from plasma_web.catalog_sqlite_selector import resolve_catalog_icpn

artifact_root = Path(sys.argv[1])
revision = json.loads((artifact_root / "product-revision.json").read_text(encoding="utf-8"))["revision_sha256"]
artifact = artifact_root / "product.sqlite3"
CatalogSqliteShadowRepository(artifact).read_product_snapshot(expected_revision=revision)
db = Path(os.environ["PLASMA_CATALOG_SQLITE_DB"])
if not db.exists():
    CatalogSqliteShadowRepository(db).seed_product_snapshot(
        artifact, expected_revision=revision, actor="render-build-publisher")
match = resolve_catalog_icpn(str(db), "NXP", "K32L2A31VLH1A")
if match is None or match[2]["catalog_level"] != 0:
    raise SystemExit("[render-start] internal Level 0 identity missing")
PY

python - "${manager_config}" "${manager_port}" "${observation_db}" "${run_root}/manager-state/registry.json" <<'PY'
import sys
from pathlib import Path
import yaml

path, manager_port, observation_db, registry_state = sys.argv[1:]
payload = {
    "manager": {
        "host": "127.0.0.1",
        "port": int(manager_port),
        "request_timeout_s": 10.0,
        "poll_interval_s": 2.0,
        "observation_db_path": observation_db,
        "registry_state_path": registry_state,
    },
    "ppus": [],
}
Path(path).write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
PY

printf '[render-start] Starting immutable-registry Plasma Manager on 127.0.0.1:%s for %s\n' \
  "${manager_port}" "${ppu_alias}"
python -m plasma_manager.asgi --config "${manager_config}" &
manager_pid=$!

python - "${manager_pid}" "${manager_port}" <<'PY'
import os
import socket
import sys
import time

pid = int(sys.argv[1])
port = int(sys.argv[2])
deadline = time.monotonic() + 15
while time.monotonic() < deadline:
    try:
        os.kill(pid, 0)
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            break
    except OSError:
        time.sleep(0.1)
else:
    raise SystemExit("[render-start] Plasma Manager did not become ready")
PY

# The product launcher provisions a Mock-only Active Set and starts the real
# Runtime, Bootstrap and Gateway. Enrollment binds class=mock to the Manager.
printf '[render-start] Starting Built-in Mock PPU on %s:%s\n' "${mock_host}" "${gateway_port}"
mock_args=()
if [[ "${engineering_enabled}" == "1" ]]; then
  mock_args+=(--gateway-arg=--engineering-mock
              --gateway-arg=--engineering-mock-8x8
              --gateway-arg=--engineering-mock-root
              "--gateway-arg=${run_root}/engineering"
              --gateway-arg=--engineering-mock-profile
              "--gateway-arg=${PLASMA_MOCK_RUNTIME_PROFILE_PATH}"
              --gateway-arg=--engineering-mock-flash-size
              "--gateway-arg=${flash_bytes}")
fi
# RAO M2-01: the control plane is sourced from ps/; stage its flat installed layout.
control_plane="${run_root}/ppu-control-plane"
rm -rf "${control_plane}"
python "${repo_root}/scripts/ppu-runtime.py" control-plane \
  --repo-root "${repo_root}" --output-dir "${control_plane}" >/dev/null
python -m plasma_server.mock_ppu serve \
  --root "${run_root}/mock-ppu" \
  --control-plane "${control_plane}" \
  --alias "${ppu_alias}" --ppu-id "${ppu_alias}" --sites 8 --fleet-size 8 \
  --host "${mock_host}" --gateway-port "${gateway_port}" --server-port "${server_port}" \
  --manager-url "http://127.0.0.1:${manager_port}" \
  --log-dir "${run_root}/logs" "${mock_args[@]}" &
mock_pid=$!

python - "${manager_port}" "${ppu_alias}" "${mock_pid}" <<'PY'
import json
import os
import sys
import time
from urllib.error import URLError
from urllib.request import urlopen

port, alias, pid = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])
deadline = time.monotonic() + 120
expected = {alias, *(f"{alias}-{index:02d}" for index in range(2, 9))}
while time.monotonic() < deadline:
    try:
        os.kill(pid, 0)
        with urlopen(f"http://127.0.0.1:{port}/api/fleet", timeout=2) as response:
            fleet = json.load(response)
        ppus = fleet.get("ppus", [])
        if ({ppu.get("alias") for ppu in ppus} == expected and len(ppus) == 8
                and all(ppu.get("ppu_class") == "mock"
                        and ppu.get("observation", {}).get("state") == "current"
                        and (ppu.get("ppu") or {}).get("site_count") == 8
                        for ppu in ppus)):
            break
    except (OSError, URLError, TimeoutError, ValueError):
        pass
    time.sleep(0.3)
else:
    raise SystemExit("[render-start] Built-in Mock PPU enrollment did not become ready")
PY

# PR-C2: the Device Selector is owned by Plasma Manager (Console BFF ->
# Manager), never a PPU Gateway relay. Prove the customer selector contract on
# the Manager before the public Console starts.
python - "${manager_pid}" "${manager_port}" <<'PY'
import json
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

manager_pid = int(sys.argv[1])
port = int(sys.argv[2])
deadline = time.monotonic() + 120
while True:
    try:
        os.kill(manager_pid, 0)
        with urlopen(f"http://127.0.0.1:{port}/api/devices/search?q=STM32F103C8T6&limit=1", timeout=60):
            break
    except (HTTPError, URLError, TimeoutError, OSError):
        if time.monotonic() >= deadline:
            raise SystemExit("[render-start] Manager Device Selector did not become ready")
        time.sleep(0.5)

with urlopen(
    f"http://127.0.0.1:{port}/api/devices/search?q=STM32F103C8T6&limit=1",
    timeout=2,
) as response:
    selected_payload = json.loads(response.read())
results = selected_payload.get("results")
if not isinstance(results, list) or len(results) != 1:
    raise SystemExit("[render-start] IC Selector runtime contract did not return STM32F103C8T6")
result = results[0]
selected_profile = result.get("selected_profile")
if result.get("icpn") != "STM32F103C8T6" or not isinstance(selected_profile, dict):
    raise SystemExit("[render-start] IC Selector runtime contract is missing selected_profile")
if selected_profile.get("icpn") != "STM32F103C8T6":
    raise SystemExit("[render-start] IC Selector selected_profile identity mismatch")

# Public readiness checks exact commercial identities at both customer-visible
# qualification levels, not a broad NXP search with unstable result ordering.
# K32L2A31VLH1A remains the separate Level 0 exclusion check below.
for exact, family, level in (
    ("MCXA255VLH", "MCX", 1),
    ("MKL25Z128VLK4", "KL25", 2),
):
    with urlopen(
        f"http://127.0.0.1:{port}/api/devices/search?q={exact}&limit=1",
        timeout=3,
    ) as response:
        nxp_search = json.loads(response.read())
    if nxp_search.get("total_count", 0) < 1 or not nxp_search.get("results"):
        raise SystemExit(f"[render-start] customer-visible NXP search unexpectedly empty: {exact}")
    nxp_row = nxp_search["results"][0]
    if (nxp_row.get("vendor") != "NXP"
            or nxp_row.get("icpn") != exact
            or nxp_row.get("catalog_level") != level
            or nxp_row.get("family") != family):
        raise SystemExit(f"[render-start] NXP customer-selector Level {level} boundary drift: {exact}")
with urlopen(
    f"http://127.0.0.1:{port}/api/devices/search?q=K32L2A31VLH1A&limit=1",
    timeout=3,
) as response:
    nxp_l0_public = json.loads(response.read())
if nxp_l0_public.get("total_count") != 0 or nxp_l0_public.get("results"):
    raise SystemExit("[render-start] Level 0 NXP identity leaked into customer selector")
for exact, provider_id in (
    ("STM32H503CBT6", "openocd-st-h5-research"),
    ("STM32C531CBT6", "openocd-st-c5-stldr-research"),
):
    with urlopen(
        f"http://127.0.0.1:{port}/api/devices/search?q={exact}&limit=1",
        timeout=3,
    ) as response:
        source_search = json.loads(response.read())
    row = source_search.get("results", [None])[0]
    if not isinstance(row, dict) or row.get("icpn") != exact:
        raise SystemExit(f"[render-start] Source-only lookup missing for {exact}")
    candidate = row.get("backend_candidate")
    providers = row.get("backend_providers")
    source_ref = row.get("backend_source_reference")
    if (row["backend"]["mapping_status"] != "no_mapping"
            or not isinstance(candidate, dict)
            or candidate.get("provider_id") != provider_id
            or candidate.get("executable") is not False
            or candidate.get("hardware_runtime_ready") is not False
            or not isinstance(source_ref, dict)
            or source_ref.get("provider_id") != provider_id
            or not isinstance(providers, list) or len(providers) != 1
            or providers[0].get("provider_id") != provider_id
            or providers[0].get("executable") is not False
            or providers[0].get("installed_binary_sha256") is not None):
        raise SystemExit(f"[render-start] H5/C5 pinned display metadata unavailable: {exact}")
PY

export HOST="0.0.0.0"
export PORT="${public_port}"
export PLASMA_FLEET_UI_ENABLED="1"
export PLASMA_CONTROL_STATION_MODE="managed"
export PLASMA_MANAGER_API_URL="http://127.0.0.1:${manager_port}"
export PLASMA_MANAGER_PPU_ALIAS="${ppu_alias}"
export PLASMA_PUBLIC_MOCK_DEMO="1"
export PLASMA_DEPLOYMENT_IDENTITY_ENABLED="1"
export PLASMA_DEPLOYMENT_IDENTITY_SERVICE="plasma-public-demo"

printf '[render-start] Starting public Control Station Console/BFF on 0.0.0.0:%s\n' "${public_port}"
cd "${console_root}"
node "${console_root}/server.js" &
console_pid=$!

set +e
wait -n "${mock_pid}" "${manager_pid}" "${console_pid}"
service_status=$?
set -e
printf '[render-start] A Plasma demo process exited with status %s\n' "${service_status}" >&2
if (( service_status == 75 )); then
  printf '[render-start] Visitor session ended; resetting the isolated Mock stack\n' >&2
  cleanup
  run_root=""
  trap - EXIT
  exec bash "${repo_root}/demo/tools/render-start.sh"
fi
exit "${service_status}"

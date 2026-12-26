"""Run the actual release kit in a disposable network-disabled ARMv7 container.

Only the systemd / Gateway-health / Bootstrap-restart boundary is simulated.
This is software installation evidence, never a physical PPU or service PASS.
No test hook is shipped in the Kit.
"""
from __future__ import annotations

import fcntl
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
import os
import platform
import socket
import struct
import subprocess
import sys
import tempfile
from pathlib import Path


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def run(*argv):
    return subprocess.run(argv, check=True, text=True, capture_output=True).stdout


def main():
    assert platform.machine() in {"armv7", "armv7l"}
    assert os.geteuid() == 0
    assert not Path("/opt/plasma/current").exists()
    artifact = Path(sys.argv[1])
    kit_tool = load("kit_tool", Path(__file__).with_name("ppu-bootstrap-kit.py"))
    with tempfile.TemporaryDirectory(prefix="z2-clean-install-") as temporary:
        root = Path(temporary)
        kit = kit_tool.verify_kit(artifact, sidecar=Path(str(artifact) + ".sha256"),
                                  extract_to=root / "verified")
        scripts = kit.root / "scripts"
        # No real init system in Docker. Simulate only the service boundary.
        # APT package scripts may enable units but cannot start a real daemon.
        Path("/run/systemd/system").mkdir(parents=True, exist_ok=True)
        policy = Path("/usr/sbin/policy-rc.d")
        policy.write_text("#!/bin/sh\nexit 101\n")
        policy.chmod(0o755)
        # Exercise the real chronyd/chronyc protocol without NTP sources or
        # clock adjustment. Only systemd activation is simulated.
        chrony_config = root / "chrony-ci.conf"
        chrony_config.write_text(
            "port 0\ncmdport 323\nbindcmdaddress 127.0.0.1\n"
            "pidfile /run/chrony/chronyd.pid\n"
        )
        # The two APT timers start enabled, as on a fresh Ubuntu PPU (#1939).
        timers_off = root / "apt-timers-off"
        systemctl = root / "systemctl"
        systemctl.write_text(
            "#!/bin/sh\n"
            "printf 'CI systemctl fixture: %s\\n' \"$*\" >&2\n"
            "case \"$*\" in\n"
            "  'show -p LoadState,UnitFileState,ActiveState apt-daily'*.timer)\n"
            f"    if [ -e '{timers_off}' ]; then unit=disabled active=inactive; else unit=enabled active=active; fi\n"
            "    printf 'LoadState=loaded\\nActiveState=%s\\nUnitFileState=%s\\n' \"$active\" \"$unit\"; exit 0 ;;\n"
            "  'disable --now apt-daily.timer apt-daily-upgrade.timer')\n"
            f"    touch '{timers_off}'; exit 0 ;;\n"
            "  'is-active --quiet chrony.service')\n"
            "    chronyc -h 127.0.0.1 -n tracking >/dev/null 2>&1; exit $? ;;\n"
            "  'enable --no-reload plasma-bootstrap.service plasma-enroll-boot.service')\n"
            "    install -d /etc/systemd/system/multi-user.target.wants || exit 1\n"
            "    ln -sfn /etc/systemd/system/plasma-bootstrap.service /etc/systemd/system/multi-user.target.wants/plasma-bootstrap.service || exit 1\n"
            "    ln -sfn /etc/systemd/system/plasma-enroll-boot.service /etc/systemd/system/multi-user.target.wants/plasma-enroll-boot.service || exit 1\n"
            "    exit 0 ;;\n"
            "  'enable --now chrony.service')\n"
            "    install -d -m 0750 -o _chrony -g _chrony /run/chrony || exit 1\n"
            f"    chronyd -x -f '{chrony_config}' || exit 1\n"
            "    for attempt in 1 2 3 4 5; do\n"
            "      chronyc -h 127.0.0.1 -n tracking >/dev/null 2>&1 && exit 0\n"
            "      sleep 1\n"
            "    done; exit 1 ;;\n"
            "esac\n"
            "exit 0\n"
        )
        systemctl.chmod(0o755)
        # The existing backend already allows selecting its Coordinator script.
        # The wrapper delegates every production argument to the actual kit
        # Coordinator, substituting only the hardware/init health observations.
        wrapper = root / "coordinator.py"
        wrapper.write_text(
            "import importlib.util, sys\n"
            f"spec = importlib.util.spec_from_file_location('actual_coordinator', {str(scripts / 'ppu-bootstrap-deployment.py')!r})\n"
            "m = importlib.util.module_from_spec(spec); sys.modules[spec.name] = m; spec.loader.exec_module(m)\n"
            "original = m._load_installer\n"
            "def load_installer(path):\n"
            "    installer = original(path)\n"
            "    installer._health_ready = lambda host: {'gateway':'alive','execution':'ready'}\n"
            "    return installer\n"
            "m._load_installer = load_installer\n"
            "m.BootstrapRestart.after_deploy = lambda *a, **k: {'state':'not_required','reason':'CI_FIXTURE_NOT_RUN'}\n"
            "sys.exit(m.main())\n"
        )
        os.environ["PATH"] = f"{root}:{os.environ['PATH']}"
        os.environ["PLASMA_Z2_BOOTSTRAP_DEPLOYMENT"] = str(wrapper)
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        # Model only the service endpoints normally created by systemd.
        # The shipped CLI still runs its unmodified HTTP and socket checks.
        # The installer requires a non-loopback unicast IPv4 address.
        # Assign a documentation-only address to lo inside the isolated
        # network namespace; no external interface or route is introduced.
        gateway_host = "192.0.2.2"
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
            for request, address in ((0x8916, gateway_host), (0x891c, "255.255.255.255")):
                # Linux SIOCSIFADDR / SIOCSIFNETMASK; ifreq (ARMv7).
                ifreq = struct.pack("16sH2x4s8x", b"lo:plasma", socket.AF_INET,
                                    socket.inet_aton(address))
                fcntl.ioctl(control, request, ifreq)
        device = "ppu-device-" + "a" * 16

        class ReadinessFixture(BaseHTTPRequestHandler):
            def do_GET(self):
                responses = {
                    (18080, "/api/health/ready"):
                        {"ok": True, "gateway": "alive", "execution": "ready"},
                    (18080, "/api/auth/challenge"):
                        {"schema": "plasma.ppu.bootstrap-request-auth.v1",
                         "device_id": device, "nonce": "a" * 32,
                         "controller_generation": 0},
                    (18081, "/v1/status"): {"identity": {"device_id": device}},
                }
                payload = responses.get((self.server.server_port, self.path))
                if payload is None:
                    self.send_error(404)
                    return
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        servers = [HTTPServer((gateway_host, port), ReadinessFixture)
                   for port in (18080, 18081)]
        for server in servers:
            threading.Thread(target=server.serve_forever, daemon=True).start()

        # Represent the Unix socket filesystem metadata, not live services.
        # The Coordinator creates the service account before this fixture runs.
        socket_fixture = root / "socket-fixture.py"
        socket_fixture.write_text(
            "import os, pwd, grp, socket\n"
            "gid = grp.getgrnam('plasma').gr_gid\n"
            "for path, uid, mode in [('/run/plasma-server/control.sock', pwd.getpwnam('plasma').pw_uid, 0o600), "
            "('/run/plasma-runtime-activation/helper.sock', 0, 0o660)]:\n"
            "    os.makedirs(os.path.dirname(path), exist_ok=True)\n"
            "    if not os.path.exists(path):\n"
            "        sock = socket.socket(socket.AF_UNIX)\n"
            "        sock.bind(path)\n"
            "        os.chown(path, uid, gid); os.chmod(path, mode)\n"
            "        sock.close()\n"
        )
        # Exercise the real API-correlated provisioning handoff as well as
        # the normal installation. Only service/health observation is mocked.
        api_tx = "a" * 32
        wrapper.write_text(wrapper.read_text().replace(
            "sys.exit(m.main())",
            "result = m.main()\n"
            "if result == 0 and 'provision-os' in sys.argv[1:]:\n"
            "    journal = m.Journal(m.DeploymentPaths().journal).read()\n"
            f"    assert journal.state == 'verified' and journal.module == 'os-provisioning' and journal.api_transaction_id == {api_tx!r}\n"
            "elif result == 0:\n"
            f"    exec(open({str(socket_fixture)!r}).read())\n"
            "sys.exit(result)\n"
        ))
        try:
            result = kit_tool.install_verified_kit(
                kit, gateway_host=gateway_host, ppu_id="ci-z2", facility_id="ci",
                display_name="CI installation fixture", api_transaction_id=api_tx)
        finally:
            for server in servers:
                server.shutdown()
                server.server_close()
        evidence = result["install_evidence"]
        assert result["result"] == "PASS" and evidence["release_id"] == kit.release_id
        assert evidence["os_dependencies"]["packages"]["chrony"]
        assert evidence["os_dependencies"]["automatic_apt"] == {
            "apt-daily.timer": "off", "apt-daily-upgrade.timer": "off"}
        journal = json.loads(Path("/var/lib/plasma-bootstrap/deployment.json").read_text())
        assert journal["api_transaction_id"] == api_tx and journal["state"] == "runtime_active"
        assert journal["module"] is None
        assert evidence["hardware_boundary"] == {
            "loads_fpga": False, "accesses_pl": False,
            "changes_target_power": False, "programs_real_ic": False}
        assert Path("/opt/plasma/current").resolve() == Path(evidence["release_root"])
        python = evidence["plasma_python"]["path"]
        run(python, "-c", "import ssl,sqlite3,ctypes,bz2,lzma,readline,zlib,uuid,curses,urllib.request")
        run("chronyc", "-v")
        run("chronyd", "-v")
        run("curl", "--version")
        assert not run("dpkg", "--audit").strip()
        engine = json.loads(run("python3", "/opt/plasma/bootstrap/ppu_site_engine.py", "status"))
        assert engine["selection"] == "READY"
        openocd = Path(engine["engine_root"]) / "bin/openocd"
        run(str(openocd), "--version")
        # Check all dynamically linked Python extension modules, the interpreter
        # and OpenOCD, not merely the existence of a package filename.
        for binary in [Path(python), openocd, *Path(python).parent.parent.rglob("*.so")]:
            assert "not found" not in run("ldd", str(binary)), str(binary)
        runtime = Path("/opt/plasma/current/runtime/ppu/ppu.pyz")
        run("runuser", "-u", "plasma", "--", python, str(runtime), "--help")
        assert Path("/etc/plasma/ppu.yaml").is_file()
        for service in ("plasma-server", "plasma-web", "plasma-site-worker",
                        "plasma-package-control", "plasma-runtime-activation"):
            assert Path(f"/etc/systemd/system/{service}.service").is_file(), service
        wants = Path("/etc/systemd/system/multi-user.target.wants")
        for unit in ("plasma-bootstrap.service", "plasma-enroll-boot.service"):
            link = wants / unit
            assert link.is_symlink() and link.resolve() == Path("/etc/systemd/system") / unit
        print(json.dumps({"result": "PASS", "scope": "ARMv7 offline kit installation/userspace",
                          "release_id": kit.release_id, "os_packages": evidence["os_dependencies"]["packages"],
                          "systemd_activation": "NOT_RUN", "gateway_health": "NOT_RUN",
                          "bootstrap_restart": "NOT_RUN", "time_sync": "NOT_RUN", "hardware": "NOT_RUN"},
                         sort_keys=True))


if __name__ == "__main__":
    main()

from __future__ import annotations

from pathlib import Path

import pytest

from plasma_web import gateway_phase2, gateway_phase3
from plasma_web.gateway_phase2 import PPUNetworkActivationSupportMixin, SiteConfigurationSupportMixin
from plasma_web.gateway_phase3 import Phase3PlasmaWebHandler, SiteRuntimeActivationSupportMixin


ROOT = Path(__file__).resolve().parents[3]


def test_phase3_handler_has_explicit_feature_composition() -> None:
    assert issubclass(Phase3PlasmaWebHandler, SiteRuntimeActivationSupportMixin)
    assert issubclass(Phase3PlasmaWebHandler, SiteConfigurationSupportMixin)
    assert issubclass(Phase3PlasmaWebHandler, PPUNetworkActivationSupportMixin)


def test_phase2_startup_uses_explicit_runner_without_handler_global_replacement() -> None:
    phase2 = (ROOT / "software/python/plasma_web/gateway_phase2.py").read_text(encoding="utf-8")

    assert "serve_handler(" in phase2
    assert "canonical_gateway.PlasmaWebHandler =" not in phase2
    assert "canonical_gateway.main()" not in phase2
    assert "_strip_phase2_options" not in phase2


def test_phase3_startup_does_not_chain_or_replace_handler_globals() -> None:
    phase3 = (ROOT / "software/python/plasma_web/gateway_phase3.py").read_text(encoding="utf-8")

    assert "\n        phase2.main()" not in phase3
    assert "\n    phase2.main()" not in phase3
    assert "phase2.PlasmaWebHandler =" not in phase3
    assert "canonical_gateway.PlasmaWebHandler =" not in phase3
    # The opt-in Bearer-principal launcher is retired (LOM-P2A-2 follow-up).
    assert not (ROOT / "software/python/plasma_web/secure_gateway_app.py").exists()


def test_phase2_parser_retains_canonical_runtime_options() -> None:
    args = gateway_phase2._parser().parse_args(
        [
            "--host",
            "127.0.0.1",
            "--port",
            "18080",
            "--plasma-host",
            "127.0.0.1",
            "--plasma-port",
            "9900",
            "--network-activation-socket",
            "/tmp/plasma-network.sock",
            "--ppu-config",
            "/tmp/ppu.yaml",
            "--engineering-mock",
        ]
    )
    assert args.port == 18080
    assert args.plasma_port == 9900
    assert args.engineering_mock is True


def test_phase3_provider_modes_are_parser_mutually_exclusive() -> None:
    parser = gateway_phase3._parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["--engineering-mock", "--engineering-configured-mock"])


def test_explicit_gateway_runner_owns_handler_selection() -> None:
    source = (ROOT / "software/python/plasma_web/gateway_runner.py").read_text(encoding="utf-8")
    assert "GatewayHTTPServer((host, port), handler_class)" in source
    assert "canonical_gateway.PlasmaWebHandler =" not in source


def test_gateway_listener_admits_a_manager_connection_burst() -> None:
    # PAL-01: the stdlib backlog of 5 dropped (Linux) or reset (Windows) bursts.
    import socket
    from http.server import BaseHTTPRequestHandler
    from plasma_web.gateway_runner import GatewayHTTPServer

    server = GatewayHTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
    clients = []
    try:
        for _ in range(16):  # never accepted: every connection waits in the listen queue
            clients.append(socket.create_connection(server.server_address, timeout=0.5))
    finally:
        for client in clients:
            client.close()
        server.server_close()
    assert len(clients) == 16

"""Mock-only role co-location; all device service instances stay independent.

The launcher holds the device root locks and supervises these three children.
There is no alternative Manager or Job execution implementation. Each role uses
the canonical PPU server, with its own config, state, sockets and identity.
"""
from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import queue
import sys
import threading
from pathlib import Path
from typing import Callable

from ..mock_ppu import MockPPUSpec, MockPPUError, fleet_specs, bootstrap_command, gateway_command
from ..mock_resources import MOCK_PLATFORM


def parse_specs(raw: str, count: int) -> tuple[MockPPUSpec, ...]:
    if not 2 <= count <= 8:
        raise MockPPUError("shared role requires 2 to 8 Mock PPUs")
    fields = json.loads(raw)
    for key in ("root", "control_plane", "socket_dir"):
        if fields.get(key) is not None:
            fields[key] = Path(fields[key])
    fields["gateway_args"] = tuple(fields["gateway_args"])
    return fleet_specs(MockPPUSpec(**fields), count)


def validate_provisioned(specs: tuple[MockPPUSpec, ...]) -> None:
    from plasma_core.config import load_config
    for spec in specs:
        paths = spec.paths()
        config = load_config(paths["config"])
        if (not config.sites or any(site.interface != "mock" for site in config.sites)
                or config.ppu.id != spec.device_id or config.server.host != spec.host
                or config.server.port != spec.server_port
                or len(config.sites) != spec.sites
                or json.loads(paths["package_target"].read_text()) != MOCK_PLATFORM):
            raise MockPPUError("shared role refuses non-Mock or mismatched device identity")


async def run_runtimes(specs: tuple[MockPPUSpec, ...]) -> None:
    from ..runtime_server import _run
    # One asyncio loop, independent PlasmaServer/SiteManager instances. Shared
    # content-addressed image blobs are immutable; per-Site Flash is not shared.
    async with asyncio.TaskGroup() as tasks:
        for spec in specs:
            paths = spec.paths()
            tasks.create_task(_run(paths["config"], paths["runtime_socket"],
                                   mock_asset_set=(paths["product"], spec.control_plane),
                                   operation_state=paths["operation_state"]))


def run_threads(calls: list[tuple[str, Callable[[], None]]]) -> None:
    """Any unexpected service exit terminates the supervised role process."""
    exits: queue.Queue[tuple[str, BaseException | None]] = queue.Queue()

    def run(name: str, call: Callable[[], None]) -> None:
        try:
            call()
        except BaseException as exc:
            exits.put((name, exc))
        else:
            exits.put((name, None))

    for name, call in calls:
        threading.Thread(target=run, args=(name, call), name=name, daemon=True).start()
    name, error = exits.get()
    raise MockPPUError(f"shared Mock role instance exited: {name}: {error}") from error


def run_bootstraps(specs: tuple[MockPPUSpec, ...]) -> None:
    # Import the installed control-plane module once, construct all canonical
    # Bootstrap instances sequentially, then serve each in its own thread.
    plane = specs[0].control_plane
    sys.path.insert(0, str(plane))
    module_spec = importlib.util.spec_from_file_location(
        "plasma_mock_fleet_bootstrap", plane / "ppu-bootstrap-service.py")
    if module_spec is None or module_spec.loader is None:
        raise MockPPUError("Mock Bootstrap service missing")
    module = importlib.util.module_from_spec(module_spec)
    sys.modules[module_spec.name] = module
    module_spec.loader.exec_module(module)
    servers = []
    try:
        for spec in specs:
            args = module._parser().parse_args(bootstrap_command(spec)[2:])
            servers.append((spec.alias, module.create_server(args)))
    except BaseException:
        for _, server in servers:
            server.server_close()
        raise
    run_threads([(alias, server.serve_forever) for alias, server in servers])


def run_gateways(specs: tuple[MockPPUSpec, ...]) -> None:
    from plasma_web.gateway_phase3 import Phase3PlasmaWebHandler, main

    def serve(spec: MockPPUSpec) -> None:
        # Class-owned settings, output roots, clients and admission sockets
        # must never be reconfigured on the same handler class for peers.
        handler = type("MockGateway_" + spec.alias.replace("-", "_"),
                       (Phase3PlasmaWebHandler,), {"_network_activation_lock": threading.RLock()})
        main(handler_class=handler, argv=gateway_command(spec)[3:])

    run_threads([(spec.alias, lambda spec=spec: serve(spec)) for spec in specs])


def main() -> None:
    parser = argparse.ArgumentParser(description="Internal shared Mock PPU role")
    parser.add_argument("--role", choices=("runtime", "bootstrap", "gateway"), required=True)
    parser.add_argument("--fleet-size", type=int, required=True)
    parser.add_argument("--spec", required=True)
    args = parser.parse_args()
    specs = parse_specs(args.spec, args.fleet_size)
    validate_provisioned(specs)
    if args.role == "runtime":
        asyncio.run(run_runtimes(specs))
    elif args.role == "bootstrap":
        run_bootstraps(specs)
    else:
        run_gateways(specs)

"""plasmactl: the one PLASMA operator CLI.

Programming and observation use the existing Manager APIs only. Deployment
and maintenance delegate to the existing platform backends. Nothing here
depends on an execution path (Path 2/Path 3), a GitHub Runner or a host name.

Exit codes (all commands):
  0 PASS / accepted / observed      1 FAIL, PARTIAL, BLOCKED or NOT_VERIFIED
  2 invalid input or contract error 3 OUTCOME_UNKNOWN (reconcile, never resend)
  4 refused / never admitted        5 still in progress
Machine output is one JSON object on stdout; errors are JSON on stderr.

Deployment profiles (executed by the existing platform backends):
  integration            SWPC development/integration host (default; user systemd)
  local-control-station  Linux reference Control Station: Console/BFF + Manager only
  z2-ps                  Real PYNQ-Z2 ARMv7 PS-only PPU runtime; no PL/Site/IC claim

  plasmactl install local-control-station --ppu-endpoint URL [--ppu-alias ALIAS]
  plasmactl deploy|verify|status|logs|restart local-control-station
  sudo plasmactl install|deploy z2-ps --release-artifact PATH --gateway-host IPv4 ...
  plasmactl verify|status|logs z2-ps    (restart stays with the Deployment Coordinator)
  plasmactl update|test|restart|web-restart|start|stop|ports|logs [TARGET]
                                        integration host; update-and-restart = deploy
  plasmactl verify fleet                integration Manager/Fleet read-only verification
  plasmactl hil programming --profile bluepill-ab ...  SWPC engineering CDC harness

Programming (Manager Batch API only; never a direct PPU write):
  plasmactl program submit --target PPU:SITE[,SITE...] [--target ...] --icpn ICPN
      (--image BIN|HEX | --bundle ZIP | --operations erase --address A --length N)
      --journal NEW_FILE [--retry-limit N] [--job-timeout SECONDS] [--stop-after-failed-sites N] [--no-wait]
      [--accept-truncation PLAN_SHA256]   only after a TRUNCATION_REQUIRED result
  plasmactl program status|receipt|stop --batch-id ID
  plasmactl program reconcile (--journal FILE | --start-id ID)
  plasmactl program history --date YYYY-MM-DD
  plasmactl route list|add --file JSON|remove --route-id ID   customer Programming Routes of
      this Controller (never qualified); then: program submit --route-id ID
  plasmactl work-order submit|show|list|close ...   (then: program submit --work-order ID
      --work-order-revision N --load-seq N; without --load-seq: a session for its Handler)
  plasmactl work-order event --work-order ID --event PresentationReady|UnloadAcknowledged
      --site PPU:SITE --cycle-id ID [--load-seq N]   (credential of the Handler)

Safety boundary: z2-full remains reserved for PS + PL + Site/Programming
qualification; `z2` is intentionally not accepted. No profile alone proves PL, FPGA, Site electrical, real-IC
programming, eight-Site concurrency or production readiness. A program PASS is
the Manager-reported Batch outcome, not an independent electrical qualification.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urlencode

from . import modbus, operations, programming
from .api import (FleetError, manager_batch, manager_call, manager_deployment_status, manager_fleet, require_id,
                  use_credential)
from .programming import EXIT_IN_PROGRESS, EXIT_NOT_PASS, EXIT_PASS, EXIT_USAGE
from .targets import Target, parse_targets

DEFAULT_MANAGER = "http://127.0.0.1:18280"


def select_fleet(fleet: dict, targets: tuple[Target, ...], *, all_ppus: bool) -> tuple[dict, bool]:
    """Present exact observed data, never interpret mock/host data as HIL PASS."""
    available: dict[str, dict] = {}
    for item in fleet["ppus"]:
        if not isinstance(item, dict) or not isinstance(item.get("alias"), str):
            raise FleetError("Manager Fleet contains invalid PPU observation")
        alias = item["alias"]
        if alias in available:
            raise FleetError("Manager Fleet contains duplicate PPU aliases")
        available[alias] = item
    if all_ppus:
        # A successful GET is not a healthy Fleet; fail closed on degraded,
        # missing, duplicate or offline PPU observations.
        healthy = (
            bool(available) and fleet.get("degraded") is False
            and all(
                item.get("gateway_live") is True
                and item.get("identity_conflict") is False
                and item.get("errors") == []
                for item in available.values()
            )
        )
        return {
            "schema": "plasma.utility.diagnose.v1",
            "observed_at": fleet.get("observed_at"),
            "summary": fleet.get("summary"),
            "degraded": fleet.get("degraded"),
            "ppus": fleet["ppus"],
        }, healthy
    observations = []
    complete = True
    for target in targets:
        item = available.get(target.ppu_alias)
        if item is None:
            complete = False
            observations.append({
                "ppu_alias": target.ppu_alias,
                "site_ids": list(target.site_ids),
                "status": "NOT_FOUND",
            })
            continue
        sites = item.get("sites")
        if not isinstance(sites, list):
            raise FleetError("Manager Fleet contains invalid Site topology")
        present: dict[int, dict] = {}
        for site in sites:
            if not isinstance(site, dict) or type(site.get("site_id")) is not int:
                raise FleetError("Manager Fleet contains invalid Site identity")
            site_id = site["site_id"]
            if site_id in present:
                raise FleetError("Manager Fleet contains duplicate Site IDs")
            present[site_id] = site
        missing = [site_id for site_id in target.site_ids if site_id not in present]
        verified = (
            not missing and item.get("gateway_live") is True
            and item.get("identity_conflict") is False
            and item.get("errors") == []
        )
        if not verified:
            complete = False
        ppu = item.get("ppu") if isinstance(item.get("ppu"), dict) else {}
        observations.append({
            "ppu_alias": target.ppu_alias,
            "ppu_id": ppu.get("ppu_id"),
            "facility_id": ppu.get("facility_id"),
            "status": "OBSERVED" if verified else "NOT_VERIFIED",
            "gateway_live": item.get("gateway_live"),
            "execution_ready": item.get("execution_ready"),
            "errors": item.get("errors"),
            "missing_site_ids": missing,
            "sites": [present[site_id] for site_id in target.site_ids if site_id in present],
        })
    return {
        "schema": "plasma.utility.diagnose.v1",
        "observed_at": fleet.get("observed_at"),
        "ppus": observations,
    }, complete


def observe_deployments(manager_url: str, ppus: list[str], *, timeout: float = 5.0) -> tuple[dict, bool]:
    """Collect independent read-only Bootstrap observations for multiple PPUs."""
    if len(set(ppus)) != len(ppus):
        raise FleetError("duplicate PPU alias")
    items = []
    complete = True
    for alias in ppus:
        try:
            items.append(manager_deployment_status(manager_url, alias, timeout=timeout))
        except FleetError as exc:
            complete = False
            items.append({"ppu_alias": alias, "status": "NOT_VERIFIED", "reason": str(exc)})
    return {
        "schema": "plasma.utility.deployment-status.v1",
        "evidence_kind": "MANAGER_BOOTSTRAP_STATUS_ONLY",
        "ppus": items,
    }, complete


def _manager(parser: argparse.ArgumentParser, timeout: float = 5.0) -> None:
    parser.add_argument("--manager-url", default=DEFAULT_MANAGER)
    parser.add_argument("--timeout", type=float, default=timeout,
                        help="per-request timeout in seconds")
    parser.add_argument("--credential-file", type=Path,
                        help="machine credential issued by the Manager (default: local Owner)")


def _int(text: str) -> int:
    return int(text, 0)


def _binding(parser: argparse.ArgumentParser) -> None:
    """What a Batch and a Work Order both state."""
    parser.add_argument("--target", action="append", required=True,
                        metavar="PPU:SITE[,SITE...]", help="repeat for each PPU (multi-PPU Target Set)")
    parser.add_argument("--icpn", required=True, help="IC part number declared by a Programming Route")
    parser.add_argument("--operations", default="erase,program,verify",
                        help="ordered subset of erase,program,verify")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--image", type=Path, help="Programming Image (BIN or Intel HEX)")
    source.add_argument("--bundle", type=Path, help="Programming Bundle v3 archive")
    parser.add_argument("--profile", metavar="ID:REVISION", help="saved Programming Profile revision")
    parser.add_argument("--target-finalization", metavar="POLICY",
                        help="Completion Policy (Manager default: NO_RESET)")
    parser.add_argument("--route-id", metavar="ID",
                        help="program with this Programming Route, such as customer.NAME "
                             "(default: the official Route of the IC)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="plasmactl", description=__doc__.split("\n\n")[0],
        epilog=__doc__.split("\n\n", 1)[1], formatter_class=argparse.RawDescriptionHelpFormatter)
    subs = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    diagnose = subs.add_parser("diagnose", help="read-only Manager Fleet / PPU-Site observations")
    _manager(diagnose)
    choice = diagnose.add_mutually_exclusive_group(required=True)
    choice.add_argument("--target", action="append", metavar="PPU:SITE[,SITE...]",
                        help="repeat for different PPUs")
    choice.add_argument("--all", action="store_true", help="observe all registered PPUs")

    program = subs.add_parser("program", help="programming through the Manager Batch API")
    psub = program.add_subparsers(dest="program_command", required=True, metavar="ACTION")
    submit = psub.add_parser("submit", help="issue a start ID and submit ONE Batch (never resent)")
    _manager(submit, 10.0)
    _binding(submit)
    submit.add_argument("--work-order", metavar="ID", help="make these units for an open Work Order")
    submit.add_argument("--work-order-revision", type=int, metavar="N")
    submit.add_argument("--load-seq", type=int, metavar="N",
                        help="number of this load of ICs; rises for each PPU of the order. "
                             "Left out only for a session of an order with --handler")
    submit.add_argument("--address", type=_int, help="erase-only range start")
    submit.add_argument("--length", type=_int, help="erase-only range length")
    submit.add_argument("--accept-truncation", metavar="PLAN_SHA256",
                        help="Intel HEX: program only the bytes inside the Flash window, as shown "
                             "by a Batch that ended TRUNCATION_REQUIRED for this same file")
    submit.add_argument("--retry-limit", type=int, default=0, choices=range(0, 6), metavar="0..5",
                        help="Manager retry of a definite FAIL only (default 0)")
    submit.add_argument("--job-timeout", type=int, metavar="10..300",
                        help="seconds one Job may take (default 180)")
    submit.add_argument("--stop-after-failed-sites", type=int, metavar="N",
                        help="Manager stop policy: submit nothing further after N FAILs")
    submit.add_argument("--repeat", type=int, default=1, metavar="1..10000",
                        help="Manual Repeat: Cycles per selected Site (default 1)")
    submit.add_argument("--replace-ic", choices=("yes", "no"), default="yes",
                        help="yes (default): each next Cycle waits for `program continue`; "
                             "no: same-IC Debug, a PASS continues by itself (a FAIL still waits)")
    submit.add_argument("--journal", type=Path, required=True,
                        help="new local submission journal (exclusive create)")
    submit.add_argument("--no-wait", action="store_true", help="return once the Batch is accepted")
    submit.add_argument("--wait-timeout", type=float, default=1800.0)
    submit.add_argument("--quiet", action="store_true", help="no progress lines on stderr")

    status = psub.add_parser("status", help="observe a Batch (read-only)")
    _manager(status)
    status.add_argument("--batch-id", required=True)
    status.add_argument("--wait", action="store_true", help="observe until the Batch finishes")
    status.add_argument("--wait-timeout", type=float, default=1800.0)
    status.add_argument("--quiet", action="store_true")

    receipt = psub.add_parser("receipt", help="verify the Manager-persisted Batch outcome")
    _manager(receipt)
    receipt.add_argument("--batch-id", required=True)
    receipt.add_argument("--target", action="append", help="optional exact PPU:Site projection")

    rec = psub.add_parser("reconcile", help="read-only Start Outcome Reconciliation")
    _manager(rec)
    which = rec.add_mutually_exclusive_group(required=True)
    which.add_argument("--start-id")
    which.add_argument("--journal", type=Path)

    cont = psub.add_parser("continue", help="Manual Repeat: continue Sites whose IC was replaced")
    _manager(cont)
    cont.add_argument("--batch-id", required=True)
    cont.add_argument("--site", action="append", default=[], metavar="PPU:SITE[,SITE...]",
                      help="each Site whose IC was replaced (optional for a one-Site Batch)")
    cont.add_argument("--seq", type=int, help="the pause (continue_seq) you answer; one Site only")

    stop = psub.add_parser("stop", help="STOP_QUEUING: no further attempts; running Jobs finish")
    _manager(stop)
    stop.add_argument("--batch-id", required=True)

    history = psub.add_parser("history", help="permanent production history of one day (read-only)")
    _manager(history, 30.0)
    history.add_argument("--date", required=True, metavar="YYYY-MM-DD")
    history.add_argument("--offset", type=int, default=0)
    history.add_argument("--limit", type=int, default=100, metavar="1..1000")

    orders = subs.add_parser("work-order", help="Work Orders of the Manager: a number of good units")
    osub = orders.add_subparsers(dest="order_command", required=True, metavar="ACTION")
    state = osub.add_parser("submit", help="create an order, or restate it with the next revision")
    _binding(state)
    state.add_argument("--revision", type=int, required=True, help="1, then +1 for new quantities")
    state.add_argument("--lot", required=True)
    state.add_argument("--target-quantity", type=int, required=True, help="good units to make")
    state.add_argument("--max-makeup", type=int, required=True,
                       help="further units allowed to replace FAIL and UNKNOWN ones")
    state.add_argument("--handler", metavar="CREDENTIAL_ID",
                       help="the machine that loads and unloads this order (Mock PPUs only)")
    event = osub.add_parser("event", help="send one event of the order's Handler")
    event.add_argument("--event", required=True, choices=("PresentationReady", "UnloadAcknowledged"))
    event.add_argument("--site", required=True, metavar="PPU:SITE")
    event.add_argument("--cycle-id", required=True, help="of this Site, from `work-order show`")
    event.add_argument("--load-seq", type=int, metavar="N", help="with PresentationReady only")
    for command in (state, event, osub.add_parser("show", help="counts and state, or the permanent result"),
                    osub.add_parser("close", help="end an order before its target")):
        command.add_argument("--work-order", required=True, metavar="ID")
        _manager(command, 30.0)
    _manager(osub.add_parser("list", help="open orders"))

    plc = subs.add_parser("modbus", help="Modbus TCP for the Handler of a Work Order (Mock PPUs only)")
    serve = plc.add_subparsers(dest="modbus_command", required=True, metavar="ACTION").add_parser(
        "serve", help="run the adapter in the foreground; nothing else ever starts it")
    serve.add_argument("--manager-url", default=DEFAULT_MANAGER)
    serve.add_argument("--credential-file", type=Path, required=True, help="of the Handler")
    serve.add_argument("--listen", required=True, metavar="ADDRESS:PORT",
                       help="one private address of this host, on the network of the PLC only")
    serve.add_argument("--client", action="append", required=True, metavar="ADDRESS",
                       help="a PLC that may connect; repeat for each")
    serve.add_argument("--ppu", action="append", required=True, metavar="ALIAS",
                       help="repeat, in the order of the slots 1 to 8")

    route = subs.add_parser("route", help="customer Programming Routes of the Controller on this host")
    rsub = route.add_subparsers(dest="route_command", required=True, metavar="ACTION")
    for name, text in (("list", "every customer Route and why an invalid one is not usable"),
                       ("add", "check and keep one Route; an existing ID is never replaced"),
                       ("remove", "past Batches keep their copy of the Route")):
        command = rsub.add_parser(name, help=text)
        command.add_argument("--manager-config", type=Path, default=None,
                             help=f"controller configuration (default: ${operations.MANAGER_CONFIG_ENV}); "
                                  "run as the user the Manager runs as")
        if name == "add":
            command.add_argument("--file", dest="value", type=Path, required=True, metavar="JSON")
        elif name == "remove":
            command.add_argument("--route-id", dest="value", required=True, metavar="ID")

    image = subs.add_parser("fpga-image", help="FPGA Images for the Projects of the Controller on this host")
    isub = image.add_subparsers(dest="image_command", required=True, metavar="ACTION")
    for name, text in (("list", "every added FPGA Image and why an invalid one is not usable"),
                       ("add", "check and keep the FPGA Image of a Bundle file"),
                       ("remove", "saved Projects keep their copy of the FPGA Image")):
        command = isub.add_parser(name, help=text)
        command.add_argument("--manager-config", type=Path, default=None,
                             help=f"controller configuration (default: ${operations.MANAGER_CONFIG_ENV}); "
                                  "run as the user the Manager runs as")
        if name == "add":
            command.add_argument("--file", dest="value", type=Path, required=True, metavar="ZIP")
        elif name == "remove":
            command.add_argument("--sha256", dest="value", required=True, metavar="SHA256")

    package = subs.add_parser("programmer-package",
                              help="released Programmer Packages of the Controller on this host, "
                                   "for exported Projects")
    psub = package.add_subparsers(dest="package_command", required=True, metavar="ACTION")
    for name, text in (("list", "every released Package and whether it is here"),
                       ("add", "check and keep one Package; only a released file is taken"),
                       ("remove", "Projects and Batches do not need it; only an export does")):
        command = psub.add_parser(name, help=text)
        command.add_argument("--manager-config", type=Path, default=None,
                             help=f"controller configuration (default: ${operations.MANAGER_CONFIG_ENV}); "
                                  "run as the user the Manager runs as")
        if name == "add":
            command.add_argument("--file", dest="value", type=Path, required=True, metavar="ZIP")
        elif name == "remove":
            command.add_argument("--component", dest="value", required=True, metavar="NAME")

    ppu = subs.add_parser("ppu", help="remote Update/Bundle directly to the PPU Bootstrap")
    actions = ppu.add_subparsers(dest="ppu_command", required=True, metavar="ACTION")

    def _controller(command, timeout: float = 30.0) -> None:
        command.add_argument("--manager-config", type=Path, default=None,
                             help="controller configuration holding the PPU registry and enrolled "
                                  f"credential (default: ${operations.MANAGER_CONFIG_ENV}); "
                                  "the Manager service need not run")
        command.add_argument("--timeout", type=float, default=timeout,
                             help="per-request timeout in seconds")

    for name in ("update", "bundle"):
        command = actions.add_parser(name, help="upload once and observe the exact deployment transaction")
        _controller(command)
        command.add_argument("--ppu", required=True, help="registered PPU alias")
        command.add_argument("--kit" if name == "update" else "--bundle", type=Path,
                             required=name == "bundle", help="exact full PS Kit archive" if name == "update"
                             else "exact Bundle v3 archive")
        command.add_argument("--sha256", required=True, help="explicit exact archive SHA-256")
        command.add_argument("--journal", type=Path, required=True, help="new durable submission journal")
        command.add_argument("--no-wait", action="store_true")
        command.add_argument("--wait-timeout", type=float, default=900.0)
        if name == "update":
            command.add_argument("--source-sha", help="exact trusted producer source when using delivered Kit")
            for field in ("ppu-id", "facility-id", "display-name"):
                command.add_argument("--" + field, help="first install only; existing Update identity is authoritative")
            command.add_argument("--force", action="store_true",
                                 help="Force Deployment: repair a PPU in RECOVERY (Runtime may be absent "
                                      "or broken); same engine, authentication and integrity checks")
        else:
            command.add_argument("--admit-only", action="store_true", help="B2 admission without activation")
            command.add_argument("--fpga-load", action="store_true", help="explicit Bundle FPGA load request")
    status = actions.add_parser("status", help="read-only PPU Bootstrap and Operation State")
    _controller(status)
    status.add_argument("--ppu", required=True)
    reconcile = actions.add_parser("reconcile", help="read-only correlation of an unknown Update/Bundle outcome")
    reconcile.add_argument("--journal", type=Path, required=True)
    reconcile.add_argument("--manager-config", type=Path, default=None,
                           help="must match the submission journal when supplied")
    reconcile.add_argument("--timeout", type=float, default=30.0)

    deploy = subs.add_parser("deploy", help="deploy PROFILE via its backend, or 'deploy status'")
    deploy.add_argument("target", nargs="?", default="integration", metavar="PROFILE|status")
    deploy.add_argument("args", nargs=argparse.REMAINDER)
    for name in ("install", "verify", "status", "logs", "restart"):
        cmd = subs.add_parser(name, help=f"{name} via the profile backend "
                              f"({', '.join(operations.SUPPORTED[name])})")
        cmd.add_argument("target", nargs="?", default="integration", metavar="PROFILE")
        cmd.add_argument("args", nargs=argparse.REMAINDER)
    for name in operations.INTEGRATION_ONLY:
        if name != "restart-web":
            cmd = subs.add_parser(name, help="integration-host maintenance",
                                  aliases=["restart-web"] if name == "web-restart" else [])
            cmd.add_argument("args", nargs=argparse.REMAINDER)
    hil = subs.add_parser("hil", help="SWPC engineering Blue Pill A/B + CDC harness")
    hil.add_argument("hil_command", choices=("programming",))
    hil.add_argument("args", nargs=argparse.REMAINDER)
    return parser


def _emit(value: dict) -> None:
    print(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _program(args: argparse.Namespace) -> int:
    url, timeout = args.manager_url, args.timeout
    action = args.program_command
    if action == "submit":
        targets = parse_targets(args.target)
        reference = (args.work_order, args.work_order_revision, args.load_seq)
        if (args.work_order is None) != (args.work_order_revision is None) or (
                args.work_order is None and args.load_seq is not None):
            raise FleetError("--work-order and --work-order-revision belong together, "
                             "and --load-seq needs them")
        body, source = programming.build_request(
            icpn=args.icpn, operations=programming.parse_operations(args.operations),
            targets=targets, image=args.image, bundle=args.bundle,
            address=args.address, length=args.length, retry_limit=args.retry_limit,
            job_timeout=args.job_timeout,
            stop_after_failed_sites=args.stop_after_failed_sites,
            repeat=args.repeat, replace_ic=args.replace_ic == "yes",
            profile=args.profile, target_finalization=args.target_finalization,
            route_id=args.route_id, accept_truncation=args.accept_truncation,
            work_order=None if args.work_order is None else {
                key: value for key, value in zip(("work_order_id", "revision", "load_seq"), reference)
                if value is not None})
        result, code = programming.submit(url, body, source, args.journal, timeout=timeout)
        if code == EXIT_PASS and not args.no_wait:
            try:
                batch = programming.watch(url, result["batch_id"], wait_timeout=args.wait_timeout,
                                          timeout=timeout, progress=not args.quiet)
            except FleetError as exc:
                # Accepted, but not observable now: the Batch runs on in the
                # Manager. Observe again with `program status`; never resend.
                result["observation"] = f"UNAVAILABLE: {exc}"
                code = EXIT_IN_PROGRESS
            else:
                result["batch"] = programming.summarize_batch(batch)
                code = programming.batch_exit(batch)
        _emit(result)
        return code
    if action == "history":
        query = urlencode({"date": args.date, "offset": args.offset, "limit": args.limit})
        _emit(manager_call(url, "GET", f"/api/programming/history?{query}", timeout=timeout))
        return EXIT_PASS
    if action == "status":
        batch_id = require_id(args.batch_id, "Batch ID")
        batch = (programming.watch(url, batch_id, wait_timeout=args.wait_timeout,
                                   timeout=timeout, progress=not args.quiet)
                 if args.wait else manager_batch(url, batch_id, timeout=timeout))
        _emit({"schema": "plasma.utility.program-status.v1",
               "batch": programming.summarize_batch(batch)})
        return programming.batch_exit(batch)
    if action == "receipt":
        targets = parse_targets(args.target or [])  # validate before any I/O
        batch = manager_batch(url, args.batch_id, timeout=timeout)
        response, complete = programming.verify_batch_receipt(batch, targets)
        _emit(response)
        return EXIT_PASS if complete else programming.batch_exit(batch) or EXIT_NOT_PASS
    if action == "reconcile":
        journal = programming.Journal.load(args.journal) if args.journal else None
        start_id = require_id(journal.data.get("start_id") if journal else args.start_id, "start_id")
        response, code = programming.reconcile(url, start_id, journal, timeout=timeout)
        _emit(response)
        return code
    if action == "continue":
        # Each --site is parsed on its own so `--site z2:1 --site z2:2` works;
        # a Site named twice is refused by continue_sites.
        sites = [(target.ppu_alias, site) for value in args.site
                 for target in parse_targets([value]) for site in target.site_ids]
        response, code = programming.continue_sites(url, args.batch_id, sites,
                                                    seq=args.seq, timeout=timeout)
        _emit(response)
        return code
    response, code = programming.stop_queuing(url, args.batch_id, timeout=timeout)
    _emit(response)
    return code


def _work_order(args: argparse.Namespace) -> int:
    url, timeout = args.manager_url, args.timeout
    if args.order_command == "list":
        _emit(manager_call(url, "GET", programming.ORDERS, timeout=timeout))
        return EXIT_PASS
    body = event = None
    if args.order_command == "event":
        target = parse_targets([args.site])[0]
        if len(target.site_ids) != 1 or (args.load_seq is None) == (args.event == "PresentationReady"):
            raise FleetError("an event names one Site; PresentationReady, and only it, has --load-seq")
        event = {"event": args.event, "ppu_alias": target.ppu_alias, "site_id": target.site_ids[0],
                 "cycle_id": require_id(args.cycle_id, "Cycle ID"),
                 **({} if args.load_seq is None else {"load_seq": args.load_seq})}
    if args.order_command == "submit":
        batch, source = programming.build_request(
            icpn=args.icpn, operations=programming.parse_operations(args.operations),
            targets=parse_targets(args.target), image=args.image, bundle=args.bundle,
            profile=args.profile, target_finalization=args.target_finalization,
            route_id=args.route_id)
        body = {"work_order_id": args.work_order, "revision": args.revision, "lot": args.lot,
                "target_quantity": args.target_quantity, "max_makeup": args.max_makeup,
                "source_sha256": source["sha256"],
                **({} if args.handler is None else {"handler": args.handler}),
                **{key: batch[key] for key in ("icpn", "operations", "targets", "profile",
                                               "target_finalization", "route_id") if key in batch}}
    response, code = programming.work_order(url, args.work_order, body, event=event, timeout=timeout,
                                            close=args.order_command == "close")
    _emit(response)
    return code


def _ppu(args: argparse.Namespace) -> int:
    if args.ppu_command == "status":
        _emit(operations.ppu_status(operations.manager_config_path(args.manager_config),
                                    args.ppu, timeout=args.timeout))
        return EXIT_PASS
    if args.ppu_command == "reconcile":
        response, code = operations.ppu_reconcile(args.journal, timeout=args.timeout,
                                                 manager_config=args.manager_config)
    else:
        update = args.ppu_command == "update"
        identity = ({key: getattr(args, key) for key in ("ppu_id", "facility_id", "display_name")}
                    if update else {})
        identity = {key: value for key, value in identity.items() if value is not None}
        response, code = operations.ppu_submit(
            operations.manager_config_path(args.manager_config), args.ppu,
            args.kit if update else args.bundle, args.sha256,
            args.journal, kind="ppu-runtime" if update else "bundle", timeout=args.timeout,
            wait_timeout=args.wait_timeout, no_wait=args.no_wait,
            source_sha=args.source_sha if update else None, first_install=identity,
            admit_only=False if update else args.admit_only,
            fpga_load=False if update else args.fpga_load,
            force=args.force if update else False)
    _emit(response)
    return code


def _maintenance(args: argparse.Namespace) -> int:
    command = args.command
    if command in operations.INTEGRATION_ONLY or command == "restart-web":
        if command == "update-and-restart" and args.args not in ([], ["integration"]):
            raise operations.OperationError(
                "update-and-restart is an integration-only alias; use 'plasmactl deploy PROFILE'")
        if args.args and command != "update-and-restart":
            raise operations.OperationError(
                f"{command} is integration-only and accepts no profile argument")
        return operations.integration(operations.INTEGRATION_ONLY[command])
    if command == "hil":
        return operations.hil_programming(args.args)
    target, rest = args.target, list(args.args)
    if command in ("verify", "logs") and target not in operations.PROFILES:
        # `plasmactl verify fleet` / `plasmactl logs web` are integration targets.
        return operations.run_profile(command, "integration", [target, *rest])
    return operations.run_profile(command, target, rest)


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    if not argv or argv[0] in ("help", "-h", "--help"):
        parser.print_help()
        return EXIT_PASS
    if argv[:2] == ["deploy", "status"]:
        sub = argparse.ArgumentParser(prog="plasmactl deploy status")
        _manager(sub)
        sub.add_argument("--ppu", action="append", required=True,
                         help="repeat to select multiple PPUs")
        ns = sub.parse_args(argv[2:])
        try:
            use_credential(ns.credential_file)
            response, complete = observe_deployments(ns.manager_url, ns.ppu, timeout=ns.timeout)
        except FleetError as exc:
            print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
            return EXIT_USAGE
        _emit(response)
        return EXIT_PASS if complete else EXIT_NOT_PASS
    args = parser.parse_args(argv)
    try:
        use_credential(getattr(args, "credential_file", None))
        if args.command == "diagnose":
            targets = parse_targets(args.target or [])  # validate before any I/O
            fleet = manager_fleet(args.manager_url, timeout=args.timeout)
            response, complete = select_fleet(fleet, targets, all_ppus=args.all)
            _emit(response)
            return EXIT_PASS if complete else EXIT_NOT_PASS
        if args.command == "program":
            return _program(args)
        if args.command == "work-order":
            return _work_order(args)
        if args.command == "modbus":
            modbus.serve(args.manager_url, args.listen, args.client, args.ppu)
            return EXIT_PASS
        if args.command == "route":
            _emit(operations.customer_route(operations.manager_config_path(args.manager_config),
                                            args.route_command, getattr(args, "value", None)))
            return EXIT_PASS
        if args.command == "programmer-package":
            _emit(operations.programmer_package(operations.manager_config_path(args.manager_config),
                                                args.package_command, getattr(args, "value", None)))
            return EXIT_PASS
        if args.command == "fpga-image":
            _emit(operations.fpga_image(operations.manager_config_path(args.manager_config),
                                        args.image_command, getattr(args, "value", None)))
            return EXIT_PASS
        if args.command == "ppu":
            return _ppu(args)
        return _maintenance(args)
    except (FleetError, ValueError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return EXIT_USAGE
    except operations.OperationError as exc:
        print(f"[plasmactl] ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

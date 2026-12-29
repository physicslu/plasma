"""virtual-factory check | run | report | ui"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from . import __version__, checks, engine, equipment, modbus, rest, scenario, ui
from plasma_cli import api


def main(argv: list[str] | None = None) -> int:
    build = Path(__file__).resolve().parents[2] / "BUILD"        # only in the package
    parser = argparse.ArgumentParser(prog="virtual-factory", description="Plays the MES and the loading machine "
                                     "around a PLASMA Controller. Mock PPUs only.")
    parser.add_argument("--version", action="version",
                        version=f"{__version__} ({build.read_text().strip() if build.exists() else 'source tree'}); "
                                f"Manager contract {rest.CONTRACT}; register map {modbus.MAP}; {scenario.SCHEMA}")
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("witness", help="on the host of the Mock PPUs: copy what their logs say about "
                                  "accepted Jobs into a new folder, for --ppu-logs on another host")
    command.add_argument("logs", type=Path)
    command.add_argument("out", type=Path)
    for name, text in (("check", "check scenario, credential and PPUs; nothing is started"),
                       ("run", "run a scenario, or go on with a killed run in the same --out"),
                       ("report", "judge the run in a folder again"),
                       ("ui", "a page on this computer: scenarios, runs and the equipment view")):
        command = commands.add_parser(name, help=text)
        command.add_argument("folder" if name in ("report", "ui") else "scenario", type=Path)
        command.add_argument("--credential-file", type=Path, required=True, help="machine credential, mode 0600")
        if name == "run":
            command.add_argument("--out", type=Path, help="folder of this run (default: virtual-factory-<time>)")
        if name == "ui":
            command.add_argument("--port", type=int, default=0, help="on 127.0.0.1 (default: a free one)")
        if name != "check":
            command.add_argument("--ppu-logs", type=Path, help="folder with the logs of the Mock PPUs on this "
                                 "host; without it the verdict is at best NOT VERIFIED")
    options = parser.parse_args(argv)
    try:
        if options.command == "ui":
            return ui.serve(options.folder, options.credential_file, options.ppu_logs, options.port)
        if options.command == "witness":
            print(f"{checks.witness(options.logs, options.out)} Jobs")
            return 0
        api.use_credential(options.credential_file)
        if getattr(options, "ppu_logs", None) and not any(options.ppu_logs.glob("**/server.log*")):
            raise rest.Refused(f"{options.ppu_logs}: no log of a Mock PPU")
        if options.command == "report":
            with engine.lock(options.folder):
                result = equipment.report(options.folder, options.ppu_logs)
        else:
            plan = scenario.load(options.scenario)
            if options.command == "check":
                print(json.dumps(engine.check(plan), indent=1))
                return 0
            result = engine.run(plan, options.out or Path(time.strftime("virtual-factory-%Y%m%d-%H%M%S")),
                                options.ppu_logs)
    except (scenario.ScenarioError, rest.Refused, api.FleetError, OSError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 4
    print(json.dumps({k: result[k] for k in ("verdict", "note", "broken", "not_ended", "stops", "orders", "faults",
                                             "faults_that_never_came",
                                             "answers", "message_ms", "seconds")}, indent=1))
    return checks.CODES[result["verdict"]]


if __name__ == "__main__":
    sys.exit(main())

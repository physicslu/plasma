"""Scoped credentials for machine callers of the programming API (AF-01).

A request without ``Authorization`` is the trusted local Owner (ADR-0008). A
request that carries one is a machine or it is refused; it never becomes the
Owner. The file holds only SHA-256 digests. Credentials are managed on the
Manager host with ``python -m plasma_manager.machine_auth``; no REST route
issues, lists or revokes one.
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import os
import re
import secrets
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Iterable, Iterator, Mapping

from .bootstrap import BootstrapCredentialStore, persist_private_json
from .config import load_manager_config
from .registry import normalize_registry_alias

if os.name == "nt":
    from plasma_core import windows_state as fcntl
else:
    import fcntl

SCHEMA = "plasma.manager.machine-credentials.v1"
FILE_NAME = "machine-credentials.json"
TOKEN_PREFIX = "plasma_mc_"
ACTOR_PREFIX = "machine:"
ACTIONS = ("observe", "submit", "stop")
OPERATIONS = ("erase", "program", "verify", "read")
DEFAULT_DAYS, MAX_DAYS = 90, 365
_ID = r"[a-z0-9][a-z0-9-]{0,31}"
_BEARER_RE = re.compile(rf"Bearer {TOKEN_PREFIX}({_ID})\.([A-Za-z0-9_-]{{43}})")
_FIELDS = {"sha256", "expires_at", "revoked", "sites", "actions", "operations"}
#: Everything a machine may call; any other route is refused. Whoever submits
#: must be able to reconcile, so a start is readable with either action.
_HEX = "[0-9a-f]{32}"
_ORDER = "[A-Za-z0-9][A-Za-z0-9._-]{0,63}"
_ROUTES = tuple((method, re.compile(path), actions) for method, path, actions in (
    ("GET", r"/api/fleet", ("observe",)),
    ("GET", r"/api/devices/search", ("observe",)),
    ("GET", r"/api/programming/history", ("observe",)),
    ("GET", rf"/api/programming/batches/{_HEX}(/cycles)?", ("observe",)),
    ("GET", rf"/api/programming/starts/{_HEX}", ("observe", "submit")),
    ("POST", r"/api/programming/starts", ("submit",)),
    ("POST", rf"/api/programming/starts/{_HEX}/void", ("submit",)),
    ("POST", r"/api/programming/batches", ("submit",)),
    ("POST", rf"/api/programming/batches/{_HEX}/stop", ("stop",)),
    ("GET", rf"/api/programming/work-orders(/{_ORDER})?", ("observe", "submit")),
    ("POST", rf"/api/programming/work-orders(/{_ORDER}/(close|handler-events))?", ("submit",)),
))
#: These routes pass the caller's own PPU ``Authorization`` on to the PPU.
_PPU_AUTHORIZATION_RE = re.compile(r"/api/(ppus/.*|registry/[^/]+/network-commissioning)")


class MachineRefused(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status, self.code = status, code


@dataclass(frozen=True)
class Machine:
    """A verified machine caller and everything it may do."""
    credential_id: str
    sites: Mapping[str, frozenset[int]]
    actions: frozenset[str]
    operations: frozenset[str]

    @property
    def actor(self) -> str:
        return ACTOR_PREFIX + self.credential_id

    def may_program(self, targets: Iterable[Mapping[str, Any]], operations: Any) -> bool:
        return (isinstance(operations, list)
                and all(type(op) is str and op in self.operations for op in operations)
                and all(set(target["site_ids"]) <= self.sites.get(target["ppu_alias"], frozenset())
                        for target in targets))

    def fleet_view(self, fleet: Mapping[str, Any]) -> dict[str, Any]:
        """Only the PPUs and Sites in scope, and no endpoint or foreign Job."""
        ppus = [{**{key: item.get(key) for key in (
                    "alias", "ppu_class", "gateway_live", "execution_ready", "transport_state",
                    "identity_conflict", "operation_state")},
                 "errors": ["PPU_NOT_READY"] if item.get("errors") else [],
                 "ppu": {key: (item.get("ppu") or {}).get(key) for key in ("ppu_id", "facility_id")},
                 "sites": [{key: site.get(key) for key in ("site_id", "enabled", "state")}
                           for site in item.get("sites") or []
                           if site.get("site_id") in self.sites[item["alias"]]]}
                for item in fleet.get("ppus") or [] if item.get("alias") in self.sites]
        return {**{key: fleet.get(key) for key in ("ok", "service", "contract_version", "observed_at")},
                "degraded": any(p["errors"] or not p["execution_ready"] for p in ppus), "ppus": ppus}


def owned(record: Mapping[str, Any] | None, caller: Machine | None) -> bool:
    """The Owner sees every record; a machine only what it submitted itself."""
    return caller is None or (record or {}).get("submitted_by") == caller.actor


def _parse(payload: Any) -> dict[str, dict[str, Any]]:
    """The whole file is valid or none of it is used."""
    if not isinstance(payload, dict) or set(payload) != {"schema", "credentials"} \
            or payload["schema"] != SCHEMA or not isinstance(payload["credentials"], dict):
        raise ValueError("machine credential file has an unsupported schema")
    for key, record in payload["credentials"].items():
        if (not re.fullmatch(_ID, key) or not isinstance(record, dict) or set(record) != _FIELDS
                or not re.fullmatch(r"[0-9a-f]{64}", str(record["sha256"]))
                or type(record["expires_at"]) is not int or type(record["revoked"]) is not bool
                or not isinstance(record["sites"], dict) or not record["sites"]
                or not all(isinstance(sites, list) and sites
                           and all(type(site) is int and site >= 1 for site in sites)
                           for sites in record["sites"].values())
                or not all(isinstance(record[name], list) and set(record[name]) <= set(allowed)
                           for name, allowed in (("actions", ACTIONS), ("operations", OPERATIONS)))):
            raise ValueError("machine credential file has an invalid record")
    return payload["credentials"]


class MachineCredentials:
    """The credential file, read again whenever it changed."""

    def __init__(self, registry_state_path: Path | None) -> None:
        self.path = registry_state_path.with_name(FILE_NAME) if registry_state_path else None
        self._lock = Lock()
        self._signature: tuple[int, ...] | None = None
        self._credentials: dict[str, dict[str, Any]] = {}

    def load(self) -> dict[str, dict[str, Any]]:
        if self.path is None or not self.path.exists():
            return {}
        return _parse(BootstrapCredentialStore._read_payload(self.path))

    def _current(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            try:
                stat = os.stat(self.path)
                signature = (stat.st_ino, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_mode)
                if signature != self._signature:
                    self._credentials, self._signature = self.load(), signature
            except Exception as exc:  # noqa: BLE001 - unreadable: no machine is let in
                if not isinstance(exc, FileNotFoundError):
                    print(f"machine credentials unavailable: {type(exc).__name__}", file=sys.stderr)
                self._credentials, self._signature = {}, None
            return self._credentials

    def verify(self, authorization: str) -> Machine | None:
        match = _BEARER_RE.fullmatch(authorization)
        if match is None or self.path is None:
            return None
        record = self._current().get(match[1])
        digest = hashlib.sha256(match[2].encode("ascii")).hexdigest()
        if (not hmac.compare_digest(digest, record["sha256"] if record else "0" * 64)
                or record is None or record["revoked"] or time.time() >= record["expires_at"]):
            return None
        return Machine(match[1], {alias: frozenset(sites) for alias, sites in record["sites"].items()},
                       frozenset(record["actions"]), frozenset(record["operations"]))

    def authorize(self, method: str, path: str, headers: list[str]) -> Machine | None:
        """The caller of one request: None is the local Owner."""
        if not headers or (_PPU_AUTHORIZATION_RE.fullmatch(path)
                           and not any(TOKEN_PREFIX in value for value in headers)):
            return None
        machine = self.verify(headers[0]) if len(headers) == 1 else None
        if machine is None:
            raise MachineRefused(401, "machine_credential_refused",
                                 "the credential is not valid; nothing was done")
        if not any(method == allowed and pattern.fullmatch(path) and machine.actions & set(actions)
                   for allowed, pattern, actions in _ROUTES):
            raise MachineRefused(403, "machine_action_denied",
                                 "this credential does not allow this action; nothing was done")
        return machine

    # ------------------------------------------------- administration on the host
    @contextmanager
    def _edit(self) -> Iterator[dict[str, dict[str, Any]]]:
        """One administrator at a time, so that no revocation is ever lost."""
        if self.path is None:
            raise ValueError("the Manager configuration has no registry_state_path")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path.with_name(FILE_NAME + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            credentials = self.load()
            yield credentials
            persist_private_json(self.path, {"schema": SCHEMA, "credentials": _parse(
                {"schema": SCHEMA, "credentials": credentials})})
        finally:
            os.close(fd)

    def issue(self, credential_id: str, days: int, token_file: Path,
              scope: Mapping[str, Any] | None = None) -> None:
        """A new credential, or with no scope a new secret for an existing one."""
        if not 1 <= days <= MAX_DAYS:
            raise ValueError(f"the lifetime is 1 to {MAX_DAYS} days")
        secret = secrets.token_urlsafe(32)
        with self._edit() as credentials:
            known = credentials.get(credential_id)
            if (known is None) != (scope is not None) or (known and known["revoked"]):
                raise ValueError("this ID is unknown, already used or revoked")
            credentials[credential_id] = {
                **(scope or known), "revoked": False,
                "sha256": hashlib.sha256(secret.encode("ascii")).hexdigest(),
                "expires_at": int(time.time()) + days * 86400}
            fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as stream:
                stream.write(f"{TOKEN_PREFIX}{credential_id}.{secret}\n")

    def revoke(self, credential_id: str) -> None:
        with self._edit() as credentials:
            if credential_id not in credentials:
                raise ValueError("this ID is unknown")
            credentials[credential_id]["revoked"] = True


def _sites(values: Iterable[str]) -> dict[str, list[int]]:
    result: dict[str, list[int]] = {}
    for value in values:
        alias, _, sites = value.rpartition(":")
        alias = normalize_registry_alias(alias)
        result[alias] = sorted({*result.get(alias, []), *(int(site) for site in sites.split(","))})
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Machine credentials of this Manager")
    parser.add_argument("--config", type=Path, required=True, help="the Manager configuration")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("issue", "renew", "revoke", "list"):
        command = commands.add_parser(name)
        if name != "list":
            command.add_argument("id")
        if name in ("issue", "renew"):
            command.add_argument("--days", type=int, default=DEFAULT_DAYS)
            command.add_argument("--token-file", type=Path, required=True,
                                 help="new private file for the secret; it is never printed")
        if name == "issue":
            command.add_argument("--site", action="append", required=True, metavar="PPU:SITE[,SITE...]")
            command.add_argument("--action", action="append", required=True, choices=ACTIONS)
            command.add_argument("--operation", action="append", default=[], choices=OPERATIONS)
    args = parser.parse_args(argv)
    store = MachineCredentials(load_manager_config(args.config).registry_state_path)
    try:
        if args.command == "list":
            for key, record in sorted(store.load().items()):
                until = datetime.fromtimestamp(record["expires_at"], timezone.utc).isoformat()
                print(key, "REVOKED" if record["revoked"] else until, record["sites"],
                      ",".join(record["actions"]), ",".join(record["operations"]))
        elif args.command == "revoke":
            store.revoke(args.id)
        else:
            store.issue(args.id, args.days, args.token_file, None if args.command == "renew" else {
                "sites": _sites(args.site), "actions": sorted(set(args.action)),
                "operations": sorted(set(args.operation))})
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

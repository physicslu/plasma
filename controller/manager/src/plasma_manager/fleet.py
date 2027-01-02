from __future__ import annotations

from collections import Counter
from concurrent.futures import Future, ThreadPoolExecutor, wait
from copy import deepcopy
from datetime import datetime, timezone
from threading import Condition, Lock
from time import monotonic
from typing import Any, Callable
from urllib.error import URLError

from .client import PPUHTTPError, PPUHttpClient, PPUTransportError
from .config import ManagerConfig, PPURegistryEntry


MANAGER_CONTRACT_VERSION = "1"
MANAGER_SERVICE_NAME = "plasma-manager"
PPU_FLEET_CONTRACT_VERSION = "1"
#: A PPU with open work is read this often (never slower than configured): the
#: end of a Job is learned only from these reads.
OPEN_WORK_INTERVAL_S = 1.0
_IDENTITY = ("ppu_id", "facility_id", "model", "site_count", "enabled_site_count")

ClientFactory = Callable[[str, float], Any]
RegistryProvider = Callable[[], tuple[PPURegistryEntry, ...]]


class FleetAggregator:
    """Read-only aggregation over independently operating PPU REST gateways."""

    def __init__(
        self,
        config: ManagerConfig,
        client_factory: ClientFactory = PPUHttpClient,
        registry_provider: RegistryProvider | None = None,
    ) -> None:
        self.config = config
        self.client_factory = client_factory
        self.registry_provider = registry_provider
        self.on_status_observed: Callable[[str], None] | None = None
        self._status_guard = Lock()
        self._status_locks: dict[str, Condition] = {}
        self._status_versions: dict[str, int] = {}
        self._status_recent: dict[str, dict[str, Any]] = {}
        self._status_observed_at: dict[str, float] = {}
        self._status_lost: set[str] = set()
        # Last full round of a purely IDLE PPU: (idle key, ppu, sites).
        self._idle_rounds: dict[str, tuple[tuple, dict[str, Any], list[Any]]] = {}
        # Whether this Manager still waits for a Run or owes an ACK there.
        # Not wired yet means not known, which is never IDLE.
        self.open_work: Callable[[str], bool] | None = None
        #: Identity and topology of each last good read: one ``node`` read may
        #: follow only while they are the same.
        self._good_rounds: dict[str, tuple] = {}
        #: Last row of each PPU: what an early round shows for those not due.
        self._rows: dict[str, tuple[float, dict[str, Any]]] = {}
        #: When the observer hook last ran: its ACK retries keep their pace.
        self._hooked_at: dict[str, float] = {}
        self._early = False
        # Set by the poller that runs the rounds: it is stopping.
        self.stopping: Callable[[], bool] = lambda: False

    def _status_lock(self, endpoint: str) -> Condition:
        with self._status_guard:
            return self._status_locks.setdefault(endpoint, Condition(Lock()))

    def latest_status(self, endpoint: str, *, after: float = 0.0
                      ) -> tuple[int, dict[str, Any] | None]:
        """Consume a bounded-age observation without issuing a PPU request.

        Its version, read under the same lock, is what ``wait_status`` needs.
        After a failed read there is no evidence (None) until the next
        successful one; failures never extend the last success's age limit.
        """
        with self._status_lock(endpoint):
            observed = self._status_observed_at.get(endpoint)
            max_age = self.config.poll_interval_s + self.config.request_timeout_s * 4
            if observed is None or monotonic() - observed > max_age:
                raise PPUTransportError("PPU status observation is unavailable or stale")
            version = self._status_versions[endpoint]
            if observed <= after or endpoint in self._status_lost:
                return version, None
            return version, deepcopy(self._status_recent[endpoint])

    def wait_status(self, endpoint: str, seen_version: int, timeout_s: float) -> None:
        """Wait up to ``timeout_s`` for a successful read newer than ``seen_version``.

        A failed read wakes nobody: the caller's own interval still observes it.
        """
        published = self._status_lock(endpoint)
        with published:
            published.wait_for(
                lambda: self._status_versions.get(endpoint, 0) != seen_version, timeout_s)

    def observe_status(self, endpoint: str, read: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        """One fresh PPU Status read for concurrent UI and transaction observers."""
        lock = self._status_lock(endpoint)
        seen_version = self._status_versions.get(endpoint, 0)
        with lock:
            if (self._status_versions.get(endpoint, 0) != seen_version
                    and "node_role" not in self._status_recent[endpoint]):
                return deepcopy(self._status_recent[endpoint])
            # A failed read never turns a stale cache entry into admission
            # evidence. Other PPUs use different locks and remain independent.
            # A read that crosses admission cannot prove the Job was present.
            started_at = monotonic()
            try:
                status = read()
            except Exception:
                self._status_lost.add(endpoint)
                raise
            self._status_recent[endpoint] = deepcopy(status)
            self._status_observed_at[endpoint] = started_at
            self._status_lost.discard(endpoint)
            self._status_versions[endpoint] = self._status_versions.get(endpoint, 0) + 1
            lock.notify_all()
            return status

    def _publish_node(self, endpoint: str, node: dict[str, Any], started_at: float) -> None:
        """Share a ``/api/node`` read with the Job lanes unless a newer read exists.

        It verifies no Resources, so ``observe_status`` never returns it.
        """
        lock = self._status_lock(endpoint)
        with lock:
            if self._status_observed_at.get(endpoint, 0.0) >= started_at:
                return
            self._status_recent[endpoint] = deepcopy(node)
            self._status_observed_at[endpoint] = started_at
            self._status_lost.discard(endpoint)
            self._status_versions[endpoint] = self._status_versions.get(endpoint, 0) + 1
            lock.notify_all()

    def _registry_entries(self) -> tuple[PPURegistryEntry, ...]:
        return self.registry_provider() if self.registry_provider is not None else self.config.ppus

    def registry_snapshot(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": MANAGER_SERVICE_NAME,
            "contract_version": MANAGER_CONTRACT_VERSION,
            "ppus": [
                {"endpoint": entry.endpoint, "alias": entry.alias}
                for entry in self._registry_entries()
            ],
        }

    def fleet_snapshot(self) -> dict[str, Any]:
        entries = self._registry_entries()
        if entries:
            workers = min(len(entries), 8)
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="plasma-manager") as executor:
                ppus = self._poll_round(executor, entries)
        else:
            ppus = []

        ppu_ids = [
            item["ppu"]["ppu_id"]
            for item in ppus
            if isinstance(item.get("ppu"), dict) and item["ppu"].get("ppu_id")
        ]
        duplicate_ids = {ppu_id for ppu_id, count in Counter(ppu_ids).items() if count > 1}
        if duplicate_ids:
            for item in ppus:
                ppu = item.get("ppu")
                if isinstance(ppu, dict) and ppu.get("ppu_id") in duplicate_ids:
                    item["identity_conflict"] = True
                    item["errors"].append(
                        f"duplicate ppu_id '{ppu['ppu_id']}' reported by multiple registry endpoints"
                    )

        trusted_ppus = [
            item
            for item in ppus
            if isinstance(item.get("ppu"), dict) and not item["identity_conflict"]
        ]
        facilities: dict[str, dict[str, Any]] = {}
        for item in trusted_ppus:
            ppu = item["ppu"]
            facility_id = ppu["facility_id"]
            ppu_id = ppu["ppu_id"]
            facility = facilities.setdefault(
                facility_id,
                {
                    "facility_id": facility_id,
                    "ppu_ids": [],
                    "site_count": 0,
                    "enabled_site_count": 0,
                },
            )
            facility["ppu_ids"].append(ppu_id)
            facility["site_count"] += ppu["site_count"]
            facility["enabled_site_count"] += ppu["enabled_site_count"]

        reachable = sum(item["gateway_live"] for item in ppus)
        ready = sum(item["execution_ready"] for item in ppus)
        reported_sites = sum(item["ppu"]["site_count"] for item in trusted_ppus)
        enabled_sites = sum(item["ppu"]["enabled_site_count"] for item in trusted_ppus)
        degraded = any(item["errors"] or not item["execution_ready"] for item in ppus)

        return {
            "ok": True,
            "service": MANAGER_SERVICE_NAME,
            "contract_version": MANAGER_CONTRACT_VERSION,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "degraded": degraded,
            "summary": {
                "configured_ppus": len(ppus),
                "reachable_ppus": reachable,
                "ready_ppus": ready,
                "identified_ppus": len(trusted_ppus),
                "reported_sites": reported_sites,
                "enabled_sites": enabled_sites,
                "identity_conflicts": len(duplicate_ids),
            },
            "facilities": sorted(facilities.values(), key=lambda item: item["facility_id"]),
            "ppus": ppus,
        }

    def _working(self, endpoint: str) -> bool:
        return self.open_work is not None and self.open_work(endpoint)

    def _work_interval_s(self) -> float:
        return min(OPEN_WORK_INTERVAL_S, self.config.poll_interval_s)

    def next_round_s(self) -> float:
        """When the poller reads again: sooner while a PPU has open work.

        That round reads only the PPUs that one request can tell about; every
        other one, a failing PPU too, keeps the configured interval. No timeout
        or age limit changes.
        """
        self._early = any(self._one_request(entry.endpoint) for entry in self._registry_entries())
        return self._work_interval_s() if self._early else self.config.poll_interval_s

    def _one_request(self, endpoint: str) -> bool:
        return endpoint in self._good_rounds and self._working(endpoint)

    def _recent(self, entry: PPURegistryEntry) -> dict[str, Any] | None:
        """In an early round: the last row of a PPU that is not due yet."""
        known = self._rows.get(entry.endpoint)
        if (known is None or self._one_request(entry.endpoint)
                or monotonic() - known[0] >= 0.75 * self.config.poll_interval_s):
            return None
        return {**known[1], "alias": entry.alias, "errors": list(known[1]["errors"]), "not_read": True}

    def _poll_round(self, executor: ThreadPoolExecutor,
                    entries: tuple[PPURegistryEntry, ...]) -> list[dict[str, Any]]:
        """One read of every PPU; the round ends when the slowest one ended.

        A Job lane learns its result only from these reads. So a healthy PPU
        with open work is read again meanwhile, one work interval after
        its last read ended, as in a round of its own: never two reads of one
        PPU at once. A PPU whose last read failed waits for the next round.
        The reads share the workers of the round: while silent PPUs hold all
        of them, nobody is read.
        """
        def read(entry: PPURegistryEntry) -> tuple[dict[str, Any], float]:
            row, ended = self._poll_one(entry), monotonic()
            self._rows[entry.endpoint] = (ended, {**row, "errors": list(row["errors"])})
            return row, ended

        early, self._early = self._early, False
        if early:
            recent = {entry.endpoint: row for entry in entries
                      if (row := self._recent(entry)) is not None}
            if recent:
                due = tuple(entry for entry in entries if entry.endpoint not in recent)
                fresh = iter(self._poll_round(executor, due) if due else ())
                return [recent[entry.endpoint] if entry.endpoint in recent else next(fresh)
                        for entry in entries]
        first: list[Future] = [executor.submit(read, entry) for entry in entries]
        latest = list(first)
        while not all(future.done() for future in first) and not self.stopping():
            now = monotonic()
            pause = self.config.poll_interval_s
            for index, entry in enumerate(entries):
                if not latest[index].done():
                    continue
                result, ended = latest[index].result()
                if (not result["contract_compatible"] or result["errors"]
                        or not self._working(entry.endpoint)):
                    continue
                left = ended - now + (self._work_interval_s() if self._one_request(entry.endpoint)
                                      else self.config.poll_interval_s)
                if left <= 0:
                    latest[index] = executor.submit(read, entry)
                else:
                    pause = min(pause, left)
            wait(first, timeout=pause)
        return [future.result()[0] for future in latest]

    @staticmethod
    def _idle_key(payload: dict[str, Any]) -> tuple | None:
        """What must stay equal for the last full round of an IDLE PPU to hold."""
        key = payload.get("ppu_id"), payload.get("revision")
        return key if (payload.get("operation_state") == "IDLE"
                       and all(isinstance(part, str) and part for part in key)) else None

    def _poll_one(self, entry: PPURegistryEntry) -> dict[str, Any]:
        result: dict[str, Any] = {
            "endpoint": entry.endpoint,
            "alias": entry.alias,
            "gateway_live": False,
            "execution_ready": False,
            "transport_state": "unknown",
            "execution_state": "unknown",
            "contract_compatible": False,
            "identity_conflict": False,
            "operation_state": None,
            "ppu": None,
            "sites": [],
            "errors": [],
        }
        client = self.client_factory(entry.endpoint, self.config.request_timeout_s)

        try:
            # An IDLE PPU needs one small request; anything but the same IDLE
            # answer runs the full round below, in this round.
            known, answer = self._idle_rounds.pop(entry.endpoint, None), None
            working = self._working(entry.endpoint)
            good = self._good_rounds.pop(entry.endpoint, None)
            if working and good is not None:
                # After a good full round one ``node`` read says all a Job lane
                # needs. Anything but a good answer runs the full round below, in
                # this round; no answer at all is judged now, after one timeout.
                # A bad answer that took so long that a silent full round would end
                # later than ``poll_interval_s`` and one timeout is judged now too.
                started_at = monotonic()
                try:
                    _, node = client.node()
                    self._validate_node(node)
                    self._validate_status(node, node)
                    if self._topology(node) != good:
                        raise PPUHTTPError("PPU identity or topology changed")
                    return self._good_round(entry, result, node, node, started_at)
                except PPUTransportError:
                    result["transport_state"] = "unreachable"
                    raise
                except PPUHTTPError:
                    if (monotonic() - started_at
                            > self.config.poll_interval_s - self._work_interval_s()):
                        raise
            if known is not None and self.open_work is not None and not working:
                try:
                    answer = client.readiness()
                except PPUTransportError as exc:
                    # Asking again would only wait as long again. A connection
                    # without an answer is named by the next, full round.
                    result["transport_state"] = (
                        "unreachable" if isinstance(exc.__cause__, URLError) else "unknown")
                    raise
                except PPUHTTPError:
                    pass
                if (answer is not None and answer[0] == 200 and answer[1].get("ok") is True
                        and answer[1].get("gateway") == "alive" and answer[1].get("execution") == "ready"
                        and self._idle_key(answer[1]) == known[0]):
                    self._idle_rounds[entry.endpoint] = known
                    result.update(
                        gateway_live=True, execution_ready=True, transport_state="reachable",
                        execution_state="ready", contract_compatible=True,
                        operation_state="IDLE", ppu=dict(known[1]), sites=list(known[2]))
                    return result

            try:
                _, live = client.liveness()
            except PPUTransportError as exc:
                result["transport_state"] = "unreachable"
                result["errors"].append(str(exc))
                return result
            except PPUHTTPError as exc:
                # The client received an HTTP response but could not satisfy the
                # liveness contract (status/payload/JSON). Transport therefore worked.
                result["transport_state"] = "reachable"
                result["errors"].append(str(exc))
                return result

            # Reaching an HTTP response is distinct from satisfying the fleet contract.
            # Contract/payload errors must not be reported as network outages.
            result["transport_state"] = "reachable"
            if live.get("ok") is not True or live.get("gateway") != "alive":
                raise PPUHTTPError("liveness payload does not declare an alive Gateway")
            result["gateway_live"] = True

            readiness_status, readiness = answer or client.readiness()
            if readiness_status == 503 or readiness.get("execution") != "ready":
                result["execution_state"] = "unavailable"
                error = readiness.get("error")
                message = error.get("message") if isinstance(error, dict) else None
                result["errors"].append(str(message or "local PPU execution is unavailable"))
                return result
            if readiness.get("ok") is not True:
                raise PPUHTTPError("readiness payload is invalid")
            readiness_ppu_id = readiness.get("ppu_id")
            if not isinstance(readiness_ppu_id, str) or not readiness_ppu_id:
                raise PPUHTTPError("readiness payload is missing ppu_id")
            result["execution_ready"] = True
            result["execution_state"] = "ready"

            started_at = monotonic()
            _, node = client.node()
            self._validate_node(node)
            if readiness_ppu_id != node["ppu"]["ppu_id"]:
                raise PPUHTTPError("/api/health/ready and /api/node disagree on ppu_id")
            result["contract_compatible"] = True

            if isinstance(node.get("sites"), list):
                status = node
            else:  # an older PPU: its Sites are only in the full Status
                status = self.observe_status(entry.endpoint, lambda: client.status()[1])
            self._good_round(entry, result, node, status, started_at)
            key = self._idle_key(readiness)
            if key is not None and key == self._idle_key(node["ppu"]) == self._idle_key(status["ppu"]):
                # A reused row never repeats the Resource verdict of an earlier round.
                self._idle_rounds[entry.endpoint] = (key, result["ppu"], [
                    {**site, "execution_capabilities": None} for site in result["sites"]])
            return result
        except Exception as exc:
            result["errors"].append(str(exc))
            return result

    def _good_round(self, entry: PPURegistryEntry, result: dict[str, Any], node: dict[str, Any],
                    status: dict[str, Any], started_at: float) -> dict[str, Any]:
        """The row of a validated node, shared with the Job lanes."""
        self._validate_status(node, status)
        if status is node:
            self._publish_node(entry.endpoint, node, started_at)
        last = self._hooked_at.get(entry.endpoint)
        if self.on_status_observed is not None and (
                not self._working(entry.endpoint) or last is None
                or started_at - last >= 0.75 * self.config.poll_interval_s):
            self._hooked_at[entry.endpoint] = started_at
            self.on_status_observed(entry.endpoint)
        result.update(gateway_live=True, execution_ready=True, transport_state="reachable",
                      execution_state="ready", contract_compatible=True,
                      ppu=dict(node["ppu"]), sites=list(status["sites"]),
                      operation_state=status["ppu"].get("operation_state"))
        if status is node:      # an older PPU has no Sites in ``node``: always full rounds
            self._good_rounds[entry.endpoint] = self._topology(node)
        return result

    @staticmethod
    def _topology(node: dict[str, Any]) -> tuple:
        """What a validated ``node`` says the PPU is, without its moving state."""
        return (*(node["ppu"][key] for key in _IDENTITY),
                tuple((site["site_id"], site.get("enabled")) for site in node["sites"]))

    @staticmethod
    def _validate_node(node: dict[str, Any]) -> None:
        if node.get("ok") is not True:
            raise PPUHTTPError("/api/node did not return ok=true")
        if node.get("contract_version") != PPU_FLEET_CONTRACT_VERSION:
            raise PPUHTTPError(
                f"unsupported PPU fleet contract version: {node.get('contract_version')!r}"
            )
        if node.get("node_role") != "ppu":
            raise PPUHTTPError("/api/node does not describe a PPU")
        if node.get("manager_required") is not False:
            raise PPUHTTPError("PPU violates standalone-first manager_required=false invariant")
        ppu = node.get("ppu")
        if not isinstance(ppu, dict):
            raise PPUHTTPError("/api/node is missing PPU identity")
        for key in ("ppu_id", "facility_id", "model"):
            if not isinstance(ppu.get(key), str) or not ppu[key]:
                raise PPUHTTPError(f"/api/node is missing ppu.{key}")
        site_count = ppu.get("site_count")
        enabled_site_count = ppu.get("enabled_site_count")
        if isinstance(site_count, bool) or not isinstance(site_count, int) or site_count < 0:
            raise PPUHTTPError("/api/node ppu.site_count must be a non-negative integer")
        if (
            isinstance(enabled_site_count, bool)
            or not isinstance(enabled_site_count, int)
            or not 0 <= enabled_site_count <= site_count
        ):
            raise PPUHTTPError("/api/node ppu.enabled_site_count is invalid")

    @staticmethod
    def _validate_status(node: dict[str, Any], status: dict[str, Any]) -> None:
        if status.get("ok") is not True:
            raise PPUHTTPError("/api/status did not return ok=true")
        ppu = status.get("ppu")
        sites = status.get("sites")
        if not isinstance(ppu, dict) or not isinstance(sites, list):
            raise PPUHTTPError("/api/status is missing canonical PPU/Site topology")
        for key in _IDENTITY:
            if ppu.get(key) != node["ppu"].get(key):
                raise PPUHTTPError(f"/api/node and /api/status disagree on ppu.{key}")
        if len(sites) != node["ppu"]["site_count"]:
            raise PPUHTTPError("/api/status Site count disagrees with /api/node")
        site_ids = [site.get("site_id") for site in sites if isinstance(site, dict)]
        if len(site_ids) != len(sites) or any(
            isinstance(site_id, bool) or not isinstance(site_id, int) or site_id < 1
            for site_id in site_ids
        ):
            raise PPUHTTPError("/api/status contains invalid canonical site_id values")
        if len(site_ids) != len(set(site_ids)):
            raise PPUHTTPError("/api/status contains duplicate site_id values")

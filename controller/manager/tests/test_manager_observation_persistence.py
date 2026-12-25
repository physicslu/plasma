from __future__ import annotations

import sqlite3
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from plasma_manager.config import ManagerConfigError, load_manager_config
from plasma_manager.observation import FleetObservationStore
from plasma_manager.persistence import ObservationPersistenceError, SQLiteObservationPersistence


class SequenceFleetSource:
    def __init__(self, snapshots):
        self.snapshots = list(snapshots)

    def fleet_snapshot(self):
        if not self.snapshots:
            raise AssertionError("no fleet snapshot remains")
        return deepcopy(self.snapshots.pop(0))


def fleet_snapshot(
    observed_at: str,
    *,
    healthy: bool,
    ppu_id: str = "ppu-a",
    enabled_sites: int = 1,
):
    ppu = {
        "ppu_id": ppu_id,
        "facility_id": "factory-a",
        "model": "test-ppu",
        "site_count": 2,
        "enabled_site_count": enabled_sites,
    }
    sites = [
        {"site_id": 1, "enabled": enabled_sites >= 1, "state": "idle"},
        {"site_id": 2, "enabled": enabled_sites >= 2, "state": "idle"},
    ]
    item = {
        "endpoint": "http://ppu-a",
        "alias": "ppu-a",
        "gateway_live": healthy,
        "execution_ready": healthy,
        "transport_state": "reachable" if healthy else "unreachable",
        "execution_state": "ready" if healthy else "unknown",
        "contract_compatible": healthy,
        "identity_conflict": False,
        "ppu": ppu if healthy else None,
        "sites": sites if healthy else [],
        "errors": [] if healthy else ["simulated PPU offline"],
    }
    return {
        "ok": True,
        "service": "plasma-manager",
        "contract_version": "1",
        "observed_at": observed_at,
        "degraded": not healthy,
        "summary": {
            "configured_ppus": 1,
            "reachable_ppus": int(healthy),
            "ready_ppus": int(healthy),
            "identified_ppus": int(healthy),
            "reported_sites": 2 if healthy else 0,
            "enabled_sites": enabled_sites if healthy else 0,
            "identity_conflicts": 0,
        },
        "facilities": [],
        "ppus": [item],
    }


class ManagerObservationPersistenceConfigTests(unittest.TestCase):
    def load(self, text: str):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manager.yaml"
            path.write_text(text, encoding="utf-8")
            return load_manager_config(path)

    def test_observation_database_is_opt_in_and_requires_absolute_path(self):
        self.assertIsNone(self.load("ppus: []\n").observation_db_path)
        config = self.load(
            "manager:\n  observation_db_path: /var/lib/plasma/manager-observations.sqlite3\nppus: []\n"
        )
        self.assertEqual(
            config.observation_db_path,
            Path("/var/lib/plasma/manager-observations.sqlite3"),
        )
        with self.assertRaises(ManagerConfigError):
            self.load("manager:\n  observation_db_path: relative.sqlite3\nppus: []\n")


class SQLiteObservationPersistenceTests(unittest.TestCase):
    def record(self, observed_at="2026-08-19T06:00:00+00:00", ppu_id="ppu-a"):
        return {
            "observed_at": observed_at,
            "ppu": {"ppu_id": ppu_id},
            "sites": [{"site_id": 1}],
        }

    def test_replace_round_trips_and_prunes_removed_endpoints(self):
        with tempfile.TemporaryDirectory() as directory:
            persistence = SQLiteObservationPersistence(Path(directory) / "observations.sqlite3")
            persistence.replace({"http://ppu-a": self.record()})
            self.assertEqual(persistence.load()["http://ppu-a"]["ppu"]["ppu_id"], "ppu-a")

            persistence.replace(
                {"http://ppu-b": self.record("2026-08-19T06:01:00+00:00", "ppu-b")}
            )
            records = persistence.load()
            self.assertEqual(set(records), {"http://ppu-b"})
            self.assertEqual(records["http://ppu-b"]["ppu"]["ppu_id"], "ppu-b")

    def test_only_changed_rows_are_rewritten(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observations.sqlite3"
            persistence = SQLiteObservationPersistence(path)
            records = {f"http://ppu-{n}": self.record(ppu_id=f"ppu-{n}") for n in range(8)}
            persistence.replace(records)
            with sqlite3.connect(path) as connection:
                connection.executescript(
                    "CREATE TABLE touched (op TEXT, endpoint TEXT);"
                    "CREATE TRIGGER i AFTER INSERT ON observations BEGIN"
                    " INSERT INTO touched VALUES ('write', NEW.endpoint); END;"
                    "CREATE TRIGGER d AFTER DELETE ON observations BEGIN"
                    " INSERT INTO touched VALUES ('delete', OLD.endpoint); END;")

            def touched():
                with sqlite3.connect(path) as connection:
                    rows = connection.execute("SELECT op, endpoint FROM touched").fetchall()
                    connection.execute("DELETE FROM touched")
                return rows

            persistence.replace(records)
            self.assertEqual(touched(), [])
            records["http://ppu-3"] = self.record("2026-08-19T06:01:00+00:00", "ppu-3")
            del records["http://ppu-5"]
            records["http://ppu-9"] = self.record(ppu_id="ppu-9")
            persistence.replace(records)
            self.assertEqual(sorted(touched()), [("delete", "http://ppu-5"), ("write", "http://ppu-3"),
                                                 ("write", "http://ppu-9")])
            self.assertEqual(persistence.load(), records)

    def test_future_schema_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observations.sqlite3"
            with sqlite3.connect(path) as connection:
                connection.execute("PRAGMA user_version = 99")
            persistence = SQLiteObservationPersistence(path)
            with self.assertRaisesRegex(RuntimeError, "unsupported observation database schema"):
                persistence.load()


class FleetObservationDurabilityTests(unittest.TestCase):
    def test_restart_restores_last_known_as_stale_when_ppu_is_offline(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observations.sqlite3"
            first = FleetObservationStore(
                SequenceFleetSource(
                    [fleet_snapshot("2026-08-19T06:00:00+00:00", healthy=True)]
                ),
                SQLiteObservationPersistence(path),
            ).fleet_snapshot()
            self.assertEqual(first["ppus"][0]["observation"]["state"], "current")
            self.assertEqual(first["observation_store"]["mode"], "sqlite")
            self.assertTrue(first["observation_store"]["healthy"])
            self.assertTrue(first["observation_store"]["writable"])

            restarted = FleetObservationStore(
                SequenceFleetSource(
                    [fleet_snapshot("2026-08-19T06:00:10+00:00", healthy=False)]
                ),
                SQLiteObservationPersistence(path),
            ).fleet_snapshot()
            ppu = restarted["ppus"][0]
            self.assertEqual(ppu["observation"]["state"], "stale")
            self.assertTrue(ppu["observation"]["stale"])
            self.assertEqual(ppu["observation"]["last_success_at"], "2026-08-19T06:00:00+00:00")
            self.assertEqual(ppu["observation"]["stale_age_s"], 10.0)
            self.assertIsNone(ppu["ppu"])
            self.assertEqual(ppu["last_known"]["ppu"]["ppu_id"], "ppu-a")
            self.assertEqual(restarted["summary"]["known_ppus"], 1)
            self.assertEqual(restarted["summary"]["stale_ppus"], 1)
            self.assertEqual(restarted["summary"]["reported_sites"], 0)

    def test_recovered_current_observation_replaces_durable_last_known_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observations.sqlite3"
            FleetObservationStore(
                SequenceFleetSource(
                    [fleet_snapshot("2026-08-19T06:00:00+00:00", healthy=True, enabled_sites=1)]
                ),
                SQLiteObservationPersistence(path),
            ).fleet_snapshot()

            recovered = FleetObservationStore(
                SequenceFleetSource(
                    [fleet_snapshot("2026-08-19T06:01:00+00:00", healthy=True, enabled_sites=2)]
                ),
                SQLiteObservationPersistence(path),
            ).fleet_snapshot()
            self.assertEqual(recovered["ppus"][0]["observation"]["state"], "current")

            offline_after_restart = FleetObservationStore(
                SequenceFleetSource(
                    [fleet_snapshot("2026-08-19T06:01:10+00:00", healthy=False)]
                ),
                SQLiteObservationPersistence(path),
            ).fleet_snapshot()
            last_known = offline_after_restart["ppus"][0]["last_known"]
            self.assertEqual(last_known["observed_at"], "2026-08-19T06:01:00+00:00")
            self.assertTrue(last_known["sites"][1]["enabled"])

    def test_only_new_content_is_written_and_last_seen_is_not_last_persisted(self):
        writes = []

        class Counting(SQLiteObservationPersistence):
            def replace(self, records):
                writes.append(1)
                super().replace(records)

        def seen(store):
            return store.fleet_snapshot()["ppus"][0]["observation"]

        def at(second, enabled_sites=1):
            return fleet_snapshot(f"2026-08-19T06:00:{second:02d}+00:00", healthy=True,
                                  enabled_sites=enabled_sites)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observations.sqlite3"
            store = FleetObservationStore(
                SequenceFleetSource([at(0), at(2), at(4), at(6, 2)]), Counting(path))
            stamps = [(o["last_success_at"][17:19], o["last_persisted_at"][17:19])
                      for o in (seen(store) for _ in range(4))]
            self.assertEqual(stamps, [("00", "00"), ("02", "00"), ("04", "00"), ("06", "06")])
            self.assertEqual(len(writes), 2)

            # Restart: unchanged content is not written again.
            again = FleetObservationStore(SequenceFleetSource([at(8, 2)]), Counting(path))
            observed = seen(again)
            self.assertEqual((observed["last_success_at"][17:19], observed["last_persisted_at"][17:19]),
                             ("08", "06"))
            self.assertEqual(len(writes), 2)

    def test_one_changed_ppu_does_not_rewrite_the_others(self):
        written = []

        class Recording(SQLiteObservationPersistence):
            def replace(self, records):
                written.append({key: value["observed_at"][17:19] for key, value in records.items()})
                super().replace(records)

        def at(second, enabled_b=1):
            value = fleet_snapshot(f"2026-08-19T06:00:{second:02d}+00:00", healthy=True)
            other = fleet_snapshot("", healthy=True, ppu_id="ppu-b", enabled_sites=enabled_b)["ppus"][0]
            value["ppus"].append({**other, "endpoint": "http://ppu-b", "alias": "ppu-b"})
            return value

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "observations.sqlite3"
            store = FleetObservationStore(SequenceFleetSource([at(0), at(2, 2)]), Recording(path))
            store.fleet_snapshot()
            shown = store.fleet_snapshot()["ppus"][0]["observation"]
            self.assertEqual(written, [{"http://ppu-a": "00", "http://ppu-b": "00"},
                                       {"http://ppu-a": "00", "http://ppu-b": "02"}])
            self.assertEqual((shown["last_success_at"][17:19], shown["last_persisted_at"][17:19]),
                             ("02", "00"))
            self.assertEqual({key: value["observed_at"][17:19] for key, value
                              in SQLiteObservationPersistence(path).load().items()}, written[-1])

    def test_progress_alone_is_shown_but_not_written(self):
        writes = []

        class Counting(SQLiteObservationPersistence):
            def replace(self, records):
                writes.append(records)
                super().replace(records)

        def at(second, percent, state="running", job="job-1"):
            value = fleet_snapshot(f"2026-08-19T06:00:{second:02d}+00:00", healthy=True)
            value["ppus"][0]["sites"][0].update(
                state="busy", current_job_id=job, current_stage="program", current_progress=percent,
                latest_job={"job_id": job, "state": state, "stage": "program",
                            "progress_percent": percent, "bytes_done": percent,
                            "stage_events": [percent], "updated_at": str(second)})
            return value

        with tempfile.TemporaryDirectory() as directory:
            store = FleetObservationStore(SequenceFleetSource([
                at(0, 1), at(2, 40), at(4, 90), at(6, 100, "success"), at(8, 1, job="job-2")]),
                Counting(Path(directory) / "observations.sqlite3"))
            shown = [store.fleet_snapshot()["ppus"][0]["last_known"]["sites"][0]["current_progress"]
                     for _ in range(5)]
        self.assertEqual(shown, [1, 40, 90, 100, 1])
        # The first Job, its end and the next Job; the full row is what is kept.
        self.assertEqual([r["http://ppu-a"]["sites"][0]["latest_job"]["progress_percent"]
                          for r in writes], [1, 100, 1])

    def test_write_failure_keeps_current_fleet_state_and_is_retried(self):
        class FlakyPersistence:
            mode = "sqlite"

            def __init__(self):
                self.replace_calls = 0

            def load(self):
                return {}

            def replace(self, records):
                self.replace_calls += 1
                if self.replace_calls == 1:
                    raise ObservationPersistenceError("simulated write failure")

        persistence = FlakyPersistence()
        store = FleetObservationStore(
            SequenceFleetSource(
                [
                    fleet_snapshot("2026-08-19T06:00:00+00:00", healthy=True),
                    fleet_snapshot("2026-08-19T06:00:02+00:00", healthy=True),
                ]
            ),
            persistence,
        )
        failed = store.fleet_snapshot()
        self.assertEqual(failed["ppus"][0]["observation"]["state"], "current")
        self.assertEqual(failed["summary"]["reported_sites"], 2)
        self.assertFalse(failed["observation_store"]["healthy"])
        self.assertTrue(failed["observation_store"]["writable"])
        self.assertIn("simulated write failure", failed["observation_store"]["last_error"])

        recovered = store.fleet_snapshot()
        self.assertTrue(recovered["observation_store"]["healthy"])
        self.assertEqual(persistence.replace_calls, 2)

    def test_load_failure_quarantines_database_for_process_lifetime(self):
        class CorruptPersistence:
            mode = "sqlite"

            def __init__(self):
                self.replace_calls = 0

            def load(self):
                raise ObservationPersistenceError("simulated corrupt database")

            def replace(self, records):
                self.replace_calls += 1
                raise AssertionError("quarantined database must not be overwritten")

        persistence = CorruptPersistence()
        snapshot = FleetObservationStore(
            SequenceFleetSource(
                [fleet_snapshot("2026-08-19T06:00:00+00:00", healthy=True)]
            ),
            persistence,
        ).fleet_snapshot()
        self.assertEqual(snapshot["ppus"][0]["observation"]["state"], "current")
        self.assertEqual(snapshot["summary"]["reported_sites"], 2)
        self.assertFalse(snapshot["observation_store"]["healthy"])
        self.assertFalse(snapshot["observation_store"]["writable"])
        self.assertIn("simulated corrupt database", snapshot["observation_store"]["last_error"])
        self.assertEqual(persistence.replace_calls, 0)

    def test_programming_defect_is_not_downgraded_to_storage_health(self):
        class BrokenPersistence:
            mode = "sqlite"

            def load(self):
                return {}

            def replace(self, records):
                raise AttributeError("simulated programming defect")

        store = FleetObservationStore(
            SequenceFleetSource(
                [fleet_snapshot("2026-08-19T06:00:00+00:00", healthy=True)]
            ),
            BrokenPersistence(),
        )
        with self.assertRaisesRegex(AttributeError, "simulated programming defect"):
            store.fleet_snapshot()

    def test_memory_mode_preserves_pr45_restart_semantics(self):
        first = FleetObservationStore(
            SequenceFleetSource([fleet_snapshot("2026-08-19T06:00:00+00:00", healthy=True)])
        ).fleet_snapshot()
        self.assertEqual(first["observation_store"]["mode"], "memory")
        self.assertFalse(first["observation_store"]["writable"])

        restarted = FleetObservationStore(
            SequenceFleetSource([fleet_snapshot("2026-08-19T06:00:10+00:00", healthy=False)])
        ).fleet_snapshot()
        self.assertEqual(restarted["ppus"][0]["observation"]["state"], "unknown")
        self.assertIsNone(restarted["ppus"][0]["last_known"])
        self.assertEqual(restarted["summary"]["unknown_ppus"], 1)


if __name__ == "__main__":
    unittest.main()

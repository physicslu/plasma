from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from plasma_manager import production_log as pl


ROOT = Path(__file__).resolve().parents[3]
START_ID = "a" * 32
OTHER_START_ID = "b" * 32

SCRIPT = ROOT / "scripts/plasma_cs_deploy_preflight.py"
spec = importlib.util.spec_from_file_location("plasma_cs_deploy_preflight", SCRIPT)
assert spec is not None and spec.loader is not None
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


def store(root: Path, **lists: list) -> None:
    """Replace the Manager's durable runs/starts/batches through the real
    production-log writer. Entity keys are positional, so a fixture may hold
    duplicate or invalid identities for the preflight to reject."""
    log = pl.ProductionLog(root / pl.DIRECTORY_NAME)
    try:
        entities: dict[str, dict] = {}
        for kind, field in (("run", "runs"), ("start", "starts")):
            if field in lists:
                entities[kind] = {f"{kind}{i}": dict(r) for i, r in enumerate(lists[field])}
        if "batches" in lists:
            heads, units = {}, {}
            for i, batch in enumerate(lists["batches"]):
                parts = batch.get("units") if isinstance(batch.get("units"), list) else []
                heads[f"b{i}"] = {**{k: v for k, v in batch.items() if k != "units"},
                                  "unit_count": len(parts)}
                units.update({f"b{i}#{j}": dict(u) for j, u in enumerate(parts)})
            entities.update(batch=heads, unit=units)
        log.append([pl.event("TEST.ENTITY", f"{kind} {key}", entity=kind, key=key, new=value)
                    for kind, table in entities.items() for key, value in table.items()]
                   or [pl.event("TEST.EMPTY", "nothing")], barrier=True)
    finally:
        log.close()


def snapshot(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def fake_http(url: str) -> dict:
    if url.endswith("/api/health/live"):
        return {"ok": True, "manager": "alive"}
    if url.endswith("/api/status"):
        return {"ppu": {"execution": {
            "busy": False, "active_job_count": 0,
            "owner_kind": None, "owner_id": None,
        }}}
    raise AssertionError(url)


@pytest.fixture()
def state(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setattr(preflight, "http_json", fake_http)
    (tmp_path / "manager.yaml").write_text("manager:\n  registry_state_path: " + json.dumps(str(tmp_path / "registry.json")) + "\n")
    def live_http(url):
        if "/api/programming/starts/" not in url:
            return fake_http(url)
        sid = url.rsplit("/", 1)[1]
        open_state = pl.read_open_state(tmp_path / pl.DIRECTORY_NAME)
        data = {"runs": list(open_state.get("run", {}).values()),
                "starts": list(open_state.get("start", {}).values())}
        start = next(x for x in data["starts"] if x["start_id"] == sid)
        view = {"start_id": sid, "kind": start["kind"], "read_only": True, "state": "NOT_ACCEPTED"}
        if start["state"] == "CONSUMED":
            kind = start["kind"]
            if kind == "run":
                row = next(r for r in data["runs"] if r["run_id"] == start["run_id"])
            else:
                rows = preflight.production_log_view(tmp_path)[1]["batches"]
                row = next(r for r in rows if r["batch_id"] == start["batch_id"])
            view.update(state="OUTCOME_UNKNOWN" if row["outcome"] == "OUTCOME_UNKNOWN" else "TERMINAL_CONFIRMED", outcome=row["outcome"], acknowledged=row.get("acknowledged"))
            view[kind] = row
        return {"ok": True, "reconciliation": view}
    monkeypatch.setattr(preflight, "http_json", live_http)
    store(tmp_path, runs=[], starts=[], batches=[])
    return tmp_path


def check(state: Path) -> dict:
    return preflight.check(state, "http://127.0.0.1:18280", "http://ppu:18080", state / "manager.yaml")


def test_idle_preflight_passes_with_no_journal_mutation(state: Path) -> None:
    before = snapshot(state)
    result = check(state)
    assert result["result"] == "PASS"
    assert result["ppu_execution"] == "IDLE"
    assert result["admission_quiesce"] == "NOT_IMPLEMENTED"
    assert snapshot(state) == before


@pytest.mark.parametrize("outcome,execution", [
    (None, "RUNNING"), ("OUTCOME_UNKNOWN", "COMPLETED")
])
def test_v2_batch_unresolved_blocks(state: Path, outcome, execution) -> None:
    store(state, batches=[{
                      "batch_id": "abc", "state": "running" if outcome is None else "finished",
                      "execution_status": execution, "outcome": outcome,
                      "units": [{"outcome": outcome, "attempts": []}],
                  }])
    with pytest.raises(preflight.Blocked, match="unresolved/running"):
        check(state)


@pytest.mark.parametrize("run", [
    {"run_id": "x", "plan": {"plan_id": START_ID}, "state": "finished", "acknowledged": False, "outcome": None},
    {"run_id": "x", "plan": {"plan_id": START_ID}, "state": "finished", "outcome": "OUTCOME_UNKNOWN", "acknowledged": False},
])
def test_unresolved_run_blocks(state: Path, run: dict) -> None:
    store(state, runs=[run], starts=[])
    with pytest.raises(preflight.Blocked, match="Run"):
        check(state)


def test_ppu_busy_blocks(state: Path, monkeypatch) -> None:
    def busy(url: str) -> dict:
        value = fake_http(url)
        if url.endswith("/api/status"):
            value["ppu"]["execution"]["busy"] = True
        return value
    monkeypatch.setattr(preflight, "http_json", busy)
    with pytest.raises(preflight.Blocked, match="active/unknown execution owner"):
        check(state)


def test_unobservable_ppu_blocks(state: Path, monkeypatch) -> None:
    def broken(url: str) -> dict:
        return {"ok": True, "manager": "alive"} if url.endswith("/api/health/live") else {"ppu": {}}
    monkeypatch.setattr(preflight, "http_json", broken)
    with pytest.raises(preflight.Blocked, match="not observable"):
        check(state)


def test_corrupted_production_log_blocks_without_mutation(state: Path) -> None:
    (state / pl.DIRECTORY_NAME / pl.HEAD_NAME).write_text("{invalid")
    before = snapshot(state)
    with pytest.raises(preflight.Blocked, match="unreadable transaction evidence"):
        check(state)
    assert snapshot(state) == before


@pytest.mark.parametrize("name, payload", [
    ("programming-batches.json", b'{"schema": "plasma.manager.programming-batch-journal.v1"}'),
    ("programming-batches.json.v2", b"{invalid"),
    ("bundle-programming-runs.json", b"\xff"),
    ("programming-batches.json.pre-production-log", b"[]"),
])
def test_legacy_controller_state_blocks_without_mutation(state: Path, name, payload) -> None:
    """Legacy journals are never read: like the Manager, the preflight
    refuses until an operator has handled them."""
    (state / name).write_bytes(payload)
    before = snapshot(state)
    with pytest.raises(preflight.Blocked, match="legacy Controller state"):
        check(state)
    assert snapshot(state) == before


def test_deployment_hook_runs_preflight_twice_and_never_uses_z2_ssh() -> None:
    code = (ROOT / "utilities/plasmactl/backends/plasmactl-local-control-station").read_text()
    section = code.split("deploy_profile() {", 1)[1].split("parse_options()", 1)[0]
    assert section.count("run_deployment_preflight") == 2
    assert section.index("run_deployment_preflight") < section.index("prepare_release")
    assert "plasma_cs_deploy_preflight.py" in code
    assert "ssh " not in section


def set_starts(state: Path, starts: list[dict], runs: list[dict] | None = None) -> None:
    store(state, starts=starts, **({"runs": runs} if runs is not None else {}))


def start_record(kind: str = "batch", status: str = "ISSUED", **extra) -> dict:
    return {"start_id": START_ID, "kind": kind, "state": status, **extra}


def completed_v2_batch(start_id: str = START_ID) -> dict:
    return {"batch_id": "batch-1", "start_id": start_id,
            "state": "finished", "execution_status": "COMPLETED", "outcome": "PASS",
            "targets": [{"ppu_alias": "z2", "site_ids": [2]}],
            "units": [{"ppu_alias": "z2", "site_id": 2, "outcome": "PASS", "attempts": [{"state": "finished", "outcome": "PASS"}]}]}


def test_consumed_start_requires_matching_batch(state: Path) -> None:
    set_starts(state, [start_record(status="CONSUMED", batch_id="batch-1")])
    with pytest.raises(preflight.Blocked, match="admitted Batch record missing"):
        check(state)
    store(state, batches=[completed_v2_batch()])
    assert check(state)["journal"]["starts"] == 1


@pytest.mark.parametrize("kind, outcome, live_state, live_outcome, passes", [
    ("batch", "PASS", "TERMINAL_CONFIRMED", "PASS", True),
    ("run", "FAIL", "TERMINAL_CONFIRMED", "FAIL", True),
    ("run", "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", "OUTCOME_UNKNOWN", True),
    ("batch", "PASS", "TERMINAL_CONFIRMED", "FAIL", False),       # live disagrees
    ("batch", "PASS", "ACCEPTED_RUNNING", None, False),           # still active
])
def test_settled_start_is_proved_by_its_outcome_and_the_live_manager(
        state: Path, monkeypatch, kind, outcome, live_state, live_outcome, passes) -> None:
    """UEL-01: a closed Run / Batch left the open set; its start keeps the
    outcome it ended with (START.SETTLED), which the live Manager confirms."""
    set_starts(state, [start_record(kind=kind, status="CONSUMED", outcome=outcome,
                                    **({"batch_id": "batch-1"} if kind == "batch"
                                       else {"run_id": "run-1"}))])

    def live(url):
        if "/api/programming/starts/" not in url:
            return fake_http(url)
        return {"ok": True, "reconciliation": {
            "start_id": START_ID, "kind": kind, "read_only": True,
            "state": live_state, "outcome": live_outcome}}
    monkeypatch.setattr(preflight, "http_json", live)
    if passes:
        assert check(state)["result"] == "PASS"
    else:
        with pytest.raises(preflight.Blocked):
            check(state)


def test_consumed_batch_identity_mismatch_blocks(state: Path) -> None:
    set_starts(state, [start_record(status="CONSUMED", batch_id="batch-1")])
    store(state, batches=[completed_v2_batch(OTHER_START_ID)])
    with pytest.raises(preflight.Blocked, match="admitted Batch record missing"):
        check(state)


def test_consumed_start_requires_matching_run(state: Path) -> None:
    set_starts(state, [start_record(kind="run", status="CONSUMED", run_id="run-1")])
    with pytest.raises(preflight.Blocked, match="admitted Run record missing"):
        check(state)
    set_starts(state, [start_record(kind="run", status="CONSUMED", run_id="run-1")],
               [{"run_id": "run-1", "plan": {"plan_id": START_ID}, "state": "finished", "acknowledged": False, "outcome": "PASS"}])
    assert check(state)["result"] == "PASS"


def test_consumed_run_unknown_requires_explicit_acknowledgement(state: Path) -> None:
    record = start_record(kind="run", status="CONSUMED", run_id="run-1")
    run = {"run_id": "run-1", "plan": {"plan_id": START_ID}, "state": "finished",
           "outcome": "OUTCOME_UNKNOWN", "acknowledged": False}
    set_starts(state, [record], [run])
    with pytest.raises(preflight.Blocked, match="unknown/unacknowledged"):
        check(state)
    run["acknowledged"] = True
    set_starts(state, [record], [run])
    assert check(state)["result"] == "PASS"


def test_issued_start_must_be_reconciled_not_accepted(state: Path, monkeypatch) -> None:
    set_starts(state, [start_record()])
    def pending(url: str) -> dict:
        if "/api/programming/starts/" in url:
            return {"ok": True, "reconciliation": {
                "start_id": START_ID, "kind": "batch", "read_only": True,
                "state": "ACCEPTANCE_PENDING"}}
        return fake_http(url)
    monkeypatch.setattr(preflight, "http_json", pending)
    with pytest.raises(preflight.Blocked, match="admission not proved inactive"):
        check(state)

    def expired(url: str) -> dict:
        value = pending(url)
        if "/api/programming/starts/" in url:
            value["reconciliation"]["state"] = "NOT_ACCEPTED"
        return value
    monkeypatch.setattr(preflight, "http_json", expired)
    assert check(state)["journal"]["starts"] == 1


def test_issued_start_reconciliation_mismatch_fails_closed(state: Path, monkeypatch) -> None:
    set_starts(state, [start_record()])
    def wrong(url: str) -> dict:
        if "/api/programming/starts/" in url:
            return {"ok": True, "reconciliation": {
                "start_id": OTHER_START_ID, "kind": "batch", "read_only": True,
                "state": "NOT_ACCEPTED"}}
        return fake_http(url)
    monkeypatch.setattr(preflight, "http_json", wrong)
    with pytest.raises(preflight.Blocked, match="admission not proved inactive"):
        check(state)


def test_voided_start_has_no_admitted_transaction(state: Path) -> None:
    set_starts(state, [start_record(status="VOIDED")])
    assert check(state)["journal"]["starts"] == 1
    store(state, batches=[completed_v2_batch()])
    with pytest.raises(preflight.Blocked, match="voided Start has admitted"):
        check(state)


def test_duplicate_or_invalid_starts_block(state: Path) -> None:
    set_starts(state, [start_record(status="VOIDED"), start_record(status="VOIDED")])
    with pytest.raises(preflight.Blocked, match="duplicate/invalid"):
        check(state)
    set_starts(state, [start_record(status="SURPRISE")])
    with pytest.raises(preflight.Blocked, match="duplicate/invalid"):
        check(state)


def test_bogus_terminal_batch_outcome_blocks(state: Path) -> None:
    row = completed_v2_batch()
    row["outcome"] = "UNRECOGNIZED_PASS"
    store(state, batches=[row])
    with pytest.raises(preflight.Blocked, match="nonterminal or invalid outcome"):
        check(state)


def test_bogus_site_and_attempt_outcomes_block(state: Path) -> None:
    row = completed_v2_batch()
    row["units"][0]["outcome"] = "ALMOST_PASS"
    store(state, batches=[row])
    with pytest.raises(preflight.Blocked, match="Site outcome"):
        check(state)
    row["units"][0]["outcome"] = "PASS"
    row["units"][0]["attempts"][0]["outcome"] = "UNDEFINED"
    store(state, batches=[row])
    with pytest.raises(preflight.Blocked, match="attempt"):
        check(state)


def test_unknown_batch_execution_status_blocks(state: Path) -> None:
    row = completed_v2_batch()
    row["execution_status"] = "QUEUED"
    store(state, batches=[row])
    with pytest.raises(preflight.Blocked, match="execution status"):
        check(state)


def test_duplicate_start_claim_by_distinct_batches_blocks(state: Path) -> None:
    first = completed_v2_batch()
    second = {**first, "batch_id": "batch-2"}
    store(state, batches=[first, second])
    with pytest.raises(preflight.Blocked, match="claimed by multiple Batches"):
        check(state)


def test_batch_aggregate_disagrees_with_site_blocks(state: Path) -> None:
    row = completed_v2_batch()
    row["units"][0]["outcome"] = "BLOCKED"
    row["units"][0]["attempts"] = []
    store(state, batches=[row])
    with pytest.raises(preflight.Blocked, match="aggregate/Site outcomes disagree"):
        check(state)


def test_run_invalid_terminal_state_or_outcome_blocks(state: Path) -> None:
    run = {"run_id": "x", "plan": {"plan_id": START_ID}, "state": "accepted", "acknowledged": False, "outcome": "PASS"}
    set_starts(state, [], [run])
    with pytest.raises(preflight.Blocked, match="outcome not terminal"):
        check(state)
    run.update(state="finished", outcome="UNRECOGNIZED")
    set_starts(state, [], [run])
    with pytest.raises(preflight.Blocked, match="invalid terminal outcome"):
        check(state)


def test_missing_evidence_is_not_new_install_idle(state):
    (state / pl.DIRECTORY_NAME / pl.HEAD_NAME).unlink()
    with pytest.raises(preflight.Blocked, match="production log: missing"):
        check(state)


@pytest.mark.parametrize('config', [None, '{}', 'manager: {}',
    'manager:\n  registry_state_path: /other/registry.json',
    'manager:\n  registry_state_path: registry.json', 'manager: [bad]'])
def test_config_must_prove_actual_journal_directory(state, config):
    path = state / 'manager.yaml'
    if config is None:
        path.unlink()
    else:
        path.write_text(config)
    with pytest.raises(preflight.Blocked, match='journal location'):
        check(state)


@pytest.mark.parametrize('outcome', ['PASS', 'FAIL', 'BLOCKED'])
def test_known_terminal_runs_pass(state, outcome):
    set_starts(state, [start_record(kind='run', status='CONSUMED', run_id='r')],
               [{'run_id': 'r', 'plan': {'plan_id': START_ID}, 'state': 'finished',
                 'outcome': outcome, 'acknowledged': False}])
    assert check(state)['result'] == 'PASS'


@pytest.mark.parametrize('changes', [
    {'outcome': 'UNKNOWN'}, {'outcome': 'PARTIAL'}, {'state': 'running'},
    {'state': None}, {'acknowledged': 'true'}, {'run_id': None}, {'plan': []},
])
def test_malformed_terminal_run_blocks(state, changes):
    run = {'run_id': 'r', 'plan': {'plan_id': START_ID}, 'state': 'finished',
           'outcome': 'PASS', 'acknowledged': False, **changes}
    set_starts(state, [], [run])
    with pytest.raises(preflight.Blocked):
        check(state)


def test_duplicate_run_and_batch_ids_block(state):
    run = {'run_id': 'r', 'plan': {'plan_id': START_ID}, 'state': 'finished',
           'outcome': 'PASS', 'acknowledged': False}
    set_starts(state, [], [run, run])
    with pytest.raises(preflight.Blocked, match='duplicate'):
        check(state)
    set_starts(state, [], [])
    row = completed_v2_batch()
    store(state, batches=[row, row])
    with pytest.raises(preflight.Blocked, match='duplicate Batch'):
        check(state)


@pytest.mark.parametrize('status', ['CONSUMED', 'VOIDED', 'ISSUED'])
def test_live_unknown_start_blocks_even_when_local_history_looks_terminal(state, monkeypatch, status):
    if status == 'CONSUMED':
        store(state, batches=[completed_v2_batch()])
    set_starts(state, [start_record(status=status, batch_id='batch-1')])
    def unknown(url):
        if '/api/programming/starts/' in url:
            return {'ok': True, 'reconciliation': {'start_id': START_ID,
                    'kind': 'batch', 'read_only': True, 'state': 'OUTCOME_UNKNOWN',
                    'reason': 'JOURNAL_INCONSISTENT'}}
        return fake_http(url)
    monkeypatch.setattr(preflight, 'http_json', unknown)
    before = snapshot(state)
    with pytest.raises(preflight.Blocked, match='admission not proved inactive'):
        check(state)
    assert before == snapshot(state)


@pytest.mark.parametrize('field', ['busy', 'active_job_count', 'owner_kind', 'owner_id'])
def test_missing_ppu_owner_evidence_blocks(state, monkeypatch, field):
    def missing(url):
        value = fake_http(url)
        if url.endswith('/api/status'):
            del value['ppu']['execution'][field]
        return value
    monkeypatch.setattr(preflight, 'http_json', missing)
    with pytest.raises(preflight.Blocked, match='active/unknown execution owner'):
        check(state)


def test_unavailable_manager_blocks(state, monkeypatch):
    def unavailable(url):
        raise preflight.Blocked('endpoint unavailable')
    monkeypatch.setattr(preflight, 'http_json', unavailable)
    with pytest.raises(preflight.Blocked, match='endpoint unavailable'):
        check(state)


@pytest.mark.parametrize('outcome', ['PASS', 'FAIL', 'PARTIAL', 'BLOCKED'])
def test_v2_terminal_outcomes_and_stopped_skips(state, outcome):
    row = completed_v2_batch()
    row['outcome'] = outcome
    row['units'][0]['outcome'] = 'PASS' if outcome == 'PARTIAL' else outcome
    if outcome == 'PARTIAL':
        row['execution_status'] = 'STOPPED'
        row['targets'][0]['site_ids'].append(3)
        row['units'].append({'ppu_alias': 'z2', 'site_id': 3, 'outcome': None,
                             'status': 'SKIPPED', 'attempts': []})
    store(state, batches=[row])
    assert check(state)['result'] == 'PASS'


@pytest.mark.parametrize('checkpoint', [1, 2])
def test_actual_deploy_flow_stops_at_either_checkpoint(tmp_path, checkpoint):
    import subprocess
    code = (ROOT / 'utilities/plasmactl/backends/plasmactl-local-control-station').read_text()
    deploy = 'deploy_profile() {' + code.split('deploy_profile() {', 1)[1].split('parse_options()', 1)[0]
    trace = tmp_path / 'trace'
    # Execute the real deploy function with host-only stubs. Any activation
    # call is forbidden; second-check failure may only follow release build.
    stubs = '''
set -Eeuo pipefail
# Extracted deploy_profile() needs the CLI mode flag initialized explicitly.
dev_fresh_state=0
state_dir="$(dirname "$trace")/state"
lock_profile_maintenance() { :; }
require_linux_user_runtime() { :; }
require_command() { :; }
resolve_base_python() { :; }
validate_settings() { :; }
require_clean_source() { :; }
require_owned_installation() { :; }
require_catalog_or_confirmation() { :; }
systemctl() { echo SYSTEMCTL_FORBIDDEN >> "$trace"; return 99; }
current_sha() { echo abc; }
prepare_release() { echo build >> "$trace"; prepared_release=/unused; }
count=0
run_deployment_preflight() {
  count=$((count+1))
  echo "check$count" >> "$trace"
  if (( count == checkpoint )); then return 2; fi
}
readlink() { echo ACTIVATION_FORBIDDEN >> "$trace"; return 99; }
'''
    result = subprocess.run(['bash', '-c', stubs + deploy + '\ndeploy_profile'],
                            env={'PATH': '/usr/bin:/bin', 'trace': str(trace),
                                 'checkpoint': str(checkpoint)}, capture_output=True, text=True)
    assert result.returncode == 2, result.stderr
    assert trace.read_text().splitlines() == (['check1'] if checkpoint == 1
                                             else ['check1', 'build', 'check2'])


@pytest.mark.parametrize('changes', [
    {'execution_status': None}, {'targets': []},
    {'targets': [{'ppu_alias': 'z2', 'site_ids': [True]}]},
    {'targets': [{'ppu_alias': 'other', 'site_ids': [2]}]},
    {'units': None}, {'units': [{'outcome': 'PASS'}]},
])
def test_malformed_v2_terminal_routing_blocks(state, changes):
    row = {**completed_v2_batch(), **changes}
    store(state, batches=[row])
    with pytest.raises(preflight.Blocked):
        check(state)


def partial_repeat_batch() -> dict:
    """A stopped Manual Repeat Batch as the 2-Site HIL left it (2026-11-19)."""
    row = completed_v2_batch()
    row.update(outcome="PARTIAL", execution_status="STOPPED")
    row["units"][0].update(outcome="PARTIAL", status="FINISHED", attempts=[], cycle={
        "planned": 3, "settled": 1, "pass": 1, "fail": 0, "state": "ENDED",
        "disposition": "STOPPED"})
    return row


def test_stopped_repeat_partial_site_is_terminal(state: Path) -> None:
    store(state, batches=[partial_repeat_batch()])
    assert check(state)["result"] == "PASS"


@pytest.mark.parametrize("change", [
    {"cycle": None},
    {"status": "RUNNING"},
    {"cycle": {"planned": 3, "settled": 0, "pass": 0, "fail": 0, "state": "ENDED"}},
    {"cycle": {"planned": 3, "settled": 3, "pass": 3, "fail": 0, "state": "ENDED"}},
    {"cycle": {"planned": 3, "settled": 2, "pass": 1, "fail": 0, "state": "ENDED"}},
    {"cycle": {"planned": 3, "settled": 1, "pass": 1, "fail": 0,
               "state": "AWAITING_CONTINUE"}},
])
def test_inconsistent_partial_site_blocks(state: Path, change) -> None:
    row = partial_repeat_batch()
    row["units"][0].update(change)
    store(state, batches=[row])
    with pytest.raises(preflight.Blocked, match="PARTIAL Site Cycle record"):
        check(state)

def test_fresh_process_uses_candidate_manager_not_active_release(state, tmp_path):
    """Reproduce Run #2193: active release predates production_log."""
    import subprocess
    import sys

    old_site = tmp_path / "active-release-site-packages"
    old_manager = old_site / "plasma_manager"
    old_manager.mkdir(parents=True)
    (old_manager / "__init__.py").write_text("", encoding="utf-8")
    before = snapshot(state)
    command = """
import json, runpy, sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
namespace = runpy.run_path(sys.argv[1])
journal = namespace["check_transactions"](Path(sys.argv[3]))
from plasma_manager import production_log
print(json.dumps({"reader": production_log.__file__, "batches": journal["batches"],
                  "runs": journal["runs"]}))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", command, str(SCRIPT), str(old_site), str(state)],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert Path(observed["reader"]).resolve() == (
        ROOT / "controller/manager/src/plasma_manager/production_log.py"
    ).resolve()
    assert observed["batches"] == observed["runs"] == 0
    assert snapshot(state) == before


def test_missing_candidate_reader_does_not_fall_back_to_installed_package(tmp_path):
    import subprocess
    import sys

    scripts = tmp_path / "scripts"
    scripts.mkdir()
    copied_script = scripts / SCRIPT.name
    copied_script.write_bytes(SCRIPT.read_bytes())
    state = tmp_path / "state"
    state.mkdir()
    config = tmp_path / "manager.yaml"
    config.write_text("manager:\n  registry_state_path: " +
                      json.dumps(str(state / "registry.json")) + "\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", str(copied_script), "--state-dir", str(state),
         "--manager-config", str(config), "--manager-url", "http://127.0.0.1:1",
         "--ppu-endpoint", "http://127.0.0.1:1"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 2, result.stderr
    assert json.loads(result.stdout) == {
        "result": "BLOCKED", "reason": "candidate Manager production log source missing"
    }
    assert not list(state.iterdir())


def legacy_reader_fixture(tmp_path):
    # The v1 reader is supplied by the installed historical release at use.
    # This fixture exercises the new custody boundary, not the old reader.
    import hashlib
    import re
    from types import SimpleNamespace

    directory = tmp_path / "production-log"
    directory.mkdir()
    schema = "plasma.manager.production-log.v1"
    (directory / "HEAD.json").write_text(json.dumps({"schema": schema}))
    source = directory / "20261220_120000.jsonl"
    def digest(record):
        return hashlib.sha256(json.dumps(record, sort_keys=True).encode()).hexdigest()
    data = {"batch_id": "historic", "outcome": "PASS"}
    rows = [{"seq": 1, "kind": "history", "data": {**data, "record_id": digest(data)}}]
    def records(path, **kwargs):
        for i, line in enumerate(path.read_text().splitlines()):
            yield i, len(line), json.loads(line)
    def write():
        source.write_text("".join(json.dumps(row) + "\n" for row in rows))
    write()
    reader = SimpleNamespace(
        SCHEMA=schema, HEAD_NAME="HEAD.json", SETTINGS_NAME="settings.json",
        LOCK_NAME=".lock", FILE_RE=re.compile(r"\d{8}_\d{6}\.jsonl"),
        HISTORY_KINDS=("history",), file_order=lambda name: name,
        refuse_legacy_state=lambda _: None, read_working_set=lambda _: {},
        assemble_batches=lambda _: [], iter_committed=records,
        _resolving=records, record_digest=digest,
    )
    return directory, source, rows, write, reader


def test_legacy_custody_review_preserves_bytes_and_refuses_duplicate_or_mixed_history(tmp_path):
    import hashlib
    directory, source, rows, write, reader = legacy_reader_fixture(tmp_path)
    before = snapshot(tmp_path)
    exported = []
    result = preflight.legacy_archive_review(tmp_path, reader, export=exported.append)
    assert result["history_records"] == result["committed_records"] == 1
    assert result["files"][source.name]["sha256"] == hashlib.sha256(source.read_bytes()).hexdigest()
    assert exported == rows and snapshot(tmp_path) == before
    # Reopening the original archive and its derived export must prove the
    # same count, full raw inventory and exact export bytes.
    export_path = tmp_path.parent / f"{tmp_path.name}-export.jsonl"
    sealed = preflight.export_legacy_history(tmp_path, reader, export_path)
    assert preflight.verify_legacy_archive(tmp_path, reader, export_path, sealed) == sealed
    assert sealed["history_export_sha256"] == hashlib.sha256(export_path.read_bytes()).hexdigest()
    data_bytes = export_path.read_bytes()
    export_path.write_bytes(data_bytes + b"\n")
    with pytest.raises(preflight.Blocked, match="export digest mismatch"):
        preflight.verify_legacy_archive(tmp_path, reader, export_path, sealed)
    export_path.write_bytes(data_bytes)
    with pytest.raises(preflight.Blocked, match="custody mismatch"):
        preflight.verify_legacy_archive(tmp_path, reader, export_path,
                                        {**sealed, "history_records": 99})
    assert snapshot(tmp_path) == before
    # Only pending legacy obligations may block archival; export never
    # overwrites a prior export and never writes inside the original state.
    for run in (
        {"run_id": "R", "plan": {"plan_id": "P"}, "state": "running",
         "outcome": None, "acknowledged": False},
        {"run_id": "R", "plan": {"plan_id": "P"}, "state": "finished",
         "outcome": "OUTCOME_UNKNOWN", "acknowledged": True},
        {"run_id": "R", "plan": {"plan_id": "P"}, "state": "finished",
         "outcome": "PASS", "acknowledged": True, "receipt": {"evidence_ack_pending": True}},
    ):
        reader.read_working_set = lambda _, run=run: {"run": {"R": run}}
        with pytest.raises(preflight.Blocked):
            preflight.legacy_archive_review(tmp_path, reader)
    reader.read_working_set = lambda _: {}
    with pytest.raises(preflight.Blocked, match="outside"):
        preflight.export_legacy_history(tmp_path, reader, tmp_path / "bad.jsonl")
    rows.append({**rows[0], "seq": 2})
    write()
    with pytest.raises(preflight.Blocked, match="duplicate"):
        preflight.legacy_archive_review(tmp_path, reader)
    rows.pop()
    write()
    (directory / "new.log").write_text("v2")
    with pytest.raises(preflight.Blocked, match="unexpected file"):
        preflight.legacy_archive_review(tmp_path, reader)


def test_legacy_transaction_fingerprint_does_not_confuse_notice_flush_with_admission():
    journal = {"starts": [{"start_id": "s", "state": "VOIDED"}],
               "run_records": [], "batch_records": {}}
    review = {"journal": journal, "history_sha256": "a" * 64,
              "history_records": 1, "committed_records": 19,
              "files": {"old.jsonl": {"bytes": 100}}}
    digest = preflight.legacy_transaction_digest(review)
    assert preflight.legacy_transaction_digest(
        {**review, "committed_records": 20, "files": {"old.jsonl": {"bytes": 115}}}) == digest
    journal["starts"][0]["state"] = "ISSUED"
    assert preflight.legacy_transaction_digest(review) != digest
    journal["starts"][0]["state"] = "VOIDED"
    assert preflight.legacy_transaction_digest({**review, "history_sha256": "b" * 64}) != digest


def test_legacy_full_fleet_recheck_requires_every_endpoint_and_stable_registry(tmp_path, monkeypatch):
    from plasma_manager.registry import PPURegistryStore
    from plasma_manager.config import PPURegistryEntry
    path = tmp_path / "registry.json"
    ppus = (PPURegistryEntry(endpoint="http://one:80", alias="one"),
            PPURegistryEntry(endpoint="http://two:80", alias="two"))
    registry = PPURegistryStore(ppus, path)
    seen = []
    busy = set()
    def http(url):
        seen.append(url)
        if url.endswith("/api/registry"):
            return {"ok": True, **registry.snapshot()}
        return {"ppu": {"execution": {"busy": url in busy, "active_job_count": 0,
                                      "owner_kind": None, "owner_id": None}}}
    monkeypatch.setattr(preflight, "http_json", http)
    scope = preflight.legacy_fleet_scope(tmp_path, ppus[0].endpoint,
                                         manager_url="http://manager")
    assert scope["observed_ppus"] == 2
    assert seen == ["http://manager/api/registry", "http://one:80/api/status", "http://two:80/api/status"]
    busy.add("http://two:80/api/status")
    with pytest.raises(preflight.Blocked, match="active/unknown"):
        preflight.legacy_fleet_scope(tmp_path, ppus[0].endpoint)
    with pytest.raises(preflight.Blocked, match="not in the persisted"):
        preflight.legacy_fleet_scope(tmp_path, "http://different")
    busy.clear()
    path.write_text(path.read_text().replace("http://two:80", "http://three:80"))
    with pytest.raises(preflight.Blocked, match="registry differ"):
        preflight.legacy_fleet_scope(tmp_path, ppus[0].endpoint, manager_url="http://manager")


def test_legacy_stopped_recheck_requires_exact_transaction_and_fleet_scope(tmp_path, monkeypatch):
    review = {"journal": {"starts": [], "run_records": [], "batch_records": {}, "batches": 0, "runs": 0},
              "history_sha256": "a" * 64, "history_records": 1, "committed_records": 1}
    scope = {"observed_ppus": 2, "registry_sha256": "b" * 64}
    monkeypatch.setattr(preflight, "legacy_archive_review", lambda *args: review)
    monkeypatch.setattr(preflight, "legacy_fleet_scope", lambda *args: scope)
    expected = {**preflight.legacy_custody_report(review), **scope}
    assert preflight.recheck_legacy_stopped(tmp_path, None, "http://one", expected) == expected
    review["history_sha256"] = "c" * 64
    with pytest.raises(preflight.Blocked, match="changed"):
        preflight.recheck_legacy_stopped(tmp_path, None, "http://one", expected)
    review["history_sha256"] = "a" * 64
    scope["registry_sha256"] = "d" * 64
    with pytest.raises(preflight.Blocked, match="changed"):
        preflight.recheck_legacy_stopped(tmp_path, None, "http://one", expected)


def test_legacy_writer_lock_is_exclusive_and_never_created_or_replaced(tmp_path):
    fcntl = pytest.importorskip("fcntl")
    if not hasattr(__import__("os"), "O_NOFOLLOW"):
        pytest.skip("Linux managed service lock")
    directory = tmp_path / "production-log"
    directory.mkdir()
    path = directory / pl.LOCK_NAME
    with pytest.raises(preflight.Blocked, match="missing or held"):
        with preflight.locked_legacy_log(tmp_path, pl):
            pytest.fail("missing lock must not be created")
    assert not path.exists()
    path.touch()
    with path.open("rb") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(preflight.Blocked, match="missing or held"):
            with preflight.locked_legacy_log(tmp_path, pl):
                pytest.fail("old writer still holds its lock")
    with preflight.locked_legacy_log(tmp_path, pl):
        with path.open("rb") as writer:
            with pytest.raises(OSError):
                fcntl.flock(writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
    path.unlink()
    target = tmp_path / "unrelated"
    target.touch()
    path.symlink_to(target)
    with pytest.raises(preflight.Blocked, match="missing or held"):
        with preflight.locked_legacy_log(tmp_path, pl):
            pytest.fail("symlink lock rejected")


def test_seal_interruption_reuses_exact_receipt_and_never_overwrites_new_epoch(tmp_path, monkeypatch):
    pytest.importorskip("fcntl")
    import os

    state = tmp_path / "state"
    state.mkdir()
    directory, _, _, _, reader = legacy_reader_fixture(state)
    (directory / ".lock").touch()
    archive = state.with_name(state.name + ".production-log-v1")
    archive.mkdir()
    intent = archive / "pending.json"
    scope = {"registry_sha256": "a" * 64, "observed_ppus": 2}
    monkeypatch.setattr(preflight, "legacy_fleet_scope", lambda *args: scope)
    fence_checks = []
    monkeypatch.setattr(preflight, "verify_managed_fence",
                        lambda *_: fence_checks.append(True))
    binding = preflight.cutover_binding(state, intent, "1" * 40, "2" * 40,
                                        "http://one", "http://manager")
    expected = {**preflight.legacy_custody_report(preflight.legacy_archive_review(state, reader)), **scope}
    preflight.create_custody_json(intent, {"binding": binding, "live": expected})
    real_rename = os.rename
    with monkeypatch.context() as patch:
        def interrupted(*args):
            raise OSError("interrupted before archive rename")
        patch.setattr(os, "rename", interrupted)
        with pytest.raises(OSError, match="interrupted"):
            preflight.seal_stopped_legacy(state, reader, intent, binding, tmp_path / "manager")
    assert directory.is_dir() and not (archive / "production-log").exists()
    receipt_bytes = (archive / "custody.json").read_bytes()
    export_bytes = (archive / "history.jsonl").read_bytes()
    assert os.rename is real_rename
    sealed = preflight.seal_stopped_legacy(state, reader, intent, binding, tmp_path / "manager")
    assert sealed["history_records"] == 1 and not directory.exists()
    assert (archive / "custody.json").read_bytes() == receipt_bytes
    assert (archive / "history.jsonl").read_bytes() == export_bytes
    assert preflight.seal_stopped_legacy(state, reader, intent, binding, tmp_path / "manager") == sealed
    with pytest.raises(preflight.Blocked, match="binding"):
        preflight.seal_stopped_legacy(state, reader, intent, {**binding, "new_sha": "3" * 40},
                                      tmp_path / "manager")
    scope["registry_sha256"] = "b" * 64
    with pytest.raises(preflight.Blocked, match="scope"):
        preflight.seal_stopped_legacy(state, reader, intent, binding, tmp_path / "manager")
    scope["registry_sha256"] = "a" * 64
    log = pl.ProductionLog(directory)
    log.append([pl.event("RUN.ACCEPTED", "new fixture", entity="run", key="new-1",
                        new={"run_id": "new-1", "state": "accepted", "outcome": None})], barrier=True)
    log.append([pl.event("RUN.RESULT", "new fixture PASS", entity="run", key="new-1",
                        set={"state": "finished", "outcome": "PASS"}, close=True)], barrier=True)
    log.close()
    before = snapshot(state)
    with pytest.raises(preflight.Blocked, match="both active and archived"):
        preflight.seal_stopped_legacy(state, reader, intent, binding, tmp_path / "manager")
    assert snapshot(state) == before and len(fence_checks) >= 3
    log = pl.ProductionLog(directory)
    try:
        assert len(list(log.scan(events=("RUN.RESULT",)))) == 1
    finally:
        log.close()
    assert preflight.verify_legacy_archive(archive, reader, archive / "history.jsonl", sealed) == sealed


def test_native_fence_requires_owned_loaded_condition_and_stopped_processes(tmp_path, monkeypatch):
    from types import SimpleNamespace
    unit = tmp_path / "plasma-local-manager.service"
    console = unit.with_name("plasma-control-station.service")
    dropin = unit.with_name(unit.name + ".d") / "90-production-log-cutover.conf"
    dropin.parent.mkdir()
    intent = tmp_path / "pending.json"
    intent.touch()
    dropin.write_text(f"[Unit]\nConditionPathExists=!{intent}\n")
    manager_props = {"ActiveState": "inactive", "MainPID": "0", "FragmentPath": str(unit),
                     "DropInPaths": str(dropin), "KillMode": "control-group"}
    console_props = {"ActiveState": "inactive", "MainPID": "0", "FragmentPath": str(console),
                     "DropInPaths": "", "KillMode": "control-group"}
    def show(args, **kwargs):
        props = manager_props if args[3] == unit.name else console_props
        return SimpleNamespace(stdout="\n".join(f"{key}={value}" for key, value in props.items()))
    monkeypatch.setattr(preflight.subprocess, "run", show)
    preflight.verify_managed_fence(unit, intent)
    for target, key, bad in (
        (manager_props, "ActiveState", "active"), (manager_props, "MainPID", "42"),
        (manager_props, "FragmentPath", "/foreign"), (manager_props, "DropInPaths", ""),
        (manager_props, "DropInPaths", str(dropin) + " /override"),
        (console_props, "ActiveState", "active"), (console_props, "KillMode", "process"),
    ):
        old = target[key]
        target[key] = bad
        with pytest.raises(preflight.Blocked, match="not stopped"):
            preflight.verify_managed_fence(unit, intent)
        target[key] = old
    dropin.write_text("[Unit]\nConditionPathExists=/wrong\n")
    with pytest.raises(preflight.Blocked, match="missing or changed"):
        preflight.verify_managed_fence(unit, intent)

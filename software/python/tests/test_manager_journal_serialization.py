"""Host-only regression for the two atomic Manager journal snapshot writers."""

import json
import io
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from plasma_manager import programming, programming_batch


@pytest.fixture(params=["run", "batch"])
def writer(tmp_path, request):
    path = tmp_path / f"{request.param}.json"
    if request.param == "run":
        owner = object.__new__(programming.BundleProgrammingWorkflow)
        owner._runs = {}
        owner._starts = {}
        owner.pruned_batch_ids = set()
        owner.journal_path = path
        owner._forget_unretained_runs_locked = lambda _retained: None
        module = programming
    else:
        owner = object.__new__(programming_batch.ProgrammingBatchCoordinator)
        owner._v2_path = path
        owner._batches = {}
        owner._legacy_ids = set()
        owner.workflow = SimpleNamespace(pruned_batch_ids=set())
        module = programming_batch
    return owner._write_journal_locked, path, module


def test_atomic_journal_matches_prior_serialization_and_permissions(writer):
    write, path, _module = writer
    write()
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert path.read_bytes() == json.dumps(payload, sort_keys=True).encode("utf-8")
    assert path.stat().st_mode & 0o777 == 0o600
    assert not list(path.parent.glob(f".{path.name}.*"))


def test_nested_unicode_null_and_large_record_keep_exact_bytes(writer):
    write, path, module = writer
    record = {"label": "測試 Δ", "nested": {"null": None, "items": [1, True, "x" * 65536]}}
    if module is programming:
        owner = write.__self__
        owner._runs = {"run-1": SimpleNamespace(
            run_id="run-1", outcome="PASS", created_at="2026-12-04T00:00:00Z", lane_held=False, receipt=None,
            journal_dict=lambda: record)}
    else:
        write.__self__._batches = {"batch-1": {
            "batch_id": "batch-1", "outcome": "PASS",
            "created_at": "2026-12-04T00:00:00Z", **record}}
    write()
    payload = json.loads(path.read_text(encoding="utf-8"))
    old = io.StringIO()
    json.dump(payload, old, sort_keys=True)
    assert path.read_bytes() == old.getvalue().encode("utf-8")
    assert "\\u6e2c\\u8a66" in old.getvalue()


@pytest.mark.parametrize("stage", ["serialize", "write", "flush", "fsync", "replace"])
def test_failed_snapshot_keeps_committed_journal_and_cleans_temp(writer, monkeypatch, stage):
    write, path, module = writer
    write()
    committed = path.read_bytes()

    def fail(*_args, **_kwargs):
        raise OSError(stage)

    with monkeypatch.context() as patch:
        if stage == "serialize":
            patch.setattr(module.json, "dumps", fail)
        elif stage in ("write", "flush"):
            real_fdopen = os.fdopen

            class FaultStream:
                def __init__(self, stream):
                    self.stream = stream

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return self.stream.__exit__(*args)

                def write(self, value):
                    return fail() if stage == "write" else self.stream.write(value)

                def flush(self):
                    return fail() if stage == "flush" else self.stream.flush()

                def fileno(self):
                    return self.stream.fileno()

            patch.setattr(module.os, "fdopen", lambda *a, **kw: FaultStream(real_fdopen(*a, **kw)))
        elif stage == "fsync":
            patch.setattr(module.os, "fsync", fail)
        else:
            patch.setattr(module.os, "replace", fail)
        with pytest.raises(OSError, match=stage):
            write()

    assert path.read_bytes() == committed
    assert not list(path.parent.glob(f".{path.name}.*"))

#!/usr/bin/env python3
"""Keep the retired Issue #981 bootstrap preflight hosted-only."""
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[3] / ".github/workflows/plasma-codex-swpc-preflight.yml"


def self_test() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "pull_request:" in workflow and "push:" in workflow
    assert "contents: read" in workflow and "persist-credentials: false" in workflow
    assert [line.strip() for line in workflow.splitlines()
            if line.lstrip().startswith("runs-on:")] == ["runs-on: ubuntu-24.04"]
    for token in ("issue_comment", "workflow_dispatch", "workflow_call",
                  "pull_request_target", "secrets: inherit", "write-all",
                  "self-hosted", "plasma-integration", "SWPC-plasma-ci"):
        assert token not in workflow, f"Retired or privileged workflow route: {token}"
    print("SWPC Codex bootstrap preflight hosted-only contract PASS")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("self-test",))
    parser.parse_args()
    self_test()

# Release notes adapted from github.com/anarthrous-eda/FYSA at 51a942d
# for FYPA's version tags and downloads. AGPL-3.0-or-later, see NOTICE.
"""Run the historical release workflow's privileged scripts against a fake gh CLI."""
import json
import subprocess
from pathlib import Path
from textwrap import dedent

import pytest

PATH = ".github/workflows/regenerate-release-notes.yml"
WORKFLOW = (Path(__file__).resolve().parents[1] / PATH).read_text("utf-8")
VERIFY, EDIT = [dedent(block.split("\n          PY\n")[0]).strip()
                for block in (WORKFLOW + "\n").split("python3 -I - <<'PY'\n")[1:]]
REPO = "owner/FYPA"


def test_manual_preview_is_read_only_and_writes_use_the_saved_artifact_only():
    plan, edit = WORKFLOW.split("\n  update:\n")
    assert "workflow_dispatch:" in plan and "push:" not in plan and "pull_request:" not in plan
    assert "default: preview" in plan and "default: reviewed" in plan
    assert "fetch-depth: 0" in plan and "persist-credentials: false" in plan
    assert "contents: read" in plan and "contents: write" not in plan
    assert "inputs.operation == 'preview' || inputs.operation == 'backup'" in plan
    assert "retention-days: 30" in plan and "packaging/regenerate_notes.py" in plan
    for job in (plan, edit):
        assert "github.ref_type == 'branch' && github.ref_name == github.event.repository.default_branch" in job
        assert "name: release-note-plan" in job
    assert "inputs.operation == 'apply' || inputs.operation == 'restore'" in edit
    assert "actions: read" in edit and "contents: write" in edit
    assert "concurrency:" in edit and "cancel-in-progress: false" in edit
    assert "actions/checkout" not in edit and "OPENAI_API_KEY" not in edit
    assert "run-id: ${{ inputs.preview_run }}" in edit
    assert "inputs.scope" not in edit and "inputs.source" not in edit
    assert "${{" not in VERIFY + EDIT


def test_preview_run_must_be_successful_and_from_the_same_workflow(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_REF_NAME", "main")
    info = {"id": 10, "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
            "path": PATH, "head_branch": "main", "event": "workflow_dispatch", "conclusion": "success"}

    def get(args, **kwargs):
        assert args == ["gh", "api", f"repos/{REPO}/actions/runs/10"]
        return json.dumps(current).encode()

    monkeypatch.setattr(subprocess, "check_output", get)
    for rid in ("", "../11", "10\n", "0"):
        monkeypatch.setenv("PREVIEW_RUN", rid)
        with pytest.raises(SystemExit, match="numeric"):
            exec(VERIFY, {})
    monkeypatch.setenv("PREVIEW_RUN", "10")
    for field, value in (("id", 11), ("repository", {"full_name": "other/FYPA"}),
                         ("head_repository", {"full_name": "fork/FYPA"}), ("path", "ci.yml"),
                         ("head_branch", "dev"), ("event", "pull_request"), ("conclusion", "failure")):
        current = dict(info, **{field: value})
        with pytest.raises(SystemExit, match="successful run"):
            exec(VERIFY, {})
    current = info
    exec(VERIFY, {})


@pytest.fixture
def batch(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    (tmp_path / "plan").mkdir()
    rows = [{"id": i, "tag": f"v1.{i}.0", "before": f"Old {i}\r\n", "after": f"New {i} — $(exit 1)"}
            for i in (1, 2)]
    plan = {"repository": REPO, "operation": "preview", "releases": rows}
    releases = {r["id"]: {"id": r["id"], "tag_name": r["tag"], "body": r["before"],
                          "draft": False, "prerelease": False} for r in rows}
    writes = []

    def lookup(args):
        number = int(args[2].rsplit("/", 1)[1])
        assert args[:3] == ["gh", "api", f"repos/{REPO}/releases/{number}"]
        return releases[number]

    def patch(args, *, input, check, timeout):
        assert check and args[3:] == ["--method", "PATCH", "--input", "-", "--silent"]
        payload = json.loads(input)
        assert list(payload) == ["body"]
        record = lookup(args)
        writes.append(record["id"])
        record.update(payload)

    def run(operation="apply"):
        monkeypatch.setenv("OPERATION", operation)
        (tmp_path / "plan/plan.json").write_text(json.dumps(plan), encoding="utf-8")
        exec(EDIT, {})

    monkeypatch.setattr(subprocess, "run", patch)
    monkeypatch.setattr(subprocess, "check_output",
                        lambda args, **kw: json.dumps(lookup(args)).encode())
    return run, plan, releases, writes


def test_apply_and_restore_are_idempotent_and_only_patch_the_body(batch):
    run, plan, releases, writes = batch
    releases[1]["body"] = plan["releases"][0]["after"]  # partial run
    run()
    run()
    assert writes == [2] and releases[2]["body"] == plan["releases"][1]["after"]
    run("restore")
    run("restore")
    assert writes == [2, 1, 2] and [r["body"] for r in releases.values()] == ["Old 1\r\n", "Old 2\r\n"]


@pytest.mark.parametrize("bad", [
    {"id": 1}, {"tag_name": "v1.8.0"}, {"draft": True}, {"prerelease": True},
    {"body": "Someone edited this after the preview."},
])
def test_stale_last_release_prevents_all_edits(batch, bad):
    run, _, releases, writes = batch
    releases[2].update(bad)
    with pytest.raises(SystemExit):
        run()
    assert writes == []


def test_rejects_wrong_origin_backup_and_nonstable_or_duplicate_rows(batch):
    run, plan, _, writes = batch
    for fields in ({"repository": "owner/FYTA"}, {"operation": "backup"}, {"releases": []}):
        saved = plan.copy()
        plan.update(fields)
        with pytest.raises(SystemExit):
            run()
        plan.update(saved)
    for tag in ("latest-commit", "v1.2.0-beta.1", "v1.1.0"):
        plan["releases"][1]["tag"] = tag
        with pytest.raises(SystemExit, match="Invalid or duplicate"):
            run()
    assert writes == []


@pytest.mark.parametrize("read", [3, 4])
def test_rechecks_before_writing_and_verifies_afterwards(batch, monkeypatch, read):
    run, _, releases, writes = batch
    get = subprocess.check_output
    calls = 0

    def changed(args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == read:
            releases[1]["body"] = "Edited concurrently"
        return get(args, **kwargs)

    monkeypatch.setattr(subprocess, "check_output", changed)
    with pytest.raises(SystemExit, match="changed during|failed verification"):
        run()
    assert writes == ([] if read == 3 else [1])

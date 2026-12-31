# Release notes adapted from github.com/anarthrous-eda/FYSA at 51a942d
# for FYPA's version tags and downloads. AGPL-3.0-or-later, see NOTICE.
"""Exercise the summary request, validation and both outputs without an API key."""
import io
import json
import os
import sys
from pathlib import Path

import pytest


@pytest.fixture
def notes(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "packaging"))
    import release_notes
    monkeypatch.setattr(release_notes, "urlopen", lambda *a, **kw: pytest.fail("unexpected call"))
    return release_notes


HISTORY = {
    "target": "v1.5.0", "previous": "v1.4.0", "count": 39,
    "subjects": ["Tests: wait longer", "Board check: new geometry rules",
                 "Board check: different order", "Add µΩ display (#123)", "CC @someone"],
    "evidence": ["Commit 1234567: Board check: new geometry rules",
                 "README.md: Regenerate old multiport files before using transfer terms."],
}


def change(section="New features", title="Board check", detail="Check the layout for errors."):
    return {"section": section, "area": title, "title": title, "detail": detail,
            "caveat": "", "sources": [1]}


def reply(changes, status="completed"):
    content = json.dumps({"overview": "Check your layout before simulation.", "changes": changes})
    return {"status": status, "output": [
        {"type": "reasoning"},
        {"type": "message", "content": [{"type": "output_text", "text": content}]},
    ]}


def test_cli_uses_numbered_evidence_and_produces_distinct_outputs(notes, tmp_path, monkeypatch):
    def collect(target, previous, *, expected_sha):
        assert (target, previous, expected_sha) == ("v1.5.0", "v1.4.0", None)
        assert "RELEASE_NOTES_OPENAI_API_KEY" not in os.environ
        return HISTORY

    def send(request, *, timeout):
        assert request.full_url == "https://api.openai.com/v1/responses"
        assert request.get_header("Authorization") == "Bearer secret" and 0 < timeout <= 120
        payload = json.loads(request.data)
        assert payload["model"] == "test-model" and payload["store"] is False
        assert payload["text"]["format"]["strict"] is True
        schema = payload["text"]["format"]["schema"]
        assert {"area", "caveat"} <= set(schema["properties"]["changes"]["items"]["required"])
        assert "British English" in payload["instructions"]
        assert "short noun phrase" in payload["instructions"]
        data = json.loads(payload["input"])
        assert data["product"] == "FYPA" and data["evidence"]["2"] == HISTORY["evidence"][1]
        assert "secret" not in payload["input"]
        changes = [change(), change("Fixes", "Vias", "Vias now show on their last layer."),
                   change("Improvements", "Voltage —", "Inspect mV margins."),
                   change("New features", "Probes", "Review probe results."),
                   change("Examples and tutorials", "Sample", "Open the example."),
                   dict(change("Before you upgrade", "Multiport PDN",
                               "Regenerate old files before using transfer terms."), sources=[2])]
        return io.BytesIO(json.dumps(reply(changes)).encode())

    monkeypatch.setattr(notes, "collect", collect)
    monkeypatch.setattr(notes, "urlopen", send)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/FYPA")
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("RELEASE_NOTES_OPENAI_API_KEY", "secret")
    monkeypatch.setenv("RELEASE_NOTES_MODEL", "test-model")
    monkeypatch.setattr(sys, "argv", ["notes", "v1.5.0", "--previous", "v1.4.0",
                                    "--out", str(tmp_path)])
    assert notes.main() == 0
    page = (tmp_path / "github.md").read_text("utf-8")
    prompt = (tmp_path / "updater.txt").read_text("utf-8")
    summary = (tmp_path / "summary").read_text("utf-8")
    assert "https://github.com/owner/FYPA/compare/v1.4.0...v1.5.0" in page
    title = "🚀 What's new in FYPA v1.5.0"
    assert page.startswith(f"## {title}\n") and prompt.startswith(f"{title}\n")
    for heading in ("⚠️ Before you upgrade", "✨ New features", "🔧 Improvements", "🐛 Fixes"):
        assert f"### {heading}" in page.splitlines()
        assert heading in prompt.splitlines()
    assert "### 📚 Examples and tutorials" in page and "Open the example." in page
    assert "📚 Examples and tutorials" not in prompt
    assert "- **Board check**: Check the layout for errors." in page.splitlines()
    assert page.index("Before you upgrade") < page.index("New features") < page.index("Fixes")
    assert "- Multiport PDN: Regenerate old files before using transfer terms." in prompt.splitlines()
    assert "- Voltage: Inspect mV margins." in prompt.splitlines()
    assert prompt.index("Regenerate") < prompt.index("✨ New features") < prompt.index("Board check")
    assert all(s not in prompt for s in ("Open the example.", "#", "**", "https://"))
    assert "Update prompt" in summary and page in summary and "secret" not in summary
    assert (tmp_path / "output").read_text("utf-8") == "mode=ai\nprevious=v1.4.0\n"


def test_updater_covers_distinct_areas_without_losing_upgrade_steps(notes):
    warning = "These imports only read the board."
    related = [dict(change(title=title), area="Board import", caveat=warning)
               for title in ("Allegro", "KiCad", "Altium")]
    # The updater keeps the highest priority item, even if it appears last on the page.
    related[0]["section"] = "Fixes"
    related[1]["area"] = "BOARD IMPORT"
    others = ("Voltage drop", "Current density", "Probes")
    changes = [*related, *(change(title=title) for title in others),
               change("Before you upgrade", "Settings", "Save your settings."),
               change("Before you upgrade", "Files", "Keep a copy.")]
    page, prompt = notes._render_ai({"overview": "Review the changes.", "changes": changes}, 1)
    assert all(c["title"] in page for c in changes)
    assert page.count(warning) == prompt.count(warning) == 1
    assert "- Allegro: " in prompt
    assert all(f"- {title}: " in prompt for title in others)
    assert prompt.count("\n- ") == 6
    assert prompt.index("Save your settings.") < prompt.index("Keep a copy.") < prompt.index("✨")
    assert prompt.index("✨") < prompt.index("🐛")


def test_tutorials_and_specific_limits_survive_in_the_updater(notes):
    lesson = dict(change("Examples and tutorials", "Tutorial", "Open the example."),
                  caveat="Use the supplied files.")
    page, prompt = notes._render_ai({"overview": "Try the example.", "changes": [lesson]}, 1)
    assert "📚 Examples and tutorials" in prompt and "**" not in prompt
    assert "Open the example. Use the supplied files." in page
    assert "Open the example. Use the supplied files." in prompt


@pytest.mark.parametrize("response", [
    TimeoutError("private diagnostic"), b"not JSON", {}, reply([], status="incomplete"),
    {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal"}]}]},
    reply([]), reply([change()] * 13), reply([dict(change(), sources=[])]),
    reply([dict(change(), area=" ")]), reply([dict(change(), caveat="See @someone")]),
    reply([change(title="x" * 49)]),
    reply([dict(change(), sources=[True])]), reply([dict(change(), sources=[3])]),
    reply([change(section="Unknown")]), reply([change(detail="x" * 400)]),
    reply([change(title="—")]), reply([change(title="<img src=x>")]), reply([change(detail="See https://example.org")]),
    reply([change(title="notify @everyone")]), reply([change(detail="text\n::warning::")]),
])
def test_unavailable_or_invalid_ai_uses_safe_highlights(notes, monkeypatch, capsys, response):
    def send(request, *, timeout):
        if isinstance(response, Exception):
            raise response
        return io.BytesIO(response if isinstance(response, bytes) else json.dumps(response).encode())

    monkeypatch.setattr(notes, "urlopen", send)
    mode, page, prompt = notes.generate(HISTORY, "owner/FYPA", "private key")
    assert mode == "local" and "### 🔧 Selected changes" in page
    assert "🔧 Selected changes" in prompt.splitlines()
    assert prompt.startswith("🚀 What's new in FYPA v1.5.0")
    assert "AI summary unavailable" in (err := capsys.readouterr().err)
    assert "private" not in err
    assert "Board check: new geometry rules" in prompt and "Add µΩ display" in prompt
    assert all(s not in page + prompt for s in ("Tests:", "@someone", "different order", "#123"))


def test_local_highlights_use_colons_and_skip_maintenance(notes):
    history = dict(HISTORY, subjects=[
        "Docs: list supported formats",
        "Stop the update test failing after its first run",
        "Find the main copy's Python from the FYPA_branches folder in FYPA-Sandbox.cmd",
        "Pin the importer to its current commit",
        "Trace width — add units",
        "Trace width: support mm",
        "Open custom pads (issue #123)",
    ])
    mode, page, prompt = notes.generate(history, "owner/FYPA", "")
    assert mode == "local"
    assert "- **Trace width**: support mm" in page
    assert "- Open custom pads" in page
    assert prompt.splitlines()[3:] == ["- Trace width: support mm", "- Open custom pads"]


def test_keyless_first_release_and_no_file_changes(notes):
    first = dict(HISTORY, previous=None)
    mode, page, prompt = notes.generate(first, "owner/FYTA", "")
    assert mode == "local" and "FYTA v1.5.0" in page
    assert "owner/FYTA/commits/v1.5.0/" in page and "compare/" not in page
    assert "µΩ" in prompt
    mode, page, prompt = notes.generate(dict(HISTORY, evidence=[], subjects=[]), "owner/FYPA", "key")
    assert mode == "local" and "No file changes" in page and "No file changes" in prompt


def test_offline_flag_and_push_sha(notes, tmp_path, monkeypatch):
    def collect(target, previous, *, expected_sha):
        assert expected_sha == "1234567" and previous is None
        return HISTORY

    monkeypatch.setattr(notes, "collect", collect)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.setenv("GITHUB_SHA", "1234567")
    monkeypatch.setenv("RELEASE_NOTES_OPENAI_API_KEY", "unused")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setattr(sys, "argv", ["notes", "--offline", "--out", str(tmp_path), "--", "v1.5.0"])
    assert notes.main() == 0
    assert "Selected changes" in (tmp_path / "github.md").read_text("utf-8")

# Release notes adapted from github.com/anarthrous-eda/FYSA at 51a942d
# for FYPA's version tags and downloads. AGPL-3.0-or-later, see NOTICE.
"""Exercise the release history reader against small real Git histories."""
import os
import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def history(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "packaging"))
    import release_history
    return release_history


@pytest.fixture
def git(tmp_path, monkeypatch):
    # No global signing settings or hooks. The runner need not have an identity.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def run(*args):
        return subprocess.run(
            ["git", "-c", "user.name=Tests", "-c", "user.email=test@example.org", *args],
            cwd=tmp_path, capture_output=True, check=True, encoding="utf-8", timeout=20).stdout

    run("init", "-b", "main")
    (tmp_path / "README.md").write_text("Old instructions.\n", encoding="utf-8")
    run("add", ".")
    run("commit", "-m", "Original feature")
    run("tag", "-a", "v1.0.0", "-m", "First release")
    return run


def test_collects_merged_work_and_final_docs_only(history, git, tmp_path):
    git("switch", "-c", "feature")
    (tmp_path / "engine.py").write_text("do_not_copy_source()\n", encoding="utf-8")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("Read the phase plot.\n", encoding="utf-8")
    archive = tmp_path / "docs" / "release-notes"
    archive.mkdir()
    (archive / "v1.0.0.md").write_text("Previously shipped feature.\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "Plot transfer", "-m", "Compare the phase\nat both ports.",
        "-m", "Co-authored-by: Person <person@example.org>")
    (archive / "v1.0.0.md").write_text("Earlier highlight.\n", encoding="utf-8")
    git("commit", "-am", "Add missing highlight in earlier release")
    git("switch", "main")
    (tmp_path / "README.md").write_text("Regenerate old files\nbefore use.\n", encoding="utf-8")
    example = tmp_path / "ExampleDesigns" / "Shared"
    example.mkdir(parents=True)
    (example / "README.md").write_text("Follow the shared supply tutorial.", encoding="utf-8")
    (example / "example.png").write_bytes(b"\x00do_not_copy_binary")
    git("add", ".")
    git("commit", "-m", "Ship a tutorial")
    git("merge", "--no-ff", "feature", "-m", "Merge message")
    git("tag", "v1.1.0")
    git("commit", "--allow-empty", "-m", "Later change")
    (tmp_path / "README.md").write_text("Draft for later.", encoding="utf-8")

    data = history.collect("v1.1.0", repo=tmp_path)
    assert data["previous"] == "v1.0.0" and data["target"] == "v1.1.0"
    assert data["count"] == 4
    assert sorted(data["subjects"]) == ["Plot transfer", "Ship a tutorial"]
    text = "\n".join(data["evidence"])
    assert "Compare the phase at both ports." in text
    assert "A engine.py" in text and "example.png" in text
    assert "README.md: Regenerate old files before use." in text
    assert "docs/guide.md: Read the phase plot." in text
    assert "ExampleDesigns/Shared/README.md: Follow the shared supply tutorial." in text
    for excluded in ("do_not_copy", "Old instructions", "Merge message", "Later change",
                     "person@example.org", "Draft", "Earlier highlight", "docs/release-notes"):
        assert excluded not in text


def test_highest_stable_ancestor_or_explicit_preview(history, git, tmp_path):
    git("switch", "-c", "other")
    git("commit", "--allow-empty", "-m", "Unrelated")
    git("tag", "v1.11.0")
    git("switch", "main")
    for tag in ("v1.10.0", "v1.9.0", "latest-commit", "vnext", "v3.0.0", "v2.0.0-rc.1", "v2.0.0"):
        git("tag", tag)
    assert history.collect("v2.0.0", repo=tmp_path)["previous"] == "v1.10.0"
    assert history.collect("v2.0.0-rc.1", repo=tmp_path)["previous"] == "v1.10.0"
    preview = history.collect("v2.0.0", "v2.0.0-rc.1", repo=tmp_path)
    assert preview["previous"] == "v2.0.0-rc.1"
    assert preview["count"] == 0 and preview["evidence"] == preview["subjects"] == []
    for tag in ("v1.11.0", "v2.0.0", "latest-commit", "v1.10.0^", "--help"):
        with pytest.raises(ValueError):
            history.collect("v2.0.0", tag, repo=tmp_path)


def test_first_release_and_incomplete_checkout(history, git, tmp_path, monkeypatch):
    data = history.collect("v1.0.0", repo=tmp_path)
    assert data["previous"] is None and data["count"] == 1
    assert data["subjects"] == ["Original feature"]
    assert "README.md: Old instructions." in data["evidence"]
    with pytest.raises(ValueError):
        history.collect("v1.0.0..HEAD", repo=tmp_path)
    git("branch", "v9.0.0")
    with pytest.raises(ValueError, match="release tag"):
        history.collect("v9.0.0", repo=tmp_path)
    monkeypatch.setattr(history, "_git", lambda *args: "true")
    with pytest.raises(ValueError, match="full history"):
        history.collect("v1.0.0", repo=tmp_path)


def test_push_must_match_tag_or_its_commit(history, git, tmp_path):
    tag = git("rev-parse", "refs/tags/v1.0.0").strip()
    commit = git("rev-parse", "HEAD").strip()
    assert tag != commit
    for sha in (tag, commit):
        assert history.collect("v1.0.0", repo=tmp_path, expected_sha=sha)["count"] == 1
    git("commit", "--allow-empty", "-m", "Replacement")
    git("tag", "-f", "v1.0.0")
    with pytest.raises(ValueError, match="pushed SHA"):
        history.collect("v1.0.0", repo=tmp_path, expected_sha=commit)


def test_only_reverts_of_already_shipped_work_are_news(history, git, tmp_path):
    (tmp_path / "README.md").write_text("Experimental mode.\n", encoding="utf-8")
    git("commit", "-am", "Add experimental mode")
    git("revert", "--no-edit", "HEAD")
    (tmp_path / "engine.py").write_text("phase = 0\n", encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "Display phase")
    git("tag", "v1.1.0")
    data = history.collect("v1.1.0", repo=tmp_path)
    assert data["count"] == 3 and data["subjects"] == ["Display phase"]
    assert "experimental" not in " ".join(data["evidence"]).lower()

    git("revert", "--no-edit", "HEAD~1")  # undo the revert
    git("tag", "v1.2.0")
    restored = history.collect("v1.2.0", "v1.0.0", repo=tmp_path)
    assert sorted(restored["subjects"]) == ["Add experimental mode", "Display phase"]
    git("revert", "--no-edit", "v1.1.0")
    git("tag", "v1.3.0")
    assert history.collect("v1.3.0", repo=tmp_path)["subjects"] == ['Revert "Display phase"']


def test_long_history_keeps_upgrade_warning_within_budget(history, git, tmp_path):
    manual = ("Sample tutorial material. " * 20 + "\n\n") * 200
    (tmp_path / "README.md").write_text(manual + "You must migrate legacy files.", encoding="utf-8")
    git("commit", "-am", "New manual", "-m", "Details " * 1000)
    git("tag", "v1.1.0")
    data = history.collect("v1.1.0", repo=tmp_path)
    assert sum(map(len, data["evidence"])) <= 60_000
    assert max(map(len, data["evidence"])) <= 1200
    assert "README.md: You must migrate legacy files." in data["evidence"]

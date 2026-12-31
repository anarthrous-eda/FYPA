# Release notes adapted from github.com/anarthrous-eda/FYSA at 51a942d
# for FYPA's version tags and downloads. AGPL-3.0-or-later, see NOTICE.
"""Read-only planning for published versions, with no network or Git history required."""
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO = "anarthrous-eda/FYPA"
BASE = f"https://github.com/{REPO}"
REVIEWED = Path(__file__).resolve().parents[1] / "docs" / "release-notes"
TAGS = sorted((p.stem for p in REVIEWED.glob("v*.md")),
              key=lambda tag: tuple(map(int, tag[1:].split("."))))
HEADER = f"## Download\r\n\r\n[Installer]({BASE}/releases/download/v1.1.0/setup.exe)\r\n\r\n"
LINK = f"**Full Changelog**: {BASE}/compare/v1.0.0...v1.1.0"
FOOTER = "\r\n\r\nHand-written note about I²C.  \r\n"


def release(tag, body="", **options):
    return dict({"tag_name": tag, "body": body, "draft": False, "prerelease": False}, **options)


@pytest.fixture
def notes(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "packaging"))
    import regenerate_notes

    def collect(tag):
        i = TAGS.index(tag)
        return {"target": tag, "previous": TAGS[i - 1] if i else None}

    monkeypatch.setattr(regenerate_notes, "collect", collect)
    monkeypatch.setattr(regenerate_notes, "generate", lambda *a: pytest.fail("unexpected AI call"))
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return regenerate_notes


def test_published_versions_in_semantic_order(notes, monkeypatch):
    first, middle, last = map(release, ["v1.0.0", "v1.9.0", "v1.10.0"])
    pages = [[last, release("v1.9.1", draft=True), release("latest-commit"), middle],
             [release("v2.0.0-rc.1"), release("v2.0.0", prerelease=True), release("v１.1.0"), first]]

    def get(command, **kwargs):
        assert command == ["gh", "api", "--paginate", "--slurp", f"repos/{REPO}/releases?per_page=100"]
        return SimpleNamespace(stdout=json.dumps(pages).encode())

    monkeypatch.setattr(notes.subprocess, "run", get)
    rows = notes.published(REPO)
    assert notes.select(rows, "all", "", "") == [first, middle, last]
    assert notes.select(rows, "single", "v1.9.0", "") == [middle]
    assert notes.select(rows, "range", "v1.9.0", "v1.10.0") == [middle, last]
    for scope, start, end in [("range", "v1.10.0", "v1.9.0"), ("range", "v1.0.0", ""),
                              ("single", "v1.9.1", ""), ("single", "v1.0.0", "v1.9.0"),
                              ("single", "latest-commit", ""), ("all", "v1.0.0", "")]:
        with pytest.raises(ValueError):
            notes.select(rows, scope, start, end)
    for invalid in ([], [first, first]):
        with pytest.raises(ValueError):
            notes.select(invalid, "all", "", "")


def test_backup_never_needs_recognised_notes_or_history(notes, monkeypatch, tmp_path):
    monkeypatch.setattr(notes, "collect", lambda tag: pytest.fail("unexpected history read"))
    body = "# Custom page\r\nI²C — 400 kHz  \r\n"
    out = tmp_path / "saved"
    notes.prepare([release("v1.1.0", body, id=41)], REPO, "backup", "ai", "", out)
    assert (out / "backup/v1.1.0.md").read_bytes() == body.encode()
    assert not (out / "preview").exists()
    assert json.loads((out / "plan.json").read_bytes()) == {
        "repository": REPO, "operation": "backup",
        "releases": [{"id": 41, "tag": "v1.1.0", "before": body, "after": body}]}
    with pytest.raises(FileExistsError):
        notes.prepare([], REPO, "backup", "ai", "", out)


def test_preview_all_reviewed_pages(notes, monkeypatch, tmp_path):
    rows = []
    for i, tag in enumerate(TAGS):
        url = f"compare/{TAGS[i-1]}...{tag}" if i else f"commits/{tag}/"
        rows.append(release(tag, f"**Full Changelog**: {BASE}/{url}\n", id=42 + i))
    out = tmp_path / "run"
    monkeypatch.setattr(notes, "published", lambda repository: rows[::-1])
    monkeypatch.setattr(sys, "argv", ["regenerate_notes.py", "--out", str(out)])
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("RELEASE_NOTES_OPENAI_API_KEY", "unused")
    assert notes.main() == 0
    plan = json.loads((out / "plan.json").read_bytes())
    assert plan["operation"] == "preview" and plan["repository"] == REPO
    summary = (tmp_path / "summary").read_text(encoding="utf-8")
    assert f"Proposed changes to {len(TAGS)}" in summary and "unused" not in summary
    for record, row in zip(plan["releases"], rows, strict=True):
        tag, body = row["tag_name"], row["body"]
        page = (notes.REVIEWED / f"{tag}.md").read_text(encoding="utf-8").strip()
        assert page.startswith(f"## 🚀 What's new in FYPA {tag}\n")
        headings = {line for line in page.splitlines() if line.startswith("### ")}
        assert headings and headings <= {notes.section_heading(name) for name in notes.SECTIONS}
        bullets = [line for line in page.splitlines() if line.startswith("- ")]
        assert bullets and all(re.match(r"- \*\*[^*]+\*\*: \S", line) for line in bullets), tag
        assert page.endswith(f"]({body.split()[-1]})") and page in summary
        expected = f"{notes.START}\n\n{page}\n\n{notes.END}\n"
        assert record == {"id": row["id"], "tag": tag, "before": body, "after": expected}
        assert (out / "backup" / f"{tag}.md").read_bytes() == body.encode()
        assert (out / "preview" / f"{tag}.md").read_bytes() == expected.encode()
        assert notes.splice(expected, page, tag, REPO) == expected


def test_legacy_reviewed_headings_are_upgraded_once(notes, monkeypatch, tmp_path):
    tag = "v1.1.0"
    title = f"## What's new in FYPA {tag}"
    text = f"- **Downloads**: Use the installer.\n\n[Full changelog]({BASE}/compare/v1.0.0...{tag})\n"
    legacy = f"{title}\n\n### Improvements\n\n{text}"
    updated = f"## 🚀 What's new in FYPA {tag}\n\n### 🔧 Improvements\n\n{text}"
    monkeypatch.setattr(notes, "REVIEWED", tmp_path)
    for page in (legacy, updated):
        (tmp_path / f"{tag}.md").write_text(page, encoding="utf-8")
        assert notes.summary(tag, REPO, "reviewed", "") == updated
    credits = f"\r\n\r\n## New Contributors\r\n* @user in {BASE}/pull/9"
    original = HEADER + LINK + credits + FOOTER
    marked = notes.splice(original, legacy, tag, REPO)
    after = notes.splice(marked, updated, tag, REPO)
    assert after == notes.splice(original, updated, tag, REPO)
    assert after.startswith(HEADER) and after.endswith(credits + FOOTER)


def test_only_the_changelog_changes_and_repeated_edits_are_stable(notes):
    original = HEADER + LINK + FOOTER
    after = notes.splice(original, "One\r\nTwo\r\n", "v1.1.0", REPO)
    assert after == HEADER + f"{notes.START}\r\n\r\nOne\r\nTwo\r\n\r\n{notes.END}" + FOOTER
    assert notes.splice(after, "One\nTwo", "v1.1.0", REPO) == after
    assert notes.splice(after, "Changed", "v1.1.0", REPO) == after.replace("One\r\nTwo", "Changed")


@pytest.mark.parametrize("tag,original", [
    ("v1.0.0", "first release v1.0.0"),
    ("v1.1.0", "second release v1.1.0"),
    ("v1.2.0", f"third release\r\n\r\n**Full Changelog**: {BASE}/compare/v1.1.0...v1.2.0"),
    ("v1.3.0", "post demo release"),
])
def test_initial_placeholders_are_version_specific(notes, tag, original):
    after = notes.splice(original + "\r\n", "New notes", tag, REPO)
    assert after == f"{notes.START}\r\n\r\nNew notes\r\n\r\n{notes.END}\r\n"
    assert notes.splice(after, "New notes", tag, REPO) == after
    with pytest.raises(ValueError, match="Unrecognised"):
        notes.splice(original, "New notes", "v1.4.0", REPO)
    if "Full Changelog" not in original:
        with pytest.raises(ValueError, match="Unrecognised"):
            notes.splice(original + " with additional text", "New notes", tag, REPO)


def test_prs_and_contributors_follow_the_new_summary(notes):
    changes = ("## What's Changed\r\n"
               f"* Improve setup by @user in {BASE}/pull/9\r\n\r\n"
               "## New Contributors\r\n"
               f"* @user made their first contribution in {BASE}/pull/9")
    before = HEADER + changes + "\r\n\r\n" + LINK + FOOTER
    after = notes.splice(before, "Summary", "v1.1.0", REPO)
    expected = f"{notes.START}\r\n\r\nSummary\r\n\r\n{notes.END}"
    assert after == HEADER + expected + "\r\n\r\n" + changes + FOOTER
    assert notes.splice(after, "Summary", "v1.1.0", REPO) == after
    assert notes.splice(after, "Next", "v1.1.0", REPO).endswith(changes + FOOTER)


def test_ambiguous_or_unsafe_descriptions_are_rejected(notes):
    start, end = notes.START, notes.END
    for old in ("Custom release", LINK + "\n" + LINK, LINK.replace(REPO, "other/FYPA"),
                LINK.replace("v1.1.0", "v1.2.0"), "## What's new in FYPA v1.1.0\n" + LINK,
                "## 🚀 What's new in FYPA v1.1.0\n" + LINK,
                start + LINK, end + LINK, end + start, start + start + end, start + end + end,
                start + HEADER + end, start + "/releases/download/v1.1.0/file" + end):
        with pytest.raises(ValueError):
            notes.splice(old, "New", "v1.1.0", REPO)
    for new in ("  ", start, end, "## Download", f"[Installer]({BASE}/releases/download/v1.1.0/file)"):
        with pytest.raises(ValueError):
            notes.splice(LINK, new, "v1.1.0", REPO)


def test_reviewed_page_must_match_its_title_and_release_range(notes, monkeypatch, tmp_path):
    tag = "v1.1.0"
    page = notes.summary(tag, REPO, "reviewed", "")
    monkeypatch.setattr(notes, "REVIEWED", tmp_path)
    for wrong in (page.replace(tag, "v1.2.0", 1), page.replace("v1.0.0...", "v0.9.0...")):
        (tmp_path / f"{tag}.md").write_text(wrong, encoding="utf-8")
        with pytest.raises(ValueError, match="title or comparison"):
            notes.summary(tag, REPO, "reviewed", "")


def test_ai_preview_stores_only_the_release_page(notes, monkeypatch, tmp_path):
    def generate(history, repository, key):
        assert history["target"] == "v1.1.0" and repository == REPO and key == "test-key"
        return "ai", "New release page", "Private updater text"

    monkeypatch.setattr(notes, "generate", generate)
    out = tmp_path / "ai"
    notes.prepare([release("v1.1.0", LINK, id=2)], REPO, "preview", "ai", "test-key", out)
    plan = (out / "plan.json").read_text("utf-8")
    assert "New release page" in plan and "Private updater text" not in plan and "test-key" not in plan


@pytest.mark.parametrize("source", ["ai", "reviewed"])
def test_failed_generation_keeps_all_backups_and_no_applicable_plan(notes, monkeypatch, tmp_path, source):
    if source == "ai":
        monkeypatch.setattr(notes, "generate", lambda *a: ("local", "Fallback", ""))
    else:
        monkeypatch.setattr(notes, "REVIEWED", tmp_path)
    rows = [release("v1.1.0", HEADER + LINK + FOOTER, id=1), release("v1.2.0", "Later", id=2)]
    out = tmp_path / "failed"
    with pytest.raises(ValueError, match="AI summary unavailable|No reviewed notes"):
        notes.prepare(rows, REPO, "preview", source, "key", out)
    assert not (out / "plan.json").exists()
    for row in rows:
        assert (out / "backup" / f"{row['tag_name']}.md").read_bytes() == row["body"].encode()

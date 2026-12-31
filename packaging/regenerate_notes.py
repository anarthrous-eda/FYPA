# Release notes adapted from github.com/anarthrous-eda/FYSA at 51a942d
# for FYPA's version tags and downloads. AGPL-3.0-or-later, see NOTICE.
"""Read published versions and save their original descriptions and proposed edits.

This script has no write access to GitHub. The separate apply/restore job takes
the reviewed artifact, not a second model response or a fresh range of releases.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from release_history import collect
from release_notes import SECTIONS, generate, page_title, section_heading
from release_version import REPO, sort_key, tag_version

START = "<!-- FYPA release notes -->"
END = "<!-- /FYPA release notes -->"
REVIEWED = REPO / "docs" / "release-notes"


def published(repository: str) -> list[dict]:
    """The releases endpoint is paginated and also returns drafts to maintainers."""
    result = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repository}/releases?per_page=100"],
        check=True, capture_output=True, timeout=90)
    return [item for page in json.loads(result.stdout) for item in page]


def select(releases: list[dict], scope: str, first: str, last: str) -> list[dict]:
    """Inclusive range in semantic version order. Ignore rolling builds and unshipped tags."""
    versions = {}
    for release in releases:
        tag = release["tag_name"]
        if release["draft"] or release["prerelease"] or not tag.isascii() or "-" in tag:
            continue
        try:
            tag_version(tag)
        except ValueError:
            continue
        if tag in versions:
            raise ValueError(f"Duplicate release for {tag}")
        versions[tag] = release
    tags = sorted(versions, key=lambda tag: sort_key(tag[1:]))
    if not tags:
        raise ValueError("No published stable versions found")
    if scope == "single" and first in versions and not last:
        return [versions[first]]
    if scope == "range" and first in versions and last in versions:
        lo, hi = tags.index(first), tags.index(last)
        if lo <= hi:
            return [versions[tag] for tag in tags[lo:hi + 1]]
    if scope == "all" and not first and not last:
        return [versions[tag] for tag in tags]
    raise ValueError("Use published tags in ascending order. Supply first for single, "
                     "first and last for range, or leave both blank for all.")


def splice(before: str, notes: str, tag: str, repository: str) -> str:
    """Replace a marked summary or upgrade one of the original FYPA release pages."""
    notes = notes.replace("\r\n", "\n")
    if (not notes.strip() or START in notes or END in notes
            or "## Download" in notes or "/releases/download/" in notes):
        raise ValueError(f"Invalid notes for {tag}")
    newline = "\r\n" if "\r\n" in before else "\n"
    block = f"{START}\n\n{notes.strip()}\n\n{END}".replace("\n", newline)
    if START in before or END in before:
        head, _, rest = before.partition(START)
        old, end, tail = rest.partition(END)
        if (before.count(START) != 1 or before.count(END) != 1 or not end
                or "## Download" in old or "/releases/download/" in old):
            raise ValueError(f"Ambiguous release notes markers for {tag}")
        return head + block + tail

    # These four predate the tag workflow. Only replace an exact placeholder
    # for that version, never a hand-written addition to a release page.
    placeholders = {
        "v1.0.0": "first release v1.0.0",
        "v1.1.0": "second release v1.1.0",
        "v1.2.0": ("third release\n\n**Full Changelog**: "
                   f"https://github.com/{repository}/compare/v1.1.0...v1.2.0"),
        "v1.3.0": "post demo release",
    }
    if before.rstrip().replace("\r\n", "\n") == placeholders.get(tag):
        return block + before[len(before.rstrip()):]

    # Older descriptions have a comparison URL and sometimes a PR list.
    # Keep the latter and all credits outside the generated block.
    base = re.escape(f"https://github.com/{repository}")
    version = re.escape(tag)
    link = re.compile(rf"(?m)^\*\*Full Changelog\*\*: {base}/"
                      rf"(?:commits/{version}/?|compare/v[\w.-]+\.\.\.{version})(?=\r?$)")
    match = link.search(before)
    if (not match or before.count("**Full Changelog**:") != 1
            or re.search(r"## (?:🚀 )?What's new in ", before)):
        raise ValueError(f"Unrecognised description for {tag}. Mark the notes to replace first.")
    head, tail = before[:match.start()], before[match.end():]
    changes = re.search(r"(?m)^## What's Changed[ \t]*\r?$", head)
    if changes:
        keep = head[changes.start():].rstrip("\r\n")
        return head[:changes.start()] + block + newline * 2 + keep + tail
    return head + block + tail


def summary(tag: str, repository: str, source: str, key: str) -> str:
    history = collect(tag)
    if source == "ai":
        mode, page, _ = generate(history, repository, key)
        if mode != "ai":
            raise ValueError(f"AI summary unavailable for {tag}. Existing notes are unchanged.")
        return page
    file = REVIEWED / f"{tag}.md"
    if not file.is_file():
        raise ValueError(f"No reviewed notes for {tag}. Add the file or select AI.")
    title, _, body = file.read_text(encoding="utf-8").partition("\n")
    expected = page_title("FYPA", tag)
    previous = history["previous"]
    suffix = f"compare/{previous}...{tag}" if previous else f"commits/{tag}/"
    if (title not in (expected, f"## What's new in FYPA {tag}")
            or not body.rstrip().endswith(f"](https://github.com/{repository}/{suffix})")):
        raise ValueError(f"Reviewed title or comparison does not match {tag}")
    # Upgrade the original plain headings without rewriting reviewed prose.
    headings = {f"### {name}": section_heading(name) for name in SECTIONS}
    body = "\n".join(headings.get(line, line) for line in body.split("\n"))
    return f"{expected}\n{body}"


def prepare(releases: list[dict], repository: str, operation: str, source: str,
            key: str, out: Path) -> None:
    """Snapshot the entire selection first. Only emit a plan after all checks pass."""
    out.mkdir(parents=True, exist_ok=False)
    backup = out / "backup"
    backup.mkdir()
    records = []
    for item in releases:
        tag, body = item["tag_name"], item["body"]
        if not isinstance(body, str):
            raise ValueError(f"No release description for {tag}")
        (backup / f"{tag}.md").write_bytes(body.encode())
        records.append({"id": item["id"], "tag": tag, "before": body, "after": body})
    details = []
    if operation == "preview":
        preview = out / "preview"
        preview.mkdir()
        for record in records:
            tag = record["tag"]
            text = summary(tag, repository, source, key)
            after = splice(record["before"], text, tag, repository)
            (preview / f"{tag}.md").write_bytes(after.encode())
            record["after"] = after
            details.append(text.strip())

    plan = {"repository": repository, "operation": operation, "releases": records}
    (out / "plan.json").write_text(json.dumps(plan, indent=2, ensure_ascii=False), encoding="utf-8")
    changed = sum(r["before"] != r["after"] for r in records)
    status = f"Saved {len(records)} original descriptions. Proposed changes to {changed}."
    print(status)
    if path := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(status + "\n\n")
            for text in details:
                if stream.tell() + len(text.encode()) > 900_000:
                    stream.write("See the artifact for the rest of the previews.\n")
                    break
                stream.write(text + "\n\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation", choices=("preview", "backup"), default="preview")
    parser.add_argument("--scope", choices=("single", "range", "all"), default="all")
    parser.add_argument("--first", default="")
    parser.add_argument("--last", default="")
    parser.add_argument("--source", choices=("reviewed", "ai"), default="reviewed")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    repository = os.getenv("GITHUB_REPOSITORY", "anarthrous-eda/FYPA")
    key = os.environ.pop("RELEASE_NOTES_OPENAI_API_KEY", "")
    try:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII):
            raise ValueError("Invalid repository name")
        releases = select(published(repository), args.scope, args.first.strip(), args.last.strip())
        prepare(releases, repository, args.operation, args.source, key, args.out)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"Could not prepare release notes. {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

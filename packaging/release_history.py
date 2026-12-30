# Release notes adapted from github.com/anarthrous-eda/FYSA at 51a942d
# for FYPA's version tags and downloads. AGPL-3.0-or-later, see NOTICE.
"""Select release tags and collect bounded, local evidence for release notes."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path
from textwrap import wrap
from typing import TypedDict

from release_version import REPO, sort_key, tag_version

_LIMIT = 60_000
_REVERT = re.compile(r"^This reverts commit ([a-f0-9]{40}|[a-f0-9]{64})\.$", re.MULTILINE)
_UPGRADE = re.compile(
    r"\b(breaking|deprecated|incompatible|compatibility|migrat\w*|upgrad\w*|"
    r"regenerate|renamed?|no longer|must|older|previously)\b", re.IGNORECASE)


class History(TypedDict):
    target: str
    previous: str | None
    count: int
    evidence: list[str]
    subjects: list[str]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, input="", capture_output=True,
                          encoding="utf-8", errors="replace", check=True, timeout=60).stdout


def _version(tag: str) -> tuple:
    if not tag.isascii():
        raise ValueError("expected an ASCII version tag")
    return sort_key(tag_version(tag))


def _previous(repo: Path, target: str, previous: str | None) -> str | None:
    """Use the highest lower stable version actually in this tag's history."""
    current = _version(target)
    if _git(repo, "rev-parse", "--is-shallow-repository").strip() != "false":
        raise ValueError("release notes require a checkout with full history and tags")
    try:
        reachable = _git(repo, "tag", "--list", "v*", "--merged", f"refs/tags/{target}",
                         "--no-column", "--color=never").splitlines()
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"cannot find the release tag {target} in this checkout") from exc
    if target not in reachable:
        raise ValueError(f"missing release tag {target}")
    if previous is not None:
        _version(previous)
        if previous == target or previous not in reachable:
            raise ValueError("the previous tag must be a different tag in the target's history")
        return previous
    candidates = []
    for tag in reachable:
        try:
            version = _version(tag)
        except ValueError:
            continue
        if "-" not in tag and version < current:
            candidates.append((version, tag))
    return max(candidates)[1] if candidates else None


def _paragraphs(patch: str) -> list[str]:
    """Only newly added lines, keeping wrapped instructions together."""
    excerpts = []
    for change in patch.split("\ndiff --git "):
        header, *hunks = re.split(r"^@@ .*", change, flags=re.MULTILINE)
        name = re.search(r"^\+\+\+ (.+)$", header, re.MULTILINE)
        if not name:
            continue
        path = name[1].strip()[:180]
        for hunk in hunks:
            added = "\n".join(line[1:] for line in hunk.splitlines() if line.startswith("+"))
            for paragraph in added.split("\n\n"):
                for part in wrap(" ".join(paragraph.split()), width=1000):
                    excerpts.append(f"{path}: {part}")
    # Keep migration instructions even when a large manual was added alongside them.
    return sorted(excerpts, key=lambda s: (not _UPGRADE.search(s), not s.startswith("README.md:")))


def collect(target: str, previous: str | None = None, *, repo: Path = REPO,
            expected_sha: str | None = None) -> History:
    """Compare tagged trees, never HEAD or the worktree. Include merged branch commits."""
    previous = _previous(repo, target, previous)
    # A push can name an annotated tag object or the commit it points at. Pin the
    # range to that commit so a moved tag cannot produce another build's notes.
    ref = f"refs/tags/{target}"
    tag_sha, end = _git(repo, "rev-parse", ref, ref + "^{commit}").splitlines()
    if expected_sha is not None and expected_sha.lower() not in (tag_sha, end):
        raise ValueError(f"release tag {target} does not match the pushed SHA")
    # For a first release compare the entire tree with an empty one (no writes).
    start = (f"refs/tags/{previous}" if previous else
             _git(repo, "hash-object", "-t", "tree", "--stdin").strip())
    revisions = f"{start}..{end}" if previous else end
    commits = set(_git(repo, "rev-list", revisions, "--").splitlines())
    history: History = {"target": target, "previous": previous, "count": len(commits),
                        "subjects": [], "evidence": []}
    diff = ("diff", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames")
    # Backfilled notes describe older versions. They must never be evidence
    # that an old feature is new again in the next tagged release.
    archived = ":(exclude,glob,icase)docs/release-notes/**"
    files = _git(repo, *diff, "--name-status", start, end, "--", archived).strip()
    if not files:
        return history  # e.g. a change and its revert

    # Leave room for documentation and the final file list even for a long history.
    log = _git(repo, "log", "--date-order", "--no-merges", "--no-show-signature",
               "--max-count=500", "-z", "--format=%H %s%n%b", revisions, "--", archived)
    evidence = history["evidence"]
    reverted: set[str] = set()
    used = 0
    for commit in log.split("\0"):
        entry, _, body = commit.partition("\n")
        sha, _, subject = entry.partition(" ")
        # Children before parents: undoing a revert restores the original entry.
        # Undoing a change that shipped in an earlier release is itself news.
        if sha in reverted:
            continue
        revert = _REVERT.search(body)
        if revert and revert[1] in commits:
            reverted.add(revert[1])
            continue
        subject = " ".join(subject.split())[:300]
        if not subject:
            continue
        # Omit contributor trailers (including their email addresses).
        body = re.sub(r"(?im)^[\w-]+-by:.*$", "", body)
        item = f"Commit {sha[:7]}: {subject} {' '.join(body.split())[:700]}".strip()
        if used + len(item) > 27_000:
            break
        history["subjects"].append(subject)
        evidence.append(item)
        used += len(item)
    for group in wrap(files[:8000].replace("\t", " ").replace("\n", " | "), width=1000):
        evidence.append(f"Files: {group}")
        used += len(evidence[-1])

    patch = _git(repo, *diff, "--no-prefix", "--unified=0", start, end, "--", "README.md",
                 ":(glob,icase)docs/**/*.md", ":(glob,icase)ExampleDesigns/**/*.md", archived)
    for excerpt in _paragraphs(patch):
        if used + len(excerpt) > _LIMIT:
            break
        evidence.append(excerpt)
        used += len(excerpt)
    return history

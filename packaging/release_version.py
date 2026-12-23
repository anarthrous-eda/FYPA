"""The version of a release or of a latest-commit build, for the workflows.

    python packaging/release_version.py tag       # the pushed tag
    python packaging/release_version.py commit    # the checked-out commit

``tag`` reads ``GITHUB_REF_NAME``. Both stamp ``fypa/cli.py`` and append
``version`` (for Velopack, no leading v) and ``prerelease`` (true / false) to
the file ``GITHUB_OUTPUT`` names. Nothing is committed back.

A commit build is numbered from the highest release tag it contains:

* after ``v2.9.0``: ``2.9.1-0.dev.<commits since>``. A purely numeric part
  sorts below any word, so it is above 2.9.0 but below 2.9.1 and every
  alpha, beta or rc of it, whatever the next release turns out to be.
* after ``v2.10.0-beta.1``: ``2.10.0-beta.1.0.dev.<commits since>``, above that
  beta and below the next one.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from stamp_version import CLI, REPO, stamp  # noqa: E402

_NUMBER = r"(?:0|[1-9]\d*)"
_PART = r"(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
_SEMVER = re.compile(
    rf"({_NUMBER})\.({_NUMBER})\.({_NUMBER})(?:-({_PART}(?:\.{_PART})*))?")


def parse(version: str) -> tuple[int, int, int, tuple[str, ...]]:
    """``2.10.0-beta.1`` as ``(2, 10, 0, ("beta", "1"))``. No leading v and no
    build metadata; ``ValueError`` for anything else."""
    m = _SEMVER.fullmatch(version)
    if m is None:
        raise ValueError(f"{version!r} is not a version like 2.9.1 or 2.10.0-beta.1")
    return int(m[1]), int(m[2]), int(m[3]), tuple(m[4].split(".")) if m[4] else ()


def sort_key(version: str) -> tuple:
    """SemVer 2.0 precedence."""
    major, minor, patch, pre = parse(version)
    return (major, minor, patch, not pre,
            tuple((0, int(p), "") if p.isdigit() else (1, 0, p) for p in pre))


def tag_version(tag: str) -> str:
    """The version of a release tag such as ``v2.9.1``."""
    if not tag.startswith("v"):
        raise ValueError(f"{tag!r} does not start with v")
    parse(tag[1:])
    return tag[1:]


def commit_version(last_release: str, commits: int) -> str:
    """The version of the build *commits* commits after *last_release*."""
    major, minor, patch, pre = parse(last_release)
    if pre:
        return f"{last_release}.0.dev.{commits}"
    return f"{major}.{minor}.{patch + 1}-0.dev.{commits}"


def _git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=REPO, check=True, text=True,
                          capture_output=True, timeout=60).stdout.strip()


def last_release() -> str:
    """The highest version among the release tags in this commit's history."""
    versions = []
    for tag in _git("tag", "--list", "v*", "--merged", "HEAD").splitlines():
        try:
            versions.append(tag_version(tag))
        except ValueError:
            continue
    if not versions:
        raise ValueError("no release tag in the history (is it a shallow clone?)")
    return max(versions, key=sort_key)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        if argv == ["tag"]:
            version = tag_version(os.environ.get("GITHUB_REF_NAME", ""))
            shown = "v" + version
        elif argv == ["commit"]:
            base = last_release()
            version = commit_version(
                base, int(_git("rev-list", "--count", f"v{base}..HEAD")))
            # Help > About shows the commit; the updater ignores this part.
            shown = f"v{version}+g{_git('rev-parse', '--short=8', 'HEAD')}"
        else:
            raise ValueError("say tag or commit")
        stamp(CLI, shown)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Stamped {shown}; package version {version}")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"version={version}\n"
                    f"prerelease={'true' if parse(version)[3] else 'false'}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

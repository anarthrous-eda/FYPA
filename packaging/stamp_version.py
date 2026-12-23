"""Stamp ``git describe`` into fypa/cli.py's ``__version__`` for a local build.

packaging/build_dist.bat runs this just before PyInstaller and restores its
own backup of cli.py straight after, so nothing stamped is left behind. The
release workflow does the same with the tag instead.

A build from uncommitted changes (or from outside git) also carries its
build time: the frozen
exe keys some caches on ``__version__``, so two such builds from the same
commit must not share one.
"""
from __future__ import annotations

import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CLI = REPO / "fypa" / "cli.py"
VERSION = re.compile(r"[0-9A-Za-z.+_-]+( \(built [0-9: -]+\))?")
LINE = re.compile(rb"^__version__ = [^\r\n]*", re.MULTILINE)


def describe() -> str:
    try:
        out = subprocess.run(
            ["git", "describe", "--tags", "--dirty", "--always", "--match", "v*"],
            cwd=REPO, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        out = None
    version = out.stdout.strip() if out is not None and out.returncode == 0 else ""
    if not version:                      # no git: say so, and key by build
        version = "0.0.0+local-dirty"
    if version.endswith("-dirty"):
        version += datetime.now().strftime(" (built %Y-%m-%d %H:%M)")
    return version


def stamp(path: Path, version: str) -> None:
    """Rewrite *path*'s one ``__version__ = ...`` line, leaving every other
    byte (line endings included) alone."""
    text = path.read_bytes()
    if len(LINE.findall(text)) != 1:
        raise ValueError(f"expected exactly one __version__ line in {path}")
    if not VERSION.fullmatch(version):
        # It goes into the program as code, and a tag can hold anything.
        raise ValueError(f"not a version: {version!r}")
    stamped = f'__version__ = "{version}"'.encode()
    path.write_bytes(LINE.sub(lambda _m: stamped, text))


def main() -> int:
    version = describe()
    try:
        stamp(CLI, version)
    except (OSError, ValueError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(f"Stamped version: {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

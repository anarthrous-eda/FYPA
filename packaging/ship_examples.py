"""Copy the example designs into a packaged build.

``FYPA.spec`` runs this at the end of every build, so a release made by the
release workflow, by ``build_dist.bat`` or by calling PyInstaller directly
carries the same files. What ships is decided by one list, ``_EXAMPLES`` in
``fypa/examples.py``, and by git: the tracked files of the listed folders,
and nothing else. ``ExampleDesigns/`` on a developer's disk also holds
private and third-party boards, so it is never copied wholesale.

    python packaging/ship_examples.py            # list what would ship
    python packaging/ship_examples.py dist/FYPA  # copy it there
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from fypa.examples import example_folders, example_main_files  # noqa: E402

EXAMPLES_DIR = "ExampleDesigns"


class ExamplesError(RuntimeError):
    """The examples a release must hold cannot be shipped."""


def _tracked(repo: Path, folder: str) -> list[str]:
    """The git-tracked files of ``ExampleDesigns/<folder>``, as paths under
    ``ExampleDesigns/``."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--", f"{EXAMPLES_DIR}/{folder}"],
            cwd=repo, capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        raise ExamplesError(
            f"git is needed to tell which example files ship ({exc})") from exc
    if out.returncode != 0:
        raise ExamplesError("git ls-files failed, so it is not known which "
                            "example files ship: "
                            + out.stderr.decode("utf-8", "replace").strip())
    names = [n for n in out.stdout.decode("utf-8").split("\0") if n]
    return [n.removeprefix(EXAMPLES_DIR + "/") for n in names]


def shipped_files(repo: Path = REPO, *, folders: Sequence[str] | None = None,
                  main_files: Sequence[str] | None = None) -> list[str]:
    """Every file to ship, as paths under ``ExampleDesigns/``. Raises
    :class:`ExamplesError` when a listed example, or one of its tracked
    files, is missing."""
    folders = example_folders() if folders is None else folders
    main_files = example_main_files() if main_files is None else main_files
    files: list[str] = []
    for folder in folders:
        tracked = _tracked(repo, folder)
        if not tracked:
            raise ExamplesError(
                f"the example {EXAMPLES_DIR}/{folder} has no files in git")
        files += tracked
    for rel in main_files:
        if rel not in files:
            raise ExamplesError(
                f"{EXAMPLES_DIR}/{rel} is listed in fypa/examples.py but is "
                "not in git")
    gone = [rel for rel in files if not (repo / EXAMPLES_DIR / rel).is_file()]
    if gone:
        raise ExamplesError(
            "example files are missing from the working copy: "
            + ", ".join(f"{EXAMPLES_DIR}/{rel}" for rel in gone))
    return files


def copy_examples(dest: Path, repo: Path = REPO, *,
                  folders: Sequence[str] | None = None,
                  main_files: Sequence[str] | None = None) -> list[str]:
    """Copy the examples to ``dest/ExampleDesigns`` and return the files
    copied. ``dest`` is the folder that holds the packaged program."""
    files = shipped_files(repo, folders=folders, main_files=main_files)
    for rel in files:
        target = dest / EXAMPLES_DIR / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo / EXAMPLES_DIR / rel, target)
    return files


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    try:
        files = copy_examples(Path(argv[0])) if argv else shipped_files()
    except ExamplesError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print("\n".join(f"{EXAMPLES_DIR}/{rel}" for rel in files))
    return 0


if __name__ == "__main__":
    sys.exit(main())

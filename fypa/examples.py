"""The example designs that ship with FYPA.

Laid out like FYTA's ``fyta/examples.py``. ``ExampleDesigns/`` holds the
Sandbox board, an Altium project whose test structures
``tests/test_sandbox_test_structures.py`` checks, a minimal KiCad project,
a KiCad board of vias in heavy copper that shows a known limit
(``tests/test_kicad_heavy_copper.py``), and one of capacitor mountings for the
AC side (``tests/test_kicad_cap_mounting.py``). The examples sit beside the ``fypa`` package: at the repository root
in a working copy, and in the application folder of a packaged build. The
launcher's mode cards open them, so FYPA can be tried without a design of
one's own. Only the entries listed here are offered, never every folder
found under ``ExampleDesigns/``.

This list also decides what a release contains: ``packaging/ship_examples.py``
copies the git-tracked files of each entry's folder beside the packaged
program. To ship another example, add it here (and let ``.gitignore`` track
its files).

A packaged FYPA opens a copy of the example (:func:`working_copy`), because an
update replaces the program folder and anything saved in it.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
from pathlib import Path

from fypa.app_dirs import user_data_dir

#: ``(label, path under ExampleDesigns, what it is)``
_EXAMPLES = (
    ("Sandbox (Altium)", "Sandbox/Sandbox.PrjPcb",
     "An Altium project, already set up, with copper test structures whose "
     "IR drop is known from their size"),
    ("Sandbox (KiCad)", "KiCad_Sandbox/KiCad_Sandbox.kicad_pcb",
     "A minimal KiCad project for trying the KiCad import"),
    ("Vias in 2 oz copper (KiCad)", "KiCad_HeavyCopper/KiCad_HeavyCopper.kicad_pcb",
     "Where FYPA is weakest: close vias in heavy copper, with the answers of a "
     "3D solver to compare"),
    ("Capacitor mountings (KiCad)", "KiCad_CapMounting/KiCad_CapMounting.kicad_pcb",
     "For the AC side: one capacitor mounted five ways, with the answers of a "
     "field solver to compare"),
)


def example_folders() -> tuple[str, ...]:
    """The folder under ``ExampleDesigns/`` of each listed example."""
    return tuple(dict.fromkeys(rel.split("/", 1)[0] for _label, rel, _desc
                               in _EXAMPLES))


def example_main_files() -> tuple[str, ...]:
    """The file each listed example is opened by, as a path under
    ``ExampleDesigns/``."""
    return tuple(rel for _label, rel, _desc in _EXAMPLES)


def _roots() -> list[Path]:
    roots = [Path(__file__).resolve().parents[1]]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    roots.append(Path(sys.executable).resolve().parent)
    return roots


def example_designs() -> list[tuple[str, Path, str]]:
    """``(label, path, description)`` of each example that is present."""
    out = []
    for label, rel, desc in _EXAMPLES:
        for root in _roots():
            p = root / "ExampleDesigns" / rel
            if p.is_file():
                out.append((label, p, desc))
                break
    return out


#: Beside each copied example: the SHA-256 of every file as it was copied.
_COPIED = ".fypa-example.json"


def _hashes(folder: Path) -> dict[str, str]:
    return {p.relative_to(folder).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(folder.rglob("*")) if p.is_file() and p.name != _COPIED}


def working_copy(path: Path, root: Path | None = None) -> Path:
    """The file to open for the example at *path*.

    In a source checkout that is *path* itself. A packaged build copies the
    example's folder to ``ExampleDesigns`` in the user's own FYPA folder (or
    *root*) and opens it there. A copy that differs in any way from what was
    put there (a file edited, added or removed) is the user's work and is left
    exactly as it is; an untouched one is brought up to date with the example
    this version ships.
    """
    if not getattr(sys, "frozen", False):
        return path
    source = path.parent
    folder = (root or user_data_dir() / "ExampleDesigns") / source.name
    target = folder / path.name
    shipped = _hashes(source)
    if folder.exists():
        try:
            copied = json.loads((folder / _COPIED).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            copied = None
        present = _hashes(folder)
        if present and (present != copied or present == shipped):
            if not target.is_file():
                raise FileNotFoundError(
                    f"{target} is missing. Restore it, or delete the folder "
                    f"{folder} to get a fresh copy of the example.")
            return target
        # Untouched, but from another version: drop the files we copied.
        for rel in present:
            (folder / rel).unlink()
    folder.mkdir(parents=True, exist_ok=True)
    for rel in shipped:
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / rel, folder / rel)
    # Last, so a copy cut short is never taken for an untouched one.
    (folder / _COPIED).write_text(json.dumps(shipped, indent=1), encoding="utf-8")
    return target

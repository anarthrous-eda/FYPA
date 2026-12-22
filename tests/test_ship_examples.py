"""What a release contains of ``ExampleDesigns/``.

``packaging/ship_examples.py`` copies the git-tracked files of the examples
listed in ``fypa/examples.py`` and nothing else: a developer's
``ExampleDesigns`` folder also holds boards that must never be shipped.
"""
from __future__ import annotations

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

from fypa import examples

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load():
    path = REPO_ROOT / "packaging" / "ship_examples.py"
    spec = importlib.util.spec_from_file_location("ship_examples", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


S = _load()

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or not (REPO_ROOT / ".git").exists(),
    reason="needs git and a checkout")

# The files of the examples that ship today. Adding an example to
# fypa/examples.py adds its files here.
SHIPPED = {
    "Sandbox/Main.SchDoc",
    "Sandbox/README.md",
    "Sandbox/Sandbox.PcbDoc",
    "Sandbox/Sandbox.PcbLib",
    "Sandbox/Sandbox.PrjPcb",
    "Sandbox/Sandbox.PrjPcbStructure",
    "Sandbox/Sandbox.SCHLIB",
    "KiCad_Sandbox/KiCad_Sandbox.kicad_pcb",
    "KiCad_Sandbox/KiCad_Sandbox.kicad_pro",
    "KiCad_Sandbox/KiCad_Sandbox.kicad_sch",
    "KiCad_HeavyCopper/KiCad_HeavyCopper.kicad_pcb",
    "KiCad_HeavyCopper/KiCad_HeavyCopper.kicad_pro",
    "KiCad_HeavyCopper/KiCad_HeavyCopper.kicad_sch",
    "KiCad_HeavyCopper/README.md",
    "KiCad_CapMounting/KiCad_CapMounting.kicad_pcb",
    "KiCad_CapMounting/KiCad_CapMounting.kicad_pro",
    "KiCad_CapMounting/KiCad_CapMounting.kicad_sch",
    "KiCad_CapMounting/README.md",
}


def _on_disk(root: Path) -> set[str]:
    base = root / "ExampleDesigns"
    return {p.relative_to(base).as_posix() for p in base.rglob("*") if p.is_file()}


def test_a_release_holds_exactly_the_listed_examples(tmp_path):
    S.copy_examples(tmp_path)
    assert _on_disk(tmp_path) == SHIPPED
    for rel in SHIPPED:
        assert ((tmp_path / "ExampleDesigns" / rel).read_bytes()
                == (REPO_ROOT / "ExampleDesigns" / rel).read_bytes())


def test_the_packaged_program_finds_every_shipped_example(tmp_path, monkeypatch):
    """Beside the executable, where a packaged FYPA looks."""
    S.copy_examples(tmp_path)
    monkeypatch.setattr(examples, "_roots", lambda: [tmp_path])
    found = [p for _label, p, _desc in examples.example_designs()]
    assert found == [tmp_path / "ExampleDesigns" / rel
                     for rel in examples.example_main_files()]


@pytest.fixture
def repo(tmp_path):
    """A repository with one listed example, one that is not listed, and
    files git does not track."""
    root = tmp_path / "repo"
    for rel in ("Good/a.kicad_pcb", "Good/a.kicad_pro", "Other/b.kicad_pcb"):
        p = root / "ExampleDesigns" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(rel, encoding="utf-8")
    for cmd in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", *cmd], cwd=root, check=True, capture_output=True)
    (root / "ExampleDesigns/Good/private.kicad_pcb").write_text("no", encoding="utf-8")
    (root / "ExampleDesigns/Untracked").mkdir()
    (root / "ExampleDesigns/Untracked/c.kicad_pcb").write_text("no", encoding="utf-8")
    return root


def test_untracked_and_unlisted_boards_are_never_copied(repo, tmp_path):
    S.copy_examples(tmp_path / "out", repo, folders=["Good"],
                    main_files=["Good/a.kicad_pcb"])
    assert _on_disk(tmp_path / "out") == {"Good/a.kicad_pcb", "Good/a.kicad_pro"}


@pytest.mark.parametrize("folder,main", [
    ("Missing", "Missing/m.kicad_pcb"),          # not there at all
    ("Untracked", "Untracked/c.kicad_pcb"),      # on disk, not in git
    ("Good", "Good/private.kicad_pcb"),          # its board is not in git
])
def test_a_missing_example_stops_the_build(repo, tmp_path, folder, main):
    with pytest.raises(S.ExamplesError, match=folder):
        S.copy_examples(tmp_path / "out", repo, folders=[folder], main_files=[main])
    assert not (tmp_path / "out").exists()


def test_a_deleted_example_file_stops_the_build(repo):
    (repo / "ExampleDesigns/Good/a.kicad_pro").unlink()
    with pytest.raises(S.ExamplesError, match="a.kicad_pro"):
        S.shipped_files(repo, folders=["Good"], main_files=["Good/a.kicad_pcb"])


def test_no_git_stops_the_build(tmp_path):
    with pytest.raises(S.ExamplesError, match="git"):
        S.shipped_files(tmp_path / "nowhere", folders=["Good"], main_files=[])


def test_the_spec_copies_the_examples():
    """Both ways of building a release run the spec, so the copy belongs
    there: a step in only one of them is how releases came to lack them."""
    spec = (REPO_ROOT / "packaging" / "FYPA.spec").read_text(encoding="utf-8")
    assert "ship_examples.shipped_files()" in spec
    assert spec.index("coll = COLLECT(") < spec.index("ship_examples.copy_examples(")
    for user in ("packaging/build_dist.bat", ".github/workflows/release.yml"):
        assert "FYPA.spec" in (REPO_ROOT / user).read_text(encoding="utf-8")


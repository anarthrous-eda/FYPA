"""A packaged FYPA writes nothing into its own program folder.

An installer replaces that whole folder on every update, so the cache, the log
and an opened example must live in the user's own FYPA folder.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fypa import examples
from fypa.app_dirs import user_data_dir

REPO_ROOT = Path(__file__).resolve().parents[1]

_PRINT_PATHS = """
import json, sys
if sys.argv[1] == "frozen":
    sys.frozen = True
import fypa.cli as cli
print(json.dumps([str(cli._LOG_FILE), str(cli._CACHE_DIR)]))
"""


def _paths(mode: str, local: Path) -> list[Path]:
    out = subprocess.run(
        [sys.executable, "-c", _PRINT_PATHS, mode], cwd=REPO_ROOT, check=True,
        capture_output=True, text=True,
        env={**os.environ, "LOCALAPPDATA": str(local)})
    return [Path(p) for p in json.loads(out.stdout.splitlines()[-1])]


def test_packaged_build_keeps_cache_and_log_in_the_user_folder(tmp_path):
    assert _paths("frozen", tmp_path) == [
        tmp_path / "FYPA" / "log" / "fypa.log", tmp_path / "FYPA" / "cache"]


def test_source_checkout_keeps_cache_and_log_in_the_checkout(tmp_path):
    assert _paths("source", tmp_path) == [
        REPO_ROOT / "log" / "fypa.log", REPO_ROOT / ".cache"]


def test_user_folder_without_localappdata(monkeypatch, tmp_path):
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    assert user_data_dir() == tmp_path / "fypa"


@pytest.fixture
def shipped(monkeypatch, tmp_path):
    """A packaged FYPA with one example; returns its main file."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    main = tmp_path / "program" / "ExampleDesigns" / "Board" / "Board.PrjPcb"
    main.parent.mkdir(parents=True)
    main.write_text("project 1", encoding="utf-8")
    (main.parent / "Board.PcbDoc").write_text("board 1", encoding="utf-8")
    return main


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_source_checkout_opens_the_example_in_place(tmp_path):
    main = tmp_path / "Board.PrjPcb"
    assert examples.working_copy(main, tmp_path / "copies") == main
    assert not (tmp_path / "copies").exists()


def test_packaged_build_opens_a_copy(shipped, tmp_path):
    copy = examples.working_copy(shipped, tmp_path / "copies")
    assert copy == tmp_path / "copies" / "Board" / "Board.PrjPcb"
    assert _text(copy) == "project 1"
    assert _text(copy.with_name("Board.PcbDoc")) == "board 1"
    assert examples.working_copy(shipped, tmp_path / "copies") == copy


def test_untouched_copy_follows_a_new_version(shipped, tmp_path):
    copy = examples.working_copy(shipped, tmp_path / "copies")
    shipped.write_text("project 2", encoding="utf-8")
    shipped.with_name("Board.PcbDoc").unlink()
    assert examples.working_copy(shipped, tmp_path / "copies") == copy
    assert _text(copy) == "project 2"
    assert not copy.with_name("Board.PcbDoc").exists()


@pytest.mark.parametrize("change", ["edit", "add", "remove"])
def test_a_changed_copy_is_never_touched(shipped, tmp_path, change):
    copy = examples.working_copy(shipped, tmp_path / "copies")
    board = copy.with_name("Board.PcbDoc")
    if change == "edit":
        board.write_text("my board", encoding="utf-8")
    elif change == "add":
        copy.with_name("Board.setup").write_text("my setup", encoding="utf-8")
    else:
        board.unlink()
    before = {p.name: p.read_bytes() for p in copy.parent.iterdir()}
    shipped.write_text("project 2", encoding="utf-8")
    assert examples.working_copy(shipped, tmp_path / "copies") == copy
    assert {p.name: p.read_bytes() for p in copy.parent.iterdir()} == before


def test_a_folder_fypa_did_not_make_is_left_alone(shipped, tmp_path):
    mine = tmp_path / "copies" / "Board" / "notes.txt"
    mine.parent.mkdir(parents=True)
    mine.write_text("mine", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="is missing"):
        examples.working_copy(shipped, tmp_path / "copies")
    assert [p.name for p in mine.parent.iterdir()] == ["notes.txt"]

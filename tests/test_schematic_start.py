"""A project file can hint at scheduling but cannot select a board."""

from __future__ import annotations

import contextlib
import logging
import os
import sys
from types import SimpleNamespace

import pytest

from fypa.altium import _schematic_worker as worker
from fypa.altium import extract


def test_cold_hint_requires_one_local_board_and_an_uncached_first_read(monkeypatch, tmp_path):
    monkeypatch.delitem(sys.modules, "altium_monkey", raising=False)
    monkeypatch.delenv("FYPA_PARALLEL_IMPORT", raising=False)
    project = tmp_path / "project.PrjPcb"
    hint = extract._cold_board_hint
    assert hint(project, None, True) is None
    for raw in (
        b"Other=DocumentPath=x.PcbDoc\n",
        b"DocumentPath=a.PcbDoc\nDocumentPath=b.PcbDoc",
        b"DocumentPath=../a.PcbDoc",
        b"DocumentPath=D:\\external.PcbDoc",
        b"DocumentPath=\\\\server\\share\\a.PcbDoc",
        b"DocumentPath=folder/a.PcbDoc",
        b"DocumentPath=bad\x00name.PcbDoc",
        b"DocumentPath=\xe1.PcbDoc",
        b"DocumentPath=sheet.SchDoc",
        b"DocumentPath=x.PcbDoc\n" + b"x" * (512 * 1024),
    ):
        project.write_bytes(raw)
        assert hint(project, None, True) is None
    if os.name == "nt":
        for name in (b"NUL", b"CON", b"COM3"):
            project.write_bytes(b"DocumentPath=" + name + b".PcbDoc\n")
            assert hint(project, None, True) is None
    project.write_bytes(b"[Document1]\r\n documentPATH = X 1.Pcbdoc \r\n")
    board = tmp_path / "X 1.Pcbdoc"
    assert hint(project, None, True) == board
    for name in (extract.PCB_EXTRACT_CACHE_NAME, extract.SCH_EXTRACT_CACHE_NAME):
        cache = tmp_path / name
        cache.touch()
        assert hint(project, tmp_path, True) is None
        assert hint(project, tmp_path, False) == board
        cache.unlink()
    with monkeypatch.context() as patch:
        patch.setenv("FYPA_PARALLEL_IMPORT", "0")
        assert hint(project, None, True) is None
    monkeypatch.setitem(sys.modules, "altium_monkey", object())
    assert hint(project, None, True) is None


def test_medium_board_only_qualifies_before_first_parser_import(monkeypatch, tmp_path):
    import __main__
    import multiprocessing as mp

    script = tmp_path / "application.py"
    script.touch()
    monkeypatch.setattr(__main__, "__file__", str(script), raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 4)
    monkeypatch.setattr(mp, "current_process", lambda: SimpleNamespace(daemon=False))
    monkeypatch.setattr(mp, "parent_process", lambda: None)
    monkeypatch.delitem(sys.modules, "altium_monkey", raising=False)
    monkeypatch.delenv("FYPA_PARALLEL_IMPORT", raising=False)
    board = tmp_path / "medium.PcbDoc"
    with board.open("wb") as stream:
        stream.truncate(12 * 1024 * 1024)
    assert worker._can_spawn(board)
    with monkeypatch.context() as patch:
        patch.setattr(mp, "parent_process", lambda: object())
        assert not worker._can_spawn(board)
    with monkeypatch.context() as patch:
        patch.setattr(mp, "current_process", lambda: SimpleNamespace(daemon=True))
        assert not worker._can_spawn(board)
    monkeypatch.setitem(sys.modules, "altium_monkey", object())
    assert not worker._can_spawn(board)


@pytest.mark.parametrize("outcome", ["ok", "unresolved", "failure", "serial", "retry"])
def test_stale_hint_cannot_override_the_selector_or_replace_a_hierarchy(
    outcome, monkeypatch, tmp_path, caplog,
):
    project = tmp_path / "project.PrjPcb"
    stale = tmp_path / "old.PcbDoc"
    selected = tmp_path / "selected.PcbDoc"
    project.write_bytes(b"DocumentPath=old.PcbDoc\nDocumentPath=sheet.SchDoc\n")
    design = SimpleNamespace(get_pcbdoc_paths=lambda selector: [selected])
    calls = []
    hierarchy = {"hierarchy": ("first", "second")}

    @contextlib.contextmanager
    def scheduled(source, hint, need_header):
        assert hint == stale and source == project and not need_header
        calls.append("begin")

        def receive():
            calls.append("receive")
            return None if outcome == "retry" else (hierarchy, None)

        try:
            yield None if outcome == "serial" else receive
        finally:
            calls.append("end")

    def select(source, selector):
        assert source == project and selector == "selected"
        calls.append("select")

        def load(path):
            assert path == str(project)
            return design

        module = SimpleNamespace(AltiumDesign=SimpleNamespace(from_prjpcb=load))
        monkeypatch.setitem(sys.modules, "altium_monkey", module)
        return None if outcome == "unresolved" else selected

    def board(target):
        assert target == selected
        calls.append("board")
        if outcome == "failure":
            raise OSError("board error")
        return target

    def schematic(doc, path):
        assert doc is design and path == project
        calls.append("fields")
        return hierarchy

    monkeypatch.delitem(sys.modules, "altium_monkey", raising=False)
    monkeypatch.delenv("FYPA_PARALLEL_IMPORT", raising=False)
    monkeypatch.setattr(extract, "schematic_task", scheduled)
    monkeypatch.setattr(extract, "_target_pcbdoc_path_from_project", select)
    monkeypatch.setattr(extract, "read_pcbdoc", board)
    monkeypatch.setattr(extract, "_extract_pcb_fields", lambda path, source: {"chosen": path})
    monkeypatch.setattr(extract, "_extract_sch_fields", schematic)
    monkeypatch.setattr(extract, "ExtractedProject", SimpleNamespace)
    with caplog.at_level(logging.WARNING):
        if outcome == "failure":
            with pytest.raises(OSError, match="board error"):
                extract.extract_project(project, pcbdoc_selector="selected")
        else:
            model = extract.extract_project(project, pcbdoc_selector="selected")
            assert model.chosen == selected
            assert model.hierarchy == hierarchy["hierarchy"]
    assert not caplog.records
    assert calls[:2] == ["begin", "select"] and calls[-1] == "end"
    assert calls.count("board") == 1
    assert calls.count("receive") == int(outcome in ("ok", "retry"))
    assert calls.count("fields") == int(outcome in ("unresolved", "retry", "serial"))

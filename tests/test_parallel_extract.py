"""Cold load overlap must preserve the parser, the caches and cancellation."""

from __future__ import annotations

import multiprocessing as mp
from concurrent.futures import CancelledError
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace

import pytest

from fypa.altium import _schematic_worker as worker
from fypa.altium import extract
from fypa.altium.annotations import InstanceLocalNetResolver, _resolve_local_net_pins


PROJECT = Path(__file__).resolve().parents[1] / "ExampleDesigns" / "Sandbox" / "Sandbox.PrjPcb"
BOARD = PROJECT.with_suffix(".PcbDoc")


def test_parallel_cold_load_and_cached_reopen(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(worker, "_can_spawn", lambda path: False)
    reference = extract.extract_project(PROJECT)
    before = {p.pid for p in mp.active_children()}
    monkeypatch.setattr(worker, "_can_spawn", lambda path: True)
    with caplog.at_level("INFO"):
        cold = extract.extract_project(PROJECT, cache_dir=tmp_path)
    assert "Reading the schematic and board in parallel" in caplog.text
    assert "Retrying in process" not in caplog.text
    assert {p.pid for p in mp.active_children()} <= before

    def unexpected(*args, **kwargs):
        raise AssertionError("The cache hit must bypass both parsers and the worker")

    monkeypatch.setattr(extract, "schematic_task", unexpected)
    monkeypatch.setattr(extract, "read_pcbdoc", unexpected)
    monkeypatch.setattr(extract, "_extract_sch_fields", unexpected)
    warm = extract.extract_project(PROJECT, cache_dir=tmp_path)
    for entry in fields(reference):
        expected = getattr(reference, entry.name)
        for loaded in (cold, warm):
            actual = getattr(loaded, entry.name)
            if entry.name == "compiled_netlist":
                assert actual.to_json() == expected.to_json()
            else:
                assert actual == expected, entry.name


def test_worker_start_failure_preserves_the_serial_path(monkeypatch):
    monkeypatch.setattr(worker, "_can_spawn", lambda path: True)

    def denied(*args, **kwargs):
        raise PermissionError("no multiprocessing")

    monkeypatch.setattr(mp, "get_context", denied)
    guards = []
    with worker.cancellable_import(lambda: False, guards.append):
        loaded = extract.extract_project(PROJECT)
    assert loaded.compiled_netlist and loaded.pads
    assert guards == [True, False]


def test_cancellation_or_board_error_reaps_the_reader(monkeypatch):
    before = {p.pid for p in mp.active_children()}
    monkeypatch.setattr(worker, "_can_spawn", lambda path: True)
    cancel = False
    guards = []
    with pytest.raises(CancelledError), worker.cancellable_import(lambda: cancel, guards.append):
        with worker.schematic_task(PROJECT, BOARD, need_header=False) as read:
            assert read is not None
            assert guards == [True]
            cancel = True
            read()
    worker.check_cancelled()  # The cancellation context was reset.
    assert guards == [True, False]
    assert {p.pid for p in mp.active_children()} <= before
    with pytest.raises(ValueError, match="bad board"):
        with worker.schematic_task(PROJECT, BOARD, need_header=False):
            raise ValueError("bad board")
    assert {p.pid for p in mp.active_children()} <= before


def test_small_board_and_serial_override_skip_spawn(monkeypatch, tmp_path):
    assert not worker._can_spawn(BOARD)
    large = tmp_path / "test.PcbDoc"
    with large.open("wb") as out:
        out.truncate(100 * 1024 * 1024)
    monkeypatch.setenv("FYPA_PARALLEL_IMPORT", "0")
    assert not worker._can_spawn(large)
    monkeypatch.delenv("FYPA_PARALLEL_IMPORT")
    monkeypatch.setattr(mp, "parent_process", lambda: object())
    assert not worker._can_spawn(large)


def test_child_parse_failure_returns_to_in_process_reader(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(worker, "_can_spawn", lambda path: True)
    before = {p.pid for p in mp.active_children()}
    with worker.schematic_task(tmp_path / "missing.PrjPcb", BOARD, need_header=False) as read:
        assert read is not None and read() is None
    assert "Retrying in process" in caplog.text
    assert {p.pid for p in mp.active_children()} <= before


def test_unknown_parser_version_does_not_install_worker_indexes(monkeypatch):
    import altium_monkey
    from altium_monkey import altium_design_compiler as compiler

    original = compiler._find_designator_annotation
    monkeypatch.setattr(altium_monkey, "__version__", "future")
    with worker._worker_indexes():
        assert compiler._find_designator_annotation is original


def test_index_delegates_ambiguous_suffix_and_exact_annotation_rules():
    from altium_monkey import altium_design_compiler as compiler
    from altium_monkey.altium_annotation import AnnotationFile, DesignatorAnnotation

    names = ["\\A\\P@1", "\\B\\p", "\\A\\Q", "\\C\\Q\\", "\\Z\\\\X"]
    names += [f"\\Z\\{i}" for i in range(20)]
    records = tuple(DesignatorAnnotation("", 0, "", "", uid, f"R{i}", False, i)
                    for i, uid in enumerate(names))
    annotation = AnnotationFile("read", None, records)
    indexed = worker._index_annotations(compiler)
    for name in [*names, "", "\\B\\P", "P", "\\X\\Q", "\\X\\P", "\\X", "\\unknown"]:
        for used in (set(), {0}, {0, 1}):
            for exact in (set(), {"\\a\\p"}):
                kwargs = {"exact_component_paths": exact, "used_annotation_indices": used}
                assert indexed(name, annotation, **kwargs) == compiler._find_designator_annotation(
                    name, annotation, **kwargs)


def test_candidate_net_rows_preserve_order_aliases_and_pin_splitting():
    def net(name, *pairs):
        return SimpleNamespace(
            name=name, aliases=["VIN"], source_sheets=["Power.SchDoc"],
            terminals=[SimpleNamespace(designator=key, pin=pin) for key, pin in pairs])

    compiled = SimpleNamespace(nets=[
        net("OTHER", ("r2", "8")),
        net("VIN_2", ("R1.2", "3,4"), ("R1", "1")),
        net("VIN", ("R1", "1"), ("R1.2", "2")),
        net("OTHER", ("R1", "5")),
    ])
    resolver = InstanceLocalNetResolver(SimpleNamespace(compiled_netlist=compiled))
    assert list(resolver.nets_for_designators({"R1", "R1.2"})) == compiled.nets[1:]
    args = (compiled, "R1", "Power.SchDoc", "VIN")
    for best in (True, False):
        opts = {"pcb_designator": "R1.2", "best_tier_only": best, "routed_pin_keys": set("12345")}
        assert _resolve_local_net_pins(*args, resolver=resolver, **opts) == (
            _resolve_local_net_pins(*args, **opts))


def test_board_stream_boundaries_propagate_cancellation():
    from fypa.altium._region_holes import _RegionStreams

    streams = _RegionStreams(SimpleNamespace(exists=lambda path: path == "Tracks6/Data"))
    assert streams.exists("Tracks6/Data")
    with worker.cancellable_import(lambda: True), pytest.raises(CancelledError):
        streams.exists("Tracks6/Data")


# --- Single-sheet netlists kept between loads --------------------------------

SHEET = PROJECT.with_name("Main.SchDoc")


@pytest.fixture
def fresh_sheet_memory(monkeypatch):
    from fypa.altium import annotations as A

    A._sheet_memory.clear()
    yield A
    A._sheet_memory.clear()


def _no_reader(monkeypatch):
    import altium_monkey.altium_schdoc as schdoc

    def refuse(*args, **kwargs):
        raise AssertionError("the sheet was read again")

    monkeypatch.setattr(schdoc, "AltiumSchDoc", refuse)


def test_sheet_netlist_is_reused_in_process_and_from_the_cache_folder(
        fresh_sheet_memory, monkeypatch, tmp_path):
    A = fresh_sheet_memory
    with A.sheet_netlist_cache(tmp_path):
        first = A._compile_sheet_netlist_at_path(str(SHEET))
    assert first is not None
    assert (tmp_path / A.SHEET_NETLIST_CACHE_NAME).exists()
    # The same bytes and options: no read, the same object in this process.
    with monkeypatch.context() as m:
        _no_reader(m)
        assert A._compile_sheet_netlist_at_path(str(SHEET)) is first
        # A new process has only the cache folder.
        A._sheet_memory.clear()
        with A.sheet_netlist_cache(tmp_path):
            again = A._compile_sheet_netlist_at_path(str(SHEET))
    assert again.to_json() == first.to_json()


def test_changed_sheet_bytes_are_compiled_again(fresh_sheet_memory, tmp_path):
    A = fresh_sheet_memory
    copy = tmp_path / "Main.SchDoc"
    copy.write_bytes(SHEET.read_bytes())
    from altium_monkey.altium_netlist_options import NetlistOptions

    options = NetlistOptions()
    key = A._sheet_netlist_key(str(copy), options)
    copy.write_bytes(SHEET.read_bytes() + b"\0")
    assert A._sheet_netlist_key(str(copy), options) != key
    assert A._sheet_netlist_key(str(tmp_path / "missing.SchDoc"), options) is None


def test_cache_file_keeps_only_the_entries_a_load_used(fresh_sheet_memory, tmp_path):
    import pickle

    from fypa.altium.extract import _code_identity

    A = fresh_sheet_memory
    path = tmp_path / A.SHEET_NETLIST_CACHE_NAME
    with A.sheet_netlist_cache(tmp_path):
        netlist = A._compile_sheet_netlist_at_path(str(SHEET))
    with open(path, "rb") as f:
        header = pickle.load(f)
        stored = pickle.load(f)
    stored[("stale sheet", "options")] = netlist
    with open(path, "wb") as f:
        pickle.dump(header, f)
        pickle.dump(stored, f)
    A._sheet_memory.clear()
    with A.sheet_netlist_cache(tmp_path):
        A._compile_sheet_netlist_at_path(str(SHEET))
    with open(path, "rb") as f:
        assert pickle.load(f) == (A._SHEET_NETLIST_SCHEMA, _code_identity())
        assert ("stale sheet", "options") not in pickle.load(f)


def test_foreign_or_damaged_cache_file_is_ignored(fresh_sheet_memory, tmp_path):
    A = fresh_sheet_memory
    path = tmp_path / A.SHEET_NETLIST_CACHE_NAME
    for content in (b"not a pickle", __import__("pickle").dumps(("other", "code"))):
        path.write_bytes(content)
        A._sheet_memory.clear()
        with A.sheet_netlist_cache(tmp_path):
            assert A._compile_sheet_netlist_at_path(str(SHEET)) is not None
    # The damaged file was replaced by a good one.
    A._sheet_memory.clear()
    store = A._SheetNetlistStore(path)
    key = A._sheet_netlist_key(str(SHEET), __import__(
        "altium_monkey.altium_netlist_options", fromlist=["NetlistOptions"]).NetlistOptions())
    assert store.get(key) is not None


def test_reader_preload_runs_once(monkeypatch):
    import sys
    import threading

    started = []

    class Recorder:
        def __init__(self, target, name, daemon):
            assert daemon
            started.append(name)

        def start(self):
            pass

    monkeypatch.setattr(threading, "Thread", Recorder)
    monkeypatch.setattr(extract, "_preload_started", False)
    monkeypatch.delitem(sys.modules, "altium_monkey", raising=False)
    extract.preload_altium_reader()
    extract.preload_altium_reader()
    assert started == ["FYPA reader import"]

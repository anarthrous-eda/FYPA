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

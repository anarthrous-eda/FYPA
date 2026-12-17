"""Split-cache compatibility and GUI-friendly solve packaging."""
from __future__ import annotations

import gc
import pickle
from io import BytesIO
from types import SimpleNamespace

import pytest

from fypa import cli, lean_solution, pickle_io
from fypa.lean_solution import LeanLayerSolution, LeanProblem, LeanSolution


def test_primitive_holes_share_only_immutable_input_blocks():
    import numpy as np

    from fypa.altium.extract import Pt2D

    blocks = {}
    rings = tuple((Pt2D(float(i), -0.0), Pt2D(-1e-200, float(i))) for i in range(40)) + ((),)
    expected = lean_solution.primitive_holes(rings, None)
    assert type(expected) is list and type(expected[0][0]) is list
    assert lean_solution.primitive_holes(rings[:3], blocks) == expected[:3]
    assert lean_solution.primitive_holes(list(rings), blocks) == expected
    assert blocks == {}
    a = lean_solution.primitive_holes(rings, blocks)
    other = tuple(iter(rings))
    assert other is not rings
    b = lean_solution.primitive_holes(other, blocks)
    c = lean_solution.primitive_holes(rings[::-1], blocks)
    assert len(blocks) == 2
    assert a.rows.coordinates is b.rows.coordinates
    assert a.rows.coordinates is not c.rows.coordinates
    for actual, original in zip(a, expected, strict=True):
        assert actual.tobytes() == np.array(original, dtype=np.float64).tobytes()
        with pytest.raises(ValueError):
            actual.setflags(write=True)
    wire = pickle.dumps([a, b, c], protocol=5)
    assert b"fypa" not in wire
    aa, bb, cc = pickle.loads(wire)
    assert aa == bb == expected
    assert cc == expected[::-1]
    aa[0][0][0] = 1234.0
    assert bb == expected


def test_viewer_hits_copper_and_excludes_packed_holes_after_a_split_save(monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from shapely.geometry import Point

    from fypa.altium.extract import Pt2D
    from fypa.viewer.copper_pick import _CopperPickMixin

    rings = tuple(tuple(Pt2D(i + x, y) for x, y in (
        (0.1, 0.1), (0.9, 0.1), (0.9, 0.9), (0.1, 0.9))) for i in range(34))
    rec = {"kind": "region", "outline": [[0, 0], [34, 0], [34, 1], [0, 1]],
           "holes": lean_solution.primitive_holes(rings, {})}
    meta = {"primitives": {"regions": [rec]}}
    lean = LeanSolution(LeanProblem([]), [])
    stream = BytesIO()
    cli._dump_split_solve_cache(stream, {}, lean, meta)
    stream.seek(0)
    restored = cli._load_split_solve_cache(stream, pickle.load(stream))["metadata"]
    loaded = restored["primitives"]["regions"][0]
    assert loaded["holes"] == lean_solution.primitive_holes(rings, None)
    for record in (rec, loaded):
        shape = _CopperPickMixin._primitive_prepared_shape(None, record)
        assert shape.contains(Point(0.05, 0.5))
        assert not any(shape.contains(Point(i + 0.5, 0.5)) for i in range(34))


def test_large_primitive_rings_load_as_plain_lists_with_no_new_reader(monkeypatch):
    import numpy as np

    from pdnsolver import solver

    # Exercise the pickle contract on CI machines without the extension too.
    pack = getattr(solver._native, "ring_coordinates", None)
    if pack is None:
        def pack(holes):
            return np.asarray([row for h in holes for row in h], dtype=np.float64)

        monkeypatch.setattr(solver, "_native", SimpleNamespace(ring_coordinates=pack))
    rings = [[[float(x), float(y)] for x in range(y % 21)] for y in range(340)]
    rings.append([[-0.0, -1.0e-230]])
    record = {"holes": rings, "net": "VCC"}
    meta = {"primitives": {"regions": [record]}, "notes": ["keep"]}
    before = pickle.dumps(meta, 5)
    packed = lean_solution.metadata_for_write(meta)
    assert packed is not meta
    assert record["holes"] is rings and pickle.dumps(meta, 5) == before
    wire = pickle.dumps(packed, 5)
    assert b"fypa" not in wire
    assert len(wire) < len(before)
    restored = pickle.loads(wire)
    assert pickle.dumps(restored, 5) == before
    # Standalone and split writers both use the same lossless transport.
    lean = LeanSolution(LeanProblem([]), [])
    stream = BytesIO()
    cli._dump_solution_pickle(stream, lean, meta)
    assert pickle.loads(stream.getvalue()) == {"solution": lean, "metadata": meta}
    stream = BytesIO()
    cli._dump_split_solve_cache(stream, {}, lean, meta)
    stream.seek(0)
    marker = pickle.load(stream)
    assert cli._load_split_solve_cache(stream, marker)["metadata"] == meta
    restored["primitives"]["regions"][0]["holes"][0].append([5.0, 6.0])
    assert rings[0] == []


def test_metadata_write_falls_back_for_legacy_or_custom_input(monkeypatch):
    from pdnsolver import solver

    meta = {"primitives": {"planes": [{"holes": [None] * 32}]}}
    monkeypatch.setattr(solver, "_native", None)
    assert lean_solution.metadata_for_write(meta) is meta
    monkeypatch.setattr(solver, "_native",
                        SimpleNamespace(ring_coordinates=lambda holes: NotImplemented))
    assert lean_solution.metadata_for_write(meta) is meta
    for item in [None, {}, {"primitives": []}, {"primitives": {"regions": [None]}}]:
        assert lean_solution.metadata_for_write(item) is item


def test_metadata_pack_allocation_failure_keeps_original_records(monkeypatch):
    from pdnsolver import solver

    def no_room(holes):
        raise MemoryError

    meta = {"primitives": {"regions": [{"holes": [[] for _ in range(50)]}]}}
    monkeypatch.setattr(solver, "_native", SimpleNamespace(ring_coordinates=no_room))
    assert lean_solution.metadata_for_write(meta) is meta


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("split", [False, True])
def test_failed_solution_write_restores_gc_state(enabled, split):
    class BrokenFile:
        def write(self, data):
            assert not gc.isenabled()
            raise OSError("disk full")

    initial = gc.isenabled()
    try:
        (gc.enable if enabled else gc.disable)()
        with pytest.raises(OSError, match="disk full"):
            if split:
                cli._dump_split_solve_cache(BrokenFile(), {}, None, {})
            else:
                cli._dump_solution_pickle(BrokenFile(), None, {})
        assert gc.isenabled() is enabled
    finally:
        (gc.enable if initial else gc.disable)()


@pytest.mark.parametrize("marker", ["split-v3", "split-v4"])
def test_stale_split_cache_stops_after_fingerprint(tmp_path, monkeypatch, marker):
    path = tmp_path / "cache.pkl"
    monkeypatch.setattr(cli, "_solve_cache_path", lambda *_: path)
    with path.open("wb") as stream:
        pickle.dump(marker, stream)
        pickle.dump({"key": "old"}, stream)
        # No payload. A read past this point would fail and delete the cache.
    enabled = gc.isenabled()
    assert cli._try_load_cached_solution(tmp_path, {"key": "new"}) is None
    assert path.exists()
    assert gc.isenabled() is enabled

    # With a matching fingerprint, still read and reject corrupt payloads.
    assert cli._try_load_cached_solution(tmp_path, {"key": "old"}) is None
    assert not path.exists()
    assert gc.isenabled() is enabled


def _clock():
    sleeps = []
    now = 0.0

    def monotonic():
        nonlocal now
        now += 0.001
        return now

    return SimpleNamespace(monotonic=monotonic, sleep=sleeps.append), sleeps


@pytest.mark.parametrize("enabled", [False, True])
def test_split_cache_roundtrip_and_yield_rate(tmp_path, monkeypatch, enabled):
    clock, sleeps = _clock()
    monkeypatch.setattr(pickle_io, "time", clock)
    monkeypatch.setattr(cli, "time", clock)
    fingerprint = {"version": 1}
    lean = LeanSolution(LeanProblem([]), [
        LeanLayerSolution([], [], [], []) for _ in range(120)
    ], sensitivity={"target": {"objective_v": 0.125, "current_a": 1.0}})
    metadata = {"items": list(range(525)), "small": ["a", "b"]}
    stream = BytesIO()
    cli._dump_split_solve_cache(stream, fingerprint, lean, metadata)
    # ~130 short writes over ~150 simulated milliseconds. Avoid adding a
    # millisecond per layer while still yielding to the progress dialog.
    assert 3 <= len(sleeps) <= 8
    path = tmp_path / "solution.pkl"
    path.write_bytes(stream.getvalue())
    monkeypatch.setattr(cli, "_solve_cache_path", lambda *_: path)
    original = gc.isenabled()
    try:
        (gc.enable if enabled else gc.disable)()
        assert cli._load_solution_pickle(path) == (lean, metadata)
        assert gc.isenabled() is enabled
        assert cli._try_load_cached_solution(tmp_path, fingerprint) == (lean, metadata)
        assert gc.isenabled() is enabled
    finally:
        (gc.enable if original else gc.disable)()


def test_lean_yields_on_elapsed_time(monkeypatch):
    clock, sleeps = _clock()
    monkeypatch.setattr(lean_solution, "time", clock)
    layer = SimpleNamespace(meshes=[], potentials=[], power_densities=[])
    source = SimpleNamespace(problem=LeanProblem([]), layer_solutions=[layer] * 120)
    result = lean_solution.to_lean_solution(source)
    assert result.layer_solutions == [LeanLayerSolution([], [], [], [])] * 120
    assert 3 <= len(sleeps) <= 5


def test_open_viewer_defers_automatic_gc_until_settled(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("FYPA_COPPER_BACKGROUND", "0")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication

    from fypa.viewer import heap
    from fypa.viewer.window import PdnViewer

    calls = []

    def settle(reason):
        calls.append((reason, gc.isenabled()))

    monkeypatch.setattr(heap, "settle_heap", settle)
    app = QApplication.instance() or QApplication([])
    original = gc.isenabled()
    gc.enable()
    try:
        win = PdnViewer(LeanSolution(LeanProblem([]), []), metadata={})
        try:
            assert calls == [("viewer opened", False)]
            assert gc.isenabled()
        finally:
            win._shutdown_copper_layers()
            app.removeEventFilter(win)
            win.deleteLater()
            QCoreApplication.sendPostedEvents(win, QEvent.DeferredDelete)
    finally:
        (gc.enable if original else gc.disable)()


def test_copper_span_rejects_gaps_overlaps_and_indirect_storage():
    import numpy as np

    native = pytest.importorskip("pdnsolver._native")
    if not hasattr(native, "copper_span"):
        pytest.skip("extension predates the copper writer")
    data = np.arange(48, dtype=np.float32).reshape(24, 2).copy()
    span = native.copper_span([data[3:8], data[8:11], data[11:21]])
    assert span.base is data
    np.testing.assert_array_equal(span, data[3:21])
    assert native.copper_span([]) is NotImplemented
    for bad in ([data[1:4], data[3:]], [data[1:4], data[5:]],
                [data[4:], data[:4]], [data, data.copy()],
                [data[::2]], [data[:0]], [None],
                [data.view(data.dtype.newbyteorder("S"))],
                [data[:, :1]], [data.astype(np.float64)], [data.copy()]):
        assert native.copper_span(bad) is NotImplemented
    swapped = np.empty(data.shape, data.dtype.newbyteorder("S"))
    assert native.copper_span([swapped.view(data.dtype)]) is NotImplemented
    data.flags.writeable = False
    assert native.copper_span([data[:9], data[9:]]) is NotImplemented


def test_copper_writer_saves_only_the_current_chunk(monkeypatch, tmp_path):
    import copyreg

    import numpy as np

    native = pytest.importorskip("pdnsolver._native")
    if not hasattr(native, "copper_span"):
        pytest.skip("extension predates the copper writer")
    from pdnsolver import solver

    monkeypatch.setattr(solver, "_native", native)
    a = np.arange(40_000, dtype=np.float32).reshape(-1, 2).copy()
    a[200:205, 1] = -0.
    records = [{"layer_id": i, "net": "x", "polygons": [
        {"exterior": a[i:i + 2], "holes": [a[i + 2:i + 4]]}]}
        for i in range(200, 2200, 4)]
    other = np.array([1.0, 2.0], dtype=np.float64)
    payload = {"v": other, "all_copper": records, "also": other}
    assert lean_solution._copper_reducer(records) is not None
    out = BytesIO()
    lean_solution.dump_with_copper(out, payload, records)
    content = out.getvalue()
    assert b"pdnsolver" not in content and b"fypa" not in content
    assert len(content) < a.nbytes
    assert a[-100:].tobytes() not in content
    saved = pickle.loads(content)
    assert saved["v"] is saved["also"]
    np.testing.assert_array_equal(saved["v"], other)

    def check(layers):
        for before, after in zip(records, layers, strict=True):
            x = before["polygons"][0]
            y = after["polygons"][0]
            for r, t in zip([x["exterior"], *x["holes"]],
                            [y["exterior"], *y["holes"]], strict=True):
                assert t.dtype == r.dtype and t.shape == r.shape and t.flags.writeable
                assert t.tobytes() == r.tobytes()

    check(saved["all_copper"])
    packet = BytesIO()
    cli._dump_chunked_value(packet, records, copper=True)
    assert packet.tell() < a.nbytes
    packet.seek(0)
    check(cli._load_chunked_value(packet))
    assert not packet.read(1)
    # The subprocess must use the compact writer even when a failed
    # primary result path forces it to switch folders.
    from pathlib import Path
    from queue import SimpleQueue

    from fypa import solve_subprocess

    blocked = tmp_path / "blocked"
    blocked.write_bytes(b"file")
    fallback = tmp_path / "fallback"
    monkeypatch.setattr(solve_subprocess, "_fallback_result_dirs",
                        lambda first: [str(fallback)])
    messages = SimpleQueue()
    solve_subprocess._send_result(messages, "lean", payload, str(blocked / "result.pkl"))
    kind, path = messages.get_nowait()
    assert kind == "ok_file"
    expected = BytesIO()
    lean_solution.dump_with_copper(expected, ("lean", payload), records)
    assert Path(path).parent == fallback
    assert Path(path).read_bytes() == expected.getvalue()
    lean, restored = solve_subprocess._read_result(path)
    assert lean == "lean"
    check(restored["all_copper"])

    # A caller's registered reduction always wins.
    monkeypatch.setitem(copyreg.dispatch_table, np.ndarray, lambda value: None)
    assert lean_solution._copper_reducer(records) is None


def test_copper_writer_fallback_is_local_and_round_trips(monkeypatch):
    import numpy as np

    from pdnsolver import solver

    def no_space(rings):
        raise MemoryError

    monkeypatch.setattr(solver, "_native", SimpleNamespace(copper_span=no_space))
    x = np.zeros((1, 2), dtype=np.float32)
    polygons = [{"exterior": x, "holes": []} for _ in range(160)]
    layers = [{"polygons": polygons}]
    stream = BytesIO()
    lean_solution.dump_with_copper(stream, layers, layers)
    assert stream.getvalue() == pickle.dumps(layers, protocol=pickle.HIGHEST_PROTOCOL)
    assert lean_solution._copper_reducer([{}]) is None
    assert lean_solution._copper_reducer([{"polygons": [None]}]) is None
    assert lean_solution._copper_reducer(tuple(layers)) is None

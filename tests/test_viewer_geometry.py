"""Viewer geometry must remain exact and privately editable on every build."""
from __future__ import annotations

import logging
import pickle
from dataclasses import replace

import numpy as np
import pytest
import shapely

from fypa import altium_geometry as geometry
from fypa.altium import _metadata_geometry as mg
from fypa.altium import loader
from fypa.altium.extract import Pt2D, RawNet, RawRegion
from tests.test_hover_original_net import _layer, _merged, _proj


def _board():
    def ring(x, y, size):
        return tuple(Pt2D(x+dx, y+dy) for dx, dy in (
            (0, 0), (size, 0), (size, size), (0, size), (0, 0)))

    holes = tuple(ring(x, y, 0.2) for y in range(1, 9) for x in range(1, 6))
    region = RawRegion(ring(0.0, 0.0, 10.0), holes, 1, 0, 0, False, False, False)
    return _merged(replace(_proj(), regions=(region, region)))


def _metadata(loaded, memo=None, *, compact=True):
    return loader.build_solve_metadata(
        loaded, compact_primitives=compact, viewer_geometry=memo,
        per_net_layers=geometry.build_per_net_geometry_layers(loaded.extracted))


def _snapshot(result):
    return pickle.dumps(result, protocol=5)


def test_rebuild_reuses_only_immutable_geometry(monkeypatch):
    board = _board()
    cold = _metadata(board)
    memo = mg.ViewerGeometry(board.extracted)
    a = _metadata(board, memo)
    assert _snapshot(a) == _snapshot(cold)
    assert memo.pads and memo.hover and memo.holes
    a["pads"][0]["outline"].clear()
    a["pads"][0]["outline_by_layer"]["1"] = []
    a["pads"][0]["layer_ids"].append(88)
    a["pads"][0]["net"] = "edited"
    a["premerged_copper"][0]["polygons"][0]["exterior"][:] = 20
    a["premerged_copper"][0]["polygons"][0]["_tris_cache"] = object()
    a["all_copper"][0]["polygons"].clear()
    region = a["primitives"]["regions"][0]
    region["_prepared_shape"] = object()
    region["holes"].lengths[0] = 0
    xy = region["holes"].rows.coordinates
    assert not xy.flags.writeable
    xy.shape = (xy.size,)

    def unexpected(*a, **kw):
        pytest.fail("Repeated an unchanged pad or hover build")

    monkeypatch.setattr(loader, "_batch_pad_outer_shapes", unexpected)
    monkeypatch.setattr(loader, "_premerged_layers", unexpected)
    b = _metadata(loader.clone_loaded_for_edit(board), memo)
    assert _snapshot(b) == _snapshot(cold)
    assert b["pads"][0] is not a["pads"][0]
    assert b["premerged_copper"][0]["polygons"][0]["exterior"].flags.writeable
    via_pickle = pickle.loads(_snapshot(b))
    via_pickle["primitives"]["regions"][0]["holes"][0][0][0] += 1.0
    assert via_pickle["primitives"]["regions"][1]["holes"][0][0][0] == 1.0


def test_ordinary_api_and_small_empty_rings_remain_editable():
    board = _board()
    item = board.extracted.regions[0]
    changed = replace(item, holes=((), (Pt2D(2, 3),), *item.holes))
    board.extracted = replace(board.extracted, regions=(changed,))
    # Do not build geometry for the deliberately malformed fixture.
    memo = mg.ViewerGeometry(board.extracted)
    def call(compact):
        return loader.build_solve_metadata(
            board, viewer_geometry=memo, compact_primitives=compact)
    for data in (call(True), call(True), call(False)):
        holes = pickle.loads(_snapshot(data))["primitives"]["regions"][0]["holes"]
        assert holes[:2] == [[], [[2.0, 3.0]]]
    first = call(False)
    outlines = first["primitives"]["regions"][0]["holes"]
    assert isinstance(outlines, list)
    outlines[1][0][0] = 420
    assert call(False)["primitives"]["regions"][0]["holes"][1][0][0] == 2.0


def test_hover_key_includes_moved_positions_order_and_targets():
    board = _board()
    memo = mg.ViewerGeometry(board.extracted)
    moves = board.premerge_primitive_nets["pads"]
    first = loader.build_premerged_copper_records(board, memo)
    assert first[0]["net"] == "HS_SNS"
    for assignment in ({0: 1}, {1: 2}, {0: 2, 1: 1}, {1: 1, 0: 2}, {1: 1}):
        moves.clear()
        moves.update(assignment)
        assert _snapshot(loader.build_premerged_copper_records(board, memo)) == _snapshot(
            loader.build_premerged_copper_records(board))


def test_replacement_board_and_grid_cannot_reuse_stale_geometry(monkeypatch):
    board = _board()
    memo = mg.ViewerGeometry(board.extracted)
    old = _metadata(board, memo)
    clone = loader.clone_loaded_for_edit(board)
    pad, *other = board.extracted.pads
    clone.extracted = replace(
        board.extracted,
        nets=(RawNet("Rail"), RawNet("Renamed"), RawNet("GND")),
        pads=(replace(pad, center=Pt2D(20.0, 0.0)), *other),
    )
    changed = _metadata(clone, memo)
    assert changed["pads"][0]["outline"] != old["pads"][0]["outline"]
    assert changed["premerged_copper"][0]["net"] == "Renamed"
    assert _snapshot(changed) == _snapshot(_metadata(clone))
    for backend in ("shapely", "clipper"):
        monkeypatch.setenv("FYPA_FUSE_BACKEND", backend)
        monkeypatch.setattr(geometry, "_UNION_SNAP_GRID_MM", 0.00013)
        assert not memo.matches(board.extracted)
        assert _snapshot(_metadata(board, memo)) == _snapshot(_metadata(board))


@pytest.mark.parametrize("code, text", [(100, "Unhandled pad shape"),
                                         (geometry.PAD_SHAPE_CUSTOM, "Custom-shape pad")])
def test_unhandled_pad_warning_is_not_hidden(caplog, code, text):
    board = _board()
    bad = replace(board.extracted.pads[0], shape=code)
    board.extracted = replace(board.extracted, pads=(bad,))
    board.premerge_primitive_nets = {"pads": {0: 1}}
    memo = mg.ViewerGeometry(board.extracted)
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            caplog.clear()
            loader.build_solve_metadata(board, viewer_geometry=memo)
            assert any(text in r.message for r in caplog.records)
    assert memo.pads is None and memo.hover is None


def test_copper_order_and_double_to_float_conversion(monkeypatch):
    monkeypatch.setattr(mg, "_last_layout", None)
    monkeypatch.setattr(mg, "_BATCH", 7)
    dense = shapely.Point(5.02, -10.01).buffer(0.9987, quad_segs=256)
    hole = shapely.Polygon([(0,0),(1,0),(1,1),(0,1)],
                           [[(0.3,0.3),(0.7,0.3),(0.7,0.7),(0.3,0.7)]])
    pieces = shapely.MultiPolygon([hole, dense])
    layers = [geometry.GeometryLayer(i+1, f"L{i}", g, 1.1, False, 65535, i)
              for i, g in enumerate([dense, pieces, hole] * 68)]
    for seq in (layers, layers, layers[::-1]):
        actual = loader._build_all_copper_records(seq, str, remember=True)
        expected = loader._build_all_copper_records_reference(seq, str)
        assert _snapshot(actual) == _snapshot(expected)
        # All valid rings must remain adjacent views on one writable array.
        base = actual[0]["polygons"][0]["exterior"].base
        offset = 0
        for layer in actual:
            for polygon in layer["polygons"]:
                for ring in (polygon["exterior"], *polygon["holes"]):
                    assert ring.base is base and ring.flags.writeable
                    assert ring.ctypes.data == base.ctypes.data + offset
                    offset += ring.nbytes
        assert offset == base.nbytes
        actual[0]["polygons"][0]["exterior"][:] = np.nan
    shapes = np.fromiter((layer.shape for layer in layers), dtype=object)
    shapes[0:3] = [None, shapely.Polygon(), shapely.GeometryCollection([hole, dense])]
    points, ends, parts, owners = mg.copper_rings(shapes, remember=True)
    p, owner = shapely.get_parts(shapes, return_index=True)
    r, part = shapely.get_rings(p, return_index=True)
    assert points.tobytes() == shapely.get_coordinates(r).astype(np.float32).tobytes()
    assert ends == np.cumsum(shapely.get_num_coordinates(r)).tolist()
    assert parts == part.tolist() and owners == owner[part].tolist()



def test_hover_assignment_key_is_the_input_to_the_build(monkeypatch):
    board = _board()
    memo = mg.ViewerGeometry(board.extracted)
    moves = board.premerge_primitive_nets["pads"]
    original = dict(moves)
    baseline = loader.build_premerged_copper_records(board)
    build = loader._premerged_layers

    def change_original(project, assignments):
        moves.clear()
        moves[0] = 2
        return build(project, assignments)

    monkeypatch.setattr(loader, "_premerged_layers", change_original)
    first = loader.build_premerged_copper_records(board, memo)
    assert _snapshot(first) == _snapshot(baseline)
    moves.clear()
    moves.update(original)
    assert _snapshot(loader.build_premerged_copper_records(board, memo)) == _snapshot(baseline)


def test_plane_names_refresh_without_rebuilding_same_moved_pads(monkeypatch):
    stackup = (_layer(1, "Top"), _layer(2, "PWR", plane_net="HS_SNS"))
    board = _merged(_proj(stackup))
    memo = mg.ViewerGeometry(board.extracted)
    first = loader.build_premerged_copper_records(board, memo)
    assert first[0]["net"] == "HS_SNS"
    board.premerge_primitive_nets["planes"][2] = 2

    def unexpected(*a, **kw):
        pytest.fail("Plane labels do not affect the moved pad geometry")

    monkeypatch.setattr(loader, "_premerged_layers", unexpected)
    second = loader.build_premerged_copper_records(board, memo)
    assert second[0]["whole_layer"] and second[0]["net"] == "GND"
    assert second[0]["canonical"] == "+12V"
    assert _snapshot(second[1:]) == _snapshot(first[1:])


def test_budget_misses_preserve_unchanged_metadata(monkeypatch):
    board = _board()
    reference = _snapshot(_metadata(board))
    memo = mg.ViewerGeometry(board.extracted)
    for key in ("_PAD_BYTES", "_HOLE_BYTES", "_HOVER_BYTES"):
        monkeypatch.setattr(memo, key, 1)
    for _ in range(2):
        assert _snapshot(_metadata(board, memo)) == reference
        assert not memo.holes and memo.pads is None and memo.hover is None

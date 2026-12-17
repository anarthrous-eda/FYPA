"""Bit-level checks for batched assembly and viewer geometry."""
from __future__ import annotations

import gc
from dataclasses import replace

import numpy as np
import pytest
import shapely
from shapely import geometry as geom

from fypa import _clipper_fuse as fuse
from fypa import altium_geometry as geometry
from fypa.altium import _metadata_geometry as metadata_geometry
from fypa.altium import loader
from fypa.altium.annotations import AnnotationResult
from fypa.altium.extract import Pt2D, RawPad, RawRegionVertex, RawShapeBasedRegion, RawVia
from tests.test_multilayer_copper import _proj


def _pad(**values):
    pad = RawPad(
        center=Pt2D(15.27, -11.2), width_mm=0.75, height_mm=0.35,
        hole_mm=0.0, shape=1, rotation_deg=90.0, layer_id=1,
        net_index=0, designator="1", component_index=-1,
        is_through_hole=False, is_smt=True,
    )
    return replace(pad, **values)


def test_pad_shapes_match_scalar_wkb():
    pads = [
        _pad(shape=shape, rotation_deg=angle, height_mm=h, corner_radius_pct=pct)
        for shape in (1, 2, 3, 4)
        for angle in (0.0, 90.0, 180.0, 270.0, -35.74, 360.0)
        for h in (0, 0.35, 0.75, 1.5)
        for pct in (0, 25, 100, 110)
    ]
    custom = (Pt2D(0.0, 0.0), Pt2D(1.0, 0.0), Pt2D(1.0, 1.0))
    pads.append(_pad(shape=10, custom_outlines=((1, custom, ()),)))
    batch = geometry._batch_pad_outer_shapes(pads)
    expected = [geometry._pad_outer_shape(p) for p in pads]
    assert np.array_equal(shapely.to_wkb(batch), shapely.to_wkb(expected))
    assert geometry._batch_pad_outer_shapes([]) == []


def test_per_layer_variations_and_skipped_via_layers():
    pad = _pad(layer_id=74, is_through_hole=True, is_smt=False,
               layer_variations=((32, 2, 0.9, 0.5, 0),))
    via = RawVia(Pt2D(3.0, 2.0), 0.6, 0.3, 1, 32, 0, unconnected_layer_ids=(1,))
    board = _proj(pads=(pad,), vias=(via,))
    buckets = geometry._build_net_layer_buckets(board, [1, 32], include_vias=True)
    assert [p.wkb for p in buckets[1, 0]] == [geometry._pad_polygon(pad, 1).wkb]
    assert [p.wkb for p in buckets[32, 0]] == [
        geometry._pad_polygon(pad, 32).wkb, geometry._via_polygon(via).wkb,
    ]
    loaded = loader.LoadedProject(board, AnnotationResult())
    meta = loader.build_solve_metadata(loaded)
    assert meta["pads"][0]["outline_by_layer"] == {
        "32": shapely.get_coordinates(geometry._pad_outer_shape(pad, 32)).tolist()
    }


def test_viewer_records_are_independent_and_gc_state_is_restored(monkeypatch):
    board = _proj(pads=(_pad(),))
    loaded = loader.LoadedProject(board, AnnotationResult())
    layers = geometry.build_per_net_geometry_layers(board)
    first = loader.build_solve_metadata(loaded, per_net_layers=layers)
    first["pads"][0]["outline"].clear()
    first["all_copper"][0]["polygons"][0]["_tris_cache"] = object()
    second = loader.build_solve_metadata(loaded, per_net_layers=layers)
    assert second["pads"][0]["outline"]
    assert "_tris_cache" not in second["all_copper"][0]["polygons"][0]

    def fail(_pads):
        raise ValueError("bad pad data")

    monkeypatch.setattr(loader, "_batch_pad_outer_shapes", fail)
    originally_enabled = gc.isenabled()
    try:
        for enabled in (False, True):
            (gc.enable if enabled else gc.disable)()
            with pytest.raises(ValueError, match="bad pad data"):
                loader.build_solve_metadata(loaded)
            assert gc.isenabled() == enabled
    finally:
        (gc.enable if originally_enabled else gc.disable)()


@pytest.mark.skipif(not fuse.clipper_available(), reason="pyclipr not installed")
@pytest.mark.parametrize("grid", (None, 0.001))
def test_batched_clipper_matches_scalar_wkb(monkeypatch, grid):
    monkeypatch.setenv("FYPA_FUSE_BACKEND", "clipper")
    outer = geom.box(0, 0, 10, 10).difference(geom.box(1, 1, 9, 9))
    island = geom.box(2, 2, 8, 8).difference(geom.box(3, 3, 7, 7))
    nested = geom.MultiPolygon([outer, island, geom.box(4, 4, 6, 6)])
    shapes = [
        [geom.box(0, 0, 3, 3), geom.box(2, 0, 4, 5)],
        [nested],
        [None, geom.Polygon()],
        [],
        [geom.GeometryCollection([outer, geom.Point(0, 0)])],
        [geom.box(0, 0, 0.0002, 0.0002)],
        [geom.box(0, 0, 1, 1), geom.box(3, 2, 5, 5)],
    ]
    items = list(enumerate(shapes * 40))
    expected = [fuse.clipper_union_all(raw, grid) for _, raw in items]
    actual = fuse._clipper_batch(items, grid)
    assert np.array_equal(shapely.to_wkb(actual), shapely.to_wkb(expected))
    # Through-hole pieces can be shared across layers. Repeated inputs
    # still get independent output geometries.
    assert actual[0] is not actual[len(shapes)]
    pairs = fuse.fuse_buckets(items, grid)
    assert [k for k, _ in pairs] == list(range(len(items)))
    assert np.array_equal(shapely.to_wkb([s for _, s in pairs]), shapely.to_wkb(expected))


@pytest.mark.skipif(not fuse.clipper_available(), reason="pyclipr not installed")
def test_failed_clipper_batch_replays_individual_buckets(monkeypatch):
    monkeypatch.setenv("FYPA_FUSE_BACKEND", "clipper")
    calls = []

    def broken(items, grid):
        calls.append(len(items))
        raise RuntimeError("conversion failed")

    monkeypatch.setattr(fuse, "_clipper_batch", broken)
    items = [(i, [geom.box(i, 0, i + 1, 2)]) for i in range(130)]
    actual = fuse.fuse_buckets(items, None)
    assert calls == [130]
    assert [s.wkb for _, s in actual] == [
        fuse.clipper_union_all(pieces).wkb for _, pieces in items
    ]


def test_large_pours_preserve_ring_coordinates_and_source_order():
    shell = [(0, 0), (200, 0), (200, 100), (0, 100)]
    holes = [[(x, y), (x, y + 1), (x + 1, y + 1), (x + 1, y)]
             for x in range(1, 65, 2) for y in range(1, 35, 2)]
    region = RawShapeBasedRegion(
        outline=tuple(RawRegionVertex(Pt2D(x, y)) for x, y in shell),
        holes=tuple(tuple(Pt2D(x, y) for x, y in h) for h in holes),
        layer_id=1, net_index=0, kind=0, is_polygon_outline=False,
        is_keepout=False, is_board_cutout=False,
    )
    cases = [replace(region, holes=region.holes[:n]) for n in (512, 3, 544, 0)]
    actual = geometry._shape_based_polygons(cases)
    for got, src in zip(actual, cases):
        assert got.wkb == geom.Polygon(shell, holes[:len(src.holes)]).wkb


def test_stub_triangle_input_keeps_holes_and_open_rings():
    outer = geom.box(0, 0, 10, 10)
    hole = geom.box(1, 1, 4, 4)
    piece = outer.difference(hole)
    rec = loader._build_stub_record(piece, 1, "net")
    assert np.array_equal(rec["exterior"], shapely.get_coordinates(piece.exterior)[:-1])
    assert np.array_equal(rec["holes"][0], shapely.get_coordinates(piece.interiors[0])[:-1])
    xy = rec["triangles_xy"].reshape(-1, 3, 2)
    assert np.sum(shapely.area(shapely.polygons(xy))) == pytest.approx(piece.area)
    assert loader._build_stub_record(geom.Polygon(), 1, "net") is None
    assert loader._build_stub_record(geom.MultiPolygon([outer]), 1, "net") is None


def test_wrapping_unioned_copper_preserves_mixed_shape_order():
    board = _proj()
    square = geom.box(1, 0, 2, 5)
    multi = geom.MultiPolygon([square, geom.box(3, 1, 5, 3)])
    mixed = geom.GeometryCollection([square, geom.Point(0, 0)])
    shapes = {(1, 0): square, (1, 1): geom.Polygon(), (32, 1): multi,
              (32, 0): mixed, (32, 2): geom.Point(0, 0), (99, 0): square}
    layers = geometry._shapes_to_geometry_layers(board, shapes)
    assert [(x.layer_id, x.net_index) for x in layers] == [(1, 0), (32, 1), (32, 0)]
    assert [x.shape.wkb for x in layers] == [
        geometry._ensure_multipolygon(g).wkb for g in (square, multi, mixed)
    ]


def test_ring_layout_requires_live_identical_objects_in_order(monkeypatch):
    monkeypatch.setattr(metadata_geometry, "_last_layout", None)
    shapes = np.asarray([geom.box(i, 0, i + 1, 1) for i in range(128)], dtype=object)
    shapes[3] = shapes[3].difference(geom.box(3.2, 0.2, 3.8, 0.8))
    coords, ends, parts, layers = metadata_geometry.copper_rings(shapes, remember=True)
    plan = metadata_geometry._last_layout
    assert plan is not None
    assert len(ends) == 129 and parts == layers
    coords[:] = np.nan
    again, *_ = metadata_geometry.copper_rings(shapes, remember=True)
    assert metadata_geometry._last_layout is plan
    assert np.isfinite(again).all()
    # A prior weak reference can return None. It must not match a newly
    # missing geometry or hold on to an entire retired board.
    shapes[3] = None
    assert plan[0][3]() is None
    _, ends, _, layer_ids = metadata_geometry.copper_rings(shapes, remember=True)
    assert len(ends) == 127 and 3 not in layer_ids
    shapes[3] = geom.box(100, 100, 101, 101)
    coords, ends, *_ = metadata_geometry.copper_rings(shapes[::-1], remember=True)
    assert metadata_geometry._last_layout is not plan
    assert len(ends) == 128
    assert np.array_equal(coords, shapely.get_coordinates(shapes[::-1]).astype(np.float32))


def test_stub_templates_are_independent_and_follow_current_membership(monkeypatch):
    monkeypatch.setattr(metadata_geometry, "_last_stubs", {})
    piece = geom.box(0, 0, 4, 5).difference(geom.box(1, 1, 2, 2))
    calls = []

    def build(p, lid, name):
        calls.append((lid, name))
        return loader._build_stub_record(p, lid, name)

    groups = {(1, 3): [piece] * 16, (32, 4): [piece] * 16}
    first = metadata_geometry.stub_records(groups, str, build)
    assert calls == [(1, "3")]
    first[0]["exterior"][:] = np.nan
    first[0]["holes"][0][:] = np.nan
    first[0]["triangles_xy"][:] = np.nan
    replacement = geom.box(10, 0, 11, 1)
    groups = {(2, 7): [piece] * 31 + [replacement]}
    new = metadata_geometry.stub_records(groups, lambda i: f"N{i}", build)
    assert calls == [(1, "3"), (2, "N7")]
    assert all(r["net"] == "N7" and r["layer_id"] == 2 for r in new)
    for record in [first[1], new[0]]:
        assert np.isfinite(record["exterior"]).all()
        assert np.isfinite(record["holes"][0]).all()
        assert np.isfinite(record["triangles_xy"]).all()
    assert np.min(new[-1]["exterior"][:, 0]) == 10


def test_cancel_does_not_publish_partial_stub_cache(monkeypatch):
    monkeypatch.setattr(metadata_geometry, "_last_stubs", {})
    groups = {(1, 1): [geom.box(i, 0, i + 1, 1) for i in range(32)]}
    metadata_geometry.stub_records(groups, str, loader._build_stub_record)
    previous = metadata_geometry._last_stubs

    def abort(*_):
        raise InterruptedError("cancel")

    groups[1, 1][-1] = geom.box(-1, 0, 0, 1)
    with pytest.raises(InterruptedError, match="cancel"):
        metadata_geometry.stub_records(groups, str, abort)
    assert metadata_geometry._last_stubs is previous
    # A tiny memory budget bypasses the cache and still produces all records.
    monkeypatch.setattr(metadata_geometry, "_MAX_BYTES", 1)
    assert len(metadata_geometry.stub_records(groups, str, loader._build_stub_record)) == 32
    assert metadata_geometry._last_stubs is previous


def test_batched_winding_keeps_scalar_path_for_slivers(monkeypatch):
    polygons = []
    for i in range(130):
        x = (i % 13) * 2.0
        y = (i // 13) * 2.0
        p = shapely.box(x, y, x + 1, y + 1)
        if i % 2:
            hole = shapely.box(x + 0.1, y + 0.1, x + 0.4, y + 0.4)
            p = p.difference(hole)
        polygons.append(shapely.reverse(p) if i % 3 else p)
    polygons.extend([shapely.box(30, 30, 30 + 1e-9, 30 + 1e-9),
                     shapely.Polygon([(35, 35), (35, 36), (35, 37)])])
    expected = [ring for poly in polygons for ring in fuse._rings_of(poly)]
    original = fuse._signed_area
    calls = []

    def scalar(ring):
        calls.append(ring)
        return original(ring)

    monkeypatch.setattr(fuse, "_signed_area", scalar)
    actual, ends = fuse._batch_paths([(0, polygons)])
    assert len(calls) == 2
    assert ends == [len(expected)]
    assert [r.tobytes() for r in actual] == [r.tobytes() for r in expected]


@pytest.mark.parametrize("extent", [1e-120, 1.0, 1000.0, 1e120])
def test_winding_reductions_agree_for_varied_scales(extent):
    rng = np.random.default_rng(15422)
    rings = []
    for n in range(4, 160):
        origin = rng.normal(size=2) * extent
        xy = origin + extent * 10 ** rng.uniform(-14, 0) * rng.normal(size=(n, 2))
        xy[-1] = xy[0]
        rings.append(xy)
    lengths = np.array(list(map(len, rings)))
    estimates = fuse._batch_winding(np.concatenate(rings), lengths, lengths.cumsum())
    for ring, estimate in zip(rings, estimates):
        if estimate:
            assert np.sign(estimate) == np.sign(fuse._signed_area(ring))
    assert any(estimates) == (extent in (1.0, 1000.0))


def test_winding_requires_double_precision_coordinates():
    lengths = np.full(64, 4)
    xy = np.tile(np.array([[0, 0], [1, 0], [0, 1], [0, 0]], dtype=np.float32), (64, 1))
    assert not any(fuse._batch_winding(xy, lengths, lengths.cumsum()))


@pytest.mark.skipif(not fuse.clipper_available(), reason="pyclipr not installed")
def test_native_fallback_keeps_pyclipr_result_and_chunk_order(monkeypatch):
    from pdnsolver import solver

    monkeypatch.setenv("FYPA_FUSE_BACKEND", "clipper")
    calls = []

    def unsupported(xy, turns, ends, owners, scale):
        calls.append((len(turns), len(ends), len(owners), scale))
        return NotImplemented

    monkeypatch.setattr(fuse, "_native_fuse", unsupported)
    monkeypatch.setattr(fuse.os, "cpu_count", lambda: 8)
    monkeypatch.setattr(solver, "_available_memory", lambda: 8 << 30)
    small = geom.box(-0.0035, -1, 1, 8)
    large = geom.box(-0.5, -1, 2, 8)
    items = [(i, [small if i % 2 else large] * 16) for i in range(520)]
    actual = fuse.fuse_buckets(items, 0.001)
    expected = [fuse.clipper_union_all([x], 0.001).wkb for x in (large, small)]
    assert [key for key, _ in actual] == list(range(len(items)))
    assert [g.wkb for _, g in actual] == expected * 260
    assert sorted(calls) == [(32, 2, 8, 1000), (32, 2, 256, 1000), (32, 2, 256, 1000)]

    # Thread creation can fail under memory pressure. Rerun serially.
    def unavailable(*args, **kwargs):
        raise RuntimeError("worker unavailable")

    monkeypatch.setattr(fuse, "ThreadPoolExecutor", unavailable)
    assert [g.wkb for _, g in fuse.fuse_buckets(items, 0.001)] == expected * 260

    def forbidden(*args, **kwargs):
        pytest.fail("no pool while memory is low")

    monkeypatch.setattr(fuse, "ThreadPoolExecutor", forbidden)
    monkeypatch.setattr(solver, "_available_memory", lambda: 0)
    assert [g.wkb for _, g in fuse.fuse_buckets(items, 0.001)] == expected * 260


@pytest.mark.skipif(fuse._native_fuse is None, reason="optional Clipper2 extension unavailable")
def test_native_fuse_checks_arrays_before_indexing():
    native = fuse._native_fuse
    points = np.array([[0., 0.], [1., 0.], [1., 1.], [0., 1.], [0., 0.]])
    ends = np.array([1], dtype=np.intp)
    turns = np.array([5], dtype=np.intp)
    owners = np.array([0], dtype=np.intp)
    raw = native(points, -turns, ends, owners, 1000)
    assert raw is not None and raw is not NotImplemented
    assert fuse._polygons(1, raw)[0].area == 1.0
    assert native(points, turns, ends, owners[:0], 1000) is None
    assert native(points[:0], turns[:0], ends - 1, owners, 1000) is None
    for xy in (points[:, 0], points[:, :1], points[::-1], points.astype("f"),
               points.astype(points.dtype.newbyteorder()), points * np.nan, points * 1e15):
        assert native(xy, turns, ends, owners, 1000) is NotImplemented
    for incorrect in (turns - 1, turns + 1, turns * 0, turns.astype("f"),
                      turns.astype(turns.dtype.newbyteorder()), turns.reshape(1, 1),
                      np.array([np.iinfo(np.intp).min], dtype=np.intp)):
        assert native(points, incorrect, ends, owners, 1000) is NotImplemented
    for illegal_stop in (-ends, ends * 2, np.array([1, 0], dtype=np.intp)):
        assert native(points, turns, illegal_stop, owners, 1000) is NotImplemented
    for incorrect in (owners - 1, owners + 1, owners.astype(bool)):
        assert native(points, turns, ends, incorrect, 1000) is NotImplemented
    for scale in (0., np.nan, np.inf, 1e12):
        assert native(points, turns, ends, owners, scale) is NotImplemented


@pytest.mark.skipif(fuse._native_fuse is None, reason="optional Clipper2 extension unavailable")
@pytest.mark.parametrize("grid", (0.001, None, 0.003))
def test_native_fuse_wkb_on_intersections_islands_and_ties(monkeypatch, grid):
    def checked(*args):
        result = native(*args)
        assert result is not NotImplemented
        return result

    native = fuse._native_fuse
    monkeypatch.setattr(fuse, "_native_fuse", checked)
    outer = geom.box(-5, -5, 5, 5).difference(geom.box(-4, -4, 4, 4))
    middle = geom.box(-3, -3, 3, 3).difference(geom.box(-2, -2, 2, 2))
    center = geom.Polygon([(0, 0), (0.5, 0.25), (0.5, 0.25), (0.5, 0.75)])
    islands = geom.MultiPolygon([outer, middle, center])
    boxes = [geom.box(i * 0.0155, -0.0015, i * 0.0155 + 0.0035, 0.25) for i in range(96)]
    shapes = [[], [islands], [islands, geom.box(-0.5, -0.5, 6, 0.5)],
              boxes, [None, geom.Polygon()], [shapely.reverse(islands)]]
    items = list(enumerate(shapes * 2))
    native_result = fuse._clipper_batch(items, grid)
    monkeypatch.setattr(fuse, "_native_fuse", None)
    reference = fuse._clipper_batch(items, grid)
    assert np.array_equal(shapely.to_wkb(native_result), shapely.to_wkb(reference))

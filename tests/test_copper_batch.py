"""Ordered, area-preserving solid copper fills, including troublesome outlines."""
from __future__ import annotations

import numpy as np
import pytest
import shapely
import triangle

from fypa.viewer import copper_tris as ct


def _closed(points, dtype=np.float64):
    arr = np.asarray(points, dtype=dtype)
    return np.concatenate((arr, arr[:1]))


def _family(i):
    """Concave shell and up to three holes, some with exterior centroids."""
    shell = [(0, 0), (18, 0), (18, 16), (13, 16), (13, 12), (10, 12), (10, 16), (0, 16)]
    holes = [
        [(2, 2), (8, 2), (8, 9), (6, 9), (6, 4), (4, 4), (4, 9), (2, 9)],
        [(10, 2), (14, 2), (14, 6), (10, 6)],
        [(14, 9), (16, 9), (16, 11), (14, 11)],
    ][:i % 4]
    if i % 5:
        holes.reverse()

    def ring(points, n):
        typ = np.float32 if (i + n) % 2 else np.float64
        shifted = np.roll(points, (i + n) % len(points), axis=0)
        arr = _closed(shifted, typ)
        arr[:, 0] += 32 * i
        if (i + n) % 3:
            arr = np.asfortranarray(arr)
        if (i + n) % 4 < 2:
            arr = arr[::-1]
        arr.flags.writeable = False
        return arr

    return ring(shell, 0), [ring(h, n + 1) for n, h in enumerate(holes)]


def _surface(xy, poly):
    """Every triangle must land on copper, with the correct combined area and centroid."""
    assert xy.dtype == np.float32 and xy.shape[1:] == (2,) and len(xy) % 3 == 0
    assert np.isfinite(xy).all()
    # The GPU receives float32 vertices, so test coverage at that precision.
    expected = shapely.transform(poly, lambda p: p.astype(np.float32).astype(np.float64))
    assert expected.is_valid
    corners = xy.astype(np.float64).reshape(-1, 3, 2)
    faces = shapely.polygons(corners)
    centres = corners.mean(axis=1)
    areas = shapely.area(faces)
    assert len(faces) and np.all(areas > 0)
    assert np.all(shapely.contains(expected, shapely.points(centres)))
    assert np.isclose(areas.sum(), expected.area, atol=1e-13, rtol=1e-13)
    np.testing.assert_allclose(
        np.average(centres, axis=0, weights=areas), expected.centroid.coords[0],
        atol=1e-11, rtol=1e-12)
    assert shapely.union_all(faces).symmetric_difference(expected).area == 0


def test_ordered_loops_representative_points_and_triangle_centroids():
    rings = [_family(i) for i in range(32)]
    prep = ct._prepare_solids(rings)
    assert list(prep) == list(range(len(rings)))
    expected = []
    outside = 0
    for i, (ext, holes) in enumerate(rings):
        poly, vertices, edges, markers = prep[i]
        assert poly.wkb == shapely.Polygon(ext, holes).wkb
        assert poly.is_valid and poly.boundary.is_simple
        coords = np.concatenate([r[:-1] for r in (ext, *holes)], dtype=np.float64)
        assert vertices.dtype == np.float64 and vertices.tobytes() == coords.tobytes()
        start, pairs = 0, []
        for ring in (ext, *holes):
            n = len(ring) - 1
            pairs.extend((start + j, start + (j + 1) % n) for j in range(n))
            start += n
        assert edges.dtype == np.int32 and edges.tobytes() == np.asarray(pairs, np.int32).tobytes()
        assert markers.shape == (len(holes), 2)
        for marker, hole in zip(markers, holes, strict=True):
            region = shapely.Polygon(hole)
            outside += int(not region.contains(region.centroid))
            assert region.contains(shapely.Point(marker))
            assert not poly.covers(shapely.Point(marker))
            assert tuple(marker) == region.representative_point().coords[0]
        expected.append(ct.triangulate_rings(ext, holes))
    assert outside > 0
    xy, counts = ct.build_chunk(ct.SOLID, rings)
    assert counts.tolist() == list(map(len, expected))
    assert xy.tobytes() == np.concatenate(expected).tobytes()
    for i, part in enumerate(np.split(xy, counts.cumsum()[:-1])):
        _surface(part, prep[i][0])


def _intercept(monkeypatch):
    """Decline every native call, recording the input for safety assertions."""
    calls = []

    def capture(data, opts):
        calls.append((opts, data))
        return {}

    monkeypatch.setattr(triangle, "triangulate", capture)
    return calls


def _box():
    return _closed([(0, 0), (12, 0), (12, 10), (0, 10)])


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("dtype", [np.float32, np.float64])
def test_welding_across_a_hole_must_not_cross_a_constraint(monkeypatch, reverse, dtype):
    # GEOS retains the short diagonal edge because dropping it would cut
    # through the hole. Its component-wise length is under the weld limit.
    ext = _closed([(2, 2), (6, 6), (6.00009, 5.99991), (3, 1)], dtype)
    if reverse:
        # Move the short edge to the end so it crosses the closure instead.
        ext = _closed(np.roll(ext[:-1][::-1], -2, axis=0))
    hole = _closed([(4.5000225, 3.4999775), (4.2, 3.6), (4.3, 3.8)], dtype)
    poly = shapely.Polygon(ext, [hole]).simplify(1e-4, preserve_topology=True)
    assert poly.is_valid and poly.boundary.is_simple and len(poly.exterior.coords) == 5
    calls = _intercept(monkeypatch)
    xy = ct.triangulate_rings(ext, [hole])
    assert not calls
    _surface(xy, poly)


@pytest.mark.parametrize("points", [
    [(4, 4), (4.00005, 4), (4, 4.00005)],
    [(4, 4), (4.00005, 4), (4.00005, 6), (4, 6)],
    [(4, 4), (4.00005, 4), (6, 6)],
])
def test_no_hole_marker_without_an_enclosing_ring(monkeypatch, points):
    ext, h = _box(), _closed(points, np.float32)
    poly = shapely.Polygon(ext, [h]).simplify(1e-4, preserve_topology=True)
    assert poly.is_valid and len(poly.interiors) == 1
    calls = _intercept(monkeypatch)
    xy = ct.triangulate_rings(ext, [h])
    assert not calls
    _surface(xy, poly)


@pytest.mark.parametrize("holes", [
    [[(5, 0), (6, 1), (5, 2), (4, 1)]],
    [[(0, 0), (1, 2), (2, 1)]],
    [[(2, 2), (2, 4), (4, 4), (4, 2)], [(4, 3), (5, 4), (6, 3), (5, 2)]],
])
def test_point_touches_cannot_bypass_the_scalar_guard(monkeypatch, holes):
    ext, hs = _box(), [_closed(h) for h in holes]
    poly = shapely.Polygon(ext, hs)
    assert poly.is_valid and not poly.boundary.is_simple
    pairs = [(ext, hs), (ext[::-1], [h[::-1] for h in hs])] * 4
    calls = _intercept(monkeypatch)
    xy, counts = ct.build_chunk(ct.SOLID, pairs)
    assert not calls
    assert not ct._prepare_solids(pairs)
    for part in np.split(xy, counts.cumsum()[:-1]):
        _surface(part, poly)


def test_repairs_split_only_the_damaged_shapes_without_reordering(monkeypatch):
    box = _box()
    large = _closed([(3, 3), (7, 3), (7, 7), (3, 7)])
    inner = _closed([(4, 4), (6, 4), (6, 6), (4, 6)])
    split = _closed([(0, 0), (2, 2), (0, 4), (4, 4), (2, 2), (4, 0)])
    assert shapely.Polygon(split).buffer(0).geom_type == "MultiPolygon"
    pairs = [
        (split, []), _family(1), (box, [large, inner]), _family(3),
        (box, [large, inner + 2]), _family(5), (box, [large + 20]), _family(7),
        (_closed([(0, 0), (1, 0), (2, 0)]), []),
    ]
    assert set(ct._prepare_solids(pairs)) == {1, 3, 5, 7}
    calls = _intercept(monkeypatch)
    xy, counts = ct.build_chunk(ct.SOLID, pairs)
    assert counts[-1] == 0
    assert len(calls) == len(pairs)  # Two pieces for the split, none for the degenerate ring.
    assert all(opts == "pQ" for opts, _ in calls)
    parts = np.split(xy, counts.cumsum()[:-1])
    for (ext, holes), part in zip(pairs[:-1], parts[:-1], strict=True):
        poly = shapely.Polygon(ext, holes)
        if not poly.is_valid:
            poly = poly.buffer(0)
        _surface(part, poly.simplify(1e-4, preserve_topology=True))


def test_mixed_open_empty_and_list_inputs_do_not_shift_counts(monkeypatch):
    box = _box()
    rows = [
        (None, []), (box.tolist(), []), (box[:-1], []),
        (np.empty((0, 2), dtype=np.float32), []), (box, None), (box[:2], []),
        (box[::-1], ()), (box.astype(np.int32), []), (box[::2], []),
    ]
    calls = _intercept(monkeypatch)
    assert not ct._prepare_solids(rows)
    xy, counts = ct.build_chunk(ct.SOLID, rows)
    assert counts.tolist() == [0, 6, 6, 0, 6, 0, 6, 6, 0]
    assert len(calls) == 5
    for part in np.split(xy, counts.cumsum()[:-1]):
        if len(part):
            _surface(part, shapely.Polygon(box))


def test_epsilon_boundary_is_inclusive_and_signed_zero_stays_in_order(monkeypatch):
    eps = 1e-4
    deltas = [np.nextafter(eps, 0), eps, np.nextafter(eps, np.inf)]
    signs = _box()
    signs[0], signs[-1] = (-0.0, 0.0), (0.0, -0.0)
    pairs = [(signs, [])]
    pairs.extend(
        (_closed([(-4, -4), (0, 0), (d, -d), (-3, -5)]), []) for d in deltas)
    pairs += [(e[::-1], h) for e, h in pairs]
    prepared = ct._prepare_solids(pairs)
    assert set(prepared) == {0, 3, 4, 7}
    for i in (0, 4):
        assert prepared[i][0].wkb == shapely.Polygon(pairs[i][0]).wkb
        assert prepared[i][1].tobytes() == pairs[i][0][:-1].tobytes()
    calls = _intercept(monkeypatch)
    xy, counts = ct.build_chunk(ct.SOLID, pairs)
    assert len(calls) == 4
    for (ext, _), part in zip(pairs, np.split(xy, counts.cumsum()[:-1]), strict=True):
        _surface(part, shapely.Polygon(ext))


@pytest.mark.parametrize("bad", ("missing", "nonfinite"))
def test_missing_or_nonfinite_hole_marker_keeps_the_cutout(monkeypatch, bad):
    hole = _closed([(4, 4), (8, 4), (8, 8), (4, 8)])
    poly = shapely.Polygon(_box(), [hole])
    calls = _intercept(monkeypatch)

    def damaged(_):
        if bad == "missing":
            raise ValueError("No interior point")
        return shapely.Point(np.nan, 5.0)

    monkeypatch.setattr(shapely.Polygon, "representative_point", damaged)
    xy = ct.triangulate_rings(_box(), [hole])
    assert not calls
    _surface(xy, poly)


@pytest.mark.parametrize("coords", (
    [(0, 0), (1, 0), (2, 0), (0, 0)],
    [(0, 0), (1, 0), (1, 1), (1, 0), (0, 0)],
    [(0, 0), (1, 0), (2, 0), (3, 0), (2, 0), (1, 0), (0, 0)],
))
def test_empty_repair_never_reaches_triangle(coords, monkeypatch):
    calls = []
    monkeypatch.setattr(triangle, "triangulate", lambda *a: calls.append(a))
    xy = ct.triangulate_rings(np.array(coords, dtype=np.float32), [])
    assert not calls
    assert xy.shape == (0, 2) and xy.dtype == np.float32


def test_preserve_a_valid_repair_if_simplification_fails(monkeypatch):
    shell = [(0, 0), (2, 2), (0, 2), (2, 0), (0, 0)]
    calls = []
    monkeypatch.setattr(triangle, "triangulate", lambda *a: calls.append(a))

    def fail(*args, **kwargs):
        raise ValueError("cannot repair")

    monkeypatch.setattr(shapely.Polygon, "simplify", fail)
    ct.triangulate_rings(shell, [])
    assert len(calls) == 1  # buffer(0) recovered a valid triangle
    calls.clear()
    monkeypatch.setattr(shapely.Polygon, "buffer", fail)
    assert ct.triangulate_rings(shell, []).shape == (0, 2)
    assert not calls


def _scalar(kind, rings):
    parts = [ct.build_polygon(kind, ext, holes) for ext, holes in rings]
    return np.concatenate(parts), np.array([len(x) for x in parts], dtype=np.int64)


def _compare(kind, rings):
    xy, counts = _scalar(kind, rings)
    actual, lengths = ct.build_chunk(kind, rings)
    assert actual.shape == xy.shape and actual.flags.c_contiguous
    assert actual.dtype == xy.dtype == np.float32
    assert actual.tobytes() == xy.tobytes()
    assert lengths.dtype == counts.dtype == np.int64
    assert lengths.tobytes() == counts.tobytes()


def test_mixed_repairs_and_holes_deliver_identical_triangle_inputs(monkeypatch):
    rings = [_family(i) for i in range(12)]
    # The middle two rings need repair and must take the scalar path.
    cross = np.array([(0, 0), (1, 1), (0, 1), (1, 0), (0, 0)], dtype=np.float32)
    rings[3] = (cross, [])
    rings[7] = (rings[7][0], [rings[9][1][0]])
    fast = ct._prepare_solids(rings)
    assert set(fast) == set(range(len(rings))) - {3, 7}
    calls = []

    def capture(data, options):
        calls.append((options, {
            k: np.asarray(v, np.int32 if k == "segments" else np.float64).tobytes()
            for k, v in data.items()}))
        return {"vertices": data["vertices"], "triangles": [[0, 1, 2]]}

    monkeypatch.setattr(triangle, "triangulate", capture)
    _scalar(ct.SOLID, rings)
    ref, calls = calls, []
    ct.build_chunk(ct.SOLID, rings)
    assert calls == ref and len(calls) == len(rings)


@pytest.mark.parametrize("value", (np.nan, np.inf, -np.inf))
def test_invalid_coordinates_never_get_a_prepared_triangle_input(value):
    rings = [_family(i) for i in range(12)]
    shell, holes = rings[1]
    damaged = shell.copy()
    damaged[2, 0] = value
    rings[1] = (damaged, holes)
    assert not ct._prepare_solids(rings)
    with np.errstate(invalid="ignore"):
        assert not ct.triangulate_rings(damaged, holes).size


def test_vector_error_and_unsupported_shapes_revert_to_scalar(monkeypatch):
    rings = [_family(i) for i in range(12)]
    rings[3] = (rings[3][0].tolist(), [])
    assert not ct._prepare_solids(rings)
    _compare(ct.SOLID, rings)

    def broken(_):
        raise RuntimeError("GEOS declined a batch")

    monkeypatch.setattr(ct, "_prepare_solids", broken)
    _compare(ct.SOLID, [_family(i) for i in range(12)])
    _compare(ct.WIRE, [_family(i) for i in range(12)])


def test_geos_fallback_when_triangle_declines_a_polygon(monkeypatch):
    monkeypatch.setattr(triangle, "triangulate", lambda *a: {})
    _compare(ct.SOLID, [_family(i) for i in range(12)])



def test_isolated_holes_preserve_order_after_simplification(monkeypatch):
    monkeypatch.setattr(ct, "_MANY_HOLES", 2)
    # Enough blocks to span more than one tree query. A nearly collinear
    # point is removed from the small ring, including in reversed loops.
    shell = _closed([(0, 0), (120, 0), (120, 100), (0, 100)])
    cut = _closed([(1, 1), (3, 1.00001), (5, 1), (5, 4), (1, 4)])
    holes = [cut[::(-1 if i % 2 else 1)] + (10 * (i % 10), 10 * (i // 10))
             for i in range(70)]
    rings = [(shell, holes)]
    expected = shapely.Polygon(shell, holes).simplify(1e-4, preserve_topology=True)
    assert len(expected.interiors[0].coords) < len(cut)
    assert ct._prepare_solids(rings)[0][0].wkb == expected.wkb
    _compare(ct.SOLID, rings)
    monkeypatch.setattr(ct, "_MAX_BATCH_COORDS", 128)
    assert not ct._prepare_solids(rings)
    _compare(ct.SOLID, rings)


@pytest.mark.parametrize("gap,clear", [(0, False), (.0005, False), (.005, True)])
def test_ring_clearance_includes_closing_edge_and_last_block(gap, clear):
    # The point nearest the hole is in the middle of the shell's last edge.
    shell = _closed([(0, 0), *[(i, 0) for i in range(1, 9)], (8, 5), (0, 5)])
    hole = _closed([(gap, 2), (1, 2), (1, 3), (gap, 3)])
    xy = np.concatenate((shell, hole))
    offsets = np.array([0, len(shell), len(xy)])
    assert ct._separate_rings(xy, offsets) == clear

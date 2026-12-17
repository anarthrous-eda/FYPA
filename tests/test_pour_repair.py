"""The sparse repair must reproduce GEOS linework or fall back to it."""
from __future__ import annotations

import numpy as np
import pytest
import shapely

from fypa import _clipper_fuse as fuse
from fypa import _pour_repair as repair
from fypa import altium_geometry as geometry
from fypa.altium.extract import Pt2D, RawRegionVertex, RawShapeBasedRegion


def _square(x, y, width=1):
    return [(x, y), (x + width, y), (x + width, y + width), (x, y + width)]


def _pour(*extra, side=4, shell=None, seed=214):
    rng = np.random.default_rng(seed)
    holes = [_square(10 + x, 10 + y, 0.4)
             for x in range(side) for y in range(side)]
    holes.extend(extra)
    holes.append([(1, 1), (2, 2), (2, 1), (1, 2)])  # Self-crossing ring.
    rng.shuffle(holes)
    rings = [np.roll(h[::(-1 if rng.integers(2) else 1)],
                     int(rng.integers(len(h))), axis=0) for h in holes]
    return shapely.Polygon(_square(0, 0, 50) if shell is None else shell, rings)


def test_large_enclosing_ring_and_damaged_hole_keep_exact_geos_wkb(monkeypatch):
    angle = np.arange(8192) * (np.pi / 4096)
    shell = 25 + 45 * np.column_stack((np.cos(angle), np.sin(angle)))
    poly = _pour(side=32, shell=shell)
    original = shapely.make_valid
    expected = original(poly)
    calls = []

    def spy(core):
        calls.append(len(core.interiors))
        return original(core)

    monkeypatch.setattr(shapely, "make_valid", spy)
    region = RawShapeBasedRegion(
        outline=tuple(RawRegionVertex(Pt2D(x, y)) for x, y in shell),
        holes=tuple(tuple(Pt2D(x, y) for x, y in h.coords[:-1]) for h in poly.interiors),
        layer_id=1, net_index=0, kind=0, is_polygon_outline=False,
        is_keepout=False, is_board_cutout=False,
    )
    actual = geometry._shape_based_region_polygon(region)
    assert len(calls) == 1 and 0 < calls[0] < 10
    assert actual.wkb == expected.wkb
    assert actual.is_valid


@pytest.mark.parametrize("grid", [1e-3, 1e-4])
@pytest.mark.parametrize("factor", [0.99999, 1.00001])
def test_gaps_either_side_of_snap_grid_match_before_and_after_union(grid, factor):
    for seed in range(4):
        poly = _pour(_square(4, 4), _square(5 + grid * factor, 4), seed=seed)
        expected = shapely.make_valid(poly)
        actual = repair._repair(poly)
        assert actual is not None and actual.wkb == expected.wkb
        other = shapely.box(4.5, 4.5, 5.5, 6)
        for spacing in (grid, None):
            assert (fuse.fuse([actual, other], spacing).wkb
                    == fuse.fuse([expected, other], spacing).wkb)


@pytest.mark.parametrize("holes", [
    [_square(4, 4), _square(5, 4)],                # Shared edge.
    [_square(4, 4), _square(5, 5)],                # Shared point.
    [_square(4, 4), _square(4, 4)[::-1]],          # Coincident.
    [_square(4, 4, 3), _square(5, 5)],             # Nested.
    [_square(4, 4), _square(5 - 1e-10, 4)],        # Tiny overlap.
    [_square(0, 4)],                               # Shell contact.
    [_square(2, 1)],                               # Damaged-ring contact.
    [_square(-3, 4)],                              # Outside shell.
    [[(4, 4), (5, 4), (5, 4), (5, 5), (4, 5)]],  # Repeated point.
])
def test_non_independent_holes_request_the_full_repair(holes):
    assert repair._repair(_pour(*holes)) is None


@pytest.mark.parametrize("change", [
    "exception", "different shell", "reversed", "rotated", "reordered", "multipart", "lost ring",
])
def test_uncertain_repair_retries_the_unmodified_original(monkeypatch, change):
    poly = _pour(side=32)
    original = shapely.make_valid
    expected = original(poly)
    calls = []

    def changed(core):
        calls.append(core is poly)
        if core is poly:
            return original(poly)
        if change == "exception":
            raise shapely.errors.GEOSException("reduced input rejected")
        result = original(core)
        if change == "multipart":
            return shapely.MultiPolygon([result, shapely.box(60, 60, 61, 61)])
        if change == "reversed":
            return shapely.reverse(result)
        rings = shapely.get_rings(result)
        if change == "different shell":
            rings[0] = shapely.box(-1, -1, 51, 51).exterior
        elif change == "lost ring":
            rings = rings[:-1]
        elif change == "reordered":
            rings[1:] = rings[:0:-1]
        else:
            for i in range(1, len(rings)):
                xy = shapely.get_coordinates(rings[i])[:-1]
                rings[i] = shapely.linearrings(np.roll(xy, 1, axis=0))
        return shapely.polygons(rings[0], holes=rings[1:])

    monkeypatch.setattr(shapely, "make_valid", changed)
    actual = repair.repair_pour(poly)
    assert calls == [False, True]
    assert actual.wkb == expected.wkb


def test_non_default_coordinate_models_bypass_repair(monkeypatch):
    poly = _pour(side=32)
    z = shapely.force_3d(poly)
    inputs = [_pour(), z, shapely.set_srid(poly, 3857),
              shapely.set_precision(poly, 0.0001, mode="pointwise")]
    if shapely.geos_version >= (3, 12, 0):
        inputs.append(shapely.from_wkt(
            shapely.to_wkt(z).replace("POLYGON Z", "POLYGON M")))
    calls = []
    monkeypatch.setattr(repair, "_repair", calls.append)
    monkeypatch.setattr(shapely, "make_valid", lambda p: p)
    for item in inputs:
        assert repair.repair_pour(item) is item
    assert calls == []


def test_repaired_shell_preserves_polygon_and_drops_collapsed_lines():
    shell = [(0, 0), (50, 0), (50, 50), (25, 50), (25, 51), (25, 50), (0, 50)]
    holes = [_square(3 + x, 3 + y, 0.3) for x in range(5) for y in range(4)]
    poly = shapely.Polygon(shell, holes)
    expected = geometry._keep_polygonal(shapely.make_valid(poly))
    actual = repair._repair(poly)
    assert actual is not None and actual.wkb == expected.wkb


def test_repair_checks_start_vertex_for_both_directions(monkeypatch):
    # The only clockwise input lies deep inside a run of CCW clearances.
    holes = [_square(10 + x, 10 + y, 0.4)
             for x in range(32) for y in range(32)]
    holes[500].reverse()
    target = shapely.Polygon(holes[500]).bounds
    holes.append([(1, 1), (2, 2), (2, 1), (1, 2)])
    poly = shapely.Polygon(_square(0, 0, 50), holes)
    original = shapely.make_valid
    expected = original(poly)
    changed = []

    def shifted_start(core):
        if core is poly:
            return original(poly)
        rings = shapely.get_rings(original(core))
        for i, ring in enumerate(rings):
            if ring.bounds == target:
                changed.append(i)
                xy = shapely.get_coordinates(ring)[:-1]
                rings[i] = shapely.linearrings(np.roll(xy, 1, axis=0))
        return shapely.polygons(rings[0], holes=rings[1:])

    monkeypatch.setattr(shapely, "make_valid", shifted_start)
    assert repair.repair_pour(poly).wkb == expected.wkb
    assert len(changed) == 1

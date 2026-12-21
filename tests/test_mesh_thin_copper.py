"""Thin copper beside a sharp inside corner is meshed finely enough.

One triangle size per copper piece left the 0.2 mm tracks of a hatched pour
one triangle wide, and the pour read 12 % low in resistance: a mesh that
coarse cannot bend the current round the inside corners where tracks cross.
``pdnsolver.mesh._refine_thin_copper`` re-meshes such copper
``width_refinement_factor`` triangles wide, and leaves every other mesh
exactly as it was.

The hatch reference is FEMM 4.2 (an independent finite-element program):
the 13 x 8 square hatch below, solved edge to edge at 0.02 mm elements,
is 5.25845 squares (5.25271 at 0.04 mm). The other two patterns have no
independent reference; theirs is this solver on a 0.02 mm mesh, so those
tests say the default mesh has converged, not that the method is right.
"""
from __future__ import annotations

import dataclasses
import logging

import numpy as np
import pytest
import shapely
from shapely.geometry import MultiPolygon, Point, Polygon, box

from pdnsolver import mesh as M
from pdnsolver import problem as P
from pdnsolver import solver as S

SIGMA_S_PER_MM = 5.95e4
THICKNESS_MM = 0.035
_CU = SIGMA_S_PER_MM * THICKNESS_MM
RS = 1.0 / _CU

TRACK, PITCH, NX, NY, END = 0.2, 0.6, 13, 8, 2.0
LENGTH, WIDTH = END + NX * PITCH + END, NY * PITCH
PAD = 0.5
FEMM_HATCH_SQUARES = 5.258450887609835       # edge to edge
OWN_FINE_SQUARES = {"chamfer": 4.55364, "diamond": 3.71385}


def _holes(kind: str) -> list[Polygon]:
    gap = PITCH - TRACK
    out = []
    for i in range(NX):
        for j in range(NY):
            x0 = END + i * PITCH + TRACK / 2
            y0 = j * PITCH + TRACK / 2
            x1, y1 = x0 + gap, y0 + gap
            if kind == "square":
                out.append(box(x0, y0, x1, y1))
            elif kind == "chamfer":
                c = 0.1
                out.append(Polygon([
                    (x0 + c, y0), (x1 - c, y0), (x1, y0 + c), (x1, y1 - c),
                    (x1 - c, y1), (x0 + c, y1), (x0, y1 - c), (x0, y0 + c)]))
            elif kind == "diamond":
                # Tips 0.176 mm apart: two inside corners facing each other.
                cx, cy, h = (x0 + x1) / 2, (y0 + y1) / 2, 0.75 * gap / np.sqrt(2)
                out.append(Polygon([(cx - h, cy), (cx, cy - h), (cx + h, cy),
                                    (cx, cy + h)]))
            else:
                raise ValueError(kind)
    return out


def _hatch(kind: str = "square") -> Polygon:
    return box(0, 0, LENGTH, WIDTH).difference(shapely.union_all(_holes(kind)))


def _solve(shape: Polygon, config: M.Mesher.Config | None = None) -> S.Solution:
    """One amp between full-width pads over the first and last PAD mm."""
    layer = P.Layer(shape=MultiPolygon([shape]), name="hatch", conductance=_CU)
    src, snk = P.NodeID(), P.NodeID()
    net = P.Network(
        connections=[
            P.Connection(layer=layer, point=Point(0.01, WIDTH / 2), node_id=src,
                         region=box(0.0, 0.0, PAD, WIDTH)),
            P.Connection(layer=layer, point=Point(LENGTH - 0.01, WIDTH / 2),
                         node_id=snk, region=box(LENGTH - PAD, 0.0, LENGTH, WIDTH)),
        ],
        elements=[P.CurrentSource(f=src, t=snk, current=1.0)],
    )
    sol = S.solve(P.Problem(layers=[layer], networks=[net], project_name="thin"),
                  mesher_config=config)
    assert sol.solver_info.residual_norm < 1e-6
    return sol


def _squares(sol: S.Solution) -> float:
    vals = np.concatenate([np.asarray(zf.values, np.float64)
                           for ls in sol.layer_solutions for zf in ls.potentials])
    return float(vals.max() - vals.min()) / RS


def _triangles(sol: S.Solution) -> int:
    return sum(len(m.faces) for ls in sol.layer_solutions for m in ls.meshes)


def _between_pads(edge_to_edge: float) -> float:
    """The pads short their own length of solid end, where the current is
    uniform (1.5 mm from the hatch, 2.5 pitches)."""
    return edge_to_edge - 2 * PAD / WIDTH


def _error(shape: Polygon, edge_to_edge: float,
           config: M.Mesher.Config | None = None) -> float:
    return _squares(_solve(shape, config)) / _between_pads(edge_to_edge) - 1.0


def _piece(poly: Polygon, config: M.Mesher.Config, thin="config", adaptive=None,
           seeds=None):
    switches = M.Mesher(config)._build_triangle_switches(
        max_size_override=config.polygon_size(poly))
    return M.triangulate_piece(
        poly, seeds, switches, adaptive,
        config.thin_copper() if thin == "config" else thin)


# ------------------------------------------------------------------ accuracy

def test_hatched_pour_at_the_default_mesh_against_femm():
    """12.6 % low before; 1.2 % low now. Always low: a mesh that cannot
    bend the current can only over-state conductance."""
    error = _error(_hatch(), FEMM_HATCH_SQUARES)
    assert -0.02 < error < 0.0


def test_without_the_pass_the_hatch_reads_twelve_percent_low():
    off = dataclasses.replace(M.Mesher.Config(), refine_thin_copper=False)
    assert _error(_hatch(), FEMM_HATCH_SQUARES, off) < -0.11


@pytest.mark.parametrize("config,worst", [
    (M.Mesher.Config(maximum_size=0.3), 0.02),                  # Accurate
    (M.Mesher.Config(maximum_size=1.2, small_polygon_maximum_size=0.6,
                     width_refinement_factor=3.0), 0.035),      # Draft
    (M.Mesher.Config(variable_size_maximum_factor=3.0), 0.02),  # adaptive mesh
], ids=["accurate", "draft", "variable-density"])
def test_hatched_pour_in_the_other_mesh_modes(config, worst):
    """Draft asks for three triangles across, not five, and reads 2.1 % low."""
    assert -worst < _error(_hatch(), FEMM_HATCH_SQUARES, config) < 0.0


@pytest.mark.parametrize("kind", ["chamfer", "diamond"])
def test_other_hatch_patterns_have_converged(kind):
    """Chamfered holes (225 degree corners, 8.0 % low before, 0.6 % now)
    and diamonds whose tips nearly touch (15.4 % low before, 0.7 % now),
    against a 0.02 mm mesh."""
    assert abs(_error(_hatch(kind), OWN_FINE_SQUARES[kind])) < 0.015


@pytest.mark.parametrize("size", [0.15, 0.1, 0.075, 0.04])
def test_hatched_pour_at_a_manual_mesh_size(size):
    """Whatever size the mesh is set to, the hatch is within 3.5 %. The
    worst is a mesh that puts three or four triangles across a track by
    itself: the pass then refines only parts of the hatch (2.9 % low at
    0.1 mm) or none of it (2.2 % low at 0.075 mm). That is more than at the
    default mesh (1.2 %) or at 0.15 mm (1.4 %), where the pass makes every
    track five triangles wide."""
    assert -0.035 < _error(_hatch(), FEMM_HATCH_SQUARES,
                           M.Mesher.Config(maximum_size=size)) < 0.0


# ---------------------------------------------------- what must not change

def _perforated() -> Polygon:
    """A plane with a field of round clearance holes, 0.2 mm webs."""
    holes = [Point(3 + 0.8 * i, 3 + 0.8 * j).buffer(0.3, 8)
             for i in range(12) for j in range(12)]
    return box(0, 0, 15, 15).difference(shapely.union_all(holes))


def _round_hatch() -> Polygon:
    holes = [h.buffer(-0.1).buffer(0.1, 8) for h in _holes("square")]
    return box(0, 0, LENGTH, WIDTH).difference(shapely.union_all(holes))


PLANE = box(0, 0, 20, 12)
# A 0.2 mm tab off the plane's edge that leads nowhere.
STUB = PLANE.union(box(20, 5.9, 22, 6.1))
# Two pad clearances 0.2 mm apart: the web between them has the same wide
# copper at both ends, a few millimetres round.
WEB = PLANE.difference(box(8, 4, 9.9, 8)).difference(box(10.1, 4, 12, 8))
# Two wide areas joined by nothing but a 0.2 mm neck.
NECK = shapely.union_all([box(0, 0, 8, 8), box(8, 3.9, 12, 4.1), box(12, 0, 20, 8)])

UNCHANGED = {
    "plane": box(0, 0, 30, 30),
    "narrow track": box(0, 0, 20, 0.2),
    "L-shaped pour": Polygon([(0, 0), (20, 0), (20, 8), (8, 8), (8, 20), (0, 20)]),
    "neck four triangles wide": Polygon([
        (0, -5), (10, -5), (10, -1), (15, -1), (15, -5), (25, -5), (25, 5),
        (15, 5), (15, 1), (10, 1), (10, 5), (0, 5)]),
    "round via clearances": _perforated(),
    "hatch with rounded holes": _round_hatch(),
    "stub that leads nowhere": STUB,
    "web with the same wide copper at both ends": WEB,
}


@pytest.mark.parametrize("name", UNCHANGED)
def test_copper_that_needs_nothing_is_meshed_bit_for_bit_as_before(name):
    """Wide copper, a track already five triangles wide, thin copper with no
    sharp inside corner beside it (the web between round holes), and thin
    copper that is not in a current path."""
    config = M.Mesher.Config()
    v0, t0, _ = _piece(UNCHANGED[name], config, thin=None)
    v1, t1, relaxed = _piece(UNCHANGED[name], config)
    assert relaxed == 1.0
    np.testing.assert_array_equal(v1, v0)
    np.testing.assert_array_equal(t1, t0)


def _grows(poly: Polygon, seeds=None) -> float:
    config = M.Mesher.Config()
    before = len(_piece(poly, config, thin=None, seeds=seeds)[1])
    return len(_piece(poly, config, seeds=seeds)[1]) / before


def test_thin_copper_in_a_current_path_is_refined():
    # The same tab, now with a pin at its end: current runs along it.
    assert _grows(STUB, seeds=np.array([[21.8, 6.0]])) > 1.2
    assert _grows(NECK) > 1.5
    # A hatched area inside a solid border is copper in its own right, though
    # the border joins up all the wide copper round it.
    holes = [h for h in _holes("square")
             if 4.0 < h.centroid.x < 8.0 and 1.2 < h.centroid.y < 3.6]
    framed = box(0, 0, LENGTH, WIDTH).difference(shapely.union_all(holes))
    assert len(holes) >= 20 and _grows(framed) > 3.0


def _is_conforming(t: np.ndarray) -> bool:
    """No side belongs to more than two triangles, and no triangle is flat."""
    a = t[:, [1, 2, 0]].ravel().astype(np.int64)
    b = t[:, [2, 0, 1]].ravel().astype(np.int64)
    _, uses = np.unique(np.minimum(a, b) * (int(t.max()) + 1) + np.maximum(a, b),
                        return_counts=True)
    return bool((uses <= 2).all())


def test_a_small_job_refines_only_its_patch_of_the_mesh(monkeypatch):
    """A neck between two 40 mm planes: twelve triangles to refine in
    32 000. Only the neck and a margin round it go back to Triangle, the
    rest of the mesh is kept triangle for triangle, and the two fit."""
    big = shapely.union_all([box(0, 0, 40, 40), box(40, 19.9, 44, 20.1),
                             box(44, 0, 84, 40)])
    config = M.Mesher.Config()
    patches = []
    real = M._refine_patch

    def watched(v, t, nb, caps, q):
        out = real(v, t, nb, caps, q)
        patches.append((len(t), int((caps > 0).sum()), out is not None))
        return out

    monkeypatch.setattr(M, "_refine_patch", watched)
    v0, t0, _ = _piece(big, config, thin=None)
    v1, t1, _ = _piece(big, config)
    assert patches and patches[0][2] and 20 * patches[0][1] < patches[0][0]
    assert len(t1) > len(t0) + 500
    assert _is_conforming(t1)
    np.testing.assert_array_equal(v1[:len(v0)], v0)        # old vertices keep their place
    # Nearly all the old triangles are still there.
    kept = np.isin(np.sort(t0, axis=1).view([("", t0.dtype)] * 3).ravel(),
                   np.sort(t1, axis=1).view([("", t1.dtype)] * 3).ravel())
    assert kept.mean() > 0.97
    # Same copper, same area.
    area = lambda v, t: float(M._triangle_areas(v, t).sum())   # noqa: E731
    assert area(v1, t1) == pytest.approx(area(v0, t0), rel=1e-12)


def test_patch_route_gives_way_when_a_shared_side_is_split(monkeypatch):
    """If Triangle splits a side the patch shares with the rest, the patch
    cannot be put back; the whole mesh is refined instead."""
    big = shapely.union_all([box(0, 0, 40, 40), box(40, 19.9, 44, 20.1),
                             box(44, 0, 84, 40)])
    config = M.Mesher.Config()
    monkeypatch.setattr(M, "_THIN_PATCH_MARGIN", 0)        # no room to grade
    tried = []
    real = M._refine_patch
    monkeypatch.setattr(M, "_refine_patch",
                        lambda *a: tried.append(real(*a)) or tried[-1])
    v1, t1, _ = _piece(big, config)
    assert tried == [None]
    assert _is_conforming(t1) and len(t1) > 33_000


def test_patch_route_gives_way_when_it_raises(monkeypatch):
    big = shapely.union_all([box(0, 0, 40, 40), box(40, 19.9, 44, 20.1),
                             box(44, 0, 84, 40)])

    def broken(*args):
        raise RuntimeError("no")

    monkeypatch.setattr(M, "_refine_patch", broken)
    v1, t1, _ = _piece(big, M.Mesher.Config())
    assert _is_conforming(t1) and len(t1) > 33_000


def test_regions_are_triangles_that_share_a_side():
    # Triangles 0-1-2 in a row, 3 alone, 4-5 a pair.
    nbr = np.array([[1, -1, -1], [0, 2, -1], [1, -1, -1], [-1, -1, -1],
                    [5, -1, -1], [4, -1, -1]])
    np.testing.assert_array_equal(M._triangle_regions(nbr), [0, 0, 0, 3, 4, 4])


def test_seed_points_stay_vertices_through_the_refining_pass():
    seeds = np.array([[END + PITCH * i, PITCH * 4] for i in range(1, NX)])
    v, t, _ = _piece(_hatch(), M.Mesher.Config(), seeds=seeds)
    assert len(t) > 20_000
    for xy in seeds:
        assert np.any(np.all(v == xy, axis=1))


# ------------------------------------------------------------- the pieces

def _raw(poly: Polygon, size: float) -> dict:
    vs, ss, hs = M._prepare_polygon_for_triangle_arrays(poly, None)
    tri_in = {"vertices": vs, "segments": ss}
    if len(hs):
        tri_in["holes"] = hs
    return M._triangle.triangulate(tri_in, f"pq20{M._area_switch(0.433 * size * size)}Qn")


def test_sharp_inside_corners_are_found_and_nothing_else():
    ell = _raw(UNCHANGED["L-shaped pour"], 0.6)
    sharp = M._thin_sharp_corners(ell["vertices"], ell["triangles"], ell["neighbors"])
    np.testing.assert_array_equal(ell["vertices"][sharp], [[8.0, 8.0]])
    # A square hole in a plane: its four corners are inside corners of the
    # copper; the plane's own four are outside corners.
    holed = _raw(box(0, 0, 10, 10).difference(box(4, 4, 6, 6)), 0.6)
    sharp = M._thin_sharp_corners(holed["vertices"], holed["triangles"], holed["neighbors"])
    assert sorted(map(tuple, holed["vertices"][sharp])) == [
        (4.0, 4.0), (4.0, 6.0), (6.0, 4.0), (6.0, 6.0)]
    # A circle drawn with 32 sides turns 11 degrees a vertex: no corner.
    ring = _raw(box(0, 0, 10, 10).difference(Point(5, 5).buffer(2, 8)), 0.6)
    assert not M._thin_sharp_corners(
        ring["vertices"], ring["triangles"], ring["neighbors"]).any()


def test_thin_means_at_most_three_triangles_across():
    def thin_share(width: float, size: float) -> float:
        tri = _raw(box(0, 0, 20, width), size)
        return float(M._thin_triangles(
            tri["triangles"], tri["neighbors"],
            tri["vertex_markers"].ravel() != 0).mean())

    assert thin_share(0.2, 0.6) == 1.0          # one triangle across
    assert thin_share(1.0, 0.6) == 1.0          # two or three
    assert thin_share(2.0, 0.2) < 0.05          # ten: only the end corners


def test_width_of_thin_copper_is_read_off_the_mesh():
    tri = _raw(_hatch(), 0.48)
    v, t, nb = tri["vertices"], tri["triangles"], tri["neighbors"]
    on_edge = tri["vertex_markers"].ravel() != 0
    # Triangles wholly inside the tracks, clear of the half-width edge tracks.
    c = v[t].mean(axis=1)
    inner = np.flatnonzero((c[:, 0] > END + 0.3) & (c[:, 0] < LENGTH - END - 0.3)
                           & (c[:, 1] > 0.3) & (c[:, 1] < WIDTH - 0.3))
    width = M._thin_widths(v, t, nb, on_edge, inner)
    known = width[np.isfinite(width)]
    assert len(known) > 0.9 * len(inner)
    # A track is 0.2 mm wide; where two cross, the largest circle is 0.28.
    assert 0.19 < np.median(known) < 0.21
    assert known.min() > 0.15 and known.max() < 0.30


def test_config_switches_the_pass():
    assert M.Mesher.Config().thin_copper() == (20.0, 5.0, 0.6 / 50.0, 2_000_000)
    assert dataclasses.replace(M.Mesher.Config(), refine_thin_copper=False).thin_copper() is None
    assert M.Mesher.Config.RELAXED.thin_copper() is None      # display-only copper
    with pytest.raises(ValueError, match="thin_copper_max_triangles"):
        M.Mesher.Config(thin_copper_max_triangles=0)


def test_a_failed_refining_pass_keeps_the_coarse_mesh(monkeypatch, caplog):
    real = M._triangle.triangulate

    def fails_to_refine(tri_in, switches):
        if switches.startswith("r"):
            raise RuntimeError("no")
        return real(tri_in, switches)

    monkeypatch.setattr(M._triangle, "triangulate", fails_to_refine)
    config = M.Mesher.Config()
    with caplog.at_level(logging.WARNING, logger="pdnsolver.mesh"):
        v, t, relaxed = _piece(_hatch(), config)
    v0, t0, _ = _piece(_hatch(), config, thin=None)
    assert relaxed == 1.0
    np.testing.assert_array_equal(t, t0)
    assert "keeping the coarser mesh" in caplog.text


# ------------------------------------------------------- the triangle budget

def test_budget_coarsens_evenly_and_the_solve_says_so(caplog):
    config = M.Mesher.Config(thin_copper_max_triangles=20_000)
    with caplog.at_level(logging.WARNING, logger="pdnsolver.solver"):
        sol = _solve(_hatch(), config)
    # About 2.7 triangles across instead of five, and the hatch reads 2.3 %
    # low instead of 1.2 %.
    assert 2.0 < sol.solver_info.thin_copper_across < 3.5
    assert 12_000 < _triangles(sol) < 30_000
    assert -0.04 < _squares(sol) / _between_pads(FEMM_HATCH_SQUARES) - 1.0 < -0.015
    assert "Narrow copper on hatch is meshed about" in caplog.text
    # A value-only re-solve reuses the mesh and still reports it.
    assert _solve(_hatch(), config).solver_info.thin_copper_across == \
        sol.solver_info.thin_copper_across


def test_within_budget_nothing_is_reported():
    assert _solve(_hatch()).solver_info.thin_copper_across == 0.0


def test_worker_reports_a_relaxed_piece_and_only_that():
    wkb = shapely.to_wkb(_hatch())
    config = M.Mesher.Config()
    switches = M.Mesher(config)._build_triangle_switches(
        max_size_override=config.polygon_size(_hatch()))
    assert len(M.triangulate_worker(wkb, None, switches, None, config.thin_copper())) == 2
    tight = dataclasses.replace(config, thin_copper_max_triangles=5_000)
    v, t, relaxed = M.triangulate_worker(wkb, None, switches, None, tight.thin_copper())
    assert relaxed > 3.0 and len(t) < 8_000


def test_pool_path_carries_the_pass_and_the_note(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    monkeypatch.setattr(S, "ProcessPoolExecutor", ThreadPoolExecutor)
    monkeypatch.setattr(S, "_MESH_MAX_WORKERS", 2)
    monkeypatch.setattr(S, "_MESH_PARALLEL_THRESHOLD", 1)
    monkeypatch.setattr(S, "_parallel_mesh_min_coords", lambda pool: 1)
    monkeypatch.setattr(S, "_mesh_cancel_event", Event())
    config = M.Mesher.Config(thin_copper_max_triangles=5_000)
    polys = [_hatch(), box(0, 0, 10, 10), _hatch("chamfer")]
    switches = [M.Mesher(config)._build_triangle_switches(
        max_size_override=config.polygon_size(p)) for p in polys]
    notes: dict[int, float] = {}
    out = S._mesh_polygons_in_parallel(
        polys, [None] * 3, switches, "test",
        thin=config.thin_copper(), thin_relaxed=notes)
    assert all(len(result) == 2 for result in out)
    assert sorted(notes) == [0, 2] and all(r > 1.0 for r in notes.values())
    # The plain square comes back as the serial path meshes it.
    v, t, _ = _piece(polys[1], config)
    np.testing.assert_array_equal(out[1][1], t)


def test_report_flags_copper_meshed_coarser_than_intended():
    from types import SimpleNamespace

    from fypa.report import checks

    def codes(across):
        solution = SimpleNamespace(solver_info={"thin_copper_across": across})
        return [f.code for f in checks.design_findings({}, solution, False)]

    assert "thin-copper" in codes(2.6)
    assert "thin-copper" not in codes(0.0)

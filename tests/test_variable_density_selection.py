"""Variable-density meshing applied only where it saves triangles.

The two-pass graded mesher pays off on a large pour with open interior and
costs time on everything else. With ``variable_density_min_saving`` set, a
piece is graded only when the predicted saving reaches that bar. Every other
piece is meshed uniformly, exactly as with variable density off.
"""
from __future__ import annotations

import dataclasses
import functools

import numpy as np
import pytest
import shapely
from shapely.geometry import MultiPolygon, Point, box

from fypa.altium import loader
from pdnsolver import mesh as M
from pdnsolver import problem as P
from pdnsolver import solver as S

_CU = 5.95e4 * 0.035
ADAPTIVE = (20.0, 0.6, 3.0, 0.75, 5.0)   # angle, size, factor, ramp ends


@functools.cache
def _perforated(side: float, pitch: float, hole: float = 0.3):
    """A square plane with a clearance hole every ``pitch`` mm."""
    plane = box(0, 0, side, side)
    centres = np.arange(pitch / 2, side, pitch)
    holes = [Point(x, y).buffer(hole, quad_segs=4) for x in centres for y in centres]
    return plane.difference(shapely.union_all(holes))


def test_open_pour_predicts_a_large_saving_and_a_busy_one_none():
    side = 120.0
    uniform = side * side / (np.sqrt(3) / 4 * 0.6 ** 2)
    open_pour = M.variable_density_saving(box(0, 0, side, side), None, ADAPTIVE)
    # Far from every edge the triangles are 3x larger, 9x fewer.
    assert 0.6 * uniform < open_pour < (1 - 1 / 9) * uniform

    # Holes every 1.5 mm leave nothing beyond the fine band (0.45 mm here)
    # by more than a fraction of the 3 mm it takes to reach full size.
    busy = M.variable_density_saving(_perforated(side, 1.5), None, ADAPTIVE)
    assert busy < 0.05 * uniform
    # Sparser holes leave more to coarsen.
    sparse = M.variable_density_saving(_perforated(side, 4.0), None, ADAPTIVE)
    assert busy < sparse < open_pour

    # Seeds (pads, vias) count as features like the edges do.
    grid = np.arange(0.75, side, 1.5)
    seeds = np.array([(x, y) for x in grid for y in grid])
    seeded = M.variable_density_saving(box(0, 0, side, side), seeds, ADAPTIVE)
    assert seeded < 0.3 * open_pour

    # Half the pour busy: the open half still saves.
    half = seeds[seeds[:, 0] < side / 2]
    partial = M.variable_density_saving(box(0, 0, side, side), half, ADAPTIVE)
    assert seeded < partial < open_pour
    assert partial == pytest.approx(0.5 * (seeded + open_pour), rel=0.1)


def test_prediction_tracks_the_mesher():
    side = 60.0
    plane = box(0, 0, side, side)
    verts, segs, holes = M._prepare_polygon_for_triangle_arrays(plane, None)
    switches = M.Mesher(M.Mesher.Config(maximum_size=0.6))._build_triangle_switches()
    n_uniform = len(M._triangulate_arrays(verts, segs, holes, switches)[1])
    n_graded = len(M._triangulate_adaptive(plane, None, ADAPTIVE)[1])
    predicted = M.variable_density_saving(plane, None, ADAPTIVE)
    assert n_graded < n_uniform
    # A planning estimate: within a third of what the mesher then does.
    assert predicted == pytest.approx(n_uniform - n_graded, rel=0.35)


def test_degenerate_inputs_predict_nothing():
    assert M.variable_density_saving(box(0, 0, 50, 50), None, (20.0, 0.6, 1.0, 0.75, 5.0)) == 0.0
    assert M.variable_density_saving(shapely.Polygon(), None, ADAPTIVE) == 0.0
    # A long thin trace holds far too few triangles to reach the bar.
    assert M.variable_density_saving(
        box(0, 0, 400, 1.0), None, ADAPTIVE) < loader.ADAPTIVE_MESH_MIN_SAVING / 5


def test_only_pieces_that_reach_the_bar_are_chosen(monkeypatch):
    big, small, busy = box(0, 0, 120, 120), box(0, 0, 30, 30), _perforated(120.0, 1.5)
    sampled = []
    saving = M.variable_density_saving

    def record(poly, seeds, adaptive, *args, **kwargs):
        sampled.append(poly)
        return saving(poly, seeds, adaptive, *args, **kwargs)

    monkeypatch.setattr(M, "variable_density_saving", record)
    chosen = S._variable_density_pieces(
        [small, big, busy], [None, None, None], ADAPTIVE, 20_000)
    assert chosen == {1}
    # Too small to hold the saving at all: ruled out from its area alone.
    assert small not in sampled and big in sampled and busy in sampled
    assert S._variable_density_pieces([big], [None], (20.0, 0.6, 1.0, 0.75, 5.0), 1) == set()
    assert S._variable_density_pieces([], [], ADAPTIVE, 1) == set()


def _board():
    """A large open plane fed at one corner, and a narrow rail over it."""
    plane = P.Layer(shape=MultiPolygon([box(0, 0, 100, 100)]), name="plane",
                    conductance=_CU)
    rail = P.Layer(shape=MultiPolygon([box(0, 110, 40, 112)]), name="rail",
                   conductance=_CU)

    def net(layer, a, b, element):
        na, nb = P.NodeID(), P.NodeID()
        return P.Network(
            connections=[P.Connection(layer=layer, point=Point(*a), node_id=na),
                         P.Connection(layer=layer, point=Point(*b), node_id=nb)],
            elements=[element(na, nb)])

    nets = [
        net(plane, (5, 5), (95, 95), lambda a, b: P.VoltageSource(p=a, n=b, voltage=1.0)),
        net(plane, (95, 5), (5, 95), lambda a, b: P.CurrentSource(f=a, t=b, current=2.0)),
        net(rail, (1, 111), (39, 111), lambda a, b: P.VoltageSource(p=a, n=b, voltage=1.0)),
        net(rail, (10, 111), (30, 111), lambda a, b: P.CurrentSource(f=a, t=b, current=0.5)),
    ]
    return P.Problem(layers=[plane, rail], networks=nets, project_name="vd")


def _meshes(config):
    S.free_pardiso_cache()
    S.free_mesh_assembly_cache()
    sol = S.solve(_board(), config)
    out = {}
    for layer, ls in zip(sol.problem.layers, sol.layer_solutions, strict=True):
        xys, tris = S._mesh_source_arrays(ls.meshes[0])
        out[layer.name] = (xys, tris, np.asarray(ls.potentials[0].values))
    return out


def test_selected_pieces_are_graded_and_the_rest_meshed_as_uniform():
    try:
        uniform = _meshes(M.Mesher.Config(maximum_size=0.6))
        graded_all = _meshes(M.Mesher.Config(maximum_size=0.6,
                                             variable_size_maximum_factor=3.0))
        selective = _meshes(M.Mesher.Config(
            maximum_size=0.6, variable_size_maximum_factor=3.0,
            variable_density_min_saving=20_000))
    finally:
        S.free_pardiso_cache()
        S.free_mesh_assembly_cache()

    # The plane is graded in both variable-density runs: far fewer triangles.
    assert len(selective["plane"][1]) < 0.5 * len(uniform["plane"][1])
    assert len(selective["plane"][1]) == len(graded_all["plane"][1])
    # The rail is not worth grading: with selection its mesh is the uniform
    # one bit for bit, where grading every piece changes it.
    for a, b in zip(selective["rail"][:2], uniform["rail"][:2], strict=True):
        np.testing.assert_array_equal(a, b)
    assert len(graded_all["rail"][1]) != len(uniform["rail"][1])
    # Same mesh, same answer (the two rails share one factorisation, so
    # only to rounding).
    np.testing.assert_allclose(selective["rail"][2], uniform["rail"][2],
                               rtol=0, atol=1e-10)
    # The plane's voltages hold to well under a millivolt on a 1 V rail.
    drop = lambda m: float(m["plane"][2].max() - m["plane"][2].min())  # noqa: E731
    assert drop(selective) == pytest.approx(drop(uniform), rel=5e-3)


def test_batch_jobs_carry_their_own_choice():
    plane = shapely.to_wkb(box(0, 0, 40, 40))
    switches = M.Mesher(M.Mesher.Config(maximum_size=0.6))._build_triangle_switches()
    uniform, graded, default = M.triangulate_batch([
        (0, plane, None, switches, False),
        (1, plane, None, switches, True),
        (2, plane, None, switches),          # no flag: follows ``adaptive``
    ], ADAPTIVE)
    assert len(graded[1]) < len(uniform[1])
    np.testing.assert_array_equal(default[1], graded[1])
    plain = M.triangulate_batch([(0, plane, None, switches)])
    np.testing.assert_array_equal(plain[0][1], uniform[1])


def test_adaptive_setting_selects_and_the_default_is_untouched():
    settings = loader.SolveSettings()
    standard = settings.mesher_config()
    assert standard == M.Mesher.Config()
    assert standard.variable_density_min_saving == 0 and not standard.is_variable_density
    settings.adaptive_mesh = True
    config = settings.mesher_config()
    assert config.is_variable_density
    assert config.variable_density_min_saving == loader.ADAPTIVE_MESH_MIN_SAVING > 0
    with pytest.raises(ValueError, match="non-negative"):
        dataclasses.replace(config, variable_density_min_saving=-1)

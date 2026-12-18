"""Current through a cut line (fypa.current_cut) on a solved mesh.

A comb of copper: a trunk held at 0 V and three fingers, each with a 1 A load
at its tip. The mesh is jittered so it has obtuse triangles, and the
potentials come from the solver's own cotangent Laplacian - so a cut that
severs one finger must read exactly 1 A, two fingers 2 A.
"""
from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest
import scipy.sparse
import scipy.sparse.linalg
import shapely.geometry
from scipy.spatial import Delaunay

from fypa.current_cut import cut_current, format_signed_current
from pdnsolver import solver as S

_G = 2.0   # sheet conductance, S
_FINGERS = ((1.0, 2.0), (4.5, 5.5), (8.0, 9.0))


def _comb_solution():
    comb = shapely.geometry.box(0.0, 0.0, 10.0, 2.0)
    for x0, x1 in _FINGERS:
        comb = comb.union(shapely.geometry.box(x0, 2.0, x1, 8.0))
    rng = np.random.default_rng(7)
    gx, gy = np.meshgrid(np.arange(0.0, 10.01, 0.25), np.arange(0.0, 8.01, 0.25))
    xys = np.column_stack([gx.ravel(), gy.ravel()])
    xys += rng.uniform(-0.08, 0.08, xys.shape)
    tris = Delaunay(xys).simplices
    cent = xys[tris].mean(axis=1)
    tris = tris[[comb.contains(shapely.geometry.Point(c)) for c in cent]]
    # Counter-clockwise, as the mesher emits them.
    p0, p1, p2 = xys[tris[:, 0]], xys[tris[:, 1]], xys[tris[:, 2]]
    cw = ((p1 - p0)[:, 0] * (p2 - p0)[:, 1] - (p1 - p0)[:, 1] * (p2 - p0)[:, 0]) < 0
    tris[cw] = tris[cw][:, [0, 2, 1]]

    mesh = SimpleNamespace(vertices=range(len(xys)), _source_xys=xys,
                           _source_tris=tris)
    K = (-_G * S.laplace_operator(mesh)).tocsr().tolil()
    f = np.zeros(len(xys))
    for x0, x1 in _FINGERS:
        tip = np.argmin(np.hypot(xys[:, 0] - 0.5 * (x0 + x1), xys[:, 1] - 7.75))
        f[tip] -= 1.0                       # a 1 A load draws from the tip
    ground = int(np.argmin(np.hypot(xys[:, 0] - 5.0, xys[:, 1] - 0.25)))
    K[ground, :] = 0.0
    K[ground, ground] = 1.0
    f[ground] = 0.0
    pot = scipy.sparse.linalg.spsolve(scipy.sparse.csr_matrix(K), f)
    return xys, tris, pot


@pytest.fixture(scope="module")
def comb():
    return _comb_solution()


def _cut(comb, a, b, **kw):
    xys, tris, pot = comb
    return cut_current(xys, tris, pot, _G, a, b, **kw)


def test_cut_across_one_finger_reads_its_load(comb):
    """Walking east, right is south; the current flows north to the tip."""
    r = _cut(comb, (0.5, 5.0), (2.5, 5.0))
    assert r.current_a == pytest.approx(-1.0, abs=1e-9)
    assert r.edges > 0


def test_cut_across_two_fingers_reads_both(comb):
    assert _cut(comb, (0.5, 4.0), (6.0, 4.0)).current_a == pytest.approx(
        -2.0, abs=1e-9)


def test_reversed_line_flips_the_sign(comb):
    assert _cut(comb, (2.5, 5.0), (0.5, 5.0)).current_a == pytest.approx(
        1.0, abs=1e-9)


def test_cut_across_the_trunk_reads_what_flows_past(comb):
    """A vertical cut through the trunk right of the ground, below the
    third finger: that finger's 1 A flows east through it."""
    r = _cut(comb, (7.0, -0.5), (7.0, 3.0))
    # Walking north, right is east: + is eastward.
    assert r.current_a == pytest.approx(1.0, abs=1e-9)


def test_cut_ending_on_copper_reads_part_of_the_branch(comb):
    r = _cut(comb, (0.5, 5.0), (1.5, 5.0))
    assert 0.0 < -r.current_a < 1.0


def test_cut_off_copper_reads_nothing(comb):
    r = _cut(comb, (3.0, 3.0), (4.0, 6.0))
    assert r.current_a == 0.0 and r.edges == 0


def test_keep_mask_drops_hidden_triangles(comb):
    xys, tris, pot = comb
    keep = np.zeros(len(tris), dtype=bool)
    r = cut_current(xys, tris, pot, _G, (0.5, 5.0), (2.5, 5.0), keep=keep)
    assert r.current_a == 0.0 and r.edges == 0


def test_per_triangle_conductance_matches_scalar(comb):
    xys, tris, pot = comb
    r = cut_current(xys, tris, pot, np.full(len(tris), _G),
                    (0.5, 5.0), (2.5, 5.0))
    assert r.current_a == pytest.approx(-1.0, abs=1e-9)


def test_zero_length_cut_reads_nothing(comb):
    assert _cut(comb, (1.5, 5.0), (1.5, 5.0)).edges == 0


@pytest.mark.parametrize("amps, text", [
    (1.23456, "+1.235 A"), (-0.0567, "-56.7 mA"), (0.0, "+0 A"),
    (2.5e-5, "+25 µA"), (-0.9999999, "-1 A"), (0.00099999, "+1 mA"),
])
def test_format_signed_current(amps, text):
    assert format_signed_current(amps) == text

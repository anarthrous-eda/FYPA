"""Voltage drop on shapes with published or exact answers
(fypa.validation.shapes): Trefethen's polygonal resistors, van der Pauw's
theorem, two pads on a plane, and the Motz problem.
"""
from __future__ import annotations

import math

import pytest

from fypa.validation import shapes as sh
from fypa.validation.core import FINE_MESH_MM
from pdnsolver import solver as S

MESHES = [None, FINE_MESH_MM]
MESH_IDS = ["default", "fine"]


@pytest.fixture(autouse=True)
def _fresh_mesh_cache():
    S.free_mesh_assembly_cache()
    yield
    S.free_mesh_assembly_cache()


@pytest.mark.parametrize("mesh_size", MESHES, ids=MESH_IDS)
@pytest.mark.parametrize("case", sh.CASES, ids=lambda fn: fn.__name__)
def test_shape_matches_its_reference(case, mesh_size):
    rows = case(mesh_size)
    assert rows
    failed = [r.describe() for r in rows if not r.passed]
    assert not failed, "\n".join(failed)


def test_rectangle_green_function():
    """The series reference for a rectangular plane. It is reciprocal; close
    to its source it behaves as -(1/2π) ln r, the same along either axis
    (each uses a different series); and away from the source its Laplacian
    is 1/area, so its mean round a small circle is the centre value plus
    r² / (4 area)."""
    lx, ly = 50.0, 30.0
    p, q = (12.0, 9.0), (37.0, 20.0)
    assert sh._rect_green(p, q, lx, ly) == pytest.approx(
        sh._rect_green(q, p, lx, ly), rel=1e-12)

    step = math.log(2) / (2 * math.pi)
    g1 = sh._rect_green((p[0], p[1] + 0.05), p, lx, ly, terms=40000)
    g2 = sh._rect_green((p[0], p[1] + 0.1), p, lx, ly, terms=40000)
    assert g1 - g2 == pytest.approx(step, rel=1e-2)
    g3 = sh._rect_green((p[0] + 0.05, p[1]), p, lx, ly, terms=40000)
    g4 = sh._rect_green((p[0] + 0.1, p[1]), p, lx, ly, terms=40000)
    assert g3 - g4 == pytest.approx(step, rel=1e-2)

    c, r = (30.0, 12.0), 2.0
    ring = [(c[0] + r * math.cos(a), c[1] + r * math.sin(a))
            for a in (2 * math.pi * i / 16 for i in range(16))]
    mean = sum(sh._rect_green(pt, p, lx, ly) for pt in ring) / len(ring)
    assert mean - sh._rect_green(c, p, lx, ly) == pytest.approx(
        r * r / (4 * lx * ly), rel=1e-3)


def test_van_der_pauw_equation_solver():
    """exp(-π Ra/Rs) + exp(-π Rb/Rs) = 1: equal readings give π R / ln 2."""
    assert sh._vdp_sheet_resistance(1.0, 1.0) == pytest.approx(
        math.pi / math.log(2), rel=1e-9)
    rs = sh._vdp_sheet_resistance(0.3, 2.0)
    assert math.exp(-math.pi * 0.3 / rs) + math.exp(
        -math.pi * 2.0 / rs) == pytest.approx(1.0, rel=1e-9)

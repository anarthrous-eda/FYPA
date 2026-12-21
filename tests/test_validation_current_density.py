"""Current density against known answers (fypa.validation.current_density).

Each case is solved at the solver's default mesh and at a fine one. A row's
pass mark is part of the case; see the module for what each reference is and
``docs/validation.md`` for the tables these rows make.
"""
from __future__ import annotations

import numpy as np
import pytest
import shapely
from shapely.geometry import box

from fypa.report.collect import peak_density
from fypa.validation import current_density as cd
from fypa.validation.core import (
    FINE_DENSITY_MESH_MM,
    T_1OZ_MM,
    drive,
    layer,
    solve,
)
from pdnsolver import solver as S

MESHES = [None, FINE_DENSITY_MESH_MM]
MESH_IDS = ["default", "fine"]


@pytest.fixture(autouse=True)
def _fresh_mesh_cache():
    """Each board is its own geometry; never reuse another test's mesh."""
    S.free_mesh_assembly_cache()
    yield
    S.free_mesh_assembly_cache()


@pytest.mark.parametrize("mesh_size", MESHES, ids=MESH_IDS)
@pytest.mark.parametrize("case", cd.CASES, ids=lambda fn: fn.__name__)
def test_current_density_matches_its_closed_form(case, mesh_size):
    rows = case(mesh_size)
    assert rows
    assert any(r.asserted for r in rows)
    failed = [r.describe() for r in rows if not r.passed]
    assert not failed, "\n".join(failed)


@pytest.mark.parametrize("case", [cd.arc_trace, cd.radial_spreading, cd.wedge],
                         ids=lambda fn: fn.__name__)
def test_error_halves_when_the_mesh_does(case):
    """A triangle carries one value, so the error is first order: the RMS
    error at 0.15 mm is about twice that at 0.075 mm."""
    coarse = case(0.15)[0]
    fine = case(0.075)[0]
    assert "RMS" in coarse.case and "RMS" in fine.case
    assert 1.5 < coarse.got / fine.got < 2.6


def test_bend_reference_meets_its_own_limits():
    """The closed form for the bend: the diagonal is √2 trace widths long,
    and near the inside corner J/J0 -> (4 / (3π s))^(1/3)."""
    s, ratio = cd._bend_diagonal()
    # The table stops at J/J0 = 1/50; the rest of the diagonal is
    # (4/π) ∫ q²/(1+q⁴) dq from 50 to ∞, which is (4/π)/50 to five figures.
    assert s[-1] + 4 / np.pi / 50 == pytest.approx(np.sqrt(2.0), rel=1e-5)
    near = (s > 1e-5) & (s < 1e-4)
    limit = (4 / (3 * np.pi * s[near])) ** (1 / 3)
    np.testing.assert_allclose(ratio[near], limit, rtol=1e-3)
    # The density equals the undisturbed value where
    # s = (4/π) ∫_0^1 q²/(1+q⁴) dq = (π - 2 ln(1 + √2)) / (π √2).
    s_one = (np.pi - 2 * np.log(1 + np.sqrt(2.0))) / (np.pi * np.sqrt(2.0))
    assert float(np.interp(s_one, s, ratio)) == pytest.approx(1.0, rel=1e-6)


def test_hole_reference_reduces_to_the_textbook_form():
    """In a very wide pour the field beside the hole is 1 + a²/y²."""
    y = np.array([1.0, 1.5, 3.0])
    np.testing.assert_allclose(cd._hole_field(0.0, y, 1.0, 1e6),
                               1 + 1 / y ** 2, rtol=1e-9)
    assert float(cd._hole_field(0.0, 1.0, 1.0, 1e6)) == pytest.approx(2.0)


def _report_peak(rows, of: str = "over the undisturbed density"):
    return next(r for r in rows if "report's peak" in r.case and of in r.case)


def test_report_peak_references_are_the_means_they_claim():
    """The exact field's mean over the hottest 0.05 mm²: beside the hole it
    is a little under the peak at the hole's edge and approaches it as the
    area shrinks; at the bend's inside corner it is 1.2 times the density at
    r0 = sqrt(4 area / 3π), the mean of r^(-1/3) over a 270° sector."""
    a, width = 1.0, 20.0
    edge = float(cd._hole_field(0.0, a, a, width))
    assert cd._hole_peak_mean(a, width) == pytest.approx(1.95206, rel=1e-4)
    assert cd._hole_peak_mean(a, width, 1e-4) == pytest.approx(edge, rel=2e-3)
    w = 4.0
    for area in (0.05, 0.005):
        r0 = np.sqrt(4 * area / (3 * np.pi))
        corner = 1.2 * (4 * w / (3 * np.pi * r0)) ** (1 / 3)
        assert cd._bend_peak_mean(w, area) == pytest.approx(corner, rel=1e-3)


@pytest.mark.parametrize("mesh_size", MESHES, ids=MESH_IDS)
def test_report_peak_reaches_a_known_finite_peak(mesh_size):
    """Beside a round hole the true peak is 2.017 times the undisturbed
    density. The report's peak reads it within 5 % at the default mesh and
    at 0.075 mm. (The 99.9th percentile of the triangles, which it
    replaced, read 1.96 x and 1.47 x.)"""
    rows = cd.round_hole(mesh_size)
    row = _report_peak(rows)
    assert row.exact == pytest.approx(2.0166, rel=1e-4)
    assert abs(row.error) < 0.05
    # What is left is the area, not the mesh: against the same mean of the
    # exact field the figure is within 1 %.
    assert abs(_report_peak(rows, "same mean").error) < 0.011


def test_report_peak_is_settled_by_the_mesh_beside_a_hole():
    """Halving the element size, twice, moves the report's peak beside the
    hole by under 2 % each time: it does not fall as triangles are added."""
    got = [_report_peak(cd.round_hole(m)).got for m in (None, 0.3, 0.15)]
    for coarse, fine in zip(got, got[1:]):
        assert abs(fine / coarse - 1.0) < 0.02
    assert got[-1] >= got[0]


def test_report_peak_converges_at_a_sharp_inside_corner():
    """At the inside corner of a bend the density has no upper limit, and
    the highest triangle grows with every refinement. The report's peak is a
    mean over a fixed area, which the r^(-1/3) rise leaves finite: at three
    mesh sizes it stays within 3 % of the same mean of the exact field,
    2.72 times the undisturbed density."""
    w, leg, pad = 4.0, 20.0, 1.0
    shape = shapely.union(box(0, 0, leg, w), box(leg - w, 0, leg, leg))
    j0 = 1.0 / (w * T_1OZ_MM)
    exact = cd._bend_peak_mean(w)
    assert exact == pytest.approx(2.7207, rel=1e-3)
    peaks, highest = [], []
    for mesh_size in (0.3, 0.15, 0.075):
        lay = layer(shape)
        sol = solve([lay], [drive([(lay, box(0, 0, pad, w))],
                                  [(lay, box(leg - w, leg - pad, leg, leg))],
                                  1.0)], mesh_size)
        f = sol.faces(0)
        peaks.append(peak_density(f.j, f.area) / j0)
        highest.append(float(f.j.max()) / j0)
    for got in peaks:
        assert got == pytest.approx(exact, rel=0.03)
    # The baseline it must not follow: the plain maximum rises by more than
    # 15 % at each halving (2^(1/3) is 26 %).
    assert highest[1] > 1.15 * highest[0]
    assert highest[2] > 1.15 * highest[1]
    assert highest[2] > 1.5 * exact

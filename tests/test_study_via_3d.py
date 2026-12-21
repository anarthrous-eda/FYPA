"""The 3D via study (studies/via_3d_axisymmetric.py).

First that the study's own solver is right, on two shapes with exact
answers. Then what it says about FYPA's model of a via: within 1 % for
half-ounce and one-ounce copper on a 1.5 mm board, and reading high by a few
percent for heavy copper, a thin dielectric or a microvia.
"""
from __future__ import annotations

import math

import pytest

from studies import via_3d_axisymmetric as st


def test_study_solver_radial_flow_in_a_disc():
    t, r1, r2 = 0.035, 0.15, 5.0
    exact = math.log(r2 / r1) / (2 * math.pi * st.SIGMA_S_PER_MM * t)
    assert st.disc_radial(t, r1, r2) == pytest.approx(exact, rel=1e-3)


def test_study_solver_axial_flow_in_a_tube():
    ri, ro, length = 0.125, 0.15, 1.535
    exact = length / (st.SIGMA_S_PER_MM * math.pi * (ro ** 2 - ri ** 2))
    assert st.tube_axial(ri, ro, length) == pytest.approx(exact, rel=1e-6)


def test_study_solve_is_mesh_converged():
    coarse = st.via_3d(0.035, 0.3, 0.025, 1.5)
    fine = st.via_3d(0.035, 0.3, 0.025, 1.5, fineness=2.0)
    assert coarse == pytest.approx(fine, rel=1e-3)


@pytest.mark.parametrize(("t_cu", "drill", "plating", "dielectric"), [
    (0.0175, 0.3, 0.025, 1.5),
    (0.035, 0.3, 0.025, 1.5),
    (0.035, 0.2, 0.025, 1.5),
    (0.035, 0.5, 0.025, 1.5),
    (0.035, 0.3, 0.018, 1.5),
    (0.035, 0.3, 0.025, 0.2),
])
def test_via_model_is_within_one_percent_of_3d_for_ordinary_vias(
        t_cu, drill, plating, dielectric):
    model = st.via_model(t_cu, drill, plating, dielectric)[0]
    assert model == pytest.approx(st.via_3d(t_cu, drill, plating, dielectric),
                                  rel=0.01)


@pytest.mark.parametrize(("t_cu", "drill", "plating", "dielectric", "low", "high"), [
    (0.070, 0.3, 0.025, 1.5, 0.01, 0.03),     # 2 oz
    (0.140, 0.3, 0.025, 1.5, 0.04, 0.07),     # 4 oz
    (0.070, 0.3, 0.025, 0.2, 0.04, 0.08),     # 2 oz on a thin dielectric
    (0.035, 0.1, 0.012, 0.1, 0.05, 0.09),     # microvia
])
def test_via_model_reads_high_where_the_barrel_is_short_or_the_copper_thick(
        t_cu, drill, plating, dielectric, low, high):
    """The known limit: the model counts half of each copper layer as
    barrel, so it over-states the resistance when that half is a large part
    of the hop. It never under-states it in these cases."""
    model = st.via_model(t_cu, drill, plating, dielectric)[0]
    excess = model / st.via_3d(t_cu, drill, plating, dielectric) - 1.0
    assert low < excess < high

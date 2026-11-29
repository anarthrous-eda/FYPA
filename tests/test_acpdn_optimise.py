"""Phase 8: the decoupling optimiser (decision 9, option C)."""
from __future__ import annotations

import math

import numpy as np
import pytest

from fypa.acpdn import network
from fypa.acpdn.optimise import OptCap, OptProblem, OptSettings, Variant, \
    _State, optimise


def _cap_branch(name, c, esr=0.01, l_h=0.8e-9, port=0):
    return network.Branch(name, port, "cap", c, esr, l_h)


def _problem(n_small=8, limit=1.5, locked=(), candidates=False,
             freqs=None):
    """One port (lumped): a regulator R-L and plane C as the fixed part,
    a few bulk caps and ``n_small`` 100 nF parts in parallel."""
    f = np.logspace(3, 8, 120) if freqs is None else freqs
    w = 2 * math.pi * f
    z_fixed = 1.0 / (1.0 / (0.002 + 1j * w * 5e-9) + 1j * w * 20e-9)
    zr = z_fixed[:, None, None]
    caps = []
    for i in range(2):
        caps.append(OptCap(f"CB{i}", "mlcc|1210|4.7e-05", 0, variants=[
            Variant("Library", -1, _cap_branch(f"CB{i}", 47e-6, 0.004,
                                                1.2e-9), 0.05)]))
    for i in range(n_small):
        vs = [Variant("Library", -1, _cap_branch(f"C{i}", 100e-9, 0.028),
                      0.002)]
        if candidates:
            vs.append(Variant("1uF", 0, _cap_branch(f"C{i}", 1e-6, 0.012),
                              0.003))
        caps.append(OptCap(f"C{i}", "mlcc|0402|1e-07", 0,
                           locked=f"C{i}" in locked, variants=vs))
    # ``limit`` is relative to the as-designed worst |Z| below 20 MHz (the
    # cut-off): 1.5 leaves room to take parts off, < 1 cannot be met.
    prob = OptProblem(f, zr, [0], ["U1"], [0.0], [(0.0, 0.0)],
                      np.ones((1, f.size)), caps)
    z0 = np.abs(_State(prob, [0] * len(caps)).probe_z()[0])
    band = f <= 20e6
    limits = np.full((1, f.size), np.inf)
    limits[0, band] = limit * z0[band].max()
    prob.limits = limits
    return prob


def test_rank_one_trial_matches_a_full_reduce():
    prob = _problem()
    st = _State(prob, [0] * len(prob.caps))
    k = 3
    r_trial = st.trial_ratio(k, -1)
    choice = [0] * len(prob.caps)
    choice[k] = -1
    r_full = _State(prob, choice).ratio()
    assert r_trial == pytest.approx(r_full, rel=1e-9)
    st.apply(k, -1)
    assert st.ratio() == pytest.approx(r_full, rel=1e-9)


def test_redundant_capacitors_are_left_off_and_targets_still_met():
    prob = _problem(n_small=10, limit=1.5)
    out = optimise(prob, OptSettings(margin=0.0, iterations=20))
    assert out.feasible
    assert out.n_after < out.n_before
    assert out.worst_ratio <= 1.0
    # Re-check independently.
    choice = [-1 if c.name in out.removed else 0 for c in prob.caps]
    assert _State(prob, choice).ratio() <= 1.0 + 1e-9


def test_locked_capacitors_stay():
    prob = _problem(n_small=10, limit=1.5, locked={"C0", "C1"})
    out = optimise(prob, OptSettings(margin=0.0, iterations=10))
    assert "C0" not in out.removed and "C1" not in out.removed


def test_margin_tightens_the_result():
    loose = optimise(_problem(n_small=10, limit=1.5),
                     OptSettings(margin=0.0, iterations=10))
    tight = optimise(_problem(n_small=10, limit=1.5),
                     OptSettings(margin=0.3, iterations=10))
    assert tight.n_after >= loose.n_after


def test_swap_to_a_larger_value_lets_more_go():
    no_swap = optimise(_problem(n_small=10, limit=1.1),
                       OptSettings(margin=0.0, iterations=20))
    swap = optimise(_problem(n_small=10, limit=1.1, candidates=True),
                    OptSettings(margin=0.0, iterations=20))
    assert swap.feasible
    if no_swap.feasible:
        assert swap.n_after <= no_swap.n_after
    assert swap.group_active.get("mlcc|0402|1e-07") == 0 or \
        swap.n_after <= no_swap.n_after


def test_cost_weight_changes_the_choice():
    prob = _problem(n_small=10, limit=1.1, candidates=True)
    cheap = optimise(prob, OptSettings(margin=0.0, w_cost=1000.0,
                                       iterations=10))
    assert cheap.feasible
    assert cheap.cost_after is not None
    assert cheap.cost_after <= cheap.cost_before


def test_an_impossible_target_is_reported():
    out = optimise(_problem(limit=0.2), OptSettings(iterations=5))
    assert not out.feasible
    assert out.removed == []


def test_tolerance_option_keeps_capacitors_back():
    plain = optimise(_problem(n_small=12, limit=1.5),
                     OptSettings(margin=0.0, iterations=10))
    tol = optimise(_problem(n_small=12, limit=1.5),
                   OptSettings(margin=0.0, iterations=10, tolerance=True))
    assert tol.n_after >= plain.n_after


def test_worst_reads_a_peak_between_grid_points():
    """A Q = 20 parallel tank whose peak sits halfway between two points of
    a 60-per-decade grid reads ~22 % low from the samples alone; the
    interpolation recovers the true height."""
    from fypa.acpdn.optimise import _worst

    q, f0, r = 20.0, 1e6, 0.1
    lf = 6.0 + (np.arange(-60, 60) + 0.5) / 60       # f0 midway
    f = 10 ** lf
    x = 2 * q * (f / f0 - f0 / f) / 2
    z = r / np.sqrt(1 + x * x)
    limit = np.full(f.size, r)
    assert float(np.max(z / limit)) < 0.85          # what the samples say
    assert _worst(z, limit) < 0.85                  # without frequencies
    assert _worst(z, limit, lf) == pytest.approx(1.0, rel=0.02)
    # A flat curve (no maximum) is just its samples.
    assert _worst(np.full(f.size, 0.05), limit, lf) == pytest.approx(0.5)

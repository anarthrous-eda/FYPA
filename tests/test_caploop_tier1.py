"""Tier-1 closed-form mounted-inductance model (fypa.caploop.tier1).

Closed forms checked against hand-computed values, clamp/fallback paths, and
an end-to-end sanity band on the shared identify fixture (typical 0402 cap
geometry must land in the 0.1-10 nH decade or the units are wrong).
"""
from __future__ import annotations

import math

import pytest

from fypa.caploop.constants import MU0_H_PER_MM, CapLoopSettings
from fypa.caploop.partial import (
    Branch,
    microstrip_h_per_mm,
    mount_loop_h,
    port_mean_radius_mm,
    via_group_local_return_h,
    via_group_loop_h,
)
from fypa.caploop.tier1 import (
    mounted_inductance,
    spreading_closed_form_h,
    via_pair_loop_h,
)
from tests.test_caploop_identify import (
    _directives,
    _identify,
    _standard_cap_project,
)


def test_via_pair_hand_value():
    # h=1 mm, s=1 mm, r=0.15 mm → (μ0/π)·acosh(3.333) ≈ 0.7495 nH
    l = via_pair_loop_h(1.0, 1.0, 0.15)
    expected = (MU0_H_PER_MM / math.pi) * math.acosh(1.0 / 0.3)
    assert l == pytest.approx(expected)
    assert l == pytest.approx(0.7495e-9, rel=1e-3)


def test_via_pair_scales_linearly_with_height():
    assert via_pair_loop_h(2.0, 1.0, 0.15) == \
        pytest.approx(2.0 * via_pair_loop_h(1.0, 1.0, 0.15))


def test_via_pair_clamps_overlapping_barrels():
    # s < 2r would NaN through acosh - clamped to the minimum argument.
    l = via_pair_loop_h(1.0, 0.2, 0.15)
    assert math.isfinite(l) and l > 0.0
    assert l == pytest.approx(
        (MU0_H_PER_MM / math.pi) * math.acosh(1.02))


def test_via_pair_degenerate_geometry_is_zero():
    assert via_pair_loop_h(0.0, 1.0, 0.15) == 0.0
    assert via_pair_loop_h(1.0, 1.0, 0.0) == 0.0


def test_strip_over_a_plane_hand_value():
    # As wide as it is high: Hammerstad and Jensen's f(1) = 6.0000, so
    # (mu0/2 pi) ln(6 + sqrt 5) = 0.2 nH x 2.1085.
    assert microstrip_h_per_mm(0.5, 0.5) == pytest.approx(0.42170e-9, rel=1e-4)
    # Narrow: a round wire of a quarter of the width, ln(8 h / w).
    assert microstrip_h_per_mm(0.1, 10.0) == pytest.approx(
        0.2e-9 * math.log(800.0), rel=1e-3)
    # Very wide: a parallel plate, mu0 h / w.
    assert microstrip_h_per_mm(500.0, 0.5) == pytest.approx(
        MU0_H_PER_MM * 0.5 / 500.0, rel=0.01)


def test_two_pairs_side_by_side_hand_value():
    """Two thin rail wires 1 mm apart facing two return wires 2 mm away:
    (mu0/2 pi) ln(s D / (r p)), with D the diagonal."""
    got = via_group_loop_h([(0, 0, 0.01), (0, 1, 0.01)],
                           [(2, 0, 0.01), (2, 1, 0.01)], 1.0)
    want = 0.2e-9 * math.log(2.0 * math.sqrt(5.0) / (0.01 * 1.0))
    assert got == pytest.approx(want, rel=1e-4)
    # More than half of one pair: neighbours of one net oppose each other.
    one = via_group_loop_h([(0, 0, 0.01)], [(2, 0, 0.01)], 1.0)
    assert 0.5 * one < got < one


def test_one_pair_is_the_exact_formula_whatever_the_drills():
    assert via_group_loop_h([(0, 0, 0.15)], [(1, 0, 0.15)], 2.0) == \
        pytest.approx(via_pair_loop_h(2.0, 1.0, 0.15))
    # Unequal: (mu0/2 pi) acosh((s^2 - a^2 - b^2) / 2ab) = acosh(29.1667).
    assert via_group_loop_h([(0, 0, 0.1)], [(1, 0, 0.15)], 1.0) == \
        pytest.approx(0.2e-9 * math.acosh(0.9675 / 0.03), rel=1e-9)


def test_nets_in_turn_beat_nets_side_by_side():
    d = 0.8
    turn = via_group_loop_h([(0, 0, 0.1), (d, d, 0.1)],
                            [(d, 0, 0.1), (0, d, 0.1)], 1.0)
    side = via_group_loop_h([(0, 0, 0.1), (0, d, 0.1)],
                            [(d, 0, 0.1), (d, d, 0.1)], 1.0)
    assert turn < 0.5 * via_pair_loop_h(1.0, d, 0.1) < side


def test_a_via_drawn_twice_is_one_via():
    one = via_group_loop_h([(0, 0, 0.15)], [(1, 0, 0.15)], 1.0)
    assert via_group_loop_h([(0, 0, 0.15)] * 3, [(1, 0, 0.15)], 1.0) == \
        pytest.approx(one, rel=1e-6)
    assert via_group_local_return_h([(0, 0, 0.15)] * 3, 1.0, 1.0) == \
        pytest.approx(via_group_local_return_h([(0, 0, 0.15)], 1.0, 1.0),
                      rel=1e-6)


def test_vias_with_their_return_round_them():
    # Alone: a coaxial line, (mu0/2 pi) ln(s / r).
    alone = via_group_local_return_h([(0, 0, 0.15)], 2.0, 1.0)
    assert alone == pytest.approx(0.4e-9 * math.log(1.0 / 0.15))
    far = via_group_local_return_h([(0, 0, 0.15), (3, 0, 0.15)], 2.0, 1.0)
    near = via_group_local_return_h([(0, 0, 0.15), (0.5, 0, 0.15)], 2.0, 1.0)
    assert far == pytest.approx(0.5 * alone)
    assert 0.5 * alone < near < alone


def test_large_groups_stay_finite():
    rail = [(0.5 * (i % 50), 1.0 * (i // 50), 0.1) for i in range(1500)]
    ret = [(x, y + 0.5, r) for x, y, r in rail]
    got = via_group_loop_h(rail, ret, 1.0)
    assert 0.0 < got < via_pair_loop_h(1.0, 0.5, 0.1) / 500
    assert 0.0 < via_group_local_return_h(rail, 1.0, 1.0) < 1e-11


@pytest.mark.parametrize(("rail", "ret", "h"), [
    ([], [(1, 0, 0.1)], 1.0), ([(0, 0, 0.1)], [], 1.0),
    ([(0, 0, 0.1)], [(1, 0, 0.1)], 0.0), ([(0, 0, 0.0)], [(1, 0, 0.1)], 1.0),
    ([(0, 0, 0.1)], [(1, 0, 0.1)], -1.0)])
def test_groups_with_nothing_to_work_out_are_zero(rail, ret, h):
    assert via_group_loop_h(rail, ret, h) == 0.0


def test_nets_drawn_on_the_same_spot_stay_finite():
    got = via_group_loop_h([(0, 0, 0.15)], [(0, 0, 0.15)], 1.0)
    assert math.isfinite(got) and got > 0.0


# --- the loop over one plane ----------------------------------------------


def _mount(wide=0.1, gap=2.0, via_x=3.0, depth=4.0, r=0.025):
    ends = ((-gap / 2, 0.0), (gap / 2, 0.0))
    rail, ret = ([Branch(e, (s * via_x, 0.0, r), wide)]
                 for s, e in zip((-1, 1), ends))
    return mount_loop_h(rail, ret, ends, wide, depth)


def test_mounting_is_half_the_textbook_rectangle():
    """A thin loop and its image are one rectangle of round wire, 6 x 8 mm,
    whose inductance is in any handbook (Grover, surface current)."""
    a, b, r = 6.0, 8.0, 0.025
    diag = math.hypot(a, b)
    rectangle = 0.4e-9 * (
        a * math.log(2 * a / r) + b * math.log(2 * b / r) + 2 * diag
        - a * math.asinh(a / b) - b * math.asinh(b / a) - 2 * (a + b))
    got = _mount()
    strip = 2.0 * microstrip_h_per_mm(0.1, 4.0)
    assert got.total_h + strip == pytest.approx(0.5 * rectangle, rel=0.005)
    assert got.total_h == pytest.approx(
        got.escape_rail_h + got.escape_return_h + got.via_h)
    assert got.escape_rail_h == pytest.approx(got.escape_return_h)


def test_wider_shorter_and_shallower_runs_have_less():
    base = _mount().total_h
    assert _mount(wide=0.4).total_h < base
    assert _mount(via_x=2.0).total_h < base
    assert _mount(depth=2.0).total_h < base


@pytest.mark.parametrize("kw", [
    {"depth": 0.0}, {"wide": 0.0}, {"gap": 0.0}, {"gap": 6.0}, {"r": 0.0},
    {"via_x": 0.0, "gap": 0.0}, {"depth": 1e-6}, {"depth": 50.0},
    {"wide": 20.0, "depth": 0.05}])
def test_degenerate_mountings_are_finite_and_not_negative(kw):
    got = _mount(**kw)
    for v in (got.total_h, got.escape_rail_h, got.escape_return_h, got.via_h):
        assert math.isfinite(v) and v >= 0.0


def test_vias_on_both_sides_share_the_run():
    ends = ((-0.25, 0.0), (0.25, 0.0))

    def loop(ys):
        rail, ret = ([Branch((s * 0.5, math.copysign(0.25, y)),
                             (s * 0.5, y, 0.15), 0.5) for y in ys]
                     for s in (-1, 1))
        return mount_loop_h(rail, ret, ends, 0.5, 0.2, 0.1)
    one, two = loop((0.65,)), loop((-0.65, 0.65))
    assert 0.4 * one.total_h < two.total_h < 0.75 * one.total_h


def test_radius_of_a_port_of_several_discs():
    assert port_mean_radius_mm([(3.0, 1.0)], 0.4) == pytest.approx(0.4)
    assert port_mean_radius_mm([(0, 0), (0, 0)], 0.4) == pytest.approx(0.4)
    # Two lines far apart act as one of radius sqrt(r d).
    assert port_mean_radius_mm([(0, 0), (8, 0)], 0.1) == pytest.approx(
        math.sqrt(0.8), rel=1e-3)
    # Overlapping discs: more than one of them, less than one round both.
    assert 0.4 < port_mean_radius_mm([(0, 0), (0.5, 0)], 0.4) < 0.65
    many = [(0.5 * i, 0.5 * j) for i in range(30) for j in range(30)]
    assert 7.5 < port_mean_radius_mm(many, 0.2) < 10.7


def test_only_one_net_runs_through_the_plane_gap():
    """The gap adds the field between that net's barrel and the edge of the
    port. The other net's drill makes no difference to it."""
    ends = ((-0.25, 0.0), (0.25, 0.0))
    h, port = 0.3, 0.4

    def loop(h_cav, crosses, r_rail=0.15, r_ret=0.1):
        rail, ret = [Branch(ends[0], (-0.5, 0.0, r_rail), 0.5)], \
            [Branch(ends[1], (0.5, 0.0, r_ret), 0.5)]
        return mount_loop_h(rail, ret, ends, 0.5, 0.2, h_cav, port,
                            crosses).total_h
    mean = port_mean_radius_mm([(-0.5, 0), (0.5, 0)], port)
    for crosses, r in ((True, 0.15), (False, 0.1)):
        assert loop(h, crosses) - loop(0.0, crosses) == pytest.approx(
            0.5 * MU0_H_PER_MM / math.pi * h * math.log(mean / r))


def test_the_net_on_the_further_plane_runs_through_the_gap():
    """Seen from the other side of the board the planes swap places."""
    import dataclasses

    from fypa.caploop.identify import BOTTOM_LAYER_ID
    cap = _identify(_standard_cap_project())[0]
    thin = dataclasses.replace(cap, vias_rail=tuple(
        dataclasses.replace(v, drill_mm=0.1) for v in cap.vias_rail))
    cav = thin.cavity
    swapped = dataclasses.replace(cav, z_rail_mm=cav.z_return_mm,
                                  z_return_mm=cav.z_rail_mm)

    def via(cavity, layer):
        return mounted_inductance(dataclasses.replace(
            thin, cavity=cavity, mount_layer_id=layer)).via_loop_h
    top = thin.mount_layer_id
    assert cav.z_rail_mm > cav.z_return_mm      # so the thin rail vias cross
    assert via(cav, top) > via(swapped, top)
    assert via(cav, top) == pytest.approx(via(swapped, BOTTOM_LAYER_ID))
    assert via(swapped, top) == pytest.approx(via(cav, BOTTOM_LAYER_ID))


def test_a_saved_coupling_factor_is_not_used():
    """Projects saved before the coupling was worked out from positions
    carry k = 0.8 (or the user's own). It is skipped, not applied."""
    saved = {"mutual_coupling_factor": 0.8, "far_plane_warn_mm": 0.6}
    got = CapLoopSettings.from_dict(saved)
    assert got == CapLoopSettings(far_plane_warn_mm=0.6)
    assert "mutual_coupling_factor" not in got.to_dict()


def test_spreading_hand_value():
    # Two-port form: h=0.3 mm, r_port=0.5, r_far=5 → (μ0·0.3/π)·ln(10)
    l = spreading_closed_form_h(0.3, 0.5, 5.0)
    assert l == pytest.approx(
        (MU0_H_PER_MM * 0.3 / math.pi) * math.log(10.0))
    assert l == pytest.approx(0.2763e-9, rel=1e-3)


def test_spreading_matches_via_pair_form():
    # Both are the same 2-D Laplace problem with two line sources, so for
    # s >> r the cavity spreading term and a via pair of length h agree.
    h, s, r = 0.3, 10.0, 0.3
    assert spreading_closed_form_h(h, r, s) == pytest.approx(
        via_pair_loop_h(h, s, r), rel=0.01)


def test_spreading_degenerate_radii():
    assert spreading_closed_form_h(0.3, 0.5, 0.5) == 0.0
    assert spreading_closed_form_h(0.3, 2.0, 1.0) == 0.0
    assert spreading_closed_form_h(0.0, 0.5, 5.0) == 0.0


# --- end-to-end on the identify fixture -----------------------------------


def test_mounted_inductance_typical_geometry_in_nh_band():
    cap = _identify(_standard_cap_project(),
                    metadata_directives=_directives())[0]
    res = mounted_inductance(cap)
    assert not res.is_fallback
    assert 0.1e-9 <= res.total_h <= 10e-9
    assert res.total_h == pytest.approx(
        res.escape_rail_h + res.escape_return_h
        + res.via_loop_h + res.spread_cf_h)
    # Fixture geometry: clusters at x≈∓0.975 → s≈1.95 mm; 4 escapes of
    # 0.3 mm drill → r=0.15; h_cav=0.3, and the top dielectric is 0.2 mm
    # thick, so depth=0.2 → h_via = 0.35.
    assert res.s_mm == pytest.approx(1.95)
    assert res.r_eff_mm == pytest.approx(0.15)
    assert res.h_via_mm == pytest.approx(0.35)
    assert res.n_pairs == 2


def test_mounted_inductance_single_via_is_larger():
    import dataclasses
    cap = _identify(_standard_cap_project())[0]

    def apart(vias):
        """The fixture draws the second hole across the first."""
        first, second = vias
        return first, dataclasses.replace(
            second, x_mm=second.x_mm * 1.4 / 1.05)
    cap = dataclasses.replace(cap, vias_rail=apart(cap.vias_rail),
                              vias_return=apart(cap.vias_return))
    both = mounted_inductance(cap)
    single = mounted_inductance(
        dataclasses.replace(cap, vias_rail=cap.vias_rail[:1],
                            vias_return=cap.vias_return[:1]))
    assert both.is_spread and single.is_spread
    assert single.via_loop_h > both.via_loop_h
    assert single.total_h - single.spread_cf_h > both.total_h - both.spread_cf_h


def test_overlapping_vias_are_done_with_straight_strips():
    """The fixture as it is: the current cannot be let spread, and the answer
    says so."""
    res = mounted_inductance(_identify(_standard_cap_project())[0])
    assert not res.is_spread and not res.is_fallback


def test_mounted_inductance_without_pad_outlines():
    """An importer with no outlines: the run is laid in from the vias."""
    import dataclasses
    cap = _identify(_standard_cap_project())[0]
    assert cap.body_ends == (pytest.approx((-0.2, 0.0)),
                             pytest.approx((0.2, 0.0)))
    bare = dataclasses.replace(
        cap, body_ends=None, body_width_mm=None,
        vias_rail=tuple(dataclasses.replace(v, entry_xy=None, width_mm=None)
                        for v in cap.vias_rail),
        vias_return=tuple(dataclasses.replace(v, entry_xy=None, width_mm=None)
                          for v in cap.vias_return))
    got, full = mounted_inductance(bare), mounted_inductance(cap)
    assert not got.is_fallback
    assert 0.3 * full.total_h < got.total_h < 1.5 * full.total_h


def test_mounted_inductance_with_a_missing_drill():
    import dataclasses
    cap = _identify(_standard_cap_project())[0]
    odd = dataclasses.replace(cap, vias_rail=(
        dataclasses.replace(cap.vias_rail[0], drill_mm=0.0),
        *cap.vias_rail[1:]))
    assert mounted_inductance(odd).total_h == pytest.approx(
        mounted_inductance(cap).total_h)


def test_mounted_inductance_fallback_without_cavity():
    cap = _identify(_standard_cap_project(), net_layer_shapes=None)[0]
    settings = CapLoopSettings()
    res = mounted_inductance(cap, settings)
    assert res.is_fallback
    assert res.total_h == pytest.approx(settings.fallback_via_loop_nh * 1e-9)


def test_mounted_inductance_target_shrinks_spreading():
    # The fixture SINK sits 5√2 mm away ≈ default 5 mm - move it closer via
    # a nearer directive and the closed-form spreading term must shrink.
    near = _directives()
    for d in near:
        for t in d["terminals"].values():
            for p in t["pins"]:
                p["x_mm"], p["y_mm"] = 2.0, 0.0
    cap_near = _identify(_standard_cap_project(),
                         metadata_directives=near)[0]
    cap_far = _identify(_standard_cap_project())[0]  # default r_far = 5 mm
    assert mounted_inductance(cap_near).spread_cf_h < \
        mounted_inductance(cap_far).spread_cf_h

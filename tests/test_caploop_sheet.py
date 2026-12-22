"""A capacitor's current free to spread over its pads (fypa.caploop.sheet).

Against hand values here; against FastHenry and surface currents in
``test_study_ac_references.py``.
"""
from __future__ import annotations

import dataclasses
import math

import pytest

from fypa.caploop import sheet
from fypa.caploop.constants import MU0_H_PER_MM
from fypa.caploop.partial import Branch, microstrip_h_per_mm
from fypa.caploop.tier1 import mounted_inductance
from studies import fasthenry_cases as fh

K = MU0_H_PER_MM / (2.0 * math.pi)
SIDE = next(c for c in fh.MOUNT if c.name == "side_0.2")


def _loop(vias=((1.0, 0.0),), *, pad=(0.6, 0.6), gap=0.5, trace=0.3, r=0.15,
          depth=0.2, land=0.25, turn=0.0, move=(0.0, 0.0), flip=1.0, **more):
    """A mirrored pair of pads, each with its own copy of ``vias``."""
    c, s = math.cos(turn), math.sin(turn)

    def at(x, y):
        y *= flip
        return (move[0] + c * x - s * y, move[1] + s * x + c * y)
    x0, x1, half = gap / 2, gap / 2 + pad[0], pad[1] / 2
    sides, pads = [], []
    for sign in (-1, 1):
        sides.append([Branch(
            at(sign * min(max(x, x0), x1), min(max(y, -half), half)),
            (*at(sign * x, y), r), trace) for x, y in vias])
        pads.append([tuple(at(sign * a, b) for a, b in (
            (x0, -half), (x1, -half), (x1, half), (x0, half)))])
    return sheet.sheet_loop_h(
        *sides, tuple(pads), ([land] * len(vias),) * 2,
        (at(-x0, 0.0), at(x0, 0.0)), pad[1], depth, **more)


def _h(*args, **kw) -> float:
    loop = _loop(*args, **kw)
    assert loop is not None
    assert loop.total_h == pytest.approx(
        loop.escape_rail_h + loop.escape_return_h + loop.via_h)
    assert min(loop.escape_rail_h, loop.escape_return_h, loop.via_h) >= 0.0
    return loop.total_h


def test_a_longer_trace_adds_what_the_formula_says():
    """Two millimetres on both sides, far from pads and vias' ends. The mesh
    is coarse on a long trace: high, by 3 % on a fine one and 6 % on this."""
    near, far = _h(((3.0, 0.0),)), _h(((5.0, 0.0),))
    assert 1.0 < (far - near) / (4.0 * microstrip_h_per_mm(0.3, 0.2)) < 1.08


def test_the_current_squeezes_into_a_via():
    """In a pad much wider than its height above the plane the current closes
    in on the via as in a sheet: halving the hole adds K h ln 2 a side. A
    straight strip has nothing of it."""
    pad = {"pad": (3.0, 3.0), "gap": 1.0, "depth": 0.05, "land": 0.45}
    small, big = (_loop(((2.0, 0.0),), r=r, **pad) for r in (0.2, 0.4))
    assert small is not None and big is not None
    assert small.escape_rail_h - big.escape_rail_h == pytest.approx(
        K * 0.05 * math.log(2.0), rel=0.15)


def test_the_answer_settles_from_above(monkeypatch):
    def errors(vias, **kw):
        got = []
        for share, most in ((0.3, 250), (0.18, 500), (0.1, 2500)):
            monkeypatch.setattr(sheet, "EDGE_SHARE", share)
            monkeypatch.setattr(sheet, "MAX_TRIANGLES", most)
            sheet._known_loop.cache_clear()
            got.append(_h(vias, **kw))
        return [g / got[-1] - 1.0 for g in got]
    try:
        for vias in (((0.55, 0.8),), ((0.55, 0.0),)):
            coarse, used, _ = errors(vias)
            assert -0.002 < used < 0.04 and used < coarse + 0.002
    finally:
        sheet._known_loop.cache_clear()


def test_where_and_which_way_makes_no_difference_and_costs_nothing():
    vias = ((0.55, 0.8), (1.3, 0.1))
    first = _h(vias)
    done = sheet._known_loop.cache_info().misses
    assert _h(vias, turn=math.pi / 2, move=(40.0, -7.0)) == first
    assert _h(vias, turn=math.pi, move=(-3.0, 90.0)) == first
    assert sheet._known_loop.cache_info().misses == done
    # On the other side of the board: a mirror image, which is meshed anew.
    assert _h(vias, flip=-1.0) == pytest.approx(first, rel=0.01)
    assert _h(vias, turn=0.7) == pytest.approx(first, rel=0.01)


def test_every_via_helps():
    one, two, three = (_h(v) for v in (
        ((0.55, 0.7),), ((0.55, 0.7), (0.55, -0.7)),
        ((0.55, 0.7), (0.55, -0.7), (1.2, 0.0))))
    assert 0.5 * one < two < one
    assert three < two


def test_a_via_drawn_twice_is_one_via():
    assert _h(((1.0, 0.0), (1.0, 0.0))) == _h(((1.0, 0.0),))


def test_thick_copper_has_less():
    """A 0.2 mm trace 0.2 mm over the plane, 35 um thick: Hammerstad and
    Jensen have it 0.0459 mm wider."""
    grow = sheet.edge_growth_mm(0.2, 0.2, 0.035)
    assert 2.0 * grow == pytest.approx(0.0459, abs=2e-4)
    assert sheet.edge_growth_mm(0.2, 0.2, 0.0) == 0.0
    kw = {"trace": 0.2, "land": 0.25}
    flat, thick = (_h(((2.5, 0.0),), copper_mm=t, **kw) for t in (0.0, 0.035))
    assert 0.90 < thick / flat < 0.97


def test_the_plane_pair_adds_the_crossing_barrel_only():
    vias = ((0.55, 0.0),)
    base = _h(vias)
    # One barrel crosses the gap out to the port: two discs of 0.4, 1.1 apart,
    # which act as one of about sqrt(0.4 x 1.1).
    gap = _h(vias, h_cross_mm=0.3, port_radius_mm=0.4) - base
    assert gap == pytest.approx(
        K * 0.3 * math.log(math.sqrt(0.4 * 1.1) / 0.15), rel=0.05)
    # In the plane's own thickness the field stops at the hole's edge.
    both = _h(vias, h_cross_mm=0.3, port_radius_mm=0.4, plane_mm=0.035)
    assert both - base - gap == pytest.approx(
        K * 0.035 * math.log(0.4 / 0.15), rel=1e-3)


@pytest.mark.parametrize("bad", [
    {"vias": ((1.0, 0.0), (1.1, 0.0))},               # holes that overlap
    {"vias": ((0.1, 0.0),)},                          # the two sides meet
    {"vias": tuple((0.5 + 0.4 * k, 0.0) for k in range(9))},     # too many
    {"vias": ()}, {"depth": 0.0}, {"gap": 0.0}])
def test_copper_it_cannot_do_is_left_to_the_strips(bad):
    assert _loop(**bad) is None


@pytest.mark.parametrize("lost", [
    {"pad_outlines": None}, {"body_ends": None}, {"pad_outlines": ((), ())}])
def test_the_strips_take_over(lost):
    cap = SIDE.instance()
    full = mounted_inductance(cap)
    rest = mounted_inductance(dataclasses.replace(cap, **lost))
    assert full.is_spread and not rest.is_spread and not rest.is_fallback
    assert rest.total_h == pytest.approx(full.total_h, rel=0.2)


def test_spreading_is_what_a_via_beside_a_pad_needed():
    """The straight strip charged it for a detour: 12 % high."""
    cap = SIDE.instance()
    spread = mounted_inductance(cap)
    strips = mounted_inductance(dataclasses.replace(cap, pad_outlines=None))
    assert 0.90 < spread.total_h / strips.total_h < 0.97

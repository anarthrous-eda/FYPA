"""A plain via feeds its current round its drill circle and reads the mean
potential there (``Connection.hollow``), instead of holding the circle at one
potential. Accuracy against 3D is in ``test_study_elmer.py``; this file holds
the parts of the model that a wrong answer has come from, or could."""
from __future__ import annotations

import numpy as np
import pytest
from shapely.geometry import Point, box

from fypa import selfcheck
from fypa.altium import loader as L
from fypa.validation import core
from pdnsolver import problem as P
from pdnsolver import solver as S

TOP, BOTTOM = 1, 2
Z = {TOP: 0.0, BOTTOM: 1.5}


def _via(layers, x=0.0, y=0.0, drill=0.3, **site):
    kind = site.pop("kind", "through")
    return L._coupling_networks(
        [L._ViaSite(x_mm=x, y_mm=y, span=(TOP, BOTTOM), net_index=0,
                    drill_diameter_mm=drill, kind=kind, **site)],
        {(TOP, 0): layers[0], (BOTTOM, 0): layers[1]}, Z,
        plating_thickness_mm=0.025)


def _amps(solved, record, x=0.0, y=0.0):
    """As the Vias tab reads it: across the hop, at the via's centre."""
    return abs(solved.v_at(0, x, y) - solved.v_at(1, x, y)) / record["resistance_ohm"]


@pytest.fixture
def indexers(monkeypatch):
    """Every NodeIndexer the solver builds, in order."""
    made = []
    real = S.NodeIndexer.create.__func__

    def create(cls, *a, **k):
        made.append(real(cls, *a, **k))
        return made[-1]
    monkeypatch.setattr(S.NodeIndexer, "create", classmethod(create))
    return made


def _strips():
    return core.layer(box(-6, -1, 1, 1), "T"), core.layer(box(-1, -1, 6, 1), "B")


def _strip_drive(top, bot, amps=1.0):
    return core.drive([(top, box(-6, -1, -5, 1))], [(bot, box(5, -1, 6, 1))], amps)


@pytest.mark.parametrize(("site", "hollow"), [
    ({}, True),
    ({"kind": "pth"}, False),                                     # a pin in it
    ({"ipc4761_via_type": 9, "fill_material": "Copper"}, False),  # filled
    ({"drill": 0.05}, False),                                     # plated shut
])
def test_only_a_hole_is_hollow(site, hollow):
    nets, _records = _via(_strips(), **site)
    assert [c.hollow for c in nets[0].connections] == [hollow, hollow]


@pytest.mark.parametrize("mesh_size", [None, 0.15, 0.05])
def test_the_one_via_carries_all_of_the_current(mesh_size, indexers):
    """Read at the centre vertex, whatever the mesh inside the circle."""
    top, bot = _strips()
    nets, records = _via((top, bot))
    solved = core.solve([top, bot], [*nets, _strip_drive(top, bot)], mesh_size)
    assert len(indexers[-1].rings) == 2
    assert _amps(solved, records[0]) == pytest.approx(1.0, abs=1e-6)
    assert selfcheck.check_solution(solved.solution).status == selfcheck.OK


def test_uneven_mesh_inside_the_circle(indexers):
    """Copper so narrow round the via that the mesher refines it, inside the
    circle too. Weights by arc length read such a via 0.8 % high."""
    top = core.layer(Point(0, 0).buffer(0.17).union(box(-3, -0.05, 0, 0.05)), "T")
    bot = core.layer(Point(0, 0).buffer(0.17).union(box(0, -0.05, 3, 0.05)), "B")
    nets, records = _via((top, bot))
    solved = core.solve([top, bot], [*nets, core.drive(
        [(top, box(-3, -0.05, -2.8, 0.05))], [(bot, box(2.8, -0.05, 3, 0.05))])])
    assert len(indexers[-1].rings) == 2
    assert _amps(solved, records[0]) == pytest.approx(1.0, abs=1e-6)


@pytest.mark.parametrize("off", [0.0, 0.004, 0.05])
def test_point_terminal_inside_the_circle(off, indexers):
    """A terminal with no pad outline that lands inside the drill circle, on
    its centre or beside it. The centre would no longer read the mean, so the
    via keeps the one-potential patch. (This read 3.03 A for 1.82 A.)"""
    top, bot = _strips()
    nets, records = _via((top, bot))
    a, b = P.NodeID(), P.NodeID()
    feed = P.Network(
        [P.Connection(layer=top, point=Point(off, 0), node_id=a),
         P.Connection(layer=bot, point=box(5, -1, 6, 1).centroid, node_id=b,
                      region=box(5, -1, 6, 1))],
        [P.CurrentSource(f=b, t=a, current=1.0)])
    solved = core.solve([top, bot], [*nets, feed])
    assert len(indexers[-1].rings) == 1            # the bottom end only
    assert _amps(solved, records[0]) == pytest.approx(1.0, abs=1e-6)
    assert selfcheck.check_solution(solved.solution).status == selfcheck.OK


@pytest.mark.parametrize("pad", [box(-0.5, -0.5, 0.5, 0.5), box(-0.8, -0.5, 0.05, 0.5)])
def test_via_in_or_across_a_pad(pad, indexers):
    """In a pad the via is part of it; across a pad's edge it keeps the
    one-potential patch."""
    top, bot = _strips()
    nets, _records = _via((top, bot))
    solved = core.solve([top, bot], [*nets, core.drive(
        [(top, pad)], [(bot, box(5, -1, 6, 1))])])
    assert len(indexers[-1].rings) == 1
    assert selfcheck.check_solution(solved.solution).status == selfcheck.OK


def test_overlapping_drills_keep_the_patch(indexers):
    top, bot = _strips()
    nets, _ = _via((top, bot))
    more, _ = _via((top, bot), x=0.2)
    core.solve([top, bot], [*nets, *more, _strip_drive(top, bot)])
    assert not indexers[-1].rings


@pytest.mark.parametrize("available, cache", [(2 << 30, True), ((2 << 30) - 1, False)])
def test_value_only_resolve_keeps_the_rings(indexers, monkeypatch, available, cache):
    """Both cached and uncached via attachments must give identical feeds."""
    monkeypatch.setattr(S, "_available_memory", lambda: available)
    top, bot = _strips()
    solved = []
    S.free_mesh_assembly_cache()
    for amps in (1.0, 2.0):
        nets, records = _via((top, bot))
        prob = P.Problem(layers=[top, bot], networks=[*nets, _strip_drive(top, bot, amps)])
        solved.append(_amps(core.Solved(S.solve(prob), [top, bot]), records[0]))
    if cache:
        assert indexers[1]._attachments is indexers[0]._attachments is not None
    else:
        assert indexers[1]._attachments is indexers[0]._attachments is None
    assert [len(i.rings) for i in indexers] == [2, 2]
    assert solved == pytest.approx([1.0, 2.0], abs=1e-6)


def test_hop_stamp_is_symmetric_and_conserves_current():
    hops = [(np.array([0, 1, 2, 5]), np.array([0.5, 0.3, 0.2, -1.0]), 4.0),
            (np.array([3, 4, 6, 7]), np.array([0.6, 0.4, -0.5, -0.5]), 2.0)]
    m = np.zeros((8, 8))
    np.add.at(m, S._ring_hop_stamps(hops)[:2], S._ring_hop_stamps(hops)[2])
    assert np.array_equal(m, m.T)
    assert m.sum(axis=1) == pytest.approx(np.zeros(8), abs=1e-12)
    v = np.arange(8.0) ** 2
    # 4 S across the first hop's means: (0.5*0 + 0.3*1 + 0.2*4) - 25.
    assert (m @ v)[5] == pytest.approx(4.0 * (1.1 - 25.0))


def test_a_wrong_via_resistance_is_still_caught():
    """The self-check takes the hop's current off the ring vertex by vertex."""
    import dataclasses
    top, bot = _strips()
    nets, _ = _via((top, bot))
    solved = core.solve([top, bot], [*nets, _strip_drive(top, bot)])
    hop = nets[0].elements[0]
    nets[0].elements[0] = dataclasses.replace(hop, resistance=hop.resistance * 1.001)
    check = selfcheck.check_solution(solved.solution)
    assert check.status == selfcheck.WARN
    assert any("via or series resistor" in s for s in check.issues)

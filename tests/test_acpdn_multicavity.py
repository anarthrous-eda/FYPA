"""Phase 6: a rail spread over two plane pairs, joined by vias."""
from __future__ import annotations

import math

import numpy as np
import pytest
import shapely.geometry as g

from fypa.acpdn.cavity import Physics
from fypa.acpdn.rail import CapInput, CavityInput, LinkInput, PortInput, \
    RailInputs, analyse
from fypa.acpdn.setup import Probe, RailAc
from fypa.acpdn.vrm import VrmModel


def _inputs(link_l_h: float | None):
    """Regulator on pair A (layers 3/2), load on pair B (5/4), the two
    overlapping in the middle where a via cluster joins them."""
    a = CavityInput(key=(3, 2), name="A", shape=g.box(0, 0, 30, 20),
                    physics=Physics(h_mm=0.1), z_rail_mm=0.3,
                    z_return_mm=0.2)
    b = CavityInput(key=(5, 4), name="B", shape=g.box(20, 0, 50, 20),
                    physics=Physics(h_mm=0.1), z_rail_mm=0.7,
                    z_return_mm=0.6)
    probe = Probe(name="U1")
    probes = [(probe, PortInput("U1", ((45.0, 10.0),), 0.3,
                                cavity_key=(5, 4)))]
    vrm = PortInput("VR1", ((5.0, 10.0),), 0.3, cavity_key=(3, 2))
    caps = [CapInput("C1", 10e-6, 0.5e-9, 0.01, l_mount_h=0.3e-9,
                     port_xys=((8.0, 10.0),), attach_key=(3, 2)),
            CapInput("C2", 100e-9, 0.4e-9, 0.03, l_mount_h=0.3e-9,
                     port_xys=((43.0, 10.0),), attach_key=(5, 4))]
    links = [] if link_l_h is None else [
        LinkInput((3, 2), (5, 4), ((25.0, 10.0), (25.0, 11.0)), 0.3,
                  link_l_h, n_vias=2)]
    return RailInputs("VCC", 1.0, caps, probes, vrm, a, cavities=[a, b],
                      links=links), probe


def _rail_ac(level):
    r = RailAc(rail="VCC", level=level)
    r.vrm = VrmModel(kind="rl", r_ohm=0.002, l_h=1e-9, assumed=False)
    return r


@pytest.mark.parametrize("level", ["quasi", "plane"])
def test_link_joins_the_regulator_to_the_far_plane_pair(level):
    inp, probe = _inputs(0.2e-9)
    res = analyse(inp, _rail_ac(level))
    assert res.cavity_set is not None and len(res.cavity_set.models) == 2
    z1k = abs(res.curve(probe.id).z[0])
    # Regulator 2 mΩ plus the planes' own resistance (two pairs, a few mΩ).
    assert 0.002 < z1k < 0.02
    assert not any("not connected" in n for n in res.notes)
    assert any("spans 2 plane pairs" in n for n in res.notes)


def test_without_a_link_the_far_pair_is_flagged():
    inp, probe = _inputs(None)
    res = analyse(inp, _rail_ac("quasi"))
    assert abs(res.curve(probe.id).z[0]) > 1.0     # plane C and C2 only
    assert any("not connected to the regulator" in n for n in res.notes)


def test_link_inductance_shows_at_high_frequency():
    lo, _ = _inputs(0.05e-9)
    hi, _ = _inputs(5e-9)
    r_lo = analyse(lo, _rail_ac("quasi"))
    r_hi = analyse(hi, _rail_ac("quasi"))
    f_i = int(np.argmin(abs(r_lo.freqs_hz - 3e6)))
    assert abs(r_hi.curves[0].z[f_i]) > abs(r_lo.curves[0].z[f_i])


def test_map_is_drawn_on_the_probes_pair():
    from fypa.acpdn.rail import map_field
    inp, probe = _inputs(0.2e-9)
    res = analyse(inp, _rail_ac("plane"))
    v = map_field(res, probe.id, 10e6)
    assert v is not None
    assert v.size == res.cavity.mesh.n_nodes
    assert res.cavity is res.cavity_set.models[1]
    assert math.isfinite(float(np.nanmax(v)))

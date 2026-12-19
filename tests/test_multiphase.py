"""Multi-phase SMPS: one regulator, one voltage equation, N phases sharing
the output current equally (``VoltageRegulator.share`` + phase legs).

The solver-level test builds a two-phase 5 V -> 1 V buck by hand; the
annotation tests check that ``PDN_PHASE_NETS`` binds each phase's PATH parts
and produces that element.
"""
from __future__ import annotations

import numpy as np
import pytest
from shapely.geometry import MultiPolygon, Point, box

from pdnsolver import mesh as M
from pdnsolver import problem as P
from pdnsolver import solver as S

_CU = 5.95e4 * 0.035
_I_LOAD = 10.0
_D = 0.2            # 1 V out of 5 V
_R_HS = 0.1         # large, so the HS drop reads cleanly


def _layer(x0, y0, x1, y1, name):
    return P.Layer(shape=MultiPolygon([box(x0, y0, x1, y1)]), name=name,
                   conductance=_CU)


@pytest.fixture(scope="module")
def two_phase():
    vin = _layer(0, 0, 30, 5, "VIN")
    gnd = _layer(0, 10, 30, 15, "GND")
    out = _layer(0, 20, 30, 25, "OUT")
    sw_a = _layer(0, 30, 6, 33, "SW_A")
    sw_b = _layer(20, 30, 26, 33, "SW_B")

    def conn(layer, x, y):
        n = P.NodeID()
        return P.Connection(layer=layer, point=Point(x, y), node_id=n), n

    nets = []
    c1, sp = conn(vin, 0.5, 2.5)
    c2, sn = conn(gnd, 0.5, 12.5)
    nets.append(P.Network(connections=[c1, c2],
                          elements=[P.VoltageSource(p=sp, n=sn, voltage=5.0)]))
    # High-side FETs, VIN -> each switch node.
    hs = {}
    for name, sw, x in (("A", sw_a, 2.5), ("B", sw_b, 22.5)):
        ca, a = conn(vin, x, 4.5)
        cb, b = conn(sw, x, 31.0)
        nets.append(P.Network(connections=[ca, cb], elements=[
            P.Resistor(a=a, b=b, resistance=_R_HS)]))
        hs[name] = ((x, 4.5), (x, 31.0))
    # The regulator: element on phase A's inductor (SW_A -> OUT), phase B's
    # inductor as a leg, each low-side FET a leg from GND, all at 1/2.
    conns, nodes = [], {}
    for key, layer, x, y in (("vp", out, 2.5, 20.5), ("vn", gnd, 2.5, 14.5),
                             ("sf", sw_a, 3.5, 31.0), ("st", gnd, 3.5, 14.5),
                             ("b_f", sw_b, 23.5, 31.0), ("b_t", out, 23.5, 20.5),
                             ("lsa_f", gnd, 4.5, 14.5), ("lsa_t", sw_a, 4.5, 31.0),
                             ("lsb_f", gnd, 24.5, 14.5), ("lsb_t", sw_b, 24.5, 31.0)):
        c, n = conn(layer, x, y)
        conns.append(c)
        nodes[key] = n
    ls = (1.0 - _D) / 2
    reg = P.VoltageRegulator(
        v_p=nodes["vp"], v_n=nodes["vn"], s_f=nodes["sf"], s_t=nodes["st"],
        voltage=1.0, gain=_D, input_gain=1.0, share=0.5,
        switch_legs=((nodes["b_f"], nodes["b_t"], 0.5),
                     (nodes["lsa_f"], nodes["lsa_t"], ls),
                     (nodes["lsb_f"], nodes["lsb_t"], ls)))
    nets.append(P.Network(connections=conns, elements=[reg]))
    c1, lf = conn(out, 29.5, 22.5)
    c2, lt = conn(gnd, 29.5, 12.5)
    nets.append(P.Network(connections=[c1, c2], elements=[
        P.CurrentSource(f=lf, t=lt, current=_I_LOAD)]))
    prob = P.Problem(layers=[vin, gnd, out, sw_a, sw_b], networks=nets,
                     project_name="two-phase")
    sol = S.solve(prob, mesher_config=M.Mesher.Config(maximum_size=0.5))
    assert sol.solver_info.residual_norm < 1e-6
    return sol, hs


def _v(sol, layer_index, xy):
    ls = sol.layer_solutions[layer_index]
    xys = np.asarray(ls.meshes[0]._source_xys, dtype=np.float64)
    vals = np.asarray(ls.potentials[0].values, dtype=np.float64)
    i = np.argmin((xys[:, 0] - xy[0]) ** 2 + (xys[:, 1] - xy[1]) ** 2)
    return float(vals[i])


def test_the_phases_share_the_output_current_equally(two_phase):
    """Each high-side FET carries D x I / 2: half the input current."""
    sol, hs = two_phase
    sw_index = {"A": 3, "B": 4}
    for name, (vin_xy, sw_xy) in hs.items():
        i_hs = (_v(sol, 0, vin_xy) - _v(sol, sw_index[name], sw_xy)) / _R_HS
        assert i_hs == pytest.approx(_D * _I_LOAD / 2, rel=0.02), name


def test_one_voltage_equation_holds_the_output(two_phase):
    sol, _hs = two_phase
    v_out = _v(sol, 2, (2.5, 20.5)) - _v(sol, 1, (2.5, 14.5))
    assert v_out == pytest.approx(1.0, abs=1e-9)


# --- PDN_PHASE_NETS on a schematic controller ------------------------------------

# Nets: 0 GND, 1 VIN, 2 SW_A, 3 SW_B, 4 VOUT
_NETS = ("GND", "VIN", "SW_A", "SW_B", "VOUT")


def _two_phase_proj(*, reg_extra=None, drop_lb=False):
    """A 12 V -> 5 V two-phase buck: controller U2 with PDN_PHASE_NETS,
    and per phase a high-side FET, a low-side FET and an inductor."""
    from fypa.altium.extract import RawNet, RawSchComponent
    from tests.test_smps_external_path import _minimal_proj, _pad, _pcb

    reg = {"PDN_ROLE": "REGULATOR", "PDN_REGULATOR_TYPE": "SMPS",
           "PDN_REGULATOR_EFFICIENCY": "1", "PDN_V": "5",
           "PDN_SMPS_TOPOLOGY": "BUCK", "PDN_PHASE_NETS": "SW_A, SW_B",
           "PDN_IN_P_NET": "VIN", "PDN_IN_N_NET": "GND",
           "PDN_OUT_P_NET": "VOUT", "PDN_OUT_N_NET": "GND"}
    reg.update(reg_extra or {})
    fet = {"PDN_ROLE": "PATH", "PDN_R": "10m",
           "PDN_P_PINS": "3", "PDN_N_PINS": "2"}
    parts = [("J1", {"PDN_ROLE": "SOURCE", "PDN_V": "12", "PDN_P_NET": "VIN",
                     "PDN_N_NET": "GND"}, ("1", "2")),
             ("U2", reg, ("1", "2", "3", "4"))]
    # (designator, params, pins -> nets)
    stage = []
    for ph, sw in (("A", 2), ("B", 3)):
        stage += [(f"QH{ph}", dict(fet), {"1": 0, "2": sw, "3": 1}),
                  (f"QL{ph}", dict(fet), {"1": 0, "2": 0, "3": sw}),
                  (f"L{ph}", {"PDN_ROLE": "PATH", "PDN_R": "4m"},
                   {"1": sw, "2": 4})]
    if drop_lb:
        stage = [s for s in stage if s[0] != "LB"]
    sch = [RawSchComponent(designator=d, schdoc_name="Pwr.SchDoc",
                           parameters=params, pin_designators=pins)
           for d, params, pins in parts]
    sch += [RawSchComponent(designator=d, schdoc_name="Pwr.SchDoc",
                            parameters=params, pin_designators=tuple(pins))
            for d, params, pins in stage]
    names = [d for d, _p, _n in parts] + [d for d, _p, _n in stage]
    pads = [_pad(0, "1", 1), _pad(0, "2", 0),
            _pad(1, "1", 1), _pad(1, "2", 0), _pad(1, "3", 4),
            _pad(1, "4", 0)]
    for ci, (_d, _p, pins) in enumerate(stage, start=2):
        pads += [_pad(ci, pin, net) for pin, net in pins.items()]
    return _minimal_proj(nets=tuple(RawNet(n) for n in _NETS),
                         sch_components=tuple(sch),
                         pcb_components=tuple(_pcb(d, i)
                                              for i, d in enumerate(names)),
                         pads=tuple(pads))


def test_phase_nets_bind_one_element_and_a_leg_per_other_phase():
    from fypa.altium.annotations import (
        RegulatorSpec,
        ResistorSpec,
        parse_annotations,
    )

    result = parse_annotations(_two_phase_proj(), enabled_layers=[1])
    assert result.ok, result.errors
    (reg,) = [d for d in result.directives if isinstance(d, RegulatorSpec)]
    assert reg.phase_nets == ("SW_A", "SW_B")
    assert reg.phase_share == pytest.approx(0.5)
    assert reg.cut_resistance == pytest.approx(0.004)    # LA's DCR
    legs = {leg.designator: leg for leg in reg.switch_path_legs}
    assert legs["LB"].kind == "phase"
    assert legs["LB"].coeff == pytest.approx(0.5)
    assert legs["LB"].resistance == pytest.approx(0.004)
    # LB's leg runs from its switch node to the output.
    assert {p.net_index for p in legs["LB"].p.pins} == {3}
    assert {p.net_index for p in legs["LB"].n.pins} == {4}
    # Each low-side FET freewheels (1 - D) of its phase's half.
    for name in ("QLA", "QLB"):
        assert legs[name].kind == "ls_in"
        assert legs[name].coeff == pytest.approx((1 - 5 / 12) / 2)
    bridges = {d.designator for d in result.directives
               if isinstance(d, ResistorSpec)}
    assert {"QHA", "QHB"} <= bridges


def test_phase_nets_problems_are_errors():
    from fypa.altium.annotations import parse_annotations

    cases = [
        ({"PDN_PHASE_NETS": "SW_A"}, "two or more"),
        ({"PDN_SMPS_TOPOLOGY": "BUCKBOOST"}, "BUCK or BOOST"),
        ({"PDN_SW1_NET": "SW_B"}, "replaces PDN_SW1_NET"),
    ]
    for extra, words in cases:
        result = parse_annotations(_two_phase_proj(reg_extra=extra),
                                   enabled_layers=[1])
        assert any(words in e for e in result.errors), (extra, result.errors)
    result = parse_annotations(_two_phase_proj(drop_lb=True),
                               enabled_layers=[1])
    assert any("no PATH part joins phase SW_B" in e for e in result.errors)


def test_adaptive_retune_keeps_each_phases_share():
    """A gain retune recomputes the low-side legs at 1/N and leaves the
    phase leg's 1/N alone."""
    from fypa.altium.annotations import RegulatorSpec, parse_annotations
    from fypa.altium.loader import _replace_regulator_gains

    result = parse_annotations(_two_phase_proj(), enabled_layers=[1])
    (reg,) = [d for d in result.directives if isinstance(d, RegulatorSpec)]
    loaded = type("L", (), {})()
    loaded.annotations = result
    _replace_regulator_gains(loaded, {(reg.designator, reg.channel_index): 0.5})
    (reg,) = [d for d in result.directives if isinstance(d, RegulatorSpec)]
    legs = {leg.designator: leg.coeff for leg in reg.switch_path_legs}
    assert legs["QLA"] == pytest.approx(0.25)
    assert legs["LB"] == pytest.approx(0.5)


def test_two_supplies_on_the_same_points_are_refused():
    """One REGULATOR per phase all sensing one point is a singular system:
    refused up front, pointing at PDN_PHASE_NETS."""
    from types import SimpleNamespace

    from fypa.altium.annotations import AnnotationResult, SourceSpec
    from fypa.altium.loader import _refuse_shared_voltage_points
    from tests.test_annotations import _term

    a = SourceSpec(designator="U1", schdoc_name="s", voltage=1.0,
                   p=_term(1), n=_term(0))
    b = SourceSpec(designator="U2", schdoc_name="s", voltage=1.0,
                   p=_term(1), n=_term(0))
    loaded = SimpleNamespace(annotations=AnnotationResult(directives=[a, b]))
    with pytest.raises(ValueError, match="PDN_PHASE_NETS"):
        _refuse_shared_voltage_points(loaded)
    # Excluded (an open rail) or on other pads: fine.
    loaded.annotations.directives = [a, SourceSpec(
        designator="U2", schdoc_name="s", voltage=1.0, p=_term(2),
        n=_term(0))]
    _refuse_shared_voltage_points(loaded)


def test_the_loader_builds_one_element_with_its_share():
    """The parsed two-phase stage becomes one VoltageRegulator delivering
    1/2 of i_v itself, LB's leg the other 1/2, and the stamp injects nothing
    net into the board."""
    from fypa.altium.annotations import RegulatorSpec, parse_annotations
    from fypa.altium.loader import _directive_to_network
    from pdnsolver.solver import stamp_network_into_system

    result = parse_annotations(_two_phase_proj(), enabled_layers=[1])
    (reg,) = [d for d in result.directives if isinstance(d, RegulatorSpec)]
    layer_map = {(1, i): _layer(0, 0, 50, 5, n) for i, n in enumerate(_NETS)}
    net = _directive_to_network(reg, layer_map)
    (elem,) = [e for e in net.elements if isinstance(e, P.VoltageRegulator)]
    assert elem.share == pytest.approx(0.5)
    assert sorted(c for _f, _t, c in elem.switch_legs) == pytest.approx(
        [(1 - 5 / 12) / 2, (1 - 5 / 12) / 2, 0.5])

    nodes = {n for e in net.elements for n in e.terminals}
    idx = {n: i for i, n in enumerate(nodes)}
    extra = {e: len(idx) + k for k, e in enumerate(
        e for e in net.elements if isinstance(e, P.VoltageRegulator))}

    class _Indexer:
        node_to_global_index = idx
        extra_source_to_global_index = extra

    rows, cols, vals = [], [], []
    r = np.zeros(len(idx) + len(extra))
    stamp_network_into_system(P.Network(connections=[], elements=[elem]),
                              _Indexer(), rows, cols, vals, r)
    i_v = extra[elem]
    col = {}
    for rr, cc, vv in zip(rows, cols, vals):
        if cc == i_v and rr != i_v:
            col[rr] = col.get(rr, 0.0) + vv
    assert col[idx[elem.v_p]] == pytest.approx(0.5)
    assert col[idx[elem.s_f]] == pytest.approx(-0.5)
    assert sum(col.values()) == pytest.approx(0.0)


# --- the editor form: phases as power stage + inductor ----------------------------


def test_editor_phases_draw_their_input_at_their_own_stage():
    """The editor's multi-phase form: phase 1 is the element (stage A's IN /
    GND pads, inductor A's OUT pad), phase 2 an output leg GND -> OUT and an
    input leg IN -> GND at stage B. Each stage is fed from VIN through its
    own resistor, and each must draw gain x I / 2."""
    vin = _layer(0, 0, 30, 5, "VIN")
    gnd = _layer(0, 10, 30, 15, "GND")
    out = _layer(0, 20, 30, 25, "OUT")
    feed_a = _layer(0, 30, 6, 33, "VIN_A")
    feed_b = _layer(20, 30, 26, 33, "VIN_B")
    gain = 1.0 / 5.0

    def conn(layer, x, y):
        n = P.NodeID()
        return P.Connection(layer=layer, point=Point(x, y), node_id=n), n

    nets = []
    c1, sp = conn(vin, 0.5, 2.5)
    c2, sn = conn(gnd, 0.5, 12.5)
    nets.append(P.Network(connections=[c1, c2],
                          elements=[P.VoltageSource(p=sp, n=sn, voltage=5.0)]))
    feeds = {}
    for name, isl, x in (("A", feed_a, 2.5), ("B", feed_b, 22.5)):
        ca, a = conn(vin, x, 4.5)
        cb, b = conn(isl, x, 31.0)
        nets.append(P.Network(connections=[ca, cb], elements=[
            P.Resistor(a=a, b=b, resistance=_R_HS)]))
        feeds[name] = ((x, 4.5), (x, 31.0))
    conns, nodes = [], {}
    for key, layer, x, y in (("vp", out, 2.5, 20.5), ("vn", gnd, 2.5, 14.5),
                             ("sf", feed_a, 3.5, 31.0), ("st", gnd, 3.5, 14.5),
                             ("o_f", gnd, 23.5, 14.5), ("o_t", out, 23.5, 20.5),
                             ("i_f", feed_b, 24.5, 31.0), ("i_t", gnd, 24.5, 14.5)):
        c, n = conn(layer, x, y)
        conns.append(c)
        nodes[key] = n
    reg = P.VoltageRegulator(
        v_p=nodes["vp"], v_n=nodes["vn"], s_f=nodes["sf"], s_t=nodes["st"],
        voltage=1.0, gain=gain, share=0.5,
        switch_legs=((nodes["o_f"], nodes["o_t"], 0.5),
                     (nodes["i_f"], nodes["i_t"], gain * 0.5)))
    nets.append(P.Network(connections=conns, elements=[reg]))
    c1, lf = conn(out, 29.5, 22.5)
    c2, lt = conn(gnd, 29.5, 12.5)
    nets.append(P.Network(connections=[c1, c2], elements=[
        P.CurrentSource(f=lf, t=lt, current=_I_LOAD)]))
    sol = S.solve(P.Problem(layers=[vin, gnd, out, feed_a, feed_b],
                            networks=nets, project_name="editor-phases"),
                  mesher_config=M.Mesher.Config(maximum_size=0.5))
    assert sol.solver_info.residual_norm < 1e-6
    for name, idx in (("A", 3), ("B", 4)):
        vin_xy, isl_xy = feeds[name]
        i_feed = (_v(sol, 0, vin_xy) - _v(sol, idx, isl_xy)) / _R_HS
        assert i_feed == pytest.approx(gain * _I_LOAD / 2, rel=0.02), name
    v_out = _v(sol, 2, (2.5, 20.5)) - _v(sol, 1, (2.5, 14.5))
    assert v_out == pytest.approx(1.0, abs=1e-9)

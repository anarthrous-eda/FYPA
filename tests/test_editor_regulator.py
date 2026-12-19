"""Editor-mode REGULATOR directives → RegulatorSpec (and round trip)."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from fypa.altium.annotations import AnnotationResult, RegulatorSpec, SourceSpec
from fypa.altium.extract import Pt2D
from fypa.editor_directives import apply_editor_directives, has_closed_pdn_loop
from fypa.project_file import EditorDirective

NETS = ["GND", "+12V", "+3V3", "+1V8"]


def _pad(ci: int, net: str, pad: str, x: float):
    return SimpleNamespace(component_index=ci, net_index=NETS.index(net),
                           designator=pad, center=Pt2D(x, 0), layer_id=1,
                           is_through_hole=False)


def _loaded():
    """J1 brings in 12 V; U1 makes 3.3 V from it; U2 makes 1.8 V from 3.3 V."""
    comps = [SimpleNamespace(designator=d) for d in ("J1", "U1", "U2", "U3")]
    pads = [
        _pad(0, "+12V", "1", 0), _pad(0, "GND", "2", 1),
        _pad(1, "+12V", "1", 10), _pad(1, "+3V3", "2", 11), _pad(1, "GND", "3", 12),
        _pad(2, "+3V3", "1", 20), _pad(2, "+1V8", "2", 21), _pad(2, "GND", "3", 22),
        _pad(3, "+1V8", "1", 30), _pad(3, "GND", "2", 31),
    ]
    extracted = SimpleNamespace(
        nets=[SimpleNamespace(name=n) for n in NETS],
        pcb_components=comps, pads=pads,
        enabled_copper_layer_ids=lambda: [1],
    )
    return SimpleNamespace(extracted=extracted, annotations=AnnotationResult())


def _reg(des, out, inn, v, **kw) -> EditorDirective:
    return EditorDirective(kind="component", role="REGULATOR", designator=des,
                           single_net=False, p_net=out, n_net="GND",
                           in_p_net=inn, voltage=v, **kw)


def _source() -> EditorDirective:
    return EditorDirective(kind="component", role="SOURCE", designator="J1",
                           single_net=False, p_net="+12V", n_net="GND", voltage=12.0)


def _specs(loaded, cls):
    return [d for d in loaded.annotations.directives if isinstance(d, cls)]


def test_ldo_regulator_becomes_regulator_spec_with_unit_gain() -> None:
    loaded = _loaded()
    warn = apply_editor_directives(
        loaded, [_source(), _reg("U2", "+1V8", "+3V3", 1.8, regulator_type="LDO")])
    (reg,) = _specs(loaded, RegulatorSpec)
    assert reg.designator == "U2" and reg.voltage == 1.8
    assert reg.regulator_type == "LDO" and reg.gain == 1.0
    assert not reg.adaptive_gain_eligible
    assert {p.pad_designator for p in reg.out_p.pins} == {"2"}
    assert {p.pad_designator for p in reg.in_p.pins} == {"1"}
    assert {p.pad_designator for p in reg.in_n.pins} == {"3"}
    assert not warn


def test_smps_gain_uses_the_source_voltage_on_its_input() -> None:
    loaded = _loaded()
    apply_editor_directives(loaded, [
        _source(),
        _reg("U1", "+3V3", "+12V", 3.3, regulator_type="SMPS", efficiency=0.9),
    ])
    (reg,) = _specs(loaded, RegulatorSpec)
    assert reg.gain == pytest.approx(3.3 / (12.0 * 0.9))
    assert reg.efficiency == 0.9 and reg.adaptive_gain_eligible


def test_cascaded_editor_regulators_resolve_in_any_order() -> None:
    loaded = _loaded()
    # U2 (fed by U1's output) listed first.
    apply_editor_directives(loaded, [
        _reg("U2", "+1V8", "+3V3", 1.8, regulator_type="SMPS", efficiency=1.0),
        _reg("U1", "+3V3", "+12V", 3.3, regulator_type="SMPS", efficiency=1.0),
        _source(),
    ])
    gains = {r.designator: r.gain for r in _specs(loaded, RegulatorSpec)}
    assert gains["U2"] == pytest.approx(1.8 / 3.3)
    assert gains["U1"] == pytest.approx(3.3 / 12.0)


def test_smps_with_undriven_input_warns_and_starts_from_one_over_eta() -> None:
    loaded = _loaded()
    warn = apply_editor_directives(
        loaded, [_reg("U1", "+3V3", "+12V", 3.3, regulator_type="SMPS",
                      efficiency=0.8)])
    (reg,) = _specs(loaded, RegulatorSpec)
    assert reg.gain == pytest.approx(1 / 0.8)
    assert any("nothing drives the input" in w for w in warn)


@pytest.mark.parametrize("kw, msg", [
    ({"voltage": None}, "no output voltage"),
    ({"in_p_net": None}, "IN net is not set"),
    ({"in_p_net": "+3V3"}, "both on"),
    ({"kind": "free"}, "must be bound to a component"),
    ({"in_p_net": "NOPE"}, "not found on the board"),
])
def test_bad_regulators_are_skipped_with_a_reason(kw, msg) -> None:
    ed = _reg("U1", "+3V3", "+12V", 3.3, regulator_type="LDO")
    for k, v in kw.items():
        setattr(ed, k, v)
    loaded = _loaded()
    warn = apply_editor_directives(loaded, [ed])
    assert not _specs(loaded, RegulatorSpec)
    assert any(msg in w for w in warn), warn


def test_regulator_closes_the_loop_only_when_its_input_is_fed() -> None:
    sink = EditorDirective(kind="component", role="SINK", designator="U3",
                           single_net=False, p_net="+1V8", n_net="GND", current=0.5)
    reg = _reg("U2", "+1V8", "+3V3", 1.8, regulator_type="LDO")
    feed = EditorDirective(kind="component", role="SOURCE", designator="J1",
                           single_net=False, p_net="+3V3", n_net="GND", voltage=3.3)
    assert has_closed_pdn_loop(_loaded(), [sink, reg, feed]) is True
    # Nothing on the regulator's input: no current can flow anywhere.
    assert has_closed_pdn_loop(_loaded(), [sink, reg]) is False
    assert has_closed_pdn_loop(_loaded(), [sink]) is False


def test_resolve_button_ignores_a_load_whose_rail_only_shares_ground() -> None:
    # The reported case: a schematic-style source on +12V and a manual-setup
    # load on +3V3, both returning to GND. Nothing supplies +3V3.
    src = _source()
    load = EditorDirective(kind="component", role="SINK", designator="U3",
                           single_net=False, p_net="+1V8", n_net="GND", current=1.0)
    assert has_closed_pdn_loop(_loaded(), [src, load]) is False
    feed = _reg("U2", "+1V8", "+12V", 1.8, regulator_type="LDO")
    assert has_closed_pdn_loop(_loaded(), [src, load, feed]) is True


def test_regulator_fields_round_trip_through_the_project_file() -> None:
    ed = _reg("U1", "+3V3", "+12V", 3.3, regulator_type="smps", efficiency=0.92,
              smps_topology="buck", in_p_pins=["1"], origin="autosetup")
    back = EditorDirective.from_dict(ed.to_dict())
    assert back.in_p_net == "+12V" and back.in_p_pins == ["1"]
    assert back.regulator_type == "SMPS" and back.smps_topology == "BUCK"
    assert back.efficiency == 0.92 and back.origin == "autosetup"


def test_editor_regulator_reaches_the_topology_preview() -> None:
    from fypa.topology.preview import _editor_directive_to_metadata_dict

    d = _editor_directive_to_metadata_dict(
        _reg("U1", "+3V3", "+12V", 3.3, regulator_type="SMPS", smps_topology="BUCK"))
    assert d["role"] == "REGULATOR"
    assert d["terminals"]["IN_P"]["requested_net"] == "+12V"
    assert d["terminals"]["OUT_P"]["requested_net"] == "+3V3"


def test_directives_sharing_a_part_become_its_channels() -> None:
    from fypa.altium.annotations import SinkSpec
    from fypa.altium.loader import directive_label

    loaded = _loaded()
    sinks = [EditorDirective(kind="component", role="SINK", designator="U2",
                             p_net=net, current=0.1) for net in ("+3V3", "+1V8")]
    apply_editor_directives(loaded, [_source(), *sinks])
    labels = sorted(directive_label(d) for d in _specs(loaded, SinkSpec))
    assert labels == ["U2#1", "U2#2"]
    # A part with one directive keeps its plain label.
    (src,) = _specs(loaded, SourceSpec)
    assert directive_label(src) == "J1"


def test_editor_directive_on_a_schematic_part_numbers_after_it() -> None:
    from fypa.altium.annotations import SinkSpec
    from fypa.altium.loader import directive_label

    loaded = _loaded()
    pin = SimpleNamespace(net_index=3, pad_designator="1")
    loaded.annotations.directives.append(SinkSpec(
        designator="U3", schdoc_name="a.SchDoc", current=1.0,
        p=SimpleNamespace(pins=(pin,), requested_net="+1V8"), n=None))
    extra = EditorDirective(kind="component", role="SINK", designator="U3",
                            p_net="GND", current=0.1)
    apply_editor_directives(loaded, [extra])
    labels = sorted(directive_label(d) for d in _specs(loaded, SinkSpec))
    assert labels == ["U3", "U3#1"]


def test_schematic_source_counts_as_supply_for_editor_smps() -> None:
    loaded = _loaded()
    pin = SimpleNamespace(net_index=1, pad_designator="1")
    term = SimpleNamespace(pins=(pin,), requested_net="+12V")
    loaded.annotations.directives.append(
        SourceSpec(designator="J9", schdoc_name="a.SchDoc", voltage=24.0,
                   p=term, n=None))
    apply_editor_directives(loaded, [
        _reg("U1", "+3V3", "+12V", 3.3, regulator_type="SMPS", efficiency=1.0)])
    (reg,) = _specs(loaded, RegulatorSpec)
    assert reg.gain == pytest.approx(3.3 / 24.0)


def test_an_ideal_return_sink_on_a_regulator_output_is_not_a_closed_loop() -> None:
    """A regulator returns through copper: an ideal-return sink on its
    output has no way back to its ideal 0 V node (a singular FEM matrix),
    so it doesn't count - and is reported with the ground to give it."""
    from fypa.editor_directives import stranded_ideal_sinks
    sink = EditorDirective(kind="component", role="SINK", designator="U3",
                           single_net=True, p_net="+1V8", current=0.5)
    reg = _reg("U2", "+1V8", "+3V3", 1.8, regulator_type="LDO")
    feed = EditorDirective(kind="component", role="SOURCE", designator="J1",
                           single_net=False, p_net="+3V3", n_net="GND", voltage=3.3)
    assert has_closed_pdn_loop(_loaded(), [sink, reg, feed]) is False
    assert stranded_ideal_sinks(_loaded(), [sink, reg, feed]) == {sink.id: ["GND"]}


# --- negative outputs (an inverting converter's -15 V) --------------------------

_DUAL_NETS = ["GND", "+5V", "+15V", "-15V"]


def _dual_loaded():
    """J1 brings in 5 V; U1 makes +15 V and -15 V from it; U2 / U3 load them."""
    comps = [SimpleNamespace(designator=d) for d in ("J1", "U1", "U2", "U3")]

    def pad(ci, net, name, x):
        return SimpleNamespace(component_index=ci, net_index=_DUAL_NETS.index(net),
                               designator=name, center=Pt2D(x, 0), layer_id=1,
                               is_through_hole=False)

    pads = [
        pad(0, "+5V", "1", 0), pad(0, "GND", "2", 1),
        pad(1, "+5V", "1", 10), pad(1, "+15V", "2", 11), pad(1, "-15V", "3", 12),
        pad(1, "GND", "4", 13),
        pad(2, "+15V", "1", 20), pad(2, "GND", "2", 21),
        pad(3, "-15V", "1", 30), pad(3, "GND", "2", 31),
    ]
    extracted = SimpleNamespace(
        nets=[SimpleNamespace(name=n) for n in _DUAL_NETS],
        pcb_components=comps, pads=pads,
        enabled_copper_layer_ids=lambda: [1],
    )
    return SimpleNamespace(extracted=extracted, annotations=AnnotationResult())


def _dual_rows():
    src = EditorDirective(kind="component", role="SOURCE", designator="J1",
                          single_net=False, p_net="+5V", n_net="GND", voltage=5.0)
    pos = _reg("U1", "+15V", "+5V", 15.0, regulator_type="SMPS", efficiency=0.8)
    neg = _reg("U1", "-15V", "+5V", -15.0, regulator_type="SMPS", efficiency=0.8)
    loads = [EditorDirective(kind="component", role="SINK", designator=des,
                             single_net=False, p_net=net, n_net="GND",
                             current=0.1)
             for des, net in (("U2", "+15V"), ("U3", "-15V"))]
    return [src, pos, neg, *loads]


def test_a_negative_output_keeps_out_on_its_rail_with_a_signed_gain() -> None:
    """+5 V to -15 V: OUT stays on the -15 V net and the return on GND, so
    the element holds V(OUT) - V(GND) = -15 V. The gain is negative: the
    output current is negative on a negative rail, and gain x i_out is then
    a positive draw from +5 V of 15 / (5 x 0.8) times the load."""
    from fypa.altium.loader import directive_label

    loaded = _dual_loaded()
    warn = apply_editor_directives(loaded, _dual_rows())
    assert not [w for w in warn if "skipped" in w], warn
    regs = {directive_label(r): r for r in _specs(loaded, RegulatorSpec)}
    assert sorted(regs) == ["U1#1", "U1#2"]
    neg = regs["U1#2"]
    assert neg.voltage == -15.0
    assert neg.out_p.requested_net == "-15V" and neg.out_n.requested_net == "GND"
    assert neg.in_p.requested_net == "+5V" and neg.in_n.requested_net == "GND"
    assert neg.gain == pytest.approx(-15.0 / (5.0 * 0.8))
    assert regs["U1#1"].gain == pytest.approx(15.0 / (5.0 * 0.8))


def test_loads_on_a_negative_rail_are_turned_round() -> None:
    """The editor writes a load as P on its rail, N on GND, positive current;
    on -15 V the real current runs GND -> load -> -15 V, so the loader
    negates it. The +15 V load is untouched, and a second pass (a rebuild)
    changes nothing."""
    from fypa.altium.annotations import SinkSpec
    from fypa.altium.loader import _reverse_sinks_on_negative_rails

    loaded = _dual_loaded()
    apply_editor_directives(loaded, _dual_rows())
    _reverse_sinks_on_negative_rails(loaded)
    _reverse_sinks_on_negative_rails(loaded)
    by_rail = {s.p.requested_net: s for s in _specs(loaded, SinkSpec)}
    assert by_rail["-15V"].current == pytest.approx(-0.1)
    assert by_rail["+15V"].current == pytest.approx(0.1)


def test_a_load_on_an_unsupplied_rail_keeps_its_sign() -> None:
    from fypa.altium.annotations import SinkSpec

    from fypa.altium.loader import _reverse_sinks_on_negative_rails

    loaded = _dual_loaded()
    rows = [r for r in _dual_rows() if r.voltage != -15.0]
    apply_editor_directives(loaded, rows)
    _reverse_sinks_on_negative_rails(loaded)
    assert all(s.current > 0 for s in _specs(loaded, SinkSpec))


def test_smps_gain_is_signed() -> None:
    from fypa.editor_directives import smps_gain

    # No Vin: the input is taken as positive, so the sign follows Vout.
    assert smps_gain(-15.0, None, 0.8, None) == pytest.approx(-1.25)
    assert smps_gain(15.0, None, 0.8, None) == pytest.approx(1.25)
    # Negative in, negative out (-15 V to -5 V buck): a positive ratio.
    assert smps_gain(-5.0, -15.0, 1.0, None) == pytest.approx(1 / 3)
    assert smps_gain(-15.0, 5.0, 1.0, "INVERTER") == pytest.approx(-1.0)


def test_topology_preview_draws_a_negative_rail_load_from_the_input() -> None:
    """The live preview signs a negative rail's load as the re-solve does,
    so the -15 V output still adds a positive draw to +5 V."""
    from fypa.rail_currents import RailCurrents
    from fypa.topology.preview import editor_directives_for_rail_currents

    rails = {n: [n] for n in _DUAL_NETS if n != "GND"}
    dicts = editor_directives_for_rail_currents(_dual_rows(), [], rails)
    currents = RailCurrents(dicts, rails)
    assert currents.rail_load("-15V") == pytest.approx(-0.1)
    assert currents.rail_load("+15V") == pytest.approx(0.1)
    per_output = 15.0 * 0.1 / (5.0 * 0.8)
    assert currents.rail_load("+5V") == pytest.approx(2 * per_output)


# --- a multi-phase regulator (phase stages + inductors) --------------------------

_MP_NETS = ["GND", "+12V", "VCORE", "SW_A", "SW_B", "SW_C"]


def _mp_loaded():
    """J1 brings in 12 V; controller U1 (sensing VCORE); per phase a power
    stage U1x (+12V, GND, its switch node) and an inductor L1x (switch node,
    VCORE); U9 loads VCORE."""
    names = ["J1", "U1", "U9"]
    pads = [("J1", "+12V", "1", 0), ("J1", "GND", "2", 1),
            ("U1", "+12V", "1", 2), ("U1", "VCORE", "2", 3),
            ("U1", "GND", "3", 4), ("U9", "VCORE", "1", 90),
            ("U9", "GND", "2", 91)]
    for k, sw in enumerate(("SW_A", "SW_B", "SW_C")):
        stage, ind = f"U1{k}", f"L1{k}"
        names += [stage, ind]
        x = 10 + 20 * k
        pads += [(stage, "+12V", "1", x), (stage, "GND", "2", x + 1),
                 (stage, sw, "3", x + 2), (ind, sw, "1", x + 3),
                 (ind, "VCORE", "2", x + 4)]
    comps = [SimpleNamespace(designator=d) for d in names]
    raw = [SimpleNamespace(component_index=names.index(des),
                           net_index=_MP_NETS.index(net), designator=pad,
                           center=Pt2D(x, 0), layer_id=1,
                           is_through_hole=False)
           for des, net, pad, x in pads]
    extracted = SimpleNamespace(
        nets=[SimpleNamespace(name=n) for n in _MP_NETS],
        pcb_components=comps, pads=raw,
        enabled_copper_layer_ids=lambda: [1])
    return SimpleNamespace(extracted=extracted, annotations=AnnotationResult())


def _mp_row(**kw) -> EditorDirective:
    row = _reg("U1", "VCORE", "+12V", 1.0, regulator_type="SMPS",
               efficiency=1.0, phase_in_des=["U10", "U11", "U12"],
               phase_out_des=["L10", "L11", "L12"])
    for k, v in kw.items():
        setattr(row, k, v)
    return row


def _src12() -> EditorDirective:
    return EditorDirective(kind="component", role="SOURCE", designator="J1",
                           single_net=False, p_net="+12V", n_net="GND",
                           voltage=12.0)


def test_a_multi_phase_row_is_one_element_and_legs_per_other_phase() -> None:
    loaded = _mp_loaded()
    warn = apply_editor_directives(loaded, [_src12(), _mp_row()])
    assert not [w for w in warn if "skipped" in w], warn
    (reg,) = _specs(loaded, RegulatorSpec)
    gain = 1.0 / 12.0
    assert reg.gain == pytest.approx(gain)
    assert reg.phase_share == pytest.approx(1 / 3)

    def where(term):
        return {(p.net_index, p.pad_designator) for p in term.pins}

    # The element sits on phase 1: L10's VCORE pad out, U10's pads in / GND.
    assert where(reg.out_p) == {(_MP_NETS.index("VCORE"), "2")}
    assert where(reg.in_p) == {(_MP_NETS.index("+12V"), "1")}
    assert reg.out_p.pins[0].point.x == 14          # L10 pad 2
    assert reg.in_p.pins[0].point.x == 10           # U10 pad 1
    kinds = sorted((leg.kind, leg.coeff) for leg in reg.switch_path_legs)
    assert kinds == pytest.approx([("phase", 1 / 3), ("phase", 1 / 3),
                                   ("phase_in", gain / 3),
                                   ("phase_in", gain / 3)])
    # Phase 3's output leg runs from U12's GND pad to L12's VCORE pad.
    out3 = [leg for leg in reg.switch_path_legs
            if leg.kind == "phase" and leg.designator == "L12"][0]
    assert out3.p.pins[0].point.x == 51 and out3.n.pins[0].point.x == 54


def test_a_multi_phase_rows_input_legs_follow_an_adaptive_gain() -> None:
    from fypa.altium.loader import _replace_regulator_gains

    loaded = _mp_loaded()
    apply_editor_directives(loaded, [_src12(), _mp_row()])
    (reg,) = _specs(loaded, RegulatorSpec)
    _replace_regulator_gains(loaded, {(reg.designator, reg.channel_index): 0.09})
    (reg,) = _specs(loaded, RegulatorSpec)
    coeffs = {leg.kind: leg.coeff for leg in reg.switch_path_legs}
    assert coeffs["phase_in"] == pytest.approx(0.03)
    assert coeffs["phase"] == pytest.approx(1 / 3)


def test_a_multi_phase_row_with_mismatched_lists_is_skipped() -> None:
    loaded = _mp_loaded()
    warn = apply_editor_directives(
        loaded, [_src12(), _mp_row(phase_out_des=["L10", "L11"])])
    assert any("two or more phases" in w for w in warn)
    assert _specs(loaded, RegulatorSpec) == []


def test_phases_round_trip_through_the_project_file() -> None:
    row = _mp_row()
    back = EditorDirective.from_dict(row.to_dict())
    assert back.phase_in_des == ["U10", "U11", "U12"]
    # No low-side FETs: each stage carries its own returns.
    assert back.phases == [("U10", "U10", "L10"), ("U11", "U11", "L11"),
                           ("U12", "U12", "L12")]
    row.phase_in_des = ["Q10", "Q20", "Q30"]
    row.phase_ret_des = ["Q11", "Q21", "Q31"]
    back = EditorDirective.from_dict(row.to_dict())
    assert back.phase_ret_des == ["Q11", "Q21", "Q31"]
    assert back.phases[0] == ("Q10", "Q11", "L10")


def _discrete_loaded():
    """Two phases from discrete FETs: per phase a high-side FET Qk0 (+12V,
    switch node), a low-side FET Qk1 (switch node, GND) and an inductor Lk
    (switch node, VCORE); J1 feeds +12V, U1 is the controller."""
    nets = ["GND", "+12V", "VCORE", "SW_A", "SW_B"]
    names = ["J1", "U1"]
    pads = [("J1", "+12V", "1", 0), ("J1", "GND", "2", 1),
            ("U1", "+12V", "1", 2), ("U1", "VCORE", "2", 3),
            ("U1", "GND", "3", 4)]
    for k, sw in enumerate(("SW_A", "SW_B"), start=1):
        hs, ls, ind = f"Q{k}0", f"Q{k}1", f"L{k}"
        names += [hs, ls, ind]
        x = 10 * k
        pads += [(hs, "+12V", "1", x), (hs, sw, "2", x + 1),
                 (ls, sw, "1", x + 2), (ls, "GND", "2", x + 3),
                 (ind, sw, "1", x + 4), (ind, "VCORE", "2", x + 5)]
    raw = [SimpleNamespace(component_index=names.index(des),
                           net_index=nets.index(net), designator=pad,
                           center=Pt2D(x, 0), layer_id=1,
                           is_through_hole=False)
           for des, net, pad, x in pads]
    extracted = SimpleNamespace(
        nets=[SimpleNamespace(name=n) for n in nets],
        pcb_components=[SimpleNamespace(designator=d) for d in names],
        pads=raw, enabled_copper_layer_ids=lambda: [1])
    return SimpleNamespace(extracted=extracted, annotations=AnnotationResult())


def test_a_discrete_fet_phase_draws_at_its_high_side_and_returns_at_its_low_side():
    loaded = _discrete_loaded()
    row = _mp_row(phase_in_des=["Q10", "Q20"], phase_ret_des=["Q11", "Q21"],
                  phase_out_des=["L1", "L2"])
    warn = apply_editor_directives(loaded, [_src12(), row])
    assert not [w for w in warn if "skipped" in w], warn
    (reg,) = _specs(loaded, RegulatorSpec)
    assert reg.phase_share == pytest.approx(0.5)
    # Phase 1: input at Q10's +12V pad (x 10), returns at Q11's GND pad
    # (x 13), output at L1's VCORE pad (x 15).
    assert [p.point.x for p in reg.in_p.pins] == [10]
    assert [p.point.x for p in reg.in_n.pins] == [13]
    assert [p.point.x for p in reg.out_n.pins] == [13]
    assert [p.point.x for p in reg.out_p.pins] == [15]
    legs = {leg.kind: leg for leg in reg.switch_path_legs}
    # Phase 2: from Q21's GND pad (x 23) to L2 (x 25); input Q20 (x 20).
    assert [p.point.x for p in legs["phase"].p.pins] == [23]
    assert [p.point.x for p in legs["phase"].n.pins] == [25]
    assert [p.point.x for p in legs["phase_in"].p.pins] == [20]
    assert [p.point.x for p in legs["phase_in"].n.pins] == [23]

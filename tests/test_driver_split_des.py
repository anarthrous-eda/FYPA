"""DRIVER role, PDN_SPLIT=NET, per-placement *_DES and the related warnings.

The case behind all four: a DAC on a repeated sheet whose outputs feed loads
at a connector. The output current has to be drawn from the DAC's supply pin
(DRIVER), the connector copy has to be the one in the DAC's own channel
(per-placement *_DES / net-matched LOAD_DES), one channel per output pin
should not need typing out by hand (SPLIT), and the usual slips - a shared
QUIESCENT, a load on an output nobody drives - should be pointed out.
"""
from __future__ import annotations

from types import SimpleNamespace

from fypa.altium.annotations import (
    AnnotationResult,
    RegulatorSpec,
    SinkSpec,
    SourceSpec,
    TerminalPin,
    TerminalSpec,
    parse_annotations,
)
from fypa.altium.extract import Pt2D, RawNet, RawPcbComponent, RawSchComponent
from fypa.altium.loader import _flag_open_loop_rails
from tests.test_annotations import _minimal_proj, _pad


def _sch(des: str, params: dict[str, str], pins=("1", "2", "3", "4")):
    return RawSchComponent(designator=des, schdoc_name="M.SchDoc",
                           parameters=params, pin_designators=tuple(pins))


def _pcb(des: str, src: str, x: float = 0.0, path: str = ""):
    return RawPcbComponent(designator=des, center=Pt2D(x, 0), rotation_deg=0.0,
                           layer_name="TOP", footprint="X",
                           source_designator=src,
                           source_hierarchical_path=path)


def _pins(term: TerminalSpec) -> set[tuple[str, str]]:
    return {(p.component_designator or "", p.pad_designator) for p in term.pins}


def _of(result, cls):
    return [d for d in result.directives if isinstance(d, cls)]


# --- DRIVER -------------------------------------------------------------------

_DRIVER = {
    "PDN_ROLE": "DRIVER", "PDN_I": "200mA", "PDN_V": "2",
    "PDN_IN_P_NET": "PVDD", "PDN_IN_N_NET": "GND",
    "PDN_OUT_P_NET": "OUT0", "PDN_OUT_N_NET": "GND",
    "PDN_LOAD_DES": "J1",
}


def _driver_proj(params: dict[str, str], extra_sch=(), extra_pcb=(),
                 extra_pads=()):
    # Nets: 0 GND, 1 PVDD, 2 OUT0, 3 AVDD.  U1 = the DAC, J1 = the connector.
    return _minimal_proj(
        nets=(RawNet("GND"), RawNet("PVDD"), RawNet("OUT0"), RawNet("AVDD")),
        sch_components=(_sch("U1", params), *extra_sch),
        pcb_components=(_pcb("U1", "U1"), _pcb("J1", "J1", 10), *extra_pcb),
        pads=(
            _pad(0, "1", 1, 0), _pad(0, "2", 0, 1), _pad(0, "3", 2, 2),
            _pad(0, "4", 3, 3),
            _pad(1, "1", 2, 10), _pad(1, "2", 0, 11),
            *extra_pads,
        ),
    )


def test_driver_is_a_gain_one_regulator_plus_a_load_at_the_connector():
    result = parse_annotations(
        _driver_proj({**_DRIVER, "PDN_QUIESCENT": "5mA"}), enabled_layers=[1])
    assert result.ok, result.errors
    (reg,) = _of(result, RegulatorSpec)
    (sink,) = _of(result, SinkSpec)
    assert (reg.gain, reg.voltage, reg.quiescent_current) == (1.0, 2.0, 0.005)
    assert _pins(reg.out_p) == {("U1", "3")}
    assert _pins(reg.in_p) == {("U1", "1")}
    assert sink.current == 0.2
    # The load sits on the connector, not on the DAC, and returns to the
    # driver's OUT_N net there.
    assert _pins(sink.p) == {("J1", "1")}
    assert _pins(sink.n) == {("J1", "2")}
    assert (sink.designator, sink.channel_index) == ("U1", None)


def test_driver_channels_mix_with_the_parts_own_supply_sink():
    params = {
        "PDN_ROLE": "DRIVER", "PDN_V": "2",
        "PDN_IN_P_NET": "PVDD", "PDN_IN_N_NET": "GND", "PDN_OUT_N_NET": "GND",
        "PDN_LOAD_DES": "J1",
        "PDN1_I": "30mA", "PDN1_OUT_P_PINS": "3",
        "PDN2_ROLE": "SINK", "PDN2_I": "28.5mA",
        "PDN2_P_NET": "AVDD", "PDN2_N_NET": "GND",
    }
    result = parse_annotations(_driver_proj(params), enabled_layers=[1])
    assert result.ok, result.errors
    sinks = {d.channel_index: d for d in _of(result, SinkSpec)}
    assert set(sinks) == {1, 2}
    assert _pins(sinks[1].p) == {("J1", "1")}       # the DRIVER's load
    assert _pins(sinks[2].p) == {("U1", "4")}       # the part's AVDD draw
    assert [r.channel_index for r in _of(result, RegulatorSpec)] == [1]


def test_user_guide_dac_example_parses():
    """The mixed-role DAC example in the user guide and parameter reference:
    SINK part-wide, two DRIVER channels that spell out their own nets."""
    params = {
        "PDN_ROLE": "SINK",
        "PDN_I": "80mA", "PDN_P_NET": "AVDD", "PDN_N_NET": "GND",
        "PDN2_ROLE": "DRIVER", "PDN2_I": "50mA", "PDN2_V": "2",
        "PDN2_OUT_P_NET": "OUT0", "PDN2_OUT_N_NET": "GND",
        "PDN2_IN_P_NET": "PVDD", "PDN2_IN_N_NET": "GND",
        "PDN2_LOAD_DES": "J1",
    }
    result = parse_annotations(_driver_proj(params), enabled_layers=[1])
    assert result.ok, result.errors
    sinks = {d.channel_index: d for d in _of(result, SinkSpec)}
    assert _pins(sinks[None].p) == {("U1", "4")}
    assert _pins(sinks[2].p) == {("J1", "1")}
    (reg,) = _of(result, RegulatorSpec)
    assert (reg.channel_index, _pins(reg.in_p)) == (2, {("U1", "1")})
    assert not result.warnings, result.warnings


def test_driver_v_defaults_to_the_input_rail():
    params = {k: v for k, v in _DRIVER.items() if k != "PDN_V"}
    src = _sch("J0", {"PDN_ROLE": "SOURCE", "PDN_V": "3.3",
                      "PDN_P_NET": "PVDD", "PDN_N_NET": "GND"})
    result = parse_annotations(
        _driver_proj(params, extra_sch=(src,),
                     extra_pcb=(_pcb("J0", "J0", 20),),
                     extra_pads=(_pad(2, "1", 1, 20), _pad(2, "2", 0, 21))),
        enabled_layers=[1])
    assert result.ok, result.errors
    (reg,) = _of(result, RegulatorSpec)
    assert reg.voltage == 3.3
    assert any("PDN_V not set" in i for i in result.infos), result.infos


def test_driver_without_v_or_a_known_input_rail_errors():
    params = {k: v for k, v in _DRIVER.items() if k != "PDN_V"}
    result = parse_annotations(_driver_proj(params), enabled_layers=[1])
    assert any("PDN_V is not set" in e for e in result.errors), result.errors


def test_driver_without_load_des_errors():
    params = {k: v for k, v in _DRIVER.items() if k != "PDN_LOAD_DES"}
    result = parse_annotations(_driver_proj(params), enabled_layers=[1])
    assert any("PDN_LOAD_DES" in e for e in result.errors), result.errors
    assert not _of(result, RegulatorSpec)


def test_driver_load_des_off_the_output_net_errors():
    result = parse_annotations(
        _driver_proj({**_DRIVER, "PDN_LOAD_DES": "J2"},
                     extra_pcb=(_pcb("J2", "J2", 20),),
                     extra_pads=(_pad(2, "1", 0, 20),)),
        enabled_layers=[1])
    assert any("no pad on the driver's output net 'OUT0'" in e
               for e in result.errors), result.errors


def _repeated_driver_proj(params: dict[str, str]):
    # Two channels of one sheet: U1 / J1 placed twice. Both output nets are
    # called OUT (Altium does not channel-qualify the name) but are distinct
    # nets 2 and 3; GND and PVDD are shared.
    return _minimal_proj(
        nets=(RawNet("GND"), RawNet("PVDD"), RawNet("OUT"), RawNet("OUT")),
        sch_components=(_sch("U1", params),),
        pcb_components=(
            _pcb("U1_A", "U1", 0), _pcb("U1_B", "U1", 50),
            _pcb("J1_A", "J1", 10), _pcb("J1_B", "J1", 60),
        ),
        pads=(
            _pad(0, "1", 1, 0), _pad(0, "2", 0, 1), _pad(0, "3", 2, 2),
            _pad(1, "1", 1, 50), _pad(1, "2", 0, 51), _pad(1, "3", 3, 52),
            _pad(2, "1", 2, 10), _pad(2, "2", 0, 11),
            _pad(3, "1", 3, 60), _pad(3, "2", 0, 61),
        ),
    )


def test_driver_on_a_repeated_sheet_loads_its_own_connector_copy():
    params = {**_DRIVER, "PDN_OUT_P_NET": "OUT"}
    result = parse_annotations(_repeated_driver_proj(params), enabled_layers=[1])
    assert result.ok, result.errors
    sinks = {d.designator: d for d in _of(result, SinkSpec)}
    assert _pins(sinks["U1_A"].p) == {("J1_A", "1")}
    assert _pins(sinks["U1_B"].p) == {("J1_B", "1")}
    assert _pins(sinks["U1_A"].n) == {("J1_A", "2")}
    assert _pins(sinks["U1_B"].n) == {("J1_B", "2")}


def test_driver_outputs_on_two_nets_ask_for_split():
    params = {**_DRIVER, "PDN_OUT_P_NET": None, "PDN_OUT_P_PINS": "3,4"}
    params = {k: v for k, v in params.items() if v is not None}
    result = parse_annotations(_driver_proj(params), enabled_layers=[1])
    assert any("PDN_SPLIT=NET" in e for e in result.errors), result.errors


# --- PDN_SPLIT=NET ------------------------------------------------------------

def test_split_driver_makes_one_channel_per_output_net():
    params = {
        "PDN_ROLE": "DRIVER", "PDN_I": "30mA", "PDN_V": "2",
        "PDN_IN_P_NET": "PVDD", "PDN_IN_N_NET": "GND",
        "PDN_OUT_P_PINS": "3,4", "PDN_OUT_N_NET": "GND",
        "PDN_LOAD_DES": "J1", "PDN_QUIESCENT": "5mA", "PDN_SPLIT": "NET",
    }
    # Nets: 0 GND, 1 PVDD, 2 OUT0, 3 OUT1.
    proj = _minimal_proj(
        nets=(RawNet("GND"), RawNet("PVDD"), RawNet("OUT0"), RawNet("OUT1")),
        sch_components=(_sch("U1", params),),
        pcb_components=(_pcb("U1", "U1"), _pcb("J1", "J1", 10)),
        pads=(
            _pad(0, "1", 1, 0), _pad(0, "2", 0, 1),
            _pad(0, "3", 2, 2), _pad(0, "4", 3, 3),
            _pad(1, "1", 2, 10), _pad(1, "2", 3, 11), _pad(1, "3", 0, 12),
        ),
    )
    result = parse_annotations(proj, enabled_layers=[1])
    assert result.ok, result.errors
    regs = {d.channel_index: d for d in _of(result, RegulatorSpec)}
    sinks = {d.channel_index: d for d in _of(result, SinkSpec)}
    assert set(regs) == set(sinks) == {None, 1}
    assert _pins(regs[None].out_p) == {("U1", "3")}
    assert _pins(regs[1].out_p) == {("U1", "4")}
    assert _pins(sinks[None].p) == {("J1", "1")}
    assert _pins(sinks[1].p) == {("J1", "2")}
    assert all(s.current == 0.03 for s in sinks.values())
    # The standby draw stays on the channel that was split, once.
    assert (regs[None].quiescent_current, regs[1].quiescent_current) == (0.005, 0)
    assert not any("drawn by each" in w for w in result.warnings)
    assert any("SPLIT=NET made" in i for i in result.infos), result.infos


def test_split_sink_groups_pins_that_share_a_net():
    proj = _minimal_proj(
        nets=(RawNet("GND"), RawNet("A"), RawNet("B")),
        sch_components=(_sch("J3", {
            "PDN_ROLE": "SINK", "PDN_I": "30mA", "PDN_P_PINS": "1,2,3",
            "PDN_N_NET": "GND", "PDN_SPLIT": "NET",
        }),),
        pcb_components=(_pcb("J3", "J3"),),
        pads=(_pad(0, "1", 1, 0), _pad(0, "2", 1, 1), _pad(0, "3", 2, 2),
              _pad(0, "4", 0, 3)),
    )
    result = parse_annotations(proj, enabled_layers=[1])
    assert result.ok, result.errors
    sinks = {d.channel_index: d for d in _of(result, SinkSpec)}
    assert set(sinks) == {None, 1}
    assert _pins(sinks[None].p) == {("J3", "1"), ("J3", "2")}
    assert _pins(sinks[1].p) == {("J3", "3")}
    assert _pins(sinks[1].n) == {("J3", "4")}


def test_split_with_another_value_errors():
    proj = _minimal_proj(
        nets=(RawNet("GND"), RawNet("A")),
        sch_components=(_sch("J3", {
            "PDN_ROLE": "SINK", "PDN_I": "30mA", "PDN_P_PINS": "1",
            "PDN_N_NET": "GND", "PDN_SPLIT": "PIN",
        }),),
        pcb_components=(_pcb("J3", "J3"),),
        pads=(_pad(0, "1", 1, 0), _pad(0, "2", 0, 1)),
    )
    result = parse_annotations(proj, enabled_layers=[1])
    assert any("only split is NET" in e for e in result.errors), result.errors


# --- *_DES on a part placed several times -------------------------------------

def _repeated_des_proj(paths: bool):
    # SINK on U1 (placed twice) returning through J1 (placed twice). OUT is
    # channel-local (nets 2 / 3), GND is shared - so the P side pairs by net
    # and the N side needs the sheet path.
    p = (lambda s: s) if paths else (lambda s: "")
    return _minimal_proj(
        nets=(RawNet("GND"), RawNet("PVDD"), RawNet("OUT"), RawNet("OUT")),
        sch_components=(_sch("U1", {
            "PDN_ROLE": "SINK", "PDN_I": "10mA",
            "PDN_P_NET": "OUT", "PDN_P_DES": "J1",
            "PDN_N_NET": "GND", "PDN_N_DES": "J1",
        }),),
        pcb_components=(
            _pcb("U1_A", "U1", 0, p(r"Main\SL8M1\VDAC")),
            _pcb("U1_B", "U1", 50, p(r"Main\SL8M2\VDAC")),
            _pcb("J1_A", "J1", 10, p(r"Main\SL8M1")),
            _pcb("J1_B", "J1", 60, p(r"Main\SL8M2")),
        ),
        pads=(
            _pad(0, "2", 0, 1), _pad(0, "3", 2, 2),
            _pad(1, "2", 0, 51), _pad(1, "3", 3, 52),
            _pad(2, "1", 2, 10), _pad(2, "2", 0, 11),
            _pad(3, "1", 3, 60), _pad(3, "2", 0, 61),
        ),
    )


def test_des_on_a_repeated_sheet_uses_each_placements_own_copy():
    result = parse_annotations(_repeated_des_proj(paths=True), enabled_layers=[1])
    assert result.ok, result.errors
    sinks = {d.designator: d for d in _of(result, SinkSpec)}
    assert _pins(sinks["U1_A"].p) == {("J1_A", "1")}
    assert _pins(sinks["U1_A"].n) == {("J1_A", "2")}
    assert _pins(sinks["U1_B"].p) == {("J1_B", "1")}
    assert _pins(sinks["U1_B"].n) == {("J1_B", "2")}


def test_des_copy_that_nothing_singles_out_is_an_error():
    # Without sheet paths the shared GND side cannot be paired.
    result = parse_annotations(_repeated_des_proj(paths=False), enabled_layers=[1])
    assert any("fit U1_A equally well" in e for e in result.errors), result.errors


# --- warnings -----------------------------------------------------------------

def _two_output_regulator(params: dict[str, str]):
    # Nets: 0 GND, 1 +5V, 2 OUTA, 3 OUTB.
    return _minimal_proj(
        nets=(RawNet("GND"), RawNet("+5V"), RawNet("OUTA"), RawNet("OUTB")),
        sch_components=(_sch("U4", {
            "PDN_ROLE": "REGULATOR", "PDN_V": "2", "PDN_GAIN": "1",
            "PDN_IN_P_NET": "+5V", "PDN_IN_N_NET": "GND",
            "PDN1_OUT_P_NET": "OUTA", "PDN1_OUT_N_NET": "GND",
            "PDN2_OUT_P_NET": "OUTB", "PDN2_OUT_N_NET": "GND",
            **params,
        }),),
        pcb_components=(_pcb("U4", "U4"),),
        pads=(_pad(0, "1", 1, 0), _pad(0, "2", 0, 1), _pad(0, "3", 2, 2),
              _pad(0, "4", 3, 3)),
    )


def test_unindexed_quiescent_reaching_several_channels_warns():
    result = parse_annotations(
        _two_output_regulator({"PDN_QUIESCENT": "8mA"}), enabled_layers=[1])
    assert any("drawn by each of its 2 channels" in w
               for w in result.warnings), result.warnings
    assert all(r.quiescent_current == 0.008 for r in _of(result, RegulatorSpec))


def test_quiescent_on_one_channel_does_not_warn():
    result = parse_annotations(
        _two_output_regulator({"PDN1_QUIESCENT": "8mA"}), enabled_layers=[1])
    assert not any("drawn by each" in w for w in result.warnings)


def _term(net: int, des: str, pad: str = "1") -> TerminalSpec:
    return TerminalSpec(pins=(TerminalPin(
        pad_designator=pad, layer_id=1, net_index=net, point=Pt2D(0, 0),
        component_designator=des),))


def test_load_on_an_undriven_output_names_the_likely_driver():
    # J1 loads OUT (net 2) with nothing supplying it; U1 has a pad on OUT and
    # carries its own AVDD sink, so it is the likely driver.
    sink_out = SinkSpec(designator="J1", schdoc_name="s", current=0.2,
                        p=_term(2, "J1"), n=_term(0, "J1", "2"))
    sink_avdd = SinkSpec(designator="U1", schdoc_name="s", current=0.03,
                         p=_term(1, "U1"), n=_term(0, "U1", "2"))
    loaded = SimpleNamespace(
        extracted=SimpleNamespace(
            nets=[SimpleNamespace(name=n) for n in ("GND", "AVDD", "OUT")],
            pcb_components=[SimpleNamespace(designator="U1"),
                            SimpleNamespace(designator="J1")],
            pads=[SimpleNamespace(net_index=1, component_index=0),
                  SimpleNamespace(net_index=2, component_index=0),
                  SimpleNamespace(net_index=0, component_index=0),
                  SimpleNamespace(net_index=2, component_index=1),
                  SimpleNamespace(net_index=0, component_index=1)],
        ),
        annotations=AnnotationResult(directives=[sink_out, sink_avdd]),
    )
    warnings = _flag_open_loop_rails(loaded)
    out_w = [w for w in warnings if "'OUT'" in w]
    avdd_w = [w for w in warnings if "'AVDD'" in w]
    assert out_w and "If U1 drives this rail" in out_w[0], warnings
    assert "DRIVER" in out_w[0]
    # U1's own supply rail gets no driver hint: U1 is the load there.
    assert avdd_w and "drives this rail" not in avdd_w[0]


def test_existing_source_only_api_unchanged():
    # _flag_open_loop_rails still works on a project view without pads.
    src = SourceSpec(designator="J1", schdoc_name="s", voltage=3.3,
                     p=_term(0, "J1"), n=None)
    loaded = SimpleNamespace(
        extracted=SimpleNamespace(nets=[SimpleNamespace(name="+3V3")]),
        annotations=AnnotationResult(directives=[src]),
    )
    assert len(_flag_open_loop_rails(loaded)) == 1

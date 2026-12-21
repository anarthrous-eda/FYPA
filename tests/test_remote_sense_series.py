"""Remote sense through SERIES parts.

A regulator may sense its output beyond one or more parts in the output
path - an LDO sensing at the far pin of a sense resistor, say. FYPA follows
the sense point through the parts annotated ``PDN_ROLE=SERIES``: the sense
pads sit on another net, and the regulator holds its set point there, so
its own output pins rise by the drop across the parts and the copper.

The boards are built in code: one top layer, 1 mm tracks, a 5 V source
feeding a 3.3 V LDO, then SERIES parts and a 1 A load.

    J1 (5 V) --+5V-- U1 (LDO) --+3V3-- R1 0.33 --MID-- R2 0.15 --FAR-- U2 (1 A)
     all returns on one GND track along the bottom
"""
from __future__ import annotations

from pathlib import Path

import pytest

from fypa.altium.annotations import RegulatorSpec, parse_annotations
from fypa.altium.extract import (
    NO_POLYGON,
    ExtractedProject,
    Pt2D,
    RawNet,
    RawPad,
    RawPcbComponent,
    RawSchComponent,
    RawStackupLayer,
    RawTrack,
)

NETS = (RawNet("GND"), RawNet("+5V"), RawNet("+3V3"), RawNet("MID"),
        RawNet("FAR"), RawNet("+1V8"))
GND, P5V, P3V3, MID, FAR, P1V8 = range(6)

SET_POINT = 3.3
LOAD_A = 1.0
R1_OHM, R2_OHM = 0.33, 0.15
SENSE_R2 = {"PDN_SENSE_DES": "R2", "PDN_SENSE_PINS": "2"}


def _pad(comp: int, pin: str, net: int, x: float, y: float) -> RawPad:
    return RawPad(center=Pt2D(x, y), width_mm=1.0, height_mm=1.0, hole_mm=0,
                  shape=2, rotation_deg=0, layer_id=1, net_index=net,
                  designator=pin, component_index=comp,
                  is_through_hole=False, is_smt=True)


def _track(net: int, x0: float, y0: float, x1: float, y1: float) -> RawTrack:
    return RawTrack(a=Pt2D(x0, y0), b=Pt2D(x1, y1), width_mm=1.0, layer_id=1,
                    net_index=net, polygon_index=NO_POLYGON,
                    is_polygon_outline=False, component_index=-1,
                    is_keepout=False)


def _series(r: str, p_net: str, n_net: str, **extra) -> dict:
    return {"PDN_ROLE": "SERIES", "PDN_R": r, "PDN_P_NET": p_net,
            "PDN_N_NET": n_net, **extra}


def _board(sense: dict | None = None, *, parts: int = 2,
           r2: dict | None = None, r1_role: bool = True,
           extra: list | None = None) -> ExtractedProject:
    """The board above with ``parts`` SERIES parts (1 or 2) between the
    regulator and the load; ``sense`` adds the regulator's sense settings,
    ``r2`` replaces R2's parameters, ``r1_role=False`` leaves R1 with no
    PDN_ROLE, ``extra`` adds ``(designator, params, pads)`` parts."""
    reg = {"PDN_ROLE": "REGULATOR", "PDN_V": str(SET_POINT),
           "PDN_REGULATOR_TYPE": "LDO",
           "PDN_OUT_P_NET": "+3V3", "PDN_OUT_N_NET": "GND",
           "PDN_IN_P_NET": "+5V", "PDN_IN_N_NET": "GND", **(sense or {})}
    load_net, load_name = (FAR, "FAR") if parts == 2 else (MID, "MID")
    spec = [
        ("J1", {"PDN_ROLE": "SOURCE", "PDN_V": "5", "PDN_P_NET": "+5V",
                "PDN_N_NET": "GND"}, [("1", P5V, 0, 0), ("2", GND, 0, -5)]),
        ("U1", reg, [("1", P5V, 10, 0), ("2", GND, 10, -5),
                     ("3", P3V3, 12, 0)]),
        ("R1", _series(str(R1_OHM),"+3V3", "MID") if r1_role
         else {"Comment": "0.33R"}, [("1", P3V3, 20, 0), ("2", MID, 22, 0)]),
    ]
    tracks = [_track(P5V, 0, 0, 10, 0), _track(P3V3, 12, 0, 20, 0),
              _track(GND, 0, -5, 40, -5)]
    if parts == 2:
        spec.append(("R2", r2 or _series(str(R2_OHM), "MID", "FAR"),
                     [("1", MID, 30, 0), ("2", FAR, 32, 0)]))
        tracks += [_track(MID, 22, 0, 30, 0), _track(FAR, 32, 0, 40, 0)]
    else:
        tracks.append(_track(MID, 22, 0, 40, 0))
    spec.append(("U2", {"PDN_ROLE": "SINK", "PDN_I": f"{LOAD_A}A",
                        "PDN_P_NET": load_name, "PDN_N_NET": "GND"},
                 [("1", load_net, 40, 0), ("2", GND, 40, -5)]))
    spec += extra or []
    sch, pcb, pads = [], [], []
    for i, (des, params, pad_list) in enumerate(spec):
        sch.append(RawSchComponent(
            designator=des, schdoc_name="Pwr.SchDoc", parameters=params,
            pin_designators=tuple(p[0] for p in pad_list)))
        pcb.append(RawPcbComponent(
            designator=des, center=Pt2D(pad_list[0][2], 0), rotation_deg=0.0,
            layer_name="TOP", footprint="X", source_designator=des))
        pads.extend(_pad(i, pin, net, x, y) for pin, net, x, y in pad_list)
    return ExtractedProject(
        prjpcb_path=Path("t.PrjPcb"), pcbdoc_path=Path("t.PcbDoc"),
        tracks=tuple(tracks), arcs=(), vias=(), pads=tuple(pads), regions=(),
        shape_based_regions=(), fills=(), pcb_components=tuple(pcb),
        nets=NETS,
        stackup=(RawStackupLayer(
            layer_id=1, name="Top", copper_thickness_mm=0.035,
            dielectric_thickness_mm=0.0, next_layer_id=0, is_plane=False,
            plane_net_name=None, mech_enabled=True),),
        sch_components=tuple(sch), compiled_netlist=None,
    )


def _parse(proj: ExtractedProject):
    return parse_annotations(proj, enabled_layers=[1])


def _regulator(result) -> RegulatorSpec:
    return next(d for d in result.directives if isinstance(d, RegulatorSpec))


def _pads(term) -> list[tuple[str, str]]:
    return [(p.component_designator, p.pad_designator) for p in term.pins]


# --- annotation ---------------------------------------------------------------

def test_sense_follows_two_series_parts_to_the_far_pin():
    result = _parse(_board(SENSE_R2))
    assert result.ok, result.errors
    reg = _regulator(result)
    assert _pads(reg.out_sense_p) == [("R2", "2")]
    assert reg.out_sense_p.requested_net == "FAR"
    assert reg.out_sense_n is None
    assert any("behind SERIES R1, R2" in i for i in result.infos)


def test_sense_part_off_the_output_net_keeps_its_rail_pad_only():
    """The load's GND pad is on the regulator's other output side, which the
    walk never enters: only its FAR pad is the sense point."""
    result = _parse(_board({"PDN_SENSE_DES": "U2"}))
    assert result.ok, result.errors
    assert _pads(_regulator(result).out_sense_p) == [("U2", "1")]


def test_return_sense_follows_a_series_part_in_the_return():
    """A low-side shunt R3 between GND and the load's return, LRET: the -
    sense at the load's return pin is behind it."""
    shunt = ("R3", _series("0.1", "LRET", "GND"),
             [("1", 6, 50, -5), ("2", GND, 52, -5)])
    load = ("U3", {"Comment": "X"}, [("1", FAR, 50, 0), ("2", 6, 50, -6)])
    proj = _board({"PDN_SENSE_N_DES": "U3", "PDN_SENSE_N_PINS": "2"},
                  extra=[shunt, load])
    proj = _with_net(proj, "LRET")
    result = _parse(proj)
    assert result.ok, result.errors
    reg = _regulator(result)
    assert reg.out_sense_p is None
    assert _pads(reg.out_sense_n) == [("U3", "2")]


def _with_net(proj: ExtractedProject, name: str) -> ExtractedProject:
    from dataclasses import replace
    return replace(proj, nets=(*proj.nets, RawNet(name)))


def test_same_net_sense_is_unchanged():
    """A sense part on the output net resolves exactly as before, with no
    note about SERIES parts."""
    result = _parse(_board({"PDN_SENSE_DES": "R1", "PDN_SENSE_PINS": "1"}))
    assert result.ok, result.errors
    assert _pads(_regulator(result).out_sense_p) == [("R1", "1")]
    assert _regulator(result).out_sense_p.requested_net == "+3V3"
    assert not any("SERIES" in i for i in result.infos)


# --- unsupported: refused with a message that says what to check --------------

def test_a_sense_part_no_series_path_reaches_is_refused():
    other = ("U9", {"Comment": "X"}, [("1", P1V8, 60, 0), ("2", GND, 60, -5)])
    result = _parse(_board({"PDN_SENSE_DES": "U9"}, extra=[other]))
    assert not any(isinstance(d, RegulatorSpec) for d in result.directives)
    (err,) = [e for e in result.errors if "+sense" in e]
    assert "has no pad on the output net '+3V3'" in err
    assert "nor on a net joined to it through SERIES parts" in err
    assert "U9's pads connect to: +1V8, GND" in err
    assert "PDN_ROLE=SERIES" in err
    assert "could be due" not in err


def test_a_part_without_pdn_role_breaks_the_path():
    """R1 carries no PDN_ROLE (and is above the auto-SERIES limit): the
    sense at R2's far pin cannot be reached, and the message says to give
    the part in between PDN_ROLE=SERIES."""
    result = _parse(_board(SENSE_R2, r1_role=False))
    assert not any(isinstance(d, RegulatorSpec) for d in result.directives)
    assert any("nor on a net joined to it through SERIES parts" in e
               and "give it PDN_ROLE=SERIES" in e for e in result.errors)


def test_a_sense_part_on_two_reached_nets_needs_its_pin():
    result = _parse(_board({"PDN_SENSE_DES": "R2"}))
    assert not any(isinstance(d, RegulatorSpec) for d in result.directives)
    assert any("several nets" in e and "FAR, MID" in e
               and "PDN_SENSE_PINS" in e for e in result.errors)


def test_the_generic_wrong_net_hint_no_longer_blames_series_setup():
    """A load named on the wrong net: the hint says to name the pad's net."""
    proj = _board(extra=[("U5", {"PDN_ROLE": "SINK", "PDN_I": "0.1",
                                 "PDN_P_NET": "+3V3", "PDN_N_NET": "GND"},
                          [("1", FAR, 45, 0), ("2", GND, 45, -5)])])
    (err,) = [e for e in _parse(proj).errors if "U5" in e]
    assert "could be due" not in err
    assert "Name the net U5's pad is on" in err


# --- the solve ------------------------------------------------------------------

def _solve(proj: ExtractedProject):
    from pdnsolver import mesh as M

    from fypa.altium.loader import (
        LoadedProject,
        _sample_voltage_at_pin,
        solve_problem_adaptive,
    )
    result = _parse(proj)
    assert result.ok, result.errors
    loaded = LoadedProject(extracted=proj, annotations=result)
    solution = solve_problem_adaptive(loaded, M.Mesher.Config())[0]
    pins = {(p.component_designator, p.pad_designator): p
            for d in result.directives
            for t in ("p", "n", "out_p", "out_n", "in_p", "in_n")
            if getattr(d, t, None) is not None
            for p in getattr(d, t).pins}

    def volts(des: str, pin: str) -> float:
        v = _sample_voltage_at_pin(solution, loaded, pins[(des, pin)])
        assert v is not None
        return v
    return volts


@pytest.fixture(scope="module")
def two_parts():
    return _solve(_board(SENSE_R2))


@pytest.fixture(scope="module")
def local_sense():
    return _solve(_board())


@pytest.mark.parametrize("parts", [1, 2])
def test_sensed_voltage_is_the_set_point(parts, two_parts):
    if parts == 2:
        v = two_parts
        sensed = v("R2", "2") - v("U1", "2")
    else:
        v = _solve(_board({"PDN_SENSE_DES": "U2"}, parts=1))
        sensed = v("U2", "1") - v("U1", "2")
    assert sensed == pytest.approx(SET_POINT, rel=1e-6)


def test_output_pins_sit_above_the_set_point_by_the_series_drops(two_parts):
    v = two_parts
    out = v("U1", "3") - v("U1", "2")
    sensed = v("R2", "2") - v("U1", "2")
    # Each part carries the whole load current: the sense line draws none.
    for des, ohm in (("R1", R1_OHM), ("R2", R2_OHM)):
        amps = (v(des, "1") - v(des, "2")) / ohm
        assert amps == pytest.approx(LOAD_A, rel=1e-6)
    copper = (v("U1", "3") - v("R1", "1")) + (v("R1", "2") - v("R2", "1"))
    assert copper > 0
    series = LOAD_A * (R1_OHM + R2_OHM)
    assert out - sensed == pytest.approx(series + copper, rel=1e-6)
    assert out > SET_POINT + LOAD_A * (R1_OHM + R2_OHM)


def test_power_balances(two_parts, local_sense):
    """Source power = load + SERIES parts + regulator loss + copper loss,
    each current measured on its own. The input current comes from the +5V
    track's drop, calibrated on the locally sensed solve of the same copper
    (where the LDO's input current is the 1 A load)."""
    v, cal = two_parts, local_sense
    r_5v = (cal("J1", "1") - cal("U1", "1")) / LOAD_A
    r_gnd_in = (cal("U1", "2") - cal("J1", "2")) / LOAD_A
    i_in = (v("J1", "1") - v("U1", "1")) / r_5v
    i_out = (v("R1", "1") - v("R1", "2")) / R1_OHM
    assert i_in == pytest.approx(LOAD_A, rel=1e-6)
    assert i_out == pytest.approx(LOAD_A, rel=1e-6)
    p_source = (v("J1", "1") - v("J1", "2")) * i_in
    p_load = (v("U2", "1") - v("U2", "2")) * LOAD_A
    p_series = i_out ** 2 * (R1_OHM + R2_OHM)
    p_ldo = ((v("U1", "1") - v("U1", "2")) * i_in
             - (v("U1", "3") - v("U1", "2")) * i_out)
    p_copper = (i_in ** 2 * (r_5v + r_gnd_in)
                + i_out * ((v("U1", "3") - v("R1", "1"))
                           + (v("R1", "2") - v("R2", "1"))
                           + (v("R2", "2") - v("U2", "1"))
                           + (v("U2", "2") - v("U1", "2"))))
    assert p_ldo > 0
    assert p_source == pytest.approx(p_load + p_series + p_ldo + p_copper,
                                     rel=1e-6)


def test_a_series_diode_in_the_path_is_followed():
    """R2 a diode (0.4 V + 0.05 ohm): the solve still holds the set point
    beyond it, and the output rises by its drop too."""
    diode = _series("0.05", "MID", "FAR", PDN_VF="0.4")
    v = _solve(_board(SENSE_R2, r2=diode))
    assert v("R2", "2") - v("U1", "2") == pytest.approx(SET_POINT, rel=1e-6)
    drop = 0.4 + 0.05 * LOAD_A
    assert v("R2", "1") - v("R2", "2") == pytest.approx(drop, rel=1e-6)
    assert v("U1", "3") - v("U1", "2") > SET_POINT + 0.45 + R1_OHM * LOAD_A

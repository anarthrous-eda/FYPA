"""The loader's "REGULATOR ...: IN_P is on net ..., which is also fed through
a SERIES element" warning (``fypa.altium.loader.build_problem``).

It is for a regulator whose input net has a SERIES element on it (a ferrite
bead, a fuse): the regulator's input current flows through that element as
well as the loads do. It used to fire on every external-FET and multi-phase
stage too, naming the stage's own switch node and meaning the stage's own
high-side FET, which is part of the regulator and not a feed to it.
"""
from __future__ import annotations

import logging

import pytest

from fypa.altium.annotations import (
    RegulatorSpec,
    ResistorSpec,
    parse_annotations,
)
from fypa.altium.extract import RawNet, RawSchComponent
from fypa.altium.loader import _regulators_fed_through_series
from tests.test_smps_external_path import (
    _buckboost_proj,
    _minimal_proj,
    _pad,
    _pcb,
)

WARNING = "which is also fed through a SERIES element"


def _project(nets, parts):
    """A board from ``(designator, parameters, {pin: net name})`` parts."""
    index = {name: i for i, name in enumerate(nets)}
    return _minimal_proj(
        nets=tuple(RawNet(n) for n in nets),
        sch_components=tuple(
            RawSchComponent(designator=des, schdoc_name="Pwr.SchDoc",
                            parameters=dict(params), pin_designators=tuple(pins))
            for des, params, pins in parts),
        pcb_components=tuple(_pcb(des, i) for i, (des, _p, _n) in enumerate(parts)),
        pads=tuple(_pad(ci, pin, index[net], x=float(ci))
                   for ci, (_des, _params, pins) in enumerate(parts)
                   for pin, net in pins.items()))


def _found(nets, parts):
    proj = _project(nets, parts)
    result = parse_annotations(proj, enabled_layers=[1])
    assert result.ok, result.errors
    return _regulators_fed_through_series(result.directives, proj.nets), result


def _source(net, volts="12"):
    return {"PDN_ROLE": "SOURCE", "PDN_V": volts, "PDN_P_NET": net,
            "PDN_N_NET": "GND"}


def _sink(net, amps="1"):
    return {"PDN_ROLE": "SINK", "PDN_I": amps, "PDN_P_NET": net,
            "PDN_N_NET": "GND"}


def _smps(volts, vin="VIN", **extra):
    return {"PDN_ROLE": "REGULATOR", "PDN_REGULATOR_TYPE": "SMPS",
            "PDN_REGULATOR_EFFICIENCY": "0.9", "PDN_V": volts,
            "PDN_IN_P_NET": vin, "PDN_IN_N_NET": "GND",
            "PDN_OUT_P_NET": "VOUT", "PDN_OUT_N_NET": "GND", **extra}


_PATH = {"PDN_ROLE": "PATH", "PDN_R": "10m", "PDN_P_PINS": "1", "PDN_N_PINS": "2"}
_REG_PINS = {"1": "VIN", "2": "GND", "3": "VOUT"}


def _two_phase(source_net="VIN"):
    """A two-phase buck with a high-side FET, a low-side FET and an inductor
    per phase, all PATH parts (the stage of user guide 4.7)."""
    return [
        ("J1", _source(source_net), {"1": source_net, "2": "GND"}),
        ("U2", _smps("1", PDN_SMPS_TOPOLOGY="BUCK", PDN_PHASE_NETS="SW_A, SW_B"),
         _REG_PINS),
        ("QHA", _PATH, {"1": "VIN", "2": "SW_A"}),
        ("QLA", _PATH, {"1": "SW_A", "2": "GND"}),
        ("LA", {"PDN_ROLE": "PATH", "PDN_R": "2m"}, {"1": "SW_A", "2": "VOUT"}),
        ("QHB", _PATH, {"1": "VIN", "2": "SW_B"}),
        ("QLB", _PATH, {"1": "SW_B", "2": "GND"}),
        ("LB", {"PDN_ROLE": "PATH", "PDN_R": "2m"}, {"1": "SW_B", "2": "VOUT"}),
        ("U9", _sink("VOUT", "10"), {"1": "VOUT", "2": "GND"}),
    ]


def test_ldo_behind_a_series_part_is_reported():
    """The case the warning is for: the LDO's input current comes through R1."""
    found, _ = _found(["GND", "VA", "VB", "V3V3"], [
        ("J1", _source("VA", "5"), {"1": "VA", "2": "GND"}),
        ("R1", {"PDN_ROLE": "SERIES", "PDN_R": "0.1"}, {"1": "VA", "2": "VB"}),
        ("U3", {"PDN_ROLE": "REGULATOR", "PDN_REGULATOR_TYPE": "LDO",
                "PDN_V": "3.3", "PDN_IN_P_NET": "VB", "PDN_IN_N_NET": "GND",
                "PDN_OUT_P_NET": "V3V3", "PDN_OUT_N_NET": "GND"},
         {"1": "VB", "2": "GND", "3": "V3V3"}),
        ("U5", _sink("V3V3"), {"1": "V3V3", "2": "GND"}),
    ])
    assert found == [("U3", "VB")]


def test_regulator_without_a_series_part_is_not_reported():
    found, _ = _found(["GND", "VIN", "VOUT"], [
        ("J1", _source("VIN"), {"1": "VIN", "2": "GND"}),
        ("U2", _smps("5"), _REG_PINS),
        ("U9", _sink("VOUT"), {"1": "VOUT", "2": "GND"}),
    ])
    assert found == []


def test_external_fet_buck_is_not_reported_for_its_own_fet():
    """One phase: the element sits on the inductor with IN_P on the switch
    node, and the high-side FET is a SERIES element from VIN to that node.
    That is the stage, not a second feed."""
    found, result = _found(["GND", "VIN", "SW", "VOUT"], [
        ("J1", _source("VIN"), {"1": "VIN", "2": "GND"}),
        ("U2", _smps("1", PDN_SMPS_TOPOLOGY="BUCK", PDN_SW1_NET="SW"), _REG_PINS),
        ("QH", _PATH, {"1": "VIN", "2": "SW"}),
        ("QL", _PATH, {"1": "SW", "2": "GND"}),
        ("L1", {"PDN_ROLE": "PATH", "PDN_R": "2m"}, {"1": "SW", "2": "VOUT"}),
        ("U9", _sink("VOUT", "5"), {"1": "VOUT", "2": "GND"}),
    ])
    # What made the old test fire: IN_P on the switch node, and the FET a
    # SERIES element with a pad there.
    (reg,) = [d for d in result.directives if isinstance(d, RegulatorSpec)]
    assert reg.cut_resistance is not None
    assert {p.net_index for p in reg.in_p.pins} == {2}
    assert "QH" in {d.designator for d in result.directives
                    if isinstance(d, ResistorSpec)}
    assert found == []


def test_multi_phase_stage_is_not_reported_for_its_own_fets():
    found, result = _found(["GND", "VIN", "SW_A", "SW_B", "VOUT"], _two_phase())
    assert {"QHA", "QHB"} <= {d.designator for d in result.directives
                              if isinstance(d, ResistorSpec)}
    assert found == []


def test_external_fet_boost_is_not_reported_for_its_own_inductor():
    """A boost's inductor joins VIN to the switch node, and reaches the solve
    as a SERIES element too."""
    found, _ = _found(["GND", "VIN", "SW", "VOUT"], [
        ("J1", _source("VIN", "5"), {"1": "VIN", "2": "GND"}),
        ("U2", _smps("12", PDN_SMPS_TOPOLOGY="BOOST", PDN_SW1_NET="SW"), _REG_PINS),
        ("L1", {"PDN_ROLE": "PATH", "PDN_R": "5m"}, {"1": "VIN", "2": "SW"}),
        ("QL", _PATH, {"1": "SW", "2": "GND"}),
        ("QH", _PATH, {"1": "SW", "2": "VOUT"}),
        ("U9", _sink("VOUT"), {"1": "VOUT", "2": "GND"}),
    ])
    assert found == []


def test_buck_boost_with_a_shunt_in_its_inductor_chain_is_not_reported():
    proj = _buckboost_proj()
    result = parse_annotations(proj, enabled_layers=[1])
    assert result.ok, result.errors
    assert _regulators_fed_through_series(result.directives, proj.nets) == []


def test_series_part_ahead_of_a_multi_phase_stage_is_still_reported():
    """A bead between the supply and the stage's VIN does carry the stage's
    input current. The net named is the one the user gave as the input, not
    the switch node the element was moved to."""
    parts = _two_phase(source_net="VRAW")
    parts.insert(1, ("FB1", {"PDN_ROLE": "SERIES", "PDN_R": "0.02"},
                     {"1": "VRAW", "2": "VIN"}))
    found, _ = _found(["GND", "VRAW", "VIN", "SW_A", "SW_B", "VOUT"], parts)
    assert found == [("U2", "VIN")]


def test_one_warning_for_a_regulator_with_several_input_pins():
    found, _ = _found(["GND", "VA", "VB", "V3V3"], [
        ("J1", _source("VA", "5"), {"1": "VA", "2": "GND"}),
        ("R1", {"PDN_ROLE": "SERIES", "PDN_R": "0.1"}, {"1": "VA", "2": "VB"}),
        ("U3", {"PDN_ROLE": "REGULATOR", "PDN_REGULATOR_TYPE": "LDO",
                "PDN_V": "3.3", "PDN_IN_P_NET": "VB", "PDN_IN_N_NET": "GND",
                "PDN_OUT_P_NET": "V3V3", "PDN_OUT_N_NET": "GND"},
         {"1": "VB", "2": "GND", "3": "V3V3", "4": "VB", "5": "VB"}),
        ("U5", _sink("V3V3"), {"1": "V3V3", "2": "GND"}),
    ])
    assert found == [("U3", "VB")]


def test_the_solve_log_follows(caplog):
    """Through the loader: the two-phase buck of the validation suite logs no
    such warning, and the LDO behind a SERIES resistor still does."""
    coverage = pytest.importorskip("fypa.validation.coverage")

    def said(case) -> list[str]:
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="fypa.altium.loader"):
            case()
        return [r.getMessage() for r in caplog.records if WARNING in r.getMessage()]

    assert said(coverage.two_phase_buck) == []
    ldo = said(coverage.worst_case)
    assert ldo and all(m.startswith("REGULATOR U3: IN_P is on net 'VB'") for m in ldo)

"""Negative rails (an inverting converter's -15 V) through the checks.

The rule throughout: a negative rail is checked in *size* space - every
voltage times -1 - so it must give exactly the numbers and verdicts of its
mirror image, a +15 V rail with every potential's sign flipped. Limits are
sizes on both (``PDN_MIN_V = 14.5`` on -15 V); what the user reads is the
real, signed voltage.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from fypa.report import checks
from fypa.report.collect import _Context
from fypa.report.model import FAIL, RailReport, ReportSettings
from fypa.worst_case import rail_polarity, rail_ranges, regulator_input_minimum

# --- a source and one load, solved, as metadata + pin voltages ---------------------


def _pin(net: str, pad: str, x: float) -> dict:
    return {"net": net, "pad": pad, "layer_id": 1, "x_mm": x, "y_mm": 0.0}


def _design(sign: int, *, min_v: float = 14.5, max_v: float = 15.4):
    """A ``sign`` x 15 V source with a ±0.3 V range and a 0.1 A load whose
    pins solved at mirrored potentials. Returns ``(directives, pin_v,
    rail)``. The load current is negative on the negative rail, as the
    loader leaves it (fypa.altium.loader._reverse_sinks_on_negative_rails)."""
    rail = "+15V" if sign > 0 else "-15V"
    src_p, src_n = _pin(rail, "1", 0.0), _pin("GND", "2", 1.0)
    p1, p2 = _pin(rail, "1", 10.0), _pin(rail, "2", 11.0)
    n1, n2 = _pin("GND", "3", 12.0), _pin("GND", "4", 13.0)
    src = {"role": "SOURCE", "label": "J1", "value": 15.0 * sign,
           "v_min": (14.7 if sign > 0 else -15.3),
           "v_max": (15.3 if sign > 0 else -14.7),
           "terminals": {"P": {"pins": [src_p]}, "N": {"pins": [src_n]}}}
    load = {"role": "SINK", "label": "U3", "value": 0.1 * sign,
            "min_voltage": min_v, "max_voltage": max_v,
            "terminals": {"P": {"pins": [p1, p2]}, "N": {"pins": [n1, n2]}}}
    pin_v = {
        (0, "P"): [(src_p, 15.0 * sign)], (0, "N"): [(src_n, 0.0)],
        # Worst supply pin p1 (nearest 0 V), worst return n1 (pushed the
        # rail's way - the load current returns through GND).
        (1, "P"): [(p1, 14.9 * sign), (p2, 14.95 * sign)],
        (1, "N"): [(n1, 0.01 * sign), (n2, -0.01 * sign)],
    }
    return [src, load], pin_v, rail


def _rail(sign: int, settings: ReportSettings | None = None, **kw
          ) -> RailReport:
    """The report's rail for :func:`_design`, built the way
    :func:`fypa.report.collect.topology_results` builds it."""
    settings = settings or ReportSettings()
    directives, pin_v, name = _design(sign, **kw)
    r2m = {name: [name], "GND": ["GND"]}
    n2r = {n: r for r, members in r2m.items() for n in members}
    sampler = SimpleNamespace(layer_name=lambda _lid: "Top")
    ctx = _Context(sampler, {}, directives, pin_v, r2m, n2r, settings)
    di, src, setpoint = ctx.setpoint_source(ctx.sources_of(name))
    rail = RailReport(name=name, kind="supply", members=[name],
                      nominal_v=None, source_label="", load_a=None,
                      polarity=ctx.polarity(name))
    ctx._loads(rail, setpoint, ctx.source_return_v(di, src))
    checks.rail_findings(rail, settings)
    return rail


def test_a_negative_rail_reads_as_its_mirror_image() -> None:
    pos, neg = _rail(+1), _rail(-1)
    assert (pos.polarity, neg.polarity) == (1, -1)
    (lp,), (ln,) = pos.loads, neg.loads
    for field in ("v_load", "drop_v", "return_drop_v", "margin_v", "v_low",
                  "margin_low_v", "v_high", "margin_high_v", "current_a"):
        assert getattr(ln, field) == pytest.approx(getattr(lp, field)), field
    assert ln.worst_pin == lp.worst_pin == "1"
    assert ln.status == lp.status
    assert [f.code for f in neg.findings] == [f.code for f in pos.findings]
    assert neg.nominal_v == pytest.approx(15.0)
    assert (neg.source_min_v, neg.source_max_v) == pytest.approx((14.7, 15.3))
    # The numbers: 14.9 V pin less 10 mV of return, 110 mV short of 15 V.
    assert ln.v_load == pytest.approx(14.89)
    assert ln.drop_v == pytest.approx(0.11)
    assert ln.margin_v == pytest.approx(0.39)
    # Shown as real voltages.
    assert neg.signed(ln.v_load) == pytest.approx(-14.89)
    assert neg.signed_range(neg.source_min_v, neg.source_max_v) == \
        pytest.approx((-15.3, -14.7))


def test_a_drop_budget_judges_the_size_of_the_drop() -> None:
    """A 110 mV drop on 15 V is 0.7 %: inside a 5 % budget on either sign
    (before, the negative rail's drop was -110 mV against -750 mV, and
    "exceeded" it), over a 0.5 % one on either."""
    for sign in (+1, -1):
        rail = _rail(sign, ReportSettings(drop_budget_pct=5.0))
        assert "drop-budget" not in {f.code for f in rail.findings}, sign
        rail = _rail(sign, ReportSettings(drop_budget_pct=0.5))
        assert "drop-budget" in {f.code for f in rail.findings}, sign


def test_a_negative_rail_failure_names_real_voltages() -> None:
    rail = _rail(-1, min_v=14.95)
    (finding,) = [f for f in rail.findings if f.code == "below-min-v"]
    assert finding.severity == FAIL
    assert "U3 at -14.890 V" in finding.title
    assert "nearer 0 V than PDN_MIN_V -14.950 V" in finding.title
    assert "Pin nearest 0 V 1" in finding.detail


def test_negative_rail_limits_show_as_the_voltages_they_bound() -> None:
    from fypa.report import html

    pos, neg = _rail(+1), _rail(-1)
    assert html.dc_limit_text(pos.loads[0], pos) == "14.500 – 15.400 V"
    assert html.dc_limit_text(neg.loads[0], neg) == "-15.400 – -14.500 V"
    neg.loads[0].max_v = None
    assert html.dc_limit_text(neg.loads[0], neg) == "≤ -14.500 V"


def test_gauge_tooltip_shows_real_voltages_on_a_negative_rail() -> None:
    from fypa.topology.gauges import reading_for

    rail = _rail(-1)
    reading = reading_for(rail.loads[0], rail)
    assert reading is not None
    # The gauge itself is in sizes, against limits written as sizes.
    assert reading.nominal == pytest.approx(14.89)
    assert "-14.89 V with the supply at nominal" in reading.tooltip
    assert "Supply -15 V (range -15.3–-14.7 V)" in reading.tooltip
    assert "the gauge and the limits are sizes" in reading.tooltip


# --- worst-case helpers ------------------------------------------------------------


def test_a_negative_rails_range_is_mirrored_into_size_space() -> None:
    src = {"role": "SOURCE", "value": -15.0, "v_min": -15.5, "v_max": -14.8,
           "terminals": {"P": {"pins": [{"net": "-15V"}]}}}
    (rng,) = rail_ranges([src], {"-15V": ["-15V"]}).values()
    assert rng.polarity == -1
    assert rng.nominal == pytest.approx(15.0)
    # 0.2 V towards 0 V ("low"), 0.5 V away from it ("high").
    assert (rng.low, rng.high) == pytest.approx((0.2, 0.5))
    assert rail_polarity([src], {"-15V"}) == -1
    assert rail_polarity([src], {"+5V"}) == 1


def test_a_negative_regulators_input_minimum_is_a_size() -> None:
    """-18 V to -15 V LDO, 1 V dropout: the input needs 16 V (size) at the
    output's -15 V nominal, 16.5 V at its -15.5 V end."""
    reg = {"role": "REGULATOR", "value": -15.0, "dropout": 1.0}
    assert regulator_input_minimum(reg)[0] == pytest.approx(16.0)
    reg["v_min"] = -15.5
    assert regulator_input_minimum(reg)[0] == pytest.approx(16.5)


# --- the viewer's node table -------------------------------------------------------


def _node_rows(sign: int) -> list[dict]:
    from fypa.solution_sampling import compute_node_rows

    directives, pin_v, name = _design(sign)
    by_xy = {(pin["net"], pin["x_mm"]): v
             for pins in pin_v.values() for pin, v in pins}

    def sample_batch(requests):
        return {key: (by_xy[(net, x)], 0.0, 1.0)
                for (_phys, net), pts in requests.items()
                for key, x, _y in pts}

    sampler = SimpleNamespace(metadata={"directives": directives},
                              id_to_phys={1: "Top"},
                              sample_batch=sample_batch)
    return compute_node_rows(sampler, {name: [name], "GND": ["GND"]})


def test_node_table_checks_a_negative_rail_in_sizes() -> None:
    pos, neg = _node_rows(+1), _node_rows(-1)
    assert len(pos) == len(neg)
    for rp, rn in zip(pos, neg):
        if rp["net"] == "GND":
            continue        # the return has no supply: not mirrored
        assert rn["status"] == rp["status"]
        for key in ("margin", "margin_typical", "drop"):
            if rp[key] is None:
                assert rn[key] is None
            else:
                assert rn[key] == pytest.approx(rp[key]), key
        # The table shows the real voltages.
        if rp["voltage"] is not None:
            assert rn["voltage"] == pytest.approx(-rp["voltage"])
    load_pin = next(r for r in neg if r["designator"] == "U3"
                    and r["terminal"] == "P" and r["pad"] == "1")
    assert load_pin["status"] == "PASS"
    assert load_pin["margin_typical"] == pytest.approx(0.4)
    # Worst case at the supply's end nearest 0 V: -14.9 + 0.3 = -14.6 V.
    assert load_pin["voltage_high"] == pytest.approx(-14.6)


# --- schematic regulators and loads ------------------------------------------------


def _inverting_proj(**reg_extra):
    """SOURCE J1 at +5 V and REGULATOR U2 making -15 V from it."""
    from fypa.altium.extract import (
        Pt2D,
        RawNet,
        RawPcbComponent,
        RawSchComponent,
    )
    from tests.test_annotations import _minimal_proj, _pad

    reg = {"PDN_ROLE": "REGULATOR", "PDN_V": "-15",
           "PDN_REGULATOR_TYPE": "SMPS", "PDN_REGULATOR_EFFICIENCY": "0.8",
           "PDN_OUT_P_NET": "-15V", "PDN_OUT_N_NET": "GND",
           "PDN_IN_P_NET": "+5V", "PDN_IN_N_NET": "GND"}
    reg.update(reg_extra)
    return _minimal_proj(
        nets=(RawNet("GND"), RawNet("+5V"), RawNet("-15V")),
        sch_components=(
            RawSchComponent(designator="J1", schdoc_name="Pwr.SchDoc",
                            parameters={"PDN_ROLE": "SOURCE", "PDN_V": "5",
                                        "PDN_P_NET": "+5V",
                                        "PDN_N_NET": "GND"},
                            pin_designators=("1", "2")),
            RawSchComponent(designator="U2", schdoc_name="Pwr.SchDoc",
                            parameters=reg,
                            pin_designators=("1", "2", "3", "4")),
        ),
        pcb_components=(
            RawPcbComponent(designator="J1", center=Pt2D(-5, 0),
                            rotation_deg=0.0, layer_name="TOP",
                            footprint="CONN", source_designator="J1"),
            RawPcbComponent(designator="U2", center=Pt2D(0, 0),
                            rotation_deg=0.0, layer_name="TOP",
                            footprint="SOT", source_designator="U2"),
        ),
        pads=(_pad(0, "1", 1, -5), _pad(0, "2", 0, -4),
              _pad(1, "1", 2, 0), _pad(1, "2", 0, 1),
              _pad(1, "3", 1, 2), _pad(1, "4", 0, 3)),
    )


def test_a_schematic_smps_takes_a_negative_output_with_a_signed_gain() -> None:
    from fypa.altium.annotations import RegulatorSpec, parse_annotations

    result = parse_annotations(_inverting_proj(), enabled_layers=[1])
    assert result.ok, result.errors
    (reg,) = [d for d in result.directives if isinstance(d, RegulatorSpec)]
    assert reg.voltage == -15.0
    assert reg.gain == pytest.approx(-15.0 / (5.0 * 0.8))
    assert reg.adaptive_gain_eligible


def test_an_inverter_topology_keeps_the_sign_of_its_output() -> None:
    from fypa.altium.annotations import RegulatorSpec, parse_annotations

    result = parse_annotations(_inverting_proj(PDN_SMPS_TOPOLOGY="INVERTER"),
                               enabled_layers=[1])
    (reg,) = [d for d in result.directives if isinstance(d, RegulatorSpec)]
    assert reg.gain == pytest.approx(-1.0 / 0.8)


def test_a_negative_load_limit_is_refused_as_not_a_size() -> None:
    from fypa.altium.annotations import _optional_limit
    from fypa.altium.annotations import AnnotationResult

    result = AnnotationResult()
    ok, value = _optional_limit({"PDN_MIN_V": "-14.5"}, "PDN_MIN_V",
                                "SINK on U3", result, positive=True)
    assert (ok, value) == (False, None)
    assert "write 14.5, not -14.5" in result.errors[0]


def _loaded(directives):
    from fypa.altium.annotations import AnnotationResult

    return SimpleNamespace(
        extracted=SimpleNamespace(nets=[SimpleNamespace(name=n) for n in
                                        ("GND", "-15V", "+5V")]),
        annotations=AnnotationResult(directives=list(directives)))


def test_schematic_loads_on_a_negative_rail_are_turned_round() -> None:
    from fypa.altium.annotations import SinkSpec, SourceSpec
    from fypa.altium.loader import _reverse_sinks_on_negative_rails
    from tests.test_annotations import _term

    neg = SourceSpec(designator="J1", schdoc_name="s", voltage=-15.0,
                     p=_term(1), n=_term(0))
    pos = SourceSpec(designator="J2", schdoc_name="s", voltage=5.0,
                     p=_term(2), n=_term(0))
    sinks = [SinkSpec(designator=f"U{i}", schdoc_name="s", current=cur,
                      p=_term(net), n=_term(0))
             for i, (net, cur) in enumerate(((1, 0.1), (2, 0.2), (1, -0.3)))]
    loaded = _loaded([neg, pos, *sinks])
    _reverse_sinks_on_negative_rails(loaded)
    _reverse_sinks_on_negative_rails(loaded)    # a rebuild: no change
    got = {d.designator: d.current for d in loaded.annotations.directives
           if isinstance(d, SinkSpec)}
    # Turned round on -15 V; +5 V untouched; a load already written with a
    # negative PDN_I on the negative rail (the old workaround) stays.
    assert got == pytest.approx({"U0": -0.1, "U1": 0.2, "U2": -0.3})


def test_the_legacy_out_p_gnd_form_is_left_alone() -> None:
    """``OUT_P = GND``, ``OUT_N = -15V`` with a positive PDN_V and its load
    written P = GND, N = -15V: no negative supply on any rail, so nothing
    is turned round."""
    from fypa.altium.annotations import SinkSpec, SourceSpec
    from fypa.altium.loader import _reverse_sinks_on_negative_rails
    from tests.test_annotations import _term

    src = SourceSpec(designator="J1", schdoc_name="s", voltage=15.0,
                     p=_term(0), n=_term(1))
    load = SinkSpec(designator="U1", schdoc_name="s", current=0.1,
                    p=_term(0), n=_term(1))
    loaded = _loaded([src, load])
    _reverse_sinks_on_negative_rails(loaded)
    assert loaded.annotations.directives[1].current == pytest.approx(0.1)

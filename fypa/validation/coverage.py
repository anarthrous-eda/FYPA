"""The rest of FYPA, one check each.

The other suites test the DC copper solve in depth. This one gives every
other feature one small independent check, so that each has some evidence
behind it:

* **Regulators** - an LDO after a buck, a negative output, a two-phase buck.
* **Series parts and diodes** - a resistor, a diode on its straight line and
  on its datasheet curve, and a non-synchronous buck's freewheel diode.
* **Remote sense** - a source and a regulator sensing at their load.
* **Electrothermal** - a strip heating itself, in closed form.
* **What-If** - copper weight, temperature and via plating on the Sandbox.
* **Worst case and sensitivity** - against solving every corner outright.

Where the feature lives in the loader (schematic parameters, the regulator
gain, PATH stages, worst case), the board is an Altium project built in code
- pads, fills and schematic parameters - and goes through the path a real
design takes: :func:`fypa.altium.annotations.parse_annotations`, then
:func:`fypa.altium.loader.solve_problem_adaptive`, and where a table reads
the result, :func:`fypa.altium.loader.build_solve_metadata` and the Nodes
table's :func:`fypa.solution_sampling.compute_node_rows`. Remote sense and
the electrothermal strip are solver features and are built as solver
problems. The What-If rows solve the shipped Sandbox design.

Every reference is a hand formula or an outright solve of the case the
feature claims to stand for, never FYPA's figure from the same path.

The cases are circuits, not meshes: they run once, at the default mesh.
"""
from __future__ import annotations

import contextlib
import dataclasses
import logging
import math
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

import numpy as np
from shapely.geometry import MultiPolygon, Point, box

from pdnsolver import problem as P
from pdnsolver import solver as S

from .core import Check, Solved, solve

if TYPE_CHECKING:
    from fypa.altium.loader import LoadedProject, SolveSettings
    from fypa.topology.metadata_schema import TopologyMetadata

log = logging.getLogger(__name__)

REGULATORS = "Regulators"
SERIES = "Series parts and diodes"
REMOTE_SENSE = "Remote sense"
THERMAL = "Electrothermal"
WHATIF = "What-If scaling"
WORST = "Worst case and sensitivity"

# A circuit identity: the model holds it exactly, so only round-off remains.
TOL_EXACT = 1e-6
# A current read through the copper with the Current Cut tool's arithmetic.
# On a uniform strip it is exact; the mark allows for the solver's residual.
TOL_CUT = 1e-6
# Against a closed form that the discretised copper only approaches.
TOL_CLOSED = 0.01

# ---------------------------------------------------------------- the boards

# Each net is a 2 mm strip of 1 oz copper on Top, 40 mm long, the strips
# 4 mm apart. A pin is a 1 mm square pad on its net's strip at a given x.
_PITCH_MM = 4.0
_STRIP_W_MM = 2.0
_STRIP_L_MM = 40.0
_PAD_MM = 1.0
_TOP = 1


@dataclass(frozen=True)
class _Part:
    designator: str
    params: dict[str, str]
    pins: dict[str, tuple[str, float]]    # pin -> (net, x mm)


def _project(nets: list[str], parts: list[_Part]):
    """An Altium project in memory: one fill per net, the parts' pads, and
    their schematic parameters."""
    from fypa.altium.extract import (
        ExtractedProject,
        Pt2D,
        RawFill,
        RawNet,
        RawPad,
        RawPcbComponent,
        RawSchComponent,
        RawStackupLayer,
    )

    index = {n: i for i, n in enumerate(nets)}
    fills = tuple(
        RawFill(x1_mm=0.0, y1_mm=_PITCH_MM * k, x2_mm=_STRIP_L_MM,
                y2_mm=_PITCH_MM * k + _STRIP_W_MM, rotation_deg=0.0,
                layer_id=_TOP, net_index=k, is_keepout=False)
        for k in range(len(nets)))
    pads, pcb, sch = [], [], []
    for ci, part in enumerate(parts):
        for pin, (net, x) in part.pins.items():
            pads.append(RawPad(
                center=Pt2D(x, _strip_y(index[net])), width_mm=_PAD_MM,
                height_mm=_PAD_MM, hole_mm=0.0, shape=2, rotation_deg=0.0,
                layer_id=_TOP, net_index=index[net], designator=pin,
                component_index=ci, is_through_hole=False, is_smt=True))
        pcb.append(RawPcbComponent(
            designator=part.designator, center=Pt2D(0.0, 0.0),
            rotation_deg=0.0, layer_name="TOP", footprint="X",
            source_designator=part.designator))
        sch.append(RawSchComponent(
            designator=part.designator, schdoc_name="Coverage.SchDoc",
            parameters=dict(part.params), pin_designators=tuple(part.pins)))
    return ExtractedProject(
        prjpcb_path=Path("Coverage.PrjPcb"), pcbdoc_path=Path("Coverage.PcbDoc"),
        tracks=(), arcs=(), vias=(), pads=tuple(pads), regions=(),
        shape_based_regions=(), fills=fills, pcb_components=tuple(pcb),
        nets=tuple(RawNet(n) for n in nets),
        stackup=(RawStackupLayer(
            layer_id=_TOP, name="Top", copper_thickness_mm=0.035,
            dielectric_thickness_mm=0.0, next_layer_id=0, is_plane=False,
            plane_net_name=None, mech_enabled=True),),
        sch_components=tuple(sch), compiled_netlist=None)


def _strip_y(k: int) -> float:
    """Centre line of the k-th net's strip."""
    return _PITCH_MM * k + _STRIP_W_MM / 2


@contextlib.contextmanager
def _settings(settings=None):
    """Apply solve settings to the loader's module constants, as the solve
    worker does, and put the defaults back afterwards."""
    from fypa.altium.loader import SolveSettings

    s = settings if settings is not None else SolveSettings()
    s.apply_to_modules()
    try:
        yield s
    finally:
        SolveSettings().apply_to_modules()


@dataclass
class _Run:
    """A board solved through the loader."""

    nets: list[str]
    loaded: LoadedProject
    solution: S.Solution
    problem: P.Problem
    extras: tuple
    adaptive: dict
    settings: SolveSettings

    def __post_init__(self) -> None:
        self.solved = Solved(self.solution, list(self.problem.layers))
        self.layer_of = {}
        for i, lay in enumerate(self.problem.layers):
            self.layer_of[lay.name.split("|", 1)[1]] = i

    def v(self, net: str, x: float) -> float:
        """Potential of the pad (or copper) on ``net`` at ``x``."""
        return self.solved.v_at(self.layer_of[net], x,
                                 _strip_y(self.nets.index(net)))

    def across(self, net_a: str, x_a: float, net_b: str, x_b: float) -> float:
        return self.v(net_a, x_a) - self.v(net_b, x_b)

    def amps(self, net: str, x: float) -> float:
        """Current along ``net``'s strip in +x, through a cut across it at
        ``x`` (the Current Cut tool's arithmetic)."""
        y0 = _PITCH_MM * self.nets.index(net)
        return self.solved.cut(self.layer_of[net], (x, y0 - 0.5),
                               (x, y0 + _STRIP_W_MM + 0.5))

    def metadata(self) -> dict:
        from fypa.altium.loader import build_solve_metadata

        (via_records, stub_pieces, per_net_layers) = self.extras
        return build_solve_metadata(
            self.loaded, self.problem, compact_primitives=True,
            mesher_config=self.settings.mesher_config(),
            solver_info=self.solution.solver_info,
            via_segment_records=via_records, settings=self.settings,
            stub_pieces_by_pair=stub_pieces, per_net_layers=per_net_layers,
            regulator_adaptive_gain=self.adaptive)

    def node_rows(self) -> list[dict]:
        """The Nodes table (and the report's pin figures) for this solve."""
        from fypa.lean_solution import to_lean_solution
        from fypa.rail_groups import compute_rail_groups
        from fypa.solution_sampling import SolutionSampler, compute_node_rows

        md = self.metadata()
        _names, rails = compute_rail_groups(cast("TopologyMetadata", md))
        return compute_node_rows(
            SolutionSampler(to_lean_solution(self.solution), md), rails)


def _solve_board(nets: list[str], parts: list[_Part], *, settings=None,
                 adaptive: bool = False) -> _Run:
    """Parse the parts' parameters and solve, as a loaded design is."""
    from fypa.altium.annotations import parse_annotations
    from fypa.altium.loader import LoadedProject, solve_problem_adaptive

    proj = _project(nets, parts)
    ann = parse_annotations(proj, enabled_layers=[_TOP])
    if ann.errors:
        raise ValueError(f"coverage board: {ann.errors}")
    loaded = LoadedProject(proj, ann)
    with _settings(settings) as s:
        S.free_mesh_assembly_cache()
        (sol, prob, via_records, stub_pieces, per_net_layers,
         info) = solve_problem_adaptive(
            loaded, s.mesher_config(), adaptive_regulator_gain=adaptive,
            thermal_config=s.thermal_config())
    return _Run(nets, loaded, cast(S.Solution, sol), prob,
                (via_records, stub_pieces, per_net_layers), info, s)


def _src(net: str, volts: float, **extra) -> dict:
    params = {"PDN_ROLE": "SOURCE", "PDN_V": f"{volts:g}", "PDN_P_NET": net,
              "PDN_N_NET": "GND"}
    params.update(extra)
    return params


def _sink(net: str, amps: float, **extra) -> dict:
    params = {"PDN_ROLE": "SINK", "PDN_I": f"{amps:g}", "PDN_P_NET": net,
              "PDN_N_NET": "GND"}
    params.update(extra)
    return params


# ---------------------------------------------------------------- regulators

def ldo_after_buck(mesh_size: float | None = None) -> list[Check]:
    """12 V source -> buck to 5 V (SMPS, 85 %) -> LDO to 3.3 V (5 mA
    quiescent) with 1 A on 5 V and 0.5 A on 3.3 V, the chain of user guide
    section 4.6. The buck's gain comes from its type and efficiency and the
    12 V found upstream (section 4.3)."""
    v_in, v_buck, eta, v_ldo = 12.0, 5.0, 0.85, 3.3
    i5, i33, iq = 1.0, 0.5, 0.005
    nets = ["GND", "VIN", "V5", "V3V3"]
    parts = [
        _Part("J1", _src("VIN", v_in), {"1": ("VIN", 2.0), "2": ("GND", 2.0)}),
        _Part("U2", {"PDN_ROLE": "REGULATOR", "PDN_REGULATOR_TYPE": "SMPS",
                     "PDN_REGULATOR_EFFICIENCY": f"{eta:g}",
                     "PDN_V": f"{v_buck:g}",
                     "PDN_IN_P_NET": "VIN", "PDN_IN_N_NET": "GND",
                     "PDN_OUT_P_NET": "V5", "PDN_OUT_N_NET": "GND"},
              {"1": ("VIN", 30.0), "2": ("GND", 12.0), "3": ("V5", 2.0)}),
        _Part("U3", {"PDN_ROLE": "REGULATOR", "PDN_REGULATOR_TYPE": "LDO",
                     "PDN_V": f"{v_ldo:g}", "PDN_QUIESCENT": "5mA",
                     "PDN_IN_P_NET": "V5", "PDN_IN_N_NET": "GND",
                     "PDN_OUT_P_NET": "V3V3", "PDN_OUT_N_NET": "GND"},
              {"1": ("V5", 38.0), "2": ("GND", 22.0), "3": ("V3V3", 2.0)}),
        _Part("U4", _sink("V3V3", i33), {"1": ("V3V3", 38.0), "2": ("GND", 32.0)}),
        _Part("U5", _sink("V5", i5), {"1": ("V5", 20.0), "2": ("GND", 38.0)}),
    ]
    run = _solve_board(nets, parts)
    i_ldo_in = i33 + iq
    i_buck_out = i5 + i_ldo_in
    i_buck_in = v_buck * i_buck_out / (v_in * eta)
    p_in = run.across("VIN", 2.0, "GND", 2.0) * run.amps("VIN", 16.0)
    p_out = run.across("V5", 2.0, "GND", 12.0) * run.amps("V5", 11.0)

    rows = [
        Check(REGULATORS, "Buck 12 V to 5 V: output across its pins",
              run.across("V5", 2.0, "GND", 12.0), v_buck, "V", TOL_EXACT),
        Check(REGULATORS, "LDO 5 V to 3.3 V: output across its pins",
              run.across("V3V3", 2.0, "GND", 22.0), v_ldo, "V", TOL_EXACT),
        Check(REGULATORS, "LDO input current = load + quiescent",
              run.amps("V5", 29.0), i_ldo_in, "A", TOL_CUT),
        Check(REGULATORS, "Buck output current = 1 A load + LDO input",
              run.amps("V5", 11.0), i_buck_out, "A", TOL_CUT),
        Check(REGULATORS, "Buck input current = Vout Iout / (Vin eta)",
              run.amps("VIN", 16.0), i_buck_in, "A", TOL_CUT),
        Check(REGULATORS, "Buck power out / power from the 12 V source",
              p_out / p_in, eta, "", TOL_EXACT),
    ]
    # Adaptive gain: the buck's draw follows the voltage solved at its own
    # input pins, so its efficiency holds there to the loop's tolerance.
    from fypa.altium.loader import _ADAPTIVE_GAIN_REL_TOL

    ad = _solve_board(nets, parts, adaptive=True)
    p_in_pins = ad.across("VIN", 30.0, "GND", 12.0) * ad.amps("VIN", 16.0)
    p_out = ad.across("V5", 2.0, "GND", 12.0) * ad.amps("V5", 11.0)
    rows.append(Check(
        REGULATORS, "Adaptive gain: buck power out / power in at its pins",
        p_out / p_in_pins, eta, "", _ADAPTIVE_GAIN_REL_TOL))
    return rows


def negative_output(mesh_size: float | None = None) -> list[Check]:
    """An inverting converter, +5 V in, -15 V out (user guide 4.2, Negative
    outputs): PDN_V = -15, efficiency 85 %, a 200 mA load written with a
    positive PDN_I on the -15 V rail."""
    v_in, v_out, eta, i_load = 5.0, -15.0, 0.85, 0.2
    nets = ["GND", "VIN", "VNEG"]
    parts = [
        _Part("J1", _src("VIN", v_in), {"1": ("VIN", 2.0), "2": ("GND", 2.0)}),
        _Part("U6", {"PDN_ROLE": "REGULATOR", "PDN_REGULATOR_TYPE": "SMPS",
                     "PDN_REGULATOR_EFFICIENCY": f"{eta:g}",
                     "PDN_V": f"{v_out:g}",
                     "PDN_IN_P_NET": "VIN", "PDN_IN_N_NET": "GND",
                     "PDN_OUT_P_NET": "VNEG", "PDN_OUT_N_NET": "GND"},
              {"1": ("VIN", 30.0), "2": ("GND", 12.0), "3": ("VNEG", 2.0)}),
        _Part("U7", _sink("VNEG", i_load), {"1": ("VNEG", 38.0), "2": ("GND", 38.0)}),
    ]
    run = _solve_board(nets, parts)
    v = run.across("VNEG", 2.0, "GND", 12.0)
    i_rail = run.amps("VNEG", 20.0)
    i_in = run.amps("VIN", 16.0)
    p_in = run.across("VIN", 2.0, "GND", 2.0) * i_in
    return [
        Check(REGULATORS, "Inverter 5 V to -15 V: output across its pins",
              v, v_out, "V", TOL_EXACT),
        Check(REGULATORS, "Inverter: current along the -15 V copper, "
              "regulator to load (flows load to regulator)",
              i_rail, -i_load, "A", TOL_CUT),
        Check(REGULATORS, "Inverter input current = 15 V x Iout / (Vin eta)",
              i_in, abs(v_out) * i_load / (v_in * eta), "A", TOL_CUT),
        Check(REGULATORS, "Inverter power out / power from the 5 V source",
              abs(v * i_rail) / p_in, eta, "", TOL_EXACT),
    ]


def two_phase_buck(mesh_size: float | None = None) -> list[Check]:
    """A two-phase buck, 12 V to 1 V at 90 %, 10 A load: a controller with
    PDN_PHASE_NETS and per phase a high-side FET, a low-side FET and an
    inductor as PATH parts (user guide 4.7, Multi-phase stages). Each phase
    carries half the output; each high-side FET draws gain x I / 2 from the
    input, gain = Vout / (Vin eta)."""
    v_in, v_out, eta, i_load = 12.0, 1.0, 0.9, 10.0
    gain = v_out / (v_in * eta)
    nets = ["GND", "VIN", "SW_A", "SW_B", "VOUT"]
    fet = {"PDN_ROLE": "PATH", "PDN_R": "10m", "PDN_P_PINS": "1",
           "PDN_N_PINS": "2"}
    parts = [
        _Part("J1", _src("VIN", v_in), {"1": ("VIN", 2.0), "2": ("GND", 2.0)}),
        _Part("U2", {"PDN_ROLE": "REGULATOR", "PDN_REGULATOR_TYPE": "SMPS",
                     "PDN_REGULATOR_EFFICIENCY": f"{eta:g}",
                     "PDN_V": f"{v_out:g}", "PDN_SMPS_TOPOLOGY": "BUCK",
                     "PDN_PHASE_NETS": "SW_A, SW_B",
                     "PDN_IN_P_NET": "VIN", "PDN_IN_N_NET": "GND",
                     "PDN_OUT_P_NET": "VOUT", "PDN_OUT_N_NET": "GND"},
              {"1": ("VIN", 36.0), "2": ("GND", 10.0), "3": ("VOUT", 25.0)}),
        _Part("QHA", fet, {"1": ("VIN", 20.0), "2": ("SW_A", 5.0)}),
        _Part("QLA", fet, {"1": ("SW_A", 15.0), "2": ("GND", 18.0)}),
        _Part("LA", {"PDN_ROLE": "PATH", "PDN_R": "2m"},
              {"1": ("SW_A", 30.0), "2": ("VOUT", 5.0)}),
        _Part("QHB", fet, {"1": ("VIN", 28.0), "2": ("SW_B", 5.0)}),
        _Part("QLB", fet, {"1": ("SW_B", 15.0), "2": ("GND", 26.0)}),
        _Part("LB", {"PDN_ROLE": "PATH", "PDN_R": "2m"},
              {"1": ("SW_B", 30.0), "2": ("VOUT", 15.0)}),
        _Part("U9", _sink("VOUT", i_load), {"1": ("VOUT", 38.0), "2": ("GND", 38.0)}),
    ]
    run = _solve_board(nets, parts)
    return [
        Check(REGULATORS, "Two-phase buck: output at the first phase's "
              "inductor", run.across("VOUT", 5.0, "GND", 10.0), v_out, "V",
              TOL_EXACT),
        Check(REGULATORS, "Two-phase buck: phase A inductor = I / 2",
              run.amps("SW_A", 22.0), i_load / 2, "A", TOL_CUT),
        Check(REGULATORS, "Two-phase buck: phase B inductor = I / 2",
              run.amps("SW_B", 22.0), i_load / 2, "A", TOL_CUT),
        Check(REGULATORS, "Two-phase buck: phase A high-side FET = gain I / 2",
              run.amps("SW_A", 10.0), gain * i_load / 2, "A", TOL_CUT),
        Check(REGULATORS, "Two-phase buck: phase B high-side FET = gain I / 2",
              run.amps("SW_B", 10.0), gain * i_load / 2, "A", TOL_CUT),
        Check(REGULATORS, "Two-phase buck: input current = Vout Iout / (Vin eta)",
              run.amps("VIN", 10.0), gain * i_load, "A", TOL_CUT),
    ]


# ---------------------------------------------------------------- series parts

def _curve_volts(points: list[tuple[float, float]], amps: float) -> float:
    """Forward voltage at ``amps`` on a datasheet curve read straight in log
    current between its points (diode voltage grows with ln I)."""
    for (i1, v1), (i2, v2) in zip(points, points[1:]):
        if i1 <= amps <= i2:
            return v1 + (v2 - v1) * math.log(amps / i1) / math.log(i2 / i1)
    raise ValueError("current outside the curve")


def series_chain(mesh_size: float | None = None) -> list[Check]:
    """5 V through a 0.1 ohm SERIES resistor and a diode (PDN_VF = 0.45 V,
    PDN_R = 0.05 ohm) to a 2 A load; beside it, a second 2 A rail through a
    diode given by its datasheet curve (PDN_VF_CURVE)."""
    i_load, r1, vf, rd = 2.0, 0.1, 0.45, 0.05
    curve = [(0.1, 0.30), (1.0, 0.45), (10.0, 0.70)]
    curve_txt = ";".join(f"{i:g}:{v:g}" for i, v in curve)
    nets = ["GND", "VA", "VB", "VC", "VD", "VE"]
    parts = [
        _Part("J1", _src("VA", 5.0), {"1": ("VA", 2.0), "2": ("GND", 2.0)}),
        _Part("R1", {"PDN_ROLE": "SERIES", "PDN_R": f"{r1:g}"},
              {"1": ("VA", 38.0), "2": ("VB", 2.0)}),
        _Part("D1", {"PDN_ROLE": "SERIES", "PDN_R": f"{rd:g}",
                     "PDN_VF": f"{vf:g}", "PDN_P_NET": "VB", "PDN_N_NET": "VC"},
              {"1": ("VB", 38.0), "2": ("VC", 2.0)}),
        _Part("U4", _sink("VC", i_load), {"1": ("VC", 38.0), "2": ("GND", 14.0)}),
        _Part("J2", _src("VD", 5.0), {"1": ("VD", 2.0), "2": ("GND", 26.0)}),
        _Part("D2", {"PDN_ROLE": "SERIES", "PDN_R": f"{rd:g}",
                     "PDN_VF": f"{vf:g}", "PDN_VF_CURVE": curve_txt,
                     "PDN_P_NET": "VD", "PDN_N_NET": "VE"},
              {"1": ("VD", 38.0), "2": ("VE", 2.0)}),
        _Part("U5", _sink("VE", i_load), {"1": ("VE", 38.0), "2": ("GND", 38.0)}),
    ]
    run = _solve_board(nets, parts)
    from fypa.altium.diode_curve import CURVE_TOL_V

    return [
        Check(SERIES, "SERIES resistor: V across = I R",
              run.across("VA", 38.0, "VB", 2.0), i_load * r1, "V", TOL_EXACT),
        Check(SERIES, "Diode (PDN_VF, PDN_R): V across = Vf + I R",
              run.across("VB", 38.0, "VC", 2.0), vf + i_load * rd, "V",
              TOL_EXACT),
        Check(SERIES, "Current through the resistor and diode",
              run.amps("VC", 20.0), i_load, "A", TOL_CUT),
        Check(SERIES, "Diode on its datasheet curve: V across = curve at "
              "2 A (log interpolation)",
              run.across("VD", 38.0, "VE", 2.0) * 1e3,
              _curve_volts(curve, i_load) * 1e3, "mV", CURVE_TOL_V * 1e3,
              absolute=True),
    ]


def freewheel_buck(mesh_size: float | None = None) -> list[Check]:
    """A non-synchronous buck, 24 V to 5 V at 90 %, 2 A: the freewheel diode
    (PDN_ROLE = FREEWHEEL, duty D = 5/24) carries (1 - D) I from ground into
    the switch node, the switch pin D I, and the inductor all of I."""
    v_in, v_out, eta, i_load = 24.0, 5.0, 0.9, 2.0
    duty = v_out / v_in
    nets = ["GND", "VIN", "SW", "VOUT"]
    parts = [
        _Part("J1", _src("VIN", v_in), {"1": ("VIN", 2.0), "2": ("GND", 2.0)}),
        _Part("U1", {"PDN_ROLE": "REGULATOR", "PDN_REGULATOR_TYPE": "SMPS",
                     "PDN_REGULATOR_EFFICIENCY": f"{eta:g}",
                     "PDN_V": f"{v_out:g}",
                     "PDN_IN_P_NET": "VIN", "PDN_IN_N_NET": "GND",
                     "PDN_OUT_P_NET": "SW", "PDN_OUT_N_NET": "GND"},
              {"1": ("GND", 10.0), "2": ("VIN", 38.0), "8": ("SW", 20.0)}),
        _Part("D1", {"PDN_ROLE": "FREEWHEEL", "PDN_DUTY": f"{duty:.9g}",
                     "PDN_SMPS_HOST": "U1", "PDN_P_NET": "GND",
                     "PDN_N_NET": "SW", "PDN_P_PINS": "1", "PDN_N_PINS": "2"},
              {"1": ("GND", 20.0), "2": ("SW", 2.0)}),
        _Part("L1", {"PDN_ROLE": "SERIES", "PDN_R": "10m"},
              {"1": ("SW", 38.0), "2": ("VOUT", 2.0)}),
        _Part("U5", _sink("VOUT", i_load), {"1": ("VOUT", 38.0), "2": ("GND", 30.0)}),
    ]
    run = _solve_board(nets, parts)
    return [
        Check(SERIES, "Freewheel diode current = (1 - D) I",
              run.amps("SW", 11.0), (1 - duty) * i_load, "A", TOL_CUT),
        Check(SERIES, "Freewheel buck: inductor current = I",
              run.amps("SW", 29.0), i_load, "A", TOL_CUT),
        Check(SERIES, "Freewheel buck: switch pin current = D I",
              run.amps("SW", 29.0) - run.amps("SW", 11.0), duty * i_load, "A",
              TOL_CUT),
        Check(SERIES, "Freewheel buck: input current = Vout Iout / (Vin eta)",
              run.amps("VIN", 20.0), v_out * i_load / (v_in * eta), "A",
              TOL_CUT),
    ]


# ---------------------------------------------------------------- remote sense

def _remote_sense_board(make_source, mesh_size, current=2.0):
    """A supply strip and its return strip beside it, 20 mm by 1 mm, the
    source at one end and the load at the other, sensing at the load. Every
    pad is a full-width 1 mm patch, so 18 mm of strip lies between them on
    each side. Returns (V across the load, V across the source pins,
    R of the loop)."""
    from .core import G_1OZ, RS_1OZ

    length, w, gap = 20.0, 1.0, 2.0
    sup = P.Layer(shape=MultiPolygon([box(0, 0, length, w)]), name="VCC",
                  conductance=G_1OZ)
    ret = P.Layer(shape=MultiPolygon([box(0, w + gap, length, 2 * w + gap)]),
                  name="GND", conductance=G_1OZ)
    src_p, load_p = box(0, 0, 1, w), box(length - 1, 0, length, w)
    src_n = box(0, w + gap, 1, 2 * w + gap)
    load_n = box(length - 1, w + gap, length, 2 * w + gap)
    p, n, sp, sn, f, t = (P.NodeID() for _ in range(6))
    conns = [
        P.Connection(layer=sup, point=src_p.centroid, node_id=p, region=src_p),
        P.Connection(layer=ret, point=src_n.centroid, node_id=n, region=src_n),
        P.Connection(layer=sup, point=load_p.centroid, node_id=sp, region=load_p),
        P.Connection(layer=ret, point=load_n.centroid, node_id=sn, region=load_n),
    ]
    elems = make_source(p, n, sp, sn)
    used = {node for e in elems for node in e.terminals}
    conns = [c for c in conns if c.node_id in used]
    load = P.Network(connections=[
        P.Connection(layer=sup, point=load_p.centroid, node_id=f, region=load_p),
        P.Connection(layer=ret, point=load_n.centroid, node_id=t, region=load_n),
    ], elements=[P.CurrentSource(f=f, t=t, current=current)])
    sol = solve([sup, ret], [P.Network(connections=conns, elements=elems), load],
                mesh_size)
    y_sup, y_ret = w / 2, 1.5 * w + gap
    v_load = sol.v_at(0, length - 0.5, y_sup) - sol.v_at(1, length - 0.5, y_ret)
    v_src = sol.v_at(0, 0.5, y_sup) - sol.v_at(1, 0.5, y_ret)
    return v_load, v_src, 2 * RS_1OZ * (length - 2.0) / w


def remote_sense(mesh_size: float | None = None) -> list[Check]:
    """A 5 V source and a 3.3 V regulator (gain 0.5 from an ideal 12 V)
    sensing at their 2 A load: the load sees the setpoint exactly and the
    output pins rise by I x R of the supply and return copper."""
    i_load = 2.0
    v_load, v_src, r_loop = _remote_sense_board(
        lambda p, n, sp, sn: [P.VoltageSource(p=p, n=n, voltage=5.0,
                                              sense_p=sp, sense_n=sn)],
        mesh_size, i_load)

    def _reg(p, n, sp, sn):
        s_f, s_t = P.NodeID(), P.NodeID()
        return [P.VoltageRegulator(v_p=p, v_n=n, s_f=s_f, s_t=s_t, voltage=3.3,
                                   gain=0.5, sense_p=sp, sense_n=sn),
                P.VoltageSource(p=s_f, n=s_t, voltage=12.0)]

    r_load, r_src, _ = _remote_sense_board(_reg, mesh_size, i_load)
    return [
        Check(REMOTE_SENSE, "Source sensing at its load: load voltage",
              v_load, 5.0, "V", TOL_EXACT),
        Check(REMOTE_SENSE, "Source sensing at its load: rise at its pins "
              "= I R(supply + return)", v_src - 5.0, i_load * r_loop, "V",
              TOL_CLOSED),
        Check(REMOTE_SENSE, "Regulator sensing at its load: load voltage",
              r_load, 3.3, "V", TOL_EXACT),
        Check(REMOTE_SENSE, "Regulator sensing at its load: rise at its pins",
              r_src - 3.3, i_load * r_loop, "V", TOL_CLOSED),
    ]


# ---------------------------------------------------------------- electrothermal

def electrothermal_strip(mesh_size: float | None = None) -> list[Check]:
    """2 A along a 2 mm by 100 mm strip of 1 oz copper, cooled at
    h = 20 W/(m^2 K) on the spot (the local model, no spreading). With
    j = I / W, Rs20 and r_th = 1e6 / h the fixed point is
    dT = j^2 Rs20 r_th / (1 - j^2 Rs20 alpha r_th), and the strip's
    resistance R20 (1 + alpha dT). The ends are 0.5 mm full-width pads."""
    from .core import G_1OZ, RS_1OZ

    width, length, pad, amps, h, alpha = 2.0, 100.0, 0.5, 2.0, 20.0, 0.00393
    strip = P.Layer(shape=MultiPolygon([box(0.0, 0.0, length, width)]),
                    name="strip", conductance=G_1OZ)
    a, b = P.NodeID(), P.NodeID()
    net = P.Network(connections=[
        P.Connection(layer=strip, point=Point(0.01, width / 2), node_id=a,
                     region=box(0.0, 0.0, pad, width)),
        P.Connection(layer=strip, point=Point(length - 0.01, width / 2),
                     node_id=b, region=box(length - pad, 0.0, length, width)),
    ], elements=[P.CurrentSource(f=a, t=b, current=amps)])
    from pdnsolver import mesh as M

    cfg = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=h,
                          alpha_per_c=alpha, max_iterations=40,
                          tolerance_c=1e-4)
    S.free_mesh_assembly_cache()
    sol = S.solve(P.Problem(layers=[strip], networks=[net],
                            project_name="validation"),
                  mesher_config=(M.Mesher.Config(maximum_size=mesh_size)
                                 if mesh_size else None),
                  thermal=cfg)
    vals = np.concatenate([np.asarray(zf.values, np.float64)
                           for ls in sol.layer_solutions for zf in ls.potentials])
    r_hot = float(vals.max() - vals.min()) / amps
    r_th = 1.0e6 / h
    j = amps / width
    dt = j * j * RS_1OZ * r_th / (1.0 - j * j * RS_1OZ * alpha * r_th)
    r20 = RS_1OZ * (length - 2 * pad) / width
    return [
        # The pads are cooler than the strip's middle, where the closed form
        # holds: the peak rise is judged at 5 %, the resistance at 1 %.
        Check(THERMAL, "Strip heating itself: peak temperature rise",
              sol.solver_info.max_temperature_rise_c, dt, "K", 0.05),
        Check(THERMAL, "Strip heating itself: hot resistance R20 (1 + alpha dT)",
              r_hot * 1e3, r20 * (1 + alpha * dt) * 1e3, "mΩ", TOL_CLOSED),
    ]


# ---------------------------------------------------------------- What-If

# On the Sandbox, mm: the 1 mm x 100 mm strip on Top (layer|net, source
# pad, sink pad), and the first via of P1V_VIA (net, centre).
SANDBOX_STRIP = ("Top Layer|P1V_1W100L", (10.0, 124.0), (110.0, 124.0))
SANDBOX_VIA = ("P1V_VIA", (159.0, 54.0))


def _sandbox_path() -> Path | None:
    from fypa.examples import example_designs

    for label, path, _desc in example_designs():
        if path.suffix.lower() == ".prjpcb":
            return path
    return None


def not_run() -> list[str]:
    """The cases that cannot run on this copy of FYPA, and why: they are
    listed by ``FYPA.py validate``, never left out without a word."""
    if _sandbox_path() is not None:
        return []
    return ["What-If scaling (4 checks): the Sandbox example design "
            "(ExampleDesigns/Sandbox) is not in this copy of FYPA"]


def _whatif_solve(loaded, scenario):
    """Solve ``scenario`` the way the What-If panel does: its settings over
    the base's, its copper thicknesses swapped into the stackup."""
    from fypa import whatif as W
    from fypa.altium.loader import SolveSettings, replace_loaded, solve_problem_adaptive

    settings = W.scenario_settings(SolveSettings(), scenario)
    design = {s.layer_id: s.copper_thickness_mm for s in loaded.extracted.stackup}
    overrides = W.scenario_stackup_overrides(None, scenario, design)
    if overrides:
        stack = tuple(dataclasses.replace(s, copper_thickness_mm=overrides[s.layer_id])
                      if s.layer_id in overrides else s
                      for s in loaded.extracted.stackup)
        loaded = replace_loaded(loaded, extracted=dataclasses.replace(
            loaded.extracted, stackup=stack))
    with _settings(settings) as s:
        S.free_mesh_assembly_cache()
        sol, prob, *_ = solve_problem_adaptive(
            loaded, s.mesher_config(), thermal_config=s.thermal_config())
    solved = Solved(cast(S.Solution, sol), list(prob.layers))
    names = [lay.name for lay in prob.layers]
    strip_name, a, b = SANDBOX_STRIP
    li = names.index(strip_name)
    strip_drop = solved.v_at(li, *a) - solved.v_at(li, *b)
    via_net, xy = SANDBOX_VIA
    top = names.index(f"Top Layer|{via_net}")
    bot = names.index(f"Bottom Layer|{via_net}")
    via_drop = solved.v_at(top, *xy) - solved.v_at(bot, *xy)
    return strip_drop, via_drop


def whatif_scaling(mesh_size: float | None = None) -> list[Check]:
    """The Sandbox solved as designed and under three What-If scenarios.
    Each scenario changes one thing, and the drop it changes must scale by
    the law that thing follows. The 1 A load is fixed, so a drop is a
    resistance:

    * Top copper 1 oz to 2 oz: the 100 mm strip on Top (P1V_1W100L) halves,
      R ~ 1 / t.
    * Board at 85 C: that strip goes up by 1 + alpha (85 - 20).
    * Through-via plating 25 um to 35 um: the barrel of P1V_VIA's first via
      falls by the ratio of the plated wall areas, pi t (2r - t).
    """
    from fypa import whatif as W
    from fypa.altium.loader import SolveSettings, load_project

    path = _sandbox_path()
    if path is None:
        log.warning("%s.", not_run()[0])
        return []
    loaded = load_project(path, read_cache=False)
    base = SolveSettings()
    top_t = next(s.copper_thickness_mm for s in loaded.extracted.stackup
                 if s.layer_id == 1)
    t_hot, plating, r_drill = 85.0, 0.035, 0.1
    alpha = base.copper_temp_coefficient_per_c
    t0 = base.plating_thickness_mm

    strip0, via0 = _whatif_solve(loaded, W.WhatIfScenario(name="base"))
    strip_cu, _ = _whatif_solve(loaded, W.WhatIfScenario(
        name="2 oz Top", stackup_thickness_mm={1: 2 * top_t}))
    strip_hot, via_hot = _whatif_solve(loaded, W.WhatIfScenario(
        name="85 C", settings_overrides={"temperature_c": t_hot}))
    _, via_plated = _whatif_solve(loaded, W.WhatIfScenario(
        name="35 um plating", settings_overrides={"plating_thickness_mm": plating}))

    def wall(t: float) -> float:
        return math.pi * t * (2 * r_drill - t)

    heat = 1 + alpha * (t_hot - base.temperature_c)
    return [
        Check(WHATIF, "Top copper 1 oz to 2 oz: strip drop ratio = t1 / t2",
              strip_cu / strip0, 0.5, "", TOL_EXACT),
        Check(WHATIF, "Board 20 °C to 85 °C: strip drop ratio = 1 + alpha dT",
              strip_hot / strip0, heat, "", TOL_EXACT),
        Check(WHATIF, "Board 20 °C to 85 °C: via barrel ratio = 1 + alpha dT",
              via_hot / via0, heat, "", TOL_EXACT),
        Check(WHATIF, "Plating 25 µm to 35 µm: via barrel ratio = wall area "
              "ratio", via_plated / via0, wall(t0) / wall(plating), "",
              TOL_EXACT),
    ]


# ---------------------------------------------------------------- worst case

_WC_NETS = ["GND", "VA", "VB", "V3V3"]


def _wc_parts(j1_v: str = "5", u3_v: str = "3.3", tol: bool = True,
              i4: float = 1.0, i5: float = 0.5) -> list[_Part]:
    """5 V +-5 % through a 0.1 ohm SERIES part to a 1 A load and an LDO,
    3.3 V +-2 % with 300 mV dropout, feeding a 0.5 A load."""
    j1 = _src("VA", float(j1_v))
    u3 = {"PDN_ROLE": "REGULATOR", "PDN_REGULATOR_TYPE": "LDO",
          "PDN_V": u3_v, "PDN_DROPOUT": "300mV",
          "PDN_IN_P_NET": "VB", "PDN_IN_N_NET": "GND",
          "PDN_OUT_P_NET": "V3V3", "PDN_OUT_N_NET": "GND"}
    if tol:
        j1["PDN_V_TOL"] = "5%"
        u3["PDN_V_TOL"] = "2%"
    return [
        _Part("J1", j1, {"1": ("VA", 2.0), "2": ("GND", 2.0)}),
        _Part("R1", {"PDN_ROLE": "SERIES", "PDN_R": "0.1"},
              {"1": ("VA", 38.0), "2": ("VB", 2.0)}),
        _Part("U4", _sink("VB", i4, PDN_MIN_V="4.5"),
              {"1": ("VB", 20.0), "2": ("GND", 20.0)}),
        _Part("U3", u3, {"1": ("VB", 38.0), "2": ("GND", 30.0),
                         "3": ("V3V3", 2.0)}),
        _Part("U5", _sink("V3V3", i5, PDN_MIN_V="3.1"),
              {"1": ("V3V3", 38.0), "2": ("GND", 38.0)}),
    ]


def _pin(rows: list[dict], designator: str, terminal: str) -> dict:
    (row,) = [r for r in rows if r["designator"] == designator
              and r["terminal"] == terminal]
    return row


def worst_case(mesh_size: float | None = None) -> list[Check]:
    """FYPA solves once at nominal and moves the result to the ends of each
    supply's range (fypa.worst_case, shown in the Nodes table and the
    report). The reference solves every corner of the two ranges outright
    and takes the lowest figure; for the highest, every corner at light load
    (1 uA loads)."""
    nominal = _solve_board(_WC_NETS, _wc_parts()).node_rows()
    corners = [(j1, u3) for j1 in ("4.75", "5.25") for u3 in ("3.234", "3.366")]
    loaded_rows = [_solve_board(_WC_NETS, _wc_parts(j1, u3, tol=False)).node_rows()
                   for j1, u3 in corners]
    with warnings.catch_warnings():
        # At 1 uA the solver's round-off in the ground node (a few nA) is a
        # visible fraction of the load and it warns; that is expected here.
        warnings.simplefilter("ignore", S.SolverWarning)
        light_rows = [_solve_board(_WC_NETS, _wc_parts(
            j1, u3, tol=False, i4=1e-6, i5=1e-6)).node_rows()
            for j1, u3 in corners]
    rows = []
    for des, term, what in (("U4", "P", "1 A load after the SERIES part"),
                            ("U3", "IN_P", "LDO input"),
                            ("U5", "P", "0.5 A load on the LDO")):
        rows.append(Check(
            WORST, f"Lowest voltage, {what}",
            _pin(nominal, des, term)["voltage_low"],
            min(_pin(r, des, term)["voltage"] for r in loaded_rows), "V",
            TOL_EXACT))
    rows.append(Check(
        WORST, "Highest voltage, 1 A load after the SERIES part",
        _pin(nominal, "U4", "P")["voltage_high"],
        max(_pin(r, "U4", "P")["voltage"] for r in light_rows), "V", TOL_EXACT))
    return rows


def copper_sensitivity(mesh_size: float | None = None) -> list[Check]:
    """The Fixes tab's copper value (fypa.copper_roi.value_density, from the
    solver's adjoint field): summed over every triangle it is the rise in a
    load's voltage per unit relative rise of all the copper's conductance,
    dV / d(ln sigma). The reference re-solves with the copper resistivity
    moved by a factor exp(+-1e-3) and takes the central difference."""
    from fypa.altium.loader import SolveSettings
    from fypa.copper_roi import value_density
    from fypa.lean_solution import to_lean_solution
    from pdnsolver.sensitivity import triangle_areas

    run = _solve_board(_WC_NETS, _wc_parts())
    lean = to_lean_solution(run.solution)
    eps = 1e-3
    base = SolveSettings()
    hi = _solve_board(_WC_NETS, _wc_parts(), settings=dataclasses.replace(
        base, copper_resistivity_20c_microohm_cm=base.copper_resistivity_20c_microohm_cm
        * math.exp(-eps)))
    lo = _solve_board(_WC_NETS, _wc_parts(), settings=dataclasses.replace(
        base, copper_resistivity_20c_microohm_cm=base.copper_resistivity_20c_microohm_cm
        * math.exp(eps)))
    rows = []
    # Each load's voltage across its own pads, as the objective is defined.
    for key, net, x, gnd_x, what in (("U4", "VB", 20.0, 20.0, "1 A load"),
                                     ("U5", "V3V3", 38.0, 38.0, "0.5 A load")):
        total = 0.0
        for li, per_mesh in value_density(lean, key).items():
            ls = lean.layer_solutions[li]
            for mi, dens in enumerate(per_mesh):
                if dens is None:
                    continue
                total += float(np.sum(dens * triangle_areas(
                    np.asarray(ls.vertex_xys[mi]), np.asarray(ls.triangles[mi]))))
        measured = (hi.across(net, x, "GND", gnd_x)
                    - lo.across(net, x, "GND", gnd_x)) / (2 * eps)
        rows.append(Check(
            WORST, f"Copper sensitivity of the {what}, dV / d(ln sigma)",
            total * 1e3, measured * 1e3, "mV", 1e-3))
    return rows


CASES = (ldo_after_buck, negative_output, two_phase_buck, series_chain,
         freewheel_buck, remote_sense, electrothermal_strip, whatif_scaling,
         worst_case, copper_sensitivity)


def cases(mesh_size: float | None = None) -> list[Check]:
    rows: list[Check] = []
    for fn in CASES:
        rows.extend(fn(mesh_size))
    return rows

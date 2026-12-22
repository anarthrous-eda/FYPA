"""Print the numbers behind docs/validation.md.

Solves a set of small boards whose answer is known in closed form, plus the
Sandbox example design, and prints FYPA's result beside the exact one as
Markdown tables. The same cases are asserted in the test suite
(tests/test_validation.py, tests/test_validation_current_density.py,
tests/test_validation_via_current.py, tests/test_validation_shapes.py,
tests/test_sandbox_test_structures.py, tests/test_acpdn_engine.py); this
script only reports the figures.

The current density, via current and published-shape cases live in the
fypa.validation package, so the application can run them too. The
comparison with FEMM (studies/femm_cases.py) is printed from FEMM's stored
answers, so FEMM is not needed. So are those with FastHenry
(studies/fasthenry_cases.py) and scikit-rf (studies/lumped_network.py).

    uv run python tools/validation_numbers.py
"""
from __future__ import annotations

from typing import Any

import math
import sys
from pathlib import Path

import numpy as np
import shapely
import shapely.geometry as g
from shapely.geometry import MultiPolygon, Point, box

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from fypa.acpdn.cavity import (  # noqa: E402
    Physics,
    PortSpec,
    build_cavity,
    rectangular_cavity_loop_l,
    rectangular_cavity_z,
)
from fypa.altium import loader as L  # noqa: E402
from fypa.validation import report as validation_report  # noqa: E402
from pdnsolver import mesh as M  # noqa: E402
from pdnsolver import problem as P  # noqa: E402
from pdnsolver import solver as S  # noqa: E402
from studies import fasthenry_cases, femm_cases, lumped_network  # noqa: E402

SIGMA_S_PER_MM = 5.95e4
T_1OZ_MM = 0.035
T_2OZ_MM = 0.070
G_1OZ = SIGMA_S_PER_MM * T_1OZ_MM
RS_1OZ = 1.0 / G_1OZ
CORNER_SQUARES = 0.5587


def _solve(layers, networks, mesh_size=None):
    S.free_mesh_assembly_cache()
    prob = P.Problem(layers=layers, networks=networks, project_name="validation")
    cfg = M.Mesher.Config(maximum_size=mesh_size) if mesh_size else None
    return S.solve(prob, mesher_config=cfg)


def _v_at(solution, layer_index, x, y):
    ls = solution.layer_solutions[layer_index]
    best_d, best_v = math.inf, math.nan
    for msh, pot in zip(ls.meshes, ls.potentials):
        xy = np.asarray(msh._source_xys, dtype=np.float64)
        d = np.hypot(xy[:, 0] - x, xy[:, 1] - y)
        i = int(np.argmin(d))
        if d[i] < best_d:
            best_d, best_v = float(d[i]), float(np.asarray(pot.values)[i])
    return best_v


def _drive(layer_a, region_a, layer_b, region_b, current=1.0):
    a, b = P.NodeID(), P.NodeID()
    conns = [
        P.Connection(layer=layer_a, point=region_a.centroid, node_id=a,
                     region=region_a),
        P.Connection(layer=layer_b, point=region_b.centroid, node_id=b,
                     region=region_b),
    ]
    return P.Network(connections=conns,
                     elements=[P.CurrentSource(f=b, t=a, current=current)])


def _row(case, fypa, exact, unit):
    err = (fypa - exact) / exact
    return (f"| {case} | {fypa:.4f} {unit} | {exact:.4f} {unit} | "
            f"{err:+.2%} |")


def _table(title, rows):
    print(f"\n### {title}\n")
    print("| Case | FYPA | Closed form | Error |")
    print("|---|---|---|---|")
    for r in rows:
        print(r)


# ------------------------------------------------------------------ DC cases

def strips():
    rows = []
    length, pad = 20.0, 1.0
    for width in (0.15, 1.0, 5.0):
        lay = P.Layer(shape=MultiPolygon([box(0, 0, length, width)]),
                      name="F.Cu", conductance=G_1OZ)
        pa, pb = box(0, 0, pad, width), box(length - pad, 0, length, width)
        sol = _solve([lay], [_drive(lay, pa, lay, pb)])
        drop = abs(_v_at(sol, 0, length - pad / 2, width / 2)
                   - _v_at(sol, 0, pad / 2, width / 2))
        exact = RS_1OZ * (length - 2 * pad) / width
        rows.append(_row(f"Straight trace, {width:g} mm x 18 mm, 1 oz",
                         drop * 1e3, exact * 1e3, "mΩ"))
    return rows


def bend():
    rows = []
    w, la, lb, pad = 1.0, 15.0, 12.0, 1.0
    shape = shapely.union(box(0, 0, la, w), box(la - w, 0, la, lb))
    straight = (la - pad - w) / w + (lb - pad - w) / w
    for mesh_size, label in ((None, "default mesh"), (0.1, "0.1 mm mesh")):
        lay = P.Layer(shape=MultiPolygon([shape]), name="F.Cu",
                      conductance=G_1OZ)
        pa, pb = box(0, 0, pad, w), box(la - w, lb - pad, la, lb)
        sol = _solve([lay], [_drive(lay, pa, lay, pb)], mesh_size=mesh_size)
        drop = abs(_v_at(sol, 0, la - w / 2, lb - pad / 2)
                   - _v_at(sol, 0, pad / 2, w / 2))
        exact = RS_1OZ * (straight + CORNER_SQUARES)
        rows.append(_row(f"Right-angle bend, 1 mm trace, {label}",
                         drop * 1e3, exact * 1e3, "mΩ"))
    return rows


def disc():
    rows = []
    r0, d, a = 25.0, 10.0, 0.5
    shape = Point(0, 0).buffer(r0, quad_segs=64)
    exact = RS_1OZ / math.pi * math.log(
        2 * d / a * (r0 ** 2 + d ** 2) / (r0 ** 2 - d ** 2))
    for mesh_size, label in ((None, "default mesh"), (0.2, "0.2 mm mesh")):
        lay = P.Layer(shape=MultiPolygon([shape]), name="In1.Cu",
                      conductance=G_1OZ)
        pa = Point(-d, 0).buffer(a, quad_segs=16)
        pb = Point(d, 0).buffer(a, quad_segs=16)
        sol = _solve([lay], [_drive(lay, pa, lay, pb)], mesh_size=mesh_size)
        drop = abs(_v_at(sol, 0, d, 0) - _v_at(sol, 0, -d, 0))
        rows.append(_row(f"Two pads on a 50 mm disc plane, {label}",
                         drop * 1e3, exact * 1e3, "mΩ"))
    return rows


def _via_sites(xy, drill, kind="through", span=(1, 32), net=0):
    return [L._ViaSite(x_mm=x, y_mm=y, span=span, net_index=net,
                       drill_diameter_mm=drill, kind=kind) for x, y in xy]


def _two_layer_board(shape_top, shape_bot, t_top=T_1OZ_MM, t_bot=T_1OZ_MM,
                     dielectric_mm=1.5):
    top = P.Layer(shape=MultiPolygon([shape_top]), name="Top",
                  conductance=SIGMA_S_PER_MM * t_top)
    bot = P.Layer(shape=MultiPolygon([shape_bot]), name="Bottom",
                  conductance=SIGMA_S_PER_MM * t_bot)
    layers = {(1, 0): top, (32, 0): bot}
    z = {1: 0.5 * t_top, 32: t_top + dielectric_mm + 0.5 * t_bot}
    return top, bot, layers, z


def via_spreading():
    r_plane, drill = 10.0, 0.3
    shape = Point(0, 0).buffer(r_plane, quad_segs=64)
    top, bot, layers, z = _two_layer_board(shape, shape)
    nets, _ = L._coupling_networks(_via_sites([(0.0, 0.0)], drill), layers, z,
                                   plating_thickness_mm=0.025)
    ring = (Point(0, 0).buffer(r_plane - 0.3, quad_segs=64)
            .difference(Point(0, 0).buffer(r_plane - 0.6, quad_segs=64)))
    sol = _solve([top, bot], nets + [_drive(top, ring, bot, ring)])
    drop = abs(_v_at(sol, 0, r_plane - 0.45, 0) - _v_at(sol, 0, 0, 0))
    exact = RS_1OZ / (2 * math.pi) * math.log((r_plane - 0.6) / (drill / 2))
    return [_row("Current spreading from a 0.3 mm via into a plane",
                 drop * 1e3, exact * 1e3, "mΩ")]


def via_row():
    n, pitch, drill = 5, 1.0, 0.3
    w = n * pitch
    length, pad, x_via = 30.0, 1.0, 15.0
    stub = 3.0 * pitch
    top, bot, layers, z = _two_layer_board(
        box(0, 0, x_via + stub, w), box(x_via - stub, 0, length, w),
        t_bot=T_2OZ_MM)
    xy = [(x_via, pitch * (i + 0.5)) for i in range(n)]
    nets, records = L._coupling_networks(_via_sites(xy, drill), layers, z,
                                         plating_thickness_mm=0.025)
    sol = _solve([top, bot], nets + [_drive(
        top, box(0, 0, pad, w), bot, box(length - pad, 0, length, w))])
    drop = abs(_v_at(sol, 1, length - pad / 2, w / 2)
               - _v_at(sol, 0, pad / 2, w / 2))
    rs_top = 1 / (SIGMA_S_PER_MM * T_1OZ_MM)
    rs_bot = 1 / (SIGMA_S_PER_MM * T_2OZ_MM)
    # Constriction into each hole less a quarter of the length the hole's
    # equipotential patch shortens the strip by (see the test of this case).
    rho = (drill / 2) / pitch
    constriction = (math.log(1 / (2 * math.pi * rho)) / (2 * math.pi)
                    - math.pi ** 3 / 36 * rho ** 4)
    shortening = 2 * math.pi * rho ** 2 / (1 + math.pi ** 2 * rho ** 2 / 3)
    exact = (rs_top * (x_via - pad) / w + rs_bot * (length - pad - x_via) / w
             + records[0]["resistance_ohm"] / n
             + (rs_top + rs_bot) * (constriction - shortening / 4) / n)
    return [_row("Layer change through a row of 5 vias (1 oz to 2 oz)",
                 drop * 1e3, exact * 1e3, "mΩ")]


def sandbox():
    prj = REPO_ROOT / "ExampleDesigns" / "Sandbox" / "Sandbox.PrjPcb"
    from fypa.altium.loader import load_project, solve_problem_adaptive

    loaded = load_project(prj)
    solution: Any = solve_problem_adaptive(loaded, M.Mesher.Config())[0]
    drops, cond = {}, {}
    for layer, ls in zip(solution.problem.layers, solution.layer_solutions):
        if "|" not in layer.name:
            continue
        net = layer.name.split("|", 1)[1]
        pots = [np.asarray(getattr(p, "values", p), dtype=float)
                for p in ls.potentials]
        if not pots:
            continue
        field = np.concatenate(pots)
        drops[net] = max(drops.get(net, 0.0),
                         float(field.max() - field.min()) * 1e3)
        cond[net] = layer.conductance
    r_sq = 1e3 / cond["P1V_1W100L"]
    absolute = []
    for net, length, width in (("P1V_1W100L", 100, 1), ("P1V_1W50L", 50, 1),
                               ("P1V_1W10L", 10, 1), ("P1V_10W100L", 100, 10)):
        absolute.append(_row(f"`{net}` ({width} mm x {length} mm pour, 1 A)",
                             drops[net], r_sq * length / width, "mV"))
    diff = []
    for longer, shorter, squares in (("P1V_1W100L", "P1V_1W50L", 50),
                                     ("P1V_1W50L", "P1V_1W10L", 40),
                                     ("P1V_1W100L", "P1V_1W10L", 90)):
        diff.append(_row(f"`{longer}` minus `{shorter}` ({squares} squares)",
                         drops[longer] - drops[shorter], r_sq * squares, "mV"))
    return absolute, diff


# ------------------------------------------------------------------ AC cases

def cavity():
    ph = Physics(h_mm=0.1, er=4.3, tand=0.02)
    ports = [PortSpec("A", ((20.0, 15.0),), 0.5, "probe"),
             PortSpec("B", ((75.0, 40.0),), 0.5, "cap")]
    m = build_cavity(g.box(0, 0, 100, 60), ph, ports, f_max_hz=2e9,
                     accuracy="balanced", level="plane")

    c = 299.792458e9 / math.sqrt(4.3)
    modes = sorted((c * math.hypot(a / 100, b / 60) / 2, a, b)
                   for a in range(4) for b in range(4))[1:7]
    got = [f for f, _q in m.modes()[:len(modes)]]
    res = [_row(f"Mode ({a},{b})", fg / 1e6, fw / 1e6, "MHz")
           for (fw, a, b), fg in zip(modes, got)]

    f = np.array([1e5, 5e6, 40e6, 150e6, 550e6, 1.2e9])
    z = np.abs(m.z_matrix(f, "plane")[:, 0, 1])
    ref = np.abs(rectangular_cavity_z(100, 60, ph, (20, 15), (75, 40), f,
                                      n_modes=120, port_w_mm=0.9))
    xfer = []
    for fi, zi, ri in zip(f, z, ref):
        label = f"{fi / 1e6:g} MHz" if fi >= 1e6 else f"{fi / 1e3:g} kHz"
        if ri >= 1.0:
            xfer.append(_row(f"Transfer impedance at {label}", zi, ri, "Ω"))
        else:
            xfer.append(_row(f"Transfer impedance at {label}",
                             zi * 1e3, ri * 1e3, "mΩ"))

    c_exact = 8.8541878128e-15 * 4.3 * 6000 / 0.1
    z1k = abs(m.z_matrix(np.array([1e3]), "quasi")[0, 0, 0])
    static = [
        _row("Plane capacitance", m.plane_capacitance_f() * 1e9,
             c_exact * 1e9, "nF"),
        _row("Self impedance at 1 kHz", z1k,
             1 / (2 * math.pi * 1e3 * c_exact), "Ω"),
    ]
    return res, xfer, static


def spreading():
    """Plane loop inductance between two via-sized ports, every accuracy
    setting, against the double sum."""
    h = 0.1
    rows = []
    for r in (0.15, 0.4):
        want = rectangular_cavity_loop_l(100, 60, h, (40, 30), (50, 30), r)
        for acc in ("speed", "balanced", "accuracy"):
            ports = [PortSpec("p1", ((40.0, 30.0),), r),
                     PortSpec("p2", ((50.0, 30.0),), r)]
            m = build_cavity(g.box(0, 0, 100, 60), Physics(h_mm=h), ports,
                             accuracy=acc, level="quasi")
            g0 = m.g0
            got = 4e-10 * math.pi * h * (g0[0, 0] + g0[1, 1] - 2 * g0[0, 1])
            rows.append(_row(f"r {r:g} mm, {acc}", got * 1e12, want * 1e12,
                             "pH"))
    return rows


def main():
    # The tables carry Ω, µ and ² ; a redirected Windows console would
    # otherwise refuse them.
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(encoding="utf-8")
    print("## DC")
    _table("Traces", strips() + bend())
    _table("Planes and vias", disc() + via_spreading() + via_row())
    absolute, diff = sandbox()
    _table("Sandbox example design: drop against R_sq x L / W", absolute)
    _table("Sandbox example design: difference between two pours", diff)
    print("\n## DC: current density, via current and published shapes")
    groups = validation_report.collect()
    print(validation_report.markdown(groups))
    for line in validation_report.failures(groups):
        print(f"OUTSIDE ITS PASS MARK: {line}")
    print("\n## DC: against FEMM, an independent field solver\n")
    print(femm_cases.markdown(femm_cases.load_reference()))
    print("\n## AC")
    res, xfer, static = cavity()
    _table("Plane-pair resonances, 100 mm x 60 mm, 0.1 mm FR-4", res)
    _table("Transfer impedance between two ports", xfer)
    _table("Low-frequency limit", static)
    _table("Spreading inductance between via-sized ports, 10 mm apart",
           spreading())
    print("\n## AC: lumped network against scikit-rf\n\n```")
    lumped_network.main([])
    print("```\n\n## AC: inductance against FastHenry\n\n```")
    fasthenry_cases.main([])
    print("```")


if __name__ == "__main__":
    main()

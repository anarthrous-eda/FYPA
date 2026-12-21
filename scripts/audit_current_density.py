"""Compare gradients on KiCad Sandbox without changing FYPA results.

Run from the repository root with MKL PARDISO installed. Each fresh process
prints one JSON line per solve. See docs/solve-current-density.md.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
BOARD = ROOT / "ExampleDesigns/KiCad_Sandbox/KiCad_Sandbox.kicad_pcb"


def difference_power(xy, tri, conductance, v):
    """P1 power with the production determinant and the third voltage as datum."""
    a, b, c = tri.T
    ax, ay = (xy[a] - xy[c]).T
    bx, by = (xy[b] - xy[c]).T
    da, db = v[a] - v[c], v[b] - v[c]
    det = ax * by - bx * ay
    inv = np.zeros_like(det)
    np.divide(1.0, det, out=inv, where=det != 0)
    ex = (by * da - ay * db) * inv
    ey = (ax * db - bx * da) * inv
    return np.where(det == 0, 0.0, conductance * (ex * ex + ey * ey))


def _area(points):
    a, b, c = points.transpose(1, 2, 0)
    return 0.5 * np.abs((b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1]))


def _geometry(points, volts):
    area = _area(points)
    edges = np.roll(points, -1, axis=1) - points
    # The smallest interior angle is opposite the shortest side.
    lengths = np.sort(np.linalg.norm(edges, axis=2), axis=1)
    product = lengths[:, 1] * lengths[:, 2]
    sine = np.divide(2 * area, product, out=np.zeros_like(area), where=product > 0)
    tiny = area < 1e-15  # diagnostic bin only, all faces enter both statistics
    return {
        "faces": len(area),
        "zero_area": int(np.count_nonzero(area == 0)),
        "min_area_mm2": area.min(),
        "min_angle_deg": np.degrees(np.arcsin(sine.min())),
        "min_edge_mm": lengths.min(),
        "tiny": int(np.count_nonzero(tiny)),
        "tiny_flat": int(np.count_nonzero(tiny & (np.ptp(volts, axis=1) == 0))),
    }


def _devices(stamps, v):
    """Read the final expanded MNA vector before it is discarded."""
    from pdnsolver import problem

    result = {}
    vias = []
    via_w = 0.0
    for call in stamps.call_args_list:
        network, index = call.args[:2]
        for e in network.elements:
            a, b = (v[index.node_to_global_index[n]] for n in e.terminals)
            if isinstance(e, problem.VoltageSource):
                result["source_a"] = v[index.extra_source_to_global_index[e]]
                result["source_v"] = a - b
            elif isinstance(e, problem.CurrentSource):
                result.update(load_a=e.current, load_v=a - b)
            elif isinstance(e, problem.Resistor):
                vias.append((a - b) / e.resistance)
                via_w += (a - b) ** 2 / e.resistance
    if len(vias) != 2 or len(result) != 4:
        raise RuntimeError("Expected U1, U2 and two via barrels")
    return dict(**result, via_a=vias, via_w=via_w)


def _fields(solution, metadata):
    from fypa.altium_geometry import solve_copper_conductivity, volume_current_density
    from fypa.lean_solution import current_density_power
    from fypa.report import build_report
    from fypa.solution_sampling import SolutionSampler
    from pdnsolver import solver

    # Keep the actual solved arrays untouched. Use the real report code on
    # both fields so the peak and its marker are the report's own.
    digest = hashlib.sha256()
    original = []
    totals = np.zeros(2)
    for layer, ls in zip(solution.problem.layers, solution.layer_solutions, strict=True):
        powers = []
        g = layer.conductance
        for i, (xy, tri, v, pd) in enumerate(
            zip(ls.vertex_xys, ls.triangles, ls.potentials, ls.power_densities, strict=True)
        ):
            digest.update(xy.tobytes())
            digest.update(tri.tobytes())
            # Saved fields use the conductance the solve ended with: one per
            # face on a heated board, else the layer's.
            cond = ls.tri_conductances[i] if ls.tri_conductances else np.full(len(tri), g)
            # The unchanged heat kernel reproduces the fields of the
            # original formula when given that same conductance.
            old = solver.triangle_power_density(xy, tri, cond, v)
            powers.append(old)
            np.testing.assert_array_equal(pd, difference_power(xy, tri, cond, v))
            totals += np.sum(np.stack((old, pd)) * _area(xy[tri]), axis=1)
        original.append(replace(ls, power_densities=powers))

    idx = SolutionSampler(solution, metadata).index_by_pair["F.Cu", "+5V"]
    ls = solution.layer_solutions[idx]
    (xy,) = ls.vertex_xys
    (tri,) = ls.triangles
    (v,) = ls.potentials
    points = xy[tri]
    area = _area(points)
    flat = np.ptp(v[tri], axis=1) == 0
    g = solution.problem.layers[idx].conductance
    scale = volume_current_density(1.0, g, solve_copper_conductivity(metadata, "F.Cu"))
    result = {"mesh_sha256": digest.hexdigest(), "mesh": _geometry(points, v[tri])}
    for key, field, total in zip(
        ("original", "difference"), (replace(solution, layer_solutions=original), solution), totals
    ):
        report = build_report(field, metadata, render_figures=False, topology=False)
        rail = next(r for r in report.rails if r.name == "+5V")
        (layer,) = rail.layers
        (pd,) = field.layer_solutions[idx].power_densities
        j = np.sqrt(current_density_power(field.layer_solutions[idx], 0, pd, g) * g) * scale
        m = j.argmax()
        result[key] = {
            "peak": rail.peak_j_a_per_mm2,
            "marker": layer.peak_j_xy,
            "warning": rail.peak_j_note,
            "checked": layer.checked_peak_j_a_per_mm2,
            "max_j": j[m],
            "max_xy": points[m].mean(0).tolist(),
            "max_area_mm2": area[m],
            "max_flat": bool(flat[m]),
            "flat_max_j": j[flat].max(initial=0.0),
            "flat_w": np.sum(pd[flat] * area[flat]),
            "rail_w": rail.loss_w,
            "copper_w": total,
            "verdict": report.verdict()[0],
        }
    return result


def _solve(case, size):
    import shapely

    from fypa import cli
    from fypa.altium.loader import load_project
    from pdnsolver import mesh, solver

    solver.free_mesh_assembly_cache()
    solver.free_pardiso_cache()
    args = ["solve", str(BOARD), "unused.pkl", "--mesh-size", str(size)]
    if case != "dc":
        args.append("--electrothermal")
    prepare = mesh._prepare_polygon_for_triangle_arrays
    near_edge = []

    def inspect_seeds(poly, seeds):
        if seeds is not None:
            distance = shapely.distance(poly.boundary, shapely.points(seeds))
            close = distance <= np.spacing(np.abs(seeds).max(axis=1))
            near_edge.extend([*p, d] for p, d in zip(seeds[close], distance[close]))
            if case == "mesh_control":
                seeds = seeds[~close]
        return prepare(poly, seeds)

    heat = difference_power if case == "difference_heat" else solver.triangle_power_density
    with (
        patch.object(mesh, "_prepare_polygon_for_triangle_arrays", inspect_seeds),
        patch.object(solver, "triangle_power_density", heat),
        patch.object(
            solver, "stamp_network_into_system", wraps=solver.stamp_network_into_system
        ) as stamps,
        patch.object(
            solver, "produce_layer_solutions", wraps=solver.produce_layer_solutions
        ) as output,
    ):
        solution, metadata = cli._solve_loaded(
            load_project(BOARD), cli._build_parser().parse_args(args)
        )
    if solution is None or not near_edge:
        raise RuntimeError("Could not reproduce the near-boundary seed geometry")
    info = solution.solver_info
    if solver._pypardiso is None or not info["method"].startswith("pardiso"):
        raise RuntimeError(f"Expected MKL PARDISO, got {info['method']}")
    return dict(
        case=case,
        size_mm=size,
        native=solver._native is not None,
        threads=solver._pypardiso.ps.libmkl.MKL_Get_Max_Threads(),
        near_edge=near_edge,
        solver=info,
        devices=_devices(stamps, output.call_args.args[4]),
        **_fields(solution, metadata),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--threads", type=int, nargs="+", default=[1, 2, 4, 8])
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--size", type=float, default=0.6)
    parser.add_argument(
        "--repeat-control",
        action="store_true",
        help="Run two original thermal solves and one difference-heat solve "
        "per run, reusing the interpreter for each thread count.",
    )
    parser.add_argument("--trial", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if min(*args.threads, args.runs) < 1 or not 0 < args.size < float("inf"):
        parser.error("Use positive thread counts, runs and mesh size.")
    if args.trial:
        sys.path.insert(0, str(ROOT))
        runs = [args.trial]
        cases = ("dc", "thermal", "difference_heat", "mesh_control")
        if args.repeat_control:
            runs = range(1, args.runs + 1)
            cases = ("thermal", "repeat", "difference_heat")
        for run in runs:
            for case in cases:
                row = _solve(case, args.size)
                if row["threads"] != args.threads[0]:
                    raise RuntimeError("MKL thread setting did not take effect")
                print(json.dumps(dict(run=run, **row), allow_nan=False), flush=True)
        return
    trials = 1 if args.repeat_control else args.runs
    for run in range(1, trials + 1):
        for threads in args.threads:
            env = dict(
                os.environ,
                PDNSOLVER_PARDISO_THREADS=str(threads),
                PDNSOLVER_MESH_MAX_WORKERS="1",
                PYTHONHASHSEED="0",
            )
            cmd = [
                sys.executable,
                __file__,
                "--trial",
                str(run),
                "--threads",
                str(threads),
                "--size",
                str(args.size),
            ]
            if args.repeat_control:
                cmd.extend(["--repeat-control", "--runs", str(args.runs)])
            subprocess.run(cmd, env=env, check=True)


if __name__ == "__main__":
    main()

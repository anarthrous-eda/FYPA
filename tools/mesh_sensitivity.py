"""Mesh sensitivity: how far the results move when the mesh is refined.

The self-check on every solve (``fypa.selfcheck``) shows that a solve's
numbers agree with each other. It cannot show that the mesh is fine enough:
current and power balance exactly on a coarse mesh too. This tool measures
that. It solves a design at the default mesh and again with every element
half the size, and prints, as Markdown tables, how far each load voltage and
drop, each rail's largest via current and each rail's peak current density
moved.

The figures are the design report's (``fypa.report.build_report``): voltage
at a load is its lowest supply pin minus its highest return pin, drop is the
setpoint minus that, and peak current density is the mean over the hottest
0.05 mm² of a layer's copper. A peak that rises when the mesh is refined sits
on a sharp inside corner or a pad edge meshed coarser than that area; it
settles once the triangles there are smaller than the area.

    uv run python tools/mesh_sensitivity.py                # the Sandbox
    uv run python tools/mesh_sensitivity.py --divide 3     # a third the size
    uv run python tools/mesh_sensitivity.py path/to/Board.PrjPcb

Half the element size is about four times the triangles, so allow about
four times the memory and more than four times the solve time.
"""
from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

SANDBOX = REPO_ROOT / "ExampleDesigns" / "Sandbox" / "Sandbox.PrjPcb"


@dataclass
class Solved:
    """One solve reduced to the numbers compared."""
    label: str
    max_size_mm: float
    triangles: int
    seconds: float
    self_check: str
    loads: dict[tuple[str, str], tuple[float, float]] = field(default_factory=dict)
    via_a: dict[str, float] = field(default_factory=dict)       # rail -> A
    peak_j: dict[str, float] = field(default_factory=dict)      # rail -> A/mm^2
    loss_w: dict[str, float] = field(default_factory=dict)      # rail -> W


def refined(cfg, divide: float):
    """The mesher configuration with every element ``divide`` times smaller:
    the size cap for wide copper, the cap for small pieces, and the number of
    elements across a narrow trace."""
    return replace(
        cfg,
        maximum_size=cfg.maximum_size / divide,
        small_polygon_maximum_size=cfg.small_polygon_maximum_size / divide,
        width_refinement_factor=cfg.width_refinement_factor * divide,
    )


def solve(loaded, cfg, settings, label: str, per_net_layers=None):
    """Solve at ``cfg`` and read the report's numbers. Returns the result and
    the per-net copper, which the next solve reuses."""
    from fypa import selfcheck
    from fypa.altium.loader import build_solve_metadata, solve_problem_adaptive
    from fypa.lean_solution import to_lean_solution
    from fypa.report import ReportSettings, build_report

    t0 = time.perf_counter()
    solution, problem, segments, stubs, per_net_layers, _adaptive = (
        solve_problem_adaptive(loaded, cfg, per_net_layers=per_net_layers))
    seconds = time.perf_counter() - t0
    info = getattr(solution, "solver_info", None)
    metadata = build_solve_metadata(
        loaded, problem, mesher_config=cfg, solver_info=info,
        via_segment_records=segments, settings=settings,
        stub_pieces_by_pair=stubs, per_net_layers=per_net_layers)
    lean = to_lean_solution(solution)
    check = selfcheck.for_report(lean)
    report = build_report(lean, metadata, ReportSettings(detail="all"),
                          render_figures=False, topology=False)
    out = Solved(
        label=label, max_size_mm=float(cfg.maximum_size),
        triangles=sum(len(t) for ls in lean.layer_solutions for t in ls.triangles),
        seconds=seconds,
        self_check=check.status + (f" ({check.reason})" if check.reason else ""))
    for rail in report.rails:
        for ld in rail.loads:
            if ld.v_load is not None and ld.drop_v is not None:
                out.loads[(rail.name, ld.label)] = (
                    rail.polarity * ld.v_load, ld.drop_v)
        if rail.max_via_a is not None:
            out.via_a[rail.name] = rail.max_via_a
        if rail.peak_j_a_per_mm2 is not None:
            out.peak_j[rail.name] = rail.peak_j_a_per_mm2
        if rail.loss_w is not None:
            out.loss_w[rail.name] = rail.loss_w
    return out, per_net_layers


def _pct(new: float, old: float) -> str:
    if not old:
        return "-"
    return f"{(new / old - 1.0) * 100.0:+.3f} %"


def markdown(base: Solved, fine: Solved, design: str) -> str:
    lines = [
        f"## Mesh sensitivity: {design}, {base.max_size_mm:g} mm against "
        f"{fine.max_size_mm:g} mm elements",
        "",
        f"| | {base.label} | {fine.label} |",
        "|---|---|---|",
        f"| Largest element | {base.max_size_mm:g} mm | {fine.max_size_mm:g} mm |",
        f"| Triangles | {base.triangles:,} | {fine.triangles:,} |",
        f"| Mesh and solve | {base.seconds:.1f} s | {fine.seconds:.1f} s |",
        f"| Solve self-check | {base.self_check} | {fine.self_check} |",
        "",
        "### Voltage at each load, and its drop from the setpoint",
        "",
        f"| Rail | Load | V at load, {base.label} | V at load, {fine.label} "
        f"| Moved | Drop, {base.label} | Drop, {fine.label} | Drop moved |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for key in base.loads:
        if key not in fine.loads:
            continue
        (v0, d0), (v1, d1) = base.loads[key], fine.loads[key]
        lines.append(
            f"| {key[0]} | {key[1]} | {v0:.6f} V | {v1:.6f} V "
            f"| {(v1 - v0) * 1e6:+.1f} uV | {d0 * 1e3:.4f} mV "
            f"| {d1 * 1e3:.4f} mV | {_pct(d1, d0)} |")
    lines += [
        "",
        "### Largest via current, peak current density and copper loss per rail",
        "",
        f"| Rail | Max via current, {base.label} | {fine.label} | Moved "
        f"| Peak J, {base.label} | {fine.label} | Moved "
        f"| Copper loss, {base.label} | {fine.label} | Moved |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for rail in base.peak_j:
        if rail not in fine.peak_j:
            continue
        cells = [rail]
        a0, a1 = base.via_a.get(rail), fine.via_a.get(rail)
        if a0 is not None and a1 is not None:
            cells += [f"{a0:.5f} A", f"{a1:.5f} A", _pct(a1, a0)]
        else:
            cells += ["-", "-", "-"]
        j0, j1 = base.peak_j[rail], fine.peak_j[rail]
        cells += [f"{j0:.3f} A/mm^2", f"{j1:.3f} A/mm^2", _pct(j1, j0)]
        p0, p1 = base.loss_w.get(rail), fine.loss_w.get(rail)
        if p0 is not None and p1 is not None:
            cells += [f"{p0 * 1e3:.4f} mW", f"{p1 * 1e3:.4f} mW", _pct(p1, p0)]
        else:
            cells += ["-", "-", "-"]
        lines.append("| " + " | ".join(cells) + " |")

    # The headline figures: the largest of each, and the one that moved most.
    def moved(pairs: dict) -> float:
        return max((abs(b / a - 1.0) for a, b in pairs.values() if a), default=0.0)

    def most_moved(pairs: dict):
        return max((k for k, (a, _b) in pairs.items() if a),
                   key=lambda k: abs(pairs[k][1] / pairs[k][0] - 1.0), default=None)

    drops = {k: (base.loads[k][1], fine.loads[k][1])
             for k in base.loads if k in fine.loads}
    vias = {k: (base.via_a[k], fine.via_a[k])
            for k in base.via_a if k in fine.via_a}
    peaks = {k: (base.peak_j[k], fine.peak_j[k])
             for k in base.peak_j if k in fine.peak_j}
    lines += [
        "",
        "### Summary",
        "",
        f"| Result | Where | {base.label} | {fine.label} | Moved |",
        "|---|---|---|---|---|",
    ]

    def row(what: str, key, pairs: dict, scale: float, unit: str, digits: int,
            name) -> None:
        if key is None:
            return
        a, b = pairs[key]
        lines.append(f"| {what} | {name(key)} | {a * scale:.{digits}f} {unit} "
                     f"| {b * scale:.{digits}f} {unit} | {_pct(b, a)} |")

    def load_name(key) -> str:
        return f"{key[1]} on {key[0]}"

    row("Largest drop at a load", max(drops, key=lambda k: drops[k][0], default=None),
        drops, 1e3, "mV", 4, load_name)
    row("Drop that moved most", most_moved(drops), drops, 1e3, "mV", 4, load_name)
    row("Largest via current", max(vias, key=lambda k: vias[k][0], default=None),
        vias, 1.0, "A", 5, str)
    row("Highest peak current density",
        max(peaks, key=lambda k: peaks[k][0], default=None), peaks, 1.0,
        "A/mm^2", 3, str)
    row("Peak current density that moved most", most_moved(peaks), peaks, 1.0,
        "A/mm^2", 3, str)
    total0, total1 = sum(base.loss_w.values()), sum(fine.loss_w.values())
    lines.append(f"| Copper loss, all rails | - | {total0 * 1e3:.4f} mW "
                 f"| {total1 * 1e3:.4f} mW | {_pct(total1, total0)} |")
    lines += [
        "",
        f"Largest movement of any load's drop: {moved(drops) * 100:.3f} %. "
        f"Of any rail's largest via current: {moved(vias) * 100:.3f} %. "
        f"Of any rail's peak current density: {moved(peaks) * 100:.3f} %.",
    ]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("design", nargs="?", default=str(SANDBOX),
                        help="project or board file (default: the Sandbox)")
    parser.add_argument("--divide", type=float, default=2.0,
                        help="how many times smaller the refined elements "
                        "are (default 2)")
    args = parser.parse_args(argv)
    if args.divide <= 1.0:
        parser.error("--divide must be above 1")

    from fypa.altium.loader import SolveSettings, load_project

    design = Path(args.design)
    if not design.exists():
        print(f"Design not found: {design}", file=sys.stderr)
        return 1
    loaded = load_project(design)
    if not loaded.is_solveable:
        print(loaded.diagnostic_summary(), file=sys.stderr)
        return 1
    # As ``FYPA.py solve`` does: default settings, the geometry tolerances
    # applied, the physics constants left at the modules' own defaults.
    settings = SolveSettings()
    settings.apply_geometry_tolerances()
    cfg = settings.mesher_config()
    base, per_net_layers = solve(loaded, cfg, settings, "default mesh")
    fine, _ = solve(loaded, refined(cfg, args.divide), settings,
                    f"1/{args.divide:g} size", per_net_layers)
    print(markdown(base, fine, design.stem))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

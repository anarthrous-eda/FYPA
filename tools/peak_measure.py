"""Ways of reducing a current density field to one "peak", compared.

The design report's peak current density is the mean over the hottest
0.05 mm² of a layer's copper (``fypa.report.collect.peak_density``). This
tool prints the comparison that definition was chosen on. Each measure is
tried on:

* a round hole in a pour, where the true peak is finite and known (2 mm and
  0.5 mm holes in a 20 mm pour, twice the undisturbed density beside each),
* the inside corner of a right-angle bend, where the true density has no
  upper limit, at three mesh sizes,
* the Sandbox example at the default mesh and with every element half the
  size: the largest movement of any rail's figure.

A good measure reads the finite peak, settles at the corner, and does not
move on the Sandbox. See "Peak current density" in docs/validation.md.

    uv run python tools/peak_measure.py
    uv run python tools/peak_measure.py --no-sandbox     # the small cases only
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tools"))

T_1OZ_MM = 0.035


def _level(j, area, target):
    """The density exceeded over the hottest ``target`` mm²."""
    from fypa.report.collect import hottest_area
    idx, _counted = hottest_area(j, area, target)
    return float(j[idx[-1]])


def _mean(j, area, target):
    from fypa.report.collect import peak_density
    return peak_density(j, area, target)


# name -> f(j, area, copper thickness in mm)
MEASURES = {
    "Highest triangle": lambda j, a, t: float(j.max()),
    "99.9th percentile of the triangles, by count (the report before)":
        lambda j, a, t: (float(np.percentile(j, 99.9)) if j.size >= 100
                         else float(j.max())),
    "Density exceeded over the hottest 0.1 % of the area":
        lambda j, a, t: _level(j, a, 0.001 * float(a.sum())),
    "Density exceeded over the hottest 0.05 mm^2":
        lambda j, a, t: _level(j, a, 0.05),
    "Mean over the hottest (5 copper thicknesses)^2":
        lambda j, a, t: _mean(j, a, (5.0 * t) ** 2),
    "Mean over the hottest 0.02 mm^2": lambda j, a, t: _mean(j, a, 0.02),
    "Mean over the hottest 0.05 mm^2 (the report's peak)":
        lambda j, a, t: _mean(j, a, 0.05),
    "Mean over the hottest 0.1 mm^2": lambda j, a, t: _mean(j, a, 0.1),
}


def hole(radius: float, mesh_size: float | None) -> dict[str, float]:
    """Each measure over the undisturbed density, beside a round hole."""
    from shapely.geometry import Point, box

    from fypa.validation.core import drive, layer, solve

    length, width, pad = 60.0, 20.0, 1.0
    shape = box(0, 0, length, width).difference(
        Point(length / 2, width / 2).buffer(radius, quad_segs=48))
    lay = layer(shape)
    sol = solve([lay], [drive([(lay, box(0, 0, pad, width))],
                              [(lay, box(length - pad, 0, length, width))],
                              1.0)], mesh_size)
    f = sol.faces(0)
    j0 = 1.0 / (width * T_1OZ_MM)
    return {name: fn(f.j, f.area, T_1OZ_MM) / j0
            for name, fn in MEASURES.items()}


def bend(mesh_size: float | None) -> dict[str, float]:
    """Each measure over the undisturbed density, on a right-angle bend in
    a 4 mm trace."""
    import shapely
    from shapely.geometry import box

    from fypa.validation.core import drive, layer, solve

    w, leg, pad = 4.0, 20.0, 1.0
    shape = shapely.union(box(0, 0, leg, w), box(leg - w, 0, leg, leg))
    lay = layer(shape)
    sol = solve([lay], [drive([(lay, box(0, 0, pad, w))],
                              [(lay, box(leg - w, leg - pad, leg, leg))],
                              1.0)], mesh_size)
    f = sol.faces(0)
    j0 = 1.0 / (w * T_1OZ_MM)
    return {name: fn(f.j, f.area, T_1OZ_MM) / j0
            for name, fn in MEASURES.items()}


def sandbox(divide: float = 2.0) -> list[dict[str, dict[str, float]]]:
    """Each measure per rail on the Sandbox, at the default mesh and with
    every element ``divide`` times smaller: ``[{measure: {rail: A/mm^2}}]``."""
    import mesh_sensitivity as ms

    from fypa.altium.loader import (
        SolveSettings,
        build_solve_metadata,
        load_project,
        solve_problem_adaptive,
    )
    from fypa.lean_solution import to_lean_solution
    from fypa.report.collect import report_context

    loaded = load_project(ms.SANDBOX)
    settings = SolveSettings()
    settings.apply_geometry_tolerances()
    cfg0 = settings.mesher_config()
    per_net_layers = None
    out = []
    for cfg in (cfg0, ms.refined(cfg0, divide)):
        solution, problem, segments, stubs, per_net_layers, _adaptive = (
            solve_problem_adaptive(loaded, cfg, per_net_layers=per_net_layers))
        metadata = build_solve_metadata(
            loaded, problem, mesher_config=cfg,
            solver_info=getattr(solution, "solver_info", None),
            via_segment_records=segments, settings=settings,
            stub_pieces_by_pair=stubs, per_net_layers=per_net_layers)
        ctx = report_context(to_lean_solution(solution), metadata)
        del solution
        res: dict[str, dict[str, float]] = {name: {} for name in MEASURES}
        for rail in ctx.rail_to_members:
            for phys, net in ctx.rail_layers(rail):
                st = ctx.layer_stats(phys, net)
                if st is None:
                    continue
                js, areas = [], []
                j_scale = 1.0
                for xys, tri, _pot, pd, cond, j_scale in st["parts"]:
                    p = xys[tri]
                    areas.append(0.5 * np.abs(
                        (p[:, 1, 0] - p[:, 0, 0]) * (p[:, 2, 1] - p[:, 0, 1])
                        - (p[:, 2, 0] - p[:, 0, 0]) * (p[:, 1, 1] - p[:, 0, 1])))
                    js.append(np.sqrt(np.maximum(pd * cond, 0.0)) * j_scale)
                j, area = np.concatenate(js), np.concatenate(areas)
                for name, fn in MEASURES.items():
                    # A/mm² is sheet density over the thickness, so the
                    # thickness is 1 / j_scale.
                    v = fn(j, area, 1.0 / j_scale)
                    res[name][rail] = max(res[name].get(rail, 0.0), v)
        out.append(res)
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--no-sandbox", action="store_true",
                        help="skip the two Sandbox solves")
    args = parser.parse_args(argv)

    big = [hole(1.0, m) for m in (None, 0.075)]
    small = hole(0.25, None)
    corner = [bend(m) for m in (0.15, 0.075, 0.0375)]
    boards = None if args.no_sandbox else sandbox()

    print("| Measure | 2 mm hole, default mesh | 0.075 mm | 0.5 mm hole, "
          "default mesh | Bend corner, 0.15 mm | 0.075 mm | 0.0375 mm "
          "| Sandbox, largest move of a rail |")
    print("|---|---|---|---|---|---|---|---|")
    for name in MEASURES:
        cells = [name]
        cells += [f"{r[name]:.3f} x" for r in big]
        cells.append(f"{small[name]:.3f} x")
        cells += [f"{r[name]:.3f} x" for r in corner]
        if boards is None:
            cells.append("-")
        else:
            base, fine = boards[0][name], boards[1][name]
            moves = {r: fine[r] / base[r] - 1.0 for r in base
                     if r in fine and base[r] > 0}
            worst = max(moves, key=lambda r: abs(moves[r]))
            cells.append(f"{moves[worst] * 100:+.1f} % ({worst})")
        print("| " + " | ".join(cells) + " |")
    print()
    print("True peak beside either hole: 2.017 x (2 mm) and 2.001 x (0.5 mm) "
          "the undisturbed density. The bend's corner has none.")
    if boards is not None:
        name = "Mean over the hottest 0.05 mm^2 (the report's peak)"
        old = "99.9th percentile of the triangles, by count (the report before)"
        top = "Highest triangle"
        print()
        print("| Sandbox rail | Before, default mesh | Half size | Moved "
              "| Report's peak, default mesh | Half size | Moved "
              "| Highest triangle, default mesh |")
        print("|---|---|---|---|---|---|---|---|")
        for rail in boards[0][name]:
            if rail not in boards[1][name] or not boards[0][name][rail] > 0:
                continue
            cells = [rail]
            for m in (old, name):
                a, b = boards[0][m][rail], boards[1][m][rail]
                cells += [f"{a:.1f} A/mm^2", f"{b:.1f} A/mm^2",
                          f"{(b / a - 1) * 100:+.1f} %"]
            cells.append(f"{boards[0][top][rail]:.1f} A/mm^2")
            print("| " + " | ".join(cells) + " |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

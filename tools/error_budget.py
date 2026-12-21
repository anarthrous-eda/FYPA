"""Error budget for a manufactured board: how far fabrication tolerances move
FYPA's answer on the Sandbox example design.

This is a statement, not a test. FYPA solves the copper it is given; on a
real board the copper differs from the drawing by the fabricator's
tolerances. The script solves the Sandbox once as drawn, then moves one input
at a time across its published tolerance (through the What-If machinery:
``fypa.whatif.WhatIfScenario`` merged with ``scenario_settings`` and
``scenario_stackup_overrides``, exactly as the What-If panel does) and prints
the change in:

* voltage drop on the long pours P1V_1W100L and P1V_10W100L,
* voltage drop on the via structures P1V_VIAS and P1V_VIA,
* peak current density (A/mm^2) anywhere on the board,
* the largest via current.

Rows marked "solved" are full FEM re-solves; rows marked "analytic" (trace
width) are a closed-form scaling, because a width change would need new
copper geometry, which a What-If cannot make.

    uv run python tools/error_budget.py
"""
from __future__ import annotations

import math
import sys
import time
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

PRJPCB = REPO_ROOT / "ExampleDesigns" / "Sandbox" / "Sandbox.PrjPcb"

POUR_NETS = ("P1V_1W100L", "P1V_10W100L")
VIA_NETS = ("P1V_VIAS", "P1V_VIA")
OUTER_LAYERS = (1, 32)      # Top Layer, Bottom Layer
INNER_LAYERS = (39, 40)     # L2 (P1V_PLANE_TEST plane), L3 (GND plane)

# Narrow-trace width tolerance: IPC-A-600 acceptance limit as quoted by a
# fabricator (Eurocircuits, "Track width and isolation gap tolerances").
WIDTH_TOL = 0.20


@dataclass
class Case:
    input: str          # which input moves
    label: str          # the value used
    source: str         # short citation
    settings: dict      # What-If settings_overrides
    outer_um: float | None = None
    inner_um: float | None = None
    fab: bool = True    # a fabrication tolerance (enters the totals)
    verified: bool = True
    # Applies only when the stackup gives foil weight, not finished copper.
    foil_only: bool = False


CASES: list[Case] = [
    Case("Outer copper (Top/Bottom)", "33.4 um",
         "IPC-6012E Tbl 3-15: 1/2 oz foil + plating, Class 2 min",
         {}, outer_um=33.4),
    Case("Outer copper (Top/Bottom)", "47.9 um",
         "IPC-6012E Tbl 3-15: 1 oz foil + plating, Class 2 min",
         {}, outer_um=47.9, foil_only=True),
    Case("Inner copper (L2/L3)", "24.9 um",
         "IPC-6012E Tbl 3-14: 1 oz foil after processing, min",
         {}, inner_um=24.9),
    Case("Via barrel plating", "20 um",
         "IPC-6012 Tbl 3-4: Class 2 average min",
         {"plating_thickness_mm": 0.020}),
    Case("Via barrel plating", "30 um",
         "assumed fab overplate, no citable figure",
         {"plating_thickness_mm": 0.030}, verified=False),
    Case("Copper resistivity", "1.7241 uOhm.cm",
         "IACS annealed copper (IPC-TM-650 2.5.14)",
         {"copper_resistivity_20c_microohm_cm": 1.7241}),
    Case("Copper resistivity", "2.0 uOhm.cm",
         "assumed plated / ED copper upper bound",
         {"copper_resistivity_20c_microohm_cm": 2.0}, verified=False),
    Case("Board temperature", "25 C",
         "operating condition (alpha 0.00393/C)",
         {"temperature_c": 25.0}, fab=False),
    Case("Board temperature", "70 C",
         "operating condition (alpha 0.00393/C)",
         {"temperature_c": 70.0}, fab=False),
]


def _apply_thickness(loaded, overrides: dict[int, float]):
    """The What-If solve's stackup override (as the solve worker applies it)."""
    from fypa.altium.loader import replace_loaded
    if not overrides:
        return loaded
    stack = tuple(replace(s, copper_thickness_mm=float(overrides[s.layer_id]))
                  if s.layer_id in overrides else s
                  for s in loaded.extracted.stackup)
    return replace_loaded(loaded,
                          extracted=replace(loaded.extracted, stackup=stack))


def _metrics(solution, problem, segs, loaded, settings
             ) -> tuple[dict[str, float], str]:
    """Per-net drop (mV), peak |J| (A/mm^2) and largest via current (A)."""
    from fypa.altium.loader import build_solve_metadata
    from fypa.lean_solution import to_lean_solution
    from fypa.solution_sampling import SolutionSampler, compute_via_rows

    lean = to_lean_solution(solution)
    sigma = settings.copper_conductivity_s_per_mm   # S/mm
    lo: dict[str, float] = {}
    hi: dict[str, float] = {}
    peak_j, peak_net = 0.0, ""
    for layer, ls in zip(lean.problem.layers, lean.layer_solutions):
        net = layer.name.split("|", 1)[1] if "|" in layer.name else layer.name
        for xy, tri, pot in zip(ls.vertex_xys, ls.triangles, ls.potentials):
            pot = np.asarray(pot, dtype=float)
            if pot.size == 0:
                continue
            lo[net] = min(lo.get(net, math.inf), float(pot.min()))
            hi[net] = max(hi.get(net, -math.inf), float(pot.max()))
            if len(tri) == 0:
                continue
            p = np.asarray(xy, dtype=float)[tri]          # (M, 3, 2)
            v = pot[tri]                                  # (M, 3)
            e1, e2 = p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]
            det = e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]
            ok = np.abs(det) > 1e-18
            dv1, dv2 = v[:, 1] - v[:, 0], v[:, 2] - v[:, 0]
            gx = (dv1 * e2[:, 1] - dv2 * e1[:, 1])[ok] / det[ok]
            gy = (dv2 * e1[:, 0] - dv1 * e2[:, 0])[ok] / det[ok]
            if gx.size:
                j = float(np.max(np.hypot(gx, gy))) * sigma
                if j > peak_j:
                    peak_j, peak_net = j, net
    md = build_solve_metadata(loaded, problem, via_segment_records=segs,
                              settings=settings)
    rows = compute_via_rows(SolutionSampler(lean, md))
    via_i = max((abs(float(r.get("current") or 0.0)) for r in rows),
                default=0.0)
    # One P1V_VIAS via carries only part of the 1 A: its share is set by the
    # via resistance against the copper around it.
    split_i = min((abs(float(r.get("current") or 0.0)) for r in rows
                   if r.get("net") == "P1V_VIAS"), default=0.0)
    out = {n: (hi[n] - lo[n]) * 1e3 for n in POUR_NETS + VIA_NETS if n in hi}
    out["peak_j"] = peak_j
    out["via_i"] = via_i
    out["split_i"] = split_i
    return out, peak_net


COLS = ("P1V_1W100L", "P1V_10W100L", "P1V_VIAS", "P1V_VIA", "peak_j", "via_i",
        "split_i")


def _pct(new: float, base: float) -> float:
    return (new / base - 1.0) * 100.0 if base else 0.0


def _fmt(x: float | None) -> str:
    return "-" if x is None else f"{x:+.1f} %"


def main() -> int:
    from pdnsolver import mesh as _pdn_mesh

    from fypa import whatif as W
    from fypa.altium.loader import (
        SolveSettings,
        load_project,
        solve_problem_adaptive,
    )

    if not PRJPCB.exists():
        print(f"Sandbox not found: {PRJPCB}")
        return 1
    loaded = load_project(PRJPCB)
    if not loaded.is_solveable:
        print(loaded.diagnostic_summary())
        return 1
    design_thk = {s.layer_id: s.copper_thickness_mm
                  for s in loaded.extracted.stackup}
    cfg = _pdn_mesh.Mesher.Config()
    base_settings = SolveSettings()

    t0 = time.time()
    base_settings.apply_to_modules()
    sol, problem, segs, _stubs, per_net_layers, *_ = solve_problem_adaptive(
        loaded, cfg)
    base, peak_net = _metrics(sol, problem, segs, loaded, base_settings)
    from fypa.lean_solution import to_lean_solution
    ntri = sum(len(t) for ls in to_lean_solution(sol).layer_solutions
               for t in ls.triangles)
    print(f"Baseline solve: {ntri:,} triangles, {time.time() - t0:.1f} s")
    print()
    print("## Baseline (Sandbox as drawn: outer "
          f"{design_thk[1] * 1e3:.2f} um, inner {design_thk[39] * 1e3:.2f} um, "
          f"{base_settings.copper_resistivity_20c_microohm_cm} uOhm.cm, "
          f"{base_settings.temperature_c:g} C, via plating "
          f"{base_settings.plating_thickness_mm * 1e3:g} um)")
    print()
    print("| Quantity | Value |")
    print("|---|---|")
    for n in POUR_NETS + VIA_NETS:
        print(f"| Drop {n} | {base[n]:.4f} mV |")
    print(f"| Peak current density (on {peak_net}) | "
          f"{base['peak_j']:.2f} A/mm^2 |")
    print(f"| Largest via current | {base['via_i']:.4f} A |")
    print(f"| P1V_VIAS split via current | {base['split_i']:.4f} A |")
    print()

    results: list[tuple[Case, str, dict[str, float | None]]] = []
    for case in CASES:
        sc = W.WhatIfScenario(name=f"{case.input} {case.label}",
                              settings_overrides=dict(case.settings))
        for layers, um in ((OUTER_LAYERS, case.outer_um),
                           (INNER_LAYERS, case.inner_um)):
            if um is not None:
                for lid in layers:
                    sc.stackup_thickness_mm[lid] = um / 1e3
        st = W.scenario_settings(base_settings, sc)
        st.apply_to_modules()
        over = W.scenario_stackup_overrides(None, sc, design_thk)
        lc = _apply_thickness(loaded, over)
        s2, p2, g2, *_ = solve_problem_adaptive(lc, cfg,
                                                per_net_layers=per_net_layers)
        m, _ = _metrics(s2, p2, g2, lc, st)
        results.append((case, "solved",
                        {c: _pct(float(m[c]), float(base[c])) for c in COLS}))
    base_settings.apply_to_modules()

    # Analytic: trace width. R ~ 1/W on a straight run, so the drop scales
    # W0 / (W0 + dW). The same absolute dW is applied to the 10 mm pour. Via
    # drops and via currents do not depend on the pour width; the peak
    # current density scales like the narrow trace only if it sits on one.
    w_cases = [("-20 %", -WIDTH_TOL), ("+20 %", +WIDTH_TOL)]
    for label, f in w_cases:
        dw = f * 1.0
        d1 = (1.0 / (1.0 + f) - 1.0) * 100.0
        d10 = (10.0 / (10.0 + dw) - 1.0) * 100.0
        case = Case("Trace width (etch)",
                    f"{label} of 1 mm (+-0.2 mm on 10 mm)",
                    "IPC-A-600 20 % acceptance limit (Eurocircuits)", {})
        results.append((case, "analytic",
                        {"P1V_1W100L": d1, "P1V_10W100L": d10,
                         "P1V_VIAS": None, "P1V_VIA": None,
                         "peak_j": None, "via_i": None, "split_i": None}))

    print("## Change from baseline, one input at a time")
    print()
    print("| Input | Value used | Source | How | 1W100L drop | 10W100L drop "
          "| VIAS drop | VIA drop | Peak J | Max via I | VIAS split I |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for case, how, d in results:
        flag = "" if case.verified else " (unverified)"
        print(f"| {case.input} | {case.label} | {case.source}{flag} | {how} | "
              + " | ".join(_fmt(d[c]) for c in COLS) + " |")
    print()

    # Self-check: on single-layer pours the drop must scale exactly with
    # resistivity, and with 1 + alpha * dT.
    a = base_settings.copper_temp_coefficient_per_c
    for case, how, d in results:
        exp = None
        if "copper_resistivity_20c_microohm_cm" in case.settings:
            exp = (case.settings["copper_resistivity_20c_microohm_cm"]
                   / base_settings.copper_resistivity_20c_microohm_cm - 1) * 100
        elif "temperature_c" in case.settings:
            exp = a * (case.settings["temperature_c"] - 20.0) * 100
        elif case.outer_um:
            exp = (design_thk[1] * 1e3 / case.outer_um - 1) * 100
        if exp is not None and d["P1V_1W100L"] is not None:
            print(f"Self-check {case.input} {case.label}: 1W100L drop "
                  f"{d['P1V_1W100L']:+.3f} % vs expected {exp:+.3f} %")
    print()

    # Totals over the fabrication inputs: each input's larger excursion.
    # Three sets: (A) the stackup states finished copper and only verified
    # tolerances count; (B) as A, but the stackup gives 1 oz foil weight on
    # the outer layers and the fab plates it up; (C) B plus the unverified
    # rows (30 um plating, 2.0 uOhm.cm plated copper).
    sets = (
        ("A: finished copper in stackup, verified", False, True),
        ("B: foil weight in stackup, verified", True, True),
        ("C: B plus unverified rows", True, False),
    )

    def _kept(case: Case, foil: bool, only_verified: bool) -> bool:
        return (case.fab and (foil or not case.foil_only)
                and (case.verified or not only_verified))

    def totals(foil: bool, only_verified: bool
               ) -> dict[str, tuple[float, float]]:
        per_input: dict[str, dict[str, float]] = {}
        for case, _how, d in results:
            if not _kept(case, foil, only_verified):
                continue
            row = per_input.setdefault(case.input, {})
            for c in COLS:
                v = d[c]
                if v is not None:
                    row[c] = max(row.get(c, 0.0), abs(v))
        out = {}
        for c in COLS:
            vals = [r[c] for r in per_input.values() if c in r]
            out[c] = (math.sqrt(sum(v * v for v in vals)), sum(vals))
        return out

    print("## Combined fabrication inputs (each input at its larger "
          "excursion; temperature excluded)")
    print()
    print("| Set | Statistic | 1W100L drop | 10W100L drop | VIAS drop "
          "| VIA drop | Peak J | Max via I | VIAS split I |")
    print("|---|---|---|---|---|---|---|---|---|")
    for name, foil, only in sets:
        t = totals(foil, only)
        print(f"| {name} | root-sum-square | "
              + " | ".join(f"{t[c][0]:.1f} %" for c in COLS) + " |")
        print(f"| {name} | worst case (sum) | "
              + " | ".join(f"{t[c][1]:.1f} %" for c in COLS) + " |")
    print()

    for name, foil, only in sets[:2]:
        for c in ("P1V_1W100L", "P1V_10W100L", "P1V_VIAS", "P1V_VIA",
                  "split_i"):
            who, best = "", 0.0
            for case, _how, d in results:
                v = d[c]
                if _kept(case, foil, only) and v is not None and abs(v) > best:
                    who, best = f"{case.input} at {case.label}", abs(v)
            print(f"Dominant input, set {name[0]}, {c}: {who} ({best:.1f} %)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

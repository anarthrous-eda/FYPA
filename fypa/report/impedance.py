"""Collect AC report figures and verdicts from the same solved port matrix."""
from __future__ import annotations

import numpy as np

from fypa.acpdn.rail import RailResult
from fypa.report.figures import impedance_probes_png
from fypa.report.model import DecouplingResult


def probe_summary(res: RailResult) -> DecouplingResult:
    """The summary follows the worst in-band Z/mask, including shaped masks."""
    rows = []
    notes = []
    worst = None
    curves = []
    for index, cv in enumerate(res.curves):
        p = cv.probe
        verdict = cv.verdict
        model = res.port_models[index]
        ref = model.reference_plane
        name = p.name or p.label or str(index + 1)
        label = f"{name} ({ref})"
        mask = np.where(res.freqs_hz >= res.check_from_hz, cv.mask, np.inf)
        curves.append((label, np.abs(cv.z), mask))
        if verdict.has_target and (
                worst is None or verdict.worst_ratio > res.curves[worst].verdict.worst_ratio):
            worst = index
        rows.append({
            "port": index + 1, "name": name, "reference_plane": ref,
            "via_l_h": model.via_l_h, "package_r_ohm": model.package_r_ohm,
            "package_l_h": model.package_l_h, "package_c_f": model.package_c_f,
            "passes": verdict.passes if verdict.has_target else None,
            "worst_ratio": verdict.worst_ratio if verdict.has_target else None,
            "first_breach_hz": verdict.first_breach_hz,
        })
    dec = DecouplingResult(analysed=True, probe_results=rows,
                           n_modelled=sum(max(1, b.count) for b in res.branches if b.kind == "cap"),
                           skipped=list(res.skipped))
    if worst is not None:
        cv = res.curves[worst]
        label, z, mask = curves[worst]
        idx = np.flatnonzero(np.isfinite(mask))
        i = idx[np.argmax(z[idx] / mask[idx])]
        dec.meets_target = cv.verdict.passes
        dec.target_ohm = float(mask[i])
        dec.f_max_hz = float(res.freqs_hz[idx[-1]])
        dec.worst_z_ohm = float(z[i])
        dec.worst_f_hz = float(res.freqs_hz[i])
        if not cv.verdict.passes and cv.verdict.first_breach_hz != res.freqs_hz[idx[0]]:
            dec.reached_hz = cv.verdict.reached_hz
        notes.append(f"Worst ratio at {label}, {cv.verdict.worst_ratio:.3g}x target")
        curves.insert(0, curves.pop(worst))
    else:
        notes.append("No probe has a target in the checked band")
    if len(curves) > 6:
        notes.append("Plot limited to six ports")
    if res.modes:
        notes.append(f"First plane resonance {res.modes[0][0] / 1e6:.3g} MHz")
    dec.tier_note = (f"Joint {res.level} model, case {res.case_name}. "
                     + ". ".join(notes) + ".")
    dec.z_png = impedance_probes_png(res.freqs_hz, curves,
                                     title=f"{res.rail} - {res.level}, case {res.case_name}")
    return dec

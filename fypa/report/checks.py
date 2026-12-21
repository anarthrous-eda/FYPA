"""Pass / fail rules for the design report.

Every rule turns a computed result into a :class:`Finding`. A result with no
limit to check against becomes UNCHECKED, never PASS, so a rail nobody set
limits on can't read as green.
"""
from __future__ import annotations

import math
import re

from fypa.report.model import (
    FAIL,
    PASS,
    PEAK_J_BASIS,
    UNCHECKED,
    WARN,
    Finding,
    RailReport,
    ReportSettings,
    worst_severity,
)


def fmt_mv(v: float) -> str:
    return f"{v * 1e3:.3g} mV" if abs(v) < 1.0 else f"{v:.3f} V"


def fmt_xy(xy) -> str:
    return f"({xy[0]:.2f}, {xy[1]:.2f}) mm"


def rail_findings(rail: RailReport, s: ReportSettings) -> None:
    """Set each load's status and the rail's findings and status."""
    out: list[Finding] = []
    nominal = rail.nominal_v or 0.0
    # The rail's voltages are sizes on a negative rail (RailReport.polarity):
    # the checks compare them as they are, the text shows real voltages and
    # says "nearer 0 V" for "below".
    sv = rail.signed
    below = "below" if rail.polarity > 0 else "nearer 0 V than"
    above = "above" if rail.polarity > 0 else "further from 0 V than"
    worst_pin = "Lowest pin" if rail.polarity > 0 else "Pin nearest 0 V"

    if rail.kind == "supply":
        no_limit = []
        no_dropout = []
        for ld in rail.loads:
            if ld.v_load is None:
                ld.status = UNCHECKED
                out.append(Finding(
                    UNCHECKED, f"{ld.label}: no solved voltage at its pins",
                    "The pins are off the solved copper, so this load could "
                    "not be assessed.", rail.name, "load not solved",
                    "load-unsampled"))
                continue
            status = PASS
            is_sink = ld.kind == "sink"
            if ld.min_v is not None and ld.margin_v is not None:
                where = (f"Drop {fmt_mv(ld.drop_v or 0.0)} from the "
                         f"{sv(nominal):.4g} V setpoint"
                         + (f" ({fmt_mv(ld.return_drop_v)} of it in the "
                            "return path)" if ld.return_drop_v else "")
                         + f". {worst_pin} {ld.worst_pin} on "
                         f"{ld.worst_layer}.")
                if ld.min_basis:
                    where = (f"The {ld.min_name} is {ld.min_basis}. " + where)
                if rail.polarity > 0:
                    at_min = (f"the supply at its {rail.source_min_v:.4g} V "
                              "minimum" if rail.source_min_v is not None
                              else "the supply at its minimum")
                else:
                    at_min = ("the supply at "
                              + (f"{sv(rail.source_min_v):.4g} V, "
                                 if rail.source_min_v is not None else "")
                              + "the end of its range nearest 0 V")
                # The margin that counts: worst case when the supply has a
                # range, else the solved one.
                worst = (ld.margin_low_v if ld.margin_low_v is not None
                         else ld.margin_v)
                if ld.margin_v < 0:
                    status = FAIL
                    out.append(Finding(
                        FAIL,
                        f"{ld.label} at {sv(ld.v_load):.3f} V, "
                        f"{fmt_mv(-ld.margin_v)} {below} {ld.min_name} "
                        f"{sv(ld.min_v):.3f} V", where, rail.name,
                        "load below minimum voltage" if is_sink
                        else "regulator input below its minimum",
                        "below-min-v"))
                elif worst < 0 and ld.v_low is not None:
                    status = FAIL
                    out.append(Finding(
                        FAIL,
                        f"{ld.label} at {sv(ld.v_low):.3f} V with {at_min}, "
                        f"{fmt_mv(-worst)} {below} {ld.min_name} "
                        f"{sv(ld.min_v):.3f} V",
                        f"Passes at the {sv(nominal):.4g} V nominal "
                        f"({sv(ld.v_load):.3f} V) and fails in the worst "
                        "case. "
                        + where, rail.name,
                        ("load" if is_sink else "regulator input")
                        + " below minimum voltage at the supply's minimum",
                        "below-min-v-worst"))
                elif nominal and worst < nominal * s.margin_warn_pct / 100:
                    status = WARN
                    out.append(Finding(
                        WARN,
                        f"{ld.label}: only {fmt_mv(worst)} {above} "
                        f"{ld.min_name} {sv(ld.min_v):.3f} V"
                        + (f" with {at_min}"
                           if ld.margin_low_v is not None else ""),
                        f"Margin is under {s.margin_warn_pct:g} % of the "
                        f"{sv(nominal):.4g} V nominal. " + where, rail.name,
                        "low voltage margin", "low-margin"))
            elif is_sink:
                no_limit.append(ld.label)
            elif ld.regulator_type == "LDO":
                no_dropout.append(ld.label)
            if ld.max_v is not None and ld.margin_high_v is not None \
                    and ld.margin_high_v < 0:
                status = FAIL
                over = ld.v_load - ld.max_v
                if over > 0:
                    title = (f"{ld.label} at {sv(ld.v_load):.3f} V, "
                             f"{fmt_mv(over)} {above} {ld.max_name} "
                             f"{sv(ld.max_v):.3f} V")
                    detail = "Exceeded at the solved load."
                else:
                    end = ("maximum" if rail.polarity > 0
                           else "end furthest from 0 V")
                    at_max = (f"the supply at its {sv(rail.source_max_v):.4g} V "
                              f"{end}" if rail.source_max_v is not None
                              and rail.source_max_v > nominal
                              else f"the {sv(nominal):.4g} V setpoint")
                    title = (f"{ld.label} can reach {sv(ld.v_high):.3f} V, "
                             f"{fmt_mv(-ld.margin_high_v)} {above} "
                             f"{ld.max_name} {sv(ld.max_v):.3f} V")
                    detail = (f"With the rail lightly loaded and {at_max}. "
                              f"At the solved load it sits at "
                              f"{sv(ld.v_load):.3f} V.")
                out.append(Finding(
                    FAIL, title, detail, rail.name,
                    ("load" if is_sink else "regulator input")
                    + " above maximum voltage", "above-max-v"))
            if (s.drop_budget_pct is not None and nominal
                    and ld.drop_v is not None
                    and ld.drop_v > nominal * s.drop_budget_pct / 100):
                status = FAIL
                out.append(Finding(
                    FAIL,
                    f"{ld.label}: drop {fmt_mv(ld.drop_v)} "
                    f"({100 * ld.drop_v / nominal:.2g} %) exceeds the "
                    f"{s.drop_budget_pct:g} % budget",
                    f"{worst_pin} {ld.worst_pin} on {ld.worst_layer}.",
                    rail.name, "drop over budget", "drop-budget"))
            elif (status == PASS and ld.min_v is None and ld.max_v is None
                  and s.drop_budget_pct is None):
                status = UNCHECKED
            ld.status = status
        if no_limit:
            n_sinks = sum(1 for ld in rail.loads if ld.kind == "sink")
            who = ", ".join(no_limit[:4]) + (
                f" and {len(no_limit) - 4} more" if len(no_limit) > 4 else "")
            out.append(Finding(
                UNCHECKED,
                (f"No PDN_MIN_V on {len(no_limit)} of {n_sinks} sinks"
                 if len(no_limit) < n_sinks else "No PDN_MIN_V on any sink"),
                f"The drop at {who} was calculated but not compared against "
                "a limit.", rail.name, "no voltage limit", "no-min-v"))
        if no_dropout:
            n = len(no_dropout)
            who = ", ".join(no_dropout[:4]) + (
                f" and {n - 4} more" if n > 4 else "")
            out.append(Finding(
                UNCHECKED,
                f"No PDN_DROPOUT or PDN_VIN_MIN on {n} LDO"
                f"{'s' if n != 1 else ''} fed from this rail",
                f"The input voltage at {who} was calculated but not "
                "compared against the headroom the regulator needs.",
                rail.name, "no input-headroom limit", "no-dropout"))

    if rail.vias_over:
        over = [v for v in rail.vias if v.over_limit]
        worst = over[0] if over else None
        share = ""
        if rail.load_a and over:
            share = (f" Together they carry "
                     f"{sum(v.current_a for v in over) / rail.load_a:.0%} "
                     "of the rail current.")
        out.append(Finding(
            FAIL,
            f"{rail.vias_over} via{'s' if rail.vias_over != 1 else ''} above "
            f"the {s.via_limit_a:g} A limit (max {rail.max_via_a:.3g} A)",
            (f"Worst at {fmt_xy((worst.x_mm, worst.y_mm))}, {worst.span}."
             if worst else "") + share,
            rail.name, "via current over limit", "via-current"))

    if (s.j_limit_a_per_mm2 is not None and rail.peak_j_a_per_mm2 is not None
            and rail.peak_j_a_per_mm2 > s.j_limit_a_per_mm2):
        top = max(rail.layers, key=lambda lr: lr.peak_j_a_per_mm2)
        out.append(Finding(
            WARN,
            f"Peak current density {rail.peak_j_a_per_mm2:.3g} A/mm², limit "
            f"{s.j_limit_a_per_mm2:g} A/mm²",
            (f"On {top.layer} at {fmt_xy(top.peak_j_xy)}. "
             if top.peak_j_xy else "")
            + f"The peak is {PEAK_J_BASIS}, not the highest triangle.",
            rail.name, "current density over limit", "current-density"))

    dec = rail.decoupling
    if dec is not None and dec.analysed:
        if dec.meets_target is False:
            out.append(Finding(
                FAIL,
                f"Impedance {dec.worst_z_ohm * 1e3:.3g} mΩ at "
                f"{_fmt_hz(dec.worst_f_hz)}, target "
                f"{dec.target_ohm * 1e3:.3g} mΩ"
                if dec.worst_z_ohm is not None and dec.worst_f_hz
                and dec.target_ohm is not None
                else "Impedance misses its target",
                (f"The target holds up to {_fmt_hz(dec.reached_hz)}. "
                 if dec.reached_hz else "")
                + f"{dec.n_under_1nh} of {dec.n_modelled} modelled "
                "capacitors reach below 1 nH loop inductance.",
                rail.name, "impedance misses target", "impedance"))
        if dec.flagged:
            names = ", ".join(f"{d} ({why})" for d, why, _l in dec.flagged[:4])
            more = (f" and {len(dec.flagged) - 4} more"
                    if len(dec.flagged) > 4 else "")
            out.append(Finding(
                WARN,
                f"{len(dec.flagged)} capacitor"
                f"{'s' if len(dec.flagged) != 1 else ''} flagged",
                names + more + ".", rail.name, "capacitors flagged",
                "cap-flags"))
        if dec.skipped:
            out.append(Finding(
                UNCHECKED,
                f"{len(dec.skipped)} capacitor"
                f"{'s' if len(dec.skipped) != 1 else ''} left out of the "
                "impedance model",
                "; ".join(f"{d}: {why}" for d, why in dec.skipped[:3]) + ".",
                rail.name, "capacitors not modelled", "cap-skipped"))
    elif dec is not None and dec.flag_missing:
        out.append(Finding(
            UNCHECKED, "Decoupling impedance not analysed", dec.reason,
            rail.name, "impedance not analysed", "no-impedance"))

    rail.findings = out
    rail.status = worst_severity(
        [f.severity for f in out if f.severity in (FAIL, WARN)]) \
        if any(f.severity in (FAIL, WARN) for f in out) else PASS


def design_findings(metadata: dict, solution, solve_stale: bool,
                    self_check=None) -> list[Finding]:
    """Findings that belong to the whole design rather than one rail.
    ``self_check`` is the solve's :class:`fypa.selfcheck.SelfCheck`, if any."""
    out: list[Finding] = []
    if solve_stale:
        out.append(Finding(
            WARN, "Results may differ from the current project or settings",
            "The results below reflect the last solve. Re-solve before "
            "relying on this report.", None, "solve is out of date",
            "stale"))
    held = [str(m) for m in metadata.get("setup_held") or []]
    if held:
        n = len(held)
        out.append(Finding(
            WARN,
            f"{n} saved setup entr{'y was' if n == 1 else 'ies were'} not "
            "applied",
            "The design changed since its setup was saved and "
            f"{'this entry' if n == 1 else 'these entries'} could not be "
            "matched to a part, so the solve ran without "
            f"{'it' if n == 1 else 'them'}: " + "; ".join(held) + ". A load "
            "left out makes the results look better than they are - review "
            "them with Design > Review saved setup… and re-solve.",
            None, "saved setup not fully applied", "setup-held"))
    for mf in metadata.get("mesh_failures") or []:
        net = mf.get("net", "?") if isinstance(mf, dict) else "?"
        summary = mf.get("summary", "") if isinstance(mf, dict) else str(mf)
        out.append(Finding(
            FAIL, f"Mesh failed for {net}; its results are missing",
            summary, None, "mesh failed", "mesh-failed"))
    for msg in metadata.get("annotation_errors") or []:
        out.append(_msg_finding(FAIL, msg, "annotation error"))
    for msg in metadata.get("connectivity_breaks") or []:
        out.append(_msg_finding(FAIL, msg, "copper connectivity break"))
    special = set(metadata.get("open_loop_rails") or []) | set(
        metadata.get("unannotated_bridges") or [])
    for msg in metadata.get("open_loop_rails") or []:
        out.append(_msg_finding(WARN, msg, "rail not solved"))
    for msg in metadata.get("unannotated_bridges") or []:
        out.append(_msg_finding(WARN, msg, "unannotated bridge"))
    for msg in metadata.get("annotation_warnings") or []:
        if msg not in special:
            out.append(_msg_finding(WARN, msg, "annotation warning"))

    stats = metadata.get("solver_stats") or {}
    res = stats.get("residual_norm")
    gnd = stats.get("ground_node_current_A")
    # Same thresholds the Properties tab colours by.
    if isinstance(res, (int, float)) and math.isfinite(res) and res > 1e-3:
        out.append(Finding(
            FAIL if res > 1.0 else WARN,
            f"Solver residual {res:.3g} is high",
            "The linear solve did not converge cleanly; results may be "
            "inaccurate.", None, "solver residual high", "residual"))
    if isinstance(gnd, (int, float)) and math.isfinite(gnd) and abs(gnd) > 1e-3:
        out.append(Finding(
            FAIL if abs(gnd) > 0.1 else WARN,
            f"Ground-node current {gnd * 1e3:.3g} mA",
            "Should be close to zero for a well-posed problem; a large value "
            "usually means a current loop does not close through copper.",
            None, "current loop not closed", "ground-current"))
    if self_check is not None and getattr(self_check, "status", "") == "warn":
        out.append(Finding(
            WARN, "Solve self-check: a balance does not close",
            " ".join(self_check.issues) + " The solve's own numbers do not "
            "agree with each other, so treat its results with care. See "
            "Solve self-check in the appendix.",
            None, "solve self-check did not close", "self-check"))
    info = getattr(solution, "solver_info", None) or {}
    if info.get("thermal_iterations") and info.get("thermal_converged") is False:
        out.append(Finding(
            WARN, "Electrothermal iteration did not converge",
            "Temperature and voltage drop show the last iteration. "
            "The resistance may still be changing.", None,
            "electrothermal not converged", "thermal"))
    if info.get("thermal_clamped"):
        out.append(Finding(
            WARN, "Temperature rise reached the solver limit",
            "The solver capped heating on at least one triangle. Check the "
            "mesh near hot spots and the heat transfer coefficient before "
            "relying on temperature or voltage drop.", None,
            "temperature rise capped", "thermal-clamp"))
    across = info.get("thin_copper_across")
    if isinstance(across, (int, float)) and across > 0:
        out.append(Finding(
            WARN, "Narrow copper is meshed coarser than intended",
            "Narrow copper beside sharp inside corners, such as the tracks of "
            f"a hatched pour, is meshed about {across:.1f} triangles wide. "
            "The mesher wanted more and stopped at its triangle limit for "
            "one copper piece. Voltage drop through that copper reads low: "
            "on a test hatch, 2.3 % low at 2.7 triangles wide and 4.9 % low "
            "at 1.4.", None,
            "narrow copper meshed coarse", "thin-copper"))
    return out


def _msg_finding(severity: str, msg: str, short: str) -> Finding:
    """Split a loader message into a headline (first clause) and detail."""
    text = str(msg).strip()
    m = re.search(r"\s-\s|\.\s", text)
    if m and m.start() <= 160:
        title, detail = text[:m.start()], text[m.end():]
        detail = detail[:1].upper() + detail[1:]
    elif len(text) > 160:
        title, detail = text[:157].rstrip() + "…", text
    else:
        title, detail = text, ""
    return Finding(severity, title, detail, None, short, short.replace(" ", "-"))


def _fmt_hz(f: float | None) -> str:
    if not f:
        return "-"
    for scale, unit in ((1e9, "GHz"), (1e6, "MHz"), (1e3, "kHz")):
        if f >= scale:
            return f"{f / scale:.3g} {unit}"
    return f"{f:.3g} Hz"

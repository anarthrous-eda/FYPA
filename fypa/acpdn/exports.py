"""CSV, Touchstone and BOM-change output for AC results."""

from __future__ import annotations

import io
import math
from pathlib import Path

import numpy as np

from fypa.atomic_write import write_text
from fypa.spreadsheet import excel_text


def curves_csv(result) -> str:
    """Frequency, then |Z| and phase per probe, plus the mask."""
    out = io.StringIO()
    cols = ["frequency_hz"]
    for cv in result.curves:
        name = cv.probe.name or cv.probe.label or "probe"
        cols += [f"{name} |Z| ohm", f"{name} phase deg", f"{name} target ohm"]
    out.write(",".join(_q(c) for c in cols) + "\n")
    for i, f in enumerate(result.freqs_hz):
        row = [f"{f:.6g}"]
        for cv in result.curves:
            z = cv.z[i]
            lim = cv.mask[i]
            row += [f"{abs(z):.6g}", f"{math.degrees(np.angle(z)):.4f}",
                    "" if not math.isfinite(lim) else f"{lim:.6g}"]
        out.write(",".join(row) + "\n")
    return out.getvalue()


def _line(text) -> str:
    """*text* on one line: a rail, probe or case name comes from the project
    file, and a line break in it would start a new line of the export."""
    return "".join(c if c.isprintable() else " " for c in str(text))


def _q(s: str) -> str:
    s = excel_text(_line(s))
    return '"' + s.replace('"', '""') + '"' if ("," in s or '"' in s) else s


def touchstone_z(result) -> tuple[str, str]:
    """The probes' loaded impedance matrix as a Touchstone v1 file of
    Z parameters (``# Hz Z RI R 1``, so values are in ohms). Returns
    ``(text, suggested extension)``."""
    probes = result.curves
    n = len(probes)
    if result.transfer is not None and result.transfer.shape[1] == n:
        zmat = result.transfer.copy()
        # The curves include the probe-side via and package; keep the
        # diagonal consistent with what is plotted.
        for k, cv in enumerate(probes):
            zmat[:, k, k] = cv.z
    else:
        zmat = np.zeros((result.freqs_hz.size, n, n), dtype=np.complex128)
        for k, cv in enumerate(probes):
            zmat[:, k, k] = cv.z
    lines = ["! FYPA PDN impedance - rail " + _line(result.rail),
             "! level: " + result.level + ", case: " + _line(result.case_name)]
    # The ``! Port[n] = name`` form is the one other tools read port names
    # from (Keysight, Ansys, scikit-rf); FYSA maps ports to parts with it.
    for k, cv in enumerate(probes):
        lines.append(f"! Port[{k + 1}] = {_line(cv.probe.name or cv.probe.label)}")
    lines.append("# Hz Z RI R 1")
    for i, f in enumerate(result.freqs_hz):
        vals = []
        for r in range(n):
            for c in range(n):
                z = zmat[i, r, c]
                vals.append(f"{z.real:.9e} {z.imag:.9e}")
        # Touchstone v1: at most four pairs per line after the frequency
        # for n > 2; 1- and 2-ports go on one line.
        if n <= 2:
            lines.append(f"{f:.9e} " + " ".join(vals))
        else:
            for row in range(n):
                chunk = vals[row * n:(row + 1) * n]
                for j in range(0, n, 4):
                    head = f"{f:.9e} " if (row == 0 and j == 0) else "  "
                    lines.append(head + " ".join(chunk[j:j + 4]))
    return "\n".join(lines) + "\n", f".s{n}p"


def port_map(result) -> dict:
    """What each Touchstone port of :func:`touchstone_z` is: the probe's
    name, the part it sits on and its pins, so another tool (FYSA's
    supply-noise path) can map ports to parts."""
    ports = []
    for k, cv in enumerate(result.curves):
        p = cv.probe
        ports.append({
            "port": k + 1,
            "name": p.name or p.label or f"port{k + 1}",
            "designator": p.label,
            "kind": p.kind,
            "terminal": p.terminal,
            "pins": list(p.pins),
            "x_mm": p.x_mm,
            "y_mm": p.y_mm,
            "package_l_h": p.package_l_h,
            "package_c_f": p.package_c_f,
        })
    return {"rail": result.rail, "level": result.level,
            "case": result.case_name, "parameter": "Z", "unit": "ohm",
            "ports": ports}


def ports_json_path(touchstone_path) -> Path:
    """``rail.s4p`` -> ``rail.ports.json``, beside it."""
    return Path(touchstone_path).with_suffix(".ports.json")


def write_touchstone_z(result, path) -> tuple[Path, Path]:
    """Write :func:`touchstone_z` and :func:`port_map` beside it. The
    extension is set to the port count (``.sNp``), which Touchstone v1
    readers rely on. Returns the two paths written."""
    import json

    text, ext = touchstone_z(result)
    path = Path(path)
    if path.suffix.lower() != ext:
        path = path.with_suffix(ext)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text(path, text)
    ports = ports_json_path(path)
    write_text(ports, json.dumps(port_map(result), indent=2) + "\n")
    return path, ports


def bom_change(case, caps_by_designator: dict, groups: dict | None = None,
               virtual: list | None = None) -> str:
    """Plain-text change list for a case: parts to leave off, groups that
    swap model, virtual capacitors to add."""
    lines = [f"BOM change list - case {case.name!r}", ""]
    off = sorted(case.disabled)
    if case.preset:
        lines.append(f"Preset: {case.preset}")
    if off:
        lines.append(f"Do not fit ({len(off)}):")
        for d in off:
            c = caps_by_designator.get(d)
            extra = ""
            if c is not None and c.capacitance_f:
                extra = f"  {c.capacitance_f * 1e6:.3g} µF {c.package or ''}"
            lines.append(f"  {d}{extra}")
        lines.append("")
    if case.group_active and groups:
        lines.append("Change model:")
        for key, idx in sorted(case.group_active.items()):
            g = groups.get(key)
            if g is None or not (0 <= idx < len(g.models)):
                continue
            members = sorted(d for d, c in caps_by_designator.items()
                             if c.group_key == key)
            lines.append(f"  {', '.join(members) or key}: "
                         f"{g.models[idx].name}")
        lines.append("")
    if case.virtual and virtual:
        add = [v for v in virtual if v.id in set(case.virtual)]
        if add:
            lines.append("Add:")
            for v in add:
                lines.append(f"  {v.count}× {v.capacitance_f * 1e6:.3g} µF "
                             f"{v.package} at ({v.x_mm:.2f}, {v.y_mm:.2f}) mm"
                             f" - {v.name}")
            lines.append("")
    if len(lines) <= 2:
        lines.append("No changes from the layout.")
    return "\n".join(map(_line, lines)) + "\n"

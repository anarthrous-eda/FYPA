"""CSV, Touchstone and BOM-change output for AC results."""

from __future__ import annotations

import io
import math
from pathlib import Path

import numpy as np

from fypa.acpdn.ports import Port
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


def bank_currents_csv(result, excite: int = 0) -> str:
    """Phasors, in amperes delivered towards a 1 A sinusoidal withdrawal."""
    banks = result.bank_currents(excite)
    out = io.StringIO()
    p = result.curves[excite].probe
    source = _line(f"port {excite+1} {p.name or p.label} ({p.reference_plane})")
    header = ["frequency_hz", "1 A withdrawal at"]
    for name in banks:
        header.extend([f"{name} real A", f"{name} imaginary A",
                       f"{name} magnitude A", f"{name} phase deg"])
    out.write(",".join(map(_q, header)) + "\n")
    for i, f in enumerate(result.freqs_hz):
        row = [f"{f:.12g}", _q(source)]
        for values in banks.values():
            a = values[i]
            row.extend(f"{x:.12g}" for x in (a.real, a.imag, abs(a), np.angle(a, deg=True)))
        out.write(",".join(row) + "\n")
    return out.getvalue()


def _names(result):
    """A stable unique label shared by Touchstone comments and the sidecar."""
    used = set()
    for k, cv in enumerate(result.curves, 1):
        stem = _line(cv.probe.name or cv.probe.label).strip() or f"port{k}"
        name = stem
        suffix = 1
        while name.casefold() in used:
            suffix += 1
            name = f"{stem} ({suffix})"
        used.add(name.casefold())
        yield name


def touchstone_z(result, *, reference_plane="selected", board_only=False) -> tuple[str, str]:
    """Touchstone v1 Z matrix, in ohms. Never splice in individual curves."""
    n = len(result.curves)
    if hasattr(result, "matrix"):
        zmat = result.matrix(reference_plane, board_only)
    elif n == 1 and reference_plane == "selected" and not board_only:
        zmat = result.curves[0].z[:, None, None]
    else:
        raise ValueError("A solved multiport matrix is required")
    if not n or zmat.shape != (result.freqs_hz.size, n, n) or not np.isfinite(zmat).all():
        raise ValueError("No finite impedance matrix to export. Check the rail and references.")
    model = "board_only" if board_only else "joint"
    lines = ["! FYPA PDN impedance - rail " + _line(result.rail),
             "! level: " + result.level + ", case: " + _line(result.case_name),
             f"! FYPA model v2: {model}, reference: {reference_plane}"]
    # The ``! Port[n] = name`` form is the one other tools read port names
    # from (Keysight, Ansys, scikit-rf); FYSA maps ports to parts with it.
    for k, name in enumerate(_names(result), 1):
        lines.append(f"! Port[{k}] = {name}")
    lines.append("# Hz Z RI R 1")
    for i, f in enumerate(result.freqs_hz):
        vals = []
        for r in range(n):
            for c in range(n):
                z = zmat[i, c, r] if n == 2 else zmat[i, r, c]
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


def port_map(result, *, reference_plane="selected", board_only=False) -> dict:
    """What each Touchstone port of :func:`touchstone_z` is: the probe's
    name, the part it sits on and its pins, so another tool (FYSA's
    supply-noise path) can map ports to parts."""
    if board_only and reference_plane not in ("plane", "pad"):
        raise ValueError("Board-only export requires the plane or pad reference")
    ports = []
    models = getattr(result, "port_models", None)
    for k, (cv, name) in enumerate(zip(result.curves, _names(result))):
        p = cv.probe
        model = models[k] if models else Port(0., p.package_r_ohm, p.package_l_h,
                                              p.package_c_f, p.reference_plane)
        ref = model.reference_plane if reference_plane == "selected" else reference_plane
        included = model.included(ref, board_only)
        ports.append({
            "port": k + 1,
            "name": name,
            "reference_plane": ref,
            "included_elements": included,
            "designator": p.label,
            "kind": p.kind,
            "terminal": p.terminal,
            "pins": list(p.pins),
            "x_mm": p.x_mm,
            "y_mm": p.y_mm,
            **{key: getattr(model, key) if key in included else 0.0 for key in
               ("via_l_h", "package_r_ohm", "package_l_h", "package_c_f")},
        })
    return {"rail": result.rail, "level": result.level, "model_version": 2,
            "model": "board_only" if board_only else "joint",
            "reference_plane": reference_plane,
            "case": result.case_name, "parameter": "Z", "unit": "ohm",
            "ports": ports}


def ports_json_path(touchstone_path) -> Path:
    """``rail.s4p`` -> ``rail.ports.json``, beside it."""
    return Path(touchstone_path).with_suffix(".ports.json")


def write_touchstone_z(result, path, *, reference_plane="selected",
                       board_only=False) -> tuple[Path, Path]:
    """Write :func:`touchstone_z` and :func:`port_map` beside it. The
    extension is set to the port count (``.sNp``), which Touchstone v1
    readers rely on. Returns the two paths written."""
    import json

    text, ext = touchstone_z(result, reference_plane=reference_plane, board_only=board_only)
    info = port_map(result, reference_plane=reference_plane, board_only=board_only)
    path = Path(path)
    if path.suffix.lower() != ext:
        path = path.with_suffix(ext)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text(path, text)
    ports = ports_json_path(path)
    write_text(ports, json.dumps(info, indent=2) + "\n")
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

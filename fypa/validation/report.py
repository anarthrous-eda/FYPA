"""Run the validation cases and print them as Markdown tables.

Each case is solved at the default mesh and at a fine one, and the two are
laid side by side: one row per quantity, with FYPA's figure, the reference
and the error at each mesh, and the pass mark the test suite holds it to.
A suite whose fine mesh is ``None`` (the one-check-per-feature coverage
cases, which test circuits rather than meshes) runs at the default mesh
only and prints one figure per row.
"""
from __future__ import annotations

from collections.abc import Callable, Iterable

from . import coverage, current_density, shapes, via_current
from .core import FINE_DENSITY_MESH_MM, FINE_MESH_MM, Check, mesh_label

# (module, fine mesh size or None) in the order the tables are printed.
SUITES = (
    (current_density, FINE_DENSITY_MESH_MM),
    (via_current, FINE_MESH_MM),
    (shapes, FINE_MESH_MM),
    (coverage, None),
)

# Below this a relative pass mark is shown in parts per million: a circuit
# identity's 1e-6 would otherwise print as 0.0 %.
_PPM_BELOW = 1e-4


def _strip_tag(case: str, mesh_size: float | None) -> str:
    tag = ", " + mesh_label(mesh_size)
    return case[:-len(tag)] if case.endswith(tag) else case


def _num(value: float, unit: str) -> str:
    text = f"{value:.4f}" if abs(value) < 1000 else f"{value:.1f}"
    return f"{text} {unit}".strip()


def _ppm(row: Check) -> bool:
    return (row.asserted and not row.absolute and row.exact != 0.0
            and row.tol < _PPM_BELOW)


def _err(row: Check) -> str:
    if row.absolute or row.exact == 0.0:
        return f"{row.error:+.3f} {row.unit}".strip()
    if _ppm(row):
        return f"{row.error * 1e6:+.3f} ppm"
    return f"{row.error:+.2%}"


def _mark(row: Check) -> str:
    if not row.asserted:
        return "none"
    if row.absolute:
        return f"{row.tol:g} {row.unit}".strip()
    if _ppm(row):
        return f"{row.tol * 1e6:g} ppm"
    return f"{row.tol:.1%}"


def run(fn: Callable[[float | None], list[Check]], fine: float | None
        ) -> list[tuple[str, str, Check | None, Check | None]]:
    """One case at both meshes, as ``(group, label, default, fine)`` rows in
    the case's own order. A quantity a case gives at one mesh only has
    ``None`` for the other. With ``fine`` ``None`` the case runs once, at
    the default mesh."""
    out: dict[tuple[str, str], list[Check | None]] = {}
    meshes = (None,) if fine is None else (None, fine)
    for slot, mesh_size in enumerate(meshes):
        for row in fn(mesh_size):
            key = (row.group, _strip_tag(row.case, mesh_size))
            out.setdefault(key, [None, None])[slot] = row
    return [(g, label, pair[0], pair[1]) for (g, label), pair in out.items()]


def collect(suites: Iterable = SUITES) -> dict[str, list]:
    """Every case of every suite, grouped by table."""
    groups: dict[str, list] = {}
    for module, fine in suites:
        for fn in module.CASES:
            for group, label, coarse, fine_row in run(fn, fine):
                groups.setdefault(group, []).append((label, coarse, fine_row, fine))
    return groups


def not_run(suites: Iterable = SUITES) -> list[str]:
    """What each suite could not run here, with the reason."""
    return [line for module, _fine in suites
            for line in getattr(module, "not_run", list)()]


def markdown(groups: dict[str, list]) -> str:
    """The tables. A reference is given beside each mesh's figure because a
    value sampled at a mesh point is compared at that point, which moves
    with the mesh."""
    lines: list[str] = []
    for group, rows in groups.items():
        fine = rows[0][3]
        if fine is None:
            lines += ["", f"### {group}", "",
                      "| Case | FYPA | Reference | Error | Pass mark |",
                      "|---|---|---|---|---|"]
            for label, row, _fine_row, _fine in rows:
                lines.append("| " + " | ".join([
                    label, _num(row.got, row.unit), _num(row.exact, row.unit),
                    _err(row), _mark(row)]) + " |")
            continue
        lines += ["", f"### {group}", "",
                  f"| Case | Default mesh | Reference | Error | "
                  f"{fine:g} mm mesh | Reference | Error | "
                  f"Pass mark (default / fine) |",
                  "|---|---|---|---|---|---|---|---|"]
        for label, coarse, fine_row, _fine in rows:
            cells = [label]
            for row in (coarse, fine_row):
                cells += ([_num(row.got, row.unit), _num(row.exact, row.unit),
                           _err(row)] if row else ["-", "-", "-"])
            cells.append(" / ".join(_mark(r) if r else "-"
                                    for r in (coarse, fine_row)))
            lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def failures(groups: dict[str, list]) -> list[str]:
    return [row.describe() for rows in groups.values()
            for _label, coarse, fine_row, _fine in rows
            for row in (coarse, fine_row) if row is not None and not row.passed]

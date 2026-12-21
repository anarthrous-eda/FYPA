"""One via in true 3D against FYPA's model of it.

FYPA treats each copper layer as a sheet and a via as a lumped resistor
between layer centres, landing on the sheet as an equipotential circle of
the drill radius. This study solves the same via as a solid of revolution:
two copper planes with real thickness joined by a plated barrel, current in
at the rim of one plane and out at the rim of the other. The difference is
what the sheet-and-barrel model gives up.

The solver here is a finite-volume solve of ``div(sigma grad V) = 0`` on a
graded (r, z) grid, written for this study and sharing no code with FYPA.
It is checked against two closed forms before it is used (radial flow in a
disc, axial flow in a tube: :func:`disc_radial`, :func:`tube_axial`); see
``tests/test_study_via_3d.py``.

It is not a recognised field solver itself. FEMM's axisymmetric
current-flow solver has been run on the same vias
(``studies/femm_cases.py``) and the two agree within 0.42 %; see
``tests/test_study_femm.py``.

    uv run python studies/via_3d_axisymmetric.py
"""
from __future__ import annotations

import math
import sys

import numpy as np
import scipy.sparse
import scipy.sparse.linalg

SIGMA_S_PER_MM = 5.95e4


def _graded(a: float, b: float, first: float, ratio: float = 1.12,
            biggest: float = math.inf) -> np.ndarray:
    """Cell edges from ``a`` to ``b``: the first cell ``first`` wide, each
    next one ``ratio`` times wider up to ``biggest``."""
    edges = [a]
    step = first
    while edges[-1] + step < b - 0.25 * step:
        edges.append(edges[-1] + step)
        step = min(step * ratio, biggest)
    edges.append(b)
    return np.asarray(edges)


def _uniform(a: float, b: float, n: int) -> np.ndarray:
    return np.linspace(a, b, n + 1)


def _assemble(r_edges: np.ndarray, z_edges: np.ndarray, copper):
    """Finite-volume conductances between the copper cells of an (r, z)
    grid. Returns ``(mask, index, rows, cols, vals, diag)``."""
    rc = 0.5 * (r_edges[1:] + r_edges[:-1])
    zc = 0.5 * (z_edges[1:] + z_edges[:-1])
    dr = np.diff(r_edges)
    dz = np.diff(z_edges)
    rr, zz = np.meshgrid(rc, zc, indexing="ij")
    mask = copper(rr, zz)
    n = int(mask.sum())
    index = -np.ones(mask.shape, dtype=np.int64)
    index[mask] = np.arange(n)
    rows: list[np.ndarray] = []
    cols: list[np.ndarray] = []
    vals: list[np.ndarray] = []
    diag = np.zeros(n)
    ring = math.pi * (r_edges[1:] ** 2 - r_edges[:-1] ** 2)

    def couple(both, g, a, b):
        gg = np.broadcast_to(g, both.shape)[both]
        rows.extend([a, b])
        cols.extend([b, a])
        vals.extend([-gg, -gg])
        np.add.at(diag, a, gg)
        np.add.at(diag, b, gg)

    # Radial faces between (i, j) and (i + 1, j): area 2 pi r dz.
    both = mask[:-1, :] & mask[1:, :]
    couple(both,
           SIGMA_S_PER_MM * 2 * math.pi * r_edges[1:-1, None] * dz[None, :]
           / (0.5 * (dr[:-1, None] + dr[1:, None])),
           index[:-1, :][both], index[1:, :][both])
    # Axial faces between (i, j) and (i, j + 1): area pi (ro^2 - ri^2).
    both = mask[:, :-1] & mask[:, 1:]
    couple(both,
           SIGMA_S_PER_MM * ring[:, None]
           / (0.5 * (dz[None, :-1] + dz[None, 1:])),
           index[:, :-1][both], index[:, 1:][both])
    return mask, index, rows, cols, vals, diag


def _resistance(rows, cols, vals, diag, high_cells, high_g, low_cells,
                low_g) -> float:
    """Hold ``high_cells`` at 1 V and ``low_cells`` at 0 V through the
    half-cell conductances given, solve, and return volts per amp."""
    n = diag.size
    diag = diag.copy()
    rhs = np.zeros(n)
    np.add.at(diag, high_cells, high_g)
    np.add.at(rhs, high_cells, high_g)
    np.add.at(diag, low_cells, low_g)
    matrix = scipy.sparse.csc_matrix(
        (np.concatenate(vals + [diag]),
         (np.concatenate(rows + [np.arange(n)]),
          np.concatenate(cols + [np.arange(n)]))), shape=(n, n))
    v = scipy.sparse.linalg.spsolve(matrix, rhs)
    return 1.0 / float(np.sum(high_g * (1.0 - v[high_cells])))


def disc_radial(t_cu: float, r_in: float, r_out: float, n_z: int = 6) -> float:
    """Check case: radial flow in a disc. Exact: ln(r_out/r_in)/(2 pi sigma t)."""
    r_edges = _graded(r_in, r_out, 0.003, 1.1, 0.05)
    z_edges = _uniform(0.0, t_cu, n_z)
    mask, index, rows, cols, vals, diag = _assemble(
        r_edges, z_edges, lambda r, z: np.ones_like(r, dtype=bool))
    dr, dz = np.diff(r_edges), np.diff(z_edges)
    last = mask.shape[0] - 1
    g_out = SIGMA_S_PER_MM * 2 * math.pi * r_edges[-1] * dz / (0.5 * dr[last])
    g_in = SIGMA_S_PER_MM * 2 * math.pi * r_edges[0] * dz / (0.5 * dr[0])
    return _resistance(rows, cols, vals, diag, index[last, :], g_out,
                       index[0, :], g_in)


def tube_axial(r_in: float, r_out: float, length: float) -> float:
    """Check case: axial flow in a tube. Exact: L / (sigma pi (ro^2 - ri^2))."""
    r_edges = _uniform(r_in, r_out, 8)
    z_edges = _uniform(0.0, length, 200)
    mask, index, rows, cols, vals, diag = _assemble(
        r_edges, z_edges, lambda r, z: np.ones_like(r, dtype=bool))
    dz = np.diff(z_edges)
    ring = math.pi * (r_edges[1:] ** 2 - r_edges[:-1] ** 2)
    last = mask.shape[1] - 1
    return _resistance(rows, cols, vals, diag, index[:, last],
                       SIGMA_S_PER_MM * ring / (0.5 * dz[last]), index[:, 0],
                       SIGMA_S_PER_MM * ring / (0.5 * dz[0]))


def via_3d(t_cu: float, drill: float, plating: float, dielectric: float,
           r_out: float = 5.0, fineness: float = 1.0) -> float:
    """Resistance, rim of one plane to rim of the other, of two planes
    ``t_cu`` thick joined by a plated via: a hollow barrel of wall
    ``plating`` inside the drilled hole, the planes meeting its outside."""
    r_d = drill / 2
    r_in = r_d - plating
    z1, z2, z3 = t_cu, t_cu + dielectric, 2 * t_cu + dielectric
    n_wall = max(6, int(round(8 * fineness)))
    n_cu = max(8, int(round(10 * fineness)))
    r_edges = np.concatenate([
        _uniform(r_in, r_d, n_wall)[:-1],
        _graded(r_d, r_out, plating / n_wall, 1.1, 0.05 / fineness)])
    mid = _graded(z1, 0.5 * (z1 + z2), t_cu / n_cu, 1.15, 0.02 / fineness)
    z_edges = np.concatenate([
        _uniform(0.0, z1, n_cu)[:-1], mid[:-1],
        (z1 + z2 - mid[::-1])[:-1], _uniform(z2, z3, n_cu)])

    def copper(r, z):
        return (r < r_d) | (z < z1) | (z > z2)

    mask, index, rows, cols, vals, diag = _assemble(r_edges, z_edges, copper)
    zc = 0.5 * (z_edges[1:] + z_edges[:-1])
    dr, dz = np.diff(r_edges), np.diff(z_edges)
    last = mask.shape[0] - 1
    g_rim = SIGMA_S_PER_MM * 2 * math.pi * r_edges[-1] * dz / (0.5 * dr[last])
    top = mask[last, :] & (zc < z1)
    bottom = mask[last, :] & (zc > z2)
    return _resistance(rows, cols, vals, diag, index[last, :][top],
                       g_rim[top], index[last, :][bottom], g_rim[bottom])


def via_model(t_cu: float, drill: float, plating: float, dielectric: float,
              r_out: float = 5.0) -> tuple[float, float, float]:
    """FYPA's model of the same via: (total, barrel, spreading) in ohms.
    Barrel between layer centres; each plane a sheet with the drill circle
    as an equipotential."""
    hop = t_cu + dielectric
    barrel = hop / (SIGMA_S_PER_MM * math.pi * (drill * plating - plating ** 2))
    spreading = 2 * math.log(r_out / (drill / 2)) / (
        2 * math.pi * SIGMA_S_PER_MM * t_cu)
    return barrel + spreading, barrel, spreading


CASES = [
    # copper (mm), drill, plating, dielectric
    (0.0175, 0.3, 0.025, 1.5),
    (0.035, 0.3, 0.025, 1.5),
    (0.070, 0.3, 0.025, 1.5),
    (0.105, 0.3, 0.025, 1.5),
    (0.140, 0.3, 0.025, 1.5),
    (0.035, 0.2, 0.025, 1.5),
    (0.035, 0.5, 0.025, 1.5),
    (0.035, 0.3, 0.018, 1.5),
    (0.035, 0.3, 0.025, 0.2),
    (0.070, 0.3, 0.025, 0.2),
    (0.035, 0.1, 0.012, 0.1),
]


def main() -> None:
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        reconfigure(encoding="utf-8")
    print("| Copper | Drill | Plating | Dielectric | 3D solve | FYPA's model "
          "| Difference | Barrel share of the model |")
    print("|---|---|---|---|---|---|---|---|")
    for t_cu, drill, plating, dielectric in CASES:
        r3d = via_3d(t_cu, drill, plating, dielectric)
        model, barrel, _spread = via_model(t_cu, drill, plating, dielectric)
        print(f"| {t_cu * 1e3:g} µm | {drill:g} mm | {plating * 1e3:g} µm | "
              f"{dielectric:g} mm | {r3d * 1e3:.4f} mΩ | {model * 1e3:.4f} mΩ "
              f"| {(model - r3d) / r3d:+.2%} | {barrel / model:.0%} |")


if __name__ == "__main__":
    main()

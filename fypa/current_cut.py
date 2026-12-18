"""Current through a line cut across solved copper (the board's Shift+Ctrl cut).

The current crossing a straight segment is summed over the FEM mesh edges
the segment cuts. Each edge ``(i, k)`` carries ``K_ik (V_i - V_k)``, where
``K_ik`` is the solver's own edge conductance: each triangle sharing the edge
adds its sheet conductance times the half-cotangent of its apex opposite the
edge (:func:`pdnsolver.solver._half_cotangent`, the cotangent stiffness the
solve assembled). Because these are the solve's own conductances, current is
conserved exactly: a cut that severs a branch reads the current the copper
beyond it delivers to its loads and vias, to the solver's tolerance, however
coarse the mesh there.

Each mesh vertex is on one side of the cut's infinite line (a vertex exactly
on it counts as the right side), and an edge counts when its ends are on
opposite sides and it meets the line within the segment. The result is
signed: positive is current flowing to the right of the line, walking from
its first point to its second.

A cut only severs a piece of copper when both ends of the segment are off it.
An end on the copper lets current pass around that end, so the figure is then
the current through the segment only, not through the branch - the caller
checks that and says so.
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class CutResult:
    """Current through a cut on one layer of one net."""

    current_a: float     # signed: + flows to the right of a -> b
    edges: int           # mesh edges the segment crosses (0: no copper cut)


def cut_current(
    xys: np.ndarray,
    tris: np.ndarray,
    potentials: np.ndarray,
    tri_conductance: float | np.ndarray,
    a: tuple[float, float],
    b: tuple[float, float],
    keep: np.ndarray | None = None,
) -> CutResult:
    """Current through segment ``a`` -> ``b`` on one solved mesh.

    ``xys`` ``(N, 2)`` vertex coordinates (mm), ``tris`` ``(M, 3)`` vertex
    indices, ``potentials`` ``(N,)`` volts, ``tri_conductance`` the sheet
    conductance (S), one for the layer or one per triangle. ``keep`` is an
    optional ``(M,)`` boolean mask of the triangles to count (hidden copper
    left out)."""
    from pdnsolver.solver import _half_cotangent

    ax, ay = float(a[0]), float(a[1])
    dx, dy = float(b[0]) - ax, float(b[1]) - ay
    length2 = dx * dx + dy * dy
    tris = np.asarray(tris)
    if length2 <= 0.0 or tris.size == 0:
        return CutResult(0.0, 0)
    xys = np.asarray(xys, dtype=np.float64)
    pot = np.asarray(potentials, dtype=np.float64)
    cond = np.broadcast_to(np.asarray(tri_conductance, dtype=np.float64),
                           (tris.shape[0],))

    # Only triangles whose bounding box meets the segment's can hold an
    # edge that crosses it.
    tx = xys[tris, 0]
    ty = xys[tris, 1]
    near = ((tx.max(axis=1) >= min(ax, ax + dx))
            & (tx.min(axis=1) <= max(ax, ax + dx))
            & (ty.max(axis=1) >= min(ay, ay + dy))
            & (ty.min(axis=1) <= max(ay, ay + dy)))
    if keep is not None:
        near &= np.asarray(keep, dtype=bool)
    if not near.any():
        return CutResult(0.0, 0)
    t = tris[near].astype(np.int64)
    g = cond[near]
    p0, p1, p2 = xys[t[:, 0]], xys[t[:, 1]], xys[t[:, 2]]
    # Same weights, same order, as pdnsolver.solver.laplace_operator.
    w12 = _half_cotangent(p1 - p0, p2 - p0) * g   # edge (1, 2), apex 0
    w20 = _half_cotangent(p2 - p1, p0 - p1) * g   # edge (2, 0), apex 1
    w01 = _half_cotangent(p0 - p2, p1 - p2) * g   # edge (0, 1), apex 2
    ei = np.concatenate([t[:, 1], t[:, 2], t[:, 0]])
    ek = np.concatenate([t[:, 2], t[:, 0], t[:, 1]])
    w = np.concatenate([w12, w20, w01])

    # Signed side of each end: > 0 left of a -> b, <= 0 right.
    def side(idx: np.ndarray) -> np.ndarray:
        return dx * (xys[idx, 1] - ay) - dy * (xys[idx, 0] - ax)

    si, sk = side(ei), side(ek)
    left_i = si > 0.0
    crosses = left_i != (sk > 0.0)
    if not crosses.any():
        return CutResult(0.0, 0)
    ei, ek, w, si, sk, left_i = (
        ei[crosses], ek[crosses], w[crosses], si[crosses], sk[crosses],
        left_i[crosses])
    # Where the edge meets the line, as a fraction along a -> b.
    frac = si / (si - sk)
    px = xys[ei, 0] + (xys[ek, 0] - xys[ei, 0]) * frac
    py = xys[ei, 1] + (xys[ek, 1] - xys[ei, 1]) * frac
    along = ((px - ax) * dx + (py - ay) * dy) / length2
    on_seg = (along >= 0.0) & (along <= 1.0)
    if not on_seg.any():
        return CutResult(0.0, 0)
    ei, ek, w, left_i = ei[on_seg], ek[on_seg], w[on_seg], left_i[on_seg]
    # Left -> right is positive: w (V_left - V_right).
    dv = np.where(left_i, pot[ei] - pot[ek], pot[ek] - pot[ei])
    # An interior edge appears once per triangle sharing it; each copy
    # carries that triangle's half of the weight, so the sum is K_ik.
    n_edges = int(np.unique(np.sort(np.stack([ei, ek], axis=1), axis=1),
                            axis=0).shape[0])
    return CutResult(float(np.sum(w * dv)), n_edges)


def format_signed_current(amps: float) -> str:
    """``+1.234 A`` / ``-56.7 mA`` - four significant figures, signed."""
    sign = "-" if amps < 0 else "+"
    mag = abs(amps)
    # Pick the unit after rounding, so 0.99999 A reads "1 A", not "1000 mA".
    for scale, unit in ((1e6, "µA"), (1e3, "mA")):
        text = f"{mag * scale:.4g}"
        if mag > 0.0 and float(text) < 1000.0:
            return f"{sign}{text} {unit}"
    return f"{sign}{mag:.4g} A"

"""Inductance of small groups of vias and surface runs from their positions.

Everything here is Neumann's integral for the field of straight currents,
with the reference plane replaced by its image. Nothing is fitted. Sources:

* Straight tubes and filaments, self and mutual: E. B. Rosa, "The self and
  mutual inductances of linear conductors", Bulletin of the Bureau of
  Standards 4 (1908); F. W. Grover, "Inductance Calculations" (1946).
* A flat strip over a plane, per unit length: E. Hammerstad and O. Jensen,
  "Accurate models for microstrip computer-aided design", IEEE MTT-S 1980,
  eq. 1. Used in air, because a dielectric does not change inductance.
* An isolated thin strip acts as a round wire of a quarter of its width.

Currents are on the copper's surface, so this is the high-frequency value.
Vias of one net are in parallel: the current shares itself between them so
that the stored energy, and with it the inductance, is least. That is what
makes the mutual inductance of every pair count, with its proper sign.

Two settings for a barrel:

* **Between two planes** (:func:`via_group_loop_h`): the planes confine the
  field, so the inductance is that of a long line, times the length.
* **From a surface with no plane above it** (:func:`mount_loop_h`): the
  barrels and the run along the surface close one finite loop over the plane.
  The long-line value would count field that is not there. It gives each via
  one straight run; :mod:`fypa.caploop.sheet` lets the current spread, and
  this serves where that cannot.

All lengths in mm, all results in henries.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np

from fypa.caploop.constants import MU0_H_PER_MM

log = logging.getLogger(__name__)

XY = tuple[float, float]
# x, y, barrel radius
Barrel = tuple[float, float, float]

_K = MU0_H_PER_MM / (2.0 * math.pi)
# Copper narrower than this is a drawing error, not a conductor.
MIN_WIDTH_MM = 0.05
# Opposed barrels closer than this times touching are taken as this far
# apart: they cannot overlap on a real board.
MIN_OPPOSED_RATIO = 1.02
# Larger groups are split and the parts put in parallel, which bounds the
# matrix and leaves out the coupling from one part to the next. A part takes
# at most half this many barrels of each net.
MAX_GROUP = 1000
MAX_BRANCHES = 200  # vias to one pad, worked out one by one
_GAUSS_X, _GAUSS_W = np.polynomial.legendre.leggauss(24)


def microstrip_h_per_mm(w_mm: float, h_mm: float) -> float:
    """Inductance per mm of a flat strip ``w`` wide, ``h`` over a plane."""
    if h_mm <= 0.0:
        return 0.0
    u = max(w_mm, MIN_WIDTH_MM) / h_mm
    f = 6.0 + (2.0 * math.pi - 6.0) * math.exp(-(30.666 / u) ** 0.7528)
    return _K * math.log(f / u + math.sqrt(1.0 + 4.0 / (u * u)))


def _opposed_distance(d: np.ndarray, ra: np.ndarray, rb: np.ndarray
                      ) -> np.ndarray:
    """Distance between the two filaments that stand for barrels carrying
    opposite currents ``d`` apart. The currents draw together, so it is less
    than ``d``; with it a single pair is exact (``acosh`` form)."""
    d = np.maximum(d, MIN_OPPOSED_RATIO * (ra + rb))
    x = (d * d - ra * ra - rb * rb) / (2.0 * ra * rb)
    return np.sqrt(ra * rb * np.exp(np.arccosh(x)))


def _distances(rail: Sequence[Barrel], ret: Sequence[Barrel]
               ) -> tuple[np.ndarray, np.ndarray]:
    """Working distance between every two barrels (own radius on the
    diagonal) and the sign of their mutual term, rail barrels first."""
    b = np.asarray([*rail, *ret], dtype=float)
    side = np.r_[np.ones(len(rail)), -np.ones(len(ret))]
    d = np.hypot(b[:, None, 0] - b[None, :, 0], b[:, None, 1] - b[None, :, 1])
    ra, rb = b[:, None, 2], b[None, :, 2]
    sign = side[:, None] * side[None, :]
    # Two barrels drawn on the same spot are one barrel.
    same = np.maximum(d, np.sqrt(ra * rb))
    return np.where(sign > 0, same, _opposed_distance(d, ra, rb)), sign


def _solve(m: np.ndarray, rhs: np.ndarray) -> np.ndarray:
    """``m x = rhs``; least squares when barrels drawn twice make ``m``
    singular. NaN when neither works."""
    try:
        x = np.linalg.solve(m, rhs)
        if np.all(np.isfinite(x)) and np.abs(m @ x - rhs).max() < 1e-8:
            return x
        return np.linalg.lstsq(m, rhs, rcond=1e-10)[0]
    except np.linalg.LinAlgError:
        try:
            return np.linalg.lstsq(m, rhs, rcond=1e-10)[0]
        except np.linalg.LinAlgError:
            return np.full(len(rhs), np.nan)


def _in_parallel(values: list[float]) -> float:
    if not values or min(values) <= 0.0:
        return 0.0
    return 1.0 / sum(1.0 / v for v in values)


def _share(a: np.ndarray, b: np.ndarray, n_rail: int) -> np.ndarray:
    """Branch currents of least energy ``x'Ax + 2b'x`` with the rail's
    branches carrying 1 A in all, and the return's likewise."""
    n = a.shape[0]
    c = np.zeros((2, n))
    c[0, :n_rail] = 1.0
    c[1, n_rail:] = 1.0
    equal = c[0] / max(n_rail, 1) + c[1] / max(n - n_rail, 1)
    scale = float(np.abs(a).max()) or 1.0
    kkt = np.block([[a / scale, c.T], [c, np.zeros((2, 2))]])
    x = _solve(kkt, np.r_[-b / scale, 1.0, 1.0])[:n]
    if not np.all(np.isfinite(x)) or np.abs(c @ x - 1.0).max() > 1e-6:
        return equal

    def energy(v: np.ndarray) -> float:
        return float(v @ a @ v + 2.0 * b @ v)
    return x if energy(x) <= energy(equal) else equal


def via_group_loop_h(rail: Sequence[Barrel], ret: Sequence[Barrel],
                     h_mm: float) -> float:
    """Loop inductance of rail and return barrels running ``h`` between two
    planes: each net's barrels in parallel, all of them coupled."""
    rail = [v for v in rail if v[2] > 0.0]
    ret = [v for v in ret if v[2] > 0.0]
    if h_mm <= 0.0 or not rail or not ret:
        return 0.0
    parts = math.ceil((len(rail) + len(ret)) / MAX_GROUP)
    if parts > 1:
        parts = min(parts, len(rail), len(ret))
        return _in_parallel([
            via_group_loop_h(rail[k::parts][:MAX_GROUP // 2],
                             ret[k::parts][:MAX_GROUP // 2], h_mm)
            for k in range(parts)])
    d, sign = _distances(rail, ret)
    a = -sign * np.log(d)
    x = _share(a, np.zeros(len(d)), len(rail))
    return max(_K * h_mm * float(x @ a @ x), 0.0)


def via_group_local_return_h(vias: Sequence[Barrel], h_mm: float,
                             s_mm: float) -> float:
    """Barrels of one net in parallel, each with its return current spread
    round it at a distance ``s``. Barrels further apart than that do not
    couple."""
    vias = [v for v in vias if v[2] > 0.0]
    if h_mm <= 0.0 or not vias:
        return 0.0
    if len(vias) > MAX_GROUP:
        return _in_parallel([
            via_group_local_return_h(vias[k:k + MAX_GROUP], h_mm, s_mm)
            for k in range(0, len(vias), MAX_GROUP)])
    b = np.asarray(vias, dtype=float)
    d = np.hypot(b[:, None, 0] - b[None, :, 0], b[:, None, 1] - b[None, :, 1])
    d = np.maximum(d, np.sqrt(b[:, None, 2] * b[None, :, 2]))
    s = max(s_mm, 2.0 * MIN_OPPOSED_RATIO * float(b[:, 2].max()))
    m = np.maximum(np.log(s / d), 0.0)
    n = len(vias)
    y = _solve(m, np.ones(n))
    total = float(y.sum())
    if not math.isfinite(total) or total <= 0.0:
        return _K * h_mm * float(m.sum()) / (n * n)
    return _K * h_mm / total


# ------------------------------------------------- a loop over one plane

@dataclass(frozen=True, slots=True)
class Branch:
    """One via of a pad. The current leaves the part at the pad's inner
    edge, crosses the pad to ``entry`` and runs to the via at ``width``."""
    entry: XY
    via: Barrel
    width_mm: float


@dataclass(frozen=True, slots=True)
class MountLoop:
    total_h: float
    escape_rail_h: float
    escape_return_h: float
    # The barrels, with what the ends of the loop add or take away.
    via_h: float


def _tube(length: float, rho: np.ndarray) -> np.ndarray:
    """Rosa: parallel filaments ``length`` long, ``rho`` apart (or a tube of
    that radius), partial inductance."""
    return _K * length * (np.arcsinh(length / rho)
                          - np.sqrt(1.0 + (rho / length) ** 2) + rho / length)


def _runs_matrix(a: np.ndarray, b: np.ndarray, w: np.ndarray, depth: float
                 ) -> np.ndarray:
    """Partial inductance between flat runs ``a`` to ``b`` over the plane,
    images included.

    A run is a filament with the strip's own radius. Its image is put where
    a long run has exactly the microstrip inductance, which for a narrow
    strip is the mirror position, ``2 x depth`` away."""
    vec = b - a
    length = np.hypot(vec[:, 0], vec[:, 1])
    live = length > 1e-9
    out = np.zeros((len(a), len(a)))
    if not live.any():
        return out
    a, vec, length, w = a[live], vec[live], length[live], w[live]
    unit = vec / length[:, None]
    g = 0.25 * np.maximum(w, MIN_WIDTH_MM)
    per_mm = np.array([microstrip_h_per_mm(float(x), depth) for x in w])
    img = g * np.exp(per_mm / _K)
    t = 0.5 * (_GAUSS_X + 1.0)
    # Points on run i, seen from run j.
    pts = a[:, None, :] + t[None, :, None] * vec[:, None, :]
    rel = pts[:, :, None, :] - a[None, None, :, :]
    along = np.einsum("iqjk,jk->iqj", rel, unit)
    off2 = np.maximum(np.einsum("iqjk,iqjk->iqj", rel, rel) - along ** 2, 0.0)

    def potential(reg: np.ndarray) -> np.ndarray:
        rho = np.sqrt(off2 + (reg[:, None] * reg[None, :])[:, None, :])
        return np.arcsinh((length - along) / rho) + np.arcsinh(along / rho)
    inner = np.einsum("q,iqj->ij", 0.5 * _GAUSS_W,
                      potential(g) - potential(img))
    # 1/(4 pi) of Neumann's formula is half of _K.
    m = 0.5 * _K * (unit @ unit.T) * length[:, None] * inner
    out[np.ix_(live, live)] = 0.5 * (m + m.T)
    return out


def port_mean_radius_mm(at: Sequence[XY], radius_mm: float) -> float:
    """Radius of the single round port that a plane pair cannot tell from
    discs of ``radius`` at the points ``at`` tied into one: the edge of their
    union held at one voltage, with the logarithmic field of a line."""
    xy = np.unique(np.asarray(at, dtype=float).reshape(-1, 2), axis=0)
    # Many vias need few points each: they see each other as lines.
    n = max(8, min(32, MAX_GROUP // len(xy)))
    turn = 2.0 * math.pi * np.arange(n) / n
    edge = (xy[:, None, :] + radius_mm * np.stack(
        [np.cos(turn), np.sin(turn)], axis=1)).reshape(-1, 2)
    if len(xy) > 1:
        d = np.hypot(edge[:, None, 0] - xy[None, :, 0],
                     edge[:, None, 1] - xy[None, :, 1])
        edge = edge[d.min(axis=1) >= radius_mm * (1.0 - 1e-9)]
    d = np.hypot(edge[:, None, 0] - edge[None, :, 0],
                 edge[:, None, 1] - edge[None, :, 1])
    # A ring of n lines of radius R / n acts as a tube of radius R.
    d = np.maximum(d, radius_mm / n)
    x = _solve(np.block([[-np.log(d), np.ones((len(d), 1))],
                         [np.ones((1, len(d))), np.zeros((1, 1))]]),
               np.r_[np.zeros(len(d)), 1.0])
    # With 1 A in all, every line is at minus the last unknown.
    return math.exp(x[-1]) if math.isfinite(x[-1]) else radius_mm


def _shortest(side: Sequence[Branch], at: XY) -> Sequence[Branch]:
    """The branches of one side that carry nearly all its current, when it has
    more than any real mounting: the matrices below grow with their square."""
    if len(side) <= MAX_BRANCHES:
        return side
    log.warning("A capacitor pad has %d vias; its mounting is worked out with "
                "the nearest %d", len(side), MAX_BRANCHES)
    return sorted(side, key=lambda b: math.dist(at, b.entry)
                  + math.dist(b.entry, b.via[:2]))[:MAX_BRANCHES]


def mount_loop_h(rail: Sequence[Branch], ret: Sequence[Branch],
                 body: tuple[XY, XY], body_width_mm: float,
                 depth_mm: float, h_cav_mm: float = 0.0,
                 port_radius_mm: float = 0.0,
                 rail_crosses: bool = False) -> MountLoop:
    """Loop of a two-pad part over a plane pair, less the part itself.

    ``body`` is where the part's current meets each pad, rail then return.
    The loop is worked out with a flat strip standing for the part between
    them, and that strip's own microstrip inductance is taken off again: the
    part's ESL is counted elsewhere.

    Inside the plane pair, ``h_cav`` high, there is one net's barrels only:
    the other net's stop on the plane they reach first. ``rail_crosses`` says
    which. The field round them out to the far device is the plane solve's,
    which starts at the edge of its port: discs of ``port_radius`` at every
    via of the part. What is added here is what that leaves out, the field
    between the barrels and a port of that size."""
    rail, ret = _shortest(rail, body[0]), _shortest(ret, body[1])
    branches = [*rail, *ret]
    n, n_rail = len(branches), len(rail)
    depth = max(depth_mm, 0.0)
    if not rail or not ret or any(b.via[2] <= 0.0 for b in branches) \
            or depth + h_cav_mm <= 0.0:
        return MountLoop(0.0, 0.0, 0.0, 0.0)
    d, sign = _distances([b.via for b in rail], [b.via for b in ret])
    barrels = np.zeros((n, n))
    if h_cav_mm > 0.0:
        port = port_mean_radius_mm(
            [b.via[:2] for b in branches],
            max(port_radius_mm, *(b.via[2] for b in branches)))
        cross = (np.arange(n) < n_rail) == rail_crosses
        barrels = np.where(np.outer(cross, cross),
                           _K * h_cav_mm * np.log(port / d), 0.0)
    runs = np.zeros((n, n))
    coupling = np.zeros(n)
    strip = 0.0
    if depth > 0.0:
        # A barrel and its image are one tube twice as long; the plane's
        # near side holds half the energy.
        barrels = barrels + 0.5 * sign * _tube(2.0 * depth, d)
        # Each run in the direction of the loop: up the rail's vias, through
        # the part, down the return's.
        start = [body[0]]
        end = [body[1]]
        width = [body_width_mm]
        for k, b in enumerate(branches):
            at = body[0] if k < n_rail else body[1]
            path = (at, b.entry, b.via[:2])
            for p, q, w in zip(path, path[1:], (body_width_mm, b.width_mm)):
                start.append(q if k < n_rail else p)
                end.append(p if k < n_rail else q)
                width.append(w)
        m = _runs_matrix(np.asarray(start, dtype=float),
                         np.asarray(end, dtype=float),
                         np.asarray(width, dtype=float), depth)
        pick = np.zeros((2 * n, n))
        pick[np.arange(2 * n), np.repeat(np.arange(n), 2)] = 1.0
        runs = pick.T @ m[1:, 1:] @ pick
        coupling = pick.T @ m[1:, 0]
        strip = float(m[0, 0]) - math.dist(*body) * microstrip_h_per_mm(
            body_width_mm, depth)
    x = _share(runs + barrels, coupling, n_rail)
    total = float(x @ (runs + barrels) @ x + 2.0 * coupling @ x) + strip
    if not math.isfinite(total):
        return MountLoop(0.0, 0.0, 0.0, 0.0)
    total = max(total, 0.0)
    xr = np.where(np.arange(n) < n_rail, x, 0.0)
    esc_rail = max(float(xr @ runs @ xr), 0.0)
    esc_ret = max(float((x - xr) @ runs @ (x - xr)), 0.0)
    escapes = esc_rail + esc_ret
    if escapes > total:
        k = total / escapes
        esc_rail, esc_ret, escapes = esc_rail * k, esc_ret * k, total
    return MountLoop(total, esc_rail, esc_ret, total - escapes)

"""How the current spreads over a capacitor's pads on its way to the vias.

:func:`fypa.caploop.partial.mount_loop_h` gives each via one straight strip
from the pad's inner edge. A via beside a pad is then charged for a detour the
current does not make, and vias side by side for copper they share. Here the
pads, the runs and the part between them are one flat sheet cut into
triangles, and the current finds its own way over it.

* Each triangle has a constant current. The reference plane is replaced by the
  image of the sheet. The energy is the double integral of ``1 / R`` over every
  two triangles (Wilton and others, IEEE Trans. Antennas Propagat. AP-32,
  1984): the inner one exact, the outer one by a three-point rule. Triangles
  far apart are taken as points.
* Each barrel is a ring of upright strips, one to every edge of its rim, so the
  current may crowd to one side of it.
* The current is that of least energy that crosses every edge without loss and
  carries 1 A in all from the rail's vias to the return's.

The answer comes down to the true one as the mesh gets finer, and is about
1.5 % above it here, 5 % at worst. Nothing is fitted.

Copper has a thickness ``t``, and its sides carry current too. Each edge is put
out by half of Hammerstad and Jensen's correction to a strip's width (IEEE
MTT-S 1980, eq. 6).

All lengths in mm, all results in henries.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Sequence
from functools import lru_cache

import numpy as np
import scipy.linalg
import shapely
import triangle

from pdnsolver.deep_stack import simplify

from fypa.caploop.constants import MU0_H_PER_MM
from fypa.caploop.partial import (
    Barrel,
    Branch,
    MountLoop,
    XY,
    _tube,
    microstrip_h_per_mm,
    port_mean_radius_mm,
)

log = logging.getLogger(__name__)

_K = MU0_H_PER_MM / (2.0 * math.pi)
# Sides of a barrel.
RING = 12
# Cells at the edge of the copper, as a share of the narrowest part of it, and
# the largest there is. Inside, a cell may be this many times bigger.
EDGE_SHARE, EDGE_MAX_MM, INNER = 0.18, 0.15, 1.6
# More triangles than this take too long; the mesh is made coarser.
MAX_TRIANGLES = 500
# An outline too ragged for that is left to the straight strips.
HARD_MAX_TRIANGLES = 3000
# Triangles further apart than this times their sizes are points.
NEAR = 1.5
MAX_VIAS = 16
# Three-point rule on a triangle, exact to the second degree.
_QUAD = np.array([(4, 1, 1), (1, 4, 1), (1, 1, 4)]) / 6.0
_QUAD_W = np.full(3, 1.0 / 3.0)


class SheetError(Exception):
    """The copper is of a shape this cannot do."""


def edge_growth_mm(w_mm: float, h_mm: float, t_mm: float) -> float:
    """How far to put out each edge of a flat strip ``w`` wide, ``h`` over a
    plane, for it to act as one ``t`` thick."""
    if t_mm <= 0.0 or h_mm <= 0.0 or w_mm <= 0.0:
        return 0.0
    u, t = w_mm / h_mm, t_mm / h_mm
    coth = 1.0 / math.tanh(math.sqrt(6.517 * u))
    return 0.5 * h_mm * t / math.pi * math.log1p(
        4.0 * math.e / (t * coth * coth))


# ------------------------------------------------------------ the mesh

def _mesh(shape: shapely.Polygon, barrels: Sequence[Barrel], edge: float,
          inner: float) -> tuple[np.ndarray, np.ndarray]:
    """Points and triangles. The first ``RING`` points are the first barrel's
    rim in order, the next the second's, and so on."""
    points: list[tuple[float, float]] = []
    lines: list[tuple[int, int]] = []

    def close(path) -> None:
        k, n = len(points), len(path)
        points.extend((float(x), float(y)) for x, y in path)
        lines.extend((k + i, k + (i + 1) % n) for i in range(n))
    turn = 2.0 * math.pi * np.arange(RING) / RING
    # A polygon with the circle's own length round it.
    grow = (math.pi / RING) / math.sin(math.pi / RING)
    for x, y, r in barrels:
        close(np.c_[x + grow * r * np.cos(turn), y + grow * r * np.sin(turn)])
    holes = []
    for k, ring in enumerate((shape.exterior, *shape.interiors)):
        c = np.asarray(ring.coords)
        path: list[np.ndarray] = []
        for a, b in zip(c, c[1:]):
            n = max(1, math.ceil(float(math.dist(a, b)) / edge - 0.1))
            path.extend(a + (b - a) * i / n for i in range(n))
        close(path)
        if k:
            holes.append(shapely.Polygon(ring).representative_point())
    given: dict = {"vertices": points, "segments": lines}
    if holes:
        given["holes"] = [(p.x, p.y) for p in holes]
    out = triangle.triangulate(given, f"pq28a{0.45 * inner * inner:.8f}YYQ")
    return np.asarray(out["vertices"]), np.asarray(out["triangles"])


def _potential(tri: np.ndarray, at: np.ndarray, high: float) -> np.ndarray:
    """Integral of ``1 / R`` over flat triangle ``k`` from point ``k``, which
    is ``high`` above the triangle's plane."""
    out = np.zeros(len(tri))
    for i in range(3):
        p, q = tri[:, i] - at, tri[:, (i + 1) % 3] - at
        e = q - p
        size = np.hypot(e[:, 0], e[:, 1])
        ux, uy = e[:, 0] / size, e[:, 1] / size
        off = p[:, 0] * uy - p[:, 1] * ux
        lo = p[:, 0] * ux + p[:, 1] * uy
        hi = lo + size
        near2 = np.maximum(off * off + high * high, 1e-24)
        near = np.sqrt(near2)
        out += off * (np.arcsinh(hi / near) - np.arcsinh(lo / near))
        if high > 0.0:
            out -= high * (
                np.arctan2(off * hi, near2 + high * np.sqrt(hi * hi + near2))
                - np.arctan2(off * lo, near2 + high * np.sqrt(lo * lo + near2)))
    return out


def _energy(tri: np.ndarray, area: np.ndarray, depth: float) -> np.ndarray:
    """Mutual inductance of every two triangles, their images included."""
    mid = tri.mean(axis=1)
    reach = NEAR * np.sqrt(area)
    d2 = ((mid[:, None, :] - mid[None, :, :]) ** 2).sum(axis=2)
    limit = (reach[:, None] + reach[None, :]) ** 2
    out = np.zeros_like(d2)
    for high, sign in ((0.0, 1.0), (2.0 * depth, -1.0)):
        r2 = d2 + high * high
        i, j = np.nonzero(np.triu(r2 < limit))
        far = np.outer(area, area) / np.sqrt(np.maximum(r2, 1e-24))
        at = np.einsum("qa,tak->tqk", _QUAD, tri)

        def one_way(a: np.ndarray, b: np.ndarray) -> np.ndarray:
            v = _potential(np.repeat(tri[b], len(_QUAD), axis=0), at[a].reshape(-1, 2),
                           high).reshape(-1, len(_QUAD))
            return area[a] * (v @ _QUAD_W)
        exact = 0.5 * (one_way(i, j) + one_way(j, i))
        far[i, j] = exact
        far[j, i] = exact
        out += sign * far
    return 0.5 * _K * out


# ----------------------------------------------------------- the solve

def _solve(shape: shapely.Polygon, barrels: Sequence[Barrel], n_rail: int,
           depth: float, gap: np.ndarray, edge: float, inner: float
           ) -> tuple[float, float, float]:
    """Inductance of the sheet's rail side, of its return side and of the
    barrels. Sheet and barrels are at right angles, so these are the whole
    loop; what the two sides do to each other is shared between them."""
    xy, tris = _mesh(shape, barrels, edge, inner)
    n, count = len(tris), len(barrels)
    if n > HARD_MAX_TRIANGLES:
        raise SheetError("the copper needs too many triangles")
    tri = xy[tris]
    e1, e2 = tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]
    area = 0.5 * np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0])
    if n == 0 or area.min() <= 1e-12:
        raise SheetError("no usable mesh")
    g = _energy(tri, area, depth)

    # What leaves the triangles on both sides across every edge.
    ends = np.sort(np.concatenate([tris[:, [0, 1]], tris[:, [1, 2]],
                                   tris[:, [2, 0]]]), axis=1)
    third = np.concatenate([tris[:, 2], tris[:, 0], tris[:, 1]])
    owner = np.tile(np.arange(n), 3)
    v = xy[ends[:, 1]] - xy[ends[:, 0]]
    out = np.c_[v[:, 1], -v[:, 0]]
    back = np.einsum("ek,ek->e", out, xy[third] - xy[ends[:, 0]]) > 0.0
    out[back] *= -1.0
    key, which = np.unique(ends, axis=0, return_inverse=True)
    which = which.ravel()
    flux = np.zeros((len(key), 2 * n))
    np.add.at(flux, (which, owner), out[:, 0])
    np.add.at(flux, (which, n + owner), out[:, 1])

    # A rim's edges feed the barrel's strips.
    step = key[:, 1] - key[:, 0]
    rim = (key[:, 1] < count * RING) \
        & (key[:, 0] // RING == key[:, 1] // RING) \
        & ((step == 1) | (step == RING - 1))
    if rim.sum() != count * RING:
        raise SheetError("a barrel's rim is cut")
    down = flux[rim]
    via = key[rim, 0] // RING
    b = np.asarray(barrels, dtype=float)[via]
    at = 0.5 * (xy[key[rim, 0]] + xy[key[rim, 1]]) - b[:, :2]
    at *= (b[:, 2] / np.hypot(at[:, 0], at[:, 1]))[:, None]
    at += b[:, :2]
    d = np.hypot(at[:, None, 0] - at[None, :, 0], at[:, None, 1] - at[None, :, 1])
    # A flat strip acts as a wire of a quarter of its width.
    np.fill_diagonal(d, 0.5 * math.pi * b[:, 2] / RING)
    # A strip and its image are one twice as long; the near side of the plane
    # holds half the energy.
    walls = 0.5 * _tube(2.0 * depth, d) + gap[np.ix_(via, via)]

    rail = via < n_rail
    rules = np.vstack([flux[~rim], down[rail].sum(axis=0)])
    want = np.zeros(len(rules))
    want[-1] = -1.0
    m = scipy.linalg.block_diag(g, g) + down.T @ walls @ down
    scale = float(np.trace(m)) / len(m)
    factor = scipy.linalg.cho_factor(m / scale, check_finite=False)
    y = scipy.linalg.cho_solve(factor, rules.T, check_finite=False)
    s = rules @ y
    # The rules are independent: what leaves by the return's vias follows.
    x = y @ scipy.linalg.cho_solve(
        scipy.linalg.cho_factor(s, check_finite=False), want,
        check_finite=False)
    if not np.all(np.isfinite(x)) or np.abs(rules @ x - want).max() > 1e-6:
        raise SheetError("the currents do not add up")
    legs = down @ x
    barrel = float(legs @ walls @ legs)
    held = x[:n] * (g @ x[:n]) + x[n:] * (g @ x[n:])
    left = tri.mean(axis=1)[:, 0] < 0.0
    return float(held[left].sum()), float(held[~left].sum()), barrel


Outline = tuple[XY, ...]


def _copper(pads: Sequence[Outline], runs, inner_x: float
            ) -> shapely.Geometry:
    """One side's pads and runs. ``runs``: entry, via, width, land radius.
    ``inner_x`` is the end of the pad the part's current comes from."""
    shapes: list[shapely.Geometry] = [shapely.Polygon(p) for p in pads]
    far = math.copysign(1e3, inner_x)
    pad_side = shapely.box(min(inner_x, far), -1e3, max(inner_x, far), 1e3)
    for entry, via, width, land in runs:
        shapes.append(shapely.Point(via[:2]).buffer(
            max(land, 1.15 * via[2]), quad_segs=4))
        if math.dist(entry, via[:2]) > 1e-6:
            shapes.append(shapely.LineString([entry, via[:2]]).buffer(
                0.5 * width, cap_style="flat"))
            # The run goes on into the pad, but not out at its other end.
            shapes.append(shapely.Point(entry).buffer(
                0.5 * width, quad_segs=2).intersection(pad_side))
    return shapely.union_all([s if s.is_valid else s.buffer(0.0)
                              for s in shapes])


def _loop(pads, runs, body_mm: float, body_width: float, depth: float,
          h_cross: float, port_radius: float, rail_crosses: bool,
          copper: float, plane: float) -> tuple[float, float, float]:
    """The two escapes, less the part's strip, and the vias. In the part's own
    frame: its ends on the x axis, the rail's to the left of the origin."""
    half = 0.5 * body_mm
    sides = [_copper(p, r, x) for p, r, x in zip(pads, runs, (-half, half))]
    if sides[0].distance(sides[1]) < 0.02:
        raise SheetError("the two sides' copper meets")
    # Into both pads by a hair, so that they are one piece.
    lap = 0.01
    part = shapely.box(-half - lap, -0.5 * body_width, half + lap,
                       0.5 * body_width)
    grow = edge_growth_mm(min([body_width, *(w for r in runs for e, v, w, _ in r
                                             if math.dist(e, v[:2]) > 1e-6)]),
                          depth, copper)
    shape = shapely.union_all([*sides, part])
    if grow > 0.0:
        shape = shape.buffer(grow, join_style="mitre")
    narrow = min([body_width, *(w for r in runs for _, _, w, _ in r)])
    edge = min(EDGE_SHARE * narrow, EDGE_MAX_MM)
    # No detail finer than the mesh.
    shape = simplify(shape, 0.08 * edge)
    if shape.geom_type == "MultiPolygon":
        # A pad of its own that the part does not feed.
        shape = max(shape.geoms, key=lambda s: s.intersection(part).area)
    barrels = [v for r in runs for _, v, _, _ in r]
    n_rail, count = len(runs[0]), len(barrels)
    b = np.asarray(barrels)
    rims = shapely.points(b[:, :2]).tolist()
    if any(not shape.contains(p.buffer(1.05 * v[2])) for p, v in
           zip(rims, barrels)):
        raise SheetError("a via is not in the copper")
    apart = np.hypot(b[:, None, 0] - b[None, :, 0], b[:, None, 1] - b[None, :, 1])
    if np.any((apart < 1.1 * (b[:, None, 2] + b[None, :, 2]))
              & ~np.eye(count, dtype=bool)):
        raise SheetError("two vias touch")
    gap = np.zeros((count, count))
    if h_cross > 0.0:
        port = port_mean_radius_mm([v[:2] for v in barrels],
                                   max(port_radius, float(b[:, 2].max())))
        cross = (np.arange(count) < n_rail) == rail_crosses
        dist = np.where(np.eye(count, dtype=bool), b[:, 2], apart)
        gap = np.where(np.outer(cross, cross), _K * h_cross * np.log(port / dist),
                       0.0)
        # In the thickness of the nearer plane the field is held in the hole
        # round each barrel, about the size of its disc of the port.
        hole = np.maximum(port_radius, b[:, 2])
        gap += np.diag(_K * plane * np.log(hole / b[:, 2]) * cross)
    # About one triangle to every 0.45 inner^2, and as many again at the edges.
    outline = shape.length + sum(s.length for s in shape.interiors)
    inner = INNER * edge
    guess = shape.area / (0.45 * inner * inner) + 1.5 * outline / edge \
        + 2.0 * RING * count
    if guess > MAX_TRIANGLES:
        room = max(MAX_TRIANGLES - 2.0 * RING * count, 0.3 * MAX_TRIANGLES)
        k = guess / room
        edge, inner = edge * k ** 0.6, inner * k ** 0.6
    if shapely.get_num_coordinates(shape) > HARD_MAX_TRIANGLES:
        raise SheetError("the copper's outline is too ragged")
    esc_rail, esc_ret, vias = _solve(shape, barrels, n_rail, depth, gap,
                                     edge, inner)
    strip = body_mm * microstrip_h_per_mm(body_width + 2.0 * grow, depth)
    return esc_rail - 0.5 * strip, esc_ret - 0.5 * strip, vias


@lru_cache(maxsize=4096)
def _known_loop(*key) -> tuple[float, float, float] | None:
    """:func:`_loop`, kept, its refusals too."""
    try:
        return _loop(*key)
    except (SheetError, ValueError, RuntimeError, np.linalg.LinAlgError,
            shapely.errors.GEOSException) as e:
        log.info("A capacitor's mounting is taken as straight strips: %s", e)
        return None


def sheet_loop_h(rail: Sequence[Branch], ret: Sequence[Branch],
                 pads: tuple[Sequence[Outline], Sequence[Outline]],
                 lands_mm: tuple[Sequence[float], Sequence[float]],
                 body: tuple[XY, XY], body_width_mm: float, depth_mm: float,
                 h_cross_mm: float = 0.0, port_radius_mm: float = 0.0,
                 rail_crosses: bool = False, copper_mm: float = 0.0,
                 plane_mm: float = 0.0) -> MountLoop | None:
    """The same loop as :func:`fypa.caploop.partial.mount_loop_h`, with the
    current free to spread. ``pads`` are the outlines of each side's pads and
    ``lands_mm`` the radius of the copper round each via. ``copper_mm`` is the
    thickness of that copper and ``plane_mm`` of the nearer plane. None when the copper
    is of a shape this cannot do: then the straight strips have to serve.

    A mounting met before, wherever on the board and whichever way it is
    turned, is not solved again."""
    if not rail or not ret or depth_mm <= 0.0 or body_width_mm <= 0.0 \
            or len(rail) + len(ret) > MAX_VIAS or not pads[0] or not pads[1]:
        return None
    length = math.dist(*body)
    if length <= 1e-3:
        return None
    (ax, ay), (bx, by) = body
    ux, uy = (bx - ax) / length, (by - ay) / length
    cx, cy = 0.5 * (ax + bx), 0.5 * (ay + by)

    def local(p) -> XY:
        dx, dy = p[0] - cx, p[1] - cy
        return (round(dx * ux + dy * uy, 3), round(dy * ux - dx * uy, 3))

    def side(branches, lands):
        # A via drawn twice is one via.
        seen = {}
        for b, land in zip(branches, lands):
            at = local(b.via)
            seen.setdefault(at, (local(b.entry), (*at, round(b.via[2], 4)),
                                 round(b.width_mm, 3), round(land, 3)))
        return tuple(seen[k] for k in sorted(seen))
    got = _known_loop(
        tuple(tuple(tuple(local(p) for p in o) for o in s) for s in pads),
        (side(rail, lands_mm[0]), side(ret, lands_mm[1])),
        round(length, 3), round(body_width_mm, 3), round(depth_mm, 5),
        round(h_cross_mm, 5), round(port_radius_mm, 4), rail_crosses,
        round(copper_mm, 4), round(plane_mm, 4))
    if got is None or not all(map(math.isfinite, got)):
        return None
    esc_rail, esc_ret, vias = got
    total = max(sum(got), 0.0)
    # Vias right at the part's end can leave less than the strip.
    esc_rail, esc_ret = max(esc_rail, 0.0), max(esc_ret, 0.0)
    if esc_rail + esc_ret + vias > total:
        k = total / (esc_rail + esc_ret + vias)
        esc_rail, esc_ret, vias = esc_rail * k, esc_ret * k, vias * k
    return MountLoop(total, esc_rail, esc_ret, vias)

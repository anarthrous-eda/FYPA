"""Voltage drop on shapes with published or exact answers.

* **Polygonal resistors.** L. N. Trefethen, "Analysis and design of
  polygonal resistors by conformal mapping", ZAMP 35 (1984) 692-704, gives
  the resistance in squares of dimensioned polygons with contacts on two
  edges, stated as accurate to 12 places, and the slit that trims a unit
  square to exactly 2 squares.
* **van der Pauw's theorem.** L. J. van der Pauw, Philips Research Reports
  13 (1958) 1-9: for a sheet of any shape without holes and four small
  contacts A, B, C, D in order on its edge,
  ``exp(-π R_AB,CD / Rs) + exp(-π R_BC,DA / Rs) = 1``. On a square with the
  contacts at its corners both terms are equal, so ``R = Rs ln 2 / π``.
* **Two pads on a rectangular plane.** The Green's function of a rectangle
  with insulated edges, as a cosine series (see :func:`_rect_green`).
* **Two round pads close together.** Two equal circular contacts on a large
  sheet are exact in bipolar coordinates: ``R = (Rs/π) acosh(d / 2a)``. One
  such pair was measured: I. Novak, "Measuring milliohms and picohenrys in
  power distribution networks", DesignCon 2000.
* **The Motz problem.** The standard test of a Laplace solver at a singular
  point: a 2 x 1 rectangle with one end at 500, half of one long edge at 0
  and the rest insulated. Near the point where the electrode ends,
  ``u = Σ d_i r^(i - 1/2) cos((i - 1/2) θ)``; the coefficients used here are
  the first five of Table 1 in arXiv:1006.3630.
"""
from __future__ import annotations

import math

import numpy as np
import shapely
from shapely.geometry import Point, Polygon, box

from .core import (
    RS_1OZ,
    SIGMA_S_PER_MM,
    TOL_VOLTAGE,
    Check,
    drive,
    is_fine,
    layer,
    mesh_label,
    solve,
)

I_A = 1.0
G_SHAPES = "Shapes with published answers"
G_VDP = "van der Pauw's theorem"
G_PLANES = "Planes"
G_MOTZ = "The Motz problem"


# ------------------------------------------------------------------ contacts

def _edge_contact(p0, p1, depth: float = 0.6, overhang: float = 0.6):
    """A contact along the polygon edge ``p0 -> p1`` (the polygon on the
    left of that direction). Returns ``(extension, region, point)``: copper
    to add outside the edge, the pad patch that makes it one potential, and
    a point inside it. The pad's inner edge is the polygon edge itself, so
    the whole edge is held at one potential, as a contact on an edge is in
    the reference."""
    x0, y0 = p0
    x1, y1 = p1
    length = math.hypot(x1 - x0, y1 - y0)
    tx, ty = (x1 - x0) / length, (y1 - y0) / length
    nx, ny = ty, -tx                      # outward: to the right of p0 -> p1
    ext = Polygon([(x0, y0), (x1, y1),
                   (x1 + depth * nx, y1 + depth * ny),
                   (x0 + depth * nx, y0 + depth * ny)])
    far = depth + overhang
    reg = Polygon([(x0 - overhang * tx, y0 - overhang * ty),
                   (x1 + overhang * tx, y1 + overhang * ty),
                   (x1 + overhang * tx + far * nx, y1 + overhang * ty + far * ny),
                   (x0 - overhang * tx + far * nx, y0 - overhang * ty + far * ny)])
    mid = Point(0.5 * (x0 + x1) + 0.5 * depth * nx,
                0.5 * (y0 + y1) + 0.5 * depth * ny)
    return ext, reg, mid


def _squares(shape: Polygon, edge_a, edge_b, mesh_size) -> float:
    """Resistance in squares of ``shape`` between contacts on two of its
    edges (each ``(p0, p1)`` with the polygon on the left)."""
    ext_a, reg_a, pt_a = _edge_contact(*edge_a)
    ext_b, reg_b, pt_b = _edge_contact(*edge_b)
    lay = layer(shapely.union_all([shape, ext_a, ext_b]))
    sol = solve([lay], [drive([(lay, reg_a, pt_a)], [(lay, reg_b, pt_b)],
                              I_A)], mesh_size)
    drop = abs(sol.v_at(0, pt_a.x, pt_a.y) - sol.v_at(0, pt_b.x, pt_b.y))
    return drop / (RS_1OZ * I_A)


# ------------------------------------------------------------------ Trefethen

# An irregular ten-sided shape (the outline of one of Trefethen's examples),
# anticlockwise. Used where a shape with no symmetry is wanted.
_TEN_GON = [(-4, 1), (-4, -3), (-2, -3), (-2, -2), (0, -2), (-0.6, -3),
            (3, -4), (5, 0), (4, 3), (0, 1)]
_SLIT_LENGTH = 0.716029596810       # of a unit square, for exactly 2 squares


def polygonal_resistors(mesh_size: float | None = None) -> list[Check]:
    """Trefethen's polygons. Each is drawn 5 mm to the unit."""
    s = 5.0
    tag = mesh_label(mesh_size)
    rows = []

    # L shape: arms 1 wide and 3 long on the outside, contacts on their ends.
    ell = shapely.union(box(0, 0, 3 * s, s), box(2 * s, 0, 3 * s, 3 * s))
    got = _squares(ell, ((0, s), (0, 0)), ((3 * s, 3 * s), (2 * s, 3 * s)),
                   mesh_size)
    rows.append(Check(G_SHAPES, f"L shape (Trefethen), {tag}", got,
                      4.55872841596, "squares", TOL_VOLTAGE))

    # Regular pentagon, contacts on two sides that do not touch.
    pent = [(4 * s * math.cos(math.pi / 2 + 2 * math.pi * i / 5),
             4 * s * math.sin(math.pi / 2 + 2 * math.pi * i / 5))
            for i in range(5)]
    got = _squares(Polygon(pent), (pent[0], pent[1]), (pent[2], pent[3]),
                   mesh_size)
    rows.append(Check(G_SHAPES, f"Regular pentagon (Trefethen), {tag}", got,
                      1.11575250227, "squares", TOL_VOLTAGE))

    # Unit square trimmed to 2 squares by a slit from the middle of one side.
    # The slit is cut 1/2500 of the side wide; a true slit has no width.
    side, cut = 50.0, 0.02
    slit = box(side / 2 - cut / 2, side * (1 - _SLIT_LENGTH), side / 2 + cut / 2,
               side + 1.0)
    square = box(0, 0, side, side).difference(slit)
    got = _squares(square, ((0, side), (0, 0)), ((side, 0), (side, side)),
                   mesh_size)
    rows.append(Check(G_SHAPES, f"Square trimmed by a slit to 2 squares "
                      f"(Trefethen), {tag}", got, 2.0, "squares",
                      TOL_VOLTAGE))
    return rows


# ------------------------------------------------------------------ van der Pauw

def _corner_drive(lay, pa, pb, radius: float, centre):
    """Small round contacts on two boundary points, each attached a little
    way inside the copper (towards ``centre``)."""
    ends = []
    for px, py in (pa, pb):
        dx, dy = centre[0] - px, centre[1] - py
        d = math.hypot(dx, dy)
        inside = Point(px + 0.4 * radius * dx / d, py + 0.4 * radius * dy / d)
        ends.append([(lay, Point(px, py).buffer(radius, quad_segs=16), inside)])
    return drive(ends[0], ends[1], I_A)


def _vdp_resistance(shape: Polygon, a, b, c, d, radius, mesh_size) -> float:
    """``R_AB,CD``: 1 A in at A and out at B, the voltage read from D to C."""
    lay = layer(shape)
    cen = shape.representative_point()
    sol = solve([lay], [_corner_drive(lay, a, b, radius, (cen.x, cen.y))],
                mesh_size)
    return abs(sol.v_at(0, *d) - sol.v_at(0, *c)) / I_A


def _vdp_sheet_resistance(ra: float, rb: float) -> float:
    """Solve van der Pauw's equation for Rs by bisection."""
    lo, hi = 1e-9, 1e3
    for _ in range(200):
        mid = math.sqrt(lo * hi)
        if math.exp(-math.pi * ra / mid) + math.exp(-math.pi * rb / mid) > 1.0:
            hi = mid
        else:
            lo = mid
    return math.sqrt(lo * hi)


def van_der_pauw(mesh_size: float | None = None) -> list[Check]:
    """A square read at its corners, and the theorem on a shape with no
    symmetry: the sheet resistance it returns must be the copper's own."""
    tag = mesh_label(mesh_size)
    side, radius = 20.0, 0.3
    sq = [(0.0, 0.0), (side, 0.0), (side, side), (0.0, side)]
    r_sq = _vdp_resistance(box(0, 0, side, side), sq[0], sq[1], sq[2], sq[3],
                           radius, mesh_size)
    rows = [Check(G_VDP, f"Square, contacts at the corners, {tag}",
                  r_sq * 1e3, RS_1OZ * math.log(2) / math.pi * 1e3, "mΩ",
                  TOL_VOLTAGE)]

    s = 3.0
    ten = [(x * s, y * s) for x, y in _TEN_GON]
    shape = Polygon(ten)
    a, b, c, d = ten[1], ten[6], ten[8], ten[0]     # in order round the edge
    ra = _vdp_resistance(shape, a, b, c, d, 0.15, mesh_size)
    rb = _vdp_resistance(shape, b, c, d, a, 0.15, mesh_size)
    rows.append(Check(G_VDP, f"Irregular ten-sided shape, sheet resistance "
                      f"returned by the theorem, {tag}",
                      _vdp_sheet_resistance(ra, rb) * 1e3, RS_1OZ * 1e3,
                      "mΩ/sq", TOL_VOLTAGE))
    return rows


# ------------------------------------------------------------------ planes

def _rect_green(p, q, lx: float, ly: float, terms: int = 6000) -> float:
    """Green's function of ``-∇²G = δ(q) - 1/(lx ly)`` on a rectangle with
    insulated edges, summed in closed form along one axis:

        G = (ly/lx) [1/3 - y>/ly + (y<² + y>²) / (2 ly²)]
          + Σ_m (2/lx) cos(k x) cos(k x')
                · cosh(k (ly - y>)) cosh(k y<) / (k sinh(k ly)),   k = mπ/lx

    The series decays as ``exp(-k |y - y'|)``, so the axis along which the
    two points are further apart is taken as ``y``.
    """
    (x, y), (xq, yq) = p, q
    if abs(x - xq) > abs(y - yq):
        x, y, xq, yq, lx, ly = y, x, yq, xq, ly, lx
    lo, hi = min(y, yq), max(y, yq)
    total = (ly / lx) * (1.0 / 3.0 - hi / ly + (lo * lo + hi * hi) / (2 * ly * ly))
    k = np.arange(1, terms + 1) * math.pi / lx
    num = (np.exp(-k * (hi - lo)) + np.exp(-k * (hi + lo))
           + np.exp(-k * (2 * ly - hi - lo)) + np.exp(-k * (2 * ly - hi + lo)))
    hyp = num / (2.0 * (1.0 - np.exp(-2 * k * ly)))
    return total + float(np.sum(2.0 / lx * np.cos(k * x) * np.cos(k * xq)
                                * hyp / k))


def two_pads_on_a_rectangle(mesh_size: float | None = None) -> list[Check]:
    """Two round pads anywhere on a rectangular plane. For point pads the
    resistance is ``Rs [G(1,1) + G(2,2) - 2 G(1,2)]``, each pad's own term
    taken as the mean round its edge. A pad of radius ``a`` is also a
    conducting disc in the field ``E`` of the other pad and of the plane's
    edges, which lowers the resistance by ``Rs 2π a² |E|²`` per pad."""
    lx, ly, a = 50.0, 30.0, 0.5
    p1, p2 = (12.0, 9.0), (37.0, 20.0)
    lay = layer(box(0, 0, lx, ly))
    sol = solve([lay], [drive([(lay, Point(*p1).buffer(a, quad_segs=24))],
                              [(lay, Point(*p2).buffer(a, quad_segs=24))],
                              I_A)], mesh_size)
    got = abs(sol.v_at(0, *p1) - sol.v_at(0, *p2))

    def ring(p):
        return [(p[0] + a, p[1]), (p[0] - a, p[1]), (p[0], p[1] + a),
                (p[0], p[1] - a)]

    def own(p):
        return sum(_rect_green(r, p, lx, ly) for r in ring(p)) / 4

    def field2(p):
        """|E|² at pad ``p`` of the potential of +1 at p1 and -1 at p2,
        its own logarithm left out (that part is the same on opposite sides
        of the pad, so a difference across the pad drops it)."""
        east, west, north, south = (
            _rect_green(r, p1, lx, ly) - _rect_green(r, p2, lx, ly)
            for r in ring(p))
        return ((east - west) / (2 * a)) ** 2 + ((north - south) / (2 * a)) ** 2

    ref = RS_1OZ * (own(p1) + own(p2) - 2 * _rect_green(p1, p2, lx, ly)
                    - 2 * math.pi * a * a * (field2(p1) + field2(p2)))
    return [Check(G_PLANES, f"Two 1 mm pads on a 50 mm x 30 mm plane, "
                  f"{mesh_label(mesh_size)}", got * 1e3, ref * 1e3, "mΩ",
                  TOL_VOLTAGE)]


def two_pads_close_together(mesh_size: float | None = None) -> list[Check]:
    """Two round pads 70 mil apart on a half-ounce plane, the pair Novak
    measured at 0.52 mΩ (a low-frequency network analyser reading).

    The gap between the pads is 1 mm, under two elements of the default
    mesh, and the field in it is far from uniform: the default mesh reads
    about 2 % low here, the weakest voltage result in the set."""
    t = 0.6 * 0.0254                    # 0.6 mil
    a, d, side = 15 * 0.0254, 70 * 0.0254, 100.0
    lay = layer(box(-side / 2, -side / 2, side / 2, side / 2), "In1.Cu", t)
    pa = Point(-d / 2, 0).buffer(a, quad_segs=32)
    pb = Point(d / 2, 0).buffer(a, quad_segs=32)
    sol = solve([lay], [drive([(lay, pa)], [(lay, pb)], I_A)], mesh_size)
    got = abs(sol.v_at(0, -d / 2, 0) - sol.v_at(0, d / 2, 0))
    rs = 1.0 / (SIGMA_S_PER_MM * t)
    tag = mesh_label(mesh_size)
    return [
        Check(G_PLANES, f"Two 30 mil pads 70 mil apart, half-ounce plane, "
              f"{tag}", got * 1e3, rs / math.pi * math.acosh(d / (2 * a)) * 1e3,
              "mΩ", TOL_VOLTAGE if is_fine(mesh_size) else 0.03),
        Check(G_PLANES, f"The same pair against Novak's measurement, {tag}",
              got * 1e3, 0.52, "mΩ", 0.05),
    ]


# ------------------------------------------------------------------ Motz

_MOTZ = (401.162, 87.6559, 17.2379, -8.07121, 1.44027)


def _motz_series(x, y) -> float:
    r, th = math.hypot(x, y), math.atan2(y, x)
    return sum(d * r ** (i + 0.5) * math.cos((i + 0.5) * th)
               for i, d in enumerate(_MOTZ))


def motz_problem(mesh_size: float | None = None) -> list[Check]:
    """The rectangle is drawn 20 mm x 10 mm. The electrode at 0 covers the
    left half of the bottom edge, the one at 500 the right end."""
    s, pad = 10.0, 1.0
    body = box(-s, 0, s, s)
    low = box(-s, -pad, 0, 0)           # under the left half of the bottom
    high = box(s, 0, s + pad, s)        # beyond the right end
    lay = layer(shapely.union_all([body, low, high]))
    sol = solve([lay], [drive([(lay, high)], [(lay, low)], I_A)], mesh_size)
    v0 = sol.v_at(0, -s / 2, -pad / 2)
    v500 = sol.v_at(0, s + pad / 2, s / 2)
    tag = mesh_label(mesh_size)
    rows = []
    # Points round the singular point, within a quarter of the unit.
    for r, th_deg in ((0.05, 0.0), (0.1, 60.0), (0.2, 90.0), (0.25, 135.0)):
        th = math.radians(th_deg)
        v, vx, vy = sol.vertex_near(0, s * r * math.cos(th),
                                    s * r * math.sin(th))
        got = 500.0 * (v - v0) / (v500 - v0)
        # The field is singular where the electrode ends, so the points
        # nearest to it carry a wider mark.
        if is_fine(mesh_size):
            tol = 0.03 if r < 0.15 else TOL_VOLTAGE
        else:
            tol = 0.05 if r < 0.15 else 0.02
        rows.append(Check(
            G_MOTZ, f"Potential {r:g} from the singular point at "
            f"{th_deg:g}°, {tag}", got, _motz_series(vx / s, vy / s), "",
            tol))
    return rows


CASES = (polygonal_resistors, van_der_pauw, two_pads_on_a_rectangle,
         two_pads_close_together, motz_problem)


def cases(mesh_size: float | None = None) -> list[Check]:
    rows: list[Check] = []
    for fn in CASES:
        rows.extend(fn(mesh_size))
    return rows

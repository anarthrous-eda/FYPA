"""Current density against known answers.

Each case has a current density field known in closed form. FYPA's
per-triangle value (what the report's peak is taken from) is compared with
the exact value at the triangle's centroid, and the per-vertex value (what
the heatmap draws) with the exact value at the vertex. Current through a
cut is compared with the known current.

A triangle carries one value, so the comparison is first order in the
element size wherever the field varies: halving the mesh halves the error.
Every case is therefore run at the default mesh and at a fine one.

Sources of the references:

* Strip, wedge, arc, disc: the field of a uniform, radial or circumferential
  flow, which follows from Laplace's equation in polar coordinates.
* Round hole: potential flow past a circular cylinder, ``J = J0 (1 + a²/y²)``
  on the line across the flow, twice ``J0`` beside the hole. The strip's
  edges are an infinite column of image holes; their effect is included to
  second order in ``a / W`` (see :func:`_hole_field`).
* Right-angle bend: the Schwarz-Christoffel map of a bend in a strip of
  uniform width, which gives the density along the diagonal from the inside
  corner in closed form (see :func:`_bend_diagonal`). Its resistance is the
  ``1 - 2 ln 2 / π`` squares of Trefethen (ZAMP 35, 1984).
* The report's peak (the mean over the hottest 0.05 mm² of copper, see
  :func:`fypa.report.collect.peak_density`): the same mean taken over the
  exact field of the hole and of the bend (:func:`_hole_peak_mean`,
  :func:`_bend_peak_mean`).
"""
from __future__ import annotations

import math

import numpy as np
import shapely
from shapely.geometry import Point, Polygon, box

from fypa.report.collect import peak_density
from fypa.report.model import PEAK_AREA_MM2

from .core import (
    REPORT_ONLY,
    RS_1OZ,
    T_1OZ_MM,
    T_2OZ_MM,
    TOL_VOLTAGE,
    Check,
    density_tol,
    drive,
    field_error,
    is_fine,
    j_near,
    layer,
    mesh_label,
    rms_tol,
    solve,
)

GROUP = "Current density"
I_A = 1.0
# Pass mark for the report's peak against a finite true peak. The report's
# figure is a mean over a small area, so it reads under the highest point by
# design; the mark is for that and the mesh together.
TOL_REPORT_PEAK = 0.05
# Terminal pads overhang the copper by this much wherever the copper edge is
# curved or slanted, so that a pad's outline crosses the copper edge instead
# of lying along it.
OVERHANG = 0.5


def _sector(r_in: float, r_out: float, a0: float, a1: float,
            step_deg: float = 1.0) -> Polygon:
    """Annular sector between two radii and two angles (radians)."""
    n = max(2, int(math.ceil(math.degrees(a1 - a0) / step_deg)) + 1)
    ang = np.linspace(a0, a1, n)
    outer = [(r_out * math.cos(a), r_out * math.sin(a)) for a in ang]
    inner = [(r_in * math.cos(a), r_in * math.sin(a)) for a in ang[::-1]]
    return Polygon(outer + inner)


def _rms_row(case: str, rms: float, mesh_size, near: bool = False) -> Check:
    return Check(GROUP, case, rms * 100, 0.0, "%", rms_tol(mesh_size, near),
                 absolute=True)


# ------------------------------------------------------------------ strip

def straight_strip(mesh_size: float | None = None) -> list[Check]:
    """``J = I / (W t)`` everywhere between the pads."""
    length, width, pad = 20.0, 1.0, 1.0
    lay = layer(box(0, 0, length, width))
    sol = solve([lay], [drive([(lay, box(0, 0, pad, width))],
                              [(lay, box(length - pad, 0, length, width))],
                              I_A)], mesh_size)
    f = sol.faces(0)
    exact = I_A / (width * T_1OZ_MM)
    keep = (f.xy[:, 0] > 2 * pad) & (f.xy[:, 0] < length - 2 * pad)
    _rms, worst = field_error(f, lambda x, y: np.full_like(x, exact), keep)
    tag = mesh_label(mesh_size)
    return [
        Check(GROUP, f"Straight 1 mm trace, worst triangle, {tag}",
              exact * (1 + worst), exact, "A/mm²", density_tol(mesh_size)),
        Check(GROUP, f"Straight 1 mm trace, current through a cut, {tag}",
              sol.cut(0, (length / 2, -1.0), (length / 2, width + 1.0)),
              I_A, "A", 1e-3),
    ]


# ------------------------------------------------------------------ arc

def arc_trace(mesh_size: float | None = None) -> list[Check]:
    """Current flowing round an annular sector: the potential falls
    linearly with angle, so ``J(r) = I / (t r ln(ro/ri))`` and
    ``R = Rs θ / ln(ro/ri)``. The inner edge carries ``ro/ri`` times the
    density of the outer edge."""
    ri, ro = 4.0, 6.0
    sweep, pad = math.radians(180.0), math.radians(12.0)
    lay = layer(_sector(ri, ro, 0.0, sweep))
    pa = _sector(ri - OVERHANG, ro + OVERHANG, -0.1, pad)
    pb = _sector(ri - OVERHANG, ro + OVERHANG, sweep - pad, sweep + 0.1)
    sol = solve([lay], [drive([(lay, pa)], [(lay, pb)], I_A)], mesh_size)
    f = sol.faces(0)
    th = np.arctan2(f.xy[:, 1], f.xy[:, 0])
    k = I_A / (T_1OZ_MM * math.log(ro / ri))
    keep = (th > 2 * pad) & (th < sweep - 2 * pad)
    rms, _worst = field_error(f, lambda x, y: k / np.hypot(x, y), keep)
    mid = sweep / 2
    tag = mesh_label(mesh_size)
    rows = [_rms_row(f"Arc trace 4 to 6 mm radius, RMS error over the "
                     f"trace, {tag}", rms, mesh_size)]
    for rr, name in ((ri + 0.15, "near the inner edge"),
                     (0.5 * (ri + ro), "mid-width"),
                     (ro - 0.15, "near the outer edge")):
        j, cx, cy = j_near(f, rr * math.cos(mid), rr * math.sin(mid))
        rows.append(Check(GROUP, f"Arc trace, {name}, {tag}", j,
                          k / math.hypot(cx, cy), "A/mm²",
                          density_tol(mesh_size)))
    # The heatmap's own values on the inner edge, where the density peaks.
    vxy, vj = sol.vertices(0)
    vr = np.hypot(vxy[:, 0], vxy[:, 1])
    vth = np.arctan2(vxy[:, 1], vxy[:, 0])
    edge = (vr < ri + 1e-3) & (vth > 2 * pad) & (vth < sweep - 2 * pad)
    rows.append(Check(GROUP, f"Arc trace, heatmap value on the inner edge, "
                      f"{tag}", float(vj[edge].mean()), k / ri, "A/mm²",
                      density_tol(mesh_size)))
    # Resistance from two vertices well inside the trace: the potential is
    # linear in angle, whatever the mesh does at the pads.
    v1, x1, y1 = sol.vertex_near(0, 5.0 * math.cos(3 * pad),
                                 5.0 * math.sin(3 * pad))
    v2, x2, y2 = sol.vertex_near(0, 5.0 * math.cos(sweep - 3 * pad),
                                 5.0 * math.sin(sweep - 3 * pad))
    dth = math.atan2(y2, x2) - math.atan2(y1, x1)
    rows.append(Check("Traces", f"Arc trace, 4 to 6 mm radius, {tag}",
                      abs(v1 - v2) * 1e3,
                      RS_1OZ * dth / math.log(ro / ri) * 1e3, "mΩ",
                      TOL_VOLTAGE))
    return rows


# ------------------------------------------------------------------ disc

def radial_spreading(mesh_size: float | None = None) -> list[Check]:
    """Current spreading from a round pad to a ring round a disc:
    ``J(r) = I / (2π r t)``."""
    a, r0, ring = 0.5, 10.0, 0.5
    disc = Point(0, 0).buffer(r0, quad_segs=90)
    lay = layer(disc)
    centre = Point(0, 0).buffer(a, quad_segs=32)
    rim = Point(0, 0).buffer(r0 + OVERHANG, quad_segs=90).difference(
        Point(0, 0).buffer(r0 - ring, quad_segs=90))
    sol = solve([lay], [drive([(lay, centre)], [(lay, rim)], I_A)], mesh_size)
    f = sol.faces(0)
    r = np.hypot(f.xy[:, 0], f.xy[:, 1])
    k = I_A / (2 * math.pi * T_1OZ_MM)
    keep = (r > 2 * a) & (r < r0 - 2 * ring)
    rms, _worst = field_error(f, lambda x, y: k / np.hypot(x, y), keep)
    tag = mesh_label(mesh_size)
    rows = [_rms_row(f"Spreading from a 1 mm pad into a 20 mm disc, RMS "
                     f"error, {tag}", rms, mesh_size, near=True)]
    for rr in (1.0, 3.0, 6.0):
        j, cx, cy = j_near(f, rr, 0.0)
        rows.append(Check(GROUP, f"Spreading, {rr:g} mm from the centre, {tag}",
                          j, k / math.hypot(cx, cy), "A/mm²",
                          density_tol(mesh_size, near=True)))
    return rows


# ------------------------------------------------------------------ wedge

def wedge(mesh_size: float | None = None) -> list[Check]:
    """A taper with straight sides is a wedge: the flow is radial from the
    apex, ``J(r) = I / (θ r t)`` and ``R = (Rs/θ) ln(r2/r1)``."""
    r1, r2, pad = 2.0, 12.0, 0.5
    theta = math.radians(30.0)
    lay = layer(_sector(r1, r2, 0.0, theta, step_deg=0.5))
    pa = _sector(r1 - OVERHANG, r1 + pad, -0.1, theta + 0.1, step_deg=0.5)
    pb = _sector(r2 - pad, r2 + OVERHANG, -0.1, theta + 0.1, step_deg=0.5)
    sol = solve([lay], [drive([(lay, pa)], [(lay, pb)], I_A)], mesh_size)
    f = sol.faces(0)
    r = np.hypot(f.xy[:, 0], f.xy[:, 1])
    k = I_A / (theta * T_1OZ_MM)
    keep = (r > r1 + 2 * pad) & (r < r2 - 2 * pad)
    rms, _worst = field_error(f, lambda x, y: k / np.hypot(x, y), keep)
    tag = mesh_label(mesh_size)
    half = theta / 2
    v1, x1, y1 = sol.vertex_near(0, (r1 + 3 * pad) * math.cos(half),
                                 (r1 + 3 * pad) * math.sin(half))
    v2, x2, y2 = sol.vertex_near(0, (r2 - 3 * pad) * math.cos(half),
                                 (r2 - 3 * pad) * math.sin(half))
    return [
        _rms_row(f"30° wedge, 1 mm widening to 6 mm, RMS error, {tag}", rms,
                 mesh_size),
        Check("Traces", f"30° wedge (a straight taper), {tag}",
              abs(v1 - v2) * 1e3,
              RS_1OZ / theta * math.log(math.hypot(x2, y2)
                                        / math.hypot(x1, y1)) * 1e3,
              "mΩ", TOL_VOLTAGE),
    ]


# ------------------------------------------------------------------ hole

def _hole_field(dx, dy, a: float, width: float):
    """``J / J0`` at (dx, dy) from the centre of a round hole of radius
    ``a`` in the middle of a strip of width ``width``, the flow along x.

    The insulating edges mirror the hole into a column of holes at pitch
    ``width``. A column of dipoles of strength ``μ`` has the complex
    velocity ``1 - μ (π/W)² / sinh²(π z/W)``, which meets the edges exactly;
    on the line across the flow it is ``1 + μ (π/W)² / sin²(π y/W)``. Each
    hole also sits in the field of all the others, which raises the flow it
    sees by ``μ π² / (3 W²)``; setting the dipole to cancel the normal flow
    on its own circle then gives ``μ = a² / (1 - (π a/W)²/3)``. The terms
    left out are of order ``(a/W)⁴``. For ``W → ∞`` this is the textbook
    ``1 + a²/y²`` beside the hole.
    """
    eps = (math.pi * a / width) ** 2 / 3.0
    mu = a * a / (1.0 - eps)
    z = (np.asarray(dx, dtype=float) + 1j * np.asarray(dy, dtype=float))
    return np.abs(1.0 - mu * (math.pi / width) ** 2
                  / np.sinh(math.pi * z / width) ** 2)


def _hole_peak_mean(a: float, width: float,
                    area_mm2: float = PEAK_AREA_MM2) -> float:
    """``J / J0`` averaged over the hottest ``area_mm2`` of the exact field
    round the hole: what the report's peak should read. The hot copper is
    the two crescents beside the hole, so one quadrant of a ring half a
    radius wide is integrated (midpoint rule) and counted four times."""
    n = 400
    dr = 0.5 * a / n
    r = a + (np.arange(n) + 0.5) * dr
    dth = (math.pi / 4) / n
    th = math.pi / 4 + (np.arange(n) + 0.5) * dth
    rr, tt = np.meshgrid(r, th, indexing="ij")
    j = _hole_field(rr * np.cos(tt), rr * np.sin(tt), a, width)
    return peak_density(j.ravel(), (4.0 * rr * dr * dth).ravel(), area_mm2)


def round_hole(mesh_size: float | None = None) -> list[Check]:
    """A round hole in a wide pour: the density beside the hole is twice the
    undisturbed value (2.017 with the pour's edges counted), and falls back
    as ``1 + a²/y²``. This is the case where the peak is finite and known.
    """
    length, width, pad, a = 60.0, 20.0, 1.0, 1.0
    cx, cy = length / 2, width / 2
    shape = box(0, 0, length, width).difference(
        Point(cx, cy).buffer(a, quad_segs=48))
    lay = layer(shape)
    sol = solve([lay], [drive([(lay, box(0, 0, pad, width))],
                              [(lay, box(length - pad, 0, length, width))],
                              I_A)], mesh_size)
    f = sol.faces(0)
    j0 = I_A / (width * T_1OZ_MM)
    peak = float(_hole_field(0.0, a, a, width))
    tag = mesh_label(mesh_size)
    rows = []
    for dist, name, near in ((0.1 * a, "0.1 radius out", True),
                             (0.5 * a, "half a radius out", True),
                             (2.0 * a, "one diameter out", False)):
        j, px, py = j_near(f, cx, cy + a + dist)
        rows.append(Check(
            GROUP, f"Round 2 mm hole in a 20 mm pour, beside the hole, "
            f"{name}, {tag}", j,
            j0 * float(_hole_field(px - cx, py - cy, a, width)), "A/mm²",
            density_tol(mesh_size, near)))
    # In front of the hole the flow stalls: the density is a fraction of the
    # undisturbed value, so the error is given against that value.
    j, px, py = j_near(f, cx - 1.3 * a, cy)
    rows.append(Check(
        GROUP, f"Round hole, in front of the hole (0.3 radius out) over the "
        f"undisturbed density, {tag}", j / j0,
        float(_hole_field(px - cx, py - cy, a, width)), "x",
        density_tol(mesh_size, near=True), absolute=True))
    # Three readings of the peak, as multiples of the undisturbed density.
    vxy, vj = sol.vertices(0)
    near_v = np.hypot(vxy[:, 0] - cx, vxy[:, 1] - cy) < 3 * a
    near_f = np.hypot(f.xy[:, 0] - cx, f.xy[:, 1] - cy) < 3 * a
    rows.append(Check(GROUP, f"Round hole, peak on the heatmap over the "
                      f"undisturbed density, {tag}",
                      float(vj[near_v].max()) / j0, peak, "x",
                      density_tol(mesh_size)))
    rows.append(Check(GROUP, f"Round hole, highest triangle over the "
                      f"undisturbed density, {tag}",
                      float(f.j[near_f].max()) / j0, peak, "x",
                      density_tol(mesh_size, near=True)))
    # The report's peak is the mean over the hottest 0.05 mm² of the layer,
    # so it reads a little under the highest point (3.2 % here, for the
    # exact field) whatever the mesh. Against the true peak, and against
    # the same mean of the exact field: see "Peak current density" in
    # docs/validation.md.
    got = peak_density(f.j, f.area) / j0
    rows.append(Check(GROUP, f"Round hole, the report's peak (mean over the "
                      f"hottest {PEAK_AREA_MM2:g} mm²) over the undisturbed "
                      f"density, {tag}", got, peak, "x", TOL_REPORT_PEAK))
    rows.append(Check(GROUP, f"Round hole, the report's peak against the "
                      f"same mean of the exact field, {tag}", got,
                      _hole_peak_mean(a, width), "x", density_tol(mesh_size)))
    return rows


# ------------------------------------------------------------------ layers

def two_layers_in_parallel(mesh_size: float | None = None) -> list[Check]:
    """A 1 oz and a 2 oz strip tied together at both ends: the same field in
    both, so the same A/mm² in both, and the current divided 1 : 2."""
    length, width, pad = 20.0, 2.0, 1.0
    top = layer(box(0, 0, length, width), "Top", T_1OZ_MM)
    bot = layer(box(0, 0, length, width), "Bottom", T_2OZ_MM)
    pa, pb = box(0, 0, pad, width), box(length - pad, 0, length, width)
    sol = solve([top, bot], [drive([(top, pa), (bot, pa)],
                                   [(top, pb), (bot, pb)], I_A)], mesh_size)
    exact = I_A / (width * (T_1OZ_MM + T_2OZ_MM))
    tag = mesh_label(mesh_size)
    rows = []
    for i, name in ((0, "1 oz"), (1, "2 oz")):
        j = j_near(sol.faces(i), length / 2, width / 2)[0]
        rows.append(Check(GROUP, f"Two layers in parallel, {name} layer, {tag}",
                          j, exact, "A/mm²", density_tol(mesh_size)))
    a, b = (length / 2, -1.0), (length / 2, width + 1.0)
    rows.append(Check(GROUP, f"Two layers in parallel, current in the 1 oz "
                      f"layer, {tag}", sol.cut(0, a, b), I_A / 3, "A", 1e-3))
    rows.append(Check(GROUP, f"Two layers in parallel, current in the 2 oz "
                      f"layer, {tag}", sol.cut(1, a, b), 2 * I_A / 3, "A",
                      1e-3))
    return rows


# ------------------------------------------------------------------ bend

def _bend_diagonal(n: int = 400001) -> tuple[np.ndarray, np.ndarray]:
    """``(s / w, J / J0)`` along the diagonal of a right-angle bend in a
    strip of width ``w``, from the inside corner (``s = 0``) towards the
    outside corner (``s = √2 w``).

    Map the upper half-plane ``t`` to the bend with the two arms at
    ``t = 0`` and ``t = ∞``, the outside corner at ``t = 1`` and the inside
    corner at ``t = -1``:

        dz/dt = (w/π) · sqrt((t + 1)/(t - 1)) / t

    (equal arm widths put the corners at ±1). The current is a source at
    ``t = 0``: ``Ω = (I/π) ln t``, so ``|dΩ/dz| = J0 · |sqrt((t - 1)/(t + 1))|``.
    The diagonal is the unit semicircle ``t = e^{iφ}``, on which
    ``J/J0 = sqrt(tan(φ/2))`` and ``ds = (w/π) sqrt(cot(φ/2)) dφ``. With
    ``v = J/J0`` as the variable this is

        s / w = (4/π) ∫_v^∞ dv' / (1 + v'⁴)

    whose whole length is ``√2`` and which, near the inside corner, gives
    ``J/J0 ≈ (4 w / (3π s))^(1/3)``. Integrated here in ``q = 1/v``.
    """
    q = np.linspace(0.0, 50.0, n)
    f = q * q / (1.0 + q ** 4)
    s = np.concatenate([[0.0], np.cumsum(0.5 * (f[1:] + f[:-1]) * (q[1] - q[0]))])
    with np.errstate(divide="ignore"):
        ratio = 1.0 / q
    return 4.0 / math.pi * s, ratio


def _bend_peak_mean(w: float, area_mm2: float = PEAK_AREA_MM2) -> float:
    """``J / J0`` averaged over the hottest ``area_mm2`` of the exact field
    of the bend: what the report's peak should settle at.

    In the ``t`` plane of :func:`_bend_diagonal` the density is
    ``J/J0 = sqrt(|t - 1| / |t + 1|)`` and a patch ``dA_t`` covers
    ``|dz/dt|² dA_t = (w/π)² |t + 1| / (|t - 1| |t|²) dA_t`` of copper. The
    hot copper is round the inside corner ``t = -1``, so a half disc about
    it is integrated in polar coordinates, the radius on a logarithmic
    scale. Close to the corner this is ``1.2 J(r0)`` with
    ``r0 = sqrt(4 area / 3π)``: the mean of ``r^(-1/3)`` over a 270° sector.
    """
    edges = np.geomspace(1e-9, 0.9, 601)
    rho, drho = np.sqrt(edges[1:] * edges[:-1]), np.diff(edges)
    dphi = math.pi / 300
    phi = (np.arange(300) + 0.5) * dphi
    rr, pp = np.meshgrid(rho, phi, indexing="ij")
    t = -1.0 + rr * np.exp(1j * pp)
    j = np.sqrt(np.abs(t - 1) / np.abs(t + 1))
    cell = ((w / math.pi) ** 2 * np.abs(t + 1) / (np.abs(t - 1) * np.abs(t) ** 2)
            * rr * drho[:, None] * dphi)
    return peak_density(j.ravel(), cell.ravel(), area_mm2)


def right_angle_bend(mesh_size: float | None = None) -> list[Check]:
    """A right-angle bend has no finite peak: the density rises as the
    inverse cube root of the distance to the inside corner. Compared here at
    set distances along the diagonal, as the exponent, and as the report's
    peak, which is a mean over a fixed area and so has a finite answer."""
    w, leg, pad = 4.0, 20.0, 1.0
    shape = shapely.union(box(0, 0, leg, w), box(leg - w, 0, leg, leg))
    lay = layer(shape)
    sol = solve([lay], [drive([(lay, box(0, 0, pad, w))],
                              [(lay, box(leg - w, leg - pad, leg, leg))],
                              I_A)], mesh_size)
    f = sol.faces(0)
    j0 = I_A / (w * T_1OZ_MM)
    s_ref, ratio_ref = _bend_diagonal()
    # The inside corner is at (leg - w, w); the diagonal runs to (leg, 0).
    ix, iy = leg - w, w
    ux, uy = 1 / math.sqrt(2), -1 / math.sqrt(2)
    tag = mesh_label(mesh_size)
    fine = is_fine(mesh_size)
    rows = []
    for frac in (0.1, 0.25, 0.5, 1.0):
        j, px, py = j_near(f, ix + frac * w * ux, iy + frac * w * uy)
        s = ((px - ix) * ux + (py - iy) * uy) / w
        # At the default mesh the two nearest points are within two elements
        # of a singular corner; they are shown, not judged.
        tol = (density_tol(mesh_size, near=True) if fine or frac >= 0.5
               else REPORT_ONLY)
        rows.append(Check(
            GROUP, f"Right-angle bend in a 4 mm trace, {frac * w:g} mm from "
            f"the inside corner, {tag}", j,
            j0 * float(np.interp(s, s_ref, ratio_ref)), "A/mm²", tol))
    if fine:
        # Exponent: slope of log J against log s for triangles close to the
        # diagonal and inside the corner's own field.
        dx, dy = f.xy[:, 0] - ix, f.xy[:, 1] - iy
        along = dx * ux + dy * uy
        across = np.abs(dx * uy - dy * ux)
        sel = (along > 0.03 * w) & (along < 0.15 * w) & (across < 0.3 * along)
        slope = float(np.polyfit(np.log(along[sel]), np.log(f.j[sel]), 1)[0])
        rows.append(Check(GROUP, f"Right-angle bend, exponent of the rise "
                          f"towards the inside corner, {tag}", slope,
                          -1.0 / 3.0, "", 0.03, absolute=True))
    # The report's peak against the same mean of the exact field. At the
    # default mesh the triangle in the corner is larger than the area, so
    # the figure is that one triangle's value: shown, not judged.
    rows.append(Check(GROUP, f"Right-angle bend, the report's peak (mean "
                      f"over the hottest {PEAK_AREA_MM2:g} mm²) over the "
                      f"undisturbed density, {tag}",
                      peak_density(f.j, f.area) / j0, _bend_peak_mean(w), "x",
                      density_tol(mesh_size, near=True) if fine
                      else REPORT_ONLY))
    return rows


CASES = (straight_strip, arc_trace, radial_spreading, wedge, round_hole,
         two_layers_in_parallel, right_angle_bend)


def cases(mesh_size: float | None = None) -> list[Check]:
    rows: list[Check] = []
    for fn in CASES:
        rows.extend(fn(mesh_size))
    return rows

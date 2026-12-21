"""Via current against known answers.

Vias are built through :func:`fypa.altium.loader._coupling_networks`, the
path a real design takes (drill-circle patches, plating by via type, hop
lengths between layer centres). A via's current is read the way the Vias
table reads it: the voltage across the hop over the hop's resistance. It is
also read a second, independent way, as the current the copper delivers to
the via through a closed cut round it (the Current Cut tool's arithmetic).

Sources of the references:

* Ring of equal vias: symmetry.
* Two unequal vias: the Green's function of a disc with its rim held at one
  potential (method of images), which gives the spreading resistance into
  each hole and the coupling between the two, plus the two barrels.
* Ladder: each rung is the barrel plus the constriction into a hole in a
  strip, and each strip segment is shortened by the hole's equipotential
  patch (see :func:`_ladder_reference`). The ladder itself is then solved as
  a resistor network that shares no code with FYPA.
* Via through three layers: Kirchhoff's current law.
"""
from __future__ import annotations

import math

import numpy as np
from shapely.geometry import Point, box

from fypa.altium import loader as L

from .core import (
    RS_1OZ,
    T_1OZ_MM,
    TOL_VIA,
    Check,
    drive,
    layer,
    mesh_label,
    solve,
)

GROUP = "Via current"
I_A = 1.0
PLATING_MM = 0.025
DIELECTRIC_MM = 1.5
TOP, MID, BOTTOM = 1, 2, 32


def _sites(xy_drill, span=(TOP, BOTTOM)):
    return [L._ViaSite(x_mm=x, y_mm=y, span=span, net_index=0,
                       drill_diameter_mm=d, kind="through")
            for x, y, d in xy_drill]


def _board(shapes: dict[int, object]):
    """Layers of net 0 by layer id (1 oz each), and each layer's centre z."""
    ids = sorted(shapes)
    layers = {lid: layer(shapes[lid], f"L{lid}") for lid in ids}
    z = {lid: 0.5 * T_1OZ_MM + i * (T_1OZ_MM + DIELECTRIC_MM)
         for i, lid in enumerate(ids)}
    return layers, z


def _vias(sites, layers, z):
    nets, records = L._coupling_networks(
        sites, {(lid, 0): lay for lid, lay in layers.items()}, z,
        plating_thickness_mm=PLATING_MM)
    return nets, records


def _ring_pad(r_out: float, width: float):
    """A ring pad round a disc of radius ``r_out``, overhanging its edge."""
    return Point(0, 0).buffer(r_out + 0.5, quad_segs=90).difference(
        Point(0, 0).buffer(r_out - width, quad_segs=90))


# ------------------------------------------------------------------ ring

def ring_of_vias(mesh_size: float | None = None) -> list[Check]:
    """Six equal vias on a circle, fed at the centre of one layer and
    collected at the centre of the other: one sixth each."""
    n, r_ring, r_disc, a_pad, drill = 6, 3.0, 8.0, 0.5, 0.3
    disc = Point(0, 0).buffer(r_disc, quad_segs=90)
    layers, z = _board({TOP: disc, BOTTOM: disc})
    xy = [(r_ring * math.cos(2 * math.pi * k / n + 0.3),
           r_ring * math.sin(2 * math.pi * k / n + 0.3)) for k in range(n)]
    nets, records = _vias(_sites([(x, y, drill) for x, y in xy]), layers, z)
    pad = Point(0, 0).buffer(a_pad, quad_segs=32)
    top, bot = layers[TOP], layers[BOTTOM]
    sol = solve([top, bot], nets + [drive([(top, pad)], [(bot, pad)], I_A)],
                mesh_size)
    amps = [(sol.v_at(0, x, y) - sol.v_at(1, x, y)) / rec["resistance_ohm"]
            for (x, y), rec in zip(xy, records)]
    tag = mesh_label(mesh_size)
    rows = [
        Check(GROUP, f"Six vias on a ring, largest, {tag}", max(amps),
              I_A / n, "A", 0.005),
        Check(GROUP, f"Six vias on a ring, smallest, {tag}", min(amps),
              I_A / n, "A", 0.005),
        Check(GROUP, f"Six vias on a ring, sum, {tag}", sum(amps), I_A, "A",
              1e-3),
    ]
    # The same via current read from the copper: what flows in through a
    # closed cut round the via on the layer it is fed from.
    x, y = xy[0]
    rows.append(Check(GROUP, f"Six vias on a ring, one via read from a cut "
                      f"round it in the copper, {tag}",
                      -sol.loop(0, x, y, 0.6), amps[0], "A", 1e-3))
    return rows


# ------------------------------------------------------------------ unequal

def _disc_green(p, q, r0: float) -> float:
    """``ln`` term of the potential at ``p`` from a unit sink at ``q`` in a
    disc of radius ``r0`` whose rim is held at zero: the image of ``q`` is
    at ``r0² q / |q|²``. Multiply by ``Rs / 2π``."""
    px, py = p
    qx, qy = q
    q2 = qx * qx + qy * qy
    ix, iy = r0 * r0 * qx / q2, r0 * r0 * qy / q2
    return math.log(math.hypot(px - ix, py - iy) * math.sqrt(q2)
                    / (r0 * math.hypot(px - qx, py - qy)))


def _unequal_reference(pos, drills, r0: float, r_barrel, rs_top: float,
                       rs_bot: float, current: float = I_A) -> np.ndarray:
    """Currents of two vias in parallel between two discs whose rims (radius
    ``r0``, centred on the origin) are held at one potential, one disc fed and
    the other collected: ``pos`` and ``drills`` of the two vias, each via's
    barrel resistance, and the two layers' sheet resistances.

    On one layer, with the rim at zero, the hole of via i sits at
    ``-(Rs/2π) [I_i g_ii + I_j g_ij]``. A hole's own term is the mean round
    its edge, ``ln((r0² - |q|²) / (r0 a))``; the coupling is the disc's
    Green's function (:func:`_disc_green`). Rim to rim through via i is then
    ``I_i ((Rs_top + Rs_bot) g_ii / 2π + Rb_i) + I_j (Rs_top + Rs_bot) g_ij /
    2π``, and the two paths share one drop."""
    k = (rs_top + rs_bot) / (2 * math.pi)
    g = np.empty((2, 2))
    for i in range(2):
        for j in range(2):
            if i == j:
                q2 = pos[i][0] ** 2 + pos[i][1] ** 2
                g[i, j] = math.log((r0 * r0 - q2) / (r0 * drills[i] / 2))
            else:
                g[i, j] = _disc_green(pos[i], pos[j], r0)
    m = k * g + np.diag(list(r_barrel))
    lhs = np.array([[m[0, 0] - m[1, 0], m[0, 1] - m[1, 1]], [1.0, 1.0]])
    return np.linalg.solve(lhs, np.array([0.0, current]))


def unequal_vias(mesh_size: float | None = None) -> list[Check]:
    """A 0.2 mm and a 0.5 mm via in parallel between two discs, fed at one
    rim and collected at the other. The current divides by each path's
    resistance: its barrel plus the spreading into its hole on both layers,
    less the help each via gets from the other."""
    r_disc, ring, d = 10.5, 0.5, 3.0
    r0 = r_disc - ring                    # where the rim pad begins
    drills = (0.2, 0.5)
    pos = ((-d, 0.0), (d, 0.0))
    disc = Point(0, 0).buffer(r_disc, quad_segs=90)
    layers, z = _board({TOP: disc, BOTTOM: disc})
    nets, records = _vias(
        _sites([(x, y, dr) for (x, y), dr in zip(pos, drills)]), layers, z)
    rim = _ring_pad(r_disc, ring)
    top, bot = layers[TOP], layers[BOTTOM]
    sol = solve([top, bot], nets + [drive([(top, rim)], [(bot, rim)], I_A)],
                mesh_size)
    amps = [(sol.v_at(0, x, y) - sol.v_at(1, x, y)) / rec["resistance_ohm"]
            for (x, y), rec in zip(pos, records)]
    ref = _unequal_reference(pos, drills, r0,
                             [rec["resistance_ohm"] for rec in records],
                             RS_1OZ, RS_1OZ)
    tag = mesh_label(mesh_size)
    return [
        Check(GROUP, f"Unequal vias in parallel, 0.2 mm via, {tag}", amps[0],
              float(ref[0]), "A", TOL_VIA),
        Check(GROUP, f"Unequal vias in parallel, 0.5 mm via, {tag}", amps[1],
              float(ref[1]), "A", TOL_VIA),
        Check(GROUP, f"Unequal vias in parallel, sum, {tag}", sum(amps), I_A,
              "A", 1e-3),
    ]


# ------------------------------------------------------------------ ladder

def _ladder_reference(n: int, pitch: float, width: float, drill: float,
                      r_barrel: float, rs_top: float, rs_bot: float
                      ) -> np.ndarray:
    """Via currents of the ladder for 1 A in at the first rung on the top
    strip and out at the last rung on the bottom strip.

    One via in the middle of a strip of width ``W`` is, by its images in the
    strip's edges, one of a row at pitch ``W``. Split the flow past it into
    the part that goes by and the part that goes in:

    * Going in, half from each side, the hole (radius ``a``) sits
      ``Rs [ln(W / 2πa) / 2π - (π³/36) (a/W)⁴]`` per amp below the
      straight-line potential of the strip extended to the via's position.
      (Source row: ``(Rs/2π) ln|2 sinh(π z/W)|``; the second term is the
      first correction for the hole being a circle and not a point.)
    * Going by, the hole's equipotential patch shortens the strip by ``δ``
      on each side, ``δ = π μ / W`` with ``μ = a² / (1 + (π a/W)²/3)``. (A
      conducting cylinder in a row: ``z - μ (π/W) coth(π z/W)``.)

    Together these are a T at each rung on each layer: ``-Rs δ / W`` in the
    strip on each side and the going-in term plus ``Rs δ/(2W)`` down to the
    hole. The strip between two rungs is then ``Rs (pitch - 2δ) / W`` and a
    rung is the barrel plus both layers' legs. What is left out is of order
    ``(a/W)⁶`` and ``exp(-2π pitch/W)``. An independent solve of the same
    ladder (multipole collocation for the two constants, then a
    finite-difference solve of both layers) gives the same currents to
    1e-5 A.
    """
    a = drill / 2
    mu = a * a / (1.0 + (math.pi * a / width) ** 2 / 3.0)
    delta = math.pi * mu / width
    going_in = (math.log(width / (2 * math.pi * a)) / (2 * math.pi)
                - math.pi ** 3 / 36 * (a / width) ** 4)
    leg = [rs * (going_in + delta / (2 * width)) for rs in (rs_top, rs_bot)]
    rung = r_barrel + leg[0] + leg[1]
    seg = [rs * (pitch - 2 * delta) / width for rs in (rs_top, rs_bot)]

    # Nodes: top T-centres 0..n-1, bottom T-centres n..2n-1.
    size = 2 * n
    gmat = np.zeros((size, size))

    def stamp(i: int, j: int, r: float) -> None:
        c = 1.0 / r
        gmat[i, i] += c
        gmat[j, j] += c
        gmat[i, j] -= c
        gmat[j, i] -= c

    for kk in range(n):
        stamp(kk, n + kk, rung)
        if kk + 1 < n:
            stamp(kk, kk + 1, seg[0])
            stamp(n + kk, n + kk + 1, seg[1])
    rhs = np.zeros(size)
    rhs[0] = I_A
    # Ground the outlet node; its row is replaced.
    out = 2 * n - 1
    gmat[out, :] = 0.0
    gmat[out, out] = 1.0
    v = np.linalg.solve(gmat, rhs)
    return (v[:n] - v[n:]) / rung


def via_ladder(mesh_size: float | None = None) -> list[Check]:
    """Two overlapping strips on two layers joined by a row of vias along
    their length, fed at opposite ends. The end vias carry most of the
    current and the middle ones almost none: adding vias in the middle of a
    long overlap does little."""
    n, pitch, width, drill = 8, 2.5, 1.0, 0.3
    lead, pad = 5.0, 1.0
    x0 = lead
    x_last = x0 + (n - 1) * pitch
    total = x_last + lead
    top_shape = box(0, 0, x_last + pitch, width)
    bot_shape = box(x0 - pitch, 0, total, width)
    layers, z = _board({TOP: top_shape, BOTTOM: bot_shape})
    xy = [(x0 + kk * pitch, width / 2) for kk in range(n)]
    nets, records = _vias(_sites([(x, y, drill) for x, y in xy]), layers, z)
    top, bot = layers[TOP], layers[BOTTOM]
    sol = solve([top, bot], nets + [drive(
        [(top, box(0, 0, pad, width))],
        [(bot, box(total - pad, 0, total, width))], I_A)], mesh_size)
    amps = [(sol.v_at(0, x, y) - sol.v_at(1, x, y)) / rec["resistance_ohm"]
            for (x, y), rec in zip(xy, records)]
    ref = _ladder_reference(n, pitch, width, drill,
                            records[0]["resistance_ohm"], RS_1OZ, RS_1OZ)
    tag = mesh_label(mesh_size)
    rows = []
    for kk in range(n):
        # A via carrying under 2 % of the rail is judged against the rail
        # current, not against its own few milliamps.
        small = ref[kk] < 0.02 * I_A
        rows.append(Check(
            GROUP, f"Ladder of {n} vias, via {kk + 1}, {tag}", amps[kk],
            float(ref[kk]), "A", 0.002 * I_A if small else TOL_VIA,
            absolute=small))
    rows.append(Check(GROUP, f"Ladder of {n} vias, sum, {tag}", sum(amps),
                      I_A, "A", 1e-3))
    return rows


# ------------------------------------------------------------------ three layers

def via_through_three_layers(mesh_size: float | None = None) -> list[Check]:
    """One via joining three layers, 1 A in at the top, 0.4 A taken off at
    the middle layer and 0.6 A at the bottom: the upper hop carries 1 A and
    the lower hop 0.6 A."""
    r_disc, ring, drill = 5.5, 0.5, 0.3
    disc = Point(0, 0).buffer(r_disc, quad_segs=64)
    layers, z = _board({TOP: disc, MID: disc, BOTTOM: disc})
    nets, records = _vias(
        _sites([(0.0, 0.0, drill)], span=(TOP, MID, BOTTOM)), layers, z)
    rim = _ring_pad(r_disc, ring)
    top, mid, bot = layers[TOP], layers[MID], layers[BOTTOM]
    sol = solve([top, mid, bot], nets + [
        drive([(top, rim)], [(mid, rim)], 0.4 * I_A),
        drive([(top, rim)], [(bot, rim)], 0.6 * I_A)], mesh_size)
    index = {TOP: 0, MID: 1, BOTTOM: 2}
    hops = {}
    for rec in records:
        ia, ib = index[rec["layer_a"]], index[rec["layer_b"]]
        hops[(rec["layer_a"], rec["layer_b"])] = (
            sol.v_at(ia, 0.0, 0.0) - sol.v_at(ib, 0.0, 0.0)
        ) / rec["resistance_ohm"]
    tag = mesh_label(mesh_size)
    return [
        Check(GROUP, f"Via through three layers, upper hop, {tag}",
              hops[(TOP, MID)], I_A, "A", 1e-3),
        Check(GROUP, f"Via through three layers, lower hop, {tag}",
              hops[(MID, BOTTOM)], 0.6 * I_A, "A", 1e-3),
    ]


CASES = (ring_of_vias, unequal_vias, via_ladder, via_through_three_layers)


def cases(mesh_size: float | None = None) -> list[Check]:
    rows: list[Check] = []
    for fn in CASES:
        rows.extend(fn(mesh_size))
    return rows

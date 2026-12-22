"""Tier 1 - closed-form mounted-inductance model.

Pure geometry over :class:`~fypa.caploop.identify.CapInstance`; no solve, so
the Capacitors tab can populate on project load. The mounted loop decomposes
per TI SWPA222A §3 / Fig. 6:

* **escape** - from the part's end of each pad over the pad and the copper
  beyond it to the vias, over the nearest reference plane.
* **vias** - the barrels down to the reference cavity, every one coupled to
  every other from their positions. Both terms come from one calculation,
  :func:`fypa.caploop.sheet.sheet_loop_h`, in which the current spreads over
  the pads as it will. Where the copper is of a shape that cannot do,
  :func:`fypa.caploop.partial.mount_loop_h` serves instead, with one straight
  strip to each via. It closes a finite loop over the plane, so the two terms are not
  independent: the via term carries what the loop's ends add or take away.
* **spreading** - a radial closed-form stand-in for the plane-pair term,
  ``L = (μ0 · h_cav / π) · ln(r_far / r_port)``, replaced by the FEM value
  when Tier 2 has run (the closed form knows nothing about splits or
  perforations - that's the whole point of Tier 2).

  Note the ``1/π``, not ``1/2π``: current spreads radially *out* of the cap
  port and converges radially *into* the IC port, so both ports contribute a
  ``ln`` term. This makes the two-port cavity term share the via-pair's
  functional form, as it must - both are the same 2-D Laplace problem with
  two line sources. Validated against the Tier-2 FEM to within 0.5 % on an
  unbroken plane (see tests/test_caploop_tier2.py).

All inputs mm, all outputs henries (GUI converts to nH).
"""

from __future__ import annotations

import dataclasses
import math
from dataclasses import dataclass

from fypa.caploop.constants import MU0_H_PER_MM, CapLoopSettings
from fypa.caploop.identify import BOTTOM_LAYER_ID, CapInstance, EscapeVia
from fypa.caploop.partial import Branch, mount_loop_h
from fypa.caploop.sheet import sheet_loop_h

# Minimum port radius. A port smaller than this is numerically a point
# source (the log singularity swamps the mesh), and no real via cluster is.
_MIN_PORT_RADIUS_MM = 0.15
# acosh(s/2r) needs s > 2r; overlapping barrels are a geometry error, so the
# argument is clamped just above 1 (log-slow region - the exact clamp barely
# moves the result) rather than allowed to NaN.
_MIN_ACOSH_ARG = 1.02


@dataclass(frozen=True, slots=True)
class Tier1Result:
    """Mounted inductance with its per-term breakdown (henries)."""
    total_h: float
    escape_rail_h: float
    escape_return_h: float
    via_loop_h: float
    spread_cf_h: float
    # Effective geometry the terms were evaluated with - surfaced in the
    # table so a surprising L can be traced to its inputs.
    s_mm: float               # rail↔return escape-cluster centroid spacing
    r_eff_mm: float           # mean escape drill radius
    h_via_mm: float           # vertical run, mounting surface → cavity middle
    n_pairs: int
    is_fallback: bool = False
    # False when the escape is one straight strip to each via, which is out by
    # up to 13 %, and not the current's own way over the pads.
    is_spread: bool = False


def via_pair_loop_h(h_mm: float, s_mm: float, r_mm: float) -> float:
    """Loop inductance of one anti-parallel round-barrel pair, a length h of
    a long pair (or of one between two planes)."""
    if h_mm <= 0.0 or r_mm <= 0.0:
        return 0.0
    arg = max(s_mm / (2.0 * r_mm), _MIN_ACOSH_ARG)
    return (MU0_H_PER_MM / math.pi) * h_mm * math.acosh(arg)


def _via_radius(vias: tuple[EscapeVia, ...], settings: CapLoopSettings) -> float:
    """Radius of the disc each via gets in the part's port on the planes."""
    drills = [v.drill_mm for v in vias if v.drill_mm > 0.0]
    r = 0.5 * (max(drills) if drills else 2.0 * _MIN_PORT_RADIUS_MM)
    return r + settings.plane_antipad_clearance_mm


def spreading_closed_form_h(h_cav_mm: float, r_port_mm: float,
                            r_far_mm: float) -> float:
    """Radial spreading between two ports in an unbroken plane-pair cavity.

    Both ports spread radially, hence ``1/π`` rather than ``1/2π`` - see the
    module docstring. Only valid on continuous planes; Tier 2 replaces it.
    """
    if h_cav_mm <= 0.0 or r_port_mm <= 0.0 or r_far_mm <= r_port_mm:
        return 0.0
    return (MU0_H_PER_MM * h_cav_mm / math.pi) \
        * math.log(r_far_mm / r_port_mm)


def _centroid(vias: tuple[EscapeVia, ...]) -> tuple[float, float]:
    return (sum(v.x_mm for v in vias) / len(vias),
            sum(v.y_mm for v in vias) / len(vias))


def _branches(vias: tuple[EscapeVia, ...], end: tuple[float, float],
              pad_width_mm: float, land_apart: bool = False) -> list[Branch]:
    """``land_apart``: the run's width short of the via's land."""
    out = []
    for v in vias:
        width = v.trace_mm if land_apart else v.width_mm
        out.append(Branch(
            entry=v.entry_xy if v.entry_xy is not None else end,
            via=(v.x_mm, v.y_mm, 0.5 * v.drill_mm),
            width_mm=width if width is not None else pad_width_mm))
    return out


def _assumed_body_ends(cap: CapInstance, a: tuple[float, float],
                       b: tuple[float, float], s_mm: float
                       ) -> tuple[tuple[float, float], tuple[float, float]]:
    """Where the part meets its pads when the outlines are not known: the
    shortest escape run in from each via cluster, on the line between them."""
    ux, uy = (b[0] - a[0]) / s_mm, (b[1] - a[1]) / s_mm
    ra = min(min(v.escape_mm for v in cap.vias_rail), 0.5 * s_mm)
    rb = min(min(v.escape_mm for v in cap.vias_return), 0.5 * s_mm)
    return ((a[0] + ux * ra, a[1] + uy * ra), (b[0] - ux * rb, b[1] - uy * rb))


def mounted_inductance(
    cap: CapInstance,
    settings: CapLoopSettings | None = None,
) -> Tier1Result:
    """Tier-1 mounted inductance of one capacitor.

    Every via is taken at its own position with its own drill. Barrels run
    from the mounting surface to the nearer plane of the reference cavity,
    and those of the net on the further plane go on through the gap. The
    current starts at the end of the pad that faces the other pad, spreads over
    the pad and goes on to the vias over the copper's own width. The part between the two pads is
    left out: its ESL is counted elsewhere. ``s_mm``, ``r_eff_mm`` and
    ``n_pairs`` in the result only describe the layout. Degenerate geometry (a
    side with no escape at all, or no reference cavity) can't be modelled by
    the closed forms - those caps get the settings fallback value and
    ``is_fallback`` so the table shows an estimate, not a confident number.
    """
    settings = settings or CapLoopSettings()
    fallback = Tier1Result(
        total_h=settings.fallback_via_loop_nh * 1e-9,
        escape_rail_h=0.0, escape_return_h=0.0,
        via_loop_h=settings.fallback_via_loop_nh * 1e-9,
        spread_cf_h=0.0,
        s_mm=0.0, r_eff_mm=0.0, h_via_mm=0.0, n_pairs=0,
        is_fallback=True,
    )
    if not cap.vias_rail or not cap.vias_return or cap.cavity is None:
        return fallback

    cav = cap.cavity
    cx_rail = _centroid(cap.vias_rail)
    cx_return = _centroid(cap.vias_return)
    s_mm = math.hypot(cx_rail[0] - cx_return[0], cx_rail[1] - cx_return[1])
    all_escapes = cap.vias_rail + cap.vias_return
    r_eff_mm = 0.5 * sum(v.drill_mm for v in all_escapes) / len(all_escapes)
    if s_mm <= 0.0 or r_eff_mm <= 0.0:
        return fallback

    h_via_mm = cav.depth_mm + 0.5 * cav.h_cav_mm
    n_pairs = min(len(cap.vias_rail), len(cap.vias_return))
    # A via with no drill on record takes the mean of the others.
    drills = [v.drill_mm for v in all_escapes if v.drill_mm > 0.0]
    known = sum(drills) / len(drills)
    rail, ret = ([v if v.drill_mm > 0.0
                  else dataclasses.replace(v, drill_mm=known) for v in side]
                 for side in (cap.vias_rail, cap.vias_return))
    ends = cap.body_ends or _assumed_body_ends(cap, cx_rail, cx_return, s_mm)
    body_width = cap.body_width_mm \
        or 0.5 * (cap.pad_width_rail_mm + cap.pad_width_return_mm)
    port = _via_radius(all_escapes, settings)
    crosses = (cav.z_rail_mm > cav.z_return_mm) \
        != (cap.mount_layer_id == BOTTOM_LAYER_ID)
    loop = None
    if cap.pad_outlines is not None and cap.body_ends is not None:
        loop = sheet_loop_h(
            _branches(tuple(rail), ends[0], cap.pad_width_rail_mm, True),
            _branches(tuple(ret), ends[1], cap.pad_width_return_mm, True),
            cap.pad_outlines,
            ([v.land_mm for v in rail], [v.land_mm for v in ret]),
            ends, body_width, cav.depth_mm, cav.h_cav_mm, port, crosses,
            cap.mount_copper_mm, cav.near_copper_mm)
    is_spread = loop is not None
    if loop is None:
        loop = mount_loop_h(
            _branches(tuple(rail), ends[0], cap.pad_width_rail_mm),
            _branches(tuple(ret), ends[1], cap.pad_width_return_mm),
            ends, body_width, cav.depth_mm, cav.h_cav_mm, port, crosses)

    if cap.target_pins:
        tx = sum(p["x_mm"] for p in cap.target_pins) / len(cap.target_pins)
        ty = sum(p["y_mm"] for p in cap.target_pins) / len(cap.target_pins)
        px = 0.5 * (cx_rail[0] + cx_return[0])
        py = 0.5 * (cx_rail[1] + cx_return[1])
        r_far_mm = math.hypot(tx - px, ty - py)
    else:
        r_far_mm = settings.tier1_r_far_default_mm
    spread_cf = spreading_closed_form_h(
        cav.h_cav_mm, max(0.5 * s_mm, r_eff_mm), r_far_mm)

    return Tier1Result(
        total_h=loop.total_h + spread_cf,
        escape_rail_h=loop.escape_rail_h,
        escape_return_h=loop.escape_return_h,
        via_loop_h=loop.via_h,
        spread_cf_h=spread_cf,
        s_mm=s_mm,
        r_eff_mm=r_eff_mm,
        h_via_mm=h_via_mm,
        n_pairs=n_pairs,
        is_spread=is_spread,
    )

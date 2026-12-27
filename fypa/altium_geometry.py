"""Altium copper geometry builder for FYPA.

Consumes an :class:`fypa.altium.extract.ExtractedProject` and produces one
:class:`GeometryLayer` per enabled copper layer. Each layer carries:

* a Shapely ``MultiPolygon`` of all filled copper on that layer
  (tracks ∪ arcs ∪ regions ∪ pads ∪ via barrels). Plated holes stay solid
  copper (see ``_pad_polygon``); only non-plated holes are cut out;
* a ``conductance`` in Siemens computed as
  ``copper_thickness_mm × COPPER_CONDUCTIVITY_S_PER_MM``, matching padne's
  surface-conductivity convention so the geometry can be handed straight to a
  2D Laplace solver.

Units: millimetres everywhere. Conductivity is therefore in S/mm (not S/m).

Geometry rules
--------------
* **Tracks** with ``is_keepout`` are skipped, as are ``is_polygon_outline``
  tracks belonging to a *solid* pour (boundary artwork over the region fill).
  A hatched or outlines-only pour keeps its perimeter - there the tracks are
  the copper. The remaining tracks are buffered LineStrings of half-width
  with round caps.
  Tracks on layer id ``MULTI_LAYER_PAD_LAYER_ID`` (74) with an assigned net
  appear on every enabled **signal** copper layer; internal planes are
  excluded. Unassigned (``NO_NET``) ones are omitted.
* **Arcs** are discretised to a polyline whose chord error is bounded by
  :data:`ARC_CHORD_TOLERANCE_MM`, then buffered with round caps. Multi-layer
  arcs follow the same net-assignment rule as tracks.
* **Regions** (Altium ``Regions6``) are included when ``kind == 0`` (copper),
  not a polygon outline, not a keepout, and not a board cutout. Multi-layer
  regions and fills with an assigned net appear on every enabled signal copper
  layer (internal planes excluded).
* **Pads** on layer id ``MULTI_LAYER_PAD_LAYER_ID`` (74) are through-hole and
  appear on every signal copper layer (a negative plane has no pad copper);
  SMT pads appear only on their assigned layer.
  A plated pad is a solid disc: its hole is not cut out (see
  ``_pad_polygon``).
* **Vias** span the inclusive range ``[layer_start, layer_end]`` along the
  enabled copper stack as a solid disc on each signal layer; the barrel
  itself is the inter-layer resistor the loader adds, landing on the drill
  circle.
* **Plane layers** (``stackup.is_plane``) are flooded with their net's copper
  over the board outline inset by the pullback, less the layer's split lines
  (tracks and arcs drawn on it), less each through feature's flash as
  Altium's plane film draws it from the drilled hole: an antipad, a thermal
  relief, or nothing for a Direct connection (see
  :func:`_plane_sheet_polygon`). A **split** plane (``(Multiple Nets)``, or
  one whose split planes leave part of it uncovered) is flooded area by area,
  each area on the net of the split plane over it, and an area under none is
  no copper (see :func:`_split_plane_regions`).
"""
from __future__ import annotations

import concurrent.futures
import logging
import math
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import chain

import numpy as np
import shapely
import shapely.affinity
import shapely.geometry
import shapely.ops

from fypa import _clipper_fuse
from fypa._pour_repair import is_valid, repair_pour

from fypa.limits import MAX_ARC_STEPS
from fypa.altium.extract import (
    ExtractedProject,
    NO_NET,
    NO_POLYGON,
    PLANE_CONNECT_DIRECT,
    PLANE_CONNECT_NONE,
    PLANE_CONNECT_RELIEF,
    RawArc,
    RawFill,
    RawPad,
    RawRegion,
    RawRegionVertex,
    RawShapeBasedRegion,
    RawTrack,
    RawVia,
    slot_hole_geometry,
)


log = logging.getLogger(__name__)


# FYPA's default copper conductivity at 20 °C: 5.95e4 S/mm (5.95e7 S/m).
# The one place the default is written. Everything a solve starts from is
# derived from it: the command line's module constants (below, and
# fypa.altium.loader.COPPER_RESISTIVITY_OHM_MM for via barrels), the
# viewer's default resistivity (SolveSettings) and the validation
# references. A new default belongs here and nowhere else.
DEFAULT_COPPER_CONDUCTIVITY_S_PER_MM: float = 5.95e4

# The conductivity the next solve uses. Padne's convention: conductivity
# stored in S/mm so that
#   surface_conductance [S] = thickness [mm] × conductivity [S/mm]
# SolveSettings.apply_to_modules overwrites it with the design's own value.
COPPER_CONDUCTIVITY_S_PER_MM: float = DEFAULT_COPPER_CONDUCTIVITY_S_PER_MM

# Per-layer conductivity overrides (S/mm), keyed by Altium layer id. A layer
# missing from the map uses COPPER_CONDUCTIVITY_S_PER_MM. Patched in by
# SolveSettings.apply_to_modules from the Settings tab's per-layer
# resistivity fields; empty means every layer is the same copper.
LAYER_CONDUCTIVITY_S_PER_MM: dict[int, float] = {}


def layer_copper_conductivity(layer_id) -> float:
    """Conductivity (S/mm) the next solve uses for copper layer ``layer_id``."""
    try:
        sigma = float(LAYER_CONDUCTIVITY_S_PER_MM.get(layer_id, 0.0) or 0.0)
    except (TypeError, ValueError):
        sigma = 0.0
    return sigma if sigma > 0.0 else COPPER_CONDUCTIVITY_S_PER_MM

# Copper weight assumed when the Altium stackup carries no thickness for a
# layer. altium_monkey initialises ``copper_thickness`` to 0 mils when the
# .PcbDoc has no COPTHICK field, and a zero thickness means zero sheet
# conductance - an infinitely resistive layer, which shows up downstream as a
# nonsense solve or a ZeroDivisionError building the metadata rather than as
# an obvious "your stackup is missing" error. 35 µm (1 oz) is the overwhelming
# default for signal layers, so substituting it and saying so loudly is far
# more useful than either failing or silently solving an open circuit.
DEFAULT_COPPER_THICKNESS_MM: float = 0.035
# Designators of layers already warned about, so a board missing its whole
# stackup logs once per layer instead of once per (layer, net) bucket.
_thickness_warned: set = set()


def _layer_conductance(stackup) -> float:
    """Sheet conductance (S) for a stackup layer: thickness x conductivity.

    Substitutes :data:`DEFAULT_COPPER_THICKNESS_MM` when the stackup reports
    no usable thickness, warning once per layer. Without this a stackup-less
    board silently produces zero-conductance copper.
    """
    t_mm = float(getattr(stackup, "copper_thickness_mm", 0.0) or 0.0)
    if t_mm <= 0.0:
        key = (getattr(stackup, "layer_id", None), getattr(stackup, "name", ""))
        if key not in _thickness_warned:
            _thickness_warned.add(key)
            log.warning(
                "Layer %s (id %s) has no copper thickness in the Altium "
                "stackup - assuming %.0f um (1 oz). Set the layer's copper "
                "weight in Altium, or override it in Settings > Stackup, "
                "for a correct IR drop.",
                getattr(stackup, "name", "?"),
                getattr(stackup, "layer_id", "?"),
                DEFAULT_COPPER_THICKNESS_MM * 1000.0,
            )
        t_mm = DEFAULT_COPPER_THICKNESS_MM
    return t_mm * layer_copper_conductivity(getattr(stackup, "layer_id", None))


def stackup_layer_name(fem_layer_name: str) -> str:
    """Stackup layer name of a FEM layer. Per-net FEM layers are named
    ``"<stackup name>|<net name>"``; plane / legacy layers carry the stackup
    name alone."""
    return str(fem_layer_name or "").split("|", 1)[0]


def solve_copper_conductivity(metadata: dict | None,
                              layer_name: str | None = None) -> float:
    """Copper conductivity (S/mm) the solve behind ``metadata`` used.

    Read from ``physics_constants`` (written at solve time, so it carries any
    Settings-tab temperature / resistivity override); falls back to the
    current module value for metadata that doesn't record it (Gerber
    imports, old pickles).

    With ``layer_name`` (a stackup or FEM layer name), a per-layer
    resistivity override recorded for that layer wins over the board-wide
    value.
    """
    phys = (metadata or {}).get("physics_constants") or {}
    if layer_name is not None:
        per_layer = phys.get("layer_copper_conductivity_S_per_mm") or {}
        try:
            sigma = float(per_layer.get(stackup_layer_name(layer_name)) or 0.0)
        except (TypeError, ValueError, AttributeError):
            sigma = 0.0
        if sigma > 0.0:
            return sigma
    try:
        sigma = float(phys.get("copper_conductivity_S_per_mm") or 0.0)
    except (TypeError, ValueError):
        sigma = 0.0
    return sigma if sigma > 0.0 else COPPER_CONDUCTIVITY_S_PER_MM


def volume_current_density(sheet_j, conductance: float, sigma: float):
    """Convert sheet current density (A/mm of width) to volume current
    density (A/mm² of cross-section) by dividing by the copper thickness.

    The layer's thickness is ``conductance / sigma`` - exact, since the sheet
    conductance was built as thickness × sigma (including the 1 oz default
    substituted for a stackup with no thickness). Works on scalars and numpy
    arrays; a non-positive conductance gives zero.
    """
    if conductance <= 0.0 or sigma <= 0.0:
        return sheet_j * 0.0
    return sheet_j * (sigma / conductance)

# Altium layer-id sentinels.
MULTI_LAYER_PAD_LAYER_ID: int = 74

# Pad shape codes (altium_monkey.altium_pcb_enums.PadShape).
PAD_SHAPE_CIRCLE: int = 1
PAD_SHAPE_RECTANGLE: int = 2
PAD_SHAPE_OCTAGONAL: int = 3
PAD_SHAPE_ROUNDED_RECTANGLE: int = 4
PAD_SHAPE_CUSTOM: int = 10

# Discretisation tolerances (mm).
ARC_CHORD_TOLERANCE_MM: float = 0.025  # ≈ 1 mil - keeps mesh-quality artifacts below copper width
CIRCLE_RESOLUTION: int = 32             # segments per full circle for round buffers


@dataclass(frozen=True)
class GeometryLayer:
    """One enabled copper layer ready for FEM meshing.

    A GeometryLayer can represent either:

    * **a full physical layer with all nets merged** (``net_index == NO_NET``) -
      legacy single-union geometry, used for quicklook PNGs and as a fallback
      shape lookup; or
    * **one net's copper on one physical layer** (``net_index >= 0``) - used by
      the FEM-facing pipeline so each net is its own electrical conductor and
      cross-net unioning artefacts cannot bleed voltage between rails.

    Conductance is purely a property of the physical layer (thickness ×
    conductivity), independent of which net's copper it carries.
    """

    layer_id: int
    name: str
    shape: shapely.geometry.MultiPolygon
    conductance: float                  # Siemens
    is_plane: bool
    plane_net_index: int                # NO_NET unless ``is_plane``
    net_index: int = NO_NET             # NO_NET = all nets unioned together (legacy)


# --- per-primitive shape helpers ---------------------------------------------

def _track_polygon(t: RawTrack) -> shapely.geometry.Polygon:
    # A zero-length track (a == b) buffers to an EMPTY polygon via LineString,
    # but Altium renders it as a filled copper dot of the track width - and
    # such dots are used to hand-stitch features together, so dropping them
    # loses a connection. Buffer the endpoint as a disc instead.
    if t.a.x == t.b.x and t.a.y == t.b.y:
        return shapely.geometry.Point(t.a.x, t.a.y).buffer(
            t.width_mm / 2.0, quad_segs=CIRCLE_RESOLUTION // 4)
    line = shapely.geometry.LineString([(t.a.x, t.a.y), (t.b.x, t.b.y)])
    # cap_style=1 → round, join_style=1 → round (Shapely 2.x constants).
    return line.buffer(t.width_mm / 2.0, cap_style=1, join_style=1,
                       quad_segs=CIRCLE_RESOLUTION // 4)


def _arc_polyline_points(a: RawArc) -> list[tuple[float, float]]:
    """Discretise an arc to a chord-bounded polyline."""
    sweep = (a.end_angle_deg - a.start_angle_deg) % 360.0
    if sweep == 0.0:
        # Altium repour circles arrive as a 360°-multiple sweep and are meant
        # to be a full disc - but a genuinely degenerate standalone arc
        # (collapsed edit, buggy exporter) also lands here and becomes a full
        # annulus of copper that can short across a clearance. We can't tell
        # the two apart from sweep alone, so keep the (usually-correct) full-
        # circle promotion but log it so the annulus case is diagnosable.
        log.debug(
            "Arc at (%.3f, %.3f) r=%.3f has zero net sweep - promoting to a "
            "full circle (repour convention); verify if unexpected.",
            a.center.x, a.center.y, a.radius_mm,
        )
        sweep = 360.0  # full circle convention used by Altium repour output
    # Maximum sub-angle for a given chord tolerance: 2·acos(1 - tol/r)
    if a.radius_mm <= 0.0:
        return [(a.center.x, a.center.y)]
    cos_arg = max(-1.0, 1.0 - ARC_CHORD_TOLERANCE_MM / a.radius_mm)
    max_step_rad = 2.0 * math.acos(cos_arg)
    if max_step_rad <= 0.0:
        n = max(8, int(round(sweep / 1.0)))
    else:
        n = max(8, int(math.ceil(math.radians(sweep) / max_step_rad)))
    n = min(n, MAX_ARC_STEPS)
    angles = np.linspace(math.radians(a.start_angle_deg),
                         math.radians(a.start_angle_deg + sweep), n + 1)
    # Vectorised trig over the whole angle array - iterating numpy scalars with
    # math.cos/sin in a list comp is ~10× slower for the same float64 values.
    xs = a.center.x + a.radius_mm * np.cos(angles)
    ys = a.center.y + a.radius_mm * np.sin(angles)
    return list(zip(xs.tolist(), ys.tolist()))


def _arc_polygon(a: RawArc) -> shapely.geometry.Polygon:
    pts = _arc_polyline_points(a)
    if len(pts) < 2:
        return shapely.geometry.Polygon()
    line = shapely.geometry.LineString(pts)
    return line.buffer(a.width_mm / 2.0, cap_style=1, join_style=1,
                       quad_segs=CIRCLE_RESOLUTION // 4)


def _shape_based_polygon_indices(proj: ExtractedProject) -> frozenset[int]:
    """Polygon indices already covered by ``ShapeBasedRegions6`` for this
    project. Used to dedupe legacy ``Regions6`` records that modern Altium
    dual-stores in both streams - see :class:`RawRegion.polygon_index`.

    Recomputed per call; ``ExtractedProject`` is a frozen+slots dataclass
    so attribute caching is awkward, and the set is small (one entry per
    polygon, typically < 100)."""
    return frozenset(
        r.polygon_index for r in proj.shape_based_regions
        if r.polygon_index != NO_POLYGON
    )


def _skip_region_as_duplicate(r: RawRegion,
                              sbr_polygon_indices: frozenset[int]) -> bool:
    """Whether ``r`` is the legacy ``Regions6`` copy of a polygon-pour
    region that's also stored - with truer geometry - in
    ``ShapeBasedRegions6``. Drop the legacy copy to avoid double-counting
    copper and to skip the degenerate zero-width sliver records that
    modern Altium tends to emit there."""
    return (r.polygon_index != NO_POLYGON
            and r.polygon_index in sbr_polygon_indices)


def _polygon_from_rings(outline, holes):
    """Construct a polygon with many clearance holes in one GEOS call.

    Keep the regular constructor for small inputs and for malformed rings
    so that diagnostics and rejection of invalid input are unchanged.
    """
    if len(holes) >= 64 and all(len(h) >= 3 for h in holes):
        try:
            ends = np.cumsum([0, len(outline), *map(len, holes)])
            xy = np.fromiter(chain(outline, *holes), dtype=(np.float64, 2),
                             count=int(ends[-1]))
            return shapely.from_ragged_array(
                shapely.GeometryType.POLYGON, xy,
                (ends, np.array([0, len(holes) + 1])))[0]
        except (ValueError, TypeError, shapely.errors.GEOSException):
            pass
    return shapely.geometry.Polygon(outline, holes)


def _region_polygon(
    r: RawRegion,
) -> shapely.geometry.base.BaseGeometry:
    """Build a Shapely (Multi)Polygon from a Regions6 record.

    Same sanitisation flow as :func:`_shape_based_region_polygon` - an
    invalid outline goes through :func:`shapely.make_valid` and only the
    polygonal fragments are kept. Returns an empty polygon for fully
    degenerate input so the caller can drop it. ``make_valid`` is more
    topologically faithful than ``buffer(0)``; the latter could leave
    near-zero-area slivers that the FEM mesher rejects.
    """
    outline = [(p.x, p.y) for p in r.outline]
    holes = [[(p.x, p.y) for p in ring] for ring in r.holes]
    if _shoelace_area(outline) <= 0.0:
        # Zero-area input - Altium emits these as vestigial slivers when a
        # polygon repour encounters near-zero-width clearances. They aren't
        # copper. Skip silently at DEBUG; otherwise every repour pollutes
        # the log with a dozen identical warnings.
        # Guard the eager arg: _summarise_region_input does an O(V) shoelace +
        # bbox + string preview, wasted when DEBUG is off (the common case).
        if log.isEnabledFor(logging.DEBUG):
            log.debug(
                "Region on layer %d dropped (zero raw area). %s",
                r.layer_id, _summarise_region_input(outline, holes),
            )
        return shapely.geometry.Polygon()
    try:
        poly = _polygon_from_rings(outline, holes)
    except Exception as e:
        log.warning(
            "Region on layer %d skipped: Polygon ctor failed (%s). %s",
            r.layer_id, e, _summarise_region_input(outline, holes),
        )
        return shapely.geometry.Polygon()
    if not is_valid(poly):
        try:
            poly = shapely.make_valid(poly)
        except Exception as e:
            log.warning(
                "Region on layer %d skipped: make_valid failed (%s). %s",
                r.layer_id, e,
                _summarise_region_input(outline, holes),
            )
            return shapely.geometry.Polygon()
    poly = _keep_polygonal(poly)
    if poly.is_empty or poly.area <= 0.0:
        log.warning(
            "Region on layer %d dropped: degenerate after sanitisation. "
            "net_index=%s kind=%s polygon_outline=%s keepout=%s cutout=%s %s",
            r.layer_id, r.net_index, r.kind, r.is_polygon_outline,
            r.is_keepout, r.is_board_cutout,
            _summarise_region_input(outline, holes),
        )
        return shapely.geometry.Polygon()
    return poly


def _shoelace_area(outline: list[tuple[float, float]]) -> float:
    """Absolute polygon area from the shoelace formula. Returns 0.0 for
    fewer than 3 vertices or for outlines that collapse to a line.
    Coordinate units are honoured (mm² in / mm² out)."""
    n = len(outline)
    if n < 3:
        return 0.0
    signed_2a = 0.0
    for i in range(n):
        x1, y1 = outline[i]
        x2, y2 = outline[(i + 1) % n]
        signed_2a += x1 * y2 - x2 * y1
    return abs(signed_2a) * 0.5


def _summarise_region_input(
    outline: list[tuple[float, float]],
    holes: list[list[tuple[float, float]]] | None = None,
    arc_count: int | None = None,
) -> str:
    """One-line summary of a region's raw outline for the drop warning.

    Includes vertex count, raw signed area (shoelace, ignores holes - tells
    us if the polygon is collinear or self-cancelling), bbox dimensions,
    a handful of leading vertices, and hole / arc counts when relevant.
    Used by :func:`_region_polygon` and :func:`_shape_based_region_polygon`
    so a drop warning carries enough context to identify the failure mode
    without re-running with the debugger attached."""
    n = len(outline)
    if n == 0:
        return "outline: empty"
    xs = [p[0] for p in outline]
    ys = [p[1] for p in outline]
    bbox_w = max(xs) - min(xs)
    bbox_h = max(ys) - min(ys)
    # Shoelace: signed area * 2. Tells us collinear (~0) vs filled.
    signed_2a = 0.0
    for i in range(n):
        x1, y1 = outline[i]
        x2, y2 = outline[(i + 1) % n]
        signed_2a += x1 * y2 - x2 * y1
    raw_area = abs(signed_2a) * 0.5
    # First few vertices (rounded for readability).
    preview = ", ".join(
        f"({x:.4f},{y:.4f})" for x, y in outline[:min(6, n)]
    )
    suffix = "" if n <= 6 else f", … (+{n - 6} more)"
    parts = [
        f"verts={n}",
        f"area={raw_area:.6g} mm²",
        f"bbox={bbox_w:.4f}×{bbox_h:.4f} mm",
    ]
    if holes:
        parts.append(f"holes={len(holes)}({[len(h) for h in holes]})")
    if arc_count is not None:
        parts.append(f"arcs={arc_count}")
    parts.append(f"head=[{preview}{suffix}]")
    return " ".join(parts)


def _shape_based_outline_points(
    vertices: tuple[RawRegionVertex, ...],
) -> list[tuple[float, float]]:
    """Sample a shape-based region's closed outline into a polyline.

    Each edge runs from ``vertices[i]`` to ``vertices[(i + 1) % n]``. For
    straight edges only the start vertex's position is emitted (the next
    iteration emits the end). For arc edges, intermediate samples are
    inserted between the two endpoints; the number of samples is chosen
    so the chord error stays below :data:`ARC_CHORD_TOLERANCE_MM` - same
    bound the arc primitive uses, so the meshed geometry matches.

    Altium stores the arc's start/end angles in degrees, measured CCW from
    +x about ``vertex.center``, and - like the standalone ``Arcs6`` primitive
    (:func:`_arc_polyline_points`) - the sweep is always CCW: normalise
    ``(end - start) % 360`` into ``[0, 360)``. The previous code took the raw
    signed difference and treated a negative value as a CW sweep, which traced a
    wrap-around corner the long way (e.g. a ``360° → 90°`` rounded corner became
    a 270° arc instead of the intended 90°). Verified on the example corpus:
    every negative raw sweep present was a ``-270°`` that is really a ``+90°``
    CCW corner, and all non-wrapping arcs are already positive, so this only
    corrects the wrap-around case.
    """
    n = len(vertices)
    if n < 3:
        return [(v.pos.x, v.pos.y) for v in vertices]
    pts: list[tuple[float, float]] = []
    for cur in vertices:
        pts.append((cur.pos.x, cur.pos.y))
        if not cur.is_arc or cur.radius_mm <= 0.0:
            continue
        raw_sweep = cur.end_angle_deg - cur.start_angle_deg
        if raw_sweep == 0.0:
            continue  # start == end: degenerate zero-length arc edge
        sweep_deg = raw_sweep % 360.0
        if sweep_deg == 0.0:
            sweep_deg = 360.0  # raw was a non-zero multiple of 360 → full circle
        cos_arg = max(-1.0, 1.0 - ARC_CHORD_TOLERANCE_MM / cur.radius_mm)
        max_step_rad = 2.0 * math.acos(cos_arg)
        sweep_rad = math.radians(sweep_deg)
        if max_step_rad <= 0.0:
            steps = max(8, int(math.ceil(abs(sweep_deg))))
        else:
            steps = max(2, int(math.ceil(abs(sweep_rad) / max_step_rad)))
        steps = min(steps, MAX_ARC_STEPS)
        # Emit ``steps - 1`` intermediate points; the arc's endpoint is
        # contributed as the next vertex's start position so we don't
        # duplicate it here. Vectorised over k - same float64 values as the
        # per-point math.cos/sin loop, ~10× faster on arc-dense pours.
        ks = np.arange(1, steps)
        rads = np.radians(cur.start_angle_deg + sweep_deg * (ks / steps))
        xs = cur.center.x + cur.radius_mm * np.cos(rads)
        ys = cur.center.y + cur.radius_mm * np.sin(rads)
        pts.extend(zip(xs.tolist(), ys.tolist()))
    return pts


def _fill_polygon(f: RawFill) -> shapely.geometry.Polygon | None:
    """Rectangular copper fill, rotated about its geometric centre."""
    x_lo, x_hi = sorted((f.x1_mm, f.x2_mm))
    y_lo, y_hi = sorted((f.y1_mm, f.y2_mm))
    if x_hi - x_lo <= 0.0 or y_hi - y_lo <= 0.0:
        return None
    box = shapely.geometry.box(x_lo, y_lo, x_hi, y_hi)
    if f.rotation_deg:
        cx = 0.5 * (x_lo + x_hi)
        cy = 0.5 * (y_lo + y_hi)
        box = shapely.affinity.rotate(box, f.rotation_deg, origin=(cx, cy))
    return box


def _shape_based_region_polygon(
    r: RawShapeBasedRegion,
) -> shapely.geometry.base.BaseGeometry:
    """Build a Shapely (Multi)Polygon from a shape-based region.

    Discretises any arc edges in the outline. Holes are polylines (Altium's
    ``ShapeBasedRegions6`` stream stores them as straight segments).

    The result is sanitised before returning: an invalid outline (e.g.
    self-intersecting from an off-convention arc sweep, or a degenerate
    sliver) gets run through :func:`shapely.make_valid`, and only the
    polygonal fragments are kept. If nothing polygonal survives, an empty
    polygon is returned so the caller's ``geom.is_empty`` check drops it
    cleanly. Without this guard, a single bad shape-based region can
    propagate through ``unary_union`` and reach the FEM mesher as a
    near-zero-area sliver that ``triangle.triangulate`` rejects with
    "invalid geometry on input".
    """
    outline = _shape_based_outline_points(r.outline)
    holes = [[(p.x, p.y) for p in ring] for ring in r.holes]
    arc_count = sum(1 for v in r.outline if v.is_arc)
    if _shoelace_area(outline) <= 0.0:
        if log.isEnabledFor(logging.DEBUG):
            log.debug(
                "Shape-based region on layer %d dropped (zero raw area). %s",
                r.layer_id, _summarise_region_input(outline, holes, arc_count),
            )
        return shapely.geometry.Polygon()
    try:
        poly = _polygon_from_rings(outline, holes)
    except Exception as e:
        log.warning(
            "Shape-based region on layer %d skipped: Polygon ctor failed "
            "(%s). %s %s",
            r.layer_id, e,
            _summarise_region_input(outline, holes, arc_count),
            _summarise_shape_based_vertices(r.outline),
        )
        return shapely.geometry.Polygon()
    if not is_valid(poly):
        try:
            poly = repair_pour(poly)
        except Exception as e:
            log.warning(
                "Shape-based region on layer %d skipped: make_valid failed "
                "(%s). %s %s",
                r.layer_id, e,
                _summarise_region_input(outline, holes, arc_count),
                _summarise_shape_based_vertices(r.outline),
            )
            return shapely.geometry.Polygon()
    poly = _keep_polygonal(poly)
    if poly.is_empty or poly.area <= 0.0:
        log.warning(
            "Shape-based region on layer %d dropped: degenerate after "
            "sanitisation. net_index=%s kind=%s polygon_outline=%s "
            "keepout=%s cutout=%s %s %s",
            r.layer_id, r.net_index, r.kind, r.is_polygon_outline,
            r.is_keepout, r.is_board_cutout,
            _summarise_region_input(outline, holes, arc_count),
            _summarise_shape_based_vertices(r.outline),
        )
        return shapely.geometry.Polygon()
    return poly


def _shape_based_polygons(regions: list[RawShapeBasedRegion]) -> list:
    """Repair hole-heavy pours concurrently, preserving the primitive order.

    A single invalid pour with thousands of holes can spend seconds in
    GEOS make_valid, which releases the GIL. Start the largest first while
    this thread handles the small shapes. Keep ordinary boards serial.
    """
    large = [i for i, r in enumerate(regions) if len(r.holes) >= 512]
    if not large or len(regions) == 1:
        return [_shape_based_region_polygon(r) for r in regions]
    large.sort(key=lambda i: -len(regions[i].holes))
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(3, len(large))) as pool:
        jobs = {i: pool.submit(_shape_based_region_polygon, regions[i]) for i in large}
        out = [None if i in jobs else _shape_based_region_polygon(r)
               for i, r in enumerate(regions)]
        for i, job in jobs.items():
            out[i] = job.result()
    return out


def _summarise_shape_based_vertices(
    vertices: tuple[RawRegionVertex, ...],
) -> str:
    """Per-vertex summary for the first few entries of a shape-based
    region's raw outline. Surfaces arc parameters (center, radius,
    start/end angles, computed sweep) so a degenerate-arc bug is obvious
    from the log without re-running with a debugger attached."""
    if not vertices:
        return "raw_vertices: empty"
    rows: list[str] = []
    for i, v in enumerate(vertices[:6]):
        if v.is_arc:
            sweep = v.end_angle_deg - v.start_angle_deg
            rows.append(
                f"  v{i}: pos=({v.pos.x:.4f},{v.pos.y:.4f}) ARC "
                f"c=({v.center.x:.4f},{v.center.y:.4f}) r={v.radius_mm:.4f} "
                f"start={v.start_angle_deg:.3f}° end={v.end_angle_deg:.3f}° "
                f"sweep={sweep:.3f}°"
            )
        else:
            rows.append(
                f"  v{i}: pos=({v.pos.x:.4f},{v.pos.y:.4f})"
            )
    if len(vertices) > 6:
        rows.append(f"  … (+{len(vertices) - 6} more)")
    return "raw_vertices:\n" + "\n".join(rows)


def _keep_polygonal(
    geom: shapely.geometry.base.BaseGeometry,
) -> shapely.geometry.base.BaseGeometry:
    """Drop non-areal fragments from ``geom``.

    ``make_valid`` can return a ``GeometryCollection`` mixing Polygons with
    LineStrings or Points (the latter representing collapsed slivers). The
    FEM mesher wants pure polygonal input, so we keep only Polygon /
    MultiPolygon members and union them back together. Returns an empty
    Polygon if nothing polygonal remains.
    """
    if geom.is_empty:
        return geom
    gt = geom.geom_type
    if gt in ("Polygon", "MultiPolygon"):
        return geom
    if gt == "GeometryCollection":
        polys = [g for g in geom.geoms
                 if g.geom_type in ("Polygon", "MultiPolygon")
                 and not g.is_empty]
        if not polys:
            return shapely.geometry.Polygon()
        if len(polys) == 1:
            return polys[0]
        return shapely.ops.unary_union(polys)
    # LineString, Point, MultiLineString, MultiPoint - all non-areal.
    return shapely.geometry.Polygon()


def _pad_layer_geom(p: RawPad, layer_id: int | None
                    ) -> tuple[int, float, float, int]:
    """Resolve ``(shape, width_mm, height_mm, corner_radius_pct)`` for a pad on
    the requested copper layer. ``layer_id is None`` (or a pad with no per-layer
    variations) yields the top-level values, so the simple-pad path is
    unchanged. Pads with an Altium top-mid-bot / full-stack pad stack return the
    layer-specific entry when one was recorded for ``layer_id``."""
    variations = getattr(p, "layer_variations", ())
    if layer_id is not None and variations:
        for (lid, shape, w, h, cr) in variations:
            if lid == layer_id:
                return shape, w, h, cr
    return p.shape, p.width_mm, p.height_mm, getattr(p, 'corner_radius_pct', 0)


def _pad_custom_polygon(p: RawPad, layer_id: int | None
                        ) -> shapely.geometry.base.BaseGeometry | None:
    """A custom pad's own outline on *layer_id* (``None``: the pad's layer,
    the top for a through-hole pad), or None when it has none there. Altium
    keeps a custom pad as a small anchor pad (often 1 mil square) with its
    copper as a region tied to it, so the anchor's size is not the pad's."""
    outlines = getattr(p, "custom_outlines", ())
    if not outlines:
        return None
    want = layer_id
    if want is None:
        want = 1 if p.layer_id == MULTI_LAYER_PAD_LAYER_ID else p.layer_id
    for lid, outline, holes in outlines:
        if lid != want:
            continue
        try:
            poly = shapely.geometry.Polygon(
                [(q.x, q.y) for q in outline],
                [[(q.x, q.y) for q in ring] for ring in holes if len(ring) >= 3])
            if not is_valid(poly):
                poly = shapely.make_valid(poly)
            poly = _keep_polygonal(poly)
        except Exception as e:  # noqa: BLE001 - fall back to the anchor's shape
            log.warning("Custom pad %r: outline on layer %d unusable (%s).",
                        getattr(p, "designator", "?"), lid, e)
            return None
        return None if poly.is_empty or poly.area <= 0.0 else poly
    return None


def _rounded_pad_radius(w: float, h: float, pct: int) -> float:
    short = min(w, h)
    r = (pct / 100.0) * short / 2.0 if pct > 0 else 0.2 * short
    return min(r, short / 2.0)


def custom_pad_size(p: RawPad) -> tuple[float, float] | None:
    """``(width, height)`` of a custom pad's own outline (mm), along the pad's
    axes as ``width_mm`` / ``height_mm`` are; None for any other pad."""
    poly = _pad_custom_polygon(p, None)
    if poly is None:
        return None
    if p.rotation_deg:
        poly = shapely.affinity.rotate(poly, -p.rotation_deg, origin=(p.center.x, p.center.y))
    x0, y0, x1, y1 = poly.bounds
    return x1 - x0, y1 - y0


def _pad_outer_shape(p: RawPad, layer_id: int | None = None
                     ) -> shapely.geometry.Polygon | None:
    """Return the pad's outer copper outline (no drill subtraction yet).

    ``layer_id`` selects the copper layer so pads with a per-layer pad stack
    (different shape / size on different layers) render correctly; ``None``
    uses the top-level (top-layer) values."""
    custom = _pad_custom_polygon(p, layer_id)
    if custom is not None:
        return custom
    cx, cy = p.center.x, p.center.y
    shape, w, h, corner_pct = _pad_layer_geom(p, layer_id)
    if shape == PAD_SHAPE_CIRCLE:
        if w <= 0 or h <= 0:
            return None
        # Altium's "Round" pad is a circle only when width == height. With
        # unequal dimensions it is an oblong / obround (a stadium: a rectangle
        # with fully-rounded semicircular ends of radius min(w, h) / 2). Build
        # it as the core box buffered by that radius - when w == h the box
        # collapses to a point and the buffer yields the plain circle.
        r = min(w, h) / 2.0
        s = shapely.geometry.box(cx - w / 2.0 + r, cy - h / 2.0 + r,
                                 cx + w / 2.0 - r, cy + h / 2.0 - r).buffer(
            r, quad_segs=CIRCLE_RESOLUTION // 4)
        if p.rotation_deg:
            s = shapely.affinity.rotate(s, p.rotation_deg, origin=(cx, cy))
        return s
    if shape == PAD_SHAPE_RECTANGLE:
        if w <= 0 or h <= 0:
            return None
        s = shapely.geometry.box(cx - w / 2.0, cy - h / 2.0,
                                 cx + w / 2.0, cy + h / 2.0)
        if p.rotation_deg:
            s = shapely.affinity.rotate(s, p.rotation_deg, origin=(cx, cy))
        return s
    if shape == PAD_SHAPE_OCTAGONAL:
        if w <= 0 or h <= 0:
            return None
        # Regular octagon inscribed in the w×h box.
        ax, ay = w / 2.0, h / 2.0
        c = min(ax, ay) * (math.sqrt(2.0) - 1.0)  # chamfer length
        pts = [
            (cx - ax + c, cy - ay), (cx + ax - c, cy - ay),
            (cx + ax,     cy - ay + c), (cx + ax,     cy + ay - c),
            (cx + ax - c, cy + ay), (cx - ax + c, cy + ay),
            (cx - ax,     cy + ay - c), (cx - ax,     cy - ay + c),
        ]
        s = shapely.geometry.Polygon(pts)
        if p.rotation_deg:
            s = shapely.affinity.rotate(s, p.rotation_deg, origin=(cx, cy))
        return s
    if shape == PAD_SHAPE_ROUNDED_RECTANGLE:
        if w <= 0 or h <= 0:
            return None
        r = _rounded_pad_radius(w, h, corner_pct)
        s = shapely.geometry.box(cx - w / 2.0 + r, cy - h / 2.0 + r,
                                 cx + w / 2.0 - r, cy + h / 2.0 - r).buffer(
            r, quad_segs=CIRCLE_RESOLUTION // 4)
        if p.rotation_deg:
            s = shapely.affinity.rotate(s, p.rotation_deg, origin=(cx, cy))
        return s
    # A custom pad whose region the reader did not find (its outline is used
    # above when it did), and any other unhandled code, has no primitive
    # geometry, so it can only be approximated by its w×h rectangle. That can
    # be far from the real pad, so name the pad to keep the approximation
    # traceable.
    designator = getattr(p, "designator", "") or "?"
    if shape == PAD_SHAPE_CUSTOM:
        log.warning(
            "Custom-shape pad %r at (%.3f, %.3f) approximated by its %.3f×%.3f "
            "mm bounding rectangle - copper may be overstated.",
            designator, cx, cy, w, h,
        )
    else:
        log.warning(
            "Unhandled pad shape code %d (pad %r) at (%.3f, %.3f) - falling "
            "back to bounding rectangle", shape, designator, cx, cy,
        )
    if w <= 0 or h <= 0:
        return None
    s = shapely.geometry.box(cx - w / 2.0, cy - h / 2.0,
                             cx + w / 2.0, cy + h / 2.0)
    if p.rotation_deg:
        s = shapely.affinity.rotate(s, p.rotation_deg, origin=(cx, cy))
    return s


def _batch_pad_outer_shapes(pads: Sequence[RawPad]) -> list:
    """Equivalent to [_pad_outer_shape(p) for p in pads], in input order.

    The common pad shapes are boxes, sometimes with a round buffer. Batch
    their construction and rotation across pads. Keep the scalar path for
    custom outlines, octagons and unusual shape codes (including warnings).
    """
    regular = (PAD_SHAPE_CIRCLE, PAD_SHAPE_RECTANGLE, PAD_SHAPE_ROUNDED_RECTANGLE)
    out = [None] * len(pads)
    positions = []
    records = []
    rotations = {}
    for i, p in enumerate(pads):
        if p.shape not in regular or getattr(p, "custom_outlines", ()):
            out[i] = _pad_outer_shape(p)
            continue
        w, h = p.width_mm, p.height_mm
        if w <= 0 or h <= 0:
            continue
        if p.shape == PAD_SHAPE_CIRCLE:
            r = min(w, h) / 2.0
        elif p.shape == PAD_SHAPE_ROUNDED_RECTANGLE:
            r = _rounded_pad_radius(w, h, getattr(p, "corner_radius_pct", 0))
        else:
            r = 0.0
        # Match shapely.affinity.rotate, including its near-zero clamp and
        # scalar trig functions. Do the trig once per distinct rotation.
        angle = p.rotation_deg
        if angle not in rotations:
            a = angle * math.pi / 180.0
            co, si = math.cos(a), math.sin(a)
            rotations[angle] = (0.0 if abs(co) < 2.5e-16 else co,
                                0.0 if abs(si) < 2.5e-16 else si)
        co, si = rotations[angle]
        positions.append(i)
        records.append((p.center.x, p.center.y, w, h, r, co, si, angle))

    if not positions:
        return out
    cx, cy, w, h, r, co, si, angle = np.asarray(records, dtype=np.float64).T
    # Same corner order and ring closure as shapely.geometry.box, even
    # when the box collapses to a point or a line before buffering.
    x1, y1 = cx - w / 2.0 + r, cy - h / 2.0 + r
    x2, y2 = cx + w / 2.0 - r, cy + h / 2.0 - r
    corners = np.array([[x2, y1], [x2, y2], [x1, y2], [x1, y1]]).transpose(2, 0, 1)
    shapes = shapely.polygons(corners)
    rounded = r > 0.0
    shapes[rounded] = shapely.buffer(
        shapes[rounded], r[rounded], quad_segs=CIRCLE_RESOLUTION // 4)
    rotate = angle != 0.0
    if np.any(rotate):
        selected = shapes[rotate]
        coords, owners = shapely.get_coordinates(selected, return_index=True)
        idx = np.flatnonzero(rotate)[owners]
        xoff = cx - cx * co + cy * si
        yoff = cy - cx * si - cy * co
        x, y = coords.T
        xp = co[idx] * x - si[idx] * y + xoff[idx]
        yp = si[idx] * x + co[idx] * y + yoff[idx]
        shapes[rotate] = shapely.set_coordinates(selected, np.column_stack((xp, yp)))
    for i, shape in zip(positions, shapes):
        out[i] = shape
    return out


def _pad_polygon(p: RawPad, layer_id: int | None = None
                 ) -> shapely.geometry.Polygon | None:
    # NOTE: We deliberately do NOT subtract the drill hole. A plated through-
    # hole pad has copper continuity across the hole's footprint (the barrel
    # plating fills the hole's cross-section for in-plane current flow). For
    # 2.5D PDN-FEM purposes the pad is one solid copper disc on each layer
    # it touches; the hole becomes a separate inter-layer coupling element
    # injected by fypa.altium.loader.build_problem(). Subtracting the hole would
    # leave a no-copper point at the pad centre - making the FEM unable to
    # attach via-coupling Connections at the via location.
    #
    # ``layer_id`` selects the copper layer so a pad with a per-layer pad stack
    # contributes its layer-specific shape; ``None`` uses the top-level values.
    return _pad_outer_shape(p, layer_id)


def _via_polygon(v: RawVia) -> shapely.geometry.Polygon | None:
    if v.diameter_mm <= 0:
        return None
    # Same reasoning as `_pad_polygon`: do not subtract the drill hole. The
    # plated barrel makes the via a solid copper disc on each layer for the
    # purposes of in-plane FEM; the inter-layer coupling is added separately
    # as a small Resistor network whose ends are drill-circle patches.
    return shapely.geometry.Point(v.center.x, v.center.y).buffer(
        v.diameter_mm / 2.0, quad_segs=CIRCLE_RESOLUTION // 4)


# --- layer assembly -----------------------------------------------------------

def _pad_on_layer(p: RawPad, layer_id: int) -> bool:
    if p.is_through_hole or p.layer_id == MULTI_LAYER_PAD_LAYER_ID:
        return True
    return p.layer_id == layer_id


def _plane_layer_ids(proj: ExtractedProject) -> set[int]:
    return {s.layer_id for s in proj.stackup if s.is_plane}


def _is_multilayer_copper(layer_id: int, net_index: int) -> bool:
    return layer_id == MULTI_LAYER_PAD_LAYER_ID and net_index != NO_NET


def _copper_primitive_on_layer(prim_layer_id: int, target_layer_id: int,
                               net_index: int,
                               plane_layer_ids: set[int] | None = None) -> bool:
    if _is_multilayer_copper(prim_layer_id, net_index):
        return not plane_layer_ids or target_layer_id not in plane_layer_ids
    return prim_layer_id == target_layer_id


def _distribute_to_layers(
    prim_layer_id: int,
    net_index: int,
    geom: shapely.geometry.base.BaseGeometry,
    enabled_layers: list[int],
    add_fn,
    plane_layer_ids: set[int],
) -> None:
    if _is_multilayer_copper(prim_layer_id, net_index):
        for lid in enabled_layers:
            if lid not in plane_layer_ids:
                add_fn(lid, net_index, geom)
    else:
        add_fn(prim_layer_id, net_index, geom)


def _pour_outline_is_artwork(prim: RawTrack | RawArc) -> bool:
    """True when a polygon-pour outline primitive is display-only boundary
    artwork rather than copper.

    For a *solid* pour it is: the poured copper lives in the region fill, and
    including the outline would give a rounded-corner pour a spurious band of
    copper along its border. A hatched (or outlines-only) pour is the opposite
    case - its copper *is* tracks and arcs, and the perimeter Altium flags as
    the polygon outline is the pour's outer conductor. Excluding it dropped
    the border of every hatched pour from the mesh (GitHub issue #41).
    """
    return prim.is_polygon_outline and not prim.polygon_hatched


def _track_is_copper(t: RawTrack, plane_layer_ids: set[int]) -> bool:
    return (not t.is_keepout and not _pour_outline_is_artwork(t)
            and t.width_mm > 0 and t.layer_id not in plane_layer_ids)


def _arc_is_copper(a: RawArc, plane_layer_ids: set[int]) -> bool:
    return (not a.is_keepout and not _pour_outline_is_artwork(a)
            and a.width_mm > 0 and a.layer_id not in plane_layer_ids)


def _region_is_copper(
    r: RawRegion,
    plane_layer_ids: set[int],
    sbr_poly_indices: set[int] | None = None,
) -> bool:
    if r.is_keepout or r.is_polygon_outline or r.is_board_cutout or r.kind != 0:
        return False
    if len(r.outline) < 3 or r.layer_id in plane_layer_ids:
        return False
    if sbr_poly_indices is not None and _skip_region_as_duplicate(r, sbr_poly_indices):
        return False
    return True


def _shape_based_region_is_copper(
    r: RawShapeBasedRegion, plane_layer_ids: set[int],
) -> bool:
    if r.is_keepout or r.is_polygon_outline or r.is_board_cutout or r.kind != 0:
        return False
    if len(r.outline) < 3 or r.layer_id in plane_layer_ids:
        return False
    return True


def _fill_is_copper(f: RawFill, plane_layer_ids: set[int]) -> bool:
    return not f.is_keepout and f.layer_id not in plane_layer_ids


def _via_on_layer(v: RawVia, layer_id: int, enabled: list[int],
                  pos: dict[int, int] | None = None) -> bool:
    """Whether via ``v``'s barrel spans ``layer_id`` in the enabled stack
    and connects to it (``layer_id`` not in ``v.unconnected_layer_ids``).

    ``pos`` is an optional ``{layer_id: position}`` map; pass it (built once by
    the caller) to avoid three O(L) ``enabled.index(...)`` scans per via - this
    function is called per via × per layer, so the scans were O(vias × L²)."""
    if pos is None:
        pos = {lid: i for i, lid in enumerate(enabled)}
    i_layer = pos.get(layer_id)
    i_a = pos.get(v.layer_start)
    i_b = pos.get(v.layer_end)
    if i_layer is None or i_a is None or i_b is None:
        return False
    lo, hi = (i_a, i_b) if i_a <= i_b else (i_b, i_a)
    if not lo <= i_layer <= hi:
        return False
    # A layer whose copper is cleared back from the hole (Gerber import:
    # no copper at the drill wall) isn't connected - no pad disc there.
    return layer_id not in getattr(v, "unconnected_layer_ids", ())


def _ensure_multipolygon(geom) -> shapely.geometry.MultiPolygon:
    if geom.is_empty:
        return shapely.geometry.MultiPolygon()
    if geom.geom_type == "Polygon":
        return shapely.geometry.MultiPolygon([geom])
    if geom.geom_type == "MultiPolygon":
        return geom
    # GeometryCollection - keep only the polygonal pieces.
    polys = [g for g in getattr(geom, "geoms", []) if g.geom_type == "Polygon"]
    return shapely.geometry.MultiPolygon(polys)


# Cache of {net_name: first_index} for the most recent project. Bounded to one
# entry (cleared on a new project), keyed by id() with an identity re-check so a
# recycled id can never return a stale map. ExtractedProject is frozen+slots so
# the cache can't live on the object itself.
_net_name_index_cache: dict[int, tuple[ExtractedProject, dict[str, int]]] = {}


def _net_index_by_name(proj: ExtractedProject, name: str | None) -> int:
    """Index of the first net named ``name`` (case-sensitive, matching the old
    linear scan), or ``NO_NET``. Cached per project so repeated lookups across
    plane / sheet builds are O(1) instead of O(nets) each."""
    if not name:
        return NO_NET
    entry = _net_name_index_cache.get(id(proj))
    if entry is None or entry[0] is not proj:
        name_to_index: dict[str, int] = {}
        for i, net in enumerate(proj.nets):
            name_to_index.setdefault(net.name, i)  # first index wins, as before
        # Use the local entry even if a concurrent layer build for a
        # different project replaces the cache before we return.
        entry = (proj, name_to_index)
        _net_name_index_cache.clear()  # keep only the current project
        _net_name_index_cache[id(proj)] = entry
    return entry[1].get(name, NO_NET)


# A through hole as Altium's plane film draws around it, in mm:
# ("disk", cx, cy, radius), or ("capsule" | "rect", cx, cy, length, width,
# rotation_deg) for a slot / a rectangular hole (length along the rotated x).
_HoleSpec = tuple


def _hole_spec(feature: RawPad | RawVia) -> _HoleSpec:
    """The drilled hole of a via or through pad (a plated hole's drill, which
    is what Altium grows a plane's antipad and relief from - never the pad's
    copper, which a negative plane does not have)."""
    cx, cy = feature.center.x, feature.center.y
    if isinstance(feature, RawVia):
        return ("disk", cx, cy, max(float(feature.hole_diameter_mm), 0.0) / 2.0)
    slot = slot_hole_geometry(feature)
    if slot is None:
        return ("disk", cx, cy, max(float(feature.hole_mm), 0.0) / 2.0)
    kind, length, width, rot = slot
    return ("capsule" if kind == "obround" else "rect", cx, cy, length, width, rot)


def _hole_extent(spec: _HoleSpec) -> float:
    """Distance from the hole's centre to its farthest point."""
    if spec[0] == "disk":
        return spec[3]
    _k, _x, _y, length, width, _r = spec
    return length / 2.0 if spec[0] == "capsule" else math.hypot(length, width) / 2.0


def _hole_grown(spec: _HoleSpec, d: float) -> shapely.geometry.base.BaseGeometry:
    """The hole grown by ``d`` on every side, as Altium sizes a plane void: a
    disk, a slot's capsule, or a rectangle (square corners)."""
    if spec[0] == "disk":
        _k, cx, cy, r = spec
        if r + d <= 0.0:
            return shapely.geometry.Polygon()
        return shapely.geometry.Point(cx, cy).buffer(
            r + d, quad_segs=CIRCLE_RESOLUTION // 4)
    kind, cx, cy, length, width, rot = spec
    if kind == "capsule":
        half = max(length - width, 0.0) / 2.0
        a = math.radians(rot)
        dx, dy = half * math.cos(a), half * math.sin(a)
        return shapely.geometry.LineString(
            [(cx - dx, cy - dy), (cx + dx, cy + dy)]).buffer(
            width / 2.0 + d, quad_segs=CIRCLE_RESOLUTION // 4)
    hw, hh = length / 2.0 + d, width / 2.0 + d
    box = shapely.geometry.box(-hw, -hh, hw, hh)
    return shapely.affinity.translate(
        shapely.affinity.rotate(box, rot, origin=(0.0, 0.0)), cx, cy)


# Altium's slot relief conductors: (cap: -1 back / +1 front, angle to the
# slot axis); four entries use all four, any other count the first two.
_SLOT_SPOKES: tuple[tuple[int, float], ...] = (
    (-1, 225.0), (1, 45.0), (-1, 135.0), (1, -45.0))


def _spoke(x0: float, y0: float, angle_deg: float, start: float, end: float,
           width: float) -> shapely.geometry.base.BaseGeometry:
    a = math.radians(angle_deg)
    ux, uy = math.cos(a), math.sin(a)
    return shapely.geometry.LineString(
        [(x0 + start * ux, y0 + start * uy), (x0 + end * ux, y0 + end * uy)]
    ).buffer(width / 2.0, cap_style="flat")


def _relief_cut(spec: _HoleSpec, expansion: float, air_gap: float,
                conductor: float, entries: int
                ) -> shapely.geometry.base.BaseGeometry:
    """The copper a thermal relief removes from a plane, as Altium's plane
    film flashes it: the hole grown by ``expansion + air_gap``, less the hole
    grown by ``expansion`` (kept as copper round the barrel) and less the
    ``conductor``-wide spokes across the gap.

    Spokes as Altium draws them: for a round hole two conductors through the
    centre at 45 and 135 degrees for four entries, one at 45 degrees for any
    other count; for a slot each conductor leaves a cap centre at 45 degrees
    to the axis (:data:`_SLOT_SPOKES`); for a rectangular hole they run along
    the void's diagonals."""
    void = _hole_grown(spec, expansion + air_gap)
    core = _hole_grown(spec, expansion)
    four = entries == 4
    spokes: list[shapely.geometry.base.BaseGeometry] = []
    if conductor > 0.0:
        if spec[0] == "disk":
            _k, cx, cy, r = spec
            reach = r + expansion + air_gap
            for ang in ((45.0, 135.0) if four else (45.0,)):
                spokes.append(_spoke(cx, cy, ang, -reach, reach, conductor))
        elif spec[0] == "capsule":
            _k, cx, cy, length, width, rot = spec
            reach = width / 2.0 + expansion + air_gap
            half = max(length - width, 0.0) / 2.0
            a = math.radians(rot)
            for side, ang in (_SLOT_SPOKES if four else _SLOT_SPOKES[:2]):
                spokes.append(_spoke(cx + side * half * math.cos(a),
                                     cy + side * half * math.sin(a),
                                     rot + ang, 0.0, reach, conductor))
        else:
            _k, cx, cy, length, width, rot = spec
            w = length + 2.0 * (expansion + air_gap)
            h = width + 2.0 * (expansion + air_gap)
            reach = math.hypot(w, h) / 2.0
            diag = math.degrees(math.atan2(h, w))
            for ang in ((diag, 180.0 - diag) if four else (diag,)):
                spokes.append(_spoke(cx, cy, rot + ang, -reach, reach, conductor))
    keep = shapely.ops.unary_union([core, *spokes]) if spokes else core
    return void.difference(keep)


class _ThroughFeatureCache:
    """Every through feature's drilled hole (:func:`_hole_spec`), computed once
    and reused across every plane layer (``_plane_sheet_polygon`` is called
    per plane). A hole does not depend on the layer; only a via's
    *membership* (``_via_on_layer``) does. Read-only after construction -
    safe to share across the per-layer thread pool in
    :func:`build_layer_geometries`."""

    __slots__ = ("pad_holes", "via_holes")

    def __init__(self, proj: ExtractedProject) -> None:
        self.pad_holes: list[tuple[RawPad, _HoleSpec]] = [
            (p, _hole_spec(p)) for p in proj.pads
            if p.is_through_hole or p.layer_id == MULTI_LAYER_PAD_LAYER_ID]
        self.via_holes: list[tuple[RawVia, _HoleSpec]] = [
            (v, _hole_spec(v)) for v in proj.vias]


class _MultilayerCopperCache:
    """Pre-buffered polygons for layer-74 copper primitives with an assigned net.

    Built once by :func:`build_layer_geometries` and shared across every
    per-layer call so multilayer tracks / arcs are not re-buffered once per
    physical layer."""

    __slots__ = ("track_polys", "arc_polys", "region_polys", "sbr_polys",
                 "fill_polys")

    def __init__(self, proj: ExtractedProject) -> None:
        plane_layer_ids = _plane_layer_ids(proj)
        ml_tracks = [
            t for t in proj.tracks
            if _is_multilayer_copper(t.layer_id, t.net_index)
            and _track_is_copper(t, plane_layer_ids)
        ]
        self.track_polys = list(zip(ml_tracks, _batch_buffer_tracks(ml_tracks)))

        ml_arcs = [
            a for a in proj.arcs
            if _is_multilayer_copper(a.layer_id, a.net_index)
            and _arc_is_copper(a, plane_layer_ids)
        ]
        self.arc_polys = list(zip(ml_arcs, _batch_buffer_arcs(ml_arcs)))

        sbr_poly_indices = _shape_based_polygon_indices(proj)
        self.region_polys: list[tuple[RawRegion, shapely.geometry.base.BaseGeometry]] = []
        for r in proj.regions:
            if not _is_multilayer_copper(r.layer_id, r.net_index):
                continue
            if not _region_is_copper(r, plane_layer_ids, sbr_poly_indices):
                continue
            poly = _region_polygon(r)
            if not poly.is_empty:
                self.region_polys.append((r, poly))

        self.sbr_polys: list[tuple[RawShapeBasedRegion,
                                    shapely.geometry.base.BaseGeometry]] = []
        for r in proj.shape_based_regions:
            if not _is_multilayer_copper(r.layer_id, r.net_index):
                continue
            if not _shape_based_region_is_copper(r, plane_layer_ids):
                continue
            poly = _shape_based_region_polygon(r)
            if not poly.is_empty:
                self.sbr_polys.append((r, poly))

        self.fill_polys: list[tuple[RawFill, shapely.geometry.base.BaseGeometry]] = []
        for f in proj.fills:
            if not _is_multilayer_copper(f.layer_id, f.net_index):
                continue
            if not _fill_is_copper(f, plane_layer_ids):
                continue
            poly = _fill_polygon(f)
            if poly is not None and not poly.is_empty:
                self.fill_polys.append((f, poly))


def _through_features_on_layer(
    proj: ExtractedProject, layer_id: int, enabled_layers: list[int],
    cache: _ThroughFeatureCache | None = None,
) -> list[tuple[_HoleSpec, int, RawPad | RawVia]]:
    """Every through feature (through-hole / multi-layer pad, and via barrel)
    crossing ``layer_id``, as ``(drilled hole, net, the pad / via itself)``.
    Pads in ``proj.pads`` order, then vias in ``proj.vias`` order."""
    if cache is None:
        cache = _ThroughFeatureCache(proj)
    feats: list[tuple[_HoleSpec, int, RawPad | RawVia]] = [
        (spec, p.net_index, p) for p, spec in cache.pad_holes]
    enabled_pos = {lid: i for i, lid in enumerate(enabled_layers)}
    for v, spec in cache.via_holes:
        if _via_on_layer(v, layer_id, enabled_layers, enabled_pos):
            feats.append((spec, v.net_index, v))
    return feats


def _hole_plane_connect(
    feature: RawPad | RawVia, proj: ExtractedProject,
) -> tuple[int, float, float, int, float, float]:
    """``(style, air_gap_mm, conductor_mm, entries, expansion_mm,
    clearance_mm)`` for a through feature on a plane: its own PlaneConnect /
    PlaneClearance outcome (``RawVia.plane_*`` / ``RawPad.plane_*``), each
    value it does not know taken from the board-wide ones on ``proj``. A
    feature with no style of its own (another importer, a What-If via on a
    board without per-hole styles) gets a relief, as Altium's default
    PlaneConnect rule gives."""
    style = int(getattr(feature, "plane_connect", PLANE_CONNECT_RELIEF))
    if style not in (PLANE_CONNECT_NONE, PLANE_CONNECT_RELIEF, PLANE_CONNECT_DIRECT):
        style = PLANE_CONNECT_RELIEF

    def own(name: str, default: float) -> float:
        v = float(getattr(feature, name, 0.0) or 0.0)
        return v if v > 0.0 else float(default)

    entries = int(getattr(feature, "plane_relief_entries", 0) or 0)
    return (style,
            own("plane_relief_air_gap_mm", proj.plane_relief_air_gap_mm),
            own("plane_relief_conductor_mm", proj.plane_relief_conductor_width_mm),
            entries if entries > 0 else int(proj.plane_relief_entries),
            own("plane_relief_expansion_mm",
                getattr(proj, "plane_relief_expansion_mm", 0.508)),
            own("plane_clearance_mm", proj.plane_clearance_mm))


# Altium saves a plane layer's edge primitives (the tracks and arcs along the
# board outline, twice the pullback wide) under this polygon index. Its film
# draws the pullback from the outline itself, so they clear nothing more.
PLANE_OUTLINE_POLYGON_INDEX = 0xFFFE


def _plane_layer_clears(proj: ExtractedProject, layer_id: int
                        ) -> list[shapely.geometry.base.BaseGeometry]:
    """What a plane layer's own split lines clear: the tracks and arcs drawn
    on the plane layer, each a gap of its own width on Altium's negative
    film. Keepouts and the board-edge primitives clear nothing."""
    def keep(p) -> bool:
        return (p.layer_id == layer_id and not p.is_keepout and p.width_mm > 0
                and getattr(p, "polygon_index", NO_POLYGON)
                != PLANE_OUTLINE_POLYGON_INDEX)

    return (_batch_buffer_tracks([t for t in proj.tracks if keep(t)])
            + _batch_buffer_arcs([a for a in proj.arcs if keep(a)]))


def _plane_base(proj: ExtractedProject, stackup
                ) -> shapely.geometry.base.BaseGeometry | None:
    """A plane layer's film before any hole: the board outline inset by the
    plane's pullback, less the layer's split lines. None when the project
    carries no usable board outline."""
    pts = proj.board_outline
    if len(pts) < 3:
        return None
    try:
        base: shapely.geometry.base.BaseGeometry = shapely.geometry.Polygon(
            [(p.x, p.y) for p in pts])
    except Exception as e:  # pragma: no cover - defensive
        log.warning("Plane sheet skipped: board-outline Polygon ctor failed (%s)", e)
        return None
    if not base.is_empty and not is_valid(base):
        base = shapely.make_valid(base)

    pullback = float(getattr(stackup, "plane_pullback_mm", 0.0) or 0.0)
    if pullback > 0.0:
        base = base.buffer(-pullback, join_style="mitre")
    clears = _plane_layer_clears(proj, stackup.layer_id)
    if clears and not base.is_empty:
        base = base.difference(shapely.ops.unary_union(clears))
    return base


def _plane_sheet_polygon(
    proj: ExtractedProject,
    stackup,
    enabled_layers: list[int],
    through_cache: _ThroughFeatureCache | None = None,
    net_index: int | None = None,
    region: shapely.geometry.base.BaseGeometry | None = None,
) -> shapely.geometry.base.BaseGeometry | None:
    """Negative-copper sheet for one internal plane.

    ``region`` / ``net_index`` build one region of a split plane: the sheet is
    confined to ``region`` (relief spokes too, so none crosses a split line)
    and ``net_index`` decides which through features are same-net. Without
    them the whole plane is flooded on the stackup's plane net.

    Built as Altium's negative plane film: the board outline inset by the
    plane's pullback, less what each through feature's flash removes, all
    grown from the feature's DRILLED hole (a negative plane has no pad
    copper). A foreign-net feature, or a same-net one whose PlaneConnect style
    is NoConnect, removes its antipad: the hole grown by its PlaneClearance.
    A same-net Relief feature removes its relief (:func:`_relief_cut`): the
    hole grown by expansion + air gap, less the hole grown by the expansion
    and the spokes. A same-net Direct feature removes nothing.

    Returns None when the project carries no usable board outline.
    """
    base = _plane_base(proj, stackup)
    if base is None:
        return None
    if region is not None:
        base = base.intersection(region)
    if base.is_empty:
        return None

    if net_index is None:
        net_index = _net_index_by_name(proj, stackup.plane_net_name)
    # Each feature's cut, as its flash on Altium's plane film. Round holes
    # (nearly all) are batched into array-form shapely calls; slots and
    # rectangular holes go one by one through _relief_cut / _hole_grown.
    feats = _through_features_on_layer(
        proj, stackup.layer_id, enabled_layers, through_cache)
    params = [
        _hole_plane_connect(src, proj) for _spec, _n, src in feats]
    if region is not None and feats:
        # One region of a split plane: a feature whose cut cannot reach the
        # region changes nothing in it, so skip the rest of the board.
        reach = np.array([
            _hole_extent(spec) + max(pr[5], pr[4] + pr[1])
            for (spec, _n, _s), pr in zip(feats, params)], dtype=np.float64)
        centres = shapely.points(
            np.array([(spec[1], spec[2]) for spec, _n, _s in feats]))
        near = shapely.dwithin(centres, base, reach + 1e-3)
        feats = [ft for ft, keep in zip(feats, near) if keep]
        params = [pr for pr, keep in zip(params, near) if keep]

    cuts: list[shapely.geometry.base.BaseGeometry] = []
    antipad_xy: list[tuple[float, float]] = []
    antipad_r: list[float] = []
    relief_rows: list[tuple[float, float, float, float, float, float, int]] = []
    for (spec, fnet, _src), pr in zip(feats, params):
        style, ag, cw, n, expansion, clearance = pr
        if not (net_index != NO_NET and fnet == net_index):
            style = PLANE_CONNECT_NONE      # another net's hole: antipad
        if style == PLANE_CONNECT_DIRECT:
            continue                        # joined solid: nothing removed
        if style == PLANE_CONNECT_RELIEF:
            if spec[0] == "disk":
                relief_rows.append((spec[1], spec[2], spec[3], expansion, ag, cw, n))
            else:
                cuts.append(_relief_cut(spec, expansion, ag, cw, n))
        elif spec[0] == "disk":
            antipad_xy.append((spec[1], spec[2]))
            antipad_r.append(spec[3] + clearance)
        else:
            cuts.append(_hole_grown(spec, clearance))
    if antipad_xy:
        cuts.extend(shapely.buffer(
            shapely.points(np.array(antipad_xy)), np.array(antipad_r),
            quad_segs=CIRCLE_RESOLUTION // 4).tolist())
    if relief_rows:
        rows = np.array([r[:6] for r in relief_rows], dtype=np.float64)
        four = np.array([r[6] == 4 for r in relief_rows])
        cx, cy, r, ex, ag, cw = rows.T
        pts = shapely.points(rows[:, :2])
        voids = shapely.buffer(pts, r + ex + ag, quad_segs=CIRCLE_RESOLUTION // 4)
        cores = shapely.buffer(pts, r + ex, quad_segs=CIRCLE_RESOLUTION // 4)
        reach = (r + ex + ag) / math.sqrt(2.0)

        def spokes(sign: float):
            lines = shapely.linestrings(np.stack([
                np.column_stack((cx - reach, cy - sign * reach)),
                np.column_stack((cx + reach, cy + sign * reach))], axis=1))
            return shapely.buffer(lines, cw / 2.0, cap_style="flat")

        keep = shapely.union(cores, spokes(1.0))                  # 45 degrees
        if four.any():
            keep[four] = shapely.union(keep[four], spokes(-1.0)[four])  # 135
        no_spoke = cw <= 0.0
        if no_spoke.any():
            keep[no_spoke] = cores[no_spoke]
        cuts.extend(shapely.difference(voids, keep).tolist())

    # Physical cuts that remove plane copper regardless of net: board cutouts
    # (a plane can't conduct across a milled slot / internal cutout) and the
    # bores of non-plated through-holes (a drilled hole with no plated barrel).
    # A relief's spokes are kept out of its own cut only, so nothing here can
    # fill these back in.
    plane_lid = stackup.layer_id
    extra_cuts: list[shapely.geometry.base.BaseGeometry] = []
    for r in proj.regions:
        if getattr(r, "is_board_cutout", False) and len(r.outline) >= 3:
            poly = _region_polygon(r)
            if poly is not None and not poly.is_empty:
                extra_cuts.append(poly)
    for r in proj.shape_based_regions:
        if getattr(r, "is_board_cutout", False) and len(r.outline) >= 3:
            poly = _shape_based_region_polygon(r)
            if poly is not None and not poly.is_empty:
                extra_cuts.append(poly)
    for p in proj.pads:
        if (p.is_through_hole and not getattr(p, "is_plated", True)
                and getattr(p, "hole_mm", 0.0) > 0.0):
            extra_cuts.append(
                shapely.geometry.Point(p.center.x, p.center.y).buffer(
                    p.hole_mm / 2.0, quad_segs=CIRCLE_RESOLUTION // 4))

    # Split-plane detection: a plane layer carrying *copper* regions on a net
    # other than its own means the artwork splits the layer between multiple
    # nets - which this single-net flood model can't represent (the other
    # net's copper is missing). Altium stores split-plane copper as filled
    # Regions6 (`proj.regions`, net inherited from the parent Polygons6),
    # NOT only as ShapeBasedRegions - the previous check looked at the SBR
    # stream alone and so never fired on the common case. Scan BOTH streams
    # and name the foreign nets so the warning is actionable.
    #
    # NB this only WARNS; it does not yet re-model the split geometry
    # (subtract each foreign region from the primary flood and synthesise a
    # per-net sub-plane). That geometry change is golden-affecting and needs a
    # corpus split-plane board to validate the region→net mapping and the
    # flood subtraction; it is deliberately deferred rather than shipped blind.
    foreign_net_names: set[str] = set()
    for stream in ((proj.regions, proj.shape_based_regions)
                   if region is None else ()):
        for r in stream:
            if (r.layer_id == plane_lid and r.kind == 0 and not r.is_keepout
                    and not getattr(r, "is_polygon_outline", False)
                    and not getattr(r, "is_board_cutout", False)
                    and r.net_index not in (NO_NET, net_index)):
                if 0 <= r.net_index < len(proj.nets):
                    foreign_net_names.add(proj.nets[r.net_index].name)
                else:
                    foreign_net_names.add(f"#{r.net_index}")
    if foreign_net_names:
        log.warning(
            "Plane layer %d (net %r) carries copper on other net(s) %s - this "
            "is a SPLIT plane. FYPA models it as a single %r flood, so the "
            "other net(s)' copper on this layer is NOT represented and their "
            "return-path resistance will be overstated. Split the plane into "
            "separate nets in Altium, or treat these rails' results with "
            "caution.", plane_lid, stackup.plane_net_name,
            ", ".join(sorted(foreign_net_names)), stackup.plane_net_name)

    sheet = base
    if cuts:
        sheet = sheet.difference(shapely.ops.unary_union(cuts))
    if extra_cuts:
        sheet = sheet.difference(shapely.ops.unary_union(extra_cuts))
    if not sheet.is_empty and not is_valid(sheet):
        sheet = shapely.make_valid(sheet)

    mp = _ensure_multipolygon(sheet)
    return mp if not mp.is_empty else None


def _split_plane_records(proj: ExtractedProject, stackup) -> list:
    """The split-plane regions saved on a plane layer."""
    return [sp for sp in getattr(proj, "split_planes", ())
            if sp.layer_id == stackup.layer_id]


# A film area this small (mm²) under a split plane is round-off, not cover.
_SPLIT_COVER_MM2 = 1e-6

# {id(proj): (proj, {layer_id: regions})} for the most recent project, as
# _net_name_index_cache: _plane_nets asks for the same layer many times.
_split_regions_cache: dict[
    int, tuple[ExtractedProject,
               dict[int, dict[int, shapely.geometry.base.BaseGeometry]]]] = {}


def _split_plane_regions(
    proj: ExtractedProject, stackup,
) -> dict[int, shapely.geometry.base.BaseGeometry]:
    """Per-net copper area of a split plane layer, before anti-pads; empty
    when the layer is flooded whole on its own net.

    Altium's film is the board inset by the pullback, less the layer's split
    lines; each separate area of it takes the net of the split plane saved
    over it, and an area no split plane covers is no copper. The saved
    outlines sit a little inside the film's edges (0.0968 mil inside the
    pullback on one board), so they say which net an area carries, not where
    its copper ends. An area that more than one split plane covers (a file
    whose split lines are not saved) keeps the old reading: each net its own
    outline, a point belonging to the smallest that contains it (an island
    drawn inside a larger region is cut out of it). A layer whose every area
    is its own net's is flooded whole."""
    entry = _split_regions_cache.get(id(proj))
    if entry is None or entry[0] is not proj:
        entry = (proj, {})
        _split_regions_cache.clear()          # keep only the current project
        _split_regions_cache[id(proj)] = entry
    found = entry[1].get(stackup.layer_id)
    if found is None:
        found = _split_plane_regions_uncached(proj, stackup)
        entry[1][stackup.layer_id] = found
    return found


def _split_plane_regions_uncached(
    proj: ExtractedProject, stackup,
) -> dict[int, shapely.geometry.base.BaseGeometry]:
    recs = _split_plane_records(proj, stackup)
    if not recs:
        return {}
    own = _net_index_by_name(proj, stackup.plane_net_name)
    claimed = _claimed_split_regions(recs)
    base = _plane_base(proj, stackup)
    if base is None or base.is_empty:
        # No film to divide: each region as saved, unless the plane is its
        # own net's alone.
        return {} if set(claimed) == {own} else claimed
    pieces: dict[int, list[shapely.geometry.base.BaseGeometry]] = {}
    whole = True
    for area in _ensure_multipolygon(base).geoms:
        cover = {net: area.intersection(geom).area for net, geom in claimed.items()}
        nets = [net for net, a in cover.items() if a > _SPLIT_COVER_MM2]
        if len(nets) == 1:
            pieces.setdefault(nets[0], []).append(area)
            whole = whole and nets[0] == own
            continue
        whole = False
        for net in nets:
            pieces.setdefault(net, []).append(area.intersection(claimed[net]))
    if whole:
        return {}
    return {net: p[0] if len(p) == 1 else shapely.ops.unary_union(p)
            for net, p in pieces.items()}


def _claimed_split_regions(
    recs: list,
) -> dict[int, shapely.geometry.base.BaseGeometry]:
    """Each net's split-plane outlines, a point belonging to the smallest
    outline that contains it, so the polygons are claimed smallest first."""
    polys: list[tuple[float, int, shapely.geometry.base.BaseGeometry]] = []
    for sp in recs:
        if len(sp.outline) < 3:
            continue
        poly = shapely.geometry.Polygon(
            [(p.x, p.y) for p in sp.outline],
            [[(p.x, p.y) for p in h] for h in sp.holes if len(h) >= 3])
        if not is_valid(poly):
            poly = shapely.make_valid(poly)
        if not poly.is_empty:
            polys.append((poly.area, sp.net_index, poly))
    polys.sort(key=lambda t: t[0])
    pieces: dict[int, list[shapely.geometry.base.BaseGeometry]] = {}
    claimed: shapely.geometry.base.BaseGeometry | None = None
    for _area, net, poly in polys:
        piece = poly if claimed is None else poly.difference(claimed)
        claimed = poly if claimed is None else claimed.union(poly)
        if not piece.is_empty:
            pieces.setdefault(net, []).append(piece)
    return {net: shapely.ops.unary_union(p) for net, p in pieces.items()}


def _plane_nets(proj: ExtractedProject, stackup) -> set[int]:
    """The nets a plane layer carries: its split regions' nets, or the one
    net its plane net name resolves to."""
    split = set(_split_plane_regions(proj, stackup))
    if split:
        return split
    net = _net_index_by_name(proj, stackup.plane_net_name)
    return set() if net == NO_NET else {net}


def _plane_net_sheets(
    proj: ExtractedProject,
    stackup,
    enabled_layers: list[int],
    through_cache: _ThroughFeatureCache | None = None,
    wanted=None,
) -> dict[int, shapely.geometry.base.BaseGeometry]:
    """``{net_index: sheet}`` for one plane layer: the whole layer on its plane
    net, or, for a split plane (``(Multiple Nets)``, or split planes that
    leave part of the layer uncovered), one sheet per net from its
    split-plane regions. ``wanted(net)`` (optional) skips nets the caller
    has no use for before any sheet is built.

    Read as one net, a split plane is no copper at all (``(Multiple Nets)`` is
    not a net), and every via that reaches its net only through the plane is
    an island: one board's GND on P1-GND / P2-GND solved as 35 islands."""
    regions = _split_plane_regions(proj, stackup)
    if not regions:
        net = _net_index_by_name(proj, stackup.plane_net_name)
        if net == NO_NET or (wanted is not None and not wanted(net)):
            return {}
        sheet = _plane_sheet_polygon(proj, stackup, enabled_layers, through_cache)
        return {} if sheet is None else {net: sheet}
    out: dict[int, shapely.geometry.base.BaseGeometry] = {}
    for net, region in regions.items():
        if net == NO_NET or (wanted is not None and not wanted(net)):
            continue
        sheet = _plane_sheet_polygon(proj, stackup, enabled_layers, through_cache,
                                     net_index=net, region=region)
        if sheet is not None:
            out[net] = sheet
    return out


def build_layer_geometry(proj: ExtractedProject, layer_id: int,
                         enabled_layers: list[int],
                         through_cache: _ThroughFeatureCache | None = None,
                         multilayer_cache: _MultilayerCopperCache | None = None,
                         ) -> GeometryLayer:
    stackup_by_id = {s.layer_id: s for s in proj.stackup}
    stackup = stackup_by_id[layer_id]
    plane_layers = _plane_layer_ids(proj)

    if stackup.is_plane:
        # Planes are negative copper: the board outline (inset by the plane
        # pullback) flooded on the plane's net, cleared around foreign features
        # and thermal-relieved to same-net features (see _plane_sheet_polygon).
        sheets = list(_plane_net_sheets(
            proj, stackup, enabled_layers, through_cache).values())
        sheet = (None if not sheets else sheets[0] if len(sheets) == 1
                 else shapely.ops.unary_union(sheets))
        if sheet is None:
            log.warning("Layer %d (%s) is a plane (net=%s) but the board has no"
                        " outline to flood - emitting empty layer.",
                        layer_id, stackup.name, stackup.plane_net_name)
            shape = shapely.geometry.MultiPolygon()
        else:
            shape = _ensure_multipolygon(sheet)
        return GeometryLayer(
            layer_id=layer_id,
            name=stackup.name,
            shape=shape,
            conductance=_layer_conductance(stackup),
            is_plane=True,
            plane_net_index=_net_index_by_name(proj, stackup.plane_net_name),
        )

    pieces: list[shapely.geometry.base.BaseGeometry] = []
    if multilayer_cache is None:
        multilayer_cache = _MultilayerCopperCache(proj)

    # Batch the track / arc buffers through one shapely C dispatch each (the
    # same helpers the per-net path uses) instead of a per-primitive
    # LineString.buffer() Python call - bit-identical output (verified
    # WKB-for-WKB), far fewer Python↔C round trips on track-heavy layers.
    # (The all-nets union below now runs through the Clipper2 fuse seam at the
    # 1 nm lossless scale - see the fuse() call at the end of this function.)
    valid_tracks = [t for t in proj.tracks
                    if not _is_multilayer_copper(t.layer_id, t.net_index)
                    and _copper_primitive_on_layer(
                        t.layer_id, layer_id, t.net_index, plane_layers)
                    and _track_is_copper(t, plane_layers)]
    pieces.extend(_batch_buffer_tracks(valid_tracks))

    valid_arcs = [a for a in proj.arcs
                  if not _is_multilayer_copper(a.layer_id, a.net_index)
                  and _copper_primitive_on_layer(
                      a.layer_id, layer_id, a.net_index, plane_layers)
                  and _arc_is_copper(a, plane_layers)]
    pieces.extend(_batch_buffer_arcs(valid_arcs))

    for t, poly in multilayer_cache.track_polys:
        if _copper_primitive_on_layer(
                t.layer_id, layer_id, t.net_index, plane_layers):
            pieces.append(poly)
    for a, poly in multilayer_cache.arc_polys:
        if _copper_primitive_on_layer(
                a.layer_id, layer_id, a.net_index, plane_layers):
            pieces.append(poly)

    sbr_poly_indices = _shape_based_polygon_indices(proj)
    for r in proj.regions:
        if _is_multilayer_copper(r.layer_id, r.net_index):
            continue
        if not _copper_primitive_on_layer(
                r.layer_id, layer_id, r.net_index, plane_layers):
            continue
        if not _region_is_copper(r, plane_layers, sbr_poly_indices):
            continue
        poly = _region_polygon(r)
        if poly.is_empty:
            continue
        pieces.append(poly)

    for r, poly in multilayer_cache.region_polys:
        if _copper_primitive_on_layer(
                r.layer_id, layer_id, r.net_index, plane_layers):
            pieces.append(poly)

    for r in proj.shape_based_regions:
        if _is_multilayer_copper(r.layer_id, r.net_index):
            continue
        if not _copper_primitive_on_layer(
                r.layer_id, layer_id, r.net_index, plane_layers):
            continue
        if not _shape_based_region_is_copper(r, plane_layers):
            continue
        poly = _shape_based_region_polygon(r)
        if poly.is_empty:
            continue
        pieces.append(poly)

    for r, poly in multilayer_cache.sbr_polys:
        if _copper_primitive_on_layer(
                r.layer_id, layer_id, r.net_index, plane_layers):
            pieces.append(poly)

    for f in proj.fills:
        if _is_multilayer_copper(f.layer_id, f.net_index):
            continue
        if not _copper_primitive_on_layer(
                f.layer_id, layer_id, f.net_index, plane_layers):
            continue
        if not _fill_is_copper(f, plane_layers):
            continue
        poly = _fill_polygon(f)
        if poly is not None:
            pieces.append(poly)

    for f, poly in multilayer_cache.fill_polys:
        if _copper_primitive_on_layer(
                f.layer_id, layer_id, f.net_index, plane_layers):
            pieces.append(poly)

    for p in proj.pads:
        if not _pad_on_layer(p, layer_id):
            continue
        poly = _pad_polygon(p, layer_id)
        if poly is not None:
            pieces.append(poly)

    enabled_pos = {lid: i for i, lid in enumerate(enabled_layers)}
    for v in proj.vias:
        if not _via_on_layer(v, layer_id, enabled_layers, enabled_pos):
            continue
        poly = _via_polygon(v)
        if poly is not None:
            pieces.append(poly)

    if not pieces:
        shape: shapely.geometry.MultiPolygon = shapely.geometry.MultiPolygon()
    else:
        # Fuse all-nets copper via the selected backend - Clipper2 by default
        # (~10-16x faster than GEOS on a full-layer union), shapely on any error
        # or when FYPA_FUSE_BACKEND=shapely. grid_size=None selects Clipper2's
        # 1 nm integer scale, lossless for PCB coordinates, so the display
        # geometry does not shift at a µm snap (the reason this union was
        # historically kept on raw GEOS); FYPA_FUSE_BACKEND=verify re-qualifies
        # a board by comparing Clipper2 vs shapely areas per layer.
        unioned = _clipper_fuse.fuse(
            pieces, grid_size=None, key=f"layer {layer_id} (all nets)")
        shape = _ensure_multipolygon(unioned)

    return GeometryLayer(
        layer_id=layer_id,
        name=stackup.name,
        shape=shape,
        conductance=_layer_conductance(stackup),
        is_plane=False,
        plane_net_index=NO_NET,
    )


def build_layer_geometries_from_per_net(
    proj: ExtractedProject,
    per_net_layers: Sequence[GeometryLayer],
) -> list[GeometryLayer]:
    """The legacy all-nets-per-layer geometry (:func:`build_layer_geometries`),
    with each signal layer built from per-(layer, net) shapes that are already
    fused per net.

    Signal layers: the per-net build partitions the very primitives (plus any
    NO_NET copper) that the legacy build unions per layer, and union is
    associative - so fusing the per-net shapes again covers the same copper,
    to within the per-net path's 1 um edge snapping (no difference survives
    shrinking by 1 um). It is far cheaper because those shapes are already
    merged: thousands of polygons per layer instead of every buffered track /
    pad / via. Plane layers are NOT taken from the per-net shapes - there the
    per-net path also places other nets' pads and vias, which would partly
    fill the plane's clearance holes - so they come from the legacy builder,
    which is cheap for a plane (its flooded sheet). Callers that already hold
    the per-net layers - the viewer's pre-solve stub - use this instead of
    the from-primitives build.
    """
    from collections import defaultdict

    enabled = proj.enabled_copper_layer_ids()
    stackup_by_id = {s.layer_id: s for s in proj.stackup}
    shapes_by_layer: dict[int, list] = defaultdict(list)
    for layer in per_net_layers:
        if layer.shape is not None and not layer.shape.is_empty:
            shapes_by_layer[layer.layer_id].append(layer.shape)
    through_cache = None
    out: list[GeometryLayer] = []
    for lid in enabled:
        stackup = stackup_by_id.get(lid)
        if stackup is None:
            continue
        if stackup.is_plane:
            if through_cache is None:
                through_cache = _ThroughFeatureCache(proj)
            out.append(build_layer_geometry(proj, lid, enabled, through_cache))
            continue
        out.append(_signal_layer_geometry(
            proj, stackup, _fuse_layer_shapes(lid, shapes_by_layer.get(lid, []))))
    return out


def _fuse_layer_shapes(lid: int, pieces: list) -> shapely.geometry.MultiPolygon:
    """One signal layer's all-nets copper from its (already per-net fused)
    shapes - shared by the serial and multi-process builds so both apply the
    identical rule."""
    if not pieces:
        return shapely.geometry.MultiPolygon()
    if len(pieces) == 1:
        return _ensure_multipolygon(pieces[0])
    return _ensure_multipolygon(_clipper_fuse.fuse(
        pieces, grid_size=None, key=f"layer {lid} (all nets, per-net)"))


def _signal_layer_geometry(proj: ExtractedProject, stackup,
                           shape) -> GeometryLayer:
    return GeometryLayer(
        layer_id=stackup.layer_id,
        name=stackup.name,
        shape=shape,
        conductance=_layer_conductance(stackup),
        is_plane=bool(stackup.is_plane),
        plane_net_index=(_net_index_by_name(proj, stackup.plane_net_name)
                         if stackup.is_plane else NO_NET),
    )


# --- multi-process union -------------------------------------------------------
#
# Clipper2 (pyclipr) holds the GIL, so the per-(layer, net) unions and the
# per-layer fuse each run on one core. On a big board that is ~90 s of a
# ~170 s load. They parallelise cleanly by layer: buffering stays in this
# process (it is memoised for the later solve), each layer's buckets go to a
# worker as ordinary shapely pickles (~100 MB for a 16-layer, 78k-bucket
# board), and every worker runs the very same union and fuse functions, so the
# result is identical to the serial build - only the scheduling differs.


def _union_layer_task(lid: int, items: list, grid, fuse_layer: bool):
    """Worker: union one layer's buckets (as :func:`_parallel_union_buckets`
    does serially), then, for a signal layer, fuse the kept per-net shapes
    into the layer's all-nets copper (as :func:`_fuse_layer_shapes`)."""
    shapes = [(key, _sanitise_unioned_shape(shape, key))
              for key, shape in _clipper_fuse.fuse_buckets(items, grid)]
    layer_shape = None
    if fuse_layer:
        # Mirror _shapes_to_geometry_layers' filtering, so these are exactly
        # the shapes build_layer_geometries_from_per_net would fuse.
        kept = []
        for _key, shape in shapes:
            if shape.is_empty:
                continue
            mp = _ensure_multipolygon(shape)
            if not mp.is_empty:
                kept.append(mp)
        layer_shape = _fuse_layer_shapes(lid, kept)
    return shapes, layer_shape


# Below this many copper primitives the serial build takes a few seconds at
# most - less than starting the worker processes.
_PARALLEL_MIN_PRIMITIVES = 20_000


def _workers_forced() -> bool:
    import os
    return bool(os.environ.get("FYPA_GEOMETRY_WORKERS", "").strip())


def _geometry_worker_count(n_layers: int) -> int:
    """Worker processes for :func:`build_per_net_and_layer_geometry`;
    ``$FYPA_GEOMETRY_WORKERS`` overrides (0 or 1 = serial)."""
    import os
    env = os.environ.get("FYPA_GEOMETRY_WORKERS", "").strip()
    if env:
        try:
            return max(0, int(env))
        except ValueError:
            pass
    if n_layers < 4:
        return 0
    return min(8, max(1, (os.cpu_count() or 2) - 1), n_layers)


def parallel_geometry_workers(proj: ExtractedProject) -> int:
    """Worker processes :func:`build_per_net_and_layer_geometry` will use for
    ``proj``; 0 or 1 means it builds serially (a small board, or
    ``$FYPA_GEOMETRY_WORKERS`` says so)."""
    enabled = proj.enabled_copper_layer_ids()
    workers = _geometry_worker_count(len(enabled)) if enabled else 0
    n_primitives = (len(proj.tracks) + len(proj.arcs) + len(proj.pads)
                    + len(proj.vias) + len(proj.regions)
                    + len(proj.shape_based_regions) + len(proj.fills))
    if n_primitives < _PARALLEL_MIN_PRIMITIVES and not _workers_forced():
        workers = 0     # small board: spawning workers costs more than it saves
    return workers


def build_per_net_and_layer_geometry(
    proj: ExtractedProject,
    with_layers: bool = True,
) -> tuple[list[GeometryLayer], list[GeometryLayer]]:
    """``(build_per_net_geometry_layers(proj),
    build_layer_geometries_from_per_net(proj, <that>))`` - with the unions
    and per-layer fuses spread over worker processes, one layer per task.

    Identical output to the serial pair (same functions on the same inputs,
    reassembled in the original bucket order). Falls back to the serial pair
    for small boards, when ``$FYPA_GEOMETRY_WORKERS`` is 0/1, or if the
    process pool fails for any reason.

    ``with_layers=False`` skips the per-layer all-nets fuse and returns an
    empty second list - for a solve, which needs only the per-net copper.
    """
    if not with_layers:
        def _serial():
            return build_per_net_geometry_layers(proj), []
    else:
        def _serial():
            per_net = build_per_net_geometry_layers(proj)
            return per_net, build_layer_geometries_from_per_net(proj, per_net)
    enabled = proj.enabled_copper_layer_ids()
    workers = parallel_geometry_workers(proj)
    if workers <= 1:
        return _serial()

    import concurrent.futures
    import multiprocessing

    t0 = time.monotonic()
    pool = concurrent.futures.ProcessPoolExecutor(
        max_workers=workers, mp_context=multiprocessing.get_context("spawn"))
    try:
        # Start the workers (each imports shapely / pyclipr) while this
        # process buffers the copper.
        warmups = [pool.submit(_clipper_fuse.clipper_available)
                   for _ in range(workers)]
        buckets = _build_net_layer_buckets(proj, enabled, include_vias=True)
        t_buckets = time.monotonic() - t0
        stackup_by_id = {s.layer_id: s for s in proj.stackup}
        by_layer: dict[int, list] = {}
        for key, pieces in buckets.items():
            by_layer.setdefault(key[0], []).append((key, pieces))
        concurrent.futures.wait(warmups)
        grid = _UNION_SNAP_GRID_MM
        # Biggest layers first, so the longest task starts earliest.
        order = sorted(by_layer, key=lambda lid: -sum(
            len(p) for _k, p in by_layer[lid]))
        futures = {
            lid: pool.submit(
                _union_layer_task, lid, by_layer[lid], grid,
                bool(with_layers and lid in stackup_by_id
                     and not stackup_by_id[lid].is_plane))
            for lid in order
        }
        unioned: dict[tuple[int, int], shapely.geometry.base.BaseGeometry] = {}
        layer_shapes: dict[int, shapely.geometry.MultiPolygon] = {}
        for lid, fut in futures.items():
            shapes, layer_shape = fut.result()
            unioned.update(shapes)
            if layer_shape is not None:
                layer_shapes[lid] = layer_shape
    except Exception as e:  # noqa: BLE001 - any pool failure: do it serially
        log.warning("Parallel copper union failed (%s: %s); building "
                    "serially.", type(e).__name__, e)
        pool.shutdown(wait=False, cancel_futures=True)
        return _serial()
    pool.shutdown(wait=False)

    # Original bucket order, exactly as the serial build iterates it.
    per_net = _shapes_to_geometry_layers(
        proj, {key: unioned[key] for key in buckets})
    layers: list[GeometryLayer] = []
    through_cache = None
    for lid in (enabled if with_layers else ()):
        stackup = stackup_by_id.get(lid)
        if stackup is None:
            continue
        if stackup.is_plane:
            if through_cache is None:
                through_cache = _ThroughFeatureCache(proj)
            layers.append(build_layer_geometry(proj, lid, enabled, through_cache))
        else:
            layers.append(_signal_layer_geometry(
                proj, stackup,
                layer_shapes.get(lid, shapely.geometry.MultiPolygon())))
    log.info("Copper geometry: %d bucket(s) over %d layer(s) on %d worker "
             "process(es) in %.2fs (buffering %.2fs)", len(buckets),
             len(by_layer), workers, time.monotonic() - t0, t_buckets)
    return per_net, layers


def build_layer_geometries(proj: ExtractedProject) -> list[GeometryLayer]:
    """Legacy single-union geometry - one :class:`GeometryLayer` per physical
    layer with **all nets unioned together**. Used for quicklook PNGs and as
    a fallback shape lookup; the FEM-facing pipeline uses
    :func:`build_per_net_geometry_layers` instead so that nets remain
    electrically isolated.

    Layers are built on a thread pool. Each layer's ``unary_union`` of its
    thousands of copper primitives dominates the cost, and shapely 2
    releases the GIL inside the union - so one worker per layer gives
    near-linear speedup (a 16-layer board's ~75 s serial build drops to
    roughly 10-15 s). Each :func:`build_layer_geometry` call only reads
    the frozen ``proj`` and builds its own geometry, so it is thread-safe.
    """
    enabled = proj.enabled_copper_layer_ids()
    if not enabled:
        log.warning("No enabled copper layers detected on %s", proj.prjpcb_path.name)
        return []
    # Through-feature footprints are layer-independent (see
    # _ThroughFeatureCache): build them ONCE and share across every plane layer
    # instead of rebuilding all pad/via polygons per plane. Multilayer copper
    # primitives are pre-buffered once in _MultilayerCopperCache for the same
    # reason. Read-only, so safe to hand to the per-layer thread pool below.
    through_cache = _ThroughFeatureCache(proj)
    multilayer_cache = _MultilayerCopperCache(proj)
    # Small boards: thread-pool overhead isn't worth it.
    if len(enabled) < 3:
        return [build_layer_geometry(proj, lid, enabled, through_cache,
                                     multilayer_cache)
                for lid in enabled]

    # The Clipper2 fuse backend (the default) is GIL-bound - unlike shapely 2's
    # union it does not release the GIL - so a per-layer thread pool would only
    # thrash the GIL. Run serial when it's active; serial Clipper2 still beats
    # the threaded shapely path on large boards (same trade-off as
    # _parallel_union_buckets). The shapely / verify backends keep the pool.
    if _clipper_fuse.backend() == "clipper" and _clipper_fuse.clipper_available():
        return [build_layer_geometry(proj, lid, enabled, through_cache,
                                     multilayer_cache)
                for lid in enabled]

    import concurrent.futures
    import os
    # union_all releases the GIL but still pegs a core per task; one
    # worker per layer, capped, is plenty.
    max_workers = min(8, (os.cpu_count() or 4), len(enabled))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        # ex.map preserves input order, so the result list lines up with
        # ``enabled`` exactly as the old list comprehension did.
        return list(ex.map(
            lambda lid: build_layer_geometry(proj, lid, enabled, through_cache,
                                             multilayer_cache),
            enabled,
        ))


def build_per_net_geometry_layers(proj: ExtractedProject) -> list[GeometryLayer]:
    """One :class:`GeometryLayer` per (physical layer, net) pair.

    Each layer contains only that net's copper (tracks + arcs + regions +
    pads + vias of that net), unioned within the net so its connected
    components are correct. Because nets are never unioned across each other,
    the FEM treats each (layer, net) as an independent conductor - making
    inter-net shorts via accidentally-overlapping copper geometrically
    impossible.

    Empty per-net shapes (a net having no copper on that layer) are dropped.
    Internal-plane layers are flooded with their net's sheet over the board
    outline and included as ordinary per-net conductors.
    """
    enabled = proj.enabled_copper_layer_ids()
    if not enabled:
        log.warning("No enabled copper layers detected on %s", proj.prjpcb_path.name)
        return []
    return _shapes_to_geometry_layers(
        proj, build_net_layer_shapes(proj, enabled, include_vias=True))


def _shapes_to_geometry_layers(
    proj: ExtractedProject,
    shapes: dict[tuple[int, int], shapely.geometry.base.BaseGeometry],
) -> list[GeometryLayer]:
    """Wrap a ``{(layer_id, net_index): unioned_shape}`` dict into
    :class:`GeometryLayer` objects, dropping empty shapes.

    Internal-plane layers are included (their flooded sheet is bucketed under
    the plane net by :func:`_build_net_layer_buckets`); the resulting layer is
    tagged ``is_plane`` with ``plane_net_index`` set to its net."""
    stackup_by_id = {s.layer_id: s for s in proj.stackup}
    plane_nets = {s.layer_id: _plane_nets(proj, s) for s in proj.stackup if s.is_plane}
    out: list[GeometryLayer] = []
    # Most buckets are already MultiPolygons. Batch the emptiness check
    # and the wrapping of individual polygons instead of asking GEOS for
    # type and emptiness several times per net.
    geoms = np.asarray(list(shapes.values()), dtype=object)
    empty = shapely.is_empty(geoms)
    single = (shapely.get_type_id(geoms) == shapely.GeometryType.POLYGON) & ~empty
    if np.any(single):
        geoms[single] = shapely.multipolygons(geoms[single, None])
    for (lid, net_index), mp, skip in zip(shapes, geoms, empty):
        if skip:
            continue
        stackup = stackup_by_id.get(lid)
        if stackup is None:
            continue
        if not isinstance(mp, shapely.geometry.MultiPolygon):
            mp = _ensure_multipolygon(mp)
            if mp.is_empty:
                continue
        net_name = proj.nets[net_index].name if 0 <= net_index < len(proj.nets) else "?"
        is_plane = stackup.is_plane and net_index in plane_nets.get(lid, ())
        out.append(GeometryLayer(
            layer_id=lid,
            name=f"{stackup.name}|{net_name}",
            shape=mp,
            conductance=_layer_conductance(stackup),
            is_plane=is_plane,
            plane_net_index=net_index if is_plane else NO_NET,
            net_index=net_index,
        ))
    return out


def build_per_net_geometry_layers_split(
    proj: ExtractedProject,
    active_nets: set[int],
    *,
    include_inactive: bool = True,
) -> tuple[list[GeometryLayer], concurrent.futures.Future]:
    """Active-net :class:`GeometryLayer` objects synchronously, plus the
    remaining (non-active) nets as a background :class:`~concurrent.futures.Future`.

    The FEM only needs the few rails a directive touches; the other
    ~thousands of (layer, net) pairs feed the viewer's "all copper" overlay
    only. Unioning them is the bulk of the geometry cost, so it is pushed
    onto a background thread - the caller uses ``active_layers`` for the FEM
    immediately and joins ``rest_future`` (which yields the non-active
    GeometryLayers) once its own remaining work is done, overlapping the
    two. Filtered buffering for each group also uses that overlap when
    the full bucket set is not already available.

    When ``active_nets`` is empty everything is treated as active (the
    split would otherwise leave the FEM with no geometry). A numbers-only
    DC check can omit the background group with ``include_inactive=False``.
    """
    enabled = proj.enabled_copper_layer_ids()
    if not enabled:
        log.warning("No enabled copper layers detected on %s", proj.prjpcb_path.name)
        empty: concurrent.futures.Future = concurrent.futures.Future()
        empty.set_result([])
        return [], empty

    rest_b = None
    if not active_nets:
        buckets = _build_net_layer_buckets(proj, enabled, include_vias=True)
        # No directive touches a net - treat every real net as active, but
        # keep NO_NET copper out of the FEM regardless (it carries no rail
        # current; it exists only for the viewer's "all copper" overlay).
        active_b = {k: v for k, v in buckets.items() if k[1] != NO_NET}
        rest_b = {k: v for k, v in buckets.items() if k[1] == NO_NET}

    # Start the display-only geometry before building the active copper.
    # This overlaps its buffering and union with expensive active-net GEOS
    # repairs as well as with the solve.
    def _build_rest() -> list[GeometryLayer]:
        buckets = (rest_b if rest_b is not None
                   else _build_net_layer_buckets(
                       proj, enabled, include_vias=True,
                       exclude_nets=active_nets))
        return _shapes_to_geometry_layers(
            proj, _parallel_union_buckets(buckets, snap=False))

    if include_inactive:
        ex = concurrent.futures.ThreadPoolExecutor(max_workers=1)
        rest_future = ex.submit(_build_rest)
        ex.shutdown(wait=False)   # task completes while the FEM runs
    else:
        rest_future = concurrent.futures.Future()
        rest_future.set_result([])

    # The caller awaits ``rest_future.result()`` at the end of a long
    # ``build_problem`` - but if that raises first, the future is never
    # awaited and a background-union failure would vanish silently. Log it
    # from a done-callback so it is always observed regardless of the
    # caller's control flow.
    def _log_rest_union_exc(fut: concurrent.futures.Future) -> None:
        if fut.cancelled():
            return
        exc = fut.exception()
        if exc is not None:
            log.warning("Background non-active-net union failed: %s", exc)

    rest_future.add_done_callback(_log_rest_union_exc)
    if active_nets:
        active_b = _build_net_layer_buckets(
            proj, enabled, include_vias=True, only_nets=active_nets)
    # Only the FEM path uses the mesher-safe grid snap.
    active_layers = _shapes_to_geometry_layers(
        proj, _parallel_union_buckets(active_b, snap=True))
    return active_layers, rest_future


def _batch_buffer_tracks(tracks: list[RawTrack]) -> list[shapely.geometry.Polygon]:
    """Vectorise the per-track LineString.buffer() Python loop.

    Each call to ``LineString(...).buffer(half_width, cap_style=round, ...)``
    is one shapely C call wrapped in Python - for boards with thousands of
    tracks the per-call overhead dominates. ``shapely.linestrings`` +
    ``shapely.buffer`` route the whole batch through a single C dispatch.
    Same output as calling ``_track_polygon`` per track, just faster.
    """
    if not tracks:
        return []
    # Build (N, 2, 2) endpoint array, then one linestrings() call. shapely
    # treats axis -2 as the per-vertex axis.
    coords = np.empty((len(tracks), 2, 2), dtype=np.float64)
    half_widths = np.empty(len(tracks), dtype=np.float64)
    for i, t in enumerate(tracks):
        coords[i, 0, 0] = t.a.x
        coords[i, 0, 1] = t.a.y
        coords[i, 1, 0] = t.b.x
        coords[i, 1, 1] = t.b.y
        half_widths[i] = t.width_mm * 0.5
    # Zero-length tracks (a == b) buffer to EMPTY as LineStrings but Altium
    # draws them as filled copper dots - route them through Point instead so a
    # stitching dot isn't silently dropped (see _track_polygon).
    degenerate = ((coords[:, 0, 0] == coords[:, 1, 0])
                  & (coords[:, 0, 1] == coords[:, 1, 1]))
    geoms = np.empty(len(tracks), dtype=object)
    if degenerate.any():
        geoms[degenerate] = shapely.points(coords[degenerate, 0, :])
    normal = ~degenerate
    if normal.any():
        geoms[normal] = shapely.linestrings(coords[normal])
    polys = shapely.buffer(
        geoms, half_widths,
        cap_style="round", join_style="round",
        quad_segs=CIRCLE_RESOLUTION // 4,
    )
    return list(polys)


def _batch_via_polygons(
    vias: list[RawVia],
) -> list[tuple[RawVia, shapely.geometry.Polygon]]:
    """Vectorise the per-via ``Point().buffer()`` loop into one ``shapely.buffer``
    C dispatch, returning ``(via, disc)`` for every via with a positive diameter
    in input order. Byte-identical to :func:`_via_polygon` - same radius, same
    ``quad_segs``, round cap - but one GEOS call instead of 10⁴+ Python→GEOS
    round trips on a stitched board."""
    valid = [v for v in vias if v.diameter_mm > 0]
    if not valid:
        return []
    n = len(valid)
    xs = np.fromiter((v.center.x for v in valid), dtype=np.float64, count=n)
    ys = np.fromiter((v.center.y for v in valid), dtype=np.float64, count=n)
    radii = np.fromiter((v.diameter_mm * 0.5 for v in valid),
                        dtype=np.float64, count=n)
    discs = shapely.buffer(
        shapely.points(xs, ys), radii,
        cap_style="round", join_style="round",
        quad_segs=CIRCLE_RESOLUTION // 4,
    )
    return list(zip(valid, discs))


def _batch_buffer_arcs(arcs: list[RawArc]) -> list[shapely.geometry.Polygon]:
    """Vectorise the per-arc LineString.buffer() loop.

    Each arc has a different polyline vertex count, so we can't push them
    through one ``shapely.linestrings`` call (it requires a uniform shape).
    The expensive step is the buffer, though - building one ``LineString``
    per arc the normal way and then passing the whole numpy object-array
    of LineStrings into one ``shapely.buffer`` call routes every buffer
    through GEOS in a single C dispatch instead of N Python-level calls."""
    if not arcs:
        return []
    lines = np.empty(len(arcs), dtype=object)
    half_widths = np.empty(len(arcs), dtype=np.float64)
    for i, a in enumerate(arcs):
        pts = _arc_polyline_points(a)
        lines[i] = shapely.geometry.LineString(pts)
        half_widths[i] = a.width_mm * 0.5
    polys = shapely.buffer(
        lines, half_widths,
        cap_style="round", join_style="round",
        quad_segs=CIRCLE_RESOLUTION // 4,
    )
    return list(polys)


# Single-slot memo for the bucketing/buffering pass. Keyed on the identity of
# the ExtractedProject plus the arguments that change the result.
#
# The reference is strong, not weak: ExtractedProject is a frozen slots
# dataclass without ``__weakref__``, and adding ``weakref_slot=True`` would
# make it unpicklable - which the design-info cache depends on. A single slot
# bounds the cost to one extraction, the same one the viewer holds for the
# session anyway, and clear_net_layer_bucket_cache() releases it on demand.
#
# Why it exists: one session runs this pass at least twice over the same
# extraction - once when the viewer builds its stub metadata and again inside
# build_problem - and it is the single most expensive step in the geometry
# pipeline (buffering every track, arc, pad and via on the board). The second
# run is pure repetition. A single slot is enough: the two calls are
# back-to-back on the same project, and holding only one keeps a large board's
# polygon lists from accumulating.
_bucket_cache_proj: ExtractedProject | None = None
_bucket_cache_key: tuple | None = None
_bucket_cache_value: dict | None = None
_bucket_cache_lock = threading.Lock()


def clear_net_layer_bucket_cache() -> None:
    """Drop the memoised bucketing result. Call when the extraction a cached
    entry was built from is being replaced and the memory matters."""
    global _bucket_cache_proj, _bucket_cache_key, _bucket_cache_value
    with _bucket_cache_lock:
        _bucket_cache_proj = None
        _bucket_cache_key = None
        _bucket_cache_value = None


def _build_net_layer_buckets(
    proj: ExtractedProject,
    enabled_layers: list[int],
    include_vias: bool = False,
    only_nets: set[int] | None = None,
    exclude_nets: set[int] | None = None,
) -> dict[tuple[int, int], list[shapely.geometry.base.BaseGeometry]]:
    """Per-(layer_id, net_index) lists of un-unioned copper primitive
    polygons - the bucketing (and buffering) half of
    :func:`build_net_layer_shapes`.

    Split out so callers that want to union the active and non-active nets
    separately (see :func:`build_per_net_geometry_layers_split`) can share
    this single buffering pass instead of paying for it twice.

    The result is memoised on the project's identity (see
    :func:`clear_net_layer_bucket_cache`) because a single session calls this
    at least twice over the same extraction - the viewer's stub-metadata build
    and ``build_problem`` - and the polygons it returns are a pure function of
    ``(proj, enabled_layers, include_vias)``. Callers treat the returned dict
    as read-only; they partition it into new dicts rather than mutating it.

    ``only_nets`` / ``exclude_nets`` restrict the sweep to a subset of net
    indices *before* any buffering happens. The FEM needs only the handful of
    rails a directive touches, while the other few thousand (layer, net)
    pairs exist purely for the viewer's "all copper" overlay - so buffering
    every track, arc, pad and via on the board to assemble a Problem that
    will use 0.2 % of them is the single most wasteful step in the pipeline.
    Filtering is a pure prefilter: the result is exactly the subset of the
    unfiltered buckets whose net passes, so a filtered and an unfiltered run
    agree polygon-for-polygon on the buckets they share.

    Only the *unfiltered* result is memoised, and a filtered request is
    served by subsetting that memo when it is present. That keeps both wins:
    the session's second full sweep is free, and a caller that wants just
    the active rails never pays for the rest.

    ``include_vias`` - see :func:`build_net_layer_shapes`.
    """
    global _bucket_cache_proj, _bucket_cache_key, _bucket_cache_value
    cache_key = (tuple(enabled_layers), bool(include_vias))
    unfiltered = only_nets is None and exclude_nets is None

    def _passes(net_index: int) -> bool:
        if only_nets is not None and net_index not in only_nets:
            return False
        return not (exclude_nets is not None and net_index in exclude_nets)

    with _bucket_cache_lock:
        cached = (_bucket_cache_value
                  if (_bucket_cache_proj is proj
                      and _bucket_cache_key == cache_key)
                  else None)
    if cached is not None:
        if unfiltered:
            log.info(
                "Reusing cached (layer, net) buckets for %s (%d bucket(s))",
                proj.prjpcb_path.name, len(cached),
            )
            return cached
        # Subsetting the memo is far cheaper than re-buffering; the lists
        # are shared by reference because every caller treats them as
        # read-only (they union out of them, never mutate them).
        subset = {k: v for k, v in cached.items() if _passes(k[1])}
        log.info(
            "Reusing cached (layer, net) buckets for %s (%d of %d bucket(s) "
            "after net filter)",
            proj.prjpcb_path.name, len(subset), len(cached),
        )
        return subset

    buckets: dict[tuple[int, int], list[shapely.geometry.base.BaseGeometry]] = {}
    enabled_set = set(enabled_layers)
    # On a negative internal-plane layer, tracks / arcs / regions / fills are
    # plane-defining artwork (the flood boundary and split lines), NOT copper -
    # e.g. the boundary track is drawn centred on the board edge, so half its
    # width sits outside the outline. The plane's copper is the synthesised
    # sheet alone, so this artwork is excluded from the copper buckets.
    plane_layer_ids = _plane_layer_ids(proj)
    _t_buckets = time.monotonic()

    def _add(layer_id: int, net_index: int, geom):
        # NO_NET copper (an unassigned arc / region / free pour) is bucketed
        # under the NO_NET key rather than dropped: it never reaches the FEM
        # - build_per_net_geometry_layers_split routes the NO_NET bucket to
        # the non-active geometry - but the viewer's "all copper" overlay
        # needs it so unassigned copper still renders.
        if geom is None or geom.is_empty:
            return
        if layer_id not in enabled_set:
            return
        buckets.setdefault((layer_id, net_index), []).append(geom)

    # Tracks: batch-buffer all valid tracks in one shapely call, then route.
    valid_tracks = [t for t in proj.tracks
                    if _passes(t.net_index)
                    and _track_is_copper(t, plane_layer_ids)]
    track_polys = _batch_buffer_tracks(valid_tracks)
    for t, poly in zip(valid_tracks, track_polys):
        _distribute_to_layers(t.layer_id, t.net_index, poly, enabled_layers,
                              _add, plane_layer_ids)

    # Arcs: same vectorised-buffer trick. Exclude solid-pour *outline* arcs
    # (boundary artwork, not copper) exactly as the track filter above does.
    valid_arcs = [a for a in proj.arcs
                  if _passes(a.net_index)
                  and _arc_is_copper(a, plane_layer_ids)]
    arc_polys = _batch_buffer_arcs(valid_arcs)
    for a, poly in zip(valid_arcs, arc_polys):
        _distribute_to_layers(a.layer_id, a.net_index, poly, enabled_layers,
                              _add, plane_layer_ids)

    sbr_poly_indices = _shape_based_polygon_indices(proj)
    for r in proj.regions:
        if not _passes(r.net_index):
            continue
        if not _region_is_copper(r, plane_layer_ids, sbr_poly_indices):
            continue
        poly = _region_polygon(r)
        _distribute_to_layers(r.layer_id, r.net_index, poly, enabled_layers,
                              _add, plane_layer_ids)

    shape_regions = [r for r in proj.shape_based_regions
                     if _passes(r.net_index)
                     and _shape_based_region_is_copper(r, plane_layer_ids)]
    for r, poly in zip(shape_regions, _shape_based_polygons(shape_regions)):
        _distribute_to_layers(r.layer_id, r.net_index, poly, enabled_layers,
                              _add, plane_layer_ids)

    for f in proj.fills:
        if not _passes(f.net_index):
            continue
        if not _fill_is_copper(f, plane_layer_ids):
            continue
        poly = _fill_polygon(f)
        if poly is not None:
            _distribute_to_layers(f.layer_id, f.net_index, poly, enabled_layers,
                                  _add, plane_layer_ids)

    # Keep the input order. Most pads have one shape to share between all
    # their layers. Pads with stack variations use the per-layer path.
    # A negative plane has no pad copper: a through pad joins a plane only
    # through the plane sheet's own film (_plane_sheet_polygon), so its shape
    # goes on signal layers only - on a plane it would bridge a relief's air
    # gap, or leave copper of its own net inside another net's plane.
    signal_layers = [lid for lid in enabled_layers if lid not in plane_layer_ids]
    pads = [p for p in proj.pads if _passes(p.net_index)]
    uniform = [p for p in pads if not getattr(p, "layer_variations", ())]
    uniform_shapes = iter(_batch_pad_outer_shapes(uniform))
    for p in pads:
        multilayer = p.is_through_hole or p.layer_id == MULTI_LAYER_PAD_LAYER_ID
        layer_ids = signal_layers if multilayer else (p.layer_id,)
        if getattr(p, "layer_variations", ()):
            for lid in layer_ids:
                _add(lid, p.net_index, _pad_polygon(p, lid))
        else:
            poly = next(uniform_shapes)
            for lid in layer_ids:
                _add(lid, p.net_index, poly)

    if include_vias:
        enabled_pos = {lid: i for i, lid in enumerate(enabled_layers)}
        # One vectorised buffer for all via discs, then distribute to layers.
        # Filtered before buffering, so a net the caller does not want never
        # costs a via disc.
        _vias = ([v for v in proj.vias if _passes(v.net_index)]
                 if (only_nets is not None or exclude_nets is not None)
                 else proj.vias)
        for v, poly in _batch_via_polygons(_vias):
            # Span by physical stack position (not raw layer id): internal
            # planes carry ids 39-54 that fall outside a Top..Bottom id range
            # but sit physically between them, so a raw-id range would skip
            # them. _via_on_layer walks the enabled order, so the via barrel
            # correctly lands on (and stitches to) any plane it passes through.
            if poly is None or poly.is_empty:
                continue
            for lid in enabled_layers:
                # As pads: no via disc on a plane; the sheet's film decides
                # whether the barrel meets copper there.
                if lid in plane_layer_ids:
                    continue
                if _via_on_layer(v, lid, enabled_layers, enabled_pos):
                    # Each disc's emptiness was tested once, above, and
                    # these layer IDs are already known to be enabled.
                    buckets.setdefault((lid, v.net_index), []).append(poly)

    # Internal-plane layers carry no copper primitives of their own: flood each
    # enabled plane layer with its net's sheet so the plane is a real
    # conductor in the per-net FEM. Vias and pads put nothing on a plane; a
    # barrel lands wherever the sheet keeps copper over its drill (a Direct
    # or Relief connection) and passes through otherwise.
    # Through-feature footprints are layer-independent - build once, reuse for
    # every plane sheet below instead of rebuilding all pad/via polygons per
    # plane (see _ThroughFeatureCache). Built lazily: only if there's a plane.
    _through_cache: _ThroughFeatureCache | None = None
    for s in proj.stackup:
        if not s.is_plane or s.layer_id not in enabled_set:
            continue
        # Building a plane sheet subtracts every anti-pad and thermal relief
        # on the layer, so skipping an unwanted plane net here is the single
        # largest saving the filter makes.
        if not any(_passes(n) for n in _plane_nets(proj, s)):
            continue
        if _through_cache is None:
            _through_cache = _ThroughFeatureCache(proj)
        # Per-plane: pullback and net differ, so the sheet is built per layer
        # (per net, on a split plane).
        for net_index, plane_sheet in _plane_net_sheets(
                proj, s, enabled_layers, _through_cache, wanted=_passes).items():
            _add(s.layer_id, net_index, plane_sheet)

    log.info("build_net_layer_shapes: buffered primitives into %d (layer, net) "
             "bucket(s) in %.2fs", len(buckets), time.monotonic() - _t_buckets)
    # Memoise for the second caller in the session (see the docstring).
    # Only the unfiltered sweep is stored - a filtered one is a subset and
    # caching it would let a later full request be served short.
    # Replacing the slot drops the previous project's polygons.
    if unfiltered:
        with _bucket_cache_lock:
            _bucket_cache_proj = proj
            _bucket_cache_key = cache_key
            _bucket_cache_value = buckets
    return buckets


def build_net_layer_shapes(
    proj: ExtractedProject,
    enabled_layers: list[int],
    include_vias: bool = False,
) -> dict[tuple[int, int], shapely.geometry.base.BaseGeometry]:
    """Per-(layer_id, net_index) copper shape, unioned per-net.

    ``include_vias`` controls whether via primitives contribute:

    * ``False`` (default) - non-via primitives only. Used as the ground-truth
      net-membership oracle for the legacy single-union via-coupling filter,
      so a via's own disc can't self-confirm an otherwise-illegitimate
      coupling.
    * ``True`` - full per-net copper including via discs. Used to build the
      :class:`GeometryLayer` objects fed to padne in the per-net FEM pipeline,
      where each net needs its own conductor including its vias.

    Through-hole pads contribute to every enabled copper layer (plated
    through, copper on every layer they span). Primitives without a net
    assignment are bucketed under the :data:`NO_NET` key - kept so the
    viewer's "all copper" overlay can render unassigned copper, while the
    FEM pipeline filters the NO_NET bucket out of its active set.
    """
    buckets = _build_net_layer_buckets(proj, enabled_layers, include_vias)
    # Per-(layer, net) unary_union: shapely 2 releases the GIL inside
    # unary_union, so a thread pool gives real parallelism here. Threading
    # beats process pools - no pickling of shapely geometries needed.
    _t_union = time.monotonic()
    unioned = _parallel_union_buckets(buckets)
    log.info("build_net_layer_shapes: per-net union of %d bucket(s) done "
             "in %.2fs", len(buckets), time.monotonic() - _t_union)
    return unioned


def _parallel_union_buckets(
    buckets: dict[tuple[int, int], list[shapely.geometry.base.BaseGeometry]],
    snap: bool = True,
) -> dict[tuple[int, int], shapely.geometry.base.BaseGeometry]:
    """Union each (layer, net) bucket's primitive polygons into one shape.

    With ``snap`` true (the default), ``shapely.union_all`` runs ON a 1 µm
    precision grid (``grid_size=_UNION_SNAP_GRID_MM``): the result is already
    snapped - no near-duplicate vertices for ``triangle.triangulate`` to
    choke on - and valid, in a single GEOS pass. This replaces the old
    union-then-``set_precision`` two-step, whose separate snap dominated the
    geometry path's cost.

    A grid union is slower per bucket than a plain one, so ``snap=False``
    skips it - used for display-only geometry (the viewer's "all copper"
    overlay) that is never handed to the mesher and so needs no snap.

    shapely 2 releases the GIL inside ``union_all``, so a thread pool gives
    real parallelism; only spun up once the workload is large enough to
    amortise the thread-pool overhead.
    """
    total_pieces = sum(len(p) for p in buckets.values())
    big_buckets = sum(1 for v in buckets.values() if len(v) > 1)
    use_threads = big_buckets >= 4 and total_pieces >= 200
    # The Clipper2 backend (pyclipr, the default) is GIL-bound - it does NOT
    # release the GIL the way shapely 2's union does - so running it across the
    # thread pool only thrashes the GIL and is slower than serial. Force serial
    # whenever it's the active backend; serial Clipper2 still beats threaded
    # shapely on large boards. "verify" runs both, so leave it threaded (the
    # shapely half parallelises). shapely backend keeps the thread pool.
    if _clipper_fuse.backend() == "clipper" and _clipper_fuse.clipper_available():
        use_threads = False
    grid = _UNION_SNAP_GRID_MM if snap else None

    def _union_one(key, pieces):
        # Fuse via the selected backend (shapely by default; opt-in Clipper2
        # with shapely fallback - see fypa._clipper_fuse). Default path is
        # identical to shapely.union_all(pieces, grid_size=grid).
        return _sanitise_unioned_shape(
            _clipper_fuse.fuse(pieces, grid, key=key), key,
        )

    if not use_threads:
        return {key: _sanitise_unioned_shape(shape, key)
                for key, shape in _clipper_fuse.fuse_buckets(list(buckets.items()), grid)}

    import concurrent.futures
    import os
    # Cap workers - union_all releases the GIL but still pegs a core per
    # task; min(8, cpu_count()) is plenty.
    max_workers = min(8, (os.cpu_count() or 4))
    result: dict[tuple[int, int], shapely.geometry.base.BaseGeometry] = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as ex:
        future_to_key = {
            ex.submit(_union_one, key, pieces): key
            for key, pieces in buckets.items()
        }
        for fut in concurrent.futures.as_completed(future_to_key):
            result[future_to_key[fut]] = fut.result()
    return result


# Grid size used by :func:`_sanitise_unioned_shape`'s ``set_precision``
# snap. 1 μm is well below any meaningful PCB feature dimension (smallest
# track widths are ~75 μm; via drill ≥ 150 μm) but coarse enough to absorb
# float-rounding jitter that produces vertices "almost but not quite the
# same" - the exact pathology that makes ``triangle.triangulate`` fail.
# Settings > "Micro-scale geometry" lowers it (SolveSettings.apply_to_modules)
# for thin-film work, where 1 µm is a large fraction of a feature.
UNION_SNAP_GRID_MM_DEFAULT: float = 1.0e-3
_UNION_SNAP_GRID_MM: float = UNION_SNAP_GRID_MM_DEFAULT


def _sanitise_unioned_shape(
    shape: shapely.geometry.base.BaseGeometry,
    key: tuple[int, int] | None = None,
) -> shapely.geometry.base.BaseGeometry:
    """Keep only the polygonal content of a grid-unioned (layer, net) shape.

    The 1 µm precision snap that protects ``triangle.triangulate`` from
    near-duplicate vertices is now folded into the union itself
    (:func:`shapely.union_all` with ``grid_size`` - see
    :func:`_parallel_union_buckets`), and a precision-grid union is valid by
    construction. So this is just a cheap guard: a grid union of polygons
    is already a Polygon/MultiPolygon (the fast path), and only a degenerate
    input that collapses to a mixed result needs the polygonal parts picked
    out. ``key`` is used only for diagnostic logging.
    """
    if isinstance(shape, (shapely.geometry.Polygon, shapely.geometry.MultiPolygon)):
        return shape
    if shape is None or shape.is_empty:
        return shape
    poly = _keep_polygonal(shape)
    if poly.is_empty or poly.area <= 0.0:
        log.warning("Sanitise %s: union output has no polygonal content.", key)
        return shape
    return poly


# --- self-check ---------------------------------------------------------------

def _summarise(layers: list[GeometryLayer]) -> str:
    lines = [f"Built {len(layers)} copper layers:"]
    for L in layers:
        n_polys = len(L.shape.geoms) if not L.shape.is_empty else 0
        area = L.shape.area if not L.shape.is_empty else 0.0
        plane_tag = "  [PLANE]" if L.is_plane else ""
        lines.append(
            f"  id={L.layer_id:>2}  {L.name:<14}  "
            f"polys={n_polys:>4}  area={area:>9.2f} mm^2  "
            f"G={L.conductance:.3g} S{plane_tag}"
        )
    return "\n".join(lines)


def _save_quicklook(layers: list[GeometryLayer], out_path: str) -> None:
    """Render each layer to a single PNG for visual sanity-checking."""
    import matplotlib.pyplot as plt
    from matplotlib.patches import Polygon as MplPolygon
    from matplotlib.collections import PatchCollection

    n = len(layers)
    if n == 0:
        return
    fig, axes = plt.subplots(1, n, figsize=(7 * n, 7), squeeze=False)
    for ax, layer in zip(axes[0], layers):
        patches = []
        for poly in layer.shape.geoms:
            patches.append(MplPolygon(list(poly.exterior.coords)))
            for ring in poly.interiors:
                patches.append(MplPolygon(list(ring.coords)))
        pc = PatchCollection(patches, facecolor=(0.85, 0.55, 0.20),
                             edgecolor="black", linewidths=0.1)
        ax.add_collection(pc)
        ax.set_aspect("equal")
        ax.autoscale_view()
        ax.set_title(f"{layer.name} (id={layer.layer_id})\n"
                     f"{len(layer.shape.geoms)} polys · "
                     f"{layer.shape.area:.1f} mm^2 · G={layer.conductance:.2e} S",
                     fontsize=10)
        ax.set_xlabel("x [mm]"); ax.set_ylabel("y [mm]")
    fig.tight_layout()
    fig.savefig(out_path, dpi=150)
    plt.close(fig)


if __name__ == "__main__":
    import sys
    from fypa.altium.extract import extract_project

    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    if len(sys.argv) < 2:
        print("usage: python altium_geometry.py PATH_TO.PrjPcb [out.png]",
              file=sys.stderr)
        sys.exit(2)
    proj = extract_project(sys.argv[1])
    layers = build_layer_geometries(proj)
    print(_summarise(layers))
    if len(sys.argv) >= 3:
        _save_quicklook(layers, sys.argv[2])
        print(f"Wrote {sys.argv[2]}")

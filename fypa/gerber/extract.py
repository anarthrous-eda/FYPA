"""Gerber + Excellon → :class:`~fypa.altium.extract.ExtractedProject` adapter.

Produces an :class:`ExtractedProject` from a set of RS-274X Gerber files and
NC-Drill (Excellon) files, populating only the fields needed downstream:

* :attr:`shape_based_regions` - one per connected copper component per layer.
  Every Gerber primitive (flashed apertures, drawn tracks, arcs, regions)
  rasterises to Shapely; the polarity-aware union per layer is split into
  connected components, and each component is encoded as a single
  :class:`RawShapeBasedRegion` with straight outline + holes. Tracks / pads /
  fills / regions / arcs all stay empty tuples - the downstream geometry
  builder accepts a project where copper lives entirely in
  ``shape_based_regions``.

* :attr:`vias` - one per Excellon drill hit. ``hole_diameter_mm`` is exact;
  ``diameter_mm`` is ``hole_diameter_mm + 0.3`` (a coarse annular-ring
  heuristic, since Gerber/Excellon doesn't carry pad-vs-drill annulus info).

* :attr:`stackup` - the user-supplied :class:`RawStackupLayer` list, chained
  Top → Bottom via ``next_layer_id`` so
  :meth:`ExtractedProject.enabled_copper_layer_ids` works.

* :attr:`board_outline` - the largest exterior ring of the optional outline
  Gerber, or (failing that) the bounding box of unioned copper.

Everything else (nets, pcb_components, sch_components, pads, texts, …) is
empty. The user adds source / sink directives via editor mode
(:mod:`fypa.editor_directives`); the
:class:`~fypa.project_file.CopperName` flow names individual copper islands.

Layer IDs follow the Altium convention used everywhere else in FYPA:
``1 = Top``, ``32 = Bottom``, ``2..31 = Inner 1..30``, ``33 / 34 = silk``.
"""
from __future__ import annotations

import logging
import os
import re
import time
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
import dataclasses
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import shapely
import shapely.affinity
import shapely.geometry
import shapely.ops
from fypa._pour_repair import is_valid

from fypa.altium.extract import (
    NO_NET,
    NO_POLYGON,
    ExtractedProject,
    Pt2D,
    RawHole,
    RawRegionVertex,
    RawShapeBasedRegion,
    RawStackupLayer,
    RawVia,
)

from fypa.limits import (
    MAX_DRILL_BYTES,
    MAX_DRILL_HOLES,
    MAX_FILM_BYTES,
    MAX_FILM_PRIMITIVES,
    MAX_FILM_REPEATS,
    MAX_LOOSE_FILM_TEXT,
    MAX_ROUT_STAMPS,
    TooLargeError,
    check_size,
)

log = logging.getLogger(__name__)


# The in-flight per-layer render pool, exposed so the GUI cancel path can tear
# it down instead of letting it render every remaining layer to completion as
# an orphan (the ProcessPool render phase is not cooperatively interruptible).
# Mirrors pdnsolver.solver._active_mesh_pool / cancel_active_mesh_pool.
import threading as _threading
_active_gerber_pool = None
_active_gerber_pool_lock = _threading.Lock()


def cancel_active_gerber_pool() -> None:
    """Tear down any in-flight Gerber render pool. Safe from any thread and
    safe to call when no pool is active. Cancels queued layers and ends
    the running ones; the render loop then fails/finishes and the import unwinds."""
    global _active_gerber_pool
    with _active_gerber_pool_lock:
        pool = _active_gerber_pool
        _active_gerber_pool = None
    if pool is not None:
        workers = list((getattr(pool, "_processes", None) or {}).values())
        try:
            pool.shutdown(cancel_futures=True, wait=False)
        except Exception:  # pragma: no cover - best effort
            pass
        # A film that is being drawn does not look for a cancel, so the
        # processes are ended. They only read files.
        for worker in workers:
            try:
                worker.terminate()
            except Exception:  # pragma: no cover - already gone
                pass


# Special "layer id" sentinels for the file-classifier UI. Negative + >32 are
# reserved by the existing pipeline, so we use small negatives here.
LAYER_ID_OUTLINE: int = -10
LAYER_ID_DRILL: int = -11
LAYER_ID_IGNORE: int = -12
LAYER_ID_SILK_TOP: int = 33
LAYER_ID_SILK_BOT: int = 34
LAYER_ID_MASK_TOP: int = 37
LAYER_ID_MASK_BOT: int = 38

LAYER_ID_TOP: int = 1
LAYER_ID_BOTTOM: int = 32
MAX_INNER_LAYERS: int = 30          # inner ids run 2..31

# Heuristic annular-ring extension applied to each drill hit when we have no
# pad data. Pads on a real board are typically drill + 0.3-0.5 mm; 0.3 mm is
# the smaller end of the IPC-2221 minimum for via barrels and keeps the
# pad-area FEM coupling region small enough that it doesn't over-bridge
# adjacent copper.
VIA_ANNULAR_RING_HEURISTIC_MM: float = 0.30

# Discretisation tolerance for arcs / circles when rasterising to Shapely.
# Matches the value used in altium_geometry.ARC_CHORD_TOLERANCE_MM so the
# Gerber and Altium paths produce comparable polygon-edge densities.
ARC_CHORD_TOLERANCE_MM: float = 0.025

# A stroke on a positive copper film is the board outline, not copper, when
# the outline film has the same stroke: same ends (and centre, for an arc),
# same width, to this many mm. Altium's "add the Board layer to every plot"
# writes the very same coordinates on each film, so the match is exact; the
# grid only absorbs float conversion.
OUTLINE_STROKE_MATCH_MM: float = 1e-3


# --- filename classification --------------------------------------------------

# Regex list - first match wins. Each entry is (compiled_re, layer_id) or
# (compiled_re, layer_id, inner_group) where ``inner_group`` is the regex
# group holding the inner-layer number (1-based; mapped to id = 1 + n).
def _re(p: str) -> re.Pattern[str]:
    return re.compile(p, re.IGNORECASE)


_CLASSIFIER_RULES: list[tuple[re.Pattern[str], int, int | None]] = [
    # Top copper - Altium .GTL / .CMP, KiCad F.Cu / F_Cu, generic top.cu
    (_re(r"\.gtl$"), LAYER_ID_TOP, None),
    (_re(r"\.cmp$"), LAYER_ID_TOP, None),
    (_re(r"[._-]F[._-]?Cu[._-]?(?:gbr|ger|gtl)?$"), LAYER_ID_TOP, None),
    (_re(r"(?:^|[._-])top[._-]?(?:copper|layer|cu|signal)\b"), LAYER_ID_TOP, None),
    (_re(r"_copper_signal_top"), LAYER_ID_TOP, None),
    # Bottom copper
    (_re(r"\.gbl$"), LAYER_ID_BOTTOM, None),
    (_re(r"\.sol$"), LAYER_ID_BOTTOM, None),
    (_re(r"[._-]B[._-]?Cu[._-]?(?:gbr|ger|gbl)?$"), LAYER_ID_BOTTOM, None),
    (_re(r"(?:^|[._-])bot(?:tom)?[._-]?(?:copper|layer|cu|signal)\b"), LAYER_ID_BOTTOM, None),
    (_re(r"_copper_signal_bot"), LAYER_ID_BOTTOM, None),
    # Outline - Altium .GKO / .GM1, KiCad Edge.Cuts
    (_re(r"\.gko$"), LAYER_ID_OUTLINE, None),
    (_re(r"\.gm1$"), LAYER_ID_OUTLINE, None),
    (_re(r"edge[._-]?cuts?"), LAYER_ID_OUTLINE, None),
    (_re(r"(?:^|[._-])outline\b"), LAYER_ID_OUTLINE, None),
    (_re(r"(?:^|[._-])board[._-]?outline\b"), LAYER_ID_OUTLINE, None),
    (_re(r"keep[._-]?out"), LAYER_ID_OUTLINE, None),
    # Drill - Excellon
    (_re(r"\.drl$"), LAYER_ID_DRILL, None),
    (_re(r"\.xln$"), LAYER_ID_DRILL, None),
    (_re(r"\.tap$"), LAYER_ID_DRILL, None),
    (_re(r"\.nc$"), LAYER_ID_DRILL, None),
    # Drill - Gerber X2 (Altium emits .GBR<n> with %TF.FileFunction,…,Drill*%
    # for PTH / NPTH / blind / buried / microvia drill data - these carry the
    # actual drill coordinates AND the layer span per file).
    (_re(r"\.gbr\d+$"), LAYER_ID_DRILL, None),
    # Drill *drawing* (.GD<n>) / *guide* (.GG<n>): graphical fab sheets only -
    # NonConductor symbols at hole positions, NOT machine-readable drill data.
    # The fallthrough would already ignore them; rules are explicit so a
    # future inner-layer regex can't accidentally pick them up as copper.
    (_re(r"\.gd\d+$"), LAYER_ID_IGNORE, None),
    (_re(r"\.gg\d+$"), LAYER_ID_IGNORE, None),
    # Silk
    (_re(r"\.gts$|[._-]F[._-]?Mask"), LAYER_ID_MASK_TOP, None),
    (_re(r"\.gbs$|[._-]B[._-]?Mask"), LAYER_ID_MASK_BOT, None),
    (_re(r"\.gto$"), LAYER_ID_SILK_TOP, None),
    (_re(r"\.gbo$"), LAYER_ID_SILK_BOT, None),
    (_re(r"[._-]F[._-]?SilkS"), LAYER_ID_SILK_TOP, None),
    (_re(r"[._-]B[._-]?SilkS"), LAYER_ID_SILK_BOT, None),
    # Internal plane - Altium .GP1 / .GP2 ... (negative-image artwork). These
    # ARE copper layers (power/ground planes); the renderer detects the
    # %IPNEG negative image and floods+subtracts. Must precede the .G<n> rule
    # so ".gp1" isn't mis-read, and mapped as inner copper so the plane is
    # offered in the mapping dialog instead of silently ignored.
    (_re(r"\.gp(\d+)$"), 0, 1),                 # Altium internal plane; group 1 = N
    # Inner copper - Altium .G1 / .G2 ..., KiCad In1.Cu / In2.Cu,
    # generic "innerN" / "L<N>".
    (_re(r"\.g(\d+)$"), 0, 1),                  # Altium inner; group 1 = N
    (_re(r"In(\d+)[._-]?Cu"), 0, 1),
    (_re(r"(?:^|[._-])inner[._-]?(\d+)\b"), 0, 1),
    (_re(r"(?:^|[._-])L(\d+)\b"), 0, 1),
    (_re(r"_copper_signal_(\d+)\b"), 0, 1),
]


def _sniff_excellon_header(path: Path) -> bool:
    """Return True if ``path`` looks like an Excellon NC-drill program.

    An Excellon program opens with an ``M48`` header line. We sniff the first
    handful of lines (skipping leading comments / blank lines) for it. Used to
    rescue drill files with an ambiguous ``.txt`` extension, which no filename
    rule can safely claim (readmes, pick-and-place, and BOM exports share it).
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for _ in range(20):
                line = f.readline(4096)
                if not line:
                    break
                if line.strip().upper().startswith("M48"):
                    return True
    except OSError:
        return False
    return False


def classify_file(path: Path) -> int:
    """Best-guess layer id for ``path`` based on its filename.

    Returns one of :data:`LAYER_ID_TOP` / :data:`LAYER_ID_BOTTOM` / a
    1-based inner id (2..31) / :data:`LAYER_ID_SILK_TOP` /
    :data:`LAYER_ID_SILK_BOT` / :data:`LAYER_ID_OUTLINE` /
    :data:`LAYER_ID_DRILL` / :data:`LAYER_ID_IGNORE`.

    The user always sees the auto-classification in the layer-mapping
    dialog and can reassign anything that came out wrong.
    """
    name = path.name
    # `.txt` is ambiguous: Altium/KiCad NC-drill is commonly emitted as
    # `*.TXT`, but so are readmes / pick-and-place / BOM files. No filename
    # rule can tell them apart, so gate `.txt` on a positive content signal -
    # an Excellon `M48` header - before calling it a drill file. Everything
    # else falls through to the ordinary filename rules (→ Ignore).
    if path.suffix.lower() == ".txt" and _sniff_excellon_header(path):
        return LAYER_ID_DRILL
    for pat, layer_id, inner_group in _CLASSIFIER_RULES:
        m = pat.search(name)
        if not m:
            continue
        if inner_group is not None:
            try:
                n = int(m.group(inner_group))
            except (IndexError, ValueError):
                continue
            if 1 <= n <= MAX_INNER_LAYERS:
                return 1 + n        # Inner1 -> id 2, Inner2 -> id 3, ...
            continue                # out-of-range inner number; try next pattern
        return layer_id
    return LAYER_ID_IGNORE


@dataclass(frozen=True)
class ClassifiedFiles:
    """Result of running every picked path through :func:`classify_file`."""
    by_layer_id: dict[int, list[Path]]   # layer_id -> picked file(s)
    drill_files: list[Path]
    outline_files: list[Path]
    ignored: list[Path]


def classify_files(paths: Iterable[Path]) -> ClassifiedFiles:
    by_layer: dict[int, list[Path]] = {}
    drills: list[Path] = []
    outlines: list[Path] = []
    ignored: list[Path] = []
    for p in paths:
        lid = classify_file(p)
        if lid == LAYER_ID_DRILL:
            drills.append(p)
        elif lid == LAYER_ID_OUTLINE:
            outlines.append(p)
        elif lid == LAYER_ID_IGNORE:
            ignored.append(p)
        else:
            by_layer.setdefault(lid, []).append(p)
    return ClassifiedFiles(
        by_layer_id=by_layer,
        drill_files=drills,
        outline_files=outlines,
        ignored=ignored,
    )


# --- gerbonara primitive → Shapely -------------------------------------------

def _circle_to_polygon(x: float, y: float, r: float) -> shapely.geometry.Polygon:
    # Use shapely's ``buffer`` on a point - gives a uniform-edge circle with
    # quad_segs controlling vertex density. We size quad_segs from the radius
    # so very large copper flashes still have smooth edges.
    if r <= 0:
        return shapely.geometry.Polygon()
    n = max(8, int(2 * 3.14159265 * r / max(ARC_CHORD_TOLERANCE_MM, 1e-6)))
    quad = max(2, min(n // 4, 64))
    return shapely.geometry.Point(x, y).buffer(r, quad_segs=quad)


def _rectangle_to_polygon(x: float, y: float, w: float, h: float,
                          rotation: float = 0.0) -> shapely.geometry.Polygon:
    # gerbonara Rectangle's (x,y) is the CENTRE; ``rotation`` is in
    # **radians** (per gerbonara.graphic_primitives.Rectangle's source -
    # "rotation around center in radians"). shapely.affinity.rotate
    # needs us to opt in via ``use_radians=True``; treating the value as
    # degrees would silently turn a 90° rotation (π/2 ≈ 1.57 rad) into
    # 1.57°, leaving the rectangle effectively un-rotated. That manifests
    # as side-of-chip pads drawn in their pre-rotation (horizontal)
    # orientation, overlapping into a solid blob.
    poly = shapely.geometry.box(x - w / 2.0, y - h / 2.0,
                                x + w / 2.0, y + h / 2.0)
    if rotation:
        poly = shapely.affinity.rotate(poly, rotation, origin=(x, y),
                                       use_radians=True)
    return poly


def _line_to_polygon(x1: float, y1: float, x2: float, y2: float,
                     width: float) -> shapely.geometry.Polygon:
    # Round-capped stroke - matches Gerber's round-aperture stroking when
    # the aperture is a circle, which is by far the common case. Square /
    # rectangular apertures along a draw would need a flat-cap buffer, but
    # gerbonara collapses those into a sequence of Rectangle primitives
    # anyway when rasterising, so the round cap here is the right choice
    # for the Line primitives we actually get.
    if width <= 0:
        return shapely.geometry.Polygon()
    return shapely.geometry.LineString([(x1, y1), (x2, y2)]).buffer(
        width / 2.0, cap_style="round", join_style="round",
    )


def _arc_to_polygon(x1: float, y1: float, x2: float, y2: float,
                    cx: float, cy: float, clockwise: bool,
                    width: float) -> shapely.geometry.Polygon:
    """Discretise the arc to a polyline and buffer to a round-capped stroke.

    Gerber encodes a **full circle** as an arc whose start point equals
    its end point - both atan2 angles are then identical and a naive
    sweep computation gives 0, collapsing the LineString to a single
    point and rendering as a tiny disc the size of the pen tip instead
    of the intended stroked circle. We detect that case (p1 == p2 to
    within a small tolerance) and force a full ±2π sweep. The result of
    stroking a full circle with a pen wider than its radius (≤ r) is a
    solid disc (donut hole closes); a thinner pen produces an annulus.
    Both fall out of the LineString.buffer call below.
    """
    import math
    if width <= 0:
        return shapely.geometry.Polygon()
    r = math.hypot(x1 - cx, y1 - cy)
    if r <= 0:
        return shapely.geometry.Polygon()
    # Full-circle detection: Gerber draws closed circles as arcs with
    # p1 == p2. atan2(0, 0) would be undefined and the sweep would be
    # 0, so handle separately.
    #
    # Only safe because gerbonara resolves quadrant mode during parsing: a
    # deprecated G74 single-quadrant arc whose start == end is a zero-sweep
    # no-op and gerbonara emits NO primitive for it (verified against
    # gerbonara 1.5.0), so a p1 == p2 Arc reaching here is always a genuine
    # G75 multi-quadrant full circle. The r <= 0 guard above additionally
    # rejects a truly degenerate (zero-radius) arc, so this can't synthesise a
    # phantom copper ring from a no-op record.
    epsilon = max(1e-6, r * 1e-9)
    is_full_circle = (abs(x2 - x1) < epsilon and abs(y2 - y1) < epsilon)
    a0 = math.atan2(y1 - cy, x1 - cx)
    if is_full_circle:
        a1 = a0 - 2.0 * math.pi if clockwise else a0 + 2.0 * math.pi
    else:
        a1 = math.atan2(y2 - cy, x2 - cx)
        # Sweep direction - counter-clockwise is standard math (positive
        # delta); Gerber uses clockwise=True for negative-direction arcs.
        if clockwise:
            if a1 > a0:
                a1 -= 2 * math.pi
        else:
            if a1 < a0:
                a1 += 2 * math.pi
    # Number of steps to keep chord error under ARC_CHORD_TOLERANCE_MM.
    # err ≈ r * (1 - cos(dθ/2)); solve for dθ: dθ ≈ 2 * acos(1 - err/r)
    err_ratio = max(min(ARC_CHORD_TOLERANCE_MM / r, 0.99), 1e-6)
    dtheta_max = 2.0 * math.acos(1.0 - err_ratio)
    sweep = abs(a1 - a0)
    n = max(2, int(math.ceil(sweep / dtheta_max)) + 1)
    pts = []
    for i in range(n):
        t = a0 + (a1 - a0) * (i / (n - 1))
        pts.append((cx + r * math.cos(t), cy + r * math.sin(t)))
    return shapely.geometry.LineString(pts).buffer(
        width / 2.0, cap_style="round", join_style="round",
    )


def _tessellate_arcpoly_ring(outline, arc_centers) -> list[tuple[float, float]]:
    """Discretise a gerbonara ``ArcPoly`` (straight + arc segments) to a flat
    ring of ``(x, y)`` points.

    ``outline`` is the list of ring vertices (first and last implicitly
    connected). ``arc_centers`` parallels it: ``None`` for a straight segment,
    or a ``(clockwise, (cx, cy))`` tuple for an arc segment - that is
    gerbonara's own format (see ``gerbonara.graphic_primitives.ArcPoly``:
    "Arc segments have ``(clockwise, (cx, cy))`` tuple with cx, cy being
    absolute coords").

    Two things this gets right that the previous inline code did not:

    * **Unpacking.** Each entry is ``(clockwise, (cx, cy))``, not a bare
      ``(cx, cy)``; the old ``cx, cy = ac`` bound ``cx`` to the bool and
      ``cy`` to the centre tuple, so ``math.hypot`` raised ``TypeError`` on the
      first real arc. That exception propagated up to the per-layer guard in
      :func:`extract_gerber_project`, which dropped the *entire copper layer*
      with only a warning - any region with a rounded (arc) corner lost all
      its copper.
    * **Sweep direction.** Region arcs may sweep up to a full turn and the
      direction is significant (a 270° CW arc and a 90° CCW arc share
      endpoints but bound different areas), so we honour the ``clockwise``
      flag instead of always taking the short way around - the same convention
      :func:`_arc_to_polygon` uses for stroked arcs.
    """
    import math
    pts: list[tuple[float, float]] = []
    n = len(outline)
    for i in range(n):
        x0, y0 = outline[i]
        x1, y1 = outline[(i + 1) % n]
        pts.append((float(x0), float(y0)))
        ac = arc_centers[i] if arc_centers and i < len(arc_centers) else None
        if ac is None:
            continue  # straight segment
        clockwise, center = ac
        if (clockwise is None or center is None
                or center[0] is None or center[1] is None):
            continue  # gerbonara's straight-segment sentinel form
        cx, cy = center
        r = math.hypot(x0 - cx, y0 - cy)
        if r <= 0:
            continue
        a0 = math.atan2(y0 - cy, x0 - cx)
        epsilon = max(1e-6, r * 1e-9)
        if abs(x1 - x0) < epsilon and abs(y1 - y0) < epsilon:
            # Full-circle segment (start == end): force a whole turn in the
            # flagged direction rather than collapsing to a zero sweep.
            a1 = a0 - 2.0 * math.pi if clockwise else a0 + 2.0 * math.pi
        else:
            a1 = math.atan2(y1 - cy, x1 - cx)
            # clockwise=True is a negative-direction (CW) sweep in math coords.
            if clockwise:
                if a1 > a0:
                    a1 -= 2 * math.pi
            else:
                if a1 < a0:
                    a1 += 2 * math.pi
        delta = a1 - a0
        err_ratio = max(min(ARC_CHORD_TOLERANCE_MM / r, 0.99), 1e-6)
        dtheta_max = 2.0 * math.acos(1.0 - err_ratio)
        steps = max(2, int(math.ceil(abs(delta) / dtheta_max)))
        for k in range(1, steps):
            t = a0 + delta * (k / steps)
            pts.append((cx + r * math.cos(t), cy + r * math.sin(t)))
    return pts


def _arcpoly_to_polygon(outline, arc_centers) -> shapely.geometry.Polygon:
    """Region (filled polygon) - straight + arc segments.

    Discretises via :func:`_tessellate_arcpoly_ring` (which handles gerbonara's
    ``(clockwise, (cx, cy))`` arc format and arc direction) and lets shapely
    repair any self-intersection.
    """
    if len(outline) < 3:
        return shapely.geometry.Polygon()
    pts = _tessellate_arcpoly_ring(outline, arc_centers)
    # Close ring implicitly; let shapely figure out validity.
    poly = shapely.geometry.Polygon(pts)
    if not is_valid(poly):
        poly = shapely.make_valid(poly)
        # ``make_valid`` may return a MultiPolygon or GeometryCollection;
        # caller will handle that by accepting any (multi)polygon.
    return poly


def _primitive_to_polygon(prim):
    """Dispatch one gerbonara graphic_primitive → Shapely polygon.

    Reference single-primitive rasteriser. :func:`render_gerber_to_shapely`
    no longer calls this on its hot path (it batches strokes by width and
    caches flashes), but this keeps the per-primitive mapping in one readable
    place and is handy for tests / one-off conversions.
    """
    import gerbonara.graphic_primitives as gp
    if isinstance(prim, gp.Circle):
        return _circle_to_polygon(prim.x, prim.y, prim.r)
    if isinstance(prim, gp.Rectangle):
        return _rectangle_to_polygon(prim.x, prim.y, prim.w, prim.h,
                                     getattr(prim, "rotation", 0.0))
    if isinstance(prim, gp.Line):
        return _line_to_polygon(prim.x1, prim.y1, prim.x2, prim.y2, prim.width)
    if isinstance(prim, gp.Arc):
        return _arc_to_polygon(prim.x1, prim.y1, prim.x2, prim.y2,
                               prim.cx, prim.cy, prim.clockwise, prim.width)
    if isinstance(prim, gp.ArcPoly):
        return _arcpoly_to_polygon(prim.outline, prim.arc_centers)
    log.debug("Unhandled gerbonara primitive type: %s", type(prim).__name__)
    return shapely.geometry.Polygon()


def _flash_polygon_cached(prim, cache: dict) -> shapely.geometry.Polygon | None:
    """Rasterise one flashed aperture (``gp.Circle`` / ``gp.Rectangle``) to a
    Shapely polygon, caching the *unit* shape (built at the origin) keyed on
    its rounded aperture parameters and translating it to the flash position.

    Real boards flash the same aperture hundreds to thousands of times (every
    pad of a given size, every via land); building each one from scratch calls
    ``Point.buffer`` / ``box`` + ``affinity.rotate`` afresh, and gerbonara
    re-expands the aperture per flash. Rounding the shape params to the
    nanometre and reusing one buffered template per distinct aperture, then
    ``affinity.translate``-ing it, is geometrically identical (buffer / rotate
    are translation-invariant) but collapses the per-flash cost to a cheap
    coordinate shift.

    Returns ``None`` for a degenerate (zero-size) aperture or an unhandled
    primitive type so the caller can skip it.
    """
    import gerbonara.graphic_primitives as gp
    if isinstance(prim, gp.Circle):
        r = float(prim.r)
        if r <= 0:
            return None
        key = ("C", round(r, 6))
        unit = cache.get(key)
        if unit is None:
            unit = _circle_to_polygon(0.0, 0.0, r)
            cache[key] = unit
        return shapely.affinity.translate(unit, float(prim.x), float(prim.y))
    if isinstance(prim, gp.Rectangle):
        w = float(prim.w)
        h = float(prim.h)
        if w <= 0 or h <= 0:
            return None
        rot = float(getattr(prim, "rotation", 0.0))
        # Rotation is about the rectangle centre; building at the origin and
        # translating is equivalent to building in place (see _rectangle_to_
        # polygon: origin=(x, y) there, origin=(0, 0) here + translate).
        key = ("R", round(w, 6), round(h, 6), round(rot, 9))
        unit = cache.get(key)
        if unit is None:
            unit = _rectangle_to_polygon(0.0, 0.0, w, h, rot)
            cache[key] = unit
        return shapely.affinity.translate(unit, float(prim.x), float(prim.y))
    return None


@dataclass(frozen=True)
class _ResolvedFlash:
    """A hole-bearing aperture flash whose hole was resolved locally (``pad −
    hole``) before entering the polarity-flip machinery - see
    :func:`_resolve_hole_flashes`. Always dark (added copper); the hole is
    already carved out of ``poly``."""
    poly: shapely.geometry.base.BaseGeometry


def _flash_with_hole_cached(prim, hole_rs: tuple[float, ...],
                            cache: dict) -> shapely.geometry.Polygon | None:
    """Rasterise a hole-bearing flash to ``pad − hole(s)`` as one polygon,
    caching the *unit* composite (built at the origin) keyed on the pad + hole
    parameters and translating it to the flash position.

    Concentric hole circles are subtracted from the pad locally, so the hole is
    transparent only to the pad's own copper - never to whatever copper already
    sits under the flash (Gerber spec §4.4.6). Shares ``cache`` with
    :func:`_flash_polygon_cached`; the ``"CH"`` / ``"RH"`` key prefixes keep the
    two namespaces from colliding.
    """
    import gerbonara.graphic_primitives as gp
    if isinstance(prim, gp.Circle):
        R = float(prim.r)
        if R <= 0:
            return None
        key = ("CH", round(R, 6), hole_rs)
        unit = cache.get(key)
        if unit is None:
            unit = _circle_to_polygon(0.0, 0.0, R)
            for hr in hole_rs:
                unit = unit.difference(_circle_to_polygon(0.0, 0.0, hr))
            cache[key] = unit
        return shapely.affinity.translate(unit, float(prim.x), float(prim.y))
    if isinstance(prim, gp.Rectangle):
        w = float(prim.w)
        h = float(prim.h)
        if w <= 0 or h <= 0:
            return None
        rot = float(getattr(prim, "rotation", 0.0))
        key = ("RH", round(w, 6), round(h, 6), round(rot, 9), hole_rs)
        unit = cache.get(key)
        if unit is None:
            unit = _rectangle_to_polygon(0.0, 0.0, w, h, rot)
            for hr in hole_rs:
                unit = unit.difference(_circle_to_polygon(0.0, 0.0, hr))
            cache[key] = unit
        return shapely.affinity.translate(unit, float(prim.x), float(prim.y))
    return None


def _is_concentric_hole(clr, flash) -> bool:
    """True if ``clr`` is a clear ``Circle`` that is the aperture hole of the
    dark ``flash`` primitive: concentric with it and contained within it.

    gerbonara renders a hole-bearing standard aperture as the dark pad followed
    by a clear ``Circle`` at the same centre (see the review's finding 4.1 and
    the ``ADD..C,ODXhole`` / ``ADD..R,WXHXhole`` apertures). Detecting the pair
    lets us build ``pad − hole`` locally instead of letting the clear circle
    subtract from every previously-accumulated object underneath."""
    import gerbonara.graphic_primitives as gp
    if not isinstance(clr, gp.Circle):
        return False
    if bool(getattr(clr, "polarity_dark", True)):
        return False  # a hole is a CLEAR circle
    r = float(clr.r)
    if r <= 0:
        return False
    tol = 1e-6  # mm - gerbonara emits pad and hole at the identical flash centre
    if (abs(float(clr.x) - float(flash.x)) > tol
            or abs(float(clr.y) - float(flash.y)) > tol):
        return False
    # A genuine aperture hole is strictly smaller than the pad it sits in. If a
    # concentric clear is *larger* than the pad it is not a standard hole (it is
    # some deliberate clearance) - leave it to the normal polarity path.
    if isinstance(flash, gp.Circle):
        return r < float(flash.r) - 1e-9
    if isinstance(flash, gp.Rectangle):
        return 2.0 * r < min(float(flash.w), float(flash.h)) - 1e-9
    return False


def _resolve_hole_flashes(prims: list, cache: dict) -> list:
    """Pre-pass over one graphic object's primitive list that folds each
    hole-bearing flash (dark pad + concentric clear circle(s)) into a single
    ``pad − hole`` polygon, yielding a :class:`_ResolvedFlash` in its place.

    Every other primitive passes through untouched and in order, so the
    caller's polarity-flip batching is unchanged for real clears. Only the
    aperture-hole clears - which the photoplotter treats as transparent to
    underlying copper, not as a subtraction from it - are pulled out of the
    stream here."""
    import gerbonara.graphic_primitives as gp
    out: list = []
    i = 0
    n = len(prims)
    while i < n:
        prim = prims[i]
        if (bool(getattr(prim, "polarity_dark", False))
                and isinstance(prim, (gp.Circle, gp.Rectangle))):
            holes = []
            j = i + 1
            while j < n and _is_concentric_hole(prims[j], prim):
                holes.append(prims[j])
                j += 1
            if holes:
                hole_rs = tuple(round(float(h.r), 6) for h in holes)
                poly = _flash_with_hole_cached(prim, hole_rs, cache)
                if poly is not None and not poly.is_empty:
                    out.append(_ResolvedFlash(poly))
                i = j
                continue
        out.append(prim)
        i += 1
    return out


def _bbox_limited_difference(
    base: shapely.geometry.base.BaseGeometry,
    cutter: shapely.geometry.base.BaseGeometry,
) -> shapely.geometry.base.BaseGeometry:
    """``base.difference(cutter)`` but only the components of ``base`` whose
    bounding box meets ``cutter``'s are fed through GEOS; components that don't
    overlap the cutter are passed through untouched and re-unioned.

    A clear batch only affects copper it physically overlaps, so on a layer
    with many separate copper islands (the common case once aperture holes are
    resolved locally, per finding 4.1) a localized clear no longer pays a
    full-layer difference against every island. The result is identical to
    ``base.difference(cutter)``."""
    if base.is_empty or cutter.is_empty:
        return base
    comps = _polygons_in(base)
    if len(comps) <= 1:
        # A single (possibly holed) polygon - nothing to split; the difference
        # against it is unavoidable.
        return base.difference(cutter)
    cminx, cminy, cmaxx, cmaxy = cutter.bounds
    untouched: list[shapely.geometry.Polygon] = []
    affected: list[shapely.geometry.Polygon] = []
    for c in comps:
        minx, miny, maxx, maxy = c.bounds
        if maxx < cminx or minx > cmaxx or maxy < cminy or miny > cmaxy:
            untouched.append(c)
        else:
            affected.append(c)
    if not affected:
        return base
    cut = shapely.ops.unary_union(affected).difference(cutter)
    if not untouched:
        return cut
    return shapely.ops.unary_union([cut, *untouched])


# A dark↔clear polarity flip forces a flush (union / difference of the
# accumulated batch) that can't be avoided without breaking the photoplotter
# stream semantics. A file that interleaves polarity per pour degrades to
# O(flips × layer complexity); log a warning past this many flips so a
# pathologically-authored layer is identifiable from the Messages tab / log.
_POLARITY_FLIP_WARN_THRESHOLD: int = 50


_STEP_REPEAT_RE = re.compile(r"[\s%]*SR(?:X(\d+)Y(\d+))?")
_REPEAT_HOLE_RE = re.compile(r"^\s*R(\d+)", re.MULTILINE)
_IP_NEG_RE = re.compile(r"%\s*IP\s*NEG\s*\*\s*%", re.IGNORECASE)


def _gerber_is_negative_image(gerber_path: Path) -> bool:
    """True if the Gerber file carries an ``%IPNEG*%`` (image-polarity
    negative) statement - the deprecated way plane layers are plotted as
    negative artwork. Sniffs the raw text (the header sits in the first few
    hundred bytes) rather than relying on gerbonara, which does not expose the
    resolved image polarity on the parsed file object."""
    try:
        # Read only the first 4 KB - the IP header sits in the first few
        # hundred bytes. read_text() would decode the ENTIRE file (tens of MB on
        # a dense copper layer) just to slice off the head, once per copper
        # layer, on top of gerbonara's own full parse.
        with gerber_path.open("r", errors="replace") as f:
            head = f.read(4096)
    except OSError:
        return False
    return bool(_IP_NEG_RE.search(head))


def _check_film_text(text: str, name: str) -> None:
    """Refuse a film that would take gerbonara hours, or all the memory, to
    parse. Each limit is far above what a CAD tool writes."""
    statements = text.split("*")
    # gerbonara searches on from every character of a text that no * ends.
    if (len(statements[-1].strip()) > MAX_LOOSE_FILM_TEXT
            or any(len(run) > MAX_LOOSE_FILM_TEXT
                   for part in statements if len(part) > MAX_LOOSE_FILM_TEXT
                   for run in part.split("%")[:-1])):
        raise TooLargeError(f"{name} is not a Gerber file: it has a long text "
                            "that no * ends")
    # A step-and-repeat block copies its contents X times Y times.
    total = 0
    copies = 1
    for part in statements:
        m = _STEP_REPEAT_RE.match(part)
        if m is not None:
            copies = (int(m[1][:9]) * int(m[2][:9])) if m[1] else 1
            total += copies
        elif copies > 1:
            total += copies
        if total > MAX_FILM_REPEATS:
            raise TooLargeError(f"{name} repeats its contents too many times "
                                "(step and repeat)")


def _open_film(path: Path):
    """Read a Gerber film with gerbonara, once its text is known to be sane."""
    from gerbonara import GerberFile

    check_size(path, MAX_FILM_BYTES)
    with open(path) as f:
        text = f.read()
    _check_film_text(text, path.name)
    return GerberFile.from_string(text, filename=path)


StrokeKey = tuple


def _stroke_key(obj) -> StrokeKey | None:
    """Identity of a dark stroke (Line or Arc) for matching across films:
    its ends (and centre, for an arc) and width, in mm on the
    :data:`OUTLINE_STROKE_MATCH_MM` grid, independent of drawing direction.
    ``None`` for anything else (flashes, regions, clear strokes)."""
    import gerbonara.graphic_objects as go
    from gerbonara.utils import MM

    if not isinstance(obj, (go.Line, go.Arc)) or not obj.polarity_dark:
        return None
    try:
        width = float(obj.aperture.equivalent_width(MM))
    except Exception:
        return None

    def q(v: float) -> int:
        return round(MM(v, obj.unit) / OUTLINE_STROKE_MATCH_MM)

    a = (q(obj.x1), q(obj.y1))
    b = (q(obj.x2), q(obj.y2))
    w = round(width / OUTLINE_STROKE_MATCH_MM)
    if isinstance(obj, go.Line):
        return ("line", *min(a, b), *max(a, b), w)
    # Arc centre is stored relative to its start point.
    c = (q(obj.x1 + obj.cx), q(obj.y1 + obj.cy))
    clockwise = bool(obj.clockwise)
    if b < a:   # the same arc drawn the other way round
        a, b, clockwise = b, a, not clockwise
    return ("arc", *a, *b, *c, clockwise, w)


def _same_file(a: Path, b: Path) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return Path(a) == Path(b)


def outline_stroke_keys(outline_path: Path) -> frozenset:
    """The strokes drawn on a board-outline / profile film, as
    :func:`_stroke_key` identities. Empty if the film cannot be read."""

    try:
        gf = _open_film(Path(outline_path))
    except Exception as e:
        log.warning("Gerber: could not read outline %s for stroke matching (%s)",
                    outline_path.name, e)
        return frozenset()
    keys = (_stroke_key(o) for o in gf.objects)
    return frozenset(k for k in keys if k is not None)


def render_gerber_to_shapely(gerber_path: Path) -> shapely.geometry.base.BaseGeometry:
    """Open ``gerber_path`` with gerbonara and rasterise every object into one
    Shapely (Multi)Polygon. Polarity-aware: dark primitives are unioned,
    clear primitives are subtracted in stream order (mirrors how a Gerber
    photoplotter would resolve a layer).

    Returns ``Polygon`` / ``MultiPolygon`` / empty ``GeometryCollection``.
    """
    return render_copper_gerber(gerber_path)[0]


def render_copper_gerber(gerber_path: Path, outline_strokes: frozenset = frozenset(),
                         ) -> tuple[shapely.geometry.base.BaseGeometry, int]:
    """:func:`render_gerber_to_shapely`, leaving out every dark stroke that
    is also on the board-outline film (``outline_strokes``, from
    :func:`outline_stroke_keys`). Returns ``(geometry, strokes left out)``.

    CAD tools can add the board outline to every plot (Altium: the Board
    layer); on a copper film that stroke is artwork, not copper, and imported
    as copper it becomes a ring round the board edge that joins every pour
    reaching the edge. Only a stroke present on the outline film itself is
    dropped, so copper merely running along the edge is kept. A negative
    (plane) film keeps everything: there a dark stroke removes copper.
    """
    from gerbonara.utils import MM
    import gerbonara.graphic_primitives as gp

    gf = _open_film(Path(gerber_path))

    # Negative-image (%IPNEG / deprecated %IP NEG) detection. A negative
    # internal-plane plot (Altium's default .GP<n> artwork) draws the
    # anti-pads/clearances as artwork against an implied solid-copper field.
    # gerbonara does not synthesise that field, so the layer otherwise renders
    # as a few tiny discs at the anti-pad sites - the plane the tool most needs
    # is lost. Sniff the raw text for the IP-negative statement; if present,
    # seed the accumulator with a flood over the object bounding box and treat
    # every object as a CLEAR that carves the anti-pads out of the field. The
    # bbox is a local proxy for the board outline (unavailable here) - slightly
    # undersized at the board edge, but vastly better than tiny-disc output.
    # Guarded on the statement, so a normal positive layer is never touched.
    _is_negative = _gerber_is_negative_image(gerber_path)
    _neg_background = None
    if _is_negative:
        try:
            (x0, y0), (x1, y1) = gf.bounding_box(MM)
            pad = 0.5  # mm - small margin so edge anti-pads stay inside
            _neg_background = shapely.geometry.box(
                x0 - pad, y0 - pad, x1 + pad, y1 + pad)
            log.warning(
                "%s: negative-image (IP NEG) layer - flooding the object "
                "bounding box and subtracting clears. Plane extent is "
                "approximated by the artwork bbox, not the board outline; "
                "verify the plane copper near the board edge.",
                gerber_path.name,
            )
        except Exception as e:
            log.warning("%s: negative-image layer but bbox flood failed (%s) "
                        "- layer may render empty.", gerber_path.name, e)

    # Stream the objects in file order, batching consecutive same-polarity
    # primitives into one unary_union per batch (much faster than unioning
    # one-by-one). When polarity flips, apply the accumulated dark batch
    # to the running shape with ``union``, or the clear batch with
    # ``difference``.
    #
    # Within a batch, stroked primitives (Lines / Arcs) are grouped by pen
    # width and buffered ONCE per width as a single MultiLineString -
    # geometrically identical to buffering each stroke separately (buffer
    # distributes over union), but one GEOS call instead of N. Flashed
    # apertures (Circles / Rectangles) go through a per-aperture template
    # cache (see :func:`_flash_polygon_cached`).
    accumulated: shapely.geometry.base.BaseGeometry = (
        _neg_background if _neg_background is not None
        else shapely.geometry.Polygon())
    batch_polys: list[shapely.geometry.base.BaseGeometry] = []
    batch_lines_by_width: dict[float, list[shapely.geometry.LineString]] = {}
    batch_dark = True
    flash_cache: dict = {}
    flip_count = 0

    def _flush() -> None:
        nonlocal accumulated
        parts: list[shapely.geometry.base.BaseGeometry] = list(batch_polys)
        for width, lines in batch_lines_by_width.items():
            geom: shapely.geometry.base.BaseGeometry = (
                lines[0] if len(lines) == 1
                else shapely.geometry.MultiLineString(lines)
            )
            parts.append(geom.buffer(width / 2.0, cap_style="round",
                                     join_style="round"))
        if not parts:
            return
        merged = shapely.ops.unary_union(parts)
        accumulated = (accumulated.union(merged)
                       if batch_dark
                       else _bbox_limited_difference(accumulated, merged))

    skipped = 0
    skip = outline_strokes if (outline_strokes and not _is_negative) else frozenset()
    n_prims = 0
    for obj in gf.objects:
        if skip and _stroke_key(obj) in skip:
            skipped += 1
            continue
        prims = list(obj.to_primitives(MM))
        n_prims += len(prims)
        if n_prims > MAX_FILM_PRIMITIVES:
            raise TooLargeError(f"{gerber_path.name} draws more than "
                                f"{MAX_FILM_PRIMITIVES:,} shapes")
        # Positive images: fold each hole-bearing flash (dark pad + concentric
        # clear circle) into one ``pad − hole`` polygon so the hole stays
        # transparent to the pad's own copper but never erases copper already
        # laid down underneath it (Gerber spec §4.4.6 - finding 4.1). Negative
        # images already invert polarity below and are planes, not pad flashes,
        # so we leave that path untouched.
        items = prims if _is_negative else _resolve_hole_flashes(prims, flash_cache)
        for prim in items:
            if isinstance(prim, _ResolvedFlash):
                # A resolved hole-flash is always added copper (dark). Respect
                # the batch's polarity boundary exactly like a real primitive.
                if batch_dark is False and (batch_polys or batch_lines_by_width):
                    _flush()
                    batch_polys = []
                    batch_lines_by_width = {}
                    flip_count += 1
                batch_dark = True
                if not prim.poly.is_empty:
                    batch_polys.append(prim.poly)
                continue
            is_dark = bool(prim.polarity_dark)
            if _is_negative:
                # The dark anti-pad/clearance artwork of a negative image must
                # be SUBTRACTED from the seeded copper field (and any explicit
                # clear becomes added copper). Flip the sense here rather than
                # relying on gerbonara, whose IPNEG handling leaves these
                # objects dark in this version.
                is_dark = not is_dark
            if is_dark != batch_dark and (batch_polys or batch_lines_by_width):
                _flush()
                batch_polys = []
                batch_lines_by_width = {}
                flip_count += 1
            batch_dark = is_dark
            if isinstance(prim, gp.Line):
                w = float(prim.width)
                if w <= 0:
                    continue
                batch_lines_by_width.setdefault(round(w, 6), []).append(
                    shapely.geometry.LineString(
                        [(prim.x1, prim.y1), (prim.x2, prim.y2)]))
            elif isinstance(prim, gp.Arc):
                w = float(prim.width)
                if w <= 0:
                    continue
                pts = _discretise_arc_to_points(
                    prim.x1, prim.y1, prim.x2, prim.y2,
                    prim.cx, prim.cy, prim.clockwise)
                if len(pts) < 2:
                    continue
                batch_lines_by_width.setdefault(round(w, 6), []).append(
                    shapely.geometry.LineString(pts))
            elif isinstance(prim, (gp.Circle, gp.Rectangle)):
                poly = _flash_polygon_cached(prim, flash_cache)
                if poly is not None and not poly.is_empty:
                    batch_polys.append(poly)
            elif isinstance(prim, gp.ArcPoly):
                poly = _arcpoly_to_polygon(prim.outline, prim.arc_centers)
                if not poly.is_empty:
                    batch_polys.append(poly)
            else:
                log.debug("Unhandled gerbonara primitive type: %s",
                          type(prim).__name__)
    if batch_polys or batch_lines_by_width:
        _flush()
    if flip_count >= _POLARITY_FLIP_WARN_THRESHOLD:
        log.warning(
            "%s: %d dark/clear polarity flips - each forces a full-layer "
            "union/difference, so render time on this layer scales with the "
            "flip count. If this layer is slow, the source Gerber interleaves "
            "positive and clearance artwork per pour.",
            gerber_path.name, flip_count,
        )
    else:
        log.debug("%s: %d polarity flip(s)", gerber_path.name, flip_count)
    if not is_valid(accumulated):
        accumulated = shapely.make_valid(accumulated)
    if skipped:
        log.info("%s: left out %d board-outline stroke(s) drawn on the copper film",
                 gerber_path.name, skipped)
    return accumulated, skipped


def render_artwork(paths: list[Path]
                   ) -> list[shapely.geometry.base.BaseGeometry | Exception]:
    """Each silkscreen or mask film as one shape, or why it has none. Drawn in
    other processes, so that :func:`cancel_active_gerber_pool` can end it."""
    global _active_gerber_pool
    if not paths:
        return []
    out: list = []
    n_workers = min(os.cpu_count() or 1, len(paths), 4)
    with ProcessPoolExecutor(max_workers=n_workers) as pool:
        with _active_gerber_pool_lock:
            _active_gerber_pool = pool
        try:
            for job in [pool.submit(render_gerber_to_shapely, p) for p in paths]:
                try:
                    out.append(job.result())
                except Exception as e:
                    out.append(e)
        finally:
            with _active_gerber_pool_lock:
                if _active_gerber_pool is pool:
                    _active_gerber_pool = None
    return out


def render_outline_to_shapely(gerber_path: Path
                              ) -> shapely.geometry.base.BaseGeometry:
    """Outline / mech layers are typically strokes, not flooded copper. We
    render them the same way (round-stroked Lines / Arcs), then take the
    convex hull as a fallback if the strokes form an open curve."""
    # The same per-primitive rasteriser already handles stroked lines/arcs
    # as round-capped buffers; the resulting MultiPolygon outlines the
    # board boundary. The caller takes the largest ring's exterior.
    return render_gerber_to_shapely(gerber_path)


def _discretise_arc_to_points(x1: float, y1: float, x2: float, y2: float,
                              cx: float, cy: float,
                              clockwise: bool) -> list[tuple[float, float]]:
    """Sample an arc to chord points at ARC_CHORD_TOLERANCE_MM. Returns
    points from (x1,y1) → (x2,y2) inclusive, with intermediate vertices.
    Empty list if radius is zero.
    """
    import math
    r = math.hypot(x1 - cx, y1 - cy)
    if r <= 0:
        return []
    epsilon = max(1e-6, r * 1e-9)
    is_full = (abs(x2 - x1) < epsilon and abs(y2 - y1) < epsilon)
    a0 = math.atan2(y1 - cy, x1 - cx)
    if is_full:
        a1 = a0 - 2.0 * math.pi if clockwise else a0 + 2.0 * math.pi
    else:
        a1 = math.atan2(y2 - cy, x2 - cx)
        if clockwise:
            if a1 > a0:
                a1 -= 2 * math.pi
        else:
            if a1 < a0:
                a1 += 2 * math.pi
    err_ratio = max(min(ARC_CHORD_TOLERANCE_MM / r, 0.99), 1e-6)
    dtheta_max = 2.0 * math.acos(1.0 - err_ratio)
    sweep = abs(a1 - a0)
    n = max(2, int(math.ceil(sweep / dtheta_max)) + 1)
    # Vectorised: one np.cos/sin over the angle vector instead of per-point trig
    # (the old comprehension also re-evaluated the angle expression twice/point).
    angs = a0 + (a1 - a0) * (np.arange(n) / (n - 1))
    xs = cx + r * np.cos(angs)
    ys = cy + r * np.sin(angs)
    return list(zip(xs.tolist(), ys.tolist()))


def render_outline_to_polyline(gerber_path: Path) -> tuple[Pt2D, ...]:
    """Fast path for board-outline gerbers.

    Skips the polygon-buffer-and-union pipeline used by
    :func:`render_gerber_to_shapely` (which can take ~10s on a stroked
    outline because every line gets a thick round-capped buffer and
    every flash gets unioned). Walks gerbonara primitives, collects
    segment endpoints (discretising arcs), and stitches them into
    closed rings by endpoint matching. Returns the largest-area closed
    ring as a ``Pt2D`` tuple matching the format
    :meth:`ExtractedProject.board_outline` expects.

    Falls back to ``render_outline_to_shapely`` + ``_outline_points`` if
    no closed ring can be stitched from the segments.
    """
    from gerbonara.utils import MM
    import gerbonara.graphic_primitives as gp

    gf = _open_film(Path(gerber_path))
    segments: list[tuple[tuple[float, float], tuple[float, float]]] = []
    arcpoly_rings: list[list[tuple[float, float]]] = []
    for obj in gf.objects:
        for prim in obj.to_primitives(MM):
            if isinstance(prim, gp.Line):
                segments.append(((prim.x1, prim.y1), (prim.x2, prim.y2)))
            elif isinstance(prim, gp.Arc):
                pts = _discretise_arc_to_points(
                    prim.x1, prim.y1, prim.x2, prim.y2,
                    prim.cx, prim.cy, prim.clockwise,
                )
                for i in range(len(pts) - 1):
                    segments.append((pts[i], pts[i + 1]))
            elif isinstance(prim, gp.ArcPoly):
                # Each ArcPoly is already a closed region. A board-outline
                # layer routinely carries SEVERAL - the board contour plus
                # cutouts, mousebites, or fiducial keepouts - and there is no
                # guarantee the true contour comes first (a cutout or fiducial
                # can precede it). Collect them all and pick the largest by
                # area below, rather than returning whichever came first.
                # Shares the same correct arc handling as the copper path.
                ring = _tessellate_arcpoly_ring(prim.outline, prim.arc_centers)
                if len(ring) >= 3:
                    arcpoly_rings.append(ring)
            # Circles / rectangles on an outline layer are typically pad
            # flashes for fiducials etc; not part of the board boundary.

    if not segments and not arcpoly_rings:
        return ()

    # Stitch segments into rings by endpoint hashing. Greedy walk: from
    # each unused segment, follow connected endpoints (with float
    # tolerance) until the ring closes or no candidate remains.
    from collections import defaultdict, deque

    def key(p: tuple[float, float]) -> tuple[int, int]:
        # 1e-6 mm quantisation tolerates the float noise gerbonara emits
        # when it converts inch/imperial coordinates.
        return (int(round(p[0] * 1e6)), int(round(p[1] * 1e6)))

    endpoint_map: dict[tuple[int, int], deque[tuple[int, int]]] = defaultdict(deque)
    for i, (a, b) in enumerate(segments):
        endpoint_map[key(a)].append((i, 0))
        endpoint_map[key(b)].append((i, 1))

    used = [False] * len(segments)
    rings: list[list[tuple[float, float]]] = []
    for start in range(len(segments)):
        if used[start]:
            continue
        a, b = segments[start]
        ring: list[tuple[float, float]] = [a, b]
        used[start] = True
        start_key = key(a)
        while True:
            tail_key = key(ring[-1])
            if tail_key == start_key and len(ring) >= 4:
                break
            next_pick: tuple[int, tuple[float, float]] | None = None
            ends = endpoint_map[tail_key]
            while ends:
                cand_i, which_end = ends.popleft()
                if used[cand_i]:
                    continue
                cand_a, cand_b = segments[cand_i]
                next_pick = (cand_i, cand_b if which_end == 0 else cand_a)
                break
            if next_pick is None:
                break
            used[next_pick[0]] = True
            ring.append(next_pick[1])
        if len(ring) >= 4 and key(ring[0]) == key(ring[-1]):
            rings.append(ring)

    # Candidate rings come from two sources: stitched Line/Arc strokes and
    # standalone ArcPoly regions. Pick the largest-area ring across BOTH so a
    # small cutout / fiducial can never win over the real board contour.
    candidates = rings + arcpoly_rings
    if not candidates:
        # Couldn't stitch a closed loop - fall back to the slow path so
        # we still get *some* outline (convex-hull-ish via the buffered
        # union pipeline).
        outline_geom = render_outline_to_shapely(gerber_path)
        return _outline_points(outline_geom)

    # Absolute polygon area via the shoelace formula. Uses a modular index so
    # it is correct whether the ring is explicitly closed (stitched rings
    # carry a duplicated first==last vertex) or open (ArcPoly rings do not) -
    # the wrap-around closing edge is zero-length in the closed case.
    def shoelace(pts: list[tuple[float, float]]) -> float:
        n = len(pts)
        s = 0.0
        for i in range(n):
            x0, y0 = pts[i]
            x1, y1 = pts[(i + 1) % n]
            s += x0 * y1 - x1 * y0
        return 0.5 * abs(s)

    biggest = max(candidates, key=shoelace)
    # Drop the duplicated closing vertex to match _outline_points convention.
    if len(biggest) >= 2 and key(biggest[0]) == key(biggest[-1]):
        biggest = biggest[:-1]
    return tuple(Pt2D(float(x), float(y)) for x, y in biggest)


# --- copper layer → RawShapeBasedRegion list ---------------------------------

def _polygons_in(geom: shapely.geometry.base.BaseGeometry
                 ) -> list[shapely.geometry.Polygon]:
    """Flatten a (Multi)Polygon / GeometryCollection to a list of Polygons."""
    if geom.is_empty:
        return []
    if isinstance(geom, shapely.geometry.Polygon):
        return [geom]
    if isinstance(geom, shapely.geometry.MultiPolygon):
        return list(geom.geoms)
    if isinstance(geom, shapely.geometry.GeometryCollection):
        out: list[shapely.geometry.Polygon] = []
        for g in geom.geoms:
            out.extend(_polygons_in(g))
        return out
    return []


def _polygon_to_shape_based_region(
    poly: shapely.geometry.Polygon, layer_id: int,
) -> RawShapeBasedRegion:
    """One connected copper polygon → one RawShapeBasedRegion record.

    Vertices come back as straight ``RawRegionVertex`` (no arc info) since
    Shapely flattens everything to polylines after the rasteriser pass.
    """
    outline = tuple(
        RawRegionVertex(pos=Pt2D(float(x), float(y)))
        for x, y in poly.exterior.coords[:-1]   # drop the closing dup
    )
    holes: list[tuple[Pt2D, ...]] = []
    for ring in poly.interiors:
        holes.append(tuple(Pt2D(float(x), float(y)) for x, y in ring.coords[:-1]))
    return RawShapeBasedRegion(
        outline=outline,
        holes=tuple(holes),
        layer_id=layer_id,
        net_index=NO_NET,
        kind=0,
        is_polygon_outline=False,
        is_keepout=False,
        is_board_cutout=False,
        polygon_index=NO_POLYGON,
    )


# --- drill (Excellon + Gerber X2) → RawVia ----------------------------------

def _is_gerber_x2_drill(path: Path) -> bool:
    """Sniff the first ~30 lines for a Gerber X2 ``%TF.FileFunction,…,Drill``
    (or ``…,Route`` / ``…,Mixed``) attribute. Gerber starts with ``%``;
    Excellon starts with ``M48`` / a comment / coordinates, so this is a safe
    discriminator regardless of the file extension the user picked.
    """
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            head = "".join(f.readline() for _ in range(30))
    except OSError:
        return False
    m = re.search(r"%TF\.FileFunction,([^*]+)\*%", head)
    if not m:
        return False
    last = m.group(1).rsplit(",", 1)[-1].strip().lower()
    return last in {"drill", "route", "mixed"}


def _x2_drill_span_to_layer_ids(
    file_function: tuple[str, ...] | None,
    ordered_layer_ids: list[int],
) -> tuple[int, int] | None:
    """Translate the X2 ``%TF.FileFunction`` span into FYPA layer ids.

    FileFunction is e.g. ``('Plated', '1', '16', 'PTH', 'Drill')`` - the two
    integers are **1-based physical layer positions** (1 = top, N = bottom)
    in the originating CAD. We map position k → ``ordered_layer_ids[k-1]``.

    Returns ``None`` when either physical position falls **outside** the
    imported stack (``< 1`` or ``> len(ordered_layer_ids)``). The old code
    clamped out-of-range positions to the nearest end of the imported stack,
    which fabricates a layer span: a ``Plated,2,5`` buried via imported into a
    Top/In4/Bottom subset clamped to In4→Bottom, cross-connecting copper the
    via never touched. Cross-connecting planes is the one failure mode a PDN
    tool must not have, so the caller drops such a file with a loud warning
    instead. A file with no numeric span (a plain through-drill) still defaults
    to the full imported top↔bottom.

    Note the in-range mapping still assumes the imported layers are the full
    contiguous stack top-down; a non-contiguous subset can mis-map even
    in-range positions, but that needs the originating stack depth we don't
    have here - the out-of-range drop covers the cross-plane hazard.
    """
    if not ordered_layer_ids:
        return (LAYER_ID_TOP, LAYER_ID_BOTTOM)
    n = len(ordered_layer_ids)
    start_pos = end_pos = None
    if file_function is not None:
        for token in file_function:
            try:
                v = int(token)
            except (TypeError, ValueError):
                continue
            if start_pos is None:
                start_pos = v
            else:
                end_pos = v
                break
    if start_pos is None or end_pos is None:
        return (ordered_layer_ids[0], ordered_layer_ids[-1])
    lo, hi = sorted((start_pos, end_pos))
    if lo < 1 or hi > n:
        return None  # references layer positions we didn't import - caller drops
    return (ordered_layer_ids[lo - 1], ordered_layer_ids[hi - 1])


def _stamp_slot_chain(
    x1: float, y1: float, x2: float, y2: float, width_mm: float,
    is_npth: bool, layer_start: int, layer_end: int,
    vias: list[RawVia], npth: list[RawHole],
) -> None:
    """Discretise a routed/oval slot (``(x1,y1)``→``(x2,y2)``, ``width_mm``
    bore) into a chain of overlapping circular stamps so the slot bridges the
    layer pair across its full length (plated → vias) or is drawn along its
    length (non-plated → holes). Shared by the Gerber-X2 and Excellon drill
    paths and the Excellon rout-mode / G85 slot handling."""
    import math
    length = math.hypot(x2 - x1, y2 - y1)
    step = max(width_mm / 2.0, 1e-3)
    if not length / step < MAX_ROUT_STAMPS:
        raise TooLargeError(f"a slot {length:.4g} mm long and {width_mm:.4g} mm "
                            "wide is not a drill slot")
    n_stamps = max(2, int(math.ceil(length / step)) + 1)
    if len(vias) + len(npth) + n_stamps > MAX_DRILL_HOLES:
        raise TooLargeError(f"the drill files have more than "
                            f"{MAX_DRILL_HOLES:,} holes")
    for i in range(n_stamps):
        t = i / (n_stamps - 1) if n_stamps > 1 else 0.0
        cx = x1 + (x2 - x1) * t
        cy = y1 + (y2 - y1) * t
        if is_npth:
            npth.append(RawHole(center=Pt2D(cx, cy), diameter_mm=width_mm))
        else:
            vias.append(RawVia(
                center=Pt2D(cx, cy),
                diameter_mm=width_mm + VIA_ANNULAR_RING_HEURISTIC_MM,
                hole_diameter_mm=width_mm,
                layer_start=layer_start,
                layer_end=layer_end,
                net_index=NO_NET,
            ))


_G85_RE = re.compile(r"G85", re.IGNORECASE)


def _preprocess_excellon_g85(text: str) -> tuple[str, int]:
    """Split inline G85 canned-slot cycles so gerbonara can parse the file.

    gerbonara 1.5.0 has no G85 rule and raises on the first ``G85`` line,
    aborting the ENTIRE drill file - so a single oval hole exported as G85
    (a very common CAM option) silently drops every via in the file. We split
    each ``X..Y..G85X..Y..`` line at the ``G85`` token into two coordinate
    hits: both slot endpoints become drill hits of the active tool, so the
    layer pair is bridged at each end (the slot middle isn't stamped, but that
    is a strict improvement over losing the file). Because we only insert a
    line break - never touch the coordinate tokens - gerbonara's format /
    zero-suppression detection is unaffected. Returns ``(text, n_slots)``."""
    if "G85" not in text.upper():
        return text, 0
    n = 0
    out: list[str] = []
    for line in text.splitlines():
        if _G85_RE.search(line):
            out.append(_G85_RE.sub("\n", line))
            n += 1
        else:
            out.append(line)
    return "\n".join(out), n


def _check_drill_repeats(text: str) -> None:
    """Refuse a program whose R (repeat hole) commands ask for more holes than
    any board has: gerbonara makes a record for each of them."""
    if sum(int(n[:9]) for n in _REPEAT_HOLE_RE.findall(text)) > MAX_DRILL_HOLES:
        raise TooLargeError("it repeats a hole too many times")


def _gerber_drill_to_vias(
    path: Path,
    ordered_layer_ids: list[int],
) -> tuple[list[RawVia], list[RawHole], list[str]]:
    """Parse one Gerber X2 drill file → ``RawVia`` + ``RawHole`` records.

    Plated (PTH / blind / buried / microvia) files become vias: round
    flashes (``gp.Circle`` primitives) → one via each; routed slots
    (``gp.Line`` primitives - common for oval component-lead holes) get
    discretised into a chain of overlapping circular via stamps so they
    bridge the layer pair across the slot's full length in the FEM mesh.

    NonPlated files (mechanical / mounting holes) carry no electrical role,
    so each flash / slot becomes a ``RawHole`` instead - drawn as the
    "Non Plated TH" Board Features overlay but never meshed.
    """
    import gerbonara.graphic_primitives as gp
    from gerbonara.utils import MM

    vias: list[RawVia] = []
    npth: list[RawHole] = []
    warnings: list[str] = []
    try:
        gf = _open_film(Path(path))
    except Exception as e:
        warnings.append(
            f"Couldn't parse Gerber drill file {path.name} "
            f"({type(e).__name__}: {e}); skipping."
        )
        return vias, npth, warnings

    file_function = gf.file_attrs.get(".FileFunction") if gf.file_attrs else None
    # NonPlated = mechanical mounting holes, no electrical role - collect
    # them as NPTH holes (drawn, not meshed) rather than vias.
    is_npth = bool(file_function
                   and file_function[0].strip().lower() == "nonplated")

    span = _x2_drill_span_to_layer_ids(file_function, ordered_layer_ids)
    if span is None:
        ff = ",".join(file_function) if file_function else "?"
        warnings.append(
            f"{path.name}: drill span ({ff}) references layer positions "
            f"outside the {len(ordered_layer_ids)} imported copper layer(s); "
            f"dropping this drill file rather than mapping its vias to a "
            f"fabricated layer span that could cross-connect planes the vias "
            f"never touch. Re-import with the full copper stack to include "
            f"these vias."
        )
        return vias, npth, warnings
    layer_start, layer_end = span

    for obj in gf.objects:
        for prim in obj.to_primitives(MM):
            if isinstance(prim, gp.Circle):
                diam = 2.0 * float(prim.r)
                if diam <= 0:
                    continue
                if is_npth:
                    npth.append(RawHole(
                        center=Pt2D(float(prim.x), float(prim.y)),
                        diameter_mm=diam,
                    ))
                    continue
                vias.append(RawVia(
                    center=Pt2D(float(prim.x), float(prim.y)),
                    diameter_mm=diam + VIA_ANNULAR_RING_HEURISTIC_MM,
                    hole_diameter_mm=diam,
                    layer_start=layer_start,
                    layer_end=layer_end,
                    net_index=NO_NET,
                ))
            elif isinstance(prim, gp.Line):
                # Routed slot (oblong hole): stamp circular vias along the
                # path so the bridge between layers spans the full slot.
                w = float(prim.width)
                if w <= 0:
                    continue
                try:
                    _stamp_slot_chain(
                        float(prim.x1), float(prim.y1),
                        float(prim.x2), float(prim.y2), w,
                        is_npth, layer_start, layer_end, vias, npth,
                    )
                except TooLargeError as e:
                    warnings.append(f"Skipping a slot in {path.name} ({e}).")
            # Arcs / regions in a drill file are uncommon; ignore quietly.
    return vias, npth, warnings


def _excellon_to_vias(
    drill_paths: list[Path],
    ordered_layer_ids: list[int],
) -> tuple[list[RawVia], list[RawHole], list[str]]:
    """Parse every Excellon drill file → ``RawVia`` + ``RawHole`` records.

    Plated hits become vias spanning the top↔bottom of the imported stack
    (Excellon carries no layer-span info). Explicitly non-plated tools
    become NPTH holes (drawn, not meshed) instead of being discarded.
    """
    import gerbonara.graphic_objects as go
    from gerbonara import ExcellonFile
    from gerbonara.utils import MM

    vias: list[RawVia] = []
    npth: list[RawHole] = []
    warnings: list[str] = []
    top_layer_id = ordered_layer_ids[0] if ordered_layer_ids else LAYER_ID_TOP
    bottom_layer_id = (
        ordered_layer_ids[-1] if ordered_layer_ids else LAYER_ID_BOTTOM
    )
    for path in drill_paths:
        try:
            check_size(path, MAX_DRILL_BYTES)
            raw = path.read_text(errors="replace")
        except (OSError, TooLargeError) as e:
            warnings.append(f"Couldn't read drill file {path.name} ({e}); skipping.")
            continue
        cleaned, n_g85 = _preprocess_excellon_g85(raw)
        if n_g85:
            warnings.append(
                f"{path.name}: {n_g85} G85 canned-slot cycle(s) split into "
                f"endpoint drill hits (gerbonara can't parse G85) - the slot "
                f"ends are bridged but the slot middle is not stamped."
            )
        try:
            _check_drill_repeats(cleaned)
            ef = ExcellonFile.from_string(cleaned, filename=str(path))
        except Exception as e:  # SyntaxError, ValueError, …
            warnings.append(
                f"Couldn't parse drill file {path.name} ({type(e).__name__}: "
                f"{e}); skipping."
            )
            continue

        # KiCad marks non-plated drill files with a `TF.FileFunction,NonPlated`
        # comment that gerbonara stores but does not act on; honour it so an
        # NPTH file's holes don't become full-stack plated vias.
        file_is_npth = _excellon_comments_say_nonplated(getattr(ef, "comments", ()))

        n_objs = 0
        for d in ef.objects:
            try:
                tool = d.tool        # ExcellonTool
                diam_mm = float(tool.equivalent_width(MM))
                if diam_mm <= 0:
                    continue
                # Per-tool plating (Altium magic comment) overrides the
                # file-level NonPlated hint; fall back to the file hint.
                tool_plated = getattr(tool, "plated", None)
                is_npth = (tool_plated is False) or (
                    tool_plated is None and file_is_npth)

                if isinstance(d, go.Line):
                    # Rout-mode slot (KiCad's default slot output): stamp a
                    # chain along the slot instead of raising on the missing
                    # `.x`/`.y` (which silently dropped the slot as a
                    # "malformed record").
                    x1 = float(MM.convert_from(d.unit, d.x1))
                    y1 = float(MM.convert_from(d.unit, d.y1))
                    x2 = float(MM.convert_from(d.unit, d.x2))
                    y2 = float(MM.convert_from(d.unit, d.y2))
                    _stamp_slot_chain(
                        x1, y1, x2, y2, diam_mm, is_npth,
                        top_layer_id, bottom_layer_id, vias, npth,
                    )
                    n_objs += 1
                    continue

                if isinstance(d, go.Arc):
                    # Rout-mode ARC slot (a G02/G03 rout move). Discretise the
                    # arc to chord points and stamp a via/hole chain along each
                    # chord, so a curved slot bridges the layer pair along its
                    # full length instead of falling into the generic
                    # exception path below as an unnamed "malformed record".
                    x1 = float(MM.convert_from(d.unit, d.x1))
                    y1 = float(MM.convert_from(d.unit, d.y1))
                    x2 = float(MM.convert_from(d.unit, d.x2))
                    y2 = float(MM.convert_from(d.unit, d.y2))
                    cx = float(MM.convert_from(d.unit, d.cx))
                    cy = float(MM.convert_from(d.unit, d.cy))
                    arc_pts = _discretise_arc_to_points(
                        x1, y1, x2, y2, cx, cy, bool(d.clockwise))
                    if len(arc_pts) < 2:
                        arc_pts = [(x1, y1), (x2, y2)]
                    for k in range(len(arc_pts) - 1):
                        (ax, ay), (bx, by) = arc_pts[k], arc_pts[k + 1]
                        _stamp_slot_chain(
                            ax, ay, bx, by, diam_mm, is_npth,
                            top_layer_id, bottom_layer_id, vias, npth,
                        )
                    n_objs += 1
                    continue

                # Let gerbonara handle inch/mm conversion. Its LengthUnit
                # ``__str__`` returns the shorthand ("in"), so an old
                # ``str(d.unit) == "inch"`` check never matched and inch drill
                # files came through 25.4x too small. ``convert_from`` is
                # unit-aware and a no-op for mm / unit-less files.
                x = float(MM.convert_from(d.unit, d.x))
                y = float(MM.convert_from(d.unit, d.y))
            except Exception as e:
                warnings.append(
                    f"Skipping unsupported {type(d).__name__} drill record in "
                    f"{path.name} ({type(e).__name__}: {e})."
                )
                continue
            n_objs += 1
            if is_npth:
                npth.append(RawHole(center=Pt2D(x, y), diameter_mm=diam_mm))
                continue
            vias.append(RawVia(
                center=Pt2D(x, y),
                diameter_mm=diam_mm + VIA_ANNULAR_RING_HEURISTIC_MM,
                hole_diameter_mm=diam_mm,
                layer_start=top_layer_id,
                layer_end=bottom_layer_id,
                net_index=NO_NET,
            ))
        if n_objs == 0:
            # A drill file that parsed to zero objects is almost always a parse
            # degradation (an unsupported construct gerbonara skipped), not a
            # genuinely empty file - surface it loudly rather than silently
            # importing a board with no interlayer bridges from this file.
            warnings.append(
                f"{path.name}: parsed to 0 drill hits - the file may use an "
                f"unsupported construct; no vias/holes imported from it."
            )
    return vias, npth, warnings


def _excellon_comments_say_nonplated(comments) -> bool:
    """True when an Excellon file's comments carry a KiCad-style
    ``TF.FileFunction,NonPlated`` attribute (gerbonara stores comments but
    doesn't parse the embedded file-function attribute)."""
    for c in comments or ():
        text = str(c).lower()
        if "filefunction" in text and "nonplated" in text.replace(" ", ""):
            return True
    return False


def _drill_files_to_vias(
    drill_paths: list[Path],
    ordered_layer_ids: list[int],
) -> tuple[tuple[RawVia, ...], tuple[RawHole, ...], list[str]]:
    """Dispatch each drill file to the Gerber X2 or Excellon parser based on
    its actual content (filename is a hint, not authoritative). Returns
    ``(vias, npth_holes, warnings)``."""
    vias: list[RawVia] = []
    npth: list[RawHole] = []
    warnings: list[str] = []
    excellon_batch: list[Path] = []
    for path in drill_paths:
        if _is_gerber_x2_drill(path):
            v, h, w = _gerber_drill_to_vias(path, ordered_layer_ids)
            vias.extend(v)
            npth.extend(h)
            warnings.extend(w)
        else:
            excellon_batch.append(path)
    if excellon_batch:
        v, h, w = _excellon_to_vias(excellon_batch, ordered_layer_ids)
        vias.extend(v)
        npth.extend(h)
        warnings.extend(w)
    return tuple(vias), tuple(npth), warnings


# --- public entry point ------------------------------------------------------

@dataclass(frozen=True)
class GerberStackupLayer:
    """One row in the user's stackup dialog.

    A thin transport dataclass; converted to :class:`RawStackupLayer` inside
    :func:`extract_gerber_project`.
    """
    layer_id: int                       # 1 = Top, 32 = Bottom, 2..31 = inner
    name: str
    copper_thickness_mm: float
    # Thickness of the dielectric SITTING BELOW this copper layer (between
    # this layer and the next copper layer down the stack). 0.0 for Bottom.
    dielectric_thickness_mm: float


def _build_stackup(layers: list[GerberStackupLayer],
                   ordered_layer_ids: list[int]
                   ) -> tuple[RawStackupLayer, ...]:
    """Convert the dialog's stackup spec to ``RawStackupLayer`` records,
    chained via ``next_layer_id`` in the order the user specified.

    ``ordered_layer_ids`` is the active copper stack Top→Bottom (extracted
    from the layer assignments). ``layers`` carries the per-id thickness
    info - must have one entry per id in ``ordered_layer_ids``.
    """
    by_id = {L.layer_id: L for L in layers}
    out: list[RawStackupLayer] = []
    for i, lid in enumerate(ordered_layer_ids):
        L = by_id.get(lid)
        if L is None:
            # Shouldn't happen if the dialog populated correctly, but
            # default to 1 oz copper + 0.2 mm dielectric so we still
            # produce a usable record.
            L = GerberStackupLayer(
                layer_id=lid, name=f"L{i + 1}",
                copper_thickness_mm=0.035,
                dielectric_thickness_mm=0.2,
            )
        next_id = ordered_layer_ids[i + 1] if i + 1 < len(ordered_layer_ids) else 0
        out.append(RawStackupLayer(
            layer_id=L.layer_id,
            name=L.name,
            copper_thickness_mm=L.copper_thickness_mm,
            dielectric_thickness_mm=(
                L.dielectric_thickness_mm
                if next_id != 0
                else 0.0
            ),
            next_layer_id=next_id,
            is_plane=False,
            plane_net_name=None,
            mech_enabled=True,
        ))
    return tuple(out)


def _outline_points(outline_geom: shapely.geometry.base.BaseGeometry
                    ) -> tuple[Pt2D, ...]:
    """Take the largest polygon's exterior ring as the board outline."""
    polys = _polygons_in(outline_geom)
    if not polys:
        return ()
    biggest = max(polys, key=lambda p: p.area)
    return tuple(Pt2D(float(x), float(y))
                 for x, y in biggest.exterior.coords[:-1])


# How far past the drill wall copper may stop and still count as touching
# the hole. Covers arc tessellation (``ARC_CHORD_TOLERANCE_MM``) of a pad
# flashed at exactly the drill size, while staying well inside the smallest
# real pour clearance around a hole (~0.1 mm).
VIA_WALL_CONTACT_TOLERANCE_MM: float = 0.025


def _mark_unconnected_via_layers(
    vias: list[RawVia],
    geom_by_layer: dict[int, shapely.geometry.base.BaseGeometry],
    ordered_layer_ids: list[int],
) -> list[RawVia]:
    """Record, per plated drill hit, the layers in its span where no copper
    reaches the drill wall (``RawVia.unconnected_layer_ids``).

    A drill file has no pad data, so every hit would otherwise get a
    heuristic pad disc (drill + ``VIA_ANNULAR_RING_HEURISTIC_MM``) on every
    layer it passes through. Where the layer's copper is cleared back from
    the hole - a mounting hole through a pour of another net, a via through
    a plane it doesn't belong to - that disc reaches across the clearance
    and shorts the hole to the surrounding pour (Hermes Mezz: a 2.7 mm
    no-net mounting hole with 0.1 mm pour clearances tied GND on seven
    layers to the +3V3D pour on G5). The Gerber artwork says what the
    plating actually touches: the hole connects a layer only if that
    layer's rendered copper reaches within
    ``VIA_WALL_CONTACT_TOLERANCE_MM`` of the drill wall."""
    pos = {lid: i for i, lid in enumerate(ordered_layer_ids)}
    n = len(vias)
    xs = np.fromiter((v.center.x for v in vias), dtype=np.float64, count=n)
    ys = np.fromiter((v.center.y for v in vias), dtype=np.float64, count=n)
    radii = np.fromiter(
        (0.5 * max(float(v.hole_diameter_mm), 0.0)
         + VIA_WALL_CONTACT_TOLERANCE_MM for v in vias),
        dtype=np.float64, count=n)
    walls = shapely.buffer(shapely.points(xs, ys), radii, quad_segs=8)
    # touches[lid][i]: copper on layer ``lid`` reaches via ``i``'s wall.
    touches: dict[int, np.ndarray] = {}
    for lid in ordered_layer_ids:
        geom = geom_by_layer.get(lid)
        if geom is None or geom.is_empty:
            touches[lid] = np.zeros(n, dtype=bool)
            continue
        try:
            shapely.prepare(geom)
            touches[lid] = np.asarray(shapely.intersects(geom, walls),
                                      dtype=bool)
        except Exception:
            # Invalid geometry: keep the old behaviour (connected) on this
            # layer rather than dropping every via's connection to it.
            log.warning("Gerber: via/copper contact test failed on layer %d; "
                        "treating every hole as connected there.", lid,
                        exc_info=True)
            touches[lid] = np.ones(n, dtype=bool)
    out: list[RawVia] = []
    n_pairs = 0
    n_vias = 0
    for i, v in enumerate(vias):
        a, b = pos.get(v.layer_start), pos.get(v.layer_end)
        if a is None or b is None:
            out.append(v)
            continue
        lo, hi = (a, b) if a <= b else (b, a)
        skip = tuple(lid for lid in ordered_layer_ids[lo:hi + 1]
                     if not touches[lid][i])
        if skip:
            n_pairs += len(skip)
            n_vias += 1
            v = dataclasses.replace(v, unconnected_layer_ids=skip)
        out.append(v)
    log.info("Gerber: %d of %d plated hole(s) have no copper at the drill "
             "wall on some layer (%d hole/layer pair(s) left unconnected).",
             n_vias, n, n_pairs)
    return out


def extract_gerber_project(
    *,
    copper_files: dict[int, Path],
    drill_files: list[Path],
    outline_file: Path | None,
    stackup: list[GerberStackupLayer],
    pseudo_prjpcb_path: Path,
    progress_cb=None,
) -> tuple[ExtractedProject, list[str]]:
    """Build an :class:`ExtractedProject` from a set of Gerber + Excellon files.

    Parameters
    ----------
    copper_files
        ``{layer_id: gerber_path}`` for each copper layer to import. ``layer_id``
        follows Altium convention (1 = Top, 32 = Bottom, 2..31 = inner).
        Multiple files per layer are not supported in this version - pass the
        already-merged copper if you have positive + clearance plots.
    drill_files
        List of NC-Drill (Excellon) paths. May be empty; missing drill data
        produces a warning but otherwise leaves the board solvable for
        single-layer rails or via free editor markers.
    outline_file
        Optional path to a board-outline / mechanical Gerber. ``None`` falls
        back to the bounding box of the unioned copper.
    stackup
        One :class:`GerberStackupLayer` per copper layer in ``copper_files``.
    pseudo_prjpcb_path
        Synthetic Altium-style project path used as the "project identity"
        key downstream (cache dir naming, metadata round-trip). Typically the
        ``.fypa`` file's path or a placeholder next to the gerbers; it does
        not need to exist on disk.

    Returns
    -------
    ``(extracted_project, warnings)`` - ``warnings`` is a list of
    human-readable strings to surface in the viewer's Messages tab.
    """
    warnings: list[str] = []

    def _progress(stage=None, substage=None):
        if progress_cb is None:
            return
        try:
            progress_cb(stage, substage)
        except Exception:
            # Never let a UI callback failure abort the import.
            pass

    # 1. Rasterise each copper layer → list of connected-component
    #    RawShapeBasedRegions. The per-layer render_gerber_to_shapely
    #    call is pure-CPU (gerbonara parse + Shapely/GEOS booleans) and
    #    each layer is independent, so for >1 layer we fan out to a
    #    ProcessPoolExecutor and gather (Multi)Polygon results back.
    #    Windows uses spawn - keep the worker function module-level
    #    (render_gerber_to_shapely is) and pass plain Paths.
    sbr_records: list[RawShapeBasedRegion] = []
    all_copper: list[shapely.geometry.base.BaseGeometry] = []
    # Every entry in copper_files is a COPPER layer. A render failure here is
    # missing copper - a silently-wrong answer for a power-delivery tool - so
    # unlike a soft outline/drill failure we collect these and hard-fail the
    # whole import below rather than opening a viewer with layers quietly
    # absent (traced only by a Messages-tab line). Collected across all layers
    # first so the error names every failure, not just the first.
    failed_copper_layers: list[str] = []
    items = list(copper_files.items())
    # Cap workers: too many spawned Python processes on Windows just
    # thrash memory + I/O without speeding anything up.
    n_workers = min(os.cpu_count() or 1, len(items), 8)
    geom_by_layer: dict[int, shapely.geometry.base.BaseGeometry] = {}
    # Strokes of the board-outline film. A copper film that repeats them
    # (Altium's Board layer added to every plot) has them left out of its
    # copper; without an outline film nothing is left out.
    # A film mapped as both copper and outline is never filtered against
    # itself: every one of its strokes would match.
    outline_is_copper = outline_file is not None and any(
        _same_file(outline_file, p) for p in copper_files.values())
    outline_strokes = (outline_stroke_keys(outline_file)
                       if outline_file is not None and not outline_is_copper
                       else frozenset())
    outline_dropped: dict[int, int] = {}
    t_render0 = time.monotonic()
    _progress(stage=f"Rendering {len(items)} Gerber layers…",
              substage=f"0 / {len(items)} done")
    if n_workers > 1 and len(items) > 1:
        log.info("Gerber: rendering %d layers in parallel (workers=%d)",
                 len(items), n_workers)
        global _active_gerber_pool
        with ProcessPoolExecutor(max_workers=n_workers) as pool:
            with _active_gerber_pool_lock:
                _active_gerber_pool = pool
            try:
                fut_to_meta = {
                    pool.submit(render_copper_gerber, path, outline_strokes):
                        (layer_id, path)
                    for layer_id, path in items
                }
                from concurrent.futures import as_completed
                done = 0
                for fut in as_completed(fut_to_meta):
                    layer_id, path = fut_to_meta[fut]
                    try:
                        geom_by_layer[layer_id], outline_dropped[layer_id] = (
                            fut.result())
                        log.info("Gerber: rendered layer %d (%s)",
                                 layer_id, path.name)
                    except Exception as e:
                        failed_copper_layers.append(
                            f"layer {layer_id} ({path.name}): "
                            f"{type(e).__name__}: {e}"
                        )
                    done += 1
                    _progress(substage=f"{done} / {len(items)} done "
                                       f"(latest: {path.name})")
            finally:
                with _active_gerber_pool_lock:
                    if _active_gerber_pool is pool:
                        _active_gerber_pool = None
    else:
        for idx, (layer_id, path) in enumerate(items, start=1):
            log.info("Gerber: rendering layer %d (%s)", layer_id, path.name)
            try:
                geom_by_layer[layer_id], outline_dropped[layer_id] = (
                    render_copper_gerber(path, outline_strokes))
            except Exception as e:
                failed_copper_layers.append(
                    f"layer {layer_id} ({path.name}): "
                    f"{type(e).__name__}: {e}"
                )
            _progress(substage=f"{idx} / {len(items)} done "
                               f"(latest: {path.name})")
    log.info("Gerber: per-layer render total %.2fs (%d layer(s))",
             time.monotonic() - t_render0, len(geom_by_layer))
    films = [copper_files[lid].name for lid, _p in items
             if outline_dropped.get(lid)]
    if films:
        n = len(films)
        warnings.append(
            f"Ignored the board outline drawn on {n} copper "
            f"film{'s' if n != 1 else ''} ({', '.join(films)}): "
            f"{sum(outline_dropped.values())} stroke(s) that are also on the "
            f"outline film {outline_file.name if outline_file else ''} were not "
            "treated as copper."
        )
    if failed_copper_layers:
        # Abort the import rather than proceed with missing copper. The caller
        # (_GerberImportWorker) surfaces this as a failure dialog; outline /
        # drill render failures stay soft (warnings) because a missing board
        # outline or drill still leaves the copper solve meaningful.
        raise RuntimeError(
            "Failed to render "
            f"{len(failed_copper_layers)} of {len(items)} copper layer(s); "
            "aborting import so the board isn't opened with copper missing:\n  "
            + "\n  ".join(failed_copper_layers)
        )
    # Iterate input order so sbr_records / all_copper are deterministic.
    _progress(stage="Building shape-based region records…", substage="")
    t_sbr0 = time.monotonic()
    for layer_id, _path in items:
        geom = geom_by_layer.get(layer_id)
        if geom is None:
            continue
        for poly in _polygons_in(geom):
            if poly.area <= 0:
                continue
            sbr_records.append(_polygon_to_shape_based_region(poly, layer_id))
        if not geom.is_empty:
            all_copper.append(geom)
    log.info("Gerber: SBR assembly took %.2fs (%d records)",
             time.monotonic() - t_sbr0, len(sbr_records))

    # 2. Drill → Vias. Excellon has no span info so its hits span the full
    #    top↔bottom of the imported stack; Gerber X2 drill files (.GBR<n>)
    #    carry per-file span in %TF.FileFunction so microvias / blind /
    #    buried vias come out with the correct layer pair.
    _progress(stage="Reading drill files…", substage="")
    t_drill0 = time.monotonic()
    ordered_ids = sorted(copper_files.keys(), key=lambda i: (i == LAYER_ID_BOTTOM, i))
    # Sort so Top=1 first, inner ids next ascending, Bottom=32 last.
    if not ordered_ids:
        ordered_ids = [LAYER_ID_TOP, LAYER_ID_BOTTOM]
    if drill_files:
        vias, npth_holes, drill_warnings = _drill_files_to_vias(
            drill_files, ordered_ids)
        warnings.extend(drill_warnings)
        if not vias and not npth_holes:
            warnings.append(
                "Drill file(s) supplied but produced no via records "
                f"({', '.join(p.name for p in drill_files)}). Multi-layer "
                "rails will need editor directives or copper names to "
                "bridge layers."
            )
    else:
        vias = ()
        npth_holes = ()
        warnings.append(
            "No drill file provided (Excellon .drl/.xln/.tap/.nc or Gerber X2 "
            ".GBR<n>). Vias / through-hole pads won't be reconstructed; "
            "multi-layer rails will need editor directives or copper names "
            "to bridge layers."
        )
    if vias:
        vias = tuple(_mark_unconnected_via_layers(
            list(vias), geom_by_layer, ordered_ids))
    log.info("Gerber: drill/vias took %.2fs (%d via(s))",
             time.monotonic() - t_drill0, len(vias))

    # 3. Board outline. Prefer an explicit outline file; fall back to
    #    bounding box of unioned copper.
    _progress(stage="Building board outline…", substage="")
    t_outline0 = time.monotonic()
    board_outline: tuple[Pt2D, ...] = ()
    if outline_file is not None:
        try:
            board_outline = render_outline_to_polyline(outline_file)
        except Exception as e:
            warnings.append(
                f"Couldn't render outline {outline_file.name} "
                f"({type(e).__name__}: {e}); using copper bounding box."
            )
    if not board_outline and all_copper:
        # bbox(union(A,B,...)) == bbox of bbox-union, so skip the (very
        # expensive on big boards) unary_union call and just min/max
        # over each layer geometry's bounds.
        bounds = [g.bounds for g in all_copper if not g.is_empty]
        if bounds:
            minx = min(b[0] for b in bounds)
            miny = min(b[1] for b in bounds)
            maxx = max(b[2] for b in bounds)
            maxy = max(b[3] for b in bounds)
            board_outline = (
                Pt2D(minx, miny), Pt2D(maxx, miny),
                Pt2D(maxx, maxy), Pt2D(minx, maxy),
            )
    log.info("Gerber: board outline took %.2fs (%s, %d pts)",
             time.monotonic() - t_outline0,
             "from outline file" if outline_file is not None else "from copper bbox",
             len(board_outline))

    # 4. Stackup, chained Top → Bottom in the order the user imported.
    if not stackup:
        warnings.append(
            "Stackup is empty; downstream conductance will be zero. "
            "This board won't solve."
        )
        stackup_records: tuple[RawStackupLayer, ...] = ()
    else:
        stackup_records = _build_stackup(stackup, ordered_ids)

    # 5. Assemble. Nets / pads / pcb_components / sch_components / tracks /
    #    arcs / fills / regions all stay empty - the geometry builder
    #    handles a project where copper lives entirely in
    #    ``shape_based_regions``.
    project = ExtractedProject(
        prjpcb_path=pseudo_prjpcb_path,
        pcbdoc_path=pseudo_prjpcb_path,
        tracks=(),
        arcs=(),
        vias=vias,
        pads=(),
        regions=(),
        shape_based_regions=tuple(sbr_records),
        fills=(),
        pcb_components=(),
        nets=(),
        stackup=stackup_records,
        sch_components=(),
        board_origin_mm=Pt2D(0.0, 0.0),
        board_outline=board_outline,
        texts=(),
        npth_holes=tuple(npth_holes),
    )
    log.info(
        "Gerber extract complete: %d layers, %d SBR polygons, %d vias, "
        "%d NPTH holes, outline_pts=%d",
        len(copper_files), len(sbr_records), len(vias), len(npth_holes),
        len(board_outline),
    )
    return project, warnings

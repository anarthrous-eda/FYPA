"""Clipper2-backed copper fuse - a fast, in-process alternative to
``shapely.union_all`` for FYPA's per-(layer, net) copper union
(see :func:`fypa.altium_geometry._parallel_union_buckets`).

Backed by `pyclipr` (Clipper2 via pybind11). Unlike a subprocess CAD kernel it
runs *in-process* and takes / returns numpy arrays - no serialization, no temp
files. On real boards the raw Clipper2 union is ~16× faster than GEOS; end to
end (including the shapely rebuild the mesher needs) it benchmarks ~2× faster
than FYPA's threaded ``shapely.union_all`` path, with more headroom available by
feeding rings straight to the triangulator instead of rebuilding shapely.

Backend chosen by ``$FYPA_FUSE_BACKEND`` (default ``"clipper"``):

* ``"clipper"`` (default) - fuse with Clipper2, falling back to
  ``shapely.union_all`` on *any* error (and automatically falling back when
  pyclipr isn't importable), so a board can never fail to build because of this
  path. This is what a normal run uses.
* ``"shapely"`` - force the legacy path; pyclipr is never called. The opt-out.
* ``"verify"`` - fuse with Clipper2 **and** shapely, compare per bucket, and on
  any area disagreement beyond :data:`_VERIFY_TOL_MM2` keep the shapely result
  and log. Use this (or ``tools/bench_fuse.py``) to re-qualify a board.

The Clipper2 path falls back on *exceptions*; it does not catch a silently
valid-but-wrong result. ``verify`` mode is the guard for that - run it
periodically / when geometry handling changes.

Correctness recipe (validated on real boards to µm):

* scale mm → integer at ``1/grid_size`` (1 µm at the usual ``grid_size=1e-3``);
* orient exteriors CCW / holes CW - Clipper2's union respects winding, while
  ``shapely.union_all`` ignores it, so FYPA's inconsistently-wound buffered
  pieces would otherwise cancel into spurious holes;
* ``Union`` with ``FillRule.NonZero``;
* rebuild outer + holes from the returned ``PolyTree`` hierarchy.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import shapely
import shapely.geometry
from shapely.geometry.base import BaseGeometry

from pdnsolver.deep_stack import with_deep_stack

log = logging.getLogger(__name__)

try:  # optional - FYPA imports and runs fine without it (default backend)
    import pyclipr
except Exception:  # pragma: no cover - absence is the default state
    pyclipr = None

# The optional bridge builds against the engine in the pinned source release.
# Keep pyclipr for verification and for unsupported input or wheel versions.
_native_fuse = None
if pyclipr is not None and os.environ.get("FYPA_DISABLE_NATIVE") != "1":
    try:
        from pyclipr.version import __version__ as _binding_version

        if _binding_version == "0.1.8" and pyclipr.clipperVersion == "2.0.1":
            from importlib import import_module

            _native_fuse = import_module("fypa._clipper_native").fuse
    except (ImportError, AttributeError, OSError):
        pass

# Integer scale used when grid_size is None (display-only geometry, no snap):
# 1 nm, far finer than any PCB feature, so the integerisation is lossless.
_DEFAULT_SCALE = 1_000_000
# Per-bucket area agreement tolerance for "verify" mode. Matches the µm-level
# residual seen between Clipper2 and GEOS at the shared 1 µm snap.
_VERIFY_TOL_MM2 = 1.0e-3


def clipper_available() -> bool:
    """True when the optional ``pyclipr`` backend is importable."""
    return pyclipr is not None


def backend() -> str:
    """Selected fuse backend: ``clipper`` (default), ``shapely`` or ``verify``.

    Defaults to ``clipper`` so a normal run gets the faster path with no env
    var set; it falls back to shapely automatically if pyclipr is missing or a
    bucket errors. Set ``FYPA_FUSE_BACKEND=shapely`` to force the legacy path."""
    return os.environ.get("FYPA_FUSE_BACKEND", "clipper").strip().lower()


# ---------------------------------------------------------------------------
# Geometry-in: oriented rings as numpy arrays
# ---------------------------------------------------------------------------

def _signed_area(pts: np.ndarray) -> float:
    """Shoelace signed area; >0 is CCW. Vectorised so we never pay shapely's
    geometry-rebuilding ``orient`` cost on the hot path.

    Shapely rings are closed (last vertex == first), so the wrap-around term
    of the shoelace sum is identically zero and a plain slice-and-dot gives
    the full sum without ``np.roll`` - which allocates two temporary copies
    per call and dominated this function in profiling (~5x slower)."""
    x = pts[:, 0]
    y = pts[:, 1]
    return 0.5 * float(np.dot(x[:-1], y[1:]) - np.dot(x[1:], y[:-1]))


def _iter_polygons(geom: BaseGeometry):
    gt = geom.geom_type
    if gt == "Polygon":
        yield geom
    elif gt in ("MultiPolygon", "GeometryCollection"):
        for g in geom.geoms:
            if g.geom_type == "Polygon" and not g.is_empty:
                yield g


def _rings_of(geom: BaseGeometry) -> list[np.ndarray]:
    """Oriented rings (exterior CCW, holes CW) as ``(N, 2)`` float arrays."""
    rings: list[np.ndarray] = []
    for poly in _iter_polygons(geom):
        if poly.is_empty:
            continue
        # shapely.get_coordinates runs the coordinate copy in C; np.asarray
        # on the CoordinateSequence goes through a slower per-vertex path.
        ext = shapely.get_coordinates(poly.exterior)
        if _signed_area(ext) < 0.0:
            ext = ext[::-1]
        rings.append(ext)
        for interior in poly.interiors:
            h = shapely.get_coordinates(interior)
            if _signed_area(h) > 0.0:  # holes must wind opposite the exterior
                h = h[::-1]
            rings.append(h)
    return rings


def _scale_for(grid_size: float | None) -> int:
    if grid_size and grid_size > 0:
        return max(1, round(1.0 / grid_size))
    return _DEFAULT_SCALE


# ---------------------------------------------------------------------------
# Rings-out: PolyTree -> shapely
# ---------------------------------------------------------------------------

def _tree_contours(node):
    """Ordered (outer, holes) arrays from a Clipper2 PolyTreeD.

    Each hole's children are islands (new outers), handled by recursion.
    Both the scalar and batched conversions visit them in this order.
    """
    for child in node.children:
        if child.isHole:
            yield from _tree_contours(child)
            continue
        outer = child.polygon
        if len(outer) >= 3:
            holes = [ring for h in child.children
                     if h.isHole and len(ring := h.polygon) >= 3]
            yield outer, holes
        for h in child.children:
            yield from _tree_contours(h)


#: Rings in one union above which it runs on a thread with a deep stack:
#: Clipper2 frees its result one call per level of nesting, and a design can
#: nest as many levels as it has rings.
_DEEP_RINGS = 1000


def clipper_union_all(geoms: Iterable[BaseGeometry],
                      grid_size: float | None = None) -> BaseGeometry:
    """Fuse copper with Clipper2; signature-compatible with ``shapely.union_all``.

    Raises if ``pyclipr`` is unavailable (callers fall back to shapely)."""
    if pyclipr is None:
        raise RuntimeError("pyclipr is not installed")
    rings: list[np.ndarray] = []
    for g in geoms:
        if g is None or g.is_empty:
            continue
        rings.extend(_rings_of(g))
    if not rings:
        return shapely.geometry.Polygon()
    if len(rings) > _DEEP_RINGS:
        return with_deep_stack(_union_rings, rings, grid_size)
    return _union_rings(rings, grid_size)


def _union_rings(rings: list[np.ndarray], grid_size: float | None) -> BaseGeometry:
    assert pyclipr is not None
    pc = pyclipr.Clipper()
    pc.scaleFactor = _scale_for(grid_size)
    pc.addPaths(rings, pyclipr.Subject, False)
    tree = pc.executeTree(pyclipr.Union, pyclipr.FillRule.NonZero)
    polys: list = []
    for outer, holes in _tree_contours(tree):
        poly = shapely.geometry.Polygon(outer, holes)
        if not poly.is_empty and poly.area > 0.0:
            polys.append(poly)
    if not polys:
        return shapely.geometry.Polygon()
    if len(polys) == 1:
        return polys[0]
    return shapely.geometry.MultiPolygon(polys)


# ---------------------------------------------------------------------------
# Batched Shapely <-> Clipper2 conversion
# ---------------------------------------------------------------------------

def _batch_winding(xy, lengths, ends) -> np.ndarray:
    """Batched shoelace signs. A zero asks for the original dot products."""
    if len(lengths) < 64 or xy.dtype != np.float64 or np.any(lengths < 2):
        return np.zeros(len(lengths))
    span = max(abs(xy.min()), abs(xy.max()))
    if not 1e-100 < span < 1e100:  # nonfinite or extreme coordinates
        return np.zeros(len(lengths))
    x, y = xy.T
    cross = np.empty(len(xy))
    cross[:-1] = x[:-1] * y[1:] - y[:-1] * x[1:]
    cross[ends - 1] = 0.0  # no edge between adjacent closed rings
    areas = np.add.reduceat(cross, ends - lengths)
    # Each product is at most span². Both reductions accumulate at most
    # n products through at most n rounding steps. Allow ample room for
    # both errors and keep the scalar decision on cancelling thin slivers.
    margin = 32 * np.finfo(float).eps * span ** 2 * lengths.astype(float) ** 2
    areas[~(np.abs(areas) > margin)] = 0.0
    return areas


def _packed_paths(items: list) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """XY coordinates, signed ring ends and bucket ends. Negative means reverse.

    Most pieces are plain single polygons: tracks, pads and via discs. Use
    their coordinates directly where possible, avoiding a GEOS copy of each
    polygon and then another copy of each ring. Keep the scalar signed area
    test whenever cancellation might affect orientation.
    """
    geoms = np.asarray([g for _, pieces in items for g in pieces], dtype=object)
    ends = np.cumsum([len(pieces) for _, pieces in items])
    if (np.all(shapely.get_type_id(geoms) == shapely.GeometryType.POLYGON)
            and not np.any(shapely.get_num_interior_rings(geoms))
            and not np.any(shapely.is_empty(geoms))):
        rings = geoms
        holes = np.zeros(len(rings), dtype=bool)
    else:
        parts, owner = shapely.get_parts(geoms, return_index=True)
        rings, part = shapely.get_rings(parts, return_index=True)
        # The first ring of each polygon is its exterior. Empty and
        # non-polygonal inputs contribute no rings.
        holes = np.zeros(len(part), dtype=bool)
        holes[1:] = part[1:] == part[:-1]
        ends = np.searchsorted(owner[part], ends)

    xy = shapely.get_coordinates(rings)
    lengths = shapely.get_num_coordinates(rings)
    ring_ends = np.cumsum(lengths)
    winding = _batch_winding(xy, lengths, ring_ends)
    for idx in np.flatnonzero(winding == 0):
        end = ring_ends[idx]
        winding[idx] = _signed_area(xy[end - lengths[idx]:end])
    reverse = np.where(holes, winding > 0, winding < 0)
    ring_ends[reverse] *= -1
    return xy, ring_ends.astype(np.intp, copy=False), ends.astype(np.intp, copy=False)


def _batch_paths(items: list) -> tuple[list[np.ndarray], list[int]]:
    """Oriented ring views and bucket ends for the pyclipr API."""
    xy, turns, ends = _packed_paths(items)
    paths = []
    start = 0
    for turn in turns.tolist():
        ring = xy[start:abs(turn)]
        paths.append(ring[::-1] if turn < 0 else ring)
        start = abs(turn)
    return paths, ends.tolist()


def _clipper_batch(items: list, grid_size: float | None) -> np.ndarray:
    """Fuse each (layer, net) independently, rebuilding the GEOS objects in bulk."""
    if pyclipr is None:
        raise RuntimeError("pyclipr is not installed")
    # Through-hole pads and vias contribute the same objects to several
    # layers. An ordered tuple of identities detects truly identical inputs
    # within this batch. The items keep each piece alive throughout. Expand
    # the contours before making GEOS objects so each bucket owns its result.
    unique = []
    by_pieces = {}
    source = []
    for item in items:
        token = tuple(map(id, item[1]))
        index = by_pieces.setdefault(token, len(unique))
        if index == len(unique):
            unique.append(item)
        source.append(index)
    scale = _scale_for(grid_size)
    if _native_fuse is not None:
        raw = _native_fuse(*_packed_paths(unique), np.asarray(source, dtype=np.intp), scale)
        if raw is not NotImplemented:
            return _polygons(len(items), raw)

    paths, ends = _batch_paths(unique)
    contours = []
    start = 0
    for end in ends:
        if end == start:
            contours.append([])
            continue
        pc = pyclipr.Clipper()
        pc.scaleFactor = scale
        pc.addPaths(paths[start:end], pyclipr.Subject, False)
        start = end
        tree = pc.executeTree(pyclipr.Union, pyclipr.FillRule.NonZero)
        contours.append(list(_tree_contours(tree)))

    rings: list[np.ndarray] = []
    offsets = [0]
    owners = []
    for i, index in enumerate(source):
        for outer, holes in contours[index]:
            rings.append(outer)
            rings.extend(holes)
            offsets.append(len(rings))
            owners.append(i)

    if not rings:
        return _polygons(len(items), None)
    coords = np.ascontiguousarray(np.concatenate(rings))
    ring_offsets = np.cumsum([0] + [len(r) for r in rings])
    return _polygons(len(items), (coords, ring_offsets, offsets, owners))


def _polygons(count: int, raw) -> np.ndarray:
    """Rebuild in traversal order. Shapely closes the input rings."""
    out = np.empty(count, dtype=object)
    out.fill(shapely.geometry.Polygon())
    if raw is None:
        return out
    coords, ring_offsets, offsets, owners = raw
    polys = shapely.from_ragged_array(
        shapely.GeometryType.POLYGON, coords, (ring_offsets, np.asarray(offsets)))
    keep = shapely.area(polys) > 0.0
    polys = polys[keep]
    bucket = np.asarray(owners)[keep]
    # Preserve the scalar convention: an empty Polygon, one Polygon, or a
    # MultiPolygon, always in Clipper traversal order.
    counts = np.bincount(bucket, minlength=count)
    single = counts[bucket] == 1
    out[bucket[single]] = polys[single]
    multi = np.flatnonzero(counts > 1)
    if len(multi):
        ids = np.repeat(np.arange(len(multi)), counts[multi])
        out[multi] = shapely.multipolygons(polys[~single], indices=ids)
    return out


def fuse_buckets(items: list, grid_size: float | None) -> list:
    """Ordered (key, shape) pairs for a list of (key, pieces) buckets.

    Keep the scalar path for tiny batches, verification or a missing Clipper
    backend. Bound the transient arrays by splitting between buckets. A
    failed batch replays its buckets individually so that one bad polygon
    cannot change the backend used for any other net.
    """
    use_batch = (pyclipr is not None and backend() == "clipper"
                 and sum(len(pieces) for _, pieces in items) >= 128)
    if not use_batch:
        return [(key, fuse(raw, grid_size, key=key)) for key, raw in items]

    def process(chunk):
        try:
            deep = max(len(pieces) for _, pieces in chunk) > _DEEP_RINGS
            shapes = (with_deep_stack(_clipper_batch, chunk, grid_size) if deep
                      else _clipper_batch(chunk, grid_size))
        except Exception as exc:
            log.warning("Bulk Clipper conversion failed (%s). "
                        "Retrying buckets individually.", exc)
            return [(key, fuse(raw, grid_size, key=key)) for key, raw in chunk]
        return [(key, shape) for (key, _), shape in zip(chunk, shapes)]

    chunks = []
    first = size = 0
    for i, (_, pieces) in enumerate(items):
        size += len(pieces)
        if size < 4096 and i + 1 < len(items):
            continue
        chunks.append(items[first:i + 1])
        first = i + 1
        size = 0

    # Only the native loop releases the GIL for the complete union. Never
    # divide a single (layer, net) or change the order of returned objects.
    if _native_fuse is not None and len(chunks) > 1:
        from pdnsolver.solver import _available_memory

        workers = min(4, len(chunks), (os.cpu_count() or 1) // 2)
        if workers > 1 and _available_memory() >= 4 << 30:
            try:
                with ThreadPoolExecutor(workers, thread_name_prefix="fypa-fuse") as pool:
                    return [pair for batch in pool.map(process, chunks) for pair in batch]
            except RuntimeError as exc:
                log.warning("Parallel Clipper unavailable (%s). Retrying serially.", exc)
    return [pair for chunk in chunks for pair in process(chunk)]


# ---------------------------------------------------------------------------
# Backend-aware entry point used by _parallel_union_buckets
# ---------------------------------------------------------------------------

def fuse(pieces, grid_size: float | None, key=None) -> BaseGeometry:
    """Fuse one (layer, net) bucket with the selected backend.

    Always safe: defaults to shapely, and the Clipper2 path falls back to
    shapely on any error (and, in ``verify`` mode, on any area disagreement),
    so enabling it can never make a board fail to build or change its result
    without a logged warning.
    """
    mode = backend()
    if mode in ("clipper", "verify") and pyclipr is not None:
        # Materialise once: the fallback and verify branches iterate `pieces` a
        # second time, which would silently union an empty sequence (→ empty
        # copper) if a generator were passed. Today's callers pass lists, so
        # this is cheap insurance against a latent bug.
        pieces = list(pieces)
        try:
            shape = clipper_union_all(pieces, grid_size=grid_size)
        except Exception as exc:  # pragma: no cover - defensive
            log.warning("Clipper2 fuse failed for %s (%s); using shapely.",
                        key, exc)
            return shapely.union_all(pieces, grid_size=grid_size)
        if mode == "verify":
            ref = shapely.union_all(pieces, grid_size=grid_size)
            if abs(shape.area - ref.area) > _VERIFY_TOL_MM2:
                log.warning(
                    "Clipper2/shapely area mismatch for %s: %.6f vs %.6f mm^2; "
                    "keeping shapely.", key, shape.area, ref.area)
                return ref
        return shape
    return shapely.union_all(pieces, grid_size=grid_size)

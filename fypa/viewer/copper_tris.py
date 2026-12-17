"""Polygon → GL triangle soup for the copper overlays.

Pure functions with no Qt and no viewer state, so the same code runs in the
GUI process (lazy, per polygon) and in the background worker processes that
pre-triangulate a board's copper (:mod:`fypa.viewer.copper_triangulator`).
"""
from __future__ import annotations

import math
import os

import numpy as np

from fypa.viewer.overlays import _overlay_outline_tris, _OVERLAY_WIRE_HALF_MM

_EMPTY_XY = np.empty((0, 2), dtype=np.float32)
_SOLID_EPS_MM = 1e-4
# Above this size a single plane dominates even a multi-process queue.
_MANY_HOLES = 8192
_MAX_BATCH_COORDS = 300_000


def _worker_init() -> None:
    """Lower worker priority without importing Qt in the spawned process."""
    try:
        if os.name == "nt":
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = ctypes.c_void_p
            k32.SetPriorityClass.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
            k32.SetPriorityClass(k32.GetCurrentProcess(), 0x00004000)
        else:
            os.nice(5)
    except Exception:
        pass


def poly_to_triangle_input(poly) -> tuple[
    list[tuple[float, float]],
    list[tuple[int, int]],
    list[tuple[float, float]],
]:
    """Convert a shapely Polygon into Triangle-library input.

    Returns ``(vertices, segments, hole_markers)``. Each ring (the
    exterior + every interior) contributes its vertices once (the
    duplicated closing vertex is dropped) and a closed loop of
    segment indices. Hole markers are representative points inside
    each interior ring, which tells Triangle to leave the hole
    region un-meshed. Empty lists request the GEOS fallback when the
    boundaries cannot safely be submitted as separate closed loops.
    """
    from shapely.geometry import Polygon as _Polygon
    verts: list[tuple[float, float]] = []
    segs: list[tuple[int, int]] = []
    hole_markers: list[tuple[float, float]] = []

    # Rounding a pour to float32 can collapse short edges. Triangle's
    # native core cannot accept coincident vertices. Dropping a *distinct*
    # point can move an edge through a hole, so let GEOS handle short
    # edges, touching boundaries and collapsed rings without a partial PSLG.
    if poly.is_empty or (poly.interiors and not poly.boundary.is_simple):
        return [], [], []
    for index, ring in enumerate((poly.exterior, *poly.interiors)):
        coords = list(ring.coords)
        if len(coords) >= 2 and coords[0] == coords[-1]:
            coords.pop()
        start = len(verts)
        for x, y in coords:
            if not (math.isfinite(x) and math.isfinite(y)):
                return [], [], []
            if len(verts) > start and verts[-1] == (x, y):
                continue
            verts.append((x, y))
        if len(verts) - start >= 2 and verts[-1] == verts[start]:
            verts.pop()
        if len(verts) - start < 3:
            return [], [], []
        for a in range(start, len(verts)):
            b = a + 1 if a + 1 < len(verts) else start
            if (abs(verts[a][0] - verts[b][0]) <= _SOLID_EPS_MM
                    and abs(verts[a][1] - verts[b][1]) <= _SOLID_EPS_MM):
                return [], [], []
            segs.append((a, b))
        if index:
            try:
                hp = _Polygon(ring).representative_point()
                marker = float(hp.x), float(hp.y)
            except Exception:
                return [], [], []
            if not all(map(math.isfinite, marker)):
                return [], [], []
            hole_markers.append(marker)

    if len(set(verts)) != len(verts):
        return [], [], []
    return verts, segs, hole_markers


def triangulate_via_geos(poly) -> np.ndarray:
    """GEOS constrained-Delaunay fallback for the Triangle-library
    path in :func:`triangulate_simple_polygon`. Returns the same
    flat ``(N*3, 2)`` float32 GL_TRIANGLES soup, or an empty array
    if GEOS also can't triangulate the polygon."""
    try:
        import shapely
        tri_coll = shapely.constrained_delaunay_triangles(poly)
    except Exception:
        return np.empty((0, 2), dtype=np.float32)
    if tri_coll is None or tri_coll.is_empty:
        return np.empty((0, 2), dtype=np.float32)
    tris = list(getattr(tri_coll, "geoms", [tri_coll]))
    coords: list[tuple[float, float]] = []
    for t in tris:
        if t.is_empty:
            continue
        ring = list(t.exterior.coords)
        if len(ring) < 4:
            continue
        coords.append(ring[0])
        coords.append(ring[1])
        coords.append(ring[2])
    if not coords:
        return np.empty((0, 2), dtype=np.float32)
    return np.asarray(coords, dtype=np.float32)


def triangulate_simple_polygon(poly) -> np.ndarray:
    """Constrained-Delaunay triangulate one OGC-valid shapely Polygon
    into a flat ``(N*3, 2)`` float32 GL_TRIANGLES vertex soup.

    Returns an empty array only when both backends decline the
    polygon. The caller must hand in geometry that is already valid -
    see :func:`triangulate_rings` for the validity repair.

    Primary backend is Shewchuk's Triangle (the ``triangle`` PyPI
    package); on dense Gerber-derived pour rings it occasionally
    declines the PSLG silently (returns no triangles) - the polygon
    would then vanish from the all-copper overlay while remaining
    pickable, since the picker tests Shapely containment. The GEOS
    ``constrained_delaunay_triangles`` fallback is the same
    backend the Gerber stub-solution pre-triangulation uses
    successfully, so it picks up the cases Triangle drops.
    """
    verts, segs, hole_markers = poly_to_triangle_input(poly)
    if not verts or not segs:
        return triangulate_via_geos(poly)
    return _triangulate_prepared(poly, verts, segs, hole_markers)


def _triangulate_prepared(poly, verts, segs, hole_markers) -> np.ndarray:
    try:
        import triangle as _triangle
        tri_input: dict = {"vertices": verts, "segments": segs}
        if len(hole_markers):
            tri_input["holes"] = hole_markers
        # ``p`` = constrained planar straight-line graph triangulation;
        # ``Q`` silences Triangle's stdout. No ``q`` / ``a`` quality
        # switches - we just want a geometrically faithful fill, not
        # a FEM-quality mesh.
        out = _triangle.triangulate(tri_input, "pQ")
    except Exception:
        out = None

    out_verts = out.get("vertices") if out else None
    out_tris = out.get("triangles") if out else None
    if out_verts is None or out_tris is None or len(out_tris) == 0:
        return triangulate_via_geos(poly)
    v_arr = np.asarray(out_verts, dtype=np.float32)
    t_arr = np.asarray(out_tris, dtype=np.int32)
    # Expand the index list into a flat (N*3, 2) GL_TRIANGLES vertex
    # soup - matches the buffer layout the GL stub/overlay batch wants.
    return v_arr[t_arr.ravel()].astype(np.float32, copy=False)


def triangulate_rings(exterior, holes) -> np.ndarray:
    """Solid-fill triangles for one polygon given as rings.

    ``exterior`` and each of ``holes`` is an ``(N, 2)`` array or a nested
    list. Returns an ``(N*3, 2)`` float32 array; consecutive triples form
    one GL_TRIANGLES triangle. Empty when the polygon can't be built.

    Shewchuk's Triangle (via the ``triangle`` PyPI package) does a
    constrained Delaunay of the exterior + interior rings with one hole
    marker per interior - fills non-convex shapes (including those with
    holes) exactly.
    """
    from shapely.geometry import Polygon as _Polygon
    from fypa._pour_repair import is_valid
    if exterior is None or (hasattr(exterior, "size") and exterior.size == 0) \
            or (not hasattr(exterior, "size") and not exterior):
        exterior = []
    holes = holes or []
    try:
        poly = _Polygon(exterior, holes=holes) if len(exterior) >= 3 else None
    except Exception:
        poly = None
    if poly is None or poly.is_empty:
        return np.empty((0, 2), dtype=np.float32)

    # Shewchuk's Triangle (the C core behind the ``triangle`` package)
    # aborts the whole process - uncatchably, with no Python traceback
    # - on a degenerate PSLG: self-touching rings, zero-length edges or
    # duplicate vertices. ``all_copper`` rings are stored as float32,
    # which on a dense real-board copper pour routinely rounds
    # near-coincident vertices onto each other. Repair the polygon to
    # strict OGC validity before meshing it. This is exactly why
    # solid-fill "show all copper" crashed where wire-mesh - a
    # pure-numpy path that never touches Triangle - did not.
    needs_repair = not is_valid(poly)
    if needs_repair:
        from shapely import get_coordinates
        if not np.isfinite(get_coordinates(poly)).all():
            return _EMPTY_XY
        try:
            repaired = poly.buffer(0)
        except Exception:
            repaired = None
        if repaired is not None and not repaired.is_empty:
            poly = repaired
    # Even on technically-valid polygons, shapely's ``unary_union`` of
    # many disk-capped Line buffers (one per Gerber track segment)
    # can leave tiny near-collinear vertex clusters along the trace
    # boundary: two segments running parallel at sub-precision float32
    # noise. Triangle interprets those as self-touching PSLG segments
    # and silently drops the triangles around them, producing small
    # V-shaped cuts in the solid fill of long traces. Simplify with a
    # tolerance just above the float32-coordinate noise floor (~1e-5
    # mm at typical board coordinates) and well below any real copper
    # feature size (typical PCB precision is 25 µm = 2.5e-2 mm).
    # 1e-4 mm = 100 nm welds the noise out without visibly shifting
    # any real curve or corner.
    try:
        simplified = poly.simplify(_SOLID_EPS_MM, preserve_topology=True)
    except Exception:
        simplified = None
    if (simplified is not None
            and not simplified.is_empty
            and is_valid(simplified)):
        poly = simplified
    elif needs_repair and not is_valid(poly):
        # A collinear or retraced ring can yield an empty buffer(0).
        # Never pass an unrepaired boundary to Triangle's native core.
        return np.empty((0, 2), dtype=np.float32)

    # buffer(0) can split an invalid polygon into several pieces; mesh
    # each component polygon on its own PSLG and concatenate (a single
    # shared PSLG would let Triangle fill the gaps between them).
    if poly.geom_type == "Polygon":
        parts = [poly]
    elif hasattr(poly, "geoms"):
        parts = [g for g in poly.geoms if g.geom_type == "Polygon"]
    else:
        parts = []
    chunks: list[np.ndarray] = []
    for part in parts:
        if part.is_empty:
            continue
        piece = triangulate_simple_polygon(part)
        if piece.size:
            chunks.append(piece)
    return (np.concatenate(chunks, axis=0) if chunks
            else np.empty((0, 2), dtype=np.float32))


def wire_rings(exterior, holes) -> np.ndarray:
    """Mitered wire-mesh outline triangles for one polygon given as rings
    (its exterior plus any holes), as an ``(N*3, 2)`` float32 array."""
    chunks: list[np.ndarray] = []
    if exterior is not None and len(exterior) >= 2:
        chunks.append(_overlay_outline_tris(
            exterior, _OVERLAY_WIRE_HALF_MM, closed=True))
    for hole in holes or []:
        if hole is not None and len(hole) >= 2:
            chunks.append(_overlay_outline_tris(
                hole, _OVERLAY_WIRE_HALF_MM, closed=True))
    return (np.concatenate(chunks, axis=0) if chunks
            else np.empty((0, 2), dtype=np.float32))


def merged_triangles(rings: list) -> np.ndarray:
    """Union a layer's polygons and triangulate the result, so a transparent
    solid fill blends each pixel exactly once.

    ``rings`` is a list of ``(exterior, holes)``. The source data sometimes
    carries overlapping polygons for the same layer (a GND plane plus smaller
    copper objects nominally sitting in its clearances, plus pad /
    via-clearance fills) - each overlap adds another blend pass at the
    layer's transparency alpha, cumulatively pushing the area to opacity.
    Merging into one non-overlapping triangulation bypasses that. Returns an
    empty array when nothing usable is left.
    """
    from shapely.geometry import Polygon as _Polygon
    from fypa._pour_repair import is_valid
    from shapely.ops import unary_union

    polys = []
    for ext, holes in rings:
        if ext is None:
            continue
        if hasattr(ext, "size"):
            if ext.size == 0:
                continue
        elif not ext:
            continue
        try:
            p = _Polygon(ext, holes=holes or [])
        except Exception:
            continue
        if p.is_empty:
            continue
        if not is_valid(p):
            try:
                from shapely.validation import make_valid
                p = make_valid(p)
            except Exception:
                continue
            if p.is_empty:
                continue
        polys.append(p)
    if not polys:
        return np.empty((0, 2), dtype=np.float32)
    try:
        merged = unary_union(polys)
    except Exception:
        merged = None
    if merged is None or merged.is_empty:
        return np.empty((0, 2), dtype=np.float32)

    # Strip the union down to its Polygon components - a
    # GeometryCollection may carry lower-dim leftovers we don't want
    # to triangulate.
    if merged.geom_type == "Polygon":
        components = [merged]
    elif merged.geom_type == "MultiPolygon":
        components = list(merged.geoms)
    else:
        components = [g for g in getattr(merged, "geoms", [])
                      if g.geom_type == "Polygon"]
    chunks: list[np.ndarray] = []
    for poly in components:
        if poly.is_empty:
            continue
        tris = triangulate_simple_polygon(poly)
        if tris.size > 0:
            chunks.append(tris)
    return (np.ascontiguousarray(np.concatenate(chunks, axis=0),
                                 dtype=np.float32)
            if chunks else np.empty((0, 2), dtype=np.float32))


# Copper-overlay fill styles and the polygon-dict key each one's triangles
# are cached under.
SOLID = "solid"
WIRE = "wire"
CACHE_KEY = {SOLID: "_tris_cache", WIRE: "_wire_cache"}
_BUILDERS = {SOLID: triangulate_rings, WIRE: wire_rings}


def build_polygon(kind: str, exterior, holes) -> np.ndarray:
    """Triangles for one polygon in the given fill style."""
    return _BUILDERS[kind](exterior, holes)


def _separate_rings(xy, offsets):
    """Return true only when each ring has clear space to simplify alone.

    Check whole segments, including the closing edge. Short blocks keep the
    boxes local, even when a plane surrounds thousands of holes. Expand the
    boxes on both sides, then test the candidate pairs with GEOS.
    """
    import shapely

    # For each ring, cover all its segments in blocks sharing one
    # endpoint. Pad a partial last block with the actual closing point.
    block = 8
    pieces = (np.diff(offsets) - 2) // block + 1
    owner = np.repeat(np.arange(len(pieces)), pieces)
    start = offsets[owner] + block * (
        np.arange(len(owner)) - (np.cumsum(pieces) - pieces)[owner])
    at = np.minimum(start[:, None] + np.arange(block + 1), offsets[owner + 1, None] - 1)
    lines = shapely.linestrings(xy[at])
    # Leave room for both boundaries to move at the simplification
    # tolerance. Nearby rings must be simplified together.
    gap = 10 * _SOLID_EPS_MM
    boxes = shapely.box(*(shapely.bounds(lines) + [-gap, -gap, gap, gap]).T)
    tree = shapely.STRtree(boxes)
    # A tangled input can have quadratically many candidate pairs.
    for i in range(0, len(boxes), 64):
        a, b = tree.query(boxes[i:i + 64])
        if len(a) > 8192:
            return False
        a += i
        mask = owner[a] < owner[b]
        if shapely.dwithin(lines[a[mask]], lines[b[mask]], gap).any():
            return False
    return True


def _prepare_solids(rings: list) -> dict[int, tuple]:
    """Batch the GEOS work on ordinary all-copper arrays.

    Only return polygons with unchanged Triangle input after every guard
    in poly_to_triangle_input. The usual scalar path handles all others,
    including invalid copper that needs buffer(0) and any split pieces.
    """
    import shapely
    from fypa._pour_repair import is_valid

    if not rings or any(not isinstance(h, list | tuple) for _, h in rings):
        return {}
    arrays = [ring for ext, holes in rings for ring in (ext, *holes)]
    if any(type(r) is not np.ndarray or r.dtype not in (np.float32, np.float64)
           or r.ndim != 2 or r.shape[1] != 2 or len(r) < 4 for r in arrays):
        return {}
    ring_at = np.cumsum([0, *(len(a) for a in arrays)])
    if ring_at[-1] > _MAX_BATCH_COORDS:
        return {}
    xy = np.concatenate(arrays, dtype=np.float64)
    if (not np.isfinite(xy).all()
            or not np.array_equal(xy[ring_at[:-1]], xy[ring_at[1:] - 1])):
        return {}
    poly_at = np.cumsum([0, *(1 + len(h) for _, h in rings)])
    polys = shapely.from_ragged_array(
        shapely.GeometryType.POLYGON, xy, (ring_at, poly_at))
    source = np.flatnonzero(is_valid(polys) & ~shapely.is_empty(polys))
    if not len(source):
        return {}
    if len(rings) == 1 and len(arrays) > _MANY_HOLES and _separate_rings(xy, ring_at):
        # A clearance plane can have tens of thousands of holes. For
        # isolated rings GEOS can do the same topology-preserving work
        # independently. Recheck the entire polygon before using it.
        loops = shapely.simplify(shapely.get_rings(polys), _SOLID_EPS_MM,
                                 preserve_topology=True)
        plane = shapely.polygons(loops[0], holes=loops[1:])
        if shapely.get_num_interior_rings(plane) != len(arrays) - 1:
            return {}
        simplified = np.array([plane])
    else:
        simplified = shapely.simplify(polys[source], _SOLID_EPS_MM, preserve_topology=True)
    keep = (is_valid(simplified) & ~shapely.is_empty(simplified)
            & (shapely.get_type_id(simplified) == shapely.GeometryType.POLYGON))
    # OGC validity allows point contact with the interior of an edge,
    # including a hole meeting its shell. Triangle needs disjoint loops.
    holes = keep & (shapely.get_num_interior_rings(simplified) > 0)
    if holes.any():
        keep[holes] &= shapely.is_simple(shapely.boundary(simplified[holes]))
    if not keep.any():
        return {}
    return _triangle_arrays(source[keep], simplified[keep])


def _triangle_arrays(source, polys) -> dict[int, tuple]:
    """Make the same closed loops and hole markers, in polygon and ring order."""
    import shapely

    rings, owner = shapely.get_rings(polys, return_index=True)
    xy = shapely.get_coordinates(rings)
    lengths = shapely.get_num_points(rings)
    ends = np.cumsum(lengths)
    if (np.any(lengths < 4) or not np.isfinite(xy).all()
            or not np.array_equal(xy[ends - lengths], xy[ends - 1])):
        return {}

    # Drop exactly one closing point per ring. Every remaining point has
    # one successor, which wraps back to the start within its own ring.
    keep = np.ones(len(xy), dtype=bool)
    keep[ends - 1] = False
    vertices = xy[keep]
    sizes = lengths - 1
    stops = np.cumsum(sizes)
    starts = stops - sizes
    edges = np.empty((len(vertices), 2), dtype=np.int32)
    edges[:, 0] = np.arange(len(vertices))
    edges[:, 1] = edges[:, 0] + 1
    edges[stops - 1, 1] = starts

    # Reject whole polygons with any short edge (including the wrap) or
    # repeated coordinate, even across rings. Distinct vertices in cycles
    # of at least three points also guarantee distinct undirected edges.
    ids = np.repeat(owner, sizes)
    reject = np.zeros(len(polys), dtype=bool)
    short = (np.abs(vertices - vertices[edges[:, 1]]) <= _SOLID_EPS_MM).all(axis=1)
    reject[ids[short]] = True
    order = np.lexsort((vertices[:, 1], vertices[:, 0], ids))
    a, b = order[:-1], order[1:]
    same = (ids[a] == ids[b]) & (vertices[a] == vertices[b]).all(axis=1)
    reject[ids[a[same]]] = True

    exterior = np.r_[True, owner[1:] != owner[:-1]]
    ring_at = np.r_[np.flatnonzero(exterior), len(rings)]
    vertex_at = np.r_[starts, len(vertices)][ring_at]
    edges -= vertex_at[ids, None]
    # Every ring except the first of each polygon contributes one hole.
    hole_at = ring_at - np.arange(len(polys) + 1)
    markers = shapely.get_coordinates(
        shapely.point_on_surface(shapely.polygons(rings[~exterior])))
    if len(markers) != hole_at[-1] or not np.isfinite(markers).all():
        return {}

    prepared = {}
    for i in np.flatnonzero(~reject):
        lo, hi = vertex_at[i:i + 2]
        prepared[int(source[i])] = (polys[i], vertices[lo:hi], edges[lo:hi],
                                    markers[hole_at[i]:hole_at[i + 1]])
    return prepared


def build_pour(exterior: np.ndarray, points: np.ndarray, offsets: np.ndarray):
    """Unpack a single pour whose many holes travelled as two arrays."""
    holes = [points[i:j] for i, j in zip(offsets, offsets[1:])]
    return build_chunk(SOLID, [(exterior, holes)])


def build_chunk(kind: str, rings: list) -> tuple[np.ndarray, np.ndarray]:
    """Worker-process entry point: triangulate a run of polygons.

    ``rings`` is a list of ``(exterior, holes)``. Returns the polygons'
    triangles concatenated into one ``(N, 2)`` float32 array, plus each
    polygon's vertex count, so the result crosses the process boundary as
    two arrays rather than one small array per polygon.
    """
    build = _BUILDERS[kind]
    prepared = {}
    if kind == SOLID and rings:
        try:
            prepared = _prepare_solids(rings)
        except Exception:
            # Keep the scalar per-polygon failure handling on a GEOS error.
            pass
    parts: list[np.ndarray] = []
    counts = np.zeros(len(rings), dtype=np.int64)
    for i, (exterior, holes) in enumerate(rings):
        try:
            if i in prepared:
                arr = _triangulate_prepared(*prepared[i])
            else:
                arr = build(exterior, holes)
        except Exception:
            arr = _EMPTY_XY
        counts[i] = arr.shape[0]
        if arr.shape[0]:
            parts.append(arr)
    xy = np.concatenate(parts, axis=0) if parts else _EMPTY_XY
    return np.ascontiguousarray(xy, dtype=np.float32), counts

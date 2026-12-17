"""Conservative GEOS linework repair for pours with many clearance holes."""
from __future__ import annotations

import numpy as np
import shapely
from shapely.decorators import multithreading_enabled


@multithreading_enabled
def is_valid(geometry):
    """Run Shapely's validity predicate without muting unrelated warnings.

    Shapely 2.1.2 wraps this ufunc in catch_warnings + ignore-all. In
    Python 3.12 that changes global filters and overlapping workers can
    leave the ignore rule installed. Retain its object-array protection.
    """
    return shapely.lib.is_valid(geometry)


def _linework_rings(rings, ccw):
    """Match the repaired polygon's CCW holes and first edge.

    GEOS can drop repeated coordinates while noding. Leave these to it.
    The starting vertex and direction are checked against the unreduced
    rings on either side of every gap before using this projection.
    """
    xy, owner = shapely.get_coordinates(rings, return_index=True)
    if np.any(np.all(xy[1:] == xy[:-1], axis=1) & (owner[1:] == owner[:-1])):
        return None
    lengths = shapely.get_num_coordinates(rings)
    starts = (np.cumsum(lengths) - lengths)[owner]
    step = np.where(ccw, 1, -1)
    index = (1 + np.arange(len(xy)) - starts) * step[owner]
    index = starts + index % (lengths[owner] - 1)
    return shapely.linearrings(xy[index], indices=owner)


def _repair(poly):
    """Return a checked single polygon or None to request the full repair."""
    if not np.isfinite(shapely.get_coordinates(poly)).all():
        return None
    rings = shapely.get_rings(poly)
    holes = shapely.polygons(rings[1:])
    clean = is_valid(holes)
    bad = len(clean) - int(clean.sum())
    shell_valid = is_valid(rings[0])
    # Bound the query below. Limit repair to either an invalid shell or
    # individually invalid holes. Interactions alone need the full path.
    if bad > 32 or (bad and not shell_valid) or (not bad and shell_valid):
        return None

    # Clean holes must neither cross nor touch each other, the outer
    # boundary or any damaged ring. A nested hole would be invalid in the
    # reconstructed polygon and is rejected by the final validity check.
    kept = rings[1:][clean]
    if not shapely.is_simple(shapely.multilinestrings(kept)):
        return None
    tree = shapely.STRtree(holes[clean])
    other = np.concatenate((rings[:1], rings[1:][~clean]))
    if tree.query(other, predicate="intersects").size:
        return None

    # Keep each damaged ring, the two ends of every run of clean holes and
    # a longest clean ring of each winding. This checks the starting
    # vertex convention in both directions on the current GEOS build.
    skip = np.zeros_like(clean)
    skip[1:-1] = clean[:-2] & clean[1:-1] & clean[2:]
    lengths = shapely.get_num_coordinates(rings[1:])
    ccw = shapely.is_ccw(rings[1:])
    for direction in (False, True):
        group = np.flatnonzero(clean & (ccw == direction))
        if len(group):
            skip[group[np.argmax(lengths[group])]] = False
    omitted = int(skip.sum())
    if omitted < max(1, len(clean) // 2):
        return None
    core = shapely.polygons(rings[0], holes=rings[1:][~skip])
    repaired = shapely.make_valid(core)
    if repaired.geom_type == "GeometryCollection":
        # The caller already drops non-areal fragments such as collapsed
        # line segments. Accept only an unambiguous single polygon.
        parts = shapely.get_parts(repaired)
        surface = parts[shapely.get_dimensions(parts) == 2]
        if len(surface) != 1:
            return None
        repaired = surface[0]
    if repaired.geom_type != "Polygon" or repaired.is_empty or not is_valid(repaired):
        return None
    if shell_valid and not shapely.equals_exact(
            repaired.exterior, rings[0], 0, normalize=True):
        return None
    shapely.prepare(repaired)
    if not np.all(shapely.contains_properly(repaired, holes[skip])):
        return None

    # Check exact ring order, orientation and starting vertex at each gap.
    projected = _linework_rings(kept, ccw[clean])
    if projected is None:
        return None
    original = np.empty(len(clean), dtype=object)
    original[clean] = projected
    fixed = shapely.get_rings(repaired)
    if not shell_valid and len(fixed) != len(rings) - omitted:
        return None
    by_bounds = {tuple(b): i for i, b in enumerate(shapely.bounds(fixed))}
    positions = {}
    previous = 0
    for i in np.flatnonzero(clean & ~skip):
        pos = by_bounds.get(original[i].bounds)
        if pos is None or pos <= previous or fixed[pos].wkb != original[i].wkb:
            return None
        positions[i] = previous = pos
    insert = np.zeros(len(fixed) + omitted, dtype=bool)
    shift = 0
    for first, end in np.flatnonzero(skip[1:] != skip[:-1]).reshape(-1, 2):
        if positions[first] + 1 != positions[end + 1]:
            return None
        start = positions[first] + 1 + shift
        insert[start:start + end - first] = True
        shift += end - first
    combined = np.empty(len(insert), dtype=object)
    combined[~insert] = fixed
    combined[insert] = original[skip]
    result = shapely.polygons(combined[0], holes=combined[1:])
    return result if is_valid(result) else None


def repair_pour(poly):
    """Repair an invalid pour for a caller that discards non-areal parts.

    Use the original input and full GEOS linework repair if any check
    fails. The reduced path can return only a single valid polygon.
    """
    try:
        if (shapely.get_num_interior_rings(poly) >= 1024
                and shapely.get_coordinate_dimension(poly) == 2
                and shapely.get_precision(poly) == 0 and shapely.get_srid(poly) == 0):
            result = _repair(poly)
            if result is not None:
                return result
    except Exception:
        # Malformed input still gets the normal repair and diagnostics.
        pass
    return shapely.make_valid(poly)

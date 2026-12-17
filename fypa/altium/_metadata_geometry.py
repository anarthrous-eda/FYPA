"""Reusable geometry for the viewer's all-copper and grey stub records.

The viewer can attach state to any metadata dictionary and can edit its
arrays. Each build returns new records with new writable storage. Only
immutable descriptions of their geometry survive across calls.
"""
from __future__ import annotations

import weakref
from types import MappingProxyType

import numpy as np
import shapely


# One bounded entry of each kind. Publish by replacing the whole immutable
# snapshot. Concurrent builds can replace each other's entries but do not
# change the snapshot a reader already holds.
_MAX_BYTES = 16 * 1024 * 1024
_last_layout: tuple[tuple, tuple[bytes, ...]] | None = None
_last_stubs = MappingProxyType({})


# GEOS creates independent polygons in get_parts and rings in get_rings.
# Drop those copies in batches instead of cloning an entire board at once.
_BATCH = 512


def _layout_batch(shapes, first):
    parts, part_layer = shapely.get_parts(shapes, return_index=True)
    holes = shapely.get_num_interior_rings(parts)
    lengths = shapely.get_num_coordinates(parts)
    if np.any(lengths < 4):
        return None

    # A hole-free polygon already gives us its only ring's length.
    with_holes = holes > 0
    counts = holes + 1
    if np.any(with_holes):
        rings = shapely.get_rings(parts[with_holes])
        lengths = np.repeat(lengths, counts)
        lengths[np.repeat(with_holes, counts)] = shapely.get_num_coordinates(rings)
        if np.any(lengths < 4):
            return None
    return lengths, counts, part_layer + first


def _copper_coordinates(shapes, total):
    """Fill the packed output directly, bounding the temporary float64 array."""
    if len(shapes) <= _BATCH or total < 131072:
        return shapely.get_coordinates(shapes).astype(np.float32)
    coords = np.empty((total, 2), dtype=np.float32)
    offset = 0
    for first in range(0, len(shapes), _BATCH):
        block = shapely.get_coordinates(shapes[first:first + _BATCH])
        end = offset + len(block)
        coords[offset:end] = block
        offset = end
    if offset != total:
        raise ValueError("Copper ring count disagrees with the coordinate count.")
    return coords


def _ring_layout(shapes, remember):
    """Return ring end offsets, polygon indices and layer indices, in order.

    A warm solve can use the same Shapely objects as the last one. Their
    geometry is immutable. Keep only weak references, and require a full
    identity match in the same order. Reordered or reloaded layers, an
    edited polygon or a dead reference force a rebuild.
    """
    global _last_layout
    cached = _last_layout
    if remember and cached is not None:
        refs, buffers = cached
        if len(shapes) == len(refs) and all(
                g is not None and r() is g for r, g in zip(refs, shapes)):
            return tuple(np.frombuffer(b, dtype=np.int64).tolist() for b in buffers)

    types = shapely.get_type_id(shapes)
    if not np.all((types == shapely.GeometryType.POLYGON)
                  | (types == shapely.GeometryType.MULTIPOLYGON)):
        return None
    if not len(shapes):
        return None
    groups = []
    for first in range(0, len(shapes), _BATCH):
        batch = _layout_batch(shapes[first:first + _BATCH], first)
        if batch is None:
            return None
        groups.append(batch)
    if len(groups) == 1:
        lengths, counts, part_layer = groups[0]
    else:
        lengths, counts, part_layer = map(np.concatenate, zip(*groups))
    layout = (np.cumsum(lengths), np.repeat(np.arange(len(counts)), counts),
              np.repeat(part_layer, counts))
    # Avoid retaining tiny plans and bound the offset arrays plus an
    # allowance per weak reference. Never pin a previous design's shapes.
    if (remember and len(shapes) >= 128
            and len(lengths) * 24 + len(shapes) * 96 <= _MAX_BYTES):
        buffers = tuple(a.astype(np.int64, copy=False).tobytes() for a in layout)
        _last_layout = tuple(map(weakref.ref, shapes)), buffers
    return tuple(a.tolist() for a in layout)


def copper_rings(shapes, *, remember: bool):
    """Fresh float32 coordinates and the boundaries needed to unpack them."""
    layout = _ring_layout(shapes, remember)
    if layout is not None:
        ends = layout[0]
        return _copper_coordinates(shapes, ends[-1] if ends else 0), *layout

    # Degenerate polygons and geometry collections can contain empty
    # parts, points and lines. Only extract coordinates of polygon rings.
    parts, part_layer = shapely.get_parts(shapes, return_index=True)
    rings, ring_part = shapely.get_rings(parts, return_index=True)
    coords = shapely.get_coordinates(rings).astype(np.float32)
    ends = np.cumsum(shapely.get_num_coordinates(rings)).tolist()
    return coords, ends, ring_part.tolist(), part_layer[ring_part].tolist()


def _fresh_xy(data: bytes) -> np.ndarray:
    return np.frombuffer(data, dtype=np.float32).reshape(-1, 2).copy()


def stub_records(grouped, net_name, build_one) -> list[dict]:
    """Reuse the triangulation of an identical polygon on any layer.

    Full WKB keys include holes, point order and double precision positions.
    Each solve supplies the current layer, name, membership and record order.
    A name change or a newly powered piece cannot leave a stale grey overlay.
    """
    global _last_stubs
    rows = []
    for (lid, ni), pieces in grouped.items():
        name = net_name(ni)
        rows.extend((int(lid), name, p) for p in pieces)
    # Bound the key generation itself as well as the retained bytes.
    keys = None
    if 32 <= len(rows) <= 16_384:
        pieces = [p for _, _, p in rows]
        try:
            if shapely.get_num_coordinates(pieces).sum() <= _MAX_BYTES // 16:
                keys = shapely.to_wkb(pieces)
        except (TypeError, ValueError, shapely.errors.GEOSException):
            # Let the scalar builder handle malformed inputs individually.
            pass
    if keys is None:
        return [r for lid, name, p in rows if (r := build_one(p, lid, name)) is not None]

    previous = _last_stubs
    current = {}
    size = 0
    out = []
    for (lid, name, piece), key in zip(rows, keys):
        packed = current.get(key) or previous.get(key)
        if packed is None:
            record = build_one(piece, lid, name)
            if record is None:
                continue
            # Failed triangulations keep the existing fallback and retry
            # on the next build. Only store fully triangulated pieces.
            if "triangles_xy" in record and size < _MAX_BYTES:
                packed = (record["exterior"].tobytes(),
                          tuple(h.tobytes() for h in record["holes"]),
                          record["triangles_xy"].tobytes())
        else:
            ext, holes, tri = packed
            record = {"layer_id": lid, "net": name, "exterior": _fresh_xy(ext),
                      "holes": [_fresh_xy(h) for h in holes],
                      "triangles_xy": _fresh_xy(tri)}
        if packed is not None and key not in current and size < _MAX_BYTES:
            ext, holes, tri = packed
            size += (len(key) + len(ext) + len(tri) + sum(map(len, holes))
                     + 256 + 48 * len(holes))
            if size <= _MAX_BYTES:
                current[key] = packed
        out.append(record)
    _last_stubs = MappingProxyType(current)
    return out


# A successful in-process solve owns one of these through its snapped
# copper snapshot. The estimate for these smaller inputs adds up to 32 MiB.
class ViewerGeometry:
    """Immutable geometry inputs for an unchanged, frozen extraction.

    A solve may add a whole entry. Replays get a shallow copy, so a failed
    or cancelled attempt cannot publish a partial change. Never keep a
    viewer record, mutable array or prepared shape here.
    """

    _PAD_BYTES = 4 << 20
    _HOLE_BYTES = 20 << 20
    _HOVER_BYTES = 8 << 20

    def __init__(self, project):
        self.project = project
        self.settings = _shape_settings()
        self.regular_pads = _regular_pads(project.pads)
        self.pads: tuple[bytes, tuple[int, ...]] | None = None
        self.holes: tuple = ()
        self.hover: tuple | None = None

    def matches(self, project):
        return self.project is project and self.settings == _shape_settings()

    def hole_blocks(self):
        # Recreate the per-build lookup used by primitive_holes. Even a
        # change to an array object's shape or dtype must stay local.
        try:
            return {key: (rings, np.frombuffer(data, np.float64).reshape(-1, 2))
                    for key, rings, data in self.holes}
        except MemoryError:
            return {}

    def remember_holes(self, blocks):
        if self.holes:
            return
        remaining = self._HOLE_BYTES
        frozen = []
        try:
            for key, (rings, xy) in blocks.items():
                size = xy.nbytes + 48 * len(key) + 256
                if size > remaining:
                    continue
                # Keep only the existing immutable bytes from primitive_holes.
                # Its source tuples pin the identities used by the lookup.
                data = xy
                while isinstance(data, np.ndarray):
                    data = data.base
                if (isinstance(data, bytes) and len(data) == xy.nbytes
                        and xy.dtype == np.float64 and xy.flags.c_contiguous):
                    frozen.append((key, rings, data))
                    remaining -= size
            self.holes = tuple(frozen)
        except MemoryError:
            return

    def remember_hover(self, key, layers, aliases):
        if not self.regular_pads:
            return
        try:
            shapes = np.fromiter((g.shape for g in layers), dtype=object)
            size = (24 * int(shapely.get_num_coordinates(shapes).sum())
                    + 256 * int(shapely.get_num_geometries(shapes).sum())
                    + 512 * len(layers) + 96 * sum(map(len, key)))
            if size <= self._HOVER_BYTES:
                self.hover = key, tuple(layers), tuple(aliases.items())
        except (MemoryError, shapely.errors.GEOSException):
            return


def _shape_settings():
    from fypa import _clipper_fuse, altium_geometry as geometry
    return (geometry._UNION_SNAP_GRID_MM, geometry.CIRCLE_RESOLUTION,
            geometry.ARC_CHORD_TOLERANCE_MM, _clipper_fuse.backend(),
            _clipper_fuse.clipper_available())


def _regular_pads(pads):
    # Keep potential custom-pad and fallback warnings on every build,
    # including when the pad belongs to a merged net.
    from fypa import altium_geometry as geometry
    regular = (geometry.PAD_SHAPE_CIRCLE, geometry.PAD_SHAPE_RECTANGLE,
               geometry.PAD_SHAPE_OCTAGONAL, geometry.PAD_SHAPE_ROUNDED_RECTANGLE)
    return all(p.shape in regular and not getattr(p, "custom_outlines", ())
               and all(v[1] in regular for v in getattr(p, "layer_variations", ()))
               for p in pads)


def pad_exteriors(pads, batch, memo):
    """Return only coordinates. Rebuild editable rows and labels each time."""
    if memo is not None and memo.pads is not None:
        data, ends = memo.pads
        return np.frombuffer(data, np.float64).reshape(-1, 2), ends
    exteriors = shapely.get_exterior_ring(batch(pads))
    points = shapely.get_coordinates(exteriors)
    ends = np.cumsum(shapely.get_num_coordinates(exteriors)).tolist()
    if (memo is not None and memo.regular_pads
            and points.nbytes + 48 * len(ends) <= memo._PAD_BYTES):
        try:
            memo.pads = points.tobytes(), tuple(ends)
        except MemoryError:
            pass
    return points, ends

"""One bounded, process-local snapshot of copper anchors and via contacts.

Each build still creates the electrical model from the current settings.
Only immutable polygons and the results of physical point queries can be
shared between builds. No returned list, network or node is cached.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
import weakref

import numpy as np
import shapely

from pdnsolver import solver

if TYPE_CHECKING:
    from fypa.altium.loader import _ViaContacts


_MAX_BYTES = 64 << 20
_MIN_FREE = 2 << 30


@dataclass(frozen=True, slots=True)
class _Geometry:
    key: tuple
    refs: tuple
    pieces: tuple
    contacts: _ViaContacts
    size: int


_last: _Geometry | None = None


def _expired(ref):
    """Release the private results when the source copper goes away."""
    global _last
    saved = _last
    if saved is not None and any(r is ref for r in saved.refs):
        _last = None


def lookup(layers, pins, sites):
    """Require the same immutable shapes and every ordered physical input."""
    global _last
    # Bound key allocation as well as the result. The allowance per site
    # includes its GEOS Point, 33-coordinate drill circle and Python objects.
    size = (512 * (len(layers) + len(pins)) + 2048 * len(sites)
            + 160 * sum(map(len, pins.values())) + 32 * sum(len(s.span) for s in sites))
    if (not layers or size > _MAX_BYTES or any(
            not isinstance(layer.shape, (shapely.Polygon, shapely.MultiPolygon)) for layer in layers)):
        _last = None
        return None, None
    # A low-memory hit can still reuse the old results once. A miss must
    # release them before any replacement polygons and contacts are built.
    saved = _last
    room = solver._available_memory() >= _MIN_FREE
    if not room:
        _last = None
        if saved is None:
            return None, None
    # Keep signed zeros and every bit of the point and drill coordinates.
    # Fill, kind, layer conductivity and thickness affect only the new
    # networks and layers. Neither those nor directive values are reused.
    xyz = np.asarray([(s.x_mm, s.y_mm, s.drill_diameter_mm) for s in sites],
                     dtype=np.float64)
    key = (size, tuple((g.layer_id, g.net_index) for g in layers),
           tuple((pair, tuple(points)) for pair, points in pins.items()),
           xyz.tobytes(), tuple((s.net_index, s.span) for s in sites))
    if (saved is not None and saved.size <= _MAX_BYTES and saved.key == key
            and all(layer.shape is not None and r() is layer.shape
                    for r, layer in zip(saved.refs, layers, strict=True))):
        return key, saved
    _last = None
    return (key if room else None), None


def remember(layers, key, pieces, contacts, pp_layers):
    """Publish a complete replacement only when it fits in the budget.

    Unmodified shapes are represented by None in pieces, so the cache does
    not pin the original board. Include the extra GEOS copies on mixed
    layers and allowance for polygon rings in the estimate.
    """
    global _last
    size = key[0] + sum(512 + 32 * len(pi) for pi, _ in contacts.piece_hits.values())
    if size > _MAX_BYTES:
        return
    # Use the existing decomposition instead of copying the polygons again
    # to count holes. No Layer object is kept in the snapshot.
    transformed = {id(shape) for shape, _ in pieces if shape is not None}
    n_parts = (sum(len(layer.geoms) for layer in pp_layers if id(layer.shape) in transformed)
               + sum(len(dropped) for _, dropped in pieces))
    if size + 512 * n_parts > _MAX_BYTES:
        return
    held = [p for layer in pp_layers if id(layer.shape) in transformed for p in layer.geoms]
    held.extend(p for _, dropped in pieces for p in dropped)
    if held:
        parts = np.asarray(held, dtype=object)
        size += (32 * shapely.count_coordinates(parts)
                 + 256 * int(shapely.get_num_interior_rings(parts).sum())
                 + 512 * len(parts))
    if size <= _MAX_BYTES and solver._available_memory() >= _MIN_FREE:
        refs = tuple(weakref.ref(g.shape, _expired) for g in layers)
        _last = _Geometry(key, refs, tuple(pieces), contacts, size)

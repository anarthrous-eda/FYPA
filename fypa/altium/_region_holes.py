"""Read a board for extraction only, skipping the reader's write-back work.

Regions6 and ShapeBasedRegions6 often hold exactly the same holes, repeated
again across layers. A large project can have millions of vertices here.
Altium's general reader builds separate mutable vertices plus write-back
signatures for every copy. FYPA only reads these records. Let the reader
handle the headers, properties and outlines as usual, but keep the packed
hole arrays until we know the board origin. Unrecognised layouts use the
unmodified reader.

The reader also does work that only matters for writing the file back,
which FYPA never does (:func:`read_pcbdoc`):

* a state signature of every record, so a writer can tell an edited record
  from an unchanged one;
* a second full parse of ShapeBasedRegions6 to prove it can be rewritten;
* a custody record of every component body, pairing the two body streams
  for a writer.

These are skipped while FYPA's read runs. The records, fields and geometry
are the reader's own, unchanged.
"""

from __future__ import annotations

import functools
import logging
import struct
import threading
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, cast

from fypa.altium._schematic_worker import check_cancelled

if TYPE_CHECKING:
    from fypa.altium.extract import Pt2D


_COUNT = struct.Struct("<I")
_HOLES = struct.Struct("<H")
_XY = struct.Struct("<dd")
_REGIONS = "Regions6/Data"
_SHAPES = "ShapeBasedRegions6/Data"


class PackedHoles(Sequence):
    """A read-only ring list. Materialise parser vertices only if requested."""

    def __init__(self, rings: list[bytes], shape: bool, cache: dict):
        self._rings = rings
        self._shape = shape
        self._cache = cache

    def __len__(self):
        return len(self._rings)

    def __getitem__(self, i):
        # Keep the ordinary interface for the parser's own later passes
        # (board outline, custom pads). FYPA uses points_mm directly.
        if isinstance(i, slice):
            return [self[j] for j in range(*i.indices(len(self)))]
        if self._shape:
            from altium_monkey.altium_record_pcb__shapebased_region import PcbSimpleVertex
            result = []
            for x, y in _XY.iter_unpack(self._rings[i]):
                v = PcbSimpleVertex()
                v.x, v.y = x, y
                result.append(v)
            return result
        from altium_monkey.altium_record_pcb__region import RegionVertex
        return [RegionVertex(x, y) for x, y in _XY.iter_unpack(self._rings[i])]

    def points_mm(self, ox: float, oy: float) -> tuple[tuple[Pt2D, ...], ...]:
        from fypa.altium.extract import MIL_TO_MM, REGION_RAW_PER_MIL, Pt2D
        result = []
        for raw in self._rings:
            # The key includes every input byte, including order and closure.
            # The cache belongs to one board load and drops with the reader.
            key = (ox, oy, raw)
            ring = self._cache.get(key)
            if ring is None:
                # Keep the multiply, divide and subtract in the same order
                # as region_raw_to_mm so even the last bit is unchanged.
                ring = tuple(Pt2D(x * MIL_TO_MM / REGION_RAW_PER_MIL - ox,
                                  y * MIL_TO_MM / REGION_RAW_PER_MIL - oy)
                             for x, y in _XY.iter_unpack(raw))
                self._cache[key] = ring
            result.append(ring)
        return tuple(result)


def _split_stream(raw: bytes, shape: bool):
    """Split out dense holes only if every record boundary is unambiguous.

    The binary layout is a type byte, four-byte payload length, 18-byte
    header (hole count at offset 14), length-prefixed properties, outline,
    then one count and that many XY doubles per hole. Validate each array
    against its record length *before* trusting any following offset.
    """
    records = {}
    parts = []
    start = pos = index = 0
    while pos < len(raw):
        if pos + 27 > len(raw) or raw[pos] != 0x0B:
            return None
        end = pos + 5 + _COUNT.unpack_from(raw, pos + 1)[0]
        n_holes = _HOLES.unpack_from(raw, pos + 19)[0]
        outline = pos + 27 + _COUNT.unpack_from(raw, pos + 23)[0]
        if outline + 4 > end or end > len(raw):
            return None
        if shape and raw[outline] == 0:
            # Some writers put an extra NUL after the properties. Parser
            # versions disagree on a zero low count byte after a NUL.
            if raw[outline - 1] == 0 or outline + 5 > end:
                return None
            outline += 1
        count = _COUNT.unpack_from(raw, outline)[0]
        # Extended outlines include a closing vertex in addition to count.
        first = outline + 4 + ((count + 1) * 37 if shape else count * 16)
        if first > end:
            return None
        # Leave small and component-owned regions (including pads) alone.
        pack = n_holes >= 8 and raw[pos + 12:pos + 14] == b"\xff\xff"
        rings = []
        cursor = first
        for _ in range(n_holes):
            if cursor + 4 > end:
                return None
            n = _COUNT.unpack_from(raw, cursor)[0]
            cursor += 4
            last = cursor + n * _XY.size
            if last > end:
                return None
            if pack:
                rings.append(raw[cursor:last])
            cursor = last
        if cursor != end:
            return None
        if pack:
            # Give the parser an ordinary zero-hole record, retaining the
            # properties and full original outline, including any arcs.
            prefix = (raw[pos:pos + 1] + _COUNT.pack(first - pos - 5)
                      + raw[pos + 5:pos + 19] + b"\0\0" + raw[pos + 21:first])
            parts.extend((raw[start:pos], prefix))
            records[index] = (prefix, raw[pos:end], rings)
            start = end
        pos = end
        index += 1
    if not records:
        return None
    parts.append(raw[start:])
    return b"".join(parts), index, records


class _RetryOriginal(Exception):
    """The parser did not accept the complete, ordered set of records."""


# --- Write-back state skipped during a read ----------------------------------
# A record's state signature is computed at parse time and compared again
# only when the document is written. While a read-only parse runs on this
# thread the signature methods return None instead. Other threads, and this
# one outside the parse, get the reader's own methods unchanged.
_reading = threading.local()
# (module, class, method) of each signature computed for every record.
_SIGNATURES = (
    ("altium_record_pcb__arc", "AltiumPcbArc", "_state_signature"),
    ("altium_record_pcb__component_body", "AltiumPcbComponentBody", "_state_signature"),
    ("altium_record_pcb__component_body", "AltiumPcbComponentBody",
     "_properties_field_signature"),
    ("altium_record_pcb__fill", "AltiumPcbFill", "_state_signature"),
    ("altium_record_pcb__pad", "AltiumPcbPad", "_state_signature"),
    ("altium_record_pcb__region", "AltiumPcbRegion", "_state_signature"),
    ("altium_record_pcb__region", "AltiumPcbRegion", "_properties_field_signature"),
    ("altium_record_pcb__region", "AltiumPcbRegion", "_outline_signature_for_trailing_data"),
    ("altium_record_pcb__shapebased_region", "AltiumPcbShapeBasedRegion", "_state_signature"),
    ("altium_record_pcb__text", "AltiumPcbText", "_state_signature"),
    ("altium_record_pcb__track", "AltiumPcbTrack", "_state_signature"),
    ("altium_record_pcb__via", "AltiumPcbVia", "_state_signature"),
)
_install_lock = threading.Lock()
_installed = False


def _unless_reading(method):
    @functools.wraps(method)
    def signature(self, *args, **kwargs):
        if getattr(_reading, "active", False):
            return None
        return method(self, *args, **kwargs)

    setattr(signature, "__fypa_read_only__", True)  # noqa: B010
    return signature


def _install_signature_skips() -> bool:
    """Wrap the signature methods once per process. Returns False, leaving
    everything untouched, if any expected method is missing."""
    global _installed
    with _install_lock:
        if _installed:
            return True
        from importlib import import_module

        found = []
        for module, cls_name, name in _SIGNATURES:
            cls = getattr(import_module(f"altium_monkey.{module}"), cls_name, None)
            method = None if cls is None else cls.__dict__.get(name)
            if not callable(method):
                return False
            found.append((cls, name, method))
        for cls, name, method in found:
            if not getattr(method, "__fypa_read_only__", False):
                setattr(cls, name, _unless_reading(method))
        _installed = True
        return True


class _NoBodyCustody:
    """Stands in for the reader's component-body custody record, which only
    a writer consults. A query for it says the pairing is unknown."""

    def capture(self, *args, **kwargs) -> None:
        return None

    def seal(self, *args, **kwargs) -> None:
        return None

    def companion_index(self, *args, **kwargs):
        from altium_monkey._pcb_component_body_pairs import (
            PcbComponentBodyCompanionError,
        )
        raise PcbComponentBodyCompanionError(
            "component-body pairing is not recorded by FYPA's read-only reader")


class _RegionStreams:
    """Per-reader view of the two streams. Never changes the file or library."""

    def __init__(self, ole):
        self._ole = ole
        self._split = {}

    def __getattr__(self, name):
        return getattr(self._ole, name)

    def exists(self, path):
        # The reader checks each primitive stream before entering its
        # per-stream error recovery. Stop here so cancellation cannot look
        # like a damaged record or require waiting for the entire board.
        check_cancelled()
        return self._ole.exists(path)

    def _read(self, path, raw):
        if not isinstance(raw, bytes):
            return raw
        name = path if isinstance(path, str) else "/".join(path)
        if name not in (_REGIONS, _SHAPES) or len(raw) < 256 * 1024:
            return raw
        split = _split_stream(raw, name == _SHAPES)
        if split is None:
            return raw
        compact, count, records = split
        self._split[name] = count, records
        return compact

    def openstream(self, path):
        return self._read(path, self._ole.openstream(path))

    def openstream_lossy(self, path):
        raw, damage = self._ole.openstream_lossy(path)
        return (raw if damage else self._read(path, raw)), damage

    def attach(self, pcb):
        shared = {}
        for name, (count, records) in self._split.items():
            shape = name == _SHAPES
            target = pcb.shapebased_regions if shape else pcb.regions
            if len(target) != count:
                raise _RetryOriginal
            for i, (prefix, raw, rings) in records.items():
                item = target[i]
                if getattr(item, "_raw_binary", None) != prefix or item.hole_count != 0:
                    raise _RetryOriginal
                item._raw_binary = raw
                item.hole_vertices = PackedHoles(rings, shape, shared)
                item.hole_count = len(rings)


def read_pcbdoc(path) -> Any:
    """Read a board for extraction only. Keep other parser versions untouched."""
    import altium_monkey
    from altium_monkey.altium_pcbdoc import AltiumPcbDoc

    if getattr(altium_monkey, "__version__", None) in {"2026.8.1", "2026.11.26"}:
        from altium_monkey.altium_ole import AltiumOleFile

        skip = _install_signature_skips()

        class _ReadOnlyBoard(AltiumPcbDoc):
            def _parse_open_ole(self, ole, **kwargs):
                if skip:
                    self._body_companion_source = _NoBodyCustody()
                super()._parse_open_ole(ole, **kwargs)

            def _parse_binary_primitive_streams(self, ole, **kwargs):
                streams = _RegionStreams(ole)
                # The stream view delegates all file access to this reader.
                super()._parse_binary_primitive_streams(cast(AltiumOleFile, streams), **kwargs)
                streams.attach(self)

            def _capture_source_counted_section_state(self):
                if not skip:
                    return super()._capture_source_counted_section_state()
                # Record counts and the rewrite proof serve a writer only.
                # Say the regions cannot be rewritten in place.
                self._source_counted_section_counts = {}
                self._source_counted_sections_needing_repair = set()
                self._source_shapebased_regions_rewrite_safe = False

        previous = getattr(_reading, "active", False)
        _reading.active = skip
        try:
            return _ReadOnlyBoard.from_file(path)
        except _RetryOriginal:
            logging.getLogger(__name__).debug("Re-reading unmatched PCB region streams.")
        finally:
            _reading.active = previous
    return AltiumPcbDoc.from_file(path)

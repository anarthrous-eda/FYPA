# From FYSA (github.com/anarthrous-eda/FYSA) fysa/importers/allegro/stackup.py at commit 8e25e0d, with
# names changed for FYPA. AGPL-3.0-or-later; see NOTICE.
"""The layer stack-up (cross-section) of an Allegro ``.brd``.

``allegro_brd`` (allegro-brd-decoder 0.1.0) gives the copper layers' names but
not their thicknesses or materials. This module reads them from the raw
blocks. The byte layouts were worked out for FYSA from sample boards and are
written up, with what each field was checked against, in FYSA's
``docs/allegro-stackup-notes.md``. In short:

* **Allegro 16.x** (seen in 16.6 only): one block ``0x21`` with subtype
  ``0x0518`` and a 168-byte payload per cross-section layer. The values are
  NUL-terminated text in fixed 20-byte fields.
* **Allegro 17.x** (seen in 17.2, 17.4, 17.5): one definition table, block
  ``0x36`` with substruct code ``0x10``, whose 108-byte items are the
  cross-section layers. The values are Allegro doubles (two little-endian
  32-bit words, high word first) in metres.

Thickness, material and Dk were checked against Cadence's own ASCII extract of
two public boards (one 16.6, one 17.2); that extract has no Df column, so Df
is identified by its values only. The other versions are read with the same
layout and checked only for plausibility. Neither KiCad's Allegro importer nor
any other public project the author found decodes these records; KiCad's
``allegro_pcb_structs.h`` only gives the two blocks' framing (``BLK_0x21_BLOB``,
``BLK_0x36_DEF_TABLE`` substruct ``X10`` as 108 unknown bytes).

The reader refuses (:class:`StackupNotDecoded`) rather than guess: any record
that does not fit the layout, or a stack that is not physically plausible,
leaves the importer on FYPA's default stack-up.
"""
from __future__ import annotations

import math
import re
import struct
from dataclasses import dataclass

CONDUCTOR = "conductor"
PLANE = "plane"
DIELECTRIC = "dielectric"
SURFACE = "surface"

# --- block 0x21, subtype 0x0518 (Allegro 16.x) -----------------------------------
#: ``subtype`` of the 0x21 blocks that hold one cross-section layer each.
X21_LAYER_SUBTYPE: int = 0x0518
#: Payload length of such a block (the block's stored size less its 12-byte header).
X21_LAYER_PAYLOAD: int = 168
_V16_OFF_SUBCLASS = 0x00      # u8: ETCH subclass index, 0xFD on a non-copper layer
_V16_OFF_ORDINAL = 0x04       # u32: position in the stack, 0 = the surface above the top
_V16_OFF_MATERIAL = 0x08      # text[20]
_V16_OFF_THICKNESS = 0x1C     # text[20]: metres, or a number followed by "MIL"
_V16_OFF_CONDUCTIVITY = 0x44  # text[20]: S/m, or a number followed by "mho/cm"
_V16_OFF_DK = 0x58            # text[20]
_V16_OFF_TYPE = 0x6C          # text[11]: CONDUCTOR, PLANE, DIELECTRIC or SURFACE
_V16_OFF_DF = 0x80            # text[20]
_V16_TEXT = 20
_V16_TYPE_TEXT = 11
_V16_KINDS = {"CONDUCTOR": CONDUCTOR, "PLANE": PLANE, "DIELECTRIC": DIELECTRIC,
              "SURFACE": SURFACE}

# --- block 0x36, substruct 0x10 (Allegro 17.x) ---------------------------------------
X36_LAYER_CODE: int = 0x10
X36_LAYER_ITEM: int = 108
_V17_OFF_SUBCLASS = 0x04      # u8: ETCH subclass index, 0xFF on a non-copper layer
_V17_OFF_KIND = 0x05          # u8: 0 surface, 1 conductor, 2 dielectric, 3 plane
_V17_OFF_ORDINAL16 = 0x06     # u16: position in the stack
_V17_OFF_ORDINAL = 0x08       # u32: the same position again
_V17_OFF_MATERIAL = 0x28      # u32: string-table id of the material name
_V17_OFF_THICKNESS = 0x3C     # Allegro double, metres
_V17_OFF_DK = 0x54            # Allegro double
_V17_OFF_DF = 0x5C            # Allegro double
_V17_OFF_CONDUCTIVITY = 0x64  # Allegro double, S/m
_V17_KINDS = {0: SURFACE, 1: CONDUCTOR, 2: DIELECTRIC, 3: PLANE}

#: Format versions whose decode was compared with Cadence's own extract of a
#: board (FYSA's docs/allegro-stackup-notes.md). Other versions are read the same way
#: but reported as unchecked.
CHECKED_VERSIONS: frozenset[str] = frozenset({"16.6", "17.2"})

# Plausibility limits. These are FYPA's own, not from a standard: they only
# have to tell a real stack from a misread one. Copper from under 1/8 oz
# (about 4 um) to far past the heaviest foils; a board up to 20 mm.
MIN_COPPER_MM: float = 0.002
MAX_COPPER_MM: float = 0.6
MAX_PLY_MM: float = 10.0
MAX_BOARD_MM: float = 20.0
#: Dk and Df outside these ranges are treated as not stored (FYPA's own limits).
DK_RANGE: tuple[float, float] = (1.0, 30.0)
DF_RANGE: tuple[float, float] = (0.0, 0.5)

#: The cross-section a new Allegro board starts with, in mm: 1.2 mil copper
#: over 8 mil of FR-4. Seen untouched in several of the public sample boards.
_NEW_BOARD_COPPER_MM = 1.2 * 0.0254
_NEW_BOARD_DIELECTRIC_MM = 8.0 * 0.0254

_NUMBER_UNIT = re.compile(r"^\s*([-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)\s*([A-Za-z/-]*)\s*$")


class StackupNotDecoded(ValueError):
    """The file's stack-up could not be read with confidence. The message
    says why, in a form fit for a load note."""


@dataclass(frozen=True, slots=True)
class AllegroLayer:
    """One cross-section layer. ``etch_index`` is the copper layer's index
    (0 = top) for a conductor or plane and ``None`` otherwise. ``dk`` /
    ``df`` are ``None`` when the file's value is absent or out of range.
    Allegro stores a Dk and Df on a copper layer too (for the resin between
    its traces); they are kept here but FYPA's importer does not use them."""
    ordinal: int
    kind: str
    etch_index: int | None
    material: str
    thickness_mm: float
    dk: float | None
    df: float | None
    conductivity_s_per_m: float | None = None

    @property
    def is_copper(self) -> bool:
        return self.kind in (CONDUCTOR, PLANE)


@dataclass(frozen=True, slots=True)
class AllegroStackup:
    """The stack top to bottom, the surface (air) layers left out.

    ``cautions`` are reasons the user should check the values against the
    fabricator's drawing; empty when FYPA has none."""
    layers: tuple[AllegroLayer, ...]
    version: str
    source: str
    cautions: tuple[str, ...] = ()

    @property
    def copper(self) -> tuple[AllegroLayer, ...]:
        return tuple(la for la in self.layers if la.is_copper)

    @property
    def total_thickness_mm(self) -> float:
        return sum(la.thickness_mm for la in self.layers)

    @property
    def dielectric_materials(self) -> tuple[str, ...]:
        seen = dict.fromkeys(la.material for la in self.layers
                             if not la.is_copper and la.material)
        return tuple(seen)


# --- small readers ---------------------------------------------------------------------

def _text(data: bytes, offset: int, width: int) -> str:
    """A NUL-terminated string in a fixed field. Bytes after the NUL are left
    over from an earlier, longer value and are not read."""
    return data[offset:offset + width].split(b"\0", 1)[0].decode("latin-1").strip()


def allegro_double(data: bytes, offset: int) -> float:
    """An Allegro double: two little-endian 32-bit words, high word first
    (the encoding ``allegro_brd.blocks`` reads for arc centres)."""
    hi, lo = struct.unpack_from("<II", data, offset)
    return struct.unpack("<d", struct.pack("<II", lo, hi))[0]


def _number_and_unit(text: str, what: str) -> tuple[float, str]:
    m = _NUMBER_UNIT.match(text)
    if m is None:
        raise StackupNotDecoded(f"a layer's {what} is not a number ({text!r})")
    value = float(m.group(1))
    if not math.isfinite(value):
        raise StackupNotDecoded(f"a layer's {what} is not finite ({text!r})")
    return value, m.group(2).upper()


def thickness_text_mm(text: str) -> float:
    """A 16.x thickness field in millimetres.

    A bare number is in metres and a number followed by ``MIL`` is in mils;
    both forms were checked against Cadence's extract. No other unit was seen
    in any sample, so any other suffix is refused rather than guessed."""
    value, unit = _number_and_unit(text, "thickness")
    if unit == "":
        return value * 1000.0
    if unit in ("MIL", "MILS"):
        return value * 0.0254
    raise StackupNotDecoded(f"a layer's thickness has a unit FYPA has not seen ({text!r})")


def _conductivity_text(text: str) -> float | None:
    """A 16.x conductivity field in S/m (bare number), or mho/cm."""
    m = _NUMBER_UNIT.match(text)
    if m is None:
        return None
    value, unit = float(m.group(1)), m.group(2).upper()
    if unit == "":
        return value
    if unit == "MHO/CM":
        return value * 100.0
    return None


def _in_range(value: float | None, limits: tuple[float, float]) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return value if limits[0] <= value <= limits[1] and value > 0.0 else None


def _plain_number(text: str) -> float | None:
    m = _NUMBER_UNIT.match(text)
    return float(m.group(1)) if m is not None and not m.group(2) else None


# --- one record ---------------------------------------------------------------------------

def parse_layer_record_v16(payload: bytes) -> AllegroLayer:
    """One 168-byte payload of a 0x21 block with subtype 0x0518."""
    if len(payload) != X21_LAYER_PAYLOAD:
        raise StackupNotDecoded(f"a layer record is {len(payload)} bytes, not "
                                f"{X21_LAYER_PAYLOAD}")
    type_text = _text(payload, _V16_OFF_TYPE, _V16_TYPE_TEXT).upper()
    kind = _V16_KINDS.get(type_text)
    if kind is None:
        raise StackupNotDecoded(f"a layer record has an unknown type ({type_text!r})")
    ordinal = struct.unpack_from("<I", payload, _V16_OFF_ORDINAL)[0]
    copper = kind in (CONDUCTOR, PLANE)
    thickness = thickness_text_mm(_text(payload, _V16_OFF_THICKNESS, _V16_TEXT))
    return AllegroLayer(
        ordinal=ordinal, kind=kind,
        etch_index=payload[_V16_OFF_SUBCLASS] if copper else None,
        material=_text(payload, _V16_OFF_MATERIAL, _V16_TEXT),
        thickness_mm=thickness,
        dk=_in_range(_plain_number(_text(payload, _V16_OFF_DK, _V16_TEXT)), DK_RANGE),
        df=_in_range(_plain_number(_text(payload, _V16_OFF_DF, _V16_TEXT)), DF_RANGE),
        conductivity_s_per_m=_conductivity_text(
            _text(payload, _V16_OFF_CONDUCTIVITY, _V16_TEXT)) if copper else None)


def parse_layer_item_v17(item: bytes, strings) -> AllegroLayer:
    """One 108-byte item of the 0x36 table with code 0x10. *strings* maps a
    string-table id to its text."""
    if len(item) != X36_LAYER_ITEM:
        raise StackupNotDecoded(f"a layer item is {len(item)} bytes, not {X36_LAYER_ITEM}")
    kind = _V17_KINDS.get(item[_V17_OFF_KIND])
    if kind is None:
        raise StackupNotDecoded(f"a layer item has an unknown kind ({item[_V17_OFF_KIND]})")
    ordinal = struct.unpack_from("<I", item, _V17_OFF_ORDINAL)[0]
    if ordinal != struct.unpack_from("<H", item, _V17_OFF_ORDINAL16)[0]:
        raise StackupNotDecoded("a layer item's two position fields disagree")
    copper = kind in (CONDUCTOR, PLANE)
    thickness_m = allegro_double(item, _V17_OFF_THICKNESS)
    if not math.isfinite(thickness_m):
        raise StackupNotDecoded("a layer item's thickness is not finite")
    material_id = struct.unpack_from("<I", item, _V17_OFF_MATERIAL)[0]
    sigma = allegro_double(item, _V17_OFF_CONDUCTIVITY)
    return AllegroLayer(
        ordinal=ordinal, kind=kind,
        etch_index=item[_V17_OFF_SUBCLASS] if copper else None,
        material=str(strings.get(material_id, "") or "").strip(),
        thickness_mm=thickness_m * 1000.0,
        dk=_in_range(allegro_double(item, _V17_OFF_DK), DK_RANGE),
        df=_in_range(allegro_double(item, _V17_OFF_DF), DF_RANGE),
        conductivity_s_per_m=sigma if copper and math.isfinite(sigma) and sigma > 0 else None)


# --- the whole stack --------------------------------------------------------------------------

def _records_v16(brd) -> list[AllegroLayer]:
    blocks = [b for b in brd.blocks if b.type == 0x21
              and b.subtype == X21_LAYER_SUBTYPE and len(b.data) == X21_LAYER_PAYLOAD]
    if not blocks:
        raise StackupNotDecoded("the file has no cross-section layer records "
                                "(block 0x21, subtype 0x0518)")
    return [parse_layer_record_v16(b.data) for b in blocks]


def x36_header_size(version) -> int:
    """Bytes from the start of a 0x36 block to its first item, as
    ``allegro_brd.blocks._read_x36`` steps over them: type, pad, code (u16),
    key, next, an extra word from 17.2, item capacity, items used, two words,
    and an extra word from 17.4."""
    from allegro_brd.version import FmtVer

    return 12 + (4 if version >= FmtVer.V172 else 0) + 16 + (4 if version >= FmtVer.V174 else 0)


def _records_v17(brd, data: bytes) -> list[AllegroLayer]:
    from allegro_brd.version import FmtVer

    version = brd.header.version
    tables = [b for b in brd.blocks if b.type == 0x36 and b.code == X36_LAYER_CODE]
    if len(tables) != 1:
        raise StackupNotDecoded(f"the file has {len(tables)} cross-section tables "
                                "(block 0x36, code 0x10), not one")
    head = x36_header_size(version)
    start = tables[0].offset
    counts_at = start + 12 + (4 if version >= FmtVer.V172 else 0)
    if counts_at + 8 > len(data):
        raise StackupNotDecoded("the cross-section table runs past the end of the file")
    capacity, used = struct.unpack_from("<II", data, counts_at)
    if used > capacity or start + head + capacity * X36_LAYER_ITEM > len(data):
        raise StackupNotDecoded("the cross-section table's size does not fit the file")
    if used == 0:
        raise StackupNotDecoded("the cross-section table is empty")
    first = start + head
    return [parse_layer_item_v17(data[first + i * X36_LAYER_ITEM:
                                      first + (i + 1) * X36_LAYER_ITEM], brd.strings)
            for i in range(used)]


def _checked(records: list[AllegroLayer], copper_count: int) -> tuple[AllegroLayer, ...]:
    """The records in stack order with the surfaces removed, after the
    structural and plausibility checks. Raises :class:`StackupNotDecoded`."""
    records = sorted(records, key=lambda r: r.ordinal)
    if [r.ordinal for r in records] != list(range(len(records))):
        raise StackupNotDecoded("the cross-section layers are not numbered 0, 1, 2 ... "
                                "without gaps")
    if records[0].kind != SURFACE or records[-1].kind != SURFACE:
        raise StackupNotDecoded("the cross-section does not start and end with a "
                                "surface layer")
    layers = [r for r in records if r.kind != SURFACE]
    if len(layers) != len(records) - 2:
        raise StackupNotDecoded("the cross-section has a surface layer inside the stack")
    copper = [r for r in layers if r.is_copper]
    if [r.etch_index for r in copper] != list(range(copper_count)):
        raise StackupNotDecoded(
            f"the cross-section has {len(copper)} copper layers that do not match the "
            f"board's {copper_count} in order")
    for r in copper:
        if not MIN_COPPER_MM <= r.thickness_mm <= MAX_COPPER_MM:
            raise StackupNotDecoded(
                f"a copper layer's thickness ({r.thickness_mm:.4g} mm) is not plausible")
    for r in layers:
        if not r.is_copper and not 0.0 <= r.thickness_mm <= MAX_PLY_MM:
            raise StackupNotDecoded(
                f"a dielectric layer's thickness ({r.thickness_mm:.4g} mm) is not plausible")
    cu = [i for i, r in enumerate(layers) if r.is_copper]
    for a, b in zip(cu, cu[1:], strict=False):
        if sum(r.thickness_mm for r in layers[a + 1:b]) <= 0.0:
            raise StackupNotDecoded(
                "two neighbouring copper layers have no dielectric thickness between them")
    if sum(r.thickness_mm for r in layers) > MAX_BOARD_MM:
        raise StackupNotDecoded("the cross-section's total thickness is not plausible")
    return tuple(layers)


def _cautions(layers: tuple[AllegroLayer, ...], version: str) -> tuple[str, ...]:
    """Reasons to check the values (FYPA's own rules of thumb, not from a
    standard; see FYSA's docs/allegro-stackup-notes.md)."""
    out: list[str] = []
    if version not in CHECKED_VERSIONS:
        out.append(
            f"FYPA's reading of an Allegro {version} stack-up has not been compared with "
            "Allegro's own report (only 16.6 and 17.2 have).")
    cu = [i for i, r in enumerate(layers) if r.is_copper]
    inner = [r for a, b in zip(cu, cu[1:], strict=False) for r in layers[a + 1:b]
             if r.thickness_mm > 0.0]
    if inner and all(abs(r.thickness_mm - _NEW_BOARD_DIELECTRIC_MM) < 1e-6 for r in inner) \
            and all(abs(layers[i].thickness_mm - _NEW_BOARD_COPPER_MM) < 1e-6 for i in cu):
        out.append(
            "every dielectric is 8 mil and every copper layer 1.2 mil, the values a new "
            "Allegro board starts with: the stack-up was probably never filled in.")
    names = {r.material for r in inner if r.material}
    values = {(r.dk, r.df) for r in inner}
    if len(names) > 1 and len(values) == 1:
        dk, df = next(iter(values))
        out.append(
            f"the file gives the same Dk ({dk:g}) and Df ({df:g}) for differently named "
            f"materials ({', '.join(sorted(names))}): these may be defaults left in place "
            "rather than the laminates' values."
            if dk is not None and df is not None else
            f"the file gives no usable Dk or Df for {', '.join(sorted(names))}.")
    return tuple(out)


def read_stackup(brd, data: bytes, copper_count: int) -> AllegroStackup:
    """The stack-up of a board read with ``allegro_brd.read_brd``.

    *brd* is the :class:`allegro_brd.BrdFile`, *data* the file's bytes (the
    17.x table is read from them: the decoder steps over it without keeping
    it) and *copper_count* the number of copper layers the board model has.
    Raises :class:`StackupNotDecoded` when the records are missing, do not fit
    the layout, or give a stack that is not plausible.
    """
    from allegro_brd.version import FmtVer

    version = brd.header.version
    try:
        if version >= FmtVer.V172:
            records, source = _records_v17(brd, data), "block 0x36, code 0x10"
        else:
            records, source = _records_v16(brd), "block 0x21, subtype 0x0518"
    except (struct.error, IndexError, UnicodeError) as e:
        raise StackupNotDecoded(f"a cross-section record could not be read ({e})") from e
    layers = _checked(records, copper_count)
    return AllegroStackup(layers=layers, version=version.label, source=source,
                          cautions=_cautions(layers, version.label))

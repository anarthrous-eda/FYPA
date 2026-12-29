# From FYSA (github.com/anarthrous-eda/FYSA) fysa/importers/allegro/extract.py at commit 8e25e0d, itself
# from FYTA, adapted to FYPA's records; turn_flipped_vias is from FYSA at commit 063238e.
# AGPL-3.0-or-later; see NOTICE.
"""Allegro ``.brd`` → :class:`~fypa.altium.extract.ExtractedProject`.

The board is decoded by ``allegro_brd`` (allegro-brd-decoder,
GPL-3.0-or-later), whose model is already in millimetres in a y-up frame with
counter-clockwise angles: FYPA's own frame, so nothing is mirrored here. This
module follows the shape of :mod:`fypa.kicad.extract`.

What maps where:

* copper layers, top to bottom → layer ids ``1`` (top), ``2..31`` (inner),
  ``32`` (bottom). Boards with more than 32 copper layers are refused;
* routed **tracks / arcs** → :class:`RawTrack` / :class:`RawArc`;
* **vias** → :class:`RawVia` with the padstack's layer span (blind and buried
  vias keep their span, turned over for a via placed mirrored);
* **pads** → :class:`RawPad`: through-hole pads on layer 74 (Multi-Layer) with
  a per-layer entry where the padstack's shape changes; surface pads on their
  copper layer. Outlines FYPA's pad shapes can't draw (chamfered rectangles,
  shape symbols, a layer whose pad is offset) are given exactly in
  :attr:`RawPad.custom_outlines` and as copper on the pad's net, as the KiCad
  path does for custom pads. Unplated holes →
  :class:`RawHole`;
* **copper shapes** (pour fills, standalone shapes, teardrops) →
  :class:`RawShapeBasedRegion` with their voids as holes; a hatched shape →
  its hatch lines and border as tracks;
* **plane layers** (negative artwork): the file holds the plane shape only. Its
  copper is built here: the shape less the antipad of every pad and via of
  another net, less the void lines. Pads and vias of another net get no pad
  ring there, except at the two ends of a blind or buried via; those of the
  plane's own net join it solidly (the thermal relief gaps are not drawn, so a
  hand-soldered pin's spokes are not in the resistance). The layer then reads
  as ordinary copper;
* **parts** → :class:`RawPcbComponent` with ``Value``, ``DeviceType`` and
  ``PartNumber`` parameters where the board has them;
* **stack-up**: each layer's thickness and each dielectric's Dk and Df are
  read from the file by :mod:`fypa.allegro.stackup` (the decoder
  package does not read them). A dielectric outside the outer copper layers
  is taken as solder mask. When the records are missing, do not fit the
  layout or are not plausible, FYPA's default stack-up is used instead and a
  load note says so. Material names go in the log; copper conductivity
  is not used;
* **board outline** and cut-outs.
"""
from __future__ import annotations

import logging
import math
from dataclasses import replace
from pathlib import Path

from fypa.altium.extract import (
    NO_NET,
    NO_POLYGON,
    ExtractedProject,
    Pt2D,
    RawArc,
    RawHole,
    RawNet,
    RawPad,
    RawPcbComponent,
    RawRegion,
    RawRegionVertex,
    RawShapeBasedRegion,
    RawStackupLayer,
    RawTrack,
    RawVia,
)

log = logging.getLogger(__name__)

LAYER_ID_TOP: int = 1
LAYER_ID_BOTTOM: int = 32
MULTI_LAYER_PAD_LAYER_ID: int = 74
MAX_COPPER_LAYERS: int = 32

# FYPA pad shape codes (fypa.altium_geometry).
_SHAPE_CIRCLE = 1
_SHAPE_RECT = 2
_SHAPE_OCTAGON = 3
_SHAPE_ROUNDRECT = 4

#: Chord error when arcs and circles are turned into points (mm).
ARC_ERROR_MM: float = 0.005

# FYPA's default stack-up (as FYTA's): 1 oz copper, 1.6 mm board.
DEFAULT_COPPER_MM: float = 0.035
DEFAULT_BOARD_THICKNESS_MM: float = 1.6

#: Start of the load note of a board whose stack-up is FYPA's default, not the
#: file's.
STACKUP_DEFAULT_PREFIX = "Allegro board: FYPA's default stack-up is used"
#: Start of a load note giving a reason to check a stack-up read from the file.
STACKUP_CHECK_PREFIX = "Allegro stack-up to check: "


def default_stackup_note(reason: str) -> str:
    return (f"{STACKUP_DEFAULT_PREFIX} (1 oz copper, 1.6 mm board) because {reason}. "
            "Check it on the Stackup tab.")


class AllegroImportError(ValueError):
    """The board cannot be imported (the decoder refused it, or it has more
    copper layers than FYPA models)."""


def layer_id_of(index: int, count: int) -> int:
    """FYPA layer id of copper layer *index* (0 = top) of *count*."""
    if index <= 0:
        return LAYER_ID_TOP
    if index >= count - 1:
        return LAYER_ID_BOTTOM
    return index + 1


def _pt(p) -> Pt2D:
    return Pt2D(float(p[0]), float(p[1]))


def _ring(points) -> tuple[RawRegionVertex, ...]:
    return tuple(RawRegionVertex(pos=_pt(p)) for p in points)


def _arc_record(edge, layer_id: int, net: int) -> RawArc:
    """An ``allegro_brd`` arc as a FYPA arc, swept counter-clockwise from the
    start angle to the end angle."""
    cx, cy = edge.center
    a_start = math.degrees(math.atan2(edge.start[1] - cy, edge.start[0] - cx))
    a_end = math.degrees(math.atan2(edge.end[1] - cy, edge.end[0] - cx))
    if edge.is_circle:
        a0, a1 = 0.0, 360.0
    elif edge.clockwise:
        a0, a1 = a_end, a_start
    else:
        a0, a1 = a_start, a_end
    return RawArc(center=Pt2D(cx, cy), radius_mm=edge.radius, start_angle_deg=a0,
                  end_angle_deg=a1, width_mm=edge.width, layer_id=layer_id,
                  net_index=net, is_keepout=False)


def _track_records(edge, layer_id: int, net: int, tracks: list, arcs: list,
                   component_index: int = -1) -> None:
    from allegro_brd.model import Arc

    if isinstance(edge, Arc):
        arcs.append(_arc_record(edge, layer_id, net))
    else:
        tracks.append(RawTrack(a=_pt(edge.start), b=_pt(edge.end), width_mm=edge.width,
                               layer_id=layer_id, net_index=net, polygon_index=NO_POLYGON,
                               is_polygon_outline=False, component_index=component_index,
                               is_keepout=False))


def _pad_record_shape(shape) -> tuple[int, float, float, int, bool]:
    """``(fypa shape, width, height, corner %, exact)`` for a padstack shape.

    ``exact`` is False when FYPA's pad shapes can't draw the outline: the
    record is then a rectangle inside it, and the caller adds the outline as
    copper."""
    from allegro_brd import model as m

    k, w, h = shape.kind, shape.width, shape.height
    if k == m.CIRCLE:
        d = max(w, h)
        return _SHAPE_CIRCLE, d, d, 0, True
    if k == m.OBLONG:
        return _SHAPE_CIRCLE, w, h, 0, True
    if k in (m.RECTANGLE, m.SQUARE):
        return _SHAPE_RECT, w, h, 0, True
    if k == m.OCTAGON:
        return _SHAPE_OCTAGON, w, h, 0, True
    if k == m.ROUNDED_RECTANGLE:
        half = min(w, h) / 2.0
        pct = int(round(max(0.0, min(100.0, 100.0 * shape.corner / half)))) if half > 0 else 0
        return _SHAPE_ROUNDRECT, w, h, pct, True
    if k == m.CHAMFERED_RECTANGLE:
        c = min(shape.corner, w / 2.0, h / 2.0)
        return _SHAPE_RECT, max(w - 2 * c, 1e-3), max(h - 2 * c, 1e-3), 0, False
    if k == m.POLYGON:
        s = max(min(w, h) / 4.0, 1e-3) if min(w, h) > 0 else 0.05
        return _SHAPE_RECT, s, s, 0, False
    return _SHAPE_RECT, w, h, 0, True    # unsupported: its bounding rectangle


def _default_stackup(board) -> tuple[RawStackupLayer, ...]:
    n = len(board.layers)
    ids = [layer_id_of(i, n) for i in range(n)]
    gaps = max(1, n - 1)
    diel = max(0.0, DEFAULT_BOARD_THICKNESS_MM - DEFAULT_COPPER_MM * n) / gaps
    rows = []
    for i, la in enumerate(board.layers):
        nxt = ids[i + 1] if i + 1 < n else 0
        rows.append(RawStackupLayer(
            layer_id=ids[i], name=la.name or f"ETCH{i + 1}",
            copper_thickness_mm=DEFAULT_COPPER_MM,
            dielectric_thickness_mm=diel if nxt else 0.0,
            next_layer_id=nxt, is_plane=False, plane_net_name=None,
            mech_enabled=True))
    return tuple(rows)


def _weighted(plies, attr: str) -> float | None:
    """Thickness-weighted mean of *attr* over the plies that store it (as the
    KiCad importer folds a multi-ply gap)."""
    known = [(getattr(p, attr), p.thickness_mm) for p in plies if getattr(p, attr) is not None]
    total = sum(t for _, t in known)
    return sum(v * t for v, t in known) / total if total > 0.0 else None


def _file_stackup(board, stack) -> tuple[RawStackupLayer, ...]:
    """The per-copper-layer rows of a stack-up read from the file
    (:class:`fypa.allegro.stackup.AllegroStackup`). The plies of a gap are
    folded into the copper layer above it, as the KiCad importer folds them;
    solder mask outside the copper is not dielectric."""
    n = len(board.layers)
    ids = [layer_id_of(i, n) for i in range(n)]
    layers = [la for la in stack.layers if la.is_copper or la.thickness_mm > 0.0]
    cu = [i for i, la in enumerate(layers) if la.is_copper]
    rows = []
    for g, i in enumerate(cu):
        gap = layers[i + 1:cu[g + 1]] if g + 1 < n else []
        rows.append(RawStackupLayer(
            layer_id=ids[g], name=board.layers[g].name or f"ETCH{g + 1}",
            copper_thickness_mm=layers[i].thickness_mm,
            dielectric_thickness_mm=sum(d.thickness_mm for d in gap),
            next_layer_id=ids[g + 1] if g + 1 < n else 0, is_plane=False,
            plane_net_name=None, mech_enabled=True,
            dielectric_dk=_weighted(gap, "dk"), dielectric_df=_weighted(gap, "df")))
    return tuple(rows)


def _file_stackup_notes(stack) -> list[str]:
    """The reasons to check a stack-up read from the file. That it was read is
    only logged: a load note is a warning in FYPA."""
    log.info("Allegro stack-up read from the file: %d copper layers, %.3f mm in all; "
             "dielectric materials: %s", len(stack.copper), stack.total_thickness_mm,
             ", ".join(stack.dielectric_materials) or "none named")
    return [f"{STACKUP_CHECK_PREFIX}{c}" for c in stack.cautions]


class _PlaneRegions:
    """Which plane shapes a pad or via sits in. On a plane layer (split
    planes included) a pad joins the plane only inside a shape of its own
    net; anywhere else it has only its antipad, as the artwork draws it."""

    def __init__(self, board, planes: set[int]) -> None:
        from shapely.geometry import Polygon
        from shapely.prepared import prep

        self._by: dict[tuple[int, int], list] = {}
        for s in board.shapes:
            if s.layer not in planes:
                continue
            pts = s.outline.points(ARC_ERROR_MM * 4)
            if len(pts) >= 3:
                self._by.setdefault((s.layer, s.net), []).append(
                    prep(Polygon(pts).buffer(0)))

    def joins(self, layer: int, net: int, position) -> bool:
        from shapely.geometry import Point

        if net == NO_NET:
            return False
        pt = Point(position)
        return any(p.contains(pt) for p in self._by.get((layer, net), ()))


def _pour_index(k: int) -> int:
    """Pour number *k* as a ``polygon_index``, stepping over the two values
    with a meaning of their own (NO_POLYGON and Altium's plane outline)."""
    return k if k < 0xFFFE else k + 2


def _plane_regions(board, layer: int, layer_id: int, first_pour: int
                   ) -> list[RawShapeBasedRegion]:
    """The copper of plane layer *layer* as regions (see the module notes).
    The pieces of each plane shape share a ``polygon_index``, from
    *first_pour* up, so FYPA treats them as one pour."""
    import shapely
    from shapely.geometry import LineString, Point, Polygon
    from shapely.ops import unary_union
    from shapely.strtree import STRtree

    from allegro_brd.model import Arc

    shapes = [s for s in board.shapes if s.layer == layer]
    if not shapes:
        return []
    cuts: list = []
    cut_nets: list[int] = []
    for pad in board.pads:
        ps = board.padstacks[pad.padstack]
        for psl, la in zip(ps.layers, pad.copper_layers, strict=True):
            if la == layer and psl.antipad is not None:
                pts = [pad.transform(q) for q in psl.antipad.outline(ARC_ERROR_MM)]
                if len(pts) >= 3:
                    cuts.append(Polygon(pts).buffer(0))
                    cut_nets.append(pad.net)
    for v in board.vias:
        if not v.start_layer <= layer <= v.end_layer:
            continue
        ps = board.padstacks[v.padstack]
        k = layer - v.start_layer
        if k < ps.layer_count and ps.layers[k].antipad is not None:
            x, y = v.position
            pts = [(x + q[0], y + q[1]) for q in ps.layers[k].antipad.outline(ARC_ERROR_MM)]
            if len(pts) >= 3:
                cuts.append(Polygon(pts).buffer(0))
                cut_nets.append(v.net)
    voids = []
    for la, e in board.voids:
        if la == layer and e.width > 0:
            pts = e.points(ARC_ERROR_MM) if isinstance(e, Arc) else [e.start, e.end]
            voids.append(LineString(pts).buffer(e.width / 2) if len(pts) > 1
                         else Point(pts[0]).buffer(e.width / 2))
    void_all = unary_union(voids) if voids else None
    tree = STRtree(cuts) if cuts else None
    out: list[RawShapeBasedRegion] = []
    for k, s in enumerate(shapes):
        outline = s.outline.points(ARC_ERROR_MM)
        if len(outline) < 3:
            continue
        holes = [h.points(ARC_ERROR_MM) for h in s.holes]
        poly = Polygon(outline, [h for h in holes if len(h) >= 3]).buffer(0)
        if tree is not None:
            idx = [i for i in tree.query(poly) if cut_nets[i] != s.net or s.net == NO_NET]
            if idx:
                poly = poly.difference(unary_union([cuts[i] for i in idx]))
        if void_all is not None:
            poly = poly.difference(void_all)
        for g in getattr(poly, "geoms", [poly]):
            if g.is_empty or not isinstance(g, Polygon):
                continue
            g = shapely.geometry.polygon.orient(g)
            out.append(RawShapeBasedRegion(
                outline=_ring(g.exterior.coords[:-1]),
                holes=tuple(tuple(_pt(p) for p in r.coords[:-1]) for r in g.interiors),
                layer_id=layer_id, net_index=s.net, kind=0, is_polygon_outline=False,
                is_keepout=False, is_board_cutout=False,
                polygon_index=_pour_index(first_pour + k)))
    return out


#: Set in a via's ETCH subclass byte when the via was placed mirrored.
_VIA_FLIPPED = 0x20


def _via_blocks(brd) -> list:
    """The board's ``0x33`` via blocks in the order of ``Board.vias``: along
    each net's chain, then the vias no net reaches."""
    seen: set[int] = set()
    out = []

    def take(blk) -> None:
        if blk.key not in seen:
            seen.add(blk.key)
            if brd.get(blk.padstack, 0x1C) is not None:
                out.append(blk)

    for net in brd.walk_list("nets"):
        if net.type != 0x1B:
            continue
        for assign in brd.walk(net.assignment, net.key):
            if assign.type == 0x04:
                for item in brd.walk(assign.conn_item, assign.key):
                    if item.type == 0x33:
                        take(item)
    for blk in brd.blocks:
        if blk.type == 0x33:
            owner = brd.get(blk.net_ptr)
            if owner is None or owner.type == 0x04:
                take(blk)
    return out


def turn_flipped_vias(brd, board):
    """*board* with the layer spans of its mirrored vias turned over.

    A padstack lists its layers from the top. Allegro can place one mirrored,
    as it does under a bottom-side part, and then the same padstack counts
    from the bottom: on 12 layers a 1-2 microvia joins 11 and 12.
    ``allegro_brd`` 0.1.0 leaves that out and gives every via its padstack's
    own span. The span is worked out from the padstack here, not by turning
    the decoder's, so a decoder that does it too changes nothing."""
    n = len(board.layers)
    blocks = _via_blocks(brd)
    scale = brd.header.mm_per_unit
    if len(blocks) != len(board.vias) or any(
            abs(b.x * scale - v.position[0]) > 1e-6 or abs(b.y * scale - v.position[1]) > 1e-6
            for b, v in zip(blocks, board.vias, strict=True)):
        # The decoder orders its vias some other way: better no correction than a wrong one.
        log.warning("Allegro: could not tell which vias are mirrored")
        return replace(board, warnings=(*board.warnings,
                                        "Could not tell which blind and buried vias are "
                                        "mirrored; their layers may be upside down."))
    vias = []
    for blk, v in zip(blocks, board.vias, strict=True):
        ps = board.padstacks[v.padstack]
        if blk.layer_subclass & _VIA_FLIPPED and 1 < ps.layer_count < n:
            last = min(ps.start_layer + ps.layer_count - 1, n - 1)
            v = replace(v, start_layer=n - 1 - last, end_layer=n - 1 - ps.start_layer)
        vias.append(v)
    return replace(board, vias=tuple(vias))


def extract_allegro_project(brd_path: str | Path) -> ExtractedProject:
    """Read an Allegro ``.brd`` into an :class:`ExtractedProject`."""
    import allegro_brd

    from fypa.allegro.stackup import StackupNotDecoded, read_stackup

    path = Path(brd_path)
    if not path.is_file():
        raise FileNotFoundError(f"Allegro board not found: {path}")
    data = path.read_bytes()
    try:
        brd = allegro_brd.read_brd(data)
        board = turn_flipped_vias(brd, allegro_brd.build_board(brd))
    except allegro_brd.AllegroError as e:
        raise AllegroImportError(str(e)) from e
    stack: object
    try:
        stack = read_stackup(brd, data, len(board.layers))
    except StackupNotDecoded as e:
        log.info("Allegro stack-up not read: %s", e)
        stack = str(e)
    return project_from_board(board, path, stack)


def project_from_board(board, path: Path, stack=None) -> ExtractedProject:
    """Adapt a decoded ``allegro_brd.model.Board`` (read from *path*).

    *stack* is the file's stack-up
    (:class:`fypa.allegro.stackup.AllegroStackup`), or the reason it
    could not be read, or ``None`` when no read was tried; without a stack-up
    FYPA's default is used."""
    n = len(board.layers)
    if n == 0:
        raise AllegroImportError("The Allegro board has no copper layers.")
    if n > MAX_COPPER_LAYERS:
        raise AllegroImportError(
            f"The Allegro board has {n} copper layers; FYPA models up to "
            f"{MAX_COPPER_LAYERS}.")
    lid = [layer_id_of(i, n) for i in range(n)]
    planes = {la.index for la in board.layers if la.is_plane}
    on_plane = _PlaneRegions(board, planes)
    if stack is None or isinstance(stack, str):
        stackup = _default_stackup(board)
        load_notes: list[str] = [default_stackup_note(
            f"the file's stack-up could not be read: {stack}" if stack
            else "the file's stack-up was not read")]
    else:
        stackup = _file_stackup(board, stack)
        load_notes = _file_stackup_notes(stack)
    load_notes.extend(f"Allegro: {w}" for w in board.warnings)

    nets = tuple(RawNet(nt.name or f"Net_{nt.index + 1}") for nt in board.nets)

    tracks: list[RawTrack] = []
    arcs: list[RawArc] = []
    for t in board.tracks:
        _track_records(t.edge, lid[t.layer], t.net, tracks, arcs)

    # Vias. On a plane layer a via of another net has only its antipad, but a
    # blind or buried one keeps the pads at its two ends: the next via of a
    # stack lands on them, in an opening of the plane.
    vias: list[RawVia] = []
    for v in board.vias:
        ends = (v.start_layer, v.end_layer)
        if ends == (0, n - 1):
            ends = ()
        skip = tuple(lid[i] for i in sorted(planes)
                     if v.start_layer <= i <= v.end_layer and i not in ends
                     and not on_plane.joins(i, v.net, v.position))
        vias.append(RawVia(center=_pt(v.position), diameter_mm=v.diameter,
                           hole_diameter_mm=v.drill, layer_start=lid[v.start_layer],
                           layer_end=lid[v.end_layer], net_index=v.net,
                           unconnected_layer_ids=skip))

    # Parts and pads.
    components: list[RawPcbComponent] = []
    pads: list[RawPad] = []
    npth: list[RawHole] = []
    regions: list[RawShapeBasedRegion] = []
    for part in board.parts:
        params = {}
        if part.value:
            params["Value"] = part.value
        if part.device_type:
            params["DeviceType"] = part.device_type
        if part.part_number:
            params["PartNumber"] = part.part_number
        components.append(RawPcbComponent(
            designator=part.refdes, center=_pt(part.position), rotation_deg=part.rotation,
            layer_name="BOTTOM" if part.bottom else "TOP", footprint=part.footprint,
            source_designator=part.refdes, parameters=params))
    from allegro_brd.model import NPTH, THROUGH

    for pad in board.pads:
        ps = board.padstacks[pad.padstack]
        if ps.kind == NPTH:
            npth.extend(_hole_records(pad, ps))
            continue
        present = [(psl.pad, la) for psl, la in zip(ps.layers, pad.copper_layers, strict=True)
                   if psl.pad is not None]
        if not present:
            continue
        through = ps.kind == THROUGH
        # The record's shape is the top-most pad's; layers that differ get an entry.
        first_shape, _ = present[0]
        code, w, h, pct, exact = _pad_record_shape(first_shape)
        center = _pt(pad.transform(first_shape.offset))
        variations: list[tuple[int, int, float, float, int]] = []
        custom: list[tuple[int, tuple[Pt2D, ...], tuple]] = []
        for psl, la in zip(ps.layers, pad.copper_layers, strict=True):
            shape = psl.pad
            if la in planes and not on_plane.joins(la, pad.net, pad.position):
                shape = None          # not in its own net's plane region: antipad only
            if shape is None:
                if through:
                    variations.append((lid[la], code, 0.0, 0.0, 0))
                continue
            c2, w2, h2, pct2, exact2 = _pad_record_shape(shape)
            if (c2, round(w2, 6), round(h2, 6), pct2) != (code, round(w, 6), round(h, 6), pct):
                variations.append((lid[la], c2, w2, h2, pct2))
            if not exact2 or (shape.offset != first_shape.offset):
                pts = [pad.transform(q) for q in shape.outline(ARC_ERROR_MM)]
                if len(pts) >= 3:
                    custom.append((lid[la], tuple(_pt(q) for q in pts), ()))
                    regions.append(RawShapeBasedRegion(
                        outline=_ring(pts), holes=(), layer_id=lid[la], net_index=pad.net,
                        kind=0, is_polygon_outline=False, is_keepout=False,
                        is_board_cutout=False))
        slot = _slot_of(ps)
        pads.append(RawPad(
            center=center, width_mm=w, height_mm=h,
            hole_mm=(min(ps.drill) if slot else ps.drill[0]) if through else 0.0,
            shape=code, rotation_deg=pad.angle,
            layer_id=MULTI_LAYER_PAD_LAYER_ID if through else lid[present[0][1]],
            net_index=pad.net, designator=pad.number, component_index=pad.part,
            is_through_hole=through, is_smt=not through, corner_radius_pct=pct,
            is_plated=True,
            hole_shape=2 if slot else 0,
            slot_length_mm=max(ps.drill) if slot else 0.0,
            slot_rotation_deg=(0.0 if ps.drill[0] >= ps.drill[1] else 90.0) if slot else 0.0,
            layer_variations=tuple(variations) if through else (),
            custom_outlines=tuple(custom)))
        if through and slot:
            vias.extend(_slot_barrel(pad, ps))

    # Copper shapes.
    for pour, s in enumerate(board.shapes):
        if s.layer in planes:
            continue
        layer_id = lid[s.layer]
        if s.hatch or (s.boundary_width and not s.holes and not s.dynamic):
            for e in s.outline.edges:
                _track_records(_with_width(e, s.boundary_width), layer_id, s.net, tracks, arcs)
            for ln in s.hatch:
                _track_records(ln, layer_id, s.net, tracks, arcs)
            continue
        outline = s.outline.points(ARC_ERROR_MM)
        if len(outline) < 3:
            continue
        regions.append(RawShapeBasedRegion(
            outline=_ring(outline),
            holes=tuple(tuple(_pt(p) for p in h.points(ARC_ERROR_MM)) for h in s.holes),
            layer_id=layer_id, net_index=s.net, kind=0, is_polygon_outline=False,
            is_keepout=False, is_board_cutout=False,
            polygon_index=NO_POLYGON if s.dynamic else _pour_index(pour)))
    pours = len(board.shapes)
    for i in sorted(planes):
        regions.extend(_plane_regions(board, i, lid[i], pours))
        pours += len(board.shapes)

    outline = tuple(_pt(p) for p in board.outline.points(0.01)) if board.outline else ()
    cutouts = tuple(
        RawRegion(outline=tuple(_pt(p) for p in c.points(0.01)), holes=(), layer_id=0,
                  net_index=NO_NET, kind=0, is_polygon_outline=False, is_keepout=False,
                  is_board_cutout=True)
        for c in board.cutouts)
    if not outline:
        load_notes.append("Allegro: the board has no closed outline.")

    log.info("Allegro extract: %d tracks, %d arcs, %d vias, %d regions, %d pads, "
             "%d parts, %d nets, %d copper layers (%d planes)",
             len(tracks), len(arcs), len(vias), len(regions), len(pads),
             len(components), len(nets), n, len(planes))
    return ExtractedProject(
        prjpcb_path=path,
        pcbdoc_path=path,
        tracks=tuple(tracks),
        arcs=tuple(arcs),
        vias=tuple(vias),
        pads=tuple(pads),
        regions=cutouts,
        shape_based_regions=tuple(regions),
        fills=(),
        pcb_components=tuple(components),
        nets=nets,
        stackup=stackup,
        sch_components=(),
        compiled_netlist=None,
        board_origin_mm=Pt2D(0.0, 0.0),
        board_outline=outline,
        texts=(),
        npth_holes=tuple(npth),
        load_notes=tuple(load_notes),
    )


def _with_width(edge, width: float):
    return replace(edge, width=width) if width > 0 else edge


def _slot_of(ps) -> bool:
    dw, dh = ps.drill
    return min(dw, dh) > 0 and abs(dw - dh) > 1e-6


def _hole_records(pad, ps) -> list[RawHole]:
    """An unplated hole (a slot as a chain of overlapping holes)."""
    if not ps.has_drill:
        return []
    if not _slot_of(ps):
        return [RawHole(center=_pt(pad.position), diameter_mm=ps.drill[0])]
    return [RawHole(center=c, diameter_mm=min(ps.drill)) for c in _slot_centers(pad, ps)]


def _slot_centers(pad, ps) -> list[Pt2D]:
    """Centres of overlapping bore-sized circles along a slot's long axis."""
    dw, dh = ps.drill
    bore, major = min(dw, dh), max(dw, dh)
    axis = (1.0, 0.0) if dw >= dh else (0.0, 1.0)
    half = max(0.0, (major - bore) / 2.0)
    a = pad.transform((-axis[0] * half, -axis[1] * half))
    b = pad.transform((axis[0] * half, axis[1] * half))
    step = max(bore / 2.0, 1e-3)
    count = max(2, int(math.ceil(2.0 * half / step)) + 1)
    return [Pt2D(a[0] + (b[0] - a[0]) * k / (count - 1), a[1] + (b[1] - a[1]) * k / (count - 1))
            for k in range(count)]


def _slot_barrel(pad, ps) -> list[RawVia]:
    """A plated slot bridges the layers along its whole length (as the KiCad
    and Gerber paths stamp it)."""
    bore = min(ps.drill)
    return [RawVia(center=c, diameter_mm=bore, hole_diameter_mm=bore,
                   layer_start=LAYER_ID_TOP, layer_end=LAYER_ID_BOTTOM, net_index=pad.net)
            for c in _slot_centers(pad, ps)]

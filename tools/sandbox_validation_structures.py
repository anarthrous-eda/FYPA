"""Add the validation structures to the Sandbox example design.

Written with altium_monkey, which reads and writes Altium files without
Altium. Each structure is its own net with a 1 V source at one end and a 1 A
sink at the other, declared as ``PDN_NET`` parts in the schematic so the
net is solved on its own, with no return path.

Four structures go on the Top layer, in the empty area below
``P1V_10W100L``. They use surface-mount pads and Top copper only:

    P1V_HATCH  a hatched pour: 0.2 mm tracks on a 0.6 mm pitch between two
               solid ends, stored as Altium stores one (a polygon with the
               90 degree hatch style, and tracks that belong to it)
    P1V_HOLE   a 60 x 20 mm pour with a round 2 mm hole
    P1V_NECK   a 10 mm strip that necks down to 2 mm for 5 mm
    P1V_VDP    a 20 mm square with a contact in each of two corners (van der
               Pauw)

Three via structures go in a 30 mm strip added along the board's top edge
(the board grows from 240 x 130 mm to 240 x 160 mm). Each runs from a
source pad on Top to a sink pad on Bottom (a part placed on the bottom
side), through vias styled as the board's own:

    P1V_VIA_RING    six equal 0.3 mm vias on a ring between two 16 mm discs,
                    fed and collected at the centre
    P1V_VIA_PAIR    a 0.2 mm and a 0.5 mm via in parallel between two 21 mm
                    discs, fed and collected by a ring pad round each rim
    P1V_VIA_LADDER  eight 0.3 mm vias joining two 1 mm strips that overlap,
                    fed at opposite ends

The two internal planes keep the copper they had: each plane's edge
primitives move to the new outline, a split line (a 40 mil track on the
plane layer) runs along the old top edge, and each plane's saved split plane
still covers the old area only. The strip is therefore no plane's copper, as
Altium's film draws it and as FYPA reads it: an area that no split plane
covers is cleared. The Bottom pour's outline is unchanged.

Run once on a design that does not have them yet:

    python tools/sandbox_validation_structures.py [design folder]

It refuses to run twice. Every run from the same files writes the same
bytes. The schematic gets fourteen parts (J27 to J40) in the second column,
placed as J25 and J26 are. Pin 1 of each is the terminal. Pin 2 is left
unconnected, and on the board it is a small pad with no net beside the
structure, so the terminal is one pad and nothing else.
"""
from __future__ import annotations

import math
import random
import sys
from pathlib import Path

from altium_monkey import AltiumSchDoc, PcbDocBuilder
from altium_monkey import PcbLayer, PcbPolygonVertex

MIL = 1000.0 / 25.4            # mils per mm
TOP = PcbLayer.TOP
BOTTOM = PcbLayer.BOTTOM

# The hatch: tracks of this width on this pitch, NX holes long and NY wide.
TRACK, PITCH, NX, NY = 0.2, 0.6, 13, 8
END = 2.0                      # solid copper at each end of the hatch
HATCH_AT = (50.0, 44.0)        # lower-left corner of the whole structure
# Clear of the board's GND via at (105.65, 13.55).
HOLE_AT, HOLE_SIZE, HOLE_R = (44.0, 7.0), (60.0, 20.0), 1.0
NECK_AT = (50.0, 30.0)
VDP_AT, VDP_SIDE, VDP_PAD = (88.0, 32.0), 20.0, 0.6


def mils(x: float, y: float) -> tuple[float, float]:
    return (x * MIL, y * MIL)


def hatch_width() -> float:
    return NY * PITCH + TRACK


def hatch_length() -> float:
    return 2 * END + NX * PITCH + TRACK


SPARE_PAD = 0.3                # pin 2: a round pad with no net
SPARE_GAP = 0.3                # between it and the structure's copper


def terminal(pcb: PcbDocBuilder, designator: str, net: str, centre, size,
             footprint: str, outward: int, round_pad: bool = False,
             layer: PcbLayer = TOP, spare_at: float | None = None) -> None:
    """A surface-mount part whose pad 1 is the terminal. Pad 2 has no net and
    sits just off the end of the structure (``outward`` is -1 for the left
    end and +1 for the right), as the schematic part's pin 2 is unconnected.
    ``spare_at`` places pad 2 that far from pad 1's centre instead, for a
    pad in the middle of its copper. ``layer`` is the side the part is on."""
    side = "TOP" if layer == TOP else "BOTTOM"
    index = pcb.add_component(
        designator=designator, footprint=footprint,
        position_mils=mils(*centre), layer=side, comment_on=False,
        description="Validation terminal")
    shape = "round" if round_pad else "rectangle"
    pcb.add_pad(designator="1", position_mils=mils(*centre),
                width_mils=size[0] * MIL, height_mils=size[1] * MIL,
                layer=layer, shape=shape, net=net, component_index=index)
    reach = spare_at if spare_at is not None else (
        size[0] / 2 + SPARE_GAP + SPARE_PAD / 2)
    spare_x = centre[0] + outward * reach
    pcb.add_pad(designator="2", position_mils=mils(spare_x, centre[1]),
                width_mils=SPARE_PAD * MIL, height_mils=SPARE_PAD * MIL,
                layer=layer, shape="round", component_index=index)
    pcb.add_component_texts(index)


def label(pcb: PcbDocBuilder, text: str, at) -> None:
    pcb.add_text(text=text, position_mils=mils(*at), height_mils=40.0,
                 layer=PcbLayer.TOP_OVERLAY, stroke_width_mils=6.0)


def add_hatch(pcb: PcbDocBuilder) -> None:
    net = "P1V_HATCH"
    x0, y0 = HATCH_AT
    width, length = hatch_width(), hatch_length()
    hx0, hx1 = x0 + END, x0 + length - END          # the hatched part
    pcb.add_net(net)
    # The solid ends overlap the first and last upright track.
    pcb.add_fill(mils(x0, y0), mils(hx0 + TRACK, y0 + width), layer="Top Layer", net=net)
    pcb.add_fill(mils(hx1 - TRACK, y0), mils(x0 + length, y0 + width), layer="Top Layer", net=net)
    pcb.add_polygon(
        outline_vertices=[PcbPolygonVertex(*mils(x, y), has_center=True) for x, y in
                          ((hx0, y0), (hx1, y0), (hx1, y0 + width), (hx0, y0 + width))],
        layer=TOP, net=net, name=net, track_width_mils=TRACK * MIL,
        hatch_style="90Degree", remove_dead=False,
        pour_index=1 + max((p.pour_index for p in pcb.polygons), default=0))
    index = len(pcb.polygons) - 1
    pcb.polygons[index].grid_size_mils = PITCH * MIL
    half = TRACK / 2

    def track(a, b, outline: bool) -> None:
        # As Altium stores a hatched pour: tracks with no net of their own
        # that belong to the polygon, the four round its edge marked as such.
        pcb.add_track(mils(*a), mils(*b), width_mils=TRACK * MIL, layer="Top Layer")
        made = pcb.tracks[-1]
        made.polygon_index = index
        made.is_polygon_outline = outline

    for k in range(NY + 1):
        y = y0 + half + k * PITCH
        track((hx0 + half, y), (hx1 - half, y), k in (0, NY))
    for i in range(NX + 1):
        x = hx0 + half + i * PITCH
        track((x, y0 + half), (x, y0 + width - half), i in (0, NX))
    pad = (0.5, width)
    terminal(pcb, "J27", net, (x0 + 0.25, y0 + width / 2), pad, "validation_pad_0r5x5", -1)
    terminal(pcb, "J28", net, (x0 + length - 0.25, y0 + width / 2), pad, "validation_pad_0r5x5", +1)
    label(pcb, net, (x0, y0 + width + 0.6))


def add_hole(pcb: PcbDocBuilder) -> None:
    net = "P1V_HOLE"
    (x0, y0), (length, width) = HOLE_AT, HOLE_SIZE
    cx, cy = x0 + length / 2, y0 + width / 2
    n = 192
    circle = [(cx + HOLE_R * math.cos(2 * math.pi * k / n),
               cy + HOLE_R * math.sin(2 * math.pi * k / n)) for k in range(n)]
    pcb.add_net(net)
    pcb.add_region(
        outline_points_mils=[mils(*p) for p in ((x0, y0), (x0 + length, y0),
                                               (x0 + length, y0 + width), (x0, y0 + width))],
        hole_points_mils=[[mils(*p) for p in circle]], layer=TOP, net=net)
    pad = (1.0, width)
    terminal(pcb, "J29", net, (x0 + 0.5, cy), pad, "validation_pad_1x20", -1)
    terminal(pcb, "J30", net, (x0 + length - 0.5, cy), pad, "validation_pad_1x20", +1)
    label(pcb, net, (x0, y0 + width + 0.6))


def add_neck(pcb: PcbDocBuilder) -> None:
    net = "P1V_NECK"
    x0, y0 = NECK_AT
    shape = [(0, 0), (10, 0), (10, 4), (15, 4), (15, 0), (25, 0), (25, 10),
             (15, 10), (15, 6), (10, 6), (10, 10), (0, 10)]
    pcb.add_net(net)
    pcb.add_region(outline_points_mils=[mils(x0 + x, y0 + y) for x, y in shape],
                   layer=TOP, net=net)
    pad = (0.5, 10.0)
    terminal(pcb, "J31", net, (x0 + 0.25, y0 + 5), pad, "validation_pad_0r5x10", -1)
    terminal(pcb, "J32", net, (x0 + 24.75, y0 + 5), pad, "validation_pad_0r5x10", +1)
    label(pcb, net, (x0, y0 + 10.6))


def add_vdp(pcb: PcbDocBuilder) -> None:
    net = "P1V_VDP"
    (x0, y0), s, d = VDP_AT, VDP_SIDE, VDP_PAD
    pcb.add_net(net)
    pcb.add_region(outline_points_mils=[mils(*p) for p in (
        (x0, y0), (x0 + s, y0), (x0 + s, y0 + s), (x0, y0 + s))], layer=TOP, net=net)
    terminal(pcb, "J33", net, (x0 + d / 2, y0 + d / 2), (d, d),
             "validation_pad_r0r6", -1, round_pad=True)
    terminal(pcb, "J34", net, (x0 + s - d / 2, y0 + d / 2), (d, d),
             "validation_pad_r0r6", +1, round_pad=True)
    label(pcb, net, (x0, y0 + s + 0.6))
    label(pcb, "C", (x0 + s + 0.5, y0 + s - 1.0))
    label(pcb, "D", (x0 - 1.5, y0 + s - 1.0))


# ------------------------------------------------------------------ vias
# The board grows along its top edge, and the via structures go in the new
# strip. Each mirrors a case built in code in fypa/validation/via_current.py.
NEW_TOP = 160.0                # mm, the board's new top edge (was 130)
PLANE_OUTLINE = 0xFFFE         # polygon index of a plane layer's edge primitives
MECH_OUTLINE_LAYER = 72        # the mechanical layer the board edge is drawn on
SPLIT_LINE = 40.0              # mils: twice the planes' 20 mil pullback
CIRCLE = 360                   # vertices round a disc
ANNULAR = 0.2                  # a via's land is its drill plus this all round
VIAS_LABEL_AT = (10.0, 157.5)

RING_AT, RING_DISC, RING_R, RING_N = (25.0, 145.0), 8.0, 3.0, 6
RING_DRILL, RING_PAD, RING_PHASE = 0.3, 1.0, 0.3     # phase in radians
PAIR_AT, PAIR_DISC, PAIR_RIM, PAIR_OFFSET = (65.0, 145.0), 10.5, 0.5, 3.0
PAIR_DRILLS = (0.2, 0.5)       # the via at -3 mm, then the one at +3 mm
LADDER_AT = (95.0, 144.5)      # lower-left corner of the Top strip
LADDER_N, LADDER_PITCH, LADDER_WIDTH, LADDER_DRILL = 8, 2.5, 1.0, 0.3
LADDER_LEAD, LADDER_PAD = 5.0, 1.0

# What a via takes from the board's own vias besides its place, size and
# net: plane connection and clearance, thermal relief, solder mask, and
# Altium's padstack fields.
VIA_STYLE = (
    "cache_valid_60", "cache_valid_67", "cache_valid_68", "plane_connect_style",
    "power_plane_clearance", "power_plane_relief_expansion",
    "solder_mask_expansion_mode", "soldermask_expansion_back",
    "soldermask_expansion_front", "stackcr_pct_tokens", "stackcr_size_tokens",
    "tail_signature_bytes", "thermal_relief_airgap",
    "thermal_relief_conductorcount", "thermal_relief_conductorwidth",
)


def circle(cx: float, cy: float, r: float, phase: float = 0.0):
    return [(cx + r * math.cos(phase + 2 * math.pi * k / CIRCLE),
             cy + r * math.sin(phase + 2 * math.pi * k / CIRCLE))
            for k in range(CIRCLE)]


def grow_board(pcb: PcbDocBuilder) -> None:
    """Move the board's top edge from 130 mm to ``NEW_TOP``, and keep the
    internal planes to the copper they had.

    Each plane layer draws its pullback as tracks along the board edge
    (polygon index 0xFFFE); they follow the edge, as does the board outline
    drawn on the mechanical layer. A split line along the old edge, 40 mil
    wide as the pullback is, leaves each plane's old area exactly as it was,
    and that area is what the plane's saved split plane covers. The new strip
    is covered by none, so neither Altium's film nor FYPA puts copper there
    (``fypa.altium_geometry._split_plane_regions``)."""
    outline = pcb.board_data.board.outline
    assert outline is not None, "the board has no outline to grow"
    old_top = max(v.y_mils for v in outline.vertices)
    new_top = round(NEW_TOP * MIL, 4)
    pcb.set_outline_vertices_mils(
        [(v.x_mils, new_top if v.y_mils == old_top else v.y_mils)
         for v in outline.vertices])
    old_iu, new_iu = round(old_top * 10_000), round(new_top * 10_000)
    planes = (int(PcbLayer.INTERNAL_PLANE_1), int(PcbLayer.INTERNAL_PLANE_2))
    edges = [t for t in pcb.tracks
             if (t.layer in planes and t.polygon_index == PLANE_OUTLINE)
             or t.layer == MECH_OUTLINE_LAYER]
    assert len(edges) == 12, f"expected 4 edge tracks on 3 layers, got {len(edges)}"
    for t in edges:
        if t.start_y == old_iu:
            t.start_y = new_iu
        if t.end_y == old_iu:
            t.end_y = new_iu
    width = max(v.x_mils for v in outline.vertices)
    for layer in planes:
        pcb.add_track((0.0, old_top), (width, old_top), width_mils=SPLIT_LINE,
                      layer=layer)


def via(pcb: PcbDocBuilder, net: str, x: float, y: float, drill: float) -> None:
    """A Top to Bottom via styled as the board's own (those of P1V_VIA)."""
    names = [str(n.name) for n in pcb.nets]
    template = next(v for v in pcb.vias
                    if v.net_index is not None and names[v.net_index] == "P1V_VIA")
    pcb.add_via(position_mils=mils(x, y), diameter_mils=(drill + 2 * ANNULAR) * MIL,
                hole_size_mils=drill * MIL, net=net)
    made = pcb.vias[-1]
    for name in VIA_STYLE:
        value = getattr(template, name)
        setattr(made, name, list(value) if isinstance(value, list) else value)


def add_via_ring(pcb: PcbDocBuilder) -> None:
    """Six equal vias on a 3 mm radius between two 8 mm radius discs, fed at
    the centre on Top and collected at the centre on Bottom: one sixth each.
    The discs' vertices share the ring's phase, so the copper is as
    symmetric as the vias."""
    net = "P1V_VIA_RING"
    cx, cy = RING_AT
    pcb.add_net(net)
    disc = [mils(*p) for p in circle(cx, cy, RING_DISC, RING_PHASE)]
    for layer in (TOP, BOTTOM):
        pcb.add_region(outline_points_mils=disc, layer=layer, net=net)
    for k in range(RING_N):
        a = RING_PHASE + 2 * math.pi * k / RING_N
        via(pcb, net, cx + RING_R * math.cos(a), cy + RING_R * math.sin(a), RING_DRILL)
    pad = (RING_PAD, RING_PAD)
    reach = RING_DISC + SPARE_GAP + SPARE_PAD / 2
    terminal(pcb, "J35", net, (cx, cy), pad, "validation_pad_r1", +1,
             round_pad=True, spare_at=reach)
    terminal(pcb, "J36", net, (cx, cy), pad, "validation_pad_r1", -1,
             round_pad=True, layer=BOTTOM, spare_at=reach)
    label(pcb, net, (cx - RING_DISC, cy + RING_DISC + 0.6))


def rim_terminal(pcb: PcbDocBuilder, designator: str, net: str, layer: PcbLayer,
                 outward: int) -> None:
    """A part whose pad 1 is a ring round the pair's disc: an Altium custom
    pad, its copper a region with a hole, from ``PAIR_DISC - PAIR_RIM`` to
    ``PAIR_DISC + PAIR_RIM``. Its anchor sits on the ring on the ``outward``
    side, and pad 2 (no net) just outside it."""
    cx, cy = PAIR_AT
    anchor = (cx + outward * PAIR_DISC, cy)
    side = "TOP" if layer == TOP else "BOTTOM"
    index = pcb.add_component(
        designator=designator, footprint="validation_ring_pad",
        position_mils=mils(*anchor), layer=side, comment_on=False,
        description="Validation terminal")

    def local(r: float):
        return [((x - anchor[0]) * MIL, (y - anchor[1]) * MIL)
                for x, y in circle(cx, cy, r)]

    pcb.add_custom_pad(designator="1", position_mils=mils(*anchor),
                       outline_points_mils=local(PAIR_DISC + PAIR_RIM),
                       hole_points_mils=[local(PAIR_DISC - PAIR_RIM)],
                       layer=layer, net=net, component_index=index)
    spare_x = cx + outward * (PAIR_DISC + PAIR_RIM + SPARE_GAP + SPARE_PAD / 2)
    pcb.add_pad(designator="2", position_mils=mils(spare_x, cy),
                width_mils=SPARE_PAD * MIL, height_mils=SPARE_PAD * MIL,
                layer=layer, shape="round", component_index=index)
    pcb.add_component_texts(index)


def add_via_pair(pcb: PcbDocBuilder) -> None:
    """A 0.2 mm and a 0.5 mm via 6 mm apart between two 10.5 mm radius discs,
    fed by a ring pad round the rim on Top and collected by one on Bottom.
    Inside the pads' inner edge (10 mm) the disc is the code-built case's."""
    net = "P1V_VIA_PAIR"
    cx, cy = PAIR_AT
    pcb.add_net(net)
    disc = [mils(*p) for p in circle(cx, cy, PAIR_DISC)]
    for layer in (TOP, BOTTOM):
        pcb.add_region(outline_points_mils=disc, layer=layer, net=net)
    for sign, drill in zip((-1, +1), PAIR_DRILLS):
        via(pcb, net, cx + sign * PAIR_OFFSET, cy, drill)
    rim_terminal(pcb, "J37", net, TOP, +1)
    rim_terminal(pcb, "J38", net, BOTTOM, -1)
    label(pcb, net, (cx - PAIR_DISC, cy + PAIR_DISC + PAIR_RIM + 0.6))


def add_via_ladder(pcb: PcbDocBuilder) -> None:
    """Two 1 mm strips, one on Top and one on Bottom, that overlap over a
    row of eight vias at a 2.5 mm pitch; fed at the left end of the Top
    strip and collected at the right end of the Bottom one."""
    net = "P1V_VIA_LADDER"
    x0, y0 = LADDER_AT
    n, pitch, width = LADDER_N, LADDER_PITCH, LADDER_WIDTH
    first = LADDER_LEAD
    last = first + (n - 1) * pitch
    total = last + LADDER_LEAD
    pcb.add_net(net)
    for layer, a, b in ((TOP, 0.0, last + pitch), (BOTTOM, first - pitch, total)):
        pcb.add_region(outline_points_mils=[mils(x0 + x, y0 + y) for x, y in (
            (a, 0.0), (b, 0.0), (b, width), (a, width))], layer=layer, net=net)
    for k in range(n):
        via(pcb, net, x0 + first + k * pitch, y0 + width / 2, LADDER_DRILL)
    pad = (LADDER_PAD, width)
    terminal(pcb, "J39", net, (x0 + LADDER_PAD / 2, y0 + width / 2), pad,
             "validation_pad_1x1", -1)
    terminal(pcb, "J40", net, (x0 + total - LADDER_PAD / 2, y0 + width / 2), pad,
             "validation_pad_1x1", +1, layer=BOTTOM)
    label(pcb, net, (x0, y0 + width + 0.6))


def add_to_board(path: Path) -> None:
    pcb = PcbDocBuilder.from_bytes(path.read_bytes(), filename=path.name)
    if any(str(n.name).upper() == "P1V_HATCH" for n in pcb.nets):
        raise SystemExit(f"{path.name} already has the validation structures")
    random.seed("Sandbox validation structures")    # as in add_to_schematic
    label(pcb, "VALIDATION", (50.0, 52.0))
    add_hatch(pcb)
    add_hole(pcb)
    add_neck(pcb)
    add_vdp(pcb)
    grow_board(pcb)
    label(pcb, "VALIDATION", VIAS_LABEL_AT)
    add_via_ring(pcb)
    add_via_pair(pcb)
    add_via_ladder(pcb)
    pcb.save(path)


# The schematic: each pair like J25 and J26, one row down the second column.
PAIRS = (("J27", "J28", "P1V_HATCH"), ("J29", "J30", "P1V_HOLE"),
         ("J31", "J32", "P1V_NECK"), ("J33", "J34", "P1V_VDP"),
         ("J35", "J36", "P1V_VIA_RING"), ("J37", "J38", "P1V_VIA_PAIR"),
         ("J39", "J40", "P1V_VIA_LADDER"))


NOTES = {
    "P1V_HATCH": "Hatched pour\n0.2mm tracks, 0.6mm pitch\n1A load",
    "P1V_HOLE": "20mm pour, 2mm round hole\n1A load",
    "P1V_NECK": "10mm strip, 2mm neck\n1A load",
    "P1V_VDP": "van der Pauw square\n1A load",
    "P1V_VIA_RING": "Six 0.3mm vias on a ring\nTop to Bottom\n1A load",
    "P1V_VIA_PAIR": "0.2mm and 0.5mm vias\nin parallel\n1A load",
    "P1V_VIA_LADDER": "Ladder of eight 0.3mm vias\nTop to Bottom\n1A load",
}
ROW, TOP_ROW = 100, 1400       # the pitch of the rows, and the row of J25/J26


def _copy(record, **changes):
    """A new schematic object like ``record``, with its own identity."""
    new = type(record)()
    new.parse_from_record(dict(record.serialize_to_record()))
    new.unique_id = None
    for name, value in changes.items():
        setattr(new, name, value)
    return new


def _at(point, x: int, y: int):
    return type(point)(x=x, y=y, x_frac=0, y_frac=0)


def _down(point, dy: int):
    return type(point)(x=point.x, y=point.y - dy, x_frac=point.x_frac,
                       y_frac=point.y_frac)


def add_to_schematic(path: Path, library: Path) -> None:
    sch = AltiumSchDoc(path)
    if sch.get_component("J27") is not None:
        raise SystemExit(f"{path.name} already has the validation parts")
    # altium_monkey draws each new object's unique ID from ``random``: seeded,
    # every run writes the same file.
    random.seed("Sandbox validation structures")
    # The row to copy: of J25/J26's, the wire between the two pin 1s, the
    # net label and the note. Pin 2 of the new parts stays unconnected.
    def in_row(obj) -> bool:
        points = list(getattr(obj, "points", None) or [])
        location = getattr(obj, "location", None)
        if location is not None and not points:
            points = [location]
        return bool(points) and all(
            950 <= p.x <= 1600 and TOP_ROW - 60 <= p.y <= TOP_ROW + 20 for p in points)

    kinds = ("AltiumSchWire", "AltiumSchNetLabel", "AltiumSchTextFrame")
    row = [o for o in sch.all_objects if type(o).__name__ in kinds and in_row(o)
           and not (type(o).__name__ == "AltiumSchWire" and len(o.points) != 4)]
    for n, (source, sink, net) in enumerate(PAIRS, start=1):
        dy = n * ROW
        y = TOP_ROW - dy
        for designator, x, mirrored, role in ((source, 1020, True, "SOURCE"),
                                              (sink, 1270, False, "SINK")):
            # Placement is in mils; the sheet's own coordinates are 10 mil.
            part = sch.add_component_from_library(
                library, "test_conn", designator, 10 * x, 10 * y, is_mirrored=mirrored)
            # As the sheet's other parts: no path on this machine.
            part.library_path = "*"
            # The library symbol brings its own PDN parameters: drop them
            # and give the part exactly the ones it needs.
            for child in list(part.children):
                if str(getattr(child, "name", "")).upper().startswith("PDN"):
                    sch.remove_object(child)
            part.add_parameter("PDN_ROLE", role)
            part.add_parameter("PDN_V" if role == "SOURCE" else "PDN_I", "1")
            part.add_parameter("PDN_NET", net)
            # Texts sit where they do on the other parts of the column.
            for child in part.children:
                name = str(getattr(child, "name", ""))
                if name.upper().startswith("PDN"):
                    child.location = _at(child.location, x - 21, y - 51)
                elif name in ("Designator", "Comment"):
                    child.location = _at(child.location, x - 21 if mirrored else x - 1,
                                         y + 1 if name == "Designator" else y - 41)
        for obj in row:
            kind = type(obj).__name__
            if kind == "AltiumSchWire":
                sch.add_object(_copy(obj, points=[_down(p, dy) for p in obj.points]))
            elif kind == "AltiumSchNetLabel":
                sch.add_object(_copy(obj, location=_down(obj.location, dy), text=net))
            else:
                sch.add_object(_copy(obj, location=_down(obj.location, dy),
                                     corner=_down(obj.corner, dy), text=NOTES[net]))
    sch.save(path)


def main(argv: list[str]) -> int:
    folder = Path(argv[1]) if len(argv) > 1 else (
        Path(__file__).resolve().parent.parent / "ExampleDesigns" / "Sandbox")
    add_to_board(folder / "Sandbox.PcbDoc")
    if "--board-only" not in argv:
        add_to_schematic(folder / "Main.SchDoc", folder / "Sandbox.SCHLIB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

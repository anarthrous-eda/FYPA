"""Altium custom pads: a small anchor pad whose copper is a region tied to it.
The pad's copper must come from that region, not from the anchor's size."""
from __future__ import annotations

import pytest

from fypa.altium.extract import Pt2D, RawPad
from fypa.altium_geometry import MULTI_LAYER_PAD_LAYER_ID, _pad_polygon

ANCHOR_MM = 0.0254   # 1 mil, as Altium makes a custom pad's anchor


def _rect(cx: float, cy: float, w: float, h: float) -> tuple[Pt2D, ...]:
    return (Pt2D(cx - w / 2, cy - h / 2), Pt2D(cx + w / 2, cy - h / 2),
            Pt2D(cx + w / 2, cy + h / 2), Pt2D(cx - w / 2, cy + h / 2))


def _custom_pad(cx: float, cy: float, w: float, h: float, layer_id: int = 1,
                outline_layers: tuple[int, ...] = (1,)) -> RawPad:
    th = layer_id == MULTI_LAYER_PAD_LAYER_ID
    return RawPad(
        center=Pt2D(cx, cy), width_mm=ANCHOR_MM, height_mm=ANCHOR_MM, hole_mm=0.0,
        shape=1, rotation_deg=0.0, layer_id=layer_id, net_index=-1, designator="1",
        component_index=0, is_through_hole=th, is_smt=not th,
        custom_outlines=tuple((lid, _rect(cx, cy, w, h), ()) for lid in outline_layers))


def test_custom_pad_takes_its_region_outline():
    pad = _custom_pad(10.0, 5.0, 2.0, 1.5)
    g = _pad_polygon(pad, 1)
    assert g.area == pytest.approx(3.0)
    assert g.bounds == pytest.approx((9.0, 4.25, 11.0, 5.75))
    assert _pad_polygon(pad, None).area == pytest.approx(3.0)


def test_custom_pad_without_outline_on_a_layer_keeps_its_anchor():
    pad = _custom_pad(0.0, 0.0, 2.0, 2.0, layer_id=MULTI_LAYER_PAD_LAYER_ID,
                      outline_layers=(1,))
    assert _pad_polygon(pad, 1).area == pytest.approx(4.0)
    assert _pad_polygon(pad, None).area == pytest.approx(4.0)   # the top for a TH pad
    assert _pad_polygon(pad, 32).area < 1e-3


def test_custom_pad_outline_read_from_a_pcbdoc(tmp_path):
    from altium_monkey.altium_pcbdoc import AltiumPcbDoc

    from fypa.altium.extract import _extract_pads

    doc = AltiumPcbDoc()
    doc.add_custom_pad(designator="1", position_mils=(1000, 1000),
                       outline_points_mils=[(-60, -30), (60, -30), (60, 30), (-60, 30)])
    path = tmp_path / "custom_pad.PcbDoc"
    doc.save(path)
    (pad,) = _extract_pads(AltiumPcbDoc.from_file(path), 0.0, 0.0)
    assert pad.width_mm == pytest.approx(ANCHOR_MM)
    assert [lid for lid, _o, _h in pad.custom_outlines] == [1]
    g = _pad_polygon(pad, 1)
    assert g.area == pytest.approx(120 * 60 * 0.0254 ** 2, rel=1e-3)
    assert g.centroid.x == pytest.approx(1000 * 0.0254, abs=1e-3)


def _project(pads):
    """A bare project of one part, D1, with *pads*."""
    from pathlib import Path

    from fypa.altium.extract import ExtractedProject, RawPcbComponent

    board = Path("board.PcbDoc")
    part = RawPcbComponent(designator="D1", center=Pt2D(0.0, 0.0), rotation_deg=0.0,
                           layer_name="TOP", footprint="LED", parameters={})
    return ExtractedProject(
        prjpcb_path=board, pcbdoc_path=board, tracks=(), arcs=(), vias=(), pads=tuple(pads),
        regions=(), shape_based_regions=(), fills=(), pcb_components=(part,), nets=(),
        stackup=(), sch_components=(), compiled_netlist=None, board_origin_mm=Pt2D(0.0, 0.0))


def test_part_outline_is_drawn_from_the_custom_pads_not_their_anchors():
    # The LED of FYTA's issue 1: both pads custom, their anchors on one line.
    from fypa.altium.loader import _build_overlay_records

    pads = [_custom_pad(0.0, 0.8, 1.6, 0.9), _custom_pad(0.0, -0.9, 2.6, 1.8)]
    (part,) = _build_overlay_records(_project(pads), lambda i: "")["components"]
    assert part["bbox"] == pytest.approx([-1.3, -1.8, 1.3, 1.25])


def test_custom_pad_size_is_its_outlines():
    from dataclasses import replace

    from fypa.altium_geometry import custom_pad_size

    pad = _custom_pad(10.0, 5.0, 2.0, 1.5)
    assert custom_pad_size(pad) == pytest.approx((2.0, 1.5))
    # Along the pad's own axes, as an ordinary pad's width and height are.
    assert custom_pad_size(replace(pad, rotation_deg=90.0)) == pytest.approx((1.5, 2.0))
    assert custom_pad_size(replace(pad, custom_outlines=())) is None


# --- KiCad custom pads: an anchor with primitives drawn on it ----------------
_KICAD_LED = """(kicad_pcb (version 20241229) (net 0 "") (net 1 "A") (net 2 "K")
 (general (thickness 1.6))
 (layers (0 "F.Cu" signal) (2 "B.Cu" signal) (25 "Edge.Cuts" user))
 (footprint "t:LED" (layer "F.Cu") (at 10 10 %(turn)s)
  (property "Reference" "D1" (at 0 0) (layer "F.SilkS"))
  (pad "1" %(kind)s custom (at 0 -0.8 %(turn)s) (size 0.1 0.1) %(layers)s
   (options (clearance outline) (anchor rect))
   (primitives (gr_poly (pts (xy -0.8 -0.45) (xy 0.8 -0.45) (xy 0.8 0.45) (xy -0.8 0.45))
    (width %(width)s) (fill yes))) (net 1 "A"))
  (pad "2" smd rect (at 0 0.9 %(turn)s) (size 2.6 1.8) (layers "F.Cu") (net 2 "K"))))"""


def _kicad_led(tmp_path, *, turn=0, width=0, through=False):
    from fypa.kicad.extract import extract_kicad_project

    path = tmp_path / "led.kicad_pcb"
    path.write_text(_KICAD_LED % {
        "turn": turn, "width": width, "kind": "thru_hole" if through else "smd",
        "layers": '(drill 0.05) (layers "*.Cu")' if through else '(layers "F.Cu")'},
        encoding="utf-8")
    return extract_kicad_project(path)


def test_kicad_custom_pad_is_its_anchor_and_primitives(tmp_path):
    pad = _kicad_led(tmp_path).pads[0]
    assert pad.width_mm == pytest.approx(0.1)             # the record keeps the anchor
    g = _pad_polygon(pad, 1)
    assert g.area == pytest.approx(1.6 * 0.9)
    assert g.bounds == pytest.approx((9.2, -9.65, 10.8, -8.75))      # Y up


def test_kicad_custom_pad_takes_its_primitives_line_width(tmp_path):
    g = _pad_polygon(_kicad_led(tmp_path, width=0.2).pads[0], 1)
    assert g.bounds == pytest.approx((9.1, -9.75, 10.9, -8.65))


def test_kicad_custom_pad_turns_with_its_part(tmp_path):
    g = _pad_polygon(_kicad_led(tmp_path, turn=90).pads[0], 1)
    x0, y0, x1, y1 = g.bounds
    assert (x1 - x0, y1 - y0) == pytest.approx((0.9, 1.6))


def test_kicad_through_hole_custom_pad_has_its_outline_on_every_layer(tmp_path):
    pad = _kicad_led(tmp_path, through=True).pads[0]
    assert [lid for lid, _o, _h in pad.custom_outlines] == [1, 32]
    assert _pad_polygon(pad, 32).area == pytest.approx(1.6 * 0.9)


def test_kicad_custom_pad_outline_matches_the_copper_drawn_for_it(tmp_path):
    # The pad and its primitives are one shape: together they are no larger.
    import shapely
    from fypa.altium_geometry import _track_polygon

    proj = _kicad_led(tmp_path, turn=30, width=0.2)
    copper = shapely.union_all(
        [_track_polygon(t) for t in proj.tracks]
        + [shapely.Polygon([(v.pos.x, v.pos.y) for v in r.outline])
           for r in proj.shape_based_regions])
    pad = _pad_polygon(proj.pads[0], 1)
    assert shapely.symmetric_difference(pad, copper).area < 1e-9

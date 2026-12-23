"""Plane connection styles (issue #64): a via or through pad joins an internal
plane of its own net as its PlaneConnect rule says. Direct leaves the plane
solid, Relief cuts an air gap bridged by spokes, NoConnect cuts an antipad.

Before, every same-net hole got a relief from the rule's DEFAULT settings, so
a board whose rule made vias Direct ("Relief for pads, Direct for vias")
showed and solved its stitching vias as 4-spoke reliefs.
"""
from __future__ import annotations

import math
from pathlib import Path
from types import SimpleNamespace

import pytest
import shapely.geometry as sg

from fypa.altium.extract import (
    PLANE_CONNECT_DIRECT,
    PLANE_CONNECT_NONE,
    PLANE_CONNECT_RELIEF,
    PLANE_CONNECT_UNKNOWN,
    ExtractedProject,
    Pt2D,
    RawNet,
    RawPad,
    RawStackupLayer,
    RawVia,
    _board_wide_rule,
    _PlaneConnectResolver,
)
from fypa.altium_geometry import build_net_layer_shapes, clear_net_layer_bucket_cache
from tests.plane_connect_boards import (
    ALL_CASES_ROWS,
    ALL_CASES_X_MILS,
    GND_PLANE,
    P1V_PLANE,
    PAD_F_MILS,
    ROW_C_RELIEF,
    SANDBOX_PCB,
    VIA_ARRAY_MILS,
    make_all_cases_board,
    make_board,
)

GND, SIG = 0, 1
PLANE = 39
CLEARANCE, AIR_GAP, CONDUCTOR, EXPANSION = 0.5, 0.25, 0.2, 0.508
VIA_D, HOLE_D = 0.6, 0.3
HOLE_R = HOLE_D / 2
# Altium grows a plane's relief and antipad from the DRILL, not the via's
# outer diameter: the relief keeps the drill + expansion as copper and cuts
# its air gap beyond; an antipad is the drill + clearance.
CORE_R = HOLE_R + EXPANSION
GAP_MID = CORE_R + AIR_GAP / 2


# --- plane sheet geometry -----------------------------------------------------

def _rect(x0, y0, x1, y1):
    return tuple(Pt2D(x, y) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1)))


def _proj(*vias: RawVia, pads: tuple[RawPad, ...] = ()) -> ExtractedProject:
    stackup = (
        RawStackupLayer(layer_id=1, name="Top", copper_thickness_mm=0.035,
                        dielectric_thickness_mm=0.2, next_layer_id=PLANE,
                        is_plane=False, plane_net_name=None, mech_enabled=True),
        RawStackupLayer(layer_id=PLANE, name="GND", copper_thickness_mm=0.035,
                        dielectric_thickness_mm=0.2, next_layer_id=32,
                        is_plane=True, plane_net_name="GND", mech_enabled=True),
        RawStackupLayer(layer_id=32, name="Bottom", copper_thickness_mm=0.035,
                        dielectric_thickness_mm=0.0, next_layer_id=0,
                        is_plane=False, plane_net_name=None, mech_enabled=True),
    )
    return ExtractedProject(
        prjpcb_path=Path("t.PrjPcb"), pcbdoc_path=Path("t.PcbDoc"),
        tracks=(), arcs=(), vias=vias, pads=pads, regions=(),
        shape_based_regions=(), fills=(), pcb_components=(),
        nets=(RawNet("GND"), RawNet("SIG")), stackup=stackup, sch_components=(),
        board_outline=_rect(0, 0, 20, 10),
        plane_clearance_mm=CLEARANCE, plane_relief_air_gap_mm=AIR_GAP,
        plane_relief_conductor_width_mm=CONDUCTOR, plane_relief_entries=4,
        plane_relief_expansion_mm=EXPANSION,
    )


def _via(x: float, net: int = GND, **plane) -> RawVia:
    return RawVia(Pt2D(x, 5.0), VIA_D, HOLE_D, 1, 32, net, **plane)


def _pad(x: float, size: float, hole: float, net: int = GND, **kw) -> RawPad:
    return RawPad(center=Pt2D(x, 5.0), width_mm=size, height_mm=size, hole_mm=hole,
                  shape=1, rotation_deg=0.0, layer_id=74, net_index=net,
                  designator="1", component_index=-1, is_through_hole=True,
                  is_smt=False, **kw)


def _plane_shapes(proj: ExtractedProject):
    clear_net_layer_bucket_cache()
    shapes = build_net_layer_shapes(proj, proj.enabled_copper_layer_ids(),
                                    include_vias=True)
    return {net: g for (lid, net), g in shapes.items() if lid == PLANE}


def _plane_sheet(proj: ExtractedProject):
    return _plane_shapes(proj)[GND]


def _at(sheet, x: float, dist: float, deg: float = 0.0) -> bool:
    a = math.radians(deg)
    return sheet.covers(sg.Point(x + dist * math.cos(a), 5.0 + dist * math.sin(a)))


def test_direct_via_joins_the_plane_solid():
    sheet = _plane_sheet(_proj(_via(5.0, plane_connect=PLANE_CONNECT_DIRECT)))
    for dist in (HOLE_R, CORE_R, GAP_MID, CORE_R + AIR_GAP + 0.1):
        for deg in (0, 45, 90, 135, 180):
            assert _at(sheet, 5.0, dist, deg)


def test_relief_matches_altiums_film():
    sheet = _plane_sheet(_proj(_via(5.0, plane_connect=PLANE_CONNECT_RELIEF)))
    # The drill grown by the expansion stays copper round the barrel ...
    assert all(_at(sheet, 5.0, d, 0) for d in (0.0, HOLE_R, CORE_R - 0.02))
    # ... the air gap beyond it is cut, but for spokes at 45 / 135 degrees ...
    assert not _at(sheet, 5.0, GAP_MID, 0)
    assert not _at(sheet, 5.0, GAP_MID, 90)
    assert all(_at(sheet, 5.0, GAP_MID, d) for d in (45, 135, 225, 315))
    # ... and the plane resumes past the gap.
    assert _at(sheet, 5.0, CORE_R + AIR_GAP + 0.02, 0)


def test_relief_takes_its_own_values():
    via = _via(5.0, plane_connect=PLANE_CONNECT_RELIEF, plane_relief_air_gap_mm=0.6,
               plane_relief_entries=2, plane_relief_expansion_mm=0.2)
    sheet = _plane_sheet(_proj(via))
    core = HOLE_R + 0.2
    assert _at(sheet, 5.0, core - 0.02, 0)
    assert not _at(sheet, 5.0, core + 0.55, 0)        # the 0.6 mm gap
    # Two entries: one conductor through the centre at 45 degrees.
    assert _at(sheet, 5.0, core + 0.3, 45) and _at(sheet, 5.0, core + 0.3, 225)
    assert not _at(sheet, 5.0, core + 0.3, 135)


def test_noconnect_and_foreign_vias_get_a_drill_antipad():
    for via in (_via(5.0, plane_connect=PLANE_CONNECT_NONE),
                _via(5.0, net=SIG, plane_connect=PLANE_CONNECT_DIRECT)):
        shapes = _plane_shapes(_proj(via))
        sheet = shapes[GND]
        for deg in (0, 45, 90):
            assert not _at(sheet, 5.0, HOLE_R + CLEARANCE - 0.02, deg)
            assert _at(sheet, 5.0, HOLE_R + CLEARANCE + 0.02, deg)
        # A negative plane has no via copper: the barrel just passes through.
        assert SIG not in shapes
        assert not _at(sheet, 5.0, 0.0)


def test_unknown_style_gets_the_board_wide_relief():
    assert _via(5.0).plane_connect == PLANE_CONNECT_UNKNOWN
    sheet = _plane_sheet(_proj(_via(5.0)))
    assert not _at(sheet, 5.0, GAP_MID, 0)
    assert _at(sheet, 5.0, GAP_MID, 45)
    assert _at(sheet, 5.0, HOLE_R, 0)


def test_large_pad_does_not_bridge_its_relief():
    # A 3 mm pad on a 1 mm drill: its copper would reach past the relief's
    # air gap (0.5 + 0.508 .. 1.262 mm), but a negative plane has no pad.
    pad = _pad(5.0, 3.0, 1.0, plane_connect=PLANE_CONNECT_RELIEF)
    sheet = _plane_sheet(_proj(pads=(pad,)))
    gap_mid = 0.5 + EXPANSION + AIR_GAP / 2
    assert not _at(sheet, 5.0, gap_mid, 0)
    assert _at(sheet, 5.0, gap_mid, 45)


def test_slot_relief_follows_the_slot():
    # A 2 x 0.8 mm slot along x: the void is a capsule, the spokes leave the
    # cap centres (x = 4.4 and 5.6) at 45 degrees to the axis.
    pad = _pad(5.0, 3.0, 0.8, plane_connect=PLANE_CONNECT_RELIEF, hole_shape=2,
               slot_length_mm=2.0)
    sheet = _plane_sheet(_proj(pads=(pad,)))
    gap_mid = 0.4 + EXPANSION + AIR_GAP / 2
    assert _at(sheet, 5.0, 0.0)                                   # core
    assert not sheet.covers(sg.Point(5.0, 5.0 + gap_mid))         # gap, side
    assert not sheet.covers(sg.Point(5.6 + gap_mid, 5.0))         # gap, end
    d = gap_mid / math.sqrt(2)
    assert sheet.covers(sg.Point(5.6 + d, 5.0 + d))               # spoke, front cap
    assert sheet.covers(sg.Point(4.4 - d, 5.0 - d))               # spoke, back cap


# --- saved values vs the rule --------------------------------------------------

def _saved_via(style: int, style_current: bool, relief_current: bool,
               rest_current: bool = True):
    return SimpleNamespace(
        plane_connect_style=style, cache_valid_60=int(style_current),
        **{f"cache_valid_{i}": int(relief_current) for i in (61, 62, 63)},
        cache_valid_64=int(relief_current and rest_current),
        cache_valid_67=int(rest_current),
        thermal_relief_airgap=150_000, thermal_relief_conductorcount=2,
        thermal_relief_conductorwidth=120_000,
        power_plane_relief_expansion=100_000, power_plane_clearance=70_000)


class _Resolver(_PlaneConnectResolver):
    """A resolver whose rule always says Relief, 10 mil, 4 spokes, 20 mil
    expansion and 20 mil clearance."""

    def __init__(self):
        super().__init__(pcb=None)
        self.rule_calls = 0

    def _rule(self, primitive):
        self.rule_calls += 1
        return {"style": PLANE_CONNECT_RELIEF, "relief": (0.254, 0.254, 4),
                "expansion": 0.508, "clearance": 0.508}


def test_current_saved_values_are_taken_as_saved():
    r = _Resolver()
    got = r.resolve(_saved_via(2, True, True), is_via=True)
    assert got["plane_connect"] == PLANE_CONNECT_DIRECT
    assert got["plane_relief_air_gap_mm"] == pytest.approx(15 * 0.0254)
    assert got["plane_relief_conductor_mm"] == pytest.approx(12 * 0.0254)
    assert got["plane_relief_entries"] == 2
    assert got["plane_relief_expansion_mm"] == pytest.approx(10 * 0.0254)
    assert got["plane_clearance_mm"] == pytest.approx(7 * 0.0254)
    assert r.rule_calls == 0


def test_stale_saved_value_falls_back_to_the_rule():
    # As one real board saved 22 000 vias: NoConnect, marked stale.
    r = _Resolver()
    got = r.resolve(_saved_via(0, False, True), is_via=True)
    assert got["plane_connect"] == PLANE_CONNECT_RELIEF
    assert got["plane_relief_entries"] == 2          # the relief was current
    assert got["plane_clearance_mm"] == pytest.approx(7 * 0.0254)
    assert r.rule_calls == 1


def test_stale_relief_values_come_from_the_rule():
    r = _Resolver()
    got = r.resolve(_saved_via(1, True, False, rest_current=False), is_via=True)
    assert got["plane_connect"] == PLANE_CONNECT_RELIEF
    assert got["plane_relief_air_gap_mm"] == pytest.approx(0.254)
    assert got["plane_relief_entries"] == 4
    assert got["plane_relief_expansion_mm"] == pytest.approx(0.508)
    assert got["plane_clearance_mm"] == pytest.approx(0.508)


def test_unusable_rule_leaves_the_hole_unknown():
    class Broken(_PlaneConnectResolver):
        def _rule(self, primitive):
            return None
    got = Broken(pcb=None).resolve(_saved_via(0, False, False, False), is_via=True)
    assert got == {}


def test_board_wide_rule_is_the_whole_board_one():
    via_rule = SimpleNamespace(enabled=True, rule_kind="PlaneConnect",
                               priority=1, scope1_expression="IsVia")
    all_rule = SimpleNamespace(enabled=True, rule_kind="PlaneConnect",
                               priority=2, scope1_expression="All")
    off_rule = SimpleNamespace(enabled=False, rule_kind="PlaneConnect",
                               priority=1, scope1_expression="All")
    assert _board_wide_rule([via_rule, off_rule, all_rule], "PlaneConnect") is all_rule
    assert _board_wide_rule([via_rule], "PlaneConnect") is via_rule
    assert _board_wide_rule([off_rule], "PlaneConnect") is None


# --- What-If vias ---------------------------------------------------------------

def test_added_via_joins_planes_as_the_board_vias_do():
    from fypa.whatif_vias import AddedVia, resolve_added_vias

    proj = _proj(_via(2.0, plane_connect=PLANE_CONNECT_DIRECT),
                 _via(4.0, plane_connect=PLANE_CONNECT_DIRECT),
                 _via(6.0, net=SIG, plane_connect=PLANE_CONNECT_RELIEF,
                      plane_relief_entries=2))
    added = [AddedVia(x_mm=8.0, y_mm=5.0, net="GND", diameter_mm=0.6,
                      hole_diameter_mm=0.3, layer_start=1, layer_end=32),
             AddedVia(x_mm=9.0, y_mm=5.0, net="SIG", diameter_mm=0.6,
                      hole_diameter_mm=0.3, layer_start=1, layer_end=32)]
    raw, warnings = resolve_added_vias(proj, added)
    assert not warnings
    assert raw[0].plane_connect == PLANE_CONNECT_DIRECT
    assert raw[1].plane_connect == PLANE_CONNECT_RELIEF
    assert raw[1].plane_relief_entries == 2


# --- Sandbox-derived Altium boards ------------------------------------------------

BOARDS = [(mode, current) for mode in ("advanced", "scoped") for current in (True, False)]


@pytest.fixture(scope="module")
def boards(tmp_path_factory):
    out = tmp_path_factory.mktemp("plane_connect")
    return {(mode, current): make_board(
        out / f"{mode}_{current}.PcbDoc", mode=mode, current=current)
        for mode, current in BOARDS}


@pytest.mark.skipif(not SANDBOX_PCB.exists(), reason="Sandbox example not present")
@pytest.mark.parametrize(("mode", "current"), BOARDS)
def test_relief_for_pads_direct_for_vias(boards, mode, current):
    from fypa.altium.extract import extract_project

    proj = extract_project(boards[(mode, current)], cache_dir=None)
    gnd = [n.name for n in proj.nets].index("GND")
    assert {v.plane_connect for v in proj.vias} == {PLANE_CONNECT_DIRECT}
    assert {p.plane_connect for p in proj.pads if p.is_through_hole} == {
        PLANE_CONNECT_RELIEF}

    clear_net_layer_bucket_cache()
    shapes = build_net_layer_shapes(proj, proj.enabled_copper_layer_ids(),
                                    include_vias=True)
    sheet = shapes[(GND_PLANE, gnd)]
    gap = proj.plane_relief_air_gap_mm
    array = {(round(x * 0.0254, 4), round(y * 0.0254, 4)) for x, y in VIA_ARRAY_MILS}
    stitching = [v for v in proj.vias
                 if (round(v.center.x, 4), round(v.center.y, 4)) in array]
    assert len(stitching) == len(VIA_ARRAY_MILS)
    for v in stitching:
        edge = v.diameter_mm / 2 + gap / 2
        for deg in (0, 90):
            a = math.radians(deg)
            assert sheet.covers(sg.Point(v.center.x + edge * math.cos(a),
                                         v.center.y + edge * math.sin(a)))
    for p in proj.pads:
        if not (p.is_through_hole and p.net_index == gnd):
            continue
        # Altium's relief: drill + expansion kept, the air gap beyond cut.
        edge = p.hole_mm / 2 + p.plane_relief_expansion_mm + gap / 2
        assert not sheet.covers(sg.Point(p.center.x + edge, p.center.y))
        d = edge / math.sqrt(2)
        assert sheet.covers(sg.Point(p.center.x + d, p.center.y + d))


_STYLES = {"direct": PLANE_CONNECT_DIRECT, "relief": PLANE_CONNECT_RELIEF,
           "noconnect": PLANE_CONNECT_NONE}
MIL = 0.0254


def _near(items, x_mils: float, y_mils: float):
    return next(o for o in items
                if abs(o.center.x - x_mils * MIL) < 2 * MIL
                and abs(o.center.y - y_mils * MIL) < 2 * MIL)


def _ring(sheet, o, dist: float, degrees) -> str:
    """``#`` where ``sheet`` has copper ``dist`` mm from ``o``'s centre, at
    each angle, else ``.``."""
    out = ""
    for deg in degrees:
        a = math.radians(deg)
        pt = sg.Point(o.center.x + dist * math.cos(a), o.center.y + dist * math.sin(a))
        out += "#" if sheet.covers(pt) else "."
    return out


def _altium_plane_copper(board: Path, plane_number: int):
    """altium_monkey's positive copper of the board's ``plane_number``th
    internal plane, as its Gerber-accurate plane film cuts it, in mm."""
    import shapely.affinity
    from altium_monkey.altium_pcbdoc import AltiumPcbDoc
    from altium_monkey.fab.view import pcb_fab_view as fv
    from altium_monkey.geom import GeomAffine2D
    from shapely.ops import unary_union

    layer = AltiumPcbDoc.from_file(board).fab().view().layer(
        f"PLANE{plane_number}COPPER")
    items = [*layer.areas, *(layer.strokes if isinstance(layer.strokes, tuple) else ())]
    nm = unary_union([fv._placed_area_shape(i.shape, GeomAffine2D.identity())
                      for i in items])
    return shapely.affinity.scale(nm, 1e-6, 1e-6, origin=(0, 0))


def _hausdorff(a, b, parts=20):
    """``shapely.hausdorff_distance(a, b, densify=1 / parts)`` of two sets of
    lines, with the distances looked up in an index: that one compares every
    point with every segment, which takes 10 s for a plane."""
    import numpy as np
    import shapely

    worst = 0.0
    for lines, other in ((a, b), (b, a)):
        shapely.prepare(other)
        for line in shapely.get_parts(lines):
            xy = shapely.get_coordinates(line)
            steps = np.arange(parts)[:, None, None] / parts
            pts = np.vstack([(xy[:-1] + steps * np.diff(xy, axis=0)).reshape(-1, 2), xy[-1:]])
            worst = max(worst, float(shapely.distance(other, shapely.points(pts)).max()))
    return worst


def test_hausdorff_matches_shapely():
    import shapely
    from shapely.geometry import MultiLineString

    a = MultiLineString([[(0, 0), (10, 0), (10, 7)], [(3, 3), (4, 9)]])
    b = MultiLineString([[(0, 0.4), (9, 1), (10.5, 7)], [(3, 2), (4.5, 8), (6, 8)]])
    assert _hausdorff(a, b) == pytest.approx(
        shapely.hausdorff_distance(a, b, densify=0.05), abs=1e-9)


@pytest.mark.skipif(not SANDBOX_PCB.exists(), reason="Sandbox example not present")
def test_all_cases_board(tmp_path):
    from fypa.altium.extract import extract_project

    board = make_all_cases_board(tmp_path / "all_cases.PcbDoc")
    proj = extract_project(board, cache_dir=None)
    names = [n.name for n in proj.nets]
    clear_net_layer_bucket_cache()
    shapes = build_net_layer_shapes(proj, proj.enabled_copper_layer_ids(),
                                    include_vias=True)
    gnd = shapes[(GND_PLANE, names.index("GND"))]
    p1v = shapes[(P1V_PLANE, names.index("P1V_PLANE_TEST"))]
    eight = range(0, 360, 45)
    gap_c, width_c, spokes_c = ROW_C_RELIEF

    for key, row in ALL_CASES_ROWS.items():
        for x in ALL_CASES_X_MILS:
            v = _near(proj.vias, x, row["y"])
            hole_r = v.hole_diameter_mm / 2
            assert v.plane_connect == _STYLES[row["expect"]], key
            if row["expect"] == "direct":
                assert _ring(gnd, v, hole_r + 0.6, eight) == "########", key
            elif row["expect"] == "relief":
                assert v.plane_relief_air_gap_mm == pytest.approx(gap_c * MIL)
                assert v.plane_relief_conductor_mm == pytest.approx(width_c * MIL)
                assert v.plane_relief_entries == spokes_c
                core = hole_r + v.plane_relief_expansion_mm
                assert _ring(gnd, v, core - 0.02, eight) == "########", key
                # One conductor through the centre at 45 degrees.
                assert _ring(gnd, v, core + gap_c * MIL / 2, eight) == ".#...#..", key
            else:
                assert _ring(gnd, v, hole_r + v.plane_clearance_mm - 0.02,
                             eight) == "........", key
            # L2 is another net's plane: an antipad whatever the style.
            assert _ring(p1v, v, hole_r + v.plane_clearance_mm - 0.02,
                         eight) == "........", key

    pad_f = _near([p for p in proj.pads if p.is_through_hole], *PAD_F_MILS)
    assert pad_f.plane_connect == PLANE_CONNECT_DIRECT
    assert _ring(gnd, pad_f, pad_f.hole_mm / 2 + 0.6, eight) == "########"
    others = [p for p in proj.pads if p.is_through_hole and p is not pad_f
              and p.net_index == names.index("GND")]
    assert others and {p.plane_connect for p in others} == {PLANE_CONNECT_RELIEF}
    for p in others:
        mid = p.hole_mm / 2 + p.plane_relief_expansion_mm + p.plane_relief_air_gap_mm / 2
        assert _ring(gnd, p, mid, eight) == ".#.#.#.#"

    # The whole of both planes against Altium's film (altium_monkey's), to
    # within FYPA's 32-segment circles: a ~1 mm radius arc is flattened by
    # under 5 um. No other net's copper may sit on a negative plane.
    for number, (lid, plane_net) in enumerate(((P1V_PLANE, "P1V_PLANE_TEST"),
                                               (GND_PLANE, "GND")), start=1):
        assert {names[n] for (layer, n) in shapes if layer == lid} == {plane_net}
        ours = shapes[(lid, names.index(plane_net))]
        altium = _altium_plane_copper(board, number)
        assert ours.symmetric_difference(altium).area < 1.0       # of ~30 770 mm2
        assert _hausdorff(ours.boundary, altium.boundary) < 0.010

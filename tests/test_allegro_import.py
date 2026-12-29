# From FYSA (github.com/anarthrous-eda/FYSA) tests/test_allegro_import.py, itself from FYTA,
# adapted to FYPA. AGPL-3.0-or-later; see NOTICE.
"""Allegro .brd import (fypa.allegro).

Three tiers:

* without any board file: the path test and the adapter on a small board
  built in code;
* the public test boards, when the decoder's ``scripts/fetch_test_boards.py``
  has downloaded them (``ALLEGRO_BRD_TESTDATA``, or ``testdata/kicad`` in an
  ``allegro-brd-decoder`` checkout beside FYPA); skipped otherwise;
* a private board named by ``ALLEGRO_BRD_PRIVATE``; skipped when unset. Its
  tests copy it to a temporary folder and assert nothing about its content.
"""
from __future__ import annotations

import os
import shutil
import struct
from pathlib import Path

import pytest

from allegro_brd import model as m
from fypa.allegro import is_allegro_path
from fypa.allegro.extract import (
    LAYER_ID_BOTTOM,
    LAYER_ID_TOP,
    MULTI_LAYER_PAD_LAYER_ID,
    extract_allegro_project,
    layer_id_of,
    project_from_board,
)
from fypa.design_source import ALLEGRO, is_live_design_path, kind_of_path, source_kind, tool_name

REPO = Path(__file__).resolve().parent.parent


def _boards_root() -> Path | None:
    env = os.environ.get("ALLEGRO_BRD_TESTDATA")
    roots = [Path(env)] if env else [
        base / "allegro-brd-decoder" / "testdata" / "kicad"
        for base in (REPO.parent, REPO.parent.parent)]      # a branch folder is one deeper
    return next((r for r in roots if (r / "boards").is_dir()), None)


def _public(rel: str) -> Path:
    root = _boards_root()
    if root is None or not (root / "boards" / rel).is_file():
        pytest.skip("public Allegro test boards not downloaded "
                    "(allegro-brd-decoder: scripts/fetch_test_boards.py)")
    return root / "boards" / rel


# --- path detection ------------------------------------------------------------

def test_brd_is_told_from_eagle(tmp_path):
    allegro = tmp_path / "a.brd"
    allegro.write_bytes(struct.pack("<I", 0x00131503) + b"\0" * 60)
    eagle = tmp_path / "e.brd"
    eagle.write_text('<?xml version="1.0" encoding="utf-8"?>\n<eagle version="9.6">')
    assert is_allegro_path(allegro)
    assert not is_allegro_path(eagle)
    assert not is_allegro_path(tmp_path / "missing.brd")
    assert kind_of_path(allegro) == ALLEGRO
    assert is_live_design_path(allegro)
    assert not is_live_design_path(eagle)
    assert source_kind({"prjpcb_path": str(allegro)}) == ALLEGRO
    assert tool_name({"source_kind": "allegro"}) == "Allegro"


def test_layer_ids():
    assert [layer_id_of(i, 4) for i in range(4)] == [LAYER_ID_TOP, 2, 3, LAYER_ID_BOTTOM]
    assert [layer_id_of(i, 2) for i in range(2)] == [LAYER_ID_TOP, LAYER_ID_BOTTOM]


# --- a small board built in code -------------------------------------------------

def _square(x0, y0, x1, y1):
    pts = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    return m.Contour(tuple(m.Line(pts[i], pts[(i + 1) % 4]) for i in range(4)))


def _small_board():
    """Four layers, layer 1 a plane split between nets 0 (left) and 1 (right).

    A through-hole pad of net 0 sits in the left half and one of net 1 in the
    left half too (so it gets only its antipad there); a blind via spans
    layers 0-1; a clockwise arc track runs on the top.
    """
    layers = tuple(m.CopperLayer(i, name, i == 1, 0x100 if i == 1 else 0)
                   for i, name in enumerate(["TOP", "GND", "SIG", "BOTTOM"]))
    nets = (m.Net(0, "GND"), m.Net(1, "VCC"))
    pad = m.PadShape(m.CIRCLE, 1.0, 1.0)
    anti = m.PadShape(m.CIRCLE, 1.6, 1.6)
    th = m.Padstack(0, "C1D0P5", m.THROUGH, True, (0.5, 0.5), 0,
                    tuple(m.PadstackLayer(pad, anti, None) for _ in range(4)))
    via_ps = m.Padstack(1, "V01", m.THROUGH, True, (0.2, 0.2), 0,
                        tuple(m.PadstackLayer(m.PadShape(m.CIRCLE, 0.4, 0.4), anti, None)
                              for _ in range(2)))
    part = m.Part(0, "J1", "HDR2", (5.0, 5.0), 0.0, False, pads=(0, 1))
    pads = (m.Pad(0, 0, "1", 0, (3.0, 5.0), 0.0, False, 0, (0, 1, 2, 3)),
            m.Pad(1, 0, "2", 1, (4.0, 5.0), 0.0, False, 0, (0, 1, 2, 3)))
    via = m.Via(0, 1, (8.0, 5.0), 1, 0, 1, 0.2, 0.4)
    arc = m.Arc((1.0, 0.0), (0.0, 1.0), (0.0, 0.0), 1.0, True, 0.2)
    tracks = (m.TrackSegment(0, 0, m.Line((3.0, 5.0), (3.0, 8.0), 0.25)),
              m.TrackSegment(0, 1, arc))
    shapes = (m.CopperShape(1, 0, _square(0, 0, 5, 10)),
              m.CopperShape(1, 1, _square(5, 0, 10, 10)),
              m.CopperShape(2, 1, _square(6, 6, 9, 9), holes=(_square(7, 7, 8, 8),)))
    return m.Board("16.6", "", "MILS", layers, nets, (th, via_ps), (part,), pads, (via,),
                   tracks, shapes, (), _square(0, 0, 10, 10), ())


def test_a_microvia_stack_joins_where_it_passes_a_plane(tmp_path):
    """The pads at a blind or buried via's own ends are copper on a plane
    layer too, in an opening of the plane: a stack meets there."""
    from dataclasses import replace

    board = _small_board()
    (via,) = board.vias                            # at (8, 5), in the VCC half of layer 2
    gnd = replace(via, net=0)

    def unconnected(*vias):
        x = project_from_board(replace(board, vias=vias), tmp_path / "small.brd")
        return [v.unconnected_layer_ids for v in x.vias]

    # A GND stack through the VCC plane: 1-2 on 2-3.
    assert unconnected(gnd, replace(gnd, index=1, start_layer=1, end_layer=2)) == [(), ()]
    # A via that only passes the plane has no pad there: buried past it, or right through.
    assert unconnected(replace(gnd, end_layer=2), replace(gnd, end_layer=3)) == [(2,), (2,)]


def test_adapter_on_a_small_board(tmp_path):
    x = project_from_board(_small_board(), tmp_path / "small.brd")
    assert [s.layer_id for s in x.stackup] == [1, 2, 3, 32]
    assert [s.name for s in x.stackup] == ["TOP", "GND", "SIG", "BOTTOM"]
    assert not any(s.is_plane for s in x.stackup)          # planes come in as copper
    assert [n.name for n in x.nets] == ["GND", "VCC"]
    assert len(x.board_outline) == 4

    # The pads: through-hole on Multi-Layer. Pad 2 (VCC) is in the GND half of
    # the split plane, so it has no ring on layer 2; pad 1 (GND) joins it.
    p1, p2 = x.pads
    assert p1.layer_id == p2.layer_id == MULTI_LAYER_PAD_LAYER_ID
    assert p1.hole_mm == pytest.approx(0.5)
    assert all(lid != 2 for lid, *_ in p1.layer_variations)
    assert (2, 1, 0.0, 0.0, 0) in p2.layer_variations

    # The blind via keeps its span and connects to the plane half of its net.
    (v,) = x.vias
    assert (v.layer_start, v.layer_end) == (1, 2)
    assert v.unconnected_layer_ids == ()

    # The clockwise arc is swept counter-clockwise from its end to its start.
    (a,) = x.arcs
    assert (a.start_angle_deg, a.end_angle_deg) == pytest.approx((90.0, 0.0))

    # The plane: each half less the antipad of the other net's pad in it.
    import shapely.geometry as sg

    left = [r for r in x.shape_based_regions if r.layer_id == 2 and r.net_index == 0]
    assert len(left) == 1 and len(left[0].holes) == 1
    hole = sg.Polygon([(q.x, q.y) for q in left[0].holes[0]])
    assert hole.centroid.x == pytest.approx(4.0, abs=1e-3)   # around pad 2, not pad 1
    assert hole.area == pytest.approx(3.14159 * 0.8 ** 2, rel=0.01)
    sig = [r for r in x.shape_based_regions if r.layer_id == 3]
    assert len(sig) == 1 and len(sig[0].holes) == 1          # the shape's own void


def _fake_brd(*vias):
    """A decoded file whose one net carries ``(key, x, y, subclass)`` vias,
    all of padstack 0x99."""
    from types import SimpleNamespace as Ns
    net = Ns(type=0x1B, key=1, assignment=2)
    chain = Ns(type=0x04, key=2, conn_item=3)
    blocks = [Ns(type=0x33, key=k, x=x, y=y, layer_subclass=sub, padstack=0x99, net_ptr=2)
              for k, x, y, sub in vias]
    index = {2: chain, 0x99: Ns(type=0x1C, key=0x99)}
    return Ns(
        header=Ns(mm_per_unit=0.001), blocks=blocks, walk_list=lambda _name: [net],
        walk=lambda head, _tail: [chain] if head == 2 else blocks,
        get=lambda key, btype=None: (b if (b := index.get(key)) is not None
                                     and btype in (None, b.type) else None))


def test_a_mirrored_via_joins_the_layers_counted_from_the_bottom():
    from dataclasses import replace

    from fypa.allegro.extract import turn_flipped_vias
    board = _small_board()
    (via,) = board.vias
    for plain in (0x10, 0x11, 0x18):               # what vias not mirrored carry
        assert turn_flipped_vias(_fake_brd((5, 8000, 5000, plain)), board).vias == (via,)
    # Stacked at one place with the same padstack: only the mirrored one turns.
    stacked = turn_flipped_vias(_fake_brd((5, 8000, 5000, 0x10), (6, 8000, 5000, 0x30)),
                                replace(board, vias=(via, replace(via, index=1))))
    assert [(v.start_layer, v.end_layer) for v in stacked.vias] == [(0, 1), (2, 3)]
    turned = turn_flipped_vias(_fake_brd((5, 8000, 5000, 0x30)), board)
    assert [(v.start_layer, v.end_layer) for v in turned.vias] == [(2, 3)]
    # A decoder that turns them itself is not turned back.
    assert turn_flipped_vias(_fake_brd((5, 8000, 5000, 0x30)), turned).vias == turned.vias
    # Vias in some other order are left alone, with a warning.
    lost = turn_flipped_vias(_fake_brd((5, 1, 1, 0x30)), board)
    assert lost.vias == board.vias and "mirrored" in lost.warnings[-1]


# --- public boards -------------------------------------------------------------------

def test_public_two_layer_board():
    x = extract_allegro_project(_public("led_youtube/led_youtube.brd"))
    assert [s.layer_id for s in x.stackup] == [LAYER_ID_TOP, LAYER_ID_BOTTOM]
    assert len(x.pcb_components) == 5
    assert len(x.pads) == 10
    assert len(x.vias) == 1
    assert x.board_outline


def test_public_board_with_planes():
    x = extract_allegro_project(_public("CutiePi_V2_3_v166/CutiePi_V2_3.brd"))
    assert len(x.stackup) == 6
    assert len(x.pcb_components) == 313
    # Plane layers GND02 and GND05 (ids 2 and 5) carry copper regions.
    plane_ids = {r.layer_id for r in x.shape_based_regions}
    assert {2, 5} <= plane_ids
    assert all(0.01 < s.copper_thickness_mm < 0.1 for s in x.stackup)
    assert not any("default stack-up" in n for n in x.load_notes)


def test_public_board_with_mirrored_microvias():
    """Two of this board's 1-2 microvias were placed mirrored: they join 7 and 8."""
    from allegro_brd import read_board

    path = _public("ABX00162_UNOQ/20250806_UNOQ.brd")
    x = extract_allegro_project(path)
    plain = [(layer_id_of(v.start_layer, 8), layer_id_of(v.end_layer, 8))
             for v in read_board(path).vias]
    spans = [(v.layer_start, v.layer_end) for v in x.vias][:len(plain)]
    assert [(a, b) for a, b in zip(plain, spans, strict=True) if a != b] == (
        [((LAYER_ID_TOP, 2), (7, LAYER_ID_BOTTOM))] * 2)


def test_public_newer_board_is_refused():
    from fypa.allegro.extract import AllegroImportError

    with pytest.raises(AllegroImportError, match="18.1"):
        extract_allegro_project(_public("qwicc_fpc_interposer_v181/fpc_interposer.brd"))


def _with_directives(x, source: str, sink: str, p_net: str, n_net: str):
    """*x* with a 5 V source on one part and a 1 A sink on another."""
    from dataclasses import replace

    nets = {"PDN_P_NET": p_net, "PDN_N_NET": n_net}
    params = {source: {"PDN_ROLE": "SOURCE", "PDN_V": "5V", **nets},
              sink: {"PDN_ROLE": "SINK", "PDN_I": "1A", **nets}}
    return replace(x, pcb_components=tuple(
        replace(c, parameters=params.get(c.designator, {})) for c in x.pcb_components))


def test_public_board_solves(tmp_path, monkeypatch):
    """A real board from file to volts. KiCad 10's own import of this board,
    read by FYPA's KiCad importer with the same stack-up, sources and sinks,
    gives 20.08 mV and 0.37 mV (2026-12-28)."""
    import numpy as np

    from fypa.altium import loader
    from fypa.cli import _load_solution_pickle, main

    path = _public("issue25654/MIPI_Camera_Sub.brd")
    x = _with_directives(extract_allegro_project(path), "J2", "Y1", "DOVDD_1V8", "GND")
    monkeypatch.setattr(loader, "extract_project", lambda *a, **k: x)
    out = tmp_path / "board.pkl"
    assert main(["solve", str(path), str(out)]) == 0
    solution, metadata = _load_solution_pickle(out)
    assert source_kind(metadata) == ALLEGRO
    volts: dict[str, list[float]] = {}
    for layer, answer in zip(solution.problem.layers, solution.layer_solutions):
        for v in answer.potentials:
            v = np.asarray(getattr(v, "values", v))
            volts.setdefault(layer.name.split("|", 1)[1], []).extend((v.min(), v.max()))
    drop = {n: 1000 * (max(v) - min(v)) for n, v in volts.items()}
    assert drop["DOVDD_1V8"] == pytest.approx(20.08, rel=0.03)
    assert drop["GND"] == pytest.approx(0.37, rel=0.05)


# --- the rest of FYPA ------------------------------------------------------------

def test_an_eagle_board_is_refused_by_name(tmp_path):
    from fypa.altium.extract import extract_project

    eagle = tmp_path / "e.brd"
    eagle.write_text('<?xml version="1.0"?><eagle version="9.6">')
    with pytest.raises(ValueError, match="not a Cadence Allegro board"):
        extract_project(eagle)


def test_a_missing_brd_is_still_an_allegro_design(tmp_path):
    from fypa.viewer.prefs import recent_project_label

    gone = tmp_path / "gone.brd"
    assert kind_of_path(gone) == ALLEGRO
    assert recent_project_label(
        {"kind": "altium", "prjpcb_path": str(gone)}).endswith("[Allegro]")


def test_the_board_is_the_only_cache_input(tmp_path):
    from fypa.cli import _project_file_fingerprints

    board = tmp_path / "a.brd"
    board.write_bytes(struct.pack("<I", 0x00131503) + b"\0" * 60)
    assert list(_project_file_fingerprints(board)) == [str(board.resolve())]


def test_a_pad_fypa_cannot_draw_keeps_its_outline(tmp_path):
    from dataclasses import replace

    from fypa.altium_geometry import custom_pad_size

    board = _small_board()
    chamfered = m.PadShape(m.CHAMFERED_RECTANGLE, 2.0, 1.0, corner=0.25)
    stack = m.Padstack(0, "S", m.SMD, True, (0.0, 0.0), 0,
                       (m.PadstackLayer(chamfered, None, None),))
    pad = m.Pad(0, 0, "1", 0, (3.0, 5.0), 0.0, False, 0, (0,))
    x = project_from_board(replace(board, padstacks=(stack, board.padstacks[1]), pads=(pad,)),
                           tmp_path / "small.brd")
    assert custom_pad_size(x.pads[0]) == pytest.approx((2.0, 1.0))


def test_plane_shapes_are_pours_of_their_own(tmp_path):
    from fypa.altium.extract import NO_POLYGON

    x = project_from_board(_small_board(), tmp_path / "small.brd")
    pours = [r.polygon_index for r in x.shape_based_regions]
    assert NO_POLYGON not in pours
    assert len(set(pours)) == 3


def test_a_board_without_a_stackup_says_so(tmp_path):
    from fypa.design_issues import classify_annotation_warning

    (note,) = project_from_board(_small_board(), tmp_path / "small.brd").load_notes
    assert "default stack-up" in note
    assert "stackup-check" in classify_annotation_warning(note)


# --- the private board -------------------------------------------------------------------

def test_private_board_imports(tmp_path):
    env = os.environ.get("ALLEGRO_BRD_PRIVATE")
    if not env or not Path(env).is_file():
        pytest.skip("ALLEGRO_BRD_PRIVATE is not set")
    copy = tmp_path / "board.brd"
    shutil.copyfile(env, copy)
    x = extract_allegro_project(copy)
    assert x.stackup and x.pads and x.pcb_components and x.board_outline
    ids = {s.layer_id for s in x.stackup}
    assert all(r.layer_id in ids for r in x.shape_based_regions)

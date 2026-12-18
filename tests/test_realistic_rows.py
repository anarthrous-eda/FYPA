"""The realistic board: Board Features keeps its full rows there (a row set of
its own, colours from Settings > Appearance until picked), the realistic
geometry (seamless bevels, large pours through Triangle) and the features
cache."""
from __future__ import annotations

from types import SimpleNamespace as NS

import numpy as np
import pytest
import shapely

from fypa.altium_viewer import PdnViewer
from fypa.project_file import ProjectFile
from fypa.viewer.features import ON
from fypa.viewer.panels.overlays import _OverlayPanelMixin
from fypa.viewer.realistic import RealisticLook
from fypa.viewer.vias import _ViaRenderMixin


class _Panel(_OverlayPanelMixin, _ViaRenderMixin):
    """The Board Features state and its realistic row set, without widgets."""
    _store_viewer_settings = PdnViewer._store_viewer_settings

    def __init__(self, project=None) -> None:
        self._project = project or ProjectFile()
        self.metadata = None
        self.built = 0
        self.rendered = 0
        self._init_overlay_state()

    def _build_overlay_list(self) -> None:
        self.built += 1

    def _render(self) -> None:
        self.rendered += 1


def test_realistic_rows_are_their_own_set():
    p = _Panel()
    p._overlay_state["designators"]["both"]["vis"] = "all"
    p._overlay_state["pads"]["both"]["vis"] = None
    normal = p._overlay_state
    assert p._set_overlay_realistic(True, RealisticLook())
    assert p._overlay_realistic and p.built == 1
    # Shown on a manufactured board; designators as the layer views had them.
    for key in ("pads", "silkscreen", "soldermask", "npth", "vias", "pths"):
        assert p._overlay_state[key]["both"]["vis"] == "all", key
    assert p._overlay_state["designators"]["both"]["vis"] == "all"
    p._overlay_state["pads"]["both"]["vis"] = None
    # Same picture: nothing to switch.
    assert not p._set_overlay_realistic(True, RealisticLook())
    assert p._set_overlay_realistic(False)
    assert p._overlay_state is normal and p._overlay_state["pads"]["both"]["vis"] is None
    p._overlay_state["pads"]["both"]["vis"] = "rails"
    p._set_overlay_realistic(True, RealisticLook())
    # The realistic set came back as it was left.
    assert p._overlay_state["pads"]["both"]["vis"] is None
    p._set_overlay_realistic(False)
    assert p._overlay_state["pads"]["both"]["vis"] == "rails"


def test_realistic_colours_follow_the_look_until_picked():
    p = _Panel()
    green, red = RealisticLook(mask="green"), RealisticLook(mask="red", silk="yellow")
    p._set_overlay_realistic(True, green)
    assert p._overlay_swatch_rgb("soldermask", "both") == green.feature_colour("soldermask", (0, 0, 0))
    # A merged row draws both faces alike (no layer-view olive bottom).
    assert p._overlay_color_for("silkscreen", "bottom") == green.feature_colour("silkscreen", (0, 0, 0))
    p._on_overlay_color("pads", "both", (0.1, 0.2, 0.3))
    p._set_overlay_realistic(True, red)
    assert p._overlay_colors["soldermask"] == red.feature_colour("soldermask", (0, 0, 0))
    assert p._overlay_colors["silkscreen"] == red.feature_colour("silkscreen", (0, 0, 0))
    assert p._overlay_colors["pads"] == (0.1, 0.2, 0.3)
    # Layer views keep their own colours.
    p._set_overlay_realistic(False)
    assert p._overlay_colors["pads"] != (0.1, 0.2, 0.3)


def test_row_changes_redraw_the_realistic_board():
    p = _Panel()
    p._set_overlay_realistic(True, RealisticLook())
    p._on_overlay_fill("soldermask", "both", False)
    p._on_overlay_transparency("pads", "both", 2)
    assert p.rendered == 2


def test_realistic_styles_follow_the_rows():
    p = _Panel()
    p._set_overlay_realistic(True, RealisticLook())
    p._on_overlay_split("silkscreen", True)
    p._overlay_state["silkscreen"]["bottom"]["vis"] = None
    p._overlay_state["pads"]["both"]["alpha_step"] = 2
    p._overlay_state["pths"]["both"]["vis"] = None
    p._overlay_state["vias"]["kinds"] = {"blind": {"vis": None}}
    st = p._realistic_feature_styles([("vias", "through"), ("vias", "blind"), ("pths", "")])
    assert st["silkscreen", "top"].vis == ON and st["silkscreen", "bottom"].vis is None
    assert st["pads", "top"].alpha == st["pads", "bottom"].alpha < 1.0
    assert st["vias", "through"].vis == ON and st["vias", "blind"].vis is None
    assert st["pths", ""].vis is None
    # Designators start hidden, as in the layer views.
    assert st["designators", "top"].vis is None


def test_both_row_sets_are_saved_and_restored():
    p = _Panel()
    p._overlay_state["pads"]["both"]["vis"] = "rails"
    p._set_overlay_realistic(True, RealisticLook())
    p._overlay_state["designators"]["both"]["vis"] = "all"
    p._on_overlay_color("silkscreen", "both", (0.9, 0.1, 0.1))
    proj = ProjectFile()
    p._store_viewer_settings(proj)
    vs = proj.viewer_settings
    assert vs["overlay_state"]["pads"]["both"]["vis"] == "rails"
    real = vs["overlay_realistic"]
    assert real["state"]["designators"]["both"]["vis"] == "all"
    # Only the picked colour is saved: the rest follow Appearance.
    assert set(real["colors"]) == {"silkscreen"}

    q = _Panel(proj)
    assert q._overlay_state["pads"]["both"]["vis"] == "rails"
    q._set_overlay_realistic(True, RealisticLook(silk="black"))
    assert q._overlay_state["designators"]["both"]["vis"] == "all"
    assert q._overlay_colors["silkscreen"] == (0.9, 0.1, 0.1)
    assert q._overlay_colors["pads"] == RealisticLook().feature_colour("pads", (0, 0, 0))
    # Saved without having shown the realistic board: kept as it was.
    r = _Panel(proj)
    proj2 = ProjectFile()
    r._store_viewer_settings(proj2)
    assert proj2.viewer_settings["overlay_realistic"] == real


def test_bare_copper_bevel_has_no_seam_where_a_track_meets_a_pad():
    """From FYTA: a track running into a pad in the same opening is one
    piece of copper, its raised edge round the outside only."""
    from fypa.viewer.lit_surface import STRIDE
    from fypa.viewer.realistic import RealisticBoard

    pad = shapely.box(0, 0, 4, 3)
    track = shapely.box(1.5, 3, 2.5, 6)
    net = shapely.union_all([pad, track])
    opening = pad.buffer(0.5, join_style="mitre")
    features = NS(meshes={}, mask_openings={"top": opening},
                  pad_shapes={"top": [pad]}, drills={})
    rl = RealisticBoard(np.zeros((0, 2)), shapely.box(-5, -5, 10, 10),
                        {(1, "N"): net}, features, {"top": 1})
    bare = shapely.intersection(net, opening)
    for name, region in (("cubevel:top", pad), ("exposedbevel:top", track)):
        e = rl.verts[name].reshape(-1, 6, STRIDE)
        assert len(e), name
        mids = shapely.points((e[:, 0, :2] + e[:, 1, :2]) / 2)
        assert np.all(shapely.distance(bare.boundary, mids) < 1e-5), name
        assert np.all(shapely.distance(region, mids) < 1e-5), name


def _tri_area(t):
    t = np.asarray(t, float).reshape(-1, 3, 2)
    a, b, c = t[:, 0], t[:, 1], t[:, 2]
    u, v = b - a, c - a
    return float(np.abs(u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0]).sum() / 2)


def test_large_pour_is_triangulated_whole():
    """A pour past the GEOS limit goes through Triangle and still fills
    exactly its copper (holes left open)."""
    from fypa.viewer import realistic

    holes = [shapely.Point(x, y).buffer(0.3, quad_segs=8).exterior.coords
             for x in range(1, 20) for y in range(1, 10)]
    pour = shapely.Polygon(shapely.box(0, 0, 20, 10).exterior.coords, holes)
    assert shapely.get_num_coordinates(pour) >= realistic._TRIANGLE_MIN_VERTS
    small = shapely.box(30, 0, 31, 1)
    t = realistic._tris(shapely.MultiPolygon([pour, small]))
    assert _tri_area(t) == pytest.approx(pour.area + small.area, rel=1e-6)


def test_face_copper_reuses_the_copper_displays_triangles():
    from fypa.viewer.board_scene import _face_copper_tris

    ring = list(shapely.box(0, 0, 2, 1).exterior.coords)
    cached = np.array([[9, 9], [9, 8], [8, 9]], np.float32)
    md = {"all_copper": [{"layer_id": 1, "polygons": [
        {"exterior": ring, "_tris_cache": cached}, {"exterior": ring}]}]}
    t = _face_copper_tris(md, 1)
    assert np.array_equal(t[:3], cached)
    assert _tri_area(t[3:]) == pytest.approx(2.0)


def test_features_are_cached_beside_the_design(tmp_path, monkeypatch):
    from fypa import cli
    from fypa.viewer import board_scene, features

    pcb = tmp_path / "board.PcbDoc"
    pcb.write_bytes(b"x")
    monkeypatch.setattr(cli, "_CACHE_DIR", tmp_path / "cache")
    md = {"prjpcb_path": str(tmp_path / "board.PrjPcb"), "pcbdoc_path": str(pcb)}
    x = NS(pads=[], tracks=[], arcs=[], vias=[], texts=[])
    first = board_scene.artwork(x, [1, 32], None, md)
    assert list((tmp_path / "cache").rglob(features.FEATURES_CACHE_NAME))

    def no_build(_board):
        raise AssertionError("rebuilt")

    monkeypatch.setattr(features, "build_features", no_build)
    again = board_scene.artwork(x, [1, 32], None, md)
    assert again.meshes.keys() == first.meshes.keys()
    # Another variant (or an edited board) is built afresh.
    with pytest.raises(AssertionError):
        board_scene.artwork(x, [1, 32], None, md, "Lite")
    # No board file (a test, a Gerber import): no cache.
    monkeypatch.undo()
    assert board_scene.artwork(x, [1, 32]) is not None

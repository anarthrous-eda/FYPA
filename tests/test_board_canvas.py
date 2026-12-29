"""The FYPA board controls, portable fields and import-to-surface geometry."""

from types import SimpleNamespace as NS

import numpy as np
import pytest

from fypa.lean_solution import LeanLayerSolution, LeanProblem, LeanSolution


def _gradient():
    tri = np.array([[0, 1, 2], [0, 2, 3]], np.int32)
    layer = LeanLayerSolution(
        [], [tri, tri], [], [], temperature_rises=[np.array([2.0, 4.0]), np.array([10.0, 10.0])]
    )
    return LeanSolution(LeanProblem([]), [layer], {"thermal_ambient_c": 22.0})


def test_thermal_projection_is_local_and_legacy_results_are_optional():
    from fypa.viewer.display import has_temperature_field, temperature_values

    sol = _gradient()
    layer = sol.layer_solutions[0]
    assert has_temperature_field(sol)
    geom = {"_kept_mesh_idx": [1, 0], "_kept": [(t, None, None, 4) for t in layer.triangles]}
    flat, gradient = temperature_values(sol, 0, geom)
    np.testing.assert_allclose(flat, 32.0)
    np.testing.assert_allclose(gradient, [25.0, 24.0, 25.0, 26.0])
    layer.temperature_rises.pop()
    assert not has_temperature_field(sol)
    del layer.temperature_rises
    assert not has_temperature_field(sol)
    sol.solver_info.clear()
    assert not has_temperature_field(sol)


def test_mask_artwork_is_split_and_applied_to_surfaces(tmp_path):
    pytest.importorskip("PySide6")
    from fypa.gerber.extract import classify_file, _polygon_to_shape_based_region
    from fypa.gerber.import_ui import validate_mapping
    from fypa.viewer.board_scene import artwork, manufactured
    from fypa.viewer.realistic import RealisticLook
    from shapely.geometry import box

    mask = tmp_path / "a.gts"
    bottom = tmp_path / "board-B_Mask.gbr"
    assert classify_file(mask) == 37
    assert classify_file(bottom) == 38
    mapped = validate_mapping([(mask, 37), (bottom, 38)])
    assert mapped.mask_top == mask and mapped.mask_bot == bottom
    rg = _polygon_to_shape_based_region(box(1, 1, 2, 2), 37)
    x = NS(pads=[], tracks=[], arcs=[], vias=[], shape_based_regions=[rg], mask_from_layer=("top",))
    f = artwork(x, [1, 32])
    assert f.mask_openings["top"].area == pytest.approx(1)
    assert f.mask_openings["bottom"].is_empty
    ring = list(box(0, 0, 5, 5).exterior.coords)
    md = {"all_copper": [{"layer_id": 1, "polygons": [{"exterior": ring}]}], "board_outline": ring}
    board = manufactured(md, f, [1, 32])
    draws = board.draws(RealisticLook(), [("top", None, 0.0), ("bottom", None, -1.6)], three_d=True)
    assert any(d.key == ("rl", "exposed:top") for d in draws)
    assert any(d.key == ("rl", "walls") and d.base for d in draws)
    assert board.wall_verts(1.6)[:, 2].min() == pytest.approx(-1.6)


def test_component_orientation_and_missing_models(monkeypatch, tmp_path):
    pytest.importorskip("PySide6")
    from fypa.viewer import component_models as models
    from fypa.viewer.step_model import Mesh

    (tmp_path / "cap.step").touch()
    mesh = Mesh(
        np.array([[0.0, 0.0, 0.0], [1.0, 0.0, 1.0], [0.0, 1.0, 1.0]]), np.array([[0, 1, 2]])
    )
    monkeypatch.setattr(models, "read_step", lambda _: mesh)
    rec = NS(
        component_index=0,
        source="kicad model",
        model="cap.step",
        model_transform=(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 1.0, 1.0),
    )
    part = NS(designator="C1", layer_name="BOTTOM", rotation_deg=0.0, center=NS(x=3.0, y=2.0))
    x = NS(component_bodies=[rec], pcb_components=[part], pcbdoc_path=tmp_path / "board.kicad_pcb")
    out = models.component_meshes({"components": [{"designator": "R1", "bbox": [1, 1, 2, 3]}]}, x)
    side, vertices, approx = out["C1"]
    assert side == "bottom" and not approx
    np.testing.assert_allclose(
        vertices[:, :3], [[3.0, 2.0, 0.0], [2.0, 2.0, -1.0], [3.0, 3.0, -1.0]]
    )
    assert out["R1"][2]


def test_component_meshes_keep_model_colours(monkeypatch, tmp_path):
    """A STEP model's own colours ride on its vertices; faces it leaves
    uncoloured, and outline bodies, take the draw's colour."""
    pytest.importorskip("PySide6")
    from fypa.viewer import component_models as models
    from fypa.viewer.lit_surface import COLOUR_STRIDE, STRIDE
    from fypa.viewer.step_model import Mesh

    (tmp_path / "led.step").touch()
    mesh = Mesh(
        np.array([[0.0, 0, 0], [1, 0, 1], [0, 1, 1], [1, 1, 1]]),
        np.array([[0, 1, 2], [1, 3, 2]]),
        np.array([[0.9, 0.1, 0.2], [np.nan, np.nan, np.nan]], np.float32),
    )
    monkeypatch.setattr(models, "read_step", lambda _: mesh)
    rec = NS(component_index=0, source="kicad model", model="led.step",
             model_transform=(0.0,) * 6 + (1.0,) * 3)
    part = NS(designator="D1", layer_name="TOP", rotation_deg=0.0, center=NS(x=0.0, y=0.0))
    x = NS(component_bodies=[rec], pcb_components=[part],
           pcbdoc_path=tmp_path / "board.kicad_pcb")
    out = models.component_meshes({"components": [{"designator": "R1", "bbox": [1, 1, 2, 3]}]}, x)
    vertices = out["D1"][1]
    assert vertices.shape == (6, COLOUR_STRIDE)
    np.testing.assert_allclose(vertices[:3, STRIDE:], [[0.9, 0.1, 0.2, 1.0]] * 3, rtol=1e-6)
    np.testing.assert_array_equal(vertices[3:, STRIDE:], 0.0)
    outline = out["R1"][1]
    assert outline.shape[1] == COLOUR_STRIDE and not outline[:, STRIDE:].any()


def test_lit_pass_takes_coloured_buffers():
    from fypa.viewer.lit_surface import (
        COLOUR_STRIDE, STRIDE, LitSurfacePass, SurfaceDraw, with_colours,
    )

    lit = LitSurfacePass()
    plain = np.zeros((3, STRIDE), np.float32)
    plain[1, 3] = 1.0           # not a flat face, which is kept as x and y alone
    lit.set_geometry("plain", plain)
    lit.set_geometry("own", with_colours(plain, np.full((3, 3), 0.5)))
    assert lit._bufs["plain"]["stride"] == STRIDE and lit._bufs["plain"]["n"] == 3
    assert lit._bufs["own"]["stride"] == COLOUR_STRIDE and lit._bufs["own"]["n"] == 3
    assert SurfaceDraw("own", (0, 0, 0, 1)).own_colours


def test_mode_availability_contours_and_restore(monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("FYPA_COPPER_BACKGROUND", "0")
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
    from fypa.viewer import prefs
    from fypa.viewer.window import PdnViewer
    from fypa.lean_solution import LeanLayer
    from shapely.geometry import Polygon

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(prefs, "view_option", lambda name, default=False: default)
    monkeypatch.setattr(prefs, "save_view_option", lambda *a: None)
    sol = _gradient()
    xys = np.array([[0.0, 0.0], [50.0, 0.0], [50.0, 40.0], [0.0, 40.0]])
    layer = sol.layer_solutions[0]
    layer.triangles.pop()
    layer.temperature_rises.pop()
    layer.vertex_xys = [xys]
    layer.potentials = [np.array([1.0, 0.9, 0.8, 0.7])]
    layer.power_densities = [np.array([1.0, 2.0])]
    sol.problem.layers = [LeanLayer("Top|VCC", 10.0, Polygon(xys), 1)]
    md = {
        "directives": [
            {
                "role": "SOURCE",
                "designator": "J1",
                "terminals": {"P": {"requested_net": "VCC", "pins": []}},
            }
        ]
    }
    w = PdnViewer(sol, metadata=md)
    try:
        c = w._canvas
        w._render()
        assert w.mode_combo.isHidden()
        assert c.mode.text().startswith("Voltage")
        c.select(w.mode_combo.findText("Temperature"))
        assert c.ranges["Top"][:2] == (24.0, 26.0)
        assert c.gl._isotherms[3] == 10.0
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        bar = c.pin.bar
        pt = bar._strip_rect().center().toPoint()
        QTest.mouseClick(bar, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.ShiftModifier, pt)
        assert c.pin.pinned
        value = c.pin.value
        c.pin.follow(26.0)
        assert c.pin.value == value
        QTest.mouseClick(bar, Qt.MouseButton.RightButton, pos=pt)
        assert not c.pin.pinned
        c.toggle_iso()
        assert c.gl._isotherms[3] == 0.0
        c.select(w.mode_combo.findText("Copper"))
        assert w._plain_copper and c.results.isHidden()
        w._hotkey_cycle_mode()
        assert w.mode_combo.currentText() == "Temperature"
        del layer.temperature_rises
        w._render()
        assert w.mode_combo.currentText() == "Voltage"
        c.mode_menu()
        assert not c.mode.menu().actions()[-1].isEnabled()
        sol.solver_info["stub"] = True
        w._render()
        w._hotkey_cycle_mode()
        assert w.mode_combo.currentText() == "Copper"
        sol.solver_info["stub"] = False
        w._render()
        assert w.mode_combo.currentText() == "Voltage"
        c.toggle_projection()
        assert c.gl.projection() == "orthographic"
        state = c.state()
        c.toggle_projection()
        w._project = NS(viewer_settings={"canvas": state})
        c.restore()
        assert c.state() == state
        c.scene.accept(object(), "models", {"old": None}, "")
        assert "models" not in c.scene.data
        c.gl.resize(214, 250)
        c.place()
        assert not c.more.isHidden()
        c.more_menu()
        assert any(a.text() == "Fit" for a in c.more.menu().actions())
    finally:
        w._shutdown_copper_layers()
        app.removeEventFilter(w)
        w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_realistic_board_keeps_board_features_and_shows_progress(monkeypatch):
    """Realistic keeps the Board Features rows (their own set: one eye, no
    rows it does not draw) and shows a progress card while it builds."""
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("FYPA_COPPER_BACKGROUND", "0")
    from PySide6.QtCore import QCoreApplication, QEvent, QThreadPool
    from PySide6.QtWidgets import QApplication, QLabel
    from shapely.geometry import Polygon, box
    from fypa.lean_solution import LeanLayer
    from fypa.viewer import board_scene, prefs
    from fypa.viewer.window import PdnViewer

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(prefs, "view_option", lambda name, default=False: default)
    monkeypatch.setattr(prefs, "save_view_option", lambda *a: None)
    ring = list(box(0, 0, 50, 40).exterior.coords)
    small = {"all_copper": [{"layer_id": 1, "polygons": [{"exterior": ring}]}],
             "board_outline": ring}
    x = NS(pads=[], tracks=[], arcs=[], vias=[], texts=[])
    real_artwork, real_manufactured = board_scene.artwork, board_scene.manufactured
    monkeypatch.setattr(board_scene, "artwork",
                        lambda _x, ids, *a: real_artwork(x, [1, 32]))
    monkeypatch.setattr(board_scene, "manufactured",
                        lambda _md, f, ids: real_manufactured(small, f, [1, 32]))
    sol = _gradient()
    xys = np.array([[0.0, 0.0], [50.0, 0.0], [50.0, 40.0], [0.0, 40.0]])
    layer = sol.layer_solutions[0]
    layer.vertex_xys = [xys, xys]
    layer.potentials = [np.array([1.0, 0.9, 0.8, 0.7])] * 2
    sol.problem.layers = [LeanLayer("Top|VCC", 10.0, Polygon(xys), 1)]
    w = PdnViewer(sol, metadata={"directives": []})
    try:
        c = w._canvas
        c.select(w.mode_combo.findText("Copper"))
        assert w._plain_copper and not w._overlay_realistic
        c.toggle_realistic()
        assert w.statusBar().progress_text("realistic").startswith(
            "Building the realistic board")
        for _ in range(3):
            QThreadPool.globalInstance().waitForDone(30000)
            app.processEvents()
        assert c.scene.data.get("board") is not None
        assert w._overlay_realistic
        assert not w.overlay_list.isHidden()
        assert w.statusBar().progress_text("realistic") == ""
        names = {lab.text() for i in range(w.overlay_list.count())
                 for lab in w.overlay_list.itemWidget(w.overlay_list.item(i)).findChildren(QLabel)}
        assert {"Pads", "Overlay", "Solder mask", "Designators"} <= names
        assert not names & {"Components", "Board outline"}
        assert c.gl._lit.draws[0].nz == 1
        c.cube.flip.click()
        assert c.gl._lit.draws[0].nz == -1
        assert c.gl._lit._camera(c.gl)["back"][2] == -1
        c.toggle_realistic()
        assert not w._overlay_realistic
        assert c.gl.from_bottom
    finally:
        w._shutdown_copper_layers()
        w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)


def test_board_turn_button_and_visible_layer_picking(monkeypatch):
    pytest.importorskip("PySide6")
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("FYPA_COPPER_BACKGROUND", "0")
    from PySide6.QtCore import QCoreApplication, QEvent, Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from fypa.viewer import prefs
    from fypa.viewer.view_cube import _HOME
    from fypa.viewer.window import PdnViewer
    from fypa.lean_solution import LeanLayer
    from shapely.geometry import Polygon

    app = QApplication.instance() or QApplication([])
    monkeypatch.setattr(prefs, "view_option", lambda name, default=False: default)
    monkeypatch.setattr(prefs, "save_view_option", lambda *a: None)
    xy = np.array([[0., 0.], [50., 0.], [50., 40.], [0., 40.]])
    faces = np.array([[0, 1, 2], [0, 2, 3]], np.int32)
    layers, fields, stack = [], [], []
    for name, lid, voltage in (("Top", 1, 1.0), ("Bottom", 32, 0.8)):
        layers.append(LeanLayer(name + "|VCC", 10., Polygon(xy), lid))
        fields.append(LeanLayerSolution([xy], [faces], [np.full(4, voltage)], [np.ones(2)]))
        stack.append({"name": name, "layer_id": lid, "copper_thickness_mm": 0.035,
                      "dielectric_thickness_mm": 1.53 if lid == 1 else 0.0,
                      "copper_thickness_mil": 1.378, "copper_thickness_oz": 1.,
                      "sheet_conductance_S": 10., "sheet_resistance_milliohm_per_sq": 100.})
    sol = LeanSolution(LeanProblem(layers), fields, {})
    md = {"directives": [{"role": "SOURCE", "designator": "J1",
                          "terminals": {"P": {"requested_net": "VCC", "pins": []}}}],
          "stackup": stack}
    w = PdnViewer(sol, metadata=md)
    try:
        c = w._canvas
        gl, cube, turn = c.gl, c.cube, c.cube.flip
        gl.resize(600, 420)
        w._render()
        assert cube.isHidden() and not turn.isHidden()
        assert turn.size() == _HOME.size().toSize()
        assert turn.toolTip() == "View from bottom"
        assert w._probe_at_point(25, 20)[1]["physical"] == "Top"
        order = w._visible_layers()
        pos = turn.pos()
        QTest.mouseClick(turn, Qt.MouseButton.LeftButton)
        assert turn.isChecked() and turn.toolTip() == "View from top"
        assert w._visible_layers() == order
        assert w._probe_at_point(25, 20)[1]["physical"] == "Bottom"
        w._selected_layer = "Top"
        w._render()
        assert w._layer_render_z("Top") < w._layer_render_z("Bottom")
        assert w._probe_at_point(25, 20)[1]["physical"] == "Top"
        w._selected_layer = None
        w.view_3d_box.setChecked(True)
        assert turn.pos() == pos and not cube.isHidden()
        assert turn.x() == cube.x() + _HOME.x()
        assert gl.from_bottom
        x, y = gl.width() / 2, gl.height() / 2
        assert w._probe_at_point_3d(x, y)[1]["physical"] == "Bottom"
        gl.set_standard_view("top", animate=False)
        assert not turn.isChecked()
        assert w._probe_at_point_3d(x, y)[1]["physical"] == "Top"
        turn.click()
        assert gl.from_bottom
        w.view_3d_box.setChecked(False)
        assert turn.pos() == pos and cube.isHidden()
        assert gl.from_bottom and not turn.isHidden()
        turn.click()
        assert not gl.from_bottom
    finally:
        w._shutdown_copper_layers()
        app.removeEventFilter(w)
        w.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)

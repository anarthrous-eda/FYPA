"""Build manufactured surfaces and component meshes away from the GUI thread."""

from __future__ import annotations

import logging
import time
from types import SimpleNamespace
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, QThreadPool, Signal, Slot
from PySide6.QtWidgets import QCheckBox, QLabel, QVBoxLayout, QWidget
from shapely.geometry import Polygon

from fypa.viewer import prefs
from fypa.viewer.features import FeatureStyle, build_features
from fypa.viewer.lit_surface import SurfaceDraw
from fypa.viewer.models_panel import ModelsPanel
from fypa.viewer.component_models import Cancelled, component_meshes
from fypa.viewer.realistic import RealisticBoard, _tris, look_from_dict
from fypa.viewer.sections import section


def build_scene_controls(w, side):
    body = QWidget()
    rows = QVBoxLayout(body)
    rows.setContentsMargins(0, 0, 0, 0)
    rows.addWidget(w.overlay_list)
    w._outline_check = QCheckBox("Copper outlines")
    w._outline_check.setChecked(w._outlines_btn.isOn())
    w._outline_check.toggled.connect(w._outlines_btn.setOn)
    w._outlines_btn.toggled_outline.connect(w._outline_check.setChecked)
    rows.addWidget(w._outline_check)
    w._surface_options = {}
    for key, text in [
        ("soldermask", "Solder mask"),
        ("pads", "Pads"),
        ("silkscreen", "Silkscreen"),
        ("holes", "Holes"),
    ]:
        cb = QCheckBox(text)
        cb.setChecked(prefs.view_option("real_" + key, True))
        cb.toggled.connect(lambda on, k=key: prefs.save_view_option("real_" + k, on))
        cb.toggled.connect(w._render)
        rows.addWidget(cb)
        w._surface_options[key] = cb
    section(side, "Board Features", "pins", body, w.overlay_help)
    w._scene_status = QLabel()
    w._scene_status.setWordWrap(True)
    side.addWidget(w._scene_status)
    w._models = ModelsPanel()
    w._models.itemChanged.connect(w._render)
    w._model_toggle = section(side, "3D models", "cube", w._models)


def design_extract(md, variant, no_bridge):
    """Recover artwork in the background when opening a saved solution."""
    from fypa.cli import load_design_info

    path = Path(md["prjpcb_path"])
    if not path.is_file():
        return None
    pcb = Path(md["pcbdoc_path"]) if md.get("pcbdoc_path") else None
    loaded = load_design_info(path, pcb, no_bridge, variant)
    extract = loaded.extracted
    # Do not put changed artwork on a different revision of the board.
    outline = md.get("board_outline")
    if outline and extract.board_outline:
        saved = Polygon(outline).buffer(0)
        current = Polygon([(pt.x, pt.y) for pt in extract.board_outline]).buffer(0)
        if saved.symmetric_difference(current).area > 1e-5 * saved.area:
            raise ValueError("Board outline differs from saved results")
    return extract


def artwork(extract, ids):
    if extract is None:
        return None
    layers = [SimpleNamespace(layer_id=lid) for lid in ids]
    return build_features(SimpleNamespace(extract=extract, stackup=SimpleNamespace(copper=layers)))


#: The toast key of the 3D bodies' progress card.
_BODIES_TOAST = "bodies"
#: A bodies load that ends sooner than this shows no card at all.
_BODIES_TOAST_DELAY_MS = 600
#: Fewest seconds between progress updates sent to the window.
_PROGRESS_INTERVAL_S = 0.1


def _plural(n, one, many):
    return f"{n} {one if n == 1 else many}"


def bodies_progress_text(stage, done, total):
    """The progress card's text for a :func:`component_meshes` stage."""
    if stage == "design":
        return "Loading 3D bodies: reading the design…"
    if stage == "convert":
        return f"Converting new 3D models: {done} / {total}"
    if stage == "place":
        return f"Placing 3D bodies: {done} / {total}"
    return "Loading 3D bodies…"


def bodies_done_text(models):
    """The closing message once the bodies are loaded."""
    approx = sum(1 for _side, _mesh, a in models.values() if a)
    text = f"Loaded {_plural(len(models), '3D body', '3D bodies')}"
    if approx:
        text += f" ({approx} approximate: no model found)"
    return text + "."


def manufactured(md, features, ids):
    outline = Polygon(md["board_outline"]).buffer(0)
    if not outline.area or not ids:
        raise ValueError("Missing board outline or stackup")
    outer = {"top": ids[0], "bottom": ids[-1]}
    shapes = {}
    for row in md.get("all_copper", []):
        lid = row["layer_id"]
        if lid in outer.values():
            for poly in row.get("polygons", []):
                shapes[lid, len(shapes)] = Polygon(poly["exterior"], poly.get("holes"))
    if not shapes:
        raise ValueError("Missing outer copper geometry")
    board = RealisticBoard(_tris(outline), outline, shapes, features, outer)
    board.texts = features.texts if features else []
    return board


class BoardScene(QObject):
    ready = Signal(object, str, object, str)
    #: (token, stage, done, total) from a job given ``progress=True``.
    progress = Signal(object, str, int, int)

    def __init__(self, win):
        super().__init__(win)
        self.w = win
        self.identity = None
        self.data = {}
        self.notes = {}
        self.pending = set()
        #: The bodies load's last (stage, done, total), while it runs.
        self.bodies_stage = None
        self._quitting = False
        self.ready.connect(self.accept)
        self.progress.connect(self._on_progress)
        app = QCoreApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._on_quit)

    def _on_quit(self):
        # A load running on: let it stop at its next progress report, so
        # closing does not wait for every model to convert.
        self._quitting = True

    def request(self, key, fn, progress=False):
        """Run ``fn(md, extract)`` on a worker thread; with ``progress``,
        ``fn(md, extract, report)`` where ``report(stage, done, total)``
        sends :attr:`progress` and raises :class:`Cancelled` once the
        result is no longer wanted (another design, or the app closing)."""
        if key in self.pending or key in self.data:
            return
        self.pending.add(key)
        token = self.token
        md, extract = self.identity
        if extract is None:
            extract = self.data.get("design")
            if md.get("board_artwork"):
                extract = SimpleNamespace(**md["board_artwork"])
        last = [0.0]

        def report(stage, done, total):
            if self._quitting or self.token is not token:
                raise Cancelled
            now = time.monotonic()
            if done in (0, total) or now - last[0] >= _PROGRESS_INTERVAL_S:
                last[0] = now
                try:
                    self.progress.emit(token, stage, done, total)
                except RuntimeError:
                    raise Cancelled from None  # Viewer already closed.

        def work():
            result, note = None, ""
            try:
                result = fn(md, extract, report) if progress else fn(md, extract)
            except Cancelled:
                return
                if key == "artwork" and extract is None:
                    note = (
                        "Mask openings and silk unavailable. Reopen the source board for artwork."
                    )
                if (
                    key == "artwork"
                    and md.get("source_kind") == "gerber"
                    and not getattr(extract, "mask_from_layer", ())
                ):
                    note = "No Gerber mask supplied. Openings are unavailable."
                if key == "models" and any(b[2] for b in result.values()):
                    note = "Missing models use approximate component outlines."
            except Exception as exc:  # noqa: BLE001 - shown as the note
                logging.exception("Building %s", key)
                note = f"Cannot build {key}. {exc}"
            try:
                self.ready.emit(token, key, result, note)
            except RuntimeError:
                pass  # Viewer already closed.

        QThreadPool.globalInstance().start(work)

    @Slot(object, str, int, int)
    def _on_progress(self, token, stage, done, total):
        if self.token is not token or "models" not in self.pending:
            return
        self.bodies_stage = stage, done, total
        self._show_bodies_progress()

    def _show_bodies_progress(self):
        stage, done, total = self.bodies_stage or ("", 0, 0)
        value = (done, total) if stage in ("convert", "place") else (None, None)
        self.w.statusBar().progress(
            _BODIES_TOAST, bodies_progress_text(stage, done, total), *value,
            delay_ms=_BODIES_TOAST_DELAY_MS)

    @Slot(object, str, object, str)
    def accept(self, token, key, result, note):
        if self.token is not token or self.identity[0] is not self.w.metadata:
            return
        self.data[key] = result
        self.notes[key] = note
        self.pending.discard(key)
        if key == "artwork":
            self.w._overlay_geom_sig = None
        if key == "models":
            self.bodies_stage = None
            self.w._models.populate(result or {})
            if result is None:
                self.w.statusBar().end_progress(
                    _BODIES_TOAST, note or "Cannot load the 3D bodies.", 15000, always=True)
            else:
                self.w.statusBar().end_progress(_BODIES_TOAST, bodies_done_text(result))
        self.w._render()

    def update(self, real, three, bodies):
        w = self.w
        gl = w._gl_viewer
        md = w.metadata
        extract = getattr(getattr(w, "_loaded_project", None), "extracted", None)
        if self.identity is None or self.identity[0] is not md or self.identity[1] is not extract:
            self.identity = md, extract
            self.token = object()
            self.data.clear()
            self.notes.clear()
            self.pending.clear()
            self.bodies_stage = None
            w.statusBar().end_progress(_BODIES_TOAST)
            gl.retain_surface_geometry([])
        stack = (md or {}).get("stackup") or []
        ids = [r["layer_id"] for r in stack]
        depth = (
            sum(
                float(row.get("copper_thickness_mm") or 0)
                + (float(row.get("dielectric_thickness_mm") or 0) if row is not stack[-1] else 0.0)
                for row in stack
            )
            or 1.6
        )
        show_art = real or any(
            vis
            for k in ("soldermask", "silkscreen")
            if k == "soldermask" or not (md or {}).get("silkscreen")
            for vis, _ in w._overlay_side_states(k).values()
        )
        has_parts = bool((md or {}).get("components") or getattr(extract, "component_bodies", ()))
        load = (show_art or (three and bodies and has_parts)) and extract is None
        if load and md and md.get("prjpcb_path") and md.get("source_kind") != "gerber":
            variant = getattr(w._project, "variant", None)
            no_bridge = set(getattr(w._project, "no_auto_bridge", None) or ()) or None
            self.request("design", lambda m, x: design_extract(m, variant, no_bridge))
        if show_art and md and "design" not in self.pending:
            self.request("artwork", lambda m, x: artwork(x, ids))
        if real and md and "artwork" in self.data:
            features = self.data["artwork"]
            self.request("board", lambda m, x: manufactured(m, features, ids))
        if three and bodies and has_parts and "design" not in self.pending:
            self.request("models", component_meshes, progress=True)
        # The bodies' progress card: shown while they load, through the
        # design read they wait for; gone if they are no longer wanted
        # before they start. Once started they finish, shown or not.
        if "models" in self.pending:
            if self.bodies_stage and self.bodies_stage[0] == "design":
                self.bodies_stage = None
            self._show_bodies_progress()
        elif three and bodies and has_parts and "design" in self.pending:
            self.bodies_stage = "design", 0, 0
            self._show_bodies_progress()
        elif "models" not in self.data:
            self.bodies_stage = None
            w.statusBar().end_progress(_BODIES_TOAST)
        board = self.data.get("board") if real else None
        models = self.data.get("models") or {}
        notes = []
        for key, active in (
            ("design", load),
            ("artwork", show_art),
            ("board", real),
            ("models", three and bodies),
        ):
            if active:
                notes.append(f"Loading {key}…" if key in self.pending else self.notes.get(key, ""))
        w._scene_status.setText(" ".join(filter(None, notes)))
        w._scene_status.setVisible(bool(w._scene_status.text()))
        w._model_toggle.setVisible(bool(three and models and bodies))
        w._models.setVisible(not w._model_toggle.isHidden() and w._model_toggle.isChecked())
        w.overlay_list.setVisible(board is None)
        w._outline_check.setVisible(board is None)
        for cb in w._surface_options.values():
            cb.setVisible(board is not None)
        self.real_active = board is not None
        w._sync_relief_controls()
        if board:
            w.layer_spacing_label.hide()
            w.layer_spacing_slider.hide()
        factor = 1 if board else w.layer_spacing_slider.value()
        if gl._vertical_exaggeration != factor:
            gl.set_vertical_exaggeration(factor)
        keys, draws = [], []
        if board:
            gl.set_copper_draws([])
            gl.clear_overlay_fills()
            gl.clear_overlay_labels()
            gl.clear_cylinders()
            gl.clear_pole_lines()
            gl.clear_markers()
            gl.set_series_links([])
            gl.set_overlay_top_right_legend([])
            w._set_marker_hover_rows([])
            gl.clear_board_outline()
            w._overlay_geom_sig = None
            keys = board.push(gl, self.token, depth if three else None)
            look = look_from_dict({k: prefs.view_option(k, "") for k in ("mask", "finish", "silk")})
            bottom = bool(
                len(stack) > 1
                and (w._selected_layer or next(iter(w._visible_layers()), None))
                == stack[-1]["name"]
            )
            sides = (
                [("top", None, 0.0), ("bottom", None, -depth)]
                if three
                else [("bottom" if bottom else "top", None, 0.0)]
            )
            styles = {}
            for side, _, _ in sides:
                for k, cb in w._surface_options.items():
                    if not cb.isChecked():
                        if k == "holes":
                            for key, kind, _tented in board.drills[side].values():
                                styles[key, kind] = FeatureStyle(None, (0.0, 0.0, 0.0))
                        else:
                            styles[k, side] = FeatureStyle(None, (0.0, 0.0, 0.0))
            if w._surface_options["silkscreen"].isChecked():
                gl.set_overlay_labels(
                    [
                        {
                            "x": t.x,
                            "y": t.y,
                            "z": z,
                            "text": t.text,
                            "color": look.silk_hex(),
                            "height_mm": t.height_mm,
                            "rotation_deg": t.rotation_deg,
                            "face": 1 if side=="top" else -1,
                            "mirrored": t.mirrored and not three,
                        }
                        for side, _, z in sides
                        for t in board.texts
                        if t.side == side
                    ]
                )
            draws = board.draws(look, sides, three_d=three, styles=styles)
        if three and bodies:
            for name, (face, mesh, approx) in models.items():
                if not w._models.visible(name):
                    continue
                key = ("model", name)
                keys.append(key)
                version = self.token, factor
                if not gl.has_surface_geometry(key, version):
                    vertices = mesh.copy()
                    vertices[:, 2] /= factor
                    gl.set_surface_geometry(key, vertices, version)
                z = -depth if face == "bottom" else 0.0
                colour = (0.34, 0.36, 0.4, 1.0) if approx else (0.19, 0.21, 0.24, 1.0)
                draws.append(SurfaceDraw(key, colour, z=z, base=True))
        gl.retain_surface_geometry(keys)
        gl.set_surface_draws(draws)

"""Build manufactured surfaces and component meshes away from the GUI thread."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from types import SimpleNamespace
from pathlib import Path

import numpy as np
from PySide6.QtCore import QCoreApplication, QObject, QThreadPool, Signal, Slot
from PySide6.QtWidgets import QCheckBox, QLabel, QVBoxLayout, QWidget
from shapely.geometry import Polygon

from fypa.viewer import prefs
from fypa.viewer.features import load_or_build_features
from fypa.viewer.lit_surface import COLOUR_STRIDE, SurfaceDraw, merge_ranges
from fypa.viewer.models_panel import ModelsPanel
from fypa.viewer.component_models import Cancelled, component_meshes
from fypa.viewer.plain_text import plain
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
    section(side, "Board Features", "pins", body, w.overlay_help)
    w._scene_status = QLabel()
    w._scene_status.setWordWrap(True)
    side.addWidget(w._scene_status)
    w._models = ModelsPanel()
    w._models.itemChanged.connect(w._render)
    w._models_body = QWidget()
    rows = QVBoxLayout(w._models_body)
    rows.setContentsMargins(0, 0, 0, 0)
    w._model_colours_check = QCheckBox("Model colours")
    w._model_colours_check.setChecked(prefs.view_option("model_colours", True))
    w._model_colours_check.setToolTip(
        "Draw the parts' STEP models in the colours their files give them. "
        "Off: plain grey. Remembered.")
    w._model_colours_check.toggled.connect(lambda on: _set_model_colours(w, on))
    rows.addWidget(w._model_colours_check)
    rows.addWidget(w._models)
    w._model_toggle = section(side, "3D models", "cube", w._models_body)


def _set_model_colours(w, on):
    prefs.save_view_option("model_colours", bool(on))
    w._render()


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


def artwork(extract, ids, kind=None, md=None, variant=None):
    """The Board Features geometry; *kind* is the design's source kind
    (KiCad texts are anchored at their middle). With the solve's metadata
    *md*, it is cached beside the design's other caches (a large board's
    takes seconds to build)."""
    if extract is None:
        return None
    layers = [SimpleNamespace(layer_id=lid) for lid in ids]
    board = SimpleNamespace(extract=extract, kind=kind, stackup=SimpleNamespace(copper=layers))
    cache_dir, fp = _artwork_cache_key(md, extract, ids, kind, variant)
    return load_or_build_features(board, cache_dir, fp)


def _artwork_cache_key(md, extract, ids, kind, variant):
    """``(cache folder, fingerprint)`` of the features of the design behind
    *md*: its board file's size and time, the variant, the copper layers and
    the extract's counts; ``(None, None)`` with no board file (a Gerber
    import, a test)."""
    if not md or kind == "gerber" or not md.get("prjpcb_path"):
        return None, None
    try:
        from fypa.cli import _project_cache_dir

        prj = Path(md["prjpcb_path"])
        pcb = Path(md["pcbdoc_path"]) if md.get("pcbdoc_path") else None
        st = (pcb or prj).stat()
        counts = [len(getattr(extract, k, ()) or ())
                  for k in ("pads", "vias", "tracks", "arcs", "texts", "regions")]
        fp = {"source": str((pcb or prj).resolve()), "size": st.st_size,
              "mtime_ns": st.st_mtime_ns, "variant": variant, "ids": list(ids),
              "kind": kind, "counts": counts}
        return _project_cache_dir(prj, pcb), fp
    except Exception:  # noqa: BLE001 - no cache, just a build
        return None, None


#: The toast key of the realistic board's progress card.
_REAL_TOAST = "realistic"
#: A realistic build that ends sooner than this shows no card at all.
_REAL_TOAST_DELAY_MS = 400


def realistic_progress_text(pending):
    """The realistic board's progress card text for the steps still to run."""
    if "design" in pending:
        return "Building the realistic board: reading the design…"
    if "artwork" in pending:
        return "Building the realistic board: pads, silkscreen and mask…"
    return "Building the realistic board: copper and finish…"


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
    copper = {side: _face_copper_tris(md, lid) for side, lid in outer.items()}
    board = RealisticBoard(_tris(outline), outline, shapes, features, outer, copper)
    board.texts = features.texts if features else []
    return board


def _face_copper_tris(md, layer_id):
    """A face's copper as triangles, ``(3k, 2)``: the copper display's own
    where its background workers have made them already, Triangle's for the
    rest (a large pour takes GEOS seconds)."""
    from fypa.viewer.copper_tris import CACHE_KEY, SOLID, triangulate_rings

    key = CACHE_KEY[SOLID]
    parts = []
    for row in md.get("all_copper", []):
        if row["layer_id"] != layer_id:
            continue
        for poly in row.get("polygons", []):
            t = poly.get(key)
            if t is None:
                t = poly.get("triangles_xy")
            if t is None:
                t = triangulate_rings(poly["exterior"], poly.get("holes"))
            if len(t):
                parts.append(np.asarray(t, np.float32).reshape(-1, 2))
    return np.concatenate(parts) if parts else np.zeros((0, 2), np.float32)


#: Most vertices in one shared buffer (192 MB): a board of detailed models has
#: several times that, more than some graphics cards take in one piece.
MAX_BATCH_VERTICES = 4_000_000


@dataclass
class BodyBatch:
    """The bodies on one side in one material, as one buffer: a board has
    thousands of parts, and a draw for each takes far longer than drawing
    them. More than one buffer past :data:`MAX_BATCH_VERTICES`."""

    key: tuple
    side: str
    approx: bool
    names: list[str]
    verts: np.ndarray
    first: np.ndarray
    count: np.ndarray

    def ranges(self, visible: Callable[[str], bool]) -> tuple[np.ndarray, np.ndarray]:
        """The vertices of the bodies shown, as :class:`SurfaceDraw` takes them."""
        on = np.array([visible(n) for n in self.names], bool)
        return merge_ranges(self.first[on], self.count[on])


class Bodies(dict):
    """``{name: (side, vertices, approximate)}``, with the same bodies in as
    few buffers as there are sides and materials (:attr:`batches`). The
    vertices are kept once: each body's become a part of its buffer."""

    def __init__(self, models):
        super().__init__(models)
        groups: dict[tuple[str, bool], list[list[str]]] = {}
        sizes: dict[tuple[str, bool], int] = {}
        for name, (side, mesh, approx) in self.items():
            group = side, bool(approx)
            runs = groups.setdefault(group, [])
            if not runs or sizes[group] + len(mesh) > MAX_BATCH_VERTICES:
                runs.append([])
                sizes[group] = 0
            runs[-1].append(name)
            sizes[group] += len(mesh)
        # Only this copy is left: each mesh goes once it is in its buffer.
        models.clear()
        self.batches = [self._batch(("bodies", side, approx, i), names)
                        for (side, approx), runs in groups.items()
                        for i, names in enumerate(runs)]

    def _batch(self, key, names):
        _, side, approx, _ = key
        count = np.array([len(self[n][1]) for n in names], np.int32)
        first = np.concatenate([[0], np.cumsum(count)[:-1]]).astype(np.int32)
        verts = np.empty((int(count.sum()), COLOUR_STRIDE), np.float32)
        for name, a, n in zip(names, first, count, strict=True):
            part = verts[a:a + n]
            part[:] = self[name][1]
            self[name] = side, part, self[name][2]
        return BodyBatch(key, side, approx, names, verts, first, count)


def placed_bodies(md, extract, report):
    return Bodies(component_meshes(md, extract, report))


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
            except Cancelled:
                return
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
        if key == "board":
            if result is None:
                self.w.statusBar().end_progress(
                    _REAL_TOAST, note or "Cannot build the realistic board.", 15000,
                    always=True)
            else:
                self.w.statusBar().end_progress(_REAL_TOAST)
        if key == "models":
            self.bodies_stage = None
            self.w._models.populate(result or {})
            if result is None:
                self.w.statusBar().end_progress(
                    _BODIES_TOAST, note or "Cannot load the 3D bodies.", 15000, always=True)
            else:
                self.w.statusBar().end_progress(_BODIES_TOAST, bodies_done_text(result))
        self.w._render()

    @staticmethod
    def look():
        """Settings > Appearance: the realistic board's materials."""
        return look_from_dict({k: prefs.view_option(k, "") for k in ("mask", "finish", "silk")})

    def _current(self):
        w = self.w
        extract = getattr(getattr(w, "_loaded_project", None), "extracted", None)
        return (self.identity is not None and self.identity[0] is w.metadata
                and self.identity[1] is extract)

    def sync_panel(self, real):
        """Board Features shows the realistic board's rows while it is
        drawn (*real*: wanted, and built for this design), the layer views'
        otherwise. True when the rows switched."""
        board = self.data.get("board") if real and self._current() else None
        switch = getattr(self.w, "_set_overlay_realistic", None)
        return bool(switch and switch(board is not None, self.look()))

    def update(self, real, three, bodies):
        w = self.w
        gl = w._gl_viewer
        md = w.metadata
        extract = getattr(getattr(w, "_loaded_project", None), "extracted", None)
        if not self._current():
            self.identity = md, extract
            self.token = object()
            self.data.clear()
            self.notes.clear()
            self.pending.clear()
            self.bodies_stage = None
            w.statusBar().end_progress(_BODIES_TOAST)
            w.statusBar().end_progress(_REAL_TOAST)
            gl.retain_surface_geometry([])
        if self.sync_panel(real) and not w._overlay_realistic:
            # Back to the layer views' rows: draw their overlays again.
            w._overlay_geom_sig = None
            w._refresh_overlay_geometry(w._visible_rails())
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
            loading = getattr(w, "_design_loading", None)
            if loading is not None and loading():
                # The window is loading the whole design already: wait for
                # it (its arrival changes the extract, which starts this
                # scene afresh) rather than reading the board twice.
                self.pending.add("design")
            else:
                variant = getattr(w._project, "variant", None)
                no_bridge = set(getattr(w._project, "no_auto_bridge", None) or ()) or None
                self.request("design", lambda m, x: design_extract(m, variant, no_bridge))
        if show_art and md and "design" not in self.pending:
            kind = (md or {}).get("source_kind")
            variant = getattr(getattr(w, "_project", None), "variant", None)
            self.request("artwork", lambda m, x: artwork(x, ids, kind, m, variant))
        if real and md and "artwork" in self.data:
            features = self.data["artwork"]
            self.request("board", lambda m, x: manufactured(m, features, ids))
        if three and bodies and has_parts and "design" not in self.pending:
            self.request("models", placed_bodies, progress=True)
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
        # The realistic board's progress card, while its steps run (a large
        # board takes seconds; the design read and artwork come first).
        building = {"design", "artwork", "board"} & self.pending
        if real and board is None and building:
            w.statusBar().progress(_REAL_TOAST, realistic_progress_text(building),
                                   delay_ms=_REAL_TOAST_DELAY_MS)
        elif not building or not real:
            w.statusBar().end_progress(_REAL_TOAST)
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
        w._scene_status.setText(plain(" ".join(filter(None, notes))))
        w._scene_status.setVisible(bool(w._scene_status.text()))
        w._model_toggle.setVisible(bool(three and models and bodies))
        w._models_body.setVisible(
            not w._model_toggle.isHidden() and w._model_toggle.isChecked())
        w._outline_check.setVisible(board is None)
        self.real_active = board is not None
        w._sync_relief_controls()
        if board:
            w.layer_spacing_label.hide()
            w.layer_spacing_slider.hide()
        factor = 1 if board else w.layer_spacing_slider.value()
        bottom_z = -depth if board else (
            w._layer_z_for(w._physicals[-1]) if w._physicals else 0.0
        )
        gl.set_board_bottom_z(bottom_z)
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
            sides = (
                [("top", None, 0.0), ("bottom", None, -depth)]
                if three
                else [("bottom" if gl.from_bottom else "top", None, 0.0)]
            )
            # Board Features' realistic rows say what is drawn and how.
            drills = {(key, kind) for side, _, _ in sides
                      for key, kind, _tented in board.drills[side].values()}
            styles = w._realistic_feature_styles(sorted(drills))
            look = self.look()
            draws = board.draws(look, sides, three_d=three, styles=styles)
        if three and bodies:
            own_colours = w._model_colours_check.isChecked()
            for batch in getattr(models, "batches", ()):
                ranges = batch.ranges(w._models.visible)
                if not len(ranges[0]):
                    continue
                keys.append(batch.key)
                if not gl.has_surface_geometry(batch.key, self.token):
                    gl.set_surface_geometry(batch.key, batch.verts, self.token)
                z = -depth if batch.side == "bottom" else 0.0
                colour = (0.34, 0.36, 0.4, 1.0) if batch.approx else (0.19, 0.21, 0.24, 1.0)
                # The layer spacing stretches the board, not its parts.
                draws.append(SurfaceDraw(batch.key, colour, z=z, base=True,
                                         own_colours=own_colours, ranges=ranges,
                                         z_scale=1.0 / factor))
        gl.retain_surface_geometry(keys)
        gl.set_surface_draws(draws)

"""Current cuts: lines across the 2D board that read the current through them.

Hold Shift+Ctrl over the 2D board, move, and release: the line stays on the
board, labelled with the current crossing it on each visible layer, per net
(:mod:`fypa.current_cut` does the sum). Shift+C clears every cut. Each figure
is signed against the arrow drawn at the line's middle.

Only the copper on screen counts: the (layer, net) blocks the last render
drew (``_layer_probes``), so turning a layer or rail off drops it from the
figure. A cut that crosses none of it is not placed (a toast says why); a
placed cut whose copper is all hidden later is not drawn until it is shown
again. A cut whose end sits on a net's copper only cuts part of that copper
- current can flow round the end - and its line says so.
"""
from __future__ import annotations

import logging
import math

import numpy as np
import shapely.geometry as _sg

from fypa.current_cut import CutResult, cut_current, format_signed_current

log = logging.getLogger(__name__)

# A release closer than this to the anchor (screen px) places no cut - a
# Ctrl+Shift keyboard shortcut pressed over the board, not a drag.
_MIN_CUT_PX = 4.0


class _CurrentCutMixin:
    """Placed current cuts, their cached per-layer results and their labels."""

    # Each cut: {"n": number shown, "a": (x, y), "b": (x, y),
    # "results": {(layer_index, keep_id): CutResult}}.
    _current_cuts: list[dict]

    def _add_current_cut(self, a: tuple[float, float],
                         b: tuple[float, float]) -> bool:
        """Place a cut from ``a`` to ``b`` (world mm). ``False`` (nothing
        placed) when it is shorter than a few pixels, or crosses no visible
        solved copper - then a toast says so instead."""
        mpp = float(getattr(self, "_mm_per_pixel", 0.0) or 0.0)
        length = math.hypot(b[0] - a[0], b[1] - a[1])
        if length <= 0.0 or (mpp > 0.0 and length / mpp < _MIN_CUT_PX):
            return False
        n = max((c["n"] for c in self._current_cuts), default=0) + 1
        cut = {"n": n, "a": (float(a[0]), float(a[1])),
               "b": (float(b[0]), float(b[1])), "results": {}}
        if not self._current_cut_rows(cut):
            self.statusBar().showMessage(
                "No current cut placed: the line crosses no visible solved "
                "copper.", 4000)
            return False
        self._current_cuts.append(cut)
        self._refresh_current_cuts()
        for line, _warn in self._current_cut_lines(cut):
            log.info("Current cut: %s", line)
        return True

    def _clear_current_cuts(self) -> None:
        """Shift+C: remove every cut."""
        if not self._current_cuts:
            return
        self._current_cuts.clear()
        self._refresh_current_cuts()

    def _refresh_current_cuts(self) -> None:
        """Recompute the cuts against the copper on screen now and push them
        to the board. Run after every render, so a layer or rail switched
        off, a mode change or a new solve is reflected; per-layer results are
        cached, so only new cuts or newly shown layers cost a sum. Cuts are
        kept but not drawn in 3D."""
        gl = getattr(self, "_gl_viewer", None)
        if gl is None or not hasattr(gl, "set_current_cuts"):
            return
        if getattr(self, "_current_cuts_solution", None) is not self.solution:
            # A new solve (or another solution opened): old sums are stale.
            self._current_cuts_solution = self.solution
            for cut in self._current_cuts:
                cut["results"].clear()
        if not self._current_cuts or self.view_3d_box.isChecked():
            gl.set_current_cuts(None)
            return
        # A cut over only hidden copper is kept but not drawn.
        shown = [{"a": cut["a"], "b": cut["b"], "lines": lines}
                 for cut in self._current_cuts
                 if (lines := self._current_cut_lines(cut))]
        gl.set_current_cuts(shown or None)

    def _current_cut_lines(self, cut: dict) -> list[tuple[str, bool]]:
        """The label of one cut: ``(text, warn)`` rows, a header then one
        row per net it crosses (largest current first), with a per-layer
        breakdown when more than one layer carries it. Empty when it crosses
        no visible solved copper."""
        rows = self._current_cut_rows(cut)
        if not rows:
            return []
        lines: list[tuple[str, bool]] = [(f"Cut {cut['n']}", False)]
        for row in rows:
            text = f"{row['net']}  {format_signed_current(row['current_a'])}"
            if row["partial"]:
                text += "  (partial: line ends on copper)"
            lines.append((text, row["partial"]))
            if len(row["layers"]) > 1:
                lines.append(("   " + ", ".join(
                    f"{phys} {format_signed_current(i)}"
                    for phys, i in row["layers"]), False))
        return lines

    def _current_cut_rows(self, cut: dict) -> list[dict]:
        """Per net the cut crosses on a visible layer: ``net``,
        ``current_a`` (signed, + along the arrow), ``layers`` as
        ``[(physical, current_a)]`` and ``partial`` (an end of the line is
        on that net's copper on some layer)."""
        if self.solution is None:
            return []
        a, b = cut["a"], cut["b"]
        ends = (_sg.Point(a), _sg.Point(b))
        by_net: dict[str, dict] = {}
        for lp in getattr(self, "_layer_probes", None) or []:
            li = lp.get("layer_index")
            if li is None:
                continue
            keep = lp.get("tri_keep")
            key = (li, None if keep is None else id(keep))
            res = cut["results"].get(key)
            if res is None:
                res = cut["results"][key] = self._layer_cut_result(
                    li, a, b, keep)
            on_copper = False
            shape = lp.get("prepared_shape")
            if shape is not None:
                try:
                    on_copper = any(shape.intersects(p) for p in ends)
                except Exception:  # a bad shape only loses the warning
                    on_copper = False
            if res.edges == 0 and not on_copper:
                continue
            net = str(lp.get("net") or "?")
            row = by_net.setdefault(net, {"net": net, "current_a": 0.0,
                                          "layers": [], "partial": False})
            row["current_a"] += res.current_a
            row["layers"].append((str(lp.get("physical") or "?"),
                                  res.current_a))
            row["partial"] = row["partial"] or on_copper
        return sorted(by_net.values(), key=lambda r: -abs(r["current_a"]))

    def _layer_cut_result(self, layer_index: int, a, b,
                          keep: np.ndarray | None) -> CutResult:
        """The cut's current on one solution layer (one net on one physical
        layer), over the same meshes the heatmap draws."""
        arrays = self._layer_cut_arrays(layer_index)
        if arrays is None:
            return CutResult(0.0, 0)
        xys, tris, pot, cond = arrays
        if keep is not None and len(keep) != len(tris):
            keep = None
        return cut_current(xys, tris, pot, cond, a, b, keep=keep)

    def _layer_cut_arrays(self, layer_index: int):
        """``(xys, tris, potentials, per-triangle conductance)`` for one
        layer, concatenated over its drawn meshes in the heatmap's order
        (so a hidden-section mask lines up), cached on the layer's geometry
        entry. ``None`` for a layer with no triangles."""
        geom = self._layer_geometry(layer_index)
        cached = geom.get("_cut_arrays")
        if cached is not None:
            return cached or None
        kept = geom.get("_kept") or []
        if not kept or np.asarray(geom["tris"]).size == 0:
            geom["_cut_arrays"] = ()
            return None
        ls = self.solution.layer_solutions[layer_index]
        layer_g = float(self.solution.problem.layers[layer_index].conductance)
        tc = getattr(ls, "tri_conductances", None) or []
        conds = []
        for (tris_local, _pot, _pd, _n), mi in zip(
                kept, geom.get("_kept_mesh_idx") or []):
            m = len(tris_local)
            c = tc[mi] if mi < len(tc) and tc[mi] is not None else None
            conds.append(np.asarray(c, dtype=np.float64)
                         if c is not None and len(c) == m
                         else np.full(m, layer_g))
        arrays = (
            np.column_stack([geom["xs"], geom["ys"]]),
            np.asarray(geom["tris"]),
            np.concatenate([np.asarray(p, dtype=np.float64)
                            for (_t, p, _pd, _n) in kept]),
            np.concatenate(conds),
        )
        geom["_cut_arrays"] = arrays
        return arrays

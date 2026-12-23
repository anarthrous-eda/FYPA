"""Reference field for paired Board views. Each solve keeps its own mesh and samplers."""
from __future__ import annotations

import numpy as np

from fypa import whatif as W
from fypa.viewer.display import _split_composite_name
from fypa.viewer.probes import _ProbeMixin
from fypa.viewer.render import _RenderMixin


def comparable_layers(base, scenario):
    """The same stackup and solved nets, even when a via changed triangulation."""
    def signature(pair):
        solution, metadata = pair
        layers = tuple((r.get("layer_id"), r.get("name"))
                       for r in (metadata or {}).get("stackup", []))
        return layers, {layer.name for layer in solution.problem.layers}

    return signature(base) == signature(scenario)


class ReferenceMesh(_RenderMixin):
    """Draw and probe the reference with the Board's rail, layer and voltage settings.

    Separate caches are essential here. Matching layer numbers do not imply
    identical vertex positions, triangulations, conductivities or potentials.
    """
    _ensure_interpolator = _ProbeMixin._ensure_interpolator
    _probe_at_point = _ProbeMixin._probe_at_point
    _in_hidden_section = staticmethod(_ProbeMixin._in_hidden_section)

    def __init__(self, viewer, pair):
        self.solution, self.metadata = pair
        self._index_by_pair = {_split_composite_name(layer.name): i
                               for i, layer in enumerate(self.solution.problem.layers)}
        self._layer_cache = {}
        self._layer_geom_cache = {}
        self._no_current_meshes = None
        self._rail_geom_cache = None
        self._prism_tris_cache = {}
        self._layer_probes = []
        self._pump_busy_ui = viewer._pump_busy_ui
        self._layer_render_z = viewer._layer_render_z
        self._gl_viewer = viewer._gl_viewer
        self._focus_blocks_pick = viewer._focus_blocks_pick
        self._COPPER_THICKNESS_MM = viewer._COPPER_THICKNESS_MM
        self.view_3d_box = viewer.view_3d_box
        self._phys_name_to_layer_id = viewer._phys_name_to_layer_id
        self._phys_stackup_rank = viewer._phys_stackup_rank
        self._rail_to_members = viewer._rail_to_members
        self._effective_rail_members = viewer._effective_rail_members
        self._merged_hidden_sections = viewer._merged_hidden_sections
        self.methods = set()

    def build(self, viewer, phys_list, rails, mode, derive_fn, src_ref):
        self._selected_layer = viewer._selected_layer
        self._layer_eye_buttons = viewer._layer_eye_buttons
        x, y, z, v, tris, probes, mask = self._build_rail_arrays(phys_list, rails, derive_fn)
        self._layer_probes = probes
        offsets = {}
        if mode == "Voltage Drop":
            offsets = self._drop_references(rails, phys_list, probes)
        elif mode == "Voltage" and src_ref:
            offsets = self._source_return_offsets()
        if offsets:
            for b in self._mesh_blocks:
                start = b["v0"]
                v[start:start + b["n_vertices"]] -= offsets.get(b["net"], 0.0)
            for lp in probes:
                lp["value_offset"] = offsets.get(lp["net"], 0.0)
        return x, y, z, v, tris, mask

    def difference(self, viewer, values) -> bool:
        """Subtract the referenced base, or decline a partially matched map."""
        self.methods.clear()
        base = {(p["physical"], p["net"]): p for p in self._layer_probes}
        active = {(p["physical"], p["net"]): p for p in viewer._layer_probes}
        # A layer may exist in both solves but have no triangles in one
        # (for example after hiding a shorted section). Never leave an
        # absolute reading among the signed changes on the same scale.
        if not active.keys() <= base.keys():
            return False
        for block in viewer._mesh_blocks:
            if not block["visible"]:
                continue
            key = block["physical"], block["net"]
            src, dst = base[key], active[key]
            ref = self._layer_geometry(src["layer_index"])
            geom = viewer._layer_geometry(dst["layer_index"])
            mapped, method = W.map_field_to_points(
                np.column_stack((ref["xs"], ref["ys"])), ref["tris"], src["values"],
                geom["xs"], geom["ys"])
            self.methods.add(method)
            delta = (dst["values"] - dst.get("value_offset", 0.0)
                     - mapped + src.get("value_offset", 0.0))
            delta[~np.isfinite(delta)] = 0.0
            # Never overwrite the ordinary voltage sampler or its cached field.
            dst.update(values=delta, value_offset=0.0, interpolator=None, _cache_key=None)
            start = block["v0"]
            values[start:start + block["n_vertices"]].reshape(-1, delta.size)[:] = delta
        return True

    def paired(self, viewer, left, right):
        """One GPU upload, with a run boundary even between adjacent index ranges."""
        lx, ly, lz, lv, lt, lm = left
        rx, ry, rz, rv, rt, rm = right
        viewer._mesh_blocks = [
            *self._mesh_blocks,
            *(dict(b, v0=b["v0"] + lx.size, t0=b["t0"] + len(lt), scenario=True)
              for b in viewer._mesh_blocks),
        ]
        return (np.concatenate((lx, rx)), np.concatenate((ly, ry)), np.concatenate((lz, rz)),
                np.concatenate((lv, rv)), np.concatenate((lt, rt + lx.size)),
                np.concatenate((lm, rm)))


def swipe_readout(left, right, unit, labels=("Base", "Scenario")):
    """Never subtract samples from different nets or different physical layers."""
    def describe(hit):
        return f"{hit[0]:.6g} {unit}" if hit else "—"

    def location(hit):
        return f"{hit[1]['physical']} · {hit[1]['net']}" if hit else ""

    bits = [f"{labels[0]} {describe(left)}", f"{labels[1]} {describe(right)}"]
    if left and right and location(left) == location(right):
        bits.append(f"Δ {right[0] - left[0]:+.5g} {unit}")
        bits.append(location(right))
    elif left and right:
        bits.extend(("Δ —", f"{location(left)} / {location(right)}"))
    else:
        bits.append(location(left or right))
    return bits

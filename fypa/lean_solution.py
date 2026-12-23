"""Lean numeric-arrays representation of a padne ``Solution``.

padne's :class:`pdnsolver.solver.Solution` carries the full half-edge mesh
data structure (Vertex / Face / HalfEdge objects with cross-references).
That's exactly the right shape for the solver and the original padne UI,
but pickling it is wildly wasteful - a 71-vertex mesh balloons to ~42 KB
of pickle metadata when the actual data is ~2 KB of (x, y) floats and
triangle indices.

This module defines a parallel "lean" representation that stores only
the numpy arrays the viewer actually reads, and an adapter
:func:`to_lean_solution` that converts a padne Solution into it. Cache
pickles go from ~240 MB → ~3 MB on a typical 8-layer mid-sized board,
and load times drop from seconds to ~100 ms.

The viewer was refactored to consume the lean format directly, so all
new pickles are lean. The load path also accepts legacy padne pickles
and converts them on the fly for backward compatibility.
"""
from __future__ import annotations

import copyreg
import operator
import pickle
import time
from dataclasses import asdict, dataclass, field, is_dataclass
from itertools import chain
from typing import Any, cast

import numpy as np


@dataclass
class LeanLayer:
    """Per-(physical_layer, net) layer descriptor used by the viewer.

    All fields are pickle-cheap: name + numeric scalars + a Shapely
    Polygon/MultiPolygon (which Shapely serialises compactly via WKB)."""
    name: str
    conductance: float
    shape: Any                       # shapely Polygon | MultiPolygon
    layer_id: int = 0
    is_plane: bool = False
    plane_net_name: str | None = None


@dataclass
class LeanLayerSolution:
    """Per-padne-layer solve output as flat numpy arrays.

    The lists are per *connected component* of the layer's mesh (which
    padne builds one Mesh per component). All four lists have the same
    length and the i-th entry of each describes the i-th component.

    * ``vertex_xys[i]``     - ``(N_i, 2)`` float64
    * ``triangles[i]``      - ``(M_i, 3)`` int32 (indices into vertex_xys[i])
    * ``potentials[i]``     - ``(N_i,)`` float64 (per-vertex voltage, V)
    * ``power_densities[i]``- ``(M_i,)`` float64 (per-face W/mm²) OR
                              ``None`` if the solver didn't compute them
    """
    vertex_xys: list[np.ndarray]
    triangles: list[np.ndarray]
    potentials: list[np.ndarray]
    power_densities: list[np.ndarray | None]
    # Per-triangle sheet conductance per mesh; empty unless the
    # electro-thermal loop ran (otherwise the layer's ``conductance``).
    tri_conductances: list[np.ndarray] = field(default_factory=list)
    # Copper-sensitivity adjoint fields: key -> per-mesh float32 deltas plus
    # the per-mesh float64 offsets (pdnsolver.sensitivity.mesh_adjoint).
    # Pickles from before these existed lack the attributes entirely - read
    # them with getattr(..., None).
    adjoints: dict[str, list[np.ndarray | None]] = field(default_factory=dict)
    adjoint_offsets: dict[str, list[float]] = field(default_factory=dict)
    # The viewer interpolates rises within each mesh. Reports retain the raw peak.
    max_temperature_rise_c: float | None = None
    temperature_rises: list[np.ndarray] = field(default_factory=list)


@dataclass
class LeanProblem:
    """Subset of padne's :class:`Problem` actually consumed by the viewer.
    Networks / connections are deliberately omitted - they're solver
    inputs, not viewer inputs, and they pickle large."""
    layers: list[LeanLayer]
    project_name: str | None = None


@dataclass
class LeanSolution:
    problem: LeanProblem
    layer_solutions: list[LeanLayerSolution]
    solver_info: dict = field(default_factory=dict)
    # key -> {"objective_v", "current_a"} per solved sensitivity target (see
    # pdnsolver.solver.Solution.sensitivity). Absent on older pickles.
    sensitivity: dict = field(default_factory=dict)


def current_density_power(layer_solution, mesh_i: int, power_density,
                          conductance: float):
    """The per-face density to take a mesh's current density from.

    Every reader works the sheet current density out as ``sqrt(p * G)`` with
    the layer's sheet conductance ``G``. That holds while every triangle has
    that conductance. After an electro-thermal solve triangle ``k`` has its
    own, lower, ``g_k`` (``tri_conductances``) and dissipates
    ``p_k = g_k |grad V|^2``, so its sheet current density is
    ``g_k |grad V| = sqrt(p_k * g_k)``. This returns ``p_k * g_k / G``, which
    the readers' ``sqrt(p * G)`` turns into that figure, on a face or
    averaged onto a vertex. Without per-triangle conductances it returns
    ``power_density`` itself, so nothing changes for any other solve.

    The copper loss needs no such step: it is ``power_density`` times area.
    """
    per_tri = getattr(layer_solution, "tri_conductances", None) or []
    if power_density is None or mesh_i >= len(per_tri) or not conductance > 0.0:
        return power_density
    g = per_tri[mesh_i]
    if g is None or len(g) != len(power_density):
        return power_density
    return np.asarray(power_density, dtype=np.float64) * (
        np.asarray(g, dtype=np.float64) / conductance)


@dataclass
class _XYRows:
    coordinates: np.ndarray

    def __reduce__(self):
        # Old readers already have NumPy. Recreate ordinary [float, float]
        # lists once, with no FYPA-specific decoder in the pickle.
        return np.ndarray.tolist, (self.coordinates,)


@dataclass(eq=False)
class _PackedRings:
    """Compact primitive holes for read-only picking and ordinary pickle readers."""

    rows: _XYRows
    lengths: list[int]

    def __len__(self):
        return len(self.lengths)

    def __iter__(self):
        start = 0
        for length in self.lengths:
            yield self.rows.coordinates[start:start + length]
            start += length

    def __reduce__(self):
        # Equivalent to [rows[span] for span in spans] on load. The pickle
        # memo stores the shared coordinates once. Each slice produces a
        # separate, writable list, including any empty rings.
        spans = []
        start = 0
        for length in self.lengths:
            spans.append(slice(start, start + length))
            start += length
        # Pickle consumes the map only after rebuilding the ordinary list.
        rows = cast(list, self.rows)
        return list, (map(operator.getitem, [rows] * len(spans), spans),)


def primitive_holes(rings, blocks: dict | None):
    """Build a viewer block or ordinary editable XY lists for the public API.

    The reader interns repeated immutable rings across layers. Match only
    the exact same rings in the same order, within one metadata build.
    Keep source tuples alive until the local identity table is dropped.
    """
    if (blocks is not None and type(rings) is tuple and len(rings) >= 32
            and all(type(ring) is tuple for ring in rings)):
        try:
            key = tuple(map(id, rings))
            lengths = list(map(len, cast(tuple[tuple, ...], rings)))
            if key not in blocks:
                n = sum(lengths)
                xy = np.empty((n, 2), dtype=np.float64)
                for i, attr in enumerate(("x", "y")):
                    values = map(operator.attrgetter(attr), chain.from_iterable(rings))
                    xy[:, i] = np.fromiter(values, dtype=np.float64, count=n)
                # Read-only even through a view. No reference back to the board.
                blocks[key] = rings, np.frombuffer(xy.tobytes(), dtype=np.float64).reshape(-1, 2)
            # Use a distinct reducer per record. Pickle can share the buffer,
            # while each restored point must be a separate writable list.
            return _PackedRings(_XYRows(blocks[key][1]), lengths)
        except MemoryError:
            pass
    return [[[float(p.x), float(p.y)] for p in ring] for ring in rings]


def metadata_for_write(metadata):
    """Pack large primitive hole lists just for the writer.

    Preserve the live metadata and the on-disk reader contract. The native
    copy accepts only plain lists of Python float pairs. An older extension
    or a different record layout uses the ordinary pickle representation.
    """
    primitives = metadata.get("primitives") if isinstance(metadata, dict) else None
    if not isinstance(primitives, dict):
        return metadata
    from pdnsolver import solver

    pack = getattr(solver._native, "ring_coordinates", None)
    if pack is None:
        return metadata
    replacements = {}
    for key in ("regions", "shape_based_regions", "planes"):
        records = primitives.get(key)
        if type(records) is not list:
            continue
        for i, record in enumerate(records):
            if type(record) is not dict:
                continue
            holes = record.get("holes")
            if type(holes) is not list or len(holes) < 32:
                continue
            try:
                xy = pack(holes)
            except MemoryError:
                # A large coordinate block is an optional write optimisation.
                # Drop earlier copies too and serialize the live records.
                return metadata
            if xy is NotImplemented:
                continue
            if key not in replacements:
                replacements[key] = records.copy()
            # The extension validated every ring before returning the buffer.
            lengths = list(map(len, cast(list[list], holes)))
            replacements[key][i] = {**record, "holes": _PackedRings(_XYRows(xy), lengths)}
    if not replacements:
        return metadata
    return dict(metadata, primitives={**primitives, **replacements})


def _copper_reducer(layers):
    """Group adjacent float32 views for one write, if the layout is exact."""
    if type(layers) is not list or not layers or np.ndarray in copyreg.dispatch_table:
        return None
    from pdnsolver import solver

    span = getattr(solver._native, "copper_span", None)
    if span is None:
        return None
    rings = []
    for layer in layers:
        if type(layer) is not dict or type(layer.get("polygons")) is not list:
            return None
        for polygon in layer["polygons"]:
            if type(polygon) is not dict or type(polygon.get("holes")) is not list:
                return None
            rings.append(polygon.get("exterior"))
            rings.extend(polygon["holes"])
    if len(rings) < 128:
        return None
    block = span(rings)
    if block is NotImplemented:
        return None

    # The writer may see unrelated arrays or skip an already memoized
    # object. Only replace the exact views, in the verified order.
    index = offset = 0

    def reduce(array):
        nonlocal index, offset
        if index < len(rings) and array is rings[index]:
            start = offset
            index += 1
            offset += array.nbytes
            return np.ndarray, (array.shape, array.dtype, block, start)
        return array.__reduce_ex__(pickle.HIGHEST_PROTOCOL)

    return reduce


def dump_with_copper(stream, data, layers):
    """Dump an ordinary pickle with at most one coordinate block per chunk."""
    try:
        reduce = _copper_reducer(layers) if layers is not None else None
    except MemoryError:
        reduce = None
    if reduce is None:
        pickle.dump(data, stream, protocol=pickle.HIGHEST_PROTOCOL)
        return
    writer = pickle.Pickler(stream, protocol=pickle.HIGHEST_PROTOCOL)
    writer.dispatch_table = {**copyreg.dispatch_table, np.ndarray: reduce}
    writer.dump(data)


def check_mesh_indices(solution: LeanSolution) -> None:
    """Raise ``ValueError`` if a triangle names a vertex its mesh lacks.

    The native kernels and OpenGL index the vertices without checking, so a
    damaged or crafted solution file would read outside the arrays.
    """
    for layer in solution.layer_solutions:
        for xy, tri, potential in zip(layer.vertex_xys, layer.triangles,
                                      layer.potentials, strict=True):
            tri = np.asarray(tri)
            if tri.size and not (tri.dtype.kind in "iu" and tri.ndim == 2
                                 and tri.shape[1] == 3
                                 and tri.min() >= 0 and tri.max() < len(xy)):
                raise ValueError("the solution's copper mesh is damaged")
            if len(potential) != len(xy):
                raise ValueError("the solution's voltages don't match its copper mesh")


def to_lean_solution(padne_solution) -> LeanSolution:
    """Convert a padne :class:`Solution` into the lean numeric form.

    Walks the half-edge structure once and packs every mesh into flat
    numpy arrays. After this returns, the padne Solution can be
    discarded - the viewer no longer needs it.
    """
    # --- Lean Problem (just the per-layer descriptors) ---
    lean_layers: list[LeanLayer] = []
    for L in padne_solution.problem.layers:
        lean_layers.append(LeanLayer(
            name=getattr(L, "name", ""),
            conductance=float(getattr(L, "conductance", 0.0)),
            shape=getattr(L, "shape", None),
            layer_id=int(getattr(L, "layer_id", 0)),
            is_plane=bool(getattr(L, "is_plane", False)),
            plane_net_name=getattr(L, "plane_net_name", None),
        ))
    lean_problem = LeanProblem(
        layers=lean_layers,
        project_name=getattr(padne_solution.problem, "project_name", None),
    )

    # --- Lean layer solutions: flatten each Mesh half-edge to arrays ---
    #
    # Fast path: each Mesh built by Mesher.poly_to_mesh retains the source
    # triangle-soup arrays it was constructed from (_source_xys + _source_tris)
    # - vertex coordinates and triangle indices in the *exact* order required
    # by the lean format. Read them directly instead of walking the half-edge
    # graph in Python (used to be O(V + F) per mesh of pure interpreter work).
    # Slow path (legacy/handbuilt meshes without those attributes) falls back
    # to the original iteration so we never lose data.
    lean_layer_solutions: list[LeanLayerSolution] = []
    # The progress dialog needs regular GIL yields. Use the same 30 ms
    # cadence as GilYieldingWriter, including inside a layer with many
    # meshes. One Windows sleep per tiny layer can dwarf the conversion.
    next_yield = time.monotonic() + 0.030

    def _yield_if_due() -> None:
        nonlocal next_yield
        if time.monotonic() >= next_yield:
            time.sleep(0.001)
            next_yield = time.monotonic() + 0.030

    for ls in padne_solution.layer_solutions:
        _yield_if_due()
        n_meshes = len(ls.meshes)
        pds_src = ls.power_densities if ls.power_densities else [None] * n_meshes
        xys_list: list[np.ndarray] = []
        tris_list: list[np.ndarray] = []
        pots_list: list[np.ndarray] = []
        pds_list: list[np.ndarray | None] = []
        for mesh_i, (m, pot, pd) in enumerate(zip(ls.meshes, ls.potentials, pds_src)):
            if mesh_i and (mesh_i & 0x3F) == 0:
                _yield_if_due()
            n_v = len(m.vertices)
            src_xys = getattr(m, "_source_xys", None)
            src_tris = getattr(m, "_source_tris", None)
            if (src_xys is not None and src_tris is not None
                    and src_xys.shape[0] == n_v):
                # The mesh may be reused by a later solve. The viewer and
                # exports own writable arrays independent of that cache.
                xys = np.array(src_xys, dtype=np.float64, copy=True)
                tris = np.array(src_tris, dtype=np.int32, copy=True)
            else:
                xys = np.empty((n_v, 2), dtype=np.float64)
                for vt in m.vertices:
                    xys[vt.i, 0] = vt.p.x
                    xys[vt.i, 1] = vt.p.y
                # Triangles - skip any face that isn't a triangle (defensive;
                # padne's mesher only ever emits triangles).
                tri_rows: list[tuple[int, int, int]] = []
                for face in m.faces:
                    verts = list(face.vertices)
                    if len(verts) == 3:
                        tri_rows.append((verts[0].i, verts[1].i, verts[2].i))
                tris = (np.asarray(tri_rows, dtype=np.int32)
                        if tri_rows else np.empty((0, 3), dtype=np.int32))
            xys_list.append(xys)
            tris_list.append(tris)
            pots_list.append(np.asarray(pot.values, dtype=np.float64))
            if pd is not None:
                pds_list.append(np.asarray(pd.values, dtype=np.float64))
            else:
                pds_list.append(None)
        lean_layer_solutions.append(LeanLayerSolution(
            vertex_xys=xys_list,
            triangles=tris_list,
            potentials=pots_list,
            power_densities=pds_list,
            temperature_rises=[np.asarray(r.values, dtype=np.float32) for r in
                               (getattr(ls, "temperature_rises", None) or [])],
            max_temperature_rise_c=max(
                (float(np.max(rise.values)) for rise in (getattr(ls, "temperature_rises", None) or ())
                 if rise.values.size), default=None),
            tri_conductances=[np.asarray(c, dtype=np.float64) for c in
                              (getattr(ls, "tri_conductances", None) or [])],
            adjoints={k: list(v) for k, v in
                      (getattr(ls, "adjoints", None) or {}).items()},
            adjoint_offsets={k: list(v) for k, v in
                             (getattr(ls, "adjoint_offsets", None) or {}).items()},
        ))

    # solver_info on padne is a SolverInfo dataclass; on lean we store
    # it as a plain dict (pickle-cheap, no padne import required to read).
    raw_info = getattr(padne_solution, "solver_info", None)
    if raw_info is None:
        info_dict: dict = {}
    elif is_dataclass(raw_info):
        info_dict = asdict(raw_info)
    elif isinstance(raw_info, dict):
        info_dict = dict(raw_info)
    else:
        info_dict = {k: getattr(raw_info, k) for k in dir(raw_info)
                     if not k.startswith("_") and not callable(getattr(raw_info, k))}
    # The conservation self-check (fypa.selfcheck) needs the networks, which
    # the lean form drops, so it runs here and its summary travels with the
    # solve for the report. ``None`` when there is nothing to check.
    if "self_check" not in info_dict:
        from fypa.selfcheck import solve_time_check
        self_check = solve_time_check(padne_solution)
        if self_check is not None:
            info_dict["self_check"] = self_check
    return LeanSolution(
        problem=lean_problem,
        layer_solutions=lean_layer_solutions,
        solver_info=info_dict,
        sensitivity=dict(getattr(padne_solution, "sensitivity", None) or {}),
    )

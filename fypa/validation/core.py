"""Shared pieces of the validation cases.

A case builds a small board in code, solves it with the production solver,
and returns :class:`Check` rows: FYPA's figure beside the known one, with
the pass mark for that row. The test suite asserts the rows, ``tools/
validation_numbers.py`` prints them as the tables in ``docs/validation.md``.

Everything read from a solution here goes through the code a real design
uses: potentials from the solver, current density from the solver's own
per-triangle power density converted exactly as the viewer and the report
convert it, vertex values averaged as the heatmap averages them, and cut
currents from :func:`fypa.current_cut.cut_current`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np
from shapely.geometry import MultiPolygon

from fypa.altium_geometry import (
    DEFAULT_COPPER_CONDUCTIVITY_S_PER_MM,
    volume_current_density,
)
from fypa.current_cut import cut_current
from fypa.solution_sampling import face_to_vertex_average
from pdnsolver import mesh as M
from pdnsolver import problem as P
from pdnsolver import solver as S

# FYPA's copper conductivity at 20 °C (5.95e4 S/mm), the default a solve uses.
SIGMA_S_PER_MM = DEFAULT_COPPER_CONDUCTIVITY_S_PER_MM
T_1OZ_MM = 0.035
T_2OZ_MM = 0.070
G_1OZ = SIGMA_S_PER_MM * T_1OZ_MM   # sheet conductance, S
RS_1OZ = 1.0 / G_1OZ                # sheet resistance, Ω/square

# Pass marks, as fractions (see docs/roadmap-validation.md).
TOL_VOLTAGE = 0.01
TOL_VIA = 0.005
# A row that is printed but carries no pass mark: the true value is
# singular, or the figure is shown to make a point about the measure itself.
REPORT_ONLY = math.inf

# The fine meshes every case is repeated at. Voltage and via cases stop at
# 0.15 mm: a pad's outline is seeded every 0.1 mm whatever the mesh size, so
# a finer mesh no longer follows a pad's edge any better (two pads close
# together then read about 1 % high). Current density is compared inside the
# copper, away from the pads, and is taken to 0.075 mm.
FINE_MESH_MM = 0.15
FINE_DENSITY_MESH_MM = 0.075


def is_fine(mesh_size: float | None) -> bool:
    return mesh_size is not None and mesh_size <= 0.2


def density_tol(mesh_size: float | None, near: bool = False) -> float:
    """Pass mark for one current density value.

    A triangle carries one value, so the error is first order in the element
    size over the distance in which the field changes. In a trace, or far
    from any feature, that is 2 % at the default mesh and 1 % at the fine
    one. ``near`` is for a point within a few elements of a small pad, a
    hole or a corner, where the field changes quickly: 6 % and 3 %.
    """
    if is_fine(mesh_size):
        return 0.03 if near else 0.01
    return 0.06 if near else 0.02


def rms_tol(mesh_size: float | None, near: bool = False) -> float:
    """Pass mark, in percent, for an area-weighted RMS error over a shape."""
    if is_fine(mesh_size):
        return 0.5
    return 3.0 if near else 2.0


@dataclass(frozen=True)
class Check:
    """One row of a validation table."""

    group: str          # table the row belongs to
    case: str           # row label
    got: float          # FYPA
    exact: float        # the reference
    unit: str
    tol: float          # pass mark: relative, or in ``unit`` when ``absolute``
    absolute: bool = False

    @property
    def error(self) -> float:
        """Relative error, or the plain difference for an absolute row."""
        if self.absolute or self.exact == 0.0:
            return self.got - self.exact
        return (self.got - self.exact) / self.exact

    @property
    def passed(self) -> bool:
        return math.isfinite(self.got) and abs(self.error) <= self.tol

    @property
    def asserted(self) -> bool:
        """False for a row that is reported without a pass mark."""
        return math.isfinite(self.tol)

    def describe(self) -> str:
        err = (f"{self.error:+.4g} {self.unit}" if self.absolute
               else f"{self.error:+.3%}")
        if not self.asserted:
            mark = "none"
        elif self.absolute:
            mark = f"{self.tol:g} {self.unit}"
        else:
            mark = f"{self.tol:.2%}"
        return (f"{self.group}: {self.case}: FYPA {self.got:.6g} {self.unit}, "
                f"reference {self.exact:.6g} {self.unit}, error {err} "
                f"(pass mark {mark})")


@dataclass
class Faces:
    """Every triangle of one layer: centroid, area and current density."""

    xy: np.ndarray       # (M, 2) centroids, mm
    area: np.ndarray     # (M,) mm²
    j: np.ndarray        # (M,) A/mm² of copper cross-section


@dataclass
class Solved:
    """A solved board with the reads the cases need."""

    solution: S.Solution
    layers: list[P.Layer]

    def _meshes(self, layer: int):
        ls = self.solution.layer_solutions[layer]
        for i, (msh, pot) in enumerate(zip(ls.meshes, ls.potentials)):
            xy = np.asarray(msh._source_xys, dtype=np.float64)
            tris = np.asarray(msh._source_tris, dtype=np.int64)
            v = np.asarray(pot.values, dtype=np.float64)
            p = np.asarray(ls.power_densities[i].values, dtype=np.float64)
            yield xy, tris, v, p

    def vertex_near(self, layer: int, x: float, y: float
                    ) -> tuple[float, float, float]:
        """The mesh vertex nearest (x, y): (potential, vx, vy)."""
        best = (math.inf, math.nan, math.nan, math.nan)
        for xy, _tris, v, _p in self._meshes(layer):
            d = np.hypot(xy[:, 0] - x, xy[:, 1] - y)
            i = int(np.argmin(d))
            if d[i] < best[0]:
                best = (float(d[i]), float(v[i]), float(xy[i, 0]),
                        float(xy[i, 1]))
        return best[1], best[2], best[3]

    def v_at(self, layer: int, x: float, y: float) -> float:
        """Potential at the mesh vertex nearest (x, y)."""
        return self.vertex_near(layer, x, y)[0]

    def _face_j(self, layer: int, p: np.ndarray) -> np.ndarray:
        # The viewer's and the report's conversion: sheet density
        # sqrt(p * G) in A/mm of width, over the copper thickness.
        g = self.layers[layer].conductance
        return volume_current_density(
            np.sqrt(np.maximum(p * g, 0.0)), g, SIGMA_S_PER_MM)

    def faces(self, layer: int) -> Faces:
        """Per-triangle current density, the values the report's peak uses."""
        cs, areas, js = [], [], []
        for xy, tris, _v, p in self._meshes(layer):
            pts = xy[tris]
            cs.append(pts.mean(axis=1))
            e1, e2 = pts[:, 1] - pts[:, 0], pts[:, 2] - pts[:, 0]
            areas.append(0.5 * np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]))
            js.append(self._face_j(layer, p))
        return Faces(np.concatenate(cs), np.concatenate(areas),
                     np.concatenate(js))

    def vertices(self, layer: int) -> tuple[np.ndarray, np.ndarray]:
        """Per-vertex current density, the values the heatmap draws: each
        vertex takes the mean of the triangles round it. Returns (xy, J)."""
        xys, js = [], []
        for xy, tris, _v, p in self._meshes(layer):
            pv = face_to_vertex_average(tris, p, xy.shape[0])
            xys.append(xy)
            js.append(self._face_j(layer, pv))
        return np.concatenate(xys), np.concatenate(js)

    def cut(self, layer: int, a: tuple[float, float],
            b: tuple[float, float]) -> float:
        """Current through the segment a -> b, as the Current Cut tool reads
        it (positive to the right of a -> b)."""
        g = self.layers[layer].conductance
        return sum(cut_current(xy, tris, v, g, a, b).current_a
                   for xy, tris, v, _p in self._meshes(layer))

    def loop(self, layer: int, x: float, y: float, half: float) -> float:
        """Net current leaving the square of half-side ``half`` centred on
        (x, y), through the copper of one layer."""
        c = [(x - half, y - half), (x + half, y - half),
             (x + half, y + half), (x - half, y + half)]
        # Walking anticlockwise, "to the right" is outward.
        return sum(self.cut(layer, c[i], c[(i + 1) % 4]) for i in range(4))


def layer(shape, name: str = "F.Cu", thickness_mm: float = T_1OZ_MM) -> P.Layer:
    geom = shape if isinstance(shape, MultiPolygon) else MultiPolygon([shape])
    return P.Layer(shape=geom, name=name,
                   conductance=SIGMA_S_PER_MM * thickness_mm)


# A terminal that sits on more than one pad joins them through links this
# small (ohms): a node attaches to one pad only, and a link a million times
# below any copper resistance here does not move the result.
TIE_OHM = 1e-8


def drive(ends_a, ends_b, current: float = 1.0) -> P.Network:
    """A current source between two terminals. Each terminal is one or more
    ``(layer, region)`` pad patches, so a terminal that sits on two layers
    is two entries. Current flows through the copper from A to B.

    An entry may carry a third item, the attach point, for a pad whose own
    centroid is off the copper; it defaults to the region's centroid.
    """
    conns: list[P.Connection] = []
    elements: list[P.BaseLumped] = []
    terminals: list[P.NodeID] = []
    for ends in (ends_a, ends_b):
        common = P.NodeID()
        for i, end in enumerate(ends):
            lay, reg = end[0], end[1]
            point = end[2] if len(end) > 2 else reg.centroid
            node = common if i == 0 else P.NodeID()
            conns.append(P.Connection(layer=lay, point=point,
                                      node_id=node, region=reg))
            if i:
                elements.append(P.Resistor(a=common, b=node,
                                           resistance=TIE_OHM))
        terminals.append(common)
    a, b = terminals
    elements.append(P.CurrentSource(f=b, t=a, current=current))
    return P.Network(connections=conns, elements=elements)


def solve(layers: list[P.Layer], networks: list[P.Network],
          mesh_size: float | None = None) -> Solved:
    """Solve at the default mesh, or at ``mesh_size`` mm."""
    S.free_mesh_assembly_cache()
    prob = P.Problem(layers=layers, networks=networks,
                     project_name="validation")
    cfg = M.Mesher.Config(maximum_size=mesh_size) if mesh_size else None
    return Solved(S.solve(prob, mesher_config=cfg), layers)


def mesh_label(mesh_size: float | None) -> str:
    return "default mesh" if mesh_size is None else f"{mesh_size:g} mm mesh"


def field_error(faces: Faces, exact, keep: np.ndarray) -> tuple[float, float]:
    """Relative error of the per-triangle current density against
    ``exact(x, y)`` at each centroid, over the triangles in ``keep``:
    (area-weighted RMS, worst)."""
    ref = exact(faces.xy[keep, 0], faces.xy[keep, 1])
    rel = (faces.j[keep] - ref) / ref
    w = faces.area[keep]
    return float(np.sqrt(np.sum(w * rel * rel) / np.sum(w))), float(
        np.max(np.abs(rel)))


def j_near(faces: Faces, x: float, y: float) -> tuple[float, float, float]:
    """The triangle whose centroid is nearest (x, y): (J, cx, cy)."""
    i = int(np.argmin(np.hypot(faces.xy[:, 0] - x, faces.xy[:, 1] - y)))
    return float(faces.j[i]), float(faces.xy[i, 0]), float(faces.xy[i, 1])

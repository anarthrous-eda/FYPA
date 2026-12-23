"""The plane pair as a lossy 2-D cavity: an N-port impedance matrix between
named ports, at every frequency, from one mesh.

**The equation.** Between a rail plane and its return plane, separation
``h``, the voltage ``V`` obeys

    ∇·(∇V / Z_ser) − Y_sh · V = −J

where ``Z_ser = jωμ0·h + Z_s,rail + Z_s,return`` is the series impedance per
square (plane-pair inductance plus each plane's skin-effect surface
impedance) and ``Y_sh = jω·ε0·εr·(1 − j·tanδ)/h`` the shunt admittance per
unit area (plane capacitance with dielectric loss). On P1 triangles this is

    (K / Z_ser + Y_sh · M) · V = I

with ``K`` the cotangent Laplacian and ``M`` the (lumped) mass matrix from
:mod:`pdnsolver.fem`.

**Why modal.** Multiply through by ``Z_ser``: ``(K + s·M) V = Z_ser·I`` with
the complex scalar ``s = Z_ser·Y_sh``. Every frequency shares the same real
``K`` and ``M``, so one generalised eigen-decomposition ``K φ = λ M φ``
gives the answer at all frequencies:

    V = Z_ser · Σ_n φ_n φ_nᵀ I / (λ_n + s)

The constant mode of each connected island (λ = 0) is the plane capacitance,
handled exactly. Modes above the ones computed are folded into a static
correction - the full static (``s → 0``) solution minus the computed modes'
static parts - which is exact at low frequency and accurate as long as the
kept modes reach well past the highest frequency of interest. Only real
sparse factorisations are needed, which keeps PARDISO usable (its Python
binding is real-only), and the sweep itself costs a few dense operations per
frequency.

**Levels.** With no modes kept the same model is the *quasi-static* level:
static plane inductance between every pair of ports plus plane
capacitance - position-dependent, no resonances.

**Ports.** A port is an equipotential patch: every mesh vertex within its
radius of one of its points is tied into one degree of freedom (the same
finite-size port the Tier-2 solve uses). The patch outline is seeded into
the mesh, with rings grading outward (:func:`pdnsolver.fem.patch_seed_xy`),
so the spreading inductance follows the port radius and not the element
size. A port whose via sits inside an earlier port's patch is that port
electrically; :attr:`CavityModel.alias` maps every label to the port that
carries it.

**Simplification.** Anti-pad holes smaller than about one element are
filled before meshing - they barely change the inductance at these length
scales and would otherwise dominate the element count - and the plane
capacitance is scaled back to the true copper area per island.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import numpy as np
import scipy.sparse as sp
import shapely
import shapely.geometry
import shapely.ops
from fypa._pour_repair import is_valid
from scipy.sparse.csgraph import connected_components

from pdnsolver import fem
from pdnsolver.deep_stack import simplify

from fypa.caploop.constants import MU0_H_PER_MM
from fypa.caploop.impedance import DEFAULT_DK, EPS0_F_PER_MM
from fypa.caploop.tier2_fem import fill_port_holes

log = logging.getLogger(__name__)

COPPER_SIGMA_S_PER_MM = 5.8e4          # 5.8e7 S/m
C_MM_PER_S = 2.99792458e11

# Target element counts per accuracy setting (over the whole cavity).
_ELEMENTS = {"speed": 2500, "balanced": 7000, "accuracy": 18000}
# Whatever the sweep asks for: about 0.5 mm over a 450 x 450 mm plane.
_MAX_ELEMENTS = 800_000
# Kept modes must reach this multiple of the highest swept frequency.
_MODE_MARGIN = 2.0
# Most resonances the eigen-solve returns; a big board swept high can have
# more below the margin, and then the kept set stops short of it.
_MAX_MODES = 400


class CavityError(Exception):
    pass


@dataclass(frozen=True)
class PortSpec:
    label: str
    xys: tuple[tuple[float, float], ...]
    radius_mm: float
    kind: str = "cap"      # "cap", "probe", "vrm", "virtual"


@dataclass(frozen=True)
class Physics:
    h_mm: float
    er: float = DEFAULT_DK      # the documented fallback when the stackup has none
    tand: float = 0.02
    t_rail_mm: float = 0.035
    t_return_mm: float = 0.035
    sigma: float = COPPER_SIGMA_S_PER_MM

    def surface_z(self, omega: np.ndarray, t_mm: float) -> np.ndarray:
        """Surface impedance per square of one plane: exact for a slab fed
        from one side, ``1/(σt)`` at DC and ``(1+j)/(σδ)`` at high f."""
        w = np.maximum(np.asarray(omega, dtype=np.float64), 1e-3)
        delta = np.sqrt(2.0 / (w * MU0_H_PER_MM * self.sigma))
        x = (1 + 1j) * t_mm / delta
        with np.errstate(over="ignore", invalid="ignore"):
            coth = np.where(np.abs(x) > 30, 1.0 + 0j,
                            np.cosh(x) / np.sinh(np.where(np.abs(x) > 30, 1.0,
                                                          x)))
        return (1 + 1j) / (self.sigma * delta) * coth

    def series(self, omega: np.ndarray) -> np.ndarray:
        w = np.asarray(omega, dtype=np.float64)
        return (1j * w * MU0_H_PER_MM * self.h_mm
                + self.surface_z(w, self.t_rail_mm)
                + self.surface_z(w, self.t_return_mm))

    def shunt(self, omega: np.ndarray) -> np.ndarray:
        w = np.asarray(omega, dtype=np.float64)
        return 1j * w * EPS0_F_PER_MM * self.er * (1 - 1j * self.tand) \
            / self.h_mm

    def mode_frequency(self, lam: np.ndarray) -> np.ndarray:
        return np.sqrt(np.maximum(lam, 0.0)
                       / (MU0_H_PER_MM * EPS0_F_PER_MM * self.er)) \
            / (2.0 * math.pi)

    def lam_for(self, f_hz: float) -> float:
        w = 2.0 * math.pi * f_hz
        return w * w * MU0_H_PER_MM * EPS0_F_PER_MM * self.er

    def mode_q(self, f_hz: np.ndarray) -> np.ndarray:
        w = 2.0 * math.pi * np.maximum(np.asarray(f_hz, dtype=np.float64),
                                       1.0)
        rs = (self.surface_z(w, self.t_rail_mm).real
              + self.surface_z(w, self.t_return_mm).real)
        return 1.0 / (self.tand + rs / (w * MU0_H_PER_MM * self.h_mm))


@dataclass
class CavityModel:
    physics: Physics
    labels: list[str]                       # one per port
    kinds: list[str]
    alias: dict[str, int]                   # every requested label → port
    mesh: fem.TriMesh
    node_dof: np.ndarray                    # per mesh node: dof, or -1
    port_dof: np.ndarray                    # per port: dof
    island_of_dof: np.ndarray
    island_area: np.ndarray                 # true copper area per island
    port_island: np.ndarray
    lam: np.ndarray                         # kept modes
    phi_ports: np.ndarray                   # (n_ports, n_modes)
    phi: np.ndarray = field(repr=False)     # (n_dof, n_modes)
    g0: np.ndarray = field(repr=False)      # (n_ports, n_ports) static
    x0: np.ndarray = field(repr=False)      # (n_dof, n_ports) static fields
    f_modes_max_hz: float = 0.0
    notes: list[str] = field(default_factory=list)
    meshed_area_mm2: float = 0.0
    true_area_mm2: float = 0.0

    @property
    def n_ports(self) -> int:
        return len(self.labels)

    def has_modes(self) -> bool:
        return self.lam.size > 0

    def plane_capacitance_f(self) -> float:
        return float(EPS0_F_PER_MM * self.physics.er * self.true_area_mm2
                     / self.physics.h_mm)

    def modes(self) -> list[tuple[float, float]]:
        f = self.physics.mode_frequency(self.lam)
        q = self.physics.mode_q(f)
        return list(zip(f.tolist(), q.tolist()))

    # --- the sweep ------------------------------------------------------------

    def z_matrix(self, freqs_hz: np.ndarray, level: str = "plane"
                 ) -> np.ndarray:
        """(F, n, n) port impedance matrix. ``level`` "quasi" drops the
        resonant modes (static inductance + plane capacitance only)."""
        f = np.asarray(freqs_hz, dtype=np.float64)
        w = 2.0 * math.pi * f
        zser = self.physics.series(w)
        ysh = self.physics.shunt(w)
        n = self.n_ports
        out = np.empty((f.size, n, n), dtype=np.complex128)
        out[:] = zser[:, None, None] * self.g0[None, :, :]
        # Plane capacitance of each island, seen by its own ports.
        for k, area in enumerate(self.island_area):
            q = (self.port_island == k).astype(np.float64)
            if not q.any():
                continue
            out += (np.outer(q, q)[None, :, :]
                    / (ysh * area)[:, None, None])
        if level == "plane" and self.lam.size:
            s = zser * ysh
            # 1/(λ+s) − 1/λ, per frequency and mode.
            coef = (1.0 / (self.lam[None, :] + s[:, None])
                    - 1.0 / self.lam[None, :])
            pp = self.phi_ports
            out += zser[:, None, None] * np.einsum(
                "fm,im,jm->fij", coef, pp, pp, optimize=True)
        return out

    def node_voltages(self, freq_hz: float, port_currents: np.ndarray,
                      level: str = "plane") -> np.ndarray:
        """Voltage at every mesh node for the given port injections (A,
        complex). Nodes not on a port-carrying island read NaN."""
        w = np.asarray([2.0 * math.pi * freq_hz])
        zser = self.physics.series(w)[0]
        ysh = self.physics.shunt(w)[0]
        i = np.asarray(port_currents, dtype=np.complex128)
        v = zser * (self.x0 @ i)
        if level == "plane" and self.lam.size:
            s = zser * ysh
            coef = 1.0 / (self.lam + s) - 1.0 / self.lam
            v = v + zser * (self.phi @ (coef * (self.phi_ports.T @ i)))
        for k, area in enumerate(self.island_area):
            q = (self.port_island == k)
            if not q.any():
                continue
            v = v + (self.island_of_dof == k) * (np.sum(i[q]) / (ysh * area))
        out = np.full(self.mesh.n_nodes, np.nan + 0j)
        ok = self.node_dof >= 0
        out[ok] = v[self.node_dof[ok]]
        return out

    def mode_shape(self, index: int) -> np.ndarray:
        out = np.full(self.mesh.n_nodes, np.nan)
        ok = self.node_dof >= 0
        out[ok] = self.phi[self.node_dof[ok], index]
        return out


# --- construction ------------------------------------------------------------

def _as_polys(shape) -> list[shapely.geometry.Polygon]:
    if shape is None or shape.is_empty:
        return []
    if shape.geom_type == "Polygon":
        return [shape]
    return [g for g in getattr(shape, "geoms", []) if g.geom_type == "Polygon"
            and not g.is_empty]


def _fill_small_holes(poly: shapely.geometry.Polygon, min_area: float,
                      tol: float) -> shapely.geometry.Polygon:
    keep = [r for r in poly.interiors
            if shapely.geometry.Polygon(r).area >= min_area]
    out = shapely.geometry.Polygon(poly.exterior, keep)
    if tol > 0:
        out = simplify(out, tol)
    if not is_valid(out):
        out = out.buffer(0)
    if out.geom_type == "MultiPolygon":
        out = max(out.geoms, key=lambda g: g.area)
    return out


def _port_seeds(filled: shapely.geometry.Polygon, ports: list[PortSpec],
                size: float) -> np.ndarray:
    """Mesh seeds that resolve every port patch on one island, placed as the
    Tier-2 solve and the DC solver place them for a pad
    (:func:`pdnsolver.fem.patch_seed_xy`): the via centre, samples around
    the patch outline at its radius, and rings grading outward to the
    element size, stopping halfway to the nearest other port's via.

    Without the outline the patch is usually one vertex, whose effective
    radius is a fraction of the local element size whatever radius was
    asked for - the spreading inductance then follows the mesh, not the
    via. A via just off the copper (in a clearance) gets one vertex pulled
    inside the boundary instead."""
    sites = [(x, y, k, p.radius_mm) for k, p in enumerate(ports)
             for (x, y) in p.xys]
    if not sites:
        return np.empty((0, 2))
    xy = np.asarray([(s[0], s[1]) for s in sites], dtype=np.float64)
    owner = np.asarray([s[2] for s in sites])
    inside = shapely.contains_xy(filled, xy[:, 0], xy[:, 1])
    chunks: list[np.ndarray] = []
    rep = None
    for i, (x, y, k, r) in enumerate(sites):
        if inside[i]:
            other = owner != k
            reach = (0.5 * float(np.min(np.hypot(*(xy[other] - xy[i]).T)))
                     if other.any() else math.inf)
            disc = shapely.geometry.Point(x, y).buffer(max(r, 1e-3),
                                                       quad_segs=16)
            chunks.append(fem.patch_seed_xy(disc, (x, y), size, reach))
            continue
        pt = shapely.geometry.Point(x, y)
        if filled.distance(pt) <= max(r * 4, size):
            q = shapely.ops.nearest_points(filled, pt)[0]
            # Pull the seed just inside the boundary.
            if rep is None:
                rep = filled.representative_point()
            dx, dy = rep.x - q.x, rep.y - q.y
            norm = math.hypot(dx, dy) or 1.0
            chunks.append(np.asarray([[q.x + 1e-3 * dx / norm,
                                       q.y + 1e-3 * dy / norm]]))
    if not chunks:
        return np.empty((0, 2))
    seeds = np.concatenate(chunks)
    keep = shapely.contains_xy(filled, seeds[:, 0], seeds[:, 1])
    return seeds[keep]


def element_size(total_area: float, accuracy: str, f_max_hz: float,
                 er: float, level: str) -> float:
    size = fem.characteristic_size(
        shapely.geometry.box(0, 0, math.sqrt(max(total_area, 1e-6)),
                             math.sqrt(max(total_area, 1e-6))),
        _ELEMENTS.get(accuracy, _ELEMENTS["balanced"]), floor=0.15,
        ceiling=8.0)
    if level == "plane" and f_max_hz > 0:
        wavelength = C_MM_PER_S / (f_max_hz * math.sqrt(max(er, 1.0)))
        size = min(size, wavelength / 12.0)
    # The sweep's top frequency and the stackup come from files.
    return max(size, 0.15, math.sqrt(max(total_area, 0.0) / _MAX_ELEMENTS))


def build_cavity(shape, physics: Physics, ports: list[PortSpec],
                 f_max_hz: float = 1e9, accuracy: str = "balanced",
                 level: str = "plane", progress=None,
                 cancel=None) -> CavityModel:
    """Mesh the cavity, tie the ports, and factorise / decompose it."""
    def _tick(msg: str) -> None:
        if progress is not None:
            progress(msg)
        if cancel is not None and cancel():
            raise CavityError("cancelled")

    polys = _as_polys(shape)
    if not polys:
        raise CavityError("the cavity has no copper")
    if not ports:
        raise CavityError("no ports on the cavity")
    true_area = sum(p.area for p in polys)
    size = element_size(true_area, accuracy, f_max_hz, physics.er, level)
    notes: list[str] = []

    _tick("Meshing the plane pair")
    meshes: list[fem.TriMesh] = []
    true_areas: list[float] = []
    kept: list[shapely.geometry.Polygon] = []
    sheets: list[shapely.geometry.Polygon] = []
    for poly in polys:
        if poly.area < 4 * size * size:
            continue      # slivers carry no port current worth modelling
        filled = _fill_small_holes(poly, 2.0 * size * size, 0.1 * size)
        if filled.is_empty or filled.area <= 0:
            continue
        kept.append(poly)
        sheets.append(filled)
    # A hole big enough to be kept is still filled round a port's own via, as
    # in Tier 2: the port's radius is set, not the hole's.
    sheets = fill_port_holes(
        sheets, [xy for p in ports for xy in p.xys],
        [max(4.0 * p.radius_mm, size) for p in ports for _ in p.xys])
    for poly, filled in zip(kept, sheets):
        seeds = _port_seeds(filled, ports, size)
        try:
            m = fem.triangulate(filled, seeds if seeds.shape[0] else None,
                                max_size=size, min_angle=25.0,
                                grading=3.0 if accuracy != "accuracy" else 2.0)
        except Exception as e:  # noqa: BLE001 - one bad island is not fatal
            log.warning("Cavity island near %s could not be meshed: %s",
                        poly.bounds, e)
            notes.append(f"A copper island near ({poly.centroid.x:.1f}, "
                         f"{poly.centroid.y:.1f}) mm could not be meshed.")
            continue
        if m.n_tris:
            meshes.append(m)
            true_areas.append(poly.area)
    if not meshes:
        raise CavityError("the cavity could not be meshed")
    mesh, island_of_node = fem.merge_meshes(meshes)
    _tick(f"Plane pair meshed: {mesh.n_nodes} nodes")

    # --- ports -> node groups ------------------------------------------------
    owner = -np.ones(mesh.n_nodes, dtype=np.int64)
    port_nodes: list[np.ndarray] = []
    labels: list[str] = []
    kinds: list[str] = []
    alias: dict[str, int] = {}
    from scipy.spatial import cKDTree
    tree = cKDTree(mesh.xy)
    placed: list[tuple[np.ndarray, float, int]] = []   # (xys, radius, port)
    for spec in ports:
        # A port whose via sits inside an earlier port's patch is that port
        # (coincident vias share one hole in the plane).
        mine = np.asarray(spec.xys, dtype=np.float64).reshape(-1, 2)
        same = next((idx for (xys, r, idx) in placed
                     if np.min(np.hypot(*(xys[:, None, :] - mine[None, :, :]
                                          ).reshape(-1, 2).T)) < r), None)
        if same is not None:
            alias[spec.label] = same
            continue
        found: list[int] = []
        for (x, y) in spec.xys:
            # The patch outline is seeded at exactly the radius; the small
            # tolerance keeps those vertices inside it.
            near = tree.query_ball_point(
                (x, y), max(spec.radius_mm, 1e-3) * (1 + 1e-6) + 1e-9)
            if not near:
                d, j = tree.query((x, y))
                if d <= max(spec.radius_mm * 4, 1.5 * size):
                    near = [int(j)]
            found.extend(int(j) for j in near)
        if not found:
            notes.append(f"{spec.label}: not on this plane pair - left out.")
            continue
        found_arr = np.unique(np.asarray(found, dtype=np.int64))
        free = found_arr[owner[found_arr] < 0]
        if free.size == 0:
            # Every vertex already belongs to another port: same port.
            alias[spec.label] = int(owner[found_arr[0]])
            continue
        idx = len(labels)
        owner[free] = idx
        placed.append((mine, max(spec.radius_mm, 1e-3), idx))
        labels.append(spec.label)
        kinds.append(spec.kind)
        alias[spec.label] = idx
        port_nodes.append(free)
    if not labels:
        raise CavityError("no port lands on the plane pair")

    # --- assemble ---------------------------------------------------------------
    _tick("Assembling")
    K, M = fem.assemble_p1(mesh)
    # Scale the capacitance back to the true copper area island by island
    # (filled holes and dropped slivers).
    meshed_area_per_island = np.zeros(len(meshes))
    node_area = np.asarray(M.diagonal()).copy()
    np.add.at(meshed_area_per_island, island_of_node, node_area)
    scale = np.asarray(true_areas) / np.maximum(meshed_area_per_island, 1e-12)
    M = sp.diags(node_area * scale[island_of_node]).tocsr()

    P, _ = fem.merge_dofs(mesh.n_nodes, port_nodes)
    Kr = (P @ K @ P.T).tocsr()
    Mr = (P @ M @ P.T).tocsr()
    n_dof = Kr.shape[0]
    node_dof_full = np.asarray(P.T.argmax(axis=1)).ravel() if False else \
        np.asarray(P.tocsc().indices)  # dof of each node (one entry per col)

    # Islands that carry a port; drop the rest.
    n_comp, comp = connected_components(Kr, directed=False)
    port_dof = np.arange(len(labels))
    keep_comp = sorted(set(comp[port_dof].tolist()))
    keep = np.isin(comp, keep_comp)
    sel = np.flatnonzero(keep)
    remap = -np.ones(n_dof, dtype=np.int64)
    remap[sel] = np.arange(sel.size)
    Kr = Kr[sel][:, sel].tocsr()
    Mr = Mr[sel][:, sel].tocsr()
    comp_ids = {c: i for i, c in enumerate(keep_comp)}
    island_of_dof = np.asarray([comp_ids[c] for c in comp[sel]],
                               dtype=np.int64)
    port_dof = remap[port_dof]
    node_dof = remap[node_dof_full]
    mdiag = np.asarray(Mr.diagonal())
    island_area = np.zeros(len(keep_comp))
    np.add.at(island_area, island_of_dof, mdiag)
    port_island = island_of_dof[port_dof]
    n = sel.size

    # --- static solve: pseudo-inverse of K on each island -----------------------
    _tick(f"Static solve: {len(labels)} port(s), {n} unknowns")
    pinned = []
    for k in range(len(keep_comp)):
        members = np.flatnonzero(island_of_dof == k)
        # Pin a dof that is not a port, if the island has one.
        non_port = np.setdiff1d(members, port_dof)
        pinned.append(int(non_port[0] if non_port.size else members[0]))
    pinned_arr = np.asarray(pinned, dtype=np.int64)
    free = np.ones(n)
    free[pinned_arr] = 0.0
    D = sp.diags(free)
    Kp = (D @ Kr @ D + sp.diags(1.0 - free)).tocsr()
    solver = fem.SpdSolver(Kp)
    n_ports = len(labels)
    B = np.zeros((n, n_ports))
    for j, d in enumerate(port_dof):
        k = island_of_dof[d]
        on = island_of_dof == k
        B[d, j] += 1.0
        B[on, j] -= mdiag[on] / island_area[k]
    B[pinned_arr, :] = 0.0
    X = solver.solve(B)
    if X.ndim == 1:
        X = X[:, None]
    for j, d in enumerate(port_dof):
        k = island_of_dof[d]
        on = island_of_dof == k
        X[on, j] -= np.sum(mdiag[on] * X[on, j]) / island_area[k]
        X[~on, j] = 0.0
    g0 = X[port_dof, :]
    g0 = 0.5 * (g0 + g0.T)

    # --- modes ---------------------------------------------------------------------
    lam = np.empty(0)
    phi = np.empty((n, 0))
    f_modes_max = 0.0
    if level == "plane":
        lam_max = physics.lam_for(_MODE_MARGIN * f_max_hz)
        _tick("Finding the plane-pair resonances")
        try:
            lam, phi = fem.lowest_modes(Kr, Mr, lam_max,
                                        max_modes=_MAX_MODES)
        except Exception as e:  # noqa: BLE001
            raise CavityError(f"resonance search failed: {e}") from e
        f_modes_max = _MODE_MARGIN * f_max_hz
        f_top = (float(physics.mode_frequency(lam[-1:])[0]) if lam.size
                 else 0.0)
        if lam.size >= _MAX_MODES and f_top < 0.95 * f_modes_max:
            # The search stopped at its mode limit, not at the margin: the
            # kept set reaches only its own highest mode, and the static
            # remainder stands in for every resonance above it.
            f_modes_max = f_top
            msg = (f"Only the lowest {lam.size} plane resonances were kept, "
                   f"up to {f_modes_max / 1e9:.3g} GHz")
            if f_modes_max < f_max_hz:
                msg += (f" - below the top of the sweep "
                        f"({f_max_hz / 1e9:.3g} GHz), so the plane level "
                        "is not accurate above that; lower the sweep's top "
                        "frequency")
            else:
                msg += (f", short of the usual {_MODE_MARGIN:g}x margin "
                        "over the sweep")
            notes.append(msg + ".")
            log.warning(msg)
        elif lam.size:
            notes.append(f"{lam.size} plane resonance(s) below "
                         f"{f_modes_max / 1e9:.3g} GHz kept.")
    phi_ports = phi[port_dof, :] if lam.size else np.empty((n_ports, 0))

    return CavityModel(
        physics=physics, labels=labels, kinds=kinds, alias=alias, mesh=mesh,
        node_dof=node_dof, port_dof=port_dof, island_of_dof=island_of_dof,
        island_area=island_area, port_island=port_island, lam=lam,
        phi_ports=phi_ports, phi=phi, g0=g0, x0=X,
        f_modes_max_hz=f_modes_max, notes=notes,
        meshed_area_mm2=float(np.sum(meshed_area_per_island)),
        true_area_mm2=float(np.sum(island_area)))


# --- analytic reference (validation) -------------------------------------------

def rectangular_cavity_z(a_mm: float, b_mm: float, physics: Physics,
                         p1: tuple[float, float], p2: tuple[float, float],
                         freqs_hz: np.ndarray, n_modes: int = 60,
                         port_w_mm: float = 1.0) -> np.ndarray:
    """Transfer impedance of a rectangular plane pair by the classic cavity
    double sum (square ports of side ``port_w_mm``), with the same loss model
    as :class:`Physics`. Used to validate the mesh solver."""
    f = np.asarray(freqs_hz, dtype=np.float64)
    w = 2.0 * math.pi * f
    zser = physics.series(w)
    ysh = physics.shunt(w)
    s = zser * ysh
    z = np.zeros(f.size, dtype=np.complex128)
    for m in range(n_modes):
        for nn in range(n_modes):
            em = 1.0 if m == 0 else math.sqrt(2.0)
            en = 1.0 if nn == 0 else math.sqrt(2.0)
            kx, ky = m * math.pi / a_mm, nn * math.pi / b_mm
            lam = kx * kx + ky * ky

            def _sinc(k: float, w_: float) -> float:
                x = k * w_ / 2.0
                return 1.0 if x == 0 else math.sin(x) / x

            shape = (em * en / math.sqrt(a_mm * b_mm))
            g1 = shape * math.cos(kx * p1[0]) * math.cos(ky * p1[1]) \
                * _sinc(kx, port_w_mm) * _sinc(ky, port_w_mm)
            g2 = shape * math.cos(kx * p2[0]) * math.cos(ky * p2[1]) \
                * _sinc(kx, port_w_mm) * _sinc(ky, port_w_mm)
            if lam == 0.0:
                z += g1 * g2 / ysh
            else:
                z += zser * g1 * g2 / (lam + s)
    return z


def rectangular_cavity_loop_l(a_mm: float, b_mm: float, h_mm: float,
                              p1: tuple[float, float],
                              p2: tuple[float, float], r_mm: float,
                              n_modes: int = 1500) -> float:
    """Static plane-pair loop inductance (H) between two ports of radius
    ``r_mm`` on a rectangular plane pair, by the cavity double sum. Each
    port is a uniform-current square whose self geometric mean distance
    (0.447 x its side) equals ``r_mm`` - the radius of an equipotential
    disc with the same spreading. Used to validate the port model."""
    w = r_mm / 0.4470
    m = np.arange(n_modes)
    kx, ky = m * math.pi / a_mm, m * math.pi / b_mm

    def _sinc(x: np.ndarray) -> np.ndarray:
        safe = np.where(x == 0, 1.0, x)
        return np.where(x == 0, 1.0, np.sin(safe) / safe)
    em = np.where(m == 0, 1.0, math.sqrt(2.0))
    shape = np.outer(em, em) / math.sqrt(a_mm * b_mm) \
        * np.outer(_sinc(kx * w / 2), _sinc(ky * w / 2))
    g1 = shape * np.outer(np.cos(kx * p1[0]), np.cos(ky * p1[1]))
    g2 = shape * np.outer(np.cos(kx * p2[0]), np.cos(ky * p2[1]))
    lam = np.add.outer(kx * kx, ky * ky)
    lam[0, 0] = np.inf
    return MU0_H_PER_MM * h_mm * float(np.sum((g1 - g2) ** 2 / lam))

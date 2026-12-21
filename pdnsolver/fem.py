"""Public 2-D P1 finite-element building blocks.

:func:`pdnsolver.solver.solve` assembles its system internally and hands back
only the solved fields. Analyses that need the matrices themselves - the AC
plane-pair (cavity) solve in :mod:`fypa.acpdn`, which needs both the stiffness
and the mass matrix of one sheet and solves them many times - get them here
instead, from the same Triangle mesher, without reaching into the solver.

Everything is real-valued: frequency enters the AC analysis as complex
*scalars* multiplying these real matrices (see :mod:`fypa.acpdn.cavity`), so
the sparse factorisations stay real and can use PARDISO, whose Python binding
is real-only.

Units are whatever the caller's coordinates are in (millimetres in FYPA).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass

import numpy as np
import scipy.sparse as sp
import shapely
import shapely.geometry

from pdnsolver import mesh as _mesh

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TriMesh:
    """A plain triangle mesh: ``xy`` (N, 2) vertex coordinates and ``tris``
    (M, 3) vertex indices, counter-clockwise. Only vertices that belong to a
    triangle are kept, so every row of ``xy`` is a real degree of freedom."""

    xy: np.ndarray
    tris: np.ndarray

    @property
    def n_nodes(self) -> int:
        return int(self.xy.shape[0])

    @property
    def n_tris(self) -> int:
        return int(self.tris.shape[0])

    def tri_areas(self) -> np.ndarray:
        p = self.xy[self.tris]
        return 0.5 * ((p[:, 1, 0] - p[:, 0, 0]) * (p[:, 2, 1] - p[:, 0, 1])
                      - (p[:, 2, 0] - p[:, 0, 0]) * (p[:, 1, 1] - p[:, 0, 1]))

    def area(self) -> float:
        return float(np.sum(np.abs(self.tri_areas())))


def _compact(xy: np.ndarray, tris: np.ndarray) -> TriMesh:
    """Drop vertices no triangle uses and orient every triangle CCW."""
    used = np.unique(tris.ravel())
    remap = -np.ones(xy.shape[0], dtype=np.int64)
    remap[used] = np.arange(used.size)
    new_tris = remap[tris].astype(np.int64)
    new_xy = np.asarray(xy[used], dtype=np.float64)
    m = TriMesh(new_xy, new_tris)
    flip = m.tri_areas() < 0
    if np.any(flip):
        new_tris = new_tris.copy()
        new_tris[flip] = new_tris[flip][:, [0, 2, 1]]
        m = TriMesh(new_xy, new_tris)
    return m


def triangulate(polygon: shapely.geometry.Polygon,
                seeds: np.ndarray | None = None,
                max_size: float = 1.0,
                min_angle: float = 25.0,
                grading: float = 1.0) -> TriMesh:
    """Mesh one polygon (holes respected) with Triangle.

    ``seeds`` are interior points the mesh must contain as vertices (port
    locations). ``max_size`` is the target edge length; ``grading`` > 1 lets
    triangles grow up to that factor away from the boundary and the seeds,
    which is how a large plane stays cheap while the region around each port
    stays fine.
    """
    seed_xy = None
    if seeds is not None and len(seeds):
        seed_xy = np.asarray(seeds, dtype=np.float64).reshape(-1, 2)
    if grading > 1.0:
        out_v, out_t = _mesh._triangulate_adaptive(
            polygon, seed_xy, (min_angle, max_size, grading, 0.75, 5.0))
    else:
        v, s, h = _mesh._prepare_polygon_for_triangle_arrays(polygon, seed_xy)
        if v.shape[0] < 3:
            raise _mesh.MeshingException("polygon too small to mesh")
        cfg = _mesh.Mesher.Config(minimum_angle=min_angle,
                                  maximum_size=max_size)
        switches = _mesh.Mesher(cfg)._build_triangle_switches()
        out_v, out_t = _mesh._triangulate_arrays(v, s, h, switches)
    return _compact(np.asarray(out_v, dtype=np.float64),
                    np.asarray(out_t, dtype=np.int64))


def triangulate_config(polygon: shapely.geometry.Polygon,
                       seeds: np.ndarray | None,
                       config: _mesh.Mesher.Config) -> TriMesh:
    """Mesh one polygon exactly as :func:`pdnsolver.solver.solve` meshes a
    connected one under ``config``: the variable-density mesher when the
    config asks for it, otherwise a uniform mesh whose size is capped by the
    polygon's width (:meth:`Mesher.polygon_adaptive_max_size`), and in both
    cases the thin-copper pass when the config has it on."""
    seed_xy = None
    if seeds is not None and len(seeds):
        seed_xy = np.asarray(seeds, dtype=np.float64).reshape(-1, 2)
    thin = config.thin_copper()
    if config.is_variable_density:
        out_v, out_t, _relaxed = _mesh._triangulate_graded(
            polygon, seed_xy,
            (config.minimum_angle, config.maximum_size,
             config.variable_size_maximum_factor,
             config.variable_density_min_distance,
             config.variable_density_max_distance), thin)
    else:
        v, s, h = _mesh._prepare_polygon_for_triangle_arrays(polygon, seed_xy)
        if v.shape[0] < 3:
            raise _mesh.MeshingException("polygon too small to mesh")
        switches = _mesh.Mesher(config)._build_triangle_switches(
            max_size_override=_mesh.Mesher.polygon_adaptive_max_size(
                polygon, config.maximum_size))
        out_v, out_t, _relaxed = _mesh._triangulate_uniform(v, s, h, switches, thin)
    return _compact(np.asarray(out_v, dtype=np.float64),
                    np.asarray(out_t, dtype=np.int64))


def patch_seed_xy(region, centre_xy: tuple[float, float], max_size: float,
                  reach: float = math.inf) -> np.ndarray:
    """Seed points for an equipotential patch (a port), placed as
    :func:`pdnsolver.solver.solve` places them for a pad Connection: the
    centre, samples around the outline (so the patch's edge is resolved
    whatever the element size), and rings grading the mesh outward until
    they reach ``max_size`` or ``reach`` from the centre (half the distance
    to the nearest other patch). Returns an (n, 2) array; points off the
    copper are the caller's to filter."""
    from pdnsolver import solver as _solver   # solver imports this module

    cx, cy = float(centre_xy[0]), float(centre_xy[1])
    parts = [_solver._pad_seed_xy(region, cx, cy),
             _solver._pad_grading_xy(region, max_size, reach)]
    parts = [p for p in parts if p.shape[0]]
    return np.concatenate(parts) if parts else np.empty((0, 2))


def merge_meshes(meshes: list[TriMesh]) -> tuple[TriMesh, np.ndarray]:
    """Concatenate meshes of disjoint polygons into one. Returns the merged
    mesh and, per node, which input mesh (island) it came from."""
    xys, tris, island = [], [], []
    offset = 0
    for i, m in enumerate(meshes):
        xys.append(m.xy)
        tris.append(m.tris + offset)
        island.append(np.full(m.n_nodes, i, dtype=np.int64))
        offset += m.n_nodes
    if not xys:
        return (TriMesh(np.empty((0, 2)), np.empty((0, 3), dtype=np.int64)),
                np.empty(0, dtype=np.int64))
    return (TriMesh(np.vstack(xys), np.vstack(tris)),
            np.concatenate(island))


def assemble_p1(mesh: TriMesh, coefficient: float = 1.0,
                lumped_mass: bool = True) -> tuple[sp.csr_matrix, sp.csr_matrix]:
    """Stiffness ``K`` (the cotangent Laplacian, ``∫ c ∇u·∇v``) and mass ``M``
    (``∫ u v``) of linear triangles.

    ``K`` is the same operator :func:`pdnsolver.solver.laplace_operator`
    builds, scaled by ``coefficient``. ``M`` is lumped (diagonal, one third of
    each incident triangle's area per vertex) unless ``lumped_mass`` is False,
    in which case the consistent mass matrix is returned. Lumped mass keeps
    the generalised eigenproblem well conditioned and the node areas
    physically meaningful (they sum to the sheet area).
    """
    n = mesh.n_nodes
    p = mesh.xy[mesh.tris]                       # (M, 3, 2)
    area = mesh.tri_areas()                      # positive (CCW)
    # Edge vectors opposite each vertex: e_i = p_{i+2} - p_{i+1}.
    e = np.stack([p[:, 2] - p[:, 1], p[:, 0] - p[:, 2], p[:, 1] - p[:, 0]],
                 axis=1)                         # (M, 3, 2)
    # Local stiffness: K_ij = c (e_i · e_j) / (4 A).
    dots = np.einsum("mid,mjd->mij", e, e)
    k_loc = coefficient * dots / (4.0 * area)[:, None, None]
    rows = np.repeat(mesh.tris, 3, axis=1).ravel()
    cols = np.tile(mesh.tris, (1, 3)).ravel()
    K = sp.csr_matrix((k_loc.ravel(), (rows, cols)), shape=(n, n))
    if lumped_mass:
        node_area = np.zeros(n)
        np.add.at(node_area, mesh.tris.ravel(), np.repeat(area / 3.0, 3))
        M = sp.diags(node_area).tocsr()
    else:
        m_loc = (area / 12.0)[:, None, None] * (np.ones((3, 3)) + np.eye(3))
        M = sp.csr_matrix((m_loc.ravel(), (rows, cols)), shape=(n, n))
    return K, M


def merge_dofs(n: int, groups: list[np.ndarray]) -> tuple[sp.csr_matrix, np.ndarray]:
    """A 0/1 restriction ``P`` (n_dof × n) tying each group of nodes into one
    degree of freedom; nodes in no group keep their own. ``P @ A @ P.T`` is
    the system with each group equipotential, and ``P.T @ x`` lifts a reduced
    solution back to every node. Also returns, per group, its dof index.

    Groups must be disjoint; a node claimed twice stays with its first group.
    """
    owner = -np.ones(n, dtype=np.int64)
    for g, nodes in enumerate(groups):
        nodes = np.asarray(nodes, dtype=np.int64)
        free = nodes[owner[nodes] < 0]
        owner[free] = g
    loose = np.flatnonzero(owner < 0)
    n_groups = len(groups)
    dof = np.empty(n, dtype=np.int64)
    dof[owner >= 0] = owner[owner >= 0]
    dof[loose] = n_groups + np.arange(loose.size)
    n_dof = n_groups + loose.size
    P = sp.csr_matrix((np.ones(n), (dof, np.arange(n))), shape=(n_dof, n))
    return P, np.arange(n_groups)


def new_pardiso_solver(mtype: int):
    """A ``pypardiso`` solver, without its library search after the first.

    ``PyPardisoSolver()`` looks for MKL's runtime on every construction and,
    when ``find_library`` misses (the usual case on Windows), globs the
    whole Python install for it - about 0.35 s each time. The first
    solver's path goes into ``PYPARDISO_MKL_RT``, which pypardiso reads
    first, so later solvers (here, in the DC solve and in Tier 2) load the
    library directly."""
    import pypardiso

    solver = pypardiso.PyPardisoSolver(mtype=mtype)
    remember_mkl_path(solver)
    return solver


def remember_mkl_path(solver) -> None:
    import os

    if os.environ.get("PYPARDISO_MKL_RT"):
        return
    name = getattr(getattr(solver, "libmkl", None), "_name", None)
    if name:
        os.environ["PYPARDISO_MKL_RT"] = str(name)


class SpdSolver:
    """Factorise a real symmetric positive-definite sparse matrix once and
    solve many right-hand sides. PARDISO when available (fast, multi-threaded),
    SuperLU otherwise."""

    def __init__(self, A: sp.spmatrix):
        self._A = sp.csr_matrix(A)
        self._pardiso = None
        self._lu = None
        try:
            self._pardiso = new_pardiso_solver(mtype=2)
            upper = sp.triu(self._A, format="csr")
            upper.sort_indices()
            self._upper = upper
            self._pardiso.factorize(upper)
        except Exception as e:  # noqa: BLE001 - fall back to SuperLU
            log.debug("PARDISO unavailable for SPD solve (%s); using SuperLU", e)
            self._pardiso = None
            from scipy.sparse.linalg import splu
            self._lu = splu(sp.csc_matrix(self._A))

    def solve(self, B: np.ndarray) -> np.ndarray:
        B = np.asarray(B, dtype=np.float64)
        if self._pardiso is not None:
            try:
                X = self._pardiso.solve(self._upper, B)
                return np.asarray(X).reshape(B.shape)
            except Exception as e:  # noqa: BLE001
                log.debug("PARDISO solve failed (%s); switching to SuperLU", e)
                self._pardiso = None
                from scipy.sparse.linalg import splu
                self._lu = splu(sp.csc_matrix(self._A))
        assert self._lu is not None
        return self._lu.solve(B)


def lowest_modes(K: sp.spmatrix, M: sp.spmatrix, lam_max: float,
                 max_modes: int = 400) -> tuple[np.ndarray, np.ndarray]:
    """Eigenpairs of ``K φ = λ M φ`` with ``0 < λ ≤ lam_max``, M-orthonormal.

    ``M`` must be diagonal (lumped). The problem is turned into a standard
    symmetric one, ``M^-½ K M^-½ ψ = λ ψ``, and solved by shift-invert Lanczos
    around a small negative shift (which keeps the shifted matrix definite
    despite the zero modes of a floating sheet). Modes with λ below a relative
    threshold - the constant mode of each connected island - are dropped:
    the caller treats those exactly, as plane capacitance.
    """
    from scipy.sparse.linalg import LinearOperator, eigsh

    n = K.shape[0]
    d = np.asarray(sp.csr_matrix(M).diagonal(), dtype=np.float64)
    if np.any(d <= 0):
        raise ValueError("lumped mass matrix has a non-positive entry")
    s = 1.0 / np.sqrt(d)
    S = sp.diags(s)
    A = (S @ K @ S).tocsr()
    A = 0.5 * (A + A.T)
    lam_scale = max(lam_max, 1e-30)
    sigma = -1e-3 * lam_scale
    shifted = SpdSolver(A - sigma * sp.identity(n, format="csr"))
    op = LinearOperator(shape=(n, n), matvec=shifted.solve,  # ty: ignore[unknown-argument]
                        dtype=np.float64)

    vals_all: list[np.ndarray] = []
    vecs_all: list[np.ndarray] = []
    k = min(max(12, 1), n - 2)
    while True:
        k = min(k, n - 2, max_modes + 8)
        if k < 1:
            return np.empty(0), np.empty((n, 0))
        vals, vecs = eigsh(A, k=k, sigma=sigma, which="LM", OPinv=op,
                           tol=1e-10)
        order = np.argsort(vals)
        vals, vecs = vals[order], vecs[:, order]
        if vals[-1] > lam_max or k >= min(n - 2, max_modes + 8):
            vals_all, vecs_all = [vals], [vecs]
            break
        k = int(k * 2)
    vals, vecs = vals_all[0], vecs_all[0]
    keep = (vals > 1e-9 * lam_scale) & (vals <= lam_max)
    vals = vals[keep]
    phi = S @ vecs[:, keep]          # M-orthonormal: φᵀ M φ = I
    return vals, phi


def nearest_nodes(mesh: TriMesh, points: np.ndarray) -> np.ndarray:
    from scipy.spatial import cKDTree

    tree = cKDTree(mesh.xy)
    _, idx = tree.query(np.asarray(points, dtype=np.float64).reshape(-1, 2))
    return np.atleast_1d(idx).astype(np.int64)


def nodes_in(mesh: TriMesh, region) -> np.ndarray:
    """Indices of mesh vertices inside (or on) ``region``."""
    if region is None or region.is_empty:
        return np.empty(0, dtype=np.int64)
    minx, miny, maxx, maxy = region.bounds
    xy = mesh.xy
    cand = np.flatnonzero((xy[:, 0] >= minx - 1e-9) & (xy[:, 0] <= maxx + 1e-9)
                          & (xy[:, 1] >= miny - 1e-9)
                          & (xy[:, 1] <= maxy + 1e-9))
    if cand.size == 0:
        return cand
    pts = shapely.points(xy[cand])
    inside = shapely.intersects(region.buffer(1e-6), pts)
    return cand[np.asarray(inside, dtype=bool)]


def characteristic_size(polygon, target_elements: int = 4000,
                        floor: float = 0.05, ceiling: float = 10.0) -> float:
    """An edge length giving roughly ``target_elements`` triangles over the
    polygon's area (equilateral triangles)."""
    area = float(polygon.area)
    if area <= 0:
        return floor
    size = math.sqrt(4.0 * area / (math.sqrt(3.0) * max(target_elements, 1)))
    return float(min(max(size, floor), ceiling))

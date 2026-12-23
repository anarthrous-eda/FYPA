

import collections
import ctypes
import hashlib
import itertools
import logging
import math
import os
import sys
import threading
import time
import weakref
import numpy as np
import scipy.sparse
import scipy.sparse.linalg
import scipy.spatial
import shapely
import shapely.geometry
import shapely.wkb
import warnings

from collections.abc import Callable
from concurrent.futures import (
    BrokenExecutor,
    CancelledError,
    ProcessPoolExecutor,
    ThreadPoolExecutor,
)
try:
    from concurrent.futures.process import BrokenProcessPool
except ImportError:  # pragma: no cover
    BrokenProcessPool = BrokenExecutor  # type: ignore[misc,assignment]
from dataclasses import dataclass, field, replace
from functools import cached_property, lru_cache, partial
from queue import Empty, SimpleQueue

from . import problem, mesh

if os.environ.get("FYPA_DISABLE_NATIVE") == "1":
    _native = None
else:
    try:
        from . import _native  # optional, built locally by scripts/build_native.py
    except ImportError:
        _native = None

log = logging.getLogger(__name__)


def _windows_mkl_runtime() -> str | None:
    """Check the known DLL locations before pypardiso walks the whole venv.

    The Windows MKL wheel puts a versioned mkl_rt DLL in Library/bin.
    A frozen application may instead collect it in the bundle root. Keep
    pypardiso's normal PATH lookup ahead of the venv search.
    """
    import re
    from ctypes.util import find_library
    from pathlib import Path

    frozen = getattr(sys, "_MEIPASS", None)
    if not frozen and (find_library("mkl_rt") or find_library("mkl_rt.1")):
        return None
    root = Path(frozen or sys.prefix)
    folders = [root / "Library" / "bin"]
    if frozen:
        folders.insert(0, root)
    for folder in folders:
        for dll in sorted(folder.glob("mkl_rt*.dll"), key=lambda p: len(p.name)):
            if re.fullmatch(r"mkl_rt(?:\.\d+)*\.dll", dll.name, re.I) and dll.is_file():
                return str(dll)
    return None


def _import_pardiso():
    # pypardiso creates its global solver at import, including in freshly
    # spawned mesh workers. Set its public DLL override *before* that search.
    if (sys.platform == "win32" and "pypardiso" not in sys.modules
            and "PYPARDISO_MKL_RT" not in os.environ):
        dll = _windows_mkl_runtime()
        if dll:
            os.environ["PYPARDISO_MKL_RT"] = dll
            try:
                import pypardiso
                return pypardiso
            except Exception:
                # An unusable DLL must not hide a working installation.
                os.environ.pop("PYPARDISO_MKL_RT", None)
    import pypardiso
    return pypardiso


# Optional fast direct solver. MKL PARDISO (via pypardiso) factorises the
# 2.5D-PDN MNA matrix several times faster than scipy's SuperLU and is
# multithreaded. When it isn't installed - or fails to import, e.g. an MKL
# runtime DLL problem - the solver falls back to SuperLU transparently.
try:
    _pypardiso = _import_pardiso()
    _HAVE_PARDISO = True
except Exception:  # ImportError, or an MKL runtime load failure
    _pypardiso = None
    _HAVE_PARDISO = False

# MKL PARDISO thread count. Sparse direct factorisation parallelises only
# so far: the elimination tree has limited width and memory bandwidth
# saturates. Measured on this MNA workload (factor+solve, best of 3):
#
#       threads     360k DOF     ~2M DOF
#       1            978 ms         --
#       MKL default  ~520 ms     2552 ms
#       8            ~390 ms     2260 ms
#       12             --        2214 ms
#       16 (all)     ~432 ms     2824 ms   <- worst: oversubscription
#
# The MKL default heuristic is ~13 % off the optimum and pinning to *all*
# logical cores is the slowest of all. 8 threads sits at the sweet spot at
# both sizes, and the real 2.5D-PDN matrix has less fill-in than the dense
# 2D-Laplacian proxy used to measure this, so its optimum is at or below 8.
# Cap at 8, never exceed the machine's core count; override via env.
_PARDISO_THREADS: int = int(
    os.environ.get("PDNSOLVER_PARDISO_THREADS", "0")
) or min(8, os.cpu_count() or 8)

_mkl_threads_configured = False


def _configure_mkl_threads() -> None:
    """Pin MKL's thread count for PARDISO. Idempotent and best-effort -
    a failure here just leaves MKL on its (suboptimal) default."""
    global _mkl_threads_configured
    if _mkl_threads_configured or not _HAVE_PARDISO:
        return
    _mkl_threads_configured = True  # set first: don't retry on failure
    try:
        # pypardiso already located and loaded mkl_rt; reuse that handle.
        first = _pypardiso.ps
        # Later solvers skip pypardiso's library search (see
        # pdnsolver.fem.remember_mkl_path).
        from pdnsolver.fem import remember_mkl_path
        remember_mkl_path(first)
        libmkl = first.libmkl
        libmkl.MKL_Set_Num_Threads(ctypes.c_int(_PARDISO_THREADS))
        log.debug("MKL PARDISO thread count pinned to %d", _PARDISO_THREADS)
    except Exception as e:  # environment-dependent - never fatal
        log.debug("Could not pin MKL thread count (%s); using MKL default.", e)


DTYPE = np.float64
# Below this many rows a matrix's COO indices fit in int32 (halving the
# transient index memory); a FEM system never approaches 2³¹ variables, so this
# is effectively always taken. The index dtype doesn't change the matrix.
_MATRIX_INDEX_MAX = int(np.iinfo(np.int32).max)

# Below this work-item count, parallel meshing's pool-spawn overhead
# (~500 ms total for an 8-worker pool on Windows) exceeds the saving, so
# we stay serial. Tuned empirically; tweak via env if needed.
_MESH_PARALLEL_THRESHOLD: int = int(
    os.environ.get("PDNSOLVER_MESH_PARALLEL_THRESHOLD", "4"),
)
# A piece *count* alone is a poor proxy for meshing work: five 3-vertex
# slivers spawn a pool for nothing, while three million-vertex pours stay
# serial. Alongside the count gate we require a minimum amount of actual
# work, estimated as the total boundary-coordinate count across the batch
# (Triangle's cost scales with input segments and the output triangles they
# imply). Below this, meshing in-process beats paying for spawn.
_MESH_PARALLEL_MIN_COORDS: int = int(
    os.environ.get("PDNSOLVER_MESH_PARALLEL_MIN_COORDS", "2000"),
)
# Cap workers - meshing is CPU-bound and triangulate is single-threaded
# inside one call, so going above the physical core count just adds
# context-switching overhead. Use cpu_count() // 2 as a rough heuristic
# for "physical cores" on machines with SMT/hyperthreading; user can
# override with PDNSOLVER_MESH_MAX_WORKERS.
_MESH_MAX_WORKERS_DEFAULT = max(1, (os.cpu_count() or 1) // 2 or 1)
_MESH_MAX_WORKERS: int = int(
    os.environ.get("PDNSOLVER_MESH_MAX_WORKERS", str(_MESH_MAX_WORKERS_DEFAULT)),
)

# --- Linear-solver tolerances -----------------------------------------------
# Lifted out of inline literals in ``_solve_robust`` so the whole tolerance
# stack is discoverable and tunable from one place. The values are unchanged -
# see each use site in ``_solve_robust`` for the rationale behind them.
#
# Direct-solve residual acceptance: a direct solve is trusted only if
# ``||L·v - r|| <= max(_DIRECT_SOLVE_ABS_TOL_FLOOR, _DIRECT_SOLVE_REL_TOL·||r||)``;
# otherwise the solver falls back to MINRES.
_DIRECT_SOLVE_ABS_TOL_FLOOR: float = 1e-9
_DIRECT_SOLVE_REL_TOL: float = 1e-6
# Jacobi preconditioner diagonal floor: ``eps = max(_JACOBI_EPS_FLOOR,
# _JACOBI_EPS_REL·max|diag|)`` guards the 1/|diag| inversion against the
# zero-diagonal MNA Lagrange rows.
_JACOBI_EPS_FLOOR: float = 1e-12
_JACOBI_EPS_REL: float = 1e-10
# MINRES fallback: relative tolerance and iteration ceiling.
_MINRES_RTOL: float = 1e-10
_MINRES_MAXITER: int = 5000
# MINRES fallback wall-clock budget. A 1-2 M-variable symmetric-indefinite
# system with only a Jacobi preconditioner can need thousands of iterations;
# without a budget the solve looks frozen (no GUI feedback) and the user
# cancels it. On timeout the best iterate so far is kept. Override via env
# for very large boards.
_MINRES_TIME_BUDGET_S: float = float(
    os.environ.get("PDNSOLVER_MINRES_BUDGET_S", "180"),
)
# DOF ceiling above which the Jacobi-preconditioned MINRES fallback cannot
# converge within _MINRES_MAXITER, so both budgeted passes would merely burn
# 2×_MINRES_TIME_BUDGET_S (up to ~6 min) and hand back the direct best-effort
# anyway. A 2-D cotangent Laplacian has condition number κ ~ O(N), so MINRES
# needs ~O(√N · ln(1/rtol)) iterations; setting that ≈ maxiter gives
# N ≈ (maxiter / ln(1/rtol))². Above ~4× that we skip the iterative ladder and
# return the best direct solve immediately. Small/mid systems (where the
# iterative rescue genuinely works) are unaffected. Override via env for
# experimentation.
_MINRES_MAX_DOF: int = int(os.environ.get(
    "PDNSOLVER_MINRES_MAX_DOF",
    str(int(4.0 * (_MINRES_MAXITER / math.log(1.0 / _MINRES_RTOL)) ** 2))),
)
# DOF ceiling above which SuperLU is not tried after PARDISO has already
# failed. SuperLU's fill-in is far heavier than PARDISO's nested dissection,
# so where PARDISO's factor only just fits SuperLU's cannot - and on Windows
# its out-of-memory path does not raise, it takes the process down with an
# access violation (seen on a 12.3 M-DOF board with 31 GB of RAM). A retry
# that cannot succeed must not cost the iterative fallback and the
# worst-residual diagnostic that follow it. Without PARDISO, SuperLU is the
# only direct solver and always runs. Override via env.
_SUPERLU_RETRY_MAX_DOF: int = int(os.environ.get(
    "PDNSOLVER_SUPERLU_RETRY_MAX_DOF", "2000000"))


def default_mesh_max_workers() -> int:
    """The default mesh worker-process cap (before any env / runtime override) -
    a rough physical-core count. Used by the GUI to seed its Performance
    setting."""
    return _MESH_MAX_WORKERS_DEFAULT


def set_mesh_max_workers(n) -> None:
    """Override the mesh worker-process cap for subsequent solves (the GUI's
    Performance setting mirrors the ``PDNSOLVER_MESH_MAX_WORKERS`` env var for
    the in-process path). Ignores None / non-positive values."""
    global _MESH_MAX_WORKERS
    try:
        n = int(n)
    except (TypeError, ValueError):
        return
    if n >= 1:
        _MESH_MAX_WORKERS = n


def set_minres_time_budget(seconds) -> None:
    """Override the iterative-fallback wall-clock budget (seconds) for
    subsequent solves (mirrors ``PDNSOLVER_MINRES_BUDGET_S`` for the in-process
    path). Ignores None / non-positive values."""
    global _MINRES_TIME_BUDGET_S
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return
    if seconds > 0:
        _MINRES_TIME_BUDGET_S = seconds
# Log MINRES progress every N iterations so the GUI substage feed shows the
# iterative solve advancing instead of appearing hung.
_MINRES_PROGRESS_EVERY: int = 250
# When every direct solve fails, report this many worst-residual rows - they
# localise the near-floating copper region that drove the matrix singular.
_SINGULAR_DIAG_ROWS: int = 12
# Tikhonov ridge (last-resort regularisation): ``lambda = max(
# _RIDGE_LAMBDA_FLOOR, _RIDGE_LAMBDA_REL·max|diag|)``.
_RIDGE_LAMBDA_FLOOR: float = 1e-9
_RIDGE_LAMBDA_REL: float = 1e-9

# Steiner ring placed around every Connection point to force the mesher to
# produce small triangles around 2D point-current injection vertices. Without
# this, coarse triangles regularise the log singularity at each pin over too-
# large an area and the FEM systematically under-estimates IR drop on narrow
# conductors - the error grows with conductor length (verified empirically:
# a 1 mm × 100 mm trace at the default 0.6 mm mesh size came out at 25.7 mΩ
# vs the analytical 47.3 mΩ; the same trace with these ring seeds in place
# lands within ~5 % of theory at the same global mesh size).
#
# 25 µm (~1 mil) is smaller than any standard PCB trace width, so the ring
# fits inside even fine-line geometry. Ring points that fall outside the
# containing polygon are filtered by the caller.
_INJECTION_STEINER_RING_RADIUS_MM: float = 0.025
_INJECTION_STEINER_RING_POINTS: int = 8


def _injection_steiner_ring(
    center: shapely.geometry.Point,
    radius_mm: float = _INJECTION_STEINER_RING_RADIUS_MM,
    n: int = _INJECTION_STEINER_RING_POINTS,
) -> list[shapely.geometry.Point]:
    """Return n evenly-spaced points on a small circle around ``center``."""
    cx, cy = center.x, center.y
    step = 2.0 * math.pi / n
    return [
        shapely.geometry.Point(
            cx + radius_mm * math.cos(step * i),
            cy + radius_mm * math.sin(step * i),
        )
        for i in range(n)
    ]


# Equipotential-patch seeding. A directive terminal couples into its pad as
# an equipotential patch (see solve()'s contraction step): every mesh vertex
# under the pad is tied to one node. For that to be meaningful the mesher
# must actually place vertices around the pad, so every Connection carrying
# a ``region`` seeds points evenly along the pad outline. The spacing is
# fine enough that even a small SMT pad gets a ring of boundary vertices for
# current to spread through.
_PAD_SEED_SPACING_MM: float = 0.1
_PAD_SEED_MIN_POINTS: int = 8
_PAD_SEED_MAX_POINTS: int = 64

# Tolerance for "is this mesh vertex under the pad". Pad-outline seed
# vertices land exactly on the region boundary, where shapely's strict
# ``contains`` is False - so the membership test runs against the region
# buffered out by this epsilon. 5 µm is far below any PCB pad/trace
# dimension; Settings > "Micro-scale geometry" lowers it for thin films,
# where 5 µm past each terminal would short a measurable length of strip.
PAD_MEMBERSHIP_EPS_MM_DEFAULT: float = 0.005
_PAD_MEMBERSHIP_EPS_MM: float = PAD_MEMBERSHIP_EPS_MM_DEFAULT


# Mesh grading around via-barrel patches. Outside a drill circle of radius r
# the potential goes as ln(ρ), so its gradient is ~1/ρ: the mesh has to be
# fine at the wall and may coarsen linearly with distance. Triangle keeps
# every input vertex, so concentric rings of Steiner seeds at r·g, r·g², …
# - each ring's spacing matching its radial gap, so the triangles between
# them stay near-equilateral - grade the mesh without switching the whole
# board to the adaptive mesher. Rings stop once their spacing reaches the
# global maximum element size (the mesh is that coarse anyway). On a 0.3 mm
# via into a plane at the default 0.6 mm mesh this takes the spreading-
# resistance error from -4.1 % to -0.02 % for ~2 % more vertices (g = 1.4,
# 5 rings; g = 2 only reached -1.9 %). See tests/test_validation.py.
_BARREL_GRADING_RATIO: float = 1.4
_BARREL_GRADING_MAX_RINGS: int = 5


_NO_XY: np.ndarray = np.empty((0, 2), dtype=np.float64)


@lru_cache(maxsize=16)
def _barrel_directions(n: int, stagger: bool) -> np.ndarray:
    """A drill's ring directions depend only on the point count and parity."""
    off = (math.pi / n) * stagger
    ang = off + (2.0 * math.pi / n) * np.arange(n)
    return np.column_stack((np.cos(ang), np.sin(ang)))


def _barrel_grading_xy(
    cx: float,
    cy: float,
    radius_mm: float,
    max_size_mm: float,
    max_radius_mm: float = math.inf,
) -> np.ndarray:
    """Steiner seeds on rings around a drill patch, spaced geometrically
    outward (see :data:`_BARREL_GRADING_RATIO`), as an ``(n, 2)`` array. No
    ring is placed beyond ``max_radius_mm`` (half the distance to the
    nearest other barrel).

    Plain coordinates, not shapely Points: a big ground net has millions of
    these and a Point object apiece was a large part of the pre-mesh time."""
    g = _BARREL_GRADING_RATIO
    if radius_mm <= 0.0 or g <= 1.0:
        return _NO_XY
    # Points per ring for a tangential spacing equal to the radial gap
    # r·g^(k-1)·(g-1) on a ring of circumference 2π·r·g^k.
    n = max(6, int(math.ceil(2.0 * math.pi * g / (g - 1.0))))
    pts: list[np.ndarray] = []
    rho = radius_mm
    for k in range(_BARREL_GRADING_MAX_RINGS):
        gap = rho * (g - 1.0)
        if max_size_mm > 0.0 and gap >= max_size_mm:
            break
        rho *= g
        if rho > max_radius_mm:
            break
        # Stagger alternate rings by half a step so the triangles between
        # rings are not right-angled slivers.
        pts.append((cx, cy) + rho * _barrel_directions(n, bool(k % 2)))
    return np.concatenate(pts) if pts else _NO_XY


def _pad_grading_xy(
    region: shapely.geometry.Polygon,
    max_size_mm: float,
    max_reach_mm: float = math.inf,
) -> np.ndarray:
    """Steiner seeds grading the mesh outward from a terminal pad, as an
    ``(n, 2)`` array: the pad
    outline offset by growing gaps (the first one the pad-outline seed
    spacing, each next :data:`_BARREL_GRADING_RATIO` times wider), sampled at
    that gap. Offsets rather than circles keep the grading tight on square
    and elongated pads. Stops once a gap reaches the global maximum element
    size, or once the next ring would pass ``max_reach_mm`` from the pad's
    centre (half the distance to the nearest other patch)."""
    g = _BARREL_GRADING_RATIO
    if g <= 1.0 or region.is_empty:
        return _NO_XY
    minx, miny, maxx, maxy = region.bounds
    r_circ = 0.5 * math.hypot(maxx - minx, maxy - miny)
    pts: list[np.ndarray] = []
    gap = _PAD_SEED_SPACING_MM
    offset = 0.0
    for _k in range(_BARREL_GRADING_MAX_RINGS):
        gap *= g
        if max_size_mm > 0.0 and gap >= max_size_mm:
            break
        offset += gap
        if r_circ + offset > max_reach_mm:
            break
        # A region may be a MultiPolygon (e.g. a capacitor-loop port), so
        # walk each part's outer ring.
        for part in shapely.get_parts(region.buffer(offset, quad_segs=4)):
            ring = getattr(part, "exterior", None)
            if ring is None or ring.is_empty:
                continue
            n = max(8, int(math.ceil(ring.length / gap)))
            frac = ring.length * np.arange(n, dtype=np.float64) / n
            pts.append(shapely.get_coordinates(
                shapely.line_interpolate_point(ring, frac)))
    return np.concatenate(pts) if pts else _NO_XY


# Below this many candidate points a polygon is tested as it is; at or above
# it the polygon is prepared first (GEOS builds its edge index once, so each
# further point costs O(log edges) rather than a walk of every ring).
_PREPARE_MIN_POINTS: int = 8


def _points_within_geoms(
    strtree,
    pts_xy: np.ndarray,
    accept: np.ndarray | None = None,
    boundary: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """``(point_index, geom_index)`` for every point strictly inside a tree
    geometry, ordered by point index - what
    ``strtree.query(points, predicate="within")`` returns. With
    ``boundary=True`` a point on a geometry's edge counts too
    (``predicate="intersects"``).

    That query evaluates the predicate from the point's side, against the
    polygon as it stands: every test walks all of the polygon's rings. A
    ground pour with thousands of antipad holes and a few hundred thousand
    grading seeds made it minutes of work. Here the tree supplies only the
    bounding-box candidates; each polygon is then prepared once and tests
    all of its candidates in one vectorised ``contains``.

    ``accept`` (optional, boolean per tree geometry) drops the candidates of
    unwanted geometries before any polygon is tested.
    Accept either an (N, 2) coordinate array or an (N,) array of existing
    Shapely Points, so resolving connections needn't rebuild their points.
    """
    empty = np.empty(0, dtype=np.intp)
    if pts_xy.shape[0] == 0:
        return empty, empty
    pts = pts_xy if pts_xy.ndim == 1 else shapely.points(pts_xy[:, 0], pts_xy[:, 1])
    pi, gi = strtree.query(pts)
    if accept is not None and pi.size:
        keep = accept[gi]
        pi, gi = pi[keep], gi[keep]
    if pi.size == 0:
        return empty, empty
    order = np.argsort(gi, kind="stable")
    pi, gi = pi[order], gi[order]
    starts = np.concatenate(([0], np.flatnonzero(np.diff(gi)) + 1, [gi.size]))
    geoms = strtree.geometries
    inside = np.zeros(pi.size, dtype=bool)
    test = shapely.intersects if boundary else shapely.contains
    # Many boards have thousands of islands each containing only a via or
    # two. Test the small groups in one GEOS ufunc call. Leave the large
    # groups on the prepared path, in the same point order as before.
    counts = np.diff(starts)
    small = counts < _PREPARE_MIN_POINTS
    if small.any():
        mask = np.repeat(small, counts)
        inside[mask] = test(geoms[gi[mask]], pts[pi[mask]])
    for i in np.flatnonzero(~small).tolist():
        s, e = starts[i], starts[i + 1]
        geom = geoms[gi[s]]
        prepared_here = not shapely.is_prepared(geom)
        if prepared_here:
            shapely.prepare(geom)
        inside[s:e] = test(geom, pts[pi[s:e]])
        if prepared_here:
            # The index of a large pour is tens of MB; nothing later reuses it.
            shapely.destroy_prepared(geom)
    pi, gi = pi[inside], gi[inside]
    order = np.lexsort((gi, pi))
    return pi[order], gi[order]


def _add_grading_seeds(
    graded: dict | None,
    strtree,
    layer_i: int,
    connected_layer_mesh_pairs,
    max_size_mm: float,
) -> dict[int, np.ndarray]:
    """Grading-ring seeds for one layer's patches, as ``{geometry index:
    (n, 2) coordinates}`` of the pieces they fall inside.

    Rings are generated only for patches whose centre lies in a meshed
    (connected) piece - a board's thousands of signal-net vias never are -
    and each ring is stopped short of the nearest other patch on the layer,
    so a via array's or a BGA field's rings do not interleave into
    near-coincident seeds. Containment is strict (as the per-seed pass's
    ``contains``), one prepared polygon at a time - see
    :func:`_points_within_geoms`. The caller appends these after the
    per-connection seeds, so those keep their order; within a piece the
    seeds stay in generation order."""
    if not graded:
        return {}
    keys = list(graded.keys())
    xy = np.asarray(keys, dtype=np.float64).reshape(-1, 2)
    n_geoms = len(strtree.geometries)
    connected = np.fromiter(
        ((layer_i, g) in connected_layer_mesh_pairs for g in range(n_geoms)),
        dtype=bool, count=n_geoms)

    def _connected_hits(pts_xy: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
        return _points_within_geoms(strtree, pts_xy, accept=connected)

    active, _ = _connected_hits(xy)
    active = np.unique(active)
    if active.size == 0:
        return {}
    if xy.shape[0] > 1:
        # Reach from every patch on the layer, active or not: an inactive
        # neighbour's copper still shares the space.
        nn_d, _ = scipy.spatial.cKDTree(xy).query(xy[active], k=2)
        reach = 0.5 * nn_d[:, 1]
    else:
        reach = np.full(active.size, np.inf)

    ring_xy: list[np.ndarray] = []
    for i, lim in zip(active.tolist(), reach.tolist()):
        is_barrel, region = graded[keys[i]]
        if is_barrel:
            cx, cy = float(xy[i, 0]), float(xy[i, 1])
            minx, _miny, maxx, _maxy = region.bounds
            # The drill outline itself (and its centre), then the rings.
            # On a mesh finer than the usual seed spacing the outline
            # follows it, so a hollow via's feed stays even round the circle.
            ring_xy.append(_pad_seed_xy(
                region, cx, cy,
                min(_PAD_SEED_SPACING_MM, 0.4 * max_size_mm) if max_size_mm > 0.0
                else _PAD_SEED_SPACING_MM))
            pts = _barrel_grading_xy(
                cx, cy, 0.5 * (maxx - minx), max_size_mm, max_radius_mm=lim)
        else:
            pts = _pad_grading_xy(region, max_size_mm, lim)
        if pts.shape[0]:
            ring_xy.append(pts)
    if not ring_xy:
        return {}
    all_xy = np.concatenate(ring_xy)
    pi, gi = _connected_hits(all_xy)
    if pi.size == 0:
        return {}
    # Group by piece, keeping generation order (ascending point index) within
    # each - the order the seeds reach Triangle in.
    order = np.lexsort((pi, gi))
    pi, gi = pi[order], gi[order]
    starts = np.concatenate(([0], np.flatnonzero(np.diff(gi)) + 1, [gi.size]))
    return {
        int(gi[s]): all_xy[pi[s:e]]
        for s, e in zip(starts[:-1].tolist(), starts[1:].tolist())
    }


# A hollow via's ring of drill-circle vertices must go most of the way round
# to stand for the circle: fewer vertices, or a wider gap (a drill over a
# copper edge), and the via keeps the one-potential patch.
_RING_MIN_VERTICES: int = 6
_RING_MAX_GAP_RAD: float = math.radians(75.0)


def _goes_round(xy: np.ndarray, cx: float, cy: float, radius_mm: float,
                ) -> np.ndarray | None:
    """The positions in ``xy`` (vertices under a drill circle) that lie
    inside the circle, off its edge, or ``None`` when those on the edge do
    not go round it."""
    dx, dy = xy[:, 0] - cx, xy[:, 1] - cy
    # The seeds lie on a polygon inscribed in the circle.
    rel = np.hypot(dx, dy) / radius_mm
    edge = np.abs(rel - 1.0) < 0.03
    if np.count_nonzero(edge) < _RING_MIN_VERTICES:
        return None
    ang = np.sort(np.arctan2(dy[edge], dx[edge]))
    if np.diff(ang, append=ang[0] + 2.0 * math.pi).max() > _RING_MAX_GAP_RAD:
        return None
    return np.flatnonzero(rel < 0.97)


def _ring_feeds(meshes: list, offsets: np.ndarray, inside: dict[int, np.ndarray],
                ) -> dict[int, tuple[np.ndarray, np.ndarray]]:
    """How each hollow via's current is fed round its drill circle:
    ``{centre vertex: (vertices, weights)}`` from ``{centre vertex: the
    vertices inside the circle}`` (global indices, disjoint).

    With no current fed inside the circle the potential at its centre is a
    weighted mean of the potentials round it, and the weights follow from the
    triangles inside alone: ``-K_ii⁻¹ K_ib`` for the cotangent Laplacian K.
    They are the mean value property of a harmonic function as this mesh has
    it, equal on a regular ring. Feeding and reading the via with these same
    weights makes the centre vertex hold the via's potential exactly,
    whatever the mesh, so a via's current can be read there."""
    if not inside:
        return {}
    n = int(offsets[-1])
    owner = np.full(n, -1, dtype=np.int64)
    for centre, members in inside.items():
        owner[members] = centre
    ends_i: list[np.ndarray] = []
    ends_j: list[np.ndarray] = []
    weights: list[np.ndarray] = []
    for k, msh in enumerate(meshes):
        base = int(offsets[k])
        mine = owner[base:int(offsets[k + 1])] >= 0
        if not mine.any():
            continue
        tris = np.asarray(msh._source_tris)
        tris = tris[mine[tris].any(axis=1)]
        w = _laplace_weights(np.asarray(msh._source_xys), tris).reshape(6, -1)
        a, b, c = (tris[:, m].astype(np.int64) + base for m in range(3))
        ends_i += [b, c, c, a, a, b]
        ends_j += [c, b, a, c, b, a]
        weights += [w[0], w[0], w[2], w[2], w[4], w[4]]
    i, j, k_ij = (np.concatenate(x) for x in (ends_i, ends_j, weights))
    keep = owner[i] >= 0
    i, j, k_ij = i[keep], j[keep], k_ij[keep]
    own = owner[i]
    order = np.argsort(own, kind="stable")
    i, j, k_ij, own = i[order], j[order], k_ij[order], own[order]
    cut = np.concatenate(([0], np.flatnonzero(np.diff(own)) + 1, [own.size]))
    out: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    for s, e in zip(cut[:-1].tolist(), cut[1:].tolist()):
        centre = int(own[s])
        ii, jj, kk = i[s:e], j[s:e], k_ij[s:e]
        outer = owner[jj] != centre
        ring, at_b = np.unique(jj[outer], return_inverse=True)
        members = np.unique(ii)
        at_i = np.searchsorted(members, ii)
        m = members.size
        k_ib = np.zeros((m, ring.size))
        np.add.at(k_ib, (at_i[outer], at_b), kk[outer])
        if m == 1:
            feed = k_ib[0]
        else:
            k_ii = np.zeros((m, m))
            np.add.at(k_ii, (at_i[~outer], np.searchsorted(members, jj[~outer])),
                      -kk[~outer])
            k_ii[np.arange(m), np.arange(m)] = np.bincount(at_i, weights=kk, minlength=m)
            unit = np.zeros(m)
            unit[int(np.searchsorted(members, centre))] = 1.0
            feed = np.linalg.solve(k_ii, unit) @ k_ib
        total = float(feed.sum())
        if np.isfinite(feed).all() and total > 0.0:
            out[centre] = (ring, feed / total)
    return out


# Vertices inside one via's drill circle that _ring_feeds solves for, as a
# dense matrix. A larger hole keeps the one-potential patch.
_MAX_RING_MEMBERS = 2000


def _pad_seed_xy(
    region: shapely.geometry.Polygon,
    cx: float,
    cy: float,
    spacing_mm: float = _PAD_SEED_SPACING_MM,
) -> np.ndarray:
    """:func:`_pad_seed_points` as an ``(n, 2)`` coordinate array - the same
    values, without a shapely Point per seed."""
    centre = np.array([[cx, cy]], dtype=np.float64)
    exterior = getattr(region, "exterior", None)
    if exterior is None or exterior.is_empty:
        return centre
    perimeter = exterior.length
    if perimeter <= 0.0:
        return centre
    n = int(perimeter / spacing_mm)
    n = max(_PAD_SEED_MIN_POINTS, min(_PAD_SEED_MAX_POINTS, n))
    # Written as ``perimeter * i / n`` for the reason given in
    # _pad_seed_points.
    fractions = perimeter * np.arange(n, dtype=np.float64) / n
    return np.concatenate((centre, shapely.get_coordinates(
        shapely.line_interpolate_point(exterior, fractions))))


def _pad_seed_points(
    region: shapely.geometry.Polygon,
    point: shapely.geometry.Point,
) -> list[shapely.geometry.Point]:
    """Seed points for an equipotential-patch Connection: the pad centroid
    plus evenly-spaced samples around the pad outline. Points that fall off
    the copper are filtered later by the per-geometry containment test."""
    pts = [shapely.geometry.Point(point.x, point.y)]
    exterior = getattr(region, "exterior", None)
    if exterior is None or exterior.is_empty:
        return pts
    perimeter = exterior.length
    if perimeter <= 0.0:
        return pts
    n = int(perimeter / _PAD_SEED_SPACING_MM)
    n = max(_PAD_SEED_MIN_POINTS, min(_PAD_SEED_MAX_POINTS, n))
    # One vectorised shapely dispatch for all n samples rather than n
    # separate ``exterior.interpolate`` calls (each a Python->GEOS round
    # trip). ``line_interpolate_point`` is bit-identical to ``.interpolate``
    # for the same distance, so the arithmetic below must stay written as
    # ``perimeter * i / n`` - reassociating it to ``i * (perimeter / n)``
    # shifts seeds by ~1 ULP, which moves Triangle's output and drifts the
    # golden regression fingerprints.
    fractions = perimeter * np.arange(n, dtype=np.float64) / n
    samples = shapely.line_interpolate_point(exterior, fractions)
    pts.extend(samples.tolist())
    return pts


def _vertices_under_pad(
    kdtree: scipy.spatial.KDTree,
    globals_arr: np.ndarray,
    region: shapely.geometry.Polygon,
    point: shapely.geometry.Point,
    claimed: np.ndarray | None,
    sel_local: np.ndarray | None = None,
    point_xy: tuple[float, float] | None = None,
) -> np.ndarray:
    """Global indices of the mesh vertices that lie under ``region`` (a pad
    outline), with the vertex nearest ``point`` placed first as the group's
    representative.

    ``sel_local`` (optional) is this pad's entry from
    :func:`_pad_members_batch` - the tree-local indices of the vertices under
    the pad, already found - in which case only the claimed-vertex filter
    and the choice of representative remain to be done here.

    Vertices already claimed are excluded so pad groups stay disjoint and
    the contraction in :func:`solve` is a clean partition. ``claimed`` is a
    length-``n_vertices`` boolean mask (``True`` == already taken) rather
    than a Python ``set``: the membership test is then a single vectorised
    fancy-index instead of one interpreter round trip per candidate vertex,
    which matters on boards with many pad directives on a fine mesh.
    Returns an empty array when the pad catches no free vertex.

    The membership polygon is ``region`` buffered out by
    :data:`_PAD_MEMBERSHIP_EPS_MM` so pad-outline seed vertices - which sit
    exactly on the boundary, where strict ``contains`` is False - count.

    Candidates are pulled with a KDTree ball query over the pad's bounding
    circle - O(log n + k) - rather than an O(n) scan of every vertex on the
    layer, which is wasteful when many directives land on a million-vertex
    power/ground net.
    """
    data = kdtree.data  # (n, 2) array of vertex (x, y)
    if data.size == 0:
        return np.empty(0, dtype=np.int64)

    if sel_local is None:
        minx, miny, maxx, maxy = region.bounds
        eps = _PAD_MEMBERSHIP_EPS_MM
        cx, cy = 0.5 * (minx + maxx), 0.5 * (miny + maxy)
        radius = 0.5 * math.hypot(maxx - minx, maxy - miny) + eps
        cand_local = np.asarray(
            kdtree.query_ball_point((cx, cy), radius), dtype=np.int64,
        )
        if cand_local.size == 0:
            return np.empty(0, dtype=np.int64)

        member_region = region.buffer(eps)
        cand_pts = shapely.points(data[cand_local, 0], data[cand_local, 1])
        inside = shapely.contains(member_region, cand_pts)
        sel_local = cand_local[np.asarray(inside, dtype=bool)]
    if sel_local.size == 0:
        return np.empty(0, dtype=np.int64)

    sel_globals = globals_arr[sel_local].astype(np.int64, copy=False)
    if claimed is not None:
        free = ~claimed[sel_globals]
        sel_local = sel_local[free]
        sel_globals = sel_globals[free]
    if sel_globals.size < 2:
        return sel_globals

    # Representative = the vertex nearest the nominal connection point.
    x, y = point_xy if point_xy is not None else (point.x, point.y)
    dx = data[sel_local, 0] - x
    dy = data[sel_local, 1] - y
    rep_pos = int(np.argmin(dx * dx + dy * dy))
    if rep_pos:
        # Advanced indexing already made a private copy. Move the nearest
        # vertex to the front while retaining the order of every other one.
        representative = sel_globals[rep_pos]
        sel_globals[1:rep_pos + 1] = sel_globals[:rep_pos]
        sel_globals[0] = representative
    return sel_globals


# Pads per :func:`_pad_members_batch` slice. Bounds the flattened
# (pad, candidate vertex) arrays; a pad has a few dozen candidates.
_PAD_BATCH: int = 8192


def _pad_members_batch(
    kdtree: scipy.spatial.KDTree,
    regions: list,
) -> list[np.ndarray]:
    """For each pad outline in ``regions``, the tree-local indices of the
    mesh vertices under it - the membership half of
    :func:`_vertices_under_pad` (same bounding-circle candidates, in the same
    order, tested against the same epsilon-buffered outline), done for a
    whole layer's pads in a handful of vectorised calls instead of four
    Python→C round trips per pad. Which vertices are still free, and each
    group's representative, depend on the order pads are visited in and stay
    with the caller."""
    out: list[np.ndarray] = []
    data = kdtree.data
    eps = _PAD_MEMBERSHIP_EPS_MM
    for start in range(0, len(regions), _PAD_BATCH):
        chunk = np.asarray(regions[start:start + _PAD_BATCH], dtype=object)
        b = shapely.bounds(chunk)
        centres = np.column_stack((0.5 * (b[:, 0] + b[:, 2]),
                                   0.5 * (b[:, 1] + b[:, 3])))
        radii = 0.5 * np.hypot(b[:, 2] - b[:, 0], b[:, 3] - b[:, 1]) + eps
        # An empty outline has NaN bounds; it catches nothing.
        blank = ~np.isfinite(radii) | ~np.isfinite(centres).all(axis=1)
        if blank.any():
            centres[blank] = 0.0
            radii[blank] = -1.0
        # return_sorted=False: a single-point query is unsorted, and the
        # candidate order decides ties for the representative.
        cands = kdtree.query_ball_point(centres, radii, return_sorted=False)
        if blank.any():
            for i in np.flatnonzero(blank).tolist():
                cands[i] = []
        lens = np.fromiter((len(c) for c in cands), dtype=np.int64,
                           count=len(cands))
        total = int(lens.sum())
        if total == 0:
            out.extend(np.empty(0, dtype=np.int64) for _ in cands)
            continue
        flat = np.fromiter((i for c in cands for i in c), dtype=np.int64,
                           count=total)
        # quad_segs=16 is what ``region.buffer(eps)`` uses (shapely.buffer's
        # own default is 8).
        members = shapely.buffer(chunk, eps, quad_segs=16)
        inside = shapely.contains_xy(
            np.repeat(members, lens), data[flat, 0], data[flat, 1])
        ends = np.cumsum(lens)
        for s, e in zip((ends - lens).tolist(), ends.tolist()):
            out.append(flat[s:e][inside[s:e]])
    return out


def _pad_members_for_layer(kdtree, layer_i, regions, cache):
    """Share candidates within a layer when resolving terminal attachments.

    A changed pad membership tolerance requires new selections. Cache only
    one set of ordered regions per layer.
    """
    if cache is None:
        return _pad_members_batch(kdtree, regions)
    # WKB omits the GEOS precision grid, which can change a pad buffer.
    shapes = np.asarray(regions, dtype=object)
    outlines = list(zip(shapely.to_wkb(shapes), shapely.get_precision(shapes).tolist()))
    key = (kdtree, _PAD_MEMBERSHIP_EPS_MM, outlines)
    previous = cache.get(layer_i)
    if previous is not None and previous[0] == key:
        return previous[1]
    # The two halves of a through via share their inner drill patch.
    index = {}
    unique = []
    for outline, region in zip(outlines, regions):
        if outline not in index:
            index[outline] = len(unique)
            unique.append(region)
    selections = _pad_members_batch(kdtree, unique)
    result = [selections[index[outline]] for outline in outlines]
    cache[layer_i] = (key, result)
    return result


def _build_contraction(
    N: int, vertex_groups: list[np.ndarray],
) -> "tuple[np.ndarray, int] | None":
    """Build the index remap that collapses each equipotential-patch vertex
    group into a single variable.

    Returns ``(inverse, M)`` where ``inverse`` is a length-``N`` array
    mapping every original variable index to its reduced index in
    ``[0, M)``, or ``None`` when there is nothing to contract. Grouped
    vertices share their group's reduced index; everything else keeps a
    unique one. Original index order is preserved, so the ground node
    (original index ``N - 1``) stays last in the reduced system.

    Built with an O(N) cumulative-sum rank rather than ``np.unique`` (an
    O(N log N) sort): ``parent`` is ``arange(N)`` with only the handful of
    grouped members rewritten, so sorting it is wasted work on a
    multi-million-variable system.
    """
    groups = [g for g in vertex_groups if len(g) >= 2]
    if not groups:
        return None
    # int32 remap (matches the COO index dtype so ``inverse[all_rows]`` in the
    # caller stays int32); bit-identical, matrices never reach 2³¹ rows.
    idx_dtype = np.int32 if N <= _MATRIX_INDEX_MAX else np.int64
    # parent[i] = the representative of i's group, or i itself.
    # removed[i] = True for a non-representative group member (dropped).
    parent = np.arange(N, dtype=idx_dtype)
    removed = np.zeros(N, dtype=bool)
    for group in groups:
        g = np.asarray(group, dtype=np.int64)
        parent[g[1:]] = int(g[0])
        removed[g[1:]] = True
    # Reduced index of a kept original index = its rank among kept indices.
    # parent only ever points at kept indices, so new_index[parent] gives
    # the reduced index of every original variable.
    new_index = (np.cumsum(~removed, dtype=idx_dtype) - 1)
    inverse = new_index[parent]
    return inverse, int(new_index[-1]) + 1


# Module-level handle on the meshing pool currently in flight. The GUI's
# abort path (see :func:`cancel_active_mesh_pool`) shuts this down so a
# user-cancelled solve doesn't leak worker processes that keep running
# their Triangle call to completion in the background.
_active_mesh_pool: ProcessPoolExecutor | None = None
# The _SharedMeshPool instance owning _active_mesh_pool, so the cancel path can
# drop its pool reference (else the next pass submits to the shut-down pool and
# raises "cannot schedule new futures after shutdown").
_active_shared_pool: "_SharedMeshPool | None" = None
_active_mesh_pool_lock = threading.Lock()
# Set by cancel_active_mesh_pool(); lets the meshing dispatch tell a genuine
# BrokenProcessPool / RuntimeError from a user cancellation. Cleared at the
# start of each solve().
_mesh_cancel_event = threading.Event()


class SolveCancelled(Exception):
    """Raised when meshing is aborted via :func:`cancel_active_mesh_pool`
    (the GUI's solve-cancel path), so the cancellation surfaces as a
    recognisable exception type instead of an opaque ``CancelledError`` /
    ``RuntimeError`` leaking out of :func:`solve`."""


# How long an idle worker pool is kept alive between solves. On Windows the
# ``spawn`` start method re-imports numpy / shapely / triangle in every
# worker, measured at ~1.3 s of a ~2 s meshing stage - paid again on every
# re-solve, every adaptive-gain iteration and every cap-loop port solve.
# Keeping the pool warm across solves removes that entirely; the timeout
# stops a long-idle GUI session from holding N processes forever.
_MESH_POOL_IDLE_TIMEOUT_S: float = float(
    os.environ.get("PDNSOLVER_MESH_POOL_IDLE_TIMEOUT", "300"),
)
# Set PDNSOLVER_MESH_POOL_PERSIST=0 to restore the old behaviour (a fresh
# pool per solve) - useful when debugging worker-state issues.
_MESH_POOL_PERSIST: bool = (
    os.environ.get("PDNSOLVER_MESH_POOL_PERSIST", "1") != "0"
)


class _SharedMeshPool:
    """A meshing pool created lazily on first parallel use and reused across the
    connected AND disconnected meshing passes, so one solve spawns the worker
    processes (and re-imports numpy/shapely/triangle into them) at most once
    instead of once per pass. Registered as the active pool for the GUI cancel
    path for its whole lifetime.

    When :data:`_MESH_POOL_PERSIST` is set (the default) the pool is also
    kept alive *between* solves - :meth:`release` parks it in a module-level
    slot instead of shutting it down, and the next solve adopts it if the
    worker count matches and it hasn't been idle longer than
    :data:`_MESH_POOL_IDLE_TIMEOUT_S`. The cancel path
    (:func:`cancel_active_mesh_pool`) still tears it down hard, so a
    cancelled solve never leaves half-dispatched work behind.
    """

    __slots__ = ("pool", "max_workers")

    def __init__(self) -> None:
        self.pool: ProcessPoolExecutor | None = None
        self.max_workers: int | None = None

    def get(self, max_workers: int) -> ProcessPoolExecutor:
        global _active_mesh_pool, _active_shared_pool
        pool = self.pool
        if pool is not None:
            return pool
        pool = _acquire_pooled_executor(max_workers)
        with _active_mesh_pool_lock:
            if not _mesh_cancel_event.is_set():
                self.pool = _active_mesh_pool = pool
                self.max_workers = max_workers
                _active_shared_pool = self
                # Cancellation may clear self.pool immediately after unlock.
                return pool
        # Cancellation won the race while acquiring this executor.
        pool.shutdown(cancel_futures=True, wait=False)
        raise SolveCancelled("meshing cancelled")

    def release(self, *, success: bool = True) -> None:
        """Park only a healthy pool whose work is complete."""
        global _active_mesh_pool, _active_shared_pool
        with _active_mesh_pool_lock:
            pool, self.pool = self.pool, None
            workers, self.max_workers = self.max_workers, None
            if _active_mesh_pool is pool:
                _active_mesh_pool = None
            if _active_shared_pool is self:
                _active_shared_pool = None
        if pool is None:
            return
        if success and _MESH_POOL_PERSIST and workers is not None:
            _park_pooled_executor(pool, workers)
        else:
            pool.shutdown(cancel_futures=True, wait=True)

    # Back-compat alias: older call sites (and the cancel path) say ``close``.
    def close(self) -> None:
        self.release()


# Parked (idle but alive) executor, reused by the next solve.
_idle_pool: "ProcessPoolExecutor | None" = None
_idle_pool_workers: int = 0
_idle_pool_parked_at: float = 0.0


def _idle_pool_matches(max_workers: int) -> bool:
    # A scheduling hint outside the lock. Always rechecked under the lock
    # before handing a parked executor to a solve.
    return (_idle_pool is not None and _idle_pool_workers == max_workers
            and time.monotonic() - _idle_pool_parked_at < _MESH_POOL_IDLE_TIMEOUT_S)


def _acquire_pooled_executor(max_workers: int) -> ProcessPoolExecutor:
    """Adopt the parked executor when it matches and is still fresh,
    otherwise spawn a new one."""
    global _idle_pool, _idle_pool_workers, _idle_pool_parked_at
    with _active_mesh_pool_lock:
        pool = _idle_pool
        if pool is not None:
            if _idle_pool_matches(max_workers):
                _idle_pool = None
                _idle_pool_workers = 0
                log.debug("Reusing warm mesh pool (%d workers)", max_workers)
                return pool
            # Stale or wrong size - drop it and build a fresh one below.
            _idle_pool = None
            _idle_pool_workers = 0
    if pool is not None:
        pool.shutdown(cancel_futures=True, wait=False)
    return ProcessPoolExecutor(max_workers=max_workers)


def _park_pooled_executor(pool: ProcessPoolExecutor, max_workers: int) -> None:
    """Keep ``pool`` alive for the next solve. Any previously parked pool is
    shut down (only one is ever held)."""
    global _idle_pool, _idle_pool_workers, _idle_pool_parked_at
    with _active_mesh_pool_lock:
        if _mesh_cancel_event.is_set():
            pool.shutdown(cancel_futures=True, wait=False)
            return
        stale, _idle_pool = _idle_pool, pool
        _idle_pool_workers = max_workers
        _idle_pool_parked_at = time.monotonic()
    if stale is not None and stale is not pool:
        stale.shutdown(cancel_futures=True, wait=False)


def shutdown_idle_mesh_pool() -> None:
    """Shut down the parked mesh pool, if any. Called by the cancel path and
    available to hosts that want to reclaim the worker processes eagerly
    (e.g. on application exit)."""
    global _idle_pool, _idle_pool_workers
    with _active_mesh_pool_lock:
        pool, _idle_pool = _idle_pool, None
        _idle_pool_workers = 0
    if pool is not None:
        pool.shutdown(cancel_futures=True, wait=False)


def cancel_active_mesh_pool() -> None:
    """Tear down any in-flight meshing pool. Safe to call from any thread
    and safe to call when no pool is active.

    Public API for the GUI's solve-cancel path. Internally calls
    ``pool.shutdown(cancel_futures=True, wait=False)`` - already-running
    Triangle calls in worker processes will still finish their current
    polygon (we can't kill a C library mid-call), but no further work is
    dispatched and the pool's queues are torn down so the workers exit
    once their current task returns.

    Sets :data:`_mesh_cancel_event` and drops the shared pool's reference to
    the now-dead executor so the meshing dispatch reports a clean
    :class:`SolveCancelled` (rather than an opaque ``CancelledError`` /
    ``RuntimeError``) and any subsequent pass creates a fresh pool.
    """
    global _active_mesh_pool, _active_shared_pool
    _mesh_cancel_event.set()
    with _active_mesh_pool_lock:
        pool = _active_mesh_pool
        _active_mesh_pool = None
        # Null the shared holder's pool so the next _SharedMeshPool.get()
        # builds a fresh executor instead of submitting to this dead one.
        if _active_shared_pool is not None:
            _active_shared_pool.pool = None
            _active_shared_pool.max_workers = None
            _active_shared_pool = None
    if pool is not None:
        try:
            pool.shutdown(cancel_futures=True, wait=False)
        except Exception as e:
            log.warning(f"cancel_active_mesh_pool: shutdown failed ({e})")
    # A cancel must not leave a warm pool behind either: the parked executor
    # may hold queued work from the cancelled solve.
    try:
        shutdown_idle_mesh_pool()
    except Exception as e:  # pragma: no cover - defensive
        log.warning(f"cancel_active_mesh_pool: idle-pool shutdown failed ({e})")


class SolverWarning(Warning):
    """
    A warning that is raised by the solver when it encounters a problem
    that does not prevent it from solving the problem, but may indicate
    a potential issue with the problem definition.
    """


# A connection point farther than this many mesh cells (× the mesher's
# maximum edge length) from the nearest copper vertex on its net is treated
# as "off copper" and warned about - see NodeIndexer.create.
_OFF_COPPER_WARN_FACTOR = 3.0

# --- The ground-node current diagnostic --------------------------------------
# A sound solve leaves each voltage reference carrying no current. What it
# does carry is judged against the size of the solve: one microamp per amp of
# load current, with a floor for a solve that carries almost none. These are
# the figures fypa.selfcheck uses for its own balances (CURRENT_LIMIT_PER_AMP,
# CURRENT_FLOOR_A).
_GROUND_CURRENT_PER_AMP: float = 1e-6
_GROUND_CURRENT_FLOOR_A: float = 1e-9
# On top of that comes the round-off no solve can avoid, which is set by the
# rail voltages and the copper's conductance, not by the load: 48 V copper
# on a 0.1 mm mesh leaves some 1e-8 A at the reference whether it feeds 1 uA
# or 1 A. A ground-node current up to this many times the solve's own
# round-off figure (see _ground_roundoff_a) is round-off and is not
# reported. fypa.selfcheck allows its balances the same factor
# (ROUNDOFF_FACTOR); on the bundled designs and the validation coverage
# boards the ground-node current reaches at most a third of the figure.
_GROUND_ROUNDOFF_FACTOR: float = 64.0
# Matrix entries per pass of the round-off figure: bounds its temporaries.
_GROUND_ROUNDOFF_BLOCK: int = 1 << 22


def _ground_current_scale(networks, node_indexer, v: np.ndarray) -> tuple[float, float]:
    """``(load current, source current)`` of a solve, in amps: the sum of the
    loads' set currents, and the sum of what the sources and regulators carry
    in the solution ``v`` (their current variables). The ground-node current
    is judged against the first, or against the second when no load draws
    current (a board loaded only by resistors, or not loaded at all)."""
    load = 0.0
    for net in networks:
        for elem in net.elements:
            if isinstance(elem, problem.CurrentSource):
                load += abs(float(elem.current))
    source = 0.0
    for index in node_indexer.extra_source_to_global_index.values():
        amps = abs(float(v[index]))
        if math.isfinite(amps):
            source += amps
    return load, source


def _ground_roundoff_a(assembly, net_rows, net_cols, net_vals, v: np.ndarray,
                       inverse: np.ndarray | None, v_cap: float) -> float:
    """What round-off alone can leave in the ground-node current, in amps.

    The reference node makes up whatever the rows of the system are out by.
    A row closes no better than machine epsilon times the sum of its
    |conductance| x |potential| terms, however good the solve. A pad's row is
    the sum of its vertices' rows, where thousands of large terms cancel, and
    its figure grows with the square root of their number as well. The rows
    add as a random walk. (fypa.selfcheck builds the same figures for a
    stored solve.)

    The terms are those of the system before the pads were contracted
    (``inverse`` maps each of its rows to its row afterwards): the
    cancellation inside a pad no longer shows in the contracted matrix.

    ``v_cap`` (volts, 0 for none) bounds the potentials. Copper that a broken
    loop left floating can sit at megavolts, and must not raise the allowance
    for the very fault this diagnostic is there to report.
    """
    n = int(v.shape[0])
    v_abs = np.abs(np.asarray(v, dtype=np.float64))
    v_abs[~np.isfinite(v_abs)] = 0.0
    if v_cap > 0.0:
        np.minimum(v_abs, v_cap, out=v_abs)
    noise = np.zeros(n, dtype=np.float64)
    for rows, cols, vals in (
        (assembly.mesh_rows, assembly.mesh_cols, assembly.mesh_vals),
        (np.asarray(net_rows, dtype=np.int64), np.asarray(net_cols, dtype=np.int64),
         np.asarray(net_vals, dtype=np.float64)),
    ):
        for start in range(0, len(vals), _GROUND_ROUNDOFF_BLOCK):
            block = slice(start, start + _GROUND_ROUNDOFF_BLOCK)
            noise += np.bincount(
                rows[block], weights=np.abs(vals[block]) * v_abs[cols[block]],
                minlength=n)[:n]
    if inverse is not None:
        members = np.bincount(inverse)
        noise = np.bincount(inverse, weights=noise) * np.sqrt(members)
    return float(np.finfo(np.float64).eps * math.sqrt(float(np.sum(noise * noise))))


@dataclass(frozen=True)
class SolverInfo:
    """Diagnostic information from the solver."""
    ground_node_current: float  # Should be ~0 for well-posed problems
    residual_norm: float        # ||L @ v - r||, should be ~0 for solved systems
    # Which _solve_robust candidate produced the returned solution
    # ("pardiso-sym", "pardiso", "superlu", "minres"/"lgmres",
    # "minres+ridge"/"lgmres+ridge", or "direct-best-effort"). Defaulted so
    # SolverInfo instances pickled before this field existed (solve caches,
    # lean solutions) still load: pickle restores the old __dict__ and
    # attribute lookup falls back to this class-level default.
    method: str = "unknown"
    # Electro-thermal loop outcome. ``thermal_iterations`` is 0 when the
    # loop did not run (the default isothermal solve). Defaulted so older
    # pickled SolverInfo objects still load.
    thermal_iterations: int = 0
    thermal_converged: bool = True
    max_temperature_rise_c: float = 0.0
    thermal_ambient_c: float | None = None
    # Why the copper-sensitivity (adjoint) solves were skipped, or "" when
    # they ran or there were no loads. Defaulted for older pickles.
    sensitivity_skipped: str = ""
    # A planned CPU selection can be reused in an experimental session.
    # A transient worker failure must be retried on the next automatic solve.
    cudss_skipped: str = ""
    # The built model can fall back to local cooling on missing board data.
    thermal_spreading: bool = False
    thermal_clamped: bool = False
    # Triangles across thin copper where the mesher's triangle budget made it
    # use fewer than ``width_refinement_factor``; 0 when it did not (see
    # ``mesh._refine_thin_copper``). Defaulted for older pickles.
    thin_copper_across: float = 0.0
    # True when this solve reused the mesh of the solve before it in this
    # process (the mesh + Laplacian assembly cache, ``_MeshAssembly``): the
    # copper, its triangles and its terminals are those of that solve and
    # only values changed. False when it meshed. Defaulted for older pickles.
    mesh_reused: bool = False


@dataclass(frozen=True)
class ThermalConfig:
    """Settings for the optional coupled electro-thermal solve.

    Copper resistivity rises about 0.39 %/K, so a rail that dissipates real
    power is more resistive than the isothermal solve assumes - and the
    error compounds, because the extra resistance dissipates more power.
    With ``enabled`` set, :func:`solve` runs a fixed-point loop: solve,
    convert each triangle's areal power density into a local temperature
    rise, rescale that triangle's sheet conductance, re-solve, repeat until
    the temperature field stops moving.

    Two thermal models:

    * **Board model** (``board`` set, a :class:`pdnsolver.thermal.ThermalBoard`
      the FYPA loader builds from the layout): the heat spreads through a
      layered finite-difference model of the board - every net's copper on
      every layer, the laminate and plated barrels between layers,
      convection from both faces - and lumped parts (via barrels, series
      parts, regulator conversion loss) heat it too. A hot neck warms its
      surroundings and a pour acts as the heatsink it is. Each triangle
      takes its grid cell's temperature, so a feature much narrower than a
      cell reads its cell's mean.
    * **Local model** (``board`` is ``None``): each triangle sheds its heat
      straight to ambient through ``heat_transfer_w_per_m2k`` (both board
      faces combined), so

        ΔT [K] = p [W/mm²] · 1e6 / h [W/(m²·K)]

      There is no lateral heat spreading, which makes the result an
      *upper* bound - often many times over - on the rise of small hot
      features, and a reasonable estimate for broad ones. A 1 mm trace at
      5 A over a plane reads ~300 K (the clamp) here, ~25 K in the board
      model (``tests/test_thermal_board.py``).

    ``h`` of 20 W/(m²·K) is typical for a bare board in still air counting
    both faces; forced air or a chassis heatsink is higher (50-100), a
    conformally coated board in a sealed box lower.
    """

    enabled: bool = False
    # Ambient / board reference temperature in °C. The isothermal solve has
    # already applied this to the layer conductances handed to solve(), so
    # it is used here only to evaluate rho(T) consistently at T = ambient + rise.
    ambient_c: float = 20.0
    # Combined both-faces heat transfer coefficient, W/(m²·K).
    heat_transfer_w_per_m2k: float = 20.0
    # Copper temperature coefficient of resistance, per K.
    alpha_per_c: float = 0.00393
    max_iterations: int = 8
    # Converged when the largest per-triangle temperature change between
    # iterations falls below this.
    tolerance_c: float = 0.25
    # Under-relaxation on the temperature update. The coupling is mildly
    # positive-feedback, so damping keeps a hot spot from oscillating.
    relaxation: float = 0.7
    # Anderson acceleration of the temperature update: the first step is
    # taken in full and each later one also uses the last
    # ``acceleration_depth`` iterates to extrapolate toward the fixed point,
    # so the loop needs fewer electrical solves. It reaches the same fixed
    # point and stops on the same criterion (the plain relaxed step would
    # move less than ``tolerance_c``). When the mismatch grows the history is
    # dropped and that step is the plain relaxed one. 0 turns it off and
    # leaves the plain relaxed iteration throughout.
    acceleration_depth: int = 2
    # Safety rail: a near-zero h, or a micro-sliver triangle carrying a
    # numerically enormous gradient, would otherwise drive the conductance
    # to zero and the matrix singular. Rises are clamped here and the clamp
    # is reported.
    max_rise_c: float = 300.0
    # Optional board model with lateral heat spreading
    # (:class:`pdnsolver.thermal.ThermalBoard`). When set, each iteration's
    # copper loss - plus the loss of resistors marked ``heat_source`` (vias,
    # series parts) and of regulators - is solved on the board's layered
    # grid, and each triangle takes its cell's temperature, instead of the
    # local ``p / h`` above. ``None`` keeps the local model.
    board: object | None = None
    # Whether the caller wants that board model: the FYPA loader builds
    # ``board`` from the layout when this is set (the solver itself has no
    # stackup or outline to build it from).
    spreading: bool = True


class _Anderson:
    """Anderson acceleration of a damped fixed-point iteration ``x <- g(x)``.

    :meth:`step` takes the iterate ``x`` and its mismatch ``f = g(x) - x``
    and returns the next iterate: the full step ``x + f`` corrected by the
    combination of the last ``depth`` differences that best cancels the
    mismatch (least squares). The first step has no history and is the full
    step. When the mismatch grew since the last step the history is
    misleading: it is dropped and the damped step ``x + beta·f`` returned,
    which is the plain relaxed iteration.
    """

    def __init__(self, depth: int, beta: float):
        self.depth = int(depth)
        self.beta = float(beta)
        self._x: np.ndarray | None = None
        self._f: np.ndarray | None = None
        self._norm = math.inf
        self._dx: list[np.ndarray] = []
        self._df: list[np.ndarray] = []
        self.restarts = 0

    def step(self, x: np.ndarray, f: np.ndarray) -> np.ndarray:
        norm = float(np.linalg.norm(f))
        grew = self._f is not None and not norm < self._norm
        if grew:
            self._dx.clear()
            self._df.clear()
            self.restarts += 1
        elif self._f is not None:
            self._dx.append(x - self._x)
            self._df.append(f - self._f)
            del self._dx[:-self.depth], self._df[:-self.depth]
        self._x, self._f, self._norm = x, f, norm
        if grew:
            return x + self.beta * f
        new = x + f
        if self._df:
            dF = np.stack(self._df, axis=1)
            # Normal equations: a handful of unknowns over every triangle.
            gamma, *_ = np.linalg.lstsq(dF.T @ dF, dF.T @ f, rcond=1e-12)
            if np.all(np.isfinite(gamma)):
                new -= np.stack(self._dx, axis=1) @ gamma
                new -= dF @ gamma
        return new


@dataclass
class LayerSolution:
    meshes: list[mesh.Mesh]
    potentials: list[mesh.ZeroForm]
    # Per-triangle areal dissipation (W/mm²): sheet conductance x |grad V|²,
    # with the conductance the solve ended with (``tri_conductances`` after
    # the electro-thermal loop, else the layer's).
    power_densities: list[mesh.TwoForm] = field(default_factory=list)
    disconnected_meshes: list[mesh.Mesh] = field(default_factory=list)
    # Per-triangle temperature rise above ambient (K), parallel to
    # ``power_densities``. Empty unless the electro-thermal loop ran.
    temperature_rises: list[mesh.TwoForm] = field(default_factory=list)
    # Per-triangle sheet conductance (S) the final solve used, per mesh.
    # Only set when the electro-thermal loop ran (the conductance then varies
    # triangle to triangle); otherwise every triangle has the layer's.
    tri_conductances: list[np.ndarray] = field(default_factory=list)
    # Adjoint field per sensitivity target (see Problem.sensitivity_targets),
    # units V/A (ohms): key -> one per-vertex array per mesh, parallel to
    # ``potentials``, stored as float32 deltas from the per-mesh float64
    # offset in ``adjoint_offsets[key][i]`` (see
    # :func:`pdnsolver.sensitivity.mesh_adjoint`).
    adjoints: dict[str, list[np.ndarray | None]] = field(default_factory=dict)
    adjoint_offsets: dict[str, list[float]] = field(default_factory=dict)


@dataclass
class Solution:
    problem: problem.Problem
    layer_solutions: list[LayerSolution]
    solver_info: SolverInfo
    # Per sensitivity target that was solved: key -> {"objective_v": the
    # load's V(f) - V(t), "current_a": its current}. Targets whose network
    # was dropped from the solve (a dead terminal) are absent.
    sensitivity: dict[str, dict] = field(default_factory=dict)


def construct_strtrees_from_layers(layers: list[problem.Layer]
                                   ) -> list[shapely.strtree.STRtree]:
    """
    Construct STRtrees for each layer in the problem.

    Args:
        layers: List of layers to construct STRtrees for

    Returns:
        List of STRtrees, one for each layer
    """
    strtrees = []
    for layer in layers:
        strtree = shapely.strtree.STRtree(layer.geoms)
        strtrees.append(strtree)
    return strtrees


def resolve_connection_geoms(
    problem: problem.Problem,
    strtrees: list[shapely.strtree.STRtree],
    layer_to_index: dict[int, int],
) -> dict[int, list[int]]:
    """Map each ``Connection`` to the ``layer.geoms`` indices its point lies in.

    Returns ``{id(conn): [geom_i, ...]}``. Computed with one batched
    point-in-polygon pass per layer (:func:`_points_within_geoms`, edge
    points included) instead of a per-connection ``query`` + Python
    ``intersects`` loop. The result is shared
    by the connectivity graph and the dead-terminal filter, which both need
    exactly this map (previously each recomputed it, point-at-a-time).
    """
    conns_by_layer: dict[int, list[problem.Connection]] = collections.defaultdict(list)
    for network in problem.networks:
        for conn in network.connections:
            # A layer-less connection (unattached terminal) can't be located on
            # any layer - skip it rather than KeyError. The downstream stamping
            # guards (see solve()) already treat this as a legal state.
            if conn.layer is None:
                continue
            conns_by_layer[layer_to_index[id(conn.layer)]].append(conn)

    out: dict[int, list[int]] = {}
    for layer_i, conns in conns_by_layer.items():
        qi, gi = _points_within_geoms(
            strtrees[layer_i],
            np.asarray([c.point for c in conns], dtype=object),
            boundary=True,
        )
        for q, g in zip(qi.tolist(), gi.tolist()):
            out.setdefault(id(conns[q]), []).append(g)
    return out


@dataclass
class ConnectivityGraph:
    nodes: list["Node"] = field(default_factory=list)

    @dataclass(eq=False)
    class Node:
        layer_i: int  # Index of the layer in the Problem
        geom_i: int   # Index of this particular polygon in the layer.geoms tuple
        is_root: bool = False
        neighbors: set["ConnectivityGraph.Node"] = field(default_factory=set)

    @classmethod
    def create_from_problem(cls,
                            problem: problem.Problem,
                            strtrees: list[shapely.strtree.STRtree],
                            conn_geoms: dict[int, list[int]] | None = None,
                            ) -> "ConnectivityGraph":
        # First, we construct Node objects for ever layer geometry in the layers
        # that is, a list nodes_by_layers[layer_i][geom_i] gives us the
        # Node that coresponds to the layer_i-th layers geom_i-th geometry
        # object.
        nodes_by_layers = []
        for layer_i, layer in enumerate(problem.layers):
            nodes_by_layers.append(
                [cls.Node(layer_i=layer_i, geom_i=geom_i)
                 for geom_i, geom in enumerate(layer.geoms)]
            )

        # Pre-build id(layer) → index lookup so we don't pay O(L) per
        # connection in the inner loop. ``problem.layers.index(...)`` is
        # called once per connection per network - for boards with many
        # directives that's O(L · K) work for no reason. id() works as a
        # key because Layer is a frozen dataclass containing an unhashable
        # MultiPolygon (so hash() would fail) and the SAME Layer instance
        # is used in conn.layer everywhere.
        layer_to_index = {id(layer): i for i, layer in enumerate(problem.layers)}

        # And finally, we walk through each of the networks, figure out
        # which Nodes are connected to each of the Connection and then
        # consider those Nodes connected to each other.
        for network in problem.networks:
            nodes_in_this_network = []
            for conn in network.connections:
                # A layer-less connection (unattached terminal) has no geometry
                # to place on the connectivity graph - skip rather than KeyError.
                if conn.layer is None:
                    continue
                # Find the layer index for this connection
                layer_i = layer_to_index[id(conn.layer)]
                # Geoms this connection's point lies in. The shared precomputed
                # map (one vectorised query per layer) already applied the
                # intersects predicate; without it, fall back to a per-point
                # STRtree query + intersects filter.
                if conn_geoms is not None:
                    geom_indices = conn_geoms.get(id(conn), ())
                else:
                    geom_indices = [
                        gi for gi in strtrees[layer_i].query(conn.point)
                        if conn.layer.geoms[gi].intersects(conn.point)
                    ]
                for geom_i in geom_indices:
                    intersecting_node = nodes_by_layers[layer_i][geom_i]
                    nodes_in_this_network.append(intersecting_node)

                    if network.has_source:
                        intersecting_node.is_root = True
            # Wire the nodes together. Dedupe first: nodes_in_this_network holds
            # one entry per connection, so a high-pin-count net (e.g. a GND pour
            # with thousands of pins) lands the same few geometry nodes many
            # times over, and itertools.combinations would then do O(pins²)
            # redundant pair work + set-adds. dict.fromkeys dedupes by identity
            # while preserving order (deterministic). Reduces to O(distinct
            # geoms²), typically single digits.
            distinct_nodes = list(dict.fromkeys(nodes_in_this_network))
            for node_a, node_b in itertools.combinations(distinct_nodes, 2):
                node_a.neighbors.add(node_b)
                node_b.neighbors.add(node_a)

        # And finally flatten the list of nodes into a single list
        nodes = [
            node for xs in nodes_by_layers for node in xs
        ]

        return cls(nodes=nodes)

    def compute_connected_nodes(self) -> list[Node]:
        """
        Return a list of all nodes that are either root nodes themselves
        or are connected to a root node via any connection.
        """
        open_set = {n for n in self.nodes if n.is_root}
        closed_set = set()

        while open_set:
            node = open_set.pop()
            closed_set.add(node)
            for neighbor in node.neighbors:
                if neighbor not in closed_set:
                    open_set.add(neighbor)

        return list(closed_set)


# Clamp on |half-cotangent|. cot(θ) → ±∞ as θ → 0 or π, so a single sliver
# triangle can otherwise produce a ~1e18 matrix entry that dwarfs every real
# conductance and wrecks the factorisation. 5e3 corresponds to apex angles down
# to ~0.0057°; Triangle normally emits angles ≥ 20° (|cot| ≈ 2.75), so the clamp
# is only hit on degenerate output.
_MAX_HALF_COT = 5.0e3


def _half_cotangent(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """cot(θ) / 2 for the apex angle θ between an apex's two outgoing edges
    ``a`` and ``b``, computed for every triangle at once.

    cot θ = cos θ / sin θ = (a·b) / |a×b|. The apex angle of a triangle is
    always in (0, π), so sin θ > 0 and the cross magnitude carries no sign -
    the SIGN of cot θ comes solely from the dot product, so obtuse apices
    (θ > 90°, a·b < 0) correctly yield a NEGATIVE cotangent. Dropping that sign
    (taking |cot|) makes the linear-FEM stiffness weight (cot α + cot β)/2
    inconsistent: it over-conducts obtuse triangles, so solved trace resistance
    comes out low and does not converge under mesh refinement. The magnitude is
    clamped symmetrically at :data:`_MAX_HALF_COT` (see there)."""
    dot = a[:, 0] * b[:, 0] + a[:, 1] * b[:, 1]
    crs = a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]
    out = np.zeros_like(dot)
    np.divide(dot, np.abs(crs), out=out, where=crs != 0)
    # Halve THEN clamp, so _MAX_HALF_COT is a clamp on the half-cotangent (the
    # quantity that enters the stiffness matrix), as its name and the comment
    # above say. Clamping before the * 0.5 would clamp the full cotangent and
    # halve the effective limit to 2.5e3.
    out *= 0.5
    np.clip(out, -_MAX_HALF_COT, _MAX_HALF_COT, out=out)
    return out


def _mesh_source_arrays(msh: mesh.Mesh) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(xys (N, 2) float, tris (T, 3) int64)`` for a mesh.

    Prefers the flat triangle-soup arrays retained by ``from_triangle_soup``
    (``_source_xys`` / ``_source_tris``); falls back to reconstructing them
    from the half-edge form for very old pickled or hand-built meshes."""
    N = len(msh.vertices)
    xys = getattr(msh, "_source_xys", None)
    tris = getattr(msh, "_source_tris", None)
    if xys is None or tris is None or (N > 0 and np.asarray(xys).size == 0):
        xys = np.empty((N, 2), dtype=DTYPE)
        for vt in msh.vertices:
            xys[vt.i, 0] = vt.p.x
            xys[vt.i, 1] = vt.p.y
        tri_rows: list[tuple[int, int, int]] = []
        for face in msh.faces:
            verts = list(face.vertices)
            if len(verts) == 3:
                tri_rows.append((verts[0].i, verts[1].i, verts[2].i))
        tris = (np.asarray(tri_rows, dtype=np.int64)
                if tri_rows else np.empty((0, 3), dtype=np.int64))
    return np.asarray(xys, dtype=DTYPE), np.asarray(tris, dtype=np.int64)


def laplace_operator(mesh: mesh.Mesh) -> scipy.sparse.coo_matrix:
    """Cotangent Laplacian for a single mesh as an (N, N) sparse COO matrix.

    Single-mesh reference implementation. The solve path builds every mesh's
    Laplacian at once through :func:`process_mesh_laplace_operators` (which
    shares the same :func:`_half_cotangent` kernel); this function is kept as
    the readable per-mesh form and is cross-checked against the batched path in
    the tests.

    The off-diagonal weight on each directed edge (i, k) is
    ``sum_t cot(opposite_apex_t) / 2`` over the (one or two) triangles t
    sharing the edge - the standard cotangent-Laplacian stiffness. Boundary
    edges get one half-cotangent (only one triangle touches them); interior
    edges get ``(cot α + cot β) / 2``. See :func:`_half_cotangent` for why the
    cotangent must be signed.

    Orphan vertices (in the vertex list but in no triangle - Triangle keeps
    input seed points even when FP drops them just outside the polygon) are
    pinned to v=0 with a ``1.0`` diagonal entry so the system stays
    non-singular.
    """
    N = len(mesh.vertices)
    xys, tris = _mesh_source_arrays(mesh)

    row_chunks: list[np.ndarray] = []
    col_chunks: list[np.ndarray] = []
    val_chunks: list[np.ndarray] = []

    if tris.shape[0] > 0:
        v0 = tris[:, 0]
        v1 = tris[:, 1]
        v2 = tris[:, 2]
        p0 = xys[v0]
        p1 = xys[v1]
        p2 = xys[v2]

        w_for_edge_v1_v2 = _half_cotangent(p1 - p0, p2 - p0)  # apex 0 ↔ (v1,v2)
        w_for_edge_v2_v0 = _half_cotangent(p2 - p1, p0 - p1)  # apex 1 ↔ (v2,v0)
        w_for_edge_v0_v1 = _half_cotangent(p0 - p2, p1 - p2)  # apex 2 ↔ (v0,v1)

        # Off-diagonal: L[i, k] += w on both directions of each edge.
        rows = np.concatenate([v1, v2, v2, v0, v0, v1])
        cols = np.concatenate([v2, v1, v0, v2, v1, v0])
        vals = np.concatenate([
            w_for_edge_v1_v2, w_for_edge_v1_v2,
            w_for_edge_v2_v0, w_for_edge_v2_v0,
            w_for_edge_v0_v1, w_for_edge_v0_v1,
        ])

        # Diagonal: L[i, i] -= sum of outgoing weights from i. bincount is the
        # vectorised weighted scatter-add - far faster than np.add.at (an
        # unbuffered element-by-element loop) - and, like add.at, sums repeated
        # row indices correctly. minlength=N keeps orphan vertices (no incident
        # triangle) in range.
        diag = (-np.bincount(rows, weights=vals, minlength=N)).astype(
            DTYPE, copy=False)

        row_chunks.append(rows)
        col_chunks.append(cols)
        val_chunks.append(vals)

        diag_idx = np.arange(N, dtype=np.int64)
        row_chunks.append(diag_idx)
        col_chunks.append(diag_idx)
        val_chunks.append(diag)

    # Pin orphan vertices to keep the matrix non-singular.
    if N > 0:
        used = np.zeros(N, dtype=bool)
        if tris.shape[0] > 0:
            used[tris.ravel()] = True
        orphans = np.where(~used)[0].astype(np.int64)
        if orphans.size > 0:
            row_chunks.append(orphans)
            col_chunks.append(orphans)
            val_chunks.append(np.ones(orphans.size, dtype=DTYPE))

    if row_chunks:
        rows_all = np.concatenate(row_chunks)
        cols_all = np.concatenate(col_chunks)
        vals_all = np.concatenate(val_chunks)
    else:
        rows_all = np.empty(0, dtype=np.int64)
        cols_all = np.empty(0, dtype=np.int64)
        vals_all = np.empty(0, dtype=DTYPE)

    return scipy.sparse.coo_matrix(
        (vals_all, (rows_all, cols_all)), shape=(N, N), dtype=DTYPE,
    )


@dataclass
class VertexIndexer:
    # Cumulative per-mesh vertex-count offsets, length ``len(meshes) + 1``:
    # mesh ``m`` owns the global vertex indices
    # ``[mesh_vertex_offsets[m], mesh_vertex_offsets[m + 1])``.
    #
    # This replaces the former per-vertex ``list[(mesh_idx, vertex_idx)]`` plus
    # a reverse ``dict`` - the two together built ~2N Python objects (≈400 MB
    # at 2M vertices) in an O(N) interpreter loop that showed up as the
    # multi-second "Vertex indexing" stage. The reverse dict was never read
    # anywhere. The forward map is only needed as (a) a total vertex count and
    # (b) a handful of single-index lookups outside any hot loop, both of which
    # the offsets array serves in O(1) / O(log meshes).
    mesh_vertex_offsets: np.ndarray = field(
        default_factory=lambda: np.zeros(1, dtype=np.int64)
    )

    @property
    def n_vertices(self) -> int:
        return int(self.mesh_vertex_offsets[-1])

    @classmethod
    def create(cls, meshes: list[mesh.Mesh]) -> "VertexIndexer":
        # Only the vertex COUNT per mesh is needed - never the stub objects -
        # so this stays O(meshes), not O(vertices).
        counts = np.fromiter(
            (len(msh.vertices) for msh in meshes),
            dtype=np.int64, count=len(meshes),
        )
        offsets = np.zeros(len(meshes) + 1, dtype=np.int64)
        np.cumsum(counts, out=offsets[1:])
        return cls(mesh_vertex_offsets=offsets)

    def to_mesh_vertex(self, global_index: int) -> tuple[int, int]:
        """Map a global vertex index back to ``(mesh_index, vertex_index)``."""
        mesh_i = int(np.searchsorted(
            self.mesh_vertex_offsets, global_index, side="right",
        ) - 1)
        return mesh_i, int(global_index - self.mesh_vertex_offsets[mesh_i])


def find_connected_layer_geom_indices(connectivity_graph: ConnectivityGraph
                                      ) -> set[tuple[int, int]]:
    connected_nodes = connectivity_graph.compute_connected_nodes()

    layer_mesh_pairs = set()
    for node in connected_nodes:
        layer_i = node.layer_i
        geom_i = node.geom_i
        layer_mesh_pairs.add((layer_i, geom_i))

    return layer_mesh_pairs


def _estimate_mesh_work(polys: list[shapely.geometry.Polygon]) -> int:
    """Rough meshing-work estimate for a batch: total boundary coordinate
    count across every exterior and interior ring.

    Triangle's cost scales with the constrained segments it is given and
    the triangles they imply, so coordinate count tracks work far better
    than the piece count does. Used only to decide serial-vs-parallel, so
    an approximation is fine; ``shapely.get_num_coordinates`` is one
    vectorised call over the whole batch.
    """
    if not polys:
        return 0
    try:
        return int(np.sum(shapely.get_num_coordinates(np.asarray(polys, dtype=object))))
    except Exception:  # pragma: no cover - defensive; fall back to a count proxy
        return len(polys) * 64


def _parallel_mesh_min_coords(shared_pool) -> int:
    # Windows spawn + imports cost more than meshing a modest batch. Keep
    # the lower threshold for a pool already in memory and for users who
    # explicitly set the threshold.
    if (sys.platform == "win32" and "PDNSOLVER_MESH_PARALLEL_MIN_COORDS" not in os.environ
            and (shared_pool is None or (shared_pool.pool is None
                                         and not _idle_pool_matches(_MESH_MAX_WORKERS)))):
        return 16_000
    return _MESH_PARALLEL_MIN_COORDS


def _mesh_polygons_in_parallel(
    polys: list[shapely.geometry.Polygon],
    seed_xys: list[np.ndarray | None],
    switches: list[str],
    log_label: str,
    adaptive: tuple | None = None,
    shared_pool: "_SharedMeshPool | None" = None,
    piece_contexts: list[dict] | None = None,
    adaptive_pieces: "set[int] | None" = None,
    thin: tuple | None = None,
    thin_relaxed: "dict[int, float] | None" = None,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Mesh a batch of polygons concurrently via a ProcessPoolExecutor.

    Inputs and outputs are kept in the cheapest cross-process form: WKB
    bytes in, raw ``(vertices, triangles)`` numpy arrays out - pickling
    the full :class:`mesh.Mesh` (which holds tens of thousands of tiny
    Vertex / Face Python stubs) would dominate runtime and erase the
    parallelism win.

    The pool is skipped and Triangle runs in-process when the batch is
    too small to pay for it - fewer than ``_MESH_PARALLEL_THRESHOLD``
    pieces, or less than ``_MESH_PARALLEL_MIN_COORDS`` boundary
    coordinates in total. The second gate matters because a piece *count*
    is a poor proxy for meshing work: a handful of micro-slivers would
    otherwise spawn a full worker pool for microseconds of Triangle time.

    ``switches`` is one Triangle switches string *per polygon* - callers
    that don't need per-polygon variation should broadcast a single
    string ``[s] * len(polys)``. Per-polygon switches let the
    connected-mesh path apply :meth:`Mesher.polygon_adaptive_max_size`
    so narrow nets get finer meshes than wide pours.

    ``adaptive`` (when not None) switches every polygon to the
    variable-density two-pass mesher (:func:`mesh._triangulate_adaptive`);
    ``switches`` is then unused. With ``adaptive_pieces`` only those piece
    indices take it and every other piece is meshed uniformly from its
    ``switches``.

    ``thin`` (:meth:`mesh.Mesher.Config.thin_copper`) adds the thin-copper
    pass to every polygon. A piece whose thin copper had to be meshed
    coarser than asked, to keep within the triangle budget, is entered in
    ``thin_relaxed`` (piece index -> the factor its triangles were enlarged
    by) when the caller passes one.

    Returns the per-polygon ``(out_vertices, out_triangles)`` in input
    order. Raises :class:`mesh.MeshingException` (the first one observed)
    if any worker fails.
    """
    n = len(polys)
    assert n == len(seed_xys), "polys / seed_xys length mismatch"
    assert n == len(switches), "polys / switches length mismatch"
    if piece_contexts is not None:
        assert len(piece_contexts) == n, "polys / piece_contexts length mismatch"
    if n == 0:
        return []

    def _worker_crash_exception(idx: int) -> mesh.MeshingException:
        return mesh.MeshingException(
            f"Mesh worker process terminated while triangulating copper "
            f"(piece {idx + 1}/{n})",
            triangle_cause=(
                "Triangle aborted in a parallel worker - usually a "
                "degenerate or self-intersecting copper boundary "
                "(self-touching edges, near-duplicate vertices, or a "
                "micro-sliver)."
            ),
        )

    def _enrich_failure(idx: int, exc: mesh.MeshingException) -> mesh.MeshingException:
        poly = polys[idx]
        ctx = (piece_contexts[idx] if piece_contexts is not None else {})
        enriched = exc.with_context(
            poly,
            layer_index=ctx.get("layer_index"),
            geom_index=ctx.get("geom_index"),
            layer_name=ctx.get("layer_name"),
            piece_index=idx,
        )
        log.error(enriched.format_user_message())
        return enriched

    def _graded(idx: int) -> bool:
        return adaptive is not None and (
            adaptive_pieces is None or idx in adaptive_pieces)

    def _mesh_one(idx: int) -> tuple[np.ndarray, np.ndarray]:
        poly, sxy, sw = polys[idx], seed_xys[idx], switches[idx]
        try:
            vertices, triangles, relaxed = mesh.triangulate_piece(
                poly, sxy, sw, adaptive if _graded(idx) else None, thin)
        except mesh.MeshingException as exc:
            raise _enrich_failure(idx, exc) from exc
        if relaxed > 1.0 and thin_relaxed is not None:
            thin_relaxed[idx] = relaxed
        return vertices, triangles

    def _keep(idx: int, result: tuple) -> None:
        """Store a worker's result. A third entry is the thin-copper note
        (see :func:`mesh.triangulate_worker`)."""
        if len(result) > 2:
            if thin_relaxed is not None:
                thin_relaxed[idx] = float(result[2])
            result = result[:2]
        results[idx] = result

    # Fall back to serial when the pool wouldn't pay for itself: too few
    # pieces, or too little actual boundary work across them.
    _work = _estimate_mesh_work(polys)
    if _mesh_cancel_event.is_set() and shared_pool is not None:
        raise SolveCancelled("meshing cancelled")
    if n < _MESH_PARALLEL_THRESHOLD or _work < _parallel_mesh_min_coords(shared_pool):
        if n >= _MESH_PARALLEL_THRESHOLD:
            log.debug(
                "%s: %d pieces but only ~%d boundary coords - meshing serially",
                log_label, n, _work,
            )
        results: list[tuple[np.ndarray, np.ndarray]] = []
        for i in range(n):
            if shared_pool is not None and _mesh_cancel_event.is_set():
                raise SolveCancelled("meshing cancelled")
            results.append(_mesh_one(i))
            done = i + 1
            if done == 1 or done == n or (done % 8 == 0):
                log.info(f"{log_label}: {done}/{n} pieces meshed (serial)")
        return results

    workers = min(n, _MESH_MAX_WORKERS)
    log.info(f"{log_label}: meshing {n} pieces across {workers} worker(s)")
    payloads = shapely.to_wkb(polys).tolist()
    # Start the costly pieces first. Results are restored to their input
    # positions regardless of completion order.
    order = sorted(range(n), reverse=True, key=lambda i: (
        len(payloads[i]) + (seed_xys[i].nbytes if seed_xys[i] is not None else 0)))
    results = [None] * n

    def _pinpoint_worker_crash(
        unfinished: list[int],
    ) -> mesh.MeshingException:
        """Find the piece that actually aborted a worker.

        A hard Triangle abort kills its worker process, which marks the whole
        pool broken; ``BrokenProcessPool`` then surfaces on *every* still-
        pending future, so the one that raised it is an arbitrary in-flight
        piece, not the culprit. Re-mesh each unfinished piece in its own
        single-worker subprocess (one at a time) so a repeat abort takes down
        only the probe, never this process, and we can name the real offender.
        """
        log.info(
            "%s: mesh worker crashed - isolating the failing copper piece "
            "across %d unfinished piece(s)…",
            log_label, len(unfinished),
        )
        # Reuse ONE probe pool across all unfinished pieces (in submission
        # order, so the pieces most likely to have been running are checked
        # first). A clean re-mesh leaves the worker healthy, so the pool is
        # reused; the offending piece hard-aborts its worker (BrokenProcessPool)
        # and we return immediately - no piece after the culprit needs a pool,
        # so a single spawn suffices instead of one per piece.
        probe = ProcessPoolExecutor(max_workers=1)
        try:
            for i in unfinished:
                if _mesh_cancel_event.is_set():
                    raise SolveCancelled("meshing cancelled")
                try:
                    fut = probe.submit(
                        mesh.triangulate_worker, payloads[i], seed_xys[i],
                        switches[i], adaptive if _graded(i) else None, thin,
                    )
                    fut.result()
                except mesh.MeshingException as exc:
                    return _enrich_failure(i, exc)
                except (BrokenProcessPool, BrokenExecutor):
                    # This piece killed its worker: it's the offender.
                    return _enrich_failure(i, _worker_crash_exception(i))
        finally:
            probe.shutdown(cancel_futures=True, wait=True)
        # Every unfinished piece re-meshed cleanly: the original abort was
        # transient (OOM, external kill), not a specific bad polygon. Blame
        # the first unfinished piece as a best-effort marker.
        blame = unfinished[0] if unfinished else 0
        return _enrich_failure(blame, _worker_crash_exception(blame))
    # spawn-mode pool on Windows; workers re-import pdnsolver.mesh and pick up
    # the top-level triangulate_worker by name. When a shared pool is supplied
    # (solve's connected + disconnected passes reuse one), don't create or shut
    # it down here - the owner does - so the workers spawn at most once per
    # solve. Otherwise create/register/tear-down our own (the standalone path).
    global _active_mesh_pool
    if shared_pool is not None:
        pool = shared_pool.get(_MESH_MAX_WORKERS)
        own_pool = False
    else:
        pool = ProcessPoolExecutor(max_workers=workers)
        with _active_mesh_pool_lock:
            _active_mesh_pool = pool
        own_pool = True
    try:
        try:
            # Many layers have thousands of tiny via islands. Keep the
            # largest tasks independent, then spread the rest round-robin
            # across short batches to cut dispatch and pipe overhead.
            split = min(n, 2 * workers)
            groups = min(n - split, max(8 * workers, (n - split + 15) // 16))
            batches = [[i] for i in order[:split]]
            batches.extend(order[split + i::groups] for i in range(groups))
            future_to_batch = {
                pool.submit(mesh.triangulate_batch, [
                    (i, payloads[i], seed_xys[i], switches[i], _graded(i))
                    for i in batch
                ], adaptive, *(() if thin is None else (thin,))): batch
                for batch in batches
            }
        except RuntimeError as exc:
            # "cannot schedule new futures after shutdown" - the GUI cancelled
            # (and shut down) the pool between passes. Surface it as a clean
            # cancellation rather than an opaque RuntimeError.
            if _mesh_cancel_event.is_set():
                raise SolveCancelled("meshing cancelled") from exc
            raise
        done = 0
        next_log = 1
        # shutdown(cancel_futures=True) can leave queued futures in the
        # CANCELLED state without waking as_completed on Python 3.12.
        # Completion callbacks cover that state as well as normal results.
        completed = SimpleQueue()
        for future in future_to_batch:
            future.add_done_callback(completed.put)
        while future_to_batch:
            if _mesh_cancel_event.is_set():
                raise SolveCancelled("meshing cancelled")
            try:
                fut = completed.get(timeout=0.1)
            except Empty:
                continue
            batch = future_to_batch.pop(fut)
            try:
                for idx, result in zip(batch, fut.result(), strict=True):
                    _keep(idx, result)
            except CancelledError as exc:
                # A cancel_futures=True shutdown (the GUI cancel path) cancels
                # the still-pending futures; their result() raises here. Report
                # a clean cancellation instead of letting it escape solve().
                raise SolveCancelled("meshing cancelled") from exc
            except mesh.MeshingException as exc:
                idx = exc.piece_index if exc.piece_index is not None else batch[0]
                raise _enrich_failure(idx, exc) from exc
            except (BrokenProcessPool, BrokenExecutor) as exc:
                # A user cancel that tore the pool down can also surface here -
                # that's a cancellation, not a bad polygon, so report it cleanly
                # instead of wasting time pinpointing a non-existent "culprit".
                if _mesh_cancel_event.is_set():
                    raise SolveCancelled("meshing cancelled") from exc
                # Triangle can abort a worker process on a bad PSLG - that
                # surfaces here instead of a catchable MeshingException, and
                # poisons every still-pending future, so `idx` is not the
                # culprit. Close the (now unusable) pool and re-probe the
                # unfinished pieces in isolation to name the real offender.
                if shared_pool is not None:
                    shared_pool.release(success=False)
                unfinished = [i for i in order if results[i] is None]
                raise _pinpoint_worker_crash(unfinished) from exc
            done += len(batch)
            # Per-piece progress every doubling (1, 2, 4, 8, …) plus the
            # last one - gives a useful pulse without spamming for large
            # batches.
            if done >= next_log or done == n:
                log.info(f"{log_label}: {done}/{n} pieces meshed")
                while next_log <= done:
                    next_log *= 2
    finally:
        if own_pool:
            with _active_mesh_pool_lock:
                _active_mesh_pool = None
            # cancel_futures=False on the success path: by here all futures
            # are already done. On the exception/abort path, futures may be
            # in flight; cancel_futures=True drains the input queue.
            pool.shutdown(cancel_futures=True, wait=True)
    return results  # type: ignore[return-value]


def _variable_density_pieces(polys: list, seed_xys: list, adaptive: tuple,
                             min_saving: int) -> set[int]:
    """Indices of the pieces worth the two-pass variable-density mesher:
    those predicted to save at least ``min_saving`` triangles.

    A piece too small to hold that many triangles at the configured size is
    ruled out from its area alone, so only the few large pours are sampled
    (:func:`mesh.variable_density_saving`)."""
    _angle, maximum_size, factor, _lo, _hi = adaptive
    if not polys or not (factor > 1.0):
        return set()
    size = maximum_size if maximum_size > 0 else 0.6
    # Coarsening every triangle by the full factor saves this share of the
    # uniform count, so a piece needs at least this area to reach the bar.
    floor = (min_saving / (1.0 - 1.0 / (factor * factor))
             * (math.sqrt(3.0) / 4.0) * size * size)
    areas = shapely.area(np.asarray(polys, dtype=object))
    chosen: set[int] = set()
    for i in np.flatnonzero(areas >= floor).tolist():
        if mesh.variable_density_saving(polys[i], seed_xys[i], adaptive) >= min_saving:
            chosen.add(i)
    return chosen


def generate_meshes_for_problem(prob: problem.Problem,
                                mesher: mesh.Mesher,
                                connected_layer_mesh_pairs: set[tuple[int, int]],
                                strtrees: list[shapely.strtree.STRtree],
                                shared_pool: "_SharedMeshPool | None" = None,
                                thin_notes: "list[float] | None" = None,
                                ) -> tuple[list[mesh.Mesh], list[int]]:
    # Phase 1: assign seed points to geometries (per-layer, in-process).
    # Phase 2: collect every (layer, geom) to be meshed and the polygons /
    # seed arrays in deterministic order, then hand the whole batch to
    # the parallel mesher. Phase 3: rebuild Mesh stubs from the returned
    # arrays in the same order so mesh_index_to_layer_index is stable.

    # Variable-density (adaptive) meshing: when enabled, the connected
    # meshes use the two-pass graded mesher - fine near pins/vias/copper
    # edges, coarse in plane interiors. ``_adaptive`` is the picklable
    # parameter tuple handed to each Triangle worker; None = uniform.
    _cfg = mesher.config
    _adaptive = (
        (_cfg.minimum_angle, _cfg.maximum_size,
         _cfg.variable_size_maximum_factor,
         _cfg.variable_density_min_distance,
         _cfg.variable_density_max_distance)
        if _cfg.is_variable_density else None
    )

    # Overlap Windows process startup with the main thread's seed work.
    # At this point the connected set tells us if the pool will be needed.
    if (shared_pool is not None and sys.platform == "win32"
            and shared_pool.pool is None and not _idle_pool_matches(_MESH_MAX_WORKERS)
            and len(connected_layer_mesh_pairs) >= _MESH_PARALLEL_THRESHOLD):
        work = _estimate_mesh_work([
            prob.layers[i].geoms[j] for i, j in connected_layer_mesh_pairs])
        if work >= _parallel_mesh_min_coords(shared_pool):
            pool = shared_pool.get(_MESH_MAX_WORKERS)
            try:
                for _ in range(min(_MESH_MAX_WORKERS, len(connected_layer_mesh_pairs))):
                    pool.submit(mesh.warm_mesh_worker)
            except RuntimeError as exc:
                if _mesh_cancel_event.is_set():
                    raise SolveCancelled("meshing cancelled") from exc
                raise

    # Pre-build a layer-id → seed-points map in ONE pass over all networks.
    # An earlier version collected seed points per (network, layer) inside the
    # per-layer loop, which made the total cost O(networks × layers). On a board
    # with 10k networks × 21 layers that loop alone took ~60 s. Now we walk the
    # network list exactly once.
    # Each entry is (seed_point, add_steiner_ring). A point Connection gets
    # an 8-point Steiner ring to refine the log singularity at its single
    # injection vertex; an equipotential-patch Connection (one carrying a
    # pad region) instead seeds the pad outline directly - the patch has no
    # point singularity, so no ring is needed.
    seed_points_by_layer_id: dict[int, list[tuple[shapely.geometry.Point, bool]]] = (
        collections.defaultdict(list)
    )
    # Equipotential patches per layer to grade the mesh around:
    # (x, y) → (is_barrel, region).
    graded_sites_by_layer_id: dict[
        int, dict[tuple[float, float], tuple[bool, shapely.geometry.Polygon]]
    ] = collections.defaultdict(dict)
    active_layers = {id(prob.layers[i]) for i, _ in connected_layer_mesh_pairs}
    conns = [c for net in prob.networks for c in net.connections
             if id(c.layer) in active_layers]
    coords = shapely.get_coordinates([c.point for c in conns])
    for conn, (x, y) in zip(conns, coords.tolist(), strict=True):
        lid = id(conn.layer)
        if conn.region is None:
            seed_points_by_layer_id[lid].append((conn.point, True))
            continue
        # Drill outlines go with their grading rings. Terminal pads seed
        # directly. Keep Python's round (numpy can differ at ties).
        if not conn.barrel:
            for sp in _pad_seed_points(conn.region, conn.point):
                seed_points_by_layer_id[lid].append((sp, False))
        key = (round(x, 6), round(y, 6))
        graded = graded_sites_by_layer_id[lid]
        if key not in graded or conn.barrel:
            graded[key] = (conn.barrel, conn.region)
    polys_to_mesh: list[shapely.geometry.Polygon] = []
    seed_xys_to_mesh: list[np.ndarray | None] = []
    layer_indices: list[int] = []
    piece_contexts: list[dict] = []

    for layer_i, layer in enumerate(prob.layers):
        if id(layer) not in active_layers:
            continue
        seed_points_in_layer = seed_points_by_layer_id.get(id(layer), [])

        geom_to_seed_points = collections.defaultdict(list)

        # _points_within_geoms returns hits in input point order, including
        # coincident pads. For each piece append a point's ring immediately
        # after its centre, only if that centre itself is inside the piece.
        if seed_points_in_layer:
            points = np.asarray([p for p, _ in seed_points_in_layer], dtype=object)
            point_idx, geom_idx = _points_within_geoms(strtrees[layer_i], points)
            for j, geom_i in zip(point_idx.tolist(), geom_idx.tolist()):
                if (layer_i, geom_i) not in connected_layer_mesh_pairs:
                    continue
                seed_point, add_ring = seed_points_in_layer[j]
                seeds = geom_to_seed_points[geom_i]
                seeds.append(seed_point)
                if add_ring:
                    ring = np.asarray(_injection_steiner_ring(seed_point), dtype=object)
                    inside = shapely.contains(layer.geoms[geom_i], ring)
                    seeds.extend(ring[inside].tolist())

        geom_to_grading_xy = _add_grading_seeds(
            graded_sites_by_layer_id.get(id(layer)), strtrees[layer_i],
            layer_i, connected_layer_mesh_pairs, _cfg.maximum_size,
        )

        for geom_i, geom in enumerate(layer.geoms):
            if (layer_i, geom_i) not in connected_layer_mesh_pairs:
                # This layer is not connected to any lumped elements, skip it
                continue
            # This layer is connected to at least one lumped element, so we need to mesh it

            # Beware! We are only including seed points that are _on the interior_
            # of the geometry. This is because otherwise the mesher
            # may attempt to fill in holes due to a seed point being on the boundary.
            # The rest of the stack _must_ ensure that any points that it needs
            # to use as Connection points that lie on the boundary should already
            # be included in the geometry.
            # TODO: The proper way to solve this is for the mesher to include
            # boundary points in the rings if it detects the case above,
            # but this is not yet implemented.
            # TODO: Add a warning here if we detect the case above
            seed_points_in_geom = geom_to_seed_points.get(geom_i)
            grading_xy = geom_to_grading_xy.get(geom_i)

            if seed_points_in_geom or grading_xy is not None:
                # Per-connection seeds first, then the grading rings.
                seed_xy: np.ndarray | None = shapely.get_coordinates(seed_points_in_geom or [])
                if grading_xy is not None:
                    seed_xy = np.concatenate((seed_xy, grading_xy))
                # Drop exact-duplicate seeds (two Connections at identical
                # coordinates - stacked pins, a via shared by two directives,
                # or a pad seeded from two networks - each contribute a seed
                # plus an identical Steiner ring). Triangle lists near-duplicate
                # vertices as a known failure mode. Order-preserving (keep the
                # first occurrence in the original order) so the seed sequence
                # fed to Triangle - and therefore the mesh - is unchanged when
                # there are no duplicates.
                _, first_idx = np.unique(seed_xy, axis=0, return_index=True)
                seed_xy = seed_xy[np.sort(first_idx)]
            else:
                seed_xy = None

            polys_to_mesh.append(layer.geoms[geom_i])
            seed_xys_to_mesh.append(seed_xy)
            layer_indices.append(layer_i)
            piece_contexts.append({
                "layer_index": layer_i,
                "geom_index": geom_i,
                "layer_name": layer.name,
            })

    if not polys_to_mesh:
        return [], []

    # Per-polygon switches with width-aware max_size. Narrow nets get a
    # finer cap than the global config; wide pours keep the global value.
    # Without this, thin traces (where width < a couple of triangle edges)
    # systematically under-estimate end-to-end resistance because the
    # cotangent Laplacian needs several vertices across the conductor to
    # converge to the continuum solution.
    sizes = [mesher.config.polygon_size(poly) for poly in polys_to_mesh]
    switches = [mesher._build_triangle_switches(max_size_override=size)
                for size in sizes]
    _check_mesh_size(polys_to_mesh, sizes, _adaptive is not None)
    adaptive_pieces = None
    if _adaptive is not None and _cfg.variable_density_min_saving > 0:
        _t_pick = time.monotonic()
        adaptive_pieces = _variable_density_pieces(
            polys_to_mesh, seed_xys_to_mesh, _adaptive,
            _cfg.variable_density_min_saving)
        log.info("Variable density on %d of %d copper piece(s), chosen in %.2fs",
                 len(adaptive_pieces), len(polys_to_mesh),
                 time.monotonic() - _t_pick)
    thin_relaxed: dict[int, float] = {}
    arrays = _mesh_polygons_in_parallel(
        polys_to_mesh, seed_xys_to_mesh, switches,
        log_label="connected meshes", adaptive=_adaptive,
        shared_pool=shared_pool,
        piece_contexts=piece_contexts,
        adaptive_pieces=adaptive_pieces,
        thin=_cfg.thin_copper(), thin_relaxed=thin_relaxed,
    )
    if thin_relaxed:
        # The copper is still meshed evenly, only fewer triangles wide than
        # the rule asks, so it reads somewhat low in resistance. Say so here
        # and hand the figure up for the report.
        across = _cfg.width_refinement_factor / max(thin_relaxed.values())
        names = sorted({piece_contexts[i]["layer_name"] for i in thin_relaxed})
        log.warning(
            "Narrow copper on %s is meshed about %.1f triangles wide, not "
            "%g, to keep each copper piece within %d added triangles. "
            "Voltage drop through it can read a few percent low.",
            ", ".join(names), across, _cfg.width_refinement_factor,
            _cfg.thin_copper_max_triangles)
        if thin_notes is not None:
            thin_notes.append(across)

    meshes: list[mesh.Mesh] = []
    mesh_index_to_layer_index: list[int] = list(layer_indices)
    for out_vertices, out_triangles in arrays:
        meshes.append(mesh.Mesh.from_triangle_arrays(out_vertices, out_triangles))

    return meshes, mesh_index_to_layer_index


# Triangles in the finest even mesh a solve is started on. Hundreds of bytes
# each: no computer that runs FYPA holds this many.
_MAX_MESH_TRIANGLES = 100_000_000


def _check_mesh_size(polys, sizes, adaptive: bool) -> None:
    """Stop before Triangle uses all the memory, with the piece to blame.
    ``adaptive`` meshes are coarser away from the edges, so the same estimate
    stands for fewer triangles."""
    limit = _MAX_MESH_TRIANGLES * (4 if adaptive else 1)
    counts = [poly.area / (math.sqrt(3.0) / 4.0 * size ** 2) if size > 0 else 0.0
              for poly, size in zip(polys, sizes)]
    total = sum(counts)
    if total <= limit:
        return
    worst = int(np.argmax(counts))
    raise mesh.MeshingException(
        f"This design needs a mesh of about {total / 1e6:,.0f} million "
        f"triangles, more than FYPA can solve. Choose a coarser mesh in "
        "Settings.").with_context(polys[worst], piece_index=worst)


def generate_disconnected_meshes(prob: problem.Problem,
                                 connected_layer_mesh_pairs: set[tuple[int, int]],
                                 shared_pool: "_SharedMeshPool | None" = None,
                                 ) -> list[list[mesh.Mesh]]:
    """
    Generate simple triangulations for disconnected copper regions.

    Args:
        prob: The Problem containing layers and geometry
        connected_layer_mesh_pairs: Set of (layer_i, geom_i) pairs that are electrically connected

    Returns:
        List of disconnected meshes per layer: disconnected_meshes_by_layer[layer_i] = [mesh1, mesh2, ...]
    """
    # Use relaxed mesher for fast triangulation without quality constraints
    relaxed_mesher = mesh.Mesher(mesh.Mesher.Config.RELAXED)
    disconnected_meshes_by_layer: list[list[mesh.Mesh]] = [[] for _ in prob.layers]

    polys_to_mesh: list[shapely.geometry.Polygon] = []
    seed_xys_to_mesh: list[np.ndarray | None] = []
    layer_indices: list[int] = []

    for layer_i, layer in enumerate(prob.layers):
        for geom_i, geom in enumerate(layer.geoms):
            if (layer_i, geom_i) in connected_layer_mesh_pairs:
                continue
            # This layer is not connected to any lumped elements
            # Triangulate it for display as disconnected copper
            polys_to_mesh.append(layer.geoms[geom_i])
            seed_xys_to_mesh.append(None)
            layer_indices.append(layer_i)

    if not polys_to_mesh:
        return disconnected_meshes_by_layer

    # Disconnected pieces are display-only (no FEM run on them), so skip
    # the per-polygon width-aware sizing - one relaxed switches string
    # for everything keeps these triangulations cheap.
    switches = [relaxed_mesher._build_triangle_switches()] * len(polys_to_mesh)
    arrays = _mesh_polygons_in_parallel(
        polys_to_mesh, seed_xys_to_mesh, switches,
        log_label="disconnected meshes",
        shared_pool=shared_pool,
    )

    for layer_i, (out_vertices, out_triangles) in zip(layer_indices, arrays):
        disconnected_meshes_by_layer[layer_i].append(
            mesh.Mesh.from_triangle_arrays(out_vertices, out_triangles)
        )

    return disconnected_meshes_by_layer


_ATTACHMENT_CACHE_BYTES = 48 << 20


@dataclass
class _Attachments:
    """Geometry-only results in the original connection order.

    The owning mesh fingerprint fixes layer geometry, network boundaries,
    live network indices and all ordered seeds, including pad priority.
    Keep node identities and electrical properties out of this cache.
    """
    key: tuple
    vertices: tuple[int, ...]
    groups: tuple[np.ndarray, ...]
    size: int
    remap: tuple[np.ndarray, int] | None = None
    # Per connection: a hollow via's (vertices, weights), else None.
    rings: tuple = ()


@dataclass
class NodeIndexer:
    node_to_global_index: dict[problem.NodeID, int] = field(default_factory=dict)
    extra_source_to_global_index: dict[problem.BaseLumped, int] = field(default_factory=dict)
    internal_node_count: int = 0
    # One entry per equipotential-patch pad: a numpy array of the global
    # vertex indices under that pad, representative first. solve() collapses
    # each group into a single variable so the pad behaves as an ideal
    # conductor. Empty when no Connection carries a pad region.
    vertex_groups: list[np.ndarray] = field(default_factory=list)
    # Hollow vias: node -> (global vertices round the drill circle, weights
    # summing to 1; see _ring_feeds). The node stands for their weighted mean potential and
    # its current divides among them by weight. Its entry in
    # ``node_to_global_index`` is the vertex at the via's centre, which
    # carries no current and so sits at that mean.
    rings: dict[problem.NodeID, tuple[np.ndarray, np.ndarray]] = field(
        default_factory=dict)
    _attachments: _Attachments | None = field(default=None, repr=False)

    def _contraction(self, n: int) -> tuple[np.ndarray, int] | None:
        # All groups are mesh vertices. Recompute if the current topology
        # changed the total number of internal nodes or constraints.
        plan = self._attachments
        cached = plan.remap if plan is not None else None
        if cached is not None and len(cached[0]) == n:
            return cached
        result = _build_contraction(n, self.vertex_groups)
        if plan is not None and result is not None:
            inverse, m = result
            if (plan.size + inverse.nbytes <= _ATTACHMENT_CACHE_BYTES
                    and _available_memory() >= 2 << 30):
                try:
                    frozen = np.frombuffer(inverse.tobytes(), dtype=inverse.dtype)
                except MemoryError:
                    return result
                result = frozen, m
                plan.remap = result
        return result

    @classmethod
    def _construct_kdtrees(cls,
                           prob: problem.Problem,
                           meshes: list[mesh.Mesh],
                           mesh_index_to_layer_index: list[int],
                           vindex: VertexIndexer
                           ) -> tuple[dict[int, scipy.spatial.KDTree],
                                      dict[int, np.ndarray]]:
        """
        Construct a KDTree per layer indexing every non-orphan mesh
        vertex in that layer.

        Orphan vertices - points Triangle preserved from the input that
        don't appear in any triangle (typically seed points that fell a
        hair outside the polygon due to FP) - are excluded.
        ``laplace_operator`` pins them to v=0 so the system stays
        non-singular, and a Connection that snapped onto one would dump
        its CurrentSource / coupling-Resistor stamps onto a hard-grounded
        node (e.g. J8 5A SINK landing on an orphan at exactly its pin
        (x, y) used to drag the bottom-layer +3V3 pad island to
        ~5/σ ≈ 2.4 mV). Membership uses the flat ``_in_triangle_mask``;
        legacy meshes without that mask fall back to the half-edge
        ``vertex.out is None`` test.

        Returns ``(layer_to_kdtree, layer_to_globals)`` where
        ``layer_to_globals[layer_i]`` is a 1-D int64 array such that
        ``layer_to_globals[layer_i][k]`` is the global vertex index of
        the k-th point fed into ``layer_to_kdtree[layer_i]``. Replaces
        the previous list-of-(global_idx, Point) tuples - that allocated
        ~2N Python objects per layer just to be discarded after the
        single ``kdtree.query`` call per connection.
        """
        layer_to_kdtree: dict[int, scipy.spatial.KDTree] = {}
        layer_to_globals: dict[int, np.ndarray] = {}

        # Bucket mesh indices by their owning layer once so we don't scan
        # every mesh for every layer (previously O(layers × meshes)).
        meshes_by_layer: dict[int, list[int]] = {}
        for mesh_i, layer_i in enumerate(mesh_index_to_layer_index):
            meshes_by_layer.setdefault(layer_i, []).append(mesh_i)

        # Per-mesh global-vertex offset - matches the order
        # VertexIndexer.create assigns indices (cumulative vertex count
        # of all earlier meshes).
        offsets = np.fromiter(
            (len(m.vertices) for m in meshes),
            dtype=np.int64, count=len(meshes),
        )
        offsets = np.concatenate(([0], np.cumsum(offsets[:-1]))) if offsets.size else \
                  np.empty(0, dtype=np.int64)

        for layer_i, mesh_indices in meshes_by_layer.items():
            xys_chunks: list[np.ndarray] = []
            globals_chunks: list[np.ndarray] = []
            for mesh_i in mesh_indices:
                msh = meshes[mesh_i]
                base = int(offsets[mesh_i])
                mask = getattr(msh, "_in_triangle_mask", None)
                if mask is None:
                    # Legacy mesh without source arrays / mask - walk the
                    # half-edge graph as before.
                    kept_xys: list[tuple[float, float]] = []
                    kept_globals: list[int] = []
                    for vertex_i, vertex in enumerate(msh.vertices):
                        if vertex.out is None:
                            continue
                        kept_xys.append((vertex.p.x, vertex.p.y))
                        kept_globals.append(base + vertex_i)
                    if kept_xys:
                        xys_chunks.append(
                            np.asarray(kept_xys, dtype=np.float64),
                        )
                        globals_chunks.append(
                            np.asarray(kept_globals, dtype=np.int64),
                        )
                else:
                    # Fast path: slice the flat source arrays in numpy.
                    keep = np.flatnonzero(mask)
                    if keep.size == 0:
                        continue
                    xys_chunks.append(msh._source_xys[keep])
                    globals_chunks.append((base + keep).astype(np.int64))

            if not xys_chunks:
                continue
            xys_layer = np.concatenate(xys_chunks, axis=0)
            globals_layer = np.concatenate(globals_chunks)

            layer_to_globals[layer_i] = globals_layer
            layer_to_kdtree[layer_i] = scipy.spatial.KDTree(
                xys_layer, leafsize=32,
            )

        return layer_to_kdtree, layer_to_globals

    @classmethod
    def create(cls,
               prob: problem.Problem,
               meshes: list[mesh.Mesh],
               mesh_index_to_layer_index: list[int],
               vindex: VertexIndexer,
               filtered_networks: list[problem.Network],
               layer_to_index: dict[int, int] | None = None,
               off_copper_threshold_mm: float | None = None,
               prebuilt_kdtrees: "tuple[dict, dict] | None" = None,
               pad_members_cache: dict | None = None,
               assembly: "_MeshAssembly | None" = None,
               ) -> "NodeIndexer":

        # The KDTrees are a pure function of the meshes; on a value-only
        # re-solve the caller passes the cached pair so we skip rebuilding a
        # KDTree over every vertex on every layer.
        if prebuilt_kdtrees is not None:
            layer_to_kdtree, layer_to_globals = prebuilt_kdtrees
        else:
            layer_to_kdtree, layer_to_globals = cls._construct_kdtrees(
                prob,
                meshes,
                mesh_index_to_layer_index,
                vindex
            )

        if layer_to_index is None:
            layer_to_index = {id(layer): i for i, layer in enumerate(prob.layers)}

        # Contains both the Connection-related nodes and the
        # "virtual" nodes that only live inside a Network
        node_to_global_index = {}

        # First, we index the NodeIDs that are used in a Connection.
        #
        # A Connection carrying a pad ``region`` is an equipotential patch:
        # every mesh vertex under the pad outline is gathered into one group
        # (see ``vertex_groups``), and solve() collapses the group into a
        # single variable. The node maps to the group's representative
        # vertex. A Connection without a region (or a pad too small to catch
        # any mesh vertex) falls back to the single nearest vertex - the
        # original point-coupling behaviour.
        vertex_groups: list[np.ndarray] = []
        rings: dict[problem.NodeID, tuple[np.ndarray, np.ndarray]] = {}
        connections = [
            conn for network in filtered_networks for conn in network.connections
        ]

        def _assign(node, vertex_global_idx: int) -> None:
            # Guard against overwriting a node with a different vertex - should
            # never happen in practice.
            if (node in node_to_global_index
                    and node_to_global_index[node] != vertex_global_idx):
                raise ValueError(
                    "Duplicate connection vertices found, this should not happen.")
            node_to_global_index[node] = vertex_global_idx

        key = (_PAD_MEMBERSHIP_EPS_MM, off_copper_threshold_mm)
        reusable = assembly is not None and bool(connections)
        if assembly is not None:
            plan = assembly.attachments
            if plan is not None and plan.key == key and len(plan.vertices) == len(connections):
                if _available_memory() < 2 << 30:
                    assembly.attachments = None
                for conn, vertex in zip(connections, plan.vertices, strict=True):
                    _assign(conn.node_id, vertex)
                rings = {conn.node_id: ring for conn, ring
                         in zip(connections, plan.rings, strict=True)
                         if ring is not None}
                return cls._finish(vindex, filtered_networks, node_to_global_index,
                                   list(plan.groups), plan, rings)
            assembly.attachments = None

        # Global vertex indices already assigned to a pad group. Keeping
        # groups disjoint guarantees the contraction in solve() is a clean
        # partition (no vertex pulled into two pads).
        # Boolean occupancy mask over global vertex indices (see
        # _vertices_under_pad) - replaces a Python set so membership and
        # marking are both vectorised.
        claimed = np.zeros(vindex.n_vertices, dtype=bool)
        # Pad patches claim their vertices before via-barrel patches (stable
        # sort keeps every other order intact): a via inside a terminal pad
        # then finds its drill vertices already claimed, falls back to the
        # nearest vertex, and so joins the pad's group - one node, as the
        # copper really is - instead of carving a separate patch out of it.
        # Solid barrels come before hollow ones for the same reason.
        connections.sort(key=lambda c: c.barrel + (c.barrel and c.hollow))

        # Most connections are plain points that just attach to their nearest
        # mesh vertex (only pad-region directives become equipotential patches).
        # Doing one cKDTree.query per connection was tens of thousands of Python
        # calls; instead handle the (order-sensitive) equipotential-patch path
        # here and DEFER the point lookups, then batch them per layer below.
        # Same result as the per-connection loop: identical nearest vertices,
        # ``claimed`` mask, and ``vertex_groups``.
        deferred: list = []  # (conn, globals_arr, kdtree, xy)
        # Hollow vias: centre vertex -> the vertices inside its drill circle,
        # and every connection that lands on one.
        ring_inside: dict[int, np.ndarray] = {}
        ring_conns: list = []  # (conn, centre, globals_arr, kdtree, xy, sel)
        # Which vertices lie under each pad does not depend on the visiting
        # order, so find that for every pad up front, a layer at a time
        # (see _pad_members_batch); only the order-sensitive part - the
        # claimed-vertex filter - stays in the loop below.
        pad_members: dict[int, np.ndarray] = {}
        _pads_by_tree: dict[int, tuple] = {}
        for conn in connections:
            if conn.region is None or conn.layer is None:
                continue
            _layer_i = layer_to_index[id(conn.layer)]
            _tree = layer_to_kdtree.get(_layer_i)
            if _tree is None or _tree.data.size == 0:
                continue
            _pads_by_tree.setdefault(_layer_i, (_tree, []))[1].append(conn)
        for _layer_i, (_tree, _conns) in _pads_by_tree.items():
            for _conn, _sel in zip(_conns, _pad_members_for_layer(
                    _tree, _layer_i, [c.region for c in _conns], pad_members_cache)):
                pad_members[id(_conn)] = _sel
        coords = shapely.get_coordinates([c.point for c in connections])
        for conn, xy in zip(connections, coords.tolist(), strict=True):
            # A connection's layer may have no meshed copper at all - e.g. a
            # directive pin on a plane with no copper reachable from a driven
            # source. _construct_kdtrees only builds a tree for layers that
            # produced connected meshes, so layer_to_kdtree[layer_i] is absent
            # for those. Indexing it directly used to raise KeyError and abort
            # the whole solve; instead, skip with a warning (the node falls
            # through to the internal-node allocation below, unattached).
            layer_i = (layer_to_index.get(id(conn.layer))
                       if conn.layer is not None else None)
            kdtree = layer_to_kdtree.get(layer_i) if layer_i is not None else None
            if kdtree is None:
                reusable = False
                warnings.warn(
                    f"Connection node {conn.node_id} is on a layer with no "
                    f"meshed copper near ({conn.point.x:.4g}, "
                    f"{conn.point.y:.4g}); its terminal is left unattached. "
                    f"Check that this pin lands on copper reachable from a "
                    f"source.",
                    SolverWarning, stacklevel=2,
                )
                continue
            # layer_to_globals[layer_i] is a flat int64 array - direct numpy
            # indexing returns the global vertex index, no tuple unpack.
            globals_arr = layer_to_globals[layer_i]

            if conn.barrel and conn.hollow and conn.region is not None:
                sel = pad_members.get(id(conn))
                if sel is not None and sel.size:
                    xy_in = kdtree.data[sel]
                    d2 = (xy_in[:, 0] - xy[0]) ** 2 + (xy_in[:, 1] - xy[1]) ** 2
                    mid = int(np.argmin(d2))
                    centre = int(globals_arr[sel[mid]])
                    minx, _miny, maxx, _maxy = conn.region.bounds
                    radius = 0.5 * (maxx - minx)
                    if centre in ring_inside:       # the via's next hop
                        ring_conns.append((conn, centre, globals_arr, kdtree, xy, sel))
                        continue
                    # A via in a pad joins the pad, and one that a pad's edge
                    # cuts keeps the one-potential patch (both below): with a
                    # pad's potential inside the circle, the centre no longer
                    # reads the mean round it.
                    if (not claimed[globals_arr[sel]].any()
                            and d2[mid] < (0.5 * radius) ** 2):
                        within = _goes_round(xy_in, xy[0], xy[1], radius)
                        if within is not None and len(within) <= _MAX_RING_MEMBERS:
                            ring_inside[centre] = globals_arr[sel[within]].astype(np.int64)
                            ring_conns.append((conn, centre, globals_arr, kdtree, xy, sel))
                            continue
            if conn.region is not None:
                group = _vertices_under_pad(
                    kdtree, globals_arr, conn.region, conn.point, claimed,
                    sel_local=pad_members.get(id(conn)), point_xy=xy,
                )
                if group.size:
                    claimed[group] = True
                    if group.size >= 2:
                        vertex_groups.append(group)
                    _assign(conn.node_id, int(group[0]))
                    continue
            # Point fallback (region-less, or a pad that caught no vertices):
            # defer the nearest-vertex query for batching.
            deferred.append((conn, globals_arr, kdtree, xy))

        # Batch the deferred point lookups, one cKDTree.query per layer (grouped
        # by tree identity - one tree per layer). Results indexed by position in
        # ``deferred``.
        by_tree: dict[int, tuple] = {}
        for di, (conn, _ga, kdtree, _xy) in enumerate(deferred):
            entry = by_tree.get(id(kdtree))
            if entry is None:
                entry = by_tree[id(kdtree)] = (kdtree, [])
            entry[1].append(di)
        q_dist = [0.0] * len(deferred)
        q_idx = [0] * len(deferred)
        for kdtree, idxs in by_tree.values():
            pts = np.asarray([deferred[di][3] for di in idxs], dtype=np.float64)
            dists, vidxs = kdtree.query(pts, k=1)
            dists = np.atleast_1d(dists)
            vidxs = np.atleast_1d(vidxs)
            for j, di in enumerate(idxs):
                q_dist[di] = float(dists[j])
                q_idx[di] = int(vidxs[j])

        # A hollow via's centre reads the mean round its circle only while
        # nothing else feeds the copper inside. A point terminal in there, or
        # another via's circle across it, and the via keeps the one-potential
        # patch.
        if ring_conns:
            fed = np.zeros(vindex.n_vertices, dtype=np.int32)
            for di, entry in enumerate(deferred):
                fed[int(entry[1][q_idx[di]])] += 2
            for members in ring_inside.values():
                fed[members] += 1
            solid = {c for c, members in ring_inside.items() if (fed[members] > 1).any()}
            feeds = _ring_feeds(meshes, np.asarray(vindex.mesh_vertex_offsets),
                                {c: m for c, m in ring_inside.items() if c not in solid})
            fed[:] = 0
            for ring_at, _w in feeds.values():
                fed[ring_at] = 1
            for centre in [c for c in feeds if fed[ring_inside[c]].any()]:
                del feeds[centre]
            for conn, centre, globals_arr, kdtree, xy, sel in ring_conns:
                ring = feeds.get(centre)
                if ring is not None:
                    rings[conn.node_id] = ring
                elif not claimed[centre]:
                    group = _vertices_under_pad(
                        kdtree, globals_arr, conn.region, conn.point, claimed,
                        sel_local=sel, point_xy=xy)
                    claimed[group] = True
                    if group.size >= 2:
                        vertex_groups.append(group)
                _assign(conn.node_id, centre)

        # Assign the deferred point connections in their original order.
        for di, (conn, globals_arr, _kdtree, _xy) in enumerate(deferred):
            vertex_global_idx = int(globals_arr[q_idx[di]])
            # If the nearest copper vertex is far from where the terminal was
            # placed, the pin isn't really on this net's copper - its current
            # then gets injected at a distant vertex, silently skewing IR-drop.
            # Warn but still attach (preserving the long-standing behaviour);
            # the threshold is a few mesh cells, so normal pins never trip it.
            if (off_copper_threshold_mm is not None
                    and q_dist[di] > off_copper_threshold_mm):
                reusable = False
                warnings.warn(
                    f"Connection node {conn.node_id} at "
                    f"({conn.point.x:.4g}, {conn.point.y:.4g}) is "
                    f"{q_dist[di]:.3g} mm from the nearest copper vertex on its "
                    f"net (> {off_copper_threshold_mm:.3g} mm); its current "
                    f"is being injected at a distant vertex, so IR-drop "
                    f"near it may be wrong. Check the pin lands on copper.",
                    SolverWarning, stacklevel=2,
                )
            _assign(conn.node_id, vertex_global_idx)

        # Never suppress warnings on subsequent solves. Rebind every
        # current NodeID, including duplicate-assignment checks, on a hit.
        plan = None
        if reusable and assembly is not None:
            size = (512 + 48 * len(connections)
                    + sum(256 + g.nbytes for g in vertex_groups)
                    + sum(320 + 2 * i.nbytes for i, _w in rings.values()))
            if size <= _ATTACHMENT_CACHE_BYTES and _available_memory() >= 2 << 30:
                try:
                    vertices = tuple(node_to_global_index[c.node_id]
                                     for net in filtered_networks for c in net.connections)
                    groups = tuple(np.frombuffer(g.tobytes(), dtype=g.dtype)
                                   for g in vertex_groups)
                    plan = _Attachments(key, vertices, groups, size, rings=tuple(
                        rings.get(c.node_id)
                        for net in filtered_networks for c in net.connections))
                except MemoryError:
                    pass
                else:
                    assembly.attachments = plan
                    assembly.pad_members.clear()
        return cls._finish(vindex, filtered_networks, node_to_global_index, vertex_groups, plan,
                           rings)

    @classmethod
    def _finish(cls, vindex: VertexIndexer, filtered_networks: list[problem.Network],
                node_to_global_index: dict[problem.NodeID, int],
                vertex_groups: list[np.ndarray], plan: _Attachments | None,
                rings: dict) -> "NodeIndexer":
        # Next, we allocate new indices for all the yet-to-be-allocated nodes.
        # Dedupe across networks: a NodeID shared by two filtered networks would
        # otherwise be listed twice and get two indices, the first structurally
        # empty (an all-zero row/column → singular matrix). FYPA's loader makes
        # unique NodeIDs today, but nothing in problem.py forbids sharing.
        _seen: set = set()
        nodes = []
        for network in filtered_networks:
            for node in network.nodes:
                if node not in node_to_global_index and node not in _seen:
                    _seen.add(node)
                    nodes.append(node)
        internal_node_count = len(nodes)
        i_at = vindex.n_vertices
        for node in nodes:
            node_to_global_index[node] = i_at
            i_at += 1

        # And finally we need to allocate indices for the voltage sources
        # (those need an extra variable)
        extra_sources = [
            elem for network in filtered_networks for elem in network.elements
        ]
        extra_source_to_global_index = {}
        for elem in extra_sources:

            if elem.extra_variable_count > 1:
                # TODO: Store a (elem, index) pair in the global index or something
                raise NotImplementedError("Extra variable count > 1 not supported yet")

            for _ in range(elem.extra_variable_count):
                extra_source_to_global_index[elem] = i_at
                i_at += 1

        return cls(
            node_to_global_index=node_to_global_index,
            extra_source_to_global_index=extra_source_to_global_index,
            internal_node_count=internal_node_count,
            vertex_groups=vertex_groups,
            rings=rings,
            _attachments=plan,
        )


_ONE = np.ones(1)


def _ring_hop_stamps(hops: list) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """COO ``(rows, cols, vals)`` of the hollow vias' hops, each given as
    ``(vertices, u, conductance)``. ``u·v`` is the difference of the two
    ends' mean potentials, and the current ``g·(u·v)`` divides among the
    vertices the same way, so the hop's stamp is ``-g·u·uᵀ``: symmetric, and
    no extra unknown."""
    by_size: dict[int, list] = {}
    for hop in hops:
        by_size.setdefault(hop[0].size, []).append(hop)
    rows, cols, vals = [], [], []
    for n, group in by_size.items():
        at = np.stack([h[0] for h in group])
        u = np.stack([h[1] for h in group])
        g = np.asarray([h[2] for h in group], dtype=DTYPE)
        rows.append(np.repeat(at, n, axis=1).ravel())
        cols.append(np.tile(at, (1, n)).ravel())
        vals.append((-g[:, None, None] * u[:, :, None] * u[:, None, :]).ravel())
    return np.concatenate(rows), np.concatenate(cols), np.concatenate(vals)


def stamp_network_into_system(network: problem.Network,
                              node_indexer: NodeIndexer,
                              rows: list,
                              cols: list,
                              vals: list,
                              r: np.ndarray,
                              low_rank: list | None = None,
                              ring_hops: list | None = None) -> None:
    """Append each network element's MNA stamp to the global COO row/col/val
    accumulators (in-place ``extend`` on the lists; ``r`` is a numpy array
    and is mutated directly).

    With ``ring_hops`` (a list), a hollow via's hop is appended to it for
    :func:`_ring_hop_stamps` to stamp all of them at once; without it the hop
    is stamped here.

    With ``low_rank`` (a list), only the *symmetric* part of each stamp goes
    into the accumulators and every unsymmetric entry is appended to the
    list as one rank-one term ``u·wᵀ`` instead (see :class:`_LowRank`):

    * a regulator's input draw and switch legs - the column of its current
      variable ``i_v`` in the KCL rows of the input and leg nodes;
    * a remote-sensed source's constraint row - the symmetric part reads the
      output pins, the term moves the reading to the sense nodes.

    The full system is the symmetric matrix plus the sum of those terms.

    Switched from ``scipy.sparse.lil_matrix.__setitem__`` per element to flat
    COO accumulation: every ``L[i, j] += v`` / ``L[i, j] = v`` in the
    upstream lil-matrix version becomes ``rows.append(i); cols.append(j);
    vals.append(v)``. The final COO assembly in ``solve()`` sums duplicate
    (i, j) entries automatically - equivalent to the ``+=`` semantics. For
    the elements that originally wrote ``L[i, j] = const`` (e.g. the
    VoltageSource voltage-equation rows), each (i, j) is unique to that
    element so there's nothing to overwrite, and accumulation gives the
    same result.
    """
    for element in network.elements:
        match element:
            case problem.Resistor(a=a, b=b, resistance=resistance):
                i_a = node_indexer.node_to_global_index[a]
                i_b = node_indexer.node_to_global_index[b]
                g = 1.0 / resistance
                ring_a = node_indexer.rings.get(a)
                ring_b = node_indexer.rings.get(b)
                if ring_a is not None or ring_b is not None:
                    ia, wa = ring_a if ring_a is not None else (np.array([i_a]), _ONE)
                    ib, wb = ring_b if ring_b is not None else (np.array([i_b]), _ONE)
                    hop = (np.concatenate((ia, ib)), np.concatenate((wa, -wb)), g)
                    if ring_hops is not None:
                        ring_hops.append(hop)
                    else:
                        for out, new in zip((rows, cols, vals), _ring_hop_stamps([hop])):
                            out.extend(new.tolist())
                    continue
                # (V_b - V_a) / R contribution at node a; mirror at node b.
                rows.extend((i_a, i_a, i_b, i_b))
                cols.extend((i_a, i_b, i_b, i_a))
                vals.extend((-g,   g,   -g,   g))
            case problem.CurrentSource(f=f, t=t, current=current):
                i_f = node_indexer.node_to_global_index[f]
                i_t = node_indexer.node_to_global_index[t]
                r[i_f] += current
                r[i_t] -= current
            case problem.VoltageSource(p=p, n=n, voltage=voltage,
                                       sense_p=sense_p, sense_n=sense_n):
                i_p = node_indexer.node_to_global_index[p]
                i_n = node_indexer.node_to_global_index[n]
                i_v = node_indexer.extra_source_to_global_index[element]
                # MNA voltage-source: extra current variable I_v couples
                # V_p − V_n = voltage and the I_v current threads through
                # the p / n KCL equations. With remote sense the constraint
                # row reads the sense nodes instead (the current still
                # enters at p / n).
                c_p, c_n = _sense_rows(node_indexer, i_p, i_n, sense_p, sense_n)
                if low_rank is not None:
                    _sense_term(low_rank, i_v, i_p, i_n, c_p, c_n)
                    c_p, c_n = i_p, i_n
                rows.extend((i_v, i_v, i_p, i_n))
                cols.extend((c_p, c_n, i_v, i_v))
                vals.extend((1.0, -1.0, 1.0, -1.0))
                r[i_v] = voltage
            case problem.VoltageRegulator(v_p=v_p, v_n=v_n,
                                          s_f=s_f, s_t=s_t,
                                          voltage=voltage,
                                          gain=gain,
                                          input_gain=input_gain,
                                          switch_legs=switch_legs,
                                          share=share,
                                          sense_p=sense_p, sense_n=sense_n):
                i_v_p = node_indexer.node_to_global_index[v_p]
                i_v_n = node_indexer.node_to_global_index[v_n]
                i_s_f = node_indexer.node_to_global_index[s_f]
                i_s_t = node_indexer.node_to_global_index[s_t]
                i_v = node_indexer.extra_source_to_global_index[element]
                # Voltage-source half (identical to VoltageSource above,
                # remote sense included).
                c_p, c_n = _sense_rows(node_indexer, i_v_p, i_v_n,
                                       sense_p, sense_n)
                # The element delivers its ``share`` of i_v at v_p (1 but
                # for a multi-phase stage, whose other phases are legs).
                delivered = share
                if low_rank is not None:
                    _sense_term(low_rank, i_v, i_v_p, i_v_n, c_p, c_n)
                    c_p, c_n = i_v_p, i_v_n
                    # The symmetric part delivers all of i_v. The rest of
                    # the share joins this column's rank-one term below.
                    delivered = 1.0
                rows.extend((i_v, i_v, i_v_p, i_v_n))
                cols.extend((c_p, c_n, i_v, i_v))
                vals.extend((1.0, -1.0, delivered, -delivered))
                r[i_v] += voltage
                # Mirror the output current at the input pair with gain: the
                # input side must DRAW gain·i_v from s_f and return it at s_t.
                # Convention check (matches the VoltageSource stamp above): a
                # +1 LHS coefficient on i_v at a node's KCL row means that
                # node RECEIVES i_v (the source injects at p via its +1, and
                # draws at n via its −1). i_v solves to the output current
                # delivered at v_p, so the input pin s_f needs the −gain
                # coefficient (draw) and the return s_t the +gain (inject).
                # An external-FET stage cuts at the part carrying i_v, so
                # the element is a conductor there and draws i_v, not gain·i_v;
                # the conversion ratio is carried by the switch legs below.
                draw = (gain if input_gain is None else input_gain) * share
                # One column of i_v: each (from, to) pair below with its
                # coefficient. As a rank-one term its pairs are fixed by the
                # circuit and only their coefficients move with the gain.
                draws = [(-draw, ((i_s_f, 1.0), (i_s_t, -1.0)))]
                if share != delivered:
                    draws.append((share - delivered, ((i_v_p, 1.0), (i_v_n, -1.0))))
                if low_rank is None:
                    rows.extend((i_s_f, i_s_t))
                    cols.extend((i_v, i_v))
                    vals.extend((-draw, draw))
                # External-FET switch legs: coeff·i_v flows f→t, so f loses it
                # and t receives it. The pair must sum to zero over i_v - two
                # entries at the same (row, col) would cancel under the COO
                # duplicate summation in assemble(), not add.
                for leg_f, leg_t, coeff in switch_legs:
                    if coeff == 0.0:
                        continue
                    i_f = node_indexer.node_to_global_index[leg_f]
                    i_t = node_indexer.node_to_global_index[leg_t]
                    if i_f == i_t:
                        continue
                    draws.append((-coeff, ((i_f, 1.0), (i_t, -1.0))))
                    if low_rank is None:
                        rows.extend((i_f, i_t))
                        cols.extend((i_v, i_v))
                        vals.extend((-coeff, coeff))
                if low_rank is not None:
                    low_rank.append((draws, [(1.0, ((i_v, 1.0),))]))
            case _:
                raise NotImplementedError(f"Unsupported node type {element}")


def _lumped_heat_sources(networks, node_indexer, v, layer_index_of, pl_map):
    """Heat (W) the lumped parts put into the board, at their pads, for the
    board thermal model: ``(thermal_layer, x, y, watts)`` arrays.

    * a :class:`~pdnsolver.problem.Resistor` marked ``heat_source`` (a via
      hop, a series part) dissipates I²R, split evenly over its connections;
    * a :class:`~pdnsolver.problem.VoltageRegulator` dissipates its
      conversion loss, input power minus output power, split evenly over its
      connections.

    Star-coupling and other modelling resistors are not marked and add
    nothing. A connection on a layer the board model does not know adds
    nothing either."""
    idx = node_indexer.node_to_global_index
    extra = node_indexer.extra_source_to_global_index
    out_l: list[int] = []
    out_x: list[float] = []
    out_y: list[float] = []
    out_w: list[float] = []

    def _v(node) -> float:
        i = idx.get(node)
        return float(v[i]) if i is not None else 0.0

    def _spread(conns, watts: float) -> None:
        if watts <= 0.0 or not conns:
            return
        share = watts / len(conns)
        for c in conns:
            pli = layer_index_of.get(id(c.layer))
            tl = int(pl_map[pli]) if pli is not None and pli < len(pl_map) else -1
            if tl < 0:
                continue
            out_l.append(tl)
            out_x.append(float(c.point.x))
            out_y.append(float(c.point.y))
            out_w.append(share)

    for net in networks:
        for e in net.elements:
            if isinstance(e, problem.Resistor) and e.heat_source:
                dv = _v(e.a) - _v(e.b)
                conns = [c for c in net.connections
                         if c.node_id in (e.a, e.b)] or net.connections
                _spread(conns, dv * dv / e.resistance)
            elif isinstance(e, problem.VoltageRegulator):
                i_v = extra.get(e)
                if i_v is None:
                    continue
                # The element's own part of the output current (a
                # multi-phase stage's other phases are switch legs).
                i_out = float(v[i_v]) * e.share
                draw = e.gain if e.input_gain is None else e.input_gain
                p_out = (_v(e.v_p) - _v(e.v_n)) * i_out
                p_in = (_v(e.s_f) - _v(e.s_t)) * draw * i_out
                # A multi-phase stage's phases share the current equally, so
                # the whole stage loses 1/share times the element's own loss;
                # its connections include every phase's pads.
                _spread(net.connections, abs(p_in - p_out) / e.share)
    return (np.asarray(out_l, dtype=np.int64), np.asarray(out_x),
            np.asarray(out_y), np.asarray(out_w))


def _sense_term(low_rank: list, i_v: int, i_p: int, i_n: int,
                c_p: int, c_n: int) -> None:
    """Record a remote-sensed constraint row as a rank-one term: the row of
    ``i_v`` reads ``V(c_p) - V(c_n)`` where the symmetric stamp reads
    ``V(i_p) - V(i_n)``."""
    if (c_p, c_n) != (i_p, i_n):
        low_rank.append(([(1.0, ((i_v, 1.0),))],
                         [(1.0, ((c_p, 1.0), (c_n, -1.0),
                                 (i_p, -1.0), (i_n, 1.0)))]))


def _sense_rows(node_indexer, i_p: int, i_n: int, sense_p, sense_n
                ) -> tuple[int, int]:
    """Columns a source's voltage-constraint row reads: the sense nodes when
    set (and indexed), else the output terminals themselves."""
    idx = node_indexer.node_to_global_index
    c_p = idx.get(sense_p, i_p) if sense_p is not None else i_p
    c_n = idx.get(sense_n, i_n) if sense_n is not None else i_n
    return c_p, c_n


def setup_ground_node(i_gnd: int, N: int,
                      rows: list, cols: list, vals: list,
                      r: np.ndarray) -> None:
    """Append the ground-node stamp to the COO accumulators.

    Wires a 0 V virtual source from ``i_gnd`` to the implicit ground node
    that lives at global index ``N - 1`` (the last variable in the system).
    The upstream lil-matrix version used negative indexing (``L[-1, ...]``)
    - here we expand it to the explicit index since COO assembly takes
    absolute indices only.
    """
    last = N - 1
    rows.extend((last, i_gnd))
    cols.extend((i_gnd, last))
    vals.extend((1.0, 1.0))
    r[last] = 0  # Ground node voltage is 0


def setup_ground_nodes(ground_indices: list[int], N: int,
                       rows: list, cols: list, vals: list,
                       r: np.ndarray) -> None:
    """Pin one voltage reference per entry of ``ground_indices``.

    Generalises :func:`setup_ground_node` to several electrically-isolated
    subsystems (e.g. a PDN_NET single-net analysis solved alongside a normal
    one). Each reference gets its own implicit ground variable in the last
    ``len(ground_indices)`` slots of the system; a 0 V virtual source wires
    the reference index to it. With a single reference this is identical to
    ``setup_ground_node``.
    """
    n_g = len(ground_indices)
    for k, i_gnd in enumerate(ground_indices):
        last = N - n_g + k
        rows.extend((last, i_gnd))
        cols.extend((i_gnd, last))
        vals.extend((1.0, 1.0))
        r[last] = 0.0  # Each reference node's voltage is 0


def process_mesh_laplace_operators(
    meshes: list[mesh.Mesh],
    conductances: list[float],
    vindex: VertexIndexer,
    tri_conductance: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Assemble every mesh's cotangent Laplacian at once, returning one
    concatenated ``(rows, cols, vals)`` triple in GLOBAL vertex indices, ready
    for the single COO→CSC assembly alongside the network and ground stamps.

    Batched: all meshes' retained triangle-soup arrays are concatenated into
    one global vertex array and one global triangle array (each mesh's
    triangles offset into its ``vindex`` global-index range), then the whole
    board's half-cotangent weights are computed in one batch by
    :func:`_laplace_weights`. This replaces the previous per-mesh
    ``ThreadPoolExecutor.map(laplace_operator, meshes)`` - on a board with tens
    of thousands of small meshes the per-mesh Python overhead (task dispatch, a
    ``scipy.coo_matrix`` object built and torn down per mesh, GIL-bound small
    numpy) dominated; one global pass removes all of it.

    The result is **bit-identical** to the per-mesh path (cross-checked in
    ``tests/test_laplace_batched.py``): triangles are concatenated in mesh
    order, so each vertex lives in one contiguous triangle block and the
    global ``np.add.at`` accumulates its diagonal in the same order the
    per-mesh scatter did; the final CSC is identical because off-diagonal
    duplicates (≤2 per edge) sum commutatively.

    ``tri_conductance`` (optional) overrides the per-mesh scalar with one
    sheet conductance **per global triangle**, in the concatenated triangle
    order :func:`global_triangle_arrays` produces. This is what the
    electro-thermal loop uses: copper that heats up becomes more resistive,
    and the rise is local (a hot neck, a via farm) rather than uniform over
    a layer. When it is ``None`` the original per-mesh scalar path runs
    unchanged and bit-identically.

    Note the diagonal differs subtly between the two paths. With a uniform
    per-mesh conductance, ``(Σ w_ij)·cond`` and ``Σ (w_ij·cond)`` are the
    same number, and the scalar path uses the former to stay bit-identical
    to the historical per-mesh assembly. With per-triangle conductance they
    are *not* the same, and only the latter gives a row that sums to zero
    (the discrete conservation property the FEM needs), so the
    per-triangle path accumulates the diagonal from the already-scaled
    off-diagonals.
    """
    inputs = _laplace_inputs(meshes, conductances, vindex)
    assemble = getattr(_native, "dc_laplacian", None)
    if assemble is not None and tri_conductance is None and len(inputs[1]):
        triples = assemble(*inputs, _MAX_HALF_COT)
        if triples is not NotImplemented:
            return triples
    geom = _unscaled_laplace(*inputs)
    del inputs
    rows, cols = _laplace_indices(geom)
    return rows, cols, _laplace_values(geom, tri_conductance)


@dataclass
class _LaplaceGeometry:
    """The conductance-independent half of the board Laplacian: what
    :func:`process_mesh_laplace_operators` works out from the triangles alone.

    Split out so the electro-thermal loop, which re-assembles the same board
    with a new per-triangle conductance on every iteration, computes the
    cotangent weights and entry positions once (:func:`_laplace_indices`) and
    per iteration only rescales them (:func:`_laplace_values`)."""
    n_total: int
    idx_dtype: type
    # Off-diagonal entries, six per triangle in the blocks
    # [w12, w12, w20, w20, w01, w01]: positions and UNSCALED half-cotangent
    # weights. None when the board has no triangles.
    rows_off: np.ndarray | None
    cols_off: np.ndarray | None
    w_off: np.ndarray | None
    # Each triangle's mesh (layer) conductance, for the scalar path.
    tri_cond: np.ndarray | None
    # Each vertex's mesh conductance.
    vert_cond: np.ndarray
    # Vertices in no triangle, pinned to keep the matrix non-singular.
    orphans: np.ndarray


def _laplace_weights(xys: np.ndarray, tris: np.ndarray) -> np.ndarray:
    """Half-cotangents in COO order. Bound the temporary arrays on large pours."""
    cotangents = getattr(_native, "cotangents", None)
    if cotangents is not None:
        weights = cotangents(xys, tris, _MAX_HALF_COT)
        if weights is not NotImplemented:
            return weights

    n = len(tris)
    weights = np.empty((6, n), dtype=DTYPE)
    block = 1 << 15
    for start in range(0, n, block):
        sl = slice(start, start + block)
        p0, p1, p2 = (xys[v] for v in tris[sl].T)
        weights[0:2, sl] = _half_cotangent(p1 - p0, p2 - p0)  # edge (v1, v2)
        weights[2:4, sl] = _half_cotangent(p2 - p1, p0 - p1)  # edge (v2, v0)
        weights[4:6, sl] = _half_cotangent(p0 - p2, p1 - p2)  # edge (v0, v1)
    return weights.ravel()


def _laplace_geometry(
    assembly: "_MeshAssembly",
    xy: np.ndarray,
    triangles: np.ndarray,
    tri_cond: np.ndarray,
    mesh_cond: np.ndarray,
) -> _LaplaceGeometry:
    """Use the exact positions already assigned to the ambient Laplacian.

    Both assemblers emit six directed edge blocks, the vertex diagonal,
    then one extra entry per orphan. Only the unscaled weights are new.
    The ambient matrix cannot recover them by division without rounding.
    """
    n_off = 6 * len(triangles)
    n = len(xy)
    rows = assembly.mesh_rows
    return _LaplaceGeometry(
        n_total=n, idx_dtype=rows.dtype.type, rows_off=rows[:n_off],
        cols_off=assembly.mesh_cols[:n_off], w_off=_laplace_weights(xy, triangles),
        tri_cond=tri_cond,
        vert_cond=np.repeat(mesh_cond, np.diff(assembly.vindex.mesh_vertex_offsets)),
        orphans=rows[n_off + n:],
    )


def _laplace_inputs(
    meshes: list[mesh.Mesh],
    conductances: list[float],
    vindex: VertexIndexer,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Gather global vertices, triangles, conductances and orphan indices."""
    # int32 indices halve the transient COO row/col memory (there are 6·T of
    # them). Safe because a FEM matrix never has anywhere near 2³¹ rows; the
    # index dtype doesn't affect the assembled matrix, so this is bit-identical.
    idx_dtype = (np.int32 if len(vindex.mesh_vertex_offsets)
                 and int(vindex.mesh_vertex_offsets[-1]) <= _MATRIX_INDEX_MAX
                 else np.int64)
    # vindex assigns global vertex indices in mesh-iteration order, so mesh m
    # owns [offsets[m], offsets[m+1]). Gather each mesh's (xys, tris), offset
    # its triangles into the global index range, and tag every triangle /
    # vertex with its mesh's conductance. Gathering is cheap (no compute); the
    # heavy cotangent math happens once, below.
    offsets = vindex.mesh_vertex_offsets
    n_total = int(offsets[-1]) if meshes else 0
    xys_list: list[np.ndarray] = []
    tris_list: list[np.ndarray] = []
    tri_cond_list: list[np.ndarray] = []
    vert_cond = np.empty(n_total, dtype=DTYPE)
    for mesh_i, msh in enumerate(meshes):
        base = int(offsets[mesh_i])
        end = int(offsets[mesh_i + 1])
        cond = conductances[mesh_i]
        vert_cond[base:end] = cond
        xys, tris = _mesh_source_arrays(msh)
        xys_list.append(xys)
        if tris.shape[0] > 0:
            tris_list.append(tris + base)  # local → global vertex indices
            tri_cond_list.append(np.full(tris.shape[0], cond, dtype=DTYPE))

    xys_all = (np.concatenate(xys_list, axis=0) if xys_list
               else np.empty((0, 2), dtype=DTYPE))

    if not tris_list:
        return (xys_all, np.empty((0, 3), dtype=idx_dtype), np.empty(0, dtype=DTYPE),
                vert_cond, np.arange(n_total, dtype=idx_dtype))
    tris_all = np.concatenate(tris_list, axis=0).astype(idx_dtype, copy=False)
    used = np.zeros(n_total, dtype=bool)
    used[tris_all.ravel()] = True
    return (xys_all, tris_all, np.concatenate(tri_cond_list), vert_cond,
            np.flatnonzero(~used).astype(idx_dtype))


def _unscaled_laplace(xys_all, tris_all, tri_cond, vert_cond, orphans) -> _LaplaceGeometry:
    rows_off = cols_off = w_off = None
    if len(tris_all):
        v0, v1, v2 = tris_all.T
        rows_off = np.concatenate([v1, v2, v2, v0, v0, v1])
        cols_off = np.concatenate([v2, v1, v0, v2, v1, v0])
        w_off = _laplace_weights(xys_all, tris_all)
    return _LaplaceGeometry(
        n_total=len(vert_cond), idx_dtype=tris_all.dtype.type, rows_off=rows_off,
        cols_off=cols_off, w_off=w_off, tri_cond=tri_cond,
        vert_cond=vert_cond, orphans=orphans)


def _laplace_indices(geom: _LaplaceGeometry) -> tuple[np.ndarray, np.ndarray]:
    """The ``(rows, cols)`` of the Laplacian triple: the six off-diagonal
    blocks, then every vertex's diagonal, then the pinned orphans - the
    order :func:`_laplace_values` returns their values in."""
    row_chunks: list[np.ndarray] = []
    col_chunks: list[np.ndarray] = []
    if geom.w_off is not None:
        diag_idx = np.arange(geom.n_total, dtype=geom.idx_dtype)
        row_chunks += [geom.rows_off, diag_idx]
        col_chunks += [geom.cols_off, diag_idx]
    if geom.orphans.size > 0:
        row_chunks.append(geom.orphans)
        col_chunks.append(geom.orphans)
    if row_chunks:
        return np.concatenate(row_chunks), np.concatenate(col_chunks)
    return (np.empty(0, dtype=geom.idx_dtype),
            np.empty(0, dtype=geom.idx_dtype))


def _laplace_values(
    geom: _LaplaceGeometry,
    tri_conductance: np.ndarray | None = None,
) -> np.ndarray:
    """The Laplacian triple's values for :func:`_laplace_indices`' positions,
    with each mesh's own conductance or, given ``tri_conductance``, one per
    global triangle. ``geom`` is left unchanged, so it can be reused."""
    if geom.w_off is None:
        return geom.vert_cond[geom.orphans]
    n_off = geom.w_off.size
    n_tri = n_off // 6
    tri_cond = geom.tri_cond if tri_conductance is None else np.asarray(tri_conductance, dtype=DTYPE)
    if tri_cond.shape[0] != n_tri:
        raise ValueError(
            f"tri_conductance has {tri_cond.shape[0]} entries but the "
            f"board has {n_tri} triangles"
        )

    # Write directly into the final COO values. Avoid copying six weights per
    # triangle twice and keep the unscaled geometry reusable by the thermal loop.
    vals = np.empty(n_off + geom.n_total + geom.orphans.size, dtype=DTYPE)
    off = vals[:n_off]
    diag = vals[n_off:n_off + geom.n_total]
    np.multiply(geom.w_off.reshape(6, n_tri), tri_cond, out=off.reshape(6, n_tri))
    # A constant sheet conductance scales the diagonal *after* summation.
    # Variable conductances need the sum of the already scaled weights.
    weights = geom.w_off if tri_conductance is None else off
    np.negative(np.bincount(geom.rows_off, weights=weights, minlength=geom.n_total), out=diag)
    if tri_conductance is None:
        diag *= geom.vert_cond
    if geom.orphans.size:
        vals[n_off + geom.n_total:] = geom.vert_cond[geom.orphans]
    return vals


class _CscRefill:
    """Assembles CSC matrices from COO triples whose positions never change.

    ``coo_matrix(...).tocsc()`` sorts every entry and sums the duplicates on
    each call. The electro-thermal loop re-assembles the same positions with
    new values every iteration, so here the sort happens once: each entry's
    slot in the CSC ``data`` array is recorded, and :meth:`matrix` is one
    ``bincount``. Duplicates are summed in input order, which can differ from
    SciPy's order in the last bit where several entries share a position (a
    contracted pad's diagonal). Every matrix shares one sparsity pattern, so
    the symmetric PARDISO cache refactorises it numerically only."""

    def __init__(self, rows: np.ndarray, cols: np.ndarray, n: int, template=None):
        slots = getattr(_native, "thermal_slots", None)
        if (template is not None and template.shape == (n, n) and slots is not None
                and isinstance(template, scipy.sparse.csc_matrix)):
            result = slots(rows, cols, template.indices, template.indptr)
            if result is not NotImplemented:
                self._slot = result
                self._n = int(n)
                self._nnz = int(template.nnz)
                self.indices = template.indices.copy()
                self.indptr = template.indptr.copy()
                return
        # Column-major keys: sorted, they are the CSC order.
        key = cols.astype(np.int64) * n + rows.astype(np.int64)
        order = np.argsort(key, kind="stable")
        key = key[order]
        new = np.empty(key.size, dtype=bool)
        if key.size:
            new[0] = True
            np.not_equal(key[1:], key[:-1], out=new[1:])
        uniq = key[new]
        del key
        self._n = int(n)
        self._nnz = int(uniq.size)
        idx_dtype = (np.int32 if max(self._n, self._nnz, rows.size)
                     <= _MATRIX_INDEX_MAX else np.int64)
        self._slot = np.empty(order.size, dtype=idx_dtype)
        self._slot[order] = np.cumsum(new) - 1
        del order, new
        self.indices = (uniq % n).astype(idx_dtype)
        self.indptr = np.zeros(self._n + 1, dtype=idx_dtype)
        np.cumsum(np.bincount(uniq // n, minlength=self._n),
                  out=self.indptr[1:])

    def matrix(self, vals: np.ndarray) -> "scipy.sparse.csc_matrix":
        """The CSC matrix with ``vals`` (one per input entry) in place."""
        return self._wrap(np.bincount(self._slot, weights=vals, minlength=self._nnz))

    def thermal_matrix(self, geom: _LaplaceGeometry, sigma: np.ndarray,
                       net_vals: np.ndarray) -> "scipy.sparse.csc_matrix":
        """Scatter scaled weights without materializing full COO values."""
        refill = getattr(_native, "thermal_refill", None)
        if refill is not None and geom.w_off is not None:
            data = refill(self._slot, geom.rows_off, geom.w_off, sigma,
                          geom.vert_cond[geom.orphans], net_vals, int(geom.n_total), self._nnz)
            if data is not NotImplemented:
                return self._wrap(data)
        return self.matrix(np.concatenate([
            _laplace_values(geom, tri_conductance=sigma), net_vals]))

    def _wrap(self, data: np.ndarray) -> "scipy.sparse.csc_matrix":
        m = scipy.sparse.csc_matrix(
            (data, self.indices, self.indptr), shape=(self._n, self._n))
        # Sorted and duplicate-free by construction; saves SciPy a scan.
        m.has_sorted_indices = True
        m.has_canonical_format = True
        return m


def global_triangle_arrays(
    meshes: list[mesh.Mesh],
    vindex: VertexIndexer,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Concatenated board-wide triangle soup, in the exact order
    :func:`process_mesh_laplace_operators` builds it.

    Returns ``(xys_all, tris_all, tri_mesh_ids)`` - global vertex
    coordinates, triangles in global vertex indices, and the owning mesh
    index per triangle. The electro-thermal loop needs all three: the first
    two to take the potential gradient per triangle, the third to map a
    triangle back to its layer (and hence its reference conductance).

    Kept as a separate public helper rather than an extra return value from
    the Laplacian builder so the (cached) Laplacian path is unaffected.
    """
    offsets = vindex.mesh_vertex_offsets
    xys_list: list[np.ndarray] = []
    tris_list: list[np.ndarray] = []
    ids_list: list[np.ndarray] = []
    for mesh_i, msh in enumerate(meshes):
        base = int(offsets[mesh_i])
        xys, tris = _mesh_source_arrays(msh)
        xys_list.append(xys)
        if tris.shape[0] > 0:
            tris_list.append(tris + base)
            ids_list.append(np.full(tris.shape[0], mesh_i, dtype=np.int32))
    xys_all = (np.concatenate(xys_list, axis=0) if xys_list
               else np.empty((0, 2), dtype=DTYPE))
    tris_all = (np.concatenate(tris_list, axis=0) if tris_list
                else np.empty((0, 3), dtype=np.int64))
    ids_all = (np.concatenate(ids_list) if ids_list
               else np.empty(0, dtype=np.int32))
    return xys_all, tris_all, ids_all


def triangle_power_density(
    xys_all: np.ndarray,
    tris_all: np.ndarray,
    tri_cond: np.ndarray,
    v: np.ndarray,
) -> np.ndarray:
    """Areal power density (W/mm²) per global triangle: ``σ_sheet·|∇V|²``.

    The electrothermal loop evaluates the whole board in one pass. Keep
    the original three-product gradient here and in native thermal_power
    to preserve the heat updates. Only the final reported fields use
    voltage differences (see :func:`compute_power_density`).

    Degenerate (zero-area) triangles yield 0 rather than a division blow-up,
    matching :func:`compute_power_density`.
    """
    if tris_all.shape[0] == 0:
        return np.empty(0, dtype=DTYPE)
    kernel = getattr(_native, "thermal_power", None)
    if (kernel is not None and isinstance(tri_cond, np.ndarray) and isinstance(v, np.ndarray)):
        result = kernel(xys_all, tris_all, v, tri_cond)
        if result is not NotImplemented:
            return result
    p0 = xys_all[tris_all[:, 0]]
    p1 = xys_all[tris_all[:, 1]]
    p2 = xys_all[tris_all[:, 2]]
    f0 = v[tris_all[:, 0]]
    f1 = v[tris_all[:, 1]]
    f2 = v[tris_all[:, 2]]

    y23 = p1[:, 1] - p2[:, 1]
    x32 = p2[:, 0] - p1[:, 0]
    y31 = p2[:, 1] - p0[:, 1]
    x13 = p0[:, 0] - p2[:, 0]
    y12 = p0[:, 1] - p1[:, 1]
    x21 = p1[:, 0] - p0[:, 0]
    D = y23 * (p0[:, 0] - p2[:, 0]) + x32 * (p0[:, 1] - p2[:, 1])

    Ex = np.zeros_like(D)
    Ey = np.zeros_like(D)
    nz = D != 0
    invD = np.zeros_like(D)
    invD[nz] = 1.0 / D[nz]
    Ex[nz] = (y23[nz] * f0[nz] + y31[nz] * f1[nz] + y12[nz] * f2[nz]) * invD[nz]
    Ey[nz] = (x32[nz] * f0[nz] + x13[nz] * f1[nz] + x21[nz] * f2[nz]) * invD[nz]
    return (tri_cond * (Ex * Ex + Ey * Ey)).astype(DTYPE, copy=False)


def produce_layer_solutions(layers: list[problem.Layer],
                            vindex: VertexIndexer,
                            meshes: list[mesh.Mesh],
                            mesh_index_to_layer_index: list[int],
                            v: np.ndarray,
                            disconnected_meshes_by_layer: list[list[mesh.Mesh]],
                            tri_temperature_rise: np.ndarray | None = None,
                            tri_conductance: np.ndarray | None = None,
                            adjoints: dict[str, tuple[list[np.ndarray | None], np.ndarray]]
                            | None = None,
                            ) -> list[LayerSolution]:
    """Pack the flat solution vector ``v`` back into per-layer LayerSolution
    objects.

    Vectorised: vertex global indices are contiguous within each mesh (the
    VertexIndexer hands them out in mesh-iteration order), so we just slice
    ``v[base:base + n]`` per mesh and assign it directly into the
    ZeroForm's underlying ``values`` array. No per-vertex Python loop, no
    half-edge walk. Same trick lets us also build per-mesh buckets in a
    single pass instead of an O(layers × meshes) outer-loop scan.

    ``tri_temperature_rise`` (optional) is the electro-thermal loop's
    per-triangle rise above ambient, in the board-wide concatenated
    triangle order :func:`global_triangle_arrays` produces. It is sliced
    back out per mesh into ``LayerSolution.temperature_rises`` so the
    viewer can render it exactly like the power density it parallels.
    ``tri_conductance`` (same order) is sliced the same way into
    ``LayerSolution.tri_conductances``, and is the conductance the power
    density is then worked out with, so the saved density is the heated
    copper's dissipation. Each ``adjoints`` entry - a
    (per-mesh float32 deltas in global mesh order, ``None`` for a flat mesh;
    float64 per-mesh offsets) pair, see :func:`_split_adjoint` - into
    ``LayerSolution.adjoints`` / ``adjoint_offsets``. Loads that share a
    field share its arrays here too.
    """
    # Bucket mesh indices by layer once - replaces the O(L × M) inner
    # filter ``if mesh_index_to_layer_index[mesh_i] != layer_i``.
    meshes_by_layer: dict[int, list[int]] = {}
    for mesh_i, lid in enumerate(mesh_index_to_layer_index):
        meshes_by_layer.setdefault(lid, []).append(mesh_i)

    # Cumulative vertex offsets - VertexIndexer.create assigns globals in
    # iteration order, so mesh m's global indices are
    # [offsets[m], offsets[m] + len(meshes[m].vertices)).
    offsets = [0]
    for m in meshes:
        offsets.append(offsets[-1] + len(m.vertices))

    # Triangle offsets parallel to the vertex offsets above - only meshes
    # that actually carry triangles contribute, matching how
    # global_triangle_arrays concatenates them.
    tri_offsets: dict[int, tuple[int, int]] = {}
    if tri_temperature_rise is not None or tri_conductance is not None:
        _cursor = 0
        for mesh_i, msh in enumerate(meshes):
            _, tris = _mesh_source_arrays(msh)
            n_t = int(tris.shape[0])
            if n_t > 0:
                tri_offsets[mesh_i] = (_cursor, _cursor + n_t)
                _cursor += n_t

    layer_solutions: list[LayerSolution] = []
    for layer_i, layer in enumerate(layers):
        layer_meshes: list[mesh.Mesh] = []
        layer_values: list[mesh.ZeroForm] = []
        layer_power_densities: list[mesh.TwoForm] = []
        layer_temperature_rises: list[mesh.TwoForm] = []
        layer_tri_conductances: list[np.ndarray] = []
        layer_adjoints: dict[str, list[np.ndarray | None]] = {
            key: [] for key in (adjoints or {})
        }
        layer_adjoint_offsets: dict[str, list[float]] = {
            key: [] for key in (adjoints or {})
        }
        for mesh_i in meshes_by_layer.get(layer_i, ()):
            msh = meshes[mesh_i]
            base = offsets[mesh_i]
            n_v = len(msh.vertices)
            # Direct slice into a ZeroForm - no per-vertex Python loop.
            vertex_values = mesh.ZeroForm(msh)
            vertex_values.values[:] = v[base:base + n_v]
            # Power density per triangle from the vectorised flat-array path.
            span = tri_offsets.get(mesh_i) if tri_conductance is not None else None
            if span is None:
                power_density = compute_power_density(vertex_values, layer.conductance)
            else:
                # Electro-thermal: ``v`` was solved with one conductance per
                # triangle, the heated copper's. The dissipation is that
                # conductance times |grad V|^2; the layer's own (unheated)
                # value would over-state it by their ratio, ~0.4 % per kelvin.
                power_density = compute_power_density(vertex_values, 1.0)
                power_density.values *= tri_conductance[span[0]:span[1]]

            layer_values.append(vertex_values)
            layer_meshes.append(msh)
            layer_power_densities.append(power_density)

            if tri_temperature_rise is not None:
                rise = mesh.TwoForm(msh)
                span = tri_offsets.get(mesh_i)
                if span is not None:
                    chunk = tri_temperature_rise[span[0]:span[1]]
                    if rise.values.size != chunk.size:
                        rise.values = np.asarray(chunk, dtype=np.float64)
                    else:
                        np.copyto(rise.values, chunk)
                layer_temperature_rises.append(rise)

            if tri_conductance is not None:
                span = tri_offsets.get(mesh_i)
                layer_tri_conductances.append(
                    np.asarray(tri_conductance[span[0]:span[1]], dtype=DTYPE)
                    if span is not None else np.zeros(0, dtype=DTYPE))

            for key, (per_mesh, means) in (adjoints or {}).items():
                layer_adjoints[key].append(per_mesh[mesh_i])
                layer_adjoint_offsets[key].append(float(means[mesh_i]))

        layer_solutions.append(LayerSolution(
            meshes=layer_meshes,
            potentials=layer_values,
            power_densities=layer_power_densities,
            disconnected_meshes=list(disconnected_meshes_by_layer[layer_i]),
            temperature_rises=layer_temperature_rises,
            tri_conductances=layer_tri_conductances,
            adjoints=layer_adjoints,
            adjoint_offsets=layer_adjoint_offsets,
        ))

    return layer_solutions


def network_has_a_dead_terminal(network: problem.Network,
                                prob: problem.Problem,
                                connected_layer_mesh_pairs: set[tuple[int, int]],
                                strtrees: list[shapely.strtree.STRtree],
                                layer_to_index: dict[int, int] | None = None,
                                conn_geoms: dict[int, list[int]] | None = None,
                                ) -> bool:
    """
    Check if a network has any connection on a dead (disconnected) copper region.

    ``layer_to_index`` is an optional ``{id(layer): index}`` cache; pass it from
    the solve loop to avoid an O(L) ``prob.layers.index(...)`` per connection.
    ``conn_geoms`` is the shared ``{id(conn): [geom_i, ...]}`` map from
    :func:`resolve_connection_geoms` (already intersects-filtered); when given,
    the per-connection ``query`` + ``intersects`` is skipped.
    """
    if layer_to_index is None:
        layer_to_index = {id(layer): i for i, layer in enumerate(prob.layers)}
    for conn in network.connections:
        if conn.layer is None:
            continue  # unattached, as in ConnectivityGraph.create_from_problem
        layer_i = layer_to_index[id(conn.layer)]

        if conn_geoms is not None:
            geom_indices = conn_geoms.get(id(conn), ())
        else:
            geom_indices = strtrees[layer_i].query(conn.point)
        for geom_i in geom_indices:
            if (layer_i, geom_i) in connected_layer_mesh_pairs:
                # Would have no effect on whether the network
                # has a dead terminal or not, do not even bother checking
                continue

            if conn_geoms is None and not conn.layer.geoms[geom_i].intersects(conn.point):
                continue

            # Okay, at this point:
            # * We know that the connection is on (layer_i, geom_i)
            # * We know that the (layer_i, geom_i) pair got eliminated by
            # the connectivity graph check.
            # This means we eliminate the entire network. In practice,
            # it should not happen that a network has some dead
            # terminals and some live terminals (that would mean ConnectivityGraph
            # is broken). So it is enough to just find the first dead terminal
            # and bail.
            return True

    return False


def _log_network_breakdown(
    filtered: list[problem.Network],
    all_networks: list[problem.Network],
) -> None:
    """Log a per-element-type count for filtered vs dropped networks."""
    def _count_types(nets):
        ctr: collections.Counter[str] = collections.Counter()
        for net in nets:
            for elem in net.elements:
                ctr[type(elem).__name__] += 1
        return ctr

    filtered_ids = {id(n) for n in filtered}
    kept = _count_types(filtered)
    dropped = _count_types(n for n in all_networks if id(n) not in filtered_ids)
    log.debug(
        f"Active element types:  {dict(kept)}\n"
        f"Dropped element types: {dict(dropped)}"
    )
    n_dropped = len(all_networks) - len(filtered)
    if n_dropped:
        log.info(
            f"  {n_dropped} network(s) dropped (dead-copper terminal) - "
            f"their currents are excluded from the solve."
        )


def find_ground_node_indices(
    filtered_networks: list[problem.Network],
    node_indexer: NodeIndexer,
    vindex: VertexIndexer,
) -> list[int]:
    """Pick one voltage-reference index per electrically-isolated subsystem.

    The MNA system loses one degree of freedom for every connected component
    that has no fixed potential, so each component needs its own reference or
    the solve is rank-deficient. A board whose rails all share a GND plane
    forms one component and yields a single reference - identical to the old
    single-ground behaviour. A single-net (PDN_NET) analysis forms its own
    component with no GND copper, so it gets its own reference here.

    Within each component the reference is voted the node shared by the most
    ``VoltageSource`` N-terminals, highest source voltage breaking ties. A
    component with no ``VoltageSource`` falls back to its lowest-indexed
    node (see below).
    """
    n_vert = vindex.n_vertices
    n2g = node_indexer.node_to_global_index

    # Union-find over "units": one per mesh (every vertex of a mesh is
    # mutually connected through that mesh's Laplacian) plus one per
    # network-internal node / extra-source variable.
    parent: dict[object, object] = {}

    def find(x):
        parent.setdefault(x, x)
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    def unit(gi: int):
        if gi < n_vert:
            return ("mesh", vindex.to_mesh_vertex(gi)[0])
        return ("node", gi)

    # Each element ties all of its terminals (and its extra current variable,
    # if any) into one component.
    for net in filtered_networks:
        for elem in net.elements:
            units = [unit(n2g[t]) for t in elem.terminals]
            ev = node_indexer.extra_source_to_global_index.get(elem)
            if ev is not None:
                units.append(unit(ev))
            for u in units[1:]:
                union(units[0], u)

    # Per component: VoltageSource N-terminal votes + fallbacks. ``fallback_vertex``
    # is the lowest-indexed MESH vertex (preferred reference); ``any_fallback`` is
    # the lowest-indexed variable of ANY kind (mesh vertex OR network-internal
    # node / extra-source variable) - needed so a *lumped-only* component (e.g. a
    # resistor chain among internal nodes with no VoltageSource and no copper)
    # still gets a reference instead of leaving the matrix singular and degrading
    # into the expensive MINRES budget path.
    vote: dict[object, collections.Counter] = {}
    max_voltage: dict[tuple[object, int], float] = {}
    fallback_vertex: dict[object, int] = {}
    any_fallback: dict[object, int] = {}
    for net in filtered_networks:
        for elem in net.elements:
            comp = find(unit(n2g[elem.terminals[0]]))
            gis = [n2g[t] for t in elem.terminals]
            ev = node_indexer.extra_source_to_global_index.get(elem)
            if ev is not None:
                gis.append(ev)
            for gi in gis:
                cur_any = any_fallback.get(comp)
                if cur_any is None or gi < cur_any:
                    any_fallback[comp] = gi
                if gi < n_vert:
                    cur = fallback_vertex.get(comp)
                    if cur is None or gi < cur:
                        fallback_vertex[comp] = gi
            if isinstance(elem, problem.VoltageSource):
                gnd_gi = n2g[elem.n]
                vote.setdefault(comp, collections.Counter())[gnd_gi] += 1
                key = (comp, gnd_gi)
                if elem.voltage > max_voltage.get(key, float("-inf")):
                    max_voltage[key] = elem.voltage

    ground_indices: list[int] = []
    # any_fallback has an entry for every component with an element, so it's the
    # full component set. Normal components resolve via vote / mesh-vertex
    # fallback exactly as before (any_fallback is only reached for the
    # lumped-only case), so this is bit-identical on well-posed boards.
    for comp in set(any_fallback) | set(vote):
        counter = vote.get(comp)
        if counter:
            ground_indices.append(max(
                counter,
                key=lambda gi: (counter[gi], max_voltage[(comp, gi)]),
            ))
        elif comp in fallback_vertex:
            ground_indices.append(fallback_vertex[comp])
        else:
            ground_indices.append(any_fallback[comp])

    if not ground_indices:
        # No networks at all - keep the system pinnable (matches the legacy
        # fallback of grounding vertex 0).
        log.warning("No networks to ground - defaulting reference to vertex "
                    "0. Solver results will be unreliable.")
        return [0]
    ground_indices.sort()
    log.debug("Ground references (one per isolated subsystem): %s",
              ground_indices)
    return ground_indices


def compute_triangle_gradient(vertices: list[mesh.Vertex],
                              values: list[float]) -> mesh.Vector:
    """
    Compute the gradient of a function that is a linear interpolation of the
    values at the vertices of a triangle.
    """
    if len(vertices) != 3 or len(values) != 3:
        raise ValueError("Vertices and values must be of length 3 for a triangle")
    a, b, c = (vertex.p for vertex in vertices)
    ax, ay = a.x - c.x, a.y - c.y
    bx, by = b.x - c.x, b.y - c.y
    det = ax * by - bx * ay
    if det == 0:
        return mesh.Vector(0.0, 0.0)
    da, db = values[0] - values[2], values[1] - values[2]
    inv = 1.0 / det
    return mesh.Vector((by * da - ay * db) * inv, (ax * db - bx * da) * inv)


def compute_power_density(voltage: mesh.ZeroForm, conductivity: float) -> mesh.TwoForm:
    """
    Compute the power density at the mesh faces.

    Vectorised: reads the mesh's flat triangle-soup arrays
    (``_source_xys`` + ``_source_tris``) plus the potential vector and
    computes p = σ · |∇V|² for every triangle in one numpy expression,
    instead of iterating ``mesh.faces`` in Python and calling
    ``compute_triangle_gradient`` per face.

    Falls back to the per-face loop only if the mesh predates source-array
    retention (very old pickled meshes); modern meshes never take that path.
    """
    msh = voltage.mesh
    power_density = mesh.TwoForm(msh)

    xys = getattr(msh, "_source_xys", None)
    tris = getattr(msh, "_source_tris", None)
    vals = np.asarray(voltage.values, dtype=DTYPE)
    if (xys is not None and tris is not None and tris.shape[0] > 0
            and vals.size == xys.shape[0]):
        # Vectorised path.
        p_arr = _power_density_kernel(xys, tris, vals, conductivity)
        # TwoForm.values is sized from len(mesh.faces); guarantee the same
        # length whether or not the mesh has lightweight Face stubs.
        if power_density.values.size != p_arr.size:
            power_density.values = p_arr.astype(np.float64, copy=False)
        else:
            np.copyto(power_density.values, p_arr)
        return power_density

    # Legacy per-face path (only kept for meshes without source arrays).
    for face in msh.faces:
        vertices = list(face.vertices)
        if len(vertices) != 3:
            continue
        E = compute_triangle_gradient(
            vertices,
            [voltage[v] for v in vertices]
        )
        J = E * conductivity
        p = J.dot(E)
        power_density[face] = p
    return power_density


# Triangles per block in _power_density_kernel: small enough that a block's
# dozen temporaries stay in cache-friendly territory (~25 MB), large enough
# that the per-block Python overhead is nothing.
_POWER_DENSITY_BLOCK: int = 1 << 18
# A mesh with at least this many triangles has its blocks spread over threads
# (numpy releases the GIL inside each array operation). A big board's plane
# pours are a couple of million triangles each and hold most of the total.
_POWER_DENSITY_PARALLEL_MIN: int = 1 << 19


def _power_density_block(x, y, tris, vals, conductivity, out) -> None:
    """``out[:] = σ·|∇V|²`` for the triangles ``tris`` (see
    :func:`_power_density_kernel`)."""
    i0 = tris[:, 0]
    i1 = tris[:, 1]
    i2 = tris[:, 2]
    # Solve the two edge equations relative to the third vertex. Subtract
    # voltages before multiplying so even tiny equipotential faces give zero.
    x2, y2, f2 = x[i2], y[i2], vals[i2]
    ax, ay = x[i0] - x2, y[i0] - y2
    bx, by = x[i1] - x2, y[i1] - y2
    da, db = vals[i0] - f2, vals[i1] - f2
    D = ax * by - bx * ay
    nz = D != 0
    invD = np.zeros_like(D)
    np.divide(1.0, D, out=invD, where=nz)
    Ex = (by * da - ay * db) * invD
    Ey = (ax * db - bx * da) * invD
    # p = J · E = σ |E|².
    np.multiply(conductivity, Ex * Ex + Ey * Ey, out=out)
    # On degenerate triangles (D == 0) ∇V is undefined - p = 0 there (the
    # products above already give 0 unless a potential is non-finite).
    if not nz.all():
        out[~nz] = 0.0


def _power_density_kernel(
    xys: np.ndarray, tris: np.ndarray, vals: np.ndarray, conductivity: float,
) -> np.ndarray:
    """Areal power density σ·|∇V|² (W/mm²) of every triangle of one mesh.

    The reported gradient uses voltage differences in both the native and
    blocked NumPy paths. Thermal feedback uses :func:`triangle_power_density`.
    """
    # Older extensions only expose power_density, which used absolute voltages.
    power_density = getattr(_native, "field_power_density", None)
    if power_density is not None:
        out = power_density(xys, tris, vals, conductivity)
        if out is not NotImplemented:
            return out
    n_tri = tris.shape[0]
    out = np.empty(n_tri, dtype=DTYPE)
    x = np.ascontiguousarray(xys[:, 0])
    y = np.ascontiguousarray(xys[:, 1])
    block = _POWER_DENSITY_BLOCK
    spans = [(s, min(s + block, n_tri)) for s in range(0, n_tri, block)]

    def _run(span: tuple[int, int]) -> None:
        s, e = span
        _power_density_block(x, y, tris[s:e], vals, conductivity, out[s:e])

    if n_tri >= _POWER_DENSITY_PARALLEL_MIN and len(spans) > 1:
        workers = min(len(spans), _PARDISO_THREADS)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(_run, spans))
    else:
        for span in spans:
            _run(span)
    return out


class _MinresTimeout(Exception):
    """Raised from the MINRES callback when its wall-clock budget is spent."""


class _MinresProgress:
    """MINRES ``callback``: keeps the latest iterate, logs progress to the
    GUI substage feed, and raises :class:`_MinresTimeout` once the wall-clock
    budget is exhausted - so a multi-million-variable iterative solve reports
    progress instead of appearing frozen, and can never hang indefinitely."""

    def __init__(self, label: str, budget_s: float) -> None:
        self._label = label
        self._budget_s = budget_s
        self._t0 = time.monotonic()
        self.iterations = 0
        self.last_x: np.ndarray | None = None

    def __call__(self, xk: np.ndarray) -> None:
        self.iterations += 1
        self.last_x = xk
        elapsed = time.monotonic() - self._t0
        if self.iterations % _MINRES_PROGRESS_EVERY == 0:
            log.info(
                "MINRES (%s) fallback: iteration %d, elapsed %.0fs.",
                self._label, self.iterations, elapsed,
            )
        if elapsed > self._budget_s:
            raise _MinresTimeout()


# Persistent symmetric-indefinite PARDISO solver + a fingerprint of the matrix
# it currently holds factorised. Keeping the factorisation alive between
# solve() calls lets a re-solve whose stiffness matrix is unchanged - e.g. the
# GUI editor loop where only sink-current / source-voltage magnitudes change
# (those touch only the RHS, never L) - skip the ~seconds-to-minutes
# factorisation and run just the fast solve phase. The lock serialises access
# (solves never overlap in practice, but a shared factorisation must not be
# entered concurrently). ``free_pardiso_cache`` drops it; the GUI also calls
# that on cancel so a solve hard-killed mid-factorisation can never leave a
# corrupt factorisation to be reused.
_sym_solver = None
_sym_fingerprint: str | None = None
# The upper-triangular PARDISO input matrix that matches the cached
# factorisation. Cached so a value-only re-solve (identical matrix) reuses it
# instead of rebuilding triu(L)+setdiag+sort_indices - the pypardiso solve
# phase still needs a matrix argument, and it must be the one that was
# factorised.
_sym_M: "scipy.sparse.csr_matrix | None" = None
_sym_solver_lock = threading.Lock()
# At most one native factorisation stays cached, of either type. Unsymmetric
# solves take exclusive ownership while working. A cache clear during that
# time must prevent the old solver from being put back.
_unsym_cache: "_HeldUnsymFactor | None" = None
_pardiso_generation = 0
_UNSYM_SMALL_BYTES = 1 << 30
_UNSYM_CACHE_BYTES = 2 << 30
# A load's adjoint depends on its terminals and matrix. Per-rail fields
# also depend on the relative currents. Retain one verified batch and never a
# multi-batch or very large solve. Keep the exact fields that feed the
# solution object, never a writable reference exposed by a previous result.
_ADJOINT_SMALL_BYTES = 64 << 20
_ADJOINT_CACHE_BYTES = 128 << 20
_AdjointRhs = tuple[tuple[int, float], ...]
_AdjointField = tuple[list[np.ndarray | None], np.ndarray]
_AdjointFields = tuple[_AdjointField, ...]
# Allow for the array object and its list slot even when a mesh is trimmed.
_ADJOINT_MESH_OVERHEAD = 128
_adjoint_cache: tuple[tuple, _AdjointFields] | None = None


class _MatrixStorage(bytes):
    """Immutable compact backing for one private DC matrix buffer.

    Both factorisation and sensitivity lookup need the entire matrix key.
    A read-only *view* alone would not be enough to reuse a digest, since
    another view could still change its underlying storage.
    """

    @cached_property
    def digest(self) -> bytes:
        return hashlib.sha256(self).digest()


def _csr_fingerprint(m: "scipy.sparse.csr_matrix | scipy.sparse.csc_matrix") -> str:
    """Key a CSR or CSC factorisation on every entry of the actual matrix.

    A strided sample can miss a single changed resistor. A small residual for
    one right-hand side then says nothing about the next load's adjoint.
    Hash contiguous buffers in place, without building a second matrix.
    """
    h = hashlib.sha256()
    h.update(m.format.encode("ascii"))
    h.update(np.asarray((*m.shape, m.nnz), dtype=np.int64).tobytes())
    for buf in (m.indptr, m.indices, m.data):
        h.update(buf.dtype.str.encode("ascii"))
        storage = buf.base
        if (isinstance(storage, _MatrixStorage) and buf.flags.c_contiguous
                and buf.nbytes == len(storage)):
            h.update(storage.digest)
        else:
            h.update(hashlib.sha256(np.ascontiguousarray(buf)).digest())
    return h.hexdigest()


def _drop_gpu_cache(*, force: bool = False) -> None:
    # Do not import anything CUDA-related for the default CPU solver.
    gpu = sys.modules.get("fypa._cudss")
    if gpu is not None:
        try:
            gpu.close(force=force)
        except Exception as exc:
            log.warning("Could not release optional CUDA resources (%s)", exc)


def free_pardiso_cache() -> None:
    """Release the cached factorisation, solver and adjoints, and the board
    thermal model kept between electro-thermal solves.

    Bounds resident memory (a large factorisation can be gigabytes) and, called
    on solve-cancel, guarantees a solve that was hard-killed mid-factorisation
    can't leave an inconsistent factorisation for the next solve to reuse. The
    next solve simply re-factorises from scratch."""
    _drop_gpu_cache()
    _free_cpu_factors()
    _low_rank_failed.clear()
    # Not imported for a solve that never ran the board thermal model.
    board_model = sys.modules.get("pdnsolver.thermal")
    if board_model is not None:
        board_model.free_board_cache()


def _free_cpu_factors():
    global _sym_solver, _sym_fingerprint, _sym_M, _adjoint_cache
    global _unsym_cache, _pardiso_generation, _low_rank_cache
    with _sym_solver_lock:
        _pardiso_generation += 1
        _adjoint_cache = None
        _low_rank_cache = None
        unsym, _unsym_cache = _unsym_cache, None
        solver, _sym_solver, _sym_fingerprint, _sym_M = (
            _sym_solver, None, None, None)
    if unsym is not None:
        unsym.free()
    if solver is not None:
        try:
            solver.free_memory(everything=True)
        except Exception:  # pragma: no cover - best effort
            pass


# --- Cached mesh + Laplacian assembly ---------------------------------------
# A current edit can reuse both the mesh and its Laplacian. Temperature
# or copper thickness can change the sheet conductances without moving
# any boundaries or terminals. Then reuse only the geometry and rebuild
# the numeric entries from the original triangles.
#
# Always bind the current circuit to its vertices and compute its stamps
# and RHS. Reusing the final sparse matrix requires a separate check of
# every stamp and the vertex remap, below.
@dataclass(frozen=True)
class _MeshKey:
    topology: bytes
    conductances: bytes


@dataclass
class _MeshAssembly:
    fingerprint: _MeshKey
    meshes: list
    mesh_index_to_layer_index: list
    disconnected_meshes_by_layer: list
    vindex: "VertexIndexer"
    mesh_rows: np.ndarray
    mesh_cols: np.ndarray
    mesh_vals: np.ndarray
    # Per-layer KDTree over non-orphan mesh vertices + the parallel global-index
    # array. A pure function of (meshes, mesh_index_to_layer_index) - the same
    # geometry inputs the meshes/Laplacian are cached on - so it's reused on a
    # value-only re-solve instead of rebuilding a scipy.spatial.KDTree over
    # every vertex on every layer (1-3 s on a multi-million-vertex board).
    layer_to_kdtree: "dict[int, scipy.spatial.KDTree]"
    layer_to_globals: "dict[int, np.ndarray]"
    live_network_indices: tuple[int, ...]
    pad_members: dict = field(default_factory=dict)
    dc_matrix: tuple[tuple, scipy.sparse.csc_matrix] | None = None
    attachments: _Attachments | None = None
    # Triangles across thin copper where the triangle budget made the mesher
    # use fewer than it wanted; 0 when it did not. Kept with the mesh so a
    # value-only re-solve reports it too.
    thin_copper_across: float = 0.0


_mesh_assembly_cache: "_MeshAssembly | None" = None
_mesh_assembly_lock = threading.Lock()


def _lookup_mesh_assembly(fingerprint: _MeshKey) -> _MeshAssembly | None:
    """Return a compatible mesh. Check the full key before using its values."""
    global _mesh_assembly_cache
    with _mesh_assembly_lock:
        previous = _mesh_assembly_cache
    if previous is not None and previous.fingerprint == fingerprint:
        return previous  # A warm solve can still use its last low-memory hit.

    # Match the large LU's 8 GiB headroom. Unknown availability reports zero.
    # Keep the previous board on roomy hosts in case the remesh fails.
    if _available_memory() >= 8 << 30:
        if previous is not None and previous.fingerprint.topology == fingerprint.topology:
            return previous
        return None
    with _mesh_assembly_lock:
        if _mesh_assembly_cache is not previous:
            return None  # A reset or replacement won the race with the probe.
        _mesh_assembly_cache = None

    # Drop the old CSC, mesh and trees outside the lock, then use the normal
    # CPU/GPU cleanup. Factors may remain even after a mesh-only cache clear.
    del previous
    free_pardiso_cache()
    return None


def _rebuild_laplacian(previous: _MeshAssembly, layers, fingerprint: _MeshKey) -> _MeshAssembly:
    """Reassemble in the same order as a new mesh. Never rescale rounded data."""
    global _mesh_assembly_cache
    conductances = [layers[i].conductance for i in previous.mesh_index_to_layer_index]
    rows, cols, values = process_mesh_laplace_operators(
        previous.meshes, conductances, previous.vindex)
    current = replace(previous, fingerprint=fingerprint, mesh_rows=rows,
                      mesh_cols=cols, mesh_vals=values, dc_matrix=None)
    with _mesh_assembly_lock:
        if _mesh_assembly_cache is previous:
            _mesh_assembly_cache = current
    return current


def free_mesh_assembly_cache() -> None:
    """Drop the cached mesh + Laplacian assembly (see :class:`_MeshAssembly`).

    Bounds resident memory - a large board's meshes + COO triples run to
    hundreds of megabytes - and, called on solve-cancel, guarantees a solve
    hard-killed mid-meshing can't leave a stale assembly for the next solve to
    reuse. It's pure data, so unlike the PARDISO factorisation there's no
    native resource to release; the next solve simply re-meshes."""
    global _mesh_assembly_cache, _layer_prefix
    with _mesh_assembly_lock:
        _mesh_assembly_cache = None
        _layer_prefix = None


def force_reset_caches_after_terminate() -> None:
    """Recover module cache state after a solve worker was hard-killed
    (``QThread.terminate()``) while it may have held ``_sym_solver_lock`` or
    ``_mesh_assembly_lock``.

    A ``threading.Lock`` held by a terminated thread is never released, so the
    ordinary ``free_pardiso_cache`` / ``free_mesh_assembly_cache`` helpers -
    which *acquire* those locks - would block the caller forever, and every
    subsequent solve would deadlock trying to take them. This drops both caches
    and rebinds the locks to FRESH objects *without acquiring* the (possibly
    orphaned) old ones.

    The native PARDISO factorisation is not actively freed here: the killed
    worker may have been mid-factorisation, and calling ``free_memory`` on a
    half-built native object can crash. We simply drop the Python reference
    (nulling the cache), so it can never be reused; its native arena leaks until
    process exit, the same bounded leak ``_abort_solve_worker`` already accepts
    for a force-killed solve.

    Only safe once the worker is confirmed dead - no live thread may be inside a
    solve - which is exactly the post-``terminate()`` cancel path."""
    global _sym_solver, _sym_fingerprint, _sym_M, _sym_solver_lock, _adjoint_cache
    global _unsym_cache, _pardiso_generation, _low_rank_cache
    global _mesh_assembly_cache, _mesh_assembly_lock, _layer_prefix
    _layer_prefix = None
    _drop_gpu_cache(force=True)
    board_model = sys.modules.get("pdnsolver.thermal")
    if board_model is not None:
        board_model.forget_board_cache()
    _pardiso_generation += 1
    _unsym_cache = None
    _low_rank_cache = None
    _low_rank_failed.clear()
    _sym_solver = None
    _sym_fingerprint = None
    _sym_M = None
    _adjoint_cache = None
    _mesh_assembly_cache = None
    _sym_solver_lock = threading.Lock()
    _mesh_assembly_lock = threading.Lock()


# A digest state only, not the layers or their outlines. A warm GUI solve
# can hold the same immutable Shapely shapes across new Layer instances.
_layer_prefix: tuple | None = None


def _mesh_layer_prefix(layers, mesher_config, mesh_disconnected):
    """Copy the exact hash state after the layers, before any connections."""
    global _layer_prefix
    mode = b"D" if mesh_disconnected else b"C"
    config = repr(mesher_config).encode("utf-8")
    key = (mode, config, len(layers))
    saved = _layer_prefix
    if saved is not None and saved[0] == key and all(
            layer.shape is not None and ref() is layer.shape
            for ref, layer in zip(saved[1], layers, strict=True)):
        return saved[2].copy()

    h = hashlib.sha1()
    h.update(mode)
    h.update(config)
    h.update(len(layers).to_bytes(8, "little"))
    for layer in layers:
        h.update(b"\x00L")
        h.update(np.float64(shapely.get_precision(layer.shape)).tobytes())
        h.update(shapely.to_wkb(layer.shape))
    if len(layers) <= 4096 and len(config) <= 4096:
        refs = tuple(weakref.ref(layer.shape) for layer in layers)
        _layer_prefix = key, refs, h.copy()
    return h


def _mesh_assembly_fingerprint(
    prob: "problem.Problem",
    mesher_config,
    connected_layer_mesh_pairs: "set[tuple[int, int]] | None" = None,
    *,
    mesh_disconnected: bool = False,
) -> _MeshKey:
    """Separate the ordered sheet conductances from the mesh inputs.
    The topology digest covers the mesher config, layer geometry, every
    connection's seed geometry (layer, point, pad region) in the exact order
    the mesher consumes them, and the grouping and roots of the connectivity
    graph. Source/sink magnitudes and node identity are excluded.

    Each network connects all copper polygons touched by its connections.
    A source makes all of them roots. Network boundaries and source flags
    plus ordered seed geometry therefore determine both the connected set
    and the live network indices before doing any point-in-polygon work.
    Callers with an explicit selection can also hash that selection.

    Record the precision grid separately because WKB only records the
    coordinates. A precision change can affect intersection and buffer
    results even when every coordinate has stayed the same."""
    h = _mesh_layer_prefix(prob.layers, mesher_config, mesh_disconnected)
    layer_to_index = {id(layer): i for i, layer in enumerate(prob.layers)}
    # Connections in mesher-consumption order (networks, then each network's
    # connections) - the same order generate_meshes_for_problem collects seed
    # points in, so the hash tracks exactly what perturbs the mesh.
    h.update(len(prob.networks).to_bytes(8, "little"))
    h.update(np.fromiter(
        (2 * len(net.connections) + net.has_source for net in prob.networks),
        dtype=np.int64, count=len(prob.networks)))
    conns = [c for net in prob.networks for c in net.connections]
    h.update(b"\x00C")
    h.update(len(conns).to_bytes(8, "little"))
    # Batch the scalar GEOS calls. A via through many layers can contribute
    # dozens of references to one immutable drill patch. Serialise each
    # distinct object once in this call, but hash its *content* in every
    # position, even if a later rebuild no longer shares objects.
    h.update(np.fromiter(
        (layer_to_index[id(c.layer)] if c.layer is not None else -1 for c in conns),
        dtype=np.int64, count=len(conns)))
    locations = np.asarray([c.point for c in conns], dtype=object)
    points = shapely.get_coordinates(locations)
    if len(points) != len(conns):
        raise ValueError("Every connection requires a non-empty point")
    h.update(points)
    h.update(shapely.get_precision(locations))
    h.update(bytes(0 if c.region is None else 1 if not c.barrel
                   else 3 if c.hollow else 2 for c in conns))
    patches = {id(c.region): c.region for c in conns if c.region is not None}
    if patches:
        shapes = np.asarray(list(patches.values()), dtype=object)
        digests = {
            key: hashlib.sha1(wkb).digest() + grid.tobytes()
            for key, wkb, grid in zip(patches, shapely.to_wkb(shapes), shapely.get_precision(shapes))
        }
        for c in conns:
            if c.region is not None:
                h.update(digests[id(c.region)])
    # Which (layer, geom) pairs are meshed - sorted for order-independence.
    if connected_layer_mesh_pairs is not None:
        h.update(b"\x00M")
        h.update(np.asarray(sorted(connected_layer_mesh_pairs), dtype=np.int64))
    sheets = np.fromiter((layer.conductance for layer in prob.layers),
                         dtype=np.float64, count=len(prob.layers))
    return _MeshKey(h.digest(), sheets.tobytes())


def _same_sparsity(a: "scipy.sparse.csr_matrix",
                   b: "scipy.sparse.csr_matrix") -> bool:
    """True when two canonical (sorted, no duplicates) CSR matrices store
    exactly the same positions, whatever their values. Exact, not sampled:
    a numeric refactorisation on a mismatched pattern would factorise the
    wrong matrix."""
    return (a.shape == b.shape and a.nnz == b.nnz
            and np.array_equal(a.indptr, b.indptr)
            and np.array_equal(a.indices, b.indices))


def _pardiso_refactor_numeric(solver, M: "scipy.sparse.csr_matrix") -> None:
    """Refactorise ``M`` numerically (PARDISO phase 22), reusing the
    ordering and symbolic analysis ``solver`` already holds for a matrix
    with ``M``'s sparsity pattern.

    The analysis is most of a factorisation's cost, and for the
    symmetric-indefinite type it depends only on the pattern (MKL's defaults
    leave scaling and weighted matching off for ``mtype=-2``), so the factor
    is the same as a fresh ``factorize(M)`` would give. The caller tracks
    the exact matrix and runs phase 33 directly after the refactorisation."""
    solver._check_A(M)  # sorts indices, sets the CSR/CSC transpose flag
    solver.set_phase(22)
    solver._call_pardiso(M, np.zeros((M.shape[0], 1)))
    solver.remove_stored_factorization()


# MKL solves one right-hand side with its parallel algorithm, and a block of
# several by giving each thread whole columns to solve serially. A block
# therefore costs two to four single solves before its first column is done.
# Measured on 520,000 and 747,000 unknowns with eight threads: symmetric
# 0.09 to 0.11 s for one and 0.23 to 0.29 s for two; unsymmetric 0.12 s for
# one, 0.54 to 0.64 s for two and 1.0 to 1.3 s for twelve. Up to these many
# columns are solved one call each.
_SINGLE_SOLVE_MAX_SYM: int = 3
_SINGLE_SOLVE_MAX_UNSYM: int = 6


def _solve_factored(solver, A: "scipy.sparse.csr_matrix", r: np.ndarray,
                    *, transpose: bool = False) -> np.ndarray:
    """Run phase 33 on the same checked CSR matrix used in phase 12 or 13.

    pypardiso.solve would hash the matrix again and its _check_A resets
    iparm[11] for CSR. Set the transpose *after* factorisation, when MKL has
    initialised its defaults. pypardiso numbers iparms from one.
    """
    b = solver._check_b(A, r)
    solver.set_phase(33)
    solver.set_iparm(12, 2 if transpose else 0)
    try:
        if b.ndim == 2 and 1 < b.shape[1] <= (
                _SINGLE_SOLVE_MAX_SYM if solver.mtype in (-2, 2)
                else _SINGLE_SOLVE_MAX_UNSYM):
            out = np.empty_like(b)
            for j in range(b.shape[1]):
                out[:, j] = solver._call_pardiso(A, b[:, j])
            return out
        return solver._call_pardiso(A, b)
    finally:
        solver.set_iparm(12, 0)
        solver.set_phase(13)


def _pardiso_upper(L_csc: "scipy.sparse.csc_matrix") -> "scipy.sparse.csr_matrix":
    """Extract a sorted upper CSR with a structural diagonal in every row."""
    # An older optional extension can still accelerate the FEM kernels.
    upper = getattr(_native, "upper_csr", None)
    if upper is not None and L_csc.format == "csc" and L_csc.shape[0] == L_csc.shape[1]:
        arrays = upper(L_csc.indptr, L_csc.indices, L_csc.data)
        if arrays is not NotImplemented:
            return scipy.sparse.csr_matrix(arrays, shape=L_csc.shape, copy=False)
    M = scipy.sparse.triu(L_csc, format="csr")
    M.setdiag(M.diagonal())
    M.sort_indices()
    return M


def _check_pardiso_size(matrix) -> None:
    """The Python wrapper passes one-based signed 32-bit indices to MKL."""
    limit = 2**31 - 1
    if matrix.shape[0] > limit or matrix.nnz >= limit:
        raise OverflowError("Matrix is too large for 32-bit PARDISO indices")


def _pardiso_solve_sym(
    L_csc: "scipy.sparse.csc_matrix", r: np.ndarray, fp: str | None = None,
) -> np.ndarray:
    """Symmetric-indefinite PARDISO solve (mtype -2), reusing the factorisation
    across identical-matrix re-solves.

    PARDISO factorises only the upper triangle here - markedly faster than
    the unsymmetric factorisation. Two requirements: it must be given just
    ``triu(L)`` (the full matrix crashes MKL), and the diagonal must be
    structurally complete - the MNA Lagrange rows (ground node, voltage
    sources) carry no diagonal entry, which PARDISO rejects as "input
    inconsistent", so the diagonal is materialised (missing entries become
    explicit zeros, numerically a no-op).

    A module-level solver is kept alive and re-factorised only when the matrix
    fingerprint changes; when it hasn't (a value-only re-solve), pypardiso runs
    the solve phase alone. When the values changed but the upper triangle's
    sparsity pattern is exactly the one already analysed - every
    electro-thermal iteration, or an edit to a lumped element's value - only
    the numeric factorisation is redone (:func:`_pardiso_refactor_numeric`),
    reusing the fill-reducing ordering and symbolic analysis. On any error the
    cache is dropped and the exception re-raised so :func:`_solve_robust`
    falls back - and a stale/garbage result from a reused factorisation is
    caught anyway by that function's residual check. ``size_limit_storage=0``
    makes pypardiso store only a hash of the factorised matrix (not a full
    copy), keeping resident memory down."""
    # Fingerprint L_csc directly rather than the derived triu matrix. L_csc is
    # already canonical (coo→tocsc sorts indices and sums duplicates), so its
    # hash changes iff the matrix does - and on a value-only re-solve (identical
    # matrix) this lets us skip rebuilding triu(L)+setdiag+sort_indices entirely
    # (hundreds of MB of extraction + a full index sort on a ~40M-nnz board) and
    # reuse the cached upper-triangular input instead.
    global _sym_solver, _sym_fingerprint, _sym_M, _unsym_cache, _low_rank_cache
    if fp is None:
        fp = _csr_fingerprint(L_csc)
    with _sym_solver_lock:
        if _unsym_cache is not None:
            _unsym_cache.free()
            _unsym_cache = None
        if _sym_solver is None:
            _sym_solver = _pypardiso.PyPardisoSolver(
                mtype=-2, size_limit_storage=0)
            _sym_fingerprint = None
            _sym_M = None
        try:
            if fp != _sym_fingerprint or _sym_M is None:
                # Solutions kept for the previous factor's matrix are stale.
                _low_rank_cache = None
                # First solve, or the matrix changed: build the upper-triangular
                # PARDISO input (the full matrix crashes MKL; the diagonal must
                # be structurally complete - missing Lagrange-row entries become
                # explicit zeros) and analyse + factorise once.
                M = _pardiso_upper(L_csc)
                _check_pardiso_size(M)
                if _sym_M is not None and _same_sparsity(M, _sym_M):
                    # Same pattern, new values: the held ordering and
                    # symbolic analysis still apply, so refactorise only.
                    try:
                        _pardiso_refactor_numeric(_sym_solver, M)
                    except Exception as e:
                        log.debug("PARDISO numeric refactorisation failed "
                                  "(%s) - analysing afresh.", e)
                        _sym_solver.factorize(M)
                else:
                    _sym_solver.factorize(M)
                _sym_fingerprint = fp
                _sym_M = M
            return _solve_factored(_sym_solver, _sym_M, r)
        except BaseException:
            try:
                _sym_solver.free_memory(everything=True)
            except Exception:
                pass
            _sym_solver = None
            _sym_fingerprint = None
            _sym_M = None
            _low_rank_cache = None
            raise


# --- One symmetric factor for an unsymmetric system -------------------------
# A regulator's input draw and a remote-sensed source's constraint row are
# the only unsymmetric stamps. Each is one rank-one term u·wᵀ, so the system
# is L = S + U·Wᵀ with S the symmetric circuit (no input draw, every source
# sensing its own output pins) and k = the number of terms. The Woodbury
# identity then needs only S's factor:
#
#     L⁻¹ b = y - Z_u·C⁻¹·(Wᵀ y),   y = S⁻¹ b,  Z_u = S⁻¹ U,  C = I + Wᵀ Z_u
#     L⁻ᵀ g = y - Z_w·C⁻ᵀ·(Uᵀ y),   y = S⁻¹ g,  Z_w = S⁻¹ W,  Cᵀ = I + Uᵀ Z_w
#
# The symmetric factor has half the entries of the LU, keeps its analysis
# across value edits and thermal iterations, and serves forward and
# transposed solves alike. U and W are combinations of a few fixed sparse
# vectors ("atoms": a node pair e_a - e_b, or one unknown e_i) whose
# coefficients carry the gains, so S⁻¹ of the atoms is solved once per
# factor and a gain edit costs no sparse solve at all.
#
# 0 turns the reformulation off (PDNSOLVER_LOW_RANK_MAX): the system then
# takes the unsymmetric LU as before. Above the limit the extra solves per
# factor cost more than the symmetric factor saves.
try:
    _LOW_RANK_MAX: int = max(0, int(os.environ.get("PDNSOLVER_LOW_RANK_MAX", 8)))
except (TypeError, ValueError):
    _LOW_RANK_MAX = 8
_LOW_RANK_METHOD = "pardiso-sym+lr"
_LOW_RANK_CACHE_BYTES = 256 << 20
# Systems the symmetric route failed for, so a repeat solve of the same
# near-singular board goes straight to the unsymmetric factorisation instead
# of factorising and correcting again first. Keyed by the symmetric part and
# the terms; a few recent ones only.
_low_rank_failed: "collections.OrderedDict[tuple[str, bytes], None]" = collections.OrderedDict()
_LOW_RANK_FAILED_MAX = 8
# Solutions for the matrix the symmetric solver holds, cleared with it:
# {"fp": fingerprint of S, "u" / "w": (atoms, S⁻¹·atoms),
#  "rhs": (digest of one right-hand side, S⁻¹·rhs)}.
_low_rank_cache: dict | None = None


def _atom_matrix(atoms: tuple, m: int) -> "scipy.sparse.csc_matrix":
    """Sparse vectors as the columns of an ``m`` × ``len(atoms)`` matrix."""
    rows = [i for atom in atoms for i, _ in atom]
    vals = [w for atom in atoms for _, w in atom]
    ptr = np.cumsum([0] + [len(atom) for atom in atoms])
    return scipy.sparse.csc_matrix(
        (np.asarray(vals, dtype=DTYPE), np.asarray(rows, dtype=np.int64), ptr),
        shape=(m, len(atoms)))


class _LowRank:
    """The unsymmetric part of an MNA system: ``L = S + U·Wᵀ``.

    Atoms are sparse vectors on the solved (contracted) system as sorted
    ``(row, weight)`` tuples. ``cu`` (U atoms × k) and ``cw`` (W atoms × k)
    give U and W as combinations of them. Build with :meth:`build` from the
    terms :func:`stamp_network_into_system` records.
    """

    def __init__(self, u_atoms: tuple, w_atoms: tuple, cu: np.ndarray,
                 cw: np.ndarray, m: int):
        self.atoms = {"u": u_atoms, "w": w_atoms}
        self.cu = cu
        self.cw = cw
        self.m = int(m)
        self.Au = _atom_matrix(u_atoms, self.m)
        self.Aw = _atom_matrix(w_atoms, self.m)

    @property
    def rank(self) -> int:
        return self.cu.shape[1]

    @cached_property
    def digest(self) -> bytes:
        h = hashlib.sha256(repr(self.atoms).encode("ascii"))
        h.update(np.ascontiguousarray(self.cu))
        h.update(np.ascontiguousarray(self.cw))
        return h.digest()

    @classmethod
    def build(cls, terms: list, inverse: np.ndarray | None, m: int) -> "_LowRank | None":
        """Map the recorded terms onto the contracted system. A term whose
        u or w vanishes there (both ends of a draw on one pad) is dropped.
        Returns ``None`` when nothing is left: the system is symmetric."""
        def reduce(atom) -> tuple:
            acc: dict[int, float] = {}
            for i, weight in atom:
                j = int(inverse[i]) if inverse is not None else int(i)
                acc[j] = acc.get(j, 0.0) + weight
            return tuple(sorted((j, w) for j, w in acc.items() if w != 0.0))

        def side(parts) -> dict[tuple, float]:
            out: dict[tuple, float] = {}
            for coeff, atom in parts:
                key = reduce(atom)
                if key and coeff != 0.0:
                    out[key] = out.get(key, 0.0) + float(coeff)
            return {key: c for key, c in out.items() if c != 0.0}

        kept = [(u, w) for u, w in ((side(u), side(w)) for u, w in terms) if u and w]
        if not kept:
            return None
        index_u: dict[tuple, int] = {}
        index_w: dict[tuple, int] = {}
        for u, w in kept:
            for key in u:
                index_u.setdefault(key, len(index_u))
            for key in w:
                index_w.setdefault(key, len(index_w))
        cu = np.zeros((len(index_u), len(kept)), dtype=DTYPE)
        cw = np.zeros((len(index_w), len(kept)), dtype=DTYPE)
        for k, (u, w) in enumerate(kept):
            for key, c in u.items():
                cu[index_u[key], k] = c
            for key, c in w.items():
                cw[index_w[key], k] = c
        return cls(tuple(index_u), tuple(index_w), cu, cw, m)

    def full_matrix(self, S: "scipy.sparse.csc_matrix") -> "scipy.sparse.csc_matrix":
        """The assembled unsymmetric system, for the fallbacks that need it."""
        core = scipy.sparse.csr_matrix(self.cu @ self.cw.T)
        full = (S + self.Au @ core @ self.Aw.T).tocsc()
        full.sum_duplicates()
        full.sort_indices()
        return full

    def apply(self, S, X: np.ndarray, *, transpose: bool = False) -> np.ndarray:
        """``L @ X`` (or ``Lᵀ @ X``) without assembling L."""
        if transpose:
            out = S.T @ X
            out += self.Aw @ (self.cw @ (self.cu.T @ (self.Au.T @ X)))
        else:
            out = S @ X
            out += self.Au @ (self.cu @ (self.cw.T @ (self.Aw.T @ X)))
        return out

    def _base(self, S, B: np.ndarray, fp: str, digest: bytes | None, side: str,
              ) -> tuple[np.ndarray, np.ndarray]:
        """``S⁻¹·atoms`` for one side and ``S⁻¹·B``, cached where it holds.

        A forward solve needs the U atoms, a transposed one the W atoms.
        ``digest`` names a single right-hand side worth keeping (a gain or
        diode iteration solves the same one again). ``None`` keeps nothing.
        """
        global _low_rank_cache
        atoms = self.atoms[side]
        with _sym_solver_lock:
            entry = _low_rank_cache
            generation = _pardiso_generation
        if entry is not None and entry["fp"] != fp:
            entry = None
        Z = Y = None
        if entry is not None:
            hit = entry.get(side)
            if hit is not None and hit[0] == atoms:
                Z = hit[1]
            hit = entry.get("rhs")
            if digest is not None and hit is not None and hit[0] == digest:
                Y = hit[1]
        if Z is not None and Y is not None:
            return Z, Y
        fresh = Z is None
        block = B.reshape(self.m, -1)
        dense = (self.Au if side == "u" else self.Aw).toarray(order="F")
        if Y is not None:
            rhs = dense
        elif fresh:
            rhs = np.asfortranarray(np.hstack((block, dense)))
        else:
            rhs = block  # PARDISO takes a column-major block as it is.
        out = np.asarray(_pardiso_solve_sym(S, rhs, fp=fp),
                         dtype=DTYPE).reshape(rhs.shape)
        if fresh:
            n_b = rhs.shape[1] - len(atoms)
            # Column-major and private: each atom's solution is contiguous
            # and the right-hand sides' block is not kept alive with it.
            Z = np.asfortranarray(out[:, n_b:])
            Z.flags.writeable = False
            out = np.ascontiguousarray(out[:, :n_b])
        new = Y is None
        if new:
            Y = out.reshape(B.shape)
        update = dict(entry) if entry is not None else {"fp": fp}
        if fresh:
            update[side] = atoms, Z
        if new and digest is not None:
            Y.flags.writeable = False
            update["rhs"] = digest, Y
        elif not fresh:
            return Z, Y  # Nothing new to keep.
        size = sum(update[key][1].nbytes for key in ("u", "w", "rhs") if key in update)
        if size <= _LOW_RANK_CACHE_BYTES and _available_memory() >= 2 << 30:
            with _sym_solver_lock:
                if _pardiso_generation == generation and _sym_fingerprint == fp:
                    _low_rank_cache = update
        return Z, Y

    @staticmethod
    def _factor(cap: np.ndarray) -> tuple:
        cap[np.diag_indices_from(cap)] += 1.0
        if not np.all(np.isfinite(cap)):
            raise np.linalg.LinAlgError("non-finite capacitance matrix")
        return scipy.linalg.lu_factor(cap, check_finite=False)

    def solve(self, S, r: np.ndarray, fp: str, *, remember: bool = True) -> np.ndarray:
        """``x`` with ``(S + U·Wᵀ)·x = r`` for one right-hand side."""
        digest = hashlib.sha256(np.ascontiguousarray(r)).digest() if remember else None
        Z, y = self._base(S, r, fp, digest, "u")
        zu = Z @ self.cu
        lu = self._factor(self.cw.T @ (self.Aw.T @ zu))  # C = I + Wᵀ·Z_u
        t = scipy.linalg.lu_solve(lu, self.cw.T @ (self.Aw.T @ y), check_finite=False)
        return y - zu @ t

    def solve_transposed(self, S, G: np.ndarray, fp: str) -> np.ndarray:
        """``Λ`` with ``(S + U·Wᵀ)ᵀ·Λ = G``, every column of ``G`` at once."""
        Z, Y = self._base(S, G, fp, None, "w")
        zw = Z @ self.cw
        lu = self._factor(self.cu.T @ (self.Au.T @ zw))  # Cᵀ = I + Uᵀ·Z_w
        t = scipy.linalg.lu_solve(lu, self.cu.T @ (self.Au.T @ Y), check_finite=False)
        Y -= zw @ t
        return Y


def _solve_low_rank(S: "scipy.sparse.csc_matrix", r: np.ndarray, low_rank: _LowRank,
                    ) -> tuple[np.ndarray, float] | None:
    """Solve the unsymmetric system through its symmetric part, or ``None``.

    The answer is checked against the original equations like every other
    direct solve. One refinement step recovers digits the correction can
    lose to cancellation. Still above tolerance (or a singular symmetric
    part or correction) hands the system back for the unsymmetric LU, and
    the same system later goes there directly (``_low_rank_failed``).
    """
    tol = max(_DIRECT_SOLVE_ABS_TOL_FLOOR,
              _DIRECT_SOLVE_REL_TOL * float(np.linalg.norm(r)))
    fp = _csr_fingerprint(S)
    failed_key = (fp, low_rank.digest)
    if failed_key in _low_rank_failed:
        log.info("Symmetric factor with rank-%d correction failed for this system "
                 "before - using the unsymmetric factorisation.", low_rank.rank)
        return None
    try:
        _configure_mkl_threads()
        x = low_rank.solve(S, r, fp)
        defect = r - low_rank.apply(S, x)
        norm = float(np.linalg.norm(defect))
        if not norm <= tol:
            x = x + low_rank.solve(S, defect, fp, remember=False)
            norm = float(np.linalg.norm(r - low_rank.apply(S, x)))
        if norm <= tol:
            log.debug("Symmetric factor with rank-%d correction: residual=%.4g "
                      "(<= tol=%.4g) - good.", low_rank.rank, norm, tol)
            return x, norm
        log.warning("Symmetric factor with rank-%d correction returned "
                    "residual=%.4g (> tol=%.4g) - using the unsymmetric "
                    "factorisation.", low_rank.rank, norm, tol)
    except Exception as e:
        log.warning("Symmetric factor with rank-%d correction raised (%s) - "
                    "using the unsymmetric factorisation.", low_rank.rank, e)
    _low_rank_failed[failed_key] = None
    while len(_low_rank_failed) > _LOW_RANK_FAILED_MAX:
        _low_rank_failed.popitem(last=False)
    return None


def _pardiso_solve_unsym(
    L_csc: "scipy.sparse.csc_matrix", r: np.ndarray,
) -> np.ndarray:
    """Unsymmetric PARDISO solve (full pivoting), freeing the factorisation
    immediately.

    Use for thermal iterations, standalone adjoints and direct-solve retries.
    Avoid the convenience ``_pypardiso.spsolve``, whose module-global solver
    held the multi-GB LU for the process lifetime."""
    solver = _pypardiso.PyPardisoSolver()  # mtype 11: real unsymmetric
    try:
        # Feed CSR: pypardiso.spsolve does the same `A.tocsr()`, and passing a
        # CSC directly takes pypardiso's transposed-solve path, which returns
        # the wrong answer here.
        _check_pardiso_size(L_csc)
        return solver.solve(L_csc.tocsr(), r)
    finally:
        try:
            solver.free_memory(everything=True)
        except Exception:  # pragma: no cover - best effort
            pass


class _HeldUnsymFactor:
    """Hold a forward LU through its adjoint batches and eligible RHS edits.

    The first solve uses the regular phase 13. Each later batch uses phase
    33 on that LU, optionally transposed. New values on the same sparsity
    pattern (a resistance edit, a thermal iteration) are refactorised
    numerically on the analysis already held, see :meth:`refactor`.
    """

    def __init__(self, A_csr: "scipy.sparse.csr_matrix"):
        self.A = A_csr
        self._solver = None
        self.fingerprint: str | None = None
        self.generation = _pardiso_generation
        # True while the factor rests on an analysis made for other values.
        self.refactored = False

    def refactor(self, A_csr: "scipy.sparse.csr_matrix") -> bool:
        """Refactorise numerically for new values on the analysed pattern.

        The analysis is most of an unsymmetric factorisation. Unlike the
        symmetric type, MKL's unsymmetric defaults compute a scaling and a
        weighted matching from the *values* during analysis, so a factor
        refreshed here can be less accurate than a fresh one. The caller's
        residual check decides, and retries with a fresh analysis.
        """
        if self._solver is None or not _same_sparsity(A_csr, self.A):
            return False
        try:
            _pardiso_refactor_numeric(self._solver, A_csr)
        except Exception as e:
            log.debug("PARDISO numeric refactorisation failed (%s) - "
                      "analysing afresh.", e)
            return False
        self.A = A_csr
        self.refactored = True
        return True

    def solve(self, B: np.ndarray, *, transpose: bool = False) -> np.ndarray:
        if self._solver is None:
            if transpose:
                raise RuntimeError("The forward factorisation was released")
            _check_pardiso_size(self.A)
            self._solver = _pypardiso.PyPardisoSolver()
            return self._solver.solve(self.A, B)
        return _solve_factored(self._solver, self.A, B, transpose=transpose)

    def free(self) -> None:
        solver, self._solver = self._solver, None
        self.refactored = False
        if solver is None:
            return
        try:
            solver.free_memory(everything=True)
        except Exception:  # pragma: no cover - best effort
            pass


def _available_memory() -> int:
    """Conservative headroom for retaining an optional LU. Fail closed."""
    try:
        if sys.platform == "win32":
            # GlobalMemoryStatusEx reports both physical and commit limits.
            class MemoryStatus(ctypes.Structure):
                _fields_ = [
                    ("length", ctypes.c_uint32), ("load", ctypes.c_uint32),
                    ("total_phys", ctypes.c_uint64), ("avail_phys", ctypes.c_uint64),
                    ("total_page", ctypes.c_uint64), ("avail_page", ctypes.c_uint64),
                    ("total_virt", ctypes.c_uint64), ("avail_virt", ctypes.c_uint64),
                    ("avail_ext", ctypes.c_uint64),
                ]
            status = MemoryStatus()
            status.length = ctypes.sizeof(status)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return min(status.avail_phys, status.avail_page, status.avail_virt)
            return 0
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (AttributeError, OSError, ValueError):
        return 0


def _take_forward_factor(L_csc: "scipy.sparse.csc_matrix") -> _HeldUnsymFactor:
    """Borrow a matching LU exclusively. New values on the same pattern
    refactorise numerically. A changed pattern gets a fresh LU."""
    global _unsym_cache
    fp = _csr_fingerprint(L_csc)
    with _sym_solver_lock:
        held, _unsym_cache = _unsym_cache, None
        generation = _pardiso_generation
    if held is not None:
        if held.fingerprint == fp:
            log.info("Reusing unsymmetric PARDISO factors for an identical matrix")
            return held
        if held.refactor(L_csc.tocsr()):
            log.info("Reusing the unsymmetric PARDISO analysis for new values")
            held.fingerprint = fp
            held.generation = generation
            return held
        held.free()
    held = _HeldUnsymFactor(L_csc.tocsr())
    held.fingerprint = fp
    held.generation = generation
    return held


def _cache_forward_factor(held: _HeldUnsymFactor) -> bool:
    """Keep one successful LU when there is ample free RAM.

    oneMKL reports permanent symbolic and factor memory in KiB in zero-based
    iparm[15:17]. Include the CSR input, and leave at least four times that
    estimate and at least 2 GiB available. Above 1 GiB require 8 GiB free.
    Recheck when returning a borrowed factor, so a low-memory hit uses the
    existing factor once and then releases it without a second allocation.
    """
    global _unsym_cache
    if held._solver is None or held.fingerprint is None:
        return False
    try:
        symbolic, numeric = map(int, held._solver.iparm[15:17])
        if symbolic <= 0 or numeric <= 0:
            return False
        A = held.A
        size = ((symbolic + numeric) * 1024 + A.indptr.nbytes
                + A.indices.nbytes + A.data.nbytes)
        required = max(2 << 30, 4 * size) if size <= _UNSYM_SMALL_BYTES else 8 << 30
        if size > _UNSYM_CACHE_BYTES or _available_memory() < required:
            return False
    except (AttributeError, TypeError, ValueError, OverflowError):
        return False  # No reliable size estimate from this runtime.
    with _sym_solver_lock:
        if (_pardiso_generation != held.generation
                or _sym_solver is not None or _unsym_cache is not None):
            return False
        _unsym_cache = held
        return True


def _log_singular_diagnostic(
    L_csc: "scipy.sparse.csc_matrix",
    r: np.ndarray,
    v: np.ndarray,
    row_describer: Callable[[int], str],
) -> None:
    """Log the equations the failed direct solve left unsatisfied.

    The rows with the largest ``|L·v - r|`` are where the factorisation's
    small pivots landed - i.e. the variables spanning the matrix's
    near-null-space. Mapped back through ``row_describer`` to a copper
    (layer, net) slab and location, they localise the near-floating region
    that drove the matrix near-singular.
    """
    try:
        resid_vec = np.abs(np.asarray(L_csc @ v - r, dtype=DTYPE))
        k = int(min(_SINGULAR_DIAG_ROWS, resid_vec.size))
        if k <= 0:
            return
        worst = np.argpartition(resid_vec, -k)[-k:]
        worst = worst[np.argsort(resid_vec[worst])[::-1]]
        lines = [
            f"      |L·v-r|={resid_vec[i]:.4g}  ->  {row_describer(int(i))}"
            for i in worst
        ]
        log.warning(
            "Worst-residual equations from the failed direct solve (these "
            "localise the near-singular region - inspect this copper for a "
            "missing or barely-connected return path):\n%s",
            "\n".join(lines),
        )
    except Exception as e:  # diagnostic only - never break the solve
        log.debug("Singular-region diagnostic failed: %s", e)


def _solve_robust(
    L_csc: "scipy.sparse.csc_matrix",
    r: np.ndarray,
    symmetric: bool = False,
    row_describer: Callable[[int], str] | None = None,
    forward_factor: _HeldUnsymFactor | None = None,
) -> tuple[np.ndarray, str, int, float]:
    """Solve ``L_csc @ v = r`` with staged automatic fallback when the direct
    solve fails.

    Returns ``(v, method_used, iterations, residual_norm)``. ``method_used``
    is the solver that produced ``v``: ``"pardiso-sym"`` / ``"pardiso"`` (MKL
    PARDISO, symmetric-indefinite or unsymmetric), ``"superlu"`` (scipy's
    direct solver), ``"minres"`` / ``"minres+ridge"`` (Jacobi-preconditioned
    iterative, the latter with Tikhonov regularisation; ``"lgmres"`` /
    ``"lgmres+ridge"`` when the matrix is unsymmetric - MINRES requires
    symmetry), or
    ``"direct-best-effort"`` when nothing reaches tolerance and the least-bad
    direct solve is handed back. ``iterations`` is the iteration count for
    iterative methods (1 for direct), and ``residual_norm`` is ``||L·v - r||``
    against the original system - already needed for the fallback check, so
    it is handed back rather than recomputed by the caller.

    The MNA matrix assembled by this solver is **symmetric indefinite**:
    Laplacian + Resistor stamps contribute positive eigenvalues, and the
    VoltageSource and ground-constraint Lagrange rows contribute negative
    ones. A direct factorisation usually handles this without issue - but
    pathological topologies (small isolated meshes connected only by lumped
    elements, heavily fragmented power nets, weakly-coupled mesh components)
    push the matrix near-singular, at which point the factorisation gets
    small pivots and silently returns a solution with a huge residual. The
    Lagrange-multiplier rows (ground_node_current, VoltageSource currents)
    are particularly sensitive - they end up wildly wrong, propagating to
    nonsensical downstream voltages.

    Detection at every stage is the same check: the residual ``||L·v - r||``
    must fall below ``max(abs floor, rel_tol·||r||)``. Recovery is staged,
    cheapest first - a near-singular matrix can defeat one factorisation's
    pivoting but not another's, so a failed direct solve is retried with
    progressively more robust pivoting before the (slow) iterative fallback:

      1. PARDISO symmetric-indefinite (Bunch-Kaufman pivoting) - primary,
         when the matrix is symmetric and PARDISO is installed.
      2. PARDISO unsymmetric (full MKL pivoting) - stronger pivoting.
      3. SuperLU (partial pivoting) - skipped after PARDISO above
         ``_SUPERLU_RETRY_MAX_DOF``, where it cannot fit in memory.
      4. Jacobi-preconditioned MINRES, warm-started from the best direct
         solve and bounded by a wall-clock budget.
      5. MINRES with a Tikhonov ridge as a last resort.

    Each direct retry costs a few seconds - cheap insurance against a
    multi-minute MINRES run. The result returned is whichever candidate has
    the smallest residual, so a fallback never returns a worse answer than
    the direct solve it replaced. When ``row_describer`` is supplied and
    every direct solve fails, the worst-residual rows are logged through it
    to pinpoint the offending copper region.
    """
    r_norm = float(np.linalg.norm(r))
    # Tolerance: residual should be well below the RHS magnitude. 1e-6
    # is conservative - a well-conditioned direct solve gives ~1e-12.
    abs_tol = max(_DIRECT_SOLVE_ABS_TOL_FLOOR, _DIRECT_SOLVE_REL_TOL * r_norm)

    def _residual(vec: np.ndarray) -> float:
        return float(np.linalg.norm(L_csc @ vec - r))

    # --- Staged direct solve ---------------------------------------------
    # Build the attempt list cheapest/fastest first. Symmetric matrices get
    # the fast symmetric-indefinite PARDISO path as primary; the unsymmetric
    # PARDISO factorisation (stronger, full pivoting) and SuperLU follow as
    # progressively more robust retries. Each is checked by the same
    # residual test; the first that passes wins.
    attempts: list = []
    if _HAVE_PARDISO:
        _configure_mkl_threads()
        if symmetric:
            attempts.append(
                ("pardiso-sym", lambda: _pardiso_solve_sym(L_csc, r)))
        if forward_factor is not None:
            attempts.append(("pardiso", lambda: forward_factor.solve(r)))
            if getattr(forward_factor, "refactored", False):
                # The first attempt rests on scaling and matching computed
                # for earlier values. A miss frees it, so this one analyses
                # the present matrix afresh.
                attempts.append(("pardiso", lambda: forward_factor.solve(r)))
        else:
            attempts.append(("pardiso", lambda: _pardiso_solve_unsym(L_csc, r)))
    if not _HAVE_PARDISO or L_csc.shape[0] <= _SUPERLU_RETRY_MAX_DOF:
        attempts.append(
            ("superlu", lambda: scipy.sparse.linalg.spsolve(L_csc, r)))
    else:
        log.debug(
            "SuperLU retry disabled for this %d-DOF system (> %d, "
            "PDNSOLVER_SUPERLU_RETRY_MAX_DOF): its factorisation would not "
            "fit in memory.", L_csc.shape[0], _SUPERLU_RETRY_MAX_DOF)

    best_v: np.ndarray | None = None
    best_res = math.inf
    best_method = "none"
    for label, run in attempts:
        try:
            # catch_warnings changes process-wide filters on Python 3.12.
            # Leave the caller's warning policy intact during native solves.
            v = run()
        except Exception as e:
            if label == "pardiso" and forward_factor is not None:
                forward_factor.free()
            log.warning("Direct solve (%s) raised (%s) - trying next method.",
                        label, e)
            continue
        residual_norm = _residual(v)
        if residual_norm <= abs_tol:
            log.debug(
                "Direct solve (%s): residual=%.4g (<= tol=%.4g, ||r||=%.4g) "
                "- good.", label, residual_norm, abs_tol, r_norm,
            )
            return v, label, 1, residual_norm
        if label == "pardiso" and forward_factor is not None:
            # A failed LU can be several GB. Release it before SuperLU tries.
            forward_factor.free()
        log.warning(
            "Direct solve (%s) returned residual=%.4g (> tol=%.4g, "
            "||r||=%.4g) - near-singular, trying a more robust method.",
            label, residual_norm, abs_tol, r_norm,
        )
        if residual_norm < best_res:
            best_v, best_res, best_method = v, residual_norm, label

    # --- Every direct solve failed ---------------------------------------
    log.warning(
        "All direct solves failed (best was %s, residual=%.4g >> tol=%.4g, "
        "||r||=%.4g). The matrix is near-singular - the factorisation has "
        "small pivots and the solution doesn't satisfy L·v=r. This is "
        "usually caused by a near-floating copper region: an isolated mesh "
        "connected only via lumped elements, or a fragmented power net with "
        "a barely-there return path. Note the matrix depends only on the "
        "board topology, not on the source/sink values - editing those "
        "changes which RHS directions expose the singularity, not the "
        "singularity itself. Falling back to a Jacobi-preconditioned "
        "iterative solve (MINRES, or LGMRES when the matrix is "
        "unsymmetric). See KNOWN_ISSUES.md.",
        best_method, best_res, abs_tol, r_norm,
    )
    if row_describer is not None and best_v is not None:
        _log_singular_diagnostic(L_csc, r, best_v, row_describer)

    # Short-circuit the iterative fallback when it cannot possibly converge.
    # For a large near-singular system the Jacobi-MINRES ladder needs far more
    # than _MINRES_MAXITER iterations, so both budgeted passes time out (up to
    # ~6 min total) only to return the direct best-effort anyway - and this
    # repeats on every value-only re-solve of the same ill-posed board (the
    # matrix, hence the singularity, is unchanged). Skip straight to the best
    # direct solve. This never fires for systems small enough for the iterative
    # rescue to work (see _MINRES_MAX_DOF).
    n_dof = L_csc.shape[0]
    if best_v is not None and n_dof > _MINRES_MAX_DOF:
        log.warning(
            "Skipping the iterative fallback: a %d-DOF near-singular system "
            "cannot converge within %d Jacobi-MINRES iterations, so both "
            "budgeted passes (%.0fs each) would time out and return the direct "
            "best-effort regardless. Returning it now (method=%s, "
            "residual=%.4g, tol=%.4g) - results for the near-floating region "
            "are unreliable. Set PDNSOLVER_MINRES_MAX_DOF to change this "
            "threshold.",
            n_dof, _MINRES_MAXITER, _MINRES_TIME_BUDGET_S,
            best_method, best_res, abs_tol,
        )
        return best_v, "direct-best-effort", 1, best_res

    # Jacobi preconditioner: M⁻¹ ≈ diag(1/|L_ii|). Cheap and effective for
    # symmetric matrices with widely-varying diagonal entries (our case -
    # copper Laplacian diagonals are O(100-1000 S) while Lagrange-row
    # diagonals are 0 by construction, so we floor by a small ε).
    diag = np.asarray(L_csc.diagonal(), dtype=DTYPE)
    diag_abs = np.abs(diag)
    eps = max(_JACOBI_EPS_FLOOR,
              _JACOBI_EPS_REL * float(diag_abs.max()) if diag_abs.size
              else _JACOBI_EPS_FLOOR)
    inv_diag = 1.0 / np.where(diag_abs > eps, diag_abs, eps)
    M_precond = scipy.sparse.diags(inv_diag, format="csc")

    # Warm-start the iterative solver from the best direct solve. Even a
    # failed direct solve is usually correct across most of the system - only
    # the near-null-space components are wrong - so it is a far better x0
    # than zero and cuts the iteration count substantially.
    x0 = best_v

    # MINRES requires a symmetric matrix; with a VoltageRegulator stamped
    # (symmetric=False) its iterates are meaningless - the residual selection
    # below would reject them, but only after burning the wall-clock budget
    # twice. Use LGMRES (general unsymmetric, same callback contract) there;
    # the symmetric path keeps MINRES, bit-identical to before.
    if symmetric:
        _iter_solve, iter_name = scipy.sparse.linalg.minres, "minres"
    else:
        _iter_solve, iter_name = scipy.sparse.linalg.lgmres, "lgmres"

    # Iterative tolerance: scipy's default is 1e-5 (rtol). Tightened to 1e-10
    # since we're already in the fallback path. maxiter is a hard ceiling;
    # the wall-clock budget enforced by the callback is the practical bound
    # - without it a multi-million-variable solve appears to hang.
    progress = _MinresProgress(f"{iter_name}/Jacobi", _MINRES_TIME_BUDGET_S)
    try:
        v, info = _iter_solve(
            L_csc, r, x0=x0, rtol=_MINRES_RTOL, maxiter=_MINRES_MAXITER,
            M=M_precond, callback=progress,
        )
    except _MinresTimeout:
        v = progress.last_x if progress.last_x is not None else (
            x0 if x0 is not None else np.zeros_like(r))
        info = -1
        log.warning(
            "%s hit its %.0fs wall-clock budget after %d iterations - "
            "keeping the best iterate so far and trying ridge regularisation.",
            iter_name, _MINRES_TIME_BUDGET_S, progress.iterations,
        )
    residual_norm = _residual(v)
    # Capture the plain-iterative iteration count before the ridge pass below
    # reuses ``progress`` - so the final return reports the WINNING candidate's
    # own iteration count, not the ridge's.
    minres_iters = progress.iterations
    if info == 0 and residual_norm <= abs_tol:
        log.info(
            "%s converged: residual=%.4g (<= tol=%.4g) in %d iterations.",
            iter_name, residual_norm, abs_tol, minres_iters,
        )
        return v, iter_name, minres_iters, residual_norm

    log.warning(
        "%s did not converge cleanly: info=%d, residual=%.4g "
        "(tol=%.4g). Retrying with Tikhonov ridge regularisation.",
        iter_name, info, residual_norm, abs_tol,
    )

    # Last-resort fallback: add a small ridge λI to make the matrix
    # definitively non-singular. The ridge biases the solution toward
    # v=0, so λ must be small enough that the bias is negligible compared
    # to the natural variable magnitudes (voltages ~ source voltage).
    # Choose λ as a tiny fraction of the matrix's largest diagonal entry.
    lam = max(_RIDGE_LAMBDA_FLOOR,
              _RIDGE_LAMBDA_REL * float(diag_abs.max()) if diag_abs.size
              else _RIDGE_LAMBDA_FLOOR)
    L_ridge = L_csc + lam * scipy.sparse.identity(L_csc.shape[0], format="csc",
                                                  dtype=DTYPE)
    progress = _MinresProgress(f"{iter_name}/ridge", _MINRES_TIME_BUDGET_S)
    try:
        v_ridge, info = _iter_solve(
            L_ridge, r, x0=(v if v is not None else x0), rtol=_MINRES_RTOL,
            maxiter=_MINRES_MAXITER, M=M_precond, callback=progress,
        )
    except _MinresTimeout:
        v_ridge = progress.last_x if progress.last_x is not None else v
        info = -1
        log.warning(
            "%s+ridge hit its %.0fs budget after %d iterations.",
            iter_name, _MINRES_TIME_BUDGET_S, progress.iterations,
        )
    ridge_res = _residual(v_ridge)

    # Return whichever candidate has the smallest residual against the
    # original system - plain iterative, iterative+ridge, or the best direct
    # solve. A fallback must never hand back a worse answer than it started
    # with. NaN residuals (a singular direct solve) sort last.
    # Each candidate carries its OWN iteration count (a direct solve isn't
    # iterative → 1), so the returned count matches whichever method wins.
    candidates = [(iter_name, v, residual_norm, minres_iters),
                  (f"{iter_name}+ridge", v_ridge, ridge_res,
                   progress.iterations)]
    if best_v is not None:
        candidates.append(("direct-best-effort", best_v, best_res, 1))
    method, v_final, res_final, iters_final = min(
        candidates,
        key=lambda c: c[2] if math.isfinite(c[2]) else math.inf,
    )
    log.info(
        "%s+ridge (λ=%.4g): info=%d, residual=%.4g. Best available "
        "solution: method=%s, residual=%.4g (tol=%.4g)%s.",
        iter_name, lam, info, ridge_res, method, res_final, abs_tol,
        "" if res_final <= abs_tol else " - STILL ABOVE TOLERANCE; results "
        "for the near-floating region are unreliable",
    )
    return v_final, method, iters_final, res_final


def _record_stage(timings: list, label: str, t0: float, extra: str = "") -> None:
    """Log a solve stage's duration and append ``(label, seconds)`` to
    ``timings`` so :func:`solve` can print a ranked breakdown at the end.

    ``t0`` is the ``time.monotonic()`` captured when the stage started;
    ``extra`` is an optional suffix for the log line (counts, sizes, …).
    """
    dt = time.monotonic() - t0
    timings.append((label, dt))
    log.info(f"{label} done in {dt:.2f}s{extra}")


def _log_timing_breakdown(timings: list, total: float) -> None:
    """Log every solve stage sorted slowest-first, each with its share of the
    total wall-clock time - the at-a-glance view of where the solve spends
    its time and which stages are worth optimising.

    An ``(other / untimed)`` row captures whatever total time was not
    attributed to a named stage (small glue code between stages); if it is
    ever large, a stage is missing a timer.
    """
    log.info("=== Solve timing breakdown (slowest stage first) ===")
    accounted = 0.0
    for label, dt in sorted(timings, key=lambda kv: kv[1], reverse=True):
        accounted += dt
        pct = 100.0 * dt / total if total > 0 else 0.0
        log.info(f"  {dt:8.2f}s  {pct:5.1f}%  {label}")
    other = total - accounted
    pct_other = 100.0 * other / total if total > 0 else 0.0
    log.info(f"  {other:8.2f}s  {pct_other:5.1f}%  (other / untimed)")
    log.info(f"  {total:8.2f}s  100.0%  TOTAL")


def _solve_transposed_multi(
    L_csc: "scipy.sparse.csc_matrix",
    G: np.ndarray,
    symmetric: bool,
    row_describer: Callable[[int], str] | None = None,
    factor: _HeldUnsymFactor | None = None,
    *,
    transpose_factor: bool = False,
    low_rank: _LowRank | None = None,
) -> tuple[np.ndarray, bool]:
    """Solve ``Lᵀ·Λ = G`` for every column of ``G`` - the adjoint systems.

    A symmetric ``L`` is its own transpose, so the symmetric PARDISO path
    finds the factorisation the forward solve just cached and runs only the
    solve phase, all columns in one call. An unsymmetric ``L`` (regulators)
    solves against the held forward factor with its transpose flag set.
    Without a forward factor, callers may still hold Lᵀ across batches.
    The second return value is true only if all columns passed the residual
    check directly. Columns missing the tolerance are re-solved one at a
    time through :func:`_solve_robust`'s fallback ladder. (The caller runs
    none of this when the forward solve itself missed tolerance.)

    With ``low_rank``, ``L_csc`` is the symmetric part ``S`` of the system
    ``L = S + U·Wᵀ`` and the columns are solved through S's factor (see
    :class:`_LowRank`). They are still checked against ``Lᵀ``.
    """
    # Always check the original equations, independent of which factor was
    # supplied. L_csc.T is a CSR view, without an extra transposed copy.
    # Even a symmetric stencil can have small roundoff differences
    # between triangles after duplicate sparse entries are summed.
    A = L_csc.T
    tol = np.maximum(_DIRECT_SOLVE_ABS_TOL_FLOOR,
                     _DIRECT_SOLVE_REL_TOL * np.linalg.norm(G, axis=0))
    lam: np.ndarray | None = None
    try:
        if low_rank is not None:
            _configure_mkl_threads()
            lam = low_rank.solve_transposed(L_csc, G, _csr_fingerprint(L_csc))
        elif factor is not None and not symmetric:
            lam = factor.solve(G, transpose=transpose_factor)
        elif _HAVE_PARDISO:
            _configure_mkl_threads()
            lam = (_pardiso_solve_sym(L_csc, G) if symmetric
                   else _pardiso_solve_unsym(A, G))
        else:
            lam = scipy.sparse.linalg.splu(A.tocsc()).solve(G)
    except Exception as e:
        log.warning("Batched adjoint solve raised (%s) - solving each "
                    "target separately.", e)
    if lam is None:
        lam = np.zeros_like(G)
        bad = np.arange(G.shape[1])
    else:
        lam = np.asarray(lam, dtype=DTYPE).reshape(G.shape)
        # Same real L2 reductions as numpy.linalg.norm. Reuse the
        # matrix product instead of allocating two more dense blocks.
        err = (A @ lam if low_rank is None
               else low_rank.apply(L_csc, lam, transpose=True))
        err -= G
        np.multiply(err, err, out=err)
        resid = np.sqrt(np.add.reduce(err, axis=0))
        del err
        bad = np.flatnonzero(~np.isfinite(resid) | (resid > tol))
    if len(bad) and factor is not None:
        factor.free()
    if len(bad) and low_rank is not None:
        A = low_rank.full_matrix(L_csc).T
    if len(bad) and A.format != "csc":
        A = A.tocsc()  # _solve_robust's ladder is written for CSC
    for j in bad:
        lam[:, j], *_ = _solve_robust(
            A, np.ascontiguousarray(G[:, j]), symmetric=symmetric,
            row_describer=row_describer,
        )
    return lam, not len(bad)


def _adjoint_fields(
    L_csc: "scipy.sparse.csc_matrix",
    columns: tuple[_AdjointRhs, ...],
    symmetric: bool,
    inverse: np.ndarray | None,
    offsets: np.ndarray,
    *,
    row_describer: Callable[[int], str] | None = None,
    factor: _HeldUnsymFactor | None = None,
    transpose_factor: bool = False,
    cache: bool = False,
    trim: bool = False,
    gpu_result=None,
    low_rank: _LowRank | None = None,
) -> _AdjointFields:
    """Return the verified per-mesh fields in target order.

    Each column contains the contracted rows and weights of one objective.
    The inverse and offsets specify how to expand and group each column.
    Hash these arrays by value because both can change between solves.
    """
    global _adjoint_cache
    n_vert = int(offsets[-1])
    n_bytes = len(columns) * (
        4 * n_vert + (8 + _ADJOINT_MESH_OVERHEAD) * (len(offsets) - 1))
    generation = _pardiso_generation
    key = None
    entry = _adjoint_cache
    if cache and n_bytes <= _ADJOINT_CACHE_BYTES:
        def digest(a: np.ndarray) -> tuple:
            return a.shape, a.dtype.str, hashlib.sha256(np.ascontiguousarray(a)).digest()

        key = (_csr_fingerprint(L_csc), symmetric, transpose_factor, columns,
               _ADJOINT_TRIM_REL if trim else None,
               digest(inverse) if inverse is not None else None, digest(offsets),
               gpu_result is not None,
               low_rank.digest if low_rank is not None else None)
    if entry is not None:
        hit = entry[0] == key
        if not hit or (n_bytes > _ADJOINT_SMALL_BYTES and _available_memory() < 2 << 30):
            # Release obsolete fields before a new dense solve. Under memory
            # pressure a matching large entry still serves this last hit.
            with _sym_solver_lock:
                if _adjoint_cache is entry:
                    _adjoint_cache = None
        if hit:
            log.info("Reusing verified adjoints for identical matrix and sensitivity weights")
            return entry[1]
        del entry

    # PARDISO expects column-major RHS blocks. Avoid its full-size copy.
    G = np.zeros((L_csc.shape[0], len(columns)), dtype=DTYPE, order="F")
    for j, rhs in enumerate(columns):
        for row, weight in rhs:
            G[row, j] += weight
    lam = None
    if gpu_result is not None:
        matrix_key = key[0] if key is not None else _csr_fingerprint(L_csc)
        lam = gpu_result.adjoint(L_csc, G, matrix_key, _available_memory)
        if lam is None:
            key = None  # Keep CPU retries outside the GPU cache.
    if lam is None:
        lam, verified = _solve_transposed_multi(
            L_csc, G, symmetric, row_describer=row_describer,
            factor=factor, transpose_factor=transpose_factor,
            low_rank=low_rank,
        )
    else:
        verified = True
    del G
    counts = np.diff(offsets)
    fields = []
    for col in lam.T:
        full = (col[inverse] if inverse is not None else col)[:n_vert]
        fields.append(_split_adjoint(full, offsets, counts, trim))
    result = tuple(fields)
    if not cache:
        # This batch belongs exclusively to this solve. Hand off its mesh
        # arrays directly so a large multi-batch solve needs no second copy.
        return result
    # Keep private arrays read-only even if this entry exceeds the budget
    # or a concurrent cancellation keeps it out of the cache.
    for per_mesh, means in result:
        means.flags.writeable = False
        for delta in per_mesh:
            if delta is not None:
                delta.flags.writeable = False
    # Check headroom after allocating the fields. Leave at least 16 times
    # the maximum large entry free.
    if (verified and key is not None
            and (n_bytes <= _ADJOINT_SMALL_BYTES or _available_memory() >= 2 << 30)):
        with _sym_solver_lock:
            if _pardiso_generation == generation:
                _adjoint_cache = key, result
    return result


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


# Adjoint right-hand sides solved per batch. Bounds the dense (DOF × batch)
# float64 work arrays: 16 columns of a 2M-DOF board is ~256 MB, of a 12M-DOF
# board ~1.5 GB (twice: the right-hand sides and the answers). Larger batches
# let PARDISO's solve phase work on more columns per pass over the factor.
# The GUI's Settings > Copper sensitivity sets it (PDNSOLVER_ADJOINT_BATCH).
_ADJOINT_BATCH: int = _env_int("PDNSOLVER_ADJOINT_BATCH", 16)

# Loads whose terminals land on the same rows of the solved (contracted)
# system have the same adjoint field: solve it once and share it. Exact - the
# right-hand sides are identical. PDNSOLVER_ADJOINT_SHARE=0 turns it off.
_ADJOINT_SHARE_TERMINALS: bool = _env_flag("PDNSOLVER_ADJOINT_SHARE", True)

# Keep a load's adjoint field only on the meshes where it varies. Where it
# doesn't (copper the load's current never reaches - other rails) only the
# mesh's constant is kept, which is all the copper ROI reads there: its
# gradient is zero. A mesh counts as flat when its largest deviation from
# its own mean is below _ADJOINT_TRIM_REL of the field's largest anywhere.
# PDNSOLVER_ADJOINT_TRIM=0 keeps every mesh, as before.
_ADJOINT_TRIM_FIELDS: bool = _env_flag("PDNSOLVER_ADJOINT_TRIM", True)
_ADJOINT_TRIM_REL: float = 1e-6


def set_adjoint_options(batch=None, share=None, trim=None) -> None:
    """Override the copper-sensitivity knobs above for subsequent solves (the
    GUI's Settings mirror the PDNSOLVER_ADJOINT_* env vars for the
    in-process path). ``None`` leaves a knob as it is."""
    global _ADJOINT_BATCH, _ADJOINT_SHARE_TERMINALS, _ADJOINT_TRIM_FIELDS
    if batch is not None:
        try:
            if int(batch) >= 1:
                _ADJOINT_BATCH = int(batch)
        except (TypeError, ValueError):
            pass
    if share is not None:
        _ADJOINT_SHARE_TERMINALS = bool(share)
    if trim is not None:
        _ADJOINT_TRIM_FIELDS = bool(trim)


def _adjoint_units(targets, inverse, groups=(), share: bool = True,
                   ) -> list[tuple[_AdjointRhs, list[str]]]:
    """The adjoint systems to solve for ``targets`` (``(key, elem, i_f,
    i_t)``): ``[(rhs, member keys)]``, ``rhs`` the right-hand side as
    sorted ``(row, weight)`` pairs on the solved (contracted) system.

    A load in one of ``groups`` (``(name, keys)``) shares its group's single
    system, whose objective is the group's current-weighted mean load
    voltage Σ wₖ·(V(fₖ) - V(tₖ)), wₖ = |Iₖ| / Σ|I|. Any other load gets its
    own e_f - e_t. With ``share``, systems with the same right-hand side are
    solved once for all their members."""
    def row(i: int) -> int:
        return int(inverse[i]) if inverse is not None else int(i)

    group_of: dict[str, str] = {}
    for name, keys in groups or ():
        for k in keys:
            group_of.setdefault(k, name)
    units: list[tuple[dict[int, float], list[str]]] = []
    grouped: dict[str, list[tuple[str, int, int, float]]] = {}
    for key, elem, i_f, i_t in targets:
        rf, rt = row(i_f), row(i_t)
        g = group_of.get(key)
        if g is None:
            rhs: dict[int, float] = {}
            rhs[rf] = rhs.get(rf, 0.0) + 1.0
            rhs[rt] = rhs.get(rt, 0.0) - 1.0
            units.append((rhs, [key]))
        else:
            grouped.setdefault(g, []).append(
                (key, rf, rt, abs(float(getattr(elem, "current", 0.0)))))
    for members in grouped.values():
        total = sum(m[3] for m in members)
        rhs = {}
        for _key, rf, rt, amps in members:
            w = amps / total if total > 0 else 1.0 / len(members)
            rhs[rf] = rhs.get(rf, 0.0) + w
            rhs[rt] = rhs.get(rt, 0.0) - w
        units.append((rhs, [m[0] for m in members]))
    out: list[tuple[_AdjointRhs, list[str]]] = []
    seen: dict[tuple, int] = {}
    for rhs, keys in units:
        sig = tuple(sorted(rhs.items()))
        if share and sig in seen:
            out[seen[sig]][1].extend(keys)
            continue
        seen[sig] = len(out)
        out.append((sig, list(keys)))
    return out


def _split_adjoint(full: np.ndarray, offs: np.ndarray, counts: np.ndarray,
                   trim: bool) -> _AdjointField:
    """One adjoint field (float64, global vertex order) as per-mesh float32
    deltas from a float64 per-mesh mean - the ROI reads differences between
    neighbouring vertices, which a plain float32 of a large absolute λ would
    round away. With ``trim``, a mesh where the field is flat keeps only its
    mean (its delta is ``None``)."""
    sums = np.zeros(len(counts), dtype=DTYPE)
    nz = counts > 0
    if full.size:
        sums[nz] = np.add.reduceat(full, offs[:-1][nz])
    means = np.divide(sums, np.maximum(counts, 1))
    delta = full - np.repeat(means, counts)
    peak = float(np.max(np.abs(delta))) if delta.size else 0.0
    floor = _ADJOINT_TRIM_REL * peak
    per_mesh: list[np.ndarray | None] = []
    for m in range(len(counts)):
        seg = delta[offs[m]:offs[m + 1]]
        if trim and (seg.size == 0 or float(np.max(np.abs(seg))) <= floor):
            per_mesh.append(None)
        else:
            per_mesh.append(seg.astype(np.float32))
    return per_mesh, means


_DC_MATRIX_CACHE_BYTES = 256 << 20


def _retain_dc_matrix(assembly: _MeshAssembly, key: tuple, matrix) -> None:
    """Limit the one cached system, including its backing storage and key."""
    size = (matrix.indptr.nbytes + matrix.indices.nbytes + matrix.data.nbytes
            + sum(len(part) for part in key[2:]))
    if size > _DC_MATRIX_CACHE_BYTES or _available_memory() < 2 << 30:
        return
    # After sum_duplicates, SciPy can keep views of arrays nearly twice
    # the final size. Compact each one directly into immutable storage so
    # later lookups need not read hundreds of MB to rehash the same bytes.
    try:
        for name in ("data", "indices", "indptr"):
            values = getattr(matrix, name)
            setattr(matrix, name, np.frombuffer(_MatrixStorage(values), dtype=values.dtype))
    except MemoryError:
        return  # The matrix itself is complete and usable without a cache.
    assembly.dc_matrix = key, matrix


def _assemble_dc_matrix(assembly: _MeshAssembly, net_rows, net_cols, net_vals,
                        n: int, m: int, inverse: np.ndarray | None,
                        timings: list) -> scipy.sparse.csc_matrix:
    """Build the isothermal system, or reuse it for an RHS-only edit.

    The mesh triples are fixed for the lifetime of this assembly. Compare
    the remaining inputs byte for byte, including ground stamps, their
    order, and the *actual* contraction map. Identity-based node objects
    and the right-hand side are deliberately absent. Thermal iterations
    have their own temperature-dependent values and never use this entry.
    """
    t0 = time.monotonic()
    dtype = assembly.mesh_rows.dtype
    rows = np.asarray(net_rows, dtype=dtype)
    cols = np.asarray(net_cols, dtype=dtype)
    vals = np.asarray(net_vals, dtype=DTYPE)
    # Share a complete immutable remap with the attachment cache.
    remap = b""
    if inverse is not None:
        backing = inverse.base
        remap = (backing if type(backing) is bytes and inverse.flags.c_contiguous
                 and inverse.nbytes == len(backing) else inverse.tobytes())
    key = (n, m, rows.tobytes(), cols.tobytes(), vals.tobytes(), remap)
    cached = assembly.dc_matrix
    if cached is not None and cached[0] == key:
        if _available_memory() < 2 << 30:
            # The present solve still needs this matrix. Let it go as soon
            # as that solve finishes if the viewer now needs the memory.
            assembly.dc_matrix = None
        _record_stage(timings, "Matrix assembly (cached reuse)", t0)
        return cached[1]
    # Drop the previous matrix before allocating the new COO arrays.
    assembly.dc_matrix = None
    del cached
    assemble = getattr(_native, "assemble_csc", None)
    columns = NotImplemented
    if assemble is not None:
        columns = assemble(assembly.mesh_rows, assembly.mesh_cols, assembly.mesh_vals,
                           rows, cols, vals, inverse, n, m)
    if columns is not NotImplemented:
        # The native scatter writes in COO encounter order, including
        # duplicates. Leave their sorting and summation to the same SciPy
        # implementation used by coo_matrix.tocsc().
        matrix = scipy.sparse.csc_matrix(columns, shape=(m, m), dtype=DTYPE)
        del columns
        matrix.sum_duplicates()
        stage = "Matrix assembly (direct CSC)"
    else:
        rows = np.concatenate((assembly.mesh_rows, rows))
        cols = np.concatenate((assembly.mesh_cols, cols))
        vals = np.concatenate((assembly.mesh_vals, vals))
        if inverse is not None:
            rows = inverse[rows]
            cols = inverse[cols]
        _record_stage(timings, "COO assembly", t0, f" ({len(vals)} entries)")
        t0 = time.monotonic()
        matrix = scipy.sparse.coo_matrix((vals, (rows, cols)), shape=(m, m), dtype=DTYPE).tocsc()
        del rows, cols, vals
        stage = "Matrix assembly (COO→CSC)"
    _retain_dc_matrix(assembly, key, matrix)
    _record_stage(timings, stage, t0, f" ({matrix.nnz} nonzeros)")
    return matrix


def solve(prob: problem.Problem,
          mesher_config: mesh.Mesher.Config | None = None,
          thermal: "ThermalConfig | None" = None, *,
          mesh_disconnected: bool = False) -> Solution:
    """
    Solve the given PCB problem to find voltage and current distribution.

    Args:
        problem: The Problem object containing layers and lumped elements
        mesher_config: Configuration for mesh generation, uses defaults if None
        thermal: Optional :class:`ThermalConfig`. When present and enabled,
            the isothermal solve is followed by a coupled electro-thermal
            fixed-point loop (self-heating raises copper resistivity, which
            raises the drop, which raises the heating). Omitted or disabled
            leaves the solve bit-identical to before.
        mesh_disconnected: Also triangulate unpowered copper for the standalone
            pdnsolver viewer. FYPA draws it from its own geometry records.

    Returns:
        A Solution object with the computed results
    """
    # References:
    # https://www.cs.cmu.edu/~kmcrane/Projects/DDG/paper.pdf
    # http://mobile.rodolphe-vaillant.fr/entry/101/definition-laplacian-matrix-for-triangle-meshes
    # Note that if mesher_config = None, default parameters are used.
    mesher = mesh.Mesher(mesher_config)

    # Clear any cancellation flag left set by a previously-cancelled solve so a
    # fresh solve isn't immediately treated as cancelled (see
    # cancel_active_mesh_pool / SolveCancelled).
    _mesh_cancel_event.clear()

    # Assigned in the mesh/Laplacian cache-miss branch below (see _MeshAssembly).
    global _mesh_assembly_cache

    # Per-stage timing: ``_t0`` is captured right before each stage and
    # ``_record_stage`` logs a "… done in Xs" line and appends the duration
    # to ``timings``. After the solve, ``_log_timing_breakdown`` prints every
    # stage ranked by cost - the at-a-glance view of where time goes and
    # which stages are worth optimising.
    _total_t0 = time.monotonic()
    timings: list[tuple[str, float]] = []

    # Reachable copper and the network filter depend only on the same
    # ordered geometry, connection groups and source flags as the mesh.
    # Check their fingerprint before building any spatial indices.
    _t0 = time.monotonic()
    layer_to_index = {id(layer): i for i, layer in enumerate(prob.layers)}
    _fp = _mesh_assembly_fingerprint(
        prob, mesher.config, mesh_disconnected=mesh_disconnected)
    _cached = _lookup_mesh_assembly(_fp)
    mesh_reused = _cached is not None
    _record_stage(timings, "Mesh fingerprint", _t0)

    if _cached is not None:
        _t0 = time.monotonic()
        if _cached.fingerprint != _fp:
            log.info("Reusing mesh, rebuilding Laplacian for changed sheet conductances")
            _cached = _rebuild_laplacian(_cached, prob.layers, _fp)
            _record_stage(timings, "Laplace operator construction", _t0)
            _t0 = time.monotonic()
        else:
            log.info("Reusing cached mesh + Laplacian assembly (value-only re-solve)")
        meshes = _cached.meshes
        mesh_index_to_layer_index = _cached.mesh_index_to_layer_index
        disconnected_meshes_by_layer = _cached.disconnected_meshes_by_layer
        vindex = _cached.vindex
        assembly = _cached
        _prebuilt_kdtrees = (_cached.layer_to_kdtree, _cached.layer_to_globals)
        _pad_members = _cached.pad_members
        _record_stage(timings, "Mesh + Laplacian (cached reuse)", _t0,
                      f" ({len(meshes)} mesh(es), {len(assembly.mesh_vals)} entries)")
    else:
        _t0 = time.monotonic()
        log.info("Constructing connectivity graph and finding connected layers")
        strtrees = construct_strtrees_from_layers(prob.layers)
        conn_geoms = resolve_connection_geoms(prob, strtrees, layer_to_index)
        connected_layer_mesh_pairs = find_connected_layer_geom_indices(
            ConnectivityGraph.create_from_problem(prob, strtrees, conn_geoms))
        _record_stage(timings, "Connectivity graph", _t0)

        _t0 = time.monotonic()
        live_network_indices = tuple(
            i for i, net in enumerate(prob.networks)
            if not network_has_a_dead_terminal(
                net, prob, connected_layer_mesh_pairs, strtrees, layer_to_index, conn_geoms)
        )
        del conn_geoms
        _record_stage(timings, "Network filtering", _t0,
                      f" ({len(live_network_indices)}/{len(prob.networks)} kept)")

        # One worker pool for BOTH meshing passes - spawns/re-imports at most once.
        _mesh_pool = _SharedMeshPool()
        meshed = False
        try:
            _t0 = time.monotonic()
            log.info("Meshing the connected components")
            _thin_notes: list[float] = []
            meshes, mesh_index_to_layer_index = \
                generate_meshes_for_problem(prob, mesher, connected_layer_mesh_pairs,
                                            strtrees, shared_pool=_mesh_pool,
                                            thin_notes=_thin_notes)
            _record_stage(timings, "Connected meshing", _t0, f" ({len(meshes)} mesh(es))")

            if mesh_disconnected:
                _t0 = time.monotonic()
                log.info("Meshing the disconnected components")
                disconnected_meshes_by_layer = generate_disconnected_meshes(
                    prob, connected_layer_mesh_pairs, shared_pool=_mesh_pool)
                _n_disc = sum(len(m) for m in disconnected_meshes_by_layer)
                _record_stage(timings, "Disconnected meshing", _t0, f" ({_n_disc} mesh(es))")
            else:
                disconnected_meshes_by_layer = [[] for _ in prob.layers]
            meshed = True
        finally:
            _mesh_pool.release(success=meshed)
        del strtrees

        # In the next step, we assign a global index to each vertex in every mesh.
        # This is needed since we need to somehow map the vertex indices to the
        # matrix indices in the final system of equations
        _t0 = time.monotonic()
        log.info("Indexing vertices and connections")
        vindex = VertexIndexer.create(meshes)
        if (os.getenv("FYPA_CUDSS") == "1"
                and not (thermal is not None and thermal.enabled)):
            try:
                from fypa._cudss import prepare
            except ImportError:
                pass  # Selection below will report a missing backend.
            else:
                prepare(vindex.n_vertices, _available_memory)
        _record_stage(timings, "Vertex indexing", _t0,
                      f" ({vindex.n_vertices} vertices)")

        # Per-mesh cotangent Laplacian in global vertex indices. Depends only
        # on the meshes + per-layer conductance (both captured by _fp), so it
        # lives in this cache-miss branch and is stored alongside the meshes.
        # The mesh-vertex indices [0, n_vertices) it uses are deterministic
        # from the meshes, so the triples are safe to reuse verbatim.
        _t0 = time.monotonic()
        log.info("Constructing the Laplace operators")
        mesh_conductances = [
            prob.layers[mesh_index_to_layer_index[i]].conductance
            for i in range(len(meshes))
        ]
        mesh_rows, mesh_cols, mesh_vals = process_mesh_laplace_operators(
            meshes, mesh_conductances, vindex,
        )
        _record_stage(timings, "Laplace operator construction", _t0,
                      f" ({len(mesh_vals)} mesh entries)")

        # Per-layer KDTrees over the mesh vertices - a pure function of the
        # meshes, so built here (cache-miss) and stored for value-only re-solves
        # to reuse. NodeIndexer.create would otherwise rebuild them every solve.
        _t0 = time.monotonic()
        layer_to_kdtree, layer_to_globals = NodeIndexer._construct_kdtrees(
            prob, meshes, mesh_index_to_layer_index, vindex,
        )
        _record_stage(timings, "KDTree construction", _t0)
        _prebuilt_kdtrees = (layer_to_kdtree, layer_to_globals)

        assembly = _MeshAssembly(
            _fp, meshes, mesh_index_to_layer_index,
            disconnected_meshes_by_layer, vindex,
            mesh_rows, mesh_cols, mesh_vals,
            layer_to_kdtree, layer_to_globals, live_network_indices,
            thin_copper_across=min(_thin_notes, default=0.0),
        )
        with _mesh_assembly_lock:
            _mesh_assembly_cache = assembly
        _pad_members = assembly.pad_members

    log.info("Processing lumped element networks")
    # Retain indices only. Read every node and element from this solve.
    filtered_networks = [prob.networks[i] for i in assembly.live_network_indices]
    _log_network_breakdown(filtered_networks, prob.networks)
    # Next, we construct the _internal_ system of equations for each of the
    # network.
    _t0 = time.monotonic()
    log.info("Constructing node index for networks")
    # Coarsening broad pours must not allow a Draft solve to silently
    # attach a misplaced terminal farther from copper than Standard would.
    warning_size = mesher.config.maximum_size
    if 0 < mesher.config.small_polygon_maximum_size < warning_size:
        warning_size = mesher.config.small_polygon_maximum_size
    node_indexer = NodeIndexer.create(
        prob, meshes, mesh_index_to_layer_index, vindex, filtered_networks,
        layer_to_index=layer_to_index,
        # A pin more than a few mesh cells from any copper vertex on its net
        # isn't really on that copper - flag it rather than silently snapping.
        off_copper_threshold_mm=_OFF_COPPER_WARN_FACTOR * warning_size,
        # Reuse the cached (or freshly-built) per-layer KDTrees.
        prebuilt_kdtrees=_prebuilt_kdtrees,
        pad_members_cache=_pad_members,
        assembly=assembly,
    )
    _record_stage(timings, "Node indexing", _t0)

    # One voltage reference per electrically-isolated subsystem. A board with
    # a shared GND plane has exactly one (→ identical to the old single
    # ground); a PDN_NET single-net analysis is its own subsystem and gets
    # its own. Computed here because N depends on how many there are.
    ground_indices = find_ground_node_indices(
        filtered_networks, node_indexer, vindex,
    )
    n_ground = len(ground_indices)

    # We are solving the equation L * v = r
    # where L is the "laplace operator",
    # v is the voltage vector and
    # r is the right-hand side "source" vector
    N = vindex.n_vertices + \
        node_indexer.internal_node_count + \
        len(node_indexer.extra_source_to_global_index) + \
        n_ground  # one implicit ground node per isolated subsystem
    log.info(f"System matrix size: {N}x{N} variables")
    r = np.zeros(N, dtype=DTYPE)

    # Flat-COO assembly: every stamp (mesh laplacians, network elements,
    # ground node) appends to a single (rows, cols, vals) accumulator. The
    # global L is built ONCE at the end via coo_matrix(...).tocsc(), which
    # sums duplicate (i, j) entries automatically - equivalent to the
    # upstream lil_matrix's ``L[i, j] +=`` semantics, but without paying
    # ``lil_matrix.__setitem__``'s Python-level overhead per write. The mesh
    # Laplacian triples (mesh_rows/cols/vals) were built above - freshly, or
    # reused from the mesh-assembly cache on a value-only re-solve.

    # Network stamps are small (a handful of entries per element) - plain
    # Python list .extend is fine; we'll concatenate once at the end.
    net_rows: list | np.ndarray = []
    net_cols: list | np.ndarray = []
    net_vals: list | np.ndarray = []

    _t0 = time.monotonic()
    log.info("Processing networks")
    run_thermal = thermal is not None and thermal.enabled and bool(meshes)
    requested_gpu = os.getenv("FYPA_CUDSS") == "1"
    # A few unsymmetric stamps (regulators, remote sense) are kept out of the
    # matrix as rank-one terms so the symmetric factorisation still applies
    # (see _LowRank). cuDSS factorises the unsymmetric system itself.
    n_unsym = sum(
        isinstance(e, problem.VoltageRegulator)
        + (isinstance(e, (problem.VoltageSource, problem.VoltageRegulator))
           and e.has_remote_sense)
        for net in filtered_networks for e in net.elements)
    terms: list | None = None
    if (_HAVE_PARDISO and 0 < n_unsym <= _LOW_RANK_MAX
            and not (requested_gpu and not run_thermal)):
        terms = []
    ring_hops: list = []
    for network in filtered_networks:
        stamp_network_into_system(
            network, node_indexer, net_rows, net_cols, net_vals, r,
            low_rank=terms, ring_hops=ring_hops,
        )
    _record_stage(timings, "Network stamping", _t0)

    total_sink_current = sum(
        elem.current
        for net in filtered_networks
        for elem in net.elements
        if isinstance(elem, problem.CurrentSource)
    )
    log.info(f"Total active sink current: {total_sink_current:.4g} A")

    log.info(f"Grounding {n_ground} isolated subsystem(s)")
    for i_gnd in ground_indices:
        if i_gnd < vindex.n_vertices:
            _mesh_i, _v_i = vindex.to_mesh_vertex(i_gnd)
            _pt = meshes[_mesh_i].vertices.to_object(_v_i).p
            log.debug(f"  ground reference at vertex ({_pt.x:.4g}, {_pt.y:.4g})")
        else:
            log.debug(f"  ground reference at internal node {i_gnd}")
    setup_ground_nodes(ground_indices, N, net_rows, net_cols, net_vals, r)
    # Arrays from here on: the hollow vias' stamps are a few hundred entries a
    # hop, too many to pass through Python lists.
    if ring_hops:
        ring_rows, ring_cols, ring_vals = _ring_hop_stamps(ring_hops)
        net_rows = np.concatenate((np.asarray(net_rows, dtype=np.int64), ring_rows))
        net_cols = np.concatenate((np.asarray(net_cols, dtype=np.int64), ring_cols))
        net_vals = np.concatenate((np.asarray(net_vals, dtype=DTYPE), ring_vals))
        del ring_hops, ring_rows, ring_cols, ring_vals

    # Equipotential-patch contraction. Each directive terminal couples into
    # its pad as an equipotential patch: node_indexer.vertex_groups lists,
    # per pad, the mesh vertices under the pad outline. Collapsing each group
    # into one variable makes the pad an ideal conductor - the terminal
    # current then crosses the pad boundary distributed by the surrounding
    # copper, instead of all flowing through one vertex (the old point
    # source, which produced a log voltage singularity). The contraction is
    # just an index remap on the assembled COO triples: coo_matrix sums
    # duplicate (i, j) entries, which is exactly the row/column merge a node
    # contraction needs; the RHS is summed the same way with bincount.
    _t0 = time.monotonic()
    contraction = node_indexer._contraction(N)
    if contraction is not None:
        inverse, M = contraction
        # Sum each original RHS entry into its reduced slot. bincount is the
        # vectorised form of this scatter-add - far faster than np.add.at,
        # which falls back to an unbuffered element-by-element loop.
        r_solve = np.bincount(
            inverse, weights=r, minlength=M,
        ).astype(DTYPE, copy=False)
        _record_stage(
            timings, "Equipotential-patch contraction", _t0,
            f" ({N} → {M} vars, "
            f"{len(node_indexer.vertex_groups)} pad group(s))",
        )
    else:
        inverse, M = None, N
        r_solve = r
        _record_stage(timings, "Equipotential-patch contraction", _t0,
                      " (none)")

    # With rank-one terms this is the symmetric part S of the system, and
    # ``low_rank`` carries the rest. If the symmetric route is abandoned
    # ``L_csc`` becomes the assembled unsymmetric system and ``low_rank``
    # is cleared; ``unsym_terms`` keeps the terms for later reassembly.
    L_csc = _assemble_dc_matrix(
        assembly, net_rows, net_cols, net_vals, N, M, inverse, timings,
    )
    low_rank = _LowRank.build(terms, inverse, M) if terms else None
    unsym_terms = low_rank
    base_csc = L_csc

    # --- Linear solve -----------------------------------------------------
    _t0 = time.monotonic()
    log.info("Solving the linear system")
    # The MNA matrix is symmetric unless a VoltageRegulator (its gain term)
    # or a remote-sensed source (constraint row on the sense nodes, current
    # column on the output pins) is present - the only asymmetric stamps
    # (the contraction above preserves symmetry, remapping rows and columns
    # identically). When symmetric, PARDISO can use its faster
    # symmetric-indefinite factorisation.
    matrix_is_symmetric = not any(
        isinstance(e, problem.VoltageRegulator)
        or (isinstance(e, problem.VoltageSource) and e.has_remote_sense)
        for net in filtered_networks for e in net.elements
    )
    if terms is not None and low_rank is None:
        # Every unsymmetric term vanished on the contracted system (a zero
        # gain, a sense point on its own output pad): it is symmetric.
        matrix_is_symmetric = True
    # Direct sparse LU first - fast (~1 s on a 400K matrix) and exact when
    # the system is well-conditioned, which it almost always is. The MNA
    # matrix here is symmetric indefinite: Laplacian (PSD) + lumped Resistor
    # stamps (PSD) + VoltageSource and ground-constraint Lagrange rows
    # (which contribute negative eigenvalues). SuperLU usually handles this
    # without issue.
    #
    # However, certain pathological topologies - small isolated meshes
    # connected only by lumped elements, heavily fragmented power nets
    # with many small mesh pieces each having ~1 via to the bottom plane,
    # weak coupling between mesh components - produce a near-singular
    # matrix that SuperLU silently mis-solves: it returns a "solution"
    # whose residual is many orders of magnitude larger than machine
    # precision. The Lagrange-multiplier outputs (ground_node_current,
    # VoltageSource currents) come out wrong, leading to nonsensical
    # downstream voltages.
    #
    # Detect this and fall back to MINRES, the iterative solver designed
    # for exactly this case (symmetric indefinite, ill-conditioned). With
    # a Jacobi preconditioner it converges reliably even when direct LU
    # cannot. See KNOWN_ISSUES.md for the test case that motivated this.
    # Diagnostic hook: when every direct solve fails, _solve_robust calls
    # this to turn a worst-residual (reduced) matrix row back into a
    # human-readable location - the copper (layer, net) slab and coordinates
    # - so the near-floating region that drove the matrix singular can be
    # pinpointed. The reduced→full index map is materialised lazily, only
    # if a failure actually occurs.
    _n_vert = vindex.n_vertices
    _n_internal = node_indexer.internal_node_count
    _n_extra = len(node_indexer.extra_source_to_global_index)
    _reduced_to_full: list = []

    def _describe_solver_row(reduced_idx: int) -> str:
        if inverse is None:
            full = int(reduced_idx)
        else:
            if not _reduced_to_full:
                r2f = np.empty(M, dtype=np.int64)
                r2f[inverse] = np.arange(N, dtype=np.int64)
                _reduced_to_full.append(r2f)
            full = int(_reduced_to_full[0][reduced_idx])
        if full < _n_vert:
            mesh_i, vtx_i = vindex.to_mesh_vertex(full)
            layer_name = prob.layers[mesh_index_to_layer_index[mesh_i]].name
            try:
                pt = meshes[mesh_i].vertices.to_object(vtx_i).p
                where = f" near ({pt.x:.3f}, {pt.y:.3f}) mm"
            except Exception:
                where = ""
            return (f"copper on (layer,net) slab '{layer_name}'{where} "
                    f"[mesh {mesh_i}]")
        full -= _n_vert
        if full < _n_internal:
            return "lumped-network internal node (no copper attachment)"
        full -= _n_internal
        if full < _n_extra:
            return "voltage-source current variable (MNA Lagrange row)"
        return "ground-reference variable (an isolated subsystem)"

    def _try_low_rank(matrix) -> "tuple[np.ndarray, float] | None":
        """Solve through the symmetric factor. A failure abandons that route
        for the rest of this solve and releases the factor for the LU."""
        nonlocal low_rank
        solved = _solve_low_rank(matrix, r_solve, low_rank)
        if solved is None:
            low_rank = None
            _free_cpu_factors()
        return solved

    def _initial_solve(factor: "_HeldUnsymFactor | None" = None, gpu=None,
                       solved=None):
        if solved is not None:
            reduced, norm = solved
            method, iters = _LOW_RANK_METHOD, 1
        elif gpu is None:
            reduced, method, iters, norm = _solve_robust(
                L_csc, r_solve, symmetric=matrix_is_symmetric,
                row_describer=_describe_solver_row, forward_factor=factor,
            )
        else:
            reduced, iters, norm = gpu.x, 1, gpu.norm
            method = "cudss-sym" if matrix_is_symmetric else "cudss"
        # Expand to full nodes: a pad's vertices share a single potential.
        full = reduced[inverse] if inverse is not None else reduced
        _record_stage(timings, "Linear solve", _t0,
                      f" (method={method}, iter={iters}, N={M})")
        return full, method, norm

    # --- Coupled electro-thermal loop (opt-in) ----------------------------
    # Re-solves with per-triangle conductance derived from the previous
    # iteration's power density. Everything geometric is reused: the meshes,
    # the vertex indexer, the KDTrees, the node indexing, the network stamps
    # and the contraction map are all unchanged, because only the copper's
    # conductance moves. Per iteration we recompute just the mesh Laplacian
    # values, sum them into the fixed CSC pattern and refactorise
    # numerically (PARDISO keeps the analysis of the unchanged pattern).
    thermal_iterations = 0
    thermal_converged = True
    clamped_any = False
    # The LU of the last thermal iterate, kept for the transposed adjoints.
    thermal_lu: _HeldUnsymFactor | None = None
    tri_rise: np.ndarray | None = None
    # The per-triangle conductance the final L_csc was assembled with (only
    # when the thermal loop ran; otherwise it is each mesh's layer value).
    final_tri_cond: np.ndarray | None = None
    max_rise_c = 0.0
    # Do not carry a second native factorisation into a different solve.
    # The symmetric path evicts a previous LU under its own lock.
    cudss_skipped = "thermal" if requested_gpu and run_thermal else ""
    if not requested_gpu or run_thermal:
        _drop_gpu_cache()
        if requested_gpu:
            log.info("Using CPU factors for the coupled electro-thermal solve.")
    if ((not _HAVE_PARDISO and not requested_gpu) or
            (not matrix_is_symmetric and low_rank is None
             and (_sym_solver is not None or run_thermal))):
        _free_cpu_factors()
    if run_thermal:
        # L changes in this loop. Never pass the initial LU to the final
        # adjoints. Isothermal solves instead run immediately before them.
        solved = _try_low_rank(L_csc) if low_rank is not None else None
        if solved is None and unsym_terms is not None:
            L_csc = unsym_terms.full_matrix(L_csc)
        v, solver_method, residual_norm = _initial_solve(solved=solved)
        _t0 = time.monotonic()
        log.info("Starting coupled electro-thermal iteration")
        xys_all, tris_all, tri_mesh_ids = global_triangle_arrays(meshes, vindex)
        if tris_all.shape[0] == 0:
            log.info("Electro-thermal: no triangles to heat; skipping")
        else:
            # Reference (ambient) sheet conductance per triangle, and the
            # denominator that undoes the ambient correction already baked
            # into it so rho(T) stays consistent as T moves.
            # Recomputed from the problem rather than reusing the
            # cache-miss branch's local: on a value-only re-solve the mesh
            # assembly comes from cache and that local never exists.
            _layer_cond = np.asarray(
                [prob.layers[mesh_index_to_layer_index[i]].conductance
                 for i in range(len(meshes))],
                dtype=DTYPE,
            )
            base_tri_cond = _layer_cond[tri_mesh_ids]
            alpha = float(thermal.alpha_per_c)
            amb = float(thermal.ambient_c)
            # sigma(T) = sigma_ref · (1 + a(T_amb - 20)) / (1 + a(T_amb + dT - 20))
            amb_factor = 1.0 + alpha * (amb - 20.0)
            h = float(thermal.heat_transfer_w_per_m2k)
            # p is W/mm²; h is W/(m²·K) → 1e6 mm²/m². R_th [K·mm²/W] = 1e6/h.
            r_th = (1.0e6 / h) if h > 0.0 else 0.0
            tri_rise = np.zeros(tris_all.shape[0], dtype=DTYPE)
            board = getattr(thermal, "board", None)
            if board is not None:
                # Per-triangle area, centroid and thermal layer, fixed for
                # the whole loop.
                _p0 = xys_all[tris_all[:, 0]]
                _p1 = xys_all[tris_all[:, 1]]
                _p2 = xys_all[tris_all[:, 2]]
                tri_area = 0.5 * np.abs(
                    (_p1[:, 0] - _p0[:, 0]) * (_p2[:, 1] - _p0[:, 1])
                    - (_p1[:, 1] - _p0[:, 1]) * (_p2[:, 0] - _p0[:, 0]))
                tri_cx = (_p0[:, 0] + _p1[:, 0] + _p2[:, 0]) / 3.0
                tri_cy = (_p0[:, 1] + _p1[:, 1] + _p2[:, 1]) / 3.0
                _pl_map = np.asarray(board.problem_layer_map, dtype=np.int64)
                _mesh_layer = np.asarray(
                    [mesh_index_to_layer_index[i] for i in range(len(meshes))],
                    dtype=np.int64)
                tri_tlayer = (_pl_map[_mesh_layer[tri_mesh_ids]]
                              if _pl_map.size else
                              np.full(tris_all.shape[0], -1, dtype=np.int64))
                if np.any(tri_tlayer < 0):
                    warnings.warn(
                        "Electro-thermal: some copper has no layer in the "
                        "board thermal model; its heat is left out.",
                        SolverWarning, stacklevel=2)
                layer_index_of = {id(lay): i for i, lay in enumerate(prob.layers)}
                # Each iteration uses the same grid. A custom board may
                # only implement the original one-shot lookup.
                prepare = getattr(board, "prepare_triangles", None)
                rise_for = (prepare(tri_tlayer, tri_cx, tri_cy) if prepare is not None
                            else partial(board.rise_for, tri_tlayer, tri_cx, tri_cy))
                del _p0, _p1, _p2, tri_tlayer, tri_cx, tri_cy
            del tri_mesh_ids

            # Only the copper's conductance changes from one iteration to the
            # next, so the triangles' cotangent weights, every matrix entry's
            # position and its slot in the CSC are fixed: work them out once,
            # and per iteration just rescale the weights and sum them into
            # place. The unchanged pattern also lets PARDISO keep its
            # analysis and refactorise numerically only.
            lap_geom = _laplace_geometry(
                assembly, xys_all, tris_all, base_tri_cond, _layer_cond)
            _et_rows = np.concatenate([
                assembly.mesh_rows, np.asarray(net_rows, dtype=lap_geom.idx_dtype)])
            _et_cols = np.concatenate([
                assembly.mesh_cols, np.asarray(net_cols, dtype=lap_geom.idx_dtype)])
            if inverse is not None:
                _et_rows = inverse[_et_rows]
                _et_cols = inverse[_et_cols]
            refill = _CscRefill(_et_rows, _et_cols, M, template=base_csc)
            del _et_rows, _et_cols
            net_vals_arr = np.asarray(net_vals, dtype=DTYPE)
            _depth = int(getattr(thermal, "acceleration_depth", 0) or 0)
            accel = (_Anderson(_depth, float(thermal.relaxation))
                     if _depth > 0 else None)

            try:
                for _it in range(int(thermal.max_iterations)):
                    # Power density from the *current* solution and the
                    # conductance that produced it.
                    cur_cond = base_tri_cond * (
                        amb_factor / (1.0 + alpha * (amb + tri_rise - 20.0))
                    )
                    p_areal = triangle_power_density(
                        xys_all, tris_all, cur_cond, v,
                    )
                    if board is not None:
                        pt_l, pt_x, pt_y, pt_w = _lumped_heat_sources(
                            filtered_networks, node_indexer, v, layer_index_of,
                            _pl_map)
                        raw_rise = rise_for(p_areal * tri_area, pt_l, pt_x, pt_y, pt_w)
                    else:
                        raw_rise = p_areal * r_th
                    n_clamped = int(np.count_nonzero(raw_rise > thermal.max_rise_c))
                    if n_clamped:
                        clamped_any = True
                        np.clip(raw_rise, 0.0, thermal.max_rise_c, out=raw_rise)
                    new_rise = (
                        thermal.relaxation * raw_rise
                        + (1.0 - thermal.relaxation) * tri_rise
                    )
                    # How far the plain relaxed step moves: the convergence
                    # measure, whichever step is then taken.
                    delta = float(np.max(np.abs(new_rise - tri_rise))) \
                        if new_rise.size else 0.0
                    moved = delta
                    if accel is not None and delta >= thermal.tolerance_c:
                        new_rise = accel.step(tri_rise, raw_rise - tri_rise)
                        np.clip(new_rise, 0.0, thermal.max_rise_c, out=new_rise)
                        moved = float(np.max(np.abs(new_rise - tri_rise)))
                    tri_rise = new_rise
                    thermal_iterations = _it + 1

                    # Re-assemble with the updated conductance and re-solve.
                    upd_cond = base_tri_cond * (
                        amb_factor / (1.0 + alpha * (amb + tri_rise - 20.0))
                    )
                    L_t = refill.thermal_matrix(lap_geom, upd_cond, net_vals_arr)
                    solved = _try_low_rank(L_t) if low_rank is not None else None
                    if solved is not None:
                        v_solve, residual_norm = solved
                        solver_method = _LOW_RANK_METHOD
                    else:
                        if unsym_terms is not None:
                            L_t = unsym_terms.full_matrix(L_t)
                        if not matrix_is_symmetric and _HAVE_PARDISO:
                            # One analysis for the whole loop: each iteration has
                            # new values on the same pattern.
                            _A_t = L_t.tocsr()
                            if thermal_lu is None or not thermal_lu.refactor(_A_t):
                                if thermal_lu is not None:
                                    thermal_lu.free()
                                thermal_lu = _HeldUnsymFactor(_A_t)
                            del _A_t
                        v_solve, solver_method, _, residual_norm = \
                            _solve_robust(
                                L_t, r_solve, symmetric=matrix_is_symmetric,
                                row_describer=_describe_solver_row,
                                forward_factor=thermal_lu,
                            )
                        if thermal_lu is not None and solver_method != "pardiso":
                            thermal_lu.free()
                            thermal_lu = None
                    v = v_solve[inverse] if inverse is not None else v_solve
                    L_csc = L_t
                    final_tri_cond = upd_cond

                    max_rise_c = float(np.max(tri_rise)) if tri_rise.size else 0.0
                    log.info(
                        "  thermal iter %d: max rise %.2f K (moved %.3f K)",
                        thermal_iterations, max_rise_c, moved,
                    )
                    if delta < thermal.tolerance_c:
                        break
                else:
                    thermal_converged = False
                    warnings.warn(
                        f"Electro-thermal iteration did not converge in "
                        f"{thermal.max_iterations} iterations (last change "
                        f"{delta:.3f} K > tolerance {thermal.tolerance_c} K). "
                        f"The reported temperature rise and IR drop are the last "
                        f"iterate, not a converged answer.",
                        SolverWarning, stacklevel=2,
                    )
            except BaseException:
                if thermal_lu is not None:
                    thermal_lu.free()
                raise
            if clamped_any:
                warnings.warn(
                    f"Electro-thermal: one or more triangles hit the "
                    f"{thermal.max_rise_c:.0f} K rise clamp. That usually "
                    f"means a micro-sliver of copper carrying an unphysical "
                    f"current density, or a heat-transfer coefficient set far "
                    f"too low - treat the hot spots as suspect.",
                    SolverWarning, stacklevel=2,
                )
            # The slot map and weights are as large as the COO triple; free
            # them before the adjoint solves.
            del refill, lap_geom
        _record_stage(
            timings, "Electro-thermal iteration", _t0,
            f" ({thermal_iterations} iter, max rise {max_rise_c:.2f} K)",
        )

    # --- Adjoint (sensitivity) solves -------------------------------------
    # For each target load, J = V(f) - V(t) = gᵀv with g = e_f - e_t. Its
    # derivative with respect to any conductance in L follows from one extra
    # solve, Lᵀλ = g: dJ/dp = -λᵀ(∂L/∂p)v. The copper-ROI analysis turns
    # λ and v into "where would more copper help this load" (see
    # pdnsolver.sensitivity). Solved against the final L_csc, so thermal
    # conductances are held at their converged values.
    sensitivity: dict[str, dict] = {}
    adjoint_fields: dict[str, _AdjointField] = {}
    targets = []
    for key, elem in prob.sensitivity_targets:
        if not isinstance(elem, problem.CurrentSource):
            continue
        i_f = node_indexer.node_to_global_index.get(elem.f)
        i_t = node_indexer.node_to_global_index.get(elem.t)
        if i_f is None or i_t is None or i_f == i_t:
            continue  # its network was dropped (dead terminal)
        targets.append((key, elem, i_f, i_t))
    sensitivity_skipped = ""
    # Group only after mapping terminals onto the contracted system. The
    # number of distinct columns sets the batch and factor lifetimes.
    groups = tuple(getattr(prob, "sensitivity_groups", ()) or ())
    units = _adjoint_units(targets, inverse, groups, share=_ADJOINT_SHARE_TERMINALS)
    batch_size = max(1, int(_ADJOINT_BATCH))
    trim = _ADJOINT_TRIM_FIELDS
    # After a thermal loop on the LU route the last iterate's factor is
    # already here: its transpose serves the adjoints.
    held: _HeldUnsymFactor | None = thermal_lu
    held_forward = True
    gpu = None
    try:
        if requested_gpu and not run_thermal:
            try:
                from fypa import _cudss
            except ImportError as exc:
                log.warning("cuDSS backend unavailable (%s). Using CPU.", exc)
            else:
                if L_csc.shape[0] < _cudss._MIN_DOF:
                    cudss_skipped = "small"
                gpu = _cudss.forward(
                    L_csc, r_solve, matrix_is_symmetric, run_thermal,
                    _csr_fingerprint, _available_memory,
                    _DIRECT_SOLVE_REL_TOL, _DIRECT_SOLVE_ABS_TOL_FLOOR)
        if gpu is not None and (_sym_solver is not None or _unsym_cache is not None):
            _free_cpu_factors()
        solved = None
        if not run_thermal and gpu is None and low_rank is not None:
            solved = _try_low_rank(L_csc)
            if solved is None:
                L_csc = unsym_terms.full_matrix(L_csc)
        if (gpu is None and not matrix_is_symmetric and _HAVE_PARDISO
                and low_rank is None and held is None
                and (not run_thermal or len(units) > batch_size)):
            _configure_mkl_threads()
            try:
                if run_thermal:
                    held, held_forward = _HeldUnsymFactor(L_csc.T), False
                else:
                    held = _take_forward_factor(L_csc)
            except Exception as e:
                log.warning("Could not hold PARDISO factor (%s) - "
                            "factorising per batch.", e)
        if not run_thermal:
            v, solver_method, residual_norm = _initial_solve(held, gpu, solved)
            if held is not None and solver_method != "pardiso":
                held.free()
                held = None
        # A near-singular forward system also makes Lᵀ unreliable.
        forward_ok = residual_norm <= max(
            _DIRECT_SOLVE_ABS_TOL_FLOOR,
            _DIRECT_SOLVE_REL_TOL * float(np.linalg.norm(r_solve)))
        if targets and not forward_ok:
            sensitivity_skipped = (
                f"the solve did not reach its accuracy tolerance "
                f"(method {solver_method}): the board matrix is near-singular, "
                f"so copper-sensitivity results would be unreliable")
            log.warning(
                "Skipping the %d copper-sensitivity solve(s): %s. Fix the copper "
                "the worst-residual list points at and solve again.",
                len(targets), sensitivity_skipped)
        elif targets:
            _t0 = time.monotonic()
            group_of = {k: name for name, keys in groups for k in keys}
            n_batches = -(-len(units) // batch_size)
            log.info("Solving %d adjoint system(s) for copper sensitivity "
                     "(%d load(s), %d batch(es) of up to %d)", len(units),
                     len(targets), n_batches, batch_size)
            for key, elem, i_f, i_t in targets:
                sensitivity[key] = {
                    "objective_v": float(v[i_f] - v[i_t]),
                    "current_a": float(elem.current),
                }
                if key in group_of:
                    sensitivity[key]["field_group"] = group_of[key]
            kept = total = 0
            cache_fields = n_batches == 1 and (
                gpu is not None
                or solver_method in {"pardiso-sym", "pardiso", _LOW_RANK_METHOD})
            for b0 in range(0, len(units), batch_size):
                chunk = units[b0:b0 + batch_size]
                columns = tuple(rhs for rhs, _keys in chunk)
                fields = _adjoint_fields(
                    L_csc, columns, matrix_is_symmetric, inverse,
                    vindex.mesh_vertex_offsets, trim=trim,
                    row_describer=_describe_solver_row,
                    factor=held, transpose_factor=held_forward,
                    cache=cache_fields, gpu_result=gpu, low_rank=low_rank,
                )
                if gpu is not None and gpu.failed:
                    solver_method = ("cudss-sym+cpu-adjoint" if matrix_is_symmetric
                                     else "cudss+cpu-adjoint")
                if held is not None and held._solver is None:
                    held = None  # A rejected factor was freed during recovery.
                log.info("Copper sensitivity: batch %d/%d done (%d/%d "
                         "systems, %.0fs elapsed)", b0 // batch_size + 1,
                         n_batches, b0 + len(chunk), len(units),
                         time.monotonic() - _t0)
                for (_, keys), (per_mesh, means) in zip(chunk, fields, strict=True):
                    # Reuse a field within this result. Never expose a cached
                    # array to edits made through a previous or future result.
                    if cache_fields:
                        per_mesh = [d.copy() if d is not None else None for d in per_mesh]
                    if trim:
                        total += len(per_mesh)
                        kept += sum(d is not None for d in per_mesh)
                    for key in keys:
                        adjoint_fields[key] = per_mesh, means
                del fields
            if trim:
                log.info("Copper sensitivity: fields kept on %d of %d mesh "
                         "slot(s); the rest are flat", kept, total)
        if (held is not None and not run_thermal and forward_ok
                and _cache_forward_factor(held)):
            held = None  # Exclusive ownership returned to the cache.
    finally:
        if gpu is not None:
            gpu.finish()
        if held is not None:
            held.free()
    if targets and forward_ok:
        _record_stage(timings, "Adjoint (sensitivity) solves", _t0,
                      f" ({len(units)} system(s) for {len(targets)} "
                      f"load(s))")

    # --- Solver diagnostics ----------------------------------------------
    # The residual is measured against the system actually solved (reduced
    # when a contraction was applied). ``_solve_robust`` already computed
    # ``||L_csc·v_solve - r_solve||`` for its fallback check and handed it
    # back - reuse it rather than repeating that 2M-row sparse mat-vec.
    _t0 = time.monotonic()
    # The implicit ground variables are the last n_ground entries. A
    # well-posed solve drives every one to ~0 (each subsystem is balanced);
    # report the worst-balanced as the diagnostic.
    ground_currents = v[N - n_ground:] if n_ground else np.zeros(1)
    ground_node_current = float(
        ground_currents[np.argmax(np.abs(ground_currents))]
    )
    solver_info = SolverInfo(
        ground_node_current=ground_node_current,
        residual_norm=residual_norm,
        method=solver_method,
        thermal_iterations=thermal_iterations,
        thermal_ambient_c=float(thermal.ambient_c) if thermal_iterations else None,
        thermal_spreading=bool(thermal_iterations and getattr(thermal, "board", None) is not None),
        thermal_converged=thermal_converged,
        thermal_clamped=clamped_any,
        max_temperature_rise_c=max_rise_c,
        thin_copper_across=assembly.thin_copper_across,
        mesh_reused=mesh_reused,
        sensitivity_skipped=sensitivity_skipped,
        cudss_skipped=cudss_skipped or (
            "retry" if requested_gpu and not solver_method.startswith("cudss") else ""),
    )
    _record_stage(timings, "Solver diagnostics", _t0)

    # A regularised / best-effort fallback that never reached tolerance
    # produces a normal-looking solution object - surface it the same way the
    # ground-current diagnostic is surfaced, so callers (and the GUI's
    # captured-warnings panel) see that the numbers are unreliable instead of
    # only a log.info buried in the solve log.
    residual_tol = max(_DIRECT_SOLVE_ABS_TOL_FLOOR,
                       _DIRECT_SOLVE_REL_TOL * float(np.linalg.norm(r_solve)))
    if residual_norm > residual_tol:
        warnings.warn(
            f"Linear solve did not reach tolerance: residual "
            f"{residual_norm:.4g} > {residual_tol:.4g} (method "
            f"'{solver_method}'). The matrix is near-singular - usually an "
            "isolated copper region connected only via lumped elements, or a "
            "fragmented net with a barely-there return path. Voltages in the "
            "near-floating region are unreliable.",
            SolverWarning,
        )

    # Trigger on the ground current RELATIVE to the size of the solve, not on
    # an absolute atol. A fixed absolute tolerance (np.isclose's default 1e-8 A)
    # is simultaneously too strict on a 100 A board - where a healthy 1e-6 A
    # solve residual would trip a scary warning - and too lax on a µA-scale
    # problem. The size is the loads' set current (each one's magnitude: a
    # signed sum can cancel to nothing), or what the sources deliver when no
    # load draws any. The sources' currents come out of the solution, so they
    # only count when the solve reached its residual tolerance.
    solve_is_sound = residual_norm <= residual_tol
    load_current, source_current = _ground_current_scale(
        filtered_networks, node_indexer, v)
    if not solve_is_sound:
        source_current = 0.0
    current_scale = load_current if load_current > 0.0 else source_current
    ground_current_tol = max(_GROUND_CURRENT_FLOOR_A,
                             _GROUND_CURRENT_PER_AMP * current_scale)
    if abs(ground_node_current) > ground_current_tol and solve_is_sound:
        # Over the limit, but perhaps only by round-off, which that limit
        # knows nothing of: it follows the rail voltages, so a board with a
        # high rail and little or no load current sits above the limit on a
        # perfectly good solve. Work out what round-off allows (a pass over
        # the matrix entries, so only done here) and add it. A solve that
        # missed its residual tolerance gets no such allowance, and floating
        # copper's potential does not count towards it: neither is round-off.
        rail_voltage = sum(
            abs(float(elem.voltage))
            for net in filtered_networks for elem in net.elements
            if isinstance(elem, (problem.VoltageSource,
                                 problem.VoltageRegulator)))
        roundoff = _ground_roundoff_a(
            assembly, net_rows, net_cols, net_vals, v, inverse,
            v_cap=rail_voltage)
        ground_current_tol += _GROUND_ROUNDOFF_FACTOR * roundoff
        log.debug("Ground node current %.4g A: round-off figure %.4g A, "
                  "limit %.4g A", ground_node_current, roundoff,
                  ground_current_tol)
    if abs(ground_node_current) > ground_current_tol:
        # This is a warning, but we still continue to produce the solution object
        # since it may still be useful for the user.
        if load_current > 0.0:
            share = (f"{abs(ground_node_current) / load_current * 100.0:.3g}% of "
                     f"total sink current {load_current:.4g} A")
        else:
            share = "with no sink current in the solve"
        warnings.warn(
            f"Ground node current is not zero ({ground_node_current:.4g} A, "
            f"{share}). "
            "Likely causes: isolated GND copper regions with no via path to the "
            "reference node, or GND return pins landing on copper not reachable "
            "from the chosen reference.  Relative voltage-drop patterns are still "
            "qualitatively correct, but absolute values are unreliable.",
            SolverWarning,
        )

    # And now we just grab the final solution vector and reconstruct it back
    # into a solution object for easier consumption by the caller.
    _t0 = time.monotonic()
    log.info("Producing the solution object")
    layer_solutions = produce_layer_solutions(
        prob.layers,
        vindex,
        meshes,
        mesh_index_to_layer_index,
        v,
        disconnected_meshes_by_layer,
        tri_temperature_rise=tri_rise,
        tri_conductance=final_tri_cond,
        adjoints=adjoint_fields,
    )
    _record_stage(timings, "Solution object", _t0)

    _total = time.monotonic() - _total_t0
    log.info(f"Total solve time: {_total:.2f}s "
             f"(from inside pdnsolver.solver.solve)")
    _log_timing_breakdown(timings, _total)

    return Solution(problem=prob, layer_solutions=layer_solutions,
                    solver_info=solver_info, sensitivity=sensitivity)

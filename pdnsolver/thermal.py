"""Board thermal model for the coupled electro-thermal solve.

The default electro-thermal model (``ThermalConfig`` with no ``board``) is
local: each triangle sheds its own heat straight to ambient, so a hot neck
never warms its neighbours and a pour never acts as the heatsink it is. That
over-states the rise of small hot features many times over.

This module adds lateral spreading. The board is a stack of copper-layer
sheets on a square finite-difference grid over the board outline:

* **In plane**, each layer's sheet conducts ``k_cu·t_cu·coverage`` - the
  fraction of the cell covered by copper of *any* net, since all copper
  spreads heat - plus half of each touching laminate's ``k_xy·t``.
* **Through the board**, neighbouring layers couple through the laminate
  between them (``k_z·A/t``, FR-4 being ~2.7x worse through-plane than in
  plane) and through plated barrels (``k_cu·A_wall/dz``) wherever a via or
  plated hole spans both.
* **To ambient**, the two outer layers convect, each at half the combined
  both-faces coefficient the user gives (so one setting means the same as in
  the local model).

Heat comes from the copper's I²R (triangle by triangle, binned into the cell
holding each triangle's centroid) and from lumped parts the solver marks
(via barrels, series parts, regulator conversion loss), at their pads.

The conductance matrix does not depend on temperature, so it is factorised
once; each electro-thermal iteration is one back-substitution. A trace much
narrower than a cell reads its cell's mean temperature, so the hottest
sliver of a thin neck reads low by however much it is hotter than its cell.

Units: millimetres, watts, kelvin. Conductivities are given in W/(m·K) and
heat-transfer coefficients in W/(m²·K), and converted here.
"""
from __future__ import annotations

import logging
import math
import threading
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial

import numpy as np
import scipy.sparse
import scipy.sparse.linalg
import scipy.spatial

log = logging.getLogger(__name__)

K_COPPER_W_PER_MK = 390.0
# FR-4: about 0.8 W/(m·K) in plane, 0.3 through the glass weave.
K_LAMINATE_XY_W_PER_MK = 0.8
K_LAMINATE_Z_W_PER_MK = 0.3
# Grid: cells per layer aimed for, and the finest / coarsest cell allowed.
TARGET_CELLS_PER_LAYER = 40_000
# Whole-stack unknowns allowed: PARDISO factorises 640k in ~3 s; SuperLU
# needed >12 GB for the same matrix, so it gets a far smaller grid.
MAX_UNKNOWNS_PARDISO = 700_000
MAX_UNKNOWNS_SUPERLU = 150_000
MIN_CELL_MM = 0.1
# Cells in the outline's bounding box, on all layers. An L-shaped or frame
# board has several times more than MAX_UNKNOWNS of them; no board has this many.
MAX_GRID_CELLS = 20_000_000
# Pillow's polygon fill compares every edge with every other.
MAX_RING_POINTS = 50_000
MAX_CELL_MM = 3.0
# Supersampling per cell side when rasterising copper coverage.
_COVERAGE_SUPERSAMPLE = 3


@dataclass
class ThermalLayer:
    """One copper layer of the stack, top to bottom."""
    copper_thickness_mm: float
    # Every net's copper on this layer (any shapely areal geometry).
    copper: object
    # Laminate between this layer and the next one down (0 for the last).
    dielectric_below_mm: float = 0.0


@dataclass
class ThermalVia:
    """A plated barrel conducting heat between layers ``top`` and ``bottom``
    (indices into the layer list, inclusive)."""
    x_mm: float
    y_mm: float
    top: int
    bottom: int
    # Copper cross-section of the barrel wall (plus any conductive fill
    # expressed as copper), mm².
    copper_area_mm2: float


@dataclass
class ThermalBoard:
    """A factorised board thermal model; see the module docstring.

    Build it with :func:`build_thermal_board`. ``problem_layer_map[i]`` is
    the thermal layer of the solver's ``prob.layers[i]`` (``-1`` when it is
    unknown - its heat is then dropped, and the loop warns)."""
    x0: float
    y0: float
    dx: float
    nx: int
    ny: int
    n_layers: int
    # Flat index of each (layer, cell) unknown, -1 outside the board.
    unknown_of: np.ndarray            # (n_layers, ny, nx) int64
    n_unknowns: int
    problem_layer_map: list[int] = field(default_factory=list)
    _factor: Callable[[np.ndarray], np.ndarray] | None = None
    # Called by :meth:`close` to release the factorisation (PARDISO keeps
    # it in MKL memory the garbage collector cannot see).
    _release: Callable[[], object] | None = None
    # Summary for the log / tests.
    info: dict = field(default_factory=dict)

    def close(self) -> None:
        """Free the factorisation. Safe to call more than once."""
        release, self._release = self._release, None
        self._factor = None
        if release is not None:
            try:
                release()
            except Exception:       # pragma: no cover - best effort
                pass

    # --- lookup --------------------------------------------------------

    def cell_of(self, x: np.ndarray, y: np.ndarray
                ) -> tuple[np.ndarray, np.ndarray]:
        """Grid (row, column) of points, clamped onto the grid."""
        col = np.clip(((np.asarray(x) - self.x0) / self.dx).astype(np.int64),
                      0, self.nx - 1)
        row = np.clip(((np.asarray(y) - self.y0) / self.dx).astype(np.int64),
                      0, self.ny - 1)
        return row, col

    def unknown_at(self, layer: np.ndarray, x: np.ndarray, y: np.ndarray
                   ) -> np.ndarray:
        """Unknown index at (layer, x, y); points off the board snap to the
        nearest on-board cell of that layer (copper at the very edge of a
        coarse grid), and ``-1`` stays only for an unknown layer."""
        layer = np.asarray(layer, dtype=np.int64)
        row, col = self.cell_of(x, y)
        out = np.full(layer.shape, -1, dtype=np.int64)
        ok = (layer >= 0) & (layer < self.n_layers)
        out[ok] = self.unknown_of[layer[ok], row[ok], col[ok]]
        miss = ok & (out < 0)
        if np.any(miss):
            out[miss] = self._nearest_inside(layer[miss], row[miss], col[miss])
        return out

    def _nearest_inside(self, layer, row, col) -> np.ndarray:
        inside_r, inside_c = np.nonzero(self.unknown_of[0] >= 0)
        if inside_r.size == 0:
            return np.full(layer.shape, -1, dtype=np.int64)
        tree = scipy.spatial.KDTree(np.column_stack([inside_r, inside_c]))
        _d, j = tree.query(np.column_stack([row, col]))
        return self.unknown_of[layer, inside_r[j], inside_c[j]]

    # --- solve ---------------------------------------------------------

    def solve(self, heat_w: np.ndarray) -> np.ndarray:
        """Temperature rise (K) of every unknown for a heat input (W) per
        unknown."""
        if self._factor is None:
            raise RuntimeError("thermal board is closed")
        return np.asarray(self._factor(np.asarray(heat_w, dtype=np.float64)))

    def rise_for(
        self,
        tri_layer: np.ndarray, tri_cx: np.ndarray, tri_cy: np.ndarray,
        tri_power_w: np.ndarray,
        point_layer: np.ndarray | None = None,
        point_x: np.ndarray | None = None,
        point_y: np.ndarray | None = None,
        point_power_w: np.ndarray | None = None,
    ) -> np.ndarray:
        """Temperature rise of each triangle (its cell's) for the given
        triangle and point heat sources. Layers are *thermal* layers."""
        return self.prepare_triangles(tri_layer, tri_cx, tri_cy)(
            tri_power_w, point_layer, point_x, point_y, point_power_w)

    def prepare_triangles(
        self, layer: np.ndarray, x: np.ndarray, y: np.ndarray,
    ) -> Callable[..., np.ndarray]:
        """Locate the fixed centroids once. Point heat sources can still move."""
        u_tri = self.unknown_at(layer, x, y)
        missing = np.any(u_tri < 0)
        return partial(self._rise_for_cells, u_tri, u_tri >= 0 if missing else None)

    def _rise_for_cells(
        self, u_tri: np.ndarray, ok: np.ndarray | None, tri_power_w: np.ndarray,
        point_layer: np.ndarray | None = None, point_x: np.ndarray | None = None,
        point_y: np.ndarray | None = None, point_power_w: np.ndarray | None = None,
    ) -> np.ndarray:
        heat = np.zeros(self.n_unknowns, dtype=np.float64)
        if ok is None:
            np.add.at(heat, u_tri, tri_power_w)
        else:
            np.add.at(heat, u_tri[ok], np.asarray(tri_power_w)[ok])
        if point_power_w is not None and len(point_power_w):
            if point_layer is None or point_x is None or point_y is None:
                raise ValueError("point_power_w needs point_layer, point_x and point_y")
            u_pt = self.unknown_at(point_layer, point_x, point_y)
            okp = u_pt >= 0
            np.add.at(heat, u_pt[okp], np.asarray(point_power_w)[okp])
        t = self.solve(heat)
        if ok is None:
            return np.asarray(t[u_tri], dtype=np.float64)
        rise = np.zeros(u_tri.shape, dtype=np.float64)
        rise[ok] = t[u_tri[ok]]
        return rise


# --- One board model kept between solves -------------------------------------
# The conductance matrix depends only on the layout, the stackup and the
# heat-transfer coefficient, so a second solve of the same design (a load
# edit, a gain iteration, a sweep) can reuse the model and its factor instead
# of rasterising the copper and factorising again: 3 to 4 s on a large board.
#
# A solve *borrows* the board (:func:`take_board`) and hands it back when it
# is done (:func:`return_board`), so the cache never holds a factor a solve is
# using. Freeing the cache in between (a cancelled solve) raises the
# generation, and the board in flight is then closed instead of kept.
_cache: tuple[tuple, list, ThermalBoard] | None = None
_generation = 0
_cache_lock = threading.Lock()
_BOARD_SMALL_BYTES = 1 << 30
# The grid is capped at MAX_UNKNOWNS_PARDISO, whose factor on a 16-layer
# board measured 2.05 GiB.
_BOARD_CACHE_BYTES = 3 << 30


def _same_parts(refs: list, parts: list) -> bool:
    # Geometries are immutable: the same objects are the same copper.
    return len(refs) == len(parts) and all(
        ref() is part for ref, part in zip(refs, parts, strict=True))


def take_board(key: tuple, parts: list) -> tuple[ThermalBoard | None, int]:
    """Borrow the kept board if it was built from ``key`` and these copper
    geometries (compared by identity). Returns ``(board or None,
    generation)``: pass the generation to :func:`return_board`. A board that
    does not match is closed, since only one is kept."""
    global _cache
    with _cache_lock:
        entry, _cache = _cache, None
        generation = _generation
    if entry is None:
        return None, generation
    if entry[0] == key and _same_parts(entry[1], parts):
        return entry[2], generation
    entry[2].close()
    return None, generation


def return_board(key: tuple, parts: list, board: ThermalBoard, generation: int,
                 available_memory: Callable[[], int]) -> bool:
    """Keep ``board`` for the next solve. Returns ``False`` when it was not
    kept and the caller must close it: the cache was freed meanwhile, the
    factor's size is unknown or too large, or free memory is short (at least
    four times the factor, and 2 GiB, or 8 GiB for a factor above 1 GiB)."""
    global _cache
    size = board.info.get("factor_bytes")
    if board._factor is None or not size or size > _BOARD_CACHE_BYTES:
        return False
    required = max(2 << 30 if size <= _BOARD_SMALL_BYTES else 8 << 30, 4 * size)
    try:
        if available_memory() < required:
            return False
        refs = [weakref.ref(part) for part in parts]
    except Exception:
        return False
    with _cache_lock:
        if _generation != generation or _cache is not None:
            return False
        _cache = key, refs, board
    return True


def free_board_cache() -> None:
    """Close the kept board and stop a board in flight from being kept."""
    global _cache, _generation
    with _cache_lock:
        entry, _cache = _cache, None
        _generation += 1
    if entry is not None:
        entry[2].close()


def forget_board_cache() -> None:
    """Drop the kept board without calling into its native factor: for use
    after a solve thread was killed and may have been inside it."""
    global _cache, _generation, _cache_lock
    _cache = None
    _generation += 1
    _cache_lock = threading.Lock()


def _thinned(ring, tol_mm: float) -> np.ndarray:
    """The ring's points without those within ``tol_mm`` of the last one kept.
    One pass, since simplifying by splitting can take the square of a count
    this high."""
    import shapely

    keep: list[tuple[float, float]] = []
    x0 = y0 = float("inf")
    for x, y in shapely.get_coordinates(ring).tolist():
        if not math.hypot(x - x0, y - y0) <= tol_mm:
            keep.append((x, y))
            x0, y0 = x, y
    return np.array(keep)


def _drawable(polys: np.ndarray, tol_mm: float) -> np.ndarray:
    """The polygons, those with very many corners simplified by less than the
    fill can show. Raises ValueError when that is not enough."""
    import shapely

    def largest(p) -> int:
        return int(shapely.get_num_coordinates(shapely.get_rings(p)).max(initial=0))

    big = np.flatnonzero(shapely.get_num_coordinates(polys) > MAX_RING_POINTS)
    if not len(big):
        return polys
    polys = polys.copy()
    for i in big:
        if largest(polys[i]) > MAX_RING_POINTS:
            rings = [_thinned(r, tol_mm) for r in shapely.get_rings(polys[i])]
            rings = rings[:1] + [r for r in rings[1:] if len(r) >= 3]
            if len(rings[0]) < 3:
                polys[i] = shapely.envelope(polys[i])   # smaller than a sample
                continue
            polys[i] = shapely.Polygon(rings[0], rings[1:])
            if largest(polys[i]) > MAX_RING_POINTS:
                raise ValueError("a copper outline has too many corners for "
                                 "the board thermal model")
    return polys


def _coverage(copper, x0, y0, dx, nx, ny) -> np.ndarray:
    """Fraction of each cell covered by ``copper`` (rows = y, cols = x),
    rasterised with Pillow at ``_COVERAGE_SUPERSAMPLE``² samples per cell.
    Each polygon is drawn into its own bounding-box mask (outline filled,
    holes cleared) and OR-ed in, so one net's antipads never erase another
    net's copper."""
    from PIL import Image, ImageDraw

    ss = _COVERAGE_SUPERSAMPLE
    w, h = nx * ss, ny * ss
    img = Image.new("L", (w, h), 0)
    draw = ImageDraw.Draw(img)
    scale = ss / dx

    if copper is None or getattr(copper, "is_empty", True):
        return np.zeros((ny, nx), dtype=np.float64)

    # A GeometryCollection can itself contain collections and MultiPolygons.
    # Drawing opaque masks into the same image is order independent.
    import shapely

    origin = np.array([x0, y0])
    parts = np.asarray([copper], dtype=object)
    while len(parts):
        kind = shapely.get_type_id(parts)
        polys = parts[(kind == shapely.GeometryType.POLYGON) & ~shapely.is_empty(parts)]
        # Extract full rings in bounded groups. Keeping the transform in
        # float64 preserves subpixel coordinates up to Pillow's own rounding.
        for start in range(0, len(polys), 512):
            batch = polys[start:start + 512]
            batch = _drawable(batch, 0.25 / scale)
            rings = shapely.get_rings(batch)
            points = shapely.get_coordinates(rings)
            points -= origin
            points *= scale
            lengths = shapely.get_num_coordinates(rings)
            ends = np.cumsum(lengths, dtype=np.int64).ravel().tolist()
            holes: list[int] = shapely.get_num_interior_rings(batch).tolist()
            ring_index = offset = 0
            for count in holes:
                first, outer_end = offset, ends[ring_index]
                first_hole = ring_index + 1
                ring_index = first_hole + count
                offset = ends[ring_index - 1]
                if outer_end - first < 3:
                    continue
                exterior = points[first:outer_end]
                if not count:
                    draw.polygon(exterior.ravel().tolist(), fill=255)
                    continue
                # Crop each perforated polygon as before. Translating the
                # floats before rasterisation matters near a pixel edge.
                lo_x, lo_y = exterior.min(axis=0)
                hi_x, hi_y = exterior.max(axis=0)
                bx0 = max(math.floor(lo_x), 0)
                by0 = max(math.floor(lo_y), 0)
                bx1 = min(math.ceil(hi_x) + 1, w)
                by1 = min(math.ceil(hi_y) + 1, h)
                if bx1 <= bx0 or by1 <= by0:
                    continue
                mask = Image.new("L", (bx1 - bx0, by1 - by0), 0)
                md = ImageDraw.Draw(mask)
                points[first:offset] -= (bx0, by0)
                md.polygon(exterior.ravel().tolist(), fill=255)
                for k in range(first_hole, ring_index):
                    if ends[k] - ends[k - 1] >= 3:
                        md.polygon(points[ends[k - 1]:ends[k]].ravel().tolist(), fill=0)
                img.paste(255, (bx0, by0, bx1, by1), mask)
        parts = shapely.get_parts(parts[(kind == shapely.GeometryType.MULTIPOLYGON)
                                        | (kind == shapely.GeometryType.GEOMETRYCOLLECTION)])
    a = np.asarray(img, dtype=np.float64).reshape(ny, ss, nx, ss)
    return a.mean(axis=(1, 3)) / 255.0


def build_thermal_board(
    outline,
    layers: list[ThermalLayer],
    vias: list[ThermalVia],
    heat_transfer_w_per_m2k: float,
    cell_mm: float | None = None,
    k_copper: float = K_COPPER_W_PER_MK,
    k_laminate_xy: float = K_LAMINATE_XY_W_PER_MK,
    k_laminate_z: float = K_LAMINATE_Z_W_PER_MK,
) -> ThermalBoard:
    """Assemble and factorise the board model.

    ``outline`` is the board's shapely polygon (cells whose centre lies in
    it are board). ``heat_transfer_w_per_m2k`` is the *combined* both-faces
    coefficient, as in the local model; each outer face gets half."""
    import shapely

    if not layers:
        raise ValueError("thermal board needs at least one copper layer")
    minx, miny, maxx, maxy = outline.bounds
    width, height = maxx - minx, maxy - miny
    if cell_mm is None:
        # Cells per layer, held down so the whole stack stays factorisable:
        # SuperLU's fill on a layered grid makes it the binding limit.
        cap = MAX_UNKNOWNS_PARDISO if _have_pardiso() else MAX_UNKNOWNS_SUPERLU
        per_layer = min(TARGET_CELLS_PER_LAYER, cap // max(len(layers), 1))
        cell_mm = math.sqrt(max(outline.area, 1e-6) / max(per_layer, 1))
    dx = float(min(max(cell_mm, MIN_CELL_MM), MAX_CELL_MM))
    nx = max(1, int(math.ceil(width / dx)))
    ny = max(1, int(math.ceil(height / dx)))
    n_l = len(layers)
    if nx * ny * n_l > MAX_GRID_CELLS:
        raise ValueError(f"the board outline spans {width:.4g} x {height:.4g} mm, "
                         "too large for the board thermal model")

    cx = minx + (np.arange(nx) + 0.5) * dx
    cy = miny + (np.arange(ny) + 0.5) * dx
    gx, gy = np.meshgrid(cx, cy)
    inside = shapely.contains_xy(outline, gx, gy)
    if not np.any(inside):
        raise ValueError("thermal board outline contains no grid cell")
    n_in = int(np.count_nonzero(inside))
    cell_index = np.full((ny, nx), -1, dtype=np.int64)
    cell_index[inside] = np.arange(n_in)
    unknown_of = np.full((n_l, ny, nx), -1, dtype=np.int64)
    for li in range(n_l):
        unknown_of[li][inside] = li * n_in + cell_index[inside]
    n_unk = n_l * n_in

    k_cu = k_copper * 1e-3              # W/(mm·K)
    k_xy = k_laminate_xy * 1e-3
    k_z = k_laminate_z * 1e-3
    area = dx * dx

    rows: list[np.ndarray] = []
    cols: list[np.ndarray] = []
    vals: list[np.ndarray] = []

    def _couple(a: np.ndarray, b: np.ndarray, g: np.ndarray) -> None:
        rows.extend((a, b, a, b))
        cols.extend((a, b, b, a))
        vals.extend((g, g, -g, -g))

    copper_cover = []
    for li, lay in enumerate(layers):
        cov = _coverage(lay.copper, minx, miny, dx, nx, ny)
        copper_cover.append(float(cov[inside].mean()))
        lam_above = 0.5 * layers[li - 1].dielectric_below_mm if li > 0 else 0.0
        lam_below = 0.5 * lay.dielectric_below_mm if li < n_l - 1 else 0.0
        sheet = (k_cu * lay.copper_thickness_mm * cov
                 + k_xy * (lam_above + lam_below))       # W/K per square
        u = unknown_of[li]
        # x-neighbours, then y-neighbours: series of two half cells.
        for ua, ub, ga, gb in (
                (u[:, :-1], u[:, 1:], sheet[:, :-1], sheet[:, 1:]),
                (u[:-1, :], u[1:, :], sheet[:-1, :], sheet[1:, :])):
            ok = (ua >= 0) & (ub >= 0)
            g = 2.0 * ga[ok] * gb[ok] / np.maximum(ga[ok] + gb[ok], 1e-30)
            _couple(ua[ok], ub[ok], g)

    # Laminate between neighbouring layers, plus barrels.
    barrel_g = np.zeros((max(n_l - 1, 0), ny, nx), dtype=np.float64)
    if vias:
        # Along a layer pair, each via's vertical path has the same length.
        # Keep via order in add.at so even coincident barrels sum identically.
        via_xy = np.array([(v.x_mm, v.y_mm) for v in vias], dtype=np.float64)
        walls = np.fromiter((v.copper_area_mm2 for v in vias), dtype=np.float64)
        if not (np.all(np.isfinite(via_xy)) and np.all(np.isfinite(walls))):
            raise ValueError("thermal via coordinates and copper areas must be finite")
        c, r = np.clip((via_xy - (minx, miny)) / dx,
                       0, (nx - 1, ny - 1)).astype(np.intp).T
        first = np.fromiter((v.top for v in vias), dtype=np.intp)
        last = np.fromiter((v.bottom for v in vias), dtype=np.intp)
    for li in range(n_l - 1):
        if vias:
            on = (first <= li) & (last > li) & (walls > 0.0)
            dz = (layers[li].dielectric_below_mm
                  + 0.5 * (layers[li].copper_thickness_mm
                           + layers[li + 1].copper_thickness_mm))
            np.add.at(barrel_g[li], (r[on], c[on]), k_cu * walls[on] / max(dz, 1e-6))
        t = max(layers[li].dielectric_below_mm, 1e-6)
        g = k_z * area / t + barrel_g[li]
        a, b = unknown_of[li][inside], unknown_of[li + 1][inside]
        _couple(a, b, g[inside])

    # Convection from the outer faces (each half the combined coefficient).
    h_face = 0.5 * max(heat_transfer_w_per_m2k, 0.0) * 1e-6     # W/(mm²·K)
    faces = [0] if n_l == 1 else [0, n_l - 1]
    for li in faces:
        # A single layer has both its faces exposed.
        share = 2.0 if n_l == 1 else 1.0
        u = unknown_of[li][inside]
        rows.append(u)
        cols.append(u)
        vals.append(np.full(u.shape, share * h_face * area))

    A = scipy.sparse.coo_matrix(
        (np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
        shape=(n_unk, n_unk)).tocsc()
    if h_face <= 0.0:
        # No path to ambient makes A singular; tie it weakly so the solve
        # stays defined (the caller warns about a zero coefficient).
        A = A + scipy.sparse.identity(n_unk, format="csc") * 1e-12
    factor, release, method = _factorize_spd(A)
    board = ThermalBoard(
        x0=minx, y0=miny, dx=dx, nx=nx, ny=ny, n_layers=n_l,
        unknown_of=unknown_of, n_unknowns=n_unk, _factor=factor,
        _release=release,
        info={"cell_mm": dx, "cells_per_layer": n_in, "layers": n_l,
              "unknowns": n_unk, "vias": len(vias),
              "copper_cover": copper_cover, "factor": method,
              # 0 when the solver reports no size: such a board is not kept.
              "factor_bytes": int(getattr(factor, "factor_bytes", 0))},
    )
    log.info("Thermal board: %d x %d cells of %.3g mm (%d on the board) x %d "
             "layer(s), %d plated barrel(s), %d unknowns (%s)", nx, ny, dx,
             n_in, n_l, len(vias), n_unk, method)
    return board


def _have_pardiso() -> bool:
    try:
        import pypardiso  # noqa: F401
        return True
    except Exception:
        return False


def _factorize_spd(A) -> tuple[Callable[[np.ndarray], np.ndarray],
                             Callable[[], object] | None, str]:
    """Factorise the (symmetric positive-definite) board matrix once.

    MKL PARDISO when available, in a solver instance of its own so the
    electrical solve's cached factorisation is left alone, in SPD mode on
    the upper triangle (2.6 s for 640k unknowns on a 16-layer board).
    SuperLU otherwise - whose fill on a layered 3-D grid grows fast, which
    is why :func:`build_thermal_board` coarsens the grid when PARDISO is
    missing. Returns ``(solve(b), release(), method)``. A PARDISO ``solve``
    carries the factor's size as ``solve.factor_bytes``."""
    if _have_pardiso():
        try:
            import pypardiso
            upper = scipy.sparse.triu(A, format="csr")
            upper.sort_indices()
            ps = pypardiso.PyPardisoSolver(mtype=2)
            # Each board owns a distinct PARDISO instance. Phase 0 keeps
            # symbolic storage for reuse. This instance needs phase -1.
            release = partial(ps.free_memory, everything=True)
            try:
                ps.factorize(upper)
            except BaseException:
                try:
                    release()
                except Exception:
                    log.debug("Could not release failed thermal factor", exc_info=True)
                raise

            def _solve(b):
                return ps.solve(upper, b)
            try:
                # oneMKL reports permanent symbolic and factor memory in KiB.
                size = int(ps.iparm[15] + ps.iparm[16]) * 1024 + (
                    upper.data.nbytes + upper.indices.nbytes + upper.indptr.nbytes)
            except Exception:       # pragma: no cover - runtime specific
                size = 0
            setattr(_solve, "factor_bytes", max(size, 0))  # noqa: B010
            return _solve, release, "pardiso"
        except Exception as exc:    # pragma: no cover - MKL specific
            log.warning("Thermal board: PARDISO failed (%s); using SuperLU.",
                        exc)
    return scipy.sparse.linalg.factorized(A.tocsc()), None, "superlu"


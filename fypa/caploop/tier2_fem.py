"""Tier 2 - plane-pair spreading inductance by FEM.

The closed form in :mod:`fypa.caploop.tier1` assumes an unbroken cavity. Real
power planes are split and perforated, which is exactly where that assumption
fails and where a solve pays for itself. This module uses the same 2-D
P1 (cotangent-Laplacian) finite elements and Triangle mesher as the DC solve,
through :mod:`pdnsolver.fem`, exploiting the duality between DC spreading
*resistance* and magnetostatic spreading *inductance*.

**The duality.** A plane pair of separation ``h`` carries equal and opposite
sheet currents. Its inter-plane potential ``Φ`` obeys
``∇·((1/(μ0·h))·∇Φ) = 0`` with current injected at ports - the same PDE the
DC solve applies to ``∇·(σ·t·∇V) = 0``. So a sheet whose coefficient is
``1/(μ0·h)`` (units 1/H per square, not siemens; kept in a
:class:`pdnsolver.problem.Layer`'s ``conductance``) and 1 A between two
ports yield a solved "potential" difference that **is** the spreading
inductance in henries. No scaling anywhere else.

**Ports.** A capacitor's port is the place its escape vias carry current
between the two planes - a single port in the 2-D cavity field, not one port
per side. It is a disc of a set radius round every via, one equipotential
node. The cavity sheet (the intersection of the two planes' copper) has an
anti-pad hole exactly there, of whatever size the design rules gave it. The
port must not depend on that size: the via term of
:mod:`fypa.caploop.partial` carries on from the port's radius down to the
barrel, so a port of any other radius leaves a gap or counts some twice. The
hole round a port's own via is therefore filled in before the sheet is meshed
(:func:`fill_port_holes`). The field between the planes goes on across it.

**The port matrix.** Injecting 1 A at one capacitor and reading ``Φ`` at
*every* port gives a column of the N-port transfer inductance matrix
``L[i][j] = Φ_j(I_i = 1) − Φ_ic`` for free - diagonal entries are each cap's
self spreading inductance (what the Capacitors tab shows), off-diagonals the
cap↔cap coupling through the shared cavity that a future PDN-impedance
``Z(f) = jωL + branch RLCs`` needs and which cannot be recovered from
scalars after the fact.

Which port is driven changes only the right-hand side - the mesh and the
stiffness matrix are identical for every column - so the cavity is meshed,
assembled and factorised **once** and all N columns are solved together
(:func:`solve_cavity_matrix`).
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field

import numpy as np
import shapely
import shapely.geometry

import pdnsolver.problem as _pp
from pdnsolver import fem
from pdnsolver import mesh as _mesh

from fypa.caploop.constants import MU0_H_PER_MM, CapLoopSettings
from fypa.caploop.identify import (
    CapInstance,
    associate_escape_vias,
)
from fypa.caploop.tier1 import _MIN_PORT_RADIUS_MM, _via_radius

log = logging.getLogger(__name__)

# How far from a via its cavity copper may be, in port radii.
_PORT_REACH = 8.0
# The fill of a port's hole, in distances from the via to the nearest copper.
# At 1.0 it would only touch the sides of a slot; a round hole is filled whole.
_HOLE_FILL = 1.5


class Tier2Error(Exception):
    """Raised when a cavity problem cannot be posed at all."""


@dataclass(frozen=True)
class Tier2Result:
    """Per-capacitor Tier-2 outcome."""
    designator: str
    spread_h: float | None       # self spreading inductance (henries)
    cavity_key: str
    target_label: str
    reason: str = ""             # non-empty when spread_h is None


@dataclass
class CavityMatrix:
    """N-port transfer-inductance matrix for one cavity, referenced to the
    IC port. ``matrix[i][j]`` is the potential at port ``j`` (henries) when
    1 A is injected at port ``i`` and drawn from the IC port. The diagonal is
    each cap's self spreading inductance; reciprocity makes it symmetric.

    Persisted with the Capacitors-tab row cache so a later PDN-impedance
    analysis can compose ``Z(f) = jωL + branch RLCs`` without re-solving.
    """
    cavity_key: str
    rail_group: str
    target_label: str
    h_cav_mm: float
    labels: tuple[str, ...]                 # cap designators, matrix order
    matrix: np.ndarray = field(repr=False)  # (n, n) henries


@dataclass(frozen=True)
class _Port:
    """A cavity port: one equipotential node spread over a via cluster.

    ``region`` is the *union* of one disc per via - never their convex hull.
    The solver's equipotential-patch machinery claims each mesh vertex for the
    first connection that covers it, so a hull over a device's spread-out pins
    would silently swallow the ports of any capacitor mounted inside that
    device's footprint, tie them to the device's node, and report their
    spreading inductance as exactly zero. A union covers only the vias.

    It is a *single* node: every vertex under any of its discs is merged
    into one degree of freedom (:func:`_port_groups`).
    """
    label: str
    points: tuple[shapely.geometry.Point, ...]   # the via of each disc
    region: shapely.geometry.base.BaseGeometry   # their union
    discs: tuple[shapely.geometry.Polygon, ...]
    geom_index: int      # which cavity polygon it sits on


def sheet_coefficient(h_cav_mm: float) -> float:
    """Sheet inverse-inductance (1/H per square) for a cavity of height
    ``h_cav_mm`` - the value fed to ``Layer.conductance`` under the duality."""
    if h_cav_mm <= 0.0:
        raise Tier2Error(f"non-physical cavity height {h_cav_mm}")
    return 1.0 / (MU0_H_PER_MM * h_cav_mm)


# --- geometry -----------------------------------------------------------------

def _as_multipolygon(geom) -> shapely.geometry.MultiPolygon:
    if geom.is_empty:
        return shapely.geometry.MultiPolygon([])
    if geom.geom_type == "Polygon":
        return shapely.geometry.MultiPolygon([geom])
    if geom.geom_type == "MultiPolygon":
        return geom
    polys = [g for g in getattr(geom, "geoms", []) if g.geom_type == "Polygon"]
    return shapely.geometry.MultiPolygon(polys)


def build_cavity_sheet(
    layer_rail: int,
    layer_return: int,
    rail_net_indices: set[int],
    return_net_indices: set[int],
    net_layer_shapes: dict[tuple[int, int], shapely.geometry.base.BaseGeometry],
    h_cav_mm: float,
    name: str,
) -> _pp.Layer:
    """The 2-D cavity domain: where rail copper on one layer faces return
    copper on the other.

    Return current only exists where *both* planes do, so the intersection is
    the honest domain - it is what makes splits and anti-pad perforations
    change the answer. Both inputs already carry their anti-pads, pullback and
    thermal reliefs (``fypa.altium_geometry._plane_sheet_polygon``), so no
    extra anti-pad punching is needed on a normal Altium plane.
    """
    def _side(layer_id: int, nets: set[int]):
        parts = [net_layer_shapes[(layer_id, ni)]
                 for ni in nets if (layer_id, ni) in net_layer_shapes]
        parts = [p for p in parts if not p.is_empty]
        if not parts:
            return None
        return shapely.union_all(parts)

    rail = _side(layer_rail, rail_net_indices)
    ret = _side(layer_return, return_net_indices)
    if rail is None or ret is None:
        raise Tier2Error("cavity layer carries no copper for its net group")
    cavity = _as_multipolygon(rail.intersection(ret))
    if cavity.is_empty:
        raise Tier2Error("rail and return copper do not overlap")
    return _pp.Layer(shape=cavity, name=name,
                     conductance=sheet_coefficient(h_cav_mm))


def fill_port_holes(polys: list[shapely.geometry.Polygon],
                    xys, reaches) -> list[shapely.geometry.Polygon]:
    """``polys`` with the hole round each port via filled in.

    A via that lies off the copper is joined to the nearest polygon, if that
    is within its ``reach``, by a disc half as wide again as the distance.
    A disc is kept clear of the other polygons, so a split in a plane is never
    bridged. A via on copper changes nothing."""
    polys = list(polys)
    if not polys or not len(xys):
        return polys
    pts = shapely.points(np.asarray(xys, dtype=float).reshape(-1, 2))
    gap = shapely.distance(np.asarray(polys, dtype=object)[:, None], pts)
    nearest = np.argmin(gap, axis=0)
    gap = gap[nearest, np.arange(len(pts))]
    off = (gap > 0.0) & (gap <= np.asarray(reaches, dtype=float))
    for i in np.unique(nearest[off]).tolist():
        mine = off & (nearest == i)
        fill = shapely.union_all(
            shapely.buffer(pts[mine], _HOLE_FILL * gap[mine]))
        others = [p for k, p in enumerate(polys)
                  if k != i and p.intersects(fill)]
        if others:
            fill = fill.difference(shapely.union_all(others).buffer(0.01))
        joined = _as_multipolygon(polys[i].union(fill))
        poly = max(joined.geoms, key=lambda g: g.area)
        # What is left of a hole that was not round is copper too when it is
        # only a sliver: it would cost thousands of tiny elements.
        sliver = 0.05 * math.pi * float(np.max(_HOLE_FILL * gap[mine])) ** 2
        keep = [r for r in poly.interiors
                if not fill.intersects(r)
                or shapely.geometry.Polygon(r).area > sliver]
        polys[i] = shapely.geometry.Polygon(poly.exterior, keep)
    return polys


def _make_port(label: str, xys: list[tuple[float, float]], radius_mm: float,
               cavity: shapely.geometry.MultiPolygon) -> _Port:
    """A finite-size port over a via cluster: one disc per via, always of the
    radius asked for. The hole each via sits in is filled when the sheet is
    meshed (:func:`_mesh_island`). A via with no cavity copper near it is
    dropped; the port survives as long as one lands.
    """
    radius = max(radius_mm, _MIN_PORT_RADIUS_MM)
    points: list[shapely.geometry.Point] = []
    discs: list[shapely.geometry.Polygon] = []
    geom_index = -1
    for (x, y) in xys:
        centre = shapely.geometry.Point(x, y)
        gap = shapely.distance(np.asarray(cavity.geoms, dtype=object), centre)
        if gap.min() > _PORT_REACH * radius:
            continue
        points.append(centre)
        discs.append(centre.buffer(radius))
        if geom_index < 0:
            geom_index = int(np.argmin(gap))

    if not points:
        raise Tier2Error(f"port {label!r} finds no cavity copper nearby")
    return _Port(label=label, points=tuple(points),
                 region=shapely.union_all(discs), discs=tuple(discs),
                 geom_index=geom_index)


def _min_separation(a: list[tuple[float, float]],
                    b: list[tuple[float, float]]) -> float:
    return min((math.hypot(ax - bx, ay - by)
                for (ax, ay) in a for (bx, by) in b), default=math.inf)


def _cluster_coincident(xys_per_port: list[list[tuple[float, float]]],
                        threshold_mm: float) -> list[int]:
    """Group ports whose vias sit within ``threshold_mm`` of each other.

    Two vias closer than an anti-pad clearance share the same hole in the
    plane: they are one port, not two, and the cavity cannot resolve a
    spreading inductance between them. Boards do this deliberately - a
    capacitor mounted right on an IC's via-in-pad - so it must be reported,
    not silently turned into a zero that looks computed. Returns a
    representative index per port (union-find style).
    """
    n = len(xys_per_port)
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(n):
        for j in range(i + 1, n):
            if _min_separation(xys_per_port[i], xys_per_port[j]) < threshold_mm:
                ri, rj = find(i), find(j)
                if ri != rj:
                    parent[max(ri, rj)] = min(ri, rj)
    return [find(i) for i in range(n)]


def _disjoint_radii(xys_per_port: list[list[tuple[float, float]]],
                    requested: list[float]) -> list[float]:
    """Shrink each port's disc radius so no two ports' discs can touch.

    Overlapping ports share mesh vertices, and the solver claims each vertex
    for the first connection that covers it. The loser then samples a vertex
    belonging to its neighbour's node, which breaks the reciprocity the port
    matrix must obey (``L[i][j] == L[j][i]``) and makes the extracted coupling
    depend on port order. Capping each radius at 45 % of the distance to the
    nearest foreign via keeps the discs disjoint.

    Decoupling capacitors legitimately sit within a millimetre of the device
    they serve, so this fires often; it is a numerical guard, not a warning
    about the layout. Ports whose vias genuinely coincide can't be separated -
    ``_warn_on_overlapping_ports`` reports those.
    """
    out: list[float] = []
    for i, mine in enumerate(xys_per_port):
        nearest = math.inf
        for j, other in enumerate(xys_per_port):
            if i == j:
                continue
            for (ax, ay) in mine:
                for (bx, by) in other:
                    nearest = min(nearest, math.hypot(ax - bx, ay - by))
        cap = 0.45 * nearest if math.isfinite(nearest) else math.inf
        out.append(max(min(requested[i], cap), 0.02))
    return out


# --- ports ---------------------------------------------------------------

def _warn_on_overlapping_ports(cap_ports: list[_Port],
                               ic_port: _Port) -> None:
    """Two ports whose discs overlap share mesh vertices, and the solver's
    equipotential patches claim each vertex for whichever connection reaches
    it first. Electrically they are one port; the extracted coupling between
    them is meaningless. Report rather than silently return a plausible
    number."""
    all_ports = cap_ports + [ic_port]
    for i, a in enumerate(all_ports):
        for b in all_ports[i + 1:]:
            if a.region.intersects(b.region):
                log.warning(
                    "Cavity ports %s and %s overlap - their vias are within a "
                    "via diameter of each other, so they are electrically one "
                    "port; the coupling between them is not meaningful.",
                    a.label, b.label)


# --- the N-port solve ---------------------------------------------------------

def _raise_if_cancelled(cancel_event) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise Tier2Error("cancelled")


def _mesh_island(sheet: _pp.Layer, geom_index: int, ports: list[_Port],
                 mesher_config) -> fem.TriMesh:
    """Mesh the cavity polygon the target sits on, refined at every port disc
    the way the DC solver refines at a pad (:func:`pdnsolver.fem.
    patch_seed_xy`): a vertex at the via, the disc's outline resolved, and
    grading outward. The holes the vias sit in are filled first. Other
    polygons are islands with no path to the target and are not solved."""
    poly = fill_port_holes(
        list(sheet.shape.geoms),
        [(pt.x, pt.y) for port in ports for pt in port.points],
        [_PORT_REACH * math.sqrt(disc.area / math.pi) * 1.01
         for port in ports for disc in port.discs])[geom_index]
    sites = [(disc, pt, k) for k, port in enumerate(ports)
             for disc, pt in zip(port.discs, port.points)]
    centres = np.array([(d.centroid.x, d.centroid.y) for d, _, _ in sites])
    owner = np.array([k for _, _, k in sites])
    chunks = []
    for i, (disc, pt, k) in enumerate(sites):
        other = owner != k
        reach = (0.5 * float(np.min(np.hypot(*(centres[other]
                                                - centres[i]).T)))
                 if other.any() else math.inf)
        chunks.append(fem.patch_seed_xy(disc, (pt.x, pt.y),
                                        mesher_config.maximum_size, reach))
    seeds = np.concatenate(chunks) if chunks else np.empty((0, 2))
    if seeds.shape[0]:
        seeds = seeds[shapely.contains_xy(poly, seeds[:, 0], seeds[:, 1])]
    try:
        mesh = fem.triangulate_config(
            poly, seeds if seeds.shape[0] else None, mesher_config)
    except Exception as e:  # noqa: BLE001 - Triangle's errors are varied
        raise Tier2Error(f"the cavity could not be meshed: {e}") from e
    if mesh.n_tris == 0:
        raise Tier2Error("the cavity could not be meshed")
    return mesh


def _port_groups(mesh: fem.TriMesh, ports: list[_Port]) -> list[np.ndarray]:
    """The mesh vertices each port ties into its one equipotential node: every
    vertex under any of its discs, plus the vertex at its first via (a disc
    clamped for disjointness is often smaller than a cell and covers none).
    A vertex already claimed by an earlier port stays with it, so the groups
    are disjoint; a port left with no vertex of its own gets an empty group."""
    claimed = np.zeros(mesh.n_nodes, dtype=bool)
    groups: list[np.ndarray] = []
    for port in ports:
        seed = fem.nearest_nodes(mesh, np.array([[port.points[0].x,
                                                  port.points[0].y]]))
        nodes = np.union1d(fem.nodes_in(mesh, port.region), seed)
        nodes = nodes[~claimed[nodes]]
        claimed[nodes] = True
        groups.append(nodes)
    return groups


# Memory budget for one block of right-hand sides. The right-hand sides and
# the solutions are dense (M, w) arrays: a 2 M-node cavity with 50
# capacitors would want 800 MB of each in one call. Columns are solved in
# blocks sized to this budget, all against the single factorisation.
_MULTI_RHS_BLOCK_BYTES = 64 << 20
# Relative residual a column must reach; a factorisation that misses it is
# not trusted (the cavity is reported, not given a wrong number).
_RESIDUAL_REL_TOL = 1e-8


def solve_cavity_matrix(
    sheet: _pp.Layer,
    cap_ports: list[_Port],
    ic_port: _Port,
    mesher_config=None,
    progress_cb=None,
    cancel_event=None,
) -> np.ndarray:
    """The (n, n) port inductance matrix, from one mesh and one factorisation.

    ``matrix[i][j] = Φ_j − Φ_ic`` with 1 A injected at cap ``i`` and drawn
    from the IC port. The sheet's stiffness matrix (coefficient
    ``1/(μ0·h)``, see :func:`sheet_coefficient`) is assembled once, each
    port's vertices are merged into one degree of freedom, the IC port is
    the reference (grounded), and all n columns are solved as right-hand
    sides of the same factorisation - only the right-hand side changes from
    one port to the next. The matrix is reciprocal; it is symmetrised to
    remove round-off.

    Ports with no conduction path to the IC (another cavity polygon - a
    split plane between them) yield a NaN row and column: there is no
    meaningful coupling to a port the cavity cannot reach.
    """
    if mesher_config is None:
        mesher_config = _mesh.Mesher.Config()
    n = len(cap_ports)
    matrix = np.full((n, n), np.nan, dtype=np.float64)
    _warn_on_overlapping_ports(cap_ports, ic_port)

    live: list[int] = []
    for i, port in enumerate(cap_ports):
        if port.geom_index != ic_port.geom_index:
            # Disconnected cavity islands: no return path through this
            # cavity at all. Left as NaN - the row is not "zero coupling".
            log.info("Cap port %s is on a cavity island isolated from the "
                     "target port - no spreading path", port.label)
        else:
            live.append(i)
    if not live:
        return matrix

    _raise_if_cancelled(cancel_event)
    # The GUI drives its progress bar off the "Cavity solve k/n" prefix.
    k_live = len(live)
    if progress_cb is not None:
        progress_cb(f"Cavity solve 1/{k_live}: meshing {k_live} port(s)")
    ports = [ic_port] + [cap_ports[i] for i in live]
    mesh = _mesh_island(sheet, ic_port.geom_index, ports, mesher_config)
    log.info("Tier-2 cavity %s: %d nodes, %d ports", sheet.name,
             mesh.n_nodes, k_live)
    _raise_if_cancelled(cancel_event)

    groups = _port_groups(mesh, ports)
    if groups[0].size == 0:
        raise Tier2Error(f"target port {ic_port.label!r} has no mesh vertex")
    solvable = [k for k in range(k_live) if groups[k + 1].size]
    for k in range(k_live):
        if not groups[k + 1].size:
            log.warning("Cavity port %s has no mesh vertex of its own (it "
                        "overlaps another port); left unsolved.",
                        ports[k + 1].label)
    if not solvable:
        return matrix

    K, _ = fem.assemble_p1(mesh, coefficient=float(sheet.conductance))
    P, gdof = fem.merge_dofs(mesh.n_nodes, groups)
    A = (P @ K @ P.T).tocsr()
    # Ground the IC port's node (dof 0): every potential is then relative
    # to it, which is the matrix's reference.
    A = A[1:, 1:].tocsr()
    m = int(A.shape[0])
    solver = fem.SpdSolver(A)
    _raise_if_cancelled(cancel_event)

    rows = np.asarray([gdof[k + 1] - 1 for k in solvable], dtype=np.int64)
    phi = np.empty((rows.size, rows.size), dtype=np.float64)
    width = max(1, min(rows.size, _MULTI_RHS_BLOCK_BYTES // (8 * max(m, 1))))
    for start in range(0, rows.size, width):
        stop = min(start + width, rows.size)
        B = np.zeros((m, stop - start), dtype=np.float64)
        B[rows[start:stop], np.arange(stop - start)] = 1.0
        X = solver.solve(B).reshape(m, stop - start)
        resid = np.linalg.norm(A @ X - B, axis=0)
        if not np.all(resid <= _RESIDUAL_REL_TOL * np.linalg.norm(B, axis=0)):
            raise Tier2Error(f"cavity solve did not converge (residual "
                             f"{float(np.max(resid)):.3g})")
        phi[:, start:stop] = X[rows, :]
        _raise_if_cancelled(cancel_event)
    if progress_cb is not None:
        progress_cb(f"Cavity solve {k_live}/{k_live}: "
                    f"{k_live} port(s) solved in one pass")

    # Column c is the drive at port solvable[c]; entry r of it is Φ at port
    # solvable[r]. Reciprocity makes phi symmetric up to round-off.
    idx = [live[k] for k in solvable]
    matrix[np.ix_(idx, idx)] = 0.5 * (phi + phi.T)
    return matrix


# --- top-level entry ------------------------------------------------------------------

def _cavity_key(cap: CapInstance) -> str:
    cav = cap.cavity
    return (f"{cav.name_rail}|{cav.name_return}|{cap.rail_group}"
            f"|{cap.target_label}")


def run_tier2(
    extracted,
    caps: list[CapInstance],
    net_layer_shapes: dict[tuple[int, int], shapely.geometry.base.BaseGeometry],
    rail_to_members: dict[str, list[str]],
    settings: CapLoopSettings | None = None,
    mesher_config=None,
    progress_cb=None,
    cancel_event=None,
) -> tuple[dict[str, Tier2Result], list[CavityMatrix]]:
    """Solve the plane-pair spreading inductance for every included capacitor.

    Caps are grouped by (cavity layer pair, rail group, target device): each
    group is one cavity domain with one shared reference port, hence one
    N-port matrix. Returns per-cap results keyed by designator, plus the
    matrices for downstream impedance analysis.
    """
    settings = settings or CapLoopSettings()
    if mesher_config is None:
        mesher_config = _mesh.Mesher.Config()

    enabled = extracted.enabled_copper_layer_ids()
    net_names = [n.name for n in extracted.nets]
    name_to_index = {n: i for i, n in enumerate(net_names)}

    results: dict[str, Tier2Result] = {}
    matrices: list[CavityMatrix] = []

    groups: dict[str, list[CapInstance]] = {}
    for cap in caps:
        if not cap.included:
            continue
        if cap.cavity is None:
            results[cap.designator] = Tier2Result(
                cap.designator, None, "", "", "no reference cavity")
            continue
        if not cap.target_label or not cap.target_pins:
            results[cap.designator] = Tier2Result(
                cap.designator, None, "", "", "no target device")
            continue
        if not cap.vias_rail or not cap.vias_return:
            results[cap.designator] = Tier2Result(
                cap.designator, None, "", cap.target_label,
                "no escape via")
            continue
        groups.setdefault(_cavity_key(cap), []).append(cap)

    for key, group in groups.items():
        first = group[0]
        cav = first.cavity
        rail_members = set(rail_to_members.get(first.rail_group,
                                               [first.rail_group]))
        rail_idx = {name_to_index[m] for m in rail_members
                    if m in name_to_index}
        return_idx = {name_to_index[c.return_net] for c in group
                      if c.return_net in name_to_index}
        try:
            sheet = build_cavity_sheet(
                cav.layer_rail, cav.layer_return, rail_idx, return_idx,
                net_layer_shapes, cav.h_cav_mm,
                name=f"cavity {cav.name_rail}/{cav.name_return}")

            # The IC port: escape vias of the target's pins, on the same net
            # groups - reuse the cap-side association so both ends of the
            # loop are modelled the same way.
            target_pads = _pads_at(extracted, first.target_pins)
            ic_layer = int(first.target_pins[0].get("layer_id") or 1)
            ic_vias = associate_escape_vias(
                target_pads, extracted, rail_idx, enabled, settings,
                ic_layer)
            if ic_vias:
                ic_xys = [(v.x_mm, v.y_mm) for v in ic_vias]
                ic_radius = _via_radius(ic_vias, settings)
            else:
                # Through-hole-less BGA on the cavity's own layer: fall back
                # to the pin locations themselves.
                ic_xys = [(p["x_mm"], p["y_mm"]) for p in first.target_pins]
                ic_radius = _MIN_PORT_RADIUS_MM \
                    + settings.plane_antipad_clearance_mm

            cap_xys = [
                [(v.x_mm, v.y_mm) for v in (c.vias_rail + c.vias_return)]
                for c in group
            ]
            # Ports whose vias coincide (within an anti-pad clearance) are one
            # port. The IC sits last, so a cap merged into its cluster shares
            # the target's own via and has no plane spreading to it at all.
            reps = _cluster_coincident(
                cap_xys + [ic_xys], settings.plane_antipad_clearance_mm)
            ic_rep = reps[-1]

            active: list[CapInstance] = []
            active_xys: list[list[tuple[float, float]]] = []
            merged_into: dict[str, int] = {}
            for i, c in enumerate(group):
                if reps[i] == ic_rep:
                    results[c.designator] = Tier2Result(
                        c.designator, 0.0, key, c.target_label or "",
                        "capacitor shares the target's via - "
                        "no plane spreading between them")
                elif reps[i] == i:
                    active.append(c)
                    active_xys.append(cap_xys[i])
                else:
                    merged_into[c.designator] = reps[i]
            if not active:
                continue

            # Size every port in the cavity together so their discs stay
            # disjoint - see _disjoint_radii.
            requested = [
                _via_radius(c.vias_rail + c.vias_return, settings)
                for c in active
            ] + [ic_radius]
            radii = _disjoint_radii(active_xys + [ic_xys], requested)

            cap_ports = [
                _make_port(c.designator, xys, r, sheet.shape)
                for c, xys, r in zip(active, active_xys, radii)
            ]
            ic_port = _make_port(first.target_label, ic_xys, radii[-1],
                                 sheet.shape)
            matrix = solve_cavity_matrix(
                sheet, cap_ports, ic_port, mesher_config,
                progress_cb, cancel_event)
        except Tier2Error as e:
            if str(e) == "cancelled":
                raise
            log.warning("Tier-2 cavity %s skipped: %s", key, e)
            for c in group:
                results[c.designator] = Tier2Result(
                    c.designator, None, key, c.target_label or "", str(e))
            continue

        # The matrix carries only the independent ports, so it stays
        # reciprocal and invertible for a downstream impedance solve.
        labels = tuple(c.designator for c in active)
        matrices.append(CavityMatrix(
            cavity_key=key, rail_group=first.rail_group,
            target_label=first.target_label or "",
            h_cav_mm=cav.h_cav_mm, labels=labels, matrix=matrix))
        for i, c in enumerate(active):
            self_l = matrix[i, i]
            if math.isnan(self_l):
                results[c.designator] = Tier2Result(
                    c.designator, None, key, c.target_label or "",
                    "no cavity path to target (split plane)")
            else:
                results[c.designator] = Tier2Result(
                    c.designator, float(self_l), key,
                    c.target_label or "")
        # Capacitors merged onto another capacitor's via inherit its result:
        # they are the same port, so their spreading term is identical.
        by_index = dict(enumerate(group))
        for designator, rep_index in merged_into.items():
            rep = by_index[rep_index]
            rep_result = results.get(rep.designator)
            if rep_result is None or rep_result.spread_h is None:
                continue
            results[designator] = Tier2Result(
                designator, rep_result.spread_h, key,
                rep_result.target_label,
                f"shares a via with {rep.designator} - same cavity port")
    return results, matrices


def _pads_at(extracted, pins: tuple[dict, ...]) -> list:
    """Extracted pads matching the metadata pin records - matched by position,
    since pin dicts carry x/y/layer rather than a pad index."""
    if not pins:
        return []
    wanted = {(round(p["x_mm"], 4), round(p["y_mm"], 4)) for p in pins}
    return [pad for pad in extracted.pads
            if (round(pad.center.x, 4), round(pad.center.y, 4)) in wanted]

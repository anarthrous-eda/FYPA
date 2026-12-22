"""A self-check on a finished DC solve: do its numbers agree with each other?

The checks are conservation laws, which hold on any board at any mesh size:

* **Current conservation in the copper.** The solver's own stiffness
  ``K`` (sheet conductance times the cotangent Laplacian, with the sliver
  clamp, per triangle when the electro-thermal loop ran) applied to the
  solved potentials gives the current injected at every vertex. Away from a
  terminal (a pad, a drill patch, a point contact) it must be zero, and the
  current into each piece of copper through its terminals must equal the
  current out.
* **Loads and lumped resistors.** The current the copper carries to a pad
  must equal the current of the elements attached to it: a load's set
  current, and for a via hop or series part ``dV / R`` in at one end and out
  at the other.
* **Power.** ``V' K V`` (the solver's own figure) must equal the copper loss
  summed from the reported per-triangle power density, which ties the
  current density map to the terminal voltages. The power the terminals put
  into the copper must equal the same loss.
* **Clamped triangles.** How many sliver triangles reached the cotangent
  clamp.

It reads a solved :class:`pdnsolver.solver.Solution` and changes nothing.
None of this measures discretisation error: a coarse mesh conserves current
as exactly as a fine one. ``tools/mesh_sensitivity.py`` does that.

Which vertices are terminals is not stored with a solution, so it is worked
out again from the problem with the solver's own code
(:class:`pdnsolver.solver.NodeIndexer`): the same connection order, the same
pad outline, the same membership tolerance. Two guards cover a solution this
cannot reproduce (one saved by an older FYPA, or checked under different
geometry tolerances): every pad's vertices must hold one potential, and the
vertices that leak must not all hold a potential another vertex shares, as a
pad's do. Either failing gives "not checked", never a warning.

The lean solution the viewer and the report use has no networks, so the
check runs when a solve is converted (:func:`solve_time_check`, called from
:func:`fypa.lean_solution.to_lean_solution`) and its summary travels in
``solver_info["self_check"]``.

When it runs (:func:`mode`) is one of three choices:

* ``always`` - after every solve;
* ``normal`` (the default) - after every solve except a value-only
  re-solve, which is skipped;
* ``off`` - never.

A **value-only re-solve** is a solve whose first call to the solver reused
the mesh of the solve before it in the same process
(``SolverInfo.mesh_reused``: a hit on the solver's mesh + Laplacian
assembly cache, with or without the Laplacian rebuilt for new sheet
conductances). Its copper, triangles and terminals are those of that solve;
only values changed (currents, voltages, resistances, copper thickness).
A What-If scenario or a ``check --load-scale`` level that changes only
values is one, and so is a Re-run after a value-only edit. A design's first
solve, any solve that meshed (new copper, new vias, another mesh size) and
every solve in a separate process (a fresh process has no mesh to reuse)
are normal solves. The iterations of one solve (adaptive SMPS gain, diode
curves) reuse their first iteration's mesh, so the loader reports the
first iteration's answer for the solve as a whole.

Which choice wins: the CLI's ``--self-check`` (:func:`set_mode`), then
``FYPA_SELFCHECK=0`` in the environment (the original off switch), then
``FYPA_SELFCHECK_MODE`` (set from Settings > Solver by the viewer), then
``normal``. A skipped check is stored as ``status: "skipped"`` with the
reason, never as a result.
"""
from __future__ import annotations

import dataclasses
import logging
import math
import os
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

log = logging.getLogger(__name__)

OK = "ok"
WARN = "warn"
NOT_CHECKED = "not checked"
SKIPPED = "skipped"
_STATUSES = (OK, WARN, NOT_CHECKED, SKIPPED)

# --- when it runs -------------------------------------------------------------

ALWAYS = "always"
NORMAL = "normal"
OFF = "off"
MODES = (ALWAYS, NORMAL, OFF)
DEFAULT_MODE = NORMAL

# The original off switch: any of these turns the check off.
LEGACY_ENV = "FYPA_SELFCHECK"
_LEGACY_OFF = ("0", "false", "off", "no")
# The choice made in Settings > Solver. The viewer puts it here so that
# every solve in the process, and a solve subprocess, sees it.
MODE_ENV = "FYPA_SELFCHECK_MODE"

SOURCE_DEFAULT = "the default"
SOURCE_CLI = "--self-check"
SOURCE_LEGACY = f"{LEGACY_ENV}=0"
SOURCE_SETTINGS = "Settings > Solver"

# Why a check was skipped (``SelfCheck.reason`` with status SKIPPED).
SKIP_VALUE_ONLY = "value-only re-solve"

# Set by the CLI's --self-check, or in a solve subprocess by its parent:
# (mode, where it came from). Beats the environment.
_override: tuple[str, str] | None = None


def set_mode(mode: str | None, source: str = SOURCE_CLI) -> None:
    """Choose when the check runs for this process, over the environment.
    ``None`` drops the choice (back to the environment and the default)."""
    global _override
    if mode is None:
        _override = None
        return
    if mode not in MODES:
        raise ValueError(f"self-check mode must be one of {', '.join(MODES)}")
    _override = (mode, source)


def legacy_off() -> bool:
    """True when ``FYPA_SELFCHECK`` turns the check off."""
    return os.environ.get(LEGACY_ENV, "").strip().lower() in _LEGACY_OFF


def mode_and_source() -> tuple[str, str]:
    """``(mode, where it came from)``; see the module docstring for which
    choice wins."""
    if _override is not None:
        return _override
    if legacy_off():
        return OFF, SOURCE_LEGACY
    env = os.environ.get(MODE_ENV, "").strip().lower()
    if env in MODES:
        return env, SOURCE_SETTINGS
    return DEFAULT_MODE, SOURCE_DEFAULT


def mode() -> str:
    return mode_and_source()[0]


def is_value_only(solution) -> bool:
    """True for a value-only re-solve: the solve reused the mesh of the
    solve before it (``SolverInfo.mesh_reused``)."""
    info = getattr(solution, "solver_info", None)
    value = info.get("mesh_reused") if isinstance(info, dict) else getattr(
        info, "mesh_reused", False)
    return bool(value)


# --- limits -------------------------------------------------------------------
# Each scales with the problem. docs/validation.md ("A self-check on every
# solve") gives the figures real solves reach; these sit orders of magnitude
# above them.
#
# Current: one microamp per amp of load current, the level at which the
# solver itself reports a reference-node current. The floor is the solver's
# too, and keeps a board with almost no load current from tripping on
# round-off.
CURRENT_LIMIT_PER_AMP = 1e-6
CURRENT_FLOOR_A = 1e-9
# Power: 0.01 % of the copper loss.
POWER_LIMIT = 1e-4
# Round-off. A row of the solved system closes no better than machine epsilon
# times the sum of its |conductance| x |potential| terms, however good the
# solve: the Sandbox reaches 1.6 times that figure at its worst vertex. A
# pad's row is the sum of its vertices' rows, where thousands of large terms
# cancel, and its round-off grows with the square root of their number as
# well. On the KiCad Sandbox that leaves the 5 V load pad (1,030 vertices)
# 0.14 uA out, and the solver's reference node carrying the same. Measured
# rows reach 0.05 to 0.5 times the figure built this way, for pads of 9 to
# 1,100 vertices. All of it is far below the limit above except on a board
# with little load current and a high rail voltage, a very large pad, a
# sliver triangle near the cotangent clamp or a link of a few nano-ohms.
# Each row is allowed this many times its own round-off figure on top of the
# limit, so round-off cannot raise a warning.
ROUNDOFF_FACTOR = 64.0

# Triangles per pass: bounds the temporaries on a multi-million-triangle board.
_BLOCK = 1 << 20

NOT_AVAILABLE = "not available for this saved solve"

# Why an element was left out (the keys of ``loads_skipped`` /
# ``resistors_skipped``).
SKIP_SOURCE = "pad shared with a source or regulator"
SKIP_PAD_LINK = "pad shared with a multi-pad terminal's link"
SKIP_REFERENCE = "pad is a voltage reference"
SKIP_LINK = "joins a node with no copper"
SKIP_SAME_PAD = "both ends on one pad"
SKIP_HUB_SHARED = "terminal node shared with a source or regulator"
SKIP_NO_COPPER = "terminal has no copper (an ideal return)"

_ROW_REASON = {1: SKIP_SOURCE, 2: SKIP_PAD_LINK, 3: SKIP_REFERENCE}


@dataclass
class SelfCheck:
    """The outcome of :func:`check_solution`. Plain values only, so it goes
    through ``dataclasses.asdict`` into a pickle or the report's JSON.

    Two solves of one board must give the same summary, so that their
    reports still compare equal. It therefore holds no timing, and the
    figures that are nothing but round-off (the leaks, the mismatches, the
    reference-node current, which can differ in their last bit from one
    solve to the next) are kept to four significant figures."""

    status: str = NOT_CHECKED      # "ok" | "warn" | "not checked" | "skipped"
    reason: str = ""               # why it was not checked or was skipped
    issues: list[str] = field(default_factory=list)   # what tripped a warning
    thermal: bool = False          # per-triangle conductance was used

    triangles: int = 0
    vertices: int = 0
    terminals: int = 0             # pads, drill patches and point contacts
    terminal_vertices: int = 0

    # Current conservation in the copper (amps).
    load_current_a: float = 0.0        # sum of the loads' set currents
    terminal_current_a: float = 0.0    # entering the copper, all terminals
    leak_worst_a: float = 0.0          # largest |K V| at a non-terminal vertex
    leak_total_a: float = 0.0          # sum of |K V| over those vertices
    leak_net_a: float = 0.0            # largest |net K V| of one copper piece
    leak_worst_layer: str = ""                 # where, when a vertex is over
    leak_worst_xy: list[float] | None = None   # its limit
    current_limit_a: float = 0.0
    reference_current_a: float | None = None   # the solver's ground-node current
    # A figure above ``current_limit_a`` that raised no warning because it is
    # within its own row's round-off (see ROUNDOFF_FACTOR).
    within_roundoff: bool = False

    # Elements.
    loads: int = 0
    loads_checked: int = 0
    load_mismatch_a: float = 0.0       # worst, over the checked loads
    loads_skipped: dict[str, int] = field(default_factory=dict)
    resistors: int = 0
    resistors_checked: int = 0
    resistor_mismatch_a: float = 0.0
    resistors_skipped: dict[str, int] = field(default_factory=dict)
    other_elements: int = 0            # sources and regulators: never checked

    # Power (watts; the mismatches are fractions of the copper loss).
    copper_loss_w: float = 0.0         # from the reported power density
    operator_power_w: float = 0.0      # V' K V
    terminal_power_w: float = 0.0      # put into the copper by its terminals
    field_mismatch: float = 0.0        # copper loss against V' K V
    balance_mismatch: float = 0.0      # terminal power against copper loss
    power_limit: float = POWER_LIMIT
    resistor_loss_w: float = 0.0       # in the checked resistors
    load_power_w: float = 0.0          # into the loads counted below
    loads_in_power: int = 0            # loads with a known voltage at both ends

    clamped_triangles: int = 0
    clamped_area_fraction: float = 0.0

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data) -> SelfCheck:
        """Rebuild a stored check. Unknown keys are ignored and missing ones
        keep their defaults, so a summary saved by another version loads."""
        out = cls()
        if not isinstance(data, dict):
            return out
        for f in dataclasses.fields(cls):
            if f.name in data:
                setattr(out, f.name, data[f.name])
        if out.status not in _STATUSES:
            out.status = NOT_CHECKED
        return out


def not_checked(reason: str) -> SelfCheck:
    return SelfCheck(status=NOT_CHECKED, reason=reason)


def skipped(reason: str) -> SelfCheck:
    """A check that was not run by choice: no figures, only the reason."""
    return SelfCheck(status=SKIPPED, reason=reason)


def turned_off_reason(source: str) -> str:
    if source == SOURCE_SETTINGS:
        return f"turned off in {SOURCE_SETTINGS}"
    if source == SOURCE_CLI:
        return f"turned off by {SOURCE_CLI} {OFF}"
    return f"turned off by {source}"


class _NotReproducible(Exception):
    """The stored solution does not match the terminals rebuilt for it."""


# --- entry points -------------------------------------------------------------

def _has_networks(solution) -> bool:
    return getattr(getattr(solution, "problem", None), "networks", None) is not None


def check_solution(solution) -> SelfCheck:
    """Check a solved :class:`pdnsolver.solver.Solution`. Never raises: a
    solution it cannot check comes back as ``not checked`` with the reason."""
    try:
        if not _has_networks(solution):
            return not_checked(NOT_AVAILABLE)
        out = _check(solution)
    except _NotReproducible as exc:
        out = not_checked(str(exc))
    except MemoryError:
        out = not_checked("there was not enough memory to run it")
    except Exception as exc:  # noqa: BLE001 - must never reach the caller
        log.debug("Solve self-check failed", exc_info=True)
        out = not_checked(f"the check could not be run ({type(exc).__name__}: {exc})")
    return out


def solve_time_check(solution) -> dict | None:
    """The check as a plain dict for ``solver_info["self_check"]``, or
    ``None`` when there is nothing to check (a solution without networks or
    without solved copper). When :func:`mode` skips it the dict says
    ``skipped`` and why. Logs the verdict, so a warning reaches the Messages
    log. Never raises."""
    try:
        if not _has_networks(solution):
            return None
        if not any(len(ls.meshes) for ls in solution.layer_solutions):
            return None
        when, source = mode_and_source()
        if when == OFF:
            log.info("Solve self-check skipped: %s.", turned_off_reason(source))
            return skipped(turned_off_reason(source)).to_dict()
        if when == NORMAL and is_value_only(solution):
            log.info("Solve self-check skipped: %s (the mesh of the solve "
                     "before was reused).", SKIP_VALUE_ONLY)
            return skipped(SKIP_VALUE_ONLY).to_dict()
        t0 = time.perf_counter()
        check = check_solution(solution)
        if check.status == WARN:
            log.warning("Solve self-check: %s", " ".join(check.issues))
        elif check.status == OK:
            log.info("Solve self-check: ok (%.2f s)", time.perf_counter() - t0)
        else:
            log.info("Solve self-check not run: %s", check.reason)
        return check.to_dict()
    except Exception:  # noqa: BLE001
        log.debug("Solve self-check unavailable", exc_info=True)
        return None


def for_report(solution) -> SelfCheck:
    """The check for a design report: the summary stored with the solve, a
    fresh check when handed a full solution, else ``not checked``."""
    try:
        info = getattr(solution, "solver_info", None)
        stored = info.get("self_check") if isinstance(info, dict) else None
        if isinstance(stored, dict):
            return SelfCheck.from_dict(stored)
        if _has_networks(solution):
            return check_solution(solution)
    except Exception:  # noqa: BLE001
        log.debug("Solve self-check unavailable", exc_info=True)
    return not_checked(NOT_AVAILABLE)


# --- the copper ---------------------------------------------------------------

@dataclass
class _Copper:
    """The solved copper as board-wide arrays, in the solver's vertex order."""
    meshes: list
    mesh_layer: list[int]
    vindex: Any                # pdnsolver.solver.VertexIndexer
    xys: np.ndarray
    v: np.ndarray              # potential per vertex
    inj: np.ndarray            # K V: current injected at each vertex
    noise: np.ndarray          # each vertex row's round-off figure, amps
    thermal: bool
    triangles: int
    operator_power: float      # V' K V
    loss: float                # from the reported power density
    clamped: int
    clamped_area_fraction: float


def _gather_copper(solution, S) -> _Copper | None:
    layers = list(solution.problem.layers)
    layer_solutions = list(solution.layer_solutions)
    if len(layers) != len(layer_solutions):
        raise _NotReproducible("its layers do not match the problem stored with it")

    meshes, mesh_layer, pots, pds, tri_conds = [], [], [], [], []
    thermal = False
    for li, ls in enumerate(layer_solutions):
        saved_cond = getattr(ls, "tri_conductances", None) or []
        power = getattr(ls, "power_densities", None) or []
        for mi, msh in enumerate(ls.meshes):
            src_tris = getattr(msh, "_source_tris", None)
            n_tri = int(len(src_tris) if src_tris is not None
                        else S._mesh_source_arrays(msh)[1].shape[0])
            pot = np.asarray(ls.potentials[mi].values, dtype=np.float64)
            if pot.shape[0] != len(msh.vertices):
                raise ValueError("a mesh's potentials do not match its vertices")
            if mi >= len(power):
                raise ValueError("the solution carries no power density")
            pd = np.asarray(power[mi].values, dtype=np.float64)
            if pd.shape[0] != n_tri:
                raise ValueError("a mesh's power density does not match its triangles")
            tc = saved_cond[mi] if mi < len(saved_cond) else None
            if tc is not None and n_tri and len(tc) == n_tri:
                thermal = True
                tri_conds.append(np.asarray(tc, dtype=np.float64))
            else:
                tri_conds.append(n_tri)     # the layer's own, filled in below
            meshes.append(msh)
            mesh_layer.append(li)
            pots.append(pot)
            pds.append(pd)
    if not meshes:
        return None

    vindex = S.VertexIndexer.create(meshes)
    n_vert = vindex.n_vertices
    xys, tris, tri_mesh = S.global_triangle_arrays(meshes, vindex)
    n_tri = int(tris.shape[0])
    if n_vert == 0 or n_tri == 0:
        return None
    v = np.concatenate(pots)
    pd = np.concatenate(pds)
    if not (np.isfinite(v).all() and np.isfinite(pd).all()):
        raise ValueError("the solution holds values that are not finite")
    base_cond = np.asarray([layers[li].conductance for li in mesh_layer],
                           dtype=np.float64)[tri_mesh]
    cond = base_cond
    if thermal:
        # One conductance per triangle. A mesh the electro-thermal loop left
        # alone keeps its layer's.
        cond = np.concatenate([
            np.full(tc, float(layers[li].conductance)) if isinstance(tc, int) else tc
            for tc, li in zip(tri_conds, mesh_layer)])
    del pots, pds, tri_conds

    # K V, V' K V and the reported loss, a block of triangles at a time.
    inj = np.zeros(n_vert, dtype=np.float64)
    row_sum = np.zeros(n_vert, dtype=np.float64)   # sum of |K_ij|, j != i
    operator_power = loss = total_area = clamped_area = 0.0
    clamped = 0
    limit = float(S._MAX_HALF_COT)
    for start in range(0, n_tri, _BLOCK):
        sl = slice(start, start + _BLOCK)
        block = tris[sl]
        i0, i1, i2 = block[:, 0], block[:, 1], block[:, 2]
        # The solver's own half-cotangents, clamp included: six per
        # triangle, in the pairs (1, 2), (2, 0), (0, 1) of its two entries
        # for each edge (see _laplace_weights and laplace_operator).
        weights = S._laplace_weights(xys, block).reshape(6, -1)
        w12, w20, w01 = weights[0], weights[2], weights[4]
        p0 = xys[i0]
        e1, e2 = xys[i1] - p0, xys[i2] - p0
        hit = ((np.abs(w12) >= limit) | (np.abs(w20) >= limit)
               | (np.abs(w01) >= limit))
        g = cond[sl]
        k12, k20, k01 = g * w12, g * w20, g * w01
        v0, v1, v2 = v[i0], v[i1], v[i2]
        # Differences first: the potentials are close, their products are not.
        d12, d20, d01 = v1 - v2, v2 - v0, v0 - v1
        c12, c20, c01 = k12 * d12, k20 * d20, k01 * d01
        corners = np.concatenate((i0, i1, i2))
        inj += np.bincount(
            corners, weights=np.concatenate((c01 - c20, c12 - c01, c20 - c12)),
            minlength=n_vert)
        operator_power += float(np.sum(c12 * d12 + c20 * d20 + c01 * d01))
        np.abs(k12, out=k12)
        np.abs(k20, out=k20)
        np.abs(k01, out=k01)
        row_sum += np.bincount(
            corners, weights=np.concatenate((k01 + k20, k12 + k01, k20 + k12)),
            minlength=n_vert)
        area = 0.5 * np.abs(e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0])
        total_area += float(area.sum())
        # The saved power density as it stands, on every solve. After the
        # electro-thermal loop it has to be that of the heated copper to
        # agree with V' K V above, which uses each triangle's own ``g``.
        loss += float((pd[sl] * area).sum())
        n_hit = int(np.count_nonzero(hit))
        if n_hit:
            clamped += n_hit
            clamped_area += float(area[hit].sum())

    # Round-off figure of each vertex row: epsilon times the sum of its
    # |K_ij| |V_j|, the diagonal included (hence the 2), with |V| taken as
    # the largest on that piece of copper.
    v_scale = _per_mesh(np.maximum.reduceat, np.abs(v), vindex.mesh_vertex_offsets)
    noise = (2.0 * np.finfo(np.float64).eps) * row_sum * v_scale
    return _Copper(
        meshes=meshes, mesh_layer=mesh_layer, vindex=vindex, xys=xys, v=v,
        inj=inj, noise=noise, thermal=thermal, triangles=n_tri,
        operator_power=operator_power, loss=loss, clamped=clamped,
        clamped_area_fraction=clamped_area / total_area if total_area > 0 else 0.0)


def _per_mesh(reduce, values: np.ndarray, offsets: np.ndarray) -> np.ndarray:
    """``reduce`` (a ufunc's ``reduceat``) over each mesh's vertices, spread
    back to one value per vertex."""
    counts = np.diff(offsets)
    filled = counts > 0
    return np.repeat(reduce(values, offsets[:-1][filled]), counts[filled])


# --- the check ----------------------------------------------------------------

def _solve_kdtrees(S, meshes, mesh_layer):
    """The per-layer vertex trees the solve built, when these meshes are the
    very objects it still holds, on the same layers (straight after a
    solve). The trees depend on nothing else, so they are the ones a rebuild
    would give; ``None`` has them rebuilt."""
    try:
        held = S._mesh_assembly_cache
        if (held is not None and len(held.meshes) == len(meshes)
                and list(held.mesh_index_to_layer_index) == list(mesh_layer)
                and all(a is b for a, b in zip(held.meshes, meshes))):
            return held.layer_to_kdtree, held.layer_to_globals
    except Exception:  # noqa: BLE001 - only a shortcut
        pass
    return None


def _attachable(net, P, layer_to_index: dict, trees: dict):
    """``net`` without the connections the solver leaves unattached (those
    on a layer with no meshed copper). It warns about each one, and the solve
    has already said so; they take no part in the attachment of the others,
    and their nodes end up without copper either way. Leaving them out keeps
    the warning from being given twice without touching Python's warning
    filters, which are process-wide (see tests/test_warning_threads.py)."""
    keep = [c for c in net.connections
            if c.layer is not None and layer_to_index.get(id(c.layer)) in trees]
    if len(keep) == len(net.connections):
        return net
    return P.Network(connections=keep, elements=net.elements)


@dataclass
class _Rings:
    """The hollow vias' hops, each fed evenly round its drill circle."""
    hops: int = 0              # resistors with such an end
    ends: int = 0              # distinct drill circles
    amps: float = 0.0          # current they put into the copper
    loss_w: float = 0.0
    into: np.ndarray = field(default_factory=lambda: np.zeros(0))
    touched: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=bool))


def _ring_hops(live, indexer, P, v, inj, noise, n_vert: int) -> _Rings:
    """Take every hollow via's hop current, from the mean potentials of its
    two drill circles over its resistance, off ``inj`` at the vertices it
    was fed to, and add its round-off to ``noise`` (both in place)."""
    out = _Rings(into=np.zeros(n_vert), touched=np.zeros(n_vert, dtype=bool))
    if not indexer.rings:
        return out
    n2g = indexer.node_to_global_index
    at: list[np.ndarray] = []
    amps: list[np.ndarray] = []
    fuzz: list[np.ndarray] = []
    centres: set[int] = set()
    one = np.ones(1)
    for net in live:
        for el in net.elements:
            if not isinstance(el, P.Resistor):
                continue
            ends = []
            for node in (el.a, el.b):
                ring = indexer.rings.get(node)
                if ring is not None:
                    centres.add(n2g[node])
                    out.touched[ring[0]] = True
                    ends.append(ring)
                else:
                    ends.append((np.array([n2g[node]]), one))
            if not any(node in indexer.rings for node in (el.a, el.b)):
                continue
            if any(idx[0] >= n_vert for idx, _w in ends):
                raise _NotReproducible("a via has an end without copper")
            (ia, wa), (ib, wb) = ends
            g = 1.0 / el.resistance
            va, vb = float(wa @ v[ia]), float(wb @ v[ib])
            into_a = (vb - va) * g
            lump = 4.0 * np.finfo(np.float64).eps * g * (abs(va) + abs(vb))
            at += [ia, ib]
            amps += [into_a * wa, -into_a * wb]
            fuzz += [lump * wa, lump * wb]
            out.hops += 1
            out.amps += abs(into_a)
            out.loss_w += into_a * (vb - va)
    out.ends = len(centres)
    if at:
        where = np.concatenate(at)
        out.into = np.bincount(where, weights=np.concatenate(amps), minlength=n_vert)
        inj -= out.into
        noise += np.bincount(where, weights=np.concatenate(fuzz), minlength=n_vert)
    return out


@dataclass
class _Hub:
    """A network node with no copper of its own."""
    delivered: float = 0.0     # current the loads on it put into it
    links: list = field(default_factory=list)   # (pad row, resistance)
    other: bool = False        # a source, a regulator or another such node


def _check(solution) -> SelfCheck:
    from pdnsolver import problem as P
    from pdnsolver import solver as S

    prob = solution.problem
    layers = list(prob.layers)
    copper = _gather_copper(solution, S)
    if copper is None:
        return not_checked("the solve has no solved copper")
    meshes, mesh_layer, vindex = copper.meshes, copper.mesh_layer, copper.vindex
    v, inj, noise = copper.v, copper.inj, copper.noise
    n_vert = int(v.shape[0])
    offsets = np.asarray(vindex.mesh_vertex_offsets)

    # ---- terminals: the solver's own attachment of every connection ---------
    layer_to_index = {id(layer): i for i, layer in enumerate(layers)}
    strtrees = S.construct_strtrees_from_layers(layers)
    conn_geoms = S.resolve_connection_geoms(prob, strtrees, layer_to_index)
    connected = S.find_connected_layer_geom_indices(
        S.ConnectivityGraph.create_from_problem(prob, strtrees, conn_geoms))
    per_layer = np.bincount(np.asarray(mesh_layer), minlength=len(layers))
    expect = np.bincount(np.asarray([li for li, _gi in connected], dtype=np.int64),
                         minlength=len(layers))
    if not np.array_equal(per_layer, expect):
        raise _NotReproducible(
            "its solved copper does not match the problem stored with it")
    trees = _solve_kdtrees(S, meshes, mesh_layer) or S.NodeIndexer._construct_kdtrees(
        prob, meshes, mesh_layer, vindex)
    live = [_attachable(net, P, layer_to_index, trees[0]) for net in prob.networks
            if not S.network_has_a_dead_terminal(
                net, prob, connected, strtrees, layer_to_index, conn_geoms)]
    indexer = S.NodeIndexer.create(
        prob, meshes, mesh_layer, vindex, live, layer_to_index=layer_to_index,
        off_copper_threshold_mm=None, prebuilt_kdtrees=trees)
    n2g = indexer.node_to_global_index
    rings = _ring_hops(live, indexer, P, v, inj, noise, n_vert)

    # A terminal's vertices share one row of the solved system. ``row_of``
    # names it by the group's first vertex.
    row_of = np.arange(n_vert, dtype=np.int64)
    terminal = np.zeros(n_vert, dtype=bool)
    groups = [np.asarray(g, dtype=np.int64) for g in indexer.vertex_groups if len(g)]
    if groups:
        members = np.concatenate(groups)
        row_of[members] = np.repeat(
            np.fromiter((g[0] for g in groups), dtype=np.int64, count=len(groups)),
            np.fromiter((len(g) for g in groups), dtype=np.int64, count=len(groups)))
        terminal[members] = True
    # A hollow via is no terminal: its current is spread round the drill
    # circle and has already been taken off ``inj`` there, so those vertices
    # must balance like any other.
    on_copper = np.fromiter((i for node, i in n2g.items()
                             if i < n_vert and node not in indexer.rings),
                            dtype=np.int64)
    if on_copper.size:
        terminal[on_copper] = True
    term_idx = np.flatnonzero(terminal)
    if term_idx.size == 0 and not rings.hops:
        return not_checked("the solve has no terminals on copper")
    # Guard 1: every vertex of a pad holds the pad's potential, to the bit.
    if not np.array_equal(v[term_idx], v[row_of[term_idx]]):
        raise _NotReproducible(
            "the pads rebuilt for it do not each hold one potential, so it "
            "was solved with other terminals")

    term_rows = row_of[term_idx]
    i_row = np.bincount(term_rows, weights=inj[term_idx], minlength=n_vert)
    # A row's round-off figure: its vertices' figures summed, times the
    # square root of their number (see ROUNDOFF_FACTOR).
    row_noise = np.bincount(term_rows, weights=noise[term_idx], minlength=n_vert)
    row_noise *= np.sqrt(np.bincount(term_rows, minlength=n_vert))
    rows = np.unique(term_rows)

    out = SelfCheck(status=OK, thermal=copper.thermal, triangles=copper.triangles,
                    vertices=n_vert, terminals=int(rows.size) + rings.ends,
                    terminal_vertices=int(term_idx.size))
    out.terminal_current_a = float(np.sum(np.maximum(i_row[rows], 0.0))) + rings.amps
    # Power into the copper, with each piece's potentials taken from its own
    # mean: the same sum when current is conserved, without multiplying the
    # round-off in the currents by the rail voltage.
    v_rel = v - _per_mesh(np.add.reduceat, v, offsets) / _per_mesh(
        np.add.reduceat, np.ones(n_vert), offsets)
    out.terminal_power_w = (float(np.sum(v_rel[rows] * i_row[rows]))
                            + float(np.sum(v_rel * rings.into)))

    # ---- lumped elements, as Kirchhoff's law on each terminal row -----------
    # ``delivered[row]``: the current the elements on that row put into the
    # copper, for those whose current follows from stored values (a load's
    # set current; a resistor between two pads, from their potentials). A
    # row closes when every element on it is one of those.
    delivered = np.zeros(n_vert, dtype=np.float64)
    blocked = np.zeros(n_vert, dtype=bool)        # a source or regulator end
    reference = np.zeros(n_vert, dtype=bool)      # a reference, current unknown
    n_links = np.zeros(n_vert, dtype=np.int32)    # links to copperless nodes
    hubs: dict = {}
    res_a: list[int] = []
    res_b: list[int] = []
    res_r: list[float] = []
    loads: list = []       # (amps, f end, t end); an end is a row or a node
    load_current = 0.0

    def _hub(node) -> _Hub:
        hub = hubs.get(node)
        if hub is None:
            hub = hubs[node] = _Hub()
        return hub

    def _block(nodes) -> None:
        """Ends of a source or regulator: their current is not stored."""
        for node in nodes:
            if node is None:
                continue
            i = n2g[node]
            if i < n_vert:
                blocked[row_of[i]] = True
            else:
                _hub(node).other = True

    for net in live:
        for el in net.elements:
            if isinstance(el, P.Resistor):
                out.resistors += 1
                if el.a in indexer.rings or el.b in indexer.rings:
                    continue                    # in ``rings``
                ia, ib = n2g[el.a], n2g[el.b]
                on_a, on_b = ia < n_vert, ib < n_vert
                if on_a and on_b:
                    res_a.append(int(row_of[ia]))
                    res_b.append(int(row_of[ib]))
                    res_r.append(float(el.resistance))
                    continue
                _count(out.resistors_skipped, SKIP_LINK)
                if on_a or on_b:
                    row = int(row_of[ia if on_a else ib])
                    n_links[row] += 1
                    _hub(el.b if on_a else el.a).links.append(
                        (row, float(el.resistance)))
                else:
                    _hub(el.a).other = True
                    _hub(el.b).other = True
            elif isinstance(el, P.CurrentSource):
                out.loads += 1
                amps = float(el.current)
                load_current += abs(amps)
                load_ends = []
                # ``f`` loses the current, ``t`` receives it.
                for node, signed in ((el.f, -amps), (el.t, amps)):
                    i = n2g[node]
                    if i < n_vert:
                        row = int(row_of[i])
                        delivered[row] += signed
                        load_ends.append(row)
                    else:
                        _hub(node).delivered += signed
                        load_ends.append(node)
                loads.append((amps, load_ends[0], load_ends[1]))
            elif isinstance(el, P.VoltageSource):
                out.other_elements += 1
                _block((el.p, el.n))
            elif isinstance(el, P.VoltageRegulator):
                out.other_elements += 1
                _block((el.v_p, el.v_n, el.s_f, el.s_t))
                _block(node for leg in el.switch_legs for node in leg[:2])
            else:
                out.other_elements += 1
                _block(el.terminals)

    ra = np.asarray(res_a, dtype=np.int64)
    rb = np.asarray(res_b, dtype=np.int64)
    res_g = 1.0 / np.asarray(res_r, dtype=np.float64)
    if ra.size:
        i_ab = (v[rb] - v[ra]) * res_g      # into the copper at end a
        delivered += np.bincount(ra, weights=i_ab, minlength=n_vert)
        delivered -= np.bincount(rb, weights=i_ab, minlength=n_vert)
        # A resistor's own round-off on each of its rows. Its current is a
        # difference of two stored potentials over R, so a few units in
        # their last place matter when R is a few nano-ohms.
        lump = (4.0 * np.finfo(np.float64).eps) * res_g * (
            np.abs(v[ra]) + np.abs(v[rb]))
        row_noise += np.bincount(ra, weights=lump, minlength=n_vert)
        row_noise += np.bincount(rb, weights=lump, minlength=n_vert)

    # The voltage reference adds the solver's ground-node current to its row.
    # With one reference that current is the stored figure; with several only
    # the worst is stored, so their rows stay open.
    ground_current = _info(getattr(solution, "solver_info", None),
                           "ground_node_current")
    out.reference_current_a = ground_current
    grounds = S.find_ground_node_indices(live, indexer, vindex)
    known = len(grounds) == 1 and ground_current is not None
    node_at: dict | None = None
    for g in grounds:
        if g < n_vert:
            if known:
                delivered[row_of[g]] += ground_current
            else:
                reference[row_of[g]] = True
        else:
            if node_at is None:
                node_at = {i: node for node, i in n2g.items() if i >= n_vert}
            if g in node_at:
                _hub(node_at[g]).other = True

    out.load_current_a = load_current
    scale = load_current if load_current > 0.0 else out.terminal_current_a
    lim = out.current_limit_a = max(CURRENT_FLOOR_A, CURRENT_LIMIT_PER_AMP * scale)

    residual = i_row - delivered            # amps left over on each row
    allowed = lim + ROUNDOFF_FACTOR * row_noise
    why = np.where(blocked, 1, np.where(reference, 3, np.where(n_links > 0, 2, 0)))
    closed = why == 0
    worst_bad_resistor = worst_bad_load = 0.0

    # Resistors between two pads.
    if ra.size:
        same = ra == rb
        ok_a, ok_b = closed[ra], closed[rb]
        checked = (ok_a | ok_b) & ~same
        miss_a = np.where(ok_a, np.abs(residual[ra]), 0.0)
        miss_b = np.where(ok_b, np.abs(residual[rb]), 0.0)
        out.resistors_checked = int(np.count_nonzero(checked))
        if out.resistors_checked:
            out.resistor_mismatch_a = float(np.maximum(miss_a, miss_b)[checked].max())
            out.resistor_loss_w = float(np.sum(
                (v[ra] - v[rb])[checked] ** 2 * res_g[checked]))
            bad = checked & ((miss_a > allowed[ra]) | (miss_b > allowed[rb]))
            if bad.any():
                worst_bad_resistor = float(np.maximum(miss_a, miss_b)[bad].max())
        _count(out.resistors_skipped, SKIP_SAME_PAD, int(np.count_nonzero(same)))
        left = why[ra[~checked & ~same]]
        for code in np.unique(left).tolist():
            _count(out.resistors_skipped, _ROW_REASON[code],
                   int(np.count_nonzero(left == code)))

    # Hollow vias: what is left at the vertices round each drill circle once
    # the hop's own current is taken off.
    on_ring = rings.touched & ~terminal
    if rings.hops:
        left_over = np.where(on_ring, np.abs(inj), 0.0)
        out.resistors_checked += rings.hops
        out.resistor_mismatch_a = max(out.resistor_mismatch_a, float(left_over.max()))
        out.resistor_loss_w += rings.loss_w
        bad = left_over > lim + ROUNDOFF_FACTOR * noise
        if bad.any():
            worst_bad_resistor = max(worst_bad_resistor, float(left_over[bad].max()))

    # Loads. An end on copper closes on its row. An end on a node without
    # copper closes over the node: the pads its links reach must together
    # carry what the loads put into it.
    hub_result: dict = {}

    def _hub_end(node) -> tuple[float | None, float, float | None, str]:
        """``(mismatch, allowed, node voltage, why not)`` for a node without
        copper."""
        if node in hub_result:
            return hub_result[node]
        hub = hubs[node]
        result: tuple[float | None, float, float | None, str]
        if hub.other:
            result = (None, 0.0, None, SKIP_HUB_SHARED)
        elif not hub.links:
            result = (None, 0.0, None, SKIP_NO_COPPER)
        else:
            pad_rows = np.asarray([row for row, _r in hub.links], dtype=np.int64)
            pad_r = np.asarray([r for _row, r in hub.links], dtype=np.float64)
            uniq, first, counts = np.unique(pad_rows, return_index=True,
                                            return_counts=True)
            if blocked[uniq].any():
                result = (None, 0.0, None, SKIP_SOURCE)
            elif reference[uniq].any():
                result = (None, 0.0, None, SKIP_REFERENCE)
            elif (n_links[uniq] != counts).any():
                result = (None, 0.0, None, SKIP_PAD_LINK)
            else:
                # What the links put into the copper: each row's current
                # less that of the other (known) elements on it.
                through = residual[uniq]
                miss = abs(float(through.sum()) - hub.delivered)
                # A pad with one link gives the node's voltage: V + R I.
                one = counts == 1
                volts = (float(np.mean(v[uniq[one]] + pad_r[first[one]] * through[one]))
                         if one.any() else None)
                result = (miss, lim + ROUNDOFF_FACTOR * float(row_noise[uniq].sum()),
                          volts, "")
        hub_result[node] = result
        return result

    for amps, end_f, end_t in loads:
        misses: list[float] = []
        volts: list[float | None] = []
        skip = ""
        bad = False
        for end in (end_f, end_t):
            if isinstance(end, int):
                if closed[end]:
                    miss = abs(float(residual[end]))
                    misses.append(miss)
                    bad = bad or miss > allowed[end]
                    volts.append(float(v[end]))
                else:
                    skip = skip or _ROW_REASON[int(why[end])]
                    volts.append(None)
            else:
                hub_miss, hub_allowed, volt, reason = _hub_end(end)
                if hub_miss is None:
                    skip = skip or reason
                else:
                    misses.append(hub_miss)
                    bad = bad or hub_miss > hub_allowed
                volts.append(volt)
        if not misses:
            _count(out.loads_skipped, skip)
            continue
        out.loads_checked += 1
        out.load_mismatch_a = max(out.load_mismatch_a, max(misses))
        if bad:
            worst_bad_load = max(worst_bad_load, max(misses))
        if volts[0] is not None and volts[1] is not None:
            out.loads_in_power += 1
            out.load_power_w += amps * (volts[0] - volts[1])

    # ---- current conservation away from the terminals -----------------------
    leak = np.where(terminal, 0.0, inj)
    mag = np.abs(leak)
    out.leak_worst_a = float(mag.max())
    out.leak_total_a = float(mag.sum())
    # The vertex furthest over its own allowance is the one to point at.
    over = mag - ROUNDOFF_FACTOR * noise
    over[terminal | on_ring] = -np.inf
    worst = int(np.argmax(over))
    # Each piece of copper: what goes in through its terminals comes out.
    # Round-off adds up over a piece's vertices as a random walk.
    filled = np.diff(offsets) > 0
    starts = offsets[:-1][filled]
    piece_net = np.abs(np.add.reduceat(leak, starts))
    piece_noise = np.sqrt(np.add.reduceat(np.where(terminal, 0.0, noise) ** 2, starts))
    out.leak_net_a = float(piece_net.max())
    bad_piece = piece_net > lim + ROUNDOFF_FACTOR * piece_noise
    # Guard 2: a vertex the solve had inside a pad shares the pad's potential
    # with its other vertices. If every leaking vertex shares its potential
    # with another vertex, the pads here are not the pads of the solve.
    leaking = np.flatnonzero(over > lim)
    if leaking.size:
        mesh_i = int(np.searchsorted(offsets, worst, side="right") - 1)
        out.leak_worst_layer = str(layers[mesh_layer[mesh_i]].name)
        out.leak_worst_xy = [float(copper.xys[worst, 0]), float(copper.xys[worst, 1])]
        values, counts = np.unique(v, return_counts=True)
        if (counts[np.searchsorted(values, v[leaking])] > 1).all():
            raise _NotReproducible(
                "vertices outside the pads rebuilt for it hold a pad's "
                "potential, so it was solved with other terminals")

    # ---- power -----------------------------------------------------------------
    out.copper_loss_w = copper.loss
    out.operator_power_w = copper.operator_power
    p_scale = max(abs(copper.loss), abs(copper.operator_power))
    if p_scale > 0.0:
        out.field_mismatch = (copper.loss - copper.operator_power) / p_scale
        out.balance_mismatch = (out.terminal_power_w - copper.loss) / p_scale
    # The terminals' power and V' K V differ by the leaks times the
    # potentials they sit at; this much of that is round-off.
    power_noise = ROUNDOFF_FACTOR * float(np.sqrt(np.sum(
        (np.where(terminal, 0.0, noise) * v_rel) ** 2)))
    balance_ok = (abs(out.terminal_power_w - copper.loss)
                  <= POWER_LIMIT * p_scale + power_noise)
    out.clamped_triangles = copper.clamped
    out.clamped_area_fraction = copper.clamped_area_fraction

    # ---- verdict ---------------------------------------------------------------
    amps_lim = fmt_si(lim, "A")
    if leaking.size:
        where = ""
        if out.leak_worst_xy is not None:
            where = (f" on {out.leak_worst_layer} near "
                     f"({out.leak_worst_xy[0]:.2f}, {out.leak_worst_xy[1]:.2f}) mm")
        out.issues.append(
            f"Current is not conserved in the copper: "
            f"{fmt_si(float(mag[worst]), 'A')} appears at one vertex{where}, "
            f"away from any pad or via (limit {amps_lim}).")
    elif bad_piece.any():
        piece = int(np.argmax(np.where(bad_piece, piece_net, 0.0)))
        name = str(layers[mesh_layer[int(np.flatnonzero(filled)[piece])]].name)
        out.issues.append(
            f"Current is not conserved in the copper: a piece of {name} "
            f"gains or loses {fmt_si(float(piece_net[piece]), 'A')} away from "
            f"its pads and vias (limit {amps_lim}).")
    if worst_bad_load > 0.0:
        out.issues.append(
            f"The copper does not deliver a load's set current: out by "
            f"{fmt_si(worst_bad_load, 'A')} (limit {amps_lim}).")
    if worst_bad_resistor > 0.0:
        out.issues.append(
            f"The current in a via or series resistor does not match the "
            f"current the copper carries to it: out by "
            f"{fmt_si(worst_bad_resistor, 'A')} (limit {amps_lim}).")
    if abs(out.field_mismatch) > POWER_LIMIT:
        out.issues.append(
            f"The copper loss summed from the current density map differs "
            f"from the solver's own figure by {_fraction(out.field_mismatch)} "
            f"(limit {_fraction(POWER_LIMIT)})."
            + (f" {copper.clamped:,} sliver triangles reached the cotangent clamp."
               if copper.clamped else ""))
    if not balance_ok:
        out.issues.append(
            f"The power the terminals put into the copper differs from the "
            f"copper loss by {_fraction(out.balance_mismatch)} "
            f"(limit {_fraction(POWER_LIMIT)}).")
    # Whatever the rows are out by, the reference node makes up: its
    # round-off is that of all the terminal rows together.
    ground_allowed = lim + ROUNDOFF_FACTOR * float(np.sqrt(np.sum(row_noise[rows] ** 2)))
    if ground_current is not None and abs(ground_current) > ground_allowed:
        out.issues.append(
            f"The reference node carries {fmt_si(abs(ground_current), 'A')}, "
            f"so current out of the sources does not equal current into the "
            f"loads (limit {amps_lim}).")
    if out.issues:
        out.status = WARN
    else:
        out.within_roundoff = (
            max(out.leak_worst_a, out.leak_net_a, out.load_mismatch_a,
                out.resistor_mismatch_a, abs(ground_current or 0.0)) > lim
            or abs(out.balance_mismatch) > POWER_LIMIT)
    for name in _ROUNDOFF_FIGURES:
        value = getattr(out, name)
        if value is not None:
            setattr(out, name, float(f"{value:.4g}"))
    return out


# The fields that hold round-off and nothing else on a sound solve.
_ROUNDOFF_FIGURES = (
    "leak_worst_a", "leak_total_a", "leak_net_a", "reference_current_a",
    "load_mismatch_a", "resistor_mismatch_a", "field_mismatch",
    "balance_mismatch",
)


def _count(table: dict[str, int], key: str, n: int = 1) -> None:
    if n:
        table[key] = table.get(key, 0) + n


def _info(info, name: str) -> float | None:
    value = info.get(name) if isinstance(info, dict) else getattr(info, name, None)
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


# --- words for the report -----------------------------------------------------

def fmt_si(value: float, unit: str) -> str:
    """``2.1 pA`` / ``35 mW``: three significant figures and an SI prefix."""
    if not math.isfinite(value):
        return "-"
    mag = abs(value)
    if mag == 0.0:
        return f"0 {unit}"
    for scale, prefix in ((1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"),
                          (1e-12, "p"), (1e-15, "f")):
        if mag >= scale * 0.9995:
            return f"{value / scale:.3g} {prefix}{unit}"
    return f"{value:.2e} {unit}"


def _fraction(value: float) -> str:
    """A mismatch as a share of the whole: ``0.003 %``, or ``2e-13``."""
    mag = abs(value)
    if mag >= 1e-6:
        return f"{mag * 100:.2g} %"
    return "0" if mag == 0.0 else f"{mag:.1e}"


def _skipped(table: dict[str, int]) -> str:
    if not table:
        return ""
    parts = [f"{n:,} ({why})" for why, n in sorted(
        table.items(), key=lambda kv: -kv[1])]
    return " Not checked: " + ", ".join(parts) + "."


def verdict_text(check: SelfCheck) -> str:
    if check.status == OK:
        return "OK. Current and power balance on this solve."
    if check.status == WARN:
        return "Warning. " + " ".join(check.issues)
    if check.status == SKIPPED:
        reason = check.reason or "skipped"
        if reason == SKIP_VALUE_ONLY:
            return (f"Skipped ({reason}). This solve reused the mesh of the "
                    f"solve before it and changed only values, so the check "
                    f"was not run. Settings > Solver > Solve self-check, or "
                    f"--self-check always, runs it on every solve.")
        return (f"Skipped ({reason}). The check was not run on this solve.")
    return f"Not checked: {check.reason or NOT_AVAILABLE}."


def report_rows(check: SelfCheck) -> list[tuple[str, str]]:
    """The check as ``(label, text)`` rows for the report's appendix."""
    rows = [("Verdict", verdict_text(check))]
    if check.status in (NOT_CHECKED, SKIPPED):
        return rows
    lim = fmt_si(check.current_limit_a, "A")
    scale = (f"{fmt_si(check.load_current_a, 'A')} of load current"
             if check.load_current_a > 0 else
             f"{fmt_si(check.terminal_current_a, 'A')} through the terminals")
    rows.append((
        "Current in the copper",
        f"Away from pads and vias no current should enter or leave. Worst "
        f"{fmt_si(check.leak_worst_a, 'A')} at one vertex and "
        f"{fmt_si(check.leak_net_a, 'A')} net on one piece of copper, with "
        f"{scale} (limit {lim}). Round-off summed over all "
        f"{check.vertices - check.terminal_vertices:,} such vertices: "
        f"{fmt_si(check.leak_total_a, 'A')}."))
    if check.loads:
        text = f"{check.loads_checked:,} of {check.loads:,} checked."
        if check.loads_checked:
            text += (f" The copper delivers each one's set current to within "
                     f"{fmt_si(check.load_mismatch_a, 'A')} (limit {lim}).")
        rows.append(("Loads", text + _skipped(check.loads_skipped)))
    if check.resistors:
        text = f"{check.resistors_checked:,} of {check.resistors:,} checked."
        if check.resistors_checked:
            text += (f" Current in equals current out equals voltage over "
                     f"resistance to within "
                     f"{fmt_si(check.resistor_mismatch_a, 'A')} (limit {lim}).")
        rows.append(("Vias and series resistors",
                     text + _skipped(check.resistors_skipped)))
    if check.reference_current_a is not None:
        rows.append((
            "Sources against loads",
            f"The solver's reference node carries "
            f"{fmt_si(abs(check.reference_current_a), 'A')}. It is zero when "
            f"the current out of the sources equals the current into the "
            f"loads (limit {lim})."))
    if check.within_roundoff:
        rows.append((
            "Round-off",
            "A figure above is over the limit but within the round-off of "
            "its own equation, which grows with the rail voltage, the size "
            "of a pad, a sliver triangle or a very small resistance. It is "
            "not counted as a fault."))
    power = f"Copper loss {fmt_si(check.copper_loss_w, 'W')}"
    if check.resistors_checked:
        power += (f", checked vias and series resistors "
                  f"{fmt_si(check.resistor_loss_w, 'W')}")
    if check.loads_in_power:
        one = check.loads_in_power == 1
        verb = (("takes" if one else "take") if check.load_power_w >= 0
                else ("puts in" if one else "put in"))
        power += (f", {check.loads_in_power:,} checked load{'' if one else 's'} "
                  f"{verb} {fmt_si(abs(check.load_power_w), 'W')}")
    rows.append((
        "Power",
        f"{power}. The loss summed from the current density map differs from "
        f"the solver's own figure by {_fraction(check.field_mismatch)}, and "
        f"from the power the terminals put in by "
        f"{_fraction(check.balance_mismatch)} (limit "
        f"{_fraction(check.power_limit)})."
        + (" Both use the conductance of the heated copper, the one the "
           "electrothermal solve ended with."
           if check.thermal else "")))
    rows.append((
        "Sliver triangles",
        f"{check.clamped_triangles:,} of {check.triangles:,} reached the "
        f"cotangent clamp"
        + (f", {_fraction(check.clamped_area_fraction)} of the copper area."
           if check.clamped_triangles else ".")))
    rows.append((
        "What this shows",
        "The solve's numbers agree with each other. These balances hold at "
        "any mesh size, so they do not show that the mesh is fine enough."))
    return rows

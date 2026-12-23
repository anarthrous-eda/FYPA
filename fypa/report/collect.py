"""Build a :class:`~fypa.report.model.Report` from a solved design.

Headless: needs only the solution, its metadata dict and the settings. The
viewer adds what only it holds (capacitor / impedance results, the Messages
log, whether the solve is stale) through keyword arguments.

Definitions used throughout the report
--------------------------------------
* **Setpoint** - the voltage of the rail's SOURCE directive, or the output
  voltage of the REGULATOR that drives it. With several, the highest.
* **Voltage at a load** - the load's lowest supply (P) pin minus its highest
  return (N) pin: the worst differential voltage the part can see. A load on
  an ideal return (single-net directive) is referenced to its source return.
* **Drop** - setpoint minus the voltage at the load, so it includes both the
  supply and the return path; the return path's share is reported alongside.
* **Peak current density** - the mean over the hottest 0.05 mm² of a layer's
  copper (:func:`peak_density`), not the highest triangle.
"""
from __future__ import annotations

import datetime as _dt
import logging
import math
import re
from typing import cast

import numpy as np

from fypa.altium_geometry import (
    solve_copper_conductivity,
    volume_current_density,
)
from fypa.lean_solution import current_density_power
from fypa.rail_currents import RailCurrents
from fypa.rail_groups import compute_rail_groups
from fypa.report import checks
from fypa.report.model import (
    PASS,
    PEAK_AREA_MM2,
    PEAK_J_BASIS,
    SEVERITY_ORDER,
    DecouplingResult,
    LayerResult,
    LoadResult,
    RailReport,
    RegulatorResult,
    Report,
    ReportSettings,
    SeriesResult,
    ViaResult,
)
from fypa.topology.metadata_schema import TopologyMetadata
from fypa.worst_case import (
    RailRange,
    highest_voltage,
    lowest_voltage,
    rail_ranges,
    regulator_input_minimum,
)
from fypa.safe_paths import base_name, without_folders
from fypa.solution_sampling import (
    SolutionSampler,
    compute_via_rows,
    pin_display_pad,
)

log = logging.getLogger(__name__)

# The local temperature estimate for a solve saved without a temperature
# field reads the copper loss at this percentile of the per-face values.
_HEAT_PERCENTILE = 99.9

_SUPPLY_TERMS = {"SINK": ("P", "N"), "REGULATOR": ("IN_P", "IN_N")}


def hottest_area(values: np.ndarray, areas: np.ndarray,
                 area_mm2: float = PEAK_AREA_MM2
                 ) -> tuple[np.ndarray, np.ndarray]:
    """The hottest triangles whose areas add up to ``area_mm2``.

    Returns their indices, hottest first, and the area counted for each:
    its own, except the last, which is counted only as far as it is needed
    to reach ``area_mm2``. Copper smaller than ``area_mm2`` is returned
    whole. A value that is not finite counts as zero.
    """
    n = int(values.size)
    k = min(n, 512)
    while True:
        idx = (np.argpartition(values, n - k)[n - k:] if k < n
               else np.arange(n))
        if not np.isfinite(values[idx]).all():
            # Non-finite values sort to the top, so any would show up here.
            values = np.where(np.isfinite(values), values, 0.0)
            continue
        idx = idx[np.argsort(-values[idx], kind="stable")]
        cum = np.cumsum(areas[idx])
        if k >= n or cum[-1] >= area_mm2:
            break
        k = min(n, k * 8)
    stop = int(np.searchsorted(cum, area_mm2)) + 1
    if stop > idx.size:
        return idx, areas[idx].astype(np.float64)
    idx = idx[:stop]
    counted = areas[idx].astype(np.float64)
    counted[-1] -= cum[stop - 1] - area_mm2
    return idx, counted


def peak_density(values: np.ndarray, areas: np.ndarray,
                 area_mm2: float = PEAK_AREA_MM2) -> float:
    """The report's peak current density: the mean of the per-triangle
    ``values`` over the hottest ``area_mm2`` of copper, wherever on the
    layer that copper is.

    It is tied to an area of copper, not to a count of triangles, so it
    stops changing once the triangles at the hot spot are smaller than that
    area:

    * Beside a finite peak (a hole, a via, the inside of an arc) it reads
      the peak, a little low: 4 % low beside a 2 mm hole.
    * At a sharp inside corner, where the density rises without limit as
      the inverse cube root of the distance ``r`` to the corner, it settles
      at 1.2 times the density at ``r = sqrt(4 area / 3π)`` (0.146 mm for
      0.05 mm²), where the highest triangle grows with every refinement.
    * A triangle too small to hold any copper worth the name (a sliver left
      by the mesher, whose gradient is round-off) carries no weight.

    Where one triangle is larger than the area, this is that triangle's
    value. See "Peak current density" in docs/validation.md.
    """
    if values.size == 0:
        return 0.0
    idx, counted = hottest_area(values, areas, area_mm2)
    return _mean_over(values, idx, counted)


def _mean_over(values: np.ndarray, idx: np.ndarray, counted: np.ndarray
               ) -> float:
    total = float(counted.sum())
    hot = np.where(np.isfinite(values[idx]), values[idx], 0.0)
    if total <= 0.0:
        # No area to weight by (degenerate triangles only).
        return float(hot.max()) if hot.size else 0.0
    return float(np.dot(hot, counted) / total)


def _flat_faces(parts, faces: np.ndarray | None = None) -> np.ndarray:
    """True for each triangle whose three corner voltages are equal, over
    all of a layer's triangles in ``parts`` order, or over the triangles
    ``faces`` (indices into that order) only."""
    out = np.zeros(sum(len(p[1]) for p in parts) if faces is None
                   else faces.size, dtype=bool)
    offset = 0
    for _, tri, pot, *_ in parts:
        n = len(tri)
        if faces is None:
            a, b, c = pot[tri].T
            out[offset:offset + n] = (a == b) & (a == c)
        else:
            here = np.flatnonzero((faces >= offset) & (faces < offset + n))
            if here.size:
                a, b, c = pot[tri[faces[here] - offset]].T
                out[here] = (a == b) & (a == c)
        offset += n
    return out


def _check_peak_density(parts, densities, areas, peak, hot=None):
    """Audit the peak without changing the saved field.

    The linear voltage interpolant is constant when all three corner
    voltages are equal. The historical gradient formula can nevertheless
    produce large spurious currents by cancellation on very small faces.
    Only faces in the hottest area (``hot``, when the caller has it) can
    move the result, and one that holds next to no area cannot move it far.
    """
    if not peak > 0:
        return peak
    idx = hottest_area(densities, areas)[0] if hot is None else hot
    if not np.any(_flat_faces(parts, idx) & (densities[idx] > 0)):
        return peak
    # Recompute the same statistic with every zero-gradient triangle at zero.
    checked = densities.copy()
    checked[_flat_faces(parts)] = 0.0
    return peak_density(checked, areas)


def _peak_marker(values: np.ndarray, idx: np.ndarray, counted: np.ndarray
                 ) -> int:
    """The triangle the peak is marked at: the hottest in the hottest area,
    once the first hundredth of that area is passed. A sliver whose value is
    round-off holds far less than that, so it cannot take the marker."""
    if idx.size == 0:
        return 0
    cum = np.cumsum(counted)
    at = int(np.searchsorted(cum, 0.01 * cum[-1]))
    return int(idx[min(at, idx.size - 1)])


def build_report(
    solution,
    metadata: dict,
    settings: ReportSettings | None = None,
    *,
    decoupling: dict[str, DecouplingResult] | None = None,
    decoupling_note: str = "",
    solve_stale: bool = False,
    messages: list[tuple[str, str]] | None = None,
    source_kind: str = "altium",
    fypa_version: str | None = None,
    render_figures: bool = True,
    topology: bool = True,
) -> Report:
    """Assemble the whole report. ``decoupling`` maps rail → result for the
    rails the capacitor analysis covered; any other rail gets
    ``decoupling_note`` as its "not analysed" reason."""
    settings = settings or ReportSettings()
    metadata = metadata or {}
    sampler = SolutionSampler(solution, metadata)
    rail_names, rail_to_members = compute_rail_groups(
        cast("TopologyMetadata", metadata))
    net_to_rail = {n: rail for rail, members in rail_to_members.items()
                   for n in members}
    directives = [d for d in metadata.get("directives", [])
                  if d.get("role") != "AUTO_BRIDGE"]
    pin_v = _sample_directive_pins(sampler, directives)

    ctx = _Context(sampler, metadata, directives, pin_v, rail_to_members,
                   net_to_rail, settings)
    via_rows = compute_via_rows(sampler)

    rails: list[RailReport] = []
    for name in rail_names:
        rail = ctx.build_rail(name, via_rows)
        if rail is None:
            continue
        dec = (decoupling or {}).get(name)
        if dec is None and rail.kind == "supply":
            if decoupling is None:
                dec = DecouplingResult(
                    analysed=False,
                    reason=decoupling_note or "Not run for this report.")
            else:
                dec = DecouplingResult(
                    analysed=False, flag_missing=True,
                    reason="No decoupling capacitors were identified on "
                    "this rail.")
        rail.decoupling = dec
        checks.rail_findings(rail, settings)
        if render_figures and rail.kind == "supply":
            try:
                ctx.draw_figures(rail)
            except Exception:
                log.warning("Report figures failed for rail %s", name,
                            exc_info=True)
                rail.figures_note = ("Some figures of this rail are missing: "
                                     "FYPA could not draw them.")
        rails.append(rail)

    order = {s: i for i, s in enumerate(SEVERITY_ORDER)}
    rails.sort(key=lambda r: (
        r.kind != "supply", order.get(r.status, 9),
        -(r.nominal_v or 0.0), r.name))

    if fypa_version is None:
        try:
            from fypa.cli import display_version
            fypa_version = display_version()
        except Exception:
            fypa_version = "?"

    from fypa.selfcheck import for_report as self_check_for_report
    from fypa.solve_quality import quality_note
    mesher = metadata.get("mesher_config") or {}
    quality = str(mesher.get("quality", "standard" if mesher else ""))
    # The conservation check that ran when the solve was packaged (or "not
    # available" for a solve saved without one).
    self_check = self_check_for_report(solution)
    report = Report(
        project_name=str(metadata.get("project_name") or "Untitled"),
        # Names only: a report is sent to others, and a full path tells them
        # the user's name and folders.
        prjpcb_path=base_name(metadata.get("prjpcb_path")),
        pcbdoc_path=base_name(metadata.get("pcbdoc_path")),
        generated=_dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        fypa_version=str(fypa_version),
        settings=settings,
        rails=rails,
        design_findings=checks.design_findings(metadata, solution,
                                               solve_stale, self_check),
        self_check=self_check,
        solve_stale=solve_stale,
        source_kind=source_kind,
        analyses=_analyses_label(rails, metadata),
        solve_quality=quality,
        quality_note=quality_note(quality, mesher),
        setup_rows=_setup_rows(metadata, solution, settings, solve_stale),
        stackup_rows=_stackup_rows(metadata),
        messages=[(level, without_folders(text)) for level, text in messages or []],
    )
    if topology and settings.include_topology:
        report.topology_svg = _topology_svg(metadata)
    return report


def report_context(solution, metadata: dict,
                   settings: ReportSettings | None = None) -> _Context:
    """The report's shared lookups (pin voltages, rail loads, regulator
    input currents) for one solve, without building any rail. The heat
    export for FYTA (:mod:`fypa.fyta_export`) reads its part powers through
    this so they are the report's figures."""
    settings = settings or ReportSettings()
    metadata = metadata or {}
    sampler = SolutionSampler(solution, metadata)
    _names, rail_to_members = compute_rail_groups(
        cast("TopologyMetadata", metadata))
    net_to_rail = {n: rail for rail, members in rail_to_members.items()
                   for n in members}
    directives = [d for d in metadata.get("directives", [])
                  if d.get("role") != "AUTO_BRIDGE"]
    pin_v = _sample_directive_pins(sampler, directives)
    return _Context(sampler, metadata, directives, pin_v, rail_to_members,
                    net_to_rail, settings)


def load_results(
    solution,
    metadata: dict,
    settings: ReportSettings | None = None,
) -> list[tuple[LoadResult, RailReport]]:
    """Every load (SINK, regulator input) on a driven rail with its rail -
    the same numbers as the report's load table and checks, without the
    copper, via, thermal and figure work. Each load's ``status`` is set."""
    return topology_results(solution, metadata, settings)[0]


# Supply-side terminal -> its return, for the per-port voltages.
_PORT_RETURN = {"P": "N", "IN_P": "IN_N", "OUT_P": "OUT_N"}
# Terminals that put power out: their port voltage is the pins' mean, not
# the worst (lowest) one a load is judged on.
_OUTPUT_TERMS = {("SOURCE", "P"), ("REGULATOR", "OUT_P")}


def topology_results(
    solution,
    metadata: dict,
    settings: ReportSettings | None = None,
) -> tuple[list[tuple[LoadResult, RailReport]], dict[str, float]]:
    """``(loads, ports)`` for the Topology tab, from one sampling pass.

    ``loads`` is :func:`load_results`. ``ports`` maps
    ``"ROLE:label:TERM"`` (``"SINK:J1:P"``, ``"REGULATOR:U6:OUT_P"``) to the
    voltage at that supply-side terminal: its pins minus its return pins
    (the highest), or minus the rail's source return when the return is
    ideal - like the report's voltage at load. A load's input takes its
    lowest pin, a source's or regulator's output the mean of its pins."""
    settings = settings or ReportSettings()
    metadata = metadata or {}
    sampler = SolutionSampler(solution, metadata)
    rail_names, rail_to_members = compute_rail_groups(
        cast("TopologyMetadata", metadata))
    net_to_rail = {n: rail for rail, members in rail_to_members.items()
                   for n in members}
    directives = [d for d in metadata.get("directives", [])
                  if d.get("role") != "AUTO_BRIDGE"]
    pin_v = _sample_directive_pins(sampler, directives)
    ctx = _Context(sampler, metadata, directives, pin_v, rail_to_members,
                   net_to_rail, settings)
    out: list[tuple[LoadResult, RailReport]] = []
    for name in rail_names:
        sources = ctx.sources_of(name)
        if not sources:
            continue
        src_di, src, setpoint = ctx.setpoint_source(sources)
        rail = RailReport(name=name, kind="supply",
                          members=list(rail_to_members.get(name, [name])),
                          nominal_v=None, source_label="", load_a=None,
                          polarity=ctx.polarity(name))
        ctx._loads(rail, setpoint, ctx.source_return_v(src_di, src))
        checks.rail_findings(rail, settings)
        out.extend((ld, rail) for ld in rail.loads)

    ports: dict[str, float] = {}
    for di, d in enumerate(directives):
        role = str(d.get("role") or "")
        label = str(d.get("label") or d.get("designator") or "?")
        for term, ret in _PORT_RETURN.items():
            p_volts = ctx.volts(di, term)
            if not p_volts:
                continue
            rail = ctx.rail_of(d, term)
            # The worst pin in size space: on a negative rail the one
            # nearest 0 V, and the return pin furthest the other way.
            s = ctx.polarity(rail) if rail else 1
            n_volts = [s * v for v in ctx.volts(di, ret)]
            if n_volts:
                v_ret = max(n_volts)
            else:
                v_ret = s * (ctx.src_ret.get(rail, 0.0) if rail else 0.0)
            p_sizes = [s * v for v in p_volts]
            v_p = (sum(p_sizes) / len(p_sizes)
                   if (role, term) in _OUTPUT_TERMS else min(p_sizes))
            ports[f"{role}:{label}:{term}"] = s * (v_p - v_ret)
    return out, ports


# --- sampling -----------------------------------------------------------------

def _sample_directive_pins(sampler: SolutionSampler, directives: list[dict]
                           ) -> dict[tuple[int, str], list[tuple[dict, float | None]]]:
    """``{(directive index, terminal): [(pin, voltage), …]}`` in one batch."""
    requests: dict[tuple[str, str], list[tuple[object, float, float]]] = {}
    keyed: dict[tuple[int, str], list[tuple[dict, object]]] = {}
    for di, d in enumerate(directives):
        for term_name, term in (d.get("terminals") or {}).items():
            lst = keyed.setdefault((di, term_name), [])
            for pi, pin in enumerate(term.get("pins", [])):
                key = (di, term_name, pi)
                lst.append((pin, key))
                phys = sampler.id_to_phys.get(pin.get("layer_id"))
                x, y = pin.get("x_mm"), pin.get("y_mm")
                if phys is None or x is None or y is None:
                    continue
                requests.setdefault((phys, pin.get("net", "")), []).append(
                    (key, float(x), float(y)))
    samples = sampler.sample_batch(requests)
    return {k: [(pin, samples.get(key, (None,))[0]) for pin, key in lst]
            for k, lst in keyed.items()}


def _pin_nets(d: dict, term: str) -> set[str]:
    return {p.get("net") for p in ((d.get("terminals") or {}).get(term) or {})
            .get("pins", []) if p.get("net")}


def _mean(vals) -> float | None:
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def _float(x) -> float | None:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _regulator_kind(d: dict) -> str:
    rtype = d.get("regulator_type")
    topo = d.get("smps_topology")
    phases = int(d.get("phases") or 0)
    if rtype == "SMPS" and (topo or phases > 1):
        return (f"SMPS {topo.lower()}" if topo else "SMPS") + (
            f", {phases} phases" if phases > 1 else "")
    return rtype or "Regulator"


def _remote_sense_label(d: dict) -> str:
    """``"remote sense at U6"`` (``"… at U6 / U6"`` when the return is sensed
    remotely too) for a remote-sensed SOURCE / REGULATOR; ``""`` when it
    senses locally."""
    sense = d.get("remote_sense") or {}

    def _parts(side: str) -> str:
        names: list[str] = []
        for pin in (sense.get(side) or {}).get("pins") or []:
            comp = pin.get("component")
            if comp and comp not in names:
                names.append(comp)
        return ",".join(names)
    p, n = _parts("P"), _parts("N")
    if not (p or n):
        return ""
    where = " / ".join(x for x in (p or "local", n) if x) if n else p
    return f"remote sense at {where}"


def _series_kind(designator: str) -> str:
    m = re.match(r"[A-Za-z]+", designator or "")
    prefix = (m.group(0).upper() if m else "")
    return {"FB": "Ferrite", "L": "Inductor", "R": "Resistor", "F": "Fuse",
            "J": "Connector", "JP": "Jumper", "NT": "Net tie",
            "Q": "Transistor"}.get(prefix, "Series part")


class _Context:
    """Shared lookups for building every rail."""

    def __init__(self, sampler, metadata, directives, pin_v, rail_to_members,
                 net_to_rail, settings):
        self.sampler = sampler
        self.metadata = metadata
        self.directives = directives
        self.pin_v = pin_v
        self.rail_to_members = rail_to_members
        self.net_to_rail = net_to_rail
        self.settings = settings
        self._currents = RailCurrents(directives, rail_to_members)
        # Rail name -> how far its supply's range moves it off the solve.
        self.ranges = rail_ranges(directives, rail_to_members)
        self._layer_cache: dict[tuple[str, str], dict | None] = {}
        self.stackup_by_name = {r.get("name"): r
                                for r in metadata.get("stackup", [])}
        # Rail name -> absolute potential of its source's return pins.
        self.src_ret: dict[str, float] = {}

    # --- directive helpers --------------------------------------------------

    def volts(self, di: int, term: str) -> list[float]:
        return [v for _p, v in self.pin_v.get((di, term), []) if v is not None]

    def rail_of(self, d: dict, term: str) -> str | None:
        for net in _pin_nets(d, term):
            if net in self.net_to_rail:
                return self.net_to_rail[net]
        return None

    def sources_of(self, rail: str) -> list[tuple[int, dict, float]]:
        members = set(self.rail_to_members.get(rail, [rail]))
        out = []
        for di, d in enumerate(self.directives):
            role = d.get("role")
            term = {"SOURCE": "P", "REGULATOR": "OUT_P"}.get(role)
            if term and _pin_nets(d, term) & members:
                v = _float(d.get("value"))
                if v is not None:
                    out.append((di, d, v))
        return out

    @staticmethod
    def setpoint_source(sources: list[tuple[int, dict, float]]
                        ) -> tuple[int, dict, float]:
        """The supply a rail is judged against: the one furthest from 0 V
        (the highest on a positive rail, the most negative on a negative
        one)."""
        return max(sources, key=lambda s: abs(s[2]))

    def polarity(self, rail: str) -> int:
        """-1 for a rail whose supplies are all below 0 V, else +1."""
        rng = self.ranges.get(rail)
        return rng.polarity if rng is not None else 1

    def source_return_v(self, di: int, d: dict) -> float:
        """Absolute potential at a source's return pins (0 V for an ideal
        return). Referencing loads to this removes the global datum's offset."""
        term = "N" if d.get("role") == "SOURCE" else "OUT_N"
        v = _mean(self.volts(di, term))
        return 0.0 if v is None else v

    def rail_load(self, rail: str) -> float | None:
        """Total DC current drawn from a rail (see :mod:`fypa.rail_currents`)."""
        return self._currents.rail_load(rail)

    def regulator_input_current(self, d: dict) -> float | None:
        return self._currents.regulator_input_current(d)

    # --- per-layer mesh stats -----------------------------------------------

    def layer_stats(self, phys: str, net: str) -> dict | None:
        key = (phys, net)
        if key in self._layer_cache:
            return self._layer_cache[key]
        li = self.sampler.index_by_pair.get(key)
        if li is None:
            self._layer_cache[key] = None
            return None
        ls = self.sampler.solution.layer_solutions[li]
        cond = float(self.sampler.solution.problem.layers[li].conductance)
        # Sheet |J| (A/mm of width) → A/mm² of copper cross-section.
        j_scale = volume_current_density(
            1.0, cond, solve_copper_conductivity(self.metadata, phys))
        parts = []
        loss = 0.0
        v_min = (math.inf, None)
        v_max = (-math.inf, None)
        j_faces, j_xy, j_area = [], [], []
        for mesh_i, (xys, tri, pot, pd) in enumerate(zip(
                ls.vertex_xys, ls.triangles, ls.potentials, ls.power_densities)):
            xys = np.asarray(xys)
            tri = np.asarray(tri)
            pot = np.asarray(pot, dtype=np.float64)
            if xys.shape[0] == 0 or tri.size == 0:
                continue
            used = np.unique(tri.ravel())
            vu = pot[used]
            i_lo = int(np.argmin(vu))
            if vu[i_lo] < v_min[0]:
                v_min = (float(vu[i_lo]), tuple(xys[used[i_lo]]))
            i_hi = int(np.argmax(vu))
            if vu[i_hi] > v_max[0]:
                v_max = (float(vu[i_hi]), tuple(xys[used[i_hi]]))
            p = xys[tri]
            area = 0.5 * np.abs(
                (p[:, 1, 0] - p[:, 0, 0]) * (p[:, 2, 1] - p[:, 0, 1])
                - (p[:, 2, 0] - p[:, 0, 0]) * (p[:, 1, 1] - p[:, 0, 1]))
            pd_arr = (np.asarray(pd, dtype=np.float64) if pd is not None
                      else np.zeros(tri.shape[0]))
            loss += float(np.nansum(pd_arr * area))
            # Each triangle's own conductance after an electro-thermal solve.
            j = np.sqrt(np.maximum(
                current_density_power(ls, mesh_i, pd_arr, cond) * cond, 0.0)) * j_scale
            j_faces.append(j)
            j_xy.append(p.mean(axis=1))
            j_area.append(area)
            parts.append((xys, tri, pot, pd_arr, j))
        if not parts:
            self._layer_cache[key] = None
            return None
        j_all = np.concatenate(j_faces)
        xy_all = np.concatenate(j_xy)
        area_all = np.concatenate(j_area)
        hot, counted = hottest_area(j_all, area_all)
        peak = _mean_over(j_all, hot, counted)
        i_pk = _peak_marker(j_all, hot, counted)
        stats = {
            "parts": parts, "loss": loss, "v_min": v_min[0],
            "v_min_xy": v_min[1], "v_max": v_max[0], "v_max_xy": v_max[1],
            "peak_j": peak,
            "checked_peak_j": _check_peak_density(parts, j_all, area_all,
                                                  peak, hot),
            "peak_j_xy": (float(xy_all[i_pk, 0]), float(xy_all[i_pk, 1])),
        }
        self._layer_cache[key] = stats
        return stats

    def rail_layers(self, rail: str) -> list[tuple[str, str]]:
        members = set(self.rail_to_members.get(rail, [rail]))
        pairs = [pair for pair in self.sampler.index_by_pair
                 if pair[1] in members]
        order = {r.get("name"): i
                 for i, r in enumerate(self.metadata.get("stackup", []))}
        return sorted(pairs, key=lambda p: (order.get(p[0], 1 << 20), p[1]))

    def copper_label(self, phys: str) -> str:
        row = self.stackup_by_name.get(phys) or {}
        oz = _float(row.get("copper_thickness_oz"))
        if oz is None:
            um = _float(row.get("copper_thickness_mm"))
            return f"{um * 1000:.0f} µm" if um else "-"
        return f"{oz:.2g} oz"

    # --- rail assembly --------------------------------------------------------

    def build_rail(self, name: str, via_rows: list[dict]) -> RailReport | None:
        members = list(self.rail_to_members.get(name, [name]))
        sources = self.sources_of(name)
        if sources:
            kind = "supply"
        elif any(_pin_nets(d, t) & set(members)
                 for d in self.directives
                 for t in ("N", "OUT_N", "IN_N")):
            kind = "return"
        else:
            # Sinks with no source: the rail was never solved (open loop);
            # the design findings already say so.
            return None

        rail = RailReport(name=name, kind=kind, members=members,
                          nominal_v=None, source_label="", load_a=None,
                          polarity=self.polarity(name))
        if kind == "supply":
            src_di, src, setpoint = self.setpoint_source(sources)
            src_ret = self.source_return_v(src_di, src)
            label = str(src.get("display_name") or src.get("label")
                        or src.get("designator"))
            if src.get("role") == "REGULATOR":
                in_rail = self.rail_of(src, "IN_P")
                rail.source_label = (f"{label} ({_regulator_kind(src)}"
                                     + (f", from {in_rail})" if in_rail
                                        else ")"))
            else:
                rail.source_label = f"{label} (source)"
            sense = _remote_sense_label(src)
            if sense:
                rail.source_label += f", {sense}"
            if len(sources) > 1:
                rail.source_label += f" + {len(sources) - 1} more"
            load = self.rail_load(name)
            rail.load_a = None if load is None else rail.polarity * load
            self._loads(rail, setpoint, src_ret)
            if rail.source_min_v is not None and rail.source_max_v is not None:
                rail.source_label += (f", range {rail.source_min_v:.4g}–"
                                      f"{rail.source_max_v:.4g} V")
            self._series_and_regulators(rail)
        else:
            rail.nominal_v = 0.0
            rail.source_label = "Return path"

        self._copper(rail)
        self._vias(rail, via_rows)
        self._thermal(rail)
        return rail

    def _loads(self, rail: RailReport, setpoint: float, src_ret: float) -> None:
        """The rail's loads, worked out in size space (see
        :attr:`RailReport.polarity`): every potential is multiplied by the
        rail's polarity, so on a negative rail the worst pin is the one
        nearest 0 V and the drop is measured towards it. ``setpoint`` and
        ``src_ret`` are the real (signed) values."""
        members = set(rail.members)
        s = rail.polarity
        raw_ret = src_ret
        setpoint, src_ret = s * setpoint, s * src_ret
        rail.nominal_v = setpoint
        rng = self.ranges.get(rail.name)
        if rng is not None and rng.toleranced:
            rail.source_min_v, rail.source_max_v = rng.v_min, rng.v_max
        for di, d in enumerate(self.directives):
            role = d.get("role")
            if role not in _SUPPLY_TERMS:
                continue
            p_term, n_term = _SUPPLY_TERMS[role]
            if not (_pin_nets(d, p_term) & members):
                continue
            p_pins = [(p, s * v) for p, v in self.pin_v.get((di, p_term), [])
                      if v is not None]
            n_volts = [s * v for v in self.volts(di, n_term)]
            label = str(d.get("label") or d.get("designator") or "?")
            key = f"{role}:{label}"
            # A free marker is keyed by its EDIT_<id> label but shown by name.
            label = str(d.get("display_name") or label)
            nets = sorted(_pin_nets(d, p_term) & members)
            limits: dict = {}
            if role == "SINK":
                current = _float(d.get("value"))
                current = None if current is None else s * current
                kind = "sink"
                min_v = _float(d.get("min_voltage"))
                max_v = _float(d.get("max_voltage"))
            else:
                current = self.regulator_input_current(d)
                current = None if current is None else s * current
                out_rail = self.rail_of(d, "OUT_P")
                kind = "regulator input"
                label = f"{label} → {out_rail}" if out_rail else label
                need = regulator_input_minimum(d)
                min_v = need[0] if need else None
                max_v = _float(d.get("vin_max"))
                limits = {
                    "min_name": "input minimum",
                    "max_name": "PDN_VIN_MAX",
                    "min_basis": need[1] if need else "",
                    "regulator_type": str(d.get("regulator_type") or ""),
                }
            load = LoadResult(
                label=label, kind=kind, net=", ".join(nets),
                pin_count=len(self.pin_v.get((di, p_term), [])),
                current_a=current, v_load=None, drop_v=None,
                return_drop_v=None, min_v=min_v, margin_v=None,
                status=PASS, max_v=max_v, key=key, **limits)
            if p_pins:
                worst_pin, v_p = min(p_pins, key=lambda pv: pv[1])
                v_ret = max(n_volts) if n_volts else src_ret
                load.v_load = v_p - v_ret
                load.drop_v = setpoint - load.v_load
                load.return_drop_v = (max(n_volts) - src_ret) if n_volts else 0.0
                load.worst_pin = pin_display_pad(worst_pin)
                load.worst_layer = self.sampler.layer_name(
                    worst_pin.get("layer_id"))
                load.worst_xy = (_float(worst_pin.get("x_mm")) or 0.0,
                                 _float(worst_pin.get("y_mm")) or 0.0)
                if min_v is not None:
                    load.margin_v = load.v_load - min_v
                if rng is not None and rng.low > 0:
                    load.v_low = lowest_voltage(load.v_load, rng)
                    if min_v is not None:
                        load.margin_low_v = load.v_low - min_v
                if max_v is not None or (rng is not None and rng.high > 0):
                    load.v_high = highest_voltage(
                        load.v_load, rng or RailRange(setpoint, 0.0, 0.0,
                                                      False))
                    if max_v is not None:
                        load.margin_high_v = max_v - load.v_high
            rail.loads.append(load)
            for pin, v in self.pin_v.get((di, p_term), []):
                # The real (signed) voltage at each pin, for the listing.
                rail.pin_rows.append({
                    "load": label, "pad": pin_display_pad(pin),
                    "net": pin.get("net", ""),
                    "layer": self.sampler.layer_name(pin.get("layer_id")),
                    "x_mm": pin.get("x_mm"), "y_mm": pin.get("y_mm"),
                    "v_abs": v,
                    "v_load": None if v is None else v - s * (
                        max(n_volts) if n_volts else src_ret),
                })
        v_loads = [ld.v_load for ld in rail.loads if ld.v_load is not None]
        drops = [ld.drop_v for ld in rail.loads if ld.drop_v is not None]
        if v_loads and drops:
            rail.lowest_v = min(v_loads)
            rail.worst_drop_v = max(drops)
            if setpoint:
                rail.worst_drop_pct = 100.0 * rail.worst_drop_v / setpoint
        margins = [ld.limiting_margin_v for ld in rail.loads
                   if ld.limiting_margin_v is not None]
        rail.min_margin_v = min(margins) if margins else None
        self.src_ret[rail.name] = raw_ret

    def _series_and_regulators(self, rail: RailReport) -> None:
        members = set(rail.members)
        for di, d in enumerate(self.directives):
            role = d.get("role")
            if role == "RESISTOR" and (
                    (_pin_nets(d, "P") | _pin_nets(d, "N")) & members):
                r = _float(d.get("value"))
                vp = _mean(self.volts(di, "P"))
                vn = _mean(self.volts(di, "N"))
                dv = None if vp is None or vn is None else vp - vn
                i = dv / r if dv is not None and r else None
                nets = " → ".join(sorted(_pin_nets(d, "P")) +
                                  sorted(_pin_nets(d, "N")))
                desig = str(d.get("display_name") or d.get("label")
                            or d.get("designator") or "?")
                rail.series.append(SeriesResult(
                    designator=desig, kind=_series_kind(desig),
                    resistance_ohm=r or 0.0, nets=nets, current_a=i,
                    delta_v=dv,
                    loss_w=None if i is None or r is None else i * i * r))
            elif role == "REGULATOR" and _pin_nets(d, "OUT_P") & members:
                v_in_p = _mean(self.volts(di, "IN_P"))
                v_in_n = _mean(self.volts(di, "IN_N"))
                v_in = (None if v_in_p is None
                        else v_in_p - (v_in_n if v_in_n is not None else 0.0))
                v_out_p = _mean(self.volts(di, "OUT_P"))
                v_out_n = _mean(self.volts(di, "OUT_N"))
                v_out = (None if v_out_p is None
                         else v_out_p - (v_out_n or 0.0))
                i_out = self.rail_load(rail.name)
                i_in = self.regulator_input_current(d)
                loss = None
                if (v_in is not None and i_in is not None
                        and v_out is not None and i_out is not None):
                    # Signed: on a negative rail both factors are negative.
                    loss = v_in * i_in - v_out * i_out
                i_out = None if i_out is None else abs(i_out)
                i_in = None if i_in is None else abs(i_in)
                sense = _remote_sense_label(d)
                rail.regulators.append(RegulatorResult(
                    designator=str(d.get("label") or d.get("designator")),
                    kind=(_regulator_kind(d)
                          + (f" · {sense}" if sense else "")),
                    input_rail=self.rail_of(d, "IN_P"),
                    output_rail=rail.name,
                    v_out_set=_float(d.get("value")) or 0.0,
                    v_in=v_in, i_out=i_out, i_in=i_in, loss_w=loss,
                    gain=_float(d.get("gain"))))

    def _copper(self, rail: RailReport) -> None:
        total_loss = 0.0
        results = []
        worst = None
        v_hi, v_lo = -math.inf, math.inf
        for phys, net in self.rail_layers(rail.name):
            st = self.layer_stats(phys, net)
            if st is None:
                continue
            total_loss += st["loss"]
            v_hi = max(v_hi, st["v_max"])
            v_lo = min(v_lo, st["v_min"])
            # The worst point: the lowest, or on a negative rail the highest
            # (nearest 0 V) - compared in size space.
            if rail.polarity > 0:
                size, xy = st["v_min"], st["v_min_xy"]
            else:
                size, xy = -st["v_max"], st["v_max_xy"]
            if worst is None or size < worst[0]:
                worst = (size, phys, xy)
            results.append((phys, net, st))
        # One row per physical layer, merging the rail's nets on it.
        by_phys: dict[str, LayerResult] = {}
        v_range: dict[str, tuple[float, float]] = {}
        checked_by_phys = {}
        for phys, net, st in results:
            checked_by_phys[phys] = max(checked_by_phys.get(phys, 0.0), st["checked_peak_j"])
            lr = by_phys.get(phys)
            if lr is None:
                by_phys[phys] = LayerResult(
                    layer=phys, nets=[net], copper=self.copper_label(phys),
                    drop_across_v=st["v_max"] - st["v_min"],
                    peak_j_a_per_mm2=st["peak_j"], peak_j_xy=st["peak_j_xy"],
                    loss_w=st["loss"], share=0.0)
                v_range[phys] = (st["v_min"], st["v_max"])
            else:
                lr.nets.append(net)
                lo = min(v_range[phys][0], st["v_min"])
                hi = max(v_range[phys][1], st["v_max"])
                v_range[phys] = (lo, hi)
                lr.drop_across_v = hi - lo
                lr.loss_w += st["loss"]
                if st["peak_j"] > lr.peak_j_a_per_mm2:
                    lr.peak_j_a_per_mm2 = st["peak_j"]
                    lr.peak_j_xy = st["peak_j_xy"]
        for lr in by_phys.values():
            lr.share = lr.loss_w / total_loss if total_loss > 0 else 0.0
            checked = checked_by_phys[lr.layer]
            if lr.peak_j_a_per_mm2 - checked > max(0.01 * lr.peak_j_a_per_mm2, 0.001):
                lr.checked_peak_j_a_per_mm2 = checked
        rail.layers = list(by_phys.values())
        rail.loss_w = total_loss if results else None
        rail.peak_j_a_per_mm2 = max(
            (lr.peak_j_a_per_mm2 for lr in rail.layers), default=None)
        if rail.peak_j_a_per_mm2 is not None:
            checked = max(checked_by_phys.values())
            peak = rail.peak_j_a_per_mm2
            if peak - checked > max(0.01 * peak, 0.001):
                rail.peak_j_note = (
                    "Roundoff may inflate this peak. Setting current to zero on "
                    "triangles with identical vertex voltages gives "
                    f"{checked:.3g} A/mm². Verify the hotspot on a refined mesh.")
        if worst is not None and worst[2] is not None:
            rail.worst_point = (worst[1], float(worst[2][0]),
                                float(worst[2][1]))
        if rail.kind == "return" and results:
            rail.ground_rise_v = v_hi - v_lo

    def _vias(self, rail: RailReport, via_rows: list[dict]) -> None:
        members = set(rail.members)
        rows = sorted((r for r in via_rows if r["net"] in members),
                      key=lambda r: -r["current"])
        limit = self.settings.via_limit_a
        rail.vias_total = len(rows)
        # Strictly above, with a hair of tolerance: a via sized to carry
        # exactly the limit (a 1 A test structure) is at it, not over it.
        over = limit * (1.0 + 1e-6)
        rail.vias_over = sum(1 for r in rows if r["current"] > over)
        rail.max_via_a = rows[0]["current"] if rows else None
        n = max(self.settings.top_vias, rail.vias_over)
        rail.vias = [ViaResult(
            x_mm=r["x_mm"], y_mm=r["y_mm"], net=r["net"], span=r["layer_span"],
            drill_mm=r.get("hole_diameter_mm"),
            fill=(r.get("ipc4761_label") or "-"),
            current_a=r["current"], delta_v=r["delta_v"], power_w=r["power"],
            over_limit=r["current"] > over) for r in rows[:n]]

    def _thermal(self, rail: RailReport) -> None:
        cfg = self.metadata.get("thermal_config") or {}
        if not cfg.get("enabled"):
            rail.thermal_note = ("Not analysed. Electrothermal coupling was "
                                 "off for this solve.")
            return
        # Use the final relaxed field, including any board spreading. A
        # local power-density estimate is only meaningful for the old model.
        solution = self.sampler.solution
        rises = [
            getattr(solution.layer_solutions[self.sampler.index_by_pair[pair]],
                    "max_temperature_rise_c", None)
            for pair in self.rail_layers(rail.name)
        ]
        peak = max((value for value in rises if value is not None), default=None)
        if peak is not None:
            rail.max_temp_rise_c = peak
            model = "board heat spreading" if cfg.get("spreading") else "local cooling"
            rail.thermal_note = (
                f"Maximum over the rail's solved copper triangles with {model}.")
            return
        if cfg.get("spreading"):
            rail.thermal_note = "The saved solve has no temperature field for this rail."
            return
        h = _float(cfg.get("heat_transfer_w_per_m2k"))
        if not h:
            rail.thermal_note = "Not analysed: no heat-transfer coefficient."
            return
        peak_pd = 0.0
        for phys, net in self.rail_layers(rail.name):
            st = self.layer_stats(phys, net)
            if st is None:
                continue
            pds = np.concatenate([p[3] for p in st["parts"]])
            if pds.size:
                pk = (float(np.percentile(pds, _HEAT_PERCENTILE))
                      if pds.size >= 100 else float(pds.max()))
                peak_pd = max(peak_pd, pk)
        # Local lumped model, as in the solve: ΔT = p · 1e6 / h
        # (p in W/mm², h in W/m²K).
        rail.max_temp_rise_c = peak_pd * 1e6 / h
        rail.thermal_note = (
            f"Local estimate from copper loss at h = {h:g} W/m²K, without spreading. "
            "Uses the 99.9th percentile on layers with at least 100 triangles "
            "and the maximum on smaller layers.")

    # --- figures ---------------------------------------------------------------

    def draw_figures(self, rail: RailReport) -> None:
        from fypa.report import figures

        sections = set(self.settings.sections)
        if "power_path" in sections and rail.loads:
            loads = []
            for ld in rail.loads:
                via = ", ".join(s.designator for s in rail.series
                                if ld.net and ld.net in s.nets
                                and not s.nets.startswith(ld.net))
                loads.append({
                    "label": ld.label,
                    "value": ("-" if ld.v_load is None
                              else f"{rail.signed(ld.v_load):.3f} V"),
                    "status": ld.status, "via": via,
                })
            sub = (f"{rail.signed(rail.nominal_v):.4g} V setpoint"
                   if rail.nominal_v is not None else "")
            rail.figures["power_path"] = figures.power_path_png(
                rail.source_label.split(" (")[0], sub, rail.load_a, loads)
            rail.captions["power_path"] = (
                "Source and loads on this rail with the solved voltage at "
                "each load. Series parts on the way are shown inline.")

        if "heatmaps" not in sections or not rail.layers:
            return
        setpoint = rail.nominal_v or 0.0
        src_ret = self.src_ret.get(rail.name, 0.0)
        # Drop map on the layer holding the rail's lowest voltage.
        if rail.worst_point is not None:
            drop_layer, wx, wy = rail.worst_point
            parts = []
            for phys, net in self.rail_layers(rail.name):
                if phys != drop_layer:
                    continue
                st = self.layer_stats(phys, net)
                for xys, tri, pot, _pd, _j in (st or {}).get("parts", []):
                    # ``setpoint`` is a size; the drop is towards 0 V.
                    drop = setpoint - rail.polarity * (pot - src_ret)
                    parts.append((xys, tri, drop[tri].mean(axis=1)))
            pins = [(ld.worst_xy[0], ld.worst_xy[1], ld.label)
                    for ld in rail.loads
                    if ld.worst_xy and ld.worst_layer == drop_layer]
            lo = min((np.min(p[2]) for p in parts), default=0.0)
            hi = max((np.max(p[2]) for p in parts), default=0.0)
            rail.figures["drop_map"] = figures.mesh_map_png(
                parts, title=f"Voltage drop · {drop_layer}",
                unit_label="Drop from setpoint (mV)", cmap="YlOrRd",
                marker=(wx, wy, f"{rail.worst_word} point · "
                                f"{hi * 1e3:.3g} mV"),
                pins=pins, scale=1e3,
                vmin=min(lo, 0.0), vmax=hi)
            share = next((lr.share for lr in rail.layers
                          if lr.layer == drop_layer), None)
            rail.captions["drop_map"] = (
                f"Voltage drop on {drop_layer}, the layer with the rail's "
                + ("lowest voltage" if rail.polarity > 0
                   else "voltage nearest 0 V")
                + (f" ({share:.0%} of the rail's copper loss)"
                   if share is not None else "")
                + ". Squares mark load pins; the circle marks the "
                + f"{rail.worst_word} point.")
        # Current-density map on the layer with the highest peak.
        top = max(rail.layers, key=lambda lr: lr.peak_j_a_per_mm2)
        parts = []
        for phys, net in self.rail_layers(rail.name):
            if phys != top.layer:
                continue
            st = self.layer_stats(phys, net)
            for xys, tri, _pot, _pd, j in (st or {}).get("parts", []):
                parts.append((xys, tri, j))
        marker = None
        if top.peak_j_xy:
            marker = (top.peak_j_xy[0], top.peak_j_xy[1],
                      f"peak {top.peak_j_a_per_mm2:.3g} A/mm²")
        rail.figures["j_map"] = figures.mesh_map_png(
            parts, title=f"Current density · {top.layer}",
            unit_label="|J| (A/mm²)", cmap="inferno", vmin=0.0,
            vmax=top.peak_j_a_per_mm2, marker=marker)
        rail.captions["j_map"] = (
            f"Current density on {top.layer}. The scale is clipped at the "
            f"layer's peak ({PEAK_J_BASIS}) so pin singularities don't "
            "hide the rest of the copper.")


# --- design-level appendix ------------------------------------------------------

def _analyses_label(rails: list[RailReport], metadata: dict) -> str:
    parts = ["DC IR drop", "via current"]
    if any(r.decoupling and r.decoupling.analysed for r in rails):
        parts.append("decoupling impedance")
    if (metadata.get("thermal_config") or {}).get("enabled"):
        parts.append("electrothermal")
    return ", ".join(parts)


def _plating_summary(phys: dict) -> str:
    from fypa.altium.loader import plating_summary
    return plating_summary(phys)


def _stackup_rows(metadata: dict) -> list[dict]:
    out = []
    for r in metadata.get("stackup", []):
        out.append({
            "name": r.get("name", ""),
            "copper_oz": _float(r.get("copper_thickness_oz")),
            "copper_um": (_float(r.get("copper_thickness_mm")) or 0.0) * 1000,
            "sheet_mohm_sq": _float(r.get("sheet_resistance_milliohm_per_sq")),
            "dielectric_mm": _float(r.get("dielectric_thickness_mm")),
            "plane": (r.get("plane_net_name") or "") if r.get("is_plane")
            else "",
        })
    return out


def _setup_rows(metadata: dict, solution, settings: ReportSettings,
                solve_stale: bool) -> list[tuple[str, str]]:
    rows: list[tuple[str, str]] = []
    stack = metadata.get("stackup", [])
    if stack:
        rows.append(("Stackup", f"{len(stack)} copper layers"))
    phys = metadata.get("physics_constants") or {}
    if phys:
        t = _float(phys.get("temperature_c"))
        rho = _float(phys.get("copper_resistivity_ohm_m"))
        rows.append(("Copper", (f"{t:g} °C" if t is not None else "")
                     + (f" · ρ = {rho:.3g} Ω·m" if rho else "")
                     + (f" · plating {_plating_summary(phys)}"
                        if _float(phys.get("plating_thickness_mm")) else "")))
        overridden = [r for r in stack if r.get("resistivity_override")]
        if overridden:
            rows.append(("Layer resistivity", " · ".join(
                f"{r.get('name', '?')} ρ = "
                f"{(_float(r.get('copper_resistivity_microohm_cm')) or 0.0) * 1e-8:.3g} Ω·m"
                for r in overridden)))
    mesher =metadata.get("mesher_config") or {}
    n_tri = sum(int(np.asarray(t).shape[0])
                for ls in solution.layer_solutions for t in ls.triangles)
    rows.append(("Mesh", f"{n_tri:,} triangles"
                 + (f" · min angle {mesher.get('minimum_angle_deg', 0):g}°"
                    f" · max size {mesher.get('maximum_size_mm', 0):g} mm"
                    if mesher else "")))
    from fypa.solve_quality import cuda_note
    stats = metadata.get("solver_stats") or {}
    info = getattr(solution, "solver_info", None) or {}
    if stats or info:
        res = _float(stats.get("residual_norm", info.get("residual_norm")))
        gnd = _float(stats.get("ground_node_current_A",
                               info.get("ground_node_current")))
        rows.append(("Solver", (info.get("method") or "")
                     + (f" · residual {res:.2g}" if res is not None else "")
                     + (f" · ground-node current {gnd * 1e3:.3g} mA"
                        if gnd is not None else "")))
    if note := cuda_note(info):
        rows.append(("CUDA", note))
    thermal = metadata.get("thermal_config") or {}
    rows.append(("Electrothermal", "On" if thermal.get("enabled") else "Off"))
    rows.append(("Via current limit", f"{settings.via_limit_a:g} A per via"))
    rules = ["Load voltage ≥ PDN_MIN_V and ≤ PDN_MAX_V, regulator input "
             "within its limits, each at nominal and at the supply's range "
             "ends (FAIL)",
             f"margin ≥ {settings.margin_warn_pct:g} % of nominal (WARN)",
             "via |I| < limit (FAIL)", "|Z| ≤ target up to F_MAX (FAIL)",
             "capacitor flags or loop L over its warning level (WARN)"]
    if settings.drop_budget_pct is not None:
        rules.insert(2, f"drop ≤ {settings.drop_budget_pct:g} % of nominal "
                        "(FAIL)")
    if settings.j_limit_a_per_mm2 is not None:
        rules.append(f"peak |J| ≤ {settings.j_limit_a_per_mm2:g} A/mm² (WARN)")
    rows.append(("Pass rules", " · ".join(rules)))
    rows.append(("Definitions",
                 "Voltage at a load = lowest supply pin minus highest return "
                 "pin. Drop = setpoint minus that voltage, so it includes the "
                 "return path. Load current = sum of the rail's sinks plus "
                 "the estimated input current of any regulator it feeds. "
                 f"Peak |J| = {PEAK_J_BASIS}, not the highest triangle. "
                 "Worst case = the solved voltage moved by the supply's "
                 "range: down by nominal minus minimum; up to the setpoint "
                 "plus maximum minus nominal (the rail lightly loaded). An "
                 "SMPS drawing more input current at a low input is not "
                 "included."))
    rows.append(("Solve status", "Stale. Re-solve to check the current "
                 "project and settings." if solve_stale else "Current"))
    return rows


# Colours for the embedded topology diagram - a light variant of the viewer's
# palette, matching the report page.
_TOPOLOGY_THEME = {
    "bg": "#ffffff", "bg_alt": "#f6f7f9", "fg": "#1d1d1f",
    "fg_dim": "#5f6670", "err": "#b3261e", "border": "#b8b8b8",
    "accent": "#1a5fbf",
}


def _topology_svg(metadata: dict) -> str | None:
    try:
        from fypa.topology import build_topology_model, render_topology_svg
        model = build_topology_model(metadata, layout="rows")
        if not getattr(model, "nodes", None):
            return None
        return render_topology_svg(model, theme=_TOPOLOGY_THEME)
    except Exception:
        log.warning("Topology diagram unavailable for the report",
                    exc_info=True)
        return None

"""One rail's AC analysis, at any of the three levels, Qt-free.

The viewer gathers the inputs (:mod:`fypa.acpdn.inputs`) and calls
:func:`analyse`; the result carries everything the Impedance tab, the
report and the exports read. The cavity model is the expensive part and is
cached by the caller (:class:`CavityCache`) on its ports, so a case, a model
change or a target edit re-runs in milliseconds.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from fypa.acpdn import network, ports, targets
from fypa.acpdn.cavity import CavityError, CavityModel, Physics, PortSpec, \
    build_cavity
from fypa.acpdn.setup import Case, Probe, RailAc
from fypa.acpdn.vrm import VrmModel
from fypa.caploop.constants import MU0_H_PER_MM

log = logging.getLogger(__name__)


# --- inputs -------------------------------------------------------------------

@dataclass
class CapInput:
    designator: str
    capacitance_f: float | None
    esl_h: float | None
    esr_ohm: float | None
    cap_type: str | None = None
    package: str | None = None
    model_origin: str = "library"
    source_text: str = ""
    includes_mounting: bool = False
    cost: float | None = None
    group_key: str = ""
    # Lumped level: the best available full loop inductance (Tier 3 > 2 > 1).
    l_lumped_h: float | None = None
    # Distributed levels: mounting above the cavity only (pad escape + via
    # pair down to the cavity middle) - the plane solve supplies the rest.
    l_mount_h: float | None = None
    port_xys: tuple[tuple[float, float], ...] = ()
    port_radius_mm: float = 0.3
    cavity_key: tuple[int, int] | None = None
    virtual: bool = False
    virtual_id: str = ""
    pad_attached: bool = False    # no via of its own: attached at its pads
    attach_key: tuple | None = None   # plane pair its port is placed on
    df: float = 0.0               # dielectric loss (frequency-dependent ESR)
    table_f: tuple = ()           # imported vendor impedance, if in use
    table_z: tuple = ()
    tolerance_pct: float = 10.0
    count: int = 1

    @property
    def modelled(self) -> bool:
        if len(self.table_f) >= 2:
            return True
        return (self.capacitance_f is not None and self.capacitance_f > 0
                and self.esl_h is not None and self.esr_ohm is not None)


@dataclass
class SeriesInput:
    """A part in series in the rail (bead, sense resistor), with a port on
    each side for the plane levels."""
    designator: str
    model: object                       # network.SeriesModel
    port_a: PortInput | None
    port_b: PortInput | None
    note: str = ""


@dataclass
class PortInput:
    """A probe or the regulator: where it meets the plane pair, and the via
    inductance between its pins and the cavity."""
    label: str
    port_xys: tuple[tuple[float, float], ...]
    port_radius_mm: float = 0.3
    l_via_h: float = 0.0
    note: str = ""
    cavity_key: tuple | None = None    # plane pair it attaches to


@dataclass
class CavityInput:
    key: tuple[int, int]
    name: str
    shape: Any                         # shapely MultiPolygon
    physics: Physics
    notes: list[str] = field(default_factory=list)
    z_rail_mm: float = 0.0             # depth of each copper layer
    z_return_mm: float = 0.0

    @property
    def z_mid_mm(self) -> float:
        return 0.5 * (self.z_rail_mm + self.z_return_mm)

    def depth_from(self, z_mount_mm: float) -> float:
        return min(abs(self.z_rail_mm - z_mount_mm),
                   abs(self.z_return_mm - z_mount_mm))


@dataclass
class LinkInput:
    """A cluster of vias joining two plane pairs of the rail: a series
    inductance between a port on each."""
    key_a: tuple
    key_b: tuple
    xys: tuple
    radius_mm: float
    l_h: float
    r_ohm: float = 0.0
    n_vias: int = 1


@dataclass
class RailInputs:
    rail: str
    voltage_v: float | None
    caps: list[CapInput]
    probes: list[tuple[Probe, PortInput | None]]
    vrm_port: PortInput | None
    cavity: CavityInput | None
    c_plane_f: float = 0.0
    c_plane_note: str = ""
    notes: list[str] = field(default_factory=list)
    series: list[SeriesInput] = field(default_factory=list)
    cavities: list[CavityInput] = field(default_factory=list)
    links: list[LinkInput] = field(default_factory=list)


# --- results ------------------------------------------------------------------

@dataclass
class ProbeCurve:
    probe: Probe
    z: np.ndarray                      # complex, per frequency
    verdict: targets.Verdict
    peaks: list[network.Peak]
    mask: np.ndarray
    port: int | None = None            # cavity port index
    note: str = ""


@dataclass
class CapEffect:
    designator: str
    peak_change_ohm: float             # worst |Z| rise in band when removed
    z_at_cutoff_change_ohm: float | None = None


@dataclass
class RailResult:
    rail: str
    level: str
    freqs_hz: np.ndarray
    curves: list[ProbeCurve]
    case_name: str = "As designed"
    open_loop: dict[str, np.ndarray] = field(default_factory=dict)
    transfer: np.ndarray | None = None          # (F, P, P) among probes
    cap_traces: list[tuple[str, np.ndarray]] = field(default_factory=list)
    modes: list[tuple[float, float]] = field(default_factory=list)
    cavity: CavityModel | None = None
    branches: list[network.Branch] = field(default_factory=list)
    loop_l: dict[str, float] = field(default_factory=dict)   # henries
    notes: list[str] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    c_plane_f: float = 0.0
    vrm: VrmModel | None = None
    check_from_hz: float = 0.0
    n_caps: int = 0
    cost_total: float | None = None
    effect: list[CapEffect] = field(default_factory=list)
    # Capacitors whose ESR is outside the rail's window: name -> "low"/"high".
    esr_window: dict[str, str] = field(default_factory=dict)
    # Tolerance envelope at the first probe: (freqs, |Z| min, |Z| max).
    tolerance: tuple | None = None
    cavity_set: object = None          # CavitySet of the distributed levels
    # What the optimiser works on (fypa.acpdn.optimise): the reduced network
    # on a coarse grid and how each capacitor and probe maps onto it.
    opt_base: dict | None = None

    # The untouched PCB and a snapshot of the ICs for reference-plane
    # comparisons. A lumped rail stores its admittance, even if open.
    port_models: list[ports.Port] = field(default_factory=list)
    board_z: np.ndarray | None = None
    board_y: np.ndarray | None = None
    # Each bank is (frequency, excited probe), positive towards a 1 A load.
    _banks: dict[str, np.ndarray] = field(default_factory=dict)

    def matrix(self, reference_plane: str = "selected",
               board_only: bool = False) -> np.ndarray:
        """Complex Z[f, observation, excitation] in ohms, all probes in curve order."""
        w = 2 * np.pi * self.freqs_hz
        if board_only:
            if self.board_y is not None:
                n = len(self.port_models)
                with np.errstate(divide="ignore", invalid="ignore"):
                    z = np.where(self.board_y == 0, np.inf, 1 / self.board_y)
                base = np.broadcast_to(z[:, None, None], (w.size, n, n))
            else:
                base = self.board_z
            if base is None:
                raise ValueError("Board model unavailable")
            return ports.board_matrix(base, w, self.port_models, reference_plane)
        if reference_plane == "selected" and self.transfer is not None:
            return self.transfer
        if self.board_y is not None:
            return ports.lumped(self.board_y, w, self.port_models, reference_plane)[0]
        if self.board_z is None:
            raise ValueError("Board model unavailable")
        return ports.loaded_matrix(self.board_z, w, self.port_models, reference_plane)

    def bank_currents(self, excite: int = 0) -> dict[str, np.ndarray]:
        """Signed complex contributions for a 1 A withdrawal at the given tap."""
        if not 0 <= excite < len(self.curves):
            raise ValueError("Choose an existing excitation port")
        return {name: values[:, excite] for name, values in self._banks.items()}

    def curve(self, probe_id: str) -> ProbeCurve | None:
        for c in self.curves:
            if c.probe.id == probe_id:
                return c
        return None


# --- the cavity cache -----------------------------------------------------------

class CavityCache:
    """Built cavity models keyed on everything that changes the matrix: the
    cavity, its physics, the ports, the accuracy and the level. A case or a
    capacitor model never reaches the key."""

    def __init__(self, max_entries: int = 6) -> None:
        self._entries: dict[str, CavityModel] = {}
        self._order: list[str] = []
        self._max = max_entries

    @staticmethod
    def key(cav: CavityInput, ports: list[PortSpec], accuracy: str,
            level: str, f_max_hz: float) -> str:
        doc = {
            "cav": list(cav.key), "name": cav.name,
            "area": round(float(getattr(cav.shape, "area", 0.0)), 3),
            "bounds": [round(b, 3) for b in getattr(cav.shape, "bounds",
                                                    (0, 0, 0, 0))],
            "phys": [cav.physics.h_mm, cav.physics.er, cav.physics.tand,
                     cav.physics.t_rail_mm, cav.physics.t_return_mm],
            "ports": [[p.label, [[round(v, 4) for v in xy]
                                 for xy in p.xys], round(p.radius_mm, 4)]
                      for p in ports],
            "acc": accuracy, "level": level,
            "fmax": f_max_hz if level == "plane" else 0.0,
        }
        return hashlib.sha1(json.dumps(doc, sort_keys=True).encode()
                            ).hexdigest()

    def get(self, key: str) -> CavityModel | None:
        return self._entries.get(key)

    def put(self, key: str, model: CavityModel) -> None:
        self._entries[key] = model
        if key in self._order:
            self._order.remove(key)
        self._order.append(key)
        while len(self._order) > self._max:
            old = self._order.pop(0)
            self._entries.pop(old, None)

    def clear(self) -> None:
        self._entries.clear()
        self._order.clear()


# --- helpers --------------------------------------------------------------------

def cap_branch(c: CapInput, port: int, l_h: float,
               c_scale: float = 1.0, esr_scale: float = 1.0
               ) -> network.Branch:
    """The network branch of one capacitor (scales: tolerance sampling)."""
    return network.Branch(
        c.designator, port, "cap", (c.capacitance_f or 0.0) * c_scale,
        (c.esr_ohm or 0.0) * esr_scale, l_h, count=c.count, df=c.df,
        table_f=c.table_f, table_z=c.table_z)


def _cap_branch_l(cap: CapInput, distributed: bool) -> float | None:
    if len(cap.table_f) >= 2:
        # An imported model already holds the part's own ESL; only the
        # board's mounting is added (none if the model includes it).
        if distributed:
            if cap.includes_mounting:
                return 0.0
            return cap.l_mount_h
        if cap.l_lumped_h is None:
            return None
        if cap.includes_mounting and cap.l_mount_h is not None:
            return max(cap.l_lumped_h - cap.l_mount_h, 0.0)
        return cap.l_lumped_h
    esl = cap.esl_h or 0.0
    if distributed:
        if cap.l_mount_h is None:
            return None
        return esl if cap.includes_mounting else esl + cap.l_mount_h
    if cap.l_lumped_h is None:
        return None
    if cap.includes_mounting and cap.l_mount_h is not None:
        return esl + max(cap.l_lumped_h - cap.l_mount_h, 0.0)
    return esl + cap.l_lumped_h


def apply_case(caps: list[CapInput], case: Case | None,
               vrm: VrmModel) -> tuple[list[CapInput], VrmModel | None,
                                       list[tuple[str, str]]]:
    """The capacitors and regulator that take part under ``case``."""
    if case is None:
        # As designed: the layout's capacitors only.
        return [c for c in caps if not c.virtual], vrm, []
    out: list[CapInput] = []
    skipped: list[tuple[str, str]] = []
    disabled = set(case.disabled)
    wanted_virtual = set(case.virtual)
    for c in caps:
        if c.virtual and c.virtual_id not in wanted_virtual:
            continue
        if case.preset in ("bare", "no_decap"):
            continue
        if case.preset == "bulk_only" and (c.capacitance_f or 0) < 1e-6:
            continue
        if c.designator in disabled:
            skipped.append((c.designator, f"off in case {case.name!r}"))
            continue
        out.append(c)
    return out, (None if case.preset == "bare" else vrm), skipped


def check_from(vrm: VrmModel | None) -> float:
    """Below the loop bandwidth an *assumed* VRM model is a guess, so the
    mask is not judged there (plan.md §6.1)."""
    if vrm is None or vrm.kind == "open":
        return vrm.bandwidth_hz if vrm is not None else 0.0
    return vrm.bandwidth_hz if vrm.assumed else 0.0


# --- the analysis ------------------------------------------------------------------

def analyse(inputs: RailInputs, rail_ac: RailAc, case: Case | None = None,
            cache: CavityCache | None = None, progress=None, cancel=None,
            with_effect: bool = False) -> RailResult:
    freqs = rail_ac.sweep.freqs()
    omega = 2.0 * math.pi * freqs
    level = rail_ac.level
    notes = list(inputs.notes)
    skipped: list[tuple[str, str]] = []

    caps_all, vrm_case, case_skips = apply_case(inputs.caps, case,
                                                rail_ac.vrm)
    skipped.extend(case_skips)
    caps: list[CapInput] = []
    for c in caps_all:
        if not c.modelled:
            skipped.append((c.designator,
                            "no model (no capacitance, or no ESL/ESR for its "
                            "type) - set one on Capacitor Models"))
            continue
        caps.append(c)

    probes = [(p, port) for (p, port) in inputs.probes if p.enabled]
    vrm_eff = vrm_case
    cf = check_from(rail_ac.vrm if vrm_case is not None else None)

    if level != "lumped" and inputs.cavity is None:
        notes.append("No plane pair found for this rail, so it was analysed "
                     "with the lumped model.")
        level = "lumped"

    result = RailResult(
        rail=inputs.rail, level=level, freqs_hz=freqs, curves=[],
        case_name=case.name if case is not None else "As designed",
        notes=notes, skipped=skipped, c_plane_f=inputs.c_plane_f,
        vrm=rail_ac.vrm, check_from_hz=cf)

    costs = [c.cost * max(c.count, 1) for c in caps if c.cost is not None]
    result.cost_total = float(sum(costs)) if costs else None
    result.n_caps = sum(max(c.count, 1) for c in caps)

    if level == "lumped":
        _analyse_lumped(inputs, rail_ac, caps, probes, vrm_eff, result,
                        omega, with_effect)
    else:
        try:
            _analyse_distributed(inputs, rail_ac, caps, probes, vrm_eff,
                                 result, omega, level, cache, progress,
                                 cancel, with_effect)
        except CavityError as e:
            if str(e) == "cancelled":
                raise
            result.notes.append(f"Plane model failed ({e}); fell back to "
                                "the lumped model.")
            result.level = "lumped"
            _analyse_lumped(inputs, rail_ac, caps, probes, vrm_eff, result,
                            omega, with_effect)
    lo, hi = rail_ac.esr_min_ohm, rail_ac.esr_max_ohm
    if lo is not None or hi is not None:
        for c in caps:
            if c.esr_ohm is None or len(c.table_f) >= 2:
                continue
            if lo is not None and c.esr_ohm < lo:
                result.esr_window[c.designator] = "low"
            elif hi is not None and c.esr_ohm > hi:
                result.esr_window[c.designator] = "high"
        if result.esr_window:
            low = sorted(k for k, v in result.esr_window.items()
                         if v == "low")
            high = sorted(k for k, v in result.esr_window.items()
                          if v == "high")
            parts = []
            if low and lo is not None:
                parts.append(f"below {lo * 1e3:.3g} mΩ: {', '.join(low)}")
            if high and hi is not None:
                parts.append(f"above {hi * 1e3:.3g} mΩ: {', '.join(high)}")
            result.notes.append("ESR outside the rail's window - "
                                + "; ".join(parts) + ".")
    for c in caps:
        if c.esr_ohm is not None and c.esr_ohm > 0:
            worst = min((cv.probe.target.z_ohm for cv in result.curves
                         if cv.probe.target.kind == "flat"
                         and math.isfinite(cv.probe.target.z_ohm)),
                        default=math.inf)
            if math.isfinite(worst) and c.esr_ohm < worst / 20.0 \
                    and (c.capacitance_f or 0) >= 10e-6:
                result.notes.append(
                    f"{c.designator}: ESR {c.esr_ohm * 1e3:.2g} mΩ is far "
                    f"below the target - a low-ESR bulk part can leave a "
                    f"high-Q anti-resonance.")
    return result


def _finish_curve(result: RailResult, probe: Probe, z: np.ndarray,
                  port: int | None = None, note: str = "") -> None:
    freqs = result.freqs_hz
    mask = probe.target.at(freqs)
    verdict = targets.judge(freqs, np.abs(z), probe.target,
                            result.check_from_hz)
    peaks = network.find_peaks(freqs, z, mask)
    result.curves.append(ProbeCurve(probe, z, verdict, peaks, mask, port,
                                    note))


def _port_models(result, shown):
    seen = set()
    for probe, port in shown:
        model = ports.Port(port.l_via_h if port else 0., probe.package_r_ohm,
                           probe.package_l_h, probe.package_c_f, probe.reference_plane)
        result.port_models.append(model)
        if probe.label and model.package_c_f:
            key = (probe.label, probe.terminal)
            if key in seen:
                result.notes.append(
                    f"{probe.label}: multiple probes add separate die capacitors. "
                    "Use one shunt per physical load and the plane comparison "
                    "to inspect it at different locations.")
            seen.add(key)


def _bank_names(caps, branches):
    """Use the same banks as Capacitor Models. Ungrouped parts keep their names."""
    keys = {c.designator: c.group_key for c in caps}
    members = {}
    for b in branches:
        key = keys.get(b.name) or b.name
        members.setdefault(key, []).append(b.name)
    names = {}
    for key, group in members.items():
        ids = ", ".join(group[:3])
        if len(group) > 3:
            ids += f" +{len(group)-3}"
        label = ids if key == ids else f"{ids} ({key.replace('|', ' / ')})"
        for name in group:
            names[name] = label
    return names


def _die_banks(result, shunts):
    for k, current in shunts.items():
        p = result.curves[k].probe
        result._banks[f"Die {k+1} - {p.name or p.label}"] = current


def _analyse_lumped(inputs: RailInputs, rail_ac: RailAc,
                    caps: list[CapInput], probes, vrm: VrmModel | None,
                    result: RailResult, omega: np.ndarray,
                    with_effect: bool) -> None:
    y = np.zeros(omega.size, dtype=np.complex128)
    branches = []
    for c in caps:
        l_h = _cap_branch_l(c, distributed=False)
        if l_h is None:
            result.skipped.append((c.designator, "no mounted loop inductance"))
            continue
        b = cap_branch(c, 0, l_h)
        zb = b.impedance(omega)
        if zb is None:
            continue
        y += 1.0 / zb
        branches.append(b)
        result.cap_traces.append((c.designator, zb))
    y_novrm = y.copy()
    y_fixed = np.zeros(omega.size, dtype=np.complex128)
    if vrm is not None:
        zv = vrm.impedance(omega)
        if zv is not None:
            y += 1.0 / zv
            y_fixed += 1.0 / zv
    if rail_ac.include_plane_c and inputs.c_plane_f > 0:
        y += 1j * omega * inputs.c_plane_f
        y_novrm += 1j * omega * inputs.c_plane_f
        y_fixed += 1j * omega * inputs.c_plane_f
    result.branches = branches
    if not probes:
        probes = [(Probe(name=inputs.rail, label=""), None)]
    _port_models(result, probes)
    result.board_y = y
    shunts = {}
    result.transfer, plane_v = ports.lumped(y, omega, result.port_models, shunts=shunts)
    no_vrm = ports.lumped(y_novrm, omega, result.port_models, diagonal_only=True)[0]
    for k, (probe, port) in enumerate(probes):
        _finish_curve(result, probe, result.transfer[:, k, k])
        result.open_loop[probe.id] = no_vrm[:, k]
    names = _bank_names(caps, branches)
    bank_y = {}
    for name, zb in result.cap_traces:
        key = names[name]
        bank_y[key] = bank_y.get(key, 0) + 1.0 / zb
    if vrm is not None and not vrm.is_open:
        bank_y["VRM"] = y - y_novrm
    if rail_ac.include_plane_c and inputs.c_plane_f > 0:
        bank_y["Plane capacitance"] = 1j * omega * inputs.c_plane_f
    result._banks = {k: val[:, None] * plane_v for k, val in bank_y.items()}
    _die_banks(result, shunts)
    with np.errstate(divide="ignore", invalid="ignore"):
        z_fixed = np.where(y_fixed == 0, 1e12 + 0j, 1.0 / y_fixed)
    _store_opt_base(result, omega, z_fixed[:, None, None],
                    {b.name: 0 for b in branches},
                    {c.designator: c for c in caps},
                    [0] * len(result.curves), [port for _, port in probes],
                    [cv.probe for cv in result.curves], distributed=False)
    if inputs.series:
        result.notes.append(
            f"{len(inputs.series)} series part(s) in the rail "
            "(beads, sense resistors) are modelled only by the quasi-static "
            "and plane levels; the lumped level treats the rail as one net.")
    if with_effect and result.curves:
        _lumped_tolerance(result, caps, y_fixed, omega)
        cv = result.curves[0]
        band = _band(result, cv.probe)
        for b in branches:
            zb = b.impedance(omega)
            if zb is None:
                continue
            z2, _ = ports.lumped(y - 1.0 / zb, omega, result.port_models,
                                  first_only=True)
            result.effect.append(_effect(b.name, np.abs(cv.z), np.abs(z2),
                                         band, result.freqs_hz,
                                         cv.probe.target.f_cutoff_hz))
        result.effect.sort(key=lambda e: -e.peak_change_ohm)


# The optimiser's grid: the sweep's own points where a mask is judged, thinned
# to at most this many per decade (a 3.9 % step - the peak interpolation in
# fypa.acpdn.optimise covers what falls between), and a sparse grid elsewhere.
_OPT_PPD_IN_BAND = 60
_OPT_PPD_OUT_OF_BAND = 10


def _opt_grid(f: np.ndarray, probes: list, check_from_hz: float
              ) -> np.ndarray:
    """Indices of the sweep points the optimiser judges on."""
    judged = np.zeros(f.size, dtype=bool)
    for probe in probes:
        judged |= np.isfinite(probe.target.at(f))
    judged &= f >= check_from_hz
    lf = np.log10(f)
    keep: list[int] = []
    for mask, ppd in ((judged, _OPT_PPD_IN_BAND),
                      (~judged, _OPT_PPD_OUT_OF_BAND)):
        idx = np.flatnonzero(mask)
        last = -math.inf
        for i in idx:
            if lf[i] - last >= 1.0 / ppd - 1e-12:
                keep.append(int(i))
                last = lf[i]
        if idx.size:
            keep.append(int(idx[-1]))      # the band's end, always
    return np.unique(np.asarray(keep, dtype=np.int64))


def _store_opt_base(result: RailResult, omega: np.ndarray, zr: np.ndarray,
                    cap_ports: dict[str, int], caps_by_name: dict,
                    probe_ports: list[int], ports: list, probes: list,
                    distributed: bool) -> None:
    f = result.freqs_hz
    sel = _opt_grid(f, probes, result.check_from_hz)
    limits = []
    for probe in probes:
        lim = probe.target.at(f[sel]).astype(float)
        lim[f[sel] < result.check_from_hz] = np.inf
        limits.append(lim)
    result.opt_base = {
        "freqs": f[sel], "zr": zr[sel], "cap_ports": cap_ports,
        "caps": caps_by_name, "probe_ports": list(probe_ports),
        "probes": list(probes),
        "l_via": [getattr(p, "l_via_h", 0.0) if p is not None else 0.0
                  for p in ports],
        "limits": np.asarray(limits) if limits else np.empty((0, sel.size)),
        "distributed": distributed,
    }


_TOL_ESR = 0.2      # ± spread applied to ESR in the tolerance envelope


def _samples(caps: list[CapInput], n: int, seed: int = 7):
    """Per-sample (C scale, ESR scale) for each capacitor: uniform within
    its capacitance tolerance and ±20 % on ESR."""
    rng = np.random.default_rng(seed)
    tol = np.asarray([max(c.tolerance_pct, 0.0) / 100.0 for c in caps])
    cs = 1.0 + rng.uniform(-1, 1, size=(n, len(caps))) * tol[None, :]
    es = 1.0 + rng.uniform(-1, 1, size=(n, len(caps))) * _TOL_ESR
    return cs, es


def _lumped_tolerance(result: RailResult, caps: list[CapInput],
                      y_rest: np.ndarray, omega: np.ndarray,
                      n: int = 40) -> None:
    usable = [c for c in caps if _cap_branch_l(c, False) is not None]
    if not usable:
        return
    cs, es = _samples(usable, n)
    mags = []
    for k in range(n):
        y = y_rest.copy()
        for j, c in enumerate(usable):
            z = cap_branch(c, 0, _cap_branch_l(c, False) or 0.0,
                           cs[k, j], es[k, j]).impedance(omega)
            if z is not None:
                y += 1.0 / z
        zs, _ = ports.lumped(y, omega, result.port_models, first_only=True)
        mags.append(np.abs(zs))
    m = np.asarray(mags)
    result.tolerance = (result.freqs_hz, m.min(axis=0), m.max(axis=0))


def _band(result: RailResult, probe: Probe) -> np.ndarray:
    f = result.freqs_hz
    return (f >= max(result.check_from_hz, f[0])) & \
        (f <= probe.target.f_cutoff_hz)


def _effect(name: str, z_with: np.ndarray, z_without: np.ndarray,
            band: np.ndarray, freqs: np.ndarray, cutoff: float) -> CapEffect:
    if not band.any():
        band = np.ones_like(z_with, dtype=bool)
    rise = float(np.max(z_without[band]) - np.max(z_with[band]))
    zc = None
    if freqs[0] <= cutoff <= freqs[-1]:
        lf = np.log10(freqs)
        zc = float(np.interp(math.log10(cutoff), lf, z_without)
                   - np.interp(math.log10(cutoff), lf, z_with))
    return CapEffect(name, rise, zc)


def port_specs(inputs: RailInputs, caps: list[CapInput]
               ) -> tuple[list[tuple[str, tuple, float, str, object]],
                          dict[str, str]]:
    """Every port the rail needs, as ``(label, xys, radius, kind,
    cavity key)``: each probe, the regulator, each capacitor with vias, each
    side of each series part and each side of each via link between plane
    pairs. Radii are capped (per plane pair) so no two patches touch."""
    from fypa.caploop.tier2_fem import _disjoint_radii

    reasons: dict[str, str] = {}
    entries: list[tuple[str, tuple, float, str, object]] = []
    default_key = inputs.cavity.key if inputs.cavity is not None else None
    for probe, port in inputs.probes:
        if port is None or not port.port_xys:
            reasons[probe.id] = "no pins or vias to place the probe"
            continue
        entries.append((f"probe:{probe.id}", port.port_xys,
                        port.port_radius_mm, "probe",
                        port.cavity_key or default_key))
    if inputs.vrm_port is not None and inputs.vrm_port.port_xys:
        entries.append(("vrm", inputs.vrm_port.port_xys,
                        inputs.vrm_port.port_radius_mm, "vrm",
                        inputs.vrm_port.cavity_key or default_key))
    for c in caps:
        if not c.port_xys:
            reasons[c.designator] = "no escape vias to the plane pair"
            continue
        entries.append((f"cap:{c.designator}", c.port_xys, c.port_radius_mm,
                        "virtual" if c.virtual else "cap",
                        c.attach_key or default_key))
    for s in inputs.series:
        for side, port in (("a", s.port_a), ("b", s.port_b)):
            if port is not None and port.port_xys:
                entries.append((f"series:{s.designator}:{side}",
                                port.port_xys, port.port_radius_mm, "series",
                                port.cavity_key or default_key))
    for k, link in enumerate(inputs.links):
        entries.append((f"link:{k}:a", link.xys, link.radius_mm, "link",
                        link.key_a))
        entries.append((f"link:{k}:b", link.xys, link.radius_mm, "link",
                        link.key_b))
    out = []
    for key in {e[4] for e in entries}:
        group = [e for e in entries if e[4] == key]
        radii = _disjoint_radii([list(e[1]) for e in group],
                                [e[2] for e in group])
        out.extend((e[0], tuple(e[1]), r, e[3], e[4])
                   for e, r in zip(group, radii))
    return out, reasons


@dataclass
class CavitySet:
    """One or more plane-pair models of a rail, side by side: a global port
    numbering over all of them. The rail's port matrix is block-diagonal;
    the via links between plane pairs are series branches on top."""
    models: list[CavityModel]
    keys: list[tuple]
    names: list[str]
    offsets: list[int]
    alias: dict[str, int]
    port_island: np.ndarray            # global island id per port
    port_cavity: np.ndarray            # model index per port

    @property
    def n_ports(self) -> int:
        return int(self.port_cavity.size)

    def z_matrix(self, freqs_hz: np.ndarray, level: str) -> np.ndarray:
        f = np.asarray(freqs_hz, dtype=np.float64)
        out = np.zeros((f.size, self.n_ports, self.n_ports),
                       dtype=np.complex128)
        for m, o in zip(self.models, self.offsets):
            n = m.n_ports
            out[:, o:o + n, o:o + n] = m.z_matrix(f, level)
        return out

    def model_of_port(self, port: int) -> tuple[CavityModel, int]:
        k = int(self.port_cavity[port])
        return self.models[k], port - self.offsets[k]


def _build_set(inputs: RailInputs, rail_ac: RailAc, specs, level: str,
               cache: CavityCache | None, progress, cancel) -> CavitySet:
    """Model every plane pair with the ports placed on it. A port that
    finds no copper on its plane pair (an anti-pad clearance, a sliver too
    small to mesh) is moved to the next-nearest pair and the affected pairs
    are rebuilt, until it lands or none is left."""
    cavities = [c for c in (inputs.cavities
                            or ([inputs.cavity] if inputs.cavity else []))
                if c is not None]
    by_key = {c.key: c for c in cavities}
    assign = {lab: key for (lab, _xy, _r, _k, key) in specs}
    tried: dict[str, set] = {lab: {key} for lab, key in assign.items()}
    spec_of = {lab: (xy, r, kind) for (lab, xy, r, kind, _key) in specs}
    built: dict = {}
    dropped: dict = {}
    for _round in range(max(len(cavities), 1)):
        missing: list[str] = []
        for cav in cavities:
            labels = [lab for lab, key in assign.items() if key == cav.key]
            if not labels:
                built.pop(cav.key, None)
                continue
            cav_specs = [PortSpec(lab, tuple(spec_of[lab][0]), spec_of[lab][1],
                                  spec_of[lab][2]) for lab in labels]
            key = CavityCache.key(cav, cav_specs, rail_ac.sweep.accuracy,
                                  level, rail_ac.sweep.f_max_hz)
            model = cache.get(key) if cache is not None else None
            if model is None:
                if progress is not None and len(cavities) > 1:
                    progress(f"Plane pair: {cav.name}")
                try:
                    model = build_cavity(cav.shape, cav.physics, cav_specs,
                                         f_max_hz=rail_ac.sweep.f_max_hz,
                                         accuracy=rail_ac.sweep.accuracy,
                                         level=level, progress=progress,
                                         cancel=cancel)
                except CavityError as e:
                    if str(e) == "cancelled":
                        raise
                    if len(cavities) == 1:
                        raise
                    dropped[cav.key] = str(e)
                    missing.extend(labels)
                    built.pop(cav.key, None)
                    continue
                if cache is not None:
                    cache.put(key, model)
            built[cav.key] = model
            missing.extend(lab for lab in labels if lab not in model.alias)
        moved = False
        for lab in missing:
            here = by_key[assign[lab]]
            options = sorted(
                (c for c in cavities if c.key not in tried[lab]
                 and c.key not in dropped),
                key=lambda c: abs(c.z_mid_mm - here.z_mid_mm))
            if options:
                assign[lab] = options[0].key
                tried[lab].add(options[0].key)
                moved = True
        if not moved:
            break
    for key, why in dropped.items():
        inputs.notes.append(f"Plane pair {by_key[key].name} left out: {why}.")
    models, keys, names, offsets = [], [], [], []
    alias: dict[str, int] = {}
    islands, port_cav = [], []
    offset = 0
    island_base = 0
    for cav in cavities:
        model = built.get(cav.key)
        if model is None:
            continue
        idx = len(models)
        models.append(model)
        keys.append(cav.key)
        names.append(cav.name)
        offsets.append(offset)
        for lab, p in model.alias.items():
            if assign.get(lab) == cav.key:
                alias[lab] = offset + p
        islands.extend((model.port_island + island_base).tolist())
        port_cav.extend([idx] * model.n_ports)
        island_base += int(model.island_area.size)
        offset += model.n_ports
    if not models:
        raise CavityError("no plane pair could be modelled")
    return CavitySet(models, keys, names, offsets, alias,
                     np.asarray(islands, dtype=np.int64),
                     np.asarray(port_cav, dtype=np.int64))


def _connected(n_islands: int, edges: list[tuple[int, int]]):
    parent = list(range(n_islands))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a, b in edges:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    return find


def _analyse_distributed(inputs: RailInputs, rail_ac: RailAc,
                         caps: list[CapInput], probes, vrm: VrmModel | None,
                         result: RailResult, omega: np.ndarray, level: str,
                         cache: CavityCache | None, progress, cancel,
                         with_effect: bool) -> None:
    from fypa.acpdn.network import SeriesModel

    # Every capacitor on the rail is a port even when the case leaves it
    # off, so switching cases never rebuilds the cavity.
    all_caps = [c for c in inputs.caps if c.modelled or c.port_xys]
    specs, reasons = port_specs(inputs, all_caps)
    if not any(s[3] == "probe" for s in specs):
        raise CavityError("no probe lands on the plane pair")
    cset = _build_set(inputs, rail_ac, specs, level, cache, progress, cancel)
    alias = cset.alias
    multi = len(cset.models) > 1
    for cav in (inputs.cavities or [inputs.cavity]):
        if cav is not None and cav.key in cset.keys:
            result.notes.extend(cav.notes)
    for m, name in zip(cset.models, cset.names):
        result.notes.extend(
            (f"{name}: " if multi else "")
            + n.replace("cap:", "").replace("probe:", "probe ")
            for n in m.notes if not n.startswith("link:"))
    modes: list[tuple[float, float]] = []
    if level == "plane":
        for m in cset.models:
            modes.extend(m.modes())
    result.modes = sorted(modes)
    result.c_plane_f = sum(m.plane_capacitance_f() for m in cset.models)
    result.cavity_set = cset

    if progress is not None:
        progress("Sweeping")
    z = cset.z_matrix(result.freqs_hz, level)

    branches: list[network.Branch] = []
    at_pads = [c.designator for c in caps if c.pad_attached]
    if at_pads:
        result.notes.append(
            f"{len(at_pads)} capacitor(s) have no via of their own to the "
            f"plane pair ({', '.join(at_pads[:6])}"
            f"{'…' if len(at_pads) > 6 else ''}); they are attached at their "
            "pads with the fallback mounting inductance.")
    elsewhere = 0
    for c in caps:
        label = f"cap:{c.designator}"
        if label not in alias:
            result.skipped.append((c.designator,
                                   reasons.get(c.designator,
                                               "not on a modelled plane "
                                               "pair")))
            continue
        l_h = _cap_branch_l(c, distributed=True)
        if l_h is None:
            result.skipped.append((c.designator, "no mounting inductance"))
            continue
        if c.cavity_key is not None and c.attach_key is not None \
                and c.cavity_key != c.attach_key:
            elsewhere += 1
        branches.append(cap_branch(c, alias[label], l_h))
    if elsewhere:
        result.notes.append(
            f"{elsewhere} capacitor(s) reference a plane pair that is not "
            "modelled for this rail; they are attached to the nearest one "
            "with their own mounting inductance.")
    vrm_branch = None
    if vrm is not None and inputs.vrm_port is not None \
            and "vrm" in alias and not vrm.is_open:
        vrm_branch = network.Branch("VRM", alias["vrm"], "vrm",
                                    l_h=inputs.vrm_port.l_via_h, vrm=vrm)
    elif vrm is not None and not vrm.is_open and inputs.vrm_port is None:
        result.notes.append("No regulator or source drives this rail, so the "
                            "VRM model has nowhere to attach.")
    series_branches: list[network.Branch] = []
    for s in inputs.series:
        la, lb = f"series:{s.designator}:a", f"series:{s.designator}:b"
        if la in alias and lb in alias and alias[la] != alias[lb]:
            series_branches.append(network.Branch(
                s.designator, alias[la], "series", port2=alias[lb],
                series=s.model))
        else:
            result.notes.append(
                f"{s.designator}: series part not placed - its two sides are "
                "not both on a modelled plane pair.")
    if series_branches:
        result.notes.append(
            "Series parts modelled: " + "; ".join(
                f"{b.name} ({b.series.describe()})" for b in series_branches))
    link_branches: list[network.Branch] = []
    for k, link in enumerate(inputs.links):
        la, lb = f"link:{k}:a", f"link:{k}:b"
        if la in alias and lb in alias:
            link_branches.append(network.Branch(
                f"via link {k + 1}", alias[la], "series", port2=alias[lb],
                series=SeriesModel(designator=f"link{k}", kind="rl",
                                   r_ohm=link.r_ohm, l_h=link.l_h)))
    if multi:
        result.notes.append(
            f"The rail spans {len(cset.models)} plane pairs ("
            + ", ".join(cset.names) + f"), joined by {len(link_branches)} "
            "via cluster(s) modelled as series via inductance.")
    all_branches = branches + ([vrm_branch] if vrm_branch else []) \
        + series_branches + link_branches
    result.branches = all_branches

    probe_ports: list[int] = []
    shown: list[tuple[Probe, PortInput]] = []
    for probe, port in probes:
        label = f"probe:{probe.id}"
        if port is None or label not in alias:
            result.notes.append(
                f"Probe {probe.name}: "
                + reasons.get(probe.id, "not on a modelled plane pair") + ".")
            continue
        probe_ports.append(alias[label])
        shown.append((probe, port))
    if not probe_ports:
        raise CavityError("no probe lands on the plane pair")
    # A probe that no copper path in the model joins to the regulator (no
    # shared island, no series part or via link between them) says so.
    island_note: dict[int, str] = {}
    if vrm_branch is not None:
        n_isl = int(cset.port_island.max()) + 1
        find = _connected(n_isl, [
            (int(cset.port_island[b.port]), int(cset.port_island[b.port2]))
            for b in series_branches + link_branches])
        vrm_root = find(int(cset.port_island[vrm_branch.port]))
        vrm_label = inputs.vrm_port.label if inputs.vrm_port else "VRM"
        for k, (probe, _port) in enumerate(shown):
            if find(int(cset.port_island[probe_ports[k]])) != vrm_root:
                island_note[k] = (
                    f"not connected to the regulator {vrm_label} through the "
                    "modelled plane pairs, series parts or via links - the "
                    "copper joining them is not in this model, so the "
                    "regulator is missing from this curve (low frequencies "
                    "read too high). Use the lumped level for this rail.")
                result.notes.append(f"Probe {probe.name}: "
                                    + island_note[k])
    # Attach the fixed parts (via links, series parts) once and keep only
    # the ports that carry a capacitor, the regulator or a probe: every
    # later step - the curves, the open-loop overlay, effectiveness,
    # tolerance - then works on that small matrix.
    # The regulator goes in with them: at low frequency the bare planes'
    # port matrix is dominated by a huge common capacitive term, and the
    # regulator's low impedance is what removes it - attaching it first
    # keeps the small matrix well conditioned for the capacitors.
    import dataclasses as _dc
    keep = sorted(set(probe_ports) | {b.port for b in branches}
                  | ({vrm_branch.port} if vrm_branch is not None else set()))
    remap = {p: i for i, p in enumerate(keep)}
    fixed = series_branches + link_branches + ([vrm_branch] if vrm_branch else [])
    if progress is not None and (series_branches or link_branches):
        progress("Joining the plane pairs")
    zr = network.reduce_fixed(z, fixed, keep, omega)
    branches_r = [_dc.replace(b, port=remap[b.port]) for b in branches]
    probes_r = [remap[p] for p in probe_ports]
    _port_models(result, shown)
    # The regulator is already attached in zr. Observe its voltage in the
    # same solve as the capacitor voltages, without stamping it twice.
    names = _bank_names(caps, branches)
    measure = branches_r.copy()
    if vrm_branch is not None:
        measure.append(_dc.replace(vrm_branch, port=remap[vrm_branch.port]))
    bank_y = {}
    for b in measure:
        zb = b.impedance(omega)
        if zb is not None:
            label = names.get(b.name, b.name)
            key = (label, b.port)
            bank_y[key] = bank_y.get(key, 0) + 1.0 / zb
            if label not in result._banks:
                result._banks[label] = np.zeros((omega.size, len(shown)), complex)

    def observe(sel, volts):
        for (label, node), admittance in bank_y.items():
            result._banks[label][sel] += volts[:, node, :] * admittance[sel, None]

    zp = network.reduce_to_probes(zr, branches_r, probes_r, omega, observe=observe)
    _store_opt_base(result, omega, zr,
                    {b.name: b.port for b in branches_r},
                    {c.designator: c for c in caps}, probes_r,
                    [s_[1] for s_ in shown], [s_[0] for s_ in shown],
                    distributed=True)
    # Without the regulator (the overlay): one full solve.
    zp_open = network.reduce_to_probes(
        z, [b for b in all_branches if b.kind != "vrm"], probe_ports, omega)
    result.board_z = zp
    result.transfer, shunts = ports.load_ports(zp, omega, result.port_models)
    no_vrm = ports.loaded_matrix(zp_open, omega, result.port_models)
    for k, (probe, port) in enumerate(shown):
        note = "; ".join(x for x in (port.note, island_note.get(k, "")) if x)
        _finish_curve(result, probe, result.transfer[:, k, k], probe_ports[k], note)
        result.open_loop[probe.id] = no_vrm[:, k, k].copy()
    if shunts is not None:
        active = [i for i, m in enumerate(result.port_models) if m.package_c_f]
        for values in result._banks.values():
            values -= np.einsum("fi,fij->fj", values[:, active], shunts)
        _die_banks(result, {k: shunts[:, j, :] for j, k in enumerate(active)})
    # Series and inter-plane link currents cancel in the whole-rail sum.
    # The balance is the net current in the distributed plane model.
    result._banks["Planes (balance)"] = 1.0 - sum(
        result._banks.values(), np.zeros((omega.size, len(shown)), complex))

    # The plane the first probe sits on carries the map and the loop
    # inductances.
    m0, i0_local = cset.model_of_port(probe_ports[0])
    result.cavity = m0
    lsheet = MU0_H_PER_MM * m0.physics.h_mm
    l_ic = shown[0][1].l_via_h
    p0_cav = int(cset.port_cavity[probe_ports[0]])
    for b in branches:
        if int(cset.port_cavity[b.port]) != p0_cav:
            continue
        c = b.port - cset.offsets[p0_cav]
        loop = lsheet * (m0.g0[c, c] + m0.g0[i0_local, i0_local]
                         - 2.0 * m0.g0[c, i0_local])
        result.loop_l[b.name] = float(loop + b.l_h + l_ic)

    if with_effect and branches_r:
        # Only the first probe is read. Keep other taps only when they
        # actually load the board, avoiding a large RHS in tolerance solves.
        take = [i for i, p in enumerate(result.port_models) if not i or p.package_c_f]
        nodes = [probes_r[i] for i in take]
        taps = [result.port_models[i] for i in take]
        _distributed_effect(result, zr, branches_r, nodes, taps, omega)
        _distributed_tolerance(result, zr, caps, branches_r, nodes, taps, omega)


def _distributed_effect(result, z, cap_branches, probe_ports, taps, omega):
    """Exact rank-one removal at each bank's port. Include all IC shunts
    before applying the update, retaining the first tap as an extra port."""
    probe = result.curves[0].probe
    f = result.freqs_hz
    sel = np.unique(np.linspace(0, f.size - 1, min(f.size, 160)).astype(int))
    fs, ws = f[sel], omega[sel]
    n = z.shape[1]
    cols = list(range(n)) + probe_ports
    models = [ports.Port()] * n + taps
    zl = network.reduce_fixed(z[sel], cap_branches, cols, ws)
    zl = ports.loaded_matrix(zl, ws, models)
    probe_port = n
    base = np.abs(zl[:, n, n])
    band = (fs >= max(result.check_from_hz, fs[0])) & \
        (fs <= probe.target.f_cutoff_hz)
    for b in cap_branches:
        zb = b.impedance(ws)
        if zb is None:
            continue
        dy = -1.0 / zb                 # this branch's admittance removed
        zpc = zl[:, probe_port, b.port]
        zcp = zl[:, b.port, probe_port]
        zcc = zl[:, b.port, b.port]
        zpp = zl[:, probe_port, probe_port] - dy * zpc * zcp / (1 + dy * zcc)
        without = np.abs(zpp)
        result.effect.append(_effect(b.name, base, without, band, fs,
                                     probe.target.f_cutoff_hz))
    result.effect.sort(key=lambda e: -e.peak_change_ohm)


def _distributed_tolerance(result: RailResult, z, caps, cap_branches,
                           probe_ports, taps, omega, n: int = 40) -> None:
    """|Z| envelope at the first probe with every capacitor drawn within
    its tolerance - the cached port matrix re-reduced per sample on a
    coarse frequency grid."""
    by_name = {c.designator: c for c in caps}
    used = [(b, by_name[b.name]) for b in cap_branches if b.name in by_name]
    if not used:
        return
    f = result.freqs_hz
    sel = np.unique(np.linspace(0, f.size - 1, min(f.size, 120)).astype(int))
    zs, ws = z[sel], omega[sel]
    cs, es = _samples([c for _b, c in used], n)
    mags = []
    for k in range(n):
        br = [cap_branch(c, b.port, b.l_h, cs[k, j], es[k, j])
              for j, (b, c) in enumerate(used)]
        zp = network.reduce_to_probes(zs, br, probe_ports, ws)
        loaded = ports.loaded_matrix(zp, ws, taps)
        mags.append(np.abs(loaded[:, 0, 0]))
    m = np.asarray(mags)
    result.tolerance = (f[sel], m.min(axis=0), m.max(axis=0))


def map_field(result: RailResult, probe_id: str, freq_hz: float
              ) -> np.ndarray | None:
    """|V| at every mesh node of the probe's plane pair for 1 A injected at
    the probe, all branches attached: the spatial impedance (transfer from
    that probe) at one frequency. ``None`` without a plane model."""
    cset = getattr(result, "cavity_set", None)
    cv = result.curve(probe_id)
    if cset is None or cv is None or cv.port is None:
        return None
    z1 = cset.z_matrix(np.asarray([freq_hz]), result.level)[0]
    w = np.array([2.0 * math.pi * freq_hz])
    if any(p.package_c_f for p in result.port_models):
        # Map from injections at the plane ports to net bare-cavity currents.
        pp = np.asarray([c.port for c in result.curves], dtype=np.intp)
        currents = network.probe_currents(z1, result.branches, pp, w[0])
        zp = z1[pp] @ currents
        _, shunts = ports.load_ports(zp[None], w, result.port_models)
        active = [k for k, p in enumerate(result.port_models) if p.package_c_f]
        excite = next(k for k, c in enumerate(result.curves) if c is cv)
        i = currents[:, excite] - currents[:, active] @ shunts[0, :, excite]
    else:
        i = network.branch_currents(z1, result.branches, cv.port, w[0])
    model, _local = cset.model_of_port(cv.port)
    k = int(cset.port_cavity[cv.port])
    o = cset.offsets[k]
    return np.abs(model.node_voltages(freq_hz, i[o:o + model.n_ports],
                                      result.level))

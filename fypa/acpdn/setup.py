"""The persisted AC setup: probes, regulator models, sweep and analysis
level per rail, capacitor groups, cases and virtual capacitors.

Stored as one plain dict under ``ProjectFile.ac_setup`` (and mirrored into the
setup sidecar beside the design, plan.md decision 3). The key is additive, so
older project files simply lack it and older builds ignore it - the same
convention the ``.fypa`` file uses for every other addition.

Older projects kept the Impedance tab's per-rail inputs in
``viewer_settings["caploop_rails"]``; :func:`migrate_from_viewer_settings`
turns those into this model once.
"""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass, field

from fypa.acpdn.library import GroupModel
from fypa.acpdn.ports import PLANES
from fypa.acpdn.targets import TargetMask
from fypa.acpdn.vrm import VrmModel

log = logging.getLogger(__name__)

LEVELS = ("lumped", "quasi", "plane")
LEVEL_LABELS = {
    "lumped": "Lumped (instant)",
    "quasi": "Quasi-static (position, no resonances)",
    "plane": "Plane solve (resonances, maps)",
}
ACCURACIES = ("speed", "balanced", "accuracy")
PORT_KINDS = ("component", "pin_group", "pin_pair", "point")
PORT_KIND_LABELS = {
    "component": "Component (all rail pins vs all return pins)",
    "pin_group": "Pin group",
    "pin_pair": "Pin pair",
    "point": "Point on the plane",
}


def _new_id() -> str:
    return uuid.uuid4().hex[:10]


@dataclass
class Probe:
    """An observation point: where impedance is read and judged."""
    id: str = field(default_factory=_new_id)
    name: str = ""
    label: str = ""            # directive label it was made from ("U5")
    kind: str = "component"
    pins: list[str] = field(default_factory=list)   # pad names, pin kinds
    x_mm: float | None = None  # point probes
    y_mm: float | None = None
    enabled: bool = True
    target: TargetMask = field(default_factory=TargetMask)
    auto: bool = True          # made from a SINK, not edited by the user
    package_l_h: float = 0.0   # optional series L (IC package)
    package_c_f: float = 0.0   # optional shunt C (on-package / die)
    # Which side of the directive: "" = its load / output terminal, "IN" =
    # a regulator's input (a load on the rail that feeds it).
    terminal: str = ""
    package_r_ohm: float = 0.0
    reference_plane: str = "die"  # plane, pad, or die (legacy observation)

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name, "label": self.label,
                "kind": self.kind, "pins": list(self.pins),
                "x_mm": self.x_mm, "y_mm": self.y_mm,
                "enabled": self.enabled, "target": self.target.to_dict(),
                "auto": self.auto, "package_l_h": self.package_l_h,
                "package_c_f": self.package_c_f,
                "terminal": self.terminal, "package_r_ohm": self.package_r_ohm,
                "reference_plane": self.reference_plane}

    @classmethod
    def from_dict(cls, d: dict) -> Probe:
        p = cls()
        p.id = str(d.get("id") or _new_id())
        p.name = str(d.get("name") or "")
        p.label = str(d.get("label") or "")
        kind = str(d.get("kind") or "")
        p.kind = kind if kind in PORT_KINDS else "component"
        p.pins = [str(x) for x in d.get("pins") or []]
        p.x_mm = None if d.get("x_mm") is None else float(d["x_mm"])
        p.y_mm = None if d.get("y_mm") is None else float(d["y_mm"])
        p.enabled = bool(d.get("enabled", True))
        p.target = TargetMask.from_dict(d.get("target"))
        p.auto = bool(d.get("auto", False))
        p.package_l_h = float(d.get("package_l_h") or 0.0)
        p.package_c_f = float(d.get("package_c_f") or 0.0)
        p.package_r_ohm = float(d.get("package_r_ohm") or 0.0)
        ref = d.get("reference_plane")
        p.reference_plane = ref if ref in PLANES else "die"
        p.terminal = "IN" if d.get("terminal") == "IN" else ""
        return p


@dataclass
class Sweep:
    f_min_hz: float = 1e3
    f_max_hz: float = 1e9
    points_per_decade: int = 100
    accuracy: str = "balanced"

    def to_dict(self) -> dict:
        return {"f_min_hz": self.f_min_hz, "f_max_hz": self.f_max_hz,
                "points_per_decade": self.points_per_decade,
                "accuracy": self.accuracy}

    @classmethod
    def from_dict(cls, d: dict | None) -> Sweep:
        s = cls()
        if not d:
            return s
        try:
            s.f_min_hz = float(d.get("f_min_hz", s.f_min_hz))
            s.f_max_hz = float(d.get("f_max_hz", s.f_max_hz))
            s.points_per_decade = int(d.get("points_per_decade",
                                            s.points_per_decade))
        except (TypeError, ValueError):
            pass
        if d.get("accuracy") in ACCURACIES:
            s.accuracy = d["accuracy"]
        return s

    def freqs(self):
        import numpy as np
        # The values can come from a project file, so keep them in range:
        # every result is an array of this length for each trace.
        lo = min(max(self.f_min_hz, 1.0), 1e12) if math.isfinite(self.f_min_hz) else 1e3
        hi = min(self.f_max_hz, 1e13) if math.isfinite(self.f_max_hz) else 1e9
        hi = max(hi, lo * 10)
        per_decade = min(max(self.points_per_decade, 5), 1000)
        n = max(int(round(math.log10(hi / lo) * per_decade)) + 1, 20)
        return np.logspace(math.log10(lo), math.log10(hi), n)


@dataclass
class RailAc:
    rail: str
    level: str = "lumped"
    vrm: VrmModel = field(default_factory=VrmModel)
    vrm_from_preset: bool = True     # not yet tied to a directive by the user
    sweep: Sweep = field(default_factory=Sweep)
    probes: list[Probe] = field(default_factory=list)
    show_open_loop: bool = False
    include_plane_c: bool = True
    # Ripple %, transient current and cut-off new auto probes start from
    # (carried over from the old per-rail Impedance-tab inputs).
    probe_defaults: dict = field(default_factory=dict)
    # ESR window for this rail's capacitors (Xilinx-style: too low risks a
    # high-Q anti-resonance, too high wastes the part). None = no limit.
    esr_min_ohm: float | None = None
    esr_max_ohm: float | None = None

    def to_dict(self) -> dict:
        return {"level": self.level, "vrm": self.vrm.to_dict(),
                "probe_defaults": dict(self.probe_defaults),
                "esr_min_ohm": self.esr_min_ohm,
                "esr_max_ohm": self.esr_max_ohm,
                "vrm_from_preset": self.vrm_from_preset,
                "sweep": self.sweep.to_dict(),
                "probes": [p.to_dict() for p in self.probes],
                "show_open_loop": self.show_open_loop,
                "include_plane_c": self.include_plane_c}

    @classmethod
    def from_dict(cls, rail: str, d: dict) -> RailAc:
        r = cls(rail=rail)
        level = str(d.get("level") or "")
        r.level = level if level in LEVELS else "lumped"
        r.vrm = VrmModel.from_dict(d.get("vrm"))
        r.vrm_from_preset = bool(d.get("vrm_from_preset", True))
        r.sweep = Sweep.from_dict(d.get("sweep"))
        r.probes = [Probe.from_dict(p) for p in d.get("probes") or []
                    if isinstance(p, dict)]
        r.show_open_loop = bool(d.get("show_open_loop", False))
        r.include_plane_c = bool(d.get("include_plane_c", True))
        r.probe_defaults = dict(d.get("probe_defaults") or {})
        for k in ("esr_min_ohm", "esr_max_ohm"):
            v = d.get(k)
            setattr(r, k, None if v in (None, "") else float(v))
        return r


@dataclass
class VirtualCap:
    """A candidate capacitor that is not in the layout."""
    id: str = field(default_factory=_new_id)
    name: str = ""
    rail: str = ""
    x_mm: float = 0.0
    y_mm: float = 0.0
    capacitance_f: float = 100e-9
    cap_type: str = "mlcc"
    package: str = "0402"
    esl_h: float | None = None       # None = library default
    esr_ohm: float | None = None
    mount_l_h: float = 0.5e-9        # assumed mounting (vias to the plane)
    count: int = 1

    def to_dict(self) -> dict:
        return {k: getattr(self, k) for k in (
            "id", "name", "rail", "x_mm", "y_mm", "capacitance_f", "cap_type",
            "package", "esl_h", "esr_ohm", "mount_l_h", "count")}

    @classmethod
    def from_dict(cls, d: dict) -> VirtualCap:
        v = cls()
        for k in ("id", "name", "rail", "cap_type", "package"):
            if d.get(k) is not None:
                setattr(v, k, str(d[k]))
        for k in ("x_mm", "y_mm", "capacitance_f", "mount_l_h"):
            if d.get(k) is not None:
                setattr(v, k, float(d[k]))
        for k in ("esl_h", "esr_ohm"):
            setattr(v, k, None if d.get(k) is None else float(d[k]))
        v.count = max(int(d.get("count") or 1), 1)
        return v


@dataclass
class Case:
    """A named what-if: which capacitors are left off, which groups swap to
    another candidate model, which virtual capacitors are added."""
    id: str = field(default_factory=_new_id)
    name: str = "As designed"
    disabled: list[str] = field(default_factory=list)
    group_active: dict[str, int] = field(default_factory=dict)
    virtual: list[str] = field(default_factory=list)   # VirtualCap ids
    preset: str = ""          # "", "bare", "no_decap", "bulk_only"

    def to_dict(self) -> dict:
        return {"id": self.id, "name": self.name,
                "disabled": sorted(self.disabled),
                "group_active": dict(self.group_active),
                "virtual": list(self.virtual), "preset": self.preset}

    @classmethod
    def from_dict(cls, d: dict) -> Case:
        c = cls()
        c.id = str(d.get("id") or _new_id())
        c.name = str(d.get("name") or "Case")
        c.disabled = [str(x) for x in d.get("disabled") or []]
        c.group_active = {str(k): int(v) for k, v in
                          (d.get("group_active") or {}).items()}
        c.virtual = [str(x) for x in d.get("virtual") or []]
        c.preset = str(d.get("preset") or "")
        return c


CASE_PRESETS = {
    "bare": "Bare board (no capacitors, no VRM)",
    "no_decap": "No decoupling (VRM only)",
    "bulk_only": "Bulk only (capacitors ≥ 1 µF)",
}


def _all(docs, read) -> list:
    """Each of *docs* as *read* gives it. One that is damaged is left out, so
    that the rest of the setup still opens."""
    out = []
    for doc in docs if isinstance(docs, list) else []:
        if isinstance(doc, dict):
            try:
                out.append(read(doc))
            except (TypeError, ValueError, OverflowError, AttributeError) as e:
                log.warning("Left out part of the impedance setup: %s", e)
    return out


def _each(docs, read) -> dict:
    """:func:`_all` for named *docs*; *read* takes the name first."""
    out = {}
    for name, doc in docs.items() if isinstance(docs, dict) else ():
        for value in _all([doc], lambda d, name=name: read(str(name), d)):
            out[str(name)] = value
    return out


@dataclass
class AcSetup:
    rails: dict[str, RailAc] = field(default_factory=dict)
    groups: dict[str, GroupModel] = field(default_factory=dict)
    group_by: str = "package_value"
    cases: list[Case] = field(default_factory=list)
    active_case: str = ""         # Case id; "" = as designed
    compare_cases: list[str] = field(default_factory=list)
    virtual_caps: list[VirtualCap] = field(default_factory=list)
    loop_l_limit_nh: float = 1.5
    loop_l_includes_esl: bool = False
    # Phase 7 model depth.
    derating: bool = True            # DC-bias / temperature / ageing
    freq_esr: bool = True            # dielectric-loss ESR term
    tolerance_samples: int = 40
    show_tolerance: bool = False
    series_models: dict = field(default_factory=dict)   # designator -> dict
    # Optimiser (fypa.acpdn.optimise): capacitors it must keep, and the
    # last settings used.
    locked: list[str] = field(default_factory=list)
    opt_settings: dict = field(default_factory=dict)

    def rail(self, name: str) -> RailAc:
        if name not in self.rails:
            self.rails[name] = RailAc(rail=name)
        return self.rails[name]

    def case(self, case_id: str | None) -> Case | None:
        for c in self.cases:
            if c.id == case_id:
                return c
        return None

    def is_empty(self) -> bool:
        return not (self.rails or self.groups or self.cases
                    or self.virtual_caps)

    def to_dict(self) -> dict:
        return {
            "version": 1,
            "rails": {k: v.to_dict() for k, v in sorted(self.rails.items())},
            "groups": {k: g.to_dict() for k, g in sorted(self.groups.items())
                       if g.has_settings()},
            "group_by": self.group_by,
            "cases": [c.to_dict() for c in self.cases],
            "active_case": self.active_case,
            "compare_cases": list(self.compare_cases),
            "virtual_caps": [v.to_dict() for v in self.virtual_caps],
            "loop_l_limit_nh": self.loop_l_limit_nh,
            "loop_l_includes_esl": self.loop_l_includes_esl,
            "derating": self.derating, "freq_esr": self.freq_esr,
            "tolerance_samples": self.tolerance_samples,
            "show_tolerance": self.show_tolerance,
            "series_models": {k: dict(v) for k, v in
                              sorted(self.series_models.items())},
            "locked": sorted(self.locked),
            "opt_settings": dict(self.opt_settings),
        }

    @classmethod
    def from_dict(cls, d: dict | None) -> AcSetup:
        s = cls()
        if not d:
            return s
        s.rails = _each(d.get("rails"), RailAc.from_dict)
        s.groups = _each(d.get("groups"), GroupModel.from_dict)
        if d.get("group_by") in ("package_value", "package", "part_number"):
            s.group_by = d["group_by"]
        s.cases = _all(d.get("cases"), Case.from_dict)
        s.active_case = str(d.get("active_case") or "")
        s.compare_cases = [str(x) for x in d.get("compare_cases") or []]
        s.virtual_caps = _all(d.get("virtual_caps"), VirtualCap.from_dict)
        try:
            s.loop_l_limit_nh = float(d.get("loop_l_limit_nh", 1.5))
        except (TypeError, ValueError):
            pass
        s.loop_l_includes_esl = bool(d.get("loop_l_includes_esl", False))
        s.derating = bool(d.get("derating", True))
        s.freq_esr = bool(d.get("freq_esr", True))
        try:
            s.tolerance_samples = min(max(int(d.get("tolerance_samples", 40)), 4), 10_000)
        except (TypeError, ValueError):
            pass
        s.show_tolerance = bool(d.get("show_tolerance", False))
        s.series_models = {str(k): dict(v) for k, v in
                           (d.get("series_models") or {}).items()
                           if isinstance(v, dict)}
        s.locked = [str(x) for x in d.get("locked") or []]
        s.opt_settings = dict(d.get("opt_settings") or {})
        return s


def migrate_from_viewer_settings(setup: AcSetup, viewer_settings: dict) -> bool:
    """Carry the old per-rail Impedance-tab inputs over, once. Returns True
    when anything was migrated. The old values are left in place (an older
    build reading the same file still finds them)."""
    old = viewer_settings.get("caploop_rails") or {}
    if not old or setup.rails:
        return False
    migrated = False
    for rail, cfg in old.items():
        if not isinstance(cfg, dict):
            continue
        r = setup.rail(str(rail))
        try:
            if "vrm_r_ohm" in cfg or "vrm_l_h" in cfg:
                r.vrm.kind = "rl"
                r.vrm.r_ohm = float(cfg.get("vrm_r_ohm", r.vrm.r_ohm))
                r.vrm.l_h = float(cfg.get("vrm_l_h", r.vrm.l_h))
                # The user typed these into the old tab: they are theirs.
                r.vrm.assumed = False
                r.vrm_from_preset = False
            r.probe_defaults = {
                "ripple_pct": float(cfg.get("ripple_pct", 5.0)),
                "transient_current_a": float(cfg.get("transient_current_a",
                                                     1.0)),
                "f_max_hz": float(cfg.get("f_max_hz", 40e6)),
            }
        except (TypeError, ValueError):
            continue
        migrated = True
    return migrated


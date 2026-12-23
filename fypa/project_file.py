"""FYPA project files (``.fypa``).

A project file is a small JSON document that ties together everything FYPA
needs to reopen a board exactly as the user left it:

* the design source it came from - either an Altium project (``.PrjPcb`` +
  ``.PcbDoc``) or a set of Gerber + Excellon files (``gerber_files`` +
  ``drill_files`` + an optional ``outline_file``),
* the two cache pickles produced by the solve pipeline - ``design-info.pkl``
  (extraction + geometry, see :func:`fypa.cli._design_info_cache_path`) and
  ``solve.pkl`` (the FEM solution, see :func:`fypa.cli._solve_cache_path`),
* any **editor-mode directives** the user has placed by hand (sources / sinks
  dropped on components or free on copper),
* the Settings-tab **stackup copper-thickness overrides**
  (``stackup_overrides``),
* a reserved ``net_renames`` map for a future gerber-export mode, and
* (Gerber projects only) the per-file ``layer_assignments`` and per-layer
  ``gerber_stackup`` the user confirmed in the import dialogs, so reopening
  the project skips those dialogs.

The pickles are *referenced*, not embedded - they can be large (tens to
hundreds of MB). Paths are stored relative to the ``.fypa`` file when both sit
on the same drive, so a project folder can be moved or shared as a unit.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any

from fypa.atomic_write import write_text
from fypa.safe_paths import network_share, refuse_other_share

# Bumped whenever the on-disk schema changes incompatibly. ``load`` tolerates
# older minor additions (missing keys fall back to defaults); a hard mismatch
# raises so the user gets a clear error rather than silently-wrong state.
SCHEMA_VERSION = 2

# Roles an editor directive may carry. Mirrors ``VALID_ROLES`` in
# :mod:`fypa.altium.annotations`; kept as a local copy so this module has no
# import dependency on the (heavy) annotation stack.
EDITOR_ROLES = ("SOURCE", "SINK", "REGULATOR", "SERIES")

PROJECT_FILE_SUFFIX = ".fypa"


@dataclass
class EditorDirective:
    """One source / sink / regulator / series element placed in editor mode.

    A directive is either **component-bound** (``kind == "component"``,
    attached to a real PCB component by ``designator``) or a **free marker**
    (``kind == "free"``, dropped at ``anchor_xy`` on a copper layer).

    ``single_net`` chooses the current model: ``True`` is a point-to-point
    single-net directive (the ``n`` terminal is an ideal 0 V return);
    ``False`` is a full two-net current-path loop using both ``p_net`` and
    ``n_net``. ``voltage`` is meaningful for SOURCE / REGULATOR, ``current``
    for SINK, ``resistance`` for SERIES; the unused ones are ``None``.

    A SERIES directive always bridges two real nets (a ferrite bead, sense
    resistor, 0 Ω jumper, …), so it is inherently two-net - ``single_net``
    is ``False`` and both ``p_net`` and ``n_net`` are required.
    """

    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    kind: str = "component"               # "component" | "free"
    role: str = "SINK"                    # one of EDITOR_ROLES
    designator: str | None = None         # component-bound
    anchor_xy: tuple[float, float] | None = None   # free marker, world mm
    layer: str | None = None              # physical layer name of the marker
    layer_id: int | None = None           # Altium copper layer id of the marker
    single_net: bool = True
    p_net: str | None = None
    n_net: str | None = None
    # Optional pin restriction (the editor-mode equivalent of the schematic
    # ``PDN_PINS`` / ``PDN_P_PINS`` / ``PDN_N_PINS`` parameters). Each is a
    # list of pad designators (e.g. ``["1"]``) the terminal couples to;
    # ``None`` means *every* pad of the component that sits on the terminal's
    # net - the default for a freshly placed marker. Only meaningful for a
    # component-bound directive; ignored for a free marker. ``p_pins`` pairs
    # with ``p_net`` (PDN_PINS in single-net mode), ``n_pins`` with ``n_net``.
    p_pins: list[str] | None = None
    n_pins: list[str] | None = None
    # Optional multi-connector designator lists (schematic ``PDN_P_DES`` /
    # ``PDN_N_DES``). When set on a two-net SOURCE/SINK, that terminal's pads
    # come only from the listed designators - the host is not auto-included.
    # ``None`` keeps host-only resolution (backward compatible). Ignored for
    # free markers and single-net / SERIES directives.
    p_des: list[str] | None = None
    n_des: list[str] | None = None
    # Remote sense of a SOURCE / REGULATOR output (schematic
    # ``PDN_SENSE_DES`` / ``PDN_SENSE_N_DES``): designators whose pads on the
    # P (N) net - a regulator's OUT (GND) net - are the sense point; the
    # supply holds its voltage there. ``None`` = sense locally.
    # ``sense_pins`` / ``sense_n_pins`` (``PDN_SENSE_PINS`` /
    # ``PDN_SENSE_N_PINS``) narrow those parts' pads to the listed ones;
    # ``None`` = all of them on the net. Component-bound only; the N side
    # needs a copper return (two-net).
    sense_des: list[str] | None = None
    sense_pins: list[str] | None = None
    sense_n_des: list[str] | None = None
    sense_n_pins: list[str] | None = None
    voltage: float | None = None
    current: float | None = None
    resistance: float | None = None       # SERIES only, ohms
    # Optional minimum acceptable rail voltage at the SINK's P pins
    # (the editor-mode equivalent of the schematic ``PDN_MIN_V`` parameter).
    # The viewer's Nodes table compares the measured per-pin voltage against
    # this limit and flags pass / fail. Meaningful for SINK only; ``None`` to
    # disable the check or for non-SINK roles.
    min_voltage: float | None = None
    # Its upper counterpart (``PDN_MAX_V``), SINK only.
    max_voltage: float | None = None
    # Optional output range of a SOURCE / REGULATOR, in one of two forms
    # (never both): ``v_tol`` is the tolerance as typed (``"5%"``,
    # ``"50mV"``, ``"+3/-5%"`` - the ``PDN_V_TOL`` equivalent), or ``v_min``
    # / ``v_max`` are explicit limits in volts (``PDN_V_MIN`` /
    # ``PDN_V_MAX``). The solve runs at ``voltage``; the checks use the range.
    v_tol: str | None = None
    v_min: float | None = None
    v_max: float | None = None
    # Optional REGULATOR input limits, volts: the headroom its input needs
    # above its output (``PDN_DROPOUT``) and its absolute input range
    # (``PDN_VIN_MIN`` / ``PDN_VIN_MAX``).
    dropout: float | None = None
    vin_min: float | None = None
    vin_max: float | None = None
    # When set, this editor directive replaces (overrides) the Altium
    # schematic directive carrying this designator - the re-solve drops the
    # schematic one so they don't both stamp a lumped element. ``None`` for
    # an ordinary editor directive that simply adds a new source / sink.
    overrides_designator: str | None = None
    # --- REGULATOR only ---------------------------------------------------
    # A regulator has four terminals: ``p_net`` / ``n_net`` (with ``p_pins``
    # / ``n_pins``) are its OUTPUT pair, these are its INPUT pair - the
    # editor-mode equivalent of PDN_IN_P_NET / PDN_IN_N_NET / PDN_IN_*_PINS.
    # ``in_n_net`` defaults to ``n_net`` when unset. ``voltage`` is the output
    # voltage. A regulator is always component-bound and two-net.
    in_p_net: str | None = None
    in_n_net: str | None = None
    in_p_pins: list[str] | None = None
    in_n_pins: list[str] | None = None
    regulator_type: str | None = None     # "LDO" | "SMPS"
    efficiency: float | None = None       # SMPS only, 0 < η ≤ 1
    smps_topology: str | None = None      # BUCK | BOOST | BUCKBOOST | INVERTER
    # A multi-phase SMPS (2+ phases), as parallel designator lists: phase k's
    # power stage (its pads on the IN net draw that phase's input current,
    # its pads on the GND net carry the returns) and its inductor (its pads
    # on the OUT net deliver that phase's output current). The phases share
    # the output current equally under the one output voltage; the row's
    # own part is the controller. ``None`` for a single-phase regulator.
    phase_in_des: list[str] | None = None
    phase_out_des: list[str] | None = None
    # Discrete FETs: phase k's low-side FET, whose pads on the GND net carry
    # that phase's returns; ``phase_in_des`` is then its high-side FET (its
    # pads on the IN net draw the input). ``None`` when each stage carries
    # its own returns (a DrMOS, or a controller with integrated FETs).
    phase_ret_des: list[str] | None = None
    # Where the directive came from when a tool proposed it (e.g.
    # ``"autosetup"``), so the UI can say so. ``None`` = placed by hand.
    origin: str | None = None
    # Free markers only: the name shown for it everywhere (diagram, Manual
    # setup, report, hover). Set automatically on placement (``SRC1``,
    # ``SNK2`` ...; see :func:`ensure_marker_names`) or typed by the user.
    # Display only: the solve still keys the marker as ``EDIT_<id>``.
    name: str | None = None

    @property
    def phases(self) -> list[tuple[str, str, str]]:
        """``[(input part, return part, inductor), ...]`` per phase of a
        multi-phase REGULATOR. The input part is the power stage (or the
        high-side FET), the return part its low-side FET - the stage itself
        when there is none. Empty when it has fewer than two phases or the
        lists differ in length (the Sources & Sinks checks say so)."""
        a, b = self.phase_in_des or [], self.phase_out_des or []
        r = self.phase_ret_des or a
        if len(a) < 2 or len(a) != len(b) or len(r) != len(a):
            return []
        return list(zip(a, r, b))

    @property
    def display_name(self) -> str:
        """What to call this directive in the UI: a free marker's name, a
        component directive's designator."""
        return self.name or self.designator or f"marker {self.id[:6]}"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        if self.anchor_xy is not None:
            d["anchor_xy"] = [float(self.anchor_xy[0]), float(self.anchor_xy[1])]
        d["p_pins"] = list(self.p_pins) if self.p_pins is not None else None
        d["n_pins"] = list(self.n_pins) if self.n_pins is not None else None
        d["p_des"] = list(self.p_des) if self.p_des is not None else None
        d["n_des"] = list(self.n_des) if self.n_des is not None else None
        for name in ("sense_des", "sense_pins", "sense_n_des", "sense_n_pins"):
            lst = getattr(self, name)
            d[name] = list(lst) if lst is not None else None
        d["in_p_pins"] = (list(self.in_p_pins)
                          if self.in_p_pins is not None else None)
        d["in_n_pins"] = (list(self.in_n_pins)
                          if self.in_n_pins is not None else None)
        for name in ("phase_in_des", "phase_out_des", "phase_ret_des"):
            lst = getattr(self, name)
            d[name] = list(lst) if lst is not None else None
        return d

    @staticmethod
    def _coerce_pins(raw: Any) -> list[str] | None:
        """Normalise a stored pin / designator list to ``list[str]`` (or ``None``).

        Drops blanks / whitespace; an empty result collapses to ``None`` so
        "no restriction" and "explicitly empty" are the same thing."""
        if not raw:
            return None
        pins = [str(p).strip() for p in raw if str(p).strip()]
        return pins or None

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> EditorDirective:
        anchor = d.get("anchor_xy")
        role = str(d.get("role", "SINK")).upper()
        if role not in EDITOR_ROLES:
            raise ValueError(f"Unknown role in the saved setup: {role[:40]!r}")
        return cls(
            id=str(d.get("id") or uuid.uuid4().hex[:12]),
            kind=str(d.get("kind", "component")),
            role=role,
            designator=d.get("designator"),
            anchor_xy=(float(anchor[0]), float(anchor[1])) if anchor else None,
            layer=d.get("layer"),
            layer_id=(None if d.get("layer_id") is None
                      else int(d["layer_id"])),
            single_net=bool(d.get("single_net", True)),
            p_net=d.get("p_net"),
            n_net=d.get("n_net"),
            p_pins=cls._coerce_pins(d.get("p_pins")),
            n_pins=cls._coerce_pins(d.get("n_pins")),
            p_des=cls._coerce_pins(d.get("p_des")),
            n_des=cls._coerce_pins(d.get("n_des")),
            sense_des=cls._coerce_pins(d.get("sense_des")),
            sense_pins=cls._coerce_pins(d.get("sense_pins")),
            sense_n_des=cls._coerce_pins(d.get("sense_n_des")),
            sense_n_pins=cls._coerce_pins(d.get("sense_n_pins")),
            voltage=(None if d.get("voltage") is None else float(d["voltage"])),
            current=(None if d.get("current") is None else float(d["current"])),
            resistance=(None if d.get("resistance") is None
                        else float(d["resistance"])),
            min_voltage=(None if d.get("min_voltage") is None
                         else float(d["min_voltage"])),
            v_tol=(str(d["v_tol"]).strip() or None
                   if d.get("v_tol") is not None else None),
            **{name: (None if d.get(name) is None else float(d[name]))
               for name in ("max_voltage", "v_min", "v_max", "dropout",
                            "vin_min", "vin_max")},
            overrides_designator=d.get("overrides_designator"),
            in_p_net=d.get("in_p_net"),
            in_n_net=d.get("in_n_net"),
            in_p_pins=cls._coerce_pins(d.get("in_p_pins")),
            in_n_pins=cls._coerce_pins(d.get("in_n_pins")),
            regulator_type=(str(d["regulator_type"]).upper()
                            if d.get("regulator_type") else None),
            efficiency=(None if d.get("efficiency") is None
                        else float(d["efficiency"])),
            smps_topology=(str(d["smps_topology"]).upper()
                           if d.get("smps_topology") else None),
            phase_in_des=cls._coerce_pins(d.get("phase_in_des")),
            phase_out_des=cls._coerce_pins(d.get("phase_out_des")),
            phase_ret_des=cls._coerce_pins(d.get("phase_ret_des")),
            origin=d.get("origin"),
            name=clean_marker_name(d.get("name")),
        )


# --- free-marker names ----------------------------------------------------------

# Automatic names: a role prefix and a number (``SRC1``, ``SNK2``).
MARKER_NAME_PREFIX = {"SOURCE": "SRC", "SINK": "SNK", "SERIES": "SER",
                      "REGULATOR": "REG"}
MARKER_NAME_MAX = 24


def clean_marker_name(raw: Any) -> str | None:
    """A typed or stored marker name, trimmed to :data:`MARKER_NAME_MAX`;
    ``None`` when blank."""
    if raw is None:
        return None
    text = " ".join(str(raw).split())[:MARKER_NAME_MAX].strip()
    return text or None


def _auto_name_prefix(name: str) -> str | None:
    """The role prefix of an automatic name (``"SNK"`` for ``SNK12``)."""
    for prefix in MARKER_NAME_PREFIX.values():
        rest = name[len(prefix):]
        if name.startswith(prefix) and rest.isdigit() and not rest.startswith("0"):
            return prefix
    return None


def ensure_marker_names(directives: list[EditorDirective]) -> bool:
    """Give every free marker a name, in list order: the next unused
    ``SRC<n>`` / ``SNK<n>`` / ``SER<n>`` for its role. An automatic name
    whose prefix no longer matches the role (a source switched to a sink)
    is replaced; a name the user typed is kept. Returns whether anything
    changed."""
    taken = {d.name.upper() for d in directives if d.kind == "free" and d.name}
    first_try: dict[str, int] = {}      # below it, every number is taken
    changed = False
    for d in directives:
        if d.kind != "free":
            continue
        want = MARKER_NAME_PREFIX.get(d.role, "MKR")
        if d.name:
            prefix = _auto_name_prefix(d.name)
            if prefix is None or prefix == want:
                continue
            taken.discard(d.name.upper())
            freed = int(d.name[len(prefix):])
            first_try[prefix] = min(first_try.get(prefix, 1), freed)
        n = first_try.get(want, 1)
        while f"{want}{n}" in taken:
            n += 1
        first_try[want] = n + 1
        d.name = f"{want}{n}"
        taken.add(d.name)
        changed = True
    return changed


def marker_names(directives: list[EditorDirective]) -> dict[str, str]:
    """``{solve designator: name}`` for the free markers (``EDIT_<id>`` is
    how the solve and its metadata know a marker)."""
    ensure_marker_names(directives)
    return {f"EDIT_{d.id}": d.name for d in directives
            if d.kind == "free" and d.name}


def with_marker_names(metadata: dict | None,
                      directives: list[EditorDirective] | None) -> dict | None:
    """A copy of solve ``metadata`` whose free-marker directives carry
    ``display_name`` (the marker's name) and ``marker: True``. The
    ``designator`` / ``label`` keys are untouched: results are keyed on
    them."""
    if not metadata or not directives:
        return metadata
    names = marker_names(directives)
    if not names:
        return metadata
    out = dict(metadata)
    out["directives"] = [
        {**d, "display_name": names[d.get("designator")], "marker": True}
        if d.get("designator") in names else d
        for d in metadata.get("directives") or []
    ]
    return out


@dataclass
class CopperName:
    """A user-given name for a single piece of unnamed copper.

    Altium copper without a net assignment surfaces as the sentinel string
    ``"(none)"`` everywhere downstream, which collapses every disjoint
    unnamed copper piece on the board onto one rail - the solver then
    can't tell them apart, and any source / sink placed on one piece is
    silently dropped (no rail of that name in the solution).

    A ``CopperName`` lets the user point at a specific polygon (anchor
    point + copper layer) and give it a real net name. At solve time
    :func:`fypa.editor_directives.apply_copper_names` walks the extracted
    project, finds the no-net region whose geometry contains
    ``anchor_xy`` on ``layer_id``, adds a synthetic net carrying
    ``name``, and re-points that region at it - so only THIS piece gets
    the new name (the other disjoint unnamed pieces stay ``"(none)"``).
    """

    anchor_xy: tuple[float, float]
    layer_id: int
    name: str
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "anchor_xy": [float(self.anchor_xy[0]), float(self.anchor_xy[1])],
            "layer_id": int(self.layer_id),
            "name": self.name,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CopperName:
        a = d["anchor_xy"]
        return cls(
            id=str(d.get("id") or uuid.uuid4().hex[:12]),
            anchor_xy=(float(a[0]), float(a[1])),
            layer_id=int(d["layer_id"]),
            name=str(d["name"]),
        )


@dataclass
class CapOverride:
    """Per-capacitor user override for the Capacitors (loop inductance) tab.

    Keyed by the physical (PCB) designator - unique per board, stable across
    re-extractions. ``include`` overrides the auto-detection verdict
    (``True`` forces a structurally-valid cap into the analysis, ``False``
    drops a detected one); ``None`` leaves detection alone. ``target_label``
    repoints the loop-measurement endpoint at another directive's label
    ("U5" / "U5#1"); ``None`` keeps the default (largest-current SINK on the
    cap's rail).

    ``esl_h`` / ``esr_ohm`` override the part's own parasitics for the
    impedance model, which otherwise reads them from the SMD package library
    by case size. They are the only way to model a capacitor whose footprint
    carries no case-size code - a tantalum brick, an electrolytic - since no
    table can predict those.

    ``capacitance_f`` replaces the value parsed from the part's Altium
    parameters, for the part whose ``Comment`` no heuristic can read and for
    the DC-bias / temperature derating the nameplate value ignores.
    ``package`` replaces the case size detected from the footprint name; it
    holds the **canonical imperial key** ("0402"), never a metric display
    label, so the choice survives a change of case-size convention.

    An override with every field ``None`` is meaningless and is dropped on
    upsert.
    """

    designator: str
    include: bool | None = None
    target_label: str | None = None
    esl_h: float | None = None
    esr_ohm: float | None = None
    capacitance_f: float | None = None
    package: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def is_empty(self) -> bool:
        return (self.include is None and self.target_label is None
                and self.esl_h is None and self.esr_ohm is None
                and self.capacitance_f is None and self.package is None)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "designator": self.designator,
            "include": self.include,
            "target_label": self.target_label,
            "esl_h": self.esl_h,
            "esr_ohm": self.esr_ohm,
            "capacitance_f": self.capacitance_f,
            "package": self.package,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> CapOverride:
        def _float(key: str) -> float | None:
            v = d.get(key)
            if v is None:
                return None
            try:
                return float(v)
            except (TypeError, ValueError):
                return None

        return cls(
            id=str(d.get("id") or uuid.uuid4().hex[:12]),
            designator=str(d["designator"]),
            include=(None if d.get("include") is None else bool(d["include"])),
            target_label=(None if d.get("target_label") is None
                          else str(d["target_label"])),
            esl_h=_float("esl_h"),
            esr_ohm=_float("esr_ohm"),
            capacitance_f=_float("capacitance_f"),
            package=(None if d.get("package") is None
                     else str(d["package"]) or None),
        )


@dataclass
class ProjectFile:
    """In-memory model of a ``.fypa`` document.

    Pickle paths are kept absolute in memory; :meth:`save` rewrites them
    relative to the ``.fypa`` location where possible.
    """

    prjpcb_path: str | None = None
    pcbdoc_path: str | None = None
    design_info_pickle: str | None = None
    solve_pickle: str | None = None
    editor_directives: list[EditorDirective] = field(default_factory=list)
    copper_names: list[CopperName] = field(default_factory=list)
    cap_overrides: list[CapOverride] = field(default_factory=list)
    net_renames: dict[str, str] = field(default_factory=dict)   # reserved
    # Designators the user has told FYPA NOT to auto-bridge. A Net Tie, 0 Ω
    # resistor or wire jumper is normally shorted automatically and its two
    # nets merged; listing it here leaves it open at DC instead. Needed
    # because the auto-bridge runs during annotation parsing, long before
    # editor directives are applied, so an editor directive cannot veto one
    # - this list is the only thing that can. Case-insensitive on use.
    no_auto_bridge: list[str] = field(default_factory=list)
    # A Tomachie power-tree file supplying PDN_* directives, and the corner
    # ("typ" / "max") it is solved at (File > Load Custom… > Tomachie pdn.json…).
    pdn_json: str | None = None
    pdn_corner: str = "typ"
    # Unannotated resistors whose value is at or below this many ohms are
    # modelled as SERIES with their own value (current-sense shunts). 0 turns
    # it off. Mirrors fypa.altium.annotations.DEFAULT_AUTO_SERIES_MAX_OHM -
    # not imported, so loading a .fypa never pulls in the Altium parser.
    auto_series_max_ohm: float = 0.1
    # Altium assembly variant to load (Properties tab). ``None`` follows the
    # .PrjPcb's own CurrentVariant (what the designer last had selected in
    # Altium); ``""`` is the base design with every part fitted; a name picks
    # that variant. Not Fitted parts are never bridged or merged - see
    # fypa.altium.variants. Acts while annotations are parsed, like
    # no_auto_bridge, so changing it needs a design reload.
    variant: str | None = None
    # Settings-tab copper-thickness overrides, keyed by copper layer id:
    # ``{layer_id: {"thickness_mm": t, "extracted_thickness_mm": t0}}``.
    # ``extracted_thickness_mm`` is the thickness the design itself states
    # (None when unknown); it lets a reopened project tell an override from
    # the design value even when the linked solve pickle predates this field.
    stackup_overrides: dict[int, dict[str, float | None]] = field(
        default_factory=dict)
    viewer_settings: dict[str, Any] = field(default_factory=dict)
    # What-If scenarios (see fypa.whatif): plain dicts from
    # WhatIfScenario.to_dict, so loading a .fypa doesn't import numpy.
    # ``result_pickle`` inside each is made relative on save.
    what_ifs: list[dict[str, Any]] = field(default_factory=list)
    # AC analysis setup (probes, regulator models, capacitor groups, cases,
    # virtual capacitors) - a plain dict from fypa.acpdn.setup.AcSetup.to_dict
    # so loading a .fypa doesn't import the AC stack. Additive: older files
    # lack it and older builds ignore it, so the schema version is unchanged.
    ac_setup: dict[str, Any] = field(default_factory=dict)

    # ---- Gerber-import fields (schema v2) --------------------------------
    # Populated when the project was imported from Gerber files instead of
    # an Altium .PrjPcb. ``source_kind`` is the discriminator the viewer +
    # cli consult when deciding which extract path to use on re-open.
    source_kind: str = "altium"                                  # "altium" | "gerber"
    gerber_files: list[str] = field(default_factory=list)        # rel to .fypa
    drill_files: list[str] = field(default_factory=list)
    outline_file: str | None = None
    # basename -> Altium-convention layer id (1 Top, 32 Bottom, 2..31 inner,
    # 33/34 silk; see fypa.gerber.extract for sentinels).
    layer_assignments: dict[str, int] = field(default_factory=dict)
    # Serialised GerberStackupLayer list - each dict carries layer_id /
    # name / copper_thickness_mm / dielectric_thickness_mm. We round-trip
    # plain dicts so that loading a v2 .fypa doesn't force a hard import
    # of fypa.gerber.extract (PySide6 may not be needed for a CLI load).
    gerber_stackup: list[dict[str, Any]] = field(default_factory=list)

    def recovered_solve_warning(self, path: str | Path, metadata: dict | None) -> str:
        """Warn when a board-wide cache replaces the project's missing solve."""
        if self.solve_pickle and Path(self.solve_pickle) == Path(path):
            return ""
        mesh = (metadata or {}).get("mesher_config") or {}
        quality = mesh.get("quality")
        label = {
            "draft": "Draft (approximate)",
            "standard": "Standard",
            "accurate": "Accurate",
        }.get(quality, "quality unknown")
        if mesh.get("adaptive_mesh"):
            label += " (adaptive, approximate)"
        return (
            "The project's saved solution is unavailable. FYPA opened the "
            f"board cache with {label}. Settings and results may differ from "
            "the saved run. Solve again before relying on these results."
        )

    # ------------------------------------------------------------------
    # Serialisation
    # ------------------------------------------------------------------

    def save(self, path: str | Path) -> None:
        """Write this project to ``path`` as JSON. Pickle / source paths are
        stored relative to ``path`` when they share its drive, so a project
        folder stays portable."""
        path = Path(path)
        base = path.parent

        doc: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "prjpcb_path": _rel(self.prjpcb_path, base),
            "pcbdoc_path": _rel(self.pcbdoc_path, base),
            "design_info_pickle": _rel(self.design_info_pickle, base),
            "solve_pickle": _rel(self.solve_pickle, base),
            "editor_directives": [d.to_dict() for d in self.editor_directives],
            "copper_names": [c.to_dict() for c in self.copper_names],
            "cap_overrides": [c.to_dict() for c in self.cap_overrides],
            "net_renames": dict(self.net_renames),
            "no_auto_bridge": list(self.no_auto_bridge),
            "pdn_json": _rel(self.pdn_json, base),
            "pdn_corner": self.pdn_corner,
            "auto_series_max_ohm": float(self.auto_series_max_ohm),
            "variant": self.variant,
            # JSON object keys are strings; load() turns them back to ints.
            "stackup_overrides": {
                str(int(lid)): dict(entry)
                for lid, entry in sorted(self.stackup_overrides.items())
            },
            "viewer_settings": dict(self.viewer_settings),
            "what_ifs": [
                {**dict(w), "result_pickle": _rel(w.get("result_pickle"), base)}
                for w in self.what_ifs if isinstance(w, dict)
            ],
            "ac_setup": dict(self.ac_setup),
            "source_kind": self.source_kind,
            "gerber_files": [_rel(p, base) for p in self.gerber_files],
            "drill_files": [_rel(p, base) for p in self.drill_files],
            "outline_file": _rel(self.outline_file, base),
            "layer_assignments": dict(self.layer_assignments),
            "gerber_stackup": [dict(d) for d in self.gerber_stackup],
        }
        write_text(path, json.dumps(doc, indent=2))

    @classmethod
    def load(cls, path: str | Path, *, allow_shares: bool = False) -> ProjectFile:
        """Read a ``.fypa`` document; resolve every stored path back to an
        absolute path relative to the file's own location.

        Raises :class:`~fypa.safe_paths.OtherComputerError` when the project
        links to another computer that the ``.fypa`` itself is not on, unless
        ``allow_shares`` (the user said they know it)."""
        path = Path(path)
        base = path.parent
        doc = json.loads(path.read_text(encoding="utf-8"))

        ver = int(doc.get("schema_version", 0))
        if ver > SCHEMA_VERSION:
            raise ValueError(
                f"{path.name} was written by a newer version of FYPA "
                f"(schema {ver}; this build understands {SCHEMA_VERSION}). "
                "Please update FYPA."
            )

        if not allow_shares:
            for linked in _linked_paths(doc):
                refuse_other_share(linked, path)

        project = cls(
            prjpcb_path=_abs(doc.get("prjpcb_path"), base),
            pcbdoc_path=_abs(doc.get("pcbdoc_path"), base),
            design_info_pickle=_abs(doc.get("design_info_pickle"), base),
            solve_pickle=_abs(doc.get("solve_pickle"), base),
            editor_directives=[
                EditorDirective.from_dict(d)
                for d in doc.get("editor_directives", [])
            ],
            copper_names=[
                CopperName.from_dict(c)
                for c in doc.get("copper_names", [])
            ],
            # Additive (older files simply lack the key), so the schema
            # version is unchanged.
            cap_overrides=[
                CapOverride.from_dict(c)
                for c in doc.get("cap_overrides", [])
            ],
            no_auto_bridge=[str(d) for d in doc.get("no_auto_bridge", [])],
            pdn_json=_abs(doc.get("pdn_json"), base),
            pdn_corner=str(doc.get("pdn_corner", "typ")),
            # Additive like cap_overrides; older files get the default.
            auto_series_max_ohm=float(doc.get("auto_series_max_ohm", 0.1)),
            # Additive; absent or null = follow Altium's current variant.
            variant=(None if doc.get("variant") is None else str(doc.get("variant"))),
            stackup_overrides=_load_stackup_overrides(
                doc.get("stackup_overrides")),
            net_renames=dict(doc.get("net_renames", {})),
            viewer_settings=dict(doc.get("viewer_settings", {})),
            # Additive: older files have no what-ifs.
            what_ifs=[
                {**dict(w), "result_pickle": _abs(w.get("result_pickle"), base)}
                for w in doc.get("what_ifs", []) if isinstance(w, dict)
            ],
            # Additive: older files have no AC setup.
            ac_setup=(dict(doc.get("ac_setup"))
                      if isinstance(doc.get("ac_setup"), dict) else {}),
            source_kind=str(doc.get("source_kind", "altium")),
            gerber_files=[_abs(p, base) for p in doc.get("gerber_files", [])
                          if p],
            drill_files=[_abs(p, base) for p in doc.get("drill_files", [])
                         if p],
            outline_file=_abs(doc.get("outline_file"), base),
            layer_assignments=dict(doc.get("layer_assignments", {})),
            gerber_stackup=[dict(d) for d in doc.get("gerber_stackup", [])],
        )
        # Markers saved before they had names get them now (in file order,
        # so the same file always gives the same names).
        ensure_marker_names(project.editor_directives)
        return project

    # ------------------------------------------------------------------
    # Editor-directive helpers
    # ------------------------------------------------------------------

    def directive_by_id(self, directive_id: str) -> EditorDirective | None:
        for d in self.editor_directives:
            if d.id == directive_id:
                return d
        return None

    def upsert_directive(self, directive: EditorDirective) -> None:
        """Replace the directive with the same ``id`` if present, else append.
        A free marker without a name gets its automatic one."""
        for i, d in enumerate(self.editor_directives):
            if d.id == directive.id:
                self.editor_directives[i] = directive
                break
        else:
            self.editor_directives.append(directive)
        ensure_marker_names(self.editor_directives)

    def remove_directive(self, directive_id: str) -> bool:
        before = len(self.editor_directives)
        self.editor_directives = [
            d for d in self.editor_directives if d.id != directive_id
        ]
        return len(self.editor_directives) != before

    # ------------------------------------------------------------------
    # Copper-name helpers
    # ------------------------------------------------------------------

    def copper_name_for(self, anchor_xy: tuple[float, float],
                        layer_id: int) -> CopperName | None:
        """The :class:`CopperName` whose anchor and layer match (within a
        small epsilon to absorb float-stringification round-trips through
        the project-file JSON). Returns ``None`` when no rename applies."""
        ax, ay = float(anchor_xy[0]), float(anchor_xy[1])
        for c in self.copper_names:
            if int(c.layer_id) != int(layer_id):
                continue
            if (abs(c.anchor_xy[0] - ax) < 1e-6
                    and abs(c.anchor_xy[1] - ay) < 1e-6):
                return c
        return None

    def upsert_copper_name(self, copper_name: CopperName) -> None:
        """Replace the entry with the same ``id`` if present, else append."""
        for i, c in enumerate(self.copper_names):
            if c.id == copper_name.id:
                self.copper_names[i] = copper_name
                return
        self.copper_names.append(copper_name)

    def remove_copper_name(self, copper_name_id: str) -> bool:
        before = len(self.copper_names)
        self.copper_names = [
            c for c in self.copper_names if c.id != copper_name_id
        ]
        return len(self.copper_names) != before

    # ------------------------------------------------------------------
    # Capacitor-override helpers
    # ------------------------------------------------------------------

    def cap_override_for(self, designator: str) -> CapOverride | None:
        for c in self.cap_overrides:
            if c.designator == designator:
                return c
        return None

    def upsert_cap_override(
        self,
        designator: str,
        *,
        include: bool | None = ...,
        target_label: str | None = ...,
        esl_h: float | None = ...,
        esr_ohm: float | None = ...,
        capacitance_f: float | None = ...,
        package: str | None = ...,
    ) -> None:
        """Merge the given fields into the designator's override (one
        override per designator). A field passed as the ``...`` sentinel is
        left untouched, so the include toggle, the target picker and the
        value / package / parasitic editors each update their own part
        independently. An override whose fields are all back at ``None`` is
        removed entirely - the .fypa doesn't accumulate no-op entries."""
        existing = self.cap_override_for(designator)
        merged = existing or CapOverride(designator=designator)
        if include is not ...:
            merged.include = include
        if target_label is not ...:
            merged.target_label = target_label
        if esl_h is not ...:
            merged.esl_h = esl_h
        if esr_ohm is not ...:
            merged.esr_ohm = esr_ohm
        if capacitance_f is not ...:
            merged.capacitance_f = capacitance_f
        if package is not ...:
            merged.package = package or None
        if merged.is_empty():
            if existing is not None:
                self.cap_overrides = [
                    c for c in self.cap_overrides
                    if c.designator != designator
                ]
            return
        if existing is None:
            self.cap_overrides.append(merged)

    def cap_override_maps(self) -> tuple[dict[str, bool], dict[str, str]]:
        """(include_overrides, target_overrides) in the shape
        :func:`fypa.caploop.identify.identify_capacitors` consumes."""
        includes: dict[str, bool] = {}
        targets: dict[str, str] = {}
        for c in self.cap_overrides:
            if c.include is not None:
                includes[c.designator] = c.include
            if c.target_label is not None:
                targets[c.designator] = c.target_label
        return includes, targets

    def cap_parasitic_overrides(
        self,
    ) -> tuple[dict[str, float], dict[str, float]]:
        """(esl_overrides, esr_overrides) keyed by designator, for the
        impedance model's per-part parasitics."""
        esls: dict[str, float] = {}
        esrs: dict[str, float] = {}
        for c in self.cap_overrides:
            if c.esl_h is not None:
                esls[c.designator] = c.esl_h
            if c.esr_ohm is not None:
                esrs[c.designator] = c.esr_ohm
        return esls, esrs

    def cap_value_overrides(
        self,
    ) -> tuple[dict[str, float], dict[str, str]]:
        """(capacitance_overrides, package_overrides) keyed by designator.

        Separate from :meth:`cap_parasitic_overrides` because these two
        replace values the *extraction* produced (the parsed part value, the
        case size read off the footprint name), where the parasitics replace
        values the package library supplied.
        """
        caps: dict[str, float] = {}
        packages: dict[str, str] = {}
        for c in self.cap_overrides:
            if c.capacitance_f is not None:
                caps[c.designator] = c.capacitance_f
            if c.package:
                packages[c.designator] = c.package
        return caps, packages


# --- path helpers -------------------------------------------------------------


def _load_stackup_overrides(raw: Any) -> dict[int, dict[str, float | None]]:
    """Parse the ``stackup_overrides`` object of a ``.fypa``. Entries that
    are malformed, or carry a missing / negative thickness, are dropped
    rather than failing the whole load - a hand-edited file should still
    open."""
    out: dict[int, dict[str, float | None]] = {}
    if not isinstance(raw, dict):
        return out
    for key, entry in raw.items():
        try:
            lid = int(key)
            thk = float(entry["thickness_mm"])
        except (TypeError, ValueError, KeyError):
            continue
        if not thk >= 0.0:      # also rejects NaN
            continue
        extracted = entry.get("extracted_thickness_mm")
        try:
            extracted = None if extracted is None else float(extracted)
        except (TypeError, ValueError):
            extracted = None
        out[lid] = {"thickness_mm": thk, "extracted_thickness_mm": extracted}
    return out


def _rel(p: str | None, base: Path) -> str | None:
    """Best-effort path relative to ``base``; falls back to the absolute path
    when the two live on different drives (Windows) or ``relative_to`` fails."""
    if not p:
        return None
    ap = Path(p).resolve()
    try:
        return str(_relpath(ap, base.resolve()))
    except (ValueError, OSError):
        return str(ap)


def _linked_paths(doc: dict[str, Any]) -> list[str]:
    """Every file path stored in a ``.fypa`` document, as written."""
    paths = [doc.get(key) for key in (
        "prjpcb_path", "pcbdoc_path", "design_info_pickle", "solve_pickle",
        "pdn_json", "outline_file")]
    paths += doc.get("gerber_files") or []
    paths += doc.get("drill_files") or []
    paths += [w.get("result_pickle") for w in doc.get("what_ifs") or []
              if isinstance(w, dict)]
    return [str(p) for p in paths if p]


def _abs(p: str | None, base: Path) -> str | None:
    """Resolve a stored (possibly relative) path against ``base``."""
    if not p:
        return None
    pp = Path(p)
    if pp.is_absolute() or network_share(p):
        return str(pp)
    return str((base / pp).resolve())


def _relpath(target: Path, base: Path) -> Path:
    """``os.path.relpath``-style relative path; raises ``ValueError`` across
    drives so :func:`_rel` can fall back to an absolute path."""
    import os
    return Path(os.path.relpath(target, base))

"""FYPA loader - orchestrates extract + geometry + annotations.

Public entry: :func:`load_project`. Returns a :class:`LoadedProject` bundle
containing everything the downstream FEM stage needs:

* the raw extraction snapshot (for debugging / introspection),
* the per-layer Shapely geometry with conductance,
* the parsed annotation directives, with pin sets resolved to PCB locations.

This module deliberately stops short of building padne ``Network`` /
``Connection`` objects directly - the padne port (Stage 5+) will translate
``DirectiveSpec`` → padne lumped-element networks once the C++-replacement
mesher is in place.
"""
from __future__ import annotations

import functools
import logging
import math
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import shapely
import shapely.geometry
import shapely.strtree

from fypa.altium._metadata_geometry import (
    ViewerGeometry, copper_rings, pad_exteriors, stub_records,
)
from fypa.altium import _problem_geometry
from fypa.altium.annotations import (
    OPEN_SERIES_OHMS,
    DEFAULT_AUTO_SERIES_MAX_OHM,
    AnnotationResult,
    DirectiveSpec,
    RegulatorSpec,
    ResistorSpec,
    SinkSpec,
    SourceSpec,
    TerminalPin,
    TerminalSpec,
    _channel_label,
    parse_annotations,
    regulator_input_gain,
)
from fypa.altium.extract import (
    ExtractedProject,
    NO_NET,
    extract_project,
    paused_gc,
    slot_hole_geometry,
)
import dataclasses
from fypa.altium_geometry import (
    DEFAULT_COPPER_CONDUCTIVITY_S_PER_MM,
    GeometryLayer,
    _batch_pad_outer_shapes,
    _is_multilayer_copper,
    _pad_outer_shape,
    PAD_SHAPE_CUSTOM,
    custom_pad_size,
    _plane_layer_ids,
    build_layer_geometries,
    build_per_net_geometry_layers_split,
)
from pdnsolver import problem as _pp

from fypa.altium import diode_curve as _diode_curve
from fypa.solve_quality import mesh_metadata
# Via classification lives in fypa.via_kinds so the viewer shares it.
from fypa.via_kinds import (
    MICROVIA_MAX_DRILL_MM,  # noqa: F401  (re-exported)
    classify_via as _classify_via,
    via_layer_span as _via_pad_layer_span,
)


# Via barrel resistance is computed per-via, per-hop from physical geometry:
#
#     R_hop = COPPER_RESISTIVITY_OHM_MM * L_hop / A_annulus
#
# where A_annulus = pi * ((d_drill/2)^2 - ((d_drill - 2*t_plating)/2)^2) is
# the cross-section of the plated barrel (drill diameter minus the unplated
# centre void), and L_hop is the z-distance between the centres of the two
# copper layers being bridged - so each hop's resistance scales with the
# dielectric (and any intervening copper) it actually traverses.
#
# Barrel plating per via type. Plating grows inward from the drilled wall
# and differs by hole type: through holes and blind vias are plated with the
# outer layers, buried vias with their core, and laser microvias get a thin
# layer of their own. Defaults are the IPC-6012 Class 3 minimum average
# plating (through 25 µm, blind 25 µm, buried 15 µm, microvia 12 µm); Class
# 2 is 20 / 20 / 13 / 12 µm. Set what your fabricator states.
#
# PLATING_THICKNESS_MM covers through vias and component plated holes (PTH).
PLATING_THICKNESS_MM: float = 0.025
PLATING_BLIND_MM: float = 0.025
PLATING_BURIED_MM: float = 0.015
PLATING_MICROVIA_MM: float = 0.012

VIA_KINDS: tuple[str, ...] = ("through", "blind", "buried", "micro", "pth")


def _plating_for_kind(kind: str) -> float:
    """Plating thickness (mm) for a via kind, read from the module globals
    *now* so a Settings-tab re-run picks up the patched values."""
    if kind == "blind":
        return PLATING_BLIND_MM
    if kind == "buried":
        return PLATING_BURIED_MM
    if kind == "micro":
        return PLATING_MICROVIA_MM
    return PLATING_THICKNESS_MM


def plating_summary(phys: dict) -> str:
    """One-line per-type plating summary from a solve's ``physics_constants``
    (``"through/PTH 25 · blind 25 · buried 15 · micro 12 µm"``). A pickle from
    before per-type plating shows its single value."""
    def _um(key: str) -> str | None:
        v = phys.get(key)
        try:
            return f"{float(v) * 1000:g}"
        except (TypeError, ValueError):
            return None
    through = _um("plating_thickness_mm")
    if through is None:
        return "-"
    if "plating_blind_mm" not in phys:
        return f"{through} µm"
    return (f"through/PTH {through} · blind {_um('plating_blind_mm')} · "
            f"buried {_um('plating_buried_mm')} · "
            f"micro {_um('plating_microvia_mm')} µm")


# Same conductivity used by the plane-sheet model: both come from
# fypa.altium_geometry.DEFAULT_COPPER_CONDUCTIVITY_S_PER_MM (5.95e4 S/mm ==
# 5.95e7 S/m). Resistivity in ohm·mm so that L_hop [mm] / A [mm^2] yields R
# in ohms directly. SolveSettings.apply_to_modules overwrites it.
COPPER_RESISTIVITY_OHM_MM: float = 1.0 / DEFAULT_COPPER_CONDUCTIVITY_S_PER_MM

# The same default as the viewer shows it, a resistivity at 20 °C in µΩ·cm:
# 1e5 / 5.95e4 = 1.680672... (1 Ω·mm = 1e5 µΩ·cm). A SolveSettings left at
# its defaults therefore gives back exactly the conductivity above, so a
# command line solve (which leaves the module constants alone) and a viewer
# solve (which applies its SolveSettings) start from the same copper.
DEFAULT_COPPER_RESISTIVITY_20C_MICROOHM_CM: float = (
    1.0e5 / DEFAULT_COPPER_CONDUCTIVITY_S_PER_MM)

# Fallback per-hop resistance used only when the via geometry is missing
# (drill diameter == 0, no stackup z-data, plating fills the hole, etc.).
# Picked to match the previous fixed model (1 mΩ) so behaviour for ill-formed
# inputs is unchanged.
FALLBACK_VIA_RESISTANCE_OHM: float = 1.0e-3

# Bulk resistivity of conductive via-fill paste (Ω·mm). Defaults to a typical
# silver-loaded thermosetting epoxy - vendor data sheets cluster around
# 5×10⁻⁵ Ω·cm = 5×10⁻⁶ Ω·m = 5×10⁻³ Ω·mm, i.e. ~300× annealed copper.
# Pure copper-filled vias (electroplated copper closure) approach copper's
# own resistivity; tune via the Settings tab if the fab specifies a value.
#
# Used only when a via's IPC-4761 fill row carries a material string that
# classifies as conductive (see :func:`_is_conductive_fill`). The fill is
# modelled as a copper-coloured rod inside the plated barrel and combined
# with the wall via the standard parallel-resistor formula.
CONDUCTIVE_FILL_RESISTIVITY_OHM_MM: float = 5.0e-3

# How to decide whether a via's centre void is modelled as a conductive
# fill-rod in parallel with the plated wall. One of:
#   "auto" - per-via, from the Altium IPC-4761 FILLING material string
#            (see :func:`_is_conductive_fill`); the default.
#   "all"  - force every coupled via/through-hole to be treated as
#            conductively filled (use the fab's fill spec when Altium's
#            IPC-4761 metadata is absent or unreliable).
#   "none" - force no via to be treated as filled - the plated barrel is
#            the sole DC path regardless of the design's IPC-4761 rows.
# Overridable from the viewer's Settings tab; "all"/"none" use the
# CONDUCTIVE_FILL_RESISTIVITY_OHM_MM value above for the fill-rod.
CONDUCTIVE_FILL_MODE: str = "auto"

# Multi-pin terminal coupling. Padne requires each terminal pin to have its
# own NodeID; pins belonging to the same terminal are tied together via small
# "coupling" resistors in a star topology to the terminal's main NodeID.
#
# Physically this represents the IC package's internal pin-to-pin resistance
# (bond wires + die metal + on-die supply trace), which is typically in the
# 10-100 mΩ range for power pins. Using a value that is *too small* (e.g.
# 1 mΩ) causes a critical pathology: when the same chip has multiple power
# pads landing on different mesh nodes that naturally settle at slightly
# different voltages (a normal IR drop of just a few mV), the tiny coupling
# resistance drives a huge equalisation current between the pads (I = ΔV/R
# → 5 mV / 1 mΩ = 5 A circulating per coupling). With several multi-pin
# sinks this can dominate the solve: tens of amps of phantom circulating
# current flow through any series element supplying the rail (e.g. a
# ferrite bead), making it appear to drop several volts when the real
# sink current is only a few amps.
#
# 100 mΩ is a physically reasonable default - bounds the equalisation
# current to ~50 mA per 5 mV pad-voltage spread, which is negligible
# relative to typical sink currents.
COUPLING_RESISTANCE_OHM: float = 100.0e-3
# Snap grid and terminal reach used by SolveSettings.micro_scale (mm): the
# mesher's own vertex-weld tolerance. A finer snap grid leaves vertices closer
# than Triangle's weld, which can send it out of memory.
MICRO_SCALE_TOLERANCE_MM: float = 1.0e-4

# Coupling resistance for VOLTAGE-forcing terminals (SOURCE P/N, REGULATOR
# OUT_P/OUT_N). These represent an ideal voltage source whose internal
# package resistance is effectively zero - the source's job is to short
# its pins to the same potential. Using the same 100 mΩ as the SINK
# coupling silently introduces a brutal voltage drop per pin at high
# currents: an 80 A SOURCE split across 8 pins flows 10 A per pin × 0.1 Ω
# = 1 V drop, dragging the visible source-pad voltage to 0 V (the user's
# observed bug). 1 µΩ keeps the drop in the µV range regardless of pin
# current and doesn't introduce the "phantom equalising current" pathology
# that 100 mΩ guards against on SINKs (the source's voltage constraint
# already enforces equal pin potentials directly, so there's nothing for
# the coupling to equalise - at any value).
SOURCE_COUPLING_RESISTANCE_OHM: float = 1.0e-6

# When True, multi-pin star coupling resistances are scaled inversely with
# each pin's pad area (R_i = R_base * A_mean / A_i) so larger pads take a
# larger share of terminal current when copper potentials are similar.
# Off by default - equal R per pin matches historical behaviour.
AREA_WEIGHTED_PIN_COUPLING: bool = False

# Adaptive (variable-density) meshing grades only the copper pieces predicted
# to lose at least this many triangles to it: large pours with open interior.
# Below that the two-pass mesher costs more time than the smaller system
# saves, so the piece is meshed uniformly, exactly as with the option off.
ADAPTIVE_MESH_MIN_SAVING: int = 50_000

# This run's choice of loads and copper sensitivity (SolveSettings'
# ``loads_off`` / ``copper_sensitivity`` / ``sensitivity_loads_off`` /
# ``sensitivity_per_rail``, set by apply_to_modules). Labels are
# directive_label's ("U5", "U7#1"), upper-cased. The defaults solve every
# load and compute a copper-sensitivity field per load, as FYPA always has.
RUN_LOADS_OFF: frozenset[str] = frozenset()
# Regulators (labels as above) whose output copper this run leaves out: each
# is solved as a fixed load on its input rail instead, drawing what the loads
# beyond it would (SolveSettings.regulators_lumped, see
# _run_choice_exclusions). Empty solves every regulator's output.
RUN_REGULATORS_LUMPED: frozenset[str] = frozenset()
COPPER_SENSITIVITY: bool = True
SENSITIVITY_LOADS_OFF: frozenset[str] = frozenset()
SENSITIVITY_PER_RAIL: bool = False


log = logging.getLogger(__name__)


# Threshold below which a SERIES directive is treated as an electrical short
# rather than a real series resistance. SERIES elements below this threshold
# are recognised as the user's way of saying "this is a wire link / 0Ω jumper
# between two named nets" - typically because the schematic has split a
# logically-single rail into multiple named nets joined by a placeholder
# component (e.g. 0Ω resistor between two ground domains). The two nets are
# auto-merged into one FEM net, and the SERIES element is removed from the
# circuit (its resistance is absorbed). This eliminates the fragile two-net
# topology that creates large ground-balancing currents in the solver when
# the bridge resistance is tiny relative to the FEM matrix's natural scale.
NET_MERGE_RESISTANCE_THRESHOLD_OHM: float = 0.6e-3  # 0.6 mΩ

# An unmodelled bridge at or above this resistance is not an advisory: next to
# copper measured in milliohms it carries a negligible share of the rail's
# current (a 4.7 kΩ pull-up, a 100k/20k enable divider), so leaving it out
# does not change the IR-drop answer. Below it - or when the value cannot be
# read at all - the part still counts as affecting a solved rail.
BRIDGE_NEGLIGIBLE_RESISTANCE_OHM: float = 100.0


# --- Tunable solve settings --------------------------------------------------
#
# The viewer's Settings tab uses this dataclass to bundle every physics /
# mesh knob a user might want to change between runs. ``apply_to_modules``
# overwrites the corresponding module-level constants so the next call to
# :func:`load_project` + :func:`build_problem` picks up the new values
# without having to thread them through every signature.

@dataclass
class SolveSettings:
    """Tunable physics + meshing parameters for a solve.

    Defaults match annealed copper at 20 °C and the standard IPC-A-600
    plated-through-hole barrel. ``copper_conductivity_s_per_mm`` is derived
    from ``copper_resistivity_20c_microohm_cm`` and ``temperature_c`` via
    the linear temperature coefficient so a user changing the board's
    operating temperature gets a physically-correct sheet conductance for
    every layer.
    """

    # Copper electrical model. The default resistivity is FYPA's default
    # conductivity (5.95e7 S/m) written as a resistivity, about 1.68067
    # µΩ·cm, so the defaults give exactly that conductivity.
    temperature_c: float = 20.0
    copper_resistivity_20c_microohm_cm: float = (
        DEFAULT_COPPER_RESISTIVITY_20C_MICROOHM_CM)
    copper_temp_coefficient_per_c: float = 0.00393
    # Per-layer resistivity overrides at 20 °C (µΩ·cm), keyed by Altium
    # layer id. A layer missing from the map uses the board-wide value above.
    # Each is temperature-corrected with the same α and T. Affects that
    # layer's sheet conductance only - via barrels stay copper.
    layer_copper_resistivity_20c_microohm_cm: dict[int, float] = field(
        default_factory=dict)
    # Via model - plating per via type (see PLATING_* above). The first
    # covers through vias and component plated holes.
    plating_thickness_mm: float = PLATING_THICKNESS_MM
    plating_blind_mm: float = PLATING_BLIND_MM
    plating_buried_mm: float = PLATING_BURIED_MM
    plating_microvia_mm: float = PLATING_MICROVIA_MM
    coupling_resistance_ohm: float = COUPLING_RESISTANCE_OHM
    fallback_via_resistance_ohm: float = FALLBACK_VIA_RESISTANCE_OHM
    conductive_fill_resistivity_ohm_mm: float = CONDUCTIVE_FILL_RESISTIVITY_OHM_MM
    # Conductive-fill override: "auto" (per-via from Altium IPC-4761 data),
    # "all" (force every via filled), or "none" (force none filled).
    conductive_fill_mode: str = CONDUCTIVE_FILL_MODE
    # Scale multi-pin star coupling R inversely with pad area.
    area_weighted_pin_coupling: bool = AREA_WEIGHTED_PIN_COUPLING
    # Meshing
    mesh_min_angle_deg: float = 20.0
    mesh_max_size_mm: float = 0.6
    # Adaptive (variable-density) meshing: fine near pins/vias/edges,
    # coarse in plane interiors. Off by default - it helps boards with
    # large quiet copper but gives little benefit on via-stitched planes.
    adaptive_mesh: bool = False
    # Micro-scale geometry: copper snaps to a 0.1 µm grid instead of 1 µm,
    # and a terminal's equipotential patch reaches 0.1 µm past its pad
    # instead of 5 µm. For thin-film resistors and heaters a few µm wide;
    # PCB copper keeps the coarser defaults, which absorb more float noise.
    micro_scale: bool = False
    # --- Coupled electro-thermal solve ---------------------------------
    # Off by default: with it off the solve is bit-identical to an
    # isothermal run. On, the solver iterates self-heating (copper gets
    # hotter, so more resistive, so it drops more and heats further) using
    # a local lumped cooling model - see pdnsolver.solver.ThermalConfig for
    # exactly what is and is not modelled.
    electrothermal: bool = False
    # Combined both-faces heat transfer coefficient, W/(m²·K). ~20 is a bare
    # board in still air; 50-100 with forced air or a chassis heatsink.
    heat_transfer_w_per_m2k: float = 20.0
    electrothermal_max_iterations: int = 8
    electrothermal_tolerance_c: float = 0.25
    # Spread the heat across the board (a layered board thermal model: every
    # net's copper, the laminate, plated barrels, convection from both
    # faces) rather than shedding each triangle's heat on the spot. On by
    # default with the coupled solve; off reproduces the local model.
    thermal_spreading: bool = True
    # --- This run's loads and copper sensitivity ------------------------
    # Set by the Run chooser and Settings > Copper sensitivity, not the
    # Properties tab. Part of the solve fingerprint like everything here, so
    # a cached solve is only served for the same choice.
    # Loads (SINK labels "U5", "U7#1") left out of this run: they draw no
    # current. A rail left without a load is then left out as open-loop.
    loads_off: tuple[str, ...] = ()
    # Regulators (REGULATOR labels) whose output copper is left out: each
    # becomes a fixed load on its input rail drawing gain x the current of
    # the ticked loads beyond it (plus its quiescent current), and nothing
    # beyond it is meshed. Lets a run solve just the supply rails.
    regulators_lumped: tuple[str, ...] = ()
    # Copper sensitivity (the Fixes tab's Copper ROI): compute it at all,
    copper_sensitivity: bool = True
    # not for these loads,
    sensitivity_loads_off: tuple[str, ...] = ()
    # and one shared field per rail (the net a load's + pin is on) instead of
    # one per load - far fewer solves on a board with many loads per rail.
    sensitivity_per_rail: bool = False
    # The manual mesh fields belong to Standard. Keep them intact while
    # trying a preset so switching back restores the user's exact setup.
    quality: str = "standard"

    def mesher_config(self):
        """One policy for the CLI, Qt worker and subprocess solves."""
        from pdnsolver.mesh import Mesher

        if self.quality == "accurate":
            return Mesher.Config(maximum_size=0.3)
        if self.quality == "draft":
            return Mesher.Config(
                maximum_size=1.2, small_polygon_maximum_size=0.6,
                width_refinement_factor=3.0,
            )
        if self.quality != "standard":
            raise ValueError(f"Unknown solve quality {self.quality!r}")
        return Mesher.Config(
            minimum_angle=self.mesh_min_angle_deg,
            maximum_size=self.mesh_max_size_mm,
            variable_size_maximum_factor=3.0 if self.adaptive_mesh else 1.0,
            # Only pours that would lose this many triangles are graded. On
            # every other piece the two-pass mesher costs more than it saves
            # (measured on six boards), so they are meshed as with the
            # option off.
            variable_density_min_saving=(
                ADAPTIVE_MESH_MIN_SAVING if self.adaptive_mesh else 0),
        )

    def thermal_config(self):
        """Build the solver's :class:`~pdnsolver.solver.ThermalConfig` from
        these settings, reusing the same ambient temperature and copper
        temperature coefficient the isothermal conductance already uses so
        the two models never disagree."""
        from pdnsolver.solver import ThermalConfig
        return ThermalConfig(
            enabled=bool(self.electrothermal),
            ambient_c=float(self.temperature_c),
            heat_transfer_w_per_m2k=float(self.heat_transfer_w_per_m2k),
            alpha_per_c=float(self.copper_temp_coefficient_per_c),
            max_iterations=int(self.electrothermal_max_iterations),
            tolerance_c=float(self.electrothermal_tolerance_c),
            spreading=bool(self.thermal_spreading),
        )

    @property
    def copper_conductivity_s_per_mm(self) -> float:
        """Temperature-corrected copper conductivity in S/mm.

        ρ(T) = ρ₂₀ · (1 + α·(T − 20))  then  σ = 0.1 / ρ[Ω·cm]  (→ S/mm).
        """
        return self._conductivity_from_rho20(
            self.copper_resistivity_20c_microohm_cm)

    def _conductivity_from_rho20(self, rho20_microohm_cm: float) -> float:
        rho_ohm_cm_20 = rho20_microohm_cm * 1.0e-6
        rho_t = rho_ohm_cm_20 * (
            1.0 + self.copper_temp_coefficient_per_c * (self.temperature_c - 20.0)
        )
        rho_t = max(rho_t, 1.0e-12)
        return 0.1 / rho_t

    @property
    def layer_conductivity_s_per_mm(self) -> dict[int, float]:
        """Temperature-corrected conductivity (S/mm) of each layer with a
        resistivity override. Non-positive entries are ignored (the layer
        keeps the board-wide value)."""
        out: dict[int, float] = {}
        for lid, rho in (self.layer_copper_resistivity_20c_microohm_cm
                         or {}).items():
            try:
                rho_f = float(rho)
            except (TypeError, ValueError):
                continue
            if rho_f > 0.0:
                out[int(lid)] = self._conductivity_from_rho20(rho_f)
        return out

    @property
    def copper_resistivity_ohm_mm(self) -> float:
        sigma = self.copper_conductivity_s_per_mm
        return float("inf") if sigma <= 0 else 1.0 / sigma

    def apply_to_modules(self) -> None:
        """Patch module-level physics constants so the next solve uses
        these values. Idempotent - call again to change."""
        import fypa.altium_geometry as _g
        _g.COPPER_CONDUCTIVITY_S_PER_MM = self.copper_conductivity_s_per_mm
        _g.LAYER_CONDUCTIVITY_S_PER_MM = self.layer_conductivity_s_per_mm
        self.apply_geometry_tolerances()
        # Keep loader-side constants in sync. Functions that reference them
        # via the bare module-global name (e.g. _barrel_segment_resistance_ohm)
        # will pick the new values up automatically on the next call.
        globals()["COPPER_RESISTIVITY_OHM_MM"] = self.copper_resistivity_ohm_mm
        globals()["PLATING_THICKNESS_MM"] = self.plating_thickness_mm
        globals()["PLATING_BLIND_MM"] = self.plating_blind_mm
        globals()["PLATING_BURIED_MM"] = self.plating_buried_mm
        globals()["PLATING_MICROVIA_MM"] = self.plating_microvia_mm
        globals()["COUPLING_RESISTANCE_OHM"] = self.coupling_resistance_ohm
        globals()["FALLBACK_VIA_RESISTANCE_OHM"] = self.fallback_via_resistance_ohm
        globals()["CONDUCTIVE_FILL_RESISTIVITY_OHM_MM"] = (
            self.conductive_fill_resistivity_ohm_mm
        )
        globals()["CONDUCTIVE_FILL_MODE"] = self.conductive_fill_mode
        globals()["AREA_WEIGHTED_PIN_COUPLING"] = bool(
            self.area_weighted_pin_coupling
        )
        globals()["RUN_LOADS_OFF"] = frozenset(
            str(k).upper() for k in (self.loads_off or ()))
        globals()["RUN_REGULATORS_LUMPED"] = frozenset(
            str(k).upper() for k in (self.regulators_lumped or ()))
        globals()["COPPER_SENSITIVITY"] = bool(self.copper_sensitivity)
        globals()["SENSITIVITY_LOADS_OFF"] = frozenset(
            str(k).upper() for k in (self.sensitivity_loads_off or ()))
        globals()["SENSITIVITY_PER_RAIL"] = bool(self.sensitivity_per_rail)

    def apply_geometry_tolerances(self) -> None:
        """Set the copper snap grid and terminal reach for ``micro_scale``
        (on: :data:`MICRO_SCALE_TOLERANCE_MM` for both; off: the PCB
        defaults). Part of :meth:`apply_to_modules`; on its own it leaves
        every physics constant alone."""
        import fypa.altium_geometry as _g
        import pdnsolver.solver as _pdn_solver
        micro = bool(self.micro_scale)
        _g._UNION_SNAP_GRID_MM = (
            MICRO_SCALE_TOLERANCE_MM if micro
            else _g.UNION_SNAP_GRID_MM_DEFAULT)
        _pdn_solver._PAD_MEMBERSHIP_EPS_MM = (
            MICRO_SCALE_TOLERANCE_MM if micro
            else _pdn_solver.PAD_MEMBERSHIP_EPS_MM_DEFAULT)

    @classmethod
    def from_metadata(cls, metadata: dict | None) -> SolveSettings:
        """Recover a SolveSettings whose physics + mesh values match what
        the solve actually used, by reading the metadata bundle written by
        :func:`build_solve_metadata`. Anything missing from the metadata
        keeps its dataclass default."""
        s = cls()
        if not metadata:
            return s
        phys = metadata.get("physics_constants") or {}
        if "copper_resistivity_20c_microohm_cm" in phys:
            s.copper_resistivity_20c_microohm_cm = float(
                phys["copper_resistivity_20c_microohm_cm"]
            )
        elif "copper_resistivity_microohm_cm" in phys:
            # Older pickles only stored the at-temperature value - re-back-
            # out to a 20 °C reference using the (also recorded) T and α
            # so the SolveSettings reproduces it exactly.
            rho_at_t = float(phys["copper_resistivity_microohm_cm"])
            t = float(phys.get("temperature_c", 20.0))
            a = float(phys.get("copper_temp_coefficient_per_c", 0.00393))
            denom = max(1.0 + a * (t - 20.0), 1.0e-9)
            s.copper_resistivity_20c_microohm_cm = rho_at_t / denom
        per_layer = phys.get("layer_copper_resistivity_20c_microohm_cm")
        if isinstance(per_layer, dict):
            for lid, rho in per_layer.items():
                try:
                    s.layer_copper_resistivity_20c_microohm_cm[int(lid)] = (
                        float(rho))
                except (TypeError, ValueError):
                    continue
        if "plating_thickness_mm" in phys:
            s.plating_thickness_mm = float(phys["plating_thickness_mm"])
        # Pickles from before per-type plating carried one value for every
        # via; reproduce that solve by applying it to every type.
        legacy = "plating_blind_mm" not in phys and "plating_thickness_mm" in phys
        for attr in ("plating_blind_mm", "plating_buried_mm",
                     "plating_microvia_mm"):
            if attr in phys:
                setattr(s, attr, float(phys[attr]))
            elif legacy:
                setattr(s, attr, s.plating_thickness_mm)
        if "coupling_resistance_ohm" in phys:
            s.coupling_resistance_ohm = float(phys["coupling_resistance_ohm"])
        if "fallback_via_resistance_ohm" in phys:
            s.fallback_via_resistance_ohm = float(phys["fallback_via_resistance_ohm"])
        if "conductive_fill_resistivity_ohm_mm" in phys:
            s.conductive_fill_resistivity_ohm_mm = float(
                phys["conductive_fill_resistivity_ohm_mm"]
            )
        mode = phys.get("conductive_fill_mode")
        if isinstance(mode, str) and mode in ("auto", "all", "none"):
            s.conductive_fill_mode = mode
        if "area_weighted_pin_coupling" in phys:
            s.area_weighted_pin_coupling = bool(
                phys["area_weighted_pin_coupling"]
            )
        if "temperature_c" in phys:
            s.temperature_c = float(phys["temperature_c"])
        if "copper_temp_coefficient_per_c" in phys:
            s.copper_temp_coefficient_per_c = float(
                phys["copper_temp_coefficient_per_c"]
            )
        mesher = metadata.get("mesher_config") or {}
        if mesher.get("quality") in ("draft", "accurate"):
            s.quality = mesher["quality"]
        manual = mesher if s.quality == "standard" else mesher.get("standard_mesh", {})
        if "minimum_angle_deg" in manual:
            s.mesh_min_angle_deg = float(manual["minimum_angle_deg"])
        if "maximum_size_mm" in manual:
            s.mesh_max_size_mm = float(manual["maximum_size_mm"])
        if "adaptive_mesh" in manual:
            s.adaptive_mesh = bool(manual["adaptive_mesh"])
        if "micro_scale" in mesher:
            s.micro_scale = bool(mesher["micro_scale"])
        thermal = metadata.get("thermal_config") or {}
        if "enabled" in thermal:
            s.electrothermal = bool(thermal["enabled"])
        if "heat_transfer_w_per_m2k" in thermal:
            s.heat_transfer_w_per_m2k = float(thermal["heat_transfer_w_per_m2k"])
        if "max_iterations" in thermal:
            s.electrothermal_max_iterations = int(thermal["max_iterations"])
        if "tolerance_c" in thermal:
            s.electrothermal_tolerance_c = float(thermal["tolerance_c"])
        # What the coupled solve actually ran (solves from before the board
        # model always ran the local one). An isothermal solve says nothing
        # about the preference, so it keeps the default.
        if thermal.get("enabled"):
            s.thermal_spreading = bool(thermal.get("spreading", False))
        return s


class LoadedProject:
    """Everything FYPA needs to hand to the FEM stage.

    ``geometry`` is computed lazily on first access - the FEM solve path
    uses :func:`build_per_net_geometry_layers` directly off ``extracted``
    and never touches ``geometry``, so deferring the legacy all-nets-
    unioned per-layer build saves ~0.8 s on every solve. Quicklook PNGs,
    and :meth:`diagnostic_summary` trigger the build through the property.
    A copper thickness edit invalidates the legacy geometry lazily.
    """

    extracted: ExtractedProject
    annotations: AnnotationResult

    def __init__(
        self,
        extracted: ExtractedProject,
        annotations: AnnotationResult,
        geometry: list[GeometryLayer] | None = None,
        absorbed_bridges: list[_AbsorbedBridge] | None = None,
        merged_net_names: frozenset[str] | None = None,
        no_auto_bridge_applied: frozenset[str] | None = None,
        auto_series_max_ohm_applied: float | None = None,
        premerge_pad_nets: dict[tuple[int, str], int] | None = None,
        premerge_primitive_nets: dict[str, dict[int, int]] | None = None,
    ) -> None:
        self.extracted = extracted
        self.annotations = annotations
        # Bridges from absorbed low-Ω SERIES directives - build_problem
        # re-emits them as same-net coupling Resistors at the original pad
        # locations so the FEM keeps the physical connection between the
        # two formerly-separate-net copper islands.
        self.absorbed_bridges: list[_AbsorbedBridge] = absorbed_bridges or []
        # Names of nets the low-Ω merge folded away. ``_apply_net_remap``
        # deliberately leaves ``extracted.nets`` intact so annotations keep
        # resolving under either name, so these entries survive there while
        # owning no copper - anything reasoning about "nets that exist" (the
        # rail list's alias folding, say) has to subtract them.
        self.merged_net_names: frozenset[str] = merged_net_names or frozenset()
        # Designators the auto-bridge was told to leave open, as applied when
        # this object was built. The opt-out takes effect during annotation
        # parsing - the merge it suppresses has already happened by the time
        # anything downstream could veto it - so a caller reusing a cached
        # LoadedProject with a *different* set must reload rather than patch.
        self.no_auto_bridge_applied: frozenset[str] = (
            no_auto_bridge_applied or frozenset()
        )
        # The low-value resistor auto-SERIES limit this object was built with.
        # Same reasoning as ``no_auto_bridge_applied``: it acts during
        # annotation parsing, so a different limit means a reload.
        self.auto_series_max_ohm_applied: float | None = (
            auto_series_max_ohm_applied
        )
        # ``(component_index, PAD_DESIGNATOR) -> net index before the merge``,
        # for component pads whose net the low-Ω merge rewrote. After the
        # merge a pad only reports its canonical net, so without this a
        # transistor whose drain net was folded into its source net shows
        # one net on every power pin and cannot be set up in the Bridges tab.
        self.premerge_pad_nets: dict[tuple[int, str], int] = (
            premerge_pad_nets or {}
        )
        # ``{"tracks": {index: original net}, ..., "planes": {layer_id: net}}``
        # for every primitive (and internal plane) the merge moved onto a
        # canonical net. Lets the viewer's hover say "Net: HS_SNS → +12V"
        # over copper that only became +12V because of the merge.
        self.premerge_primitive_nets: dict[str, dict[int, int]] = (
            premerge_primitive_nets or {}
        )
        if geometry is not None:
            # Seed the cached_property's slot so the lazy compute is skipped.
            # Used by altium_viewer._apply_stackup_overrides, which already
            # holds a recomputed geometry.
            self.__dict__["geometry"] = geometry

    @functools.cached_property
    def geometry(self) -> list[GeometryLayer]:
        # First access only - the heavy per-layer single-union build.
        # Callers that only need is_solveable / the solve pipeline never
        # come through here. Timed at INFO: on a big board this union
        # runs for over a minute, and it is otherwise invisible - it is
        # triggered lazily by diagnostic_summary or quicklook.
        log.debug(
            "LoadedProject.geometry: lazily building per-layer single-union "
            "geometry (first access)",
        )
        _t0 = time.monotonic()
        result = build_layer_geometries(self.extracted)
        log.info(
            "LoadedProject.geometry: per-layer single-union build took "
            "%.2fs (%d layer(s))",
            time.monotonic() - _t0, len(result),
        )
        return result

    @property
    def project_name(self) -> str:
        return self.extracted.prjpcb_path.stem

    @property
    def is_solveable(self) -> bool:
        """True if we have at least one enabled copper layer and one
        SOURCE-equivalent directive.

        Annotation errors do NOT block solving. A directive that fails to
        resolve (a mistyped net, a missing pad) is already dropped from
        ``directives`` and simply left out of the FEM - the remaining valid
        rails still solve, so one bad PDN parameter on an unrelated part
        can't blank the whole board. The dropped directives are surfaced
        (Setup → Annotation log, plus a load-time dialog) so they aren't
        missed. Only structural impossibility blocks the solve: no copper,
        or no source to drive any current.

        Reads from ``extracted`` + ``annotations`` only - no longer triggers
        the lazy geometry build (which is the entire reason geometry can be
        lazy). The previous "all layers empty" check is dropped: if the
        solve actually has no copper to work with the mesher will fail
        loudly, and producing the union just to confirm that case is
        wasteful on every solve.
        """
        if not self.extracted.enabled_copper_layer_ids():
            return False
        directives = self.annotations.directives
        # A source only makes the board solvable if it sits in a CLOSED loop
        # (its analysis group also has a sink). Counting bare sources here - as
        # this used to - passes the very common "one SOURCE, no SINK, press
        # Solve" board, which _flag_open_loop_rails then excludes, leaving
        # build_problem to seed its BFS from zero networks, drop every layer,
        # and hand pdnsolver an empty Problem (cryptic mesh failure instead of
        # the friendly format_solve_blockers dialog). Run the same open-loop
        # grouping and require ≥1 non-excluded source.
        excluded_idx, _ = _analyze_open_loop_rails(
            directives, self.extracted.nets)
        return any(
            i not in excluded_idx
            and type(d).__name__ in {"SourceSpec", "RegulatorSpec"}
            for i, d in enumerate(directives)
        )

    def diagnostic_summary(self, include_geometry: bool = True) -> str:
        """Human-readable load summary.

        ``include_geometry=False`` lists per-layer polygon counts / areas only
        if :attr:`geometry` has already been built, and never triggers the
        build itself. That build is a full per-layer union of every net, which
        runs for minutes on a big board (117 s on a 238 MB PcbDoc) - far too
        much to spend on a log line the viewer emits while it is about to
        open a stub solution anyway.
        """
        lines = [f"Loaded project: {self.project_name}"]
        if include_geometry or "geometry" in self.__dict__:
            # Touching self.geometry here triggers the lazy build.
            layer_lines = []
            for L in self.geometry:
                n = len(L.shape.geoms) if not L.shape.is_empty else 0
                area = L.shape.area if not L.shape.is_empty else 0.0
                layer_lines.append(
                    f"    id={L.layer_id:>2}  {L.name:<14}  "
                    f"{n:>4} polys  {area:>9.2f} mm^2  G={L.conductance:.3g} S"
                )
            lines.append(f"  Geometry: {len(self.geometry)} copper layer(s)")
            lines.extend(layer_lines)
        else:
            lines.append(
                f"  Geometry: {len(self.extracted.enabled_copper_layer_ids())} "
                f"enabled copper layer(s) (per-layer union not built)"
            )
        # Annotations
        lines.append(f"  Annotations: {len(self.annotations.directives)} directive(s)")
        for d in self.annotations.directives:
            lines.append(f"    {type(d).__name__:<14} {d.designator}  ({d.schdoc_name})")
        if self.annotations.warnings:
            lines.append(f"  Warnings ({len(self.annotations.warnings)}):")
            for w in self.annotations.warnings:
                lines.append(f"    ! {w}")
        if self.annotations.infos:
            lines.append(f"  Infos ({len(self.annotations.infos)}):")
            for i in self.annotations.infos:
                lines.append(f"    i {i}")
        if self.annotations.errors:
            lines.append(f"  Errors ({len(self.annotations.errors)}):")
            for e in self.annotations.errors:
                lines.append(f"    [X] {e}")
        if self.is_solveable:
            lines.append("  -> Ready to solve.")
        else:
            reasons = []
            if not self.extracted.enabled_copper_layer_ids():
                reasons.append("no enabled copper layers")
            # Annotation errors no longer block the solve (the offending
            # directives are skipped, not fatal) - see is_solveable - so they
            # are not listed as a blocker here; they appear under "Errors"
            # above.
            has_source = any(
                type(d).__name__ in {"SourceSpec", "RegulatorSpec"}
                for d in self.annotations.directives
            )
            if not has_source:
                reasons.append("no SOURCE or REGULATOR directive")
            lines.append(f"  -> Not ready to solve: {'; '.join(reasons)}.")
        return "\n".join(lines)


def solve_blocker_reasons(loaded) -> list[str]:
    """Why ``loaded`` (editor directives already applied) has nothing the
    solver can run, root cause first: no SOURCE at all, then each regulator
    and rail that can carry no current and why. Empty when
    :attr:`LoadedProject.is_solveable`."""
    if not loaded.extracted.enabled_copper_layer_ids():
        return ["The board has no enabled copper layers."]
    directives = loaded.annotations.directives
    excluded_idx, open_loop = _analyze_open_loop_rails(
        directives, getattr(loaded.extracted, "nets", None) or [],
        loaded.extracted)
    if any(i not in excluded_idx
           and type(d).__name__ in {"SourceSpec", "RegulatorSpec"}
           for i, d in enumerate(directives)):
        return []
    reasons: list[str] = []
    kinds = {type(d).__name__ for d in directives}
    if "SourceSpec" not in kinds:
        # The root cause behind every open-loop line that follows: power
        # enters a board through a SOURCE, directly or via regulators.
        if "RegulatorSpec" in kinds or "SinkSpec" in kinds:
            reasons.append(
                "There is no SOURCE anywhere on the design: power has to "
                "enter the board through a SOURCE (a connector or supply "
                "pin), directly or through regulators.")
        else:
            reasons.append("There is no SOURCE, REGULATOR or SINK yet.")
    # A regulator with no supply strands the rails it feeds: say so first -
    # after a source left out for its ideal return, which strands both.
    reasons.extend(sorted(open_loop, key=lambda m: (
        0 if m.startswith(("Source ", "A source marker")) else
        1 if m.startswith("Regulator ") else 2)))
    if not reasons:
        reasons.append("No rail has both a supply and a load.")
    return reasons


def format_solve_blockers(
    loaded: LoadedProject,
    *,
    editor_warnings: list[str] | tuple[str, ...] = (),
    max_errors: int = 15,
    max_reasons: int = 12,
) -> str:
    """Compact, actionable summary for solve-failure dialogs.

    Leads with why nothing can be solved (:func:`solve_blocker_reasons`),
    then the setup rows the solve left out (the "skipped" ones among
    ``editor_warnings``, from
    :func:`fypa.editor_directives.apply_editor_directives`), then annotation
    errors. The design's load notes (auto-bridges, 0R links, ...) are
    counted, not listed: they are on the Messages tab and are rarely why a
    solve can't run.
    """
    from fypa.cli import _LOG_FILE

    def section(title: str, entries: list[str], limit: int) -> None:
        if not entries:
            return
        lines.append(title)
        for e in entries[:limit]:
            lines.append(f"  • {e}")
        if len(entries) > limit:
            lines.append(f"  … and {len(entries) - limit} more")
        lines.append("")

    lines = ["Project is not solveable.", ""]
    section("Why nothing can be solved:", solve_blocker_reasons(loaded),
            max_reasons)
    # Only the rows the solve dropped; side notes (an SMPS gain estimate,
    # say) don't explain a refusal.
    section("Setup rows the solve left out:",
            [str(w) for w in editor_warnings
             if w and "skipped" in str(w).lower()], max_reasons)
    section("Annotation errors (these directives were left out):",
            list(loaded.annotations.errors), max_errors)
    n_notes = len(loaded.annotations.warnings)
    if n_notes:
        lines.append(
            f"{n_notes} other note{'s' if n_notes != 1 else ''} from loading "
            "the design (auto-bridges, 0 Ω links and the like) are on the "
            "Messages tab.")
        lines.append("")
    lines.append(f"Full diagnostic log: {_LOG_FILE}")
    return "\n".join(lines)


def clone_loaded_for_edit(loaded: LoadedProject) -> LoadedProject:
    """Return a copy of ``loaded`` safe for editor-directive application.

    Only ``annotations`` is copied; ``extracted`` / ``geometry`` are shared.
    """
    import copy as _copy

    new_annotations = _copy.copy(loaded.annotations)
    new_annotations.directives = list(loaded.annotations.directives)
    new_annotations.warnings = list(loaded.annotations.warnings)
    new_annotations.errors = list(loaded.annotations.errors)
    new_annotations.infos = list(getattr(loaded.annotations, "infos", []))
    new_annotations.open_loop_rails = list(
        getattr(loaded.annotations, "open_loop_rails", [])
    )
    new_annotations.unannotated_bridges = list(
        getattr(loaded.annotations, "unannotated_bridges", [])
    )
    new_annotations.connectivity_breaks = list(
        getattr(loaded.annotations, "connectivity_breaks", [])
    )
    return replace_loaded(loaded, annotations=new_annotations)


def scaled_current_sinks(loaded: LoadedProject, factor: float) -> tuple[LoadedProject, int]:
    """Create an independent operating point, changing only active SINK currents."""
    if not math.isfinite(factor) or factor < 0:
        raise ValueError("Use a nonnegative finite load factor.")
    edited = clone_loaded_for_edit(loaded)
    count = 0
    for i, sink in enumerate(edited.annotations.directives):
        if not isinstance(sink, SinkSpec) or sink.solve_excluded:
            continue
        current = sink.current * factor
        if not math.isfinite(current):
            raise ValueError("Scaled current must be finite.")
        edited.annotations.directives[i] = dataclasses.replace(sink, current=current)
        count += 1
    if not count:
        raise ValueError("No active SINK currents to scale.")
    return edited, count


_UNSET = object()


def replace_loaded(
    loaded: LoadedProject,
    *,
    extracted: ExtractedProject | None = None,
    annotations: AnnotationResult | None = None,
    geometry=_UNSET,
) -> LoadedProject:
    """Return a new :class:`LoadedProject` with the given parts swapped in
    and EVERY other field carried across from ``loaded``.

    Rebuild a LoadedProject through this, never by calling the constructor
    with a hand-picked field list: a field left out silently takes its
    empty default. Dropping ``absorbed_bridges`` that way disconnects the
    copper a low-Ω SERIES merge joined, and the solve goes near-singular
    (a stackup thickness override once turned a 9 mV drop into 45 MV).

    ``geometry`` defaults to ``loaded``'s already-built geometry when
    ``extracted`` is unchanged, and to lazy rebuild when it is replaced;
    pass a value to seed it explicitly. ``getattr`` defaults keep
    LoadedProjects unpickled from older design-info caches working.
    """
    if geometry is _UNSET:
        geometry = (loaded.__dict__.get("geometry")
                    if extracted is None else None)
    out = _new_loaded_project(loaded, extracted, annotations, geometry)
    # Plain attributes load_project sets after construction, and the
    # What-If punched vias' repour clearances (fypa.whatif_vias).
    for attr in ("variant_applied", "variant_choice", "whatif_via_cutouts",
                 "design_files"):
        if attr in loaded.__dict__:
            setattr(out, attr, loaded.__dict__[attr])
    return out


def _new_loaded_project(loaded, extracted, annotations, geometry) -> LoadedProject:
    return LoadedProject(
        extracted=loaded.extracted if extracted is None else extracted,
        annotations=loaded.annotations if annotations is None else annotations,
        geometry=geometry,
        absorbed_bridges=list(getattr(loaded, "absorbed_bridges", None) or []),
        merged_net_names=getattr(loaded, "merged_net_names", frozenset()),
        no_auto_bridge_applied=getattr(
            loaded, "no_auto_bridge_applied", frozenset()),
        auto_series_max_ohm_applied=getattr(
            loaded, "auto_series_max_ohm_applied", None),
        premerge_pad_nets=getattr(loaded, "premerge_pad_nets", None),
        premerge_primitive_nets=getattr(
            loaded, "premerge_primitive_nets", None),
    )


def _directive_terminals(d: DirectiveSpec) -> list[TerminalSpec]:
    """Return all PCB-resolved terminals of a directive, regardless of kind.

    A single-net (PDN_NET) SOURCE/SINK has no N terminal - its return is an
    ideal node, not copper - so only its P terminal is returned."""
    if isinstance(d, RegulatorSpec):
        terms = [d.out_p, d.out_n, d.in_p, d.in_n]
        for leg in getattr(d, "switch_path_legs", ()) or ():
            terms.extend((leg.p, leg.n))
        vin_p = getattr(d, "vin_sense_p", None)
        vin_n = getattr(d, "vin_sense_n", None)
        if vin_p is not None:
            terms.append(vin_p)
        if vin_n is not None:
            terms.append(vin_n)
        terms.extend(t for t in (getattr(d, "out_sense_p", None),
                                 getattr(d, "out_sense_n", None))
                     if t is not None)
        return terms
    terms = [d.p] if d.n is None else [d.p, d.n]
    terms.extend(t for t in (getattr(d, "sense_p", None),
                             getattr(d, "sense_n", None)) if t is not None)
    return terms


def _collect_active_nets(directives, extracted: ExtractedProject) -> set[int]:
    """Set of net indices that any directive's terminal touches.

    Used to restrict the FEM to rails the user actually cares about - signal
    nets without a directive don't need their own padne ``Layer`` and would
    only clutter the GUI's layer selector with hundreds of nets.
    """
    active: set[int] = set()
    for d in directives:
        for term in _directive_terminals(d):
            for pin in term.pins:
                if pin.net_index != NO_NET:
                    active.add(pin.net_index)
    return active


def _pin_coupling_resistances(
    areas_mm2: list[float],
    r_base: float,
    *,
    area_weighted: bool | None = None,
) -> list[float]:
    """Per-pin star coupling resistances for a multi-pin terminal.

    When ``area_weighted`` is False (default module flag), every pin gets
    ``r_base``. When True, ``R_i = r_base * A_mean / A_i`` so conductance
    scales with pad area. Degenerate / missing areas are replaced by the
    mean of the valid areas in the terminal; if none are valid, every pin
    keeps ``r_base`` (equal share).
    """
    if area_weighted is None:
        area_weighted = AREA_WEIGHTED_PIN_COUPLING
    n = len(areas_mm2)
    if n == 0:
        return []
    if not area_weighted or n == 1:
        return [float(r_base)] * n

    valid = [a for a in areas_mm2 if a is not None and a > 0.0]
    if not valid:
        return [float(r_base)] * n
    a_mean = sum(valid) / len(valid)
    out: list[float] = []
    for a in areas_mm2:
        ai = a if (a is not None and a > 0.0) else a_mean
        out.append(float(r_base) * (a_mean / ai))
    return out


def _pin_area_mm2(pin: TerminalPin) -> float:
    poly = pin.pad_polygon
    if poly is None or getattr(poly, "is_empty", False):
        return 0.0
    try:
        return float(poly.area)
    except Exception:
        return 0.0


def _terminal_connections(
    term: TerminalSpec,
    main_node: _pp.NodeID,
    layer_by_layer_and_net: dict[tuple[int, int], _pp.Layer],
    coupling_resistance_ohm: float | None = None,
) -> tuple[list[_pp.Connection], list[_pp.BaseLumped]]:
    """Map a :class:`TerminalSpec` to padne ``Connection`` records + any
    auxiliary coupling elements needed when the terminal has multiple pins.

    Each pin is attached to the padne ``Layer`` representing its own
    ``(physical_layer, net)`` pair - so the Connection always lands on
    same-net copper regardless of how any other net's geometry happens to
    overlap in the union-collapsed view.

    Padne requires each Connection's NodeID to map to exactly ONE mesh vertex.
    For a single-pin terminal we attach directly to ``main_node``; for
    multi-pin terminals we mint one NodeID per pin and tie each back to
    ``main_node`` through a small coupling resistor in a star topology.

    ``coupling_resistance_ohm`` defaults to :data:`COUPLING_RESISTANCE_OHM`
    (the SINK-friendly 100 mΩ default). Callers should pass
    :data:`SOURCE_COUPLING_RESISTANCE_OHM` for VOLTAGE-forcing terminals so
    high-current sources don't see a ~1 V drop per pin to their virtual
    hub.

    When :data:`AREA_WEIGHTED_PIN_COUPLING` is on, each star resistor is
    scaled inversely with that pin's pad area (see
    :func:`_pin_coupling_resistances`).

    Pins whose ``(layer, net)`` pair has no padne Layer (e.g. internal planes
    pending implementation, or a net with no extracted copper on that layer)
    are silently skipped; the caller is responsible for warning if that
    leaves the terminal empty.
    """
    if coupling_resistance_ohm is None:
        coupling_resistance_ohm = COUPLING_RESISTANCE_OHM
    valid: list[tuple[_pp.Layer, TerminalPin]] = []
    for pin in term.pins:
        layer = layer_by_layer_and_net.get((pin.layer_id, pin.net_index))
        if layer is None or layer.shape.is_empty:
            continue
        valid.append((layer, pin))

    if not valid:
        return [], []

    if len(valid) == 1:
        layer, pin = valid[0]
        return [_pp.Connection(
            layer=layer,
            point=shapely.geometry.Point(pin.point.x, pin.point.y),
            node_id=main_node,
            region=pin.pad_polygon,
        )], []

    # Areas are only consulted when weighting is on; on the default path
    # _pin_coupling_resistances discards them immediately, so computing a
    # shapely polygon area per pin of every multi-pin terminal is pure waste.
    area_weighted = AREA_WEIGHTED_PIN_COUPLING
    areas = (
        [_pin_area_mm2(pin) for _layer, pin in valid]
        if area_weighted else [0.0] * len(valid)
    )
    resistances = _pin_coupling_resistances(
        areas, coupling_resistance_ohm, area_weighted=area_weighted,
    )
    conns: list[_pp.Connection] = []
    aux: list[_pp.BaseLumped] = []
    for (layer, pin), r_pin in zip(valid, resistances):
        pin_node = _pp.NodeID()
        conns.append(_pp.Connection(
            layer=layer,
            point=shapely.geometry.Point(pin.point.x, pin.point.y),
            node_id=pin_node,
            region=pin.pad_polygon,
        ))
        aux.append(_pp.Resistor(
            a=pin_node, b=main_node, resistance=r_pin,
        ))
    return conns, aux


def _sink_pin_coupling(d) -> float:
    """Star coupling resistance for a sink's pins, in ohms.

    Defaults to the global :data:`COUPLING_RESISTANCE_OHM`, which stands in
    for the package's internal pin-to-pin resistance. That is a property of
    the *part* - a BGA's on-die supply grid and a TO-220's leadframe are
    nothing alike - so ``PDN_PIN_R`` on the schematic symbol overrides it
    per part. Left unset, behaviour is unchanged.
    """
    override = getattr(d, "pin_coupling_ohm", None)
    if override is None:
        return COUPLING_RESISTANCE_OHM
    try:
        value = float(override)
    except (TypeError, ValueError):
        return COUPLING_RESISTANCE_OHM
    if value <= 0.0:
        # A zero/negative coupling would short every pin of the terminal
        # together through an ideal wire and divide by zero in the stamp.
        log.warning(
            "%s: PDN_PIN_R=%s is not positive - using the default %.4g Ω.",
            getattr(d, "designator", "?"), override, COUPLING_RESISTANCE_OHM,
        )
        return COUPLING_RESISTANCE_OHM
    return value


def directive_label(d) -> str:
    """A directive's display label: its designator, plus ``#<channel>`` for
    an indexed multi-channel directive ("U5", "U7#1")."""
    ch_idx = getattr(d, "channel_index", None)
    return d.designator if ch_idx is None else f"{d.designator}#{ch_idx}"


def _sink_rail_name(d, nets) -> str:
    """The rail a SINK's copper-sensitivity field is shared on, per rail:
    the net its + terminal's pins are on (the first, if several) - or its -
    terminal's, when the + side is ground (a load on a negative rail)."""
    from fypa.topology.net_aliases import is_gnd_alias

    def first(term) -> str | None:
        for pin in getattr(term, "pins", ()) or ():
            idx = getattr(pin, "net_index", NO_NET)
            if idx != NO_NET and 0 <= idx < len(nets):
                return str(nets[idx].name)
        return None
    p = first(getattr(d, "p", None))
    if p and is_gnd_alias(p):
        return first(getattr(d, "n", None)) or p
    return p or "?"


def _directive_to_network(
    d: DirectiveSpec,
    layer_by_layer_and_net: dict[tuple[int, int], _pp.Layer],
    return_ref_nodes: dict[int, _pp.NodeID] | None = None,
) -> _pp.Network | None:
    """Build one padne ``Network`` per directive. Returns ``None`` if the
    directive has no connections after layer resolution.

    Multi-pin terminals contribute auxiliary coupling resistors (see
    :func:`_terminal_connections`) that are bundled into the same Network as
    the main element.

    A single-net (PDN_NET) SOURCE/SINK has only a P terminal on copper; its
    N terminal is bound to the shared ideal-return ``NodeID`` for its
    ``return_group`` (looked up in ``return_ref_nodes``). Because every
    single-net SOURCE and SINK in one group reuses the same NodeID, their
    point-to-point current loop closes - the solver merges a NodeID shared
    across networks into one system variable.
    """
    return_ref_nodes = return_ref_nodes if return_ref_nodes is not None else {}

    def _return_ref(refs: dict[int, _pp.NodeID],
                    group: int | None) -> _pp.NodeID:
        """The shared ideal-return node for a single-net group, minting a
        fresh isolated one if the group id is unknown (defensive - see the
        SourceSpec branch).

        A ``group`` of ``None`` means the directive was never stamped with a
        return group (it sits in a group that ``_validate_directive_groups``
        errored on). Because annotation errors no longer block solving, two
        *unrelated* errored rails would otherwise both look up key ``None`` and
        get wired to the *same* ideal 0 Ω return node - closing a phantom
        current loop between rails that share no copper. Mint a fresh isolated
        node per un-stamped directive instead of caching under ``None``.
        """
        if group is None:
            return _pp.NodeID()
        node = refs.get(group)
        if node is None:
            node = _pp.NodeID()
            refs[group] = node
        return node
    def _gather(*term_node_coupling_quads):
        all_conns: list[_pp.Connection] = []
        all_aux: list[_pp.BaseLumped] = []
        for term, node, coupling, term_name in term_node_coupling_quads:
            c, a = _terminal_connections(
                term, node, layer_by_layer_and_net,
                coupling_resistance_ohm=coupling,
            )
            # A terminal that HAS pins but resolved to zero connections leaves
            # its element node dangling (a CurrentSource driving nothing, or a
            # VoltageSource half-open) - the solver least-squares it into a
            # wrong answer, or the dead-terminal filter silently drops the
            # element and loses its current. Warn per-terminal (the caller
            # previously only warned when BOTH terminals were empty). Common on
            # fragmented ground nets, exactly when FYPA is run.
            if term.pins and not c:
                log.warning(
                    "%s %s: terminal %s has %d pin(s) but none landed on "
                    "extracted copper (net/layer with no mesh) - the element's "
                    "%s node is left unconnected and its contribution may be "
                    "dropped or mis-solved. Check the net has copper on the "
                    "pins' layer.",
                    type(d).__name__, getattr(d, "designator", "?"),
                    term_name, len(term.pins), term_name,
                )
            all_conns.extend(c)
            all_aux.extend(a)
        return all_conns, all_aux

    # Per-terminal coupling-resistance policy:
    # * SOURCE P/N and REGULATOR OUT_P/OUT_N are VOLTAGE-forcing - the
    #   element constrains pin potentials directly, so the star-coupling
    #   resistor exists only to satisfy padne's "one mesh vertex per
    #   NodeID" rule. It must be tiny so high-current sources don't see a
    #   spurious V = I·R drop at each pin (1 V at 10 A × 100 mΩ is what
    #   dragged the user's +1 V source pads to 0 V).
    # * SINK P/N stay on the 100 mΩ default - that value models real
    #   package internal pin-to-pin resistance AND suppresses the
    #   "equalising-current" pathology that small couplings cause when a
    #   sink's pads sit on copper with natural IR drops.
    # * SERIES P/N use the negligible SOURCE coupling. The element's own
    #   resistance already models the part, and a multi-pin terminal is
    #   common (a FET's 3-4 source pins vs one drain tab): at 100 mΩ per pin
    #   a 3-pin side added ~33 mΩ in series - 1.1 V at 33 A across a
    #   0.75 mΩ FET. The pins of one terminal share a die / leadframe, so
    #   tying them together through ~0 Ω is the physical model.
    # * REGULATOR sense pair (in_p/in_n) carries no current - leave on the
    #   default; the value doesn't matter numerically.
    def _sense_nodes(term_p, term_n):
        """Nodes + gather entries for a remote-sense pair (``None`` = sense
        locally). A sense line carries no current, so its pins keep the
        default star coupling."""
        nodes, entries = [], []
        for term, name in ((term_p, "SENSE_P"), (term_n, "SENSE_N")):
            if term is None or not term.pins:
                nodes.append(None)
                continue
            node = _pp.NodeID()
            nodes.append(node)
            entries.append((term, node, COUPLING_RESISTANCE_OHM, name))
        return nodes[0], nodes[1], entries

    if isinstance(d, SourceSpec):
        node_p = _pp.NodeID()
        sense_p, sense_n, sense_entries = _sense_nodes(
            getattr(d, "sense_p", None), getattr(d, "sense_n", None))
        if d.n is None:
            # Single-net: N terminal is the group's shared ideal-return node.
            # ``return_group`` is always set for a single-net directive that
            # reaches a solve (the parser stamps it; an unstamped one only
            # exists in an errored group that blocks the solve) - fall back
            # to a fresh node defensively rather than risk a KeyError.
            node_n = _return_ref(return_ref_nodes, d.return_group)
            element: _pp.BaseLumped = _pp.VoltageSource(
                p=node_p, n=node_n, voltage=d.voltage,
                sense_p=sense_p, sense_n=sense_n)
            conns, aux = _gather(
                (d.p, node_p, SOURCE_COUPLING_RESISTANCE_OHM, "P"),
                *sense_entries,
            )
        else:
            node_n = _pp.NodeID()
            element = _pp.VoltageSource(p=node_p, n=node_n, voltage=d.voltage,
                                        sense_p=sense_p, sense_n=sense_n)
            conns, aux = _gather(
                (d.p, node_p, SOURCE_COUPLING_RESISTANCE_OHM, "P"),
                (d.n, node_n, SOURCE_COUPLING_RESISTANCE_OHM, "N"),
                *sense_entries,
            )
    elif isinstance(d, SinkSpec):
        node_f = _pp.NodeID()
        if d.n is None:
            node_t = _return_ref(return_ref_nodes, d.return_group)
            element = _pp.CurrentSource(f=node_f, t=node_t, current=d.current)
            conns, aux = _gather(
                (d.p, node_f, _sink_pin_coupling(d), "P"),
            )
        else:
            node_t = _pp.NodeID()
            element = _pp.CurrentSource(f=node_f, t=node_t, current=d.current)
            conns, aux = _gather(
                (d.p, node_f, _sink_pin_coupling(d), "P"),
                (d.n, node_t, _sink_pin_coupling(d), "N"),
            )
    elif isinstance(d, ResistorSpec):
        node_a, node_b = _pp.NodeID(), _pp.NodeID()
        element = _pp.Resistor(a=node_a, b=node_b, resistance=d.resistance,
                               heat_source=True)
        conns, aux = _gather(
            (d.p, node_a, SOURCE_COUPLING_RESISTANCE_OHM, "P"),
            (d.n, node_b, SOURCE_COUPLING_RESISTANCE_OHM, "N"),
        )
        if getattr(d, "forward_v", None):
            # A conducting diode, I = (Va - Vb - Vf) / R: the resistor plus Vf / R
            # carried back from N to P, with no new solver element.
            aux.append(_pp.CurrentSource(f=node_b, t=node_a,
                                         current=_diode_curve.stamp_current(d)))
    elif isinstance(d, RegulatorSpec):
        node_vp, node_vn = _pp.NodeID(), _pp.NodeID()
        node_sf, node_st = _pp.NodeID(), _pp.NodeID()
        # Switch legs (external-FET LS FETs, a non-synchronous buck's
        # freewheel diode): one NodeID pair per SwitchPathLeg, current
        # coupled to the regulator's i_v with PWM compensation in the stamp.
        switch_leg_nodes: list[tuple[_pp.NodeID, _pp.NodeID, float]] = []
        leg_terminals: list[tuple] = []
        for leg in getattr(d, "switch_path_legs", ()) or ():
            # Zero-coeff legs are kept so the element's leg list stays index-
            # aligned with the spec's across an adaptive-gain retune; the
            # solver stamp skips them.
            node_f, node_t = _pp.NodeID(), _pp.NodeID()
            switch_leg_nodes.append((node_f, node_t, float(leg.coeff)))
            # Current flows leg.p → f → t → leg.n, so the two couplings are
            # in series: each carries half the part's resistance, or the whole
            # RDSon would be counted twice.
            r_coup = (
                float(leg.resistance) / 2.0
                if leg.resistance and leg.resistance > 0
                else COUPLING_RESISTANCE_OHM
            )
            leg_terminals.append((leg.p, node_f, r_coup, f"LS_{leg.kind}_P"))
            leg_terminals.append((leg.n, node_t, r_coup, f"LS_{leg.kind}_N"))
        # An external-FET stage relocates the cut onto the part that carries
        # the full output current, so the element spans a conductor and its
        # input draws i_v. The conversion ratio lives in the switch legs.
        # A non-synchronous buck's element carries only the switch pins'
        # share of the output current; see regulator_input_gain.
        cut_r = getattr(d, "cut_resistance", None)
        sense_p, sense_n, sense_entries = _sense_nodes(
            getattr(d, "out_sense_p", None), getattr(d, "out_sense_n", None))
        element = _pp.VoltageRegulator(
            v_p=node_vp, v_n=node_vn, s_f=node_sf, s_t=node_st,
            voltage=d.voltage, gain=d.gain,
            input_gain=regulator_input_gain(d),
            switch_legs=tuple(switch_leg_nodes),
            share=float(getattr(d, "phase_share", 1.0) or 1.0),
            sense_p=sense_p, sense_n=sense_n,
        )
        # The cut part's own series resistance (inductor DCR, or RDSon for a
        # boost's high-side FET) sits on the input-side coupling, where the
        # element draws i_v - the current that part really carries.
        in_coup = COUPLING_RESISTANCE_OHM
        if cut_r is not None and cut_r > 0:
            in_coup = float(cut_r)
        conns, aux = _gather(
            (d.out_p, node_vp, SOURCE_COUPLING_RESISTANCE_OHM, "OUT_P"),
            (d.out_n, node_vn, SOURCE_COUPLING_RESISTANCE_OHM, "OUT_N"),
            (d.in_p, node_sf, in_coup, "IN_P"),
            (d.in_n, node_st, COUPLING_RESISTANCE_OHM, "IN_N"),
            *leg_terminals,
            *sense_entries,
        )
        network_elements: list[_pp.BaseLumped] = [element]
        if d.quiescent_current > 0:
            network_elements.append(_pp.CurrentSource(
                f=node_sf, t=node_st, current=d.quiescent_current,
            ))
        if not conns:
            return None
        network_elements[0] = _drop_unlanded_sense(element, conns, aux, d)
        return _pp.Network(connections=conns, elements=[*network_elements, *aux])
    else:
        raise TypeError(f"Unknown directive type: {type(d).__name__}")

    if not conns:
        return None
    if isinstance(element, _pp.VoltageSource):
        element = _drop_unlanded_sense(element, conns, aux, d)
    return _pp.Network(connections=conns, elements=[element, *aux])


def _drop_unlanded_sense(element, conns, aux, d):
    """A remote-sense node whose pads landed on no copper would float - the
    constraint row would then reference an unconstrained variable and the
    system would go singular. Fall back to local sense for that side, and
    say so."""
    if not getattr(element, "has_remote_sense", False):
        return element
    landed = {c.node_id for c in conns}
    for e in aux:
        landed.update(getattr(e, "terminals", ()))
    changes = {}
    for attr in ("sense_p", "sense_n"):
        node = getattr(element, attr)
        if node is not None and node not in landed:
            changes[attr] = None
            log.warning(
                "%s %s: remote-sense %s pads are not on meshed copper - "
                "sensing that side locally at the output pins instead.",
                type(d).__name__, getattr(d, "designator", "?"),
                "+" if attr == "sense_p" else "−")
    return dataclasses.replace(element, **changes) if changes else element


def _layer_z_centers_mm(
    extracted: ExtractedProject,
    enabled_layers: list[int],
) -> dict[int, float]:
    """Return ``{layer_id: z_center_mm}`` for every enabled copper layer.

    Z origin is the top surface of the topmost enabled copper layer; z grows
    downward through the stack. The z-coordinate returned is the *centre* of
    each copper layer (i.e. top surface + 0.5 * copper_thickness), so the
    distance between two layer centres is the natural barrel-segment length
    for a via bridging them.

    Returns an empty dict when the stackup has no enabled rows - callers
    treat that as "no z data available" and fall back to a constant R.
    """
    by_id = {s.layer_id: s for s in extracted.stackup}
    z = 0.0
    out: dict[int, float] = {}
    for i, lid in enumerate(enabled_layers):
        s = by_id.get(lid)
        if s is None:
            continue
        t_cu = float(s.copper_thickness_mm)
        out[lid] = z + 0.5 * t_cu
        # Advance to the top of the next copper layer: full copper + dielectric
        # below this one. Dielectric is only present between copper layers, so
        # skip it on the last entry.
        if i + 1 < len(enabled_layers):
            z += t_cu + float(s.dielectric_thickness_mm)
    return out


def _barrel_segment_resistance_ohm(
    drill_diameter_mm: float,
    hop_length_mm: float,
    plating_thickness_mm: float,
    *,
    conductive_fill_resistivity_ohm_mm: float | None = None,
) -> float:
    """DC resistance of one plated-barrel segment.

    Models the barrel as a hollow copper cylinder: outer radius == drill / 2,
    inner radius == outer - plating thickness. If plating fills the hole
    (e.g. the drill is smaller than 2 * plating, as with via-in-pad fills)
    the barrel collapses to a solid copper rod.

    When ``conductive_fill_resistivity_ohm_mm`` is supplied, the unplated
    inner void is modelled as a *second* conducting cylinder (the fill rod)
    in parallel with the plated wall - see IPC-4761 types V / VIa / VIb /
    VII with a copper- or silver-paste material. The two resistances are
    combined as ``1/R = 1/R_wall + 1/R_fill``, and the segment record's
    effective R reflects the shunt.

    Falls back to :data:`FALLBACK_VIA_RESISTANCE_OHM` when geometry is missing
    or degenerate, so a missing drill size never produces a divide-by-zero or
    an unrealistic 0 Ω short. Each fallback is counted and reported by
    :func:`_coupling_networks` at INFO - a silently substituted 1 mΩ on a
    high-current via is exactly the kind of error a user cannot spot in the
    result.
    """
    if drill_diameter_mm <= 0.0 or hop_length_mm <= 0.0:
        return FALLBACK_VIA_RESISTANCE_OHM
    r_outer = 0.5 * drill_diameter_mm
    r_inner = r_outer - max(plating_thickness_mm, 0.0)
    if r_inner <= 0.0:
        # Plating closes the barrel - solid copper rod, no separate fill
        # element (there's no void left to fill).
        area_mm2 = math.pi * r_outer * r_outer
        if area_mm2 <= 0.0:
            return FALLBACK_VIA_RESISTANCE_OHM
        return COPPER_RESISTIVITY_OHM_MM * hop_length_mm / area_mm2
    wall_area_mm2 = math.pi * (r_outer * r_outer - r_inner * r_inner)
    if wall_area_mm2 <= 0.0:
        return FALLBACK_VIA_RESISTANCE_OHM
    r_wall = COPPER_RESISTIVITY_OHM_MM * hop_length_mm / wall_area_mm2
    if (conductive_fill_resistivity_ohm_mm is None
            or conductive_fill_resistivity_ohm_mm <= 0.0):
        return r_wall
    # Parallel shunt: solid rod of fill material inside the wall.
    fill_area_mm2 = math.pi * r_inner * r_inner
    if fill_area_mm2 <= 0.0:
        return r_wall
    r_fill = (
        conductive_fill_resistivity_ohm_mm * hop_length_mm / fill_area_mm2
    )
    if r_fill <= 0.0:
        return r_wall
    return (r_wall * r_fill) / (r_wall + r_fill)


# IPC-4761 via-protection enum values that include a barrel FILL operation
# (the unplated centre void is back-filled with paste or copper). Tenting,
# covering, plugging, and capping leave the conductive cross-section of the
# barrel unchanged and so do NOT trigger the fill-aware resistance branch.
#
# Values mirror ``altium_monkey.PcbIpc4761ViaType``:
#   9 = TYPE_5_FILLING, 10/11 = TYPE_6A/B_FILLING_AND_COVERING,
#   12 = TYPE_7_FILLING_AND_CAPPING.
# NB value 5 is TYPE_3A_PLUGGING (not filling) - plugging seals the hole for
# soldermask/tenting and does not add a conducting rod inside the barrel, so
# it is deliberately excluded (the loader's own label table maps 5→"IIIa
# plug"). Including it gave conductive-keyword-plugged vias a spurious
# full-length parallel fill shunt.
_IPC4761_FILL_TYPES: frozenset[int] = frozenset({9, 10, 11, 12})


# Substrings (case-insensitive) that classify an IPC-4761 fill material as
# electrically conductive. Altium stores the material as free text on the
# via_structure FILLING row; common values include "Copper", "Cu",
# "Silver Epoxy", "Ag-loaded", "Conductive Paste". Non-conductive epoxies
# and polymers (e.g. "Polymer", "Resin", "Epoxy", "Non-Conductive") do not
# match and so do not change the resistance.
_CONDUCTIVE_MATERIAL_KEYWORDS: tuple[str, ...] = (
    "conductive",
    "copper",
    "silver",
    " cu",   # leading space avoids matching "Cuprate", "Cure", etc.
    "cu ",
    " ag",
    "ag ",
    "ag-",
    "ag/",
    "cu/",
    "cu-",
)


def _is_conductive_fill(ipc4761_via_type: int, fill_material: str) -> bool:
    """Return True iff this via is IPC-4761 filled AND the fill material's
    name implies electrical conductivity.

    A non-conductive (epoxy / polymer) fill leaves the plated wall as the
    sole DC current path, so the resistance model is unchanged. A conductive
    (copper / silver paste / copper-filled) fill adds a parallel rod down
    the centre of the via, lowering the effective hop resistance.
    """
    if int(ipc4761_via_type) not in _IPC4761_FILL_TYPES:
        return False
    if not fill_material:
        # Filled but unspecified material - conservative default: treat as
        # non-conductive (epoxy is the much more common case). The user can
        # override per-board by editing the IPC-4761 row in Altium.
        return False
    mat = f" {fill_material.lower().strip()} "
    if "non-conductive" in mat or "nonconductive" in mat:
        return False
    return any(kw in mat for kw in _CONDUCTIVE_MATERIAL_KEYWORDS)


def _resolve_conductive_fill(
    ipc4761_via_type: int, fill_material: str, mode: str | None = None,
) -> bool:
    """Decide whether one via is treated as conductively filled, honouring
    the Settings-tab override ``mode``.

    ``"all"`` / ``"none"`` force the answer regardless of the design's
    IPC-4761 metadata; ``"auto"`` (the default) falls back to the per-via
    :func:`_is_conductive_fill` heuristic. ``mode=None`` reads the current
    module-level :data:`CONDUCTIVE_FILL_MODE` so callers that omit it pick
    up a monkey-patched Settings-tab value (Re-run Solver path)."""
    if mode is None:
        mode = CONDUCTIVE_FILL_MODE
    if mode == "all":
        return True
    if mode == "none":
        return False
    return _is_conductive_fill(ipc4761_via_type, fill_material)


# Friendly IPC-4761 type labels for display. Falls back to "Type {n}" /
# "-" for unknown / NONE values. Kept here so the viewer's Vias tab and
# any other surface can share the exact same strings.
_IPC4761_TYPE_LABELS: dict[int, str] = {
    0:  "-",                              # NONE / unprotected
    1:  "Ia (tent, top)",
    2:  "Ib (tent, both)",
    3:  "IIa (tent + cover, top)",
    4:  "IIb (tent + cover, both)",
    5:  "IIIa (plug, top)",
    6:  "IIIb (plug, both)",
    7:  "IVa (plug + cover, top)",
    8:  "IVb (plug + cover, both)",
    9:  "V (fill)",
    10: "VIa (fill + cover, top)",
    11: "VIb (fill + cover, both)",
    12: "VII (fill + cap)",
}


def ipc4761_label(ipc4761_via_type: int, fill_material: str = "") -> str:
    """Human-readable IPC-4761 protection label for one via, optionally
    enriched with the fill material when present (e.g. "V (fill) · Copper").
    """
    base = _IPC4761_TYPE_LABELS.get(int(ipc4761_via_type),
                                     f"Type {int(ipc4761_via_type)}")
    if int(ipc4761_via_type) in _IPC4761_FILL_TYPES and fill_material:
        return f"{base} · {fill_material}"
    return base


@dataclass(frozen=True, slots=True)
class _ViaSite:
    """One via or through-hole pad treated as an inter-layer coupling site."""
    x_mm: float
    y_mm: float
    span: tuple[int, ...]        # enabled layer ids the barrel physically reaches
    net_index: int
    drill_diameter_mm: float     # 0.0 if unknown (triggers fallback R)
    # IPC-4761 metadata; only ``ipc4761_via_type`` and ``fill_material`` drive
    # the resistance model, the rest is passthrough for the viewer.
    ipc4761_via_type: int = 0
    fill_material: str = ""
    # One of VIA_KINDS; picks the plating thickness (see _plating_for_kind).
    kind: str = "through"


_NetPieces = dict[int, list[tuple[int, int, shapely.geometry.Polygon]]]


def _copper_pieces_by_net(layers: dict[tuple[int, int], _pp.Layer]) -> _NetPieces:
    """Index (layer, piece number, polygon) in the solver's layer order."""
    pieces: _NetPieces = {}
    for (lid, net), layer in layers.items():
        if layer.geoms:
            group = pieces.setdefault(net, [])
            group.extend((lid, i, piece) for i, piece in enumerate(layer.geoms))
    return pieces


@dataclass(slots=True)
class _ViaContacts:
    points: np.ndarray
    regions: np.ndarray
    landed: list[list[int] | None]
    missing: int
    outside: int
    # Per-net (piece index, global site index) pairs, before span filtering.
    piece_hits: dict[int, tuple[np.ndarray, np.ndarray]]


def _via_site_contacts(sites: list[_ViaSite], pieces_by_net: _NetPieces) -> _ViaContacts:
    """Query each copper piece once for coupling and connectivity checks.

    Index the points on each net and query with its polygons. This prepares
    each large outline once for the whole batch. A point on an edge counts.
    The electrical network uses exact coordinates in the physical span.
    The connectivity diagnostic separately deduplicates XYs to a micron.
    """
    by_net: dict[int, list[int]] = {}
    for i, site in enumerate(sites):
        if site.net_index != NO_NET:
            by_net.setdefault(site.net_index, []).append(i)
    xy = np.asarray([(s.x_mm, s.y_mm) for s in sites], dtype=np.float64)
    points = shapely.points(xy.reshape(-1, 2))
    landed: list[list[int] | None] = [None] * len(sites)
    piece_hits: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    missing = outside = 0
    for net, members in by_net.items():
        pieces = pieces_by_net.get(net)
        if not pieces:
            missing += len(members)
            continue
        tree = shapely.strtree.STRtree(points[members])
        pi, cols = tree.query([p for _, _, p in pieces], predicate="intersects")
        piece_hits[net] = (pi, np.asarray(members)[cols])
        # A via may touch several pieces on a single layer. Test each piece
        # independently so even overlapping outlines count as one contact.
        row = {lid: i for i, lid in enumerate(dict.fromkeys(lid for lid, _, _ in pieces))}
        piece_rows = np.fromiter((row[lid] for lid, _, _ in pieces),
                                 dtype=np.intp, count=len(pieces))
        hits = np.zeros((len(row), len(members)), dtype=bool)
        hits[piece_rows[pi], cols] = True
        by_layer = dict(zip(row, hits, strict=True))
        for col, i in enumerate(members):
            span = sites[i].span
            lids = [lid for lid in span if lid in by_layer and by_layer[lid][col]]
            if len(lids) >= 2:
                landed[i] = lids
            elif any(lid in by_layer for lid in span):
                outside += 1
            else:
                missing += 1

    # Only reached sites need drill patches. Reuse the exact Point objects
    # already used for coverage. A missing drill keeps the point contact.
    regions = np.full(len(sites), None, dtype=object)
    drilled = [i for i, lids in enumerate(landed)
               if lids is not None and sites[i].drill_diameter_mm > 0.0]
    if drilled:
        radii = np.asarray([0.5 * sites[i].drill_diameter_mm for i in drilled])
        regions[drilled] = shapely.buffer(points[drilled], radii, quad_segs=8)
    return _ViaContacts(points, regions, landed, missing, outside, piece_hits)


def _coupling_networks(
    sites: list[_ViaSite],
    layer_by_layer_and_net: dict[tuple[int, int], _pp.Layer],
    layer_z_mm: dict[int, float],
    plating_thickness_mm: float | None = None,
    conductive_fill_resistivity_ohm_mm: float | None = None,
    conductive_fill_mode: str | None = None,
    *,
    site_contacts: _ViaContacts | None = None,
) -> tuple[list[_pp.Network], list[dict]]:
    """Build small-Resistor networks coupling adjacent enabled copper layers
    at each through-hole / via location.

    For each site we keep only the layers in its physical span where the via's
    nominal net actually has copper, then chain a Resistor between each
    consecutive pair. The per-hop resistance is computed from the via's drill
    diameter, the standard plating thickness, and the z-distance between the
    two copper-layer centres - so a hop that crosses a thicker dielectric
    (or skips an intervening unconnected layer) gets a proportionally larger
    R, and a narrower drill gets a larger R for the same hop.

    Returns ``(networks, segment_records)``. Each entry in ``segment_records``
    describes one inserted resistor (site coordinates, layer pair, length, R)
    so :func:`build_solve_metadata` can ship it to the viewer for accurate
    per-segment current / power analysis.

    Sites whose net is :data:`NO_NET` or whose nominal net has copper on fewer
    than two layers in the span are skipped (no element inserted).
    """
    # Read the defaults *now* so callers that omit them pick up any monkey-
    # patched module value (Settings tab → Re-run Solver path). Plating is
    # per via kind unless the caller pins one value for every via.
    plating_override = plating_thickness_mm
    if conductive_fill_resistivity_ohm_mm is None:
        conductive_fill_resistivity_ohm_mm = CONDUCTIVE_FILL_RESISTIVITY_OHM_MM
    if conductive_fill_mode is None:
        conductive_fill_mode = CONDUCTIVE_FILL_MODE
    networks: list[_pp.Network] = []
    segment_records: list[dict] = []
    skipped_unknown_net = 0
    # Hops that fell back to the fixed resistance instead of the
    # physical barrel model - reported at INFO below.
    fallback_hops = 0
    fallback_no_drill = 0
    fallback_no_z = 0
    if site_contacts is None:
        site_contacts = _via_site_contacts(sites, _copper_pieces_by_net(layer_by_layer_and_net))
    skipped_missing_layer = site_contacts.missing
    skipped_xy_outside_copper = site_contacts.outside
    for site, pt, drill_region, layers_for_net in zip(
            sites, site_contacts.points, site_contacts.regions, site_contacts.landed, strict=True):
        if site.net_index == NO_NET:
            skipped_unknown_net += 1
            continue
        if layers_for_net is None:
            continue
        is_conductive_fill = _resolve_conductive_fill(
            site.ipc4761_via_type, site.fill_material, conductive_fill_mode,
        )
        fill_rho = (
            conductive_fill_resistivity_ohm_mm if is_conductive_fill else None
        )
        # The hop lands on the drill circle on each layer, not on a point at
        # the centre. A point contact adds a spurious log-singular spreading
        # resistance (~+80% on a 0.3 mm via into a plane) that grows as the
        # mesh is refined. No drill size → keep the point contact (the hop is
        # on the fallback R anyway).
        plating_mm = (plating_override if plating_override is not None
                      else _plating_for_kind(site.kind))
        # A plain via is a thin wall round a hole: its current enters evenly
        # round the circle, which does not short current going past. A
        # barrel that is solid (a pin soldered in, a conductive fill, plated
        # shut) does short it, and holds the circle at one potential.
        hollow = (site.kind != "pth" and not is_conductive_fill
                  and site.drill_diameter_mm > 2.0 * plating_mm)
        for lid_a, lid_b in zip(layers_for_net, layers_for_net[1:]):
            la = layer_by_layer_and_net[(lid_a, site.net_index)]
            lb = layer_by_layer_and_net[(lid_b, site.net_index)]
            z_a = layer_z_mm.get(lid_a)
            z_b = layer_z_mm.get(lid_b)
            if z_a is None or z_b is None:
                hop_length_mm = 0.0   # forces fallback
            else:
                hop_length_mm = abs(z_b - z_a)
            r_hop = _barrel_segment_resistance_ohm(
                site.drill_diameter_mm, hop_length_mm, plating_mm,
                conductive_fill_resistivity_ohm_mm=fill_rho,
            )
            if r_hop == FALLBACK_VIA_RESISTANCE_OHM:
                fallback_hops += 1
                if site.drill_diameter_mm <= 0.0:
                    fallback_no_drill += 1
                elif hop_length_mm <= 0.0:
                    fallback_no_z += 1
            node_a, node_b = _pp.NodeID(), _pp.NodeID()
            element = _pp.Resistor(a=node_a, b=node_b, resistance=r_hop,
                                   heat_source=True)
            conns = [
                _pp.Connection(layer=la, point=pt, node_id=node_a,
                               region=drill_region, barrel=True, hollow=hollow),
                _pp.Connection(layer=lb, point=pt, node_id=node_b,
                               region=drill_region, barrel=True, hollow=hollow),
            ]
            networks.append(_pp.Network(connections=conns, elements=[element]))
            segment_records.append({
                "x_mm": site.x_mm,
                "y_mm": site.y_mm,
                "net_index": site.net_index,
                "layer_a": lid_a,
                "layer_b": lid_b,
                "hop_length_mm": hop_length_mm,
                "drill_diameter_mm": site.drill_diameter_mm,
                "resistance_ohm": r_hop,
                "is_conductive_fill": is_conductive_fill,
                "via_kind": site.kind,
                "plating_mm": plating_mm,
            })

    if fallback_hops:
        # INFO, not DEBUG: a substituted fixed resistance on a high-current via
        # silently changes the answer, and the user has no way to spot it in
        # the result. The Vias tab shows the same value per hop.
        detail = []
        if fallback_no_drill:
            detail.append(f"{fallback_no_drill} with no drill size")
        if fallback_no_z:
            detail.append(f"{fallback_no_z} with no stackup z-data")
        log.info(
            "Used the fallback via resistance (%.4g Ω) on %d via hop(s)%s. "
            "These hops are NOT physically modelled - set the drill size in "
            "Altium, or the layer thicknesses in Settings > Stackup, for a "
            "correct barrel resistance.",
            FALLBACK_VIA_RESISTANCE_OHM, fallback_hops,
            f" ({', '.join(detail)})" if detail else "",
        )
    if skipped_unknown_net:
        log.debug("Skipped %d via/TH-pad coupling site(s) with no net assignment.",
                  skipped_unknown_net)
    if skipped_missing_layer:
        log.debug("Skipped %d via/TH-pad coupling site(s) where the via's net "
                  "has no extracted copper on at least 2 layers.",
                  skipped_missing_layer)
    if skipped_xy_outside_copper:
        log.debug("Skipped %d via/TH-pad coupling site(s) where fewer than 2 "
                  "layers' net copper actually covered the via xy "
                  "(others were dropped to avoid phantom Steiner couplings).",
                  skipped_xy_outside_copper)
    return networks, segment_records


def _via_through_holes(
    extracted: ExtractedProject,
    enabled_layers: list[int],
) -> list[_ViaSite]:
    """Collect every via + every through-hole pad as a coupling site.

    Vias use their declared layer_start / layer_end span and their stored
    drill diameter. Through-hole pads are assumed to span every enabled
    copper layer (Altium pads don't carry an explicit blind/buried span).
    Pads with a 0.0 hole size still report span info - they get the fallback
    resistance per hop because the annulus cross-section is undefined.
    """
    sites: list[_ViaSite] = []
    for v in extracted.vias:
        span = _via_pad_layer_span(v.layer_start, v.layer_end, enabled_layers)
        if len(span) >= 2:
            sites.append(_ViaSite(
                x_mm=v.center.x, y_mm=v.center.y,
                span=tuple(span), net_index=v.net_index,
                drill_diameter_mm=float(v.hole_diameter_mm),
                ipc4761_via_type=int(getattr(v, "ipc4761_via_type", 0) or 0),
                fill_material=str(getattr(v, "fill_material", "") or ""),
                kind=_classify_via(v.layer_start, v.layer_end, span,
                                   enabled_layers, float(v.hole_diameter_mm)),
            ))
    for p in extracted.pads:
        if not p.is_through_hole:
            continue
        # A non-plated through-hole (NPTH mounting / mechanical hole) has no
        # plated barrel, so it can't carry current between layers - adding a
        # coupling resistor chain would be a phantom conductor. A netted NPTH
        # (e.g. a chassis-GND mounting hole) keeps its per-layer copper annulus
        # but must NOT stitch the layers together. (The metadata path already
        # gates on is_plated.)
        if not getattr(p, "is_plated", True):
            continue
        # Through-hole pads carry no IPC-4761 fill metadata in Altium -
        # the IPC-4761 protection table is a via-only concept.
        sites.append(_ViaSite(
            x_mm=p.center.x, y_mm=p.center.y,
            span=tuple(enabled_layers), net_index=p.net_index,
            drill_diameter_mm=float(p.hole_mm),
            kind="pth",
        ))
    return sites


def _build_stub_record(piece, layer_id: int, net_name: str) -> dict | None:
    """Turn one stub Polygon into the dict the viewer consumes.

    Stores exterior + holes as ``(N, 2) float32`` numpy arrays (much
    smaller pickle than nested Python lists, faster to upload to the GL
    stub-fill batch) and pre-triangulates the polygon via the ``triangle``
    library so the viewer never has to call out to ``triangle`` on its
    own. Falls back to leaving the triangulation absent if the constrained
    Delaunay fails - the viewer's lazy path will then retry.

    Returns ``None`` for degenerate pieces (no exterior or <3 vertices).
    """
    if not isinstance(piece, shapely.geometry.Polygon) or piece.is_empty:
        return None
    # GEOS LinearRings are closed. Leave out the repeated last vertex so
    # Triangle sees one segment per vertex, including each closing edge.
    rings = shapely.get_rings(piece)
    lengths = shapely.get_num_coordinates(rings)
    if not len(lengths) or lengths[0] < 4:
        return None
    coords = shapely.get_coordinates(rings)
    parts = []
    start = 0
    for end in np.cumsum(lengths).tolist():
        if end - start >= 4:
            parts.append(coords[start:end - 1])
        start = end
    record: dict = {
        "layer_id": int(layer_id),
        "net": net_name,
        "exterior": parts[0].astype(np.float32),
        "holes": [ring.astype(np.float32) for ring in parts[1:]],
    }

    # Keep double precision until after triangulation, just as the FEM does.
    try:
        import triangle as _tri
        from fypa._pour_repair import is_valid
        verts = np.concatenate(parts) if len(parts) > 1 else parts[0]
        if len(np.unique(verts, axis=0)) < len(verts) or not is_valid(piece):
            # Triangle ends the whole program on such copper. The viewer
            # repairs it before it fills it.
            raise ValueError("the outline touches itself")
        segs = np.empty((len(verts), 2), dtype=np.int32)
        segs[:, 0] = np.arange(len(verts))
        segs[:, 1] = segs[:, 0] + 1
        start = 0
        for ring in parts:
            end = start + len(ring)
            segs[end - 1, 1] = start
            start = end
        tri_input = {"vertices": verts, "segments": segs}
        if len(parts) > 1:
            holes = rings[1:][lengths[1:] >= 4]
            try:
                points = shapely.point_on_surface(shapely.polygons(holes))
                tri_input["holes"] = shapely.get_coordinates(points)
            except Exception:
                # Isolate bad holes. Preserve the other markers if one fails.
                markers = []
                for ring in parts[1:]:
                    try:
                        hp = shapely.geometry.Polygon(ring).representative_point()
                        markers.append((float(hp.x), float(hp.y)))
                    except Exception as exc:
                        log.debug("stub hole-marker synthesis failed (net %s, layer "
                                  "%s): %s", net_name, layer_id, exc)
                if markers:
                    tri_input["holes"] = markers
        out = _tri.triangulate(tri_input, "pQ")
        v_arr = np.asarray(out.get("vertices", []), dtype=np.float32)
        t_arr = np.asarray(out.get("triangles", []), dtype=np.int32)
        if v_arr.size and t_arr.size:
            # Flat (N*3, 2) GL_TRIANGLES vertex soup - matches the buffer
            # layout the GL stub batch expects directly.
            record["triangles_xy"] = v_arr[t_arr.ravel()].astype(
                np.float32, copy=False,
            )
    except Exception as exc:
        # Triangle library unhappy with this polygon - viewer will retry
        # lazily and degrade to its own fallback.
        log.debug("stub pre-triangulation failed (net %s, layer %s): %s",
                  net_name, layer_id, exc)
    return record


def _primitive_visible_layer_ids(
    prim_layer_id: int,
    net_index: int,
    enabled: list[int],
    plane_layer_ids: set[int],
) -> list[int]:
    """Physical copper layer ids a primitive is selectable on in the viewer.

    Multilayer (layer 74) primitives with an assigned net fan out to every
    enabled signal layer, matching :func:`fypa.altium_geometry._distribute_to_layers`.
    """
    if _is_multilayer_copper(prim_layer_id, net_index):
        return [lid for lid in enabled if lid not in plane_layer_ids]
    return [int(prim_layer_id)]


def _build_all_copper_records(
    per_net_layers: list[GeometryLayer] | None,
    net_name_fn,
    *,
    remember: bool = False,
) -> list[dict]:
    """Pack per-(layer, net) copper polygon rings for the Overlays
    control's per-layer "all copper" view.
    Each record: ``{layer_id, net, polygons: [{exterior, holes}, ...]}``
    with rings stored as ``(N, 2) float32`` numpy arrays (same compact form
    as :func:`_build_stub_record`)."""
    if not per_net_layers:
        return []
    return _build_all_copper_records_vectorised(
        per_net_layers, net_name_fn, remember=remember)


def _build_all_copper_records_vectorised(
    per_net_layers, net_name_fn, *, remember: bool = False,
) -> list[dict]:
    """:func:`_build_all_copper_records` with every polygon and ring of every
    layer unpacked in bulk instead of ~10 Python-level Shapely calls
    per polygon (~190k polygons on a 16-layer, 81k-bucket board).
    Same records, same order, same float32 arrays: per layer, each polygon's
    exterior then its non-empty interiors with ≥2 points; a polygon whose
    exterior is empty or shorter than 2 points is skipped with its holes."""
    import numpy as np

    shapes = np.asarray([gl.shape for gl in per_net_layers], dtype=object)
    coords, ends, ring_parts, ring_layers = copper_rings(shapes, remember=remember)

    out: list[dict] = []
    current_layer = previous_part = -1
    polygon = None
    start = 0
    # get_rings yields each polygon's exterior first, then its interiors.
    for end, part, li in zip(ends, ring_parts, ring_layers):
        ring = coords[start:end] if end - start >= 2 else None
        start = end
        if part == previous_part:
            if polygon is not None and ring is not None:
                polygon["holes"].append(ring)
            continue
        previous_part = part
        if ring is None:
            polygon = None
            continue
        if li != current_layer:
            current_layer = li
            gl = per_net_layers[li]
            out.append({"layer_id": int(gl.layer_id),
                        "net": net_name_fn(gl.net_index), "polygons": []})
        polygon = {"exterior": ring, "holes": []}
        out[-1]["polygons"].append(polygon)
    return out


def _build_all_copper_records_reference(per_net_layers, net_name_fn) -> list[dict]:
    """The original per-polygon implementation, kept as the reference the
    vectorised version is tested against."""
    import numpy as np
    out: list[dict] = []
    for gl in per_net_layers:
        if gl.shape is None or gl.shape.is_empty:
            continue
        polys = (list(gl.shape.geoms)
                 if gl.shape.geom_type == "MultiPolygon"
                 else [gl.shape])
        ring_polys: list[dict] = []
        for poly in polys:
            ext = getattr(poly, "exterior", None)
            if ext is None or ext.is_empty:
                continue
            # shapely.get_coordinates copies the ring in C; np.asarray(list(
            # ring.coords)) iterates the CoordinateSequence vertex-by-vertex in
            # Python, which profiled as the dominant cost of building the copper
            # overlay records on large boards.
            ext_arr = shapely.get_coordinates(ext).astype(np.float32, copy=False)
            if ext_arr.shape[0] < 2:
                continue
            holes_arr: list = []
            for hole in getattr(poly, "interiors", []):
                if hole.is_empty:
                    continue
                h_arr = shapely.get_coordinates(hole).astype(
                    np.float32, copy=False)
                if h_arr.shape[0] >= 2:
                    holes_arr.append(h_arr)
            ring_polys.append({"exterior": ext_arr, "holes": holes_arr})
        if not ring_polys:
            continue
        out.append({
            "layer_id": int(gl.layer_id),
            "net": net_name_fn(gl.net_index),
            "polygons": ring_polys,
        })
    return out


# Altium classic layer ids for the silkscreen (overlay) layers.
_TOP_OVERLAY_LAYER_ID = 33
_BOT_OVERLAY_LAYER_ID = 34
_OVERLAY_LAYER_IDS = (_TOP_OVERLAY_LAYER_ID, _BOT_OVERLAY_LAYER_ID)


def _ccw_sweep(start_deg: float, end_deg: float) -> float:
    """The CCW turn from one angle to the other in radians, at most a full
    one; the same angle twice is a full one."""
    sweep = (end_deg - start_deg) % 360.0
    if not math.isfinite(sweep):
        return 0.0
    return math.radians(sweep if 1e-7 < sweep < 360.0 - 1e-7 else 360.0)


def _arc_polyline(arc) -> list[list[float]]:
    """Tessellate a :class:`RawArc` into an origin-corrected ``[x, y]``
    polyline. Altium stores arc angles in degrees and sweeps CCW; a
    non-positive sweep is wrapped by a full turn."""
    start = math.radians(arc.start_angle_deg)
    sweep = _ccw_sweep(arc.start_angle_deg, arc.end_angle_deg)
    n = max(2, int(abs(sweep) / math.radians(12.0)) + 1)
    cx, cy, r = arc.center.x, arc.center.y, arc.radius_mm
    return [[cx + r * math.cos(start + sweep * k / n),
             cy + r * math.sin(start + sweep * k / n)]
            for k in range(n + 1)]


def _stroke_font_tables(kind: int):
    """Return ``(glyphs, advances)`` for one of Altium's three built-in PCB
    stroke fonts.

    ``kind`` is the native ``Texts6`` ``stroke_font_type`` value, whose
    convention is **1 = Default, 2 = Sans Serif, 3 = Serif** (matching
    altium_monkey's ``canonicalize_stroke_font_type``). ``0`` / unknown
    values fall back to Default - the same compatibility path Altium's own
    renderer uses. (An earlier 0-based reading here mapped Default text to
    Sans Serif, so designators rendered in the wrong face.)"""
    import altium_monkey.altium_stroke_font_data as sfd
    if kind == 2:
        return sfd.STROKE_FONT_SANS_SERIF, sfd.STROKE_ADVANCES_SANS_SERIF
    if kind == 3:
        return sfd.STROKE_FONT_SERIF, sfd.STROKE_ADVANCES_SERIF
    return sfd.STROKE_FONT_DEFAULT, sfd.STROKE_ADVANCES_DEFAULT


def _stroke_text_polylines(text: str, stroke_kind: int, height_mm: float,
                           anchor_x: float, anchor_y: float,
                           rotation_deg: float, mirrored: bool) -> list[list]:
    """Lay a string out in one of Altium's built-in single-stroke fonts.

    Returns the glyph stroke polylines as ``[[x, y], ...]`` lists in the
    origin-corrected millimetre frame - the exact vector geometry Altium
    itself strokes designators with. The glyph tables store coordinates
    normalised to a unit character height with a y=0 baseline; advances
    (already including Altium's per-font multiplier) are in the same unit.
    """
    if height_mm <= 0.0 or not text:
        return []
    try:
        glyphs, advances = _stroke_font_tables(stroke_kind)
    except Exception:
        return []

    # Lay out left-to-right along the baseline, in height-normalised units.
    local: list[list[tuple[float, float]]] = []
    pen = 0.0
    for ch in text:
        code = ord(ch)
        for stroke in glyphs.get(code, ()):
            if len(stroke) >= 2:
                local.append([(pen + px, py) for px, py in stroke])
        pen += float(advances.get(code, 0.7))
    if not local:
        return []

    # Scale to mm; mirror bottom-side text; rotate; translate to the anchor.
    ang = math.radians(rotation_deg)
    cos_a, sin_a = math.cos(ang), math.sin(ang)
    sx = -1.0 if mirrored else 1.0
    out: list[list] = []
    for stroke in local:
        pts: list = []
        for px, py in stroke:
            lx = sx * px * height_mm
            ly = py * height_mm
            pts.append([anchor_x + lx * cos_a - ly * sin_a,
                        anchor_y + lx * sin_a + ly * cos_a])
        out.append(pts)
    return out


def _windows_short_date(ts: float) -> str:
    """``ts`` in the user's Windows short-date format (what Altium prints
    for date special strings); ISO ``YYYY-MM-DD`` off Windows or on error."""
    import datetime
    d = datetime.datetime.fromtimestamp(ts)
    try:
        import ctypes
        import ctypes.wintypes as wt
        st = (wt.WORD * 8)(d.year, d.month, (d.weekday() + 1) % 7, d.day,
                            0, 0, 0, 0)
        buf = ctypes.create_unicode_buffer(80)
        if ctypes.windll.kernel32.GetDateFormatEx(  # type: ignore[attr-defined]
                None, 1, st, None, buf, len(buf), None):  # 1 = DATE_SHORTDATE
            return buf.value
    except Exception:
        pass
    return d.strftime("%Y-%m-%d")


def _windows_short_time(ts: float) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(ts).strftime("%H:%M:%S")


def _prjpcb_parameters(prjpcb_path) -> dict[str, str]:
    """Project parameters from the ``.PrjPcb`` (``[ParameterN]`` sections
    with ``Name=`` / ``Value=``), keyed by lower-cased name. Empty on any
    read error."""
    out: dict[str, str] = {}
    from fypa.design_source import is_board_only_path
    if is_board_only_path(prjpcb_path):
        return out          # no project file: the path is the (binary) board
    try:
        text = Path(prjpcb_path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return out
    name = None
    in_param = False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith("["):
            in_param = s.lower().startswith("[parameter")
            name = None
            continue
        if not in_param or "=" not in s:
            continue
        k, v = s.split("=", 1)
        if k.lower() == "name":
            name = v.strip()
        elif k.lower() == "value" and name:
            out[name.lower()] = v
    return out


_MAX_OVERLAY_TEXT = 4000            # characters a special string expands to
_MAX_OVERLAY_CHARS = 500_000        # characters drawn on one board


def _special_string_resolver(proj: ExtractedProject):
    """Return ``resolve(text, layer_id) -> str`` that expands Altium PCB
    special strings in free overlay text.

    Handles the classic whole-string form (``.ModifiedDate``) and the
    ``=`` expression form (``='REV ' + Revision``). Names resolve against
    the project parameters first, then the built-ins below; an unknown
    name is left as written so nothing silently disappears."""
    import time as _time
    params = _prjpcb_parameters(proj.prjpcb_path)
    pcb = Path(proj.pcbdoc_path)
    try:
        mtime = pcb.stat().st_mtime
    except Exception:
        mtime = None
    now = _time.time()
    builtins = {
        "pcb_file_name": str(pcb),
        "pcb_file_name_no_path": pcb.name,
        "print_date": _windows_short_date(now),
        "print_time": _windows_short_time(now),
        "component_count": str(len(proj.pcb_components)),
        "via_count": str(len(proj.vias)),
        "pad_count": str(len(proj.pads)),
        "net_count": str(len(proj.nets)),
    }
    if mtime is not None:
        for k in ("modifieddate", "modified_date"):
            builtins[k] = _windows_short_date(mtime)
        for k in ("modifiedtime", "modified_time"):
            builtins[k] = _windows_short_time(mtime)
    layer_names = {_TOP_OVERLAY_LAYER_ID: "Top Overlay",
                   _BOT_OVERLAY_LAYER_ID: "Bottom Overlay"}

    def _lookup(name: str, layer_id: int) -> str | None:
        key = name.lower()
        if key in params:
            return params[key]
        if key == "layer_name":
            return layer_names.get(layer_id)
        return builtins.get(key)

    def resolve(text: str, layer_id: int) -> str:
        s = text.strip()
        if s.startswith(".") and re.fullmatch(r"\.[A-Za-z_]\w*", s):
            val = _lookup(s[1:], layer_id)
            return text if val is None else val
        if s.startswith("="):
            # Tokens: 'quoted literal' or identifier, joined by '+'.
            parts = []
            size = 0
            for tok in re.findall(r"'[^']*'|\"[^\"]*\"|[^+\s'\"]+", s[1:]):
                if tok[0] in "'\"":
                    parts.append(tok[1:-1])
                    continue
                val = _lookup(tok.lstrip("."), layer_id)
                if val is None:
                    return text
                parts.append(val)
                size += len(val)
                if size > _MAX_OVERLAY_TEXT:
                    return text
            return "".join(parts)
        return text

    return resolve


def _overlay_region_records(proj: ExtractedProject) -> list[dict]:
    """Filled shapes on the Top / Bottom Overlay layers - ``Place > Region``
    / ``Place > Fill`` logos, polarity blocks, white-ink panels - as ring
    records ``{kind: "region", side, exterior, holes}``.

    Altium dual-stores standalone regions in both ``Regions6`` and
    ``ShapeBasedRegions6`` with no polygon link to dedupe on, so per layer
    the shape-based copy (true arc edges) wins and the legacy stream is
    only used when the layer has none. Each side is then unioned so a
    semi-transparent Overlay row blends every pixel once."""
    import fypa.altium_geometry as _g
    from shapely.ops import unary_union

    def _usable(r) -> bool:
        return (r.layer_id in _OVERLAY_LAYER_IDS and not r.is_keepout
                and not r.is_board_cutout and not r.is_polygon_outline
                and len(r.outline) >= 3)

    sbr_layers = {r.layer_id for r in proj.shape_based_regions if _usable(r)}
    geoms: dict[int, list] = {lid: [] for lid in _OVERLAY_LAYER_IDS}
    for r in proj.shape_based_regions:
        if _usable(r):
            geoms[r.layer_id].append(_g._shape_based_region_polygon(r))
    for r in proj.regions:
        if _usable(r) and r.layer_id not in sbr_layers:
            geoms[r.layer_id].append(_g._region_polygon(r))
    for f in proj.fills:
        if f.layer_id in _OVERLAY_LAYER_IDS and not f.is_keepout:
            geoms[f.layer_id].append(_g._fill_polygon(f))

    out: list[dict] = []
    for lid, polys in geoms.items():
        polys = [p for p in polys if p is not None and not p.is_empty]
        if not polys:
            continue
        try:
            merged = unary_union(polys)
        except Exception:
            continue
        parts = (list(merged.geoms) if hasattr(merged, "geoms")
                 else [merged])
        side = "bottom" if lid == _BOT_OVERLAY_LAYER_ID else "top"
        for p in parts:
            if p.geom_type != "Polygon" or p.is_empty:
                continue
            out.append({
                "kind": "region",
                "side": side,
                "exterior": np.asarray(p.exterior.coords, dtype=np.float32),
                "holes": [np.asarray(h.coords, dtype=np.float32)
                          for h in p.interiors],
            })
    return out


def _truetype_fields(t) -> dict:
    """Font fields the viewer needs to outline TrueType text in its real
    face, at its real size, mirrored like the manufactured silkscreen.
    Empty for stroke-font text (that ships as polylines)."""
    if t.is_stroke:
        return {}
    return {
        "font_name": t.font_name or "Arial",
        "bold": bool(t.is_bold),
        "italic": bool(t.is_italic),
        "mirrored": bool(t.is_mirrored),
        "box_anchor": bool(getattr(t, "box_anchor", False)),
    }


def _build_overlay_records(proj: ExtractedProject, net_name_fn) -> dict:
    """Build the silkscreen / component-body / designator overlay records
    consumed by the viewer's Overlays control.

    All coordinates are the same origin-corrected millimetre frame as the
    mesh. ``silkscreen`` is a list of ``{side, polyline}``; ``components``
    a list of ``{designator, side, bbox, nets}`` (axis-aligned bounding
    box of the component's pads); ``designators`` a list of
    ``{text, x_mm, y_mm, height_mm, rotation_deg, side, nets}``."""
    def _side(layer_id: int) -> str:
        return "bottom" if layer_id == _BOT_OVERLAY_LAYER_ID else "top"

    # Overlay graphics - the tracks and (tessellated) arcs on the Top /
    # Bottom Overlay layers: component silkscreen outlines, polarity marks,
    # board markings - plus free-standing overlay text (board name, revision,
    # connector labels). Reference designators are their own overlay row,
    # and component comment / value strings are excluded because Altium
    # hides them on the overlay by default (their per-component visibility
    # flag isn't extracted).
    silkscreen: list[dict] = []
    for t in proj.tracks:
        if t.layer_id in _OVERLAY_LAYER_IDS:
            silkscreen.append({
                "kind": "line",
                "side": _side(t.layer_id),
                "width_mm": float(t.width_mm),
                "polyline": [[t.a.x, t.a.y], [t.b.x, t.b.y]],
            })
    for a in proj.arcs:
        if a.layer_id in _OVERLAY_LAYER_IDS:
            silkscreen.append({
                "kind": "line",
                "side": _side(a.layer_id),
                "width_mm": float(a.width_mm),
                "polyline": _arc_polyline(a),
            })
    # Filled overlay shapes (regions / fills) - logos, white-ink blocks.
    silkscreen.extend(_overlay_region_records(proj))
    resolve = _special_string_resolver(proj)
    room = _MAX_OVERLAY_CHARS
    for t in proj.texts:
        if (t.layer_id not in _OVERLAY_LAYER_IDS or t.is_designator
                or t.is_comment or not t.text):
            continue
        # Special strings (.ModifiedDate, ='REV ' + Revision, ...) are
        # expanded first so the drawn text matches Altium's.
        text = resolve(t.text, t.layer_id)
        if not text or len(text) > room:
            continue
        room -= len(text)
        # Stroke-font text is laid out into Altium's own single-stroke
        # geometry (same path as designators); TrueType text ships with
        # empty polylines and the viewer falls back to a label.
        silkscreen.append({
            "kind": "text",
            "side": _side(t.layer_id),
            "text": text,
            "x_mm": t.center.x,
            "y_mm": t.center.y,
            "height_mm": t.height_mm,
            "rotation_deg": t.rotation_deg,
            "stroke_width_mm": t.stroke_width_mm,
            "polylines": (_stroke_text_polylines(
                text, t.stroke_kind, t.height_mm, t.center.x, t.center.y,
                t.rotation_deg, t.is_mirrored) if t.is_stroke else []),
            **_truetype_fields(t),
        })

    # Per-component net set + pad-extent points (for the body bounding box).
    # The half-diagonal extent guarantees the box contains each pad even
    # after the component's placement rotation.
    comp_nets: dict[int, set[str]] = {}
    comp_pts: dict[int, list[tuple[float, float]]] = {}
    for p in proj.pads:
        ci = p.component_index
        if ci < 0:
            continue
        comp_nets.setdefault(ci, set()).add(net_name_fn(p.net_index))
        if getattr(p, "custom_outlines", ()):
            # A custom pad's size is its anchor's; its outline is the pad.
            shape = _pad_outer_shape(p)
            if shape is not None and not shape.is_empty:
                x0, y0, x1, y1 = shape.bounds
                comp_pts.setdefault(ci, []).extend(((x0, y0), (x1, y1)))
                continue
        half = 0.5 * math.hypot(p.width_mm, p.height_mm)
        comp_pts.setdefault(ci, []).extend((
            (p.center.x - half, p.center.y - half),
            (p.center.x + half, p.center.y + half),
        ))

    components: list[dict] = []
    for ci, comp in enumerate(proj.pcb_components):
        pts = comp_pts.get(ci)
        if not pts:
            continue
        xs = [x for x, _ in pts]
        ys = [y for _, y in pts]
        side = ("bottom" if str(comp.layer_name).upper().startswith("B")
                else "top")
        components.append({
            "designator": comp.designator,
            "side": side,
            "bbox": [min(xs), min(ys), max(xs), max(ys)],
            "nets": sorted(comp_nets.get(ci, set())),
        })

    designators: list[dict] = []
    for t in proj.texts:
        if not t.is_designator or not t.text:
            continue
        ci = t.component_index
        if t.layer_id in _OVERLAY_LAYER_IDS:
            side = _side(t.layer_id)
        else:
            side = "bottom" if t.is_mirrored else "top"
        # Stroke-font designators are laid out into the exact single-stroke
        # vector geometry Altium draws - so the viewer renders them in the
        # real Altium stroke font, not a substitute. TrueType designators
        # ship with empty polylines and the viewer falls back to a label.
        polylines: list = []
        if t.is_stroke:
            polylines = _stroke_text_polylines(
                t.text, t.stroke_kind, t.height_mm,
                t.center.x, t.center.y, t.rotation_deg, t.is_mirrored,
            )
        designators.append({
            "text": t.text,
            "x_mm": t.center.x,
            "y_mm": t.center.y,
            "height_mm": t.height_mm,
            "rotation_deg": t.rotation_deg,
            "side": side,
            "nets": sorted(comp_nets.get(ci, set())) if ci >= 0 else [],
            "stroke_width_mm": t.stroke_width_mm,
            "polylines": polylines,
            **_truetype_fields(t),
        })

    return {
        "silkscreen": silkscreen,
        "components": components,
        "designators": designators,
    }


def _slot_record_fields(pad) -> dict:
    """Non-round-drill fields for a viewer metadata record (NPTH / PTH dict).

    Returns ``{}`` for a round bore - the consumer then falls back to its
    ``diameter_mm`` circle. For a rectangular or obround bore returns the
    draw parameters (long axis, short axis, absolute rotation) plus
    ``slot_kind`` (``"rect"`` square-cornered, or ``"obround"`` rounded). See
    :func:`fypa.altium.extract.slot_hole_geometry`."""
    geom = slot_hole_geometry(pad)
    if geom is None:
        return {}
    kind, length_mm, width_mm, rot_deg = geom
    return {
        "is_slot": True,
        "slot_kind": kind,
        "slot_length_mm": length_mm,
        "slot_width_mm": width_mm,
        "slot_rotation_deg": rot_deg,
    }


def _gil_yield(i: int, every: int = 4096) -> None:
    """Release the GIL briefly every ``every`` iterations.

    Why: ``build_solve_metadata`` walks every via / PTH / pad on the board,
    calling into shapely C code that holds the GIL for the full duration of
    each call. On large boards (thousands of pads) the worker thread can
    monopolise the GIL for tens of seconds, freezing the GUI progress dialog
    and triggering Windows' "Not Responding" watchdog. ``time.sleep`` drops
    the GIL via ``Py_BEGIN_ALLOW_THREADS``; using a 1 ms (rather than 0 ms)
    sleep forces the Windows scheduler to actually deliver the timeslice to
    the higher-priority GUI thread (see ``_SolveWorker.run`` in
    altium_viewer.py) instead of immediately rescheduling the worker.

    ``every`` = 4096: on a 200 k-primitive board that's ~50 yields (once per
    ~0.1 s of work - ample for the GUI's ~10 Hz repaint) instead of ~800 at the
    old 256, so the deliberate 1 ms stalls no longer add up to ~1 s of pure
    sleeping."""
    if i and (i % every) == 0:
        time.sleep(0.001)


def build_net_canonical_map(
    netlist,
    *,
    pcb_net_names: set[str] | frozenset[str] | None = None,
) -> dict[str, str]:
    """Map every schematic net label (``Net.name`` or alias) to ``Net.name``.

    Altium's compiled netlist stores the top-level / flattened name in
    ``Net.name`` and local or cross-sheet labels in ``aliases``. The viewer
    uses this map so rail lists show the canonical name rather than a local
    sheet label from ``PDN_*_NET``.

    An alias is **not** mapped when another netlist entry (or, when provided,
    a distinct PCB net) already owns that label as its primary name. The
    schematic netlist compiler can emit spurious aliases in multi-sheet
    designs - e.g. two regulator outputs that only meet again at a multi-rail
    sink may appear as ``Net(name='VDD_1V25A', aliases=['VDD_1V25D'])`` while
    ``Net(name='VDD_1V25D')`` also exists. Folding that alias would hide one
    rail and mis-attribute copper even though the nets were never merged.

    ``pcb_net_names`` must therefore list only nets that still own copper.
    :func:`_apply_net_remap` leaves ``proj.nets`` untouched, so a merged-away
    name is still in there and would block a legitimate alias from folding -
    callers pass the merged names in ``LoadedProject.merged_net_names`` and
    exclude them.
    """
    if netlist is None:
        return {}
    nets = list(getattr(netlist, "nets", ()) or ())
    primary_upper = {
        net.name.upper()
        for net in nets
        if getattr(net, "name", None)
    }
    pcb_upper = {n.upper() for n in (pcb_net_names or ()) if n}
    out: dict[str, str] = {}
    for net in nets:
        canonical = getattr(net, "name", None)
        if not canonical:
            # Same possibility the ``primary_upper`` guard above allows for:
            # a netlist entry with no usable name contributes nothing.
            continue
        canon_upper = canonical.upper()
        for label in (canonical, *getattr(net, "aliases", ())):
            if not label:
                continue
            key = label.upper()
            if key != canon_upper and (
                key in primary_upper or key in pcb_upper
            ):
                continue
            out[key] = canonical
    return out


# --- adaptive SMPS regulator gain (optional fixed-point iteration) ------------

_ADAPTIVE_GAIN_MAX_ITERATIONS: int = 12
_ADAPTIVE_GAIN_REL_TOL: float = 1e-3
_ADAPTIVE_GAIN_VIN_FLOOR_V: float = 0.1
# Blend toward the measured-Vin target gain once oscillation is detected
# (1 = full step). Values < 1 stabilise coupled SMPS rails that share a SERIES
# upstream path, at the cost of extra solves - so damping is switched on by an
# observed sign-alternating residual, never by the mere presence of several
# regulators, which are usually independent and converge in one full step.
_ADAPTIVE_GAIN_BLEND: float = 0.65


def has_adaptive_smps_regulators(loaded: LoadedProject) -> bool:
    """True when the design has SMPS regulators eligible for adaptive gain."""
    return any(
        isinstance(d, RegulatorSpec) and d.adaptive_gain_eligible
        for d in loaded.annotations.directives
    )


def _problem_layer_index_for_pin(
    loaded: LoadedProject,
    problem: _pp.Problem,
    pin: TerminalPin,
) -> int | None:
    """Map a :class:`TerminalPin` to an index in ``problem.layers``."""
    nets = loaded.extracted.nets
    if not (0 <= pin.net_index < len(nets)):
        return None
    net_name = nets[pin.net_index].name
    stackup_by_id = {s.layer_id: s for s in loaded.extracted.stackup}
    stack = stackup_by_id.get(pin.layer_id)
    if stack is None:
        return None
    target = f"{stack.name}|{net_name}"
    for i, layer in enumerate(problem.layers):
        if layer.name == target:
            return i
    return None


def _sample_voltage_at_pin(
    solution,
    loaded: LoadedProject,
    pin: TerminalPin,
) -> float | None:
    """Nearest mesh-vertex potential at a directive pad location.

    Any failure to sample (missing/optional ``pdnsolver.ui`` dependency,
    unexpected solution shape, spatial-index error) returns ``None`` rather
    than propagating: adaptive gain is an optional refinement layered on top
    of an already-valid solve, so a failed sample must degrade to "keep the
    current gain", never abort the whole solve.
    """
    try:
        from pdnsolver.ui import VertexSpatialIndex

        layer_i = _problem_layer_index_for_pin(loaded, solution.problem, pin)
        if layer_i is None:
            return None
        layer = solution.problem.layers[layer_i]
        ls = solution.layer_solutions[layer_i]
        index = VertexSpatialIndex.from_layer_data(layer, ls)
        v = index.query_nearest(pin.point.x, pin.point.y)
        if v is not None:
            return float(v)
        if index.tree is not None:
            dist, idx = index.tree.query([pin.point.x, pin.point.y])
            if dist < float("inf"):
                return float(index.values[int(idx)])
        return None
    except Exception as e:
        log.debug(
            "Adaptive gain: could not sample voltage at pad %s (%s); "
            "treating as unmeasured.", pin.pad_designator, e,
        )
        return None


def _measured_regulator_vin(
    solution,
    loaded: LoadedProject,
    reg: RegulatorSpec,
) -> float | None:
    """Differential input voltage averaged over Vin-sense (or IN) pads."""
    sense_p = getattr(reg, "vin_sense_p", None) or reg.in_p
    sense_n = getattr(reg, "vin_sense_n", None) or reg.in_n
    vp: list[float] = []
    vn: list[float] = []
    for p in sense_p.pins:
        v = _sample_voltage_at_pin(solution, loaded, p)
        if v is not None:
            vp.append(v)
    for p in sense_n.pins:
        v = _sample_voltage_at_pin(solution, loaded, p)
        if v is not None:
            vn.append(v)
    if not vp or not vn:
        return None
    return sum(vp) / len(vp) - sum(vn) / len(vn)


def _replace_regulator_gains(
    loaded: LoadedProject,
    new_gains: dict[tuple[str, int | None], float],
) -> None:
    from fypa.altium.smps_stage import _compute_ls_coeffs

    updated: list[DirectiveSpec] = []
    for d in loaded.annotations.directives:
        if isinstance(d, RegulatorSpec):
            key = (d.designator, d.channel_index)
            if key in new_gains:
                gain = new_gains[key]
                legs = d.switch_path_legs
                if legs and d.smps_topology:
                    # Each phase of a multi-phase stage carries its share.
                    ls_in, ls_out = (
                        c * d.phase_share
                        for c in _compute_ls_coeffs(d.smps_topology, gain))
                    # A freewheel leg's coefficient is set by the duty cycle
                    # the file states, not by the gain.
                    legs = tuple(
                        dataclasses.replace(
                            leg,
                            coeff=ls_in if leg.kind == "ls_in" else ls_out,
                        ) if leg.kind in ("ls_in", "ls_out") else leg
                        for leg in legs
                    )
                # A multi-phase editor regulator's other phases draw their
                # input as legs: gain x share each, so they move with it.
                legs = tuple(
                    dataclasses.replace(leg, coeff=gain * d.phase_share)
                    if leg.kind == "phase_in" else leg
                    for leg in legs
                )
                d = dataclasses.replace(d, gain=gain, switch_path_legs=legs)
        updated.append(d)
    loaded.annotations.directives = updated


def _retune_problem_regulator_gains(problem, loaded) -> bool:
    """Push the current ``RegulatorSpec`` gains into an already-built
    :class:`Problem`, in place. Returns ``True`` on success.

    Why this exists: the adaptive-SMPS-gain loop changes nothing but the
    regulators' ``gain`` between iterations. Rebuilding the whole Problem to
    carry that one float re-runs the entire geometry pipeline - copper
    buffering, per-net unions, meshing inputs, via coupling - which is by far
    the most expensive part of a solve and is bit-for-bit identical every
    time. Up to 12 iterations of that is minutes of wasted work.

    ``VoltageRegulator`` is a frozen dataclass, so the element is swapped for
    a :func:`dataclasses.replace` copy carrying the new gain. That is safe:
    the copy keeps the *same* ``NodeID`` objects, so every ``Connection``
    still resolves, and ``Network``'s derived ``nodes`` / ``has_source``
    depend only on the terminals and ``is_source``, neither of which moves.

    Pairing is positional - :func:`build_problem` emits one
    ``VoltageRegulator`` per ``RegulatorSpec`` in directive order - but that
    is only assumed, never trusted: the element's ``voltage`` must also match
    its spec's. On any count or voltage mismatch this returns ``False`` and
    the caller falls back to a full rebuild, so a future change to how
    regulators are stamped can cost performance but cannot produce a wrong
    answer.
    """
    from dataclasses import replace as _dc_replace

    specs = [d for d in loaded.annotations.directives
             if isinstance(d, RegulatorSpec)]
    if not specs:
        return False

    sites: list[tuple[object, int, _pp.VoltageRegulator]] = []
    for net in problem.networks:
        for i, elem in enumerate(net.elements):
            if isinstance(elem, _pp.VoltageRegulator):
                sites.append((net, i, elem))

    if len(sites) != len(specs):
        log.info(
            "Adaptive gain: %d regulator element(s) but %d spec(s) - "
            "rebuilding the problem instead of retuning in place.",
            len(sites), len(specs),
        )
        return False

    for spec, (_net, _i, elem) in zip(specs, sites):
        if not math.isclose(float(elem.voltage), float(spec.voltage),
                            rel_tol=1e-12, abs_tol=1e-12):
            log.info(
                "Adaptive gain: regulator pairing mismatch (element %.6g V vs "
                "spec %.6g V) - rebuilding the problem instead.",
                elem.voltage, spec.voltage,
            )
            return False

    for spec, (_net, _i, elem) in zip(specs, sites):
        if len(elem.switch_legs) != len(spec.switch_path_legs):
            log.info(
                "Adaptive gain: switch-leg count changed (%d element vs %d "
                "spec) - rebuilding the problem instead.",
                len(elem.switch_legs), len(spec.switch_path_legs),
            )
            return False

    changed = 0
    for spec, (net, i, elem) in zip(specs, sites):
        # Leg coefficients are functions of the gain, so they move with it.
        new_legs = tuple(
            (f, t, float(sl.coeff))
            for (f, t, _c), sl in zip(elem.switch_legs, spec.switch_path_legs)
        )
        # A non-synchronous buck's input draw is gain / D x i_v, so it
        # moves with the gain too.
        new_input_gain = regulator_input_gain(spec)
        if (elem.gain != spec.gain or new_legs != elem.switch_legs
                or elem.input_gain != new_input_gain):
            net.elements[i] = _dc_replace(
                elem, gain=spec.gain, switch_legs=new_legs,
                input_gain=new_input_gain,
            )
            changed += 1
    log.debug("Adaptive gain: retuned %d regulator element(s) in place",
              changed)
    return True


def _report_open_diodes(loaded: LoadedProject, names: list[str]) -> None:
    """One warning per diode solved as open, in ``loaded.annotations.warnings`` (the
    viewer's warning list). This solve's warnings replace the previous solve's, since the
    viewer hands the same LoadedProject back on every Solve."""
    notes = [f"Diode {n} is reverse-biased: solved as open (no current through it)"
             for n in names]
    annotations = loaded.annotations
    prev = set(getattr(annotations, "open_diode_warnings", []))
    if prev:
        annotations.warnings = [w for w in annotations.warnings if w not in prev]
    annotations.open_diode_warnings = notes
    annotations.warnings.extend(notes)
    for w in notes:
        log.warning("%s", w)


def build_board_thermal_model(loaded, problem, per_net_layers,
                              heat_transfer_w_per_m2k: float, *,
                              reuse: list | None = None):
    """The layered board thermal model (:mod:`pdnsolver.thermal`) for the
    coupled electro-thermal solve: every enabled copper layer top to bottom
    with every net's copper on it, the laminate between them from the
    stackup, every plated barrel (any net) at its type's plating, and
    convection from both faces. Returns ``None`` - and the solve keeps the
    local model - when the board cannot be modelled (no copper, a stackup
    without thicknesses), saying why.

    With ``reuse`` (a list), the model kept from the previous solve is
    borrowed when it was built from the same copper geometries, stackup,
    outline, barrels and coefficient, and a ticket is appended for
    :func:`pdnsolver.thermal.return_board`. The caller then hands the board
    back with that ticket, or closes it."""
    import shapely
    from pdnsolver import thermal as _th

    board = None
    try:
        proj = loaded.extracted
        enabled = proj.enabled_copper_layer_ids()
        by_id = {s.layer_id: s for s in proj.stackup}
        if not enabled or any(lid not in by_id for lid in enabled):
            log.warning("Board thermal model: the stackup does not cover "
                        "every copper layer; using the local thermal model.")
            return None
        copper_by_layer: dict[int, list] = {lid: [] for lid in enabled}
        name_to_lid: dict[str, int | None] = {}
        for gl in per_net_layers or []:
            if gl.layer_id in copper_by_layer and not gl.shape.is_empty:
                copper_by_layer[gl.layer_id].append(gl.shape)
            prev = name_to_lid.get(gl.name, gl.layer_id)
            name_to_lid[gl.name] = gl.layer_id if prev == gl.layer_id else None
        pos = {lid: i for i, lid in enumerate(enabled)}
        layers = [
            _th.ThermalLayer(
                copper_thickness_mm=float(by_id[lid].copper_thickness_mm),
                copper=shapely.GeometryCollection(copper_by_layer[lid])
                if copper_by_layer[lid] else None,
                dielectric_below_mm=(float(by_id[lid].dielectric_thickness_mm)
                                     if i + 1 < len(enabled) else 0.0),
            )
            for i, lid in enumerate(enabled)
        ]
        outline = None
        if len(proj.board_outline) >= 3:
            outline = shapely.make_valid(shapely.Polygon(
                [(p.x, p.y) for p in proj.board_outline]))
            if outline.is_empty or outline.area <= 0:
                outline = None
        if outline is None:
            # No outline: the copper's bounding box, a little larger.
            allc = [g for gs in copper_by_layer.values() for g in gs]
            if not allc:
                log.warning("Board thermal model: no copper; using the local "
                            "thermal model.")
                return None
            minx, miny, maxx, maxy = shapely.GeometryCollection(allc).bounds
            outline = shapely.box(minx - 1, miny - 1, maxx + 1, maxy + 1)
        vias = []
        for site in _via_through_holes(proj, enabled):
            top, bottom = pos.get(site.span[0]), pos.get(site.span[-1])
            if top is None or bottom is None or site.drill_diameter_mm <= 0:
                continue
            d, t = site.drill_diameter_mm, _plating_for_kind(site.kind)
            area = (math.pi * d * d / 4.0 if d <= 2 * t
                    else math.pi * (d * t - t * t))
            vias.append(_th.ThermalVia(site.x_mm, site.y_mm, min(top, bottom),
                                       max(top, bottom), area))
        if reuse is not None:
            parts = [g for lid in enabled for g in copper_by_layer[lid]]
            key = (
                shapely.to_wkb(outline), float(heat_transfer_w_per_m2k),
                tuple((len(copper_by_layer[lid]),
                       float(by_id[lid].copper_thickness_mm),
                       float(by_id[lid].dielectric_thickness_mm))
                      for lid in enabled),
                tuple((v.x_mm, v.y_mm, v.top, v.bottom, v.copper_area_mm2)
                      for v in vias),
            )
            board, generation = _th.take_board(key, parts)
            reuse.append((key, parts, generation))
            if board is not None:
                log.info("Reusing the board thermal model of the previous solve")
        if board is None:
            board = _th.build_thermal_board(
                outline, layers, vias, heat_transfer_w_per_m2k)
        board.problem_layer_map = [
            pos.get(name_to_lid.get(lay.name), -1)
            if name_to_lid.get(lay.name) is not None else -1
            for lay in problem.layers
        ]
        return board
    except Exception as exc:     # never let the thermal model sink a solve
        if board is not None:
            board.close()  # a borrowed model is not handed back half used
        log.warning("Board thermal model could not be built (%s); using the "
                    "local thermal model.", exc, exc_info=True)
        return None


def solve_problem_adaptive(
    loaded: LoadedProject,
    mesher_config,
    *,
    adaptive_regulator_gain: bool = False,
    stage_callback=None,
    thermal_config=None,
    per_net_layers=None,
    report_only: bool = False,
) -> tuple[object, _pp.Problem, list[dict],
           dict[tuple[int, int], list], list[GeometryLayer], dict]:
    """Build, solve, and optionally iterate SMPS regulator gains.

    See :func:`_solve_problem_adaptive_impl`; this wrapper frees the board
    thermal model's factorisation (MKL memory) once every solve is done.

    ``per_net_layers`` (optional) is the prebuilt per-net copper - see
    :func:`build_problem`. The JSON-only check can omit sensitivity fields
    and display geometry. Heat spreading still uses the entire board."""
    boards: list = []
    if not getattr(thermal_config, "enabled", False):
        # Electro-thermal is off: a board model kept from an earlier solve
        # (its factor can be gigabytes) has no further use.
        import sys
        kept = sys.modules.get("pdnsolver.thermal")
        if kept is not None:
            kept.free_board_cache()
    try:
        return _solve_problem_adaptive_impl(
            loaded, mesher_config,
            adaptive_regulator_gain=adaptive_regulator_gain,
            stage_callback=stage_callback, thermal_config=thermal_config,
            per_net_layers=per_net_layers, report_only=report_only,
            _boards=boards)
    finally:
        # Keep the model for the next solve of this design when memory
        # allows, and free its factorisation otherwise.
        from pdnsolver import solver as _pdn_solver
        from pdnsolver import thermal as _th
        for board, ticket in boards:
            if ticket is None or not _th.return_board(
                    *ticket[:2], board, ticket[2], _pdn_solver._available_memory):
                board.close()


def _solve_problem_adaptive_impl(
    loaded: LoadedProject,
    mesher_config,
    *,
    adaptive_regulator_gain: bool = False,
    stage_callback=None,
    thermal_config=None,
    per_net_layers=None,
    _boards: list | None = None,
    report_only: bool = False,
):
    """Build, solve, and optionally iterate SMPS regulator gains.

    ``thermal_config`` is an optional
    :class:`pdnsolver.solver.ThermalConfig`. When it is enabled every solve
    below runs the coupled electro-thermal loop; when it is ``None`` or
    disabled the solve is bit-identical to an isothermal run. It composes
    with adaptive SMPS gain - each gain iteration solves to thermal
    convergence, so the regulator sees the hot rail's real input voltage.

    Returns ``(padne_solution, problem, via_segment_records,
    stub_pieces_by_pair, per_net_layers, adaptive_info)``.
    """
    from pdnsolver import mesh as _pdn_mesh
    from pdnsolver import solver as _pdn_solver

    adaptive_info: dict = {
        "enabled": bool(adaptive_regulator_gain),
        "iterations": 0,
        "converged": True,
        "gains": {},
    }
    use_adaptive = (
        bool(adaptive_regulator_gain)
        and has_adaptive_smps_regulators(loaded)
    )
    curves = any(_diode_curve.is_diode(d) for d in loaded.annotations.directives)
    adaptive_info["diodes"] = {}
    # Full steps until a residual is seen to alternate sign repeatedly - see
    # ``_ADAPTIVE_GAIN_BLEND``. Latches on once tripped: a design that
    # oscillated is not going to stop part-way through.
    gain_blend = 1.0
    residual_sign: dict[tuple[str, int | None], int] = {}
    flip_streak: dict[tuple[str, int | None], int] = {}

    # Kept under its own name: ``per_net_layers`` is rebound below to what
    # build_problem hands back, and a rebuild further down needs the input.
    prebuilt = per_net_layers
    if report_only and prebuilt is None and not getattr(thermal_config, "enabled", False):
        # Only the connected electrical model is sampled by the JSON report.
        # Keep the normal active-net filter, ordering, snap grid and repair.
        active = _collect_active_nets(loaded.annotations.directives, loaded.extracted)
        prebuilt, _ = build_per_net_geometry_layers_split(
            loaded.extracted, active, include_inactive=False)
    problem, via_segment_records, stub_pieces_by_pair, per_net_layers = (
        build_problem(loaded, prebuilt)
    )
    if (thermal_config is not None and thermal_config.enabled
            and getattr(thermal_config, "spreading", False)
            and getattr(thermal_config, "board", None) is None):
        if stage_callback is not None:
            stage_callback("Building the board thermal model…")
        tickets: list = []
        board = build_board_thermal_model(
            loaded, problem, per_net_layers,
            float(thermal_config.heat_transfer_w_per_m2k),
            reuse=tickets if _boards is not None else None)
        if board is not None:
            if _boards is not None:
                _boards.append((board, tickets[0] if tickets else None))
            thermal_config = dataclasses.replace(thermal_config, board=board)

    # Whether the first solve below reused the mesh of an earlier one. The
    # iterations after it reuse the first one's mesh, so the solution
    # returned says what the first said: a design's first solve stays a
    # solve that meshed (see SolverInfo.mesh_reused, fypa.selfcheck).
    first_reused: list[bool] = []

    def _solve_once(msg: str, fields: bool = True):
        if stage_callback is not None:
            stage_callback(msg)
        try:
            model = problem
            if (report_only or not fields) and problem.sensitivity_targets:
                # Copper ROI is a viewer operation, independent of the DC fields.
                model = dataclasses.replace(problem, sensitivity_targets=())
            out = _pdn_solver.solve(model, mesher_config=mesher_config,
                                    thermal=thermal_config)
            info = getattr(out, "solver_info", None)
            reused = bool(getattr(info, "mesh_reused", False))
            if not first_reused:
                first_reused.append(reused)
            elif reused != first_reused[0] and dataclasses.is_dataclass(info):
                out.solver_info = dataclasses.replace(
                    info, mesh_reused=first_reused[0])
            return out
        except _pdn_mesh.MeshingException as exc:
            # Meshing failed after the Problem was already built. Hand the
            # built geometry to the caller's failure path (attributes on the
            # exception) so it can locate the bad copper without rebuilding
            # the whole Problem a second time. Safe to attach here: this
            # exception is already back in-process (solve() re-raises the
            # worker's failure on this thread), so it is never re-pickled.
            exc.built_problem = problem
            exc.built_via_segment_records = via_segment_records
            exc.built_stub_pieces_by_pair = stub_pieces_by_pair
            exc.built_per_net_layers = per_net_layers
            raise

    if not use_adaptive and not curves:
        solution = _solve_once(
            f"Meshing + solving ({len(problem.layers)} (layer, net) "
            f"slabs, {len(problem.networks)} networks)…"
        )
        adaptive_info["iterations"] = 1
        return (solution, problem, via_segment_records,
                stub_pieces_by_pair, per_net_layers, adaptive_info)

    solution = None
    converged = False
    # Copper sensitivity fields only matter for the solve that is returned.
    # Solving an unchanged isothermal problem again costs little (the mesh,
    # the factor and the forward solution are reused), so the iterations run
    # without the fields and the final problem is solved once more with
    # them. The first iteration keeps them when this design's last run
    # converged: it then usually converges at once and nothing is repeated.
    defer_fields = (not report_only
                    and not getattr(thermal_config, "enabled", False))
    settled = bool(getattr(loaded.annotations, "adaptive_settled", False))
    has_fields = True
    for iteration in range(_ADAPTIVE_GAIN_MAX_ITERATIONS):
        what = " + ".join(w for w, on in (("adaptive SMPS gain", use_adaptive),
                                          ("diodes", curves)) if on)
        msg = (
            f"Meshing + solving ({what}, iteration "
            f"{iteration + 1}/{_ADAPTIVE_GAIN_MAX_ITERATIONS}, "
            f"{len(problem.layers)} slabs)…"
        )
        # ``problem`` was built from the gains currently in ``loaded``, so
        # this solution is consistent with those gains.
        has_fields = (not defer_fields or (iteration == 0 and settled)
                      or not (isinstance(problem, _pp.Problem)
                              and problem.sensitivity_targets))
        solution = _solve_once(msg, fields=has_fields)
        adaptive_info["iterations"] = iteration + 1
        # Diodes: their lines onto their curves at the currents just solved, patched
        # into ``problem`` for the next solve (their specs in ``loaded`` with them).
        diode_gap, diode_moves = 0.0, []
        if curves:
            diode_gap, adaptive_info["diodes"], diode_moves = _diode_curve.assess(
                solution, loaded, getattr(loaded, "diode_networks", {}),
                lambda d: _channel_label(d.designator, d.channel_index),
                _sample_voltage_at_pin)
        if not use_adaptive:
            if diode_gap < _diode_curve.CURVE_TOL_V:
                converged = True
                break
            if iteration + 1 >= _ADAPTIVE_GAIN_MAX_ITERATIONS:
                log.warning("Diodes did not converge within %d iterations",
                            _ADAPTIVE_GAIN_MAX_ITERATIONS)
                break
            _diode_curve.advance(loaded, diode_moves)
            continue

        # Pass 1 - sample Vin and derive each regulator's undamped target gain.
        targets: dict[tuple[str, int | None], tuple[RegulatorSpec, float | None]] = {}
        any_vin_sampled = False
        for d in loaded.annotations.directives:
            if not isinstance(d, RegulatorSpec) or not d.adaptive_gain_eligible:
                continue
            vin = _measured_regulator_vin(solution, loaded, d)
            label = _channel_label(d.designator, d.channel_index)
            # A size: a regulator fed from a negative rail has a negative
            # Vin, and its target gain V / (Vin x eff) keeps the sign.
            if vin is None or abs(vin) < _ADAPTIVE_GAIN_VIN_FLOOR_V:
                log.warning(
                    "Adaptive gain: %s Vin=%s - keeping gain=%.4g",
                    label, vin, d.gain,
                )
                targets[(d.designator, d.channel_index)] = (d, None)
            else:
                any_vin_sampled = True
                targets[(d.designator, d.channel_index)] = (
                    d, d.voltage / (vin * d.efficiency),
                )

        # Pass 2 - a residual that keeps changing sign means this design
        # overshoots the fixed point on a full step, so damp from here on. Two
        # consecutive flips are required: a single one is just a regulator
        # crossing its target while the whole design converges monotonically,
        # which damping would only slow down.
        for key, (d, target) in targets.items():
            if target is None:
                continue
            residual = target - d.gain
            sign = 1 if residual > 0.0 else -1 if residual < 0.0 else 0
            if sign == 0:
                continue
            previous = residual_sign.get(key)
            if previous is not None and previous != sign:
                flip_streak[key] = flip_streak.get(key, 0) + 1
            else:
                flip_streak[key] = 0
            residual_sign[key] = sign
            if flip_streak[key] >= 2 and gain_blend == 1.0:
                gain_blend = _ADAPTIVE_GAIN_BLEND
                log.info(
                    "Adaptive gain: %s residual is alternating - damping "
                    "subsequent steps by %.2f",
                    _channel_label(*key), gain_blend,
                )

        # Pass 3 - take the (possibly damped) step. Convergence is measured on
        # the *undamped* residual, so the tolerance means the same thing
        # whether or not damping is active.
        new_gains: dict[tuple[str, int | None], float] = {}
        max_rel_change = 0.0
        for key, (d, target) in targets.items():
            if target is None:
                new_gain = d.gain
            else:
                new_gain = (1.0 - gain_blend) * d.gain + gain_blend * target
            if d.gain != 0.0 and target is not None:
                max_rel_change = max(
                    max_rel_change, abs(target - d.gain) / abs(d.gain),
                )
            new_gains[key] = new_gain

        if not any_vin_sampled:
            # Nothing could be measured - leave ``loaded`` at the gains the
            # returned solution actually used.
            converged = False
            break

        if max_rel_change < _ADAPTIVE_GAIN_REL_TOL and diode_gap < _diode_curve.CURVE_TOL_V:
            # Converged: adopt the refined gains (within tolerance of what the
            # returned solution used, so metadata stays consistent with it).
            _replace_regulator_gains(loaded, new_gains)
            converged = True
            break

        if iteration + 1 >= _ADAPTIVE_GAIN_MAX_ITERATIONS:
            # Out of iterations without converging. Do NOT advance ``loaded``
            # to ``new_gains``: we will not resolve with them, and the reported
            # gains must match the returned solution's gains.
            converged = False
            log.warning(
                "Adaptive SMPS gain did not converge within %d iterations",
                _ADAPTIVE_GAIN_MAX_ITERATIONS,
            )
            break

        # Advance the gains so the next iteration solves with them. Only the
        # regulators' gain changes, so patch the existing Problem rather than
        # rebuilding it - see _retune_problem_regulator_gains. The rebuild is
        # kept as the fallback for any case that function declines.
        _replace_regulator_gains(loaded, new_gains)
        _diode_curve.advance(loaded, diode_moves)
        if not _retune_problem_regulator_gains(problem, loaded):
            problem, via_segment_records, stub_pieces_by_pair, per_net_layers = (
                build_problem(loaded, prebuilt)
            )

    if not has_fields:
        # ``problem`` is the one the last iteration solved: the same
        # voltages, now with the sensitivity fields.
        solution = _solve_once("Solving the copper sensitivity fields…")
    loaded.annotations.adaptive_settled = converged
    adaptive_info["converged"] = converged
    adaptive_info["diodes_open"] = _diode_curve.off(loaded)
    _report_open_diodes(loaded, adaptive_info["diodes_open"])
    # Report the gains the returned solution was actually solved with - i.e.
    # the gains now held in ``loaded`` (advanced only alongside a resolve, or
    # on convergence to the refined-but-within-tolerance values).
    adaptive_info["gains"] = {
        _channel_label(d.designator, d.channel_index): d.gain
        for d in loaded.annotations.directives
        if isinstance(d, RegulatorSpec) and d.adaptive_gain_eligible
    }

    return (solution, problem, via_segment_records,
            stub_pieces_by_pair, per_net_layers, adaptive_info)


# This builds millions of short coordinate lists on large boards. They are
# retained by the result and acyclic, so a full GC halfway through the build
# can do little except rescan them. Restore the caller's GC state on exit.
@paused_gc()
def build_solve_metadata(
    loaded: LoadedProject,
    problem: _pp.Problem | None = None,
    mesher_config=None,
    solver_info=None,
    via_segment_records: list[dict] | None = None,
    settings: SolveSettings | None = None,
    stub_pieces_by_pair: dict[tuple[int, int], list] | None = None,
    per_net_layers: list[GeometryLayer] | None = None,
    regulator_adaptive_gain: dict | None = None,
    mesh_failures: list[dict] | None = None,
    mesh_failed: bool = False,
    thermal_config=None,
    compact_primitives: bool = False,
    *,
    viewer_geometry: ViewerGeometry | None = None,
    report_only: bool = False,
) -> dict:
    """Collect every input the solve depended on into a serialisable dict.

    Bundled into the solution pickle so the viewer's "Properties" tab can show
    stackup, physics constants, every directive's resolved terminals, the
    solver convergence stats - everything the user might want to verify the
    tool is doing the right thing.

    By default primitive holes are writable lists. The viewer and pickle
    writers can request read-only blocks for dense holes. Pickling those
    blocks restores ordinary lists, including in earlier FYPA versions.
    The in-process viewer may supply geometry from its unchanged board.
    Only the immutable inputs are shared across metadata builds.
    The JSON-only check requests just the electrical report inputs. Its
    incomplete metadata must never be used for a solution file.
    """
    proj = loaded.extracted
    if viewer_geometry is not None and not viewer_geometry.matches(proj):
        viewer_geometry = None
    # The solve builds its heat spreading model internally. Read back the
    # model it used, since requested spreading may fall back to local cooling.
    if (thermal_config is None and getattr(solver_info, "thermal_iterations", 0)
            and getattr(settings, "electrothermal", False)):
        thermal_config = settings.thermal_config()
    nets = proj.nets
    merged_upper = {
        n.upper() for n in getattr(loaded, "merged_net_names", frozenset())
    }
    enabled = proj.enabled_copper_layer_ids()
    stackup_by_id = {s.layer_id: s for s in proj.stackup}

    def _net_name(idx: int) -> str:
        if 0 <= idx < len(nets):
            return nets[idx].name
        return "(none)"

    # Stackup - only the enabled copper layers (the ones the FEM actually uses).
    # Use the *current* module-level conductivity so a Settings-tab temperature /
    # resistivity override (which SolveSettings.apply_to_modules patches into
    # fypa.altium_geometry, and which the FEM uses) is reflected on the Setup tab
    # too - otherwise these rows show stale 20 °C values that contradict the solve.
    import fypa.altium_geometry as _geom
    stackup_rows = []
    # Layers the FEM solved with a per-layer resistivity override (the
    # module map apply_to_modules patched in). The conductivity is keyed by
    # stackup name too, because the FEM layers carry that name
    # (``"<stackup name>|<net>"``) and the current-density readers start
    # from them.
    _overridden = dict(_geom.LAYER_CONDUCTIVITY_S_PER_MM or {})
    layer_sigma_by_name: dict[str, float] = {}
    layer_rho20_by_id: dict[int, float] = {}
    _layer_rho20 = (
        settings.layer_copper_resistivity_20c_microohm_cm
        if settings is not None else {}
    ) or {}
    for lid in enabled:
        s = stackup_by_id.get(lid)
        if s is None:
            continue
        _layer_sigma = _geom.layer_copper_conductivity(lid)
        _is_override = lid in _overridden
        if _is_override:
            layer_sigma_by_name[s.name] = _layer_sigma
            if lid in _layer_rho20:
                layer_rho20_by_id[lid] = float(_layer_rho20[lid])
        sheet_conductance = s.copper_thickness_mm * _layer_sigma  # S = thickness_mm * conductivity_S_per_mm
        stackup_rows.append({
            # Temperature-corrected, as solved.
            "copper_conductivity_S_per_mm": _layer_sigma,
            "copper_resistivity_microohm_cm": 1.0e5 / _layer_sigma,
            "resistivity_override": _is_override,
            "layer_id": lid,
            "name": s.name,
            "copper_thickness_mm": s.copper_thickness_mm,
            "copper_thickness_mil": s.copper_thickness_mm / 0.0254,
            "copper_thickness_oz": s.copper_thickness_mm / 0.0348,  # 1oz copper ≈ 34.8 µm
            "dielectric_thickness_mm": s.dielectric_thickness_mm,
            "sheet_conductance_S": sheet_conductance,
            "sheet_resistance_milliohm_per_sq": 1000.0 / sheet_conductance,
            "is_plane": s.is_plane,
            "plane_net_name": s.plane_net_name,
            "next_layer_id": s.next_layer_id,
        })

    # Links absorbed by the net merge. Built before the directive summary so
    # the synthetic marker records can be appended to it below.
    merged_bridges = []
    for _b in getattr(loaded, "absorbed_bridges", ()) or ():
        _p_name = _net_name(_b.p_net_index)
        _n_name = _net_name(_b.n_net_index)
        _canon = _net_name(_b.canonical_net_index)
        merged_bridges.append({
            "designator": _b.designator,
            "resistance_ohm": float(_b.resistance),
            "resistance_str": f"{_b.resistance * 1000.0:.4g} mΩ",
            "p_net": _p_name,
            "n_net": _n_name,
            "canonical_net": _canon,
            "p_x_mm": float(_b.p_x_mm), "p_y_mm": float(_b.p_y_mm),
            "p_layer_id": int(_b.p_layer_id),
            "n_x_mm": float(_b.n_x_mm), "n_y_mm": float(_b.n_y_mm),
            "n_layer_id": int(_b.n_layer_id),
        })

    # Directive summary - what each PDN_* annotation resolved to.
    directives = []
    for d in loaded.annotations.directives:
        ch_idx = getattr(d, "channel_index", None)
        label = directive_label(d)
        common = {
            "role": type(d).__name__.replace("Spec", "").upper(),
            "designator": d.designator,
            # Indexed multi-channel directives expose ``channel_index``
            # (None for the legacy unindexed channel). ``label`` is the
            # human-friendly form ("U5" or "U5#1") for tables/headers.
            "channel_index": ch_idx,
            "label": label,
            "schdoc": d.schdoc_name,
            "from_pdn_json": (d.designator or "").upper() in getattr(
                loaded, "pdn_designators", frozenset()),
        }
        if isinstance(d, SourceSpec):
            common["value"] = d.voltage
            common["unit"] = "V"
            common["value_str"] = f"{d.voltage:.4g} V"
            common["terminals"] = {
                "P": _terminal_summary(d.p, nets),
                "N": _terminal_summary(d.n, nets),
            }
            _export_remote_sense(common, d.sense_p, d.sense_n, nets)
            _export_limits(common, d, ("v_min", "v_max"))
        elif isinstance(d, SinkSpec):
            common["value"] = d.current
            common["unit"] = "A"
            common["value_str"] = f"{d.current * 1000:.4g} mA"
            common["terminals"] = {
                "P": _terminal_summary(d.p, nets),
                "N": _terminal_summary(d.n, nets),
            }
            # Optional PDN_MIN_V - minimum acceptable rail voltage at the
            # sink's P terminal. The viewer's Nodes table renders a per-pin
            # margin / pass-fail column off this. ``None`` when unset.
            # PDN_MAX_V is its upper counterpart.
            _export_limits(common, d, ("min_voltage", "max_voltage"))
        elif isinstance(d, ResistorSpec):
            common["value"] = d.resistance
            common["unit"] = "Ohm"
            common["value_str"] = f"{d.resistance * 1000:.4g} mOhm"
            # A reverse-biased diode is solved as OFF_OHM, well below the
            # not-fitted threshold, so it is flagged open by its state: the rail
            # grouping must not join the two rails across it.
            reverse_open = bool(getattr(d, "reverse_open", False))
            common["is_open"] = reverse_open or d.resistance >= OPEN_SERIES_OHMS
            # A diode's forward drop: its loss is V x I across it, not the
            # slope resistance's I^2 R (the heat export for FYTA reads it).
            if getattr(d, "forward_v", None):
                common["forward_v"] = float(d.forward_v)
            if reverse_open:
                common["value_str"] = "open (reverse-biased)"
            common["terminals"] = {
                "P": _terminal_summary(d.p, nets),
                "N": _terminal_summary(d.n, nets),
            }
        elif isinstance(d, RegulatorSpec):
            common["value"] = d.voltage
            common["unit"] = "V"
            value_str = f"V={d.voltage:.4g} V, gain={d.gain:.3g}"
            if d.quiescent_current > 0:
                value_str += f", Iq={d.quiescent_current * 1000:.4g} mA"
            if getattr(d, "smps_topology", None):
                value_str += f", topo={d.smps_topology}"
            common["value_str"] = value_str
            common["gain"] = d.gain
            common["quiescent_current"] = d.quiescent_current
            common["adaptive_gain_eligible"] = d.adaptive_gain_eligible
            if d.regulator_type is not None:
                common["regulator_type"] = d.regulator_type
                common["efficiency"] = d.efficiency
            if getattr(d, "smps_topology", None):
                common["smps_topology"] = d.smps_topology
            if getattr(d, "phase_nets", None):
                common["phase_nets"] = list(d.phase_nets)
            phases = (len(d.phase_nets) if getattr(d, "phase_nets", None)
                      else 1 + sum(1 for leg in d.switch_path_legs or ()
                                   if leg.kind == "phase"))
            if phases > 1:
                common["phases"] = phases
            if getattr(d, "freewheel_duty", None):
                common["freewheel_duty"] = d.freewheel_duty
            if getattr(d, "switch_path_legs", None):
                common["switch_path_legs"] = [
                    {
                        "designator": leg.designator,
                        "kind": leg.kind,
                        "coeff": leg.coeff,
                        "resistance_ohm": leg.resistance,
                    }
                    for leg in d.switch_path_legs
                ]
            common["terminals"] = {
                "OUT_P": _terminal_summary(d.out_p, nets),
                "OUT_N": _terminal_summary(d.out_n, nets),
                "IN_P":  _terminal_summary(d.in_p, nets),
                "IN_N":  _terminal_summary(d.in_n, nets),
            }
            _export_remote_sense(common, d.out_sense_p, d.out_sense_n, nets)
            _export_limits(common, d, (
                "v_min", "v_max", "dropout", "vin_min", "vin_max"))
        directives.append(common)

    active_nets = sorted({_net_name(i) for i in _collect_active_nets(
        loaded.annotations.directives, proj)})
    # The nets this run actually solved: those a directive left in the FEM
    # touches. A rail with none of them (left out in the Run chooser, or
    # open-loop) has nothing to show - the Rails control greys its eye.
    solved_nets = sorted({_net_name(i) for i in _collect_active_nets(
        [d for d in loaded.annotations.directives
         if not getattr(d, "solve_excluded", False)], proj)})

    # Per-via segment records (one entry per inserted coupling Resistor),
    # returned alongside the Problem from build_problem so we can ship the
    # exact per-hop R to the viewer. Empty when the caller didn't pass them.
    segment_records: list[dict] = list(via_segment_records or [])

    # Bucket segments by (x, y, net_index) so each via in `vias` can carry
    # its own list. Rounding keeps coincident vias from drifting due to
    # float noise; 1 µm tolerance is well below any meaningful via spacing.
    def _site_key(x, y, net_i):
        return (round(float(x) * 1000.0), round(float(y) * 1000.0), int(net_i))

    segments_by_site: dict[tuple[int, int, int], list[dict]] = {}
    for i, seg in enumerate(segment_records):
        _gil_yield(i)
        k = _site_key(seg["x_mm"], seg["y_mm"], seg["net_index"])
        segments_by_site.setdefault(k, []).append({
            "layer_a": seg["layer_a"],
            "layer_b": seg["layer_b"],
            "hop_length_mm": seg["hop_length_mm"],
            "resistance_ohm": seg["resistance_ohm"],
            "is_conductive_fill": bool(seg.get("is_conductive_fill", False)),
            "via_kind": seg.get("via_kind"),
            "plating_mm": seg.get("plating_mm"),
        })

    # Compact via list for the viewer's marker overlay and per-via current /
    # power calc: location, net, span, drill, AND the per-segment resistance
    # list the FEM actually inserted (so the viewer doesn't have to re-derive
    # it). ~100-300 bytes per via - negligible pickle bloat for typical boards.
    vias = []
    for i, v in enumerate(proj.vias):
        _gil_yield(i)
        site_segments = segments_by_site.get(
            _site_key(v.center.x, v.center.y, v.net_index), []
        )
        ipc_type = int(getattr(v, "ipc4761_via_type", 0) or 0)
        fill_mat = str(getattr(v, "fill_material", "") or "")
        vias.append({
            "x_mm": v.center.x,
            "y_mm": v.center.y,
            "net": _net_name(v.net_index),
            "diameter_mm": v.diameter_mm,
            "hole_diameter_mm": v.hole_diameter_mm,
            "layer_start": v.layer_start,
            "layer_end": v.layer_end,
            # through / blind / buried / micro - the same classification
            # the coupling sites pick their plating from.
            "via_kind": _classify_via(
                v.layer_start, v.layer_end,
                _via_pad_layer_span(v.layer_start, v.layer_end, enabled),
                enabled, float(v.hole_diameter_mm)),
            "unconnected_layer_ids": [
                int(i) for i in getattr(v, "unconnected_layer_ids", ())],
            "segments": site_segments,
            "ipc4761_via_type": ipc_type,
            "ipc4761_label": ipc4761_label(ipc_type, fill_mat),
            "fill_material": fill_mat,
            "is_conductive_fill": _resolve_conductive_fill(ipc_type, fill_mat),
        })

    # Plated through-hole pads - same coupling-site treatment as vias in the
    # FEM (see ``_via_through_holes``), so we ship them to the viewer with the
    # same shape as ``vias`` for the marker / 3D cylinder overlay. Span is the
    # full enabled copper stack (Altium pads have no blind/buried span).
    # Non-plated through holes (NPTH) - mechanical / mounting holes with no
    # copper barrel and no net. They carry no electrical role, so they are
    # NOT coupled into the FEM like plated through holes; they are shipped
    # to the viewer purely for the "Non Plated TH" Board Features overlay.
    npth: list[dict] = []
    pths: list[dict] = []
    if enabled:
        pth_layer_start = enabled[0]
        pth_layer_end = enabled[-1]
        comp_des_by_idx = {i: c.designator
                            for i, c in enumerate(proj.pcb_components)}
        for i, p in enumerate(proj.pads):
            _gil_yield(i)
            if not p.is_through_hole:
                continue
            if not getattr(p, "is_plated", True):
                # NPTH: draw it as a hole, not a plated barrel. Use the
                # drilled hole diameter, falling back to the pad extent for
                # the rare hole-less mechanical pad.
                npth_d = float(p.hole_mm) or max(
                    float(p.width_mm), float(p.height_mm))
                if npth_d > 0:
                    rec = {
                        "x_mm": p.center.x,
                        "y_mm": p.center.y,
                        "diameter_mm": npth_d,
                    }
                    rec.update(_slot_record_fields(p))
                    npth.append(rec)
                continue
            site_segments = segments_by_site.get(
                _site_key(p.center.x, p.center.y, p.net_index), []
            )
            diameter_mm = float(max(custom_pad_size(p) or (p.width_mm, p.height_mm)))
            comp_des = comp_des_by_idx.get(p.component_index, "")
            designator = (f"{comp_des}-{p.designator}" if comp_des
                          else str(p.designator))
            pth_rec = {
                "x_mm": p.center.x,
                "y_mm": p.center.y,
                "net": _net_name(p.net_index),
                "diameter_mm": diameter_mm,
                "hole_diameter_mm": float(p.hole_mm),
                "layer_start": pth_layer_start,
                "layer_end": pth_layer_end,
                "designator": designator,
                "segments": site_segments,
                # Through-hole pads have no IPC-4761 row in Altium - show
                # an em-dash so the Vias-tab column is uniform.
                "ipc4761_via_type": 0,
                "ipc4761_label": "-",
                "fill_material": "",
                "is_conductive_fill": False,
            }
            pth_rec.update(_slot_record_fields(p))
            pths.append(pth_rec)

    # ``problem`` is None on the editor-mode stub path (an Altium project
    # loaded without any SOURCE/REGULATOR directive, opened for manual setup
    # like a Gerber import) - no FEM was assembled, so the network-derived
    # counts are simply zero.
    via_coupling_count = sum(
        1 for n in problem.networks
        # Heuristic: coupling networks have exactly 2 connections + 1 Resistor.
        if len(n.connections) == 2 and len(n.elements) == 1
    ) if problem is not None else 0

    viewer_records = {} if report_only else _viewer_records(
        loaded, enabled, _net_name, per_net_layers, stub_pieces_by_pair,
        compact_primitives, viewer_geometry)

    # Give every absorbed link a directive record so it renders exactly like a
    # hand-written PDN_ROLE=SERIES: same RESISTOR role, so the same square
    # marker, the same legend row, the same Setup entry. Without this the user
    # sees nothing on the canvas for a part FYPA silently shorted, which is
    # precisely the case they most need to notice. ``auto_bridged`` lets the UI
    # label it as inferred rather than annotated.
    for _mb in merged_bridges:
        _shorted = (f"{_mb['p_net']} \u2194 {_mb['n_net']}"
                    if _mb["p_net"] != _mb["n_net"] else _mb["canonical_net"])
        directives.append({
            # Its own role, not RESISTOR. An absorbed link's two pads both
            # report the surviving net after the merge, so a RESISTOR record
            # would be gated by the marker overlay's "is this net on a visible
            # rail?" test and vanish whenever the user is looking at anything
            # but that rail. AUTO_BRIDGE gets its own legend row, and the
            # overlay's rail gate also matches it on ``shorted_nets``, so it
            # shows whenever either shorted net is on a visible rail.
            "role": "AUTO_BRIDGE",
            "designator": _mb["designator"],
            "channel_index": None,
            "label": _mb["designator"],
            "schdoc": "(auto-bridge)",
            "value": _mb["resistance_ohm"],
            "unit": "\u03a9",
            "value_str": _mb["resistance_str"],
            "auto_bridged": True,
            "shorted_nets": _shorted,
            "terminals": {
                "P": {"pin_count": 1, "pins": [{
                    "pad": "1", "layer_id": _mb["p_layer_id"],
                    "net": _mb["canonical_net"],
                    "x_mm": _mb["p_x_mm"], "y_mm": _mb["p_y_mm"],
                    "area_mm2": 0.0,
                }]},
                "N": {"pin_count": 1, "pins": [{
                    "pad": "2", "layer_id": _mb["n_layer_id"],
                    "net": _mb["canonical_net"],
                    "x_mm": _mb["n_x_mm"], "y_mm": _mb["n_y_mm"],
                    "area_mm2": 0.0,
                }]},
            },
        })

    from fypa.altium.variants import variant_metadata

    from fypa.allegro import is_allegro_path
    from fypa.design_source import is_kicad_without_schematic
    from fypa.kicad import is_kicad_path

    return {
        # "kicad" / "allegro" for those designs; absent for Altium (the long-standing
        # default) - see fypa.design_source.source_kind.
        **({"source_kind": "kicad"} if is_kicad_path(proj.prjpcb_path) else {}),
        **({"source_kind": "allegro"} if is_allegro_path(proj.prjpcb_path) else {}),
        # A KiCad board read without its .kicad_sch beside it (recorded here,
        # as the disk may differ when the solve is opened again later).
        **({"kicad_no_schematic": True}
           if is_kicad_without_schematic(proj.prjpcb_path) else {}),
        "project_name": proj.prjpcb_path.stem,
        "prjpcb_path": str(proj.prjpcb_path),
        "pcbdoc_path": str(proj.pcbdoc_path),
        # The Altium files this design was read from, path -> (modified
        # time, size), as set by the solve worker; None when not recorded.
        # The viewer compares them with the disk to say the design changed
        # (fypa.viewer.design_watch).
        "design_files": (dict(getattr(loaded, "design_files", None) or {})
                         or None),
        # Assembly variant this design was loaded with (Properties picker,
        # Bridges banner); None for designs without Altium variants.
        "variant": variant_metadata(loaded),
        # Altium user-origin (Board6/ORIGINX,ORIGINY) in mm. Every x_mm/y_mm
        # in this metadata - and the mesh vertices in the bundled solution -
        # has already had this subtracted, so coordinates are in Altium's
        # displayed frame. Absolute (file) coords: relative + board_origin.
        "board_origin_mm": {
            "x": float(proj.board_origin_mm.x),
            "y": float(proj.board_origin_mm.y),
        },
        "extraction_summary": {
            "tracks": len(proj.tracks),
            "arcs": len(proj.arcs),
            "vias": len(proj.vias),
            "pads": len(proj.pads),
            "regions": len(proj.regions),
            "shape_based_regions": len(proj.shape_based_regions),
            "fills": len(proj.fills),
            "pcb_components": len(proj.pcb_components),
            "nets": len(proj.nets),
            "sch_components": len(proj.sch_components),
        },
        "enabled_copper_layer_ids": enabled,
        # Altium PlaneClearance rule (anti-pad gap around a foreign-net
        # via): the What-If via punch tool's default repour clearance.
        "plane_clearance_mm": float(getattr(proj, "plane_clearance_mm", 0.0)
                                    or 0.0),
        "stackup": stackup_rows,
        # This run's choice of loads and copper sensitivity (Run chooser,
        # Settings > Copper sensitivity), so the viewer can say why a load
        # has no Copper ROI field or wasn't solved.
        "run_choice": {
            "loads_off": sorted(RUN_LOADS_OFF),
            "regulators_lumped": sorted(RUN_REGULATORS_LUMPED),
            # Each lumped regulator this run actually solved as a load, and
            # the input current it drew (amps).
            "lumped_currents": {
                label: float(spec.current)
                for label, spec in (getattr(loaded, "lumped_regulators", ())
                                    or ())},
            "copper_sensitivity": bool(COPPER_SENSITIVITY),
            "sensitivity_loads_off": sorted(SENSITIVITY_LOADS_OFF),
            "sensitivity_per_rail": bool(SENSITIVITY_PER_RAIL),
        },
        "physics_constants": {
            # Read the *current* module-level values so a Settings-tab
            # override is faithfully recorded in the saved pickle.
            "copper_conductivity_S_per_mm": (
                __import__(
                    "fypa.altium_geometry",
                    fromlist=["COPPER_CONDUCTIVITY_S_PER_MM"],
                ).COPPER_CONDUCTIVITY_S_PER_MM
            ),
            "copper_resistivity_ohm_mm": COPPER_RESISTIVITY_OHM_MM,
            # 1 Ω·mm = 1e-3 Ω·m; 1 Ω·mm = 1e5 µΩ·cm.
            "copper_resistivity_ohm_m": COPPER_RESISTIVITY_OHM_MM * 1.0e-3,
            "copper_resistivity_microohm_cm": COPPER_RESISTIVITY_OHM_MM * 1.0e5,
            # Settings-tab-tunable knobs (recorded so the next viewer open
            # restores them faithfully). Defaults reflect the dataclass.
            "temperature_c": (
                settings.temperature_c if settings is not None else 20.0
            ),
            "copper_temp_coefficient_per_c": (
                settings.copper_temp_coefficient_per_c
                if settings is not None else 0.00393
            ),
            "copper_resistivity_20c_microohm_cm": (
                settings.copper_resistivity_20c_microohm_cm
                if settings is not None
                else COPPER_RESISTIVITY_OHM_MM * 1.0e5
            ),
            # Per-layer overrides: the 20 °C inputs (by layer id, so
            # SolveSettings.from_metadata restores the form) and the
            # temperature-corrected conductivity the FEM used (by stackup
            # name, for solve_copper_conductivity(metadata, layer_name)).
            "layer_copper_resistivity_20c_microohm_cm": layer_rho20_by_id,
            "layer_copper_conductivity_S_per_mm": layer_sigma_by_name,
            "plating_thickness_mm": PLATING_THICKNESS_MM,
            "plating_blind_mm": PLATING_BLIND_MM,
            "plating_buried_mm": PLATING_BURIED_MM,
            "plating_microvia_mm": PLATING_MICROVIA_MM,
            "fallback_via_resistance_ohm": FALLBACK_VIA_RESISTANCE_OHM,
            "coupling_resistance_ohm": COUPLING_RESISTANCE_OHM,
            "area_weighted_pin_coupling": AREA_WEIGHTED_PIN_COUPLING,
            "conductive_fill_resistivity_ohm_mm":
                CONDUCTIVE_FILL_RESISTIVITY_OHM_MM,
            "conductive_fill_mode": CONDUCTIVE_FILL_MODE,
            "note_via_resistance": (
                "Per-via inter-layer resistance is computed from the via's "
                "drill diameter, the plating thickness for its type above "
                "(through / PTH, blind, buried, microvia), and the "
                "z-distance between the centres of the two copper layers it "
                "bridges: R = rho_Cu * L_hop / (pi * (r_outer^2 - r_inner^2)). "
                "Vias with an IPC-4761 conductive fill (copper / silver paste "
                "and the like) add a parallel fill-rod resistor of resistivity "
                "conductive_fill_resistivity_ohm_mm, so R_hop = R_wall || "
                "R_fill. Hops where the geometry is unknown fall back to "
                "fallback_via_resistance_ohm."
            ),
            "note_coupling_resistance": (
                "When a directive terminal has multiple pins, each pin attaches "
                "to a per-pin NodeID coupled back to the main terminal NodeID "
                "via this resistance (padne star-coupling convention). When "
                "area_weighted_pin_coupling is true, each pin's resistance is "
                "scaled as R_i = R * A_mean / A_i so larger pads take more "
                "current at equal copper potential."
            ),
        },
        "directives": directives,
        # Links the net-merge pass absorbed (Net Ties, 0 Ω resistors, wire
        # jumpers, and any SERIES the user gave a sub-milliohm value). They
        # are no longer directives - the merge collapsed their two nets into
        # one - but they ARE still physically modelled as a same-net bridge
        # resistor, and the user needs to see which nets got shorted and
        # where. Drives both the SERIES markers and the Setup tab's
        # "Bridged / shorted nets" table.
        "merged_bridges": merged_bridges,
        # Every part that joins two nets, and what FYPA did with it - the
        # Bridges tab's model. Includes parts nothing models yet, which is
        # the point: those are the ones whose copper is missing from the FEM.
        "bridge_candidates": collect_bridge_candidates(loaded),
        "net_canonical": build_net_canonical_map(
            proj.compiled_netlist,
            # Merged-away names are still in ``proj.nets`` but own no copper,
            # so they must not veto a legitimate alias fold.
            pcb_net_names={
                n.name for n in proj.nets
                if n.name.upper() not in merged_upper
            },
        ),
        "active_nets": active_nets,
        "solved_nets": solved_nets,
        "vias": vias,
        "pths": pths,
        "npth": npth,
        **viewer_records,
        "annotation_warnings": list(loaded.annotations.warnings),
        "annotation_errors": list(loaded.annotations.errors),
        # Per-rail "won't be solved" notices (single-type rails) - surfaced as
        # an active popup by the viewer on load / after Solve.
        "open_loop_rails": list(
            getattr(loaded.annotations, "open_loop_rails", [])
        ),
        # Per-net "source & sink on disconnected copper" notices - surfaced as
        # an active popup by the viewer on load / after Solve.
        "connectivity_breaks": list(
            getattr(loaded.annotations, "connectivity_breaks", [])
        ),
        # Parts joining a solved rail to copper outside the FEM - advisory,
        # surfaced by the viewer as a non-blocking notice.
        "unannotated_bridges": list(
            getattr(loaded.annotations, "unannotated_bridges", [])
        ),
        # ``mesh_failures`` carries the records the viewer highlights; it can
        # legitimately be EMPTY on a real failure, because the degenerate
        # sliver that makes Triangle abort is the same geometry
        # ``_build_stub_record`` rejects. Anything asking "did meshing fail?"
        # must read ``mesh_failed`` - testing the list for truthiness lets a
        # failed solve pass as a successful one.
        "mesh_failures": list(mesh_failures or []),
        "mesh_failed": bool(mesh_failed) or bool(mesh_failures),
        "fem_stats": {
            "padne_layer_count": len(problem.layers) if problem is not None else 0,
            "padne_network_count": (
                len(problem.networks) if problem is not None else 0
            ),
            "via_coupling_network_count": via_coupling_count,
        },
        "mesher_config": mesh_metadata(settings, mesher_config),
        # Electro-thermal settings actually used, so reopening a cached
        # solve restores the checkbox and the reported rise means something.
        "thermal_config": (
            {
                "enabled": bool(thermal_config.enabled),
                "heat_transfer_w_per_m2k": float(
                    thermal_config.heat_transfer_w_per_m2k),
                "max_iterations": int(thermal_config.max_iterations),
                "tolerance_c": float(thermal_config.tolerance_c),
                "spreading": (getattr(thermal_config, "board", None) is not None
                              or bool(getattr(solver_info, "thermal_spreading", False))),
            } if thermal_config is not None else None
        ),
        "solver_stats": (
            {
                "residual_norm": float(solver_info.residual_norm),
                "ground_node_current_A": float(solver_info.ground_node_current),
            } if solver_info is not None else None
        ),
        "regulator_adaptive_gain": regulator_adaptive_gain,
    }


def _viewer_records(loaded, enabled, _net_name, per_net_layers, stub_pieces_by_pair,
                    compact_primitives, viewer_geometry):
    """Build only the extra records needed by the viewer and saved solutions."""
    import numpy as np
    from fypa.lean_solution import primitive_holes

    proj = loaded.extracted
    hole_blocks = None
    if compact_primitives:
        hole_blocks = viewer_geometry.hole_blocks() if viewer_geometry is not None else {}

    # Pad outlines for the viewer's Overlays control (the Pads row) -
    # every SMT or
    # through-hole pad reduced to its exterior copper polygon (no drill
    # subtraction) plus the list of enabled copper layer_ids it sits on.
    # SMT pads live on one layer; through-hole / multi-layer pads span the
    # full enabled stack. Pickle cost is small (~tens of KB on typical
    # boards) and the viewer needs no shapely / extract_project access.
    pads_outline: list[dict] = []
    if enabled:
        comp_des_by_idx_p = {i: c.designator
                             for i, c in enumerate(proj.pcb_components)}
        # Non-plated through holes have their own overlay. Extract all other
        # exterior rings in one GEOS pass. Missing shapes and non-polygons
        # contribute zero points, as on the scalar path.
        pads = [p for p in proj.pads
                if not (p.is_through_hole and not getattr(p, "is_plated", True))]
        points, ends = pad_exteriors(pads, _batch_pad_outer_shapes, viewer_geometry)
        start = 0
        for i, (p, end) in enumerate(zip(pads, ends)):
            _gil_yield(i)
            ring = points[start:end].tolist()
            start = end
            if len(ring) < 3:
                continue
            if p.is_through_hole or p.layer_id == 74:  # 74 = Multi-Layer
                layer_ids = list(enabled)
            elif p.layer_id in enabled:
                layer_ids = [p.layer_id]
            else:
                continue
            # Pads with a per-layer pad stack (different shape/size on
            # different layers) carry a layer_id → ring map so the overlay
            # draws the correct shape on each board side. Only populated for
            # layers whose outline differs from the default (top) ``ring``;
            # the viewer falls back to ``outline`` for any missing layer.
            outline_by_layer: dict[str, list] = {}
            if getattr(p, "layer_variations", ()):
                for lid in layer_ids:
                    lshape = _pad_outer_shape(p, lid)
                    lext = getattr(lshape, "exterior", None) if lshape else None
                    if lext is None or lext.is_empty:
                        continue
                    lring = shapely.get_coordinates(lext).tolist()
                    if len(lring) >= 3 and lring != ring:
                        outline_by_layer[str(lid)] = lring
            custom_size = custom_pad_size(p)
            pad_w, pad_h = custom_size or (p.width_mm, p.height_mm)
            comp_des = comp_des_by_idx_p.get(p.component_index, "")
            designator = (f"{comp_des}-{p.designator}" if comp_des
                          else str(p.designator))
            pads_outline.append({
                "outline": ring,
                "outline_by_layer": outline_by_layer,
                "layer_ids": layer_ids,
                "is_through_hole": bool(p.is_through_hole),
                "is_smt": bool(p.is_smt),
                "designator": designator,
                "net": _net_name(p.net_index),
                "width_mm": float(pad_w),
                "height_mm": float(pad_h),
                "hole_mm": float(p.hole_mm),
                "shape_code": int(PAD_SHAPE_CUSTOM if custom_size else p.shape),
                "rotation_deg": float(p.rotation_deg),
                "corner_radius_pct": int(p.corner_radius_pct),
                "x_mm": float(p.center.x),
                "y_mm": float(p.center.y),
            })

    # Per-primitive copper records for the viewer's click-to-select
    # feature. Mirrors the per-(layer, net) ``all_copper`` polygons but
    # preserves individual track / arc / region / shape-based-region /
    # fill records so the viewer can identify the exact primitive under
    # the cursor and show its geometric properties. Vias and pads are
    # already individually recorded above. Netless primitives are
    # included (with ``net="(none)"``, mirroring ``_net_name``) so
    # unrouted copper stays selectable in the viewer.
    primitives: dict[str, list[dict]] = {
        "tracks": [],
        "arcs": [],
        "regions": [],
        "shape_based_regions": [],
        "fills": [],
    }
    # Artwork on a negative internal-plane layer (boundary / split lines) is not
    # copper - it's excluded from the rendered geometry (altium_geometry), so
    # skip it here too, leaving only the selectable plane sheet emitted below.
    plane_layer_ids = _plane_layer_ids(proj)
    for i, t in enumerate(proj.tracks):
        _gil_yield(i)
        if int(t.layer_id) in plane_layer_ids:
            continue
        primitives["tracks"].append({
            "id": len(primitives["tracks"]),
            "kind": "track",
            "layer_id": int(t.layer_id),
            "layer_ids": _primitive_visible_layer_ids(
                t.layer_id, t.net_index, enabled, plane_layer_ids),
            "net": _net_name(t.net_index),
            "ax": float(t.a.x), "ay": float(t.a.y),
            "bx": float(t.b.x), "by": float(t.b.y),
            "width_mm": float(t.width_mm),
            "is_polygon_outline": bool(t.is_polygon_outline),
            "is_keepout": bool(t.is_keepout),
        })
    for i, a in enumerate(proj.arcs):
        _gil_yield(i)
        if int(a.layer_id) in plane_layer_ids:
            continue
        primitives["arcs"].append({
            "id": len(primitives["arcs"]),
            "kind": "arc",
            "layer_id": int(a.layer_id),
            "layer_ids": _primitive_visible_layer_ids(
                a.layer_id, a.net_index, enabled, plane_layer_ids),
            "net": _net_name(a.net_index),
            "cx": float(a.center.x), "cy": float(a.center.y),
            "radius_mm": float(a.radius_mm),
            "start_angle_deg": float(a.start_angle_deg),
            "end_angle_deg": float(a.end_angle_deg),
            "width_mm": float(a.width_mm),
            "is_keepout": bool(a.is_keepout),
        })
    for i, rg in enumerate(proj.regions):
        _gil_yield(i)
        if int(rg.layer_id) in plane_layer_ids:
            continue
        primitives["regions"].append({
            "id": len(primitives["regions"]),
            "kind": "region",
            "layer_id": int(rg.layer_id),
            "layer_ids": _primitive_visible_layer_ids(
                rg.layer_id, rg.net_index, enabled, plane_layer_ids),
            "net": _net_name(rg.net_index),
            "outline": [[float(p.x), float(p.y)] for p in rg.outline],
            "holes": primitive_holes(rg.holes, hole_blocks),
            "kind_code": int(rg.kind),
            "is_polygon_outline": bool(rg.is_polygon_outline),
            "is_keepout": bool(rg.is_keepout),
            "is_board_cutout": bool(rg.is_board_cutout),
            "polygon_index": int(rg.polygon_index),
        })
    # Shape-based regions: outline can contain arc segments. The saved
    # ``outline`` is a tessellated polyline (so the viewer can hit-test
    # with a plain shapely polygon); ``arc_edge_count`` is reported in
    # the properties panel.
    for i, rg in enumerate(proj.shape_based_regions):
        _gil_yield(i)
        if int(rg.layer_id) in plane_layer_ids:
            continue
        pts: list[list[float]] = []
        arc_count = 0
        n = len(rg.outline)
        for vi in range(n):
            v = rg.outline[vi]
            pts.append([float(v.pos.x), float(v.pos.y)])
            if v.is_arc:
                arc_count += 1
                start = math.radians(v.start_angle_deg)
                sweep = _ccw_sweep(v.start_angle_deg, v.end_angle_deg)
                steps = max(2, int(abs(sweep) / math.radians(12.0)) + 1)
                # Vectorised over k - same float64 values as the per-point loop.
                ks = np.arange(1, steps)
                angs = start + sweep * ks / steps
                cx, cy = float(v.center.x), float(v.center.y)
                xs = cx + v.radius_mm * np.cos(angs)
                ys = cy + v.radius_mm * np.sin(angs)
                pts.extend([list(p) for p in zip(xs.tolist(), ys.tolist())])
        primitives["shape_based_regions"].append({
            "id": len(primitives["shape_based_regions"]),
            "kind": "shape_based_region",
            "layer_id": int(rg.layer_id),
            "layer_ids": _primitive_visible_layer_ids(
                rg.layer_id, rg.net_index, enabled, plane_layer_ids),
            "net": _net_name(rg.net_index),
            "outline": pts,
            "holes": primitive_holes(rg.holes, hole_blocks),
            "arc_edge_count": arc_count,
            "kind_code": int(rg.kind),
            "is_polygon_outline": bool(rg.is_polygon_outline),
            "is_keepout": bool(rg.is_keepout),
            "is_board_cutout": bool(rg.is_board_cutout),
            "polygon_index": int(rg.polygon_index),
        })
    for i, f in enumerate(proj.fills):
        _gil_yield(i)
        if int(f.layer_id) in plane_layer_ids:
            continue
        primitives["fills"].append({
            "id": len(primitives["fills"]),
            "kind": "fill",
            "layer_id": int(f.layer_id),
            "layer_ids": _primitive_visible_layer_ids(
                f.layer_id, f.net_index, enabled, plane_layer_ids),
            "net": _net_name(f.net_index),
            "x1_mm": float(f.x1_mm), "y1_mm": float(f.y1_mm),
            "x2_mm": float(f.x2_mm), "y2_mm": float(f.y2_mm),
            "rotation_deg": float(f.rotation_deg),
            "is_keepout": bool(f.is_keepout),
        })
    if viewer_geometry is not None and hole_blocks:
        viewer_geometry.remember_holes(hole_blocks)

    # Internal-plane copper is a flooded negative sheet synthesised in
    # altium_geometry - it has no Altium source primitive, so without this it
    # would be unselectable in the viewer. Emit one selectable record per plane
    # polygon (from the computed plane geometry) so a click hit-tests and
    # selects the plane just like a polygon fill, with its anti-pad holes
    # carried through for an accurate outline.
    primitives["planes"] = []
    for gl in (per_net_layers or []):
        if not getattr(gl, "is_plane", False):
            continue
        shape = getattr(gl, "shape", None)
        if shape is None or shape.is_empty:
            continue
        net = _net_name(gl.plane_net_index)
        polys = (list(shape.geoms)
                 if shape.geom_type == "MultiPolygon" else [shape])
        for poly in polys:
            ext = getattr(poly, "exterior", None)
            if ext is None or ext.is_empty:
                continue
            primitives["planes"].append({
                "id": len(primitives["planes"]),
                "kind": "plane",
                "layer_id": int(gl.layer_id),
                "net": net,
                "outline": shapely.get_coordinates(ext).tolist(),
                "holes": [shapely.get_coordinates(h).tolist()
                          for h in getattr(poly, "interiors", [])
                          if not h.is_empty],
                "is_keepout": False,
            })

    # Stub copper - pieces the FEM stub filter dropped. Each entry carries
    # the layer_id, net name, and the polygon's exterior ring (and any
    # holes) so the viewer can redraw them as a neutral grey overlay,
    # preserving the visual "yes, copper exists here" cue even though no
    # FEM result is computed for them.
    stubs = stub_records(stub_pieces_by_pair or {}, _net_name, _build_stub_record)

    # Per-(layer, net) copper outline rings for every net on the board -
    # active rails, other rails, and signal nets alike. Lets the viewer's
    # Overlays control draw copper that doesn't belong to the currently
    # selected rail. Rings stored as float32 (x, y) arrays - same
    # compact representation used by ``stubs``.
    all_copper: list[dict] = _build_all_copper_records(
        per_net_layers, _net_name, remember=True,
    )

    # Silkscreen lines, component bounding boxes and reference-designator
    # text for the viewer's Overlays control (Board tab).
    overlay_records = _build_overlay_records(proj, _net_name)

    return {
        "pads": pads_outline,
        "stubs": stubs,
        "all_copper": all_copper,
        # Copper of nets the low-Ω merge folded into another, under the
        # ORIGINAL name - the hover's "Net: HS_SNS → +12V".
        "premerged_copper": build_premerged_copper_records(loaded, viewer_geometry),
        "primitives": primitives,
        # Overlays-control geometry (Board tab): silkscreen lines,
        # component bounding boxes, reference-designator text.
        "silkscreen": overlay_records["silkscreen"],
        "components": overlay_records["components"],
        "designators": overlay_records["designators"],
        # Closed polyline (list of [x_mm, y_mm]) of the PCB's mechanical
        # board outline. Empty list when the project has no outline.
        # Drawn as the "Show board outline" overlay in the viewer.
        "board_outline": [[float(p.x), float(p.y)]
                          for p in proj.board_outline],
    }


def _export_remote_sense(common: dict, sense_p, sense_n, nets) -> None:
    """Record a source's / regulator's remote-sense pads in its metadata
    entry (``remote_sense: {"P": …, "N": …}``, a side omitted when it
    senses locally). Kept out of ``terminals``: a sense line carries no
    current, so it is not a terminal the topology draws."""
    sense = {k: _terminal_summary(t, nets)
             for k, t in (("P", sense_p), ("N", sense_n)) if t is not None}
    if sense:
        common["remote_sense"] = sense


def _export_limits(common: dict, d, names: tuple[str, ...]) -> None:
    """Copy a directive's optional check limits (volts) into its metadata
    entry under the same names; one left unset is omitted."""
    for name in names:
        value = getattr(d, name, None)
        if value is not None:
            common[name] = float(value)


def _terminal_summary(term, nets) -> dict:
    """Compact terminal summary for the metadata dict.

    ``term`` is ``None`` for the N side of a single-net (PDN_NET) directive -
    an ideal 0 Ω return with no copper; report it as such."""
    if term is None:
        return {"pin_count": 0, "pins": [], "ideal_return": True}
    pins = []
    for pin in term.pins:
        net_name = (nets[pin.net_index].name
                    if 0 <= pin.net_index < len(nets) else "(none)")
        # Keep ``pad`` as the raw pad designator so Unlock seeding of
        # PDN_*_PINS fields stays resolvable (``"1"``, not ``"J2-1"``).
        # ``component`` + ``pad_label`` cover multi-DES display.
        entry = {
            "pad": pin.pad_designator,
            "layer_id": pin.layer_id,
            "net": net_name,
            "x_mm": pin.point.x,
            "y_mm": pin.point.y,
            "area_mm2": _pin_area_mm2(pin),
        }
        if pin.component_designator:
            entry["component"] = pin.component_designator
            entry["pad_label"] = (
                f"{pin.component_designator}-{pin.pad_designator}"
            )
        pins.append(entry)
    return {
        "pin_count": len(pins),
        "pins": pins,
        # The net the directive named (PDN_*_NET) - shown by the Setup tab;
        # may differ from the pins' PCB net names when resolved via local sheet
        # label (see ``resolved_via_local``).
        "requested_net": getattr(term, "requested_net", None),
        "resolved_via_local": getattr(term, "resolved_via_local", False),
    }


def _collect_pin_xys_per_layer_net(
    directives,
    absorbed_bridges=(),
) -> dict[tuple[int, int], list[tuple[float, float]]]:
    """Index every directive pin by (layer_id, net_index) → list of (x, y).

    Used by :func:`_filter_stub_pieces` to decide which disjoint copper
    sub-pieces are anchored by a SOURCE/SINK/REGULATOR/SERIES pin.

    The two pads of every absorbed low-Ω link count too, on its canonical
    net. The merge drops the part's directive, but build_problem re-emits it
    as a coupling resistor at those pads - so copper reached only through
    such parts is anchored by them. A hot-swap sense node is the usual case:
    the copper between the sense resistor and the FET has no via, and both
    parts merge, so without this the stub filter dropped it as floating and
    the re-emitted links snapped to whatever copper was nearest, leaving the
    input side cut off from the rail it feeds.
    """
    out: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for d in directives:
        for term in _directive_terminals(d):
            for pin in term.pins:
                out.setdefault((pin.layer_id, pin.net_index), []).append(
                    (pin.point.x, pin.point.y),
                )
    for b in absorbed_bridges or ():
        for layer_id, x, y in ((b.p_layer_id, b.p_x_mm, b.p_y_mm),
                               (b.n_layer_id, b.n_x_mm, b.n_y_mm)):
            out.setdefault((layer_id, b.canonical_net_index), []).append(
                (x, y))
    return out


def _collect_via_xys_per_layer_net(
    sites: list[_ViaSite],
) -> dict[tuple[int, int], list[tuple[float, float]]]:
    """Index every via/PTH coupling site's per-layer touchdown by
    (layer_id, net_index) → list of (x, y).

    A single site contributes one entry per layer in its span (because
    each spanned layer gets one coupling connection).
    """
    out: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for s in sites:
        xy = (s.x_mm, s.y_mm)
        for lid in s.span:
            out.setdefault((lid, s.net_index), []).append(xy)
    return out


def _build_anchor_index(
    pin_xys: list[tuple[float, float]],
    via_xys: list[tuple[float, float]],
) -> tuple[list, int, shapely.strtree.STRtree | None]:
    """Build the ``(points, pin_count, STRtree)`` index the stub-piece and
    tiny-piece filters both query.

    Vias are deduped by XY (rounded to 1 µm): stacked microvias at one (x, y)
    touch a single mesh vertex per layer, so they anchor a piece once, not once
    per span. Points ``0..pin_count-1`` are pins; the rest are the unique vias.

    Construct the geometries in one call for the entire (layer, net).
    """
    unique_via_xys = list({(round(x * 1000), round(y * 1000)): (x, y)
                           for x, y in via_xys}.values())
    if not pin_xys and not unique_via_xys:
        return [], 0, None
    pts = shapely.points(np.asarray([*pin_xys, *unique_via_xys], dtype=np.float64))
    return pts.tolist(), len(pin_xys), shapely.strtree.STRtree(pts)


def _filter_stub_pieces(
    shape: shapely.geometry.base.BaseGeometry,
    pin_xys: list[tuple[float, float]],
    via_xys: list[tuple[float, float]],
    anchor_index: tuple[list, int, shapely.strtree.STRtree | None] | None = None,
) -> tuple[shapely.geometry.base.BaseGeometry, list]:
    """Drop sub-pieces of a (layer, net) shape that are electrically isolated.

    A sub-piece is **kept** if either:

    * it contains at least one directive pin (SOURCE / SINK / REGULATOR /
      SERIES - anything that injects or draws current), OR
    * it contains at least one via coupling (which ties it into the rest
      of the stack - see below).

    Otherwise the piece has **no pins and no vias**: it is a truly
    floating island with no connection to anything, so the FEM has no way
    to reference it (its Laplacian's constant null-space is unconstrained)
    and the solver would emit an arbitrary potential. Those pieces are
    dropped and shown as neutral grey stub overlays instead.

    A piece with a **single via and no pins** is a *dead-end* island: no
    current flows through it (the one via is its only connection), but it
    is NOT rank-deficient - the via barrel resistor anchors the island's
    constant mode to the node it bridges to, so the island equilibrates to
    that far-side voltage at zero current. That is a physically meaningful,
    cleanly-solvable result, and the user wants to see it: the island
    should take the voltage of the layer it vias down to (with a flat,
    no-gradient via), not be excluded and mis-coloured by a nearest-copper
    probe. So we KEEP single-via pieces and let the FEM solve them.

    The real guard against genuinely-floating sub-systems (a piece whose
    via only reaches other undriven copper, never a directive) is
    :func:`_drop_unreachable_layers`, which BFS-walks the via-coupling
    graph from every directive and drops any slab it can't reach - and the
    solver's own connectivity/grounding handles whatever survives. Neither
    depends on this per-piece via count, so requiring a "closed loop" of
    two vias here only ever did harm: it deleted solvable dead-end islands.

    This applies even when the shape is a single connected polygon. The
    active-nets filter only checks whether the NET is active (has a
    driver on any physical layer); a single polygon on a DIFFERENT
    physical layer with no pins and no vias would otherwise pass into the
    FEM as an isolated sub-system, producing garbage voltages.

    Returns ``(filtered_shape, dropped_pieces)``. The filtered shape is
    an empty MultiPolygon if every piece was dropped. ``dropped_pieces``
    is the list of stub Polygon objects that were excluded - the caller
    ships these to the viewer so the user can still SEE the copper
    rendered as a neutral grey overlay (otherwise the copper just
    disappears from the heatmap, which is misleading).
    """
    if shape.is_empty:
        return shape, []
    geoms = shapely.get_parts(shape)
    _, _, tree = (
        anchor_index if anchor_index is not None
        else _build_anchor_index(pin_xys, via_xys))
    if tree is None:
        return shapely.geometry.MultiPolygon(), geoms.tolist()
    # A single point of either kind anchors a piece. Query every polygon
    # at once, including points on its boundary. The mask preserves the
    # original piece order even when GEOS returns hits out of order.
    anchored = np.zeros(len(geoms), dtype=bool)
    anchored[tree.query(geoms, predicate="intersects")[0]] = True
    if anchored.all() and shape.geom_type == "MultiPolygon":
        return shape, []
    return shapely.multipolygons(geoms[anchored]), geoms[~anchored].tolist()


def _filter_tiny_pieces(
    shape: shapely.geometry.base.BaseGeometry,
    min_area_mm2: float,
    pin_xys: list[tuple[float, float]],
    via_xys: list[tuple[float, float]],
    anchor_index: tuple[list, int, shapely.strtree.STRtree | None] | None = None,
) -> tuple[shapely.geometry.base.BaseGeometry, list]:
    """Drop sub-micron copper slivers that have no electrical anchor.

    Pieces that contain a directive pin or a via are always kept - even when
    tiny - because dropping them would silently lose a connection point.

    Shares the anchor index (points + STRtree) with :func:`_filter_stub_pieces`
    when the caller passes ``anchor_index``; builds its own otherwise.
  """
    if shape.is_empty or min_area_mm2 <= 0:
        return shape, []
    geoms = (list(shape.geoms)
             if shape.geom_type == "MultiPolygon" else [shape])
    all_pts, _pin_count, tree = (
        anchor_index if anchor_index is not None
        else _build_anchor_index(pin_xys, via_xys))

    kept: list = []
    dropped: list = []
    for piece in geoms:
        if piece.area >= min_area_mm2:
            kept.append(piece)
            continue
        anchored = False
        if tree is not None:
            for j in tree.query(piece):
                j = int(j)
                if piece.intersects(all_pts[j]):
                    anchored = True
                    break
        if anchored:
            kept.append(piece)
        else:
            log.info(
                "Dropping tiny copper sliver (area %.3g mm², no pin/via) "
                "from FEM mesh input.",
                piece.area,
            )
            dropped.append(piece)
    if not kept:
        return shapely.geometry.MultiPolygon(), dropped
    return shapely.geometry.MultiPolygon(kept), dropped


def build_mesh_failure_records(
    exc,
    problem: _pp.Problem | None,
    loaded: LoadedProject | None = None,
    per_net_layers: list | None = None,
) -> list[dict]:
    """Turn a :class:`pdnsolver.mesh.MeshingException` into viewer records.

    Each record carries exterior/hole rings (float32), layer/net labels, and
    a human-readable summary so the board view can highlight the bad copper.
    """
    import numpy as np

    piece = None
    layer_id = None
    net_name = None
    layer_label = exc.layer_name
    if per_net_layers and layer_label:
        for gl in per_net_layers:
            if gl.name == layer_label:
                layer_id = int(gl.layer_id)
                if "|" in gl.name:
                    net_name = gl.name.split("|", 1)[1]
                break
    if (problem is not None
            and exc.layer_index is not None
            and exc.geom_index is not None):
        try:
            layer = problem.layers[exc.layer_index]
            piece = layer.geoms[exc.geom_index]
            layer_label = layer.name
            if net_name is None and "|" in layer.name:
                net_name = layer.name.split("|", 1)[1]
            if layer_id is None and per_net_layers:
                for gl in per_net_layers:
                    if gl.name == layer.name:
                        layer_id = int(gl.layer_id)
                        break
            elif layer_id is None and loaded is not None and "|" in layer.name:
                phys = layer.name.split("|", 1)[0]
                for s in loaded.extracted.stackup:
                    if s.name == phys:
                        layer_id = int(s.layer_id)
                        break
        except (IndexError, AttributeError):
            piece = None
    if piece is None and exc.bounds is not None:
        x0, y0, x1, y1 = exc.bounds
        piece = shapely.geometry.box(x0, y0, x1, y1)
    if piece is None:
        return [{
            "summary": exc.format_user_message(),
            "layer_id": -1,
            "net": net_name or "?",
            "exterior": np.empty((0, 2), dtype=np.float32),
            "holes": [],
            "location_xy": list(exc.location_xy) if exc.location_xy else None,
        }]

    if layer_id is None and loaded is not None and layer_label and "|" in layer_label:
        phys_name = layer_label.split("|", 1)[0]
        for s in loaded.extracted.stackup:
            if s.name == phys_name:
                layer_id = int(s.layer_id)
                break
    if net_name is None and layer_label and "|" in layer_label:
        net_name = layer_label.split("|", 1)[1]

    stub = _build_stub_record(
        piece, int(layer_id or -1), net_name or layer_label or "?",
    )
    if stub is None:
        return []
    stub["summary"] = exc.format_user_message()
    if exc.location_xy is not None:
        stub["location_xy"] = [float(exc.location_xy[0]), float(exc.location_xy[1])]
    stub["mesh_failure"] = True
    return [stub]


def build_stub_lean_solution_from_loaded(loaded: LoadedProject,
                                         layer_geometry=None):
    """Minimal :class:`~fypa.lean_solution.LeanSolution` so the viewer can open
    without a successful FEM solve (load-only, mesh failure, missing
    directives).

    One :class:`~fypa.lean_solution.LeanLayer` per copper layer with real
    geometry; empty per-layer solution arrays. ``solver_info["stub"]`` is the
    viewer sentinel for pre-solve messaging.

    ``layer_geometry`` supplies the per-layer all-nets shapes when the caller
    already has them - the viewer worker derives them from the per-net
    geometry (:func:`~fypa.altium_geometry.build_layer_geometries_from_per_net`)
    or reads them from its cache - instead of :attr:`LoadedProject.geometry`'s
    union of every primitive (minutes on a big board).
    """
    from fypa.lean_solution import (
        LeanLayer,
        LeanLayerSolution,
        LeanProblem,
        LeanSolution,
    )

    geom = layer_geometry if layer_geometry is not None else loaded.geometry
    lean_layers = [
        LeanLayer(
            name=f"{L.name}|(none)",
            conductance=L.conductance,
            shape=L.shape,
            layer_id=L.layer_id,
            is_plane=L.is_plane,
            plane_net_name=None,
        )
        for L in geom
    ]
    lean_solutions = [
        LeanLayerSolution(
            vertex_xys=[], triangles=[], potentials=[], power_densities=[],
        )
        for _ in geom
    ]
    return LeanSolution(
        problem=LeanProblem(
            layers=lean_layers,
            project_name=loaded.project_name,
        ),
        layer_solutions=lean_solutions,
        solver_info={
            "stub": True,
            "ground_node_current": 0.0,
            "residual_norm": 0.0,
        },
    )


def package_mesh_failure(
    loaded: LoadedProject,
    mesh_exc,
    mesher_config=None,
    settings: SolveSettings | None = None,
) -> tuple[object, dict]:
    """Turn a :class:`~pdnsolver.mesh.MeshingException` into a viewer-ready stub.

    Used by the GUI :class:`~fypa.altium_viewer._SolveWorker` and the headless
    CLI ``solve`` path so a bad copper island opens (or pickles) with markers
    instead of aborting. CLI ``gui`` reaches this via the same solve worker.
    """
    problem = getattr(mesh_exc, "built_problem", None)
    via_segment_records = getattr(mesh_exc, "built_via_segment_records", None)
    stub_pieces_by_pair = getattr(mesh_exc, "built_stub_pieces_by_pair", None)
    per_net_layers = getattr(mesh_exc, "built_per_net_layers", None)
    if problem is None or per_net_layers is None:
        (problem, via_segment_records,
         stub_pieces_by_pair, per_net_layers) = build_problem(loaded)
    mesh_failures = build_mesh_failure_records(
        mesh_exc, problem, loaded, per_net_layers,
    )
    stub = build_stub_lean_solution_from_loaded(loaded)
    metadata = build_solve_metadata(
        loaded, problem,
        mesher_config=mesher_config,
        settings=settings,
        via_segment_records=via_segment_records or [],
        stub_pieces_by_pair=stub_pieces_by_pair,
        per_net_layers=per_net_layers,
        mesh_failures=mesh_failures,
        mesh_failed=True,
    )
    return stub, metadata


def _drop_unreachable_layers(
    pp_layers: list[_pp.Layer],
    layer_by_layer_and_net: dict[tuple[int, int], _pp.Layer],
    directive_networks: list[_pp.Network],
    coupling_networks: list[_pp.Network],
    stub_pieces_by_pair: dict[tuple[int, int], list],
    nets_tuple,
) -> tuple[list[_pp.Layer], list[_pp.Network]]:
    """BFS-filter: drop FEM layers unreachable from any directive network.

    A (layer, net) slab is *reachable* if it either:

    * has a direct connection from a SOURCE / SINK / REGULATOR / SERIES
      directive, OR
    * can be reached by traversing via-coupling resistor edges from a
      reachable layer.

    Slabs that satisfy neither condition are isolated sub-systems in the
    FEM - the linear solver has no forcing function for them and produces
    arbitrary (often 0 V or wildly wrong) potentials.  This is the
    underlying cause of "huge voltage drop in copper with no current
    path": the slab has 2+ via footprints touching it (so it passes the
    per-piece stub filter), but those vias only connect it to other
    isolated slabs, never to a directive.

    Dropped slabs are moved into ``stub_pieces_by_pair`` so the viewer
    still renders them as a neutral grey overlay (the copper physically
    exists - it just carries no FEM-computed current).

    Coupling networks that reference a dropped layer are also removed so
    the final Problem is internally consistent.
    """
    if not pp_layers:
        return pp_layers, coupling_networks

    key_by_layer: dict[int, tuple[int, int]] = {
        id(layer): key for key, layer in layer_by_layer_and_net.items()
    }

    # Build undirected adjacency: layer-object-id → set of neighbour ids.
    # Edges come from coupling networks (2 connections = 1 edge).
    neighbours: dict[int, set[int]] = {id(L): set() for L in pp_layers}
    for net in coupling_networks:
        if len(net.connections) == 2:
            a, b = id(net.connections[0].layer), id(net.connections[1].layer)
            if a in neighbours and b in neighbours:
                neighbours[a].add(b)
                neighbours[b].add(a)
            continue
        ids = [id(c.layer) for c in net.connections if id(c.layer) in neighbours]
        for i, a in enumerate(ids):
            for b in ids[i + 1:]:
                neighbours[a].add(b)
                neighbours[b].add(a)

    # Seed the BFS with every layer touched by a directive network.
    reachable: set[int] = set()
    queue: list[int] = []
    for net in directive_networks:
        for c in net.connections:
            lid = id(c.layer)
            if lid in neighbours and lid not in reachable:
                reachable.add(lid)
                queue.append(lid)

    # BFS
    while queue:
        node = queue.pop()
        for nb in neighbours[node]:
            if nb not in reachable:
                reachable.add(nb)
                queue.append(nb)

    unreachable = [L for L in pp_layers if id(L) not in reachable]
    if not unreachable:
        return pp_layers, coupling_networks

    def _net_name(idx: int) -> str:
        if 0 <= idx < len(nets_tuple):
            return nets_tuple[idx].name
        return "?"

    unreachable_ids = {id(L) for L in unreachable}
    unreachable_keys = [key_by_layer[id(L)] for L in unreachable if id(L) in key_by_layer]
    log.info(
        "Connectivity filter: dropping %d FEM layer(s) with no reachable "
        "directive - isolated sub-system(s) that would yield garbage "
        "potentials. Pair(s): %s",
        len(unreachable),
        ", ".join(
            f"layer{lid}|{_net_name(ni)}" for lid, ni in unreachable_keys[:12]
        ) + ("…" if len(unreachable_keys) > 12 else ""),
    )

    # Move dropped layers' geometry to stub overlay.
    for key in unreachable_keys:
        dropped_layer = layer_by_layer_and_net.pop(key, None)
        if dropped_layer is None or dropped_layer.shape.is_empty:
            continue
        stub_pieces_by_pair.setdefault(key, []).extend(
            p for p in dropped_layer.geoms if not p.is_empty
        )

    kept_layers = [L for L in pp_layers if id(L) not in unreachable_ids]
    kept_coupling = [
        net for net in coupling_networks
        if all(id(c.layer) not in unreachable_ids for c in net.connections)
    ]
    return kept_layers, kept_coupling


def _rail_display_name(net_names: set[str]) -> str:
    """Pick a friendly name for a rail group - prefer a ``+``-prefixed net,
    then a non-ground net, alphabetical within each tier (mirrors the GUI's
    ``PdnViewer._rail_name_for``)."""
    def rank(n: str) -> tuple[int, str]:
        if n.startswith("+"):
            return (0, n)
        if n.lower() in {"0v", "gnd", "ground", "vss"}:
            return (2, n)
        return (1, n)
    ordered = sorted((n for n in net_names if n), key=rank)
    return ordered[0] if ordered else "(rail)"


def _likely_rail_drivers(
    directives: list, extracted, rail_nets: set[int],
) -> list[str]:
    """Parts that may be driving an unsupplied rail: a hint, never a guess
    the solve acts on.

    A rail with a load and no source is often a driven output - a DAC or
    driver whose output pin feeds a connector load. Candidates are parts with
    a pad on the rail that carry a directive on some *other* rail (an
    annotated IC); failing those, ICs (``U`` designators) with a pad on it.
    The parts hosting the rail's own sinks are left out.
    """
    comps = getattr(extracted, "pcb_components", None)
    pads = getattr(extracted, "pads", None)
    if not comps or not pads or not rail_nets:
        return []
    on_rail: set[str] = set()
    for pad in pads:
        if pad.net_index in rail_nets and 0 <= pad.component_index < len(comps):
            on_rail.add(comps[pad.component_index].designator)
    if not on_rail:
        return []

    def _nets(d) -> set[int]:
        out: set[int] = set()
        for term in (getattr(d, "p", None), getattr(d, "n", None),
                     getattr(d, "out_p", None), getattr(d, "in_p", None)):
            if term is not None:
                out |= {p.net_index for p in term.pins}
        return out

    load_hosts = {d.designator for d in directives
                  if isinstance(d, SinkSpec) and _nets(d) & rail_nets}
    annotated = {d.designator for d in directives} - load_hosts
    picks = sorted(on_rail & annotated)
    if not picks:
        picks = sorted(
            des for des in on_rail - load_hosts
            if des[:1].upper() == "U" and des[1:2].isdigit()
        )
    return picks


def _open_loop_items(directives: list) -> list:
    """Each directive reduced to the nets :mod:`fypa.open_loop` reasons
    about (net indices), in the same order."""
    from fypa import open_loop as OL

    def tnets(term) -> set[int]:
        if term is None:
            return set()
        return {p.net_index for p in term.pins if p.net_index != NO_NET}

    items: list[OL.Item] = []
    for d in directives:
        if isinstance(d, SourceSpec):
            items.append(OL.Item("source", out=tnets(d.p), ret=tnets(d.n),
                                 ideal=d.n is None))
        elif isinstance(d, SinkSpec):
            items.append(OL.Item("sink", inp=tnets(d.p), ret=tnets(d.n),
                                 ideal=d.n is None))
        elif isinstance(d, RegulatorSpec):
            items.append(OL.Item("regulator", out=tnets(d.out_p),
                                 inp=tnets(d.in_p),
                                 ret=tnets(d.out_n) | tnets(d.in_n)))
        elif hasattr(d, "p") and hasattr(d, "n"):   # SERIES and kin
            items.append(OL.Item("series", out=tnets(d.p), inp=tnets(d.n)))
        else:
            items.append(OL.Item("ignore"))
    return items


def _unpowered_feeders(directives: list, items: list, rails, sink) -> list[str]:
    """Labels of the regulators whose output lies on ``sink``'s rail - all
    of them unpowered, or the sink would have been supplied."""
    rail = rails.of(sink.inp)
    return sorted({
        directive_label(d) for d, it in zip(directives, items)
        if it.kind == "regulator" and rails.of(it.out) & rail
    })


def _analyze_open_loop_rails(
    directives: list, nets: list, extracted=None,
) -> tuple[set[int], list[str]]:
    """Pure open-loop analysis - no mutation.

    Rails are nets joined by series elements (``ResistorSpec``); return
    terminals (N / OUT_N / IN_N, normally GND) do not join rails - see
    :mod:`fypa.open_loop`, which holds the rules: a sink needs its rail
    supplied by a source (through any regulators), a source needs a load on
    its rail, a regulator needs both. Returns ``(excluded_directive_indices,
    warnings)``.

    Shared by :func:`_flag_open_loop_rails` (which applies the exclusion and
    surfaces the warnings) and :attr:`LoadedProject.is_solveable` (which only
    needs to know whether any source survives) so the two never disagree - the
    exact bug where ``is_solveable`` counted a source that the FEM build then
    excluded, producing an empty ``Problem`` and a cryptic mesh failure.
    """
    from fypa import open_loop as OL

    def _net_name(idx: int) -> str:
        return nets[idx].name if 0 <= idx < len(nets) else "?"

    items = _open_loop_items(directives)
    dropped, rails = OL.analyse(items)

    def rail_name(nets_of: set[int]) -> str:
        names: set[str] = set()
        for root in rails.of(nets_of):
            names |= {_net_name(n) for n in OL.rail_members(rails, items, root)}
        return _rail_display_name(names or {_net_name(n) for n in nets_of})

    def left_out_sources(nets_of: set[int]) -> str:
        """The COPPER_LOAD sources on that rail, for a downstream message."""
        return ", ".join(sorted({
            directive_label(directives[j])
            for j in OL.ideal_feeders(items, dropped, rails, nets_of)}))

    warnings: list[str] = []
    seen: set[tuple[str, str]] = set()
    # The cause first: a source left out for its return strands everything
    # below it, and those messages point back to this one.
    order = sorted(dropped, key=lambda i: (dropped[i] != OL.COPPER_LOAD, i))
    for i in order:
        d, it, why = directives[i], items[i], dropped[i]
        if isinstance(d, RegulatorSpec):
            label = directive_label(d)
            fed_by = (left_out_sources(it.inp) if why == OL.INPUT_UNFED
                      else "")
            if fed_by:
                msg = (f"Regulator {label}: its input rail "
                       f"{rail_name(it.inp)!r} is supplied only by {fed_by}, "
                       f"which is left out (see its message), so it and the "
                       f"loads it feeds will NOT be solved.")
            elif why == OL.INPUT_UNFED:
                msg = (f"Regulator {label}: nothing supplies its input rail "
                       f"{rail_name(it.inp)!r}, so it and the loads it feeds "
                       f"will NOT be solved. Add a SOURCE (or a regulator) on "
                       f"that rail.")
            else:
                msg = (f"Regulator {label}: nothing draws from its output rail "
                       f"{rail_name(it.out)!r}, so no current can flow and it "
                       f"will NOT be solved. Add a SINK (load) on that rail.")
            key = ("reg", label)
        elif isinstance(d, SourceSpec) and why == OL.COPPER_LOAD:
            rail = rail_name(it.out)
            label = directive_label(d)
            who = ("A source marker" if label.startswith("EDIT_")
                   else f"Source {label}")
            loads = OL.copper_loads(items, rails, it.out)
            names = sorted({directive_label(directives[j]) for j in loads})
            gnds = sorted({_net_name(n) for j in loads
                           for n in (items[j].ret or
                                     (items[j].out | items[j].inp) & rails.returns)})
            shown = ", ".join(names[:4]) + (", ..." if len(names) > 4 else "")
            gnd = " / ".join(gnds) or "a ground net"
            msg = (f"{who} on rail {rail!r} has an ideal return (no ground "
                   f"net), but {shown or 'a load'} on that rail return"
                   f"{'s' if len(names) == 1 else ''} through {gnd} copper, "
                   f"so that current has no way back to the source and the "
                   f"rail has no valid solution. It will NOT be solved. Give "
                   f"the source a ground net ({gnd}).")
            key = ("srcret", label)
        elif isinstance(d, SourceSpec):
            rail = rail_name(it.out)
            msg = (f"Rail {rail!r}: has a SOURCE but no SINK - no current can "
                   f"flow, so this rail will NOT be solved. Add a SINK (load) on "
                   f"this rail to solve it. The source marker is kept on the "
                   f"design.")
            key = ("src", rail)
        elif why == OL.NO_RETURN:
            rail = rail_name(it.inp)
            label = directive_label(d)
            who = ("A sink marker" if label.startswith("EDIT_")
                   else f"Sink {label}")
            msg = (f"{who} on rail {rail!r} has an ideal return, but the "
                   f"rail is supplied through copper (e.g. GND), so its current "
                   f"has no way back. Give it a ground net, or give the rail a "
                   f"source with an ideal return.")
            key = ("noret", label)
        else:
            rail = rail_name(it.inp)
            feeders = _unpowered_feeders(directives, items, rails, it)
            fed_by = left_out_sources(it.inp)
            if fed_by:
                feeders = [fed_by]   # no "add a driver" hint either
                msg = (f"Rail {rail!r}: has a SINK, but its only supply "
                       f"{fed_by} is left out (see its message), so this "
                       f"rail will NOT be solved. The sink marker is kept on "
                       f"the design.")
            elif feeders:
                # The rail has a supply - a regulator whose own input is
                # unfed. "Add a SOURCE on this rail" would be wrong advice.
                msg = (f"Rail {rail!r}: has a SINK, but the regulator that "
                       f"supplies it ({', '.join(feeders)}) has no supply of "
                       f"its own - no current can flow, so this rail will NOT "
                       f"be solved. Supply the regulator's input to solve it. "
                       f"The sink marker is kept on the design.")
            else:
                msg = (f"Rail {rail!r}: has a SINK but no SOURCE - no current "
                       f"can flow, so this rail will NOT be solved. Add a "
                       f"SOURCE (supply) on this rail to solve it. The sink "
                       f"marker is kept on the design.")
            key = ("sink", rail)
            if key not in seen and extracted is not None and not feeders:
                members: set[int] = set()
                for root in rails.of(it.inp):
                    members |= set(OL.rail_members(rails, items, root))
                drivers = _likely_rail_drivers(
                    directives, extracted, members or set(it.inp))
                if drivers:
                    shown = ", ".join(drivers[:3]) + (
                        ", ..." if len(drivers) > 3 else "")
                    msg += (f" If {shown} drives this rail (a DAC or driver "
                            f"output feeding the load), model that output as "
                            f"PDN<n>_ROLE=DRIVER, which passes the load's "
                            f"current through from its supply pin.")
        if key not in seen:
            seen.add(key)
            warnings.append(msg)
    return set(dropped), warnings


# Designator prefixes for parts that can carry DC between two nets. An IC
# spanning two nets is not a conduction path, so the sweep is restricted to
# these rather than reporting every multi-net component on the board.
_BRIDGE_DESIGNATOR_PREFIXES: tuple[tuple[str, str], ...] = (
    ("FB", "ferrite bead"),
    ("JP", "jumper"),
    ("TP", "test point"),
    ("R", "resistor"),
    ("F", "fuse"),
    ("L", "inductor / ferrite"),
    ("J", "connector"),
    ("P", "connector"),
    ("CN", "connector"),
    ("SW", "switch"),
)
def _bridge_part_kind(designator: str) -> str | None:
    """Human-readable part kind for a designator, or ``None`` when the
    prefix isn't one that conducts between nets."""
    des = (designator or "").strip().upper()
    if not des:
        return None
    # Longest prefix first so FB / JP / CN win over F / J / C.
    for prefix, kind in sorted(_BRIDGE_DESIGNATOR_PREFIXES,
                               key=lambda kv: -len(kv[0])):
        if des.startswith(prefix) and des[len(prefix):len(prefix) + 1].isdigit():
            return kind
    return None


# Transistors are listed apart from the conducting prefixes above: whether one
# joins its drain and source depends on the gate drive, which FYPA cannot see,
# so a transistor is never bridged on its own and has no "impact" advisory.
# The Bridges tab lets the user say "this one is on" and pick which pads form
# each side, because a power FET's drain and source are usually several pads.
_TRANSISTOR_DESIGNATOR_PATTERN = re.compile(r"^Q\d", re.IGNORECASE)

# The magnitude-and-prefix head of an Rds(on) value: "700µΩ", "1.2 mΩ @ 10V",
# and "700µO" (a PCB record whose Ω did not survive the encoding) all keep
# their number and SI prefix.
_RDS_ON_VALUE_RE = re.compile(
    r"\s*((?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([pnuµμmk]?)")


# A net named like a gate drive: HS_GATE1, GATE_DRV, Q4_G, PWR_SW_G2.
_GATE_NET_NAME_RE = re.compile(r"GATE|(?:^|[_\-.])G\d*$", re.IGNORECASE)


def _is_transistor_designator(designator: str) -> bool:
    return bool(_TRANSISTOR_DESIGNATOR_PATTERN.match((designator or "").strip()))


def _rds_on_from_parameters(*param_dicts) -> float | None:
    """The part's on-resistance in ohms, from an ``Rds(on)``-style parameter.

    Library parts spell it many ways ("Drain to Source Resistance",
    "RDS(on)", "Rds On Max", "Drain-Source On Resistance"), so keys are
    compared with everything but letters stripped. Only used to pre-fill the
    Bridges tab's resistance box - never applied without the user saving it.
    """
    from fypa.altium.annotations import parse_si_value
    for params in param_dicts:
        for key, val in (params or {}).items():
            norm = re.sub(r"[^a-z]", "", str(key).lower())
            if not ("rdson" in norm
                    or ("resistance" in norm
                        and ("drain" in norm or norm.startswith("on")))):
                continue
            m = _RDS_ON_VALUE_RE.match(str(val or ""))
            if not m:
                continue
            try:
                ohms = parse_si_value(m.group(1) + m.group(2))
            except ValueError:
                continue
            if ohms > 0:
                return float(ohms)
    return None


def _pad_sort_key(pad: str):
    return (not pad.isdigit(), int(pad) if pad.isdigit() else 0, pad)


def merge_path(absorbed_bridges, start: int, goal: int,
               net_name) -> list[dict]:
    """The chain of absorbed links joining net ``start`` to net ``goal``.

    ``[{"via": "R80", "net": "+12V_IN"}, {"via": "R1", "net": "+12V_MEZZ"},
    {"via": "R2", "net": "+12V"}]`` - each step names the link and the net it
    reaches. Shortest chain first (breadth-first over the bridge records);
    ``[]`` when the two nets are not joined by the recorded links.
    """
    if start == goal:
        return []
    adj: dict[int, list[tuple[int, str]]] = {}
    for b in absorbed_bridges or ():
        a, c = int(b.p_net_index), int(b.n_net_index)
        if a == c:
            continue
        adj.setdefault(a, []).append((c, b.designator))
        adj.setdefault(c, []).append((a, b.designator))
    prev: dict[int, tuple[int, str]] = {}
    frontier = [start]
    seen = {start}
    while frontier and goal not in seen:
        nxt = []
        for n in frontier:
            for m, des in sorted(adj.get(n, ()), key=lambda e: (e[1], e[0])):
                if m in seen:
                    continue
                seen.add(m)
                prev[m] = (n, des)
                nxt.append(m)
        frontier = nxt
    if goal not in prev:
        return []
    steps = []
    n = goal
    while n != start:
        p, des = prev[n]
        steps.append({"via": des, "net": net_name(n)})
        n = p
    return steps[::-1]


def _transistor_candidate(
    loaded: LoadedProject, comp_idx: int, des: str, pads: list,
    series, annotated: bool, net_name, *, sch_designator: str | None = None,
) -> dict | None:
    """One Bridges-tab record for a transistor, or ``None`` when its pads do
    not reach two nets.

    Pads are reported with the net they were on *before* the low-Ω merge as
    well as the one they are on now, so a drain net that a sense resistor's
    merge folded into the source net is still visible (and explained) rather
    than silently showing every power pin on one rail.
    """
    from fypa.altium.annotations import _component_value_text
    proj = loaded.extracted
    comp = proj.pcb_components[comp_idx]
    pre = getattr(loaded, "premerge_pad_nets", None) or {}
    n_nets = len(proj.nets)

    by_pad: dict[str, dict] = {}
    for pd in pads:
        pdes = (pd.designator or "").strip()
        if not pdes:
            continue
        cur = int(pd.net_index)
        orig = int(pre.get((comp_idx, pdes.upper()), cur))
        by_pad.setdefault(pdes.upper(),
                          {"pad": pdes, "_cur": cur, "_orig": orig})

    def _valid(i: int) -> bool:
        return i != NO_NET and 0 <= i < n_nets

    pads_by_net: dict[int, int] = {}
    for row in by_pad.values():
        if _valid(row["_orig"]):
            pads_by_net[row["_orig"]] = pads_by_net.get(row["_orig"], 0) + 1
    if len(pads_by_net) < 2:
        return None
    # Most pads first (a power FET's gang of source pins), then net index.
    ranked = sorted(pads_by_net, key=lambda i: (-pads_by_net[i], i))

    # Default sides: everything but the gate. Pad size cannot find the gate
    # - library parts often carry the drain tab as copper outside a tiny
    # placeholder pad, and on a SOT-23 every pad is the same - so the gate
    # is found by name: a pad called "G", or the one net named like a gate.
    # With the gate known and exactly two nets left, those are drain and
    # source; anything less certain offers no guess rather than a wrong one.
    gate_nets = {row["_orig"] for row in by_pad.values()
                 if row["pad"].upper() == "G" and _valid(row["_orig"])}
    if not gate_nets:
        gate_nets = {i for i in pads_by_net
                     if _GATE_NET_NAME_RE.search(net_name(i) or "")}
    rest = [i for i in ranked if i not in gate_nets]
    guess = len(gate_nets) == 1 and len(rest) == 2
    if guess:
        a_net, b_net = rest
    else:
        a_net, b_net = ranked[0], ranked[1]

    absorbed = list(getattr(loaded, "absorbed_bridges", ()) or ())

    pad_rows = []
    for row in sorted(by_pad.values(), key=lambda r: _pad_sort_key(r["pad"])):
        cur, orig = row["_cur"], row["_orig"]
        path = (merge_path(absorbed, orig, cur, net_name)
                if orig != cur and _valid(orig) else [])
        pad_rows.append({
            "pad": row["pad"],
            "net": net_name(cur) if _valid(cur) else "",
            "orig_net": net_name(orig) if _valid(orig) else "",
            # Every link between the original net and the one it ended up
            # on, in order - a net is often merged in several hops (HS_SNS
            # via R80 onto +12V_IN, which R1 and R2 then join to +12V).
            "merge_path": path,
            "merged_by": [step["via"] for step in path],
        })

    def _pins_on(net_idx: int) -> list[str]:
        return [r["pad"] for r in sorted(by_pad.values(),
                                         key=lambda r: _pad_sort_key(r["pad"]))
                if r["_orig"] == net_idx]

    sch_key = (sch_designator or des).strip().upper()
    sch = next((s for s in proj.sch_components
                if s.designator.strip().upper() == sch_key), None)
    sch_params = getattr(sch, "parameters", None) or {}
    value = _component_value_text(sch_params or comp.parameters)
    rds = _rds_on_from_parameters(sch_params, comp.parameters)

    rec: dict = {
        "designator": des,
        "kind": "transistor",
        "value": value,
        "footprint": str(comp.footprint or ""),
        "pin_count": len(by_pad),
        "net_a": net_name(a_net),
        "net_b": net_name(b_net),
        "nets": [net_name(i) for i in ranked],
        "fet": True,
        "pads": pad_rows,
        "default_a_pins": _pins_on(a_net) if guess else [],
        "default_b_pins": _pins_on(b_net) if guess else [],
        "rds_on_ohm": rds,
        "impact": "",
        "excluded_net": "",
        "touches_active_rail": False,
        "x_mm": float(comp.center.x),
        "y_mm": float(comp.center.y),
        "layer_id": int(pads[0].layer_id),
        "_pair": (a_net, b_net),
    }
    if series is not None:
        rec["state"] = "series"
        rec["resistance_ohm"] = float(series.resistance)
        rec["a_pins"] = [p.pad_designator for p in series.p.pins]
        rec["b_pins"] = [p.pad_designator for p in series.n.pins]
        p_net = next((p.net_index for p in series.p.pins), NO_NET)
        n_net = next((p.net_index for p in series.n.pins), NO_NET)
        if _valid(p_net) and _valid(n_net):
            rec["net_a"], rec["net_b"] = net_name(p_net), net_name(n_net)
        rec["why"] = "modelled as switched on (SERIES)"
    elif annotated:
        rec["state"] = "annotated"
        rec["resistance_ohm"] = None
        rec["why"] = "already annotated in Altium - its copper is in the model"
    else:
        rec["state"] = "open"
        rec["resistance_ohm"] = None
        rec["why"] = ("left open: a transistor conducts only when driven. "
                      "Pick its pins and give it Rds(on) to model it as on")
        if not guess and len(pads_by_net) < 3:
            rec["why"] += (". Its pads reach only two nets, so drain or "
                           "source may have been merged into the other; "
                           "pick the pins yourself")
        elif not guess:
            rec["why"] += (". Its gate could not be told from its pin or "
                           "net names, so pick the pins yourself")
    return rec


def collect_bridge_candidates(loaded: LoadedProject) -> list[dict]:
    """Every part that electrically joins two nets, and what FYPA did with it.

    One record per candidate, whatever its current state - annotated as
    SERIES, auto-bridged (Net Tie / 0 Ω link), or not modelled at all. This
    is the single source of truth behind the Bridges tab, the load-time
    advisory, and the Setup summary, so those three can never disagree.

    A "candidate" is a part whose pads touch exactly **two** distinct nets
    and whose designator prefix is one that conducts at DC (see
    :data:`_BRIDGE_DESIGNATOR_PREFIXES`). Note the test is two *nets*, not
    two *pins*: a 4-pad Kelvin shunt or a 2-position jumper block bridges
    two nets and matters, while a 2-pin part with both pads on one net does
    not.

    ``impact`` is the field worth sorting on. The FEM only meshes nets a
    directive touches, so a part joining a solved rail to an un-annotated
    net can be a parallel current path the model cannot see, and the rail's
    resistance then reads high. Those are the rows that change an answer -
    unless the part's own value is at or above
    :data:`BRIDGE_NEGLIGIBLE_RESISTANCE_OHM` (state ``"high_ohm"``), where
    the current it could carry is negligible. A part whose value cannot be
    read stays an advisory: guessing it is harmless could hide a real path.
    """
    from fypa.altium.annotations import (
        _component_value_text,
        _is_nettie_component_kind,
        _low_ohm_resistor_value,
        _zero_ohm_bridge_reason,
    )

    proj = loaded.extracted
    directives = loaded.annotations.directives
    active = _collect_active_nets(directives, proj)

    # Designator -> the SERIES directive that already models it, if any.
    series_by_des: dict[str, object] = {}
    for d in directives:
        if isinstance(d, ResistorSpec) and d.designator:
            series_by_des[d.designator.strip().upper()] = d
    # Any directive at all means the user has already told FYPA about this
    # part, so its copper is in the model however it got there. Narrowing
    # this to SERIES reports a connector annotated PDN_ROLE=SOURCE as an
    # unmodelled bridge and tells its author to annotate it.
    annotated_des = {
        d.designator.strip().upper()
        for d in directives
        if getattr(d, "designator", None)
    }
    # Designator -> the link the net merge absorbed, if any.
    absorbed_by_des = {
        b.designator.strip().upper(): b
        for b in (getattr(loaded, "absorbed_bridges", ()) or ())
        if b.designator
    }

    sch_by_des: dict[str, object] = {}
    for sch in proj.sch_components:
        sch_by_des.setdefault(sch.designator.strip().upper(), sch)

    pads_by_comp: dict[int, list] = {}
    for pad in proj.pads:
        idx = getattr(pad, "component_index", None)
        if idx is not None and idx >= 0:
            pads_by_comp.setdefault(int(idx), []).append(pad)

    def _net_name(idx: int) -> str:
        return (proj.nets[idx].name
                if 0 <= idx < len(proj.nets) else "(none)")

    # Parts the assembly variant leaves off (physical designators).
    _vc = getattr(loaded, "variant_choice", None)
    not_fitted = set(_vc.not_fitted) if _vc is not None else set()
    variant_label = _vc.label if _vc is not None else ""

    out: list[dict] = []
    for comp_idx, pads in pads_by_comp.items():
        if not (0 <= comp_idx < len(proj.pcb_components)):
            continue
        comp = proj.pcb_components[comp_idx]
        des = (comp.source_designator or comp.designator or "").strip()
        if not des:
            continue
        key = des.upper()
        kind = _bridge_part_kind(des)
        # A multi-channel placement (R101_VCC_HDIO, schematic R101) is
        # recorded under its PHYSICAL designator by the merge and the
        # directives. Look that up first: keyed only by the schematic one,
        # an absorbed link misses, both its pads then read the merged net,
        # and the row silently drops out of the table.
        phys = (comp.designator or des).strip()
        phys_key = phys.upper()
        absorbed = absorbed_by_des.get(phys_key) or absorbed_by_des.get(key)
        series = series_by_des.get(phys_key) or series_by_des.get(key)
        if phys_key != key and (phys_key in absorbed_by_des
                                or phys_key in series_by_des):
            # One row per placement, named so the user can find it - and so
            # the tab's edits (opt-out, SERIES) apply to this channel only.
            des, key = phys, phys_key
        if (kind is None and absorbed is None
                and _is_transistor_designator(des)):
            # The PHYSICAL designator: in a multi-channel design every
            # placement shares the schematic one ("Q8"), and a directive
            # saved under it would bind to whichever placement resolves
            # first. The editor resolver falls back to the physical
            # designator ("Q8_PWR_SW5"), which is unique per placement.
            phys = (comp.designator or des).strip()
            phys_key = phys.upper()
            rec = _transistor_candidate(
                loaded, comp_idx, phys, pads,
                series_by_des.get(phys_key),
                phys_key in annotated_des,
                _net_name, sch_designator=des)
            if rec is not None:
                out.append(rec)
            continue
        # A part the tool already models counts even if its prefix is not on
        # the conducting list - the user's own annotation outranks the
        # heuristic.
        if kind is None and series is None and absorbed is None:
            continue

        net_idxs = sorted({
            int(pd.net_index) for pd in pads
            if pd.net_index != NO_NET and 0 <= pd.net_index < len(proj.nets)
        })
        if absorbed is not None:
            # Post-merge both pads report the surviving net; the original
            # pair is only recoverable from the bridge record.
            pair = [absorbed.p_net_index, absorbed.n_net_index]
        else:
            pair = net_idxs
        if len(pair) != 2:
            continue

        sch = (sch_by_des.get(key)
               or sch_by_des.get((comp.source_designator or "").strip().upper()))
        params = getattr(sch, "parameters", None) or comp.parameters
        value = _component_value_text(params)

        if (comp.designator or "").strip().upper() in not_fitted:
            # Left off this build: open at DC whatever its value, and never
            # bridged, merged or given a directive (load_project skips it).
            # Shown by its PHYSICAL designator - the variant lists each
            # channel's placement (R101_VCC_HDIOC) on its own.
            des = (comp.designator or des).strip()
            state = "not_fitted"
            resistance = None
            why = f"not fitted in variant {variant_label!r} - left open"
        elif (series is not None and absorbed is None
                and getattr(series, "auto_reason", None)):
            # A low-value resistor FYPA modelled on its own: "auto", so the
            # Bridges tab offers "Disable auto-bridge" for it like a 0 Ω link.
            # One the merge absorbed (sub-0.6 mΩ) is explained by the absorbed
            # branch instead - its nets really were merged.
            state = "auto"
            resistance = float(series.resistance)
            why = f"modelled as SERIES: {series.auto_reason}"
        elif series is not None and not (
                absorbed is not None and getattr(series, "auto_reason", None)):
            state = "series"
            resistance = float(series.resistance)
            why = "annotated PDN_ROLE=SERIES"
        elif absorbed is not None:
            state = "auto"
            resistance = float(absorbed.resistance)
            reason = _zero_ohm_bridge_reason(params, comp.footprint)
            is_nettie = any(
                _is_nettie_component_kind(getattr(c, "component_kind", 0) or 0)
                for c in (sch, comp) if c is not None
            )
            if reason:
                why = reason
            elif is_nettie:
                why = "Altium ComponentKind marks it a Net Tie"
            else:
                # A sub-threshold PDN_R the user wrote themselves lands here.
                # Blaming Altium metadata the part does not carry sends them
                # looking in the wrong place.
                why = (f"its resistance is below {NET_MERGE_RESISTANCE_THRESHOLD_OHM * 1e3:g} "
                       f"mΩ, so FYPA merged the two nets")
        elif key in annotated_des:
            state = "annotated"
            resistance = None
            why = "already annotated in Altium - its copper is in the model"
        else:
            state = "unmodelled"
            resistance = None
            why = ""

        # The part's own value, when it reads as plain ohms. Only resistors
        # (or a part with a Resistance parameter) - a ferrite's "600R" is
        # impedance at 100 MHz, not DC resistance.
        found = _low_ohm_resistor_value(params, des)
        part_ohm = found[0] if found is not None and found[0] > 0 else None

        a_active = pair[0] in active
        b_active = pair[1] in active
        excluded_net = ""
        impact = ""
        if state == "unmodelled" and (a_active != b_active):
            rail = _net_name(pair[0] if a_active else pair[1])
            other = _net_name(pair[1] if a_active else pair[0])
            if (part_ohm is not None
                    and part_ohm >= BRIDGE_NEGLIGIBLE_RESISTANCE_OHM):
                # Recorded as its own state so the dead-end walk below does
                # not count it as a current path either.
                state = "high_ohm"
                why = (f"{_format_ohm(part_ohm)} from {rail!r} to {other!r} "
                       f"(a pull-up, bias or divider resistor): the current "
                       f"it can carry is negligible next to the copper, so "
                       f"leaving it out does not change the result")
            else:
                # Whichever end is NOT on a solved rail is the copper the FEM
                # never sees. Callers quote it back to the user, so it has to
                # be carried explicitly rather than assumed to be net_b.
                excluded_net = other
                if part_ohm is not None:
                    carries = (f"at {_format_ohm(part_ohm)} it can carry "
                               f"current the solve misses")
                else:
                    carries = ("its resistance is unknown; if it conducts at "
                               "DC it carries current the solve misses")
                impact = (f"joins the solved rail {rail!r} to {other!r}, "
                          f"which is not in the solve - {carries}, so the "
                          f"rail's resistance can read high")

        anchor = pads[0]
        out.append({
            "designator": des,
            "kind": kind or "part",
            "value": value,
            "footprint": str(comp.footprint or ""),
            "pin_count": len(pads),
            "net_a": _net_name(pair[0]),
            "net_b": _net_name(pair[1]),
            "state": state,
            "resistance_ohm": resistance,
            "part_ohm": part_ohm,
            "why": why,
            "impact": impact,
            "excluded_net": excluded_net,
            "touches_active_rail": bool(a_active or b_active),
            "x_mm": float(anchor.center.x),
            "y_mm": float(anchor.center.y),
            "layer_id": int(anchor.layer_id),
            "_pair": (pair[0], pair[1]),
        })

    _clear_dead_end_impacts(out, active)
    for rec in out:
        del rec["_pair"]
    out.sort(key=lambda r: (not r["impact"], r["designator"]))
    return out


def _format_ohm(ohm: float) -> str:
    """``4.7 kΩ``, ``22 Ω``, ``50 mΩ`` - the unit a designer would write."""
    for scale, unit in ((1e6, "MΩ"), (1e3, "kΩ"), (1.0, "Ω")):
        if ohm >= scale:
            return f"{ohm / scale:.3g} {unit}"
    return f"{ohm * 1e3:.3g} mΩ"


def _clear_dead_end_impacts(records: list[dict], active) -> None:
    """Drop the impact of a bridge whose excluded copper is a dead end.

    Copper left out of the FEM only changes the rail's answer when current
    can flow through it and back: the excluded nets, joined to one another by
    unmodelled parts, must reach two or more different solved nets. A filtered
    branch behind a single ferrite, or resistors from one node to the same
    ground, carry no parallel current, so leaving them out changes nothing and
    the row is not an advisory. Parts at or above
    :data:`BRIDGE_NEGLIGIBLE_RESISTANCE_OHM` do not link nets here.
    """
    parent: dict[int, int] = {}

    def find(n: int) -> int:
        parent.setdefault(n, n)
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    for rec in records:
        a, b = rec["_pair"]
        # A high-value part between two unsolved nets is no more a current
        # path than one onto the rail itself (state "high_ohm").
        r = rec.get("part_ohm")
        if r is not None and r >= BRIDGE_NEGLIGIBLE_RESISTANCE_OHM:
            continue
        if rec["state"] == "unmodelled" and a not in active and b not in active:
            parent[find(a)] = find(b)
    links: dict[int, set] = {}
    for rec in records:
        if rec["excluded_net"]:
            a, b = rec["_pair"]
            island = find(b if a in active else a)
            links.setdefault(island, set()).add(a if a in active else b)
    for rec in records:
        if not rec["excluded_net"]:
            continue
        a, b = rec["_pair"]
        if len(links[find(b if a in active else a)]) < 2:
            rec["impact"] = ""
            rec["excluded_net"] = ""
            rec["why"] = ("joins a solved rail to a dead-end branch - no "
                          "current returns through it, so the solve is "
                          "unchanged")


def _flag_unannotated_bridges(loaded: LoadedProject) -> list[str]:
    """Advisory messages for parts that conduct between a solved rail and
    copper the FEM never sees.

    A thin presentation layer over :func:`collect_bridge_candidates` - the
    Bridges tab renders the same records as an editable table, so the two
    can never disagree about what was found.
    """
    messages: list[str] = []
    for rec in collect_bridge_candidates(loaded):
        if not rec["impact"]:
            continue
        messages.append(
            f"{rec['designator']} ({rec['kind']}) {rec['impact']}. If it "
            f"conducts at DC, give it a resistance in the Bridges tab (or "
            f"annotate it in Altium with PDN_ROLE=SERIES and PDN_R set to "
            f"its actual DC resistance - a ferrite's DCR, a fuse's cold "
            f"resistance, a shunt's marked value); the path through "
            f"{rec['excluded_net']!r} is then solved too. Ignore this if the part "
            f"is genuinely open at DC."
        )
    messages.sort()
    return messages


def _lumped_stand_in(d: RegulatorSpec, current: float) -> SinkSpec:
    """A lumped regulator as a plain load drawing ``current`` from its
    input. An external-FET stage moved IN_P onto its switch node (see
    :func:`fypa.altium.smps_stage.finalize_smps_stages`), so it draws from
    its VIN-side pads instead."""
    p, n = d.in_p, d.in_n
    if d.cut_resistance is not None and d.vin_sense_p is not None:
        p, n = d.vin_sense_p, d.vin_sense_n or d.in_n
    return SinkSpec(designator=d.designator, schdoc_name=d.schdoc_name,
                    current=float(current), p=p, n=n,
                    channel_index=d.channel_index)


def _run_choice_exclusions(
    directives: list, nets: list, extracted, off_idx: set[int],
    lumped_idx: set[int],
) -> tuple[set[int], list[str], dict[int, float]]:
    """The Run chooser's choice applied to the open-loop analysis:
    ``(excluded directive indices, warnings, {lumped regulator index: input
    current})``.

    Unticked loads (``off_idx``) are left out. Each lumped regulator
    (``lumped_idx``) is analysed as a load on its input, so its output rail
    - and everything that rail feeds - has no supply and drops out, while
    its input rail keeps the draw. That draw is ``gain x`` the current of
    the loads it leaves out (through any regulators between, each scaled by
    its own gain and plus its quiescent current), plus its own quiescent
    current. It ignores the copper losses beyond it, and a rail fed by two
    lumped regulators is counted under each. A lumped regulator whose
    output has no ticked load, or whose input nothing supplies, is simply
    left out."""
    from fypa import open_loop as OL
    kept = [i for i in range(len(directives)) if i not in off_idx]
    sub = [directives[i] for i in kept]
    base_sub, base_warnings = _analyze_open_loop_rails(
        sub, nets, extracted=extracted)
    base = {kept[j] for j in base_sub} | off_idx
    lump = {i for i in lumped_idx if i not in base}
    if not lump:
        return base, base_warnings, {}

    trial = [_lumped_stand_in(directives[i], 0.0) if i in lump
             else directives[i] for i in kept]
    trial_sub, warnings = _analyze_open_loop_rails(
        trial, nets, extracted=extracted)
    excluded = {kept[j] for j in trial_sub} | off_idx
    left_out = excluded - base           # what the lumping leaves out

    # Walk each lumped regulator's output with the real directives (a
    # nested lumped regulator is still a regulator here).
    items = _open_loop_items(sub)
    rails = OL.Rails(items)
    draws: dict = {}
    for j, i in enumerate(kept):
        if i in left_out and items[j].kind in ("sink", "regulator"):
            for r in rails.of(items[j].inp):
                draws.setdefault(r, []).append(j)

    def input_current(j: int, seen: set) -> float:
        d = sub[j]
        out = 0.0
        for r in rails.of(items[j].out):
            if r in seen:
                continue
            seen.add(r)
            for k in draws.get(r, ()):
                if k == j:
                    continue
                if isinstance(sub[k], SinkSpec):
                    out += float(sub[k].current)
                else:
                    out += input_current(k, seen)
        return (float(d.gain) * out
                + float(getattr(d, "quiescent_current", 0.0) or 0.0))

    pos = {i: j for j, i in enumerate(kept)}
    lumped = {i: input_current(pos[i], set()) for i in sorted(lump)
              if i not in excluded}
    return excluded | lump, warnings, lumped


def _reverse_sinks_on_negative_rails(loaded: LoadedProject) -> None:
    """Turn round the current of every load on a negative rail.

    A load is written with P on its rail and N on its return and a positive
    current, and the solve draws that current out of P and returns it at N.
    On a -15 V rail the real current runs the other way - out of GND,
    through the load, into the -15 V copper - so the load's current is
    negated there; P / N keep their places, so the rail stays the rail the
    open-loop check groups by. A rail is negative when every SOURCE /
    REGULATOR output on it is below 0 V; a rail with no supply, or supplies
    of both signs, is left alone.

    Idempotent - only a positive current is turned round - so a rebuild
    (adaptive gain) is safe, and a load written with a negative ``PDN_I``
    on a negative rail (the old workaround) is already right and stays.
    The legacy negative-output form, ``OUT_P = GND`` with a positive
    ``PDN_V``, puts no negative supply on any rail and is unaffected.
    """
    from fypa import open_loop as OL

    directives = loaded.annotations.directives
    items = _open_loop_items(directives)
    rails = OL.Rails(items)
    signs: dict = {}
    for d, it in zip(directives, items):
        if isinstance(d, (SourceSpec, RegulatorSpec)) and d.voltage:
            for root in rails.of(it.out):
                signs.setdefault(root, set()).add(d.voltage < 0)
    negative = {root for root, s in signs.items() if s == {True}}
    if not negative:
        return
    turned = 0
    for i, (d, it) in enumerate(zip(directives, items)):
        if (isinstance(d, SinkSpec) and d.current > 0
                and rails.of(it.inp) & negative):
            directives[i] = dataclasses.replace(d, current=-d.current)
            turned += 1
    if turned:
        log.info("%d load(s) on a negative rail: their current flows from "
                 "the return into the rail.", turned)


def _voltage_points(d) -> tuple | None:
    """Where a SOURCE / REGULATOR holds its voltage, as a hashable key: the
    pads its constraint reads (the sense pads, else the output pads) on each
    side; an ideal return is keyed by its return group. ``None`` for any
    other directive."""
    if isinstance(d, SourceSpec):
        p, n = d.sense_p or d.p, d.sense_n or d.n
    elif isinstance(d, RegulatorSpec):
        p = d.out_sense_p or d.out_p
        n = d.out_sense_n or d.out_n
    else:
        return None

    def side(term):
        if term is None:
            return ("ideal", getattr(d, "return_group", None))
        return frozenset((pin.layer_id, pin.net_index,
                          round(float(pin.point.x), 4),
                          round(float(pin.point.y), 4)) for pin in term.pins)

    return side(p), side(n)


def _refuse_shared_voltage_points(loaded: LoadedProject) -> None:
    """Stop the solve when two supplies hold a voltage between exactly the
    same points - the same sense (or output) pads on both sides.

    Each SOURCE / REGULATOR adds one "V(p) - V(n) = V" row to the system;
    two identical rows leave it with no unique answer, and the solve comes
    back with voltages in the megavolts behind a warning that blames
    floating copper. The usual cause is a multi-phase converter set up as
    one REGULATOR per phase, all sensing the same point."""
    seen: dict[tuple, object] = {}
    for d in loaded.annotations.directives:
        if getattr(d, "solve_excluded", False):
            continue
        key = _voltage_points(d)
        if key is None:
            continue
        other = seen.get(key)
        if other is None:
            seen[key] = d
            continue
        raise ValueError(
            f"{directive_label(other)} and {directive_label(d)} both hold "
            "their voltage between the same pads, so the solve has no "
            "single answer. Two supplies can't both set one voltage: for a "
            "multi-phase converter use one REGULATOR with PDN_PHASE_NETS "
            "(user guide 4.7), otherwise remove or move one of them.")


def _flag_open_loop_rails(loaded: LoadedProject) -> list[str]:
    """Find rails that can't carry current - an analysis group holding only
    sources (``SourceSpec`` / ``RegulatorSpec``) or only sinks (``SinkSpec``)
    - and mark their directives ``solve_excluded`` so ``build_problem`` leaves
    them out of the FEM. The directives stay in
    ``loaded.annotations.directives`` so the viewer still draws their markers.

    Operates on the final merged directive list (schematic + editor
    directives are appended before this runs), so a rail closed by a mix of
    schematic and editor markers is correctly recognised as solvable.

    Returns one human-readable warning per skipped rail and also appends them
    to ``loaded.annotations.warnings``.
    """
    directives = loaded.annotations.directives
    nets = loaded.extracted.nets

    # ``open_loop_rails`` was added to AnnotationResult after some design-info
    # caches were written; an unpickled-from-old-cache annotations object can
    # lack it. Seed it so the reconcile assignment below (and the connectivity
    # guard in build_problem) never AttributeError on a stale cache.
    if not hasattr(loaded.annotations, "open_loop_rails"):
        loaded.annotations.open_loop_rails = []

    # Loads left out of this run (the Run chooser): analyse the rails as if
    # they weren't there, so a rail left with no load is left out too - its
    # source, and a regulator feeding it, then draw nothing either.
    off_idx = {i for i, d in enumerate(directives)
               if isinstance(d, SinkSpec)
               and directive_label(d).upper() in RUN_LOADS_OFF}
    # Regulators whose output copper is left out (the Run chooser's Output
    # copper column): each is solved as a load on its input rail.
    lumped_idx = {i for i, d in enumerate(directives)
                  if isinstance(d, RegulatorSpec)
                  and directive_label(d).upper() in RUN_REGULATORS_LUMPED}
    loaded.lumped_regulators = []
    if off_idx or lumped_idx:
        excluded_idx, sub_warnings, lumped = _run_choice_exclusions(
            directives, nets, loaded.extracted, off_idx, lumped_idx)
        # A rail emptied by the choice is no design fault: keep only the
        # warnings a full run would give too.
        _full_excluded, full_warnings = _analyze_open_loop_rails(
            directives, nets, extracted=loaded.extracted,
        )
        warnings = [w for w in sub_warnings if w in set(full_warnings)]
        emptied = sorted({directive_label(directives[i])
                          for i in excluded_idx - off_idx - _full_excluded
                          - lumped.keys()})
        if off_idx:
            off_labels = sorted(directive_label(directives[i])
                                for i in off_idx)
            log.info("This run leaves out %d load(s) unticked in the Run "
                     "chooser: %s", len(off_labels), ", ".join(off_labels))
        for i, current in sorted(lumped.items()):
            d = directives[i]
            loaded.lumped_regulators.append(
                (directive_label(d), _lumped_stand_in(d, current)))
            log.info("Regulator %s: output copper left out in the Run "
                     "chooser, so it is solved as a %.4g A load on its "
                     "input (gain %.4g x the loads beyond it, plus "
                     "quiescent)", directive_label(d), current, d.gain)
        if emptied:
            log.info("…and with them, nothing left to supply: %s",
                     ", ".join(emptied))
        if not any(i not in excluded_idx
                   and isinstance(d, (SourceSpec, RegulatorSpec))
                   for i, d in enumerate(directives)):
            raise ValueError(
                "The loads ticked for this run leave no rail with both a "
                "supply and a load, so there is nothing to solve. Tick at "
                "least one load on a supplied rail in the Run chooser.")
    else:
        excluded_idx, warnings = _analyze_open_loop_rails(
            directives, nets, extracted=loaded.extracted,
        )

    # Reconcile (don't accumulate). The GUI hands the worker its in-memory
    # LoadedProject back for every Solve, so this can run repeatedly on the
    # same annotations object. Re-derive each directive's solve_excluded flag
    # from scratch - clearing it on rails the user has since closed - and
    # replace this run's open-loop warnings rather than appending, so cycling
    # Edit -> Solve doesn't stack duplicate flags / messages.
    rebuilt = []
    changed = False
    for i, d in enumerate(directives):
        want = i in excluded_idx
        if getattr(d, "solve_excluded", False) != want:
            d = dataclasses.replace(d, solve_excluded=want)
            changed = True
        rebuilt.append(d)
    if changed:
        loaded.annotations.directives = rebuilt

    prev = set(loaded.annotations.open_loop_rails)
    if prev:
        loaded.annotations.warnings = [
            w for w in loaded.annotations.warnings if w not in prev
        ]
    loaded.annotations.open_loop_rails = list(warnings)
    loaded.annotations.warnings.extend(warnings)
    for w in warnings:
        log.warning("%s", w)
    return warnings


class _LazyGeometryLayers(Sequence):
    """The active-net :class:`GeometryLayer` objects, plus the non-active ones
    appended on first use - joining the background union only when something
    actually reads them.

    ``build_problem`` used to end with ``active + rest_future.result()``,
    which put the *display-only* overlay geometry on the FEM's critical path:
    the solve waited for copper it never meshes. Nothing between that join
    and the return touched the list, and most consumers only pass it along,
    so the join belongs at the point of use.

    This is a real immutable ``Sequence`` rather than a future so every
    existing consumer keeps working unchanged - they index, iterate and
    ``len()`` it exactly as before, and the first of those resolves the rest.
    ``active_layers`` is available without blocking, which is what the
    diagnostics inside ``build_problem`` need.
    """

    __slots__ = ("_active", "_future", "_all")

    def __init__(self, active: list, future) -> None:
        self._active = list(active)
        self._future = future
        self._all: list | None = None

    def _resolve(self) -> list:
        if self._all is None:
            try:
                rest = self._future.result()
            except Exception as exc:
                # The overlay is cosmetic; a failure there must not sink a
                # solve that has already succeeded. It is logged by the
                # future's own done-callback too.
                log.warning(
                    "Non-active-net overlay geometry unavailable (%s) - "
                    "showing active rails only.", exc,
                )
                rest = []
            self._all = self._active + list(rest)
        return self._all

    @property
    def active_only(self) -> list:
        """The active-net layers, without joining the background union."""
        return self._active

    def __getitem__(self, index):
        return self._resolve()[index]

    def __len__(self) -> int:
        return len(self._resolve())

    def __iter__(self):
        return iter(self._resolve())

    def __repr__(self) -> str:
        state = "resolved" if self._all is not None else "pending"
        return (f"<_LazyGeometryLayers {len(self._active)} active "
                f"+ rest ({state})>")

    def __reduce__(self):
        # A Future is not picklable. No current caller pickles this (the
        # metadata builder consumes it and stores only derived values), but
        # if one ever does, resolving to a plain list is the graceful answer
        # rather than an opaque "cannot pickle _thread.RLock".
        return (list, (self._resolve(),))


def _log_build_timings(stages: list[tuple[str, float]], total: float) -> None:
    """Log a build_problem stage breakdown, slowest first.

    Mirrors :func:`pdnsolver.solver._log_timing_breakdown` so a solve log
    reads consistently across the geometry and FEM halves. Before this,
    build_problem reported a single geometry line and everything else - via
    coupling, stub filtering, the background-union join - was invisible,
    which is why the largest remaining costs in the pipeline could only be
    found by reading wall-clock gaps between log lines.
    """
    if not stages:
        return
    lines = [f"build_problem breakdown (total {total:.2f}s):"]
    accounted = 0.0
    for name, dt in sorted(stages, key=lambda kv: -kv[1]):
        accounted += dt
        pct = (100.0 * dt / total) if total > 0 else 0.0
        lines.append(f"    {dt:7.2f}s  {pct:5.1f}%  {name}")
    other = total - accounted
    if other > 0.005:
        pct = (100.0 * other / total) if total > 0 else 0.0
        lines.append(f"    {other:7.2f}s  {pct:5.1f}%  (untimed)")
    log.info("\n".join(lines))


def _split_prebuilt_per_net_layers(
    extracted, per_net_layers, active_nets: set[int],
) -> tuple[list[GeometryLayer], object]:
    """Stand-in for :func:`build_per_net_geometry_layers_split` when the
    per-net copper is already built (the on-disk per-net geometry cache):
    the active rails' layers, and the rest as an already-finished future.

    The shapes are taken as they are, but each layer's conductance is
    recomputed from the stackup and the conductivity now in effect: the
    cache is keyed on the copper, not on Settings' temperature or
    resistivity, so a layer built under other settings would otherwise
    carry a stale sheet conductance into the FEM.
    """
    import concurrent.futures

    from fypa.altium_geometry import NO_NET, _layer_conductance

    stackup_by_id = {s.layer_id: s for s in extracted.stackup}
    sigma_by_layer = {lid: _layer_conductance(s)
                      for lid, s in stackup_by_id.items()}
    active: list[GeometryLayer] = []
    rest: list[GeometryLayer] = []
    for gl in per_net_layers:
        sigma = sigma_by_layer.get(gl.layer_id)
        if sigma is not None and sigma != gl.conductance:
            gl = dataclasses.replace(gl, conductance=sigma)
        # With no directive touching a net every real net is active, as in
        # build_per_net_geometry_layers_split.
        is_active = (gl.net_index in active_nets if active_nets
                     else gl.net_index != NO_NET)
        (active if is_active else rest).append(gl)
    done: concurrent.futures.Future = concurrent.futures.Future()
    done.set_result(rest)
    return active, done


def _regulators_fed_through_series(directives, nets) -> list[tuple[str, str]]:
    """``(regulator designator, input net)`` for every REGULATOR whose input
    net also has a SERIES element on it (a ferrite bead, a fuse, an
    inductor's DCR), once per regulator and net.

    The regulator's input current then flows through that element as well as
    the loads on the net, which :func:`build_problem` warns about: the
    element drops more than its annotated loads alone would predict.

    An external-FET or multi-phase stage is not such a case. Its PATH parts
    reach the solve as SERIES elements too (the high-side FETs, a boost's
    inductor, a shunt in the inductor chain: see
    :func:`fypa.altium.smps_stage.finalize_smps_stages`), and the element
    itself is moved onto the output-side part, with IN_P on that part's
    switch-node pad. Read literally, every such stage has "IN_P on a net fed
    through a SERIES element": its own switch node, fed through its own
    high-side FET. So:

    * a SERIES element with a pad on a regulator's switch node (SW1, SW2 or
      a phase net) is part of that regulator's stage and is left out, and
    * a stage's input is where the user put it, its VIN-side pads
      (``vin_sense_p``), not the switch node the element was moved to.

    A SERIES element between the supply and such a stage's VIN is still
    reported.
    """
    def net_name(idx: int) -> str:
        return nets[idx].name if 0 <= idx < len(nets) else "?"

    regulators = [d for d in directives if isinstance(d, RegulatorSpec)]
    switch_nodes = {
        name.strip().upper()
        for d in regulators
        for name in (d.sw1_net, d.sw2_net, *d.phase_nets) if name}
    # The nets on either side of each SERIES element: nothing here says
    # which side is fed from which.
    series_nets: set[str] = set()
    for d in directives:
        if not isinstance(d, ResistorSpec):
            continue
        on = {net_name(pin.net_index) for pin in (*d.p.pins, *d.n.pins)}
        if any(name.strip().upper() in switch_nodes for name in on):
            continue
        series_nets |= on
    found: list[tuple[str, str]] = []
    for d in regulators:
        in_p = d.in_p
        if d.cut_resistance is not None and d.vin_sense_p is not None:
            in_p = d.vin_sense_p
        for in_net in dict.fromkeys(net_name(pin.net_index) for pin in in_p.pins):
            if in_net in series_nets:
                found.append((d.designator, in_net))
    return found


# Thousands of small networks, connections and resistors, all kept by the
# result: a full collection partway through finds nothing to free and cost
# 0.3 s on large boards. Restore the caller's GC state on exit.
@paused_gc()
def build_problem(
    loaded: LoadedProject,
    per_net_layers: list[GeometryLayer] | None = None,
) -> tuple[_pp.Problem, list[dict], dict[tuple[int, int], list],
           list[GeometryLayer]]:
    """Translate a :class:`LoadedProject` into a :class:`pdnsolver.problem.Problem`
    that can be handed straight to :func:`pdnsolver.solver.solve`.

    ``per_net_layers`` (optional) is the board's full per-(layer, net) copper
    as :func:`fypa.altium_geometry.build_per_net_geometry_layers` builds it
    for this ``loaded.extracted`` - normally read from the per-net geometry
    cache. Given it, the copper is not unioned again.

    Each :class:`GeometryLayer` becomes a padne ``Layer`` (preserving id-order
    so connections from through-hole pads land on the top layer they were
    assigned). Each :class:`DirectiveSpec` becomes a ``Network`` carrying one
    lumped element plus one ``Connection`` per resolved pin. Skipped directives
    (pins on un-modelled plane layers, etc.) are logged as warnings.

    Returns ``(problem, via_segment_records, stub_pieces_by_pair,
    per_net_layers)``:

    * ``via_segment_records`` - one dict per inserted via-coupling Resistor
      (location, layer pair, hop length, R) - pass to
      :func:`build_solve_metadata` so the viewer can do per-segment
      current/power analysis with the exact R the FEM used. (We can't
      stash it on the Problem itself because padne's Problem is frozen.)
    * ``stub_pieces_by_pair`` - ``{(layer_id, net_index): [Polygon, ...]}``
      of copper sub-pieces the stub filter excluded from the FEM. The
      viewer renders these as a neutral grey overlay so the user can
      still see the copper exists (vs. it just disappearing from the
      heatmap, which is misleading).
    * ``per_net_layers`` - the full per-(physical_layer, net) Shapely
      geometry for *every* net on the board, active or not. Passed to
      :func:`build_solve_metadata` so the viewer can outline copper
      belonging to other rails / signal nets via the Overlays control.
      The FEM itself only uses the active subset.
    """

    # Flag (and warn about) single-type rails - only sources or only sinks,
    # which can't carry current. Their directives are marked solve_excluded
    # and left out of the networks below, but kept in
    # ``loaded.annotations.directives`` so the viewer still draws the markers.
    # Their copper stays an "active" net so it's still visible in the result.
    _reverse_sinks_on_negative_rails(loaded)
    _flag_open_loop_rails(loaded)
    _refuse_shared_voltage_points(loaded)

    # Build padne Layers per (physical_layer, net) - so each net is its own
    # conductor in the FEM and cross-net unioning artefacts cannot bleed
    # voltage between rails. We restrict the set to "active" rails (nets that
    # any directive touches, plus any net bridged to one via a SERIES):
    # nets the user doesn't analyse don't need their own Layer, and including
    # them just clutters the GUI's layer selector with hundreds of signal
    # nets.
    active_nets = _collect_active_nets(loaded.annotations.directives,
                                       loaded.extracted)

    # Compute the via/PTH coupling sites up front so the stub-filter below
    # knows which sub-pieces have via connections (and how many).
    enabled = loaded.extracted.enabled_copper_layer_ids()
    sites = _via_through_holes(loaded.extracted, enabled)
    active_sites = [s for s in sites if s.net_index in active_nets]

    # Build the (layer, net) → pin/via XY indexes used by the stub filter.
    pin_xys_by_pair = _collect_pin_xys_per_layer_net(
        loaded.annotations.directives,
        getattr(loaded, "absorbed_bridges", ()) or (),
    )
    via_xys_by_pair = _collect_via_xys_per_layer_net(active_sites)

    # Only the active rails' geometry is needed to assemble the FEM; the
    # other ~thousands of nets (the viewer's "all copper" overlay) are
    # unioned on a background thread that overlaps the rest of this
    # function. _rest_geom_future is joined just before the return.
    _build_t0 = time.monotonic()
    _build_stages: list[tuple[str, float]] = []

    def _stage(name: str, since: float) -> float:
        """Record a stage and return a fresh timestamp for the next one."""
        now = time.monotonic()
        _build_stages.append((name, now - since))
        return now

    _t_geom = time.monotonic()
    if per_net_layers is not None:
        active_layers, _rest_geom_future = _split_prebuilt_per_net_layers(
            loaded.extracted, per_net_layers, active_nets)
        _t_mark = _stage("Active-net geometry (prebuilt)", _t_geom)
        log.info("build_problem: reusing %d prebuilt per-net layer(s), "
                 "%d of them active", len(per_net_layers), len(active_layers))
    else:
        active_layers, _rest_geom_future = build_per_net_geometry_layers_split(
            loaded.extracted, active_nets,
        )
        _t_mark = _stage("Active-net geometry (union)", _t_geom)
        log.info("build_problem: active-net geometry built in %.2fs "
                 "(non-active nets unioning in background)",
                 time.monotonic() - _t_geom)
    # What-If punched vias: other nets' copper repoured around them (a
    # clearance hole cut in each pour / plane they pass through). Done on
    # the copper as built or read from the cache, so the cache stays the
    # board's own.
    _cutouts = getattr(loaded, "whatif_via_cutouts", None)
    if _cutouts:
        from fypa.whatif_vias import CutFuture, cut_clearances
        active_layers = cut_clearances(active_layers, _cutouts)
        _rest_geom_future = CutFuture(_rest_geom_future, _cutouts)
        _t_mark = _stage("Scenario via clearances", _t_mark)
    pp_layers: list[_pp.Layer] = []
    layer_by_layer_and_net: dict[tuple[int, int], _pp.Layer] = {}
    stub_pieces_by_pair: dict[tuple[int, int], list] = {}
    skipped_empty_pairs = 0
    solver_layers = [g for g in active_layers if not active_nets or g.net_index in active_nets]
    geometry_key, geometry = _problem_geometry.lookup(
        solver_layers, pin_xys_by_pair, active_sites)
    filtered_pieces = []
    for i, gl in enumerate(solver_layers):
        key = (gl.layer_id, gl.net_index)
        # Drop only truly-floating stub pieces - copper sub-islands with no
        # directive pin AND no via touchdown at all. Those have no reference
        # in the FEM and would emit an arbitrary potential. A single-via
        # dead-end island is KEPT: its via anchors it to the layer it
        # bridges to, so the FEM solves it cleanly (it takes that far-side
        # voltage at zero current) - see _filter_stub_pieces for the why.
        # The stub filter already requires an anchor for every kept piece,
        # including tiny slivers. A second area pass cannot drop anything.
        if geometry is None:
            filtered_shape, dropped_pieces = _filter_stub_pieces(
                gl.shape, pin_xys_by_pair.get(key, []), via_xys_by_pair.get(key, []))
            if geometry_key is not None:
                filtered_pieces.append((
                    None if filtered_shape is gl.shape else filtered_shape, tuple(dropped_pieces)))
        else:
            filtered_shape, dropped_pieces = geometry.pieces[i]
            if filtered_shape is None:
                filtered_shape = gl.shape
        if dropped_pieces:
            stub_pieces_by_pair.setdefault(key, []).extend(dropped_pieces)
        if filtered_shape.is_empty:
            # Every piece on this (layer, net) was a stub - skip the
            # padne Layer entirely. Directives/vias that wanted to land
            # here will be reported missing by the consumer code.
            skipped_empty_pairs += 1
            continue
        pl = _pp.Layer(
            shape=filtered_shape, name=gl.name, conductance=gl.conductance,
        )
        pp_layers.append(pl)
        layer_by_layer_and_net[key] = pl
    total_dropped = sum(len(v) for v in stub_pieces_by_pair.values())
    log.info("Built %d per-(layer, net) padne Layer(s) for %d active rail(s) "
             "across %d physical copper layer(s).",
             len(pp_layers), len(active_nets),
             # Read enabled-copper-layer count from extracted directly so we
             # don't trigger the lazy geometry build just to log a number.
             len(loaded.extracted.enabled_copper_layer_ids()))
    # Per-(layer, net) piece membership diagnostic. For each kept piece,
    # list the directive pins inside it and the via count. Surfaces cases
    # like: "R2's Pgnd pad lands on a piece with 0 vias" - meaning that
    # piece has no copper path to the other physical layer (and therefore
    # no path back to the reference vertex through ground plane stitching).
    # Such pieces produce the large ground-node-current symptom.
    nets_for_diag = loaded.extracted.nets
    def _diag_net_name(idx: int) -> str:
        return nets_for_diag[idx].name if 0 <= idx < len(nets_for_diag) else "?"
    # Build per-(layer, net) pin → designator/role index so we can name
    # which directive's pin lands where.
    pin_owner_by_pair: dict[tuple[int, int],
                            list[tuple[float, float, str, str]]] = {}
    for d in loaded.annotations.directives:
        role = type(d).__name__.replace("Spec", "")
        terms = _directive_terminals(d)
        for term in terms:
            for pin in term.pins:
                pin_owner_by_pair.setdefault(
                    (pin.layer_id, pin.net_index), []
                ).append((pin.point.x, pin.point.y, d.designator, role))
    # Per-(layer, net) piece-membership diagnostic - DEBUG-only. Testing each
    # kept piece against every directive pin and via is O(pieces × (pins +
    # vias)) shapely point-in-polygon calls (~2 s on a large board) and emits
    # hundreds of log lines, so the whole block is skipped unless DEBUG is on.
    if log.isEnabledFor(logging.DEBUG):
        for key, padne_layer in layer_by_layer_and_net.items():
            lid, ni = key
            net_name = _diag_net_name(ni)
            geoms = padne_layer.geoms
            # Dedupe vias by 1µm to match the stub filter.
            via_xys_raw = via_xys_by_pair.get(key, [])
            via_xys_unique = list(
                {(round(x * 1000), round(y * 1000)): (x, y) for x, y in via_xys_raw}
                .values()
            )
            owners = pin_owner_by_pair.get(key, [])
            if len(geoms) <= 1 and not owners and len(via_xys_unique) <= 1:
                continue  # Trivial single-piece layer with nothing notable.
            log.debug("  [diag] layer%d|%s: %d piece(s) kept, %d total via(s), "
                      "%d directive pin(s)",
                      lid, net_name, len(geoms),
                      len(via_xys_unique), len(owners))
            # Only enumerate per-piece details when there are multiple pieces
            # OR a single piece with notable contents - keeps the log readable
            # on big nets while still showing the diagnostic info.
            if len(geoms) > 1 or owners:
                for i, piece in enumerate(geoms):
                    pins_in_piece = [
                        f"{des}({role})" for (x, y, des, role) in owners
                        if piece.intersects(shapely.geometry.Point(x, y))
                    ]
                    vias_in_piece = sum(
                        1 for (x, y) in via_xys_unique
                        if piece.intersects(shapely.geometry.Point(x, y))
                    )
                    area_mm2 = piece.area
                    flag = ""
                    # Pieces with pins but 0 vias on a multi-layer net are the
                    # canonical "isolated pad" case: the directive lands here
                    # but there's no copper path to another layer.
                    if pins_in_piece and vias_in_piece == 0:
                        flag = "  ⚠ pin(s) but 0 vias - isolated from other layers"
                    log.debug("    piece#%d  area=%.3f mm²  vias=%d  pins=%s%s",
                              i, area_mm2, vias_in_piece,
                              ", ".join(pins_in_piece) if pins_in_piece else "(none)",
                              flag)

    if total_dropped or skipped_empty_pairs:
        log.info("Stub filter: dropped %d dead-end copper sub-piece(s); "
                 "skipped %d (layer, net) pair(s) that were entirely stubs.",
                 total_dropped, skipped_empty_pairs)

    # Cross-layer connectivity check, per net. Group every (layer, piece)
    # for a given net into connected components, where two pieces are in the
    # same component if they share a via XY (i.e., a via that lands inside
    # both pieces creates a coupling resistor between them). Pieces in
    # different components have NO copper path to each other - current sunk
    # into one component cannot return through another.
    #
    # This is the canonical diagnostic for "ground plane is fragmented" or
    # "ferrite bead's pads aren't on the same electrical island as the loads."
    nets_with_pins: dict[int, list[tuple[int, int, str, str]]] = {}
    # ↑ {net_idx: [(layer_id, piece_idx, designator, role), ...]}
    pieces_by_net = _copper_pieces_by_net(layer_by_layer_and_net)
    if geometry is None:
        site_contacts = _via_site_contacts(active_sites, pieces_by_net)
        if geometry_key is not None:
            _problem_geometry.remember(
                solver_layers, geometry_key, filtered_pieces, site_contacts, pp_layers)
    else:
        site_contacts = geometry.contacts
    via_xys_by_net: dict[int, dict[tuple[int, int], tuple[float, float]]] = {}
    for key, padne_layer in layer_by_layer_and_net.items():
        lid, ni = key
        geoms = padne_layer.geoms
        for x, y, des, role in pin_owner_by_pair.get(key, []):
            pt = shapely.geometry.Point(x, y)
            for pi, piece in enumerate(geoms):
                if piece.intersects(pt):
                    nets_with_pins.setdefault(ni, []).append((lid, pi, des, role))
                    break
        # The warning has always used the first XY in each micron cell.
        first_xy = via_xys_by_net.setdefault(ni, {})
        for xy in via_xys_by_pair.get(key, []):
            first_xy.setdefault((round(xy[0]*1000), round(xy[1]*1000)), xy)

    # User-facing connectivity warnings - a SOURCE and SINK that should drive
    # current through this net but land on copper islands with no path between
    # them. Surfaced through the same open_loop_rails pipeline as the
    # net-name-based open-loop check so the GUI pops a dialog rather than the
    # solve silently returning ~0 V at the sink (and a large ground-balancing
    # current). The viewer lists them in its Design issues panel.
    connectivity_warnings: list[str] = []
    for ni, pieces in pieces_by_net.items():
        if len(pieces) < 2 or len(nets_with_pins.get(ni, ())) < 2:
            continue  # A split across two components requires at least two pins.
        # Union-Find over piece indices for this net.
        parent = list(range(len(pieces)))
        def _find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        def _union(a: int, b: int) -> None:
            ra, rb = _find(a), _find(b)
            if ra != rb:
                parent[rb] = ra
        # Reuse the exact point-in-piece hits. Only this diagnostic uses the
        # rounded selection above, including pieces outside a barrel's span.
        if ni in site_contacts.piece_hits:
            via_list = set(via_xys_by_net[ni].values())
            pi, vi = site_contacts.piece_hits[ni]
            first: dict[tuple[float, float], int] = {}
            for piece_id, via_id in zip(pi.tolist(), vi.tolist()):
                site = active_sites[via_id]
                point_xy = (site.x_mm, site.y_mm)
                if point_xy not in via_list:
                    continue
                base = first.setdefault(point_xy, piece_id)
                if base != piece_id:
                    _union(base, piece_id)

        _union_absorbed_bridge_ends(loaded.absorbed_bridges, ni, pieces, _union)

        # Group into components.
        components: dict[int, list[int]] = {}
        for idx in range(len(pieces)):
            components.setdefault(_find(idx), []).append(idx)
        if len(components) <= 1:
            continue  # All pieces connected - healthy net.

        net_name = _diag_net_name(ni)
        # Only report nets that have multiple components AND directive pins
        # in more than one component - those are the ones that actually
        # break the FEM (a multi-component net with all pins in one
        # component still solves correctly, the other components are stubs).
        pins_per_component: dict[int, list[tuple[int, int, str, str]]] = {}
        for (lid, pi, des, role) in nets_with_pins.get(ni, []):
            # Find which piece index this pin maps to
            for idx, (lid2, pi2, _) in enumerate(pieces):
                if lid == lid2 and pi == pi2:
                    pins_per_component.setdefault(_find(idx), []).append(
                        (lid, pi, des, role)
                    )
                    break
        # Always log nets with directive pins split across components.
        if len(pins_per_component) >= 2:
            log.warning(
                "  [diag] CONNECTIVITY BREAK on net %r: %d disconnected "
                "components, directive pins split across %d of them. "
                "Current sunk into one component cannot return through another "
                "- this drives the ground-balancing current in the solver.",
                net_name, len(components), len(pins_per_component),
            )
            for ci, (root, comp_indices) in enumerate(components.items()):
                total_area = sum(pieces[i][2].area for i in comp_indices)
                pins_here = pins_per_component.get(root, [])
                pin_summary = (
                    ", ".join(sorted({f"{des}({role})"
                                       for (_, _, des, role) in pins_here}))
                    if pins_here else "(no directive pins)"
                )
                layer_counts: dict[int, int] = {}
                for i in comp_indices:
                    layer_counts[pieces[i][0]] = layer_counts.get(pieces[i][0], 0) + 1
                layer_summary = ", ".join(
                    f"L{lid}×{n}" for lid, n in sorted(layer_counts.items())
                )
                log.warning(
                    "    component %d: %d piece(s) [%s], total area=%.1f mm², "
                    "pins=%s",
                    ci, len(comp_indices), layer_summary, total_area, pin_summary,
                )

            # Decide whether this split actually breaks a current loop (vs.
            # being several self-contained loops that merely share a net name).
            # A component is a "supply" if it holds a SOURCE/REGULATOR pin and a
            # "draw" if it holds a SINK pin. The loop is broken when a draw
            # component has no supply of its own while a supply lives in a
            # different component (the sink is stranded from every source), or
            # the mirror case. Independent {supply+draw} islands don't trip it.
            supply_comps = {
                root for root, pins in pins_per_component.items()
                if any(role in ("Source", "Regulator")
                       for (_, _, _, role) in pins)
            }
            draw_comps = {
                root for root, pins in pins_per_component.items()
                if any(role == "Sink" for (_, _, _, role) in pins)
            }
            stranded = (
                (supply_comps and (draw_comps - supply_comps))
                or (draw_comps and (supply_comps - draw_comps))
            )
            if stranded:
                island_descs = []
                for root, pins in pins_per_component.items():
                    labels = sorted({f"{des}({role})"
                                     for (_, _, des, role) in pins})
                    if labels:
                        island_descs.append(", ".join(labels))
                connectivity_warnings.append(
                    f"Net {net_name!r}: the source and sink markers sit on "
                    f"copper that is not electrically connected - {net_name} "
                    f"splits into {len(components)} disconnected island(s) and "
                    f"the markers land on different ones, so no current can "
                    f"flow between them. The sink will read ~0 V and the solve "
                    f"shows a large ground-balancing current; the result for "
                    f"this rail is unreliable. Connect the copper (a via or a "
                    f"SERIES link) or move the markers onto the same island. "
                    f"Markers per island: "
                    + "; ".join(f"[{d}]" for d in island_descs)
                )

    # Surface connectivity breaks to the user (-> metadata ->
    # the Design issues panel). Assigned, not appended: this
    # block re-derives them from scratch from the current geometry on every
    # build_problem call, so cycling Edit -> Solve can never stack duplicates
    # or leave a stale break behind after the user reconnects the copper. Also
    # drop the previous run's break messages from ``warnings`` before re-adding
    # this run's, for the same reason.
    prev_breaks = set(getattr(loaded.annotations, "connectivity_breaks", []))
    if prev_breaks:
        loaded.annotations.warnings = [
            w for w in loaded.annotations.warnings if w not in prev_breaks
        ]
    loaded.annotations.connectivity_breaks = list(connectivity_warnings)
    loaded.annotations.warnings.extend(connectivity_warnings)

    # Parts that conduct between a solved rail and copper the active-net
    # filter excluded. Re-derived from scratch every build_problem call and
    # assigned (not appended) for the same reason as the breaks above:
    # annotating the part must make the notice disappear on the next Solve.
    prev_bridges = set(getattr(loaded.annotations, "unannotated_bridges", []))
    if prev_bridges:
        loaded.annotations.warnings = [
            w for w in loaded.annotations.warnings if w not in prev_bridges
        ]
    bridge_warnings = _flag_unannotated_bridges(loaded)
    loaded.annotations.unannotated_bridges = list(bridge_warnings)
    loaded.annotations.warnings.extend(bridge_warnings)
    if bridge_warnings:
        log.info("Found %d unannotated net bridge(s) touching solved rails",
                 len(bridge_warnings))

    # Log every resolved directive at INFO level so the solve log always
    # shows what's in the FEM - makes it easy to spot wrong resistance
    # values, unexpected net connections, or missing elements.
    _nets_log = loaded.extracted.nets
    def _pin_net_names(term) -> str:
        if term is None:
            return "(ideal return)"
        names = {_nets_log[p.net_index].name
                 for p in term.pins if 0 <= p.net_index < len(_nets_log)}
        return ", ".join(sorted(names)) or "(none)"

    for d in loaded.annotations.directives:
        label = _channel_label(d.designator, getattr(d, "channel_index", None))
        if isinstance(d, SourceSpec):
            log.info("  SOURCE  %s: %.4g V  P=%s  N=%s",
                     label, d.voltage,
                     _pin_net_names(d.p), _pin_net_names(d.n))
        elif isinstance(d, SinkSpec):
            log.info("  SINK    %s: %.4g A  P=%s  N=%s",
                     label, d.current,
                     _pin_net_names(d.p), _pin_net_names(d.n))
        elif isinstance(d, ResistorSpec):
            log.info("  SERIES  %s: %.4g Ω (%.4g mΩ)  P=%s  N=%s",
                     label, d.resistance, d.resistance * 1000,
                     _pin_net_names(d.p), _pin_net_names(d.n))
        elif isinstance(d, RegulatorSpec):
            log.info("  REGULATOR %s: %.4g V  OUT_P=%s  OUT_N=%s  IN_P=%s  IN_N=%s",
                     label, d.voltage,
                     _pin_net_names(d.out_p), _pin_net_names(d.out_n),
                     _pin_net_names(d.in_p), _pin_net_names(d.in_n))

    log.info("Physics constants in effect: COUPLING_RESISTANCE_OHM=%.4g Ω, "
             "FALLBACK_VIA_RESISTANCE_OHM=%.4g Ω, PLATING_THICKNESS_MM=%.4g",
             COUPLING_RESISTANCE_OHM, FALLBACK_VIA_RESISTANCE_OHM,
             PLATING_THICKNESS_MM)

    # Single-net (PDN_NET) directives sharing one analysis group share an
    # ideal 0 Ω return node so their point-to-point current loop closes.
    # Mint one NodeID per return group up front; _directive_to_network wires
    # every single-net SOURCE/SINK in that group to it.
    return_ref_nodes: dict[int, _pp.NodeID] = {}
    for d in loaded.annotations.directives:
        if getattr(d, "solve_excluded", False):
            continue
        rg = getattr(d, "return_group", None)
        if rg is not None and rg not in return_ref_nodes:
            return_ref_nodes[rg] = _pp.NodeID()
    if return_ref_nodes:
        log.info("Single-net (PDN_NET) analysis: %d return group(s) with an "
                 "ideal 0 Ω return.", len(return_ref_nodes))

    networks: list[_pp.Network] = []
    # Every SINK is a copper-sensitivity target, keyed by the same label the
    # solve metadata gives it ("U5", "U7#1") so the viewer can match them -
    # unless Settings > Copper sensitivity turns it off, or leaves the load
    # out (COPPER_SENSITIVITY / SENSITIVITY_LOADS_OFF). Per rail, a rail's
    # loads share one field (SENSITIVITY_PER_RAIL).
    sensitivity_targets: list[tuple[str, _pp.BaseLumped]] = []
    sensitivity_rails: dict[str, list[str]] = {}
    # Each diode with a curve's network, so the solve can move it onto its curve.
    diode_networks: dict[str, _pp.Network] = {}
    for d in loaded.annotations.directives:
        if getattr(d, "solve_excluded", False):
            # Single-type rail (only sources or only sinks) - kept for display
            # but excluded from the FEM. See _flag_open_loop_rails.
            continue
        net = _directive_to_network(d, layer_by_layer_and_net, return_ref_nodes)
        if net is None:
            log.warning("Directive %s on %s produced no connections - skipping.",
                        type(d).__name__, d.designator)
            continue
        networks.append(net)
        if (COPPER_SENSITIVITY and isinstance(d, SinkSpec)
                and isinstance(net.elements[0], _pp.CurrentSource)
                and directive_label(d).upper() not in SENSITIVITY_LOADS_OFF):
            sensitivity_targets.append((directive_label(d), net.elements[0]))
            if SENSITIVITY_PER_RAIL:
                rail = _sink_rail_name(d, loaded.extracted.nets)
                sensitivity_rails.setdefault(rail, []).append(
                    directive_label(d))
        if _diode_curve.is_diode(d):
            diode_networks[_channel_label(d.designator, d.channel_index)] = net
    loaded.diode_networks = diode_networks
    # Regulators whose output copper this run leaves out: their regulator
    # directive is solve_excluded above, and a load on their input stands
    # in for them (see _run_choice_exclusions). Not a Copper ROI target.
    for label, stand_in in getattr(loaded, "lumped_regulators", ()) or ():
        net = _directive_to_network(stand_in, layer_by_layer_and_net,
                                    return_ref_nodes)
        if net is None:
            log.warning("Regulator %s: its input pads landed on no copper, "
                        "so its lumped %.4g A load is left out of this run.",
                        label, stand_in.current)
            continue
        networks.append(net)

    # Warn when a REGULATOR draws input current from a net that is also
    # downstream of a SERIES element (ferrite bead, inductor DCR, etc.).
    # The regulator's input current flows back through the SERIES element
    # and is NOT counted in "Total active sink current", so the SERIES
    # element will show a much larger voltage drop than the annotated sinks
    # alone would predict - which can make the whole downstream rail look
    # wrong. This is correct FEM behaviour but surprises most users. (The
    # FETs and inductors of an external-FET or multi-phase stage are part of
    # the regulator, not a feed to it, and are not reported.)
    for reg_designator, in_net in _regulators_fed_through_series(
            loaded.annotations.directives, loaded.extracted.nets):
        log.warning(
            "REGULATOR %s: IN_P is on net %r, which is also fed "
            "through a SERIES element. The regulator's input current "
            "flows back through that SERIES element and is NOT counted "
            "in 'Total active sink current'. If the SERIES element "
            "shows an unexpectedly large voltage drop, the regulator "
            "input current is the cause.",
            reg_designator, in_net,
        )

    # Re-emit physical bridges from auto-absorbed low-Ω SERIES directives.
    # The user's R2-style "0Ω jumper between two named-but-physically-
    # separate copper islands" was merged into a single net during load,
    # but the GEOMETRY didn't merge - the two pieces of copper are still
    # physically separated on the PCB, and only the SERIES component
    # bridged them. Materialise that bridge as a same-net Resistor at the
    # original pad locations so the FEM has a real current path between
    # the two formerly-separate-net pieces (now sharing one canonical net).
    for bridge in loaded.absorbed_bridges:
        p_layer = layer_by_layer_and_net.get(
            (bridge.p_layer_id, bridge.canonical_net_index)
        )
        n_layer = layer_by_layer_and_net.get(
            (bridge.n_layer_id, bridge.canonical_net_index)
        )
        if p_layer is None or n_layer is None:
            log.warning(
                "Absorbed bridge %s: cannot re-emit (canonical net layer "
                "missing). FEM may have a disconnected ground island.",
                bridge.designator,
            )
            continue
        # Diagnostic: report which pieces the bridge endpoints land on
        # (sanity check that we're actually bridging two different geom
        # pieces of the same net - i.e. doing useful work).
        p_pt = shapely.geometry.Point(bridge.p_x_mm, bridge.p_y_mm)
        n_pt = shapely.geometry.Point(bridge.n_x_mm, bridge.n_y_mm)
        p_piece_idx = next(
            (i for i, g in enumerate(p_layer.geoms) if g.intersects(p_pt)), None
        )
        n_piece_idx = next(
            (i for i, g in enumerate(n_layer.geoms) if g.intersects(n_pt)), None
        )
        log.info(
            "Bridge %s (R=%.4g Ω): P→piece#%s @(%.3f, %.3f), "
            "N→piece#%s @(%.3f, %.3f) on layer%d|%s.  "
            "Different pieces? %s",
            bridge.designator, bridge.resistance,
            p_piece_idx, bridge.p_x_mm, bridge.p_y_mm,
            n_piece_idx, bridge.n_x_mm, bridge.n_y_mm,
            bridge.p_layer_id,
            loaded.extracted.nets[bridge.canonical_net_index].name
            if 0 <= bridge.canonical_net_index < len(loaded.extracted.nets)
            else "?",
            p_piece_idx != n_piece_idx,
        )
        node_a, node_b = _pp.NodeID(), _pp.NodeID()
        bridge_resistor = _pp.Resistor(
            a=node_a, b=node_b, resistance=bridge.resistance,
            heat_source=True,
        )
        conns = [
            _pp.Connection(
                layer=p_layer,
                point=p_pt,
                node_id=node_a,
            ),
            _pp.Connection(
                layer=n_layer,
                point=n_pt,
                node_id=node_b,
            ),
        ]
        networks.append(_pp.Network(connections=conns, elements=[bridge_resistor]))
    if loaded.absorbed_bridges:
        log.info(
            "Re-emitted %d physical bridge(s) from absorbed SERIES "
            "directive(s) as same-net coupling resistor(s).",
            len(loaded.absorbed_bridges),
        )

    # Inter-layer coupling: every via + every through-hole pad gets a small
    # Resistor between the (physical layer, via_net) padne Layer pair for
    # each adjacent layer it spans. Because each net is its own Layer, this
    # is automatically net-correct - no oracle filter required.
    #
    # However, coupling is only added for vias on "active" nets - nets
    # actually referenced by a directive's terminal. Adding coupling for
    # signal-net vias (which have no source/sink) creates many tiny floating
    # subsystems that make the FEM matrix singular. Filtering by active nets
    # keeps the FEM well-posed: only the rails the user cares about are
    # solved.
    layer_z_mm = _layer_z_centers_mm(loaded.extracted, enabled)
    coupling, segment_records = _coupling_networks(
        active_sites, layer_by_layer_and_net, layer_z_mm,
        site_contacts=site_contacts,
    )
    if coupling:
        log.info("Added %d inter-layer coupling network(s) from %d active-net "
                 "via/through-hole site(s) (skipped %d signal-net sites).",
                 len(coupling), len(active_sites), len(sites) - len(active_sites))

    # Drop any FEM layer that has no reachable path to a directive (source /
    # sink / regulator / series) through coupling edges. Such layers are
    # isolated sub-systems: the solver has no forcing function for them and
    # produces arbitrary potentials (e.g. 0 V or other garbage) that corrupt
    # the heatmap. The per-piece stub filter above catches most cases but
    # misses configurations where a piece has 2+ via footprints touching it
    # yet those vias only bridge to other isolated slabs - never to a directive.
    pp_layers, coupling = _drop_unreachable_layers(
        pp_layers, layer_by_layer_and_net,
        networks, coupling,
        stub_pieces_by_pair, loaded.extracted.nets,
    )

    networks.extend(coupling)

    problem = _pp.Problem(
        layers=pp_layers,
        networks=networks,
        project_name=loaded.project_name,
        sensitivity_targets=tuple(sensitivity_targets),
        sensitivity_groups=tuple(
            (f"rail:{rail}", tuple(keys))
            for rail, keys in sorted(sensitivity_rails.items())),
    )
    # Join the backgrounded non-active-net union - it has been running while
    # the FEM assembly above ran. per_net_layers must carry every net: the
    # viewer's "all copper" overlay needs the non-active ones too.
    _t_mark = _stage("Problem assembly (layers, vias, networks)", _t_mark)
    # NOT joined here: the background union produces the viewer's display-only
    # overlay, so blocking on it would put geometry the FEM never meshes on
    # the solve's critical path. The wrapper joins on first read instead.
    per_net_layers = _LazyGeometryLayers(active_layers, _rest_geom_future)
    _log_build_timings(_build_stages, time.monotonic() - _build_t0)
    return problem, segment_records, stub_pieces_by_pair, per_net_layers


def _count_user_net_references(proj: ExtractedProject) -> dict[str, int]:
    """Count how often each net name appears in user-written ``PDN_*_NET``
    schematic parameters. Used to pick a sensible canonical when merging
    nets: the net the user wrote in their annotations stays as-is, so
    no annotation updates are required after the merge."""
    pdn_net_key_re = re.compile(
        r"^PDN(\d+)?(\[[^\]]*\])?_.*_NET$", re.IGNORECASE,
    )
    counts: dict[str, int] = {}
    for comp in proj.sch_components:
        for key, value in comp.parameters.items():
            if not value:
                continue
            if pdn_net_key_re.match(key):
                name = str(value).strip().upper()
                if name:
                    counts[name] = counts.get(name, 0) + 1
    return counts


def _union_absorbed_bridge_ends(bridges, net_index: int, pieces, union) -> None:
    """Join the copper pieces at the two ends of each merged low-Ω link.

    A link at or below NET_MERGE_RESISTANCE_THRESHOLD_OHM is absorbed: its two
    nets become one and build_problem re-emits it as a coupling resistor, so
    the copper on either side is electrically one component even when no via
    joins them. ``pieces`` is the net's ``[(layer_id, piece_idx, polygon)]``;
    ``union(a, b)`` merges two indices into it. An end whose pad lands on no
    piece of its layer is skipped, which leaves the pieces apart as before.
    """
    for bridge in bridges:
        if bridge.canonical_net_index != net_index:
            continue
        ends = [
            next((i for i, (lid, _, piece) in enumerate(pieces)
                  if lid == end_layer
                  and piece.intersects(shapely.geometry.Point(x, y))), None)
            for end_layer, x, y in (
                (bridge.p_layer_id, bridge.p_x_mm, bridge.p_y_mm),
                (bridge.n_layer_id, bridge.n_x_mm, bridge.n_y_mm),
            )
        ]
        if None not in ends:
            union(*ends)


@dataclass(frozen=True, slots=True)
class _AbsorbedBridge:
    """Records the physical bridge a low-Ω SERIES element provided.

    After auto-merge, the SERIES directive's net assignment becomes
    redundant (both pads are now on the canonical net), but the physical
    copper-pad-to-copper-pad connection it provided is the ONLY thing
    holding the two formerly-separate-net copper islands together. If we
    just absorb the SERIES element and don't replace its bridge, the FEM
    sees the canonical net as two disconnected components and the solver
    falls apart (large ground-balancing currents). build_problem
    materialises this back as a same-net coupling Resistor at the
    original pad locations.
    """
    designator: str
    resistance: float
    p_layer_id: int
    p_x_mm: float
    p_y_mm: float
    n_layer_id: int
    n_x_mm: float
    n_y_mm: float
    canonical_net_index: int
    # The two nets this link originally joined, before the merge collapsed
    # them onto ``canonical_net_index``. Kept so the viewer can tell the user
    # *what* got shorted - after the merge both pads report the canonical
    # name, so the original pair is otherwise unrecoverable.
    p_net_index: int = NO_NET
    n_net_index: int = NO_NET


def _build_net_merge_map(
    annotations: AnnotationResult, proj: ExtractedProject,
) -> tuple[dict[int, int], set[str], list[_AbsorbedBridge]]:
    """Identify SERIES directives that are effectively net-merging shorts.

    A SERIES directive with resistance below
    :data:`NET_MERGE_RESISTANCE_THRESHOLD_OHM` is treated as a wire link
    between two nets - its R value is the user's approximation of "0 Ω".
    Modelling such a link as a tiny lumped Resistor between two large
    copper bodies in the FEM creates a fragile two-net topology that the
    direct linear solver handles poorly (large ground-balancing currents,
    huge residuals). Merging the two nets into one eliminates the lumped
    element entirely - the rail becomes a single FEM net with one mesh
    per physical layer, the solver is well-conditioned, and the user's
    "this is a wire" intent is faithfully represented.

    Canonical-selection heuristic per equivalence class (in priority order):

      1. **Most user references** - pick the net name that appears most
         often in raw ``PDN_*_NET`` parameters. The user keeps writing
         that name in their annotations, so it shouldn't get renamed away.
      2. **Shorter name** - generic ground names (``0V``, ``GND``) tend
         to be short.
      3. **Lower index** - final deterministic tiebreak.

    Returns ``(net_remap, skipped_designators)``:
      * ``net_remap`` - ``{non_canonical_net_index: canonical_net_index}``.
      * ``skipped_designators`` - designators of the merged SERIES
        directives. These are excluded from the second annotation parse
        because, after merging, both pins land on the same net and
        ``_autoinfer_2pin_nets`` would correctly fail (same-net pads).
    """
    from fypa.autosetup.nets import is_ground, looks_like_rail, rail_voltage

    parent: dict[int, int] = {}
    # Per class root: does it hold a ground net / a rail, and which voltages
    # its rail names carry. A chain of 0 Ω option straps (a pull-up and a
    # pull-down of which only one is fitted, or a "12 V or 3V3" selector)
    # would otherwise fold a rail into ground, or two rails into one.
    has_gnd: dict[int, bool] = {}
    has_rail: dict[int, bool] = {}
    volts: dict[int, frozenset[float]] = {}

    def _name(x: int) -> str:
        return proj.nets[x].name if 0 <= x < len(proj.nets) else ""

    def _find(x: int) -> int:
        if x not in parent:
            parent[x] = x
            n = _name(x)
            v = rail_voltage(n) if n else None
            has_gnd[x] = bool(n) and is_ground(n)
            has_rail[x] = bool(n) and not has_gnd[x] and (
                v is not None or looks_like_rail(n))
            volts[x] = frozenset({round(v, 3)}) if v is not None else frozenset()
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _conflict(a: int, b: int) -> str | None:
        """Why joining ``a``'s and ``b``'s classes would short a supply."""
        ra, rb = _find(a), _find(b)
        if ra == rb:
            return None
        if (has_gnd[ra] and has_rail[rb]) or (has_gnd[rb] and has_rail[ra]):
            return "a supply rail to ground"
        if volts[ra] and volts[rb] and volts[ra] != volts[rb]:
            return "two rails of different voltage"
        return None

    def _union(a: int, b: int) -> None:
        ra, rb = _find(a), _find(b)
        if ra == rb:
            return
        # Provisional canonical = smaller index. We'll re-pick the
        # canonical per equivalence class below using a smarter heuristic.
        keep, gone = (ra, rb) if ra < rb else (rb, ra)
        parent[gone] = keep
        has_gnd[keep] = has_gnd[keep] or has_gnd[gone]
        has_rail[keep] = has_rail[keep] or has_rail[gone]
        volts[keep] = volts[keep] | volts[gone]

    skipped: set[str] = set()
    # Stash per-directive pad info so we can re-emit the physical bridge
    # after the merge - we need both the P and N pin's (layer, x, y).
    candidate_bridges: list[tuple[ResistorSpec, TerminalPin, TerminalPin]] = []
    for d in annotations.directives:
        if not isinstance(d, ResistorSpec):
            continue
        if d.resistance > NET_MERGE_RESISTANCE_THRESHOLD_OHM:
            continue
        p_nets = {pin.net_index for pin in d.p.pins if pin.net_index >= 0}
        n_nets = {pin.net_index for pin in d.n.pins if pin.net_index >= 0}
        why = next((w for pa in p_nets for pb in n_nets
                    if (w := _conflict(pa, pb))), None)
        if why is not None:
            # Neither merged nor modelled as SERIES (pass 2 skips it): a 0 Ω
            # here would be a dead short, so it is almost certainly an
            # option link that isn't fitted in the build being modelled.
            skipped.add(d.designator.upper())
            pn = ", ".join(sorted(_name(x) for x in p_nets))
            nn = ", ".join(sorted(_name(x) for x in n_nets))
            annotations.note_absorbed(
                f"{d.designator}: {d.resistance:g} Ω link between {pn} and "
                f"{nn} would short {why} through the other low-Ω links - "
                f"left open at DC (treated as not fitted). If it really is "
                f"fitted, give it a resistance in the Bridges tab."
            )
            log.warning("Low-Ω merge: %s left open - would short %s (%s / %s)",
                        d.designator, why, pn, nn)
            continue
        merged_any = False
        for pa in p_nets:
            for pb in n_nets:
                if pa != pb:
                    _union(pa, pb)
                    merged_any = True
        if merged_any:
            skipped.add(d.designator.upper())
            # Record one P pin and one N pin to define the bridge location.
            # Picking the first pin of each terminal is sufficient - even if
            # the directive has multi-pin terminals, all pins on one side
            # land on the same merged-net copper.
            if d.p.pins and d.n.pins:
                candidate_bridges.append((d, d.p.pins[0], d.n.pins[0]))

    # Group net_indices into equivalence classes.
    classes: dict[int, set[int]] = {}
    for net_idx in list(parent.keys()):
        classes.setdefault(_find(net_idx), set()).add(net_idx)

    # Pick canonical per class using the user-reference heuristic.
    user_refs = _count_user_net_references(proj)

    def _canonical_key(net_idx: int) -> tuple[int, int, int]:
        if 0 <= net_idx < len(proj.nets):
            name = proj.nets[net_idx].name.upper()
            # Negate the reference count so higher counts sort first
            # (min() is used to pick the canonical).
            return (-user_refs.get(name, 0), len(name), net_idx)
        return (0, 1_000, net_idx)

    remap: dict[int, int] = {}
    for class_members in classes.values():
        if len(class_members) <= 1:
            continue
        canonical = min(class_members, key=_canonical_key)
        for member in class_members:
            if member != canonical:
                remap[member] = canonical

    # Materialise bridge records with the canonical net index resolved.
    bridges: list[_AbsorbedBridge] = []
    for d, p_pin, n_pin in candidate_bridges:
        # Both p_pin.net_index and n_pin.net_index belong to the same
        # equivalence class - apply the remap to get the canonical.
        canonical = remap.get(p_pin.net_index, p_pin.net_index)
        bridges.append(_AbsorbedBridge(
            designator=d.designator,
            resistance=d.resistance,
            p_layer_id=p_pin.layer_id,
            p_x_mm=p_pin.point.x,
            p_y_mm=p_pin.point.y,
            n_layer_id=n_pin.layer_id,
            n_x_mm=n_pin.point.x,
            n_y_mm=n_pin.point.y,
            canonical_net_index=canonical,
            p_net_index=p_pin.net_index,
            n_net_index=n_pin.net_index,
        ))
    return remap, skipped, bridges


def _carry_absorbed_notes(first: AnnotationResult,
                          second: AnnotationResult) -> None:
    """Copy pass-1 warnings that pass 2 can no longer raise.

    The post-merge re-parse is told to skip every designator the merge
    absorbed, so anything the first pass said about them - notably a Net
    Tie's "auto-bridged X ↔ Y", the only record that two rails were shorted
    together - is otherwise dropped on the floor along with the rest of the
    first result. Order is preserved and nothing pass 2 did manage to say is
    duplicated.
    """
    already = set(second.warnings)
    for note in first.absorbed_notes:
        if note in already:
            continue
        already.add(note)
        second.warnings.append(note)
        second.absorbed_notes.append(note)


def _premerge_pad_nets(
    proj: ExtractedProject, remap: dict[int, int],
) -> dict[tuple[int, str], int]:
    """``(component_index, PAD_DESIGNATOR) -> original net`` for every
    component pad the merge is about to move. See
    :attr:`LoadedProject.premerge_pad_nets`."""
    out: dict[tuple[int, str], int] = {}
    for pad in proj.pads:
        ci = getattr(pad, "component_index", None)
        if ci is None or ci < 0 or pad.net_index not in remap:
            continue
        out.setdefault((int(ci), (pad.designator or "").strip().upper()),
                       int(pad.net_index))
    return out


# The primitive tuples :func:`_apply_net_remap` rewrites, by attribute name.
_REMAPPED_PRIMITIVE_KINDS: tuple[str, ...] = (
    "tracks", "arcs", "vias", "pads", "regions", "shape_based_regions",
    "fills", "split_planes",
)


def _premerge_primitive_nets(
    proj: ExtractedProject, remap: dict[int, int],
) -> dict[str, dict[int, int]]:
    """``{kind: {index: original net}}`` for every primitive the merge is
    about to move, plus ``"planes": {layer_id: original net}`` for internal
    planes flooded by a merged-away net. Indices are positions in the
    primitive tuples, which :func:`_apply_net_remap` preserves."""
    out: dict[str, dict[int, int]] = {}
    for kind in _REMAPPED_PRIMITIVE_KINDS:
        moved = {i: int(it.net_index)
                 for i, it in enumerate(getattr(proj, kind, ()) or ())
                 if it.net_index in remap}
        if moved:
            out[kind] = moved
    name_to_index: dict[str, int] = {}
    for i, net in enumerate(proj.nets):
        name_to_index.setdefault(net.name, i)
    planes = {}
    for s in proj.stackup:
        if s.is_plane and s.plane_net_name:
            idx = name_to_index.get(s.plane_net_name)
            if idx is not None and idx in remap:
                planes[int(s.layer_id)] = idx
    if planes:
        out["planes"] = planes
    return out


def _premerged_layers(proj, assignments):
    """Build just the moved primitives, in the saved order and original nets."""
    from fypa.altium_geometry import (
        _shapes_to_geometry_layers,
        build_net_layer_shapes,
    )
    replaced: dict = {}
    canonical_of: dict[int, int] = {}
    for kind, idx_map in zip(_REMAPPED_PRIMITIVE_KINDS, assignments, strict=True):
        items = getattr(proj, kind, ()) or ()
        keep = []
        for i, orig in idx_map:
            if 0 <= i < len(items):
                canonical_of[orig] = int(items[i].net_index)
                keep.append(dataclasses.replace(items[i], net_index=orig))
        replaced[kind] = tuple(keep)
    # Plane floods are reported as whole-layer records above; building
    # them here would flood each plane with its (canonical) net again.
    replaced["stackup"] = tuple(
        dataclasses.replace(s, plane_net_name=None) if s.is_plane else s
        for s in proj.stackup)
    sub = dataclasses.replace(proj, **replaced)
    enabled = sub.enabled_copper_layer_ids()
    shapes = build_net_layer_shapes(sub, enabled, include_vias=True)
    shapes = {k: v for k, v in shapes.items() if k[1] in canonical_of}
    layers = _shapes_to_geometry_layers(sub, shapes)
    return layers, canonical_of


def build_premerged_copper_records(
    loaded: LoadedProject, viewer_geometry: ViewerGeometry | None = None,
) -> list[dict]:
    """Copper outlines of every net the low-Ω merge folded away, under its
    ORIGINAL name, for the viewer's hover ("Net: HS_SNS → +12V").

    After the merge each primitive carries only the canonical net, so the
    copper that used to be HS_SNS is indistinguishable from +12V's own. This
    rebuilds just the moved primitives under their original nets - a small
    fraction of the board - in the same record form as ``all_copper``, with
    the canonical name added. An internal plane flooded by a merged-away net
    is one ``whole_layer`` record with no polygons.

    Best effort: a failure returns ``[]`` and the hover simply shows the
    canonical name, as before.
    """
    moved = getattr(loaded, "premerge_primitive_nets", None) or {}
    if not moved:
        return []
    proj = loaded.extracted
    n_nets = len(proj.nets)

    def _name(i: int) -> str:
        return proj.nets[i].name if 0 <= i < n_nets else "?"

    out: list[dict] = []
    for lid, orig in (moved.get("planes") or {}).items():
        stack = next((s for s in proj.stackup if s.layer_id == lid), None)
        canonical = stack.plane_net_name if stack is not None else None
        out.append({"layer_id": int(lid), "net": _name(orig),
                    "canonical": canonical or "", "whole_layer": True,
                    "polygons": []})
    try:
        # The mapping is mutable. Freeze its order and positions once for
        # both the key and the build, so they cannot describe different edits.
        key = tuple(tuple((moved.get(k) or {}).items()) for k in _REMAPPED_PRIMITIVE_KINDS)
        if viewer_geometry is not None and not viewer_geometry.matches(proj):
            viewer_geometry = None
        cached = viewer_geometry.hover if viewer_geometry is not None else None
        if cached is not None and cached[0] == key:
            _, layers, aliases = cached
        else:
            layers, canonical_of = _premerged_layers(proj, key)
            aliases = canonical_of.items()
            if viewer_geometry is not None:
                viewer_geometry.remember_hover(key, layers, canonical_of)
        records = _build_all_copper_records(layers, _name)
        by_name = {_name(o): _name(c) for o, c in aliases}
        for rec in records:
            rec["canonical"] = by_name.get(rec["net"], "")
            out.append(rec)
    except Exception:
        log.warning("Original-net copper for the hover could not be built; "
                    "merged copper will show only its canonical net.",
                    exc_info=True)
    return out


def _apply_net_remap(
    proj: ExtractedProject, remap: dict[int, int],
) -> ExtractedProject:
    """Return a new ExtractedProject with all net references collapsed
    onto their canonical class representative.

    Every primitive (track, arc, via, pad, region) has its ``net_index``
    rewritten. ``proj.nets`` is left UNCHANGED so name-based lookups in
    the second annotation parse still resolve both the canonical and
    non-canonical names - `parse_annotations` is told about the remap
    separately and applies it after the name lookup to land on the
    canonical index. This way the user's annotations work regardless of
    which of the merged names they wrote.
    """
    if not remap:
        return proj
    dr = dataclasses.replace

    def _rebuild(items):
        # Only the handful of primitives whose net is actually remapped are
        # reallocated; the rest (the overwhelming majority) are kept as-is
        # rather than paying a dataclasses.replace per primitive.
        return tuple(
            dr(it, net_index=remap[it.net_index]) if it.net_index in remap else it
            for it in items
        )

    # Internal-plane sheets are flooded by NAME (`plane_net_name`), resolved
    # against ``proj.nets`` at geometry-build time - a path the primitive
    # net_index rewrite above never touches. If the plane's net is the
    # non-canonical member of a merge, that name still resolves to the
    # pre-merge index, the sheet lands in a bucket that is filtered out of the
    # active-net set, and the ENTIRE plane silently vanishes from the FEM
    # (return-path resistance grossly high). Rewrite each plane's net name to
    # its canonical net's name so the name lookup lands on the same index the
    # primitives now carry. Net names are unique per net in Altium, so the
    # first-index-wins lookup is bijective and the canonical name resolves to
    # the canonical index.
    name_to_index: dict[str, int] = {}
    for i, net in enumerate(proj.nets):
        name_to_index.setdefault(net.name, i)

    def _canonical_plane_name(s):
        if not s.is_plane or not s.plane_net_name:
            return s
        idx = name_to_index.get(s.plane_net_name)
        if idx is None or idx not in remap:
            return s
        canonical_name = proj.nets[remap[idx]].name
        if canonical_name == s.plane_net_name:
            return s
        return dr(s, plane_net_name=canonical_name)

    return dr(
        proj,
        tracks=_rebuild(proj.tracks),
        arcs=_rebuild(proj.arcs),
        vias=_rebuild(proj.vias),
        pads=_rebuild(proj.pads),
        regions=_rebuild(proj.regions),
        shape_based_regions=_rebuild(proj.shape_based_regions),
        fills=_rebuild(proj.fills),
        # Split-plane regions carry their net by index, like the primitives.
        split_planes=_rebuild(getattr(proj, "split_planes", ())),
        stackup=tuple(_canonical_plane_name(s) for s in proj.stackup),
        # nets unchanged - both canonical and non-canonical names still
        # resolve, and parse_annotations applies the remap after lookup.
    )


def load_project(prjpcb_path: str | Path,
                 pcbdoc_selector: str | Path | None = None,
                 no_auto_bridge: set[str] | None = None,
                 pdn_json: str | Path | None = None,
                 pdn_corner: str = "typ",
                 auto_series_max_ohm: float | None = DEFAULT_AUTO_SERIES_MAX_OHM,
                 cache_dir: str | Path | None = None,
                 read_cache: bool = True,
                 variant: str | None = None,
                 *,
                 strict_inputs: bool = False,
                 on_stage=None,
                 ) -> LoadedProject:
    """Load and prepare an Altium project for PDN analysis.

    Performs raw extraction + PDN_* annotation parsing. The legacy
    per-physical-layer single-union geometry is built lazily on first
    access of :attr:`LoadedProject.geometry`; the FEM solve path uses
    :func:`build_per_net_geometry_layers` and never touches it. Callers
    should consult :attr:`LoadedProject.is_solveable` and
    :attr:`LoadedProject.annotations.errors` before invoking the solver.

    ``pcbdoc_selector`` picks one of several ``.PcbDoc`` files when the
    project contains more than one (see :func:`fypa.altium.extract.extract_project`).

    ``no_auto_bridge`` is the set of designators the user has told the tool
    not to short automatically (the Bridges tab, persisted in the ``.fypa``).
    It has to arrive here rather than with the editor directives: the
    auto-bridge and the net merge it triggers both happen during annotation
    parsing, so by the time editor directives are applied the two nets have
    already been collapsed into one.

    ``auto_series_max_ohm`` models unannotated resistors at or below this
    value as SERIES with their own value (the ``.fypa``'s
    ``auto_series_max_ohm``); ``None`` or 0 turns it off. Applied during
    annotation parsing for the same reason as ``no_auto_bridge``.

    ``cache_dir`` / ``read_cache`` - the PCB- and schematic-side extract caches, see
    :func:`fypa.altium.extract.extract_project`.

    ``variant`` picks the Altium assembly variant (the ``.fypa``'s
    ``variant``): ``None`` follows the ``.PrjPcb``'s ``CurrentVariant``,
    ``""`` is the base design with every part fitted, a name picks that
    variant. Its Not Fitted parts are skipped while annotations are parsed -
    never bridged, merged or given a directive - and its alternate parts'
    parameters replace the base ones. Like ``no_auto_bridge`` it has to act
    here, before the net merge. See :mod:`fypa.altium.variants`.

    With ``strict_inputs``, a missing named variant or a power tree that
    cannot be read stops a headless check. The GUI can still recover.

    ``on_stage(text, done, total)``, when given, is told as each stage
    starts - the viewer's background design load shows it on a progress
    toast. It runs on the loading thread.

    Auto-merge pass: SERIES directives below
    :data:`NET_MERGE_RESISTANCE_THRESHOLD_OHM` are detected as electrical
    shorts and their two nets are merged into one before geometry
    building. This eliminates the fragile two-net topology that creates
    large ground-balancing currents in the FEM solver.
    """
    def _stage(text: str, done: int) -> None:
        if on_stage is not None:
            on_stage(text, done, 2)

    log.info("Stage 1/2: extracting %s", Path(prjpcb_path).name)
    _stage("Reading the board and schematics", 0)
    _t = time.monotonic()
    extracted = extract_project(prjpcb_path, pcbdoc_selector=pcbdoc_selector,
                                cache_dir=cache_dir,
                                read_cache=read_cache)
    log.info("Stage 1/2: extract done in %.2fs", time.monotonic() - _t)
    enabled = extracted.enabled_copper_layer_ids()
    log.info("  enabled copper layers: %s", enabled)

    # A Tomachie power-tree file supplies PDN_* parameters for the components
    # the designer did not annotate (fypa.tomachie_pdn).
    pdn_notes: list[str] = []
    pdn_designators: set[str] = set()
    if pdn_json is not None:
        from fypa.tomachie_pdn import (apply_to_project, applied_designators,
                                       read_pdn_for_board)
        # Any failure reading or applying the file (missing, malformed, an
        # unexpected shape anywhere in it) must leave the design loadable: the
        # path is saved in the .fypa and applied on every Solve, so a raise
        # here would stop the project opening at all. ``extracted`` is only
        # replaced once everything has succeeded.
        try:
            params, read_notes = read_pdn_for_board(pdn_json, pdn_corner, extracted)
            applied = applied_designators(params, extracted)
            new_extracted, more = apply_to_project(extracted, params)
        except Exception as e:
            if strict_inputs:
                raise ValueError(f"Cannot apply power tree {pdn_json}. {e}") from e
            pdn_notes = [f"pdn.json: {Path(pdn_json).name} not applied "
                         f"({type(e).__name__}: {e}); the design is loaded without it"]
            log.warning("  %s", pdn_notes[0])
        else:
            extracted, pdn_designators = new_extracted, applied
            pdn_notes = [f"pdn.json: {n}" for n in read_notes + more]
            log.info("  %s: PDN_* parameters for %d component(s), %s corner",
                     Path(pdn_json).name, len(params), pdn_corner)

    # Assembly variant: alternate-part parameters in, Not Fitted parts out.
    from dataclasses import replace as _dc_replace

    from fypa.altium.variants import (apply_param_overrides, bind_to_board,
                                      read_variants, resolve_variant)
    variant_choice = resolve_variant(read_variants(prjpcb_path), variant)
    if strict_inputs and variant and variant_choice.note:
        raise ValueError(f"Unknown assembly variant {variant!r}.")
    # Point each entry at the part Altium means (by UniqueId), not the
    # designator the variant was written with - see bind_to_board.
    variant_choice = _dc_replace(variant_choice, variant=bind_to_board(
        variant_choice.variant, getattr(extracted, "pcb_components", ())))
    extracted = apply_param_overrides(extracted, variant_choice.variant)
    on_board = {c.designator.upper()
                for c in getattr(extracted, "pcb_components", ()) or ()}
    not_fitted = set(variant_choice.not_fitted) & on_board
    variant_notes: list[str] = []
    # Parts the design file marks Do not populate (KiCad) - the base design's
    # Not Fitted list. A chosen KiCad variant already starts from it (and may
    # fit some of them: ``(dnp no)``), so it applies only to the base design.
    file_dnp = ({d.upper() for d in
                 getattr(extracted, "not_fitted_designators", ()) or ()} & on_board
                if variant_choice.variant is None else set())
    if file_dnp - not_fitted:
        shown = ", ".join(sorted(file_dnp - not_fitted)[:8])
        more = (f" and {len(file_dnp - not_fitted) - 8} more"
                if len(file_dnp - not_fitted) > 8 else "")
        variant_notes.append(
            f"{len(file_dnp - not_fitted)} part(s) marked Do not populate in "
            f"the design are left out ({shown}{more})")
    not_fitted |= file_dnp
    if variant_choice.note:
        variant_notes.append(f"Variant: {variant_choice.note}")
    if variant_choice.variant is not None:
        log.info("  assembly variant %r: %d part(s) not fitted, %d alternate(s)",
                 variant_choice.name, len(not_fitted),
                 len(variant_choice.variant.alternates))
        renamed = variant_choice.variant.renamed
        if renamed:
            shown = ", ".join(f"{a}→{b}" for a, b in renamed[:6])
            more = f" and {len(renamed) - 6} more" if len(renamed) > 6 else ""
            variant_notes.append(
                f"Variant {variant_choice.name!r}: {len(renamed)} entr(ies) carry "
                f"a designator from before the board was re-annotated; matched by "
                f"Altium's unique ID as Altium does ({shown}{more})")

    log.info("Stage 2/2: parsing PDN_* annotations (pass 1: discover merges)")
    _stage("Reading the PDN settings", 1)
    _t = time.monotonic()
    from fypa.altium.annotations import sheet_netlist_cache
    with sheet_netlist_cache(cache_dir):
        initial_annotations = parse_annotations(
            extracted, enabled_layers=enabled, no_auto_bridge=no_auto_bridge,
            auto_series_max_ohm=auto_series_max_ohm,
            skip_designators=not_fitted or None)
    log.info("Stage 2/2: annotations (pass 1) done in %.2fs",
             time.monotonic() - _t)

    # Identify low-Ω SERIES directives that are functionally net shorts and
    # build the equivalence map. If any merges are needed, rewrite the
    # ExtractedProject so all primitives use the canonical net index, then
    # re-parse annotations on the merged project (skipping the now-redundant
    # SERIES directives, whose two pads would otherwise both resolve to the
    # same merged net and trigger an auto-infer failure).
    net_remap, skipped_designators, absorbed_bridges = _build_net_merge_map(
        initial_annotations, extracted,
    )
    if net_remap:
        merge_descriptions = [
            f"{extracted.nets[old].name!r}→{extracted.nets[new].name!r}"
            for old, new in sorted(net_remap.items())
        ]
        log.warning(
            "Auto-merging %d net(s) bridged by low-Ω SERIES element(s) "
            "(threshold %.4g Ω): %s. Absorbed designator(s): %s",
            len(net_remap), NET_MERGE_RESISTANCE_THRESHOLD_OHM,
            ", ".join(merge_descriptions),
            ", ".join(sorted(skipped_designators)),
        )
        premerge_pad_nets = _premerge_pad_nets(extracted, net_remap)
        premerge_primitive_nets = _premerge_primitive_nets(extracted, net_remap)
        extracted = _apply_net_remap(extracted, net_remap)
        log.info("Stage 2/2: parsing PDN_* annotations (pass 2: on merged nets)")
        _t = time.monotonic()
        annotations = parse_annotations(
            extracted, enabled_layers=enabled,
            skip_designators=set(skipped_designators) | not_fitted,
            net_remap=net_remap,
            no_auto_bridge=no_auto_bridge,
            auto_series_max_ohm=auto_series_max_ohm,
        )
        log.info("Stage 2/2: annotations (pass 2) done in %.2fs",
                 time.monotonic() - _t)
        _carry_absorbed_notes(initial_annotations, annotations)
    else:
        annotations = initial_annotations
        premerge_pad_nets = {}
        premerge_primitive_nets = {}

    # Annotation warnings are silently stored in metadata but never logged
    # to the log file in the normal (solveable) code path. Log them here at
    # WARNING level so they always appear - auto-inferred SERIES nets are
    # particularly important: a component accidentally bridging two wrong
    # nets (e.g. +3V3L → GND) shows up here and causes large phantom currents.
    annotations.warnings.extend(getattr(extracted, "load_notes", ()) or ())
    annotations.warnings.extend(pdn_notes)
    annotations.warnings.extend(variant_notes)
    for w in annotations.warnings:
        log.warning("Annotation: %s", w)
    for e in annotations.errors:
        log.error("Annotation error: %s", e)
    for i in getattr(annotations, "infos", []):
        log.info("Annotation: %s", i)

    loaded = LoadedProject(
        extracted=extracted,
        annotations=annotations,
        no_auto_bridge_applied=frozenset(
            d.strip().upper() for d in (no_auto_bridge or ())
        ),
        auto_series_max_ohm_applied=auto_series_max_ohm,
        absorbed_bridges=absorbed_bridges if net_remap else [],
        merged_net_names=frozenset(
            extracted.nets[old].name
            for old in net_remap
            if 0 <= old < len(extracted.nets)
        ),
        premerge_pad_nets=premerge_pad_nets,
        premerge_primitive_nets=premerge_primitive_nets,
    )
    # Which Tomachie power-tree file (and corner) this load applied: a cached
    # load made with another one, or none, has to be rebuilt.
    loaded.pdn_json_applied = ((str(Path(pdn_json).resolve()), pdn_corner)
                               if pdn_json is not None else None)
    # Designators whose directives came from the Tomachie file, so the Setup tab
    # says where they came from instead of naming a schematic sheet.
    loaded.pdn_designators = frozenset(pdn_designators)
    # The variant request this load honoured (compared on every reuse, like
    # no_auto_bridge_applied) and what it resolved to (Properties / Bridges).
    loaded.variant_applied = variant
    loaded.variant_choice = variant_choice
    return loaded


if __name__ == "__main__":
    import sys

    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    if len(sys.argv) != 2:
        print("usage: python -m fypa.altium.loader PATH_TO.PrjPcb", file=sys.stderr)
        sys.exit(2)
    proj = load_project(sys.argv[1])
    print(proj.diagnostic_summary())
    sys.exit(0 if proj.is_solveable else 1)

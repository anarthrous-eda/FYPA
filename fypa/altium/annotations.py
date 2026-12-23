"""PDN_* annotation parser for FYPA.

Reads :class:`fypa.altium.extract.ExtractedProject` and produces typed lumped-element
directive specs (``SourceSpec``, ``SinkSpec``, ``ResistorSpec``,
``RegulatorSpec``) plus per-terminal pad resolution against the PCB. The
:mod:`fypa.altium.loader` module will turn these into padne ``Network`` objects.

Annotation schema (component parameters in the schematic)
---------------------------------------------------------
Every directive lives on a single Altium component as a set of parameters whose
names begin with ``PDN_``. ``PDN_ROLE`` selects the role; the other parameters
supply the value and the rail/return nets. Pin sets are auto-resolved by
finding the named component's pads that sit on the named net; explicit pin
overrides are honoured if supplied. A part-wide ``PDN_PINS_ONLY`` allowlist
(optional ``PDN_EXTRA_PINS`` union) restricts which pads may join any
rail before net matching - preferred in the SchLib for multi-rail parts.
Pins can still be excluded with a pin-level ``PDN_IGNORE`` or
``PDN_IGNORE_PINS`` (fine-tuning after the allowlist).

============   =============================   ==================================================
Role           Value params                    Net / pin params
============   =============================   ==================================================
SOURCE         PDN_V                           PDN_P_NET, PDN_N_NET  (overrides: *_PINS, *_DES)
                                               *or* PDN_NET         (overrides: PDN_PINS)
SINK           PDN_I                           PDN_P_NET, PDN_N_NET  (overrides: *_PINS, *_DES)
                                               *or* PDN_NET         (overrides: PDN_PINS)
SERIES         PDN_R                           PDN_P_NET, PDN_N_NET (optional) (overrides: *_PINS)
PATH           PDN_R                           PDN_P_NET, PDN_N_NET (optional) (overrides: *_PINS)
                                               PDN_SMPS_HOST (optional)
REGULATOR      PDN_V                           PDN_OUT_P_NET, PDN_OUT_N_NET,
               PDN_REGULATOR_TYPE              PDN_IN_P_NET,  PDN_IN_N_NET    (overrides: *_PINS)
               PDN_REGULATOR_EFFICIENCY        *or* PDN_GAIN (fixed override)
               PDN_QUIESCENT (optional)
               PDN_SMPS_TOPOLOGY (optional)    PDN_SW1_NET, PDN_SW2_NET (optional)
               BUCK|BOOST|BUCKBOOST|INVERTER
DRIVER         PDN_I (the load current)        PDN_OUT_P_NET, PDN_OUT_N_NET,
               PDN_V (optional)                PDN_IN_P_NET,  PDN_IN_N_NET    (overrides: *_PINS)
               PDN_QUIESCENT (optional)        PDN_LOAD_DES (+ LOAD_P_PINS, LOAD_N_NET, LOAD_N_PINS)
============   =============================   ==================================================

A DRIVER (a DAC / driver output, see :func:`_parse_driver`) becomes a gain-1
:class:`RegulatorSpec` on the host plus a :class:`SinkSpec` for ``PDN_I`` on
the ``LOAD_DES`` part's pads on the driver's output net, so the load's
current crosses the output copper *and* is drawn from the supply pin.

``PDN<n>_SPLIT=NET`` on a SOURCE / SINK (``P_PINS``) or REGULATOR / DRIVER
(``OUT_P_PINS``) channel makes one channel per net of its pins, before
anything else reads the part - see :func:`_split_channels_by_net`.

Check limits (optional; none of them changes the solve - see
:mod:`fypa.worst_case`): a SOURCE / REGULATOR output range as ``PDN_V_TOL``
*or* ``PDN_V_MIN`` / ``PDN_V_MAX``; a SINK's ``PDN_MIN_V`` / ``PDN_MAX_V``; a
REGULATOR's ``PDN_DROPOUT`` / ``PDN_VIN_MIN`` / ``PDN_VIN_MAX``.

Multi-connector P / N pads (``*_DES``)
--------------------------------------
Two-terminal SOURCE / SINK channels may pull a terminal's pads from **other**
components via ``PDN_P_DES`` / ``PDN_N_DES`` (or ``PDNn_P_DES`` /
``PDNn_N_DES``): a comma-separated list of designators (e.g. ``J1,J2``).
Without ``*_DES``, pads come from the host component only (unchanged).
With ``*_DES``, pads come **only** from the listed designators on the named
net - the host is not auto-included. ``PDN_*_PINS`` still filters pads on
those chosen components. Single-net (``PDN_NET``) mode stays single-component;
SERIES / REGULATOR ignore ``*_DES``. ``SourceSpec.designator`` remains the
host. On a host placed several times (a repeated sheet), each placement takes
the copy of each listed part that goes with it - by a shared net, else by
sheet path (:func:`_scope_des_placements`).

Single-net (point-to-point) SOURCE / SINK
------------------------------------------
A SOURCE or SINK normally names a rail net (``PDN_P_NET``) and a return net
(``PDN_N_NET``). For a point-to-point check on a net that has no return
reference - e.g. tracing copper from a connector to a high-side switch - give
``PDN_NET`` instead of the P/N pair. The directive then has one terminal on
PCB copper; its other terminal is an ideal 0 Ω return, so the result reflects
only that net's copper voltage drop.

``PDN_NET`` and ``PDN_P_NET``/``PDN_N_NET`` are mutually exclusive on one
directive - supplying both, or neither, is an error. Single-net mode is
SOURCE/SINK only (SERIES bridges two nets; REGULATOR has four terminals).

Current still has to flow in a closed loop: a single-net analysis needs at
least one SOURCE *and* one SINK on the same net. A rail with only one type
(an "open loop") can't carry current, so it is skipped - not solved - with a
per-rail warning, while the rest of the board still solves; the directives are
kept so the viewer still draws their markers (see
:func:`fypa.altium.loader._flag_open_loop_rails`). Every SOURCE and SINK that
shares a net must use the same mode - a group cannot mix single-net and
two-terminal directives (that *is* still an error).

Multi-channel SOURCE / SINK
---------------------------
Every role supports multiple independent channels on a single part -
useful for an IC with several supply pins, each on its own rail. Channels
are addressed by appending an integer to ``PDN`` in the parameter prefix:
the legacy unindexed form (``PDN_V`` / ``PDN_P_NET`` / …) and any number of
indexed channels (``PDN1_V`` / ``PDN1_P_NET`` / …, ``PDN2_V`` / …, …)
coexist as independent channels. Each channel produces its own directive
spec.

Example - a SINK with three independent supply rails::

    PDN_ROLE   = SINK
    PDN_I      = 500mA     PDN_P_NET  = +3V3   PDN_N_NET  = GND
    PDN1_I     = 250mA     PDN1_P_NET = +1V8   PDN1_N_NET = GND
    PDN2_I     = 50mA      PDN2_P_NET = +5V    PDN2_N_NET = GND

Indices are sparse (any positive integer; gaps allowed). A channel is
"present" when it has a value param for its role (``PDNn_V`` / ``PDNn_I`` /
``PDNn_R``), a channel-defining *terminal* param, or an indexed
``PDNn_ROLE`` - and the value may be **inherited** from the unindexed
template (``PDN_V`` when ``PDN1_V`` is omitted). Modifiers (``MIN_V``,
``GAIN``, ``QUIESCENT``, ``REGULATOR_TYPE``, ``REGULATOR_EFFICIENCY``) tune
a channel that already exists and never create one, so a stray
``PDN1_MIN_V`` cannot clone the unindexed directive off the template and
double-count it. A REGULATOR is defined by its ``OUT_*`` pair alone -
``PDN_IN_*`` is the side meant to be shared. All four roles support the
same indexed-prefix scheme.

Unindexed template inheritance
------------------------------
Unindexed ``PDN_*`` parameters act as defaults for indexed channels: for
channel *n*, ``PDNn_X`` wins when set, otherwise ``PDN_X`` is used. Two
limits keep a channel from inheriting something it never asked for:

* **Role.** The template belongs to the part-wide ``PDN_ROLE``, so only
  channels of that role read it. A ``PDN1_ROLE=SERIES`` channel on a
  ``PDN_ROLE=SINK`` part inherits nothing - otherwise it would pick up the
  sink's ``PDN_P_NET`` / ``PDN_N_NET`` and drop a resistor across the rail.
  A part with *no* part-wide role is the exception (the indexed-only
  ``PDNn_ROLE`` form): its unindexed params are pure templates, so every
  channel may read them.
* **Terminal mode.** Single-net (``NET`` / ``PINS``) and two-terminal
  (``P_NET`` / ``N_NET`` / ``*_PINS``) are mutually exclusive, so a channel
  that already declares one form does not inherit the other. A legacy
  ``PDN_NET`` channel and a two-terminal ``PDN1_*`` channel coexist fine.

When at least one indexed channel exists, the legacy ``index=None`` channel
is emitted only if it is a real channel in its own right: its **own** value
param (not an inherited one) plus a *complete* terminal set for its role. A
complete set means both sides of a two-terminal pair (or ``PDN_NET`` /
``PDN_PINS`` for single-net SOURCE/SINK); for REGULATOR, both ``OUT_*``
sides - so shared ``PDN_IN_*`` / ``PDN_N_NET`` / one SERIES side stay
templates. Terminals without a value (``PDN_P_NET`` + ``PDN_N_NET`` beside
only ``PDN1_I`` / ``PDN2_I``) are a terminal template, not a channel.
Parts with only ``PDNn_ROLE`` (no part-wide ``PDN_ROLE``) always treat the
unindexed form as template-only when indexed channels exist.

Example - dual SERIES paths sharing one resistance::

    PDN_ROLE   = SERIES
    PDN_R      = 0.05
    PDN1_P_NET = VIN_A     PDN1_N_NET = VOUT_A
    PDN2_P_NET = VIN_B     PDN2_N_NET = VOUT_B

Example - dual SERIES with a shared P-side net::

    PDN_ROLE   = SERIES
    PDN_R      = 0.05
    PDN_P_NET  = VIN
    PDN1_N_NET = VOUT_A
    PDN2_N_NET = VOUT_B

Example - dual REGULATOR outputs sharing Vin / type / voltage::

    PDN_ROLE           = REGULATOR
    PDN_V              = 3.3
    PDN_REGULATOR_TYPE = LDO
    PDN_IN_P_NET       = VIN       PDN_IN_N_NET = GND
    PDN1_OUT_P_NET     = VOUT_P    PDN1_OUT_N_NET = GND
    PDN2_OUT_P_NET     = GND       PDN2_OUT_N_NET = VOUT_N

The classic pattern with a real unindexed channel *plus* indexed ones
(``PDN_I`` + ``PDN_P_NET`` + ``PDN_N_NET`` alongside ``PDN1_I`` + …) is
unchanged: unindexed keeps a complete terminal pair, so it remains a
directive.

Values support SI prefixes and units (``500mA``, ``3V3``, ``1.5k``, ``0.1``).

Per-channel role (mixed-role parts)
-----------------------------------
``PDN_ROLE`` is the part-wide **default** role for every channel. Any
channel may override it with ``PDN<n>_ROLE`` - so a single physical part
can carry channels of different roles. This is what lets one component both
draw from its own supplies and drive outputs: e.g. a DAC that draws supply
current on its power rail (SINK) *and* passes its loads' current from its
PVDD pin out of its outputs (DRIVER).

A uniform-role part needs no ``PDN<n>_ROLE`` at all - two sinks are still
just ``PDN_ROLE = SINK`` plus ``PDN_I`` / ``PDN1_I``. Only the channels that
diverge from the default carry an override, so pick the majority role as
``PDN_ROLE`` and override the exceptions.

When every active channel carries its own ``PDN<n>_ROLE``, the part-wide
``PDN_ROLE`` may be omitted entirely - e.g. a part with a SERIES channel
(``PDN1_ROLE`` / ``PDN1_R``) and a SINK channel (``PDN2_ROLE`` / ``PDN2_I``)
on different nets. Each indexed channel must then declare its role explicitly;
channels without ``PDN<n>_ROLE`` and without a part-wide default are rejected.

Example - a DAC: supply SINK (channels 0/1) plus two DRIVER outputs::

    PDN_ROLE   = SINK                                    # part-wide default
    PDN_I      = 80mA    PDN_P_NET  = AVDD      PDN_N_NET  = GND
    PDN1_I     = 20mA    PDN1_P_NET = DVDD      PDN1_N_NET = GND
    PDN2_ROLE  = DRIVER                                  # this channel overrides
    PDN2_I     = 50mA    PDN2_OUT_P_NET = DAC_OUT0  PDN2_OUT_N_NET = GND
                         PDN2_IN_P_NET  = PVDD      PDN2_IN_N_NET  = GND
                         PDN2_LOAD_DES  = J4
    PDN3_ROLE  = DRIVER
    PDN3_I     = 20mA    PDN3_OUT_P_NET = DAC_OUT1  PDN3_OUT_N_NET = GND
                         PDN3_IN_P_NET  = PVDD      PDN3_IN_N_NET  = GND
                         PDN3_LOAD_DES  = J4

A channel's effective role selects which value param marks it "present"
(``_V`` for a SOURCE/REGULATOR channel, ``_I`` for SINK / DRIVER, ``_R`` for
SERIES) and which terminal / net parameters are recognised. ``PDN<n>_ROLE``
must be one of :data:`VALID_ROLES`. (A SOURCE and a SINK on the same
*net* of one part just feed current straight back - mixed-role parts are for
channels on **different** nets; a genuine input→output converter is better
modelled with a single REGULATOR channel.)

On **repeated schematic sheets** (Altium ``REPEAT``), ``PDN_*_NET`` may use
the local child-sheet net label; FYPA maps each PCB instance to its slot
net via pin connectivity (not via ``ChannelDesignatorFormatString``). See
the user guide. Sheet-symbol parameters ``PDN_<Designator>_*`` (e.g.
``PDN_J1_I``) override values per placement - see
:func:`_overrides_from_sheet_symbols`. The same can be written on the part
itself, keyed by the sheet it sits under: ``PDN[<sheet>]_*`` (e.g.
``PDN[1V0D]_V``, ``PDN1[SL8_3/VDAC1B]_I``) - see
:func:`_instance_selector_overrides`.

Auto-inference for 2-pin SERIES
--------------------------------
For a SERIES directive on a 2-pin component (inductor DCR, 0Ω jumper,
ferrite bead, sense resistor, ...), if neither nets nor pin overrides are
supplied for the **only** channel on that part, the parser fills in P_NET
and N_NET automatically from the two nets the component sits on. When a
part carries more than one SERIES channel (``PDN1_R`` + ``PDN2_R``, …),
each channel must name its nets or pin overrides explicitly - auto-inference
is not attempted.

Local net resolution (multi-channel / reused sheets)
----------------------------------------------------
``PDN_P_NET``, ``PDN_N_NET``, and ``PDN_NET`` may name a **local sheet label**
(e.g. ``VCC_EFUSE`` on ``efuse.SchDoc``) even when the PCB net is channel-
qualified (``VCC_EFUSE.4``, ``S00A_SL8M7``, ``CAN.RX1``, …). FYPA does **not**
parse ``ChannelDesignatorFormatString`` - resolution is **pin-driven**:

1. Direct PCB net-name match when the parameter already names a flattened net.
2. Compiled schematic netlist → schematic pin(s) for the local label on the
   inferred sheet → PCB pad(s) on that component instance (primary path).
3. Pad net names cross-checked against netlist ``aliases`` for that pin.
4. Degraded fallback (no compiled netlist): weak suffix heuristics only.

:class:`InstanceLocalNetResolver` (cached per :class:`ExtractedProject`) performs
sheet inference for PCB-only directives, instance-scoped local-net expansion
for SERIES bridge validation, and the steps above. See the user guide section
*Local net names* in ``docs/user-guide/01-sources-and-sinks.md``.
"""
from __future__ import annotations

import contextlib
import logging
import math
import re
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from pathlib import Path

import shapely.geometry

from fypa.altium.extract import (
    ExtractedProject,
    NO_NET,
    Pt2D,
    RawPad,
    RawSchSheetSymbol,
    register_project_load_hook,
)
from fypa.altium_geometry import _pad_polygon
from fypa.worst_case import NO_DROPOUT_TOPOLOGIES


log = logging.getLogger(__name__)


ROLE_KEY: str = "PDN_ROLE"
PARAM_PREFIX: str = "PDN_"
MULTI_LAYER_PAD_LAYER_ID: int = 74

# Indexed-channel suffix on parameter names. Matches "PDN_X" (no index) and
# "PDN<n>_X" (positive integer index) so roles can carry multiple
# independent channels on one part. Index `None` is the legacy unindexed
# form; integer indices are additional channels.
_INDEXED_KEY_RE = re.compile(r"^PDN(\d+)?_(.+)$", re.IGNORECASE)

# Sheet-symbol per-instance override: ``PDN_<Des>_<Key>``, optional indexed
# channel ``PDN_<Des>_<n>_<Key>``, optional REPEAT slot ``….N``.
# Designator must contain a digit (``J1``, ``U12A``) so ``PDN_P_NET`` /
# ``PDN_OUT_P_NET`` stay ordinary component keys.
_SHEET_OVERRIDE_KEY_RE = re.compile(
    r"^PDN_([A-Za-z]*\d[A-Za-z0-9]*)_(?:(\d+)_)?(.+?)(?:\.(\d+))?$",
    re.IGNORECASE,
)

# Component-side per-instance key: ``PDN[<sheet>]_<Key>``, optional indexed
# channel ``PDN<n>[<sheet>]_<Key>``. ``<sheet>`` is a sheet-symbol designator
# or a ``/``-separated path of them (``SL8_3/VDAC1B``) - see
# :func:`_instance_selector_overrides`.
_INSTANCE_KEY_RE = re.compile(r"^PDN(\d+)?\[([^\]]*)\]_(.+)$", re.IGNORECASE)

# Roles that produce a Resistor lumped element (a series resistance between
# two nets).
_RESISTOR_LIKE_ROLES: frozenset[str] = frozenset({"SERIES"})

VALID_ROLES: frozenset[str] = (
    frozenset({"SOURCE", "SINK", "REGULATOR", "DRIVER", "PATH", "FREEWHEEL"})
    | _RESISTOR_LIKE_ROLES
)

# Altium ``ComponentKind`` values that are Net Ties (altium_monkey.ComponentKind).
COMPONENT_KIND_NET_TIE_BOM: int = 3
COMPONENT_KIND_NET_TIE_NO_BOM: int = 4
NET_TIE_COMPONENT_KINDS: frozenset[int] = frozenset({
    COMPONENT_KIND_NET_TIE_BOM,
    COMPONENT_KIND_NET_TIE_NO_BOM,
})
# Synthetic SERIES resistance for auto-detected Net Ties. Must stay below
# ``fypa.altium.loader.NET_MERGE_RESISTANCE_THRESHOLD_OHM`` (0.6 mΩ) so the
# loader merges the two nets instead of inserting a fragile lumped short.
NET_TIE_BRIDGE_RESISTANCE_OHM: float = 0.5e-3

# Unannotated resistors whose value is at or below this are modelled as SERIES
# with their own value as PDN_R (current-sense shunts, mostly), instead of
# being left open at DC. Unlike the 0 Ω bridge this keeps the two nets apart
# unless the value is also under the loader's 0.6 mΩ merge threshold. Per
# project (``ProjectFile.auto_series_max_ohm``); 0 turns it off.
DEFAULT_AUTO_SERIES_MAX_OHM: float = 0.1
OPEN_SERIES_OHMS: float = 1e8

# A resistor value written in ohms and nothing else: "5m", "5mR", "5 mΩ",
# "0.005", "0R005", "5E-3", "10 mOhm". Anything with another unit ("500mA",
# "10uF") or extra text ("600R@100MHz") is refused - the part is then left
# alone rather than guessed at.
_OHM_ONLY_VALUE_PATTERN = re.compile(
    r"^(?:"
    r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?\s*[pnuµμmkKMG]?\s*"
    r"(?:R|r|Ω|Ω|[Oo][Hh][Mm][Ss]?)?"
    r"|\d+[RrkKmMuµμ]\d+(?:R|r|Ω|Ω|[Oo][Hh][Mm][Ss]?)?"
    r")$"
)
# Designators treated as resistors when the value comes from Value / Val /
# Comment rather than a dedicated Resistance parameter: R12, RS3, RSNS1.
_RESISTOR_DESIGNATOR_PATTERN = re.compile(r"^R(?:S|SNS|SENSE)?\d", re.IGNORECASE)

# Component parameters searched, in order, for a part's value when deciding
# whether it is a 0 ohm link. Mirrors fypa.caploop.identify's key list so the
# two agree on where an Altium part keeps its value.
_VALUE_PARAM_KEYS: tuple[str, ...] = (
    "Resistance", "Value", "Val", "Comment",
)
# Value strings that mean "this part is a solid piece of metal". Matched after
# upper-casing and stripping spaces / the ohm sign, so "0R", "0 R", "0R0",
# "0.0", "0E0", "0 OHM" and "0Ω" all land here.
_ZERO_OHM_VALUE_PATTERN = re.compile(
    r"^(?:0(?:[.,]0+)?(?:R0*|E0*|M0*|OHMS?)?|R0+|JUMPER|JMP|LINK|SHORT|"
    r"SHUNT|ZERO)$"
)
# Footprint-name fragments that identify a wire link / solder-bridge part
# whose value field is empty or unhelpful. Deliberately narrow: a false
# positive silently shorts two nets together, which is exactly the failure a
# PDN tool must not have.
# Net-tie footprints are deliberately NOT listed: a Net Tie is identified
# authoritatively by its Altium ComponentKind (see NET_TIE_COMPONENT_KINDS),
# so matching the footprint name too would bridge a *standard* component that
# merely reuses a net-tie land pattern.
_JUMPER_FOOTPRINT_FRAGMENTS: tuple[str, ...] = (
    "JUMPER", "SOLDERBRIDGE", "SOLDER_BRIDGE", "WIRELINK", "WIRE_LINK",
)

# Part-wide only (unindexed): restrict which pads may enter net matching.
# Channel indices belong to nets / per-terminal overrides, not this list.
_PART_WIDE_PIN_FILTER_SUFFIXES: frozenset[str] = frozenset({
    "PINS_ONLY", "EXTRA_PINS",
})
# Pin-filter modifiers that may legitimately hang on a symbol / instance
# without a PDN_ROLE (SchLib allowlist, EXTRA_PINS / IGNORE_PINS fine-tuning).
# Alone they are not a directive attempt - see parse_annotations stray check.
_PIN_FILTER_MODIFIER_SUFFIXES: frozenset[str] = (
    _PART_WIDE_PIN_FILTER_SUFFIXES | frozenset({"IGNORE_PINS"})
)
# Remote sense of a SOURCE / REGULATOR output: the part(s) (and optionally
# pins) the + and − sense lines land on. Modifiers, not channel-defining.
_REMOTE_SENSE_SUFFIXES: frozenset[str] = frozenset({
    "SENSE_DES", "SENSE_PINS", "SENSE_N_DES", "SENSE_N_PINS",
})
_COMMON_TERMINAL_SUFFIXES: frozenset[str] = frozenset({
    "NET", "PINS", "P_NET", "N_NET", "P_PINS", "N_PINS", "IGNORE_PINS",
}) | _PART_WIDE_PIN_FILTER_SUFFIXES
# The output range of a SOURCE / REGULATOR: a tolerance on PDN_V, or explicit
# limits (see resolve_voltage_range). Modifiers, not channel-defining.
_VOLTAGE_RANGE_SUFFIXES: frozenset[str] = frozenset({
    "V_TOL", "V_MIN", "V_MAX",
})
_KNOWN_SUFFIXES_BY_ROLE: dict[str, frozenset[str]] = {
    "SOURCE": _COMMON_TERMINAL_SUFFIXES | frozenset(
        {"V", "P_DES", "N_DES", "SPLIT"})
    | _REMOTE_SENSE_SUFFIXES | _VOLTAGE_RANGE_SUFFIXES,
    "SINK": _COMMON_TERMINAL_SUFFIXES | frozenset(
        {"I", "MIN_V", "MAX_V", "PIN_R", "P_DES", "N_DES", "SPLIT"}),
    "REGULATOR": _VOLTAGE_RANGE_SUFFIXES | frozenset({
        "V", "GAIN", "REGULATOR_TYPE", "REGULATOR_EFFICIENCY", "QUIESCENT",
        "DROPOUT", "VIN_MIN", "VIN_MAX",
        "OUT_P_NET", "OUT_N_NET", "OUT_P_PINS", "OUT_N_PINS",
        "IN_P_NET", "IN_N_NET", "IN_P_PINS", "IN_N_PINS",
        "IGNORE_PINS", "SPLIT",
        "SMPS_TOPOLOGY", "SW1_NET", "SW2_NET", "PHASE_NETS",
    }) | _PART_WIDE_PIN_FILTER_SUFFIXES | _REMOTE_SENSE_SUFFIXES,
    # An output that passes a load's current from a supply pin to an output
    # pin (a DAC or driver output): a gain-1 regulator on the host plus the
    # load SINK on the part(s) named by LOAD_DES. See _parse_driver.
    "DRIVER": frozenset({
        "I", "V", "QUIESCENT", "MIN_V", "MAX_V", "PIN_R",
        "OUT_P_NET", "OUT_N_NET", "OUT_P_PINS", "OUT_N_PINS",
        "IN_P_NET", "IN_N_NET", "IN_P_PINS", "IN_N_PINS",
        "LOAD_DES", "LOAD_P_PINS", "LOAD_N_NET", "LOAD_N_PINS",
        "IGNORE_PINS", "SPLIT",
    }) | _PART_WIDE_PIN_FILTER_SUFFIXES,
    "SERIES": frozenset({
        "R", "VF", "VF_CURVE", "P_NET", "N_NET", "P_PINS", "N_PINS", "IGNORE_PINS",
    }) | _PART_WIDE_PIN_FILTER_SUFFIXES,
    "PATH": frozenset({
        "R", "P_NET", "N_NET", "P_PINS", "N_PINS", "IGNORE_PINS",
        "SMPS_HOST",
    }) | _PART_WIDE_PIN_FILTER_SUFFIXES,
    # A non-synchronous buck's freewheel diode, bound to its regulator by
    # SMPS_HOST: P = anode (the ground side), N = cathode (the switch node),
    # DUTY = the stage's duty cycle Vout / Vin. R is optional: the pads'
    # coupling only (the diode's forward drop is not modelled).
    "FREEWHEEL": frozenset({
        "DUTY", "R", "P_NET", "N_NET", "P_PINS", "N_PINS", "IGNORE_PINS",
        "SMPS_HOST",
    }) | _PART_WIDE_PIN_FILTER_SUFFIXES,
}

_ALL_INHERITABLE_SUFFIXES: frozenset[str] = frozenset().union(
    *(_KNOWN_SUFFIXES_BY_ROLE.values())
)

# The two mutually exclusive terminal forms for SOURCE / SINK (see
# _terminal_mode). Template inheritance treats each as an atomic group: a
# channel that already picks one form must not inherit the other from the
# unindexed template, or it inherits its way into a "conflicts with" error.
_SINGLE_NET_SUFFIXES: frozenset[str] = frozenset({"NET", "PINS"})
_TWO_TERMINAL_SUFFIXES: frozenset[str] = frozenset({
    "P_NET", "N_NET", "P_PINS", "N_PINS",
})
# SOURCE / SINK may also draw one side from *other* components (PDN_*_DES),
# which _terminal_mode counts as a two-terminal marker like any other. Kept
# out of _TWO_TERMINAL_SUFFIXES itself because that set doubles as SERIES's
# channel-defining suffixes below, and SERIES has no *_DES form.
_TWO_TERMINAL_DES_SUFFIXES: frozenset[str] = frozenset({"P_DES", "N_DES"})
# The full two-terminal form, in the order _terminal_mode lists it back to the
# user. Template inheritance and _terminal_mode must agree on this set:
# omitting *_DES let a single-net PDNn_NET channel inherit an unindexed
# PDN_N_DES template it never asked for, and _terminal_mode then rejected the
# channel it had just been handed. Derived from one tuple so they cannot drift.
_TWO_TERMINAL_FORM_ORDER: tuple[str, ...] = (
    "P_NET", "N_NET", "P_PINS", "N_PINS", "P_DES", "N_DES",
)
_TWO_TERMINAL_FORM_SUFFIXES: frozenset[str] = frozenset(_TWO_TERMINAL_FORM_ORDER)

# Suffixes that *define* a channel, so setting one marks that channel present
# in _resolve_channel_roles. Deliberately narrower than
# _KNOWN_SUFFIXES_BY_ROLE: the modifiers (MIN_V, GAIN, QUIESCENT,
# REGULATOR_TYPE, REGULATOR_EFFICIENCY) tune a channel that already exists,
# so treating a stray PDN1_MIN_V as a channel would clone the whole unindexed
# directive off the template and double-count the load. A REGULATOR is
# defined by its OUT pair alone - PDN_IN_* is the side meant to be shared,
# so an indexed IN never conscripts a channel into existence.
_TERMINAL_SUFFIXES_BY_ROLE: dict[str, frozenset[str]] = {
    # *_DES included: a channel whose only per-channel parameter is its
    # return connector list (PDN1_N_DES=J3, PDN2_N_DES=J5 over a shared
    # unindexed template) is a channel. Without it those channels were never
    # discovered and the part silently collapsed to the unindexed directive.
    "SOURCE": _COMMON_TERMINAL_SUFFIXES | _TWO_TERMINAL_DES_SUFFIXES,
    "SINK": _COMMON_TERMINAL_SUFFIXES | _TWO_TERMINAL_DES_SUFFIXES,
    "REGULATOR": frozenset({
        "OUT_P_NET", "OUT_N_NET", "OUT_P_PINS", "OUT_N_PINS",
    }),
    # As REGULATOR, plus the load's own pins (each output usually lands on
    # its own connector pins, over a shared LOAD_DES template).
    "DRIVER": frozenset({
        "OUT_P_NET", "OUT_N_NET", "OUT_P_PINS", "OUT_N_PINS", "LOAD_P_PINS",
    }),
    "SERIES": _TWO_TERMINAL_SUFFIXES,
    "PATH": _TWO_TERMINAL_SUFFIXES,
    "FREEWHEEL": _TWO_TERMINAL_SUFFIXES,
}


# --- SI value parsing ---------------------------------------------------------

_SI_PREFIXES: dict[str, float] = {
    # Both micro signs: U+00B5 MICRO SIGN is what Altium emits, U+03BC GREEK
    # SMALL LETTER MU is what datasheets, Word and several CAD exports produce.
    # They are visually identical, so accepting only one silently drops the part.
    "f": 1e-15, "p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6,
    "m": 1e-3, "":  1.0,    "k": 1e3,  "K": 1e3,
    "M": 1e6,  "G": 1e9,    "T": 1e12,
}
# Units we tolerate trailing (the unit suffix is informational; we don't enforce
# unit/role consistency - the user is responsible for putting volts on a SOURCE).
# "R" is the EE ohm shorthand (10R = 10 Ω, 10mR = 10 mΩ); without it a value
# like "10mR" left the milli prefix unapplied and parsed as 10 Ω (1000× high).
# The engineering form "0R01" (R as decimal point → 0.01 Ω) is handled
# separately by _VALUE_RE's eng_letter branch and is unaffected.
_TRAILING_UNITS: tuple[str, ...] = (
    "V", "A", "Ohm", "OHM", "ohm", "Ω", "R", "Hz", "S", "F", "H", "%", "W",
    "Ohms", "Volt", "Volts", "VDC", "Amp", "Amps", "Ampere", "Amperes", "ADC",
    "Watt", "Watts", "Farad", "Farads", "Henry", "Henrys", "Henries",
)

_VALUE_RE = re.compile(
    r"""^\s*
    (?P<sign>[+-]?)
    (?:
        (?P<int>\d+)
        (?:
            (?P<dotfrac>\.\d*)?          # 3.3
            |
            (?P<eng_letter>[a-zA-Zµμ])     # 3V3 form: int + unit-letter + frac
            (?P<eng_frac>\d+)?
        )?
        |
        (?P<leaddot>\.\d+)               # .001 - no leading integer digit
    )
    (?P<rest>[a-zA-Zµμ%Ω]*)            # SI prefix / unit suffix
    \s*$
    """,
    re.VERBOSE,
)

_SCI_VALUE_RE = re.compile(
    r"""^\s*
    (?P<mantissa>[+-]?(?:\d+(?:\.\d*)?|\.\d+)[eE][+-]?\d+)
    (?P<rest>[a-zA-Zµμ%Ω]*)
    \s*$
    """,
    re.VERBOSE,
)

_SPACE_BEFORE_SUFFIX_RE = re.compile(
    r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s+(.+)$",
)

_MAX_VALUE_TEXT = 64      # characters; a real value is far shorter
_PARSE_VALUE_HINT = "; use forms like 100mA, 3V3, 1.5E-9"


def _normalize_si_text(text: str) -> str:
    """Collapse whitespace between numeric part and unit suffix (``100 mA`` → ``100mA``).

    Does not join a spaced exponent (``1.5 E-9`` stays as-is).
    """
    m = _SPACE_BEFORE_SUFFIX_RE.match(text)
    if m is None:
        return text
    suffix = m.group(2)
    if suffix and suffix[0] in "eE":
        return text
    return m.group(1) + suffix


_TRAILING_UNITS_LOWER = frozenset(u.lower() for u in _TRAILING_UNITS)


def _apply_si_suffix(magnitude: float, rest: str) -> float:
    if not rest:
        return magnitude
    # A trailing token that is itself a known unit (matched case-insensitively)
    # is a unit, never an SI prefix - so "F"/"f" are Farad, not femto, and the
    # two cases agree. Femto is still reachable when followed by a unit ("fF").
    if rest.lower() in _TRAILING_UNITS_LOWER:
        return magnitude
    first = rest[0]
    if first in _SI_PREFIXES and (
        len(rest) == 1
        or rest[1:].lower() in _TRAILING_UNITS_LOWER
    ):
        return magnitude * _SI_PREFIXES[first]
    # Never drop what was not understood: "1.5 mOhms" once read as 1.5 ohm.
    raise ValueError(f"unknown unit {rest!r}")


def parse_si_value(s: str) -> float:
    """Parse a value string with SI prefix and optional unit.

    Accepts:
        ``"500mA"``, ``"100 mA"``, ``"1.5k"``, ``"0.1"``, ``"3V3"`` (engineering form → 3.3),
        ``"1MΩ"``, ``"-2.7"``, ``"1.5E-9"``, ``"2.2e+6"``.

    Raises :class:`ValueError` on unparseable input.
    """
    if s is None:
        raise ValueError("empty value")
    text = str(s).strip()
    if len(text) <= _MAX_VALUE_TEXT:
        text = _normalize_si_text(text)
    if not text:
        raise ValueError("empty value")
    if len(text) > _MAX_VALUE_TEXT:
        raise ValueError(f"cannot parse value {text[:_MAX_VALUE_TEXT]!r}…")

    if re.search(r"\d[eE]", text):
        sci = _SCI_VALUE_RE.match(text)
        if sci:
            magnitude = float(sci.group("mantissa"))
            rest = sci.group("rest") or ""
            return _apply_si_suffix(magnitude, rest)

    m = _VALUE_RE.match(text)
    if not m:
        raise ValueError(f"cannot parse value {text!r}")

    sign = -1.0 if m.group("sign") == "-" else 1.0
    int_part = m.group("int")
    rest = m.group("rest") or ""

    if m.group("eng_letter") and not m.group("eng_frac"):
        # No digits after the letter, so it starts the unit: "10 mOhms".
        magnitude = _apply_si_suffix(float(int_part), m.group("eng_letter") + rest)
    elif m.group("eng_letter"):
        eng_letter = m.group("eng_letter")
        eng_frac = m.group("eng_frac")
        # Engineering form: digit + SI/unit letter + (digits) - e.g. 3V3, 4k7, 2u2
        # The letter is BOTH a unit/prefix indicator and the decimal point.
        magnitude = float(f"{int_part}.{eng_frac}")
        # Decide whether the letter is an SI prefix or just a unit.
        if eng_letter in _SI_PREFIXES:
            magnitude *= _SI_PREFIXES[eng_letter]
        # Allow trailing unit chars after eng form: 3V3, no _rest needed.
    else:
        if m.group("leaddot"):
            magnitude = float(m.group("leaddot"))   # ".001" → 0.001
        else:
            dotfrac = m.group("dotfrac") or ""
            magnitude = float(f"{int_part}{dotfrac}")
        magnitude = _apply_si_suffix(magnitude, rest)

    return sign * magnitude


# --- source / regulator output voltage range -----------------------------------

_TOLERANCE_HINT = "; use forms like 5%, 50mV or +3/-5%"


def parse_voltage_tolerance(text: str, nominal: float) -> tuple[float, float]:
    """``(v_min, v_max)`` for a tolerance on ``nominal`` volts.

    Accepts a symmetric tolerance (``5%``, ``±5%``, ``+/-50mV``), an
    asymmetric pair (``+3/-5%``, ``+3%/-5%``, ``-100mV/+50mV``) and a
    one-sided one (``-5%``). A percentage is of the nominal; anything else is
    volts and must carry a unit or SI prefix, because a bare ``5`` could mean
    either. Raises :class:`ValueError` on anything else.
    """
    raw = str(text or "").strip()
    if not raw:
        raise ValueError("empty tolerance")
    body = raw.replace("±", "").replace("+/-", "").replace("+-", "").strip()
    parts = [p.strip() for p in body.split("/")]
    if not 1 <= len(parts) <= 2 or not all(parts):
        raise ValueError(f"cannot parse tolerance {raw!r}{_TOLERANCE_HINT}")
    # In "+3/-5%" the unit is written once, on the last part.
    shared_pct = parts[-1].endswith("%")

    def _amount(part: str) -> tuple[int, float]:
        sign = 0
        if part[0] in "+-":
            sign = 1 if part[0] == "+" else -1
            part = part[1:].strip()
        is_pct = part.endswith("%")
        if is_pct:
            part = part[:-1].strip()
        elif not any(c.isalpha() for c in part):
            if not (shared_pct and len(parts) == 2):
                raise ValueError(
                    f"tolerance {raw!r} needs a unit{_TOLERANCE_HINT}")
            is_pct = True
        try:
            value = parse_si_value(part)
        except ValueError:
            raise ValueError(
                f"cannot parse tolerance {raw!r}{_TOLERANCE_HINT}") from None
        if value < 0:
            raise ValueError(f"cannot parse tolerance {raw!r}{_TOLERANCE_HINT}")
        return sign, (abs(nominal) * value / 100.0 if is_pct else value)

    amounts = [_amount(p) for p in parts]
    if len(amounts) == 1:
        sign, amt = amounts[0]
        low = amt if sign <= 0 else 0.0
        high = amt if sign >= 0 else 0.0
    else:
        signs = sorted(s for s, _a in amounts)
        if signs != [-1, 1]:
            raise ValueError(
                f"tolerance {raw!r} needs one + and one - part"
                f"{_TOLERANCE_HINT}")
        low = next(a for s, a in amounts if s < 0)
        high = next(a for s, a in amounts if s > 0)
    return nominal - low, nominal + high


def resolve_voltage_range(
    nominal: float,
    tolerance: str | None = None,
    v_min: float | None = None,
    v_max: float | None = None,
) -> tuple[float | None, float | None]:
    """The output range of a SOURCE / REGULATOR as ``(v_min, v_max)``, from a
    tolerance *or* explicit limits (either may be ``None`` = not given).

    Raises :class:`ValueError` when both forms are given or a limit is on the
    wrong side of the nominal.
    """
    if tolerance is not None and str(tolerance).strip():
        if v_min is not None or v_max is not None:
            raise ValueError(
                "give either a tolerance or a min / max range, not both")
        v_min, v_max = parse_voltage_tolerance(tolerance, nominal)
    if v_min is not None and v_min > nominal:
        raise ValueError(
            f"minimum {v_min:g} V is above the nominal {nominal:g} V")
    if v_max is not None and v_max < nominal:
        raise ValueError(
            f"maximum {v_max:g} V is below the nominal {nominal:g} V")
    return v_min, v_max


# --- per-component parameter lookup -------------------------------------------

def _ci_get(params: dict[str, str], key: str) -> str | None:
    """Case-insensitive parameter lookup with whitespace trimming.

    Altium's parameter sheet (and copy/paste from other tools) often leaves
    a stray leading/trailing space on values - e.g. ``" SINK"`` instead of
    ``"SINK"`` - and on parameter *names* too (``"PDN_P_PINS "``). Either
    would otherwise bounce the directive: a spaced value reaches the role
    validator as an unknown role, a spaced name makes the parameter invisible
    to lookup. Strip both ends of name and value here so every downstream
    consumer gets the canonical form. An all-whitespace value is treated as
    not-present.
    """
    key_l = key.lower()
    for k, v in params.items():
        if k.strip().lower() == key_l:
            if v is None:
                return None
            stripped = str(v).strip()
            return stripped if stripped else None
    return None


def _split_pin_list(s: str | None) -> list[str] | None:
    if s is None:
        return None
    items = [t.strip() for t in re.split(r"[,\s]+", s) if t.strip()]
    return items or None


def _sheet_key(name: str | None) -> str:
    """Normalized comparison key for a SchDoc name (slashes + case folded)."""
    return (name or "").replace("\\", "/").strip().lower()


def _sch_component_rows(
    proj: ExtractedProject,
    lookup_designator: str,
    schdoc_name: str | None = None,
) -> list:
    """Schematic component rows for one designator, scoped to a single sheet.

    A multi-part symbol contributes one row per part (all sharing the
    designator and sheet), so callers get every part of the same physical
    component - but never rows from a *different* placement.

    Sheet selection, in order:

    * ``schdoc_name`` matching rows on the same project-relative path → those
      rows. Paths are compared whole, so ``mod_a/Child.SchDoc`` and
      ``mod_b/Child.SchDoc`` never pool.
    * No exact match, but rows whose *basename* matches and which all sit on
      one sheet → those rows (covers a bare-basename hint, or bare row names
      from a legacy extract). An ambiguous basename resolves to nothing
      rather than guessing - same rule as :func:`_schdoc_path_key`.
    * No usable sheet hint at all → every row, but only when the designator
      occupies exactly one sheet project-wide.
    """
    if not lookup_designator:
        return []
    lu = lookup_designator.upper()
    rows = [c for c in proj.sch_components if c.designator.upper() == lu]
    if not rows:
        return []

    target = _sheet_key(schdoc_name)
    if target:
        exact = [c for c in rows if _sheet_key(c.schdoc_name) == target]
        if exact:
            return exact
        base = Path(target).name
        near = [c for c in rows if Path(_sheet_key(c.schdoc_name)).name == base]
        if near:
            sheets = {_sheet_key(c.schdoc_name) for c in near}
            if len(sheets) == 1:
                return near
            log.debug(
                "Ambiguous SchDoc basename %r for %s matches %s; refusing to "
                "pool schematic rows across sheets",
                base, lookup_designator, sorted(sheets),
            )
            return []
        # Sheet hint missed entirely - fall through to the project-wide rule.

    if len({_sheet_key(c.schdoc_name) for c in rows}) == 1:
        return rows
    return []


def _sch_ignored_pins(
    proj: ExtractedProject,
    lookup_designator: str,
    schdoc_name: str | None = None,
) -> frozenset[str]:
    """Pin designators marked ``PDN_IGNORE`` on matching schematic components.

    Rows come from :func:`_sch_component_rows`, so ignores are never unioned
    across two sheets that merely share a filename.
    """
    out: set[str] = set()
    for sch in _sch_component_rows(proj, lookup_designator, schdoc_name):
        out |= {p.upper() for p in sch.ignored_pins}
    return frozenset(out)


def _ignore_pins_for_channel(
    params: dict[str, str],
    idx: int | None,
    sch_ignored: frozenset[str],
) -> frozenset[str]:
    """Union of schematic pin ignores and ``PDN[_n]_IGNORE_PINS`` lists.

    Part-wide ``PDN_IGNORE_PINS`` always applies; ``PDNn_IGNORE_PINS`` applies
    only when resolving channel ``n``.
    """
    ignored: set[str] = set(sch_ignored)
    part_wide = _split_pin_list(
        _ci_get(params, _channel_key("IGNORE_PINS", None)),
    )
    if part_wide:
        ignored.update(p.upper() for p in part_wide)
    if idx is not None:
        ch = _split_pin_list(
            _ci_get(params, _channel_key("IGNORE_PINS", idx)),
        )
        if ch:
            ignored.update(p.upper() for p in ch)
    return frozenset(ignored)


def _merge_sch_pin_filters(
    proj: ExtractedProject,
    lookup_designator: str,
    schdoc_name: str,
    params: dict[str, str],
) -> dict[str, str]:
    """Overlay symbol-side pin-filter parameters onto a PCB parameter source.

    ``PDN_PINS_ONLY`` / ``PDN_EXTRA_PINS`` / ``PDN_IGNORE_PINS`` normally live
    on the SchLib symbol, while ``PDN_ROLE`` and the values land on the PCB
    instance after a Blanket / Parameter-Set ECO. That PCB source is then the
    *only* one parsed for the part (see :func:`_iter_pdn_parameter_sources`),
    so without this merge the symbol's allowlist is silently dropped and every
    pad on the named net rejoins the terminal - a hard-tied ``EN`` pad would
    take its share of a sink's current.

    A key already present on the PCB instance wins: it is the more specific,
    board-level statement. Multi-part symbols contribute the union of their
    parts' lists, since together they describe one physical component.
    """
    rows = _sch_component_rows(proj, lookup_designator, schdoc_name)
    if not rows:
        return params
    adopted: dict[str, str] = {}
    for suffix in sorted(_PIN_FILTER_MODIFIER_SUFFIXES):
        key = _channel_key(suffix, None)
        if _ci_get(params, key) is not None:
            continue  # PCB-side value is more specific - leave it alone.
        merged: list[str] = []
        seen: set[str] = set()
        for row in rows:
            for pin in _split_pin_list(_ci_get(row.parameters, key)) or ():
                if pin.upper() not in seen:
                    seen.add(pin.upper())
                    merged.append(pin)
        if merged:
            adopted[key] = ",".join(merged)
    if not adopted:
        return params
    return {**params, **adopted}


def _allow_pins_for_part(params: dict[str, str]) -> frozenset[str] | None:
    """Part-wide pin allowlist from ``PDN_PINS_ONLY`` ∪ ``PDN_EXTRA_PINS``.

    Returns ``None`` when neither parameter is set (unrestricted - every pad
    on the named net may join). ``PDN_EXTRA_PINS`` is always unioned in; when
    it is set without ``PDN_PINS_ONLY``, it alone forms the allowlist (not
    “all pads plus EXTRA”). Indexed ``PDNn_PINS_ONLY`` / ``PDNn_EXTRA_PINS``
    are not read here (see :func:`_warn_unknown_pdn_params`).
    """
    only = _split_pin_list(
        _ci_get(params, _channel_key("PINS_ONLY", None)),
    )
    extra = _split_pin_list(
        _ci_get(params, _channel_key("EXTRA_PINS", None)),
    )
    if only is None and extra is None:
        return None
    out: set[str] = set()
    if only:
        out.update(p.upper() for p in only)
    if extra:
        out.update(p.upper() for p in extra)
    return frozenset(out)


def _channel_key(suffix: str, index: int | None) -> str:
    """Compose the parameter name for a given suffix on channel ``index``.

    ``index=None`` returns the legacy unindexed key (``PDN_<suffix>``);
    any positive integer returns the indexed form (``PDN<n>_<suffix>``).
    """
    return f"PDN_{suffix}" if index is None else f"PDN{index}_{suffix}"


def _inheritable_suffixes(
    params: dict[str, str],
    index: int | None,
    role: str,
) -> frozenset[str]:
    """Suffixes channel ``index`` (effective ``role``) may inherit.

    Two narrowings, both about not inheriting something the channel never
    asked for:

    *Role* - the unindexed template belongs to the part-wide ``PDN_ROLE``, so
    only a channel of that same role may read it. A ``PDN1_ROLE=SERIES``
    channel on a ``PDN_ROLE=SINK`` part must not pick up the sink's
    ``PDN_P_NET`` / ``PDN_N_NET``: that silently bridges the two rails the
    sink sits across with a resistor nobody declared. A part with *no*
    part-wide role is the exception - its unindexed params are pure templates
    with no channel of their own, which is the indexed-only ``PDNn_ROLE``
    form - so every channel may read them.

    *Terminal mode* - a channel that already declares one of the two mutually
    exclusive SOURCE/SINK terminal forms does not inherit the other, which
    would otherwise turn a working ``PDN_NET`` + ``PDN1_P_NET``/``PDN1_N_NET``
    part into a ``_terminal_mode`` conflict.
    """
    part_role = _part_role_default(params)
    if part_role in VALID_ROLES and part_role != role:
        return frozenset()
    allowed = set(_KNOWN_SUFFIXES_BY_ROLE.get(role, _ALL_INHERITABLE_SUFFIXES))
    declares = {
        suffix for suffix in _SINGLE_NET_SUFFIXES | _TWO_TERMINAL_FORM_SUFFIXES
        if _ci_get(params, _channel_key(suffix, index)) is not None
    }
    if declares & _SINGLE_NET_SUFFIXES:
        allowed -= _TWO_TERMINAL_FORM_SUFFIXES
    if declares & _TWO_TERMINAL_FORM_SUFFIXES:
        allowed -= _SINGLE_NET_SUFFIXES
    return frozenset(allowed)


def _channel_get(
    params: dict[str, str],
    suffix: str,
    index: int | None,
    role: str,
) -> str | None:
    """Read ``PDN<n>_<suffix>``, falling back to unindexed ``PDN_<suffix>``.

    Indexed channels inherit unset parameters from the unindexed template,
    but only the suffixes :func:`_inheritable_suffixes` allows for ``role`` -
    so this agrees with what :func:`_materialize_channel_params` hands the
    per-role parsers, and role resolution cannot admit a channel the parser
    will then reject as missing its value.

    The legacy channel (``index is None``) never falls back - there is no
    further parent. ``PDN_ROLE`` is *not* read through this helper; use
    :func:`_effective_role` for role resolution.
    """
    direct = _ci_get(params, _channel_key(suffix, index))
    if direct is not None or index is None:
        return direct
    if suffix not in _inheritable_suffixes(params, index, role):
        return None
    return _ci_get(params, _channel_key(suffix, None))


def _materialize_channel_params(
    params: dict[str, str],
    index: int | None,
    role: str,
) -> dict[str, str]:
    """Copy ``params`` with unindexed templates written into indexed keys.

    For ``index is None`` returns a shallow copy unchanged. For an indexed
    channel, every suffix :func:`_inheritable_suffixes` allows that is missing
    as ``PDNn_X`` but present as ``PDN_X`` is copied onto ``PDNn_X``, so
    downstream helpers that look up exact channel keys (``_ci_get`` /
    ``_require_value``) see the effective value. ``role`` is the channel's
    *effective* role, not the part-wide default. Does not invent a
    ``PDNn_ROLE`` from ``PDN_ROLE``.
    """
    out = dict(params)
    if index is None:
        return out
    for suffix in _inheritable_suffixes(params, index, role):
        indexed_key = _channel_key(suffix, index)
        if _ci_get(out, indexed_key) is not None:
            continue
        template = _ci_get(params, _channel_key(suffix, None))
        if template is not None:
            out[indexed_key] = template
    return out


def _unindexed_has_defining_terminals(
    params: dict[str, str],
    role: str,
) -> bool:
    """True when the legacy channel has a *complete* terminal set for ``role``.

    A lone shared side (``PDN_N_NET``, ``PDN_P_NET``, ``PDN_IN_*``) is not
    enough - those stay templates when indexed channels exist. SOURCE/SINK
    may also be complete via single-net ``PDN_NET`` / ``PDN_PINS``.
    """
    if role in ("SOURCE", "SINK"):
        if (
            _ci_get(params, _channel_key("NET", None)) is not None
            or _ci_get(params, _channel_key("PINS", None)) is not None
        ):
            return True
        has_p = (
            _ci_get(params, _channel_key("P_NET", None)) is not None
            or _ci_get(params, _channel_key("P_PINS", None)) is not None
        )
        has_n = (
            _ci_get(params, _channel_key("N_NET", None)) is not None
            or _ci_get(params, _channel_key("N_PINS", None)) is not None
        )
        return has_p and has_n
    if role in ("SERIES", "PATH", "FREEWHEEL"):
        has_p = (
            _ci_get(params, _channel_key("P_NET", None)) is not None
            or _ci_get(params, _channel_key("P_PINS", None)) is not None
        )
        has_n = (
            _ci_get(params, _channel_key("N_NET", None)) is not None
            or _ci_get(params, _channel_key("N_PINS", None)) is not None
        )
        return has_p and has_n
    if role in ("REGULATOR", "DRIVER"):
        has_out_p = (
            _ci_get(params, _channel_key("OUT_P_NET", None)) is not None
            or _ci_get(params, _channel_key("OUT_P_PINS", None)) is not None
        )
        has_out_n = (
            _ci_get(params, _channel_key("OUT_N_NET", None)) is not None
            or _ci_get(params, _channel_key("OUT_N_PINS", None)) is not None
        )
        return has_out_p and has_out_n
    return False


def _active_roles_for_discovery(
    params: dict[str, str],
    part_role: str,
) -> set[str]:
    """Roles whose value/terminal suffixes may mark a channel present.

    Uses the part-wide default plus every valid ``PDNn_ROLE`` override so
    mixed-role parts still discover SOURCE and SINK channels, while a
    leftover ``PDN1_R`` on a SINK-only part does not invent a phantom channel.
    """
    roles: set[str] = set()
    if part_role in VALID_ROLES:
        roles.add(part_role)
    for idx in _discover_channel_indices(params, "ROLE"):
        if idx is None:
            continue
        raw = _ci_get(params, _channel_key("ROLE", idx))
        if raw is None:
            continue
        role = raw.strip().upper()
        if role in VALID_ROLES:
            roles.add(role)
    return roles


def _discover_channel_indices(params: dict[str, str],
                              value_suffix: str) -> list[int | None]:
    """Return channel indices for which a value parameter is present.

    A channel is "present" iff its value param (``PDN_<value_suffix>`` for
    the unindexed channel, ``PDN<n>_<value_suffix>`` for indexed channels)
    has a non-empty value. The unindexed channel (``None``) is listed first;
    integer indices follow in ascending order. Gaps in the integer indices
    are allowed.
    """
    indices: set[int | None] = set()
    suffix_l = value_suffix.lower()
    for k, v in params.items():
        m = _INDEXED_KEY_RE.match(k.strip())
        if m is None:
            continue
        if m.group(2).lower() != suffix_l:
            continue
        if v is None or not str(v).strip():
            continue
        idx_str = m.group(1)
        indices.add(int(idx_str) if idx_str else None)
    return sorted(indices, key=lambda x: (x is not None, x or 0))


def _channel_label(designator: str, index: int | None) -> str:
    """Display label for a directive - ``"U5"`` for the unindexed channel,
    ``"U5#1"`` / ``"U5#2"`` / … for indexed channels."""
    return designator if index is None else f"{designator}#{index}"


# Value parameter suffix for each role. A channel needs this value (on the
# channel itself or inherited from the unindexed template) to be present.
_VALUE_SUFFIX_BY_ROLE: dict[str, str] = {
    "SOURCE": "V", "SINK": "I", "SERIES": "R", "REGULATOR": "V",
    "DRIVER": "I", "PATH": "R", "FREEWHEEL": "DUTY",
}


def _effective_role(params: dict[str, str], index: int | None,
                    part_role: str) -> str:
    """Effective role of one channel.

    A channel carries the part-wide ``PDN_ROLE`` (``part_role``) unless it
    sets its own ``PDN<n>_ROLE`` override - which is what lets a single part
    mix roles (e.g. a DAC that SINKs on its supply rail and SOURCEs on its
    outputs). Returns the upper-cased role; an unknown override string is
    returned as-is (callers validate against :data:`VALID_ROLES`)."""
    override = _ci_get(params, _channel_key("ROLE", index))
    if override is not None:
        return override.strip().upper()
    return part_role


def _has_indexed_role_params(params: dict[str, str]) -> bool:
    """True when at least one non-empty ``PDN<n>_ROLE`` parameter exists (n ≥ 1)."""
    for k, v in params.items():
        m = _INDEXED_KEY_RE.match(k.strip())
        if m is None or not m.group(1):
            continue
        if m.group(2).upper() != "ROLE":
            continue
        if v is not None and str(v).strip():
            return True
    return False


def _has_instance_role_params(params: dict[str, str]) -> bool:
    """True when a non-empty per-instance ``PDN[<sheet>]_ROLE`` (or
    ``PDN<n>[<sheet>]_ROLE``) parameter exists."""
    for k, v in params.items():
        parsed = _parse_instance_key(k)
        if parsed is None or parsed[2] != "ROLE":
            continue
        if v is not None and str(v).strip():
            return True
    return False


def _is_pdn_annotated(params: dict[str, str]) -> bool:
    """True when the part carries ``PDN_ROLE`` or explicit ``PDN<n>_ROLE`` keys,
    or a role for some placements only (``PDN[<sheet>]_ROLE``)."""
    if _ci_get(params, ROLE_KEY) is not None:
        return True
    return (_has_indexed_role_params(params)
            or _has_instance_role_params(params))


def _has_any_pdn_params(params: dict[str, str]) -> bool:
    """True when any ``PDN_*`` / ``PDN<n>_*`` / ``PDN[<sheet>]_*`` parameter
    key is present."""
    return any(
        _INDEXED_KEY_RE.match(k.strip()) or _INSTANCE_KEY_RE.match(k.strip())
        for k in params
    )


def _stray_pdn_suffixes(params: dict[str, str]) -> list[tuple[str, str]]:
    """Return ``(key, uppercased_suffix)`` for every unindexed ``PDN_*`` key.

    Only the ``PDN_`` prefix is scanned, so indexed ``PDN<n>_*`` keys are not
    reported here - those are checked against their channel's role by
    :func:`_warn_unknown_pdn_params`, which runs on parts that *do* carry a
    role. Keys that do not match :data:`_INDEXED_KEY_RE` (malformed ``PDN_*``
    names) keep the upper-cased key as the ``suffix`` so they still count as
    non-modifier strays.
    """
    out: list[tuple[str, str]] = []
    for k in params:
        if not k.upper().startswith(PARAM_PREFIX):
            continue
        m = _INDEXED_KEY_RE.match(k.strip())
        if m is None:
            out.append((k, k.upper()))
        else:
            out.append((k, m.group(2).upper()))
    return out


def _record_unannotated_pdn_params(
    result: AnnotationResult,
    *,
    where: str,
    params: dict[str, str],
    suppress_info: bool = False,
    info_dedupe_key: tuple[str, str] | None = None,
    seen_info_keys: set[tuple[str, str]] | None = None,
) -> None:
    """Classify PDN_* params without a role as INFO or WARNING.

    Pin-filter modifiers alone (``PINS_ONLY`` / ``EXTRA_PINS`` /
    ``IGNORE_PINS``) are informational when no role exists anywhere -
    they often live on a SchLib symbol while ``PDN_ROLE`` and values sit
    on the PCB after Blanket/ECO sync. Pass ``suppress_info=True`` when
    that PCB (or another) source already carries a role for the same
    designator so the expected workflow stays quiet. Multipart symbols
    share one INFO via ``info_dedupe_key`` / ``seen_info_keys``.

    Any other ``PDN_*`` key without a role is treated as a forgotten
    directive (WARNING).
    """
    strays = _stray_pdn_suffixes(params)
    if not strays or _is_pdn_annotated(params):
        return
    names = ", ".join(k for k, _ in strays)
    modifiers_only = all(
        sfx in _PIN_FILTER_MODIFIER_SUFFIXES for _, sfx in strays
    )
    if modifiers_only:
        if suppress_info:
            return
        if info_dedupe_key is not None and seen_info_keys is not None:
            if info_dedupe_key in seen_info_keys:
                return
            seen_info_keys.add(info_dedupe_key)
        result.infos.append(
            f"{where}: carries only PDN_* pin-filter parameter(s) ({names}) "
            f"and no PDN_ROLE or PDN<n>_ROLE - no directive from this source "
            f"(role/values expected elsewhere, e.g. the PCB instance)"
        )
    else:
        result.warnings.append(
            f"{where}: has {len(strays)} PDN_* parameter(s) but no "
            f"PDN_ROLE or PDN<n>_ROLE - directive ignored (add PDN_ROLE)"
        )


def _part_role_default(params: dict[str, str]) -> str:
    """Upper-cased part-wide ``PDN_ROLE``, or ``""`` when only indexed roles are set."""
    raw = _ci_get(params, ROLE_KEY)
    if raw is None:
        return ""
    return raw.strip().upper()


# --- terminal / pin resolution ------------------------------------------------

@dataclass(frozen=True)
class TerminalPin:
    """One physical pad participating in a lumped-element terminal."""
    pad_designator: str
    layer_id: int
    net_index: int          # pad's net (used by loader to pick the right (layer, net) padne Layer)
    point: Pt2D
    # Outer copper outline of the pad, in PCB mm coords - same basis as
    # ``point``. The loader passes this to padne as the Connection's
    # equipotential ``region`` so the terminal couples over the whole pad
    # footprint instead of a single point. ``None`` for degenerate pads.
    pad_polygon: shapely.geometry.Polygon | None = None
    # Owning PCB component when known. Used so P/N overlap arbitration does
    # not treat pad ``"1"`` on J2 and pad ``"1"`` on J3 as the same pin
    # (multi-connector / banana-jack sources via ``PDN_*_DES``).
    component_designator: str | None = None


@dataclass(frozen=True)
class TerminalSpec:
    """A lumped element's terminal - the set of pads electrically tied to it."""
    pins: tuple[TerminalPin, ...]
    # The net the directive named for this terminal (the PDN_*_NET value),
    # kept for display and metadata export. ``None`` when the terminal was
    # given by a *_PINS override.
    requested_net: str | None = None
    # True when ``requested_net`` is a local sheet label resolved via the
    # compiled schematic netlist rather than a direct PCB net-name match.
    resolved_via_local: bool = False

    @property
    def is_empty(self) -> bool:
        return not self.pins


@dataclass(frozen=True, slots=True)
class PdnParameterSource:
    """One component carrying PDN_* parameters - from schematic or PCB."""

    designator: str
    schdoc_name: str
    parameters: dict[str, str]
    # When set, the directive is bound to this single PCB placement (PCB
    # parameter source after Blanket/Parameter-Set ECO).
    pcb_index: int | None = None
    # Schematic designator used for local-net lookup (source_designator when
    # the directive is PCB-sourced).
    sch_lookup_designator: str = ""
    # Set when FYPA synthesised this source itself (a low-value resistor with
    # no PDN_* parameters): why it did, for diagnostics and the Bridges tab.
    auto_reason: str | None = None

    @property
    def lookup_designator(self) -> str:
        return self.sch_lookup_designator or self.designator


def _build_pads_by_component(
    proj: ExtractedProject,
) -> dict[int, dict[str, RawPad]]:
    """Routed pads grouped by ``component_index`` then upper-cased designator."""
    out: dict[int, dict[str, RawPad]] = {}
    for p in proj.pads:
        if p.net_index == NO_NET:
            continue
        out.setdefault(p.component_index, {})[p.designator.upper()] = p
    return out


def _build_netlist_designator_index(
    netlist,
) -> dict[str, list[tuple[str, tuple[str, ...], tuple[str, ...]]]]:
    """Compiled-netlist terminals keyed by component designator.

    Each entry is ``(pin_key, net_names_upper, source_sheets)``. Built once so
    callers avoid an O(nets x terminals) rescan per directive.
    """
    out: dict[str, list[tuple[str, tuple[str, ...], tuple[str, ...]]]] = {}
    if netlist is None:
        return out
    for net in netlist.nets:
        names = tuple(
            n.upper() for n in (net.name, *getattr(net, "aliases", ())) if n
        )
        sheets = tuple(s for s in (getattr(net, "source_sheets", ()) or ()) if s)
        for term in net.terminals:
            rows = out.setdefault(term.designator.upper(), [])
            pin = str(term.pin).upper()
            # A pin listing several pads ('7,8,9') gets a row per pad too, so
            # pad-keyed lookups find it.
            for key in dict.fromkeys((pin, *_pin_pad_keys(pin, None))):
                rows.append((key, names, sheets))
    return out


def _pin_pad_keys(pin: str, routed_pin_keys: set[str] | None) -> list[str]:
    """The pad designators a schematic pin stands for.

    Altium lets one symbol pin cover several footprint pads by listing them
    in its designator (``'7,8,9'``); the compiled netlist keeps that string,
    while the PCB has pads ``7``, ``8`` and ``9``. An exact routed pad wins;
    otherwise a comma list is split. With ``routed_pin_keys`` given, only
    pads in it are returned (upper-cased keys), else every listed pad.
    """
    pin = str(pin).strip()
    if routed_pin_keys is not None and pin.upper() in routed_pin_keys:
        return [pin]
    parts = [p.strip() for p in pin.split(",") if p.strip()] if "," in pin else [pin]
    if routed_pin_keys is None:
        return parts
    return [p for p in parts if p.upper() in routed_pin_keys]


def _schdoc_for_pcb_instance(
    proj: ExtractedProject,
    pcb_index: int,
    lookup_des: str,
    *,
    pads_by_component: dict[int, dict[str, RawPad]] | None = None,
    netlist_index: dict[str, list[tuple[str, tuple[str, ...], tuple[str, ...]]]]
    | None = None,
) -> str:
    """Infer the schematic sheet for one PCB placement.

    Uses compiled-netlist terminal ↔ pad connectivity so Blanket/ECO
    directives on a specific ``pcb_index`` stay scoped to that instance's
    sheet rather than the first ``sch_components`` row for ``lookup_des``.

    Pass ``pads_by_component`` / ``netlist_index`` (from
    :func:`_build_pads_by_component` / :func:`_build_netlist_designator_index`)
    to reuse the indexes across many directives; otherwise they are built
    on demand for this single call.
    """
    return _instance_resolver(proj).infer_schdoc(
        pcb_index,
        lookup_des,
        pads_by_component=pads_by_component,
        netlist_index=netlist_index,
    )


def _designator_candidates(
    sch_designator: str,
    pcb_designator: str | None = None,
) -> set[str]:
    candidates = {sch_designator.upper()}
    if pcb_designator:
        candidates.add(pcb_designator.upper())
    return candidates


# Local-net match quality (lower = better). Used to discard ambiguous
# alias-only hits when a stronger name-level or PCB-confirmed match exists
# (shared bare aliases across hierarchy levels are common in multi-channel
# netlists).
_LOCAL_NET_TIER_OVERRIDE = -2  # explicit PDN_*_PINS - the user named the pads
_LOCAL_NET_TIER_DIRECT = -1   # direct PCB net name match
_LOCAL_NET_TIER_PCB = 0       # netlist row lists the pad's PCB net name
_LOCAL_NET_TIER_NAME = 1      # match on compiled net.name (exact/channel)
_LOCAL_NET_TIER_ALIAS = 2     # match on a netlist alias only


def _channel_token_after_prefix(label: str, prefix: str) -> str | None:
    """If ``label`` is ``prefix`` + ``.``/``_`` + token, return the token."""
    if not label.startswith(prefix) or len(label) <= len(prefix):
        return None
    sep = label[len(prefix)]
    if sep not in "._":
        return None
    token = label[len(prefix) + 1:]
    return token or None


def _designator_has_channel_token(designator: str, token: str) -> bool:
    """True when ``designator`` ends with ``.token`` or ``_token``."""
    return designator.endswith(("." + token, "_" + token))


def _is_flattened_channel_token(des_candidates: set[str], token: str) -> bool:
    """True when ``token`` is the channel suffix Altium added when flattening.

    ``des_candidates`` holds the schematic designator and the placed one, so a
    genuine channel instance shows up as a PAIR - ``R1`` plus ``R1.1`` - where
    one is the other plus a separator and the token. Testing the suffix alone
    also accepts a part merely NAMED that way: ``FB_2`` is not channel 2 of
    ``FB``, but it ends in ``_2``, so an unrelated repeated sheet's ``VIN.2``
    would match it.
    """
    return any(
        other != d and d == other + sep + token
        for d in des_candidates
        for other in des_candidates
        for sep in "._"
    )


def _local_net_label_matches(
    label: str | None,
    local_net_name: str,
    des_candidates: set[str],
) -> bool:
    """True when ``label`` names the same local net class as ``local_net_name``.

    Channel-mangled aliases (``S00A_SL8M7``, ``S00A.4``, ``VIN_1``) are
    accepted when an instance designator in ``des_candidates`` carries the
    same channel *token*, regardless of whether the netlist used ``.`` or
    ``_`` as the separator (Altium's channel designator format and net
    annotation can disagree: designator ``R1.1`` vs net ``VIN_1``).

    Accepting either separator is deliberate, but it must not accept a part
    that merely happens to be named that way, so the token has to be the
    suffix that flattening actually added - see
    :func:`_is_flattened_channel_token`.
    """
    if not label:
        return False
    ln = local_net_name.upper()
    lu = label.upper()
    if lu == ln:
        return True
    channel = _channel_token_after_prefix(lu, ln)
    if (channel
            and any(_designator_has_channel_token(d, channel)
                    for d in des_candidates)
            and _is_flattened_channel_token(des_candidates, channel)):
        return True
    return False


def _channel_suffix_from_pcb_designator(pcb_designator: str) -> str | None:
    """Numeric channel tail from a flattened PCB designator (degraded mode only).

    Altium's ``$Component.$ChannelIndex`` room style yields ``R63.4`` → ``4``.
    Non-numeric tails (``J3_SL8M7``) are handled via netlist aliases, not here.
    """
    if "." not in pcb_designator:
        return None
    suffix = pcb_designator.rsplit(".", 1)[-1]
    return suffix if suffix.isdigit() else None


def _source_unique_id_segments(uid_path: str) -> list[str]:
    """Split PCB ``SOURCEUNIQUEID`` into UniqueID segments (upper-cased)."""
    if not uid_path:
        return []
    normalised = uid_path.replace("/", "\\")
    return [s.upper() for s in normalised.split("\\") if s.strip()]


def _parse_sheet_override_key(
    name: str,
) -> tuple[str, int | None, str, int | None] | None:
    """Parse ``PDN_<Des>[_n]_<Key>[.slot]`` → (des, channel, suffix, slot).

    Returns ``None`` for ordinary component keys (``PDN_I``, ``PDN1_I``,
    ``PDN_P_NET``, …).
    """
    m = _SHEET_OVERRIDE_KEY_RE.match(str(name).strip())
    if m is None:
        return None
    des = m.group(1).upper()
    ch_raw, suffix, slot_raw = m.group(2), m.group(3), m.group(4)
    channel = int(ch_raw) if ch_raw else None
    slot = int(slot_raw) if slot_raw else None
    return des, channel, suffix.upper(), slot


def _sheet_symbol_bind_key(sym: RawSchSheetSymbol) -> str:
    """Stable identity for a sheet symbol (UniqueID, else sheet_name)."""
    return (sym.unique_id or "").upper() or f"name:{(sym.sheet_name or '').upper()}"


def _schdoc_basename(name: str) -> str:
    """Case-folded filename of a schematic path (``Port.SchDoc``)."""
    return Path(name or "").name.lower()


def _hierpath_matchable_segments(
    path: str,
    symbols: tuple[RawSchSheetSymbol, ...] | list[RawSchSheetSymbol],
) -> list[str]:
    """``SOURCEHIERARCHICALPATH`` segments used for sheet-symbol name matching.

    Only segments that equal a sheet-symbol ``sheet_name`` are candidates.
    A leading candidate is kept when it is the only match, or when it can be
    the parent of a deeper matched symbol (``child_filename`` ↔ later
    ``parent_schdoc``). A leading name that is not such a parent is dropped
    so a root document segment that happens to equal a sheet-symbol name
    (e.g. ``main`` in ``main\\\\CON-A``) does not bind.
    """
    parts = [
        p.strip().upper()
        for p in path.replace("/", "\\").split("\\") if p.strip()
    ]
    if not parts:
        return []
    by_name: dict[str, list[RawSchSheetSymbol]] = {}
    for sym in symbols:
        name = (sym.sheet_name or "").strip().upper()
        if name:
            by_name.setdefault(name, []).append(sym)
    hits: list[tuple[int, str]] = [
        (i, part) for i, part in enumerate(parts) if part in by_name
    ]
    if not hits:
        return []
    kept: list[str] = []
    for j, (_idx, part) in enumerate(hits):
        if j == len(hits) - 1:
            kept.append(part)
            continue
        later_syms = [
            s for _i, later_name in hits[j + 1:] for s in by_name[later_name]
        ]
        if any(
            _schdoc_basename(later.parent_schdoc)
            == _schdoc_basename(cand.child_filename)
            for cand in by_name[part]
            for later in later_syms
        ):
            kept.append(part)
    out: list[str] = []
    seen: set[str] = set()
    for part in kept:
        if part in seen:
            continue
        seen.add(part)
        out.append(part)
    return out


def _hierpath_symbols_by_name(
    symbols: tuple[RawSchSheetSymbol, ...] | list[RawSchSheetSymbol],
    matchable: list[str],
) -> dict[str, list[RawSchSheetSymbol]]:
    """Group sheet symbols whose ``sheet_name`` appears in ``matchable``."""
    order = {part: i for i, part in enumerate(matchable)}
    by_name: dict[str, list[RawSchSheetSymbol]] = {}
    for sym in symbols:
        name = (sym.sheet_name or "").strip().upper()
        if not name or name not in order:
            continue
        by_name.setdefault(name, []).append(sym)
    return by_name


def _pick_hierpath_symbol(
    group: list[RawSchSheetSymbol],
) -> RawSchSheetSymbol:
    """Deterministic winner among same-named hierpath candidates."""
    return sorted(
        group,
        key=lambda s: (
            (s.unique_id or "").upper(),
            (s.parent_schdoc or "").upper(),
        ),
    )[0]


def _hierpath_ambiguous_loser_keys(proj: ExtractedProject) -> set[str]:
    """Bind keys of symbols discarded when several share a hierpath name."""
    symbols = getattr(proj, "sch_sheet_symbols", ()) or ()
    losers: set[str] = set()
    for pcb in proj.pcb_components:
        if _source_unique_id_segments(pcb.source_unique_id):
            continue
        path = pcb.source_hierarchical_path or ""
        matchable = _hierpath_matchable_segments(path, symbols)
        if not matchable:
            continue
        by_name = _hierpath_symbols_by_name(symbols, matchable)
        for group in by_name.values():
            if len(group) < 2:
                continue
            winner = _pick_hierpath_symbol(group)
            win_key = _sheet_symbol_bind_key(winner)
            for sym in group:
                key = _sheet_symbol_bind_key(sym)
                if key != win_key:
                    losers.add(key)
    return losers


def _sheet_symbols_for_pcb(
    proj: ExtractedProject, pcb_index: int,
) -> list[RawSchSheetSymbol]:
    """Sheet symbols bound to this PCB placement.

    Primary: UniqueID segments in ``SOURCEUNIQUEID`` (shallow→deep).
    Fallback when that path is empty: ``SOURCEHIERARCHICALPATH`` segments
    that match sheet-symbol names (see :func:`_hierpath_matchable_segments`).
    When several symbols share a matched name, only the first in a
    deterministic order (UniqueID, then parent sheet) is kept - see
    :func:`_warn_ambiguous_hierpath_sheet_symbols`.
    """
    pcb = proj.pcb_components[pcb_index]
    symbols = getattr(proj, "sch_sheet_symbols", ()) or ()
    segments = _source_unique_id_segments(pcb.source_unique_id)
    if segments:
        order = {seg: i for i, seg in enumerate(segments)}
        matched = [
            sym for sym in symbols
            if sym.unique_id and sym.unique_id.upper() in order
        ]
        matched.sort(key=lambda s: order[s.unique_id.upper()])
        return matched

    path = pcb.source_hierarchical_path or ""
    matchable = _hierpath_matchable_segments(path, symbols)
    if not matchable:
        return []
    order = {part: i for i, part in enumerate(matchable)}
    by_name = _hierpath_symbols_by_name(symbols, matchable)
    matched = []
    for name in sorted(by_name, key=lambda n: order[n]):
        matched.append(_pick_hierpath_symbol(by_name[name]))
    return matched


def _bound_sheet_symbols_for_designator(
    proj: ExtractedProject, logical_designator: str,
) -> list[RawSchSheetSymbol]:
    """Sheet symbols that bind to at least one PCB placement of ``designator``."""
    target = logical_designator.upper()
    seen: set[str] = set()
    out: list[RawSchSheetSymbol] = []
    for i, pcb in enumerate(proj.pcb_components):
        lookup = (pcb.source_designator or pcb.designator).upper()
        if lookup != target:
            continue
        for sym in _sheet_symbols_for_pcb(proj, i):
            key = _sheet_symbol_bind_key(sym)
            if key in seen:
                continue
            seen.add(key)
            out.append(sym)
    return out


def _overrides_from_sheet_symbols(
    proj: ExtractedProject,
    pcb_index: int,
    logical_designator: str,
    result: AnnotationResult | None = None,
) -> dict[str, str]:
    """Map normal ``PDN_*`` keys ← sheet-symbol overrides for one placement.

    Deeper sheet symbols in ``SOURCEUNIQUEID`` overwrite shallower ones for
    the same key. REPEAT-qualified keys (``.N``) apply only when the PCB
    designator's numeric channel suffix matches ``N``. When a slot-qualified
    key cannot be matched because the designator has no numeric suffix,
    a warning is recorded (once per key) if ``result`` is provided.
    """
    target = logical_designator.upper()
    pcb = proj.pcb_components[pcb_index]
    slot_str = _channel_suffix_from_pcb_designator(pcb.designator)
    slot = int(slot_str) if slot_str is not None else None
    out: dict[str, str] = {}
    for sym in _sheet_symbols_for_pcb(proj, pcb_index):
        for raw_key, raw_val in (sym.parameters or {}).items():
            parsed = _parse_sheet_override_key(raw_key)
            if parsed is None:
                continue
            des, channel, suffix, rep_slot = parsed
            if des != target:
                continue
            if rep_slot is not None:
                if slot is None:
                    if result is not None:
                        _append_warning_once(
                            result,
                            f"sheet symbol {sym.sheet_name!r} "
                            f"({sym.parent_schdoc}): {raw_key} ignored - "
                            f"PCB designator {pcb.designator!r} has no "
                            f"numeric channel suffix (expected e.g. "
                            f"{des}.{rep_slot})",
                        )
                    continue
                if rep_slot != slot:
                    continue
            out[_channel_key(suffix, channel)] = raw_val
    return out


def _parse_instance_key(
    name: str,
) -> tuple[int | None, tuple[str, ...], str] | None:
    """Parse ``PDN[<n>][<sheet path>]_<Key>`` → (channel, selector, suffix).

    The selector is upper-cased and split on ``/`` (or ``\\``); an empty
    tuple means the brackets held no usable path. Returns ``None`` for any
    other key.
    """
    m = _INSTANCE_KEY_RE.match(str(name).strip())
    if m is None:
        return None
    channel = int(m.group(1)) if m.group(1) else None
    segs = tuple(s.strip().upper() for s in re.split(r"[\\/]", m.group(2)))
    if any(not s for s in segs):
        segs = ()
    return channel, segs, m.group(3).strip().upper()


def _has_instance_keys(params: dict[str, str]) -> bool:
    return any(_INSTANCE_KEY_RE.match(str(k).strip()) for k in params)


def _pdn_param_values(params: dict[str, str]) -> dict[str, str]:
    """``PDN_*`` / ``PDN<n>_*`` / ``PDN[<sheet>]_*`` keys of ``params``,
    upper-cased and trimmed with trimmed values, for comparing two parts."""
    out: dict[str, str] = {}
    for k, v in params.items():
        name = str(k).strip()
        if _INDEXED_KEY_RE.match(name) or _INSTANCE_KEY_RE.match(name):
            out[name.upper()] = str(v).strip()
    return out


def _strip_instance_keys(params: dict[str, str]) -> dict[str, str]:
    return {
        k: v for k, v in params.items()
        if not _INSTANCE_KEY_RE.match(str(k).strip())
    }


def _ci_set(params: dict[str, str], key: str, value: str) -> None:
    """Set ``key``, replacing any spelling of it that differs only in case
    or surrounding spaces (``_ci_get`` returns the first match, so a stale
    ``pdn_v`` would otherwise shadow a new ``PDN_V``)."""
    key_l = key.strip().lower()
    for k in [k for k in params if k.strip().lower() == key_l]:
        del params[k]
    params[key] = value


def _project_document_stems(proj: ExtractedProject) -> set[str]:
    """Upper-cased SchDoc names (no extension) known to the project."""
    stems = {Path(k).stem.upper() for k in (proj.schdoc_paths or {})}
    stems |= {
        Path(c.schdoc_name).stem.upper()
        for c in proj.sch_components if c.schdoc_name
    }
    return stems


def _placement_sheet_path(
    proj: ExtractedProject, pcb_index: int,
) -> tuple[str, ...]:
    """Sheet-symbol designators from the top sheet down to one placement.

    Read from ``SOURCEHIERARCHICALPATH`` (``Main\\PWR\\1V0D`` → ``PWR``,
    ``1V0D``), which already names each REPEAT channel (``SL8M3``). Its
    first segment is the top-level document, not a sheet symbol, and is
    dropped when it names a project SchDoc. Without a path, the bound sheet
    symbols' names are used instead (a ``REPEAT(...)`` symbol names no
    single channel, so it is skipped).
    """
    pcb = proj.pcb_components[pcb_index]
    raw = (pcb.source_hierarchical_path or "").replace("/", "\\")
    segs = [s.strip().upper() for s in raw.split("\\") if s.strip()]
    if segs:
        if segs[0] in _project_document_stems(proj):
            segs = segs[1:]
        return tuple(segs)
    names: list[str] = []
    for sym in _sheet_symbols_for_pcb(proj, pcb_index):
        name = (sym.sheet_name or "").strip().upper()
        if name and not name.startswith("REPEAT("):
            names.append(name)
    return tuple(names)


def _selector_match_depth(
    selector: tuple[str, ...], path: tuple[str, ...],
) -> int | None:
    """Depth at which ``selector`` ends when it matches a contiguous run of
    ``path`` (deepest run wins), else ``None``."""
    n = len(selector)
    if n == 0:
        return None
    best = None
    for start in range(len(path) - n + 1):
        if path[start:start + n] == selector:
            best = start + n
    return best


def _instance_selector_overrides(
    params: dict[str, str],
    proj: ExtractedProject,
    pcb_index: int,
) -> dict[str, tuple[str, str]]:
    """``PDN[<sheet>]_*`` keys on a part that apply to one placement.

    A selector applies when its segments appear, in order and adjacent, in
    the placement's sheet path (:func:`_placement_sheet_path`): ``[1V0D]``
    matches ``PWR/1V0D``, ``[SL8_3/VDAC1B]`` matches only that VDAC inside
    module 3, and ``[VDAC1B]`` matches it in every module. When several
    selectors set the same key, the one with more segments wins, then the
    one ending deeper. Returns ``{PDN key: (source key, value)}``.
    """
    path = _placement_sheet_path(proj, pcb_index)
    if not path:
        return {}
    ranked: list[tuple[tuple[int, int, int], str, str, str]] = []
    for order, (raw_key, raw_val) in enumerate(params.items()):
        parsed = _parse_instance_key(raw_key)
        if parsed is None:
            continue
        channel, segs, suffix = parsed
        depth = _selector_match_depth(segs, path)
        if depth is None:
            continue
        ranked.append((
            (len(segs), depth, order),
            _channel_key(suffix, channel), raw_key, raw_val,
        ))
    ranked.sort(key=lambda t: t[0])
    out: dict[str, tuple[str, str]] = {}
    for _rank, key, raw_key, raw_val in ranked:
        out[key] = (raw_key, raw_val)
    return out


def _warn_unmatched_instance_selectors(
    proj: ExtractedProject,
    comp: PdnParameterSource,
    pcb_indices: list[int],
    result: AnnotationResult,
) -> None:
    """Flag ``PDN[<sheet>]_*`` keys that reach none of a part's placements -
    a mistyped or renamed sheet designator would otherwise be silently lost."""
    paths = [_placement_sheet_path(proj, i) for i in pcb_indices]
    diag = f"{comp.designator} ({comp.schdoc_name})"
    for raw_key in comp.parameters:
        parsed = _parse_instance_key(raw_key)
        if parsed is None:
            continue
        segs = parsed[1]
        if not segs:
            _append_warning_once(
                result,
                f"{diag}: {raw_key!r} has an empty sheet selector (ignored) "
                f"- write PDN[<sheet designator>]_<KEY>, e.g. PDN[1V0D]_V",
            )
            continue
        if any(_selector_match_depth(segs, p) is not None for p in paths):
            continue
        shown = ", ".join(sorted({"/".join(p) for p in paths if p}))
        _append_warning_once(
            result,
            f"{diag}: {raw_key!r} matches none of its {len(pcb_indices)} "
            f"placement(s) (ignored) - their sheet paths are: "
            f"{shown or 'none (the part is on the top sheet)'}",
        )


def _instance_pdn_params(
    comp: PdnParameterSource,
    proj: ExtractedProject,
    pcb_index: int,
    result: AnnotationResult | None = None,
) -> dict[str, str]:
    """A part's parameters as they apply to one placement.

    Applied in order, last wins: the part's own ``PDN_*`` keys, then its
    ``PDN[<sheet>]_*`` keys that select this placement (least specific
    first), then ``PDN_<Des>_*`` overrides on the sheet symbols above it.
    The bracketed keys are dropped from the result, so calling this again on
    its own output is a no-op apart from re-applying the sheet overrides.
    """
    merged = dict(comp.parameters)
    selected: dict[str, tuple[str, str]] = {}
    if _has_instance_keys(merged):
        selected = _instance_selector_overrides(merged, proj, pcb_index)
        merged = _strip_instance_keys(merged)
        for key, (_raw, val) in selected.items():
            _ci_set(merged, key, val)
    sheet: dict[str, str] = {}
    if getattr(proj, "sch_sheet_symbols", None):
        sheet = _overrides_from_sheet_symbols(
            proj, pcb_index, comp.lookup_designator, result=result,
        )
        for key, val in sheet.items():
            if result is not None and key in selected:
                raw_key, sel_val = selected[key]
                if str(sel_val).strip().lower() != str(val).strip().lower():
                    _append_warning_once(
                        result,
                        f"{proj.pcb_components[pcb_index].designator}: "
                        f"{key} is set both by {raw_key}={sel_val!r} on "
                        f"{comp.lookup_designator} and by a sheet-symbol "
                        f"override ({val!r}) - the sheet symbol wins",
                    )
            _ci_set(merged, key, val)
    overrides = {k: v for k, (_raw, v) in selected.items()}
    overrides.update(sheet)
    if overrides:
        _strip_stale_cross_role_values(merged, overrides)
    return merged


def _strip_stale_cross_role_values(
    params: dict[str, str],
    overrides: dict[str, str],
) -> None:
    """Drop params illegal for the new role when an override sets ``PDN[_n]_ROLE``.

    Clears other roles' value keys (e.g. leftover ``PDN_I`` after a switch to
    SOURCE) and REGULATOR-only terminals / options when leaving REGULATOR.
    SOURCE and REGULATOR both allow ``V``.
    """
    role_channels: set[int | None] = set()
    for key in overrides:
        m = _INDEXED_KEY_RE.match(str(key).strip())
        if m is None or m.group(2).upper() != "ROLE":
            continue
        role_channels.add(int(m.group(1)) if m.group(1) else None)
    if not role_channels:
        return
    part_role = _part_role_default(params)
    for idx in role_channels:
        eff = _effective_role(params, idx, part_role)
        if eff not in _KNOWN_SUFFIXES_BY_ROLE:
            continue
        allowed = _KNOWN_SUFFIXES_BY_ROLE[eff] | {"ROLE"}
        for key in list(params):
            m = _INDEXED_KEY_RE.match(str(key).strip())
            if m is None:
                continue
            key_idx = int(m.group(1)) if m.group(1) else None
            if key_idx != idx:
                continue
            if m.group(2).upper() not in allowed:
                params.pop(key, None)


def _discovery_pdn_params(
    comp: PdnParameterSource,
    proj: ExtractedProject,
) -> dict[str, str]:
    """Parameters used for role / channel discovery.

    Sheet-bound placements are expanded to per-PCB sources in
    :func:`_expand_sheet_bound_parameter_sources` with overrides already
    merged, so discovery must not union keys across sibling instances
    (that would invent indexed channels on placements that never set them).
    """
    _ = proj
    return dict(comp.parameters)


def _expand_sheet_bound_parameter_sources(
    proj: ExtractedProject,
    sources: list[PdnParameterSource],
    result: AnnotationResult,
) -> list[PdnParameterSource]:
    """Clone sheet-bound logical sources into one source per PCB placement.

    Each clone carries that placement's merged parameters (child + sheet
    overrides), including a possible per-instance ``PDN_ROLE``. Sources that
    already pin ``pcb_index`` (PCB-ECO / sheet-symbol-only) stay single-
    placement, but still receive sheet-symbol overrides so keys like
    ``PDN_U17_V`` fill ``PDN_V`` for channel discovery.

    Only the first schematic source per logical designator is expanded; later
    duplicates (same designator in another SchDoc) are skipped with the same
    warning as the non-sheet path, so expand cannot multiply directives.

    A part carrying component-side ``PDN[<sheet>]_*`` keys is expanded the
    same way even when no sheet symbol overrides it; each clone has the
    bracketed keys that select its own placement applied, and none left.
    """
    if (not getattr(proj, "sch_sheet_symbols", None)
            and not any(_has_instance_keys(c.parameters) for c in sources)):
        return sources
    out: list[PdnParameterSource] = []
    expanded_logical: set[str] = set()
    for comp in sources:
        if comp.pcb_index is not None:
            params = _instance_pdn_params(
                comp, proj, comp.pcb_index, result=result,
            )
            out.append(replace(comp, parameters=params))
            continue
        has_selectors = _has_instance_keys(comp.parameters)
        if not has_selectors and not _bound_sheet_symbols_for_designator(
                proj, comp.lookup_designator):
            out.append(comp)
            continue
        key = comp.lookup_designator.upper()
        if key in expanded_logical:
            _append_warning_once(
                result,
                f"{comp.designator}: appears in multiple schdocs with "
                f"PDN_ROLE - only the first occurrence is used",
            )
            continue
        indices = _find_pcb_instances(proj, comp.lookup_designator)
        if not indices:
            # The role parser reports the unplaced part; the bracketed keys
            # have no placement to select, so they must not reach it.
            out.append(replace(
                comp, parameters=_strip_instance_keys(comp.parameters),
            ) if has_selectors else comp)
            continue
        expanded_logical.add(key)
        if has_selectors:
            _warn_unmatched_instance_selectors(proj, comp, indices, result)
        for pcb_idx in indices:
            params = _instance_pdn_params(comp, proj, pcb_idx, result=result)
            out.append(replace(comp, parameters=params, pcb_index=pcb_idx))
    return out


def _sibling_pcb_count(proj: ExtractedProject, logical_designator: str) -> int:
    """How many PCB placements share this schematic designator."""
    return len(_find_pcb_instances(proj, logical_designator))


def _sch_component_for_designator(
    proj: ExtractedProject, designator: str, child_filename: str,
):
    """Best-effort schematic component row for ``designator`` on a child sheet."""
    des_u = designator.upper()
    child_base = Path(child_filename).name.lower() if child_filename else ""
    fallback = None
    for sc in proj.sch_components:
        if sc.designator.upper() != des_u:
            continue
        if child_base and Path(sc.schdoc_name).name.lower() == child_base:
            return sc
        if fallback is None:
            fallback = sc
    return fallback


def _append_error_once(result: AnnotationResult, msg: str) -> None:
    if msg not in result.errors:
        result.errors.append(msg)


def _append_warning_once(result: AnnotationResult, msg: str) -> None:
    if msg not in result.warnings:
        result.warnings.append(msg)


def _warn_orphan_sheet_overrides(
    proj: ExtractedProject, result: AnnotationResult,
) -> None:
    """Warn when sheet-symbol ``PDN_<Des>_*`` keys match no PCB placement.

    Binding is the same as parse time: UniqueID in ``SOURCEUNIQUEID``, or
    ``sheet_name`` in ``SOURCEHIERARCHICALPATH`` when the UniqueID path is empty.
    Symbols discarded only as same-name hierpath losers skip the *unbound*
    warning (covered by :func:`_warn_ambiguous_hierpath_sheet_symbols`) but
    still warn when their designator targets no PCB component.
    """
    bound_keys: set[str] = set()
    for i in range(len(proj.pcb_components)):
        for sym in _sheet_symbols_for_pcb(proj, i):
            bound_keys.add(_sheet_symbol_bind_key(sym))
    ambiguous_losers = _hierpath_ambiguous_loser_keys(proj)
    logical_on_pcb = {
        (pcb.source_designator or pcb.designator).upper()
        for pcb in proj.pcb_components
    }
    for sym in getattr(proj, "sch_sheet_symbols", ()) or ():
        bind_key = _sheet_symbol_bind_key(sym)
        is_ambig_loser = bind_key in ambiguous_losers
        missing_bind_keys: list[str] = []
        missing_des_keys: dict[str, list[str]] = {}
        for raw_key in (sym.parameters or ()):
            parsed = _parse_sheet_override_key(raw_key)
            if parsed is None:
                continue
            des, _ch, _suf, _slot = parsed
            if bind_key not in bound_keys:
                if is_ambig_loser:
                    # Unbound is explained by the ambiguous-name warning; still
                    # flag designators that match no PCB component.
                    if des not in logical_on_pcb:
                        missing_des_keys.setdefault(des, []).append(raw_key)
                else:
                    missing_bind_keys.append(raw_key)
                continue
            if des not in logical_on_pcb:
                missing_des_keys.setdefault(des, []).append(raw_key)
        if not missing_bind_keys and not missing_des_keys:
            continue
        label = (
            f"sheet symbol {sym.sheet_name!r} "
            f"({sym.parent_schdoc} → {sym.child_filename})"
        )
        if missing_bind_keys:
            keys = ", ".join(repr(k) for k in missing_bind_keys)
            uid = sym.unique_id or "(none)"
            result.warnings.append(
                f"{label}: {keys} - not bound to any PCB placement "
                f"(UniqueID {uid!r} not on SOURCEUNIQUEID, and sheet_name "
                f"not on an empty-UID SOURCEHIERARCHICALPATH)"
            )
        for des, keys_list in missing_des_keys.items():
            keys = ", ".join(repr(k) for k in keys_list)
            result.warnings.append(
                f"{label}: {keys} - no PCB component with "
                f"source designator {des!r}"
            )


def _warn_ambiguous_hierpath_sheet_symbols(
    proj: ExtractedProject, result: AnnotationResult,
) -> None:
    """Warn when hierpath fallback matches multiple symbols with the same name.

    Binding keeps only the first symbol per name (UniqueID, then parent sheet);
    others are ignored - prefer UniqueID paths or unique sheet names.
    """
    symbols = getattr(proj, "sch_sheet_symbols", ()) or ()
    if not symbols:
        return
    for pcb in proj.pcb_components:
        if _source_unique_id_segments(pcb.source_unique_id):
            continue
        matchable = _hierpath_matchable_segments(
            pcb.source_hierarchical_path or "", symbols,
        )
        if not matchable:
            continue
        by_name = _hierpath_symbols_by_name(symbols, matchable)
        for name, group in by_name.items():
            if len(group) < 2:
                continue
            winner = _pick_hierpath_symbol(group)
            chosen = winner.unique_id or winner.sheet_name
            ignored = ", ".join(
                repr(s.unique_id or s.sheet_name)
                for s in group if _sheet_symbol_bind_key(s)
                != _sheet_symbol_bind_key(winner)
            )
            _append_warning_once(
                result,
                f"PCB {pcb.designator!r}: SOURCEHIERARCHICALPATH matches "
                f"{len(group)} sheet symbols named {name!r} - using "
                f"{chosen!r}, ignoring {ignored}. Prefer SOURCEUNIQUEID "
                f"binding or unique sheet-symbol names.",
            )


def _degraded_pcb_net_candidates(
    local_net_name: str,
    pcb_designator: str,
) -> list[str]:
    """Last-resort suffixed PCB net guesses when the compiled netlist is
    unavailable.

    Only channel-suffix guesses are returned - the caller has already tried
    ``local_net_name`` as a direct PCB net name before falling back here.
    """
    if "." in local_net_name:
        return []
    suffix = _channel_suffix_from_pcb_designator(pcb_designator)
    if not suffix:
        return []
    return [f"{local_net_name}.{suffix}"]


@dataclass
class InstanceLocalNetResolver:
    """Pin-driven local-net resolution for one :class:`ExtractedProject`."""

    proj: ExtractedProject
    _expanded_cache: dict[str, tuple[str, ...]] = field(
        default_factory=dict, repr=False,
    )
    _pads_by_component: dict[int, dict[str, RawPad]] | None = field(
        default=None, repr=False,
    )
    _netlist_index: (
        dict[str, list[tuple[str, tuple[str, ...], tuple[str, ...]]]] | None
    ) = field(default=None, repr=False)
    _net_rows: dict[str, set[int]] | None = field(default=None, repr=False)
    _sheet_map: dict[str, str] | None = field(default=None, repr=False)

    def sheet_map(self) -> dict[str, str]:
        """Memoised physical-page-id → logical-sheet-name map.

        Consulted once per candidate net inside the netlist scans and again
        per placement in :meth:`infer_schdoc`, so building it per call is
        O(pages) work repeated thousands of times on a hierarchical board.
        """
        if self._sheet_map is None:
            self._sheet_map = _physical_sheet_file_map(self.proj)
        return self._sheet_map

    def pads_index(self) -> dict[int, dict[str, RawPad]]:
        """Memoized :func:`_build_pads_by_component` for this project."""
        if self._pads_by_component is None:
            self._pads_by_component = _build_pads_by_component(self.proj)
        return self._pads_by_component

    def designator_index(
        self,
    ) -> dict[str, list[tuple[str, tuple[str, ...], tuple[str, ...]]]]:
        """Memoized :func:`_build_netlist_designator_index` for this project."""
        if self._netlist_index is None:
            self._netlist_index = _build_netlist_designator_index(
                self.proj.compiled_netlist,
            )
        return self._netlist_index

    def nets_for_designators(self, candidates: set[str]) -> Iterator:
        """Only nets with a terminal on a matching component, in netlist order.

        A design may resolve hundreds of local labels. Checking aliases and
        sheet provenance on every net for every label wastes most of the time
        on rows that are later discarded by the terminal designator test.
        Keep the original rows so ranking and multi-pad pin order are intact.
        """
        nets = self.proj.compiled_netlist.nets
        if self._net_rows is None:
            index: dict[str, set[int]] = {}
            for i, net in enumerate(nets):
                for term in net.terminals:
                    index.setdefault(term.designator.upper(), set()).add(i)
            self._net_rows = index
        rows = set().union(*(self._net_rows.get(des, ()) for des in candidates))
        return (nets[i] for i in sorted(rows))

    def infer_schdoc(
        self,
        pcb_index: int,
        lookup_des: str,
        *,
        pads_by_component: dict[int, dict[str, RawPad]] | None = None,
        netlist_index: dict[str, list[tuple[str, tuple[str, ...], tuple[str, ...]]]]
        | None = None,
    ) -> str:
        if not lookup_des:
            return ""
        pcb_designator = self.proj.pcb_components[pcb_index].designator
        des_candidates = _designator_candidates(lookup_des, pcb_designator)
        if pads_by_component is None:
            pads_by_component = self.pads_index()
        routed_pads = pads_by_component.get(pcb_index, {})

        sheet_votes: dict[str, int] = {}
        sheet_paths: dict[str, str] = {}

        if routed_pads:
            if netlist_index is None:
                netlist_index = self.designator_index()
            for pin_key, pad in routed_pads.items():
                pcb_net_upper = self.proj.nets[pad.net_index].name.upper()
                for des_key in des_candidates:
                    for nl_pin, names, sheets in netlist_index.get(des_key, ()):
                        if nl_pin != pin_key:
                            continue
                        vote_weight = 1
                        if pcb_net_upper in names:
                            vote_weight = 2
                        for sheet in sheets:
                            key = sheet.replace("\\", "/").lower()
                            sheet_votes[key] = sheet_votes.get(key, 0) + vote_weight
                            sheet_paths.setdefault(key, sheet)

        if sheet_votes:
            best = max(sorted(sheet_votes), key=lambda k: sheet_votes[k])
            top = sheet_votes[best]
            if sum(1 for v in sheet_votes.values() if v == top) > 1:
                log.debug(
                    "Ambiguous sheet vote for %s (pcb_index=%d): %s; choosing %s",
                    lookup_des, pcb_index,
                    sorted(k for k, v in sheet_votes.items() if v == top),
                    sheet_paths[best],
                )
            return sheet_paths[best]

        # Count *distinct sheets*, not rows: a multi-part symbol contributes
        # one sch_components row per part, all on the same sheet, and that is
        # still an unambiguous answer.
        def _unique_sheet(designator: str) -> str:
            sheets = {
                c.schdoc_name for c in self.proj.sch_components
                if c.designator.upper() == designator.upper()
            }
            return next(iter(sheets)) if len(sheets) == 1 else ""

        sole = _unique_sheet(lookup_des)
        if sole:
            return sole
        # Channel-qualified PCB designators (``R1.3``) without SourceDesignator
        # still need the child sheet for local-net fallback; match the base
        # schematic designator on sch_components.
        base_des = _base_sch_designator(lookup_des)
        if base_des.upper() != lookup_des.upper():
            return _unique_sheet(base_des)
        return ""

    def expand_net_names(
        self,
        local_name: str,
        pcb_index: int,
    ) -> tuple[str, ...]:
        """All PCB / netlist labels equivalent to a local schematic net name,
        scoped to one PCB placement so channel slots of a repeated sheet
        (``VCC_EFUSE.1`` vs ``VCC_EFUSE.4``) never merge across instances.
        """
        cache_key = f"{local_name.upper()}\0{pcb_index}"
        cached = self._expanded_cache.get(cache_key)
        if cached is not None:
            return cached

        names = {local_name.upper()}

        # Not gated on ``compiled_netlist``: the child-sheet fallback below
        # compiles a single sheet on demand, so a project without a
        # project-wide netlist still resolves local labels.
        pads_by = self.pads_index()
        pcb = self.proj.pcb_components[pcb_index]
        lookup_des = pcb.source_designator or pcb.designator
        schdoc = self.infer_schdoc(
            pcb_index, lookup_des, pads_by_component=pads_by,
        )
        routed = pads_by.get(pcb_index, {})
        if routed:
            # _build_pads_by_component already drops NO_NET pads.
            pcb_net_by_pin = {
                pin_key: self.proj.nets[pad.net_index].name.upper()
                for pin_key, pad in routed.items()
            }
            local_pins: list[str] = []
            if self.proj.compiled_netlist is not None:
                local_pins, _tier = _resolve_local_net_pins(
                    self.proj.compiled_netlist,
                    lookup_des,
                    schdoc,
                    local_name,
                    routed_pin_keys=set(pcb_net_by_pin) or None,
                    pcb_designator=pcb.designator,
                    pcb_net_by_pin=pcb_net_by_pin or None,
                    sheet_map=self.sheet_map(),
                    resolver=self,
                    # Equivalence expansion, not terminal selection: this feeds
                    # the SERIES bridge union and the net-merge canonical, both
                    # of which need EVERY equivalent PCB net name. Keeping only
                    # the best tier silently shrinks the class and can make the
                    # analysis-group check reject a topology it accepted.
                    best_tier_only=False,
                )
            if not local_pins and schdoc:
                local_pins = _resolve_local_net_pins_child_sheet(
                    self.proj,
                    lookup_des,
                    schdoc,
                    local_name,
                    routed_pin_keys=set(routed),
                )
            wanted = {p.upper() for p in local_pins}
            for pin_key, pad in routed.items():
                if pin_key in wanted and pad.net_index != NO_NET:
                    names.add(self.proj.nets[pad.net_index].name.upper())

        result = tuple(sorted(names))
        self._expanded_cache[cache_key] = result
        return result


_resolver_cache: dict[int, tuple[ExtractedProject, InstanceLocalNetResolver]] = {}
_netlist_options_cache: dict[str, object] = {}
# {id(proj): (proj, {(sheet_path, error_text), ...})} - child-sheet compile
# failures already reported, so the same bad SchDoc is logged once per load
# rather than once per terminal that falls back to it.
_warned_sheet_compiles: dict[
    int, tuple[ExtractedProject | None, set[tuple[str, str]]]
] = {}


def clear_annotation_caches() -> None:
    """Drop every memoized per-project index. Call on project (re)load.

    ``_net_indices_cache`` / ``_pads_by_comp_cache`` are keyed by ``id(proj)``
    and hold a strong reference to the project itself, so they are only
    evicted lazily on the next mismatched lookup. Left here, the previous
    project's whole pad/net extract stays alive for the entire duration of the
    next project's extraction - a peak-RSS spike at the worst moment.
    """
    _resolver_cache.clear()
    _netlist_options_cache.clear()
    _net_indices_cache.clear()
    _pads_by_comp_cache.clear()
    _warned_sheet_compiles.clear()


register_project_load_hook(clear_annotation_caches)


def _instance_resolver(proj: ExtractedProject) -> InstanceLocalNetResolver:
    entry = _resolver_cache.get(id(proj))
    if entry is None or entry[0] is not proj:
        _resolver_cache.clear()
        resolver = InstanceLocalNetResolver(proj)
        _resolver_cache[id(proj)] = (proj, resolver)
        return resolver
    return entry[1]


def _iter_pdn_parameter_sources(
    proj: ExtractedProject,
    result: AnnotationResult | None = None,
) -> list[PdnParameterSource]:
    """Schematic PDN directives plus PCB-only directives (Blanket ECO path).

    Also synthesises per-placement sources when ``PDN_<Des>_*`` overrides on
    sheet symbols fully define a directive and the child component itself
    carries no ``PDN_ROLE``. When a PCB placement already has a PCB-ECO
    source, sheet-symbol-only synthesis skips that ``pcb_index`` (overrides
    are merged later in :func:`_expand_sheet_bound_parameter_sources`) so the
    same placement is not parsed twice. When at least one sheet-only source
    is synthesised and some sibling placement is still uncovered (PCB-ECO
    placements count as covered), a warning is recorded if ``result`` is
    provided.
    """
    sources: list[PdnParameterSource] = []
    sch_with_role: set[str] = set()
    occupied_pcb_indices: set[int] = set()
    # First annotated row per (designator, sheet): a multi-part symbol
    # contributes one row per part, all on the same sheet.
    first_part: dict[tuple[str, str], dict[str, str]] = {}

    for comp in proj.sch_components:
        if not _is_pdn_annotated(comp.parameters):
            continue
        part_key = (
            comp.designator.upper(), Path(comp.schdoc_name).name.lower(),
        )
        pdn = _pdn_param_values(comp.parameters)
        if part_key in first_part:
            # Another part of the same symbol. Altium keeps component
            # parameters on every part, so identical copies are expected and
            # dropped quietly; the duplicate-designator checks downstream are
            # for the same designator on different sheets.
            if result is not None and pdn != first_part[part_key]:
                first = first_part[part_key]
                keys = sorted(
                    k for k in set(first) | set(pdn)
                    if first.get(k) != pdn.get(k)
                )
                _append_warning_once(
                    result,
                    f"{comp.designator} ({comp.schdoc_name}): parts of this "
                    f"multi-part symbol carry different PDN_* parameters "
                    f"({', '.join(keys)}) - only the first part's are used",
                )
            continue
        first_part[part_key] = pdn
        sch_with_role.add(comp.designator.upper())
        sources.append(PdnParameterSource(
            designator=comp.designator,
            schdoc_name=comp.schdoc_name,
            parameters=comp.parameters,
            sch_lookup_designator=comp.designator,
        ))

    pads_by_component: dict[int, dict[str, RawPad]] | None = None
    netlist_index: (
        dict[str, list[tuple[str, tuple[str, ...], tuple[str, ...]]]] | None
    ) = None
    for idx, pcb in enumerate(proj.pcb_components):
        if not _is_pdn_annotated(pcb.parameters):
            continue
        lookup_des = pcb.source_designator or pcb.designator
        if lookup_des.upper() in sch_with_role:
            continue
        if pads_by_component is None:
            # Fetched once, only when a PCB-sourced directive actually exists.
            resolver = _instance_resolver(proj)
            pads_by_component = resolver.pads_index()
            netlist_index = resolver.designator_index()
        sheet = _schdoc_for_pcb_instance(
            proj, idx, lookup_des,
            pads_by_component=pads_by_component,
            netlist_index=netlist_index,
        )
        sources.append(PdnParameterSource(
            designator=pcb.designator,
            schdoc_name=sheet,
            # Pin filters usually stay on the symbol when the ECO pushes the
            # role/values to the PCB; adopt them or the allowlist is lost.
            parameters=_merge_sch_pin_filters(
                proj, lookup_des, sheet, pcb.parameters,
            ),
            pcb_index=idx,
            sch_lookup_designator=lookup_des,
        ))
        occupied_pcb_indices.add(idx)

    # Sheet-symbol-only directives (child has no PDN_ROLE).
    override_designators: set[str] = set()
    for sym in getattr(proj, "sch_sheet_symbols", ()) or ():
        for raw_key in (sym.parameters or ()):
            parsed = _parse_sheet_override_key(raw_key)
            if parsed is not None:
                override_designators.add(parsed[0])
    for des in sorted(override_designators):
        if des in sch_with_role:
            continue
        pcb_indices = _find_pcb_instances(proj, des)
        if not pcb_indices:
            continue
        sheet_only_covered: list[int] = []
        pcb_eco_for_des = occupied_pcb_indices & set(pcb_indices)
        for pcb_idx in pcb_indices:
            if pcb_idx in occupied_pcb_indices:
                # PCB-ECO already owns this placement; sheet overrides merge
                # in expand - do not synthesise a second source.
                continue
            overrides = _overrides_from_sheet_symbols(proj, pcb_idx, des)
            if not overrides:
                continue
            child_fn = ""
            for sym in reversed(_sheet_symbols_for_pcb(proj, pcb_idx)):
                for k in (sym.parameters or ()):
                    parsed = _parse_sheet_override_key(k)
                    if parsed is not None and parsed[0] == des:
                        child_fn = sym.child_filename
                        break
                if child_fn:
                    break
            sch = _sch_component_for_designator(proj, des, child_fn)
            base = dict(sch.parameters) if sch is not None else {}
            merged = {**base, **overrides}
            _strip_stale_cross_role_values(merged, overrides)
            if not _is_pdn_annotated(merged):
                continue
            sources.append(PdnParameterSource(
                designator=des,
                schdoc_name=(
                    sch.schdoc_name if sch is not None
                    else (Path(child_fn).name if child_fn else "")
                ),
                parameters=merged,
                pcb_index=pcb_idx,
                sch_lookup_designator=des,
            ))
            occupied_pcb_indices.add(pcb_idx)
            sheet_only_covered.append(pcb_idx)
        # Warn only when at least one sheet-only source was synthesised and
        # some sibling placement is still uncovered (PCB-ECO counts as
        # covered so mixed ECO + sheet-only does not false-alarm).
        if result is not None and sheet_only_covered:
            covered_set = set(sheet_only_covered) | pcb_eco_for_des
            if len(covered_set) < len(pcb_indices):
                def _names(indices: set[int] | list[int]) -> str:
                    return ", ".join(
                        proj.pcb_components[i].designator
                        for i in sorted(indices)
                    )

                covered_parts: list[str] = [
                    f"{_names(sheet_only_covered)} (sheet symbol)",
                ]
                if pcb_eco_for_des:
                    covered_parts.append(
                        f"{_names(pcb_eco_for_des)} (PCB-ECO)",
                    )
                missing_names = _names(
                    [i for i in pcb_indices if i not in covered_set],
                )
                _append_warning_once(
                    result,
                    f"{des}: PDN covers {' and '.join(covered_parts)} "
                    f"but not {missing_names} - add "
                    f"PDN_{des}_ROLE (and value/nets) on those sheet symbols "
                    f"or annotate the child component / PCB",
                )
    return sources


def _pcb_indices_for_source(comp: PdnParameterSource,
                            proj: ExtractedProject) -> list[int]:
    if comp.pcb_index is not None:
        return [comp.pcb_index]
    return _find_pcb_instances(proj, comp.designator)


def _physical_sheet_file_map(proj: ExtractedProject | None) -> dict[str, str]:
    """physical page id (lower) → logical ``*.SchDoc`` name.

    Prefer :meth:`InstanceLocalNetResolver.sheet_map`, which memoises this -
    it is consulted once per candidate net inside the netlist scans, so
    rebuilding it per call is O(pages) work repeated thousands of times a load.
    """
    if proj is None:
        return {}
    return {
        pid.replace("\\", "/").lower(): fn
        for pid, fn in proj.physical_sheet_names or ()
        if pid and fn
    }


def _logical_schdoc_name(name: str, sheet_map: dict[str, str]) -> str | None:
    """Map a physical page id to its logical ``*.SchDoc`` name.

    Returns ``None`` when ``name`` is a physical page id the compiled map does
    not cover - the caller must then treat that entry as *unknown provenance*
    rather than matching on it.

    There is no reliable way to recover the sheet from the id alone: a child
    page id embeds its PARENT's logical id, so scanning it for a ``*.SchDoc``
    token yields the root sheet, not the page's own. That both hides a genuine
    match (a local net on Power.SchDoc looks like it lives on the root) and
    invents false ones (a root-sheet net appears to live on every child page).
    Guessing is worse than admitting the id is unresolved.

    A plain sheet name passes through unchanged, with directories preserved so
    ``SubA/Power.SchDoc`` and ``SubB/Power.SchDoc`` stay distinct.
    """
    if not name:
        return ""
    key = name.replace("\\", "/").lower()
    if key in sheet_map:
        return sheet_map[key]
    if key.startswith("physical:"):
        return None
    return name.replace("\\", "/")


def _sheet_name_matches(
    schdoc_name: str,
    source_sheets: list[str],
    *,
    sheet_map: dict[str, str] | None = None,
) -> bool:
    # A net with no recorded sheet provenance (e.g. a global/power net) cannot
    # contradict the inferred instance sheet, so it is accepted. This is the
    # one remaining permissive path; cross-instance mis-binding is bounded by
    # the routed-pin scoping the caller applies (see _resolve_local_net_pins).
    if not source_sheets:
        return True
    if not schdoc_name:
        return False
    sheet_map = sheet_map or {}
    target = _logical_schdoc_name(schdoc_name, sheet_map)
    if target is None:
        return False
    target_full = target.replace("\\", "/").lower()
    target_base = Path(target).name.lower()
    has_dir = "/" in target_full
    resolved_any = False
    for sheet in source_sheets:
        resolved = _logical_schdoc_name(sheet, sheet_map)
        if resolved is None:
            continue          # unmapped page id - provenance unknown, not "no"
        resolved_any = True
        s = resolved.replace("\\", "/").lower()
        if s == target_full:
            return True
        sheet_base = Path(resolved).name.lower()
        if sheet_base != target_base:
            continue
        # Basename-only annotation: accept any path-qualified provenance.
        if not has_dir:
            return True
        # Path-qualified annotation + basename-only netlist sheet (common from
        # altium_monkey): same basename is enough; path-vs-path mismatches
        # already failed the equality check above.
        if "/" not in s:
            return True
    # Every entry was an unresolvable page id, so this net carries no usable
    # provenance. Fall through to the same permissive rule as a net with no
    # source_sheets at all rather than rejecting on a guess.
    return not resolved_any


def _base_sch_designator(designator: str) -> str:
    """Strip a numeric channel suffix (``R1.3`` → ``R1``) for child-sheet lookup.

    Child-sheet netlists use the schematic base designator. Non-numeric tails
    (``J3_SL8M7``) are left unchanged - those sheets key terminals flattened.
    """
    if "." not in designator:
        return designator
    base, suffix = designator.rsplit(".", 1)
    return base if suffix.isdigit() and base else designator


def _schdoc_path_key(proj: ExtractedProject, schdoc_name: str) -> str | None:
    """Resolve ``schdoc_name`` to a key in :attr:`ExtractedProject.schdoc_paths`.

    Returns ``None`` when the basename is ambiguous and ``schdoc_name`` carries
    no path hint - callers must not guess a sheet (wrong pin→net mapping).
    """
    paths = getattr(proj, "schdoc_paths", None) or {}
    if not paths:
        return None
    full = schdoc_name.replace("\\", "/").lower()
    base = Path(schdoc_name).name.lower()
    if full in paths:
        return full
    if base in paths:
        return base
    matches = sorted(k for k in paths if Path(k).name.lower() == base)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        # Basename-only names are never a path hint (``"child.schdoc" in
        # "mod_a/child.schdoc"`` would false-positive every match).
        if "/" in full:
            for k in matches:
                if k == full or k.endswith("/" + full) or full.endswith("/" + k):
                    return k
        log.warning(
            "Ambiguous SchDoc basename %r matches %s; refusing child-sheet "
            "fallback without a path hint",
            base, matches,
        )
        return None
    return None


def _basename_sheet_cache_ok(paths: dict[str, str], base: str) -> bool:
    """True when a basename-only ``sheet_netlists`` entry is unambiguous."""
    if not paths:
        return True  # tests / legacy extracts without schdoc_paths
    if base in paths:
        return True
    return sum(1 for k in paths if Path(k).name.lower() == base) <= 1


def _netlist_options_for_project(proj: ExtractedProject):
    """Project netlist options (same source as the full-project compile)."""
    from altium_monkey.altium_netlist_options import NetlistOptions

    prj = getattr(proj, "prjpcb_path", None)
    if prj is None:
        return NetlistOptions()
    cache_key = str(Path(prj).resolve())
    cached = _netlist_options_cache.get(cache_key)
    if cached is not None:
        return cached
    try:
        from altium_monkey.altium_prjpcb import AltiumPrjPcb

        opts = NetlistOptions.from_prjpcb(AltiumPrjPcb(prj))
    except Exception as exc:
        log.debug(
            "Could not load NetlistOptions from %s (%s); using defaults",
            prj, exc,
        )
        # Do not cache failures - a transient PrjPcb read must be retryable.
        return NetlistOptions()
    _netlist_options_cache[cache_key] = opts
    return opts


# --- Single-sheet netlists kept between loads -------------------------------
# A child sheet's isolated netlist depends only on the sheet file's bytes,
# the project's netlist options and the reader. ExtractedProject drops these
# netlists from every pickle (see its __getstate__), so without this each
# load, even one whose extract caches hit, read and compiled the sheet
# again: 1.2 s on a large design. Keep recent ones in this process, and in
# the cache folder of the load that compiled them.
SHEET_NETLIST_CACHE_NAME = "sheet-netlists.pkl"
# Bump when the compile below or the netlist objects change.
_SHEET_NETLIST_SCHEMA = 1
_SHEET_NETLIST_MEMORY = 16
_sheet_memory: OrderedDict[tuple, object] = OrderedDict()
_sheet_memory_lock = threading.Lock()


class _SheetNetlistStore:
    """The on-disk single-sheet netlists of one load's cache folder.

    Read lazily on the first lookup. :meth:`save` rewrites the file with the
    entries this load used, so entries for sheets since edited or removed
    are dropped. A file from other code, or one that cannot be read, is
    treated as empty."""

    def __init__(self, path: Path | None):
        self.path = path
        self._stored: dict | None = None
        self.used: dict[tuple, object] = {}
        self.added = False

    def _entries(self) -> dict:
        if self._stored is None:
            self._stored = {}
            if self.path is not None and self.path.exists():
                from fypa import safe_pickle
                from fypa.altium.extract import _code_identity
                try:
                    with open(self.path, "rb") as f:
                        header = safe_pickle.load(f)
                        if header == (_SHEET_NETLIST_SCHEMA, _code_identity()):
                            stored = safe_pickle.load(f)
                            if isinstance(stored, dict):
                                self._stored = stored
                except Exception as exc:  # noqa: BLE001 - a cache only
                    log.debug("Sheet netlist cache %s unreadable (%s)", self.path, exc)
        return self._stored

    def get(self, key: tuple):
        netlist = self._entries().get(key)
        if netlist is not None:
            self.used[key] = netlist
        return netlist

    def put(self, key: tuple, netlist) -> None:
        self.used[key] = netlist
        self.added = True

    def save(self) -> None:
        if self.path is None or self._stored is None:
            return  # Nothing was looked up.
        if not self.added and set(self.used) == set(self._stored):
            return
        import os
        import pickle

        from fypa.altium.extract import _code_identity
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(tmp, "wb") as f:
                pickle.dump((_SHEET_NETLIST_SCHEMA, _code_identity()), f,
                            protocol=pickle.HIGHEST_PROTOCOL)
                pickle.dump(self.used, f, protocol=pickle.HIGHEST_PROTOCOL)
            os.replace(tmp, self.path)
        except Exception as exc:  # noqa: BLE001 - a cache only
            log.warning("Couldn't write the sheet netlist cache %s (%s); ignoring.",
                        self.path, exc)
            with contextlib.suppress(OSError):
                tmp.unlink()


_sheet_store: ContextVar[_SheetNetlistStore | None] = ContextVar(
    "sheet_netlist_store", default=None)


@contextlib.contextmanager
def sheet_netlist_cache(cache_dir: str | Path | None):
    """Keep single-sheet netlists compiled in this block in ``cache_dir``
    (if given) for later loads, and use the ones kept there."""
    store = _SheetNetlistStore(
        Path(cache_dir) / SHEET_NETLIST_CACHE_NAME if cache_dir is not None else None)
    token = _sheet_store.set(store)
    try:
        yield store
    finally:
        _sheet_store.reset(token)
        store.save()


def _sheet_netlist_key(path: str, options) -> tuple | None:
    """The sheet's exact bytes and the compile's other inputs, or None."""
    import hashlib
    import pickle

    try:
        digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        settings = hashlib.sha256(
            pickle.dumps(options, protocol=pickle.HIGHEST_PROTOCOL)).hexdigest()
    except Exception:  # noqa: BLE001 - compile without the cache
        return None
    return digest, settings


def _compile_sheet_netlist_at_path(path: str, proj: ExtractedProject | None = None):
    """Compile an isolated netlist for one SchDoc file. Returns None on failure.

    Reuses a netlist compiled earlier from identical sheet bytes and netlist
    options, in this process or in the active :func:`sheet_netlist_cache`."""
    try:
        from altium_monkey.altium_netlist_compilation import compile_netlist
        from altium_monkey.altium_netlist_options import NetlistOptions
        from altium_monkey.altium_schdoc import AltiumSchDoc

        options = (
            _netlist_options_for_project(proj)
            if proj is not None
            else NetlistOptions()
        )
        key = _sheet_netlist_key(path, options)
        store = _sheet_store.get()
        if key is not None:
            with _sheet_memory_lock:
                netlist = _sheet_memory.get(key)
                if netlist is not None:
                    _sheet_memory.move_to_end(key)
            if netlist is None and store is not None:
                netlist = store.get(key)
            if netlist is not None:
                if store is not None:
                    store.used[key] = netlist
                log.debug("Reusing the single-sheet netlist of %s", path)
                return netlist
        sch = AltiumSchDoc(path)
        netlist = compile_netlist([sch], None, options)
        if key is not None:
            with _sheet_memory_lock:
                _sheet_memory[key] = netlist
                while len(_sheet_memory) > _SHEET_NETLIST_MEMORY:
                    _sheet_memory.popitem(last=False)
            if store is not None:
                store.put(key, netlist)
        return netlist
    except Exception as exc:
        # One line per (sheet, error). Failures are intentionally not memoized
        # so a transient I/O error stays retryable, which means this runs once
        # per terminal that falls back to the sheet - without this the log
        # fills with dozens of identical warnings for a single bad SchDoc.
        seen = _warned_sheet_compiles.setdefault(id(proj), (proj, set()))
        if seen[0] is not proj:
            _warned_sheet_compiles[id(proj)] = seen = (proj, set())
        signature = (path, str(exc))
        if signature not in seen[1]:
            seen[1].add(signature)
            log.warning(
                "Could not compile child-sheet netlist for %s: %s", path, exc,
            )
        return None


def _get_child_sheet_netlist(proj: ExtractedProject, schdoc_name: str):
    """Return (and lazily compile) an isolated netlist for one child sheet.

    Deeply nested REPEAT hierarchies sometimes omit flattened channel instances
    from the project-wide netlist (e.g. ``R1.3`` missing while ``R1.1`` is
    present). Pin→local-net wiring on the child sheet is identical for every
    channel instance, so a single-sheet compile is sufficient.
    """
    if not schdoc_name:
        return None
    key = _schdoc_path_key(proj, schdoc_name)
    sheets = getattr(proj, "sheet_netlists", None)
    if sheets is None:
        return None
    if key is not None and key in sheets:
        return sheets[key]

    paths = getattr(proj, "schdoc_paths", None) or {}
    base = Path(schdoc_name).name.lower()
    # Tests / legacy: pre-populated basename entries, only if unambiguous.
    if base in sheets and _basename_sheet_cache_ok(paths, base):
        return sheets[base]

    path = paths.get(key) if key else None
    if not path:
        return None
    nl = _compile_sheet_netlist_at_path(path, proj)
    if nl is None:
        # Do not memoize failures - a transient I/O error must be retryable.
        # The retry cost is bounded by deduping the warning (see
        # _compile_sheet_netlist_at_path), so a sheet referenced by 30
        # terminals no longer writes 30 identical lines into the log.
        return None
    sheets[key] = nl
    if base in paths and paths[base] == path:
        sheets[base] = nl
    return nl


def _resolve_local_net_pins_child_sheet(
    proj: ExtractedProject,
    sch_designator: str,
    schdoc_name: str,
    local_net_name: str,
    *,
    routed_pin_keys: set[str] | None = None,
) -> list[str]:
    """Resolve pins via a child-sheet-only netlist (base schematic designator)."""
    netlist = _get_child_sheet_netlist(proj, schdoc_name)
    if netlist is None:
        return []
    # Child-sheet terminals use the base schematic designator (``R1``), not
    # the flattened PCB form (``R1.3``).
    base_des = _base_sch_designator(sch_designator).upper()
    des_candidates = {base_des}
    pins: list[str] = []
    seen: set[str] = set()
    for net in netlist.nets:
        names = [net.name, *getattr(net, "aliases", ())]
        if not any(
            _local_net_label_matches(n, local_net_name, des_candidates)
            for n in names
        ):
            continue
        for term in net.terminals:
            if term.designator.upper() != base_des:
                continue
            for pin in _pin_pad_keys(str(term.pin), routed_pin_keys):
                key = pin.upper()
                if key not in seen:
                    seen.add(key)
                    pins.append(pin)
    return pins


def _resolve_local_net_pins(
    netlist,
    sch_designator: str,
    schdoc_name: str,
    local_net_name: str,
    *,
    routed_pin_keys: set[str] | None = None,
    pcb_designator: str | None = None,
    pcb_net_by_pin: dict[str, str] | None = None,
    sheet_map: dict[str, str] | None = None,
    best_tier_only: bool = True,
    resolver: InstanceLocalNetResolver | None = None,
) -> tuple[list[str], int]:
    """Return ``(pin designators, match_tier)`` for a local sheet net name.

    ``pcb_designator`` is the placed instance's (possibly channel-flattened)
    designator, e.g. ``J3_SL8M3``. In a repeated ("multi-channel") sheet the
    compiled netlist keys both terminals and mangled net-label aliases by that
    flattened form, whereas ``sch_designator`` is the base schematic designator
    (``J3``); terminal and alias matching accept either.

    When several netlist nets share a bare local alias, only the strongest
    match tier is kept:

    * :data:`_LOCAL_NET_TIER_PCB` - the pad's PCB net name itself is a
      channel form of the local label (``VIN_1`` for local ``VIN``);
    * :data:`_LOCAL_NET_TIER_NAME` - ``net.name`` matches the local label
      (exact or channel-token);
    * :data:`_LOCAL_NET_TIER_ALIAS` - only an alias matched.

    ``pcb_net_by_pin`` maps upper-cased pin designators to upper-cased PCB
    net names for the PCB-confirmed tier.
    """
    if netlist is None:
        return [], _LOCAL_NET_TIER_ALIAS
    des_candidates = _designator_candidates(sch_designator, pcb_designator)

    # (tier, pin, unscoped) candidates; lower tier wins.
    scored: list[tuple[int, str, bool]] = []
    unscoped_used = False
    nets = (resolver.nets_for_designators(des_candidates)
            if resolver is not None else netlist.nets)
    for net in nets:
        aliases = list(getattr(net, "aliases", ()) or ())
        name_match = _local_net_label_matches(
            net.name, local_net_name, des_candidates,
        )
        alias_match = any(
            _local_net_label_matches(a, local_net_name, des_candidates)
            for a in aliases
        )
        if not name_match and not alias_match:
            continue
        net_sheets: list[str] = list(getattr(net, "source_sheets", ()) or ())
        if not _sheet_name_matches(schdoc_name, net_sheets,
                                   sheet_map=sheet_map):
            continue
        base_tier = (
            _LOCAL_NET_TIER_NAME if name_match else _LOCAL_NET_TIER_ALIAS
        )
        for term in net.terminals:
            if term.designator.upper() not in des_candidates:
                continue
            # A pin listing several pads ('7,8,9') used to fail the routed
            # check as one string, so its net never scored and a same-named
            # alias elsewhere (another sheet's VOUT on +12V) won instead.
            for pin in _pin_pad_keys(str(term.pin), routed_pin_keys):
                key = pin.upper()
                tier = base_tier
                if pcb_net_by_pin is not None:
                    pcb_n = pcb_net_by_pin.get(key)
                    # PCB-confirmed only when the physical net name itself is
                    # a channel form of the requested local label (VIN_1 /
                    # VIN.1 for local VIN). Being listed on the row is not
                    # enough - every terminal's primary name is on its own
                    # row, so that would promote alias-only hits to the top
                    # tier and erase ranking.
                    if pcb_n and _local_net_label_matches(
                        pcb_n, local_net_name, des_candidates,
                    ):
                        tier = _LOCAL_NET_TIER_PCB
                scored.append(
                    (tier, pin, bool(schdoc_name and not net_sheets)),
                )
    if not scored:
        return [], _LOCAL_NET_TIER_ALIAS
    best = min(t for t, _, _ in scored)
    pins: list[str] = []
    seen: set[str] = set()
    for tier, pin, unscoped in scored:
        if best_tier_only and tier != best:
            continue
        key = pin.upper()
        if key not in seen:
            seen.add(key)
            pins.append(pin)
            unscoped_used = unscoped_used or unscoped
    # Reported only for nets that actually contributed a RETURNED pin.
    # Flagging every scored candidate fired this for rows the tier ranking
    # discarded - a false trail when debugging a mis-mapped instance.
    if unscoped_used:
        log.debug(
            "Local net %r on %s resolved via net(s) lacking sheet provenance; "
            "match scoped by routed pins only.",
            local_net_name, sch_designator,
        )
    return pins, best


def _terminal_layer_for_pad(pad: RawPad, enabled_layers: list[int]) -> int:
    """For SMT pads → their layer; for through-hole pads → topmost enabled copper layer.

    The geometry module places through-hole copper on every layer and the via barrel
    couples them, so attaching the lumped element to the top layer is sufficient.
    """
    if pad.is_through_hole or pad.layer_id == MULTI_LAYER_PAD_LAYER_ID:
        return enabled_layers[0]
    return pad.layer_id


def _resolve_alias_fallback_pads(
    proj: ExtractedProject,
    component_pads: list[RawPad],
    net_name: str,
    sch_lookup_designator: str,
    schdoc_name: str,
    pcb_designator: str,
) -> list[RawPad]:
    """Match pads via compiled-netlist aliases when pin-local resolution failed.

    Only accepts a pad when its pin appears on a netlist row for the schematic
    designator, the row's label class matches ``net_name``, the pad's PCB net is
    listed on that row, and the row's sheet matches ``schdoc_name``. The broad
    ``family`` match (all pads on any equivalent label) is intentionally omitted
    to avoid cross-channel leaks when several channel nets share one local alias.
    """
    if proj.compiled_netlist is None:
        return []
    netlist_index = _instance_resolver(proj).designator_index()
    des_candidates = _designator_candidates(sch_lookup_designator, pcb_designator)
    sheet_map = _instance_resolver(proj).sheet_map()
    matched: list[RawPad] = []
    seen_pins: set[str] = set()
    for pad in component_pads:
        if pad.net_index == NO_NET:
            continue
        pin_key = pad.designator.upper()
        if pin_key in seen_pins:
            continue
        pcb_n = proj.nets[pad.net_index].name.upper()
        for des_key in des_candidates:
            for nl_pin, names, sheets in netlist_index.get(des_key, ()):
                if nl_pin != pin_key or pcb_n not in names:
                    continue
                if not any(
                    _local_net_label_matches(n, net_name, des_candidates)
                    for n in names
                ):
                    continue
                if not _sheet_name_matches(schdoc_name, list(sheets),
                                           sheet_map=sheet_map):
                    continue
                matched.append(pad)
                seen_pins.add(pin_key)
                break
            if pin_key in seen_pins:
                break
    return matched


def _resolve_terminal(
    proj: ExtractedProject,
    pcb_index: int,
    net_name: str | None,
    override_pins: list[str] | None,
    enabled_layers: list[int],
    role_diagnostic: str,
    warnings: list[str] | None = None,
    net_remap: dict[int, int] | None = None,
    sch_lookup_designator: str | None = None,
    schdoc_name: str | None = None,
    ignore_pins: frozenset[str] | None = None,
    allow_pins: frozenset[str] | None = None,
) -> tuple[TerminalSpec | None, list[str], int]:
    """Resolve a terminal to its participating pads.

    ``pcb_index`` indexes :attr:`ExtractedProject.pcb_components` - one
    specific placed component. Callers obtain it from
    :func:`_find_pcb_instances`, which is what tells the channels of a
    multi-channel part apart (their PCB designators may be identical).

    Collects every pad on that component whose PCB connectivity (or schematic
    local-net fallback) matches the named net directly. SERIES bridge
    equivalence classes are *not* consulted here - those belong to the
    solver's net graph, not terminal pin selection.

    When ``allow_pins`` is set and ``override_pins`` is not, only pads in that
    allowlist (``PDN_PINS_ONLY`` ∪ ``PDN_EXTRA_PINS``) are candidates for net
    matching. Explicit ``*_PINS`` overrides bypass the allowlist.

    ``ignore_pins`` (upper-cased designators) are removed after matching -
    including when an include override listed them - so enable / signal ties
    on the rail net do not join the lumped terminal.

    Returns ``(spec, errors, match_tier)``. If ``errors`` is non-empty,
    ``spec`` is ``None`` - EXCEPT on the partial pin-override path, where an
    unmatched entry in ``PDN_*_PINS`` records an error while the pads that did
    match still yield a spec. Callers that arbitrate between terminals must
    therefore check ``errors`` as well as ``spec``.
    ``match_tier`` is a :data:`_LOCAL_NET_TIER_*`
    constant used by :func:`_resolve_two_terminal` to arbitrate overlapping
    P/N pin sets.
    """
    errors: list[str] = []
    resolved_via_local = False
    match_tier = _LOCAL_NET_TIER_DIRECT
    designator = proj.pcb_components[pcb_index].designator
    component_pads = _pads_by_component_all(proj).get(pcb_index, [])
    if not component_pads:
        errors.append(
            f"{role_diagnostic}: component {designator!r} has no pads on the PCB"
        )
        return None, errors, match_tier

    if override_pins:
        # Outranks every inferred match. Both paths used to return DIRECT, so
        # a user told to "set PDN_P_PINS / PDN_N_PINS to disambiguate" got the
        # same equal-tier error back and had no way out of it.
        match_tier = _LOCAL_NET_TIER_OVERRIDE
        wanted = {pin.upper() for pin in override_pins}
        matched = [p for p in component_pads if p.designator.upper() in wanted]
        missing = wanted - {p.designator.upper() for p in matched}
        if missing:
            errors.append(
                f"{role_diagnostic}: pin overrides on {designator} not found: "
                f"{sorted(missing)}"
            )
        if not matched:
            return None, errors, match_tier
    else:
        # Missing net first: a part with both a bad allowlist and no PDN_*_NET
        # should hear about the net, which is the error that blocks everything
        # downstream and the one the user can act on.
        if not net_name:
            errors.append(
                f"{role_diagnostic}: neither a net nor pin overrides supplied"
            )
            return None, errors, match_tier
        pool = component_pads
        if allow_pins is not None:
            pool = [
                p for p in component_pads
                if p.designator.upper() in allow_pins
            ]
            missing_pcb = allow_pins - {
                p.designator.upper() for p in component_pads
            }
            # One warning per designator (not per P/N/IN/OUT terminal).
            if missing_pcb and warnings is not None:
                miss_msg = (
                    f"{designator}: PDN_PINS_ONLY / PDN_EXTRA_PINS "
                    f"name pin(s) not on the PCB: {sorted(missing_pcb)}"
                )
                if miss_msg not in warnings:
                    warnings.append(miss_msg)
            if not pool:
                # Designator-stable text so P/N/IN/OUT do not each append a
                # duplicate; ``errors`` is local to this call, so the real
                # dedupe is the caller's ``e not in result.errors`` filter.
                errors.append(
                    f"{designator}: no pads match "
                    f"PDN_PINS_ONLY / PDN_EXTRA_PINS"
                )
                return None, errors, match_tier
        net_indices = _net_indices_by_name(proj, net_name)
        matched: list[RawPad] = []
        wanted_nets: set[int] | None = None
        if net_indices:
            # Apply the loader's net-merge remap so user annotations naming
            # EITHER side of an absorbed SERIES bridge (e.g. both "0V" and
            # "Pgnd" when R2 merged them) resolve to the same canonical
            # net_index - which is what the primitives' net_index was rewritten
            # to in _apply_net_remap.
            if net_remap:
                net_indices = [net_remap.get(ix, ix) for ix in net_indices]
            # A multi-channel net name covers several distinct nets; this
            # component sits in exactly one channel, so matching its own pads
            # against the whole name-class still selects only its channel's net.
            wanted_nets = set(net_indices)
            matched = [p for p in pool if p.net_index in wanted_nets]

        if not matched and sch_lookup_designator:
            # Built from ``pool`` so an allowlist bounds the local-net
            # fallback too, not just the direct PCB-net match.
            pcb_net_by_pin = {
                p.designator.upper(): proj.nets[p.net_index].name.upper()
                for p in pool
                if p.net_index != NO_NET
            }
            routed_pin_keys = set(pcb_net_by_pin)
            local_resolver = _instance_resolver(proj)
            local_pins, local_tier = _resolve_local_net_pins(
                proj.compiled_netlist,
                sch_lookup_designator,
                schdoc_name or "",
                net_name,
                routed_pin_keys=routed_pin_keys or None,
                pcb_designator=designator,
                pcb_net_by_pin=pcb_net_by_pin or None,
                sheet_map=local_resolver.sheet_map(),
                resolver=local_resolver,
            )
            child_sheet_pins = False
            if not local_pins and schdoc_name:
                local_pins = _resolve_local_net_pins_child_sheet(
                    proj,
                    sch_lookup_designator,
                    schdoc_name,
                    net_name,
                    routed_pin_keys=routed_pin_keys or None,
                )
                child_sheet_pins = bool(local_pins)
            if local_pins:
                wanted_pins = {pin.upper() for pin in local_pins}
                matched = [
                    p for p in pool
                    if p.designator.upper() in wanted_pins
                    and p.net_index != NO_NET
                ]
                if matched:
                    resolved_via_local = True
                    match_tier = local_tier
                    if warnings is not None:
                        pcb_net_names = sorted({
                            proj.nets[p.net_index].name
                            for p in matched
                            if p.net_index != NO_NET
                        })
                        nets_text = ", ".join(pcb_net_names) if pcb_net_names else "?"
                        via = (
                            "child-sheet schematic pins"
                            if child_sheet_pins
                            else "schematic pins"
                        )
                        warnings.append(
                            f"{role_diagnostic}: resolved local net "
                            f"{net_name!r} via {via} "
                            f"{sorted(local_pins)} → PCB net(s) {nets_text}"
                        )

        if (
            not matched
            and sch_lookup_designator
            and proj.compiled_netlist is not None
        ):
            alias_matched = _resolve_alias_fallback_pads(
                proj,
                pool,
                net_name,
                sch_lookup_designator,
                schdoc_name or "",
                designator,
            )
            if alias_matched:
                matched = alias_matched
                # ALIAS, not PCB. "The pad's PCB net is listed on the row" is
                # the criterion _resolve_local_net_pins explicitly rejects for
                # the PCB tier: every terminal's primary name appears on its
                # own row, so promoting on it erases the ranking. Stamping
                # tier 0 here let an alias-only hit outrank a genuine net.name
                # match on the opposite terminal, and the arbitrator then
                # stripped the stronger side to empty and failed the solve.
                match_tier = _LOCAL_NET_TIER_ALIAS
                # NOT resolved_via_local: that flag is not a tier concept.
                # loader.build_solve_metadata exports it and rail_groups
                # branches on it to choose a rail's display name, so setting
                # it here silently renamed rails in the GUI for any board
                # whose SOURCE resolves by alias. The tier is carried by
                # match_tier, which is what the arbitration actually reads.
                if warnings is not None:
                    pcb_net_names = sorted({
                        proj.nets[p.net_index].name
                        for p in matched
                        if p.net_index != NO_NET
                    })
                    nets_text = ", ".join(pcb_net_names) if pcb_net_names else "?"
                    warnings.append(
                        f"{role_diagnostic}: resolved local net "
                        f"{net_name!r} via netlist alias on pin(s) "
                        f"{sorted(p.designator for p in matched)} "
                        f"→ PCB net(s) {nets_text}"
                    )

        if not matched and proj.compiled_netlist is None:
            for candidate in _degraded_pcb_net_candidates(net_name, designator):
                candidate_indices = _net_indices_by_name(proj, candidate)
                if not candidate_indices:
                    continue
                if net_remap:
                    candidate_indices = [
                        net_remap.get(ix, ix) for ix in candidate_indices
                    ]
                guessed_nets = set(candidate_indices)
                matched = [p for p in pool if p.net_index in guessed_nets]
                if matched:
                    # Only adopt the guess once it actually resolved, so a
                    # failed guess cannot leak into the diagnostics below and
                    # list pads from a net the user never named.
                    wanted_nets = guessed_nets
                    if warnings is not None:
                        warnings.append(
                            f"{role_diagnostic}: no compiled netlist - guessed "
                            f"PCB net {candidate!r} for {net_name!r} from the "
                            f"channel suffix of {designator!r}; verify this is "
                            f"the intended net"
                        )
                    break

        if not matched and not net_indices:
            # Common authoring slip is a near-miss spelling (e.g. "+3.3V" vs
            # "+3V3"). Suggest the closest extant net name(s) so the user
            # doesn't have to scan a long net list to find the right one.
            import difflib
            suggestions = difflib.get_close_matches(
                net_name, [n.name for n in proj.nets], n=3, cutoff=0.5,
            )
            hint = (
                f"  Did you mean: {', '.join(repr(s) for s in suggestions)}?"
                if suggestions else ""
            )
            local_hint = ""
            if sch_lookup_designator and proj.compiled_netlist is None:
                local_hint = "  (schematic netlist unavailable for local-net fallback.)"
            errors.append(
                f"{role_diagnostic}: net {net_name!r} does not exist on the "
                f"PCB and could not be resolved as a local schematic net."
                f"{hint}{local_hint}"
            )
            return None, errors, match_tier

        if not matched:
            # List the nets that this component's pads actually sit on, so the
            # user can either correct PDN_*_NET or realise the directive is on
            # the wrong component. Buck regulator outputs commonly trip this
            # (pin sits on switching node, rail appears after the inductor).
            # When an allowlist is active, pads on the named net may exist but
            # be excluded - call that out so it is not mistaken for a net typo.
            if allow_pins is not None and wanted_nets is not None:
                excluded_on_net = sorted({
                    p.designator for p in component_pads
                    if p.net_index in wanted_nets
                    and p.designator.upper() not in allow_pins
                })
                if excluded_on_net:
                    errors.append(
                        f"{role_diagnostic}: no allowlisted pad on net "
                        f"{net_name!r} (PDN_PINS_ONLY / PDN_EXTRA_PINS). "
                        f"Pads on that net outside the allowlist: "
                        f"{excluded_on_net}"
                    )
                    return None, errors, match_tier
            pad_nets = sorted({
                proj.nets[p.net_index].name
                for p in component_pads
                if p.net_index != NO_NET
            })
            pads_listing = ", ".join(pad_nets) if pad_nets else "(no connected pads)"
            errors.append(
                f"{role_diagnostic}: component {designator} has no pad on net "
                f"{net_name!r}. {designator}'s pads connect to: {pads_listing}."
                f" Name the net {designator}'s pad is on. If a part sits "
                f"between that net and {net_name!r} (a ferrite, sense resistor "
                f"or fuse), it needs its own PDN_ROLE=SERIES directive to carry "
                f"the current across."
            )
            return None, errors, match_tier

    if ignore_pins:
        kept = [
            p for p in matched
            if p.designator.upper() not in ignore_pins
        ]
        dropped = sorted({
            p.designator for p in matched
            if p.designator.upper() in ignore_pins
        })
        if dropped and warnings is not None:
            warnings.append(
                f"{role_diagnostic}: ignoring pin(s) {dropped} "
                f"(PDN_IGNORE / PDN_IGNORE_PINS)"
            )
        matched = kept
        if not matched:
            errors.append(
                f"{role_diagnostic}: all matched pads on {designator} were "
                f"excluded by PDN_IGNORE / PDN_IGNORE_PINS"
            )
            return None, errors, match_tier

    pins = tuple(
        TerminalPin(
            pad_designator=p.designator,
            layer_id=(_tl := _terminal_layer_for_pad(p, enabled_layers)),
            net_index=p.net_index,
            point=p.center,
            pad_polygon=_pad_polygon(p, _tl),
            component_designator=designator,
        )
        for p in matched
    )
    return TerminalSpec(
        pins=pins, requested_net=net_name, resolved_via_local=resolved_via_local,
    ), errors, match_tier


def _resolve_terminal_multi(
    proj: ExtractedProject,
    designators: list[str],
    net_name: str | None,
    override_pins: list[str] | None,
    enabled_layers: list[int],
    role_diagnostic: str,
    warnings: list[str] | None = None,
    net_remap: dict[int, int] | None = None,
    schdoc_name: str | None = None,
    host_pcb_index: int | None = None,
    host_sch_lookup: str | None = None,
) -> tuple[TerminalSpec | None, list[str], int]:
    """Resolve a terminal from pads on *other* components named by ``*_DES``.

    ``host_pcb_index`` is set when the directive's own part is placed several
    times: each listed part placed more than once is then narrowed to the
    copy that goes with that placement (:func:`_scope_des_placements`).
    Without it every placement of each listed part contributes.

    Each designator must exist on the PCB and contribute at least one matching
    pad. The host component is not consulted - callers pass only the listed
    designators. ``override_pins`` (from ``*_PINS``) *filters* pads across
    those components: it narrows the net match rather than replacing it, so a
    pin name that exists on a listed part but sits on a different net does not
    silently drag the terminal onto that net. (This is where ``*_DES`` differs
    from the single-component :func:`_resolve_terminal`, whose ``*_PINS`` is a
    net-less override: there the user names pads on the one component the
    directive is authored on, here the net is what makes a list of unrelated
    connectors a single terminal.) A pin name is satisfied if any listed
    component has it on the net.

    Returns ``(spec, errors, match_tier)`` - the same shape as
    :func:`_resolve_terminal`. ``match_tier`` is the *weakest* tier among the
    contributing components (largest value: see the ``_LOCAL_NET_TIER_*``
    ladder), so a terminal that leaned on an alias for any one connector is
    not arbitrated as though every pad were a direct hit.
    """
    errors: list[str] = []
    all_pins: list[TerminalPin] = []
    resolved_via_local = False
    tiers: list[int] = []

    if not designators:
        errors.append(f"{role_diagnostic}: empty designator list")
        return None, errors, _LOCAL_NET_TIER_DIRECT
    if net_name is None and not override_pins:
        # _resolve_two_terminal rejects this before calling us; guard anyway so
        # a future caller cannot fall into the pins-only branch below with no
        # filter at all and silently claim every pad on every listed part.
        errors.append(
            f"{role_diagnostic}: neither a net nor pin overrides supplied"
        )
        return None, errors, _LOCAL_NET_TIER_DIRECT

    # Preserve author order; ignore duplicate names (case-insensitive).
    seen_des: set[str] = set()
    unique_des: list[str] = []
    for des in designators:
        key = des.upper()
        if key in seen_des:
            continue
        seen_des.add(key)
        unique_des.append(des)

    wanted = {pin.upper() for pin in override_pins} if override_pins else None

    host_nets: set[int] = set()
    if host_pcb_index is not None and net_name is not None:
        # The nets this terminal's name reaches on the host placement itself:
        # a channel-local net singles out the listed part's matching copy.
        host_spec, _errs, _tier = _resolve_terminal(
            proj, host_pcb_index, net_name, None, enabled_layers,
            role_diagnostic, warnings=[], net_remap=net_remap,
            sch_lookup_designator=host_sch_lookup, schdoc_name=schdoc_name,
        )
        if host_spec is not None:
            host_nets = {
                p.net_index for p in host_spec.pins if p.net_index != NO_NET
            }

    for des in unique_des:
        indices = _find_pcb_instances(proj, des)
        if not indices:
            errors.append(
                f"{role_diagnostic}: designator {des!r} not found on the PCB"
            )
            continue
        if host_pcb_index is not None:
            indices, scope_err = _scope_des_placements(
                proj, des, indices, host_pcb_index, host_nets,
            )
            if scope_err is not None:
                errors.append(f"{role_diagnostic}: {scope_err}")
                continue

        des_pins: list[TerminalPin] = []
        des_local = False

        if net_name is None:
            # Pins-only terminal: no net to intersect with, so the pad names
            # are the whole selector (and must be present, or the caller gets
            # the "not found on listed designators" error below).
            for ix in indices:
                comp_des = proj.pcb_components[ix].designator
                component_pads = _pads_by_component_all(proj).get(ix, [])
                matched_pads = [
                    p for p in component_pads
                    if wanted is None or p.designator.upper() in wanted
                ]
                for p in matched_pads:
                    des_pins.append(TerminalPin(
                        pad_designator=p.designator,
                        layer_id=(_tl := _terminal_layer_for_pad(
                            p, enabled_layers,
                        )),
                        net_index=p.net_index,
                        point=p.center,
                        pad_polygon=_pad_polygon(p, _tl),
                        component_designator=comp_des,
                    ))
            if not des_pins:
                errors.append(
                    f"{role_diagnostic}: designator {des!r} has none of the "
                    f"override pins {sorted(wanted or ())}"
                )
        else:
            des_errs: list[str] = []
            for ix in indices:
                pcb_comp = proj.pcb_components[ix]
                sch_lookup = pcb_comp.source_designator or pcb_comp.designator
                spec, err, tier = _resolve_terminal(
                    proj, ix, net_name, None, enabled_layers,
                    f"{role_diagnostic} ({des})",
                    warnings=warnings,
                    net_remap=net_remap,
                    sch_lookup_designator=sch_lookup,
                    schdoc_name=schdoc_name,
                )
                if spec is None:
                    des_errs.extend(err)
                    continue
                # *_PINS narrows the net match; it never widens it onto pads
                # that are not on the requested net.
                on_net = spec.pins
                if wanted is not None:
                    on_net = tuple(
                        pin for pin in on_net
                        if pin.pad_designator.upper() in wanted
                    )
                    if not on_net:
                        des_errs.append(
                            f"{role_diagnostic}: designator {des!r} has no pad "
                            f"on net {net_name!r} among the pins "
                            f"{sorted(wanted)} - {des} pad(s) "
                            f"{sorted(p.pad_designator for p in spec.pins)} "
                            f"are on {net_name!r}"
                        )
                        continue
                des_pins.extend(on_net)
                des_local = des_local or spec.resolved_via_local
                tiers.append(tier)
            if not des_pins:
                if des_errs:
                    errors.extend(des_errs)
                else:
                    errors.append(
                        f"{role_diagnostic}: designator {des!r} has no pad "
                        f"on net {net_name!r}"
                    )

        all_pins.extend(des_pins)
        resolved_via_local = resolved_via_local or des_local

    if override_pins and all_pins:
        found = {p.pad_designator.upper() for p in all_pins}
        missing = {pin.upper() for pin in override_pins} - found
        if missing:
            errors.append(
                f"{role_diagnostic}: pin overrides not found on listed "
                f"designators: {sorted(missing)}"
            )

    # Explicit pins outrank every inferred match (as in _resolve_terminal);
    # otherwise the terminal is only as trustworthy as its weakest connector.
    match_tier = (
        _LOCAL_NET_TIER_OVERRIDE if override_pins
        else (max(tiers) if tiers else _LOCAL_NET_TIER_DIRECT)
    )

    if errors:
        return None, errors, match_tier
    if not all_pins:
        return None, [f"{role_diagnostic}: no pads resolved"], match_tier
    return TerminalSpec(
        pins=tuple(all_pins),
        requested_net=net_name,
        resolved_via_local=resolved_via_local,
    ), [], match_tier


def _find_pcb_instances(proj: ExtractedProject, sch_designator: str) -> list[int]:
    """Return the indices of every PCB component placed from a schematic part.

    Matching is by the PCB component's ``source_designator`` - the schematic
    (logical) designator Altium stamps on every placed component. In a
    multi-channel design Altium re-bases the *physical* designator (schematic
    ``C118`` may be placed as ``C144_PWR_SW13``) and repeats the part once per
    channel, so ``source_designator`` is the only reliable link back to the
    schematic component a directive is authored on, and one schematic
    designator yields several PCB instances.

    Indices into :attr:`ExtractedProject.pcb_components` are returned - not
    designator strings - because a multi-channel design can legitimately place
    several distinct components under one physical designator; only the index
    identifies each uniquely.

    Falls back to a physical-designator exact match for components carrying no
    ``source_designator`` (hand-placed, or a PCB with no schematic origin). An
    empty list means no PCB placement was found at all.
    """
    target = sch_designator.upper()
    hits = [
        i for i, c in enumerate(proj.pcb_components)
        if c.source_designator and c.source_designator.upper() == target
    ]
    if hits:
        return hits
    return [
        i for i, c in enumerate(proj.pcb_components)
        if c.designator.upper() == target
    ]


# Per-project caches (id-keyed, bounded to the current project by an identity
# re-check + clear; ExtractedProject is frozen+slots so the maps can't live on
# it). These replace O(nets)/O(pads) linear scans that ran once per directive
# terminal - O(directives × nets/pads) overall.
_net_indices_cache: dict[int, tuple[ExtractedProject, dict[str, list[int]]]] = {}
_pads_by_comp_cache: dict[int, tuple[ExtractedProject, dict[int, list[RawPad]]]] = {}


def _net_indices_by_name(proj: ExtractedProject, name: str) -> list[int]:
    """Every net index whose name matches ``name`` (case-insensitive).

    A multi-channel PCB stores one net per channel, and Altium does not
    channel-qualify the names in its Nets6 stream - so a per-channel net name
    (e.g. ``NetC144_PWR_SW13_2``) is shared by all of those channels' distinct
    nets. Connectivity stays unambiguous (pads carry net *indices*); only the
    name is ambiguous, so callers must consider every index for a name and
    let the specific component's own pads pick out its channel.

    Name → indices is built once per project and cached, so this is O(1) per
    lookup instead of an O(nets) scan.
    """
    entry = _net_indices_cache.get(id(proj))
    if entry is None or entry[0] is not proj:
        by_name: dict[str, list[int]] = {}
        for i, n in enumerate(proj.nets):
            by_name.setdefault(n.name.upper(), []).append(i)
        _net_indices_cache.clear()
        _net_indices_cache[id(proj)] = (proj, by_name)
        entry = _net_indices_cache[id(proj)]
    return list(entry[1].get(name.upper(), ()))  # fresh list - callers may keep it


def _pads_by_component_all(proj: ExtractedProject) -> dict[int, list[RawPad]]:
    """All pads grouped by ``component_index`` (unlike
    :func:`_build_pads_by_component`, this keeps NO_NET pads and returns lists,
    matching the ``[p for p in proj.pads if p.component_index == …]`` scans it
    replaces). Built once per project and cached."""
    entry = _pads_by_comp_cache.get(id(proj))
    if entry is None or entry[0] is not proj:
        by_comp: dict[int, list[RawPad]] = {}
        for p in proj.pads:
            by_comp.setdefault(p.component_index, []).append(p)
        _pads_by_comp_cache.clear()
        _pads_by_comp_cache[id(proj)] = (proj, by_comp)
        entry = _pads_by_comp_cache[id(proj)]
    return entry[1]


def _series_channel_indices(
    comp: PdnParameterSource,
) -> list[int | None]:
    """SERIES (resistor-like) channel indices on one parameter source.

    Uses the same discovery / template-only rules as
    :func:`_resolve_channel_roles` so bridge validation sees the same
    channels the SERIES parser will emit.
    """
    part_role = _part_role_default(comp.parameters)
    scratch = AnnotationResult()
    grouped = _resolve_channel_roles(
        comp.parameters, part_role, comp.designator, scratch,
        report_errors=False,
    )
    return list(grouped.get("SERIES", []))


def _series_channel_params(
    comp: PdnParameterSource,
    ch_idx: int | None,
) -> dict[str, str]:
    """``comp.parameters`` with the SERIES channel's templates materialized.

    The bridge graph must see the same effective nets the SERIES parser emits
    - including ones inherited from a shared unindexed side - so both go
    through :func:`_materialize_channel_params` rather than reading raw keys.
    """
    return _materialize_channel_params(comp.parameters, ch_idx, "SERIES")


def _series_channel_has_net_params(
    params: dict[str, str],
    ch_idx: int | None,
) -> bool:
    return (
        _ci_get(params, _channel_key("P_PINS", ch_idx)) is not None
        or _ci_get(params, _channel_key("N_PINS", ch_idx)) is not None
    )


def _net_name_for_pins(
    proj: ExtractedProject,
    pcb_idx: int,
    pins: list[str],
) -> str | None:
    """The one net every listed pad of a placement sits on, else ``None``.

    A multi-pad terminal (a series FET's three drain pads, say) names a net only
    when all of its pads agree; a pad that is unrouted, absent from the
    footprint, or on a different net leaves the side unnamed.
    """
    pads = {
        p.designator.upper(): p
        for p in _pads_by_component_all(proj).get(pcb_idx, [])
    }
    net_indices: set[int] = set()
    for pin in pins:
        pad = pads.get(pin.strip().upper())
        if pad is None or pad.net_index == NO_NET:
            return None
        net_indices.add(pad.net_index)
    if len(net_indices) != 1:
        return None
    return proj.nets[next(iter(net_indices))].name


def _series_channel_side_net(
    params: dict[str, str],
    proj: ExtractedProject,
    ch_idx: int | None,
    pcb_idx: int,
    net_suffix: str,
    pins_suffix: str,
) -> str | None:
    """One side (P or N) of a SERIES channel resolved to a net name.

    ``params`` is the channel's materialized parameter set (see
    :func:`_series_channel_params`), so a side inherited from a shared
    unindexed ``PDN_P_NET`` / ``PDN_P_PINS`` template resolves here too rather
    than dropping the channel out of the SERIES graph.

    ``PDN<n>_P_NET`` wins when set; otherwise the ``PDN<n>_P_PINS`` pad list is
    resolved back through the placement's pads, so the pin form contributes the
    same net pair as the name form.
    """
    name = _ci_get(params, _channel_key(net_suffix, ch_idx))
    if name and name.strip():
        return name
    pins = _split_pin_list(
        _ci_get(params, _channel_key(pins_suffix, ch_idx)),
    )
    if not pins:
        return None
    return _net_name_for_pins(proj, pcb_idx, pins)


def _resolve_series_channel_nets(
    comp: PdnParameterSource,
    proj: ExtractedProject,
    ch_idx: int | None,
    pcb_idx: int,
    ch_indices: list[int | None],
) -> tuple[str, str, bool] | None:
    """P/N net names for one SERIES channel on one PCB placement.

    Returns ``(p_net, n_net, directed)``. ``directed`` is ``False`` on the
    2-pin auto-inference path: :func:`_autoinfer_2pin_nets` takes P and N from
    raw pad order, which carries no information about which side is upstream.
    Callers that only need the unordered pair (bridge unioning) ignore the flag;
    :func:`_collect_series_upstream_map` must not read power flow out of it.
    """
    params = _series_channel_params(comp, ch_idx)
    p_net = _ci_get(params, _channel_key("P_NET", ch_idx))
    n_net = _ci_get(params, _channel_key("N_NET", ch_idx))
    if p_net is None and n_net is None and not _series_channel_has_net_params(
        params, ch_idx,
    ):
        if len(ch_indices) != 1:
            return None
        inferred = _autoinfer_2pin_nets(proj, pcb_idx)
        if inferred is None:
            return None
        return inferred[0], inferred[1], False
    p_resolved = _series_channel_side_net(
        params, proj, ch_idx, pcb_idx, "P_NET", "P_PINS",
    )
    n_resolved = _series_channel_side_net(
        params, proj, ch_idx, pcb_idx, "N_NET", "N_PINS",
    )
    if p_resolved and n_resolved:
        return p_resolved, n_resolved, True
    return None


def _iter_series_bridge_pairs(
    parameter_sources: list[PdnParameterSource],
    proj: ExtractedProject,
) -> Iterator[tuple[int, str, str, bool]]:
    """Yield ``(pcb_index, p_net, n_net, directed)`` per SERIES bridge placement.

    Every channel of every placement yields its own pair - a multi-channel
    SERIES part bridges a different net pair per channel, and a repeated
    sheet places the same channel once per PCB instance. Explicit
    ``PDN<n>_P_NET`` / ``PDN<n>_N_NET`` pairs, the ``PDN<n>_P_PINS`` /
    ``PDN<n>_N_PINS`` pin form, and single-channel 2-pin auto-inference are all
    resolved by :func:`_resolve_series_channel_nets`, which also reports whether
    the P/N order is meaningful (``directed``).
    """
    for comp in parameter_sources:
        ch_indices = _series_channel_indices(comp)
        if not ch_indices:
            continue
        pcb_indices = _pcb_indices_for_source(comp, proj)
        for ch_idx in ch_indices:
            for pcb_idx in pcb_indices:
                resolved = _resolve_series_channel_nets(
                    comp, proj, ch_idx, pcb_idx, ch_indices,
                )
                if resolved is not None:
                    yield pcb_idx, resolved[0], resolved[1], resolved[2]


def _union_series_bridge_net_indices(
    proj: ExtractedProject,
    parameter_sources: list[PdnParameterSource],
    union: Callable[[int, int], None],
) -> None:
    """Union PCB net indices for each SERIES placement, scoped to that instance.

    Local net names are expanded with :meth:`InstanceLocalNetResolver.expand_net_names`
    ``pcb_index`` so channel slots from one repeated sheet do not bridge unrelated
    channels in analysis-group validation.
    """
    resolver = _instance_resolver(proj)
    for pcb_idx, p_net, n_net, _directed in _iter_series_bridge_pairs(
        parameter_sources, proj,
    ):
        idxs: list[int] = []
        for name in (p_net, n_net):
            for expanded in resolver.expand_net_names(
                name, pcb_index=pcb_idx,
            ):
                idxs.extend(_net_indices_by_name(proj, expanded))
        unique_idxs = list(dict.fromkeys(idxs))
        for other in unique_idxs[1:]:
            union(unique_idxs[0], other)


def _autoinfer_2pin_nets(proj: ExtractedProject, pcb_index: int) -> tuple[str, str] | None:
    """For a 2-pin component on two distinct nets, return ``(p_net, n_net)``.

    ``pcb_index`` indexes :attr:`ExtractedProject.pcb_components`. Returns
    ``None`` if the component is not 2-pin, has any unconnected pad, or has
    both pads on the same net (e.g. a closed solder jumper) - i.e. any case
    where the assignment is ambiguous or doesn't make physical sense.
    """
    pads = _pads_by_component_all(proj).get(pcb_index, [])
    if len(pads) != 2:
        return None
    if pads[0].net_index == NO_NET or pads[1].net_index == NO_NET:
        return None
    if pads[0].net_index == pads[1].net_index:
        return None
    return proj.nets[pads[0].net_index].name, proj.nets[pads[1].net_index].name


def _autoinfer_failure_reason(proj: ExtractedProject, pcb_index: int) -> str:
    """Human-readable reason why :func:`_autoinfer_2pin_nets` declined.

    Mirrors that function's guards so the per-directive parser can tell the
    user exactly why the P/N nets couldn't be inferred (and must be set
    explicitly).
    """
    pads = _pads_by_component_all(proj).get(pcb_index, [])
    if len(pads) != 2:
        return f"the footprint has {len(pads)} pads, not 2"
    if pads[0].net_index == NO_NET or pads[1].net_index == NO_NET:
        return "a pad is not connected to any net"
    if pads[0].net_index == pads[1].net_index:
        return "both pads are on the same net"
    return "the net pair is ambiguous"


# --- directive specs ---------------------------------------------------------

@dataclass(frozen=True)
class _BaseSpec:
    designator: str
    schdoc_name: str


@dataclass(frozen=True)
class SourceSpec(_BaseSpec):
    voltage: float
    p: TerminalSpec
    # ``None`` => single-net (PDN_NET) directive: the N terminal is an ideal
    # 0 Ω return rather than PCB copper. See the module docstring.
    n: TerminalSpec | None
    channel_index: int | None = None  # None = legacy unindexed; int = PDN<n>_*
    # Single-net directives sharing one analysis group share a return node so
    # their current loop closes; ``None`` for two-terminal directives.
    return_group: int | None = None
    # True => this directive sits on a single-type rail (only sources or only
    # sinks) that can't carry current, so ``build_problem`` excludes it from
    # the FEM. The directive is still kept in ``AnnotationResult.directives``
    # so the viewer keeps drawing its marker - see
    # :func:`fypa.altium.loader._flag_open_loop_rails`.
    solve_excluded: bool = False
    # Remote sense (PDN_SENSE_DES / PDN_SENSE_N_DES): the source holds its
    # voltage across these pads instead of across its own; ``None`` = that
    # side senses locally. See _resolve_remote_sense.
    sense_p: TerminalSpec | None = None
    sense_n: TerminalSpec | None = None
    # Optional output range (PDN_V_TOL, or PDN_V_MIN / PDN_V_MAX), volts.
    # Not solved with: the solve runs at ``voltage`` and the checks shift its
    # result to the range's ends (see fypa.worst_case). ``None`` = not given.
    v_min: float | None = None
    v_max: float | None = None


@dataclass(frozen=True)
class SinkSpec(_BaseSpec):
    current: float
    p: TerminalSpec
    n: TerminalSpec | None  # ``None`` => single-net directive (see SourceSpec)
    channel_index: int | None = None  # None = legacy unindexed; int = PDN<n>_*
    return_group: int | None = None
    # Optional minimum acceptable rail voltage (PDN_MIN_V). When set, the
    # viewer's Nodes table compares the sink's actual P-terminal voltage
    # against this limit and flags pass / fail per pin.
    min_voltage: float | None = None
    # Optional maximum acceptable rail voltage (PDN_MAX_V), checked against
    # the lightly loaded rail at its source's maximum (see fypa.worst_case).
    max_voltage: float | None = None
    solve_excluded: bool = False  # see SourceSpec.solve_excluded
    # Per-part override for the multi-pin star coupling resistance (Ω),
    # from ``PDN_PIN_R`` / ``PDN<n>_PIN_R``. ``None`` keeps the global
    # default. See fypa.altium.loader.COUPLING_RESISTANCE_OHM for what this
    # models - the IC package's internal pin-to-pin resistance, which is a
    # property of the part, not of the board.
    pin_coupling_ohm: float | None = None


@dataclass(frozen=True)
class ResistorSpec(_BaseSpec):
    resistance: float
    p: TerminalSpec
    n: TerminalSpec
    channel_index: int | None = None  # None = legacy unindexed; int = PDN<n>_*
    solve_excluded: bool = False  # see SourceSpec.solve_excluded
    # A diode (PDN_VF): its forward drop from P (anode) to N when it conducts, volts;
    # None = a plain resistance. Solved as forward_v + I x resistance (the slope).
    forward_v: float | None = None
    # Its datasheet Vf-vs-If curve (PDN_VF_CURVE, "amps:volts;amps:volts..."): the solve
    # moves the line onto the curve at the current it carries (fypa.altium.diode_curve).
    vf_curve: tuple[tuple[float, float], ...] | None = None
    # A diode the solve found reverse-biased: stamped open, with no Vf / R current.
    reverse_open: bool = False
    # Non-None when FYPA modelled an unannotated low-value resistor on its own
    # (see DEFAULT_AUTO_SERIES_MAX_OHM); the text says why.
    auto_reason: str | None = None


@dataclass(frozen=True)
class PathSpec(_BaseSpec):
    """External-FET SMPS path element (inductor, HS/LS FET).

    Parsed from ``PDN_ROLE=PATH``. Similar to :class:`ResistorSpec` with an
    optional ``smps_host`` designator that binds this part to a specific
    REGULATOR controller. ``finalize_smps_stages`` consumes these after the
    main parse loop and replaces them with :class:`ResistorSpec` (HS bridges)
    or :class:`SwitchPathLeg` entries on the host :class:`RegulatorSpec`.
    """

    resistance: float
    p: TerminalSpec
    n: TerminalSpec
    channel_index: int | None = None
    smps_host: str | None = None  # explicit PDN_SMPS_HOST designator


@dataclass(frozen=True)
class FreewheelSpec(_BaseSpec):
    """A non-synchronous buck's freewheel (catch) diode.

    Parsed from ``PDN_ROLE=FREEWHEEL``: ``p`` is the anode (the ground side),
    ``n`` the cathode (the switch node), ``duty`` the stage's duty cycle
    D = Vout / Vin. While the switch is off (1 - D of the period) the
    inductor current comes up through the diode, not out of the regulator's
    switch pin. ``finalize_freewheel_diodes`` consumes these after the main
    parse loop and turns each into a :class:`SwitchPathLeg` of kind
    ``"freewheel"`` on its host :class:`RegulatorSpec`.
    """

    duty: float
    resistance: float  # pad coupling only; 0 = the default coupling
    p: TerminalSpec
    n: TerminalSpec
    channel_index: int | None = None
    smps_host: str | None = None


_REGULATOR_TYPES: frozenset[str] = frozenset({"LDO", "SMPS"})

_SMPS_TOPOLOGIES: frozenset[str] = frozenset({
    "BUCK",
    "BOOST",
    "BUCKBOOST",
    "INVERTER",
})


@dataclass(frozen=True)
class SwitchPathLeg:
    """One low-side switch leg bound to a REGULATOR: a PATH element (an
    external low-side FET) or a FREEWHEEL diode."""

    designator: str
    kind: str  # "ls_in" | "ls_out" | "freewheel" | "phase" (another
    # phase's output of a multi-phase stage: from its switch node - or, for
    # an editor regulator, its power stage's GND - to the output) |
    # "phase_in" (an editor regulator's other phase drawing its input,
    # IN -> GND at its power stage; coeff = gain x share)
    resistance: float
    p: TerminalSpec
    n: TerminalSpec
    coeff: float  # multiplier on i_v (output current)


@dataclass(frozen=True)
class RegulatorSpec(_BaseSpec):
    voltage: float
    gain: float
    out_p: TerminalSpec
    out_n: TerminalSpec
    in_p: TerminalSpec
    in_n: TerminalSpec
    channel_index: int | None = None  # None = legacy unindexed; int = PDN<n>_*
    solve_excluded: bool = False  # see SourceSpec.solve_excluded
    regulator_type: str | None = None  # "LDO" | "SMPS"
    efficiency: float = 1.0
    adaptive_gain_eligible: bool = False  # SMPS without explicit PDN_GAIN
    quiescent_current: float = 0.0  # constant input current (A), optional PDN_QUIESCENT
    # External-FET SMPS extensions (set by finalize_smps_stages)
    smps_topology: str | None = None  # BUCK | BOOST | BUCKBOOST | INVERTER
    sw1_net: str | None = None  # switch-node net name (annotation)
    sw2_net: str | None = None  # second switch-node net name (BUCKBOOST)
    # A multi-phase stage (PDN_PHASE_NETS): every phase's switch node, first
    # one first. ``sw1_net`` is the first. finalize_smps_stages puts the
    # element on the first phase's inductor with ``phase_share = 1/N`` and
    # each other phase's inductor in ``switch_path_legs`` ("phase" legs), so
    # the phases split the output current equally under one voltage.
    phase_nets: tuple[str, ...] = ()
    phase_share: float = 1.0
    switch_path_legs: tuple[SwitchPathLeg, ...] = ()
    vin_sense_p: TerminalSpec | None = None  # VIN-side sense pads (from HS bridge)
    vin_sense_n: TerminalSpec | None = None
    # Output remote sense (PDN_SENSE_DES / PDN_SENSE_N_DES), as on
    # SourceSpec: the regulator holds PDN_V across these pads.
    out_sense_p: TerminalSpec | None = None
    out_sense_n: TerminalSpec | None = None
    # Series resistance of the PATH part the regulator element replaces
    # (the "cut"): inductor DCR for a buck, RDSon for a boost's high-side
    # FET. Not None also means the cut was relocated onto an external part,
    # which is what makes the element's input draw i_v rather than gain*i_v.
    cut_resistance: float | None = None
    # Non-synchronous buck (set by finalize_freewheel_diodes): the duty cycle
    # D = Vout / Vin. The element's own current i_v is then the switch pins'
    # share, D of the output current; the freewheel leg carries the rest,
    # (1 - D) / D x i_v, and the input still draws gain x the output current,
    # i.e. gain / D x i_v (see regulator_input_gain).
    freewheel_duty: float | None = None
    # Optional output range, as on SourceSpec.
    v_min: float | None = None
    v_max: float | None = None
    # Optional input limits, checked against the solved input voltage (see
    # fypa.worst_case): the headroom the input needs above the output
    # (PDN_DROPOUT) and the absolute input range (PDN_VIN_MIN / PDN_VIN_MAX).
    dropout: float | None = None
    vin_min: float | None = None
    vin_max: float | None = None


def regulator_input_gain(d: RegulatorSpec) -> float | None:
    """The element's input draw as a multiple of its own current ``i_v``,
    or ``None`` for ``gain`` (the internal-FET case).

    * An external-FET stage moved the element onto the cut part, which
      carries the whole output current: it draws ``i_v``.
    * A non-synchronous buck's element carries only the switch pins' share
      ``D x I_out`` of the output current, so its input draws
      ``gain x I_out = gain / D x i_v`` - the same input current as without
      the diode."""
    if d.cut_resistance is not None:
        return 1.0
    if d.freewheel_duty:
        return d.gain / d.freewheel_duty
    return None


DirectiveSpec = (SourceSpec | SinkSpec | ResistorSpec | RegulatorSpec | PathSpec
                 | FreewheelSpec)


@dataclass
class AnnotationResult:
    directives: list[DirectiveSpec] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    # Non-actionable notes (e.g. symbol-only PDN_PINS_ONLY without a role -
    # role/values are expected on the PCB instance). Logged at INFO, not
    # treated as a problem for solveability / GUI warning dialogs.
    infos: list[str] = field(default_factory=list)
    # Per-rail "won't be solved" notices for single-type rails (only sources
    # or only sinks). A subset of ``warnings`` (also shown in the Setup tab),
    # kept separately so the GUI can pop them as an active dialog on load /
    # after Solve. Populated by
    # :func:`fypa.altium.loader._flag_open_loop_rails`.
    open_loop_rails: list[str] = field(default_factory=list)
    # Per-net "source and sink are on disconnected copper" notices. Unlike
    # open_loop_rails these rails ARE solved, but the result is unreliable (no
    # copper path closes the current loop, so the sink reads ~0 V and the FEM
    # injects a large ground-balancing current). Surfaced as an active dialog
    # like open_loop_rails. Populated by :func:`fypa.altium.loader.build_problem`.
    connectivity_breaks: list[str] = field(default_factory=list)
    # Per-component "this part joins a solved rail to copper that isn't in
    # the FEM" notices. The solve restricts itself to nets a directive
    # touches (see :func:`fypa.altium.loader._collect_active_nets`), so a
    # ferrite, fuse, shunt or connector linking an active rail to an
    # un-annotated net is a real parallel current path the model cannot
    # see - and the return-path resistance comes out overstated. Purely
    # advisory: nothing is bridged automatically, because only the user
    # knows the part's DC resistance. Populated by
    # :func:`fypa.altium.loader._flag_unannotated_bridges`.
    unannotated_bridges: list[str] = field(default_factory=list)
    # Warnings about directives the low-Ω net-merge pass absorbs. A subset of
    # ``warnings``. :func:`fypa.altium.loader.load_project` parses twice - once
    # to discover the merges, once on the merged nets - and the second pass is
    # told to skip every absorbed designator, so it cannot re-raise these. The
    # loader copies them from the first result into the final one; without
    # that, a Net Tie that wrongly bridged +3V3 to GND would merge the rails
    # with nothing in the annotation log to say so.
    absorbed_notes: list[str] = field(default_factory=list)
    # Remote-sense sides whose part has no pad on the output net, waiting for
    # every SERIES part to be parsed (see _follow_series_sense). Empty once
    # parse_annotations returns.
    _series_sense: list[_SeriesSenseCandidate] = field(
        default_factory=list, repr=False, compare=False)

    def note_absorbed(self, message: str) -> None:
        """Warn, and mark the message to survive the post-merge re-parse."""
        self.warnings.append(message)
        self.absorbed_notes.append(message)

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> str:
        by_kind: dict[str, list[str]] = {}
        for d in self.directives:
            by_kind.setdefault(type(d).__name__, []).append(
                _channel_label(d.designator, getattr(d, "channel_index", None))
            )
        lines = [f"Annotation result: {len(self.directives)} directive(s)"]
        for kind, designators in sorted(by_kind.items()):
            lines.append(f"  {kind:<14} {len(designators):>3}  on: {', '.join(designators)}")
        if self.infos:
            lines.append(f"  infos: {len(self.infos)}")
            for i in self.infos:
                lines.append(f"    - {i}")
        if self.warnings:
            lines.append(f"  warnings: {len(self.warnings)}")
            for w in self.warnings:
                lines.append(f"    - {w}")
        if self.errors:
            lines.append(f"  errors: {len(self.errors)}")
            for e in self.errors:
                lines.append(f"    - {e}")
        return "\n".join(lines)


# --- per-role parsers ---------------------------------------------------------

def _require_value(params: dict[str, str], key: str, role_diag: str, result: AnnotationResult) -> float | None:
    raw = _ci_get(params, key)
    if raw is None:
        _append_error_once(result, f"{role_diag}: missing required parameter {key}")
        return None
    try:
        return parse_si_value(raw)
    except ValueError as e:
        _append_error_once(
            result,
            f"{role_diag}: {key}={raw!r} - {e}{_PARSE_VALUE_HINT}",
        )
        return None


def _optional_value(params: dict[str, str], key: str, role_diag: str,
                    result: AnnotationResult) -> float | None:
    """Like :func:`_require_value` but the parameter is allowed to be absent.
    Returns ``None`` when the key isn't set; appends an error and returns
    ``None`` when the key IS set but doesn't parse as a number."""
    raw = _ci_get(params, key)
    if raw is None:
        return None
    try:
        return parse_si_value(raw)
    except ValueError as e:
        _append_error_once(
            result,
            f"{role_diag}: {key}={raw!r} - {e}{_PARSE_VALUE_HINT}",
        )
        return None


_RANGE_UNSET: tuple[None, None] = (None, None)


def _optional_voltage_range(
    params: dict[str, str], idx: int | None, nominal: float, role_diag: str,
    result: AnnotationResult,
) -> tuple[float | None, float | None] | None:
    """A SOURCE / REGULATOR channel's ``(v_min, v_max)`` from PDN_V_TOL or
    PDN_V_MIN / PDN_V_MAX; ``(None, None)`` when none is set. Returns ``None``
    (error recorded) when what is set can't be used."""
    tol_key = _channel_key("V_TOL", idx)
    min_key = _channel_key("V_MIN", idx)
    max_key = _channel_key("V_MAX", idx)
    tol = _ci_get(params, tol_key)
    has_min = _ci_get(params, min_key) is not None
    has_max = _ci_get(params, max_key) is not None
    if tol is None and not has_min and not has_max:
        return _RANGE_UNSET
    v_min = _optional_value(params, min_key, role_diag, result)
    v_max = _optional_value(params, max_key, role_diag, result)
    if (has_min and v_min is None) or (has_max and v_max is None):
        return None  # unparseable - error already recorded
    try:
        return resolve_voltage_range(nominal, tol, v_min, v_max)
    except ValueError as e:
        keys = " / ".join(k for k, on in (
            (tol_key, tol is not None), (min_key, has_min),
            (max_key, has_max)) if on)
        _append_error_once(result, f"{role_diag}: {keys} - {e}")
        return None


def _optional_limit(
    params: dict[str, str], key: str, role_diag: str,
    result: AnnotationResult, *, positive: bool = False,
) -> tuple[bool, float | None]:
    """``(ok, value)`` for an optional check limit. ``ok`` is False (error
    recorded) when the parameter is set but unusable, so the caller can skip
    the directive instead of silently dropping the check."""
    if _ci_get(params, key) is None:
        return True, None
    value = _optional_value(params, key, role_diag, result)
    if value is None:
        return False, None
    if positive and value < 0:
        _append_error_once(
            result,
            f"{role_diag}: {key} must be >= 0 - voltage limits are sizes "
            f"(distance from 0 V), so on a negative rail write {-value:g}, "
            f"not {value:g}")
        return False, None
    return True, value


def _terminal_net_name(proj: ExtractedProject, term: TerminalSpec) -> str | None:
    """The net a resolved terminal sits on: the name the directive gave, else
    its first pad's net."""
    if term.requested_net:
        return term.requested_net
    for pin in term.pins:
        if 0 <= pin.net_index < len(proj.nets):
            return proj.nets[pin.net_index].name
    return None


@dataclass(frozen=True)
class _SeriesSenseCandidate:
    """One remote-sense side whose part has no pad on the output net.

    The sense point may sit behind SERIES parts (a sense resistor, a
    ferrite, a load switch), but those are not all parsed yet when the
    supply is, so the side waits: ``term`` - every connected pad of the
    listed part(s), narrowed by the pins - stands in on the directive until
    :func:`_follow_series_sense` keeps the pads on the one net that SERIES
    parts join to the output, or refuses the directive."""

    term: TerminalSpec
    owners: tuple[str, ...]  # the listed designator each pad of term is from
    out_term: TerminalSpec
    avoid: tuple[TerminalSpec, ...]  # terminals whose nets the walk skips
    designators: tuple[str, ...]
    pins: tuple[str, ...] | None
    out_net: str | None
    diag: str
    pins_key: str


def _series_sense_candidate(
    proj: ExtractedProject,
    designators: list[str],
    pins: list[str] | None,
    enabled_layers: list[int],
) -> tuple[TerminalSpec, tuple[str, ...]] | None:
    """Every connected pad of the listed sense part(s), narrowed by
    ``pins``, as a placeholder terminal and the listed designator of each
    pad. ``None`` when a part is not on the PCB or a listed pin is on none
    of them - the same-net resolution's error then stands."""
    pads: list[TerminalPin] = []
    owners: list[str] = []
    wanted = {p.upper() for p in pins} if pins else None
    for des in dict.fromkeys(designators):
        indices = _find_pcb_instances(proj, des)
        if not indices:
            return None
        for ix in indices:
            comp_des = proj.pcb_components[ix].designator
            for p in _pads_by_component_all(proj).get(ix, []):
                if p.net_index == NO_NET:
                    continue
                if wanted is not None and p.designator.upper() not in wanted:
                    continue
                layer = _terminal_layer_for_pad(p, enabled_layers)
                pads.append(TerminalPin(
                    pad_designator=p.designator, layer_id=layer,
                    net_index=p.net_index, point=p.center,
                    pad_polygon=_pad_polygon(p, layer),
                    component_designator=comp_des,
                ))
                owners.append(des)
    if not pads:
        return None
    if wanted is not None and wanted - {p.pad_designator.upper() for p in pads}:
        return None
    return TerminalSpec(pins=tuple(pads)), tuple(owners)


def _term_nets(term: TerminalSpec | None) -> set[int]:
    if term is None:
        return set()
    return {p.net_index for p in term.pins if p.net_index != NO_NET}


def _series_net_graph(
    directives: list[DirectiveSpec],
) -> dict[int, list[tuple[int, str]]]:
    """Nets joined by a SERIES part (a resistor, a conducting diode, a load
    switch): ``net -> [(other net, part label), ...]``."""
    graph: dict[int, list[tuple[int, str]]] = {}
    for d in directives:
        if not isinstance(d, ResistorSpec) or d.solve_excluded:
            continue
        label = _channel_label(d.designator, d.channel_index)
        for a in _term_nets(d.p):
            for b in _term_nets(d.n):
                if a != b:
                    graph.setdefault(a, []).append((b, label))
                    graph.setdefault(b, []).append((a, label))
    return graph


def _net_label(proj: ExtractedProject, net_index: int) -> str:
    if 0 <= net_index < len(proj.nets):
        return proj.nets[net_index].name
    return "?"


def _series_sense_terminal(
    proj: ExtractedProject,
    cand: _SeriesSenseCandidate,
    graph: dict[int, list[tuple[int, str]]],
) -> tuple[TerminalSpec | None, str]:
    """The sense terminal behind SERIES parts, and a note naming them; or
    ``(None, error)``.

    Walks the SERIES graph out from the output net, never into the nets of
    the supply's other terminals (the other output side, a regulator's
    input), and keeps the candidate pads on the nets it reaches. They must
    be on one net, every listed part must have a pad there, and every
    listed pin must be one of them."""
    start = _term_nets(cand.out_term)
    avoid: set[int] = set()
    for t in cand.avoid:
        avoid |= _term_nets(t)
    avoid -= start
    came_from: dict[int, tuple[int, str] | None] = dict.fromkeys(start)
    queue = list(start)
    while queue:
        net = queue.pop(0)
        for other, label in graph.get(net, ()):
            if other not in came_from and other not in avoid:
                came_from[other] = (net, label)
                queue.append(other)

    des_text = ", ".join(cand.designators)
    keep = [i for i, p in enumerate(cand.term.pins)
            if p.net_index in came_from]
    if not keep:
        listing = ", ".join(sorted({
            _net_label(proj, p.net_index) for p in cand.term.pins}))
        return None, (
            f"{cand.diag}: {des_text} has no pad on the output net "
            f"{cand.out_net!r}, nor on a net joined to it through SERIES "
            f"parts. {des_text}'s pads connect to: {listing}. Check that the "
            f"sense part is on this rail. If a part sits between the output "
            f"and the sense point (a sense resistor, ferrite, fuse or load "
            f"switch), give it PDN_ROLE=SERIES and its resistance so the "
            f"sense can follow through it.")
    nets = {cand.term.pins[i].net_index for i in keep}
    if len(nets) > 1:
        names = ", ".join(sorted(_net_label(proj, n) for n in nets))
        return None, (
            f"{cand.diag}: {des_text} has pads on several nets the output "
            f"reaches through SERIES parts ({names}) - name the sense pin "
            f"with {cand.pins_key}")
    (sense_net,) = nets
    missing = [d for d in cand.designators
               if not any(cand.owners[i] == d for i in keep)]
    if missing:
        return None, (
            f"{cand.diag}: {', '.join(missing)} has no pad on "
            f"{_net_label(proj, sense_net)!r}, the net the other sense "
            f"part(s) are on - the sense pads must all be on one net")
    pins = tuple(cand.term.pins[i] for i in keep)
    if cand.pins:
        found = {p.pad_designator.upper() for p in pins}
        stray = [p for p in cand.pins if p.upper() not in found]
        if stray:
            return None, (
                f"{cand.diag}: {cand.pins_key} pin(s) {stray} are not on "
                f"{_net_label(proj, sense_net)!r} with the others - the "
                f"sense pads must all be on one net")
    parts: list[str] = []
    step = came_from[sense_net]
    while step is not None:
        parts.append(step[1])
        step = came_from[step[0]]
    parts.reverse()
    note = f"{cand.diag}: senses at {des_text} on {_net_label(proj, sense_net)!r}"
    if parts:
        note += (f", behind SERIES {', '.join(parts)} - the output pins sit "
                 f"above the set point by the drop across them")
    return TerminalSpec(pins=pins, requested_net=_net_label(proj, sense_net)), note


def _follow_series_sense(result: AnnotationResult, proj: ExtractedProject) -> None:
    """Settle the remote-sense sides that wait on SERIES parts (see
    :class:`_SeriesSenseCandidate`) now that every directive is parsed. A
    supply whose sense point cannot be reached is dropped with an error, as
    any other unresolvable sense setting is."""
    pending = {id(c.term): c for c in result._series_sense}
    result._series_sense.clear()
    if not pending:
        return
    graph = _series_net_graph(result.directives)
    kept: list[DirectiveSpec] = []
    for d in result.directives:
        if isinstance(d, SourceSpec):
            attrs: tuple[str, ...] = ("sense_p", "sense_n")
        elif isinstance(d, RegulatorSpec):
            attrs = ("out_sense_p", "out_sense_n")
        else:
            kept.append(d)
            continue
        changes: dict[str, TerminalSpec] = {}
        failed = False
        for attr in attrs:
            cand = pending.get(id(getattr(d, attr)))
            if cand is None:
                continue
            term, text = _series_sense_terminal(proj, cand, graph)
            if term is None:
                _append_error_once(result, text)
                failed = True
                break
            changes[attr] = term
            if text not in result.infos:
                result.infos.append(text)
        if not failed:
            kept.append(replace(d, **changes) if changes else d)
    result.directives[:] = kept


def _resolve_remote_sense(
    proj: ExtractedProject,
    params: dict[str, str],
    idx: int | None,
    out_p: TerminalSpec,
    out_n: TerminalSpec | None,
    enabled_layers: list[int],
    role_diag: str,
    result: AnnotationResult,
    net_remap: dict[int, int] | None = None,
    schdoc_name: str | None = None,
    avoid: tuple[TerminalSpec, ...] = (),
) -> tuple[TerminalSpec | None, TerminalSpec | None] | None:
    """Remote-sense terminals of a SOURCE or REGULATOR output.

    ``PDN_SENSE_DES`` names the part(s) whose pads on the output P net are
    the + sense point (``PDN_SENSE_PINS`` narrows them to given pins);
    ``PDN_SENSE_N_DES`` / ``PDN_SENSE_N_PINS`` likewise on the output N net
    for the − sense. Either may be omitted: that side senses locally, at the
    output pins themselves. A single-net SOURCE has no copper N terminal, so
    it can only sense +.

    A sense part with no pad on the output net may sit behind SERIES parts
    (a sense resistor between the regulator and the load): that side is
    settled by :func:`_follow_series_sense` once every part is parsed.
    ``avoid`` lists terminals whose nets that walk must not enter (a
    regulator's input).

    Returns ``(sense_p, sense_n)`` (either ``None`` = local), or ``None``
    when a sense parameter is set but cannot be resolved (error recorded)."""
    out: list[TerminalSpec | None] = []
    for side, term, other, des_key, pins_key in (
        ("+", out_p, out_n, "SENSE_DES", "SENSE_PINS"),
        ("−", out_n, out_p, "SENSE_N_DES", "SENSE_N_PINS"),
    ):
        des_k, pins_k = _channel_key(des_key, idx), _channel_key(pins_key, idx)
        des = _split_pin_list(_ci_get(params, des_k))
        pins = _split_pin_list(_ci_get(params, pins_k))
        if des is None:
            if pins is not None:
                _append_error_once(
                    result, f"{role_diag}: {pins_k} needs {des_k} (the part "
                    f"the sense line lands on)")
                return None
            out.append(None)
            continue
        if term is None:
            _append_error_once(
                result, f"{role_diag}: {des_k} - a single-net (PDN_NET) "
                f"source has no copper return to sense; use PDN_P_NET / "
                f"PDN_N_NET to sense the return")
            return None
        net = _terminal_net_name(proj, term)
        spec, errs, _tier = _resolve_terminal_multi(
            proj, des, net, pins, enabled_layers,
            f"{role_diag} {side}sense", warnings=result.warnings,
            net_remap=net_remap, schdoc_name=schdoc_name,
        )
        if spec is None or spec.is_empty:
            # Not on the output net: perhaps behind SERIES parts, which
            # _follow_series_sense decides once they are all parsed.
            unique: dict[str, str] = {}
            for d in des:
                unique.setdefault(d.upper(), d)
            listed = list(unique.values())
            found = _series_sense_candidate(proj, listed, pins, enabled_layers)
            if found is not None:
                cand = _SeriesSenseCandidate(
                    term=found[0], owners=found[1], out_term=term,
                    avoid=tuple(t for t in (other, *avoid) if t is not None),
                    designators=tuple(listed),
                    pins=tuple(pins) if pins else None, out_net=net,
                    diag=f"{role_diag} {side}sense", pins_key=pins_k,
                )
                result._series_sense.append(cand)
                out.append(cand.term)
                continue
        for err in errs:
            _append_error_once(result, err)
        if spec is None or spec.is_empty:
            return None
        out.append(spec)
    return out[0], out[1]


def _resolve_two_terminal(
    proj: ExtractedProject,
    pcb_index: int,
    params: dict[str, str],
    p_net_key: str,
    n_net_key: str,
    p_pins_key: str,
    n_pins_key: str,
    enabled_layers: list[int],
    role_diag: str,
    result: AnnotationResult,
    net_remap: dict[int, int] | None = None,
    sch_lookup_designator: str | None = None,
    schdoc_name: str | None = None,
    p_des_key: str | None = None,
    n_des_key: str | None = None,
    param_diag: str | None = None,
    ignore_pins: frozenset[str] | None = None,
    allow_pins: frozenset[str] | None = None,
    des_scope_host: int | None = None,
) -> tuple[TerminalSpec, TerminalSpec] | None:
    # ``param_diag`` prefixes missing-parameter errors (logical designator
    # when expanding multi-channel PCB instances); pad-resolution errors keep
    # ``role_diag`` (often the physical instance label).
    # ``des_scope_host``: the host placement a ``*_DES`` side is scoped to
    # when the host is placed several times (see _scope_des_placements);
    # ``None`` keeps every placement of each listed part.
    missing_diag = param_diag or role_diag
    p_net = _ci_get(params, p_net_key)
    n_net = _ci_get(params, n_net_key)
    p_pins = _split_pin_list(_ci_get(params, p_pins_key))
    n_pins = _split_pin_list(_ci_get(params, n_pins_key))
    p_des = (
        _split_pin_list(_ci_get(params, p_des_key)) if p_des_key else None
    )
    n_des = (
        _split_pin_list(_ci_get(params, n_des_key)) if n_des_key else None
    )

    if p_net is None and p_pins is None:
        _append_error_once(
            result, f"{missing_diag}: missing {p_net_key} (or {p_pins_key})",
        )
    if n_net is None and n_pins is None:
        _append_error_once(
            result, f"{missing_diag}: missing {n_net_key} (or {n_pins_key})",
        )
    if p_net is None and p_pins is None or n_net is None and n_pins is None:
        return None

    def _side(
        net: str | None,
        pins: list[str] | None,
        des_list: list[str] | None,
        side: str,
    ) -> tuple[TerminalSpec | None, list[str], int]:
        side_diag = f"{role_diag} {side}-terminal"
        if des_list is not None:
            # No ignore/allow pins here: those are part-wide filters naming
            # pads on the component the directive is authored on, whereas a
            # ``*_DES`` terminal is built from pads on *other* components.
            return _resolve_terminal_multi(
                proj, des_list, net, pins, enabled_layers, side_diag,
                warnings=result.warnings,
                net_remap=net_remap,
                schdoc_name=schdoc_name,
                host_pcb_index=des_scope_host,
                host_sch_lookup=sch_lookup_designator,
            )
        return _resolve_terminal(
            proj, pcb_index, net, pins, enabled_layers, side_diag,
            warnings=result.warnings,
            net_remap=net_remap,
            sch_lookup_designator=sch_lookup_designator,
            schdoc_name=schdoc_name,
            ignore_pins=ignore_pins,
            allow_pins=allow_pins,
        )

    p_spec, p_err, p_tier = _side(p_net, p_pins, p_des, "P")
    n_spec, n_err, n_tier = _side(n_net, n_pins, n_des, "N")
    # Deduped: one directive expanded over several PCB placements resolves the
    # same terminal once per instance, so an unresolvable net would otherwise
    # report identically N times.
    for err in (*p_err, *n_err):
        _append_error_once(result, err)
    if p_spec is None or n_spec is None:
        return None
    if p_err or n_err:
        # A partial pin override yields a spec AND an error. The directive is
        # already failing, so arbitrating a knowingly truncated terminal would
        # only append a second, contradictory complaint about it.
        return None

    p_spec, n_spec = _arbitrate_overlapping_terminals(
        p_spec, n_spec, p_tier, n_tier, role_diag, result,
    )
    if p_spec is None or n_spec is None:
        return None
    return p_spec, n_spec


def _terminal_pin_overlap_key(pin: TerminalPin) -> str:
    """Internal identity for P/N overlap arbitration - never shown to a user.

    Pads on different components with the same pad designator (typical for
    single-pin lab jacks) are distinct. Without ``component_designator``,
    fall back to pad name only - same as the historical same-footprint case.

    The component half is live: a ``PDN_*_DES`` terminal resolves from a
    designator list independent of the host's ``pcb_index``, so P and N
    routinely sit on different components. Do not simplify this back to the
    pad name alone - that reads every single-pin return jack as a short
    against the host's own pin 1. Use :func:`_overlap_pad_names` for anything
    user-visible.
    """
    pad = pin.pad_designator.upper()
    if pin.component_designator:
        return f"{pin.component_designator.upper()}:{pad}"
    return pad


def _overlap_pad_names(spec: TerminalSpec, overlap: set[str]) -> list[str]:
    """Pad designators behind ``overlap``, as the user must type them.

    The arbitration keys are composite ("R5:1"), but PDN_P_PINS / PDN_N_PINS
    match on the bare pad designator ("1"). Printing the key sent users to
    set PDN_P_PINS='R5:1' and get "pin overrides not found: ['R5:1']" back.
    """
    return sorted({
        pin.pad_designator
        for pin in spec.pins
        if _terminal_pin_overlap_key(pin) in overlap
    })


def _arbitrate_overlapping_terminals(
    p_spec: TerminalSpec,
    n_spec: TerminalSpec,
    p_tier: int,
    n_tier: int,
    role_diag: str,
    result: AnnotationResult,
) -> tuple[TerminalSpec | None, TerminalSpec | None]:
    """Drop shared pins from the weaker terminal; error when tiers are equal.

    Ambiguous local-net aliases can make a SERIES P-terminal claim both pads
    of a two-pin part (shorting the series element). Prefer the higher-quality
    match tier; when tiers tie, require explicit ``PDN_*_PINS`` overrides.

    Overlap is keyed by component+pad when ``component_designator`` is set.
    That half is load-bearing: a ``PDN_*_DES`` side resolves from a designator
    list rather than the host's ``pcb_index``, so P and N legitimately sit on
    different components and identical pad names across them are not a short.
    """
    p_keys = {_terminal_pin_overlap_key(pin) for pin in p_spec.pins}
    n_keys = {_terminal_pin_overlap_key(pin) for pin in n_spec.pins}
    overlap = p_keys & n_keys
    if not overlap:
        return p_spec, n_spec

    pad_names = _overlap_pad_names(p_spec, overlap)
    overlap_text = ", ".join(pad_names)

    def _label(spec: TerminalSpec) -> str:
        return spec.requested_net or "?"

    if p_tier < n_tier:
        kept = tuple(
            pin for pin in n_spec.pins
            if _terminal_pin_overlap_key(pin) not in overlap
        )
        if not kept:
            # Error only. Warning first that the pins were "dropped from the
            # N-terminal" and then that the N-terminal is empty and the
            # directive discarded reads as two contradictory lines in the log.
            result.errors.append(
                f"{role_diag}: N-terminal ({_label(n_spec)!r}) would be empty "
                f"after removing pin(s) {overlap_text}, which the P-terminal "
                f"({_label(p_spec)!r}) matched more strongly; set "
                f"PDN_N_PINS to name the pad(s) that belong to N"
            )
            return p_spec, None
        result.warnings.append(
            f"{role_diag}: P and N both matched pin(s) {overlap_text}; "
            f"kept on P ({_label(p_spec)!r}, the stronger match), "
            f"dropped from N ({_label(n_spec)!r})"
        )
        return p_spec, TerminalSpec(
            pins=kept,
            requested_net=n_spec.requested_net,
            resolved_via_local=n_spec.resolved_via_local,
        )

    if n_tier < p_tier:
        kept = tuple(
            pin for pin in p_spec.pins
            if _terminal_pin_overlap_key(pin) not in overlap
        )
        if not kept:
            result.errors.append(
                f"{role_diag}: P-terminal ({_label(p_spec)!r}) would be empty "
                f"after removing pin(s) {overlap_text}, which the N-terminal "
                f"({_label(n_spec)!r}) matched more strongly; set "
                f"PDN_P_PINS to name the pad(s) that belong to P"
            )
            return None, n_spec
        result.warnings.append(
            f"{role_diag}: P and N both matched pin(s) {overlap_text}; "
            f"kept on N ({_label(n_spec)!r}, the stronger match), "
            f"dropped from P ({_label(p_spec)!r})"
        )
        return TerminalSpec(
            pins=kept,
            requested_net=p_spec.requested_net,
            resolved_via_local=p_spec.resolved_via_local,
        ), n_spec

    result.errors.append(
        f"{role_diag}: P and N terminals both resolve to pin(s) "
        f"{overlap_text} with equally strong evidence "
        f"(P={_label(p_spec)!r}, N={_label(n_spec)!r}) - the element would be "
        f"shorted. Set PDN_P_PINS / PDN_N_PINS to the pad designator(s) each "
        f"side owns; an explicit pin list outranks a net-name match."
    )
    return None, None


def _terminal_mode(params: dict[str, str], idx: int | None,
                   role_diag: str, result: AnnotationResult) -> str | None:
    """Decide whether a SOURCE/SINK channel is single-net or two-terminal.

    A single-net channel carries ``PDN_NET`` (or ``PDN_PINS``); a two-terminal
    channel carries ``PDN_P_NET``/``PDN_N_NET`` (or their ``*_PINS`` /
    ``*_DES``). The two are mutually exclusive - see the module docstring.
    Returns ``"single"``, ``"two"``, or ``None`` (a validation error has been
    appended to ``result``).
    """
    net_key = _channel_key("NET", idx)
    pins_key = _channel_key("PINS", idx)
    p_net_key = _channel_key("P_NET", idx)
    n_net_key = _channel_key("N_NET", idx)
    p_pins_key = _channel_key("P_PINS", idx)
    single_set: list[str] = []
    if _ci_get(params, net_key) is not None:
        single_set.append(net_key)
    if _ci_get(params, pins_key) is not None:
        single_set.append(f"{pins_key} (single-net pin override)")
    two_set: list[str] = []
    for suffix in _TWO_TERMINAL_FORM_ORDER:
        key = _channel_key(suffix, idx)
        if _ci_get(params, key) is not None:
            two_set.append(key)
    has_single = bool(single_set)
    has_two = bool(two_set)
    if has_single and has_two:
        single_text = " + ".join(single_set)
        two_text = " + ".join(two_set)
        msg = (
            f"{role_diag}: {single_text} conflicts with {two_text} "
            f"(two-terminal). Use either single-net ({net_key} or "
            f"{pins_key} on a single-net check only) or two-terminal "
            f"({p_net_key} + {n_net_key}, pins {p_pins_key} / "
            f"{_channel_key('N_PINS', idx)}), not both."
        )
        if _ci_get(params, pins_key) is not None:
            msg += f" For a two-terminal check use {p_pins_key}, not {pins_key}."
        _append_error_once(result, msg)
        return None
    if has_single:
        return "single"
    if has_two:
        return "two"
    _append_error_once(
        result,
        f"{role_diag}: no terminal net specified - set {p_net_key} and "
        f"{n_net_key}, or {net_key} for a single-net (point-to-point) check",
    )
    return None


def _note_shared_des_on_multi_instance(
    params: dict[str, str],
    idx: int | None,
    pcb_indices: list[int],
    proj: ExtractedProject,
    role_diag: str,
    result: AnnotationResult,
) -> None:
    """Warn when a multi-placement part's ``*_DES`` names a part placed once.

    On a part placed several times (a repeated sheet), each placement's
    ``*_DES`` terminal is scoped to the copy of the listed part that belongs
    with it - see :func:`_scope_des_placements`. A listed part placed only
    once has no copies to choose between, so every placement shares its pads:
    N elements on one node, carrying N times the current there. That is right
    when every channel really does return through the one connector, and
    wrong when each channel was meant to have its own - so say it once.
    """
    if len(pcb_indices) <= 1:
        return
    for suffix in ("P_DES", "N_DES"):
        key = _channel_key(suffix, idx)
        des_list = _split_pin_list(_ci_get(params, key))
        for des in des_list or ():
            if len(_find_pcb_instances(proj, des)) != 1:
                continue
            _append_warning_once(
                result,
                f"{role_diag}: {key}={des} names a part placed once, so all "
                f"{len(pcb_indices)} placements of "
                f"{role_diag.split(' on ', 1)[-1]} share its pads (their "
                f"currents add there). Intended if every channel returns "
                f"through {des}; otherwise name each channel's own part.",
            )


def _sheet_path_for_scope(
    proj: ExtractedProject, pcb_index: int,
) -> tuple[str, ...]:
    """A placement's position in the sheet hierarchy, for pairing parts.

    The readable sheet path (:func:`_placement_sheet_path`) when the PCB
    carries one, else the ``SOURCEUNIQUEID`` path without its last segment
    (the component itself), so two parts on one sheet instance compare equal.
    """
    path = _placement_sheet_path(proj, pcb_index)
    if path:
        return path
    segs = _source_unique_id_segments(
        proj.pcb_components[pcb_index].source_unique_id or "")
    return tuple(s.upper() for s in segs[:-1])


def _common_prefix_len(a: tuple[str, ...], b: tuple[str, ...]) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _scope_des_placements(
    proj: ExtractedProject,
    des: str,
    placements: list[int],
    host_pcb_index: int,
    host_nets: set[int],
) -> tuple[list[int], str | None]:
    """Pick the placements of ``*_DES`` part ``des`` that go with one host.

    A part on a repeated sheet is placed once per channel, and so may the
    part its ``*_DES`` names (``J3`` → ``J3_SL8M1`` … ``J3_SL8M8``). Each host
    placement must use its own copy, not all of them. In order:

    1. *By net* - the copies with a pad on a net this terminal reaches on the
       host itself (``host_nets``). A channel-local net (a DAC output, a
       per-channel rail) singles out the copy at once.
    2. *By sheet path* - among those left, the copies sharing the longest run
       of the host's sheet path from the top (``SL8M3/VDAC1B`` pairs with
       ``SL8M3``, not ``SL8M5``).

    Returns ``(placements, error)``; ``error`` is set, and the list empty,
    when no copy can be told apart from the others.
    """
    if len(placements) <= 1:
        return list(placements), None
    cands = list(placements)
    if host_nets:
        pads_by = _pads_by_component_all(proj)
        on_net = [
            ix for ix in cands
            if any(p.net_index in host_nets for p in pads_by.get(ix, ()))
        ]
        if len(on_net) == 1:
            return on_net, None
        if on_net:
            cands = on_net
    host_path = _sheet_path_for_scope(proj, host_pcb_index)
    scored = [
        (_common_prefix_len(_sheet_path_for_scope(proj, ix), host_path), ix)
        for ix in cands
    ]
    best = max(score for score, _ix in scored)
    if best > 0:
        chosen = [ix for score, ix in scored if score == best]
        if len(chosen) == 1:
            return chosen, None
        cands = chosen
    host = proj.pcb_components[host_pcb_index].designator
    names = ", ".join(proj.pcb_components[ix].designator for ix in cands)
    return [], (
        f"{des} is placed {len(placements)} times and {len(cands)} of them "
        f"({names}) fit {host} equally well - none is singled out by a pad "
        f"on this terminal's net or by sharing {host}'s sheet. Name the "
        f"part's copy per channel (a PDN[<sheet>]_ override), or use the "
        f"host's own pins"
    )


def _resolve_single_terminal(
    proj: ExtractedProject,
    pcb_index: int,
    params: dict[str, str],
    net_key: str,
    pins_key: str,
    enabled_layers: list[int],
    role_diag: str,
    result: AnnotationResult,
    net_remap: dict[int, int] | None = None,
    sch_lookup_designator: str | None = None,
    schdoc_name: str | None = None,
    ignore_pins: frozenset[str] | None = None,
    allow_pins: frozenset[str] | None = None,
) -> TerminalSpec | None:
    """Resolve the single PCB terminal of a single-net SOURCE/SINK directive.

    The directive's other terminal is an ideal 0 Ω return (see the module
    docstring), so only this one lands on copper. Returns the
    :class:`TerminalSpec`, or ``None`` if resolution failed (errors appended
    to ``result``).
    """
    net = _ci_get(params, net_key)
    pins = _split_pin_list(_ci_get(params, pins_key))
    spec, errs, _tier = _resolve_terminal(
        proj, pcb_index, net, pins, enabled_layers,
        f"{role_diag} terminal", warnings=result.warnings, net_remap=net_remap,
        sch_lookup_designator=sch_lookup_designator,
        schdoc_name=schdoc_name,
        ignore_pins=ignore_pins,
        allow_pins=allow_pins,
    )
    for err in errs:
        _append_error_once(result, err)
    return spec


def _has_single_net_params(params: dict[str, str],
                           indices: list[int | None] | None = None) -> bool:
    """True if any ``PDN[n]_NET`` / ``PDN[n]_PINS`` parameter is present.

    Used to reject ``PDN_NET`` on SERIES / REGULATOR - single-net mode is
    SOURCE/SINK only. When ``indices`` is given, only those channels are
    considered, so a single-net SOURCE/SINK channel on a mixed-role part does
    not trip the check for that part's SERIES / REGULATOR channels."""
    wanted = None if indices is None else set(indices)
    for k, v in params.items():
        m = _INDEXED_KEY_RE.match(k.strip())
        if not (m and m.group(2).upper() in ("NET", "PINS")
                and v is not None and str(v).strip()):
            continue
        if wanted is not None:
            idx = int(m.group(1)) if m.group(1) else None
            if idx not in wanted:
                continue
        return True
    return False


def _parse_source(comp, proj, enabled_layers, result,
                  net_remap=None, supply_map=None, only_indices=None,
                  series_graph=None):
    # ``only_indices`` (from the per-channel role dispatcher) restricts this
    # parser to the channels whose effective role is SOURCE; when ``None`` the
    # whole part is SOURCE and channels are discovered here.
    discovery = _discovery_pdn_params(comp, proj)
    if only_indices is not None:
        indices = list(only_indices)
    else:
        indices = _discover_channel_indices(discovery, "V")
        if not indices:
            _append_error_once(
                result,
                f"SOURCE on {comp.lookup_designator}: missing PDN_V "
                f"(or PDN<n>_V for an indexed channel)",
            )
            return []
    pcb_indices = _pcb_indices_for_source(comp, proj)
    if not pcb_indices:
        result.errors.append(
            f"SOURCE on {comp.designator}: component {comp.designator!r} "
            f"is not placed on the PCB"
        )
        return []
    if len(pcb_indices) > 1:
        names = ", ".join(proj.pcb_components[i].designator for i in pcb_indices)
        result.warnings.append(
            f"SOURCE on {comp.designator}: expanding to "
            f"{len(pcb_indices)} multi-channel PCB instances ({names})"
        )
    specs: list[SourceSpec] = []
    sibling_indices = _find_pcb_instances(proj, comp.lookup_designator)
    multi = len(sibling_indices) > 1
    logical = comp.lookup_designator
    # Hoisted: a linear scan of every schematic component, independent of
    # channel and placement. The cheap filters stay per-instance below.
    sch_ignored = _sch_ignored_pins(
        proj, comp.lookup_designator, comp.schdoc_name,
    )
    for idx in indices:
        role_diag = f"SOURCE on {_channel_label(logical, idx)}"
        # Judged against every placement of the logical part, not against
        # ``pcb_indices``: a sheet-bound directive is pre-split into one
        # source per placement, so the local list no longer shows the fan-out.
        _note_shared_des_on_multi_instance(
            _materialize_channel_params(comp.parameters, idx, "SOURCE"),
            idx, sibling_indices, proj, role_diag, result,
        )
        for pcb_idx in pcb_indices:
            params = _materialize_channel_params(
                _instance_pdn_params(comp, proj, pcb_idx, result=result),
                idx, "SOURCE",
            )
            ignore_pins = _ignore_pins_for_channel(params, idx, sch_ignored)
            allow_pins = _allow_pins_for_part(params)
            pcb_des = proj.pcb_components[pcb_idx].designator
            inst_diag = (
                f"SOURCE on {_channel_label(pcb_des, idx)}"
                if multi else role_diag
            )
            # Shared missing/invalid values: report on the logical designator
            # once instead of once per expanded PCB instance.
            value_diag = role_diag if multi else inst_diag
            v = _require_value(params, _channel_key("V", idx), value_diag, result)
            if v is None:
                continue
            v_range = _optional_voltage_range(
                params, idx, v, value_diag, result)
            if v_range is None:
                continue
            mode = _terminal_mode(params, idx, value_diag, result)
            if mode is None:
                continue
            if mode == "single":
                p = _resolve_single_terminal(
                    proj, pcb_idx, params,
                    _channel_key("NET", idx), _channel_key("PINS", idx),
                    enabled_layers, inst_diag, result,
                    net_remap=net_remap,
                    sch_lookup_designator=comp.lookup_designator,
                    schdoc_name=comp.schdoc_name,
                    ignore_pins=ignore_pins,
                    allow_pins=allow_pins,
                )
                if p is None:
                    continue
                sense = _resolve_remote_sense(
                    proj, params, idx, p, None, enabled_layers, inst_diag,
                    result, net_remap=net_remap, schdoc_name=comp.schdoc_name)
                if sense is None:
                    continue
                specs.append(SourceSpec(
                    designator=pcb_des, schdoc_name=comp.schdoc_name,
                    voltage=v, p=p, n=None, channel_index=idx,
                    sense_p=sense[0], sense_n=sense[1],
                    v_min=v_range[0], v_max=v_range[1],
                ))
                continue
            pair = _resolve_two_terminal(
                proj, pcb_idx, params,
                _channel_key("P_NET", idx), _channel_key("N_NET", idx),
                _channel_key("P_PINS", idx), _channel_key("N_PINS", idx),
                enabled_layers, inst_diag, result,
                net_remap=net_remap,
                sch_lookup_designator=comp.lookup_designator,
                schdoc_name=comp.schdoc_name,
                p_des_key=_channel_key("P_DES", idx),
                n_des_key=_channel_key("N_DES", idx),
                param_diag=value_diag,
                ignore_pins=ignore_pins,
                allow_pins=allow_pins,
                des_scope_host=pcb_idx if multi else None,
            )
            if pair is None:
                continue
            sense = _resolve_remote_sense(
                proj, params, idx, pair[0], pair[1], enabled_layers,
                inst_diag, result, net_remap=net_remap,
                schdoc_name=comp.schdoc_name)
            if sense is None:
                continue
            specs.append(SourceSpec(
                designator=pcb_des, schdoc_name=comp.schdoc_name,
                voltage=v, p=pair[0], n=pair[1], channel_index=idx,
                sense_p=sense[0], sense_n=sense[1],
                v_min=v_range[0], v_max=v_range[1],
            ))
    return specs


def _parse_sink(comp, proj, enabled_layers, result,
                net_remap=None, supply_map=None, only_indices=None,
                series_graph=None):
    # ``only_indices`` restricts this parser to the part's SINK-role channels;
    # see _parse_source.
    discovery = _discovery_pdn_params(comp, proj)
    if only_indices is not None:
        indices = list(only_indices)
    else:
        indices = _discover_channel_indices(discovery, "I")
        if not indices:
            _append_error_once(
                result,
                f"SINK on {comp.lookup_designator}: missing PDN_I "
                f"(or PDN<n>_I for an indexed channel)",
            )
            return []
    pcb_indices = _pcb_indices_for_source(comp, proj)
    if not pcb_indices:
        result.errors.append(
            f"SINK on {comp.designator}: component {comp.designator!r} "
            f"is not placed on the PCB"
        )
        return []
    if len(pcb_indices) > 1:
        names = ", ".join(proj.pcb_components[i].designator for i in pcb_indices)
        result.warnings.append(
            f"SINK on {comp.designator}: expanding to "
            f"{len(pcb_indices)} multi-channel PCB instances ({names})"
        )
    specs: list[SinkSpec] = []
    sibling_indices = _find_pcb_instances(proj, comp.lookup_designator)
    multi = len(sibling_indices) > 1
    logical = comp.lookup_designator
    # Hoisted: a linear scan of every schematic component, independent of
    # channel and placement. The cheap filters stay per-instance below.
    sch_ignored = _sch_ignored_pins(
        proj, comp.lookup_designator, comp.schdoc_name,
    )
    for idx in indices:
        role_diag = f"SINK on {_channel_label(logical, idx)}"
        # See _parse_source: judged against every placement of the logical
        # part, not against the pre-split ``pcb_indices``.
        _note_shared_des_on_multi_instance(
            _materialize_channel_params(comp.parameters, idx, "SINK"),
            idx, sibling_indices, proj, role_diag, result,
        )
        for pcb_idx in pcb_indices:
            params = _materialize_channel_params(
                _instance_pdn_params(comp, proj, pcb_idx, result=result),
                idx, "SINK",
            )
            ignore_pins = _ignore_pins_for_channel(params, idx, sch_ignored)
            allow_pins = _allow_pins_for_part(params)
            pcb_des = proj.pcb_components[pcb_idx].designator
            inst_diag = (
                f"SINK on {_channel_label(pcb_des, idx)}"
                if multi else role_diag
            )
            value_diag = role_diag if multi else inst_diag
            i = _require_value(params, _channel_key("I", idx), value_diag, result)
            if i is None:
                continue
            mode = _terminal_mode(params, idx, value_diag, result)
            if mode is None:
                continue
            # Sizes, like every voltage limit: a -15 V load that needs at
            # least 14.5 V says PDN_MIN_V = 14.5.
            limits = [
                _optional_limit(params, _channel_key(suffix, idx),
                                value_diag, result, positive=True)
                for suffix in ("MIN_V", "MAX_V")
            ]
            if not all(ok for ok, _v in limits):
                continue
            min_v, max_v = (val for _ok, val in limits)
            if min_v is not None and max_v is not None and max_v < min_v:
                _append_error_once(
                    result,
                    f"{value_diag}: {_channel_key('MAX_V', idx)} "
                    f"({max_v:g} V) is below {_channel_key('MIN_V', idx)} "
                    f"({min_v:g} V)")
                max_v = None
            # Per-part package pin-to-pin resistance. Optional; unset keeps
            # the global default (fypa.altium.loader.COUPLING_RESISTANCE_OHM).
            pin_r = _optional_value(
                params, _channel_key("PIN_R", idx), value_diag, result,
            )
            if mode == "single":
                p = _resolve_single_terminal(
                    proj, pcb_idx, params,
                    _channel_key("NET", idx), _channel_key("PINS", idx),
                    enabled_layers, inst_diag, result,
                    net_remap=net_remap,
                    sch_lookup_designator=comp.lookup_designator,
                    schdoc_name=comp.schdoc_name,
                    ignore_pins=ignore_pins,
                    allow_pins=allow_pins,
                )
                if p is None:
                    continue
                specs.append(SinkSpec(
                    designator=pcb_des, schdoc_name=comp.schdoc_name,
                    current=i, p=p, n=None, channel_index=idx,
                    min_voltage=min_v, max_voltage=max_v,
                    pin_coupling_ohm=pin_r,
                ))
                continue
            pair = _resolve_two_terminal(
                proj, pcb_idx, params,
                _channel_key("P_NET", idx), _channel_key("N_NET", idx),
                _channel_key("P_PINS", idx), _channel_key("N_PINS", idx),
                enabled_layers, inst_diag, result,
                net_remap=net_remap,
                sch_lookup_designator=comp.lookup_designator,
                schdoc_name=comp.schdoc_name,
                p_des_key=_channel_key("P_DES", idx),
                n_des_key=_channel_key("N_DES", idx),
                param_diag=value_diag,
                ignore_pins=ignore_pins,
                allow_pins=allow_pins,
                des_scope_host=pcb_idx if multi else None,
            )
            if pair is None:
                continue
            specs.append(SinkSpec(
                designator=pcb_des, schdoc_name=comp.schdoc_name,
                current=i, p=pair[0], n=pair[1], channel_index=idx,
                min_voltage=min_v, max_voltage=max_v,
                pin_coupling_ohm=pin_r,
            ))
    return specs


def _parse_two_terminal(comp, proj, enabled_layers, result,
                        net_remap=None, supply_map=None, only_indices=None,
                        series_graph=None, *, role_raw, spec_factory,
                        value_suffix="R", value_rule=None):
    """Shared parser for the two-terminal roles (SERIES, PATH, FREEWHEEL).

    They differ only in the role label used in diagnostics, in the value
    parameter (``R``; ``DUTY`` for a FREEWHEEL) and in the spec each channel
    produces, so *spec_factory* builds the spec from the resolved terminals,
    the channel's ``value`` and its parameters. *value_rule* returns why a
    value is out of range (``None`` when it is fine); the default asks for a
    positive resistance. Keeping one body is the point: the pin filters,
    auto-inference and multi-channel diagnostics below were duplicated once
    already.
    """
    if value_rule is None:
        def value_rule(v):
            return None if v > 0 else "must be positive"
    role_diag_base = f"{role_raw} on {comp.designator}"
    discovery = _discovery_pdn_params(comp, proj)
    if _has_single_net_params(discovery, only_indices):
        result.errors.append(
            f"{role_diag_base}: PDN_NET is only valid on SOURCE/SINK - a "
            f"SERIES directive bridges two nets, use PDN_P_NET and PDN_N_NET"
        )
        return []
    if only_indices is not None:
        indices = list(only_indices)
    else:
        indices = _discover_channel_indices(discovery, value_suffix)
        if not indices:
            _append_error_once(
                result,
                f"{role_raw} on {comp.lookup_designator}: missing "
                f"PDN_{value_suffix} (or PDN<n>_{value_suffix} for an indexed "
                f"channel)",
            )
            return []

    pcb_indices = _pcb_indices_for_source(comp, proj)
    if not pcb_indices:
        result.errors.append(
            f"{role_diag_base}: component {comp.designator!r} is not placed "
            f"on the PCB"
        )
        return []
    if len(pcb_indices) > 1:
        names = ", ".join(proj.pcb_components[i].designator for i in pcb_indices)
        result.warnings.append(
            f"{role_raw} on {comp.designator}: expanding to "
            f"{len(pcb_indices)} multi-channel PCB instances ({names})"
        )

    specs: list = []
    multi = _sibling_pcb_count(proj, comp.lookup_designator) > 1
    logical = comp.lookup_designator
    # Hoisted: a linear scan of every schematic component, independent of
    # channel and placement. The cheap filters stay per-instance below.
    sch_ignored = _sch_ignored_pins(
        proj, comp.lookup_designator, comp.schdoc_name,
    )
    for idx in indices:
        role_diag = f"{role_raw} on {_channel_label(logical, idx)}"
        for pcb_idx in pcb_indices:
            params = _materialize_channel_params(
                _instance_pdn_params(comp, proj, pcb_idx, result=result),
                idx, role_raw,
            )
            ignore_pins = _ignore_pins_for_channel(params, idx, sch_ignored)
            allow_pins = _allow_pins_for_part(params)
            pcb_des = proj.pcb_components[pcb_idx].designator
            inst_diag = (
                f"{role_raw} on {_channel_label(pcb_des, idx)}"
                if multi else role_diag
            )
            value_diag = role_diag if multi else inst_diag
            r = _require_value(
                params, _channel_key(value_suffix, idx), value_diag, result,
            )
            if r is None:
                continue
            why = value_rule(r)
            if why is not None:
                _append_error_once(
                    result,
                    f"{value_diag}: {_channel_key(value_suffix, idx)} {why}, "
                    f"got {r}",
                )
                continue
            given = any(
                _ci_get(params, _channel_key(k, idx)) is not None
                for k in ("P_NET", "N_NET", "P_PINS", "N_PINS")
            )
            resolve_params = dict(params)
            if not given:
                if len(indices) > 1:
                    _append_error_once(
                        result,
                        f"{value_diag}: multi-channel SERIES requires explicit "
                        f"{_channel_key('P_NET', idx)} / {_channel_key('N_NET', idx)} "
                        f"or {_channel_key('P_PINS', idx)} / "
                        f"{_channel_key('N_PINS', idx)} per channel",
                    )
                    continue
                inferred = _autoinfer_2pin_nets(proj, pcb_idx)
                if inferred is None:
                    reason = _autoinfer_failure_reason(proj, pcb_idx)
                    result.errors.append(
                        f"{inst_diag}: {_channel_key('P_NET', idx)} and "
                        f"{_channel_key('N_NET', idx)} are required "
                        f"({reason}, so the two nets cannot be auto-inferred) - "
                        f"set them explicitly (or use "
                        f"{_channel_key('P_PINS', idx)} / "
                        f"{_channel_key('N_PINS', idx)})"
                    )
                    continue
                resolve_params[_channel_key("P_NET", idx)] = inferred[0]
                resolve_params[_channel_key("N_NET", idx)] = inferred[1]
                result.warnings.append(
                    f"{inst_diag}: auto-inferred "
                    f"{_channel_key('P_NET', idx)}={inferred[0]!r}, "
                    f"{_channel_key('N_NET', idx)}={inferred[1]!r} "
                    f"from 2-pin connectivity"
                )
            pair = _resolve_two_terminal(
                proj, pcb_idx, resolve_params,
                _channel_key("P_NET", idx), _channel_key("N_NET", idx),
                _channel_key("P_PINS", idx), _channel_key("N_PINS", idx),
                enabled_layers, inst_diag, result,
                net_remap=net_remap,
                sch_lookup_designator=comp.lookup_designator,
                schdoc_name=comp.schdoc_name,
                param_diag=value_diag,
                ignore_pins=ignore_pins,
                allow_pins=allow_pins,
            )
            if pair is None:
                continue
            specs.append(spec_factory(
                designator=pcb_des, schdoc_name=comp.schdoc_name,
                value=r, p=pair[0], n=pair[1], channel_index=idx,
                params=params, result=result, diag=value_diag,
            ))
    return specs


def _resistor_spec_factory(*, params, value, result, diag, **kw):
    vf_key = _channel_key("VF", kw.get("channel_index"))
    vf = None
    if _ci_get(params, vf_key) is not None:
        parsed = _optional_value(params, vf_key, diag, result)
        if parsed is not None and parsed > 0:
            vf = parsed
    curve = _vf_curve(params, _channel_key("VF_CURVE", kw.get("channel_index")), diag,
                      result) if vf is not None else None
    return ResistorSpec(resistance=value, forward_v=vf, vf_curve=curve, **kw)


def _vf_curve(params, key: str, diag: str,
              result: AnnotationResult) -> tuple[tuple[float, float], ...] | None:
    """A diode's Vf-vs-If curve, "amps:volts;amps:volts...", two points at least."""
    raw = _ci_get(params, key)
    if raw is None:
        return None
    try:
        read = [(float(i), float(v)) for i, v in
                (p.split(":") for p in str(raw).split(";") if p.strip())]
    except ValueError:
        read = []
    by_current: dict[float, float] = {}
    for i, v in read:
        by_current.setdefault(i, v)
    pts = tuple(sorted(by_current.items()))
    if len(pts) < 2 or any(i <= 0 for i, _ in pts):
        _append_error_once(result, f"{diag}: {key}={raw!r} - expected two or more "
                                   "amps:volts points with positive, distinct currents")
        return None
    return pts


def _path_spec_factory(*, params, value, channel_index, result, diag, **kw):
    smps_host_raw = _ci_get(params, _channel_key("SMPS_HOST", channel_index))
    return PathSpec(
        resistance=value,
        channel_index=channel_index,
        smps_host=smps_host_raw.strip() if smps_host_raw else None,
        **kw,
    )


def _freewheel_spec_factory(*, params, value, channel_index, result, diag,
                            **kw):
    smps_host_raw = _ci_get(params, _channel_key("SMPS_HOST", channel_index))
    r_key = _channel_key("R", channel_index)
    r = 0.0
    if _ci_get(params, r_key) is not None:
        parsed = _optional_value(params, r_key, diag, result)
        if parsed is not None and parsed > 0:
            r = parsed
    return FreewheelSpec(
        duty=value,
        resistance=r,
        channel_index=channel_index,
        smps_host=smps_host_raw.strip() if smps_host_raw else None,
        **kw,
    )


def _parse_freewheel(comp, proj, enabled_layers, result,
                     net_remap=None, supply_map=None, only_indices=None,
                     series_graph=None, **_kw):
    """Parse ``PDN_ROLE=FREEWHEEL`` channels - a non-synchronous buck's
    freewheel diode (anode = P, cathode = N, ``PDN_DUTY`` = Vout / Vin)."""
    return _parse_two_terminal(
        comp, proj, enabled_layers, result,
        net_remap=net_remap, supply_map=supply_map,
        only_indices=only_indices, series_graph=series_graph,
        role_raw="FREEWHEEL", spec_factory=_freewheel_spec_factory,
        value_suffix="DUTY",
        value_rule=lambda d: None if 0.0 < d < 1.0 else "must be between 0 and 1",
    )


def _parse_resistance(comp, proj, enabled_layers, result,
                      net_remap=None, supply_map=None, only_indices=None,
                      series_graph=None):
    # This parser only ever handles SERIES-role channels (part-wide or a
    # PDN<n>_ROLE=SERIES override), so the role for diagnostics is always
    # SERIES regardless of the part-wide PDN_ROLE.
    return _parse_two_terminal(
        comp, proj, enabled_layers, result,
        net_remap=net_remap, supply_map=supply_map,
        only_indices=only_indices, series_graph=series_graph,
        role_raw="SERIES", spec_factory=_resistor_spec_factory,
    )



def _expanded_supply_net_names(
    proj: ExtractedProject,
    local_name: str,
    pcb_index: int,
) -> tuple[str, ...]:
    """PCB / local labels for a supply net on one placement.

    Starts from :meth:`InstanceLocalNetResolver.expand_net_names`, then adds a
    channel-suffixed candidate (``LX`` + designator ``U1.2`` → ``LX.2``) when
    that net exists on the PCB - needed when the compiled netlist is missing
    and pin-driven expansion cannot run.
    """
    if not local_name or not str(local_name).strip():
        return ()
    local_u = local_name.strip().upper()
    names: list[str] = list(
        _instance_resolver(proj).expand_net_names(local_u, pcb_index=pcb_index),
    )
    pcb = proj.pcb_components[pcb_index]
    suffix = _channel_suffix_from_pcb_designator(pcb.designator)
    if suffix:
        slotted = f"{local_u}.{suffix}"
        if _net_indices_by_name(proj, slotted) and slotted not in names:
            names.append(slotted)
    # Prefer instance-specific labels when present so multi-channel locals
    # (shared ``LX``) do not collapse to one ambiguous supply-map key.
    preferred = tuple(n for n in names if n != local_u)
    if preferred:
        return preferred
    return (local_u,)


def _primary_supply_net_name(
    proj: ExtractedProject,
    local_name: str,
    pcb_index: int,
) -> str | None:
    """One canonical label per placement (avoids alias cross-products)."""
    names = _expanded_supply_net_names(proj, local_name, pcb_index)
    if not names:
        return None
    local_u = local_name.strip().upper()
    suffix = _channel_suffix_from_pcb_designator(
        proj.pcb_components[pcb_index].designator,
    )
    if suffix:
        slotted = f"{local_u}.{suffix}"
        if slotted in names:
            return slotted
    return names[0]


def _supply_net_lookup_aliases(
    proj: ExtractedProject | None,
    local_name: str | None,
    pcb_index: int | None,
) -> tuple[str, ...]:
    """Net names to try for Vin lookup (instance expansions, then bare label)."""
    if local_name is None or not str(local_name).strip():
        return ()
    raw = local_name.strip().upper()
    if proj is None or pcb_index is None:
        return (raw,)
    seen: list[str] = []
    for name in _expanded_supply_net_names(proj, raw, pcb_index):
        if name not in seen:
            seen.append(name)
    if raw not in seen:
        seen.append(raw)
    return tuple(seen)


def _iter_series_supply_flow_edges(
    parameter_sources: list[PdnParameterSource],
    proj: ExtractedProject,
) -> Iterator[tuple[bool, str, str]]:
    """SERIES supply-flow edges as ``(directed, net_a, net_b)``.

    Explicit ``P_NET``/``N_NET`` yield directed ``(True, upstream_P, downstream_N)``.
    Single-channel 2-pin autoinfer (pad order is not power-flow) yields
    undirected ``(False, net_a, net_b)`` so voltage can copy either way.
    Each side is expanded to one primary instance label (no alias cross-product).
    """
    for comp in parameter_sources:
        indices = _series_channel_indices(comp)
        if not indices:
            continue
        pcb_indices = _pcb_indices_for_source(comp, proj)
        if not pcb_indices:
            # Unplaced / DNI SERIES must not invent global Vin edges.
            continue
        for idx in indices:
            explicit = (
                _ci_get(comp.parameters, _channel_key("P_NET", idx)) is not None
                and _ci_get(comp.parameters, _channel_key("N_NET", idx)) is not None
            )
            for pcb_idx in pcb_indices:
                pair = _resolve_series_channel_nets(
                    comp, proj, idx, pcb_idx, indices,
                )
                if pair is None:
                    continue
                a = _primary_supply_net_name(proj, pair[0], pcb_idx)
                b = _primary_supply_net_name(proj, pair[1], pcb_idx)
                if a is None or b is None or a == b:
                    continue
                yield explicit, a, b


def _propagate_series_supply_voltages(
    supply_map: dict[str, float],
    parameter_sources: list[PdnParameterSource],
    proj: ExtractedProject,
) -> None:
    """Copy unique voltages along SERIES edges until fixpoint (in-place).

    Directed edges copy P→N. Undirected autoinfer edges copy whichever side
    already has a unique voltage onto the other (pad order is not power-flow).
    Multi-hop chains resolve regardless of SERIES directive order. Conflicting
    directed voltages on one downstream net are dropped (ambiguous).
    """
    edges = list(_iter_series_supply_flow_edges(parameter_sources, proj))
    if not edges:
        return
    ambiguous: set[str] = set()
    changed = True
    while changed:
        changed = False
        for directed, a, b in edges:
            if directed:
                up, dn = a, b
                if dn in ambiguous:
                    continue
                v = supply_map.get(up)
                if v is None:
                    continue
                existing = supply_map.get(dn)
                if existing is None:
                    supply_map[dn] = v
                    changed = True
                elif existing != v:
                    supply_map.pop(dn, None)
                    ambiguous.add(dn)
                    changed = True
            else:
                if a in ambiguous or b in ambiguous:
                    continue
                va = supply_map.get(a)
                vb = supply_map.get(b)
                if va is not None and vb is None:
                    supply_map[b] = va
                    changed = True
                elif vb is not None and va is None:
                    supply_map[a] = vb
                    changed = True


def _collect_supply_voltages_by_net(
    parameter_sources: list[PdnParameterSource],
    proj: ExtractedProject,
    net_remap: dict[int, int] | None = None,
) -> tuple[dict[str, float], frozenset[str]]:
    """Map canonical supply net names to nominal voltages from SOURCE /
    REGULATOR schematic parameters (before pad resolution).

    Names are canonicalised with :func:`_canonical_supply_net_name` so this map,
    :func:`_collect_series_upstream_map`, and the ``IN_P_NET`` a regulator is
    looked up by are all keyed the same way. Without that, any design the
    loader's net-merge pre-pass renamed a rail in would find no Vin at all.

    When placements exist, each instance expands local OUT / P net names
    (e.g. ``LX`` → ``LX.2``) so multi-channel regulators with different
    ``PDN_V`` do not collide on the shared child-sheet label. Unique voltages
    then propagate along SERIES edges to fixpoint.

    Returns ``(supply_map, declared_supply_names)``.
    """
    raw: dict[str, set[float]] = {}

    def _register(
        net: str | None, voltage: float, pcb_indices: list[int],
    ) -> None:
        if net is None or not str(net).strip():
            return
        # One placement per repeated-sheet instance; each may canonicalise
        # differently, and the declared voltage holds for all of them.
        keys = {
            _canonical_supply_net_name(proj, net, net_remap, pcb_index=i)
            for i in pcb_indices
        } or {_canonical_supply_net_name(proj, net, net_remap)}
        for key in keys:
            raw.setdefault(key, set()).add(float(voltage))

    def _register_local(comp: PdnParameterSource, local_net: str | None,
                        voltage: float) -> None:
        if local_net is None or not str(local_net).strip():
            return
        pcb_indices = _pcb_indices_for_source(comp, proj)
        if not pcb_indices:
            _register(local_net, voltage, [])
            return
        for pcb_idx in pcb_indices:
            for name in _expanded_supply_net_names(proj, local_net, pcb_idx):
                _register(name, voltage, [pcb_idx])

    for comp in parameter_sources:
        part_role = _part_role_default(comp.parameters)
        # Both SOURCE and REGULATOR carry PDN<n>_V; switch on each channel's
        # effective role so a SOURCE (or REGULATOR) channel on a mixed-role
        # part still contributes its nominal rail voltage. Template inheritance
        # goes through :func:`_resolve_channel_roles` + materialize; the
        # per-placement net expansion is `_register_local`'s job, so it works
        # out its own placements rather than taking a list from here.
        scratch = AnnotationResult()
        grouped = _resolve_channel_roles(
            comp.parameters, part_role, comp.designator, scratch,
            report_errors=False,
        )
        for role in ("SOURCE", "REGULATOR"):
            for idx in grouped.get(role, []):
                params = _materialize_channel_params(comp.parameters, idx, role)
                v_raw = _ci_get(params, _channel_key("V", idx))
                if v_raw is None or not str(v_raw).strip():
                    continue
                try:
                    v = parse_si_value(v_raw)
                except ValueError:
                    continue
                if role == "SOURCE":
                    p_net = _ci_get(params, _channel_key("P_NET", idx))
                    single_net = _ci_get(params, _channel_key("NET", idx))
                    _register_local(comp, p_net or single_net, v)
                else:  # REGULATOR
                    out_net = _ci_get(params, _channel_key("OUT_P_NET", idx))
                    _register_local(comp, out_net, v)
    out: dict[str, float] = {}
    for net, voltages in raw.items():
        if len(voltages) == 1:
            out[net] = next(iter(voltages))
    declared: frozenset[str] = frozenset()
    if proj is not None:
        declared = frozenset(out.keys())
        _propagate_series_supply_voltages(out, parameter_sources, proj)
    return out, declared


def _canonical_supply_net_name(
    proj: ExtractedProject,
    net_name: str,
    net_remap: dict[int, int] | None = None,
    pcb_index: int | None = None,
) -> str:
    """Upper-case supply net label, remapped to its merge canonical.

    A repeated (multi-channel) sheet shares one net *name* across several
    distinct net indices - see :func:`_net_indices_by_name` - so the label alone
    cannot pick a channel and taking the first index would key the Vin graph off
    whichever instance happens to come first in ``proj.nets``. When
    ``pcb_index`` is given the candidates are scoped to that placement with
    :meth:`InstanceLocalNetResolver.expand_net_names`, matching
    :func:`_union_series_bridge_net_indices`.

    If the surviving candidates still disagree on a canonical name the label is
    returned unchanged: a name-keyed graph cannot express a per-instance split,
    and leaving the label alone at least keeps both sides of the lookup
    consistent.
    """
    key = net_name.strip().upper()
    if not net_remap:
        # No merge happened, so the canonical name is the label itself. Skips
        # the index lookup on the overwhelmingly common path.
        return key
    if pcb_index is None:
        names: tuple[str, ...] = (key,)
    else:
        names = _instance_resolver(proj).expand_net_names(
            key, pcb_index=pcb_index,
        )
    indices: list[int] = []
    for name in names:
        indices.extend(_net_indices_by_name(proj, name))
    if not indices:
        return key
    canonical = {
        proj.nets[net_remap.get(i, i)].name.upper() for i in indices
    }
    if len(canonical) != 1:
        return key
    return next(iter(canonical))


@dataclass(frozen=True)
class _SeriesVinGraph:
    """SERIES power-flow graph used to infer an SMPS input voltage.

    ``upstream`` holds directed ``downstream N_NET → upstream P_NET`` edges from
    channels that state a P/N order. ``undirected`` holds auto-inferred 2-pin
    links, whose P/N order comes from raw pad order and so cannot say which side
    is upstream; the walk crosses one only when the step is unambiguous.
    ``ambiguous`` lists downstream nets two SERIES channels claim different
    upstream nets for.
    """

    upstream: dict[str, str] = field(default_factory=dict)
    undirected: dict[str, frozenset[str]] = field(default_factory=dict)
    ambiguous: frozenset[str] = frozenset()


def _collect_series_upstream_map(
    parameter_sources: list[PdnParameterSource],
    proj: ExtractedProject,
    net_remap: dict[int, int] | None = None,
    skip_designators: set[str] | None = None,
) -> _SeriesVinGraph:
    """Build the SERIES power-flow graph for nominal Vin lookup.

    Channels come from the same :func:`_iter_series_bridge_pairs` composition
    the bridge-union path uses, so per-channel ``PDN<n>_ROLE`` overrides, the
    ``PDN<n>_P_PINS`` / ``PDN<n>_N_PINS`` pin form, and repeated-sheet
    placements are all handled in one place.

    Unlike the undirected bridge union, direction is preserved: sense paths that
    undirectedly join unrelated rails via GND must not collapse Vin inference.

    ``skip_designators`` mirrors :func:`parse_annotations` - a SERIES element the
    loader's net-merge pre-pass absorbed has both ends on one net now, and
    registering it would contradict the real edge on that rail.
    """
    upstream: dict[str, str] = {}
    undirected: dict[str, set[str]] = {}
    ambiguous: set[str] = set()
    skip = {d.upper() for d in (skip_designators or ())}

    def _register_directed(downstream: str, upstream_net: str) -> None:
        if downstream in ambiguous:
            return
        prev = upstream.get(downstream)
        if prev is not None:
            if prev != upstream_net:
                ambiguous.add(downstream)
                upstream.pop(downstream, None)
            return
        upstream[downstream] = upstream_net

    sources = [
        comp for comp in parameter_sources
        if comp.designator.upper() not in skip
    ]
    for pcb_idx, p_net, n_net, directed in _iter_series_bridge_pairs(
        sources, proj,
    ):
        up = _canonical_supply_net_name(proj, p_net, net_remap, pcb_index=pcb_idx)
        dn = _canonical_supply_net_name(proj, n_net, net_remap, pcb_index=pcb_idx)
        if up == dn:
            # Both ends collapsed onto one net (a merged short, or an element
            # annotated across a single net). A self-edge carries no power-flow
            # information and would falsely conflict with the rail's real edge.
            continue
        if directed:
            _register_directed(dn, up)
        else:
            undirected.setdefault(dn, set()).add(up)
            undirected.setdefault(up, set()).add(dn)

    return _SeriesVinGraph(
        upstream=upstream,
        undirected={k: frozenset(v) for k, v in undirected.items()},
        ambiguous=frozenset(ambiguous),
    )


# Depth cap on the SERIES walk. A real Vin chain is a handful of elements
# (fuse, ORing FET, filter, sense resistor); anything longer is far more likely
# to be a sense/bleed path stitched into a chain than a power path.
_SERIES_VIN_MAX_HOPS: int = 8

def _lookup_inferred_vin(
    in_p_net: str | None,
    supply_map: dict[str, float],
    graph: _SeriesVinGraph | None = None,
) -> tuple[float | None, str | None, int]:
    """Nominal Vin from an upstream SOURCE / REGULATOR reachable from ``in_p_net``.

    ``supply_map`` lists voltages on SOURCE ``P_NET`` and REGULATOR
    ``OUT_P_NET`` only. Both it and ``in_p_net`` must already be canonicalised
    by :func:`_canonical_supply_net_name`, so a merged rail is keyed one way.
    When ``graph`` is given, walk SERIES edges upstream until a mapped voltage
    is found.

    Returns ``(vin, failure, hops)``. ``hops`` is 0 for a direct hit and lets
    the caller warn when Vin came from a walked chain rather than the rail the
    user named. ``failure`` is ``'ambiguous'`` (two SERIES channels disagree on
    the upstream net), ``'undirected'`` (several auto-inferred neighbours, so
    the direction is unknown), ``'cycle'``, ``'too_deep'``, or ``None`` on
    success / no match.

    Undirected bridge equivalence must not be used here: sense paths through
    GND can join unrelated rails into one class.
    """
    if in_p_net is None or not str(in_p_net).strip():
        return None, None, 0
    net = in_p_net.strip().upper()
    visited: set[str] = set()
    hops = 0
    while True:
        v = supply_map.get(net)
        # A negative rail (-15 V) is a real input too: -15 V to -5 V buck.
        if v:
            return v, None, hops
        # Checked *after* the direct lookup: a rail whose voltage is explicitly
        # declared resolves even when it is also the downstream end of two
        # conflicting SERIES links (parallel ferrites, ORing FETs, fuse +
        # bypass), which is exactly where a real design puts them.
        if graph is not None and net in graph.ambiguous:
            return None, "ambiguous", hops
        visited.add(net)
        if graph is None:
            return None, None, hops
        parent = graph.upstream.get(net)
        if parent is None:
            # No stated direction from here - fall back to an auto-inferred
            # 2-pin link, but only when a single unvisited neighbour makes the
            # step unambiguous.
            candidates = [
                other for other in graph.undirected.get(net, ())
                if other not in visited
            ]
            if len(candidates) > 1:
                return None, "undirected", hops
            if not candidates:
                return None, None, hops
            parent = candidates[0]
        if parent in visited:
            return None, "cycle", hops
        hops += 1
        if hops > _SERIES_VIN_MAX_HOPS:
            return None, "too_deep", hops
        net = parent


def _infer_regulator_vin(
    in_p_net: str | None,
    supply_map: dict[str, float],
    *,
    series_graph: _SeriesVinGraph | None = None,
    proj: ExtractedProject | None = None,
    net_remap: dict[int, int] | None = None,
    pcb_index: int | None = None,
    declared_supply: frozenset[str] | None = None,
) -> tuple[float | None, str | None, int]:
    """Nominal input voltage of a regulator / driver fed from ``in_p_net``.

    Looks the rail up among the declared supplies first (walking SERIES
    edges upstream), then by the net's aliases, then in the full map without
    the SERIES walk. Returns ``(vin, failure, hops)`` as
    :func:`_lookup_inferred_vin` does; ``vin`` is ``None`` (or 0) when
    nothing was found; a negative rail gives a negative ``vin``.
    """
    lookup_map = (
        {k: v for k, v in supply_map.items() if k in declared_supply}
        if declared_supply is not None else supply_map
    )
    lookup_net = (
        _canonical_supply_net_name(proj, in_p_net, net_remap, pcb_index=pcb_index)
        if proj is not None and in_p_net else in_p_net
    )
    vin, vin_failure, vin_hops = _lookup_inferred_vin(
        lookup_net, lookup_map, graph=series_graph,
    )
    if (not vin) and proj is not None:
        for name in _supply_net_lookup_aliases(proj, in_p_net, pcb_index):
            cand, fail, hops = _lookup_inferred_vin(
                name, lookup_map, graph=series_graph,
            )
            if cand:
                vin, vin_failure, vin_hops = cand, fail, hops
                break
    if not vin:
        fb_vin, fb_fail, fb_hops = _lookup_inferred_vin(
            lookup_net, supply_map, graph=None,
        )
        if fb_vin:
            vin, vin_failure, vin_hops = fb_vin, fb_fail, fb_hops
        elif (not vin) and proj is not None:
            for name in _supply_net_lookup_aliases(proj, in_p_net, pcb_index):
                fb_vin, fb_fail, fb_hops = _lookup_inferred_vin(
                    name, supply_map, graph=None,
                )
                if fb_vin:
                    vin, vin_failure, vin_hops = fb_vin, fb_fail, fb_hops
                    break
    return vin, vin_failure, vin_hops


def _resolve_regulator_gain(
    params: dict[str, str],
    idx: int | None,
    v_out: float,
    in_p_net: str | None,
    supply_map: dict[str, float],
    role_diag: str,
    result: AnnotationResult,
    series_graph: _SeriesVinGraph | None = None,
    proj: ExtractedProject | None = None,
    net_remap: dict[int, int] | None = None,
    pcb_index: int | None = None,
    declared_supply: frozenset[str] | None = None,
) -> tuple[float, str | None, float, bool] | None:
    """Return ``(gain, regulator_type, efficiency, adaptive_gain_eligible)``."""
    gain_key = _channel_key("GAIN", idx)
    type_key = _channel_key("REGULATOR_TYPE", idx)
    eff_key = _channel_key("REGULATOR_EFFICIENCY", idx)

    gain_present = _ci_get(params, gain_key) is not None
    explicit_gain = _optional_value(params, gain_key, role_diag, result)
    if gain_present and explicit_gain is None:
        # PDN_GAIN was set but did not parse - ``_optional_value`` already
        # recorded the error. Abort rather than silently falling through to
        # auto-gain, which would mask the user's typo'd manual value.
        return None
    type_raw = _ci_get(params, type_key)
    reg_type = type_raw.strip().upper() if type_raw else None

    if explicit_gain is not None:
        if reg_type is not None:
            result.warnings.append(
                f"{role_diag}: {gain_key} overrides "
                f"{type_key} / {eff_key}"
            )
        elif _ci_get(params, eff_key) is not None:
            result.warnings.append(
                f"{role_diag}: {eff_key} is ignored when {gain_key} is set"
            )
        return explicit_gain, reg_type, 1.0, False

    if reg_type is None:
        result.errors.append(
            f"{role_diag}: missing {gain_key} or {type_key}"
        )
        return None

    if reg_type not in _REGULATOR_TYPES:
        result.errors.append(
            f"{role_diag}: {type_key}={type_raw!r} - "
            f"must be one of {sorted(_REGULATOR_TYPES)}"
        )
        return None

    if reg_type == "LDO":
        if _ci_get(params, eff_key) is not None:
            result.warnings.append(
                f"{role_diag}: {eff_key} is ignored for LDO"
            )
        return 1.0, reg_type, 1.0, False

    # SMPS
    if _ci_get(params, eff_key) is None:
        eff = 1.0
    else:
        eff = _optional_value(params, eff_key, role_diag, result)
        if eff is None:
            return None
    if not (0.0 < eff <= 1.0):
        result.errors.append(
            f"{role_diag}: {eff_key} must be in (0, 1], got {eff}"
        )
        return None

    if v_out == 0:
        result.errors.append(
            f"{role_diag}: PDN_V must not be 0"
        )
        return None

    # INVERTER topology: gain = 1/eff, no upstream Vin needed. The output
    # voltage is irrelevant for gain derivation - the inverter converts
    # power with a fixed duty model and no reference to Vin. Signed like
    # every gain (see below), so a negative output draws from its input.
    topo_key = _channel_key("SMPS_TOPOLOGY", idx)
    topo_raw = _ci_get(params, topo_key)
    if topo_raw is not None and topo_raw.strip().upper() == "INVERTER":
        return math.copysign(1.0 / eff, v_out), reg_type, eff, False

    vin, vin_failure, vin_hops = _infer_regulator_vin(
        in_p_net, supply_map, series_graph=series_graph, proj=proj,
        net_remap=net_remap, pcb_index=pcb_index,
        declared_supply=declared_supply,
    )
    in_key = _channel_key("IN_P_NET", idx)
    if not vin:
        if vin_failure == "ambiguous":
            result.errors.append(
                f"{role_diag}: cannot infer input voltage for SMPS gain - "
                f"ambiguous SERIES upstream for {in_key}={in_p_net!r}"
            )
        elif vin_failure == "undirected":
            result.errors.append(
                f"{role_diag}: cannot infer input voltage for SMPS gain - "
                f"several auto-inferred SERIES elements meet at "
                f"{in_key}={in_p_net!r} and none states a P/N direction; set "
                f"PDN_P_NET / PDN_N_NET on the one carrying the input power"
            )
        elif vin_failure == "cycle":
            result.errors.append(
                f"{role_diag}: cannot infer input voltage for SMPS gain - "
                f"cyclic SERIES upstream path for {in_key}={in_p_net!r}"
            )
        elif vin_failure == "too_deep":
            result.errors.append(
                f"{role_diag}: cannot infer input voltage for SMPS gain - "
                f"the SERIES chain from {in_key}={in_p_net!r} is longer than "
                f"{_SERIES_VIN_MAX_HOPS} elements without reaching a "
                f"SOURCE/REGULATOR; set PDN_GAIN explicitly"
            )
        else:
            result.errors.append(
                f"{role_diag}: cannot infer input voltage for SMPS gain - "
                f"no unique upstream SOURCE/REGULATOR voltage found for "
                f"{in_key}={in_p_net!r}"
            )
        return None

    if vin_hops:
        # Nothing here proves the walked chain is the power path rather than a
        # sense / bleed / snubber leg that happens to be annotated SERIES, and a
        # wrong Vin scales the gain silently. Say so rather than degrade quietly.
        result.warnings.append(
            f"{role_diag}: Vin={vin:g} V was inferred {vin_hops} SERIES hop(s) "
            f"upstream of {in_key}={in_p_net!r}, not from a rail declared on "
            f"that net - confirm that chain is the power path, or set "
            f"{_channel_key('GAIN', idx)} explicitly"
        )

    # Signed: a +5 V to -15 V converter has a negative gain. Its output
    # current is negative (the loads push current into the -15 V copper -
    # see fypa.altium.loader._reverse_sinks_on_negative_rails), so the
    # input draw gain x i_out comes out positive.
    gain = v_out / (vin * eff)
    return gain, reg_type, eff, True


def _parse_regulator(comp, proj, enabled_layers, result,
                     net_remap=None, supply_map=None, only_indices=None,
                     series_graph=None, declared_supply=None):
    role_diag_base = f"REGULATOR on {comp.designator}"
    discovery = _discovery_pdn_params(comp, proj)
    if _has_single_net_params(discovery, only_indices):
        result.errors.append(
            f"{role_diag_base}: PDN_NET is only valid on SOURCE/SINK - a "
            f"REGULATOR has four terminals, use PDN_OUT_P_NET / PDN_OUT_N_NET "
            f"/ PDN_IN_P_NET / PDN_IN_N_NET"
        )
        return []
    if only_indices is not None:
        indices = list(only_indices)
    else:
        indices = _discover_channel_indices(discovery, "V")
        if not indices:
            _append_error_once(
                result,
                f"REGULATOR on {comp.lookup_designator}: missing PDN_V "
                f"(or PDN<n>_V for an indexed channel)",
            )
            return []

    pcb_indices = _pcb_indices_for_source(comp, proj)
    if not pcb_indices:
        result.errors.append(
            f"REGULATOR on {comp.designator}: component {comp.designator!r} "
            f"is not placed on the PCB"
        )
        return []
    if len(pcb_indices) > 1:
        names = ", ".join(proj.pcb_components[i].designator for i in pcb_indices)
        result.warnings.append(
            f"REGULATOR on {comp.designator}: expanding to "
            f"{len(pcb_indices)} multi-channel PCB instances ({names})"
        )

    if supply_map is None:
        supply_map = {}

    specs: list[RegulatorSpec] = []
    multi = _sibling_pcb_count(proj, comp.lookup_designator) > 1
    logical = comp.lookup_designator
    _warn_shared_quiescent(discovery, indices, "REGULATOR", logical, result)
    # Hoisted: a linear scan of every schematic component, independent of
    # channel and placement. The cheap filters stay per-instance below.
    sch_ignored = _sch_ignored_pins(
        proj, comp.lookup_designator, comp.schdoc_name,
    )
    for idx in indices:
        role_diag = f"REGULATOR on {_channel_label(logical, idx)}"
        for pcb_idx in pcb_indices:
            params = _materialize_channel_params(
                _instance_pdn_params(comp, proj, pcb_idx, result=result),
                idx, "REGULATOR",
            )
            ignore_pins = _ignore_pins_for_channel(params, idx, sch_ignored)
            allow_pins = _allow_pins_for_part(params)
            pcb_des = proj.pcb_components[pcb_idx].designator
            inst_diag = (
                f"REGULATOR on {_channel_label(pcb_des, idx)}"
                if multi else role_diag
            )
            value_diag = role_diag if multi else inst_diag
            v = _require_value(
                params, _channel_key("V", idx), value_diag, result,
            )
            in_p_net = _ci_get(params, _channel_key("IN_P_NET", idx))
            resolved = _resolve_regulator_gain(
                params, idx, v, in_p_net,
                supply_map, value_diag, result,
                series_graph=series_graph, proj=proj, net_remap=net_remap,
                pcb_index=pcb_idx, declared_supply=declared_supply,
            ) if v is not None else None
            if v is None or resolved is None:
                continue
            g, reg_type, eff, adaptive = resolved
            q_key = _channel_key("QUIESCENT", idx)
            if _ci_get(params, q_key) is None:
                quiescent = 0.0
            else:
                iq_raw = _optional_value(params, q_key, value_diag, result)
                if iq_raw is None:
                    # Present but unparseable - error already recorded; skip
                    # the spec rather than building it with a silent
                    # quiescent=0.
                    continue
                if iq_raw < 0:
                    _append_error_once(
                        result, f"{value_diag}: {q_key} must be >= 0",
                    )
                    continue
                quiescent = iq_raw
            v_range = _optional_voltage_range(
                params, idx, v, value_diag, result)
            if v_range is None:
                continue
            limits = [
                _optional_limit(params, _channel_key(suffix, idx),
                                value_diag, result, positive=True)
                for suffix in ("DROPOUT", "VIN_MIN", "VIN_MAX")
            ]
            if not all(ok for ok, _v in limits):
                continue
            dropout, vin_min, vin_max = (val for _ok, val in limits)
            if (vin_min is not None and vin_max is not None
                    and vin_max < vin_min):
                _append_error_once(
                    result,
                    f"{value_diag}: {_channel_key('VIN_MAX', idx)} "
                    f"({vin_max:g} V) is below "
                    f"{_channel_key('VIN_MIN', idx)} ({vin_min:g} V)")
                continue
            out = _resolve_two_terminal(
                proj, pcb_idx, params,
                _channel_key("OUT_P_NET", idx), _channel_key("OUT_N_NET", idx),
                _channel_key("OUT_P_PINS", idx), _channel_key("OUT_N_PINS", idx),
                enabled_layers, f"{inst_diag} OUT", result,
                net_remap=net_remap,
                sch_lookup_designator=comp.lookup_designator,
                schdoc_name=comp.schdoc_name,
                param_diag=f"{value_diag} OUT",
                ignore_pins=ignore_pins,
                allow_pins=allow_pins,
            )
            in_ = _resolve_two_terminal(
                proj, pcb_idx, params,
                _channel_key("IN_P_NET", idx), _channel_key("IN_N_NET", idx),
                _channel_key("IN_P_PINS", idx), _channel_key("IN_N_PINS", idx),
                enabled_layers, f"{inst_diag} IN", result,
                net_remap=net_remap,
                sch_lookup_designator=comp.lookup_designator,
                schdoc_name=comp.schdoc_name,
                param_diag=f"{value_diag} IN",
                ignore_pins=ignore_pins,
                allow_pins=allow_pins,
            )
            if out is None or in_ is None:
                continue
            sense = _resolve_remote_sense(
                proj, params, idx, out[0], out[1], enabled_layers,
                f"{inst_diag} OUT", result, net_remap=net_remap,
                schdoc_name=comp.schdoc_name, avoid=(in_[0], in_[1]))
            if sense is None:
                continue
            # SMPS_TOPOLOGY and switch-node net names (annotation-level only;
            # finalize_smps_stages binds PATH elements to these later).
            topo_key = _channel_key("SMPS_TOPOLOGY", idx)
            topo_raw = _ci_get(params, topo_key)
            smps_topology: str | None = None
            if topo_raw is not None:
                topo_val = topo_raw.strip().upper()
                if topo_val not in _SMPS_TOPOLOGIES:
                    _append_error_once(
                        result,
                        f"{value_diag}: {topo_key}={topo_raw!r} - must be one "
                        f"of {sorted(_SMPS_TOPOLOGIES)}",
                    )
                    continue
                smps_topology = topo_val
            if dropout is not None and smps_topology in NO_DROPOUT_TOPOLOGIES:
                _append_error_once(
                    result,
                    f"{value_diag}: {_channel_key('DROPOUT', idx)} does not "
                    f"apply to a {smps_topology} converter, whose input need "
                    f"not sit above its output - use "
                    f"{_channel_key('VIN_MIN', idx)} for its lowest input")
                continue
            sw1_net = _ci_get(params, _channel_key("SW1_NET", idx))
            sw2_net = _ci_get(params, _channel_key("SW2_NET", idx))
            phase_nets = _phase_nets(params, idx, smps_topology, sw1_net,
                                     sw2_net, value_diag, result)
            if phase_nets is None:
                continue
            if phase_nets:
                sw1_net = phase_nets[0]
            specs.append(RegulatorSpec(
                designator=pcb_des, schdoc_name=comp.schdoc_name,
                voltage=v, gain=g,
                out_p=out[0], out_n=out[1],
                in_p=in_[0], in_n=in_[1],
                channel_index=idx,
                regulator_type=reg_type,
                efficiency=eff,
                adaptive_gain_eligible=adaptive,
                quiescent_current=quiescent,
                smps_topology=smps_topology,
                sw1_net=sw1_net,
                sw2_net=sw2_net,
                phase_nets=phase_nets,
                out_sense_p=sense[0],
                out_sense_n=sense[1],
                v_min=v_range[0], v_max=v_range[1],
                dropout=dropout, vin_min=vin_min, vin_max=vin_max,
            ))
    return specs


# Topologies a multi-phase stage may use: one inductor per phase between its
# switch node and the output (buck), or one high-side FET (boost).
_MULTIPHASE_TOPOLOGIES: frozenset[str] = frozenset({"BUCK", "BOOST"})


def _phase_nets(params: dict[str, str], idx: int | None,
                topology: str | None, sw1_net: str | None,
                sw2_net: str | None, diag: str,
                result: AnnotationResult) -> tuple[str, ...] | None:
    """A multi-phase stage's switch nodes from ``PDN_PHASE_NETS``
    (comma-separated, first phase first): ``()`` when the channel has none,
    ``None`` (error recorded) when it can't be used."""
    key = _channel_key("PHASE_NETS", idx)
    raw = _ci_get(params, key)
    if raw is None:
        return ()
    nets = tuple(n.strip() for n in raw.split(",") if n.strip())
    if len(nets) < 2:
        _append_error_once(
            result, f"{diag}: {key} lists {len(nets)} switch node(s) - a "
            "multi-phase stage has two or more; a single-phase one uses "
            f"{_channel_key('SW1_NET', idx)}")
        return None
    if len({n.upper() for n in nets}) != len(nets):
        _append_error_once(result, f"{diag}: {key} names a switch node twice")
        return None
    if topology not in _MULTIPHASE_TOPOLOGIES:
        _append_error_once(
            result, f"{diag}: {key} needs "
            f"{_channel_key('SMPS_TOPOLOGY', idx)} = BUCK or BOOST "
            f"(got {topology or 'none'}) - a multi-phase buck-boost or "
            "inverter is not modelled")
        return None
    if sw2_net or (sw1_net and sw1_net.strip().upper() != nets[0].upper()):
        _append_error_once(
            result, f"{diag}: {key} replaces "
            f"{_channel_key('SW1_NET', idx)} / "
            f"{_channel_key('SW2_NET', idx)} - leave them out")
        return None
    return nets


def _warn_shared_quiescent(
    params: dict[str, str],
    indices: list[int | None],
    role: str,
    logical: str,
    result: AnnotationResult,
) -> None:
    """Warn when an unindexed ``PDN_QUIESCENT`` reaches several channels.

    Unindexed parameters are templates, so ``PDN_QUIESCENT`` is drawn once
    per channel that does not set its own. That is right for a per-output
    standby current, and wrong - by the channel count - for the part's total,
    which is what a datasheet usually quotes.
    """
    raw = _ci_get(params, _channel_key("QUIESCENT", None))
    if raw is None:
        return
    try:
        iq = parse_si_value(raw)
    except ValueError:
        return  # the parser reports the bad value itself
    if iq <= 0:
        return
    sharing = [
        idx for idx in indices
        if idx is None or (
            _ci_get(params, _channel_key("QUIESCENT", idx)) is None
            and "QUIESCENT" in _inheritable_suffixes(params, idx, role)
        )
    ]
    if len(sharing) < 2:
        return
    first = next((i for i in sharing if i is not None), None)
    labels = ", ".join(_channel_label(logical, i) for i in sharing)
    _append_warning_once(
        result,
        f"{role} on {logical}: PDN_QUIESCENT={raw.strip()} is drawn by each "
        f"of its {len(sharing)} channels ({labels}), {len(sharing)} x in all. "
        f"If it is the part's total standby current, set it on one channel "
        f"only ({_channel_key('QUIESCENT', first)}) and leave PDN_QUIESCENT "
        f"unset.",
    )


def _terminal_pin_from_pad(
    pad: RawPad, enabled_layers: list[int], component_designator: str,
) -> TerminalPin:
    layer = _terminal_layer_for_pad(pad, enabled_layers)
    return TerminalPin(
        pad_designator=pad.designator,
        layer_id=layer,
        net_index=pad.net_index,
        point=pad.center,
        pad_polygon=_pad_polygon(pad, layer),
        component_designator=component_designator,
    )


def _resolve_driver_load(
    proj: ExtractedProject,
    params: dict[str, str],
    idx: int | None,
    out_p: TerminalSpec,
    out_n: TerminalSpec,
    enabled_layers: list[int],
    inst_diag: str,
    value_diag: str,
    result: AnnotationResult,
    net_remap: dict[int, int] | None = None,
    schdoc_name: str | None = None,
) -> tuple[TerminalSpec, TerminalSpec] | None:
    """The load terminals of one DRIVER channel: ``(p, n)``, or ``None``.

    *P* is every pad of the ``LOAD_DES`` part(s) on the net the driver's
    output pins sit on (narrowed by ``LOAD_P_PINS``). The net, not the
    designator, picks the copy: on a repeated sheet only the connector copy
    in the driver's own channel has a pad on that channel's output net.

    *N* comes from the same placement(s): ``LOAD_N_PINS``, the pads on
    ``LOAD_N_NET``, or - when neither is given - the pads on the net(s) of
    the driver's own ``OUT_N`` pins (the load returns to the driver's
    reference, usually GND).
    """
    des_key = _channel_key("LOAD_DES", idx)
    p_pins_key = _channel_key("LOAD_P_PINS", idx)
    n_net_key = _channel_key("LOAD_N_NET", idx)
    n_pins_key = _channel_key("LOAD_N_PINS", idx)
    des_list = _split_pin_list(_ci_get(params, des_key))
    if not des_list:
        _append_error_once(
            result,
            f"{value_diag}: missing {des_key} - the part(s) the load sits on, "
            f"e.g. the connector the output leaves the board through",
        )
        return None
    out_nets = sorted({p.net_index for p in out_p.pins if p.net_index != NO_NET})
    if len(out_nets) != 1:
        names = ", ".join(proj.nets[n].name for n in out_nets) or "none"
        _append_error_once(
            result,
            f"{inst_diag}: the output pins sit on {len(out_nets)} nets "
            f"({names}) - a DRIVER channel drives one net. Give each output "
            f"its own channel, or set {_channel_key('SPLIT', idx)}=NET to make "
            f"one channel per net.",
        )
        return None
    out_net = out_nets[0]
    out_net_name = proj.nets[out_net].name
    ret_nets = {p.net_index for p in out_n.pins if p.net_index != NO_NET}
    p_filter = _split_pin_list(_ci_get(params, p_pins_key))
    p_wanted = {s.upper() for s in p_filter} if p_filter else None
    n_net = _ci_get(params, n_net_key)
    n_filter = _split_pin_list(_ci_get(params, n_pins_key))
    n_wanted = {s.upper() for s in n_filter} if n_filter else None
    pads_by = _pads_by_component_all(proj)

    p_pins: list[TerminalPin] = []
    n_pins: list[TerminalPin] = []
    errors: list[str] = []
    seen: set[str] = set()
    for des in des_list:
        if des.upper() in seen:
            continue
        seen.add(des.upper())
        placements = _find_pcb_instances(proj, des)
        if not placements:
            errors.append(f"{inst_diag}: {des_key} {des!r} not found on the PCB")
            continue
        hit = False
        for ix in placements:
            pcb = proj.pcb_components[ix]
            pads = pads_by.get(ix, [])
            on_out = [
                p for p in pads if p.net_index == out_net
                and (p_wanted is None or p.designator.upper() in p_wanted)
            ]
            if not on_out:
                continue
            hit = True
            p_pins.extend(
                _terminal_pin_from_pad(p, enabled_layers, pcb.designator)
                for p in on_out
            )
            if n_net is not None:
                spec, errs, _tier = _resolve_terminal(
                    proj, ix, n_net, None, enabled_layers,
                    f"{inst_diag} load N ({pcb.designator})",
                    warnings=result.warnings, net_remap=net_remap,
                    sch_lookup_designator=pcb.source_designator or pcb.designator,
                    schdoc_name=schdoc_name,
                )
                if spec is None:
                    errors.extend(errs)
                    continue
                ret = [
                    pin for pin in spec.pins
                    if n_wanted is None or pin.pad_designator.upper() in n_wanted
                ]
                where = f"on {n_net!r}"
            else:
                ret = [
                    _terminal_pin_from_pad(p, enabled_layers, pcb.designator)
                    for p in pads
                    if (p.designator.upper() in n_wanted if n_wanted is not None
                        else p.net_index in ret_nets)
                ]
                where = (f"among {n_pins_key}={','.join(n_filter or [])}"
                         if n_wanted is not None
                         else "on the driver's OUT_N net "
                         f"({', '.join(proj.nets[n].name for n in sorted(ret_nets))}) "
                         f"- set {n_net_key} for the load's return")
            if not ret:
                errors.append(
                    f"{inst_diag}: load on {pcb.designator} has no return "
                    f"pad {where}"
                )
                continue
            n_pins.extend(ret)
        if not hit:
            among = f" among {p_pins_key}={','.join(p_filter)}" if p_filter else ""
            errors.append(
                f"{inst_diag}: {des_key} {des!r} has no pad on the driver's "
                f"output net {out_net_name!r}{among}"
            )
    if p_wanted is not None and p_pins:
        missing = p_wanted - {p.pad_designator.upper() for p in p_pins}
        if missing:
            errors.append(
                f"{inst_diag}: {p_pins_key} pin(s) {sorted(missing)} are not "
                f"on the output net {out_net_name!r}"
            )
    for err in errors:
        _append_error_once(result, err)
    if errors or not p_pins or not n_pins:
        return None
    p_keys = {_terminal_pin_overlap_key(p) for p in p_pins}
    clash = sorted({
        p.pad_designator for p in n_pins
        if _terminal_pin_overlap_key(p) in p_keys
    })
    if clash:
        _append_error_once(
            result,
            f"{inst_diag}: load pin(s) {', '.join(clash)} are on both the "
            f"output net and the return - set {n_pins_key} or {n_net_key}",
        )
        return None
    n_label = n_net or (
        proj.nets[min(ret_nets)].name if ret_nets and n_wanted is None else None)
    return (
        TerminalSpec(pins=tuple(p_pins), requested_net=out_net_name),
        TerminalSpec(pins=tuple(n_pins), requested_net=n_label),
    )


def _parse_driver(comp, proj, enabled_layers, result,
                  net_remap=None, supply_map=None, only_indices=None,
                  series_graph=None, declared_supply=None):
    """Parse ``PDN_ROLE=DRIVER`` channels.

    A DRIVER is an output that passes its load's current from a supply pin
    to an output pin - a DAC output, a laser / LED / SOA driver, a load
    switch. The current is set once, as the load's ``PDN_I``, and each
    channel yields two directives:

    * a :class:`RegulatorSpec` with gain 1 on the host part: its output
      pins (``OUT_*``) are held at ``PDN_V`` and its supply pins (``IN_*``)
      draw exactly what the output delivers, plus ``PDN_QUIESCENT``;
    * a :class:`SinkSpec` drawing ``PDN_I`` at the load - the pads of the
      ``LOAD_DES`` part(s) on the driver's output net, returning on the same
      part(s) (see :func:`_resolve_driver_load`).

    Both carry the host's designator and the channel's index. ``PDN_V`` is
    optional: it defaults to the input rail's nominal voltage (no headroom),
    which leaves the copper drops unchanged but books no dissipation in the
    driver.
    """
    role_diag_base = f"DRIVER on {comp.designator}"
    discovery = _discovery_pdn_params(comp, proj)
    if _has_single_net_params(discovery, only_indices):
        result.errors.append(
            f"{role_diag_base}: PDN_NET is only valid on SOURCE/SINK - a "
            f"DRIVER has an output pair, a supply pair and a load; use "
            f"PDN_OUT_P_NET / PDN_OUT_N_NET / PDN_IN_P_NET / PDN_IN_N_NET and "
            f"PDN_LOAD_DES"
        )
        return []
    if only_indices is not None:
        indices = list(only_indices)
    else:
        indices = _discover_channel_indices(discovery, "I")
        if not indices:
            _append_error_once(
                result,
                f"DRIVER on {comp.lookup_designator}: missing PDN_I (or "
                f"PDN<n>_I for an indexed channel) - the load current",
            )
            return []

    pcb_indices = _pcb_indices_for_source(comp, proj)
    if not pcb_indices:
        result.errors.append(
            f"{role_diag_base}: component {comp.designator!r} is not placed "
            f"on the PCB"
        )
        return []
    if len(pcb_indices) > 1:
        names = ", ".join(proj.pcb_components[i].designator for i in pcb_indices)
        result.warnings.append(
            f"DRIVER on {comp.designator}: expanding to "
            f"{len(pcb_indices)} multi-channel PCB instances ({names})"
        )
    if supply_map is None:
        supply_map = {}

    specs: list = []
    multi = _sibling_pcb_count(proj, comp.lookup_designator) > 1
    logical = comp.lookup_designator
    _warn_shared_quiescent(discovery, indices, "DRIVER", logical, result)
    sch_ignored = _sch_ignored_pins(
        proj, comp.lookup_designator, comp.schdoc_name,
    )
    for idx in indices:
        role_diag = f"DRIVER on {_channel_label(logical, idx)}"
        for pcb_idx in pcb_indices:
            params = _materialize_channel_params(
                _instance_pdn_params(comp, proj, pcb_idx, result=result),
                idx, "DRIVER",
            )
            ignore_pins = _ignore_pins_for_channel(params, idx, sch_ignored)
            allow_pins = _allow_pins_for_part(params)
            pcb_des = proj.pcb_components[pcb_idx].designator
            inst_diag = (
                f"DRIVER on {_channel_label(pcb_des, idx)}"
                if multi else role_diag
            )
            value_diag = role_diag if multi else inst_diag
            i_key = _channel_key("I", idx)
            i = _require_value(params, i_key, value_diag, result)
            if i is None:
                continue
            if i < 0:
                _append_error_once(
                    result, f"{value_diag}: {i_key} must be >= 0, got {i:g}")
                continue
            v_key = _channel_key("V", idx)
            v: float | None = None
            if _ci_get(params, v_key) is not None:
                v = _optional_value(params, v_key, value_diag, result)
                if v is None:
                    continue
            q_key = _channel_key("QUIESCENT", idx)
            quiescent = 0.0
            if _ci_get(params, q_key) is not None:
                iq = _optional_value(params, q_key, value_diag, result)
                if iq is None:
                    continue
                if iq < 0:
                    _append_error_once(
                        result, f"{value_diag}: {q_key} must be >= 0")
                    continue
                quiescent = iq
            limits = [
                _optional_limit(params, _channel_key(suffix, idx),
                                value_diag, result, positive=True)
                for suffix in ("MIN_V", "MAX_V")
            ]
            if not all(ok for ok, _v in limits):
                continue
            min_v, max_v = (val for _ok, val in limits)
            pin_r = _optional_value(
                params, _channel_key("PIN_R", idx), value_diag, result)
            out = _resolve_two_terminal(
                proj, pcb_idx, params,
                _channel_key("OUT_P_NET", idx), _channel_key("OUT_N_NET", idx),
                _channel_key("OUT_P_PINS", idx), _channel_key("OUT_N_PINS", idx),
                enabled_layers, f"{inst_diag} OUT", result,
                net_remap=net_remap,
                sch_lookup_designator=comp.lookup_designator,
                schdoc_name=comp.schdoc_name,
                param_diag=f"{value_diag} OUT",
                ignore_pins=ignore_pins,
                allow_pins=allow_pins,
            )
            in_ = _resolve_two_terminal(
                proj, pcb_idx, params,
                _channel_key("IN_P_NET", idx), _channel_key("IN_N_NET", idx),
                _channel_key("IN_P_PINS", idx), _channel_key("IN_N_PINS", idx),
                enabled_layers, f"{inst_diag} IN", result,
                net_remap=net_remap,
                sch_lookup_designator=comp.lookup_designator,
                schdoc_name=comp.schdoc_name,
                param_diag=f"{value_diag} IN",
                ignore_pins=ignore_pins,
                allow_pins=allow_pins,
            )
            if out is None or in_ is None:
                continue
            load = _resolve_driver_load(
                proj, params, idx, out[0], out[1], enabled_layers,
                inst_diag, value_diag, result,
                net_remap=net_remap, schdoc_name=comp.schdoc_name,
            )
            if load is None:
                continue
            if v is None:
                in_p_net = (_ci_get(params, _channel_key("IN_P_NET", idx))
                            or _terminal_net_name(proj, in_[0]))
                vin, _fail, _hops = _infer_regulator_vin(
                    in_p_net, supply_map, series_graph=series_graph,
                    proj=proj, net_remap=net_remap, pcb_index=pcb_idx,
                    declared_supply=declared_supply,
                )
                if vin is None or vin <= 0:
                    _append_error_once(
                        result,
                        f"{value_diag}: {v_key} is not set and the input rail "
                        f"{in_p_net!r} has no known voltage to default it to "
                        f"- set {v_key} to the output's level",
                    )
                    continue
                v = vin
                note = (
                    f"{value_diag}: {v_key} not set - the output is held at "
                    f"the input rail's {vin:g} V. Copper drops are the same "
                    f"either way; set {v_key} to the real output level for "
                    f"the driver's dissipation and the load's MIN_V / MAX_V "
                    f"checks."
                )
                if note not in result.infos:
                    result.infos.append(note)
            specs.append(RegulatorSpec(
                designator=pcb_des, schdoc_name=comp.schdoc_name,
                voltage=v, gain=1.0,
                out_p=out[0], out_n=out[1],
                in_p=in_[0], in_n=in_[1],
                channel_index=idx,
                quiescent_current=quiescent,
            ))
            specs.append(SinkSpec(
                designator=pcb_des, schdoc_name=comp.schdoc_name,
                current=i, p=load[0], n=load[1], channel_index=idx,
                min_voltage=min_v, max_voltage=max_v,
                pin_coupling_ohm=pin_r,
            ))
    return specs


def _parse_path(comp, proj, enabled_layers, result,
                net_remap=None, supply_map=None, only_indices=None,
                series_graph=None, **_kw):
    """Parse ``PDN_ROLE=PATH`` channels - external-FET SMPS path elements."""
    return _parse_two_terminal(
        comp, proj, enabled_layers, result,
        net_remap=net_remap, supply_map=supply_map,
        only_indices=only_indices, series_graph=series_graph,
        role_raw="PATH", spec_factory=_path_spec_factory,
    )


_PARSER_BY_ROLE = {
    "SOURCE": _parse_source,
    "SINK": _parse_sink,
    "SERIES": _parse_resistance,
    "REGULATOR": _parse_regulator,
    "DRIVER": _parse_driver,
    "PATH": _parse_path,
    "FREEWHEEL": _parse_freewheel,
}


# --- cross-directive validation ----------------------------------------------

def _spec_terminals(d: DirectiveSpec) -> list[TerminalSpec]:
    """Every resolved terminal of a directive. A single-net SOURCE/SINK has
    no N terminal (its return is ideal), so only its P terminal is listed."""
    if isinstance(d, RegulatorSpec):
        return [d.out_p, d.out_n, d.in_p, d.in_n]
    if isinstance(d, (PathSpec, FreewheelSpec)):
        return [d.p, d.n]
    terms: list[TerminalSpec] = [d.p]
    n_term = getattr(d, "n", None)
    if isinstance(n_term, TerminalSpec):
        terms.append(n_term)
    return terms


def _validate_directive_groups(result: AnnotationResult,
                               proj: ExtractedProject | None,
                               parameter_sources: list[PdnParameterSource]
                               | None = None) -> None:
    """Cross-directive checks on every analysis group + return-node grouping.

    An *analysis group* is a set of directives that share copper (their
    terminals touch a common net, transitively, including SERIES bridges).
    Within a group:

    * single-net (``PDN_NET``) and two-terminal (``PDN_P_NET``/``PDN_N_NET``)
      SOURCE/SINK directives may not be mixed - they disagree on the return
      path (this is an error).

    The open-loop check (a group with only sources or only sinks) is NOT done
    here - it moved to :func:`fypa.altium.loader._flag_open_loop_rails`, which
    runs over the final merged directive list at solve time so the rail is
    skipped and warned about rather than blocking the whole board.

    Single-net directives in one group are stamped with a shared
    ``return_group`` id; the loader gives each group one ideal-return node so
    its point-to-point loop closes.
    """
    directives = result.directives
    parent: dict[int, int] = {}

    def find(x: int) -> int:
        while parent.setdefault(x, x) != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    def dir_nets(d: DirectiveSpec) -> set[int]:
        nets: set[int] = set()
        for term in _spec_terminals(d):
            for pin in term.pins:
                if pin.net_index != NO_NET:
                    nets.add(pin.net_index)
        return nets

    # Every net one directive touches belongs to the same group.
    for d in directives:
        nets = sorted(dir_nets(d))
        for other in nets[1:]:
            union(nets[0], other)
    # SERIES bridges (ferrite / 0 Ω link) join the nets they span, so a
    # point-to-point check across one stays a single group.
    if proj is not None and parameter_sources:
        _union_series_bridge_net_indices(proj, parameter_sources, union)

    groups: dict[int, list[DirectiveSpec]] = {}
    for d in directives:
        nets = dir_nets(d)
        if not nets:
            continue  # unresolved directive - already errored elsewhere
        groups.setdefault(find(min(nets)), []).append(d)

    return_group_by_root: dict[int, int] = {}
    next_group_id = 0
    for root, members in groups.items():
        single = [d for d in members
                  if isinstance(d, (SourceSpec, SinkSpec)) and d.n is None]
        two: list[DirectiveSpec] = [
            d for d in members
            if isinstance(d, (SourceSpec, SinkSpec)) and d.n is not None
        ]
        two.extend(
            d for d in members
            if isinstance(d, (RegulatorSpec, PathSpec, FreewheelSpec))
        )
        labels = ", ".join(sorted(
            _channel_label(d.designator, getattr(d, "channel_index", None))
            for d in members
        ))
        if single and two:
            result.errors.append(
                f"analysis group ({labels}): mixes single-net (PDN_NET) and "
                f"two-terminal (PDN_P_NET/PDN_N_NET) directives - every SOURCE "
                f"and SINK sharing a net must use the same mode"
            )
            continue
        if not single:
            continue
        # NOTE: the open-loop check (a single-net group with only sources or
        # only sinks) used to be a hard error here, which blocked the whole
        # board from solving. It now lives in
        # :func:`fypa.altium.loader._flag_open_loop_rails`, which runs over the
        # final merged directive list (schematic + editor) at solve time: it
        # marks just that rail ``solve_excluded`` and warns, so the rest of
        # the board still solves and the markers are kept. The ``return_group``
        # stamping below stays so a closed single-net loop still works.
        return_group_by_root[root] = next_group_id
        next_group_id += 1

    if not return_group_by_root:
        return
    # Stamp the shared return-group id onto every single-net directive. A
    # single-net directive in a mixed (errored) group has no return group -
    # leave it unstamped; the errors block the solve anyway.
    stamped: list[DirectiveSpec] = []
    for d in directives:
        if isinstance(d, (SourceSpec, SinkSpec)) and d.n is None:
            nets = dir_nets(d)
            gid = return_group_by_root.get(find(min(nets))) if nets else None
            if gid is not None:
                d = replace(d, return_group=gid)
        stamped.append(d)
    result.directives = stamped


def _warn_unknown_pdn_params(
    comp: PdnParameterSource,
    part_role: str,
    result: AnnotationResult,
) -> None:
    """Warn on PDN_* parameter names that are not recognized for a channel's
    effective role.

    Each parameter is checked against the allowed suffix set of *its own
    channel's* role - the part-wide ``PDN_ROLE`` unless the channel overrides
    it with ``PDN<n>_ROLE`` - so e.g. a ``PDN2_V`` on a SOURCE channel of an
    otherwise-SINK part is not flagged."""
    diag = f"{comp.designator} ({comp.schdoc_name})"

    # EXTRA_PINS alone *is* the whole allowlist (see _allow_pins_for_part), so
    # a part that sets only it collapses to those pins - a multi-pin rail
    # terminal silently becomes one pad, with no other diagnostic to catch it.
    # Almost always the PINS_ONLY it was meant to extend went missing.
    if (_ci_get(comp.parameters, _channel_key("EXTRA_PINS", None)) is not None
            and _ci_get(comp.parameters,
                        _channel_key("PINS_ONLY", None)) is None):
        result.warnings.append(
            f"{diag}: PDN_EXTRA_PINS is set without PDN_PINS_ONLY - the "
            f"terminal is restricted to those pins alone, not 'all pads plus "
            f"the extras'. Add PDN_PINS_ONLY if you meant to extend a list."
        )
    for key, raw in comp.parameters.items():
        if raw is None or not str(raw).strip():
            continue
        m = _INDEXED_KEY_RE.match(key.strip())
        if m is None:
            continue
        idx_str, suffix = m.group(1), m.group(2)
        suffix_u = suffix.upper()
        if suffix_u == "ROLE":
            continue
        idx = int(idx_str) if idx_str else None
        eff_role = _effective_role(comp.parameters, idx, part_role)
        if eff_role not in VALID_ROLES:
            # An invalid PDN<n>_ROLE override - _resolve_channel_roles already
            # errors on it; don't pile on per-parameter "unknown" noise.
            continue
        allowed = _KNOWN_SUFFIXES_BY_ROLE.get(eff_role, frozenset())
        ch = f"#{idx}" if idx is not None else ""
        if suffix_u in _PART_WIDE_PIN_FILTER_SUFFIXES and idx is not None:
            result.warnings.append(
                f"{diag}{ch}: {key!r} is ignored - pin allowlists are "
                f"part-wide; use PDN_{suffix_u} (no channel index)"
            )
            continue
        if suffix_u in allowed:
            continue
        if suffix_u == "PIN":
            suggest = _channel_key("P_PINS", idx)
            _append_warning_once(
                result,
                f"{diag}{ch}: unknown parameter {key!r} - did you mean "
                f"{suggest}?",
            )
            continue
        if suffix_u.startswith("OUT_") and eff_role in ("SOURCE", "SINK"):
            _append_warning_once(
                result,
                f"{diag}{ch}: {key!r} is a REGULATOR parameter - did you mean "
                f"to set the channel's role to REGULATOR "
                f"({_channel_key('ROLE', idx)}=REGULATOR)?",
            )
            continue
        _append_warning_once(
            result,
            f"{diag}{ch}: unknown PDN parameter {key!r} (ignored)",
        )


def _resolve_channel_roles(
    params: dict[str, str],
    part_role: str,
    designator: str,
    result: AnnotationResult,
    *,
    report_errors: bool = True,
) -> dict[str, list[int | None]]:
    """Group a part's present channels by effective role.

    Each channel's effective role is its ``PDN<n>_ROLE`` override (validated
    against :data:`VALID_ROLES`) or the part-wide ``part_role``. A channel is
    *present* when it carries a value param, a terminal param for an *active*
    role on the part, or an indexed ``PDNn_ROLE`` - the value may be
    inherited from the unindexed template via :func:`_channel_get`. Returns
    ``{role: [index, …]}`` in discovery order (unindexed first, then
    ascending index).

    Discovery is scoped to :func:`_active_roles_for_discovery` so a leftover
    cross-role value (e.g. ``PDN1_R`` on a SINK-only part) does not invent a
    phantom channel.

    When indexed channels exist and the unindexed form lacks a *complete*
    terminal set for its role, ``None`` is omitted (template-only). A real
    unindexed channel alongside indexed ones (complete terminals) is kept.
    Parts with only ``PDNn_ROLE`` (no part-wide ``PDN_ROLE``) always treat
    the unindexed form as template-only when indexed channels exist.

    A channel that declares a role (or a cross-role value / terminal) but is
    missing the value parameter its role needs - even after template
    inheritance - produces an error and is dropped when ``report_errors`` is
    true; dry-run callers (bridge / supply maps) pass ``report_errors=False``
    to omit invalid channels quietly.
    """
    candidates: set[int | None] = set()
    marking_suffixes: set[str] = set()
    for role in _active_roles_for_discovery(params, part_role):
        marking_suffixes.add(_VALUE_SUFFIX_BY_ROLE[role])
        marking_suffixes |= set(_TERMINAL_SUFFIXES_BY_ROLE[role])
    for suffix in marking_suffixes:
        candidates.update(_discover_channel_indices(params, suffix))
    # An indexed PDN<n>_ROLE override also marks its channel present, so a
    # channel that declares a role but omits its value param gets a clear
    # error. The *unindexed* PDN_ROLE is the part-wide default (not a
    # channel), so it is excluded here.
    for idx in _discover_channel_indices(params, "ROLE"):
        if idx is not None:
            candidates.add(idx)

    has_indexed = any(idx is not None for idx in candidates)
    if has_indexed and None in candidates:
        # Drop legacy when it is only a value/meta template. Indexed-only
        # parts (no part-wide PDN_ROLE) always treat unindexed params as
        # templates - otherwise PDN_R / PDN_V would error as "missing
        # PDN_ROLE" while still emitting the indexed directives.
        value_key = _channel_key(_VALUE_SUFFIX_BY_ROLE.get(part_role, ""), None)
        if part_role not in VALID_ROLES:
            candidates.discard(None)
        elif _ci_get(params, value_key) is None:
            # Shared terminals but no value of its own - a terminal template
            # (PDN_P_NET + PDN_N_NET with only PDN1_I / PDN2_I). Keeping it
            # would report a "missing PDN_I" for a channel the user never
            # declared. The value must be set *directly*: inheriting it from
            # itself is what makes this a template in the first place.
            candidates.discard(None)
        elif not _unindexed_has_defining_terminals(params, part_role):
            candidates.discard(None)

    ordered = sorted(candidates, key=lambda x: (x is not None, x or 0))

    grouped: dict[str, list[int | None]] = {}
    for idx in ordered:
        override_raw = _ci_get(params, _channel_key("ROLE", idx))
        if override_raw is not None:
            eff = override_raw.strip().upper()
            if eff not in VALID_ROLES:
                if report_errors:
                    _append_error_once(result, 
                        f"{_channel_label(designator, idx)}: unknown "
                        f"{_channel_key('ROLE', idx)}={override_raw!r} - must be "
                        f"one of {sorted(VALID_ROLES)}"
                    )
                continue
        else:
            if not part_role:
                if report_errors:
                    _append_error_once(result, 
                        f"{_channel_label(designator, idx)}: missing "
                        f"{_channel_key('ROLE', idx)} (no part-wide PDN_ROLE)"
                    )
                continue
            eff = part_role
        value_suffix = _VALUE_SUFFIX_BY_ROLE[eff]
        if _channel_get(params, value_suffix, idx, eff) is None:
            if report_errors:
                value_key = _channel_key(value_suffix, idx)
                inheritable = value_suffix in _inheritable_suffixes(
                    params, idx, eff,
                )
                if idx is not None and inheritable:
                    _append_error_once(result, 
                        f"{eff} on {_channel_label(designator, idx)}: missing "
                        f"{value_key} (or template "
                        f"{_channel_key(value_suffix, None)})"
                    )
                else:
                    # Either the legacy channel (no parent to inherit from) or
                    # a channel whose PDN<n>_ROLE differs from the part-wide
                    # role, so the unindexed value belongs to another role and
                    # naming it as a template would send the user the wrong way.
                    _append_error_once(result, 
                        f"{eff} on {_channel_label(designator, idx)}: missing "
                        f"{value_key}"
                    )
            continue
        grouped.setdefault(eff, []).append(idx)
    return grouped


def _is_nettie_component_kind(kind: int) -> bool:
    return int(kind) in NET_TIE_COMPONENT_KINDS


def _component_value_text(parameters: dict[str, str] | None) -> str:
    """The part's value string, from the first populated of
    :data:`_VALUE_PARAM_KEYS` (case-insensitive key match)."""
    if not parameters:
        return ""
    lowered = {str(k).strip().lower(): v for k, v in parameters.items()}
    for key in _VALUE_PARAM_KEYS:
        val = lowered.get(key.lower())
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _looks_like_zero_ohm_value(text: str) -> bool:
    """True when ``text`` is a part value meaning zero ohms.

    Normalises away spaces, the ohm sign and a trailing tolerance/rating
    suffix before matching, so the many ways Altium libraries spell a link
    ("0", "0R", "0R0", "0 Ohm", "0Ω", "JUMPER") all resolve. Anything with a
    non-zero magnitude - "0.01", "0R01", "10R" - must NOT match: those are
    real resistances the user should annotate with a real PDN_R.
    """
    if not text:
        return False
    norm = str(text).strip().upper()
    # Strip an ohm sign in either encoding and all internal whitespace.
    norm = norm.replace("\u2126", "").replace("\u03a9", "")
    norm = re.sub(r"\s+", "", norm)
    # Drop a trailing tolerance / power rating field ("0R 1% 0.25W").
    norm = norm.split(",")[0]
    if not norm:
        return False
    return bool(_ZERO_OHM_VALUE_PATTERN.match(norm))


def _looks_like_jumper_footprint(footprint: str) -> bool:
    """True when the footprint name marks a wire link / solder bridge."""
    if not footprint:
        return False
    squashed = re.sub(r"[^A-Z0-9]", "", str(footprint).upper())
    return any(frag.replace("_", "") in squashed
               for frag in _JUMPER_FOOTPRINT_FRAGMENTS)


def _zero_ohm_bridge_reason(
    parameters: dict[str, str] | None,
    footprint: str,
) -> str | None:
    """Why this part should be auto-bridged as a 0 ohm link, or ``None``.

    Value wins over footprint: a part explicitly marked "10R" in a footprint
    that happens to be called ``JUMPER-0603`` is a real resistor, and
    shorting it would be wrong.
    """
    value = _component_value_text(parameters)
    if value:
        if _looks_like_zero_ohm_value(value):
            return f"value {value!r} reads as a 0 \u03a9 link"
        # A populated, non-zero value is a definite "no".
        return None
    if _looks_like_jumper_footprint(footprint):
        return f"footprint {footprint!r} is a wire link / solder bridge"
    return None


def _schdocs_with_pcb_placements(proj: ExtractedProject) -> set[str]:
    """Schematic sheets that placed at least one component on this board.

    A .PrjPcb can hold several .PcbDoc files while ``extract_project`` loads
    only the selected one, so most sheets of a multi-board project contribute
    nothing here. Used to tell "this tie is missing from the board" (worth a
    warning) from "this tie belongs to a different board" (not).
    """
    placed: set[str] = set()
    for pcb in proj.pcb_components:
        if pcb.source_designator:
            placed.add(pcb.source_designator.upper())
        if pcb.designator:
            placed.add(pcb.designator.upper())
    return {
        sch.schdoc_name for sch in proj.sch_components
        if sch.designator.upper() in placed
    }


def _nettie_net_names(proj: ExtractedProject, pcb_index: int) -> list[str]:
    """Distinct connected net *names* on a PCB placement, pad order preserved.

    Deduplicated by name (case-insensitively), not by net index. A
    multi-channel board stores one net per channel and Altium does not
    channel-qualify the names in Nets6, so two distinct indices can share one
    name - see :func:`_net_indices_by_name`. The chain built from this list is
    resolved by :func:`_resolve_terminal`, which matches on the *name*, so
    keeping both indices would pair a net with itself: P and N would resolve to
    the same pads and :func:`_arbitrate_overlapping_terminals` would reject the
    tie as a short instead of bridging it.
    """
    pads = _pads_by_component_all(proj).get(pcb_index, [])
    names: list[str] = []
    seen: set[str] = set()
    for pad in pads:
        ni = pad.net_index
        if ni == NO_NET or not (0 <= ni < len(proj.nets)):
            continue
        name = proj.nets[ni].name
        key = name.strip().upper()
        if key in seen:
            continue
        seen.add(key)
        names.append(name)
    return names


def _nettie_skip_reason(proj: ExtractedProject, pcb_index: int,
                        net_names: list[str]) -> str:
    """Why a Net Tie placement has nothing to bridge.

    Keyed on the distinct-net count the bridge actually needs.
    :func:`_autoinfer_failure_reason` describes a different guard (the 2-pin
    auto-infer rules) and would tell the user a 3-pad tie failed because of its
    pad count, which the N-pad chain does not care about.
    """
    pads = _pads_by_component_all(proj).get(pcb_index, [])
    if not pads:
        return "the footprint has no pads"
    if not net_names:
        return f"none of its {len(pads)} pad(s) are connected to a net"
    return (
        f"all {len(pads)} pad(s) are on one net ({net_names[0]!r}) - "
        f"there is nothing to bridge"
    )


def _synth_nettie_bridge_for_instance(
    proj: ExtractedProject,
    pcb_index: int,
    schdoc_name: str,
    enabled_layers: list[int],
    result: AnnotationResult,
    net_remap: dict[int, int] | None,
    kind_label: str = "NetTie",
    why: str | None = None,
) -> list[ResistorSpec]:
    """Build low-Ω SERIES specs that short every distinct net on this
    placement together.

    Used for two kinds of part that are electrically a piece of metal:
    Altium Net Tie components (``kind_label="NetTie"``) and 0 Ω links /
    jumpers detected by value or footprint (``kind_label="0R link"``, with
    ``why`` explaining which signal matched). Both emit the same
    :class:`ResistorSpec`, so downstream - the loader's net-merge, the
    viewer's marker overlay and the Setup panel - treats them exactly like a
    hand-written ``PDN_ROLE=SERIES``.
    """
    pcb_des = proj.pcb_components[pcb_index].designator
    role_diag = f"{kind_label} on {pcb_des}"
    net_names = _nettie_net_names(proj, pcb_index)
    if len(net_names) < 2:
        reason = _nettie_skip_reason(proj, pcb_index, net_names)
        result.note_absorbed(
            f"{role_diag} ({schdoc_name}): skipped auto-bridge - {reason}"
        )
        return []
    if why:
        result.note_absorbed(
            f"{role_diag} ({schdoc_name}): auto-bridged as SERIES "
            f"({NET_TIE_BRIDGE_RESISTANCE_OHM * 1e3:g} mΩ) because {why}. "
            f"Bridging {' / '.join(net_names)}. Add PDN_ROLE=SERIES with a "
            f"real PDN_R to override."
        )

    # Resolution failures here are not the user's annotation mistakes: nobody
    # asked for this directive, it was inferred from ComponentKind. Collect
    # into a scratch result and downgrade its errors to warnings, so a Net Tie
    # the bridge cannot resolve does not fail `fypa annotations` in CI or raise
    # a load-time error telling the user to set PDN_N_PINS on a part they never
    # annotated. The advice in those messages still holds for anyone who wants
    # to take over with explicit PDN_* parameters, so it is kept verbatim.
    scratch = AnnotationResult()
    specs: list[ResistorSpec] = []
    # Chain consecutive nets so N nets become N-1 shorts (union-find merge
    # collapses the whole set). Two-pin NetTies take the single pair path.
    for p_net, n_net in zip(net_names, net_names[1:]):
        params = {"PDN_P_NET": p_net, "PDN_N_NET": n_net}
        pair = _resolve_two_terminal(
            proj, pcb_index, params,
            "PDN_P_NET", "PDN_N_NET", "PDN_P_PINS", "PDN_N_PINS",
            enabled_layers, role_diag, scratch,
            net_remap=net_remap,
            schdoc_name=schdoc_name,
        )
        if pair is None:
            continue
        specs.append(ResistorSpec(
            designator=pcb_des,
            schdoc_name=schdoc_name,
            resistance=NET_TIE_BRIDGE_RESISTANCE_OHM,
            p=pair[0],
            n=pair[1],
            channel_index=None,
        ))
    for warning in scratch.warnings:
        result.note_absorbed(warning)
    for err in scratch.errors:
        result.note_absorbed(f"{err} (auto-bridge skipped)")
    if specs:
        result.note_absorbed(
            f"{role_diag} ({schdoc_name}): auto-bridged "
            f"{' ↔ '.join(net_names)} as low-Ω NetTie short "
            f"({NET_TIE_BRIDGE_RESISTANCE_OHM * 1e3:.2g} mΩ)"
        )
    return specs


def _low_ohm_resistor_value(
    parameters: dict[str, str] | None,
    designator: str,
) -> tuple[float, str] | None:
    """``(ohms, value_text)`` when this part is a resistor with a usable value.

    A dedicated ``Resistance`` parameter is trusted on any part. Otherwise the
    generic value (Value / Val / Comment) is only read on an R-designator
    part - a capacitor's "10m" or a fuse's "500mA" must never become a
    resistance. The text must be ohms and nothing else
    (:data:`_OHM_ONLY_VALUE_PATTERN`).
    """
    if not parameters:
        return None
    lowered = {str(k).strip().lower(): v for k, v in parameters.items()}
    text = str(lowered.get("resistance") or "").strip()
    if not text:
        if not _RESISTOR_DESIGNATOR_PATTERN.match(designator.strip()):
            return None
        text = _component_value_text(parameters)
    # Drop a trailing tolerance / power field ("5mR, 1%, 2W").
    text = text.split(",")[0].strip()
    if not text or not _OHM_ONLY_VALUE_PATTERN.match(text):
        return None
    try:
        ohms = parse_si_value(text)
    except ValueError:
        return None
    return ohms, text


def _synth_low_ohm_series_sources(
    proj: ExtractedProject,
    existing: list[PdnParameterSource],
    result: AnnotationResult,
    max_ohm: float | None,
    skip_set: set[str],
    no_auto_bridge: set[str],
) -> list[PdnParameterSource]:
    """Parameter sources for unannotated resistors at or below ``max_ohm``.

    Each becomes ``PDN_ROLE=SERIES`` with its own value as ``PDN_R`` and no
    nets, so the ordinary SERIES parser auto-infers the pair from its two
    pads. Built as *sources* rather than finished directives (unlike the 0 Ω
    bridge) because a link that is not merged has to be visible to everything
    that walks SERIES sources: regulator Vin inference, analysis-group
    union, the open-loop check. The inferred pair is undirected, so the Vin
    walk may cross it either way but never reads power flow out of pad order.

    Skipped: any part with a ``PDN_*`` parameter (schematic or PCB), Net
    Ties, 0 Ω values (the 0 Ω bridge owns those), parts the user opted out
    of in the Bridges tab, and anything not on exactly two pads on two
    different nets.
    """
    if not max_ohm or max_ohm <= 0:
        return []
    covered = {s.lookup_designator.upper() for s in existing}
    covered |= {s.designator.upper() for s in existing}
    sch_by_des: dict[str, object] = {}
    for sch in proj.sch_components:
        sch_by_des.setdefault(sch.designator.upper(), sch)

    out: list[PdnParameterSource] = []
    for pcb_idx, pcb in enumerate(proj.pcb_components):
        lookup_des = pcb.source_designator or pcb.designator
        key = lookup_des.upper()
        if (key in covered or pcb.designator.upper() in covered
                or pcb.designator.upper() in skip_set):
            continue
        sch = sch_by_des.get(key)
        params = (getattr(sch, "parameters", None) or {}) or pcb.parameters or {}
        if _has_any_pdn_params(params) or _has_any_pdn_params(pcb.parameters or {}):
            continue
        if any(_is_nettie_component_kind(getattr(c, "component_kind", 0) or 0)
               for c in (sch, pcb) if c is not None):
            continue
        found = _low_ohm_resistor_value(params, lookup_des)
        if found is None:
            continue
        ohms, text = found
        if ohms <= 0 or ohms > max_ohm or _looks_like_zero_ohm_value(text):
            continue
        schdoc = (getattr(sch, "schdoc_name", None)
                  or _schdoc_for_pcb_instance(proj, pcb_idx, lookup_des))
        if key in no_auto_bridge or pcb.designator.upper() in no_auto_bridge:
            result.note_absorbed(
                f"{pcb.designator}: auto-SERIES disabled by the user "
                f"(Bridges tab) - left open at DC."
            )
            continue
        nets = _autoinfer_2pin_nets(proj, pcb_idx)
        if nets is None:
            result.note_absorbed(
                f"{pcb.designator} ({schdoc}): value {text!r} is at or below "
                f"the {max_ohm * 1e3:g} mΩ auto-SERIES limit but not modelled - "
                f"{_autoinfer_failure_reason(proj, pcb_idx)}. Annotate it "
                f"PDN_ROLE=SERIES with PDN_P_NET / PDN_N_NET to include it."
            )
            continue
        reason = (f"value {text!r} is at or below the "
                  f"{max_ohm * 1e3:g} mΩ auto-SERIES limit")
        result.note_absorbed(
            f"{pcb.designator} ({schdoc}): auto-modelled as SERIES "
            f"{ohms * 1e3:g} mΩ between {nets[0]} / {nets[1]} because its "
            f"{reason}. Annotate it, or disable it in the Bridges tab, to "
            f"override."
        )
        out.append(PdnParameterSource(
            designator=pcb.designator,
            schdoc_name=schdoc,
            parameters={"PDN_ROLE": "SERIES", "PDN_R": repr(float(ohms))},
            pcb_index=pcb_idx,
            sch_lookup_designator=lookup_des,
            auto_reason=reason,
        ))
    return out


def _synth_nettie_directives(
    proj: ExtractedProject,
    enabled_layers: list[int],
    result: AnnotationResult,
    skip_set: set[str],
    net_remap: dict[int, int] | None = None,
    no_auto_bridge: set[str] | None = None,
) -> list[ResistorSpec]:
    """Emit synthetic SERIES bridges for Altium Net Tie schematic components.

    Components with ``ComponentKind`` Net Tie / Net Tie (No BOM) short their
    pads by design. Without PDN annotations FYPA would leave those nets
    disconnected; this pass synthesises a low-Ω SERIES directive per PCB
    placement so the loader's net-merge path collapses them.

    A Net Tie carrying ``ComponentKind`` only on the PCB record - added by ECO,
    or a board opened without its schematics - is picked up too, so the bridge
    does not depend on a matching symbol existing.

    An explicit ``PDN_ROLE`` on the same part wins - auto-bridge is skipped.
    """
    specs: list[ResistorSpec] = []
    # Every placement this pass has decided about, bridged or deliberately not.
    # The PCB sweep at the end consults it so a schematic opt-out is not undone
    # by the same ComponentKind sitting on the footprint record.
    handled_pcb: set[int] = set()
    placed_schdocs = _schdocs_with_pcb_placements(proj)

    def can_bridge(pcb_idx: int) -> bool:
        if pcb_idx in handled_pcb:
            return False
        handled_pcb.add(pcb_idx)
        pcb = proj.pcb_components[pcb_idx]
        # PCB Blanket/ECO PDN_* on the placement overrides auto-bridge,
        # same as schematic PDN_* on the symbol.
        if _has_any_pdn_params(pcb.parameters):
            return False
        des_u = (pcb.source_designator or pcb.designator).upper()
        # The schematic designator opts out every channel of a multi-channel
        # part; the physical one (R101_VCC_HDIO) just that placement.
        if no_auto_bridge and (des_u in no_auto_bridge
                               or pcb.designator.upper() in no_auto_bridge):
            result.note_absorbed(
                f"{pcb.designator}: auto-bridge disabled by the user "
                f"(Bridges tab) - left open at DC. Give it a resistance "
                f"there, or remove the opt-out, to model it as SERIES."
            )
            return False
        return pcb.designator.upper() not in skip_set

    for sch in proj.sch_components:
        if not _is_nettie_component_kind(sch.component_kind):
            continue
        pcb_indices = _find_pcb_instances(proj, sch.designator)
        # Any schematic PDN_* (even incomplete) opts out of auto-bridge so a
        # half-finished annotation is not silently replaced by a merge short.
        # The placements are still marked handled: Altium stamps ComponentKind
        # on the footprint too, so the PCB sweep below would otherwise bridge
        # straight over the user's own directive.
        if _has_any_pdn_params(sch.parameters) or sch.designator.upper() in skip_set:
            handled_pcb.update(pcb_indices)
            continue
        if not pcb_indices:
            # extract_project reads every SchDoc in the .PrjPcb but only one
            # .PcbDoc, so on a multi-board project every Net Tie belonging to
            # another board lands here. Warn only for sheets that placed
            # something on *this* board - otherwise the log fills with notices
            # about parts the user never asked this board to contain.
            if sch.schdoc_name in placed_schdocs:
                result.note_absorbed(
                    f"NetTie {sch.designator} ({sch.schdoc_name}): no PCB "
                    f"placement found - cannot auto-bridge"
                )
            continue
        for pcb_idx in pcb_indices:
            if can_bridge(pcb_idx):
                specs.extend(_synth_nettie_bridge_for_instance(
                    proj, pcb_idx, sch.schdoc_name, enabled_layers,
                    result, net_remap,
                ))

    # PCB-side Net Ties with no schematic counterpart reached above.
    for pcb_idx, pcb in enumerate(proj.pcb_components):
        if pcb_idx in handled_pcb:
            continue
        if not _is_nettie_component_kind(pcb.component_kind):
            continue
        if not can_bridge(pcb_idx):
            continue
        lookup_des = pcb.source_designator or pcb.designator
        specs.extend(_synth_nettie_bridge_for_instance(
            proj, pcb_idx,
            _schdoc_for_pcb_instance(proj, pcb_idx, lookup_des),
            enabled_layers, result, net_remap,
        ))

    # --- 0 Ω links and wire jumpers -------------------------------------
    # Electrically identical to a Net Tie: a part whose whole job is to join
    # two nets with no resistance. Altium does not mark them with a
    # ComponentKind, so they are identified from the part value (or, when
    # that is empty, a link-shaped footprint). Same bridge, same resistance,
    # same override rules - an explicit PDN_* on the part always wins.
    sch_params_by_des: dict[str, dict] = {}
    sch_doc_by_des: dict[str, str] = {}
    for sch in proj.sch_components:
        key = sch.designator.upper()
        sch_params_by_des.setdefault(key, sch.parameters)
        sch_doc_by_des.setdefault(key, sch.schdoc_name)

    for pcb_idx, pcb in enumerate(proj.pcb_components):
        if pcb_idx in handled_pcb:
            continue
        lookup_des = (pcb.source_designator or pcb.designator).upper()
        # Prefer schematic parameters (that is where a library part keeps its
        # Value); fall back to whatever the placement carries.
        params = sch_params_by_des.get(lookup_des) or pcb.parameters
        if _has_any_pdn_params(params or {}):
            handled_pcb.add(pcb_idx)
            continue
        why = _zero_ohm_bridge_reason(params, pcb.footprint)
        if why is None:
            continue
        if not can_bridge(pcb_idx):
            continue
        # Only a genuine two-net part is bridged. A 0 Ω-valued part sitting
        # on one net (or on three, e.g. a multi-way link) is left alone
        # rather than guessed at.
        if len(_nettie_net_names(proj, pcb_idx)) != 2:
            continue
        specs.extend(_synth_nettie_bridge_for_instance(
            proj, pcb_idx,
            sch_doc_by_des.get(lookup_des)
            or _schdoc_for_pcb_instance(proj, pcb_idx, lookup_des),
            enabled_layers, result, net_remap,
            kind_label="0R link", why=why,
        ))
    return specs


# --- public entry -------------------------------------------------------------

# The terminal PDN<n>_SPLIT=NET fans out, per role: the side a multi-output
# part spreads over several nets (each output its own net, one return).
_SPLIT_SIDE_BY_ROLE: dict[str, str] = {
    "SOURCE": "P_PINS", "SINK": "P_PINS",
    "REGULATOR": "OUT_P_PINS", "DRIVER": "OUT_P_PINS",
}
# Not copied onto the channels a split creates: the role is written out
# explicitly, SPLIT is consumed, the pin allowlists are part-wide, and a
# QUIESCENT draw belongs to the part once, not once per output (it stays on
# the channel that was split).
_SPLIT_NOT_COPIED: frozenset[str] = (
    frozenset({"ROLE", "SPLIT", "QUIESCENT"}) | _PART_WIDE_PIN_FILTER_SUFFIXES
)


def _is_split_key(key: str) -> bool:
    m = _INDEXED_KEY_RE.match(str(key).strip())
    return m is not None and m.group(2).strip().upper() == "SPLIT"


def _split_channels_by_net(
    proj: ExtractedProject,
    comp: PdnParameterSource,
    result: AnnotationResult,
) -> dict[str, str]:
    """``comp``'s parameters with every ``PDN<n>_SPLIT=NET`` channel fanned out.

    The channel's pin list (``P_PINS`` for SOURCE / SINK, ``OUT_P_PINS`` for
    REGULATOR / DRIVER) is grouped by the net each pin sits on. The first
    group stays on the channel; each further group becomes a new indexed
    channel - numbered after the highest index the part already uses - with
    the same role and parameters (its value is not divided: ``PDN_I=30mA``
    over eight nets is eight 30 mA loads). A QUIESCENT draw stays on the
    original channel only. The SPLIT keys themselves are consumed.
    """
    params = comp.parameters
    out = {k: v for k, v in params.items() if not _is_split_key(k)}
    part_role = _part_role_default(params)
    grouped = _resolve_channel_roles(
        params, part_role, comp.designator, AnnotationResult(),
        report_errors=False,
    )
    pcb_indices = _pcb_indices_for_source(comp, proj)
    used = {
        int(m.group(1)) for k in params
        if (m := _INDEXED_KEY_RE.match(str(k).strip())) and m.group(1)
    }
    next_idx = max(used, default=0) + 1
    pads_by = _pads_by_component_all(proj)
    for role, idxs in grouped.items():
        for idx in idxs:
            raw = _channel_get(params, "SPLIT", idx, role)
            if raw is None or not str(raw).strip():
                continue
            key = _channel_key("SPLIT", idx)
            label = _channel_label(comp.lookup_designator, idx)
            if raw.strip().upper() != "NET":
                _append_error_once(
                    result, f"{label}: {key}={raw!r} - the only split is NET")
                continue
            side = _SPLIT_SIDE_BY_ROLE.get(role)
            if side is None:
                _append_error_once(
                    result,
                    f"{label}: {key} applies to SOURCE / SINK / REGULATOR / "
                    f"DRIVER channels, not {role} (ignored)",
                )
                continue
            side_key = _channel_key(side, idx)
            mat = _materialize_channel_params(params, idx, role)
            pins = _split_pin_list(_ci_get(mat, side_key))
            if not pins:
                _append_error_once(
                    result,
                    f"{label}: {key}=NET makes one channel per net of "
                    f"{side_key}, but the channel has no {side_key}",
                )
                continue
            if not pcb_indices:
                continue  # the role parser reports the unplaced part
            partitions: list[list[list[str]]] = []
            for ix in pcb_indices:
                net_of: dict[str, int] = {}
                for p in pads_by.get(ix, ()):
                    if p.net_index != NO_NET:
                        net_of.setdefault(p.designator.upper(), p.net_index)
                missing = [pin for pin in pins if pin.upper() not in net_of]
                if missing:
                    _append_error_once(
                        result,
                        f"{label}: {side_key} pin(s) {missing} have no net on "
                        f"{proj.pcb_components[ix].designator} - {key}=NET "
                        f"cannot group them",
                    )
                    partitions = []
                    break
                by_net: dict[int, list[str]] = {}
                for pin in pins:
                    by_net.setdefault(net_of[pin.upper()], []).append(pin)
                partitions.append(list(by_net.values()))
            if not partitions:
                continue
            if any(part != partitions[0] for part in partitions[1:]):
                _append_error_once(
                    result,
                    f"{label}: {key}=NET - {side_key} groups into different "
                    f"nets on different placements of {comp.lookup_designator}; "
                    f"give each output its own channel instead",
                )
                continue
            groups = partitions[0]
            if len(groups) < 2:
                continue
            channel_vals: dict[str, str] = {}
            for k, v in mat.items():
                m = _INDEXED_KEY_RE.match(str(k).strip())
                if m is None:
                    continue
                ch = int(m.group(1)) if m.group(1) else None
                suffix = m.group(2).strip().upper()
                if ch == idx and suffix not in _SPLIT_NOT_COPIED:
                    channel_vals[suffix] = v
            _ci_set(out, side_key, ",".join(groups[0]))
            made = [f"#{idx if idx is not None else '-'} pins {','.join(groups[0])}"]
            for group in groups[1:]:
                new = next_idx
                next_idx += 1
                for suffix, v in channel_vals.items():
                    out[_channel_key(suffix, new)] = v
                out[_channel_key("ROLE", new)] = role
                out[_channel_key(side, new)] = ",".join(group)
                if role in ("REGULATOR", "DRIVER"):
                    out[_channel_key("QUIESCENT", new)] = "0"
                made.append(f"#{new} pins {','.join(group)}")
            note = (
                f"{label}: {key}=NET made one {role} channel per net of "
                f"{side_key}: {'; '.join(made)}"
            )
            if note not in result.infos:
                result.infos.append(note)
    return out


def _expand_split_channels(
    proj: ExtractedProject,
    sources: list[PdnParameterSource],
    result: AnnotationResult,
) -> list[PdnParameterSource]:
    """Fan out ``PDN<n>_SPLIT=NET`` channels (see :func:`_split_channels_by_net`).

    Runs on the parameter sources before anything reads their channels, so
    every later pass - roles, supply voltages, the parsers - sees ordinary
    indexed channels with their own labels.
    """
    out: list[PdnParameterSource] = []
    for comp in sources:
        if any(_is_split_key(k) for k in comp.parameters):
            comp = replace(
                comp, parameters=_split_channels_by_net(proj, comp, result))
        out.append(comp)
    return out


def parse_annotations(proj: ExtractedProject,
                      enabled_layers: list[int] | None = None,
                      skip_designators: set[str] | None = None,
                      net_remap: dict[int, int] | None = None,
                      no_auto_bridge: set[str] | None = None,
                      auto_series_max_ohm: float | None = DEFAULT_AUTO_SERIES_MAX_OHM,
                      ) -> AnnotationResult:
    """Scan schematic and PCB components for PDN_* parameters and build directives.

    `enabled_layers` is the Top→Bottom-ordered list of copper layer ids
    (from :meth:`ExtractedProject.enabled_copper_layer_ids`). If omitted we
    compute it ourselves.

    `skip_designators` is an optional case-insensitive set of designators
    to skip entirely. Used by the loader's net-merge pre-pass: SERIES
    directives that were identified as net-merging shorts on the first
    parse are skipped on the second parse (after the merge has been
    applied), because both their pins would now resolve to the same net.

    `net_remap` is an optional ``{non_canonical_net_index:
    canonical_net_index}`` map applied after every ``_net_index_by_name``
    lookup. Used by the loader's net-merge pre-pass so user annotations
    that reference EITHER the canonical or the non-canonical merged name
    still resolve to the correct (canonical) net index - pads on the
    merged net have all been remapped to the canonical index.

    `no_auto_bridge` is an optional case-insensitive set of designators the
    user has explicitly told the tool not to short automatically. Net Ties
    and 0 Ω links are otherwise bridged on sight; a part listed here is left
    open at DC. This is the only way to veto an auto-bridge, because the
    bridge (and the net merge that absorbs it) happens here, long before any
    editor directive is applied. It also vetoes the low-value resistor
    auto-SERIES below.

    `auto_series_max_ohm`: unannotated resistors whose value is at or below
    this many ohms are modelled as SERIES with their own value (see
    :func:`_synth_low_ohm_series_sources`). ``None`` or 0 turns it off.
    """
    if enabled_layers is None:
        enabled_layers = proj.enabled_copper_layer_ids()
    if not enabled_layers:
        return AnnotationResult(errors=[
            "no enabled copper layers - cannot place terminals"
        ])

    result = AnnotationResult()
    seen_designators: set[str] = set()
    skip_set: set[str] = {d.upper() for d in (skip_designators or set())}

    # Designators that already carry a role on the PCB (Blanket/ECO path).
    # SchLib pin-filter-only symbols for those parts are the expected
    # workflow and their filters ARE applied to the PCB directive (see
    # _merge_sch_pin_filters) - do not INFO about a "missing" sch-side one.
    pcb_annotated_designators: set[str] = {
        (pcb.source_designator or pcb.designator).upper()
        for pcb in proj.pcb_components
        if _is_pdn_annotated(pcb.parameters)
    }
    seen_info_keys: set[tuple[str, str]] = set()

    for comp in proj.sch_components:
        des_u = comp.designator.upper()
        _record_unannotated_pdn_params(
            result,
            where=f"{comp.designator} ({comp.schdoc_name})",
            params=comp.parameters,
            suppress_info=des_u in pcb_annotated_designators,
            info_dedupe_key=(des_u, Path(comp.schdoc_name).name.lower()),
            seen_info_keys=seen_info_keys,
        )
    for pcb in proj.pcb_components:
        lookup = pcb.source_designator or pcb.designator
        _record_unannotated_pdn_params(
            result,
            where=f"{pcb.designator} (PCB, from {lookup})",
            params=pcb.parameters,
        )

    parameter_sources = _iter_pdn_parameter_sources(proj, result=result)
    _warn_orphan_sheet_overrides(proj, result)
    _warn_ambiguous_hierpath_sheet_symbols(proj, result)
    parameter_sources = _expand_sheet_bound_parameter_sources(
        proj, parameter_sources, result,
    )
    parameter_sources = _expand_split_channels(proj, parameter_sources, result)
    no_auto_bridge_u = {d.strip().upper() for d in (no_auto_bridge or set())}
    # Low-value resistors FYPA models on its own. Kept out of the main loop
    # below (parsed separately so their failures stay warnings), but every
    # whole-design pass over SERIES sources has to see them.
    auto_series_sources = _synth_low_ohm_series_sources(
        proj, parameter_sources, result, auto_series_max_ohm,
        skip_set, no_auto_bridge_u,
    )
    all_sources = parameter_sources + auto_series_sources

    supply_map, declared_supply = _collect_supply_voltages_by_net(
        parameter_sources, proj, net_remap=net_remap,
    )
    series_graph = _collect_series_upstream_map(
        all_sources, proj, net_remap=net_remap,
        skip_designators=skip_set,
    )
    for net in series_graph.ambiguous:
        if net not in declared_supply:
            supply_map.pop(net, None)

    for comp in parameter_sources:
        if comp.designator.upper() in skip_set:
            continue  # Absorbed by net-merge pre-pass - see fypa.altium.loader.
        discovery = _discovery_pdn_params(comp, proj)
        role_raw = _ci_get(discovery, ROLE_KEY)
        if role_raw is None:
            if not _has_indexed_role_params(discovery):
                continue
            role = ""
        else:
            role = role_raw.strip().upper()
            if role not in VALID_ROLES:
                result.errors.append(
                    f"{comp.designator} ({comp.schdoc_name}): unknown "
                    f"PDN_ROLE={role_raw!r} - must be one of "
                    f"{sorted(VALID_ROLES)}"
                )
                continue

        # A designator with a SOURCE in one schdoc and SINK in another would be
        # ambiguous - flag duplicates (schematic logical designators only).
        key = comp.lookup_designator.upper()
        if comp.pcb_index is None and key in seen_designators:
            result.warnings.append(
                f"{comp.designator}: appears in multiple schdocs with PDN_ROLE - "
                f"only the first occurrence is used"
            )
            continue
        if comp.pcb_index is None:
            seen_designators.add(key)

        _warn_unknown_pdn_params(
            replace(comp, parameters=discovery) if discovery != comp.parameters
            else comp,
            role, result,
        )

        # Split the part's channels by effective role (part-wide PDN_ROLE, or
        # a per-channel PDN<n>_ROLE override) and dispatch each group to its
        # role parser. A uniform-role part yields a single group, so single-
        # and multi-channel same-role parts behave exactly as before; a mixed
        # part (source + sink on one component) yields one group per role.
        channel_roles = _resolve_channel_roles(
            discovery, role, comp.designator, result,
        )
        if not channel_roles:
            # No resolvable channels - call the part-role parser so it emits
            # the role-appropriate "missing PDN_V / PDN_I / …" diagnostic.
            if not role:
                continue
            parser_kw = {
                "net_remap": net_remap,
                "supply_map": supply_map,
                "series_graph": series_graph,
            }
            if role in ("REGULATOR", "DRIVER"):
                parser_kw["declared_supply"] = declared_supply
            specs = _PARSER_BY_ROLE[role](
                comp, proj, enabled_layers, result, **parser_kw,
            )
            result.directives.extend(specs)
        else:
            for chan_role, idxs in channel_roles.items():
                parser_kw = {
                    "net_remap": net_remap,
                    "supply_map": supply_map,
                    "only_indices": idxs,
                    "series_graph": series_graph,
                }
                if chan_role in ("REGULATOR", "DRIVER"):
                    parser_kw["declared_supply"] = declared_supply
                specs = _PARSER_BY_ROLE[chan_role](
                    comp, proj, enabled_layers, result, **parser_kw,
                )
                # Every parser returns a list - empty if the directive failed
                # to resolve, one element per resolved channel otherwise.
                result.directives.extend(specs)

    # Auto-SERIES resistors. Nobody annotated these, so a part that fails to
    # resolve is a warning, not an error that blocks the solve; and the
    # parser's "auto-inferred P/N nets" warning is dropped because the
    # synthesis note already names the nets.
    for comp in auto_series_sources:
        scratch = AnnotationResult()
        specs = _parse_resistance(
            comp, proj, enabled_layers, scratch,
            net_remap=net_remap, supply_map=supply_map,
            series_graph=series_graph,
        )
        for w in scratch.warnings:
            if ": auto-inferred " not in w:
                result.warnings.append(w)
        for err in scratch.errors:
            result.note_absorbed(f"{err} (auto-SERIES skipped)")
        result.directives.extend(
            replace(s, auto_reason=comp.auto_reason) for s in specs
        )

    # Altium Net Ties short their pads by ComponentKind - synthesise low-Ω
    # SERIES bridges so the loader merge path connects those nets without
    # requiring a PDN_ROLE=SERIES on every NetTie symbol.
    result.directives.extend(_synth_nettie_directives(
        proj, enabled_layers, result, skip_set, net_remap=net_remap,
        no_auto_bridge=no_auto_bridge_u,
    ))

    # External-FET SMPS binding: consume PathSpec directives, emit
    # ResistorSpec bridges and update host RegulatorSpec with switch legs.
    from fypa.altium.smps_stage import (
        finalize_freewheel_diodes,
        finalize_smps_stages,
    )

    finalize_smps_stages(result, proj, net_remap=net_remap)
    # Non-synchronous buck: consume FreewheelSpec directives into a
    # "freewheel" switch leg on the host regulator.
    finalize_freewheel_diodes(result, proj, net_remap=net_remap)

    # Remote sense behind SERIES parts, now that every SERIES part is known.
    _follow_series_sense(result, proj)

    # Cross-directive checks (mode consistency, open-loop) + return grouping.
    _validate_directive_groups(result, proj, all_sources)
    return result


# --- self-check ---------------------------------------------------------------

def _describe_terminal(label: str, term: TerminalSpec) -> str:
    parts = []
    for p in term.pins:
        pad = (
            f"{p.component_designator}-{p.pad_designator}"
            if p.component_designator else p.pad_designator
        )
        parts.append(
            f"{pad}@layer{p.layer_id}({p.point.x:.2f},{p.point.y:.2f})"
        )
    return f"    {label:<8} pins: {', '.join(parts) if parts else '(none)'}"


def _describe_terminal_n(term: TerminalSpec | None) -> str:
    """N-terminal line - single-net directives have an ideal return instead."""
    if term is None:
        return f"    {'N':<8} (ideal 0 Ω return - single-net check)"
    return _describe_terminal("N", term)


def _describe_directive(d: DirectiveSpec) -> str:
    label = _channel_label(d.designator, getattr(d, "channel_index", None))
    head = f"  {type(d).__name__:<14} {label}  ({d.schdoc_name})"
    if isinstance(d, SourceSpec):
        return head + f"  V={d.voltage:g} V\n" + \
            _describe_terminal("P", d.p) + "\n" + _describe_terminal_n(d.n)
    if isinstance(d, SinkSpec):
        return head + f"  I={d.current:g} A\n" + \
            _describe_terminal("P", d.p) + "\n" + _describe_terminal_n(d.n)
    if isinstance(d, ResistorSpec):
        return head + f"  R={d.resistance:g} Ω\n" + \
            _describe_terminal("P", d.p) + "\n" + _describe_terminal("N", d.n)
    if isinstance(d, PathSpec):
        host = f", host={d.smps_host}" if d.smps_host else ""
        return head + f"  R={d.resistance:g} Ω{host}\n" + \
            _describe_terminal("P", d.p) + "\n" + _describe_terminal("N", d.n)
    if isinstance(d, FreewheelSpec):
        host = f", host={d.smps_host}" if d.smps_host else ""
        return head + f"  D={d.duty:g}{host}\n" + \
            _describe_terminal("P", d.p) + "\n" + _describe_terminal("N", d.n)
    if isinstance(d, RegulatorSpec):
        extra = ""
        if d.regulator_type:
            extra = f", type={d.regulator_type}"
            if d.regulator_type == "SMPS":
                extra += f", eff={d.efficiency:g}"
            if d.adaptive_gain_eligible:
                extra += ", adaptive"
        if d.smps_topology:
            extra += f", topo={d.smps_topology}"
        if d.switch_path_legs:
            extra += f", {len(d.switch_path_legs)} LS leg(s)"
        if d.cut_resistance is not None:
            extra += f", Rcut={d.cut_resistance:g} Ω"
        if d.freewheel_duty is not None:
            extra += f", freewheel D={d.freewheel_duty:g}"
        return head + f"  V={d.voltage:g} V, gain={d.gain:g}{extra}\n" + \
            _describe_terminal("OUT_P", d.out_p) + "\n" + _describe_terminal("OUT_N", d.out_n) + "\n" + \
            _describe_terminal("IN_P", d.in_p) + "\n" + _describe_terminal("IN_N", d.in_n)
    return head


if __name__ == "__main__":
    import sys
    from fypa.altium.extract import extract_project

    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    if len(sys.argv) != 2:
        print("usage: python -m fypa.altium.annotations PATH_TO.PrjPcb", file=sys.stderr)
        sys.exit(2)

    proj = extract_project(sys.argv[1])
    result = parse_annotations(proj)
    print(result.summary())
    print()
    for d in result.directives:
        print(_describe_directive(d))
    sys.exit(0 if result.ok else 1)

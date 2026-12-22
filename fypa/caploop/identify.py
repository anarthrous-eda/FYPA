"""Decoupling-capacitor identification and per-cap geometry bundling.

Finds every decoupling capacitor (a two-terminal C-designator component
connected across two power rails, where GND counts as a rail), associates
each side's escape vias, selects the reference plane-pair cavity, and parses
the informational part values - everything the tier engines and the
Capacitors tab consume.

Detection is heuristic (designator prefix ``C`` + digit, exactly two nets,
both rail-grouped) with per-cap user overrides layered on top: an exclude
drops a detected cap from the analysis (kept in the list, ``included=False``,
so the GUI can show it greyed out), an include forces a structurally-valid
cap through even when its nets aren't in any annotated rail group.
"""

from __future__ import annotations

import dataclasses
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import shapely
import shapely.geometry
import shapely.geometry.base
import shapely.ops

from fypa.altium.annotations import _SI_PREFIXES, parse_si_value
from fypa.altium.extract import (
    NO_NET,
    ExtractedProject,
    RawPad,
    RawPcbComponent,
)
from fypa.altium.loader import _layer_z_centers_mm, _via_pad_layer_span
from fypa.altium_geometry import _pad_polygon
from fypa.caploop.constants import CapLoopSettings
from fypa.caploop.packages import detect_package
from fypa.topology.net_aliases import is_gnd_alias

# Altium layer ids (see fypa.altium_geometry / fypa.altium.annotations).
MULTI_LAYER_PAD_LAYER_ID: int = 74
TOP_LAYER_ID: int = 1
BOTTOM_LAYER_ID: int = 32

_CAP_DESIGNATOR_RE = re.compile(r"^C\d", re.IGNORECASE)

# Parameter keys tried, in order, for the informational part values. Altium
# libraries are conventions, not schemas - miss on all of them just leaves
# the table cell blank.
_CAPACITANCE_KEYS = ("Capacitance", "Value", "Val", "Comment")
_VOLTAGE_KEYS = ("Voltage", "Voltage Rating", "Rated Voltage",
                 "VoltageRating", "VRating")

# Plausibility bands: a token that parses outside these is some other
# quantity (a resistance, a percentage, a temperature grade), not the value
# we're after.
_CAPACITANCE_BAND_F = (1e-13, 1.0)
_VOLTAGE_BAND_V = (1.0, 1000.0)

_TOKEN_SPLIT_RE = re.compile(r"[\s/,;|]+")
# A magnitude with no unit of its own - the left half of a spaced "100 nF".
# Scientific mantissas count: "1e3" is a bare number, not a lettered token,
# and treating it as lettered left "1e3 uF 16V" unparseable.
_BARE_NUMBER_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")
# A plausible right half: letters only. Excludes "%" (a tolerance field) and
# anything carrying digits (a case code, a neighbouring value).
_UNIT_TOKEN_RE = re.compile(r"^[A-Za-zµμΩ]+$")


@dataclass(frozen=True, slots=True)
class EscapeVia:
    """One via (or through-hole pad bore) carrying a cap pad's current into
    the stack. ``via_index`` indexes ``extracted.vias``; ``-1`` marks a
    through-hole pad acting as its own escape.

    Two distances, because they answer different questions. ``dist_mm`` (to
    the nearest pad *centre*) drives the search and cluster window - it is
    the stable "is this via near this pad" measure. ``escape_mm`` (to the
    nearest pad *boundary*, zero when the via lands inside the pad) is the
    physical length of the escape run, and is what the inductance model and
    the long-escape flag use. On a 1206 pad the two differ by ~0.8 mm, so
    using the centre distance would charge a via-in-pad for an escape it
    never makes.
    """
    via_index: int
    x_mm: float
    y_mm: float
    dist_mm: float            # to the nearest pad centre of its side
    escape_mm: float          # to the nearest pad edge (0 = via in pad)
    drill_mm: float
    span: tuple[int, ...]     # enabled copper layer ids the barrel bridges
    is_pad_hole: bool = False
    # A capacitor's run to this via: where it leaves the pad (the via itself
    # when that is in the pad) and how wide the copper is from there on. None
    # when not worked out - a device's vias, or no pad outline.
    entry_xy: tuple[float, float] | None = None
    width_mm: float | None = None
    # The same short of the copper round the via, and that copper's radius.
    trace_mm: float | None = None
    land_mm: float = 0.0


@dataclass(frozen=True, slots=True)
class CavityRef:
    """The reference plane pair (rail copper on one layer, return copper on
    another) the cap's loop closes through. Z values are copper-layer centres
    from :func:`fypa.altium.loader._layer_z_centers_mm` (origin at the top
    copper surface, growing downward)."""
    layer_rail: int
    layer_return: int
    name_rail: str
    name_return: str
    z_rail_mm: float
    z_return_mm: float
    h_cav_mm: float           # dielectric gap between the two copper faces
    depth_mm: float           # dielectric between the outer copper and the
                              # nearer plane, plus any layers in between
    both_planes: bool         # both layers are Altium internal planes
    near_copper_mm: float = 0.0    # thickness of the nearer plane


@dataclass(frozen=True, slots=True)
class CapInstance:
    """One decoupling capacitor with everything the tier engines need."""
    component_index: int
    designator: str           # physical (PCB) designator - the override key
    source_designator: str
    footprint: str
    # Imperial SMD case code parsed from the footprint ("0402"), or None for a
    # part the package library can't classify - a tantalum brick, an
    # electrolytic. The impedance model needs an explicit per-part ESL/ESR
    # override for those.
    package: str | None
    center_xy: tuple[float, float]
    mount_layer_id: int       # TOP_LAYER_ID or BOTTOM_LAYER_ID
    rail_net: str             # power side (display rail)
    return_net: str           # GND-ish side
    rail_group: str           # rail-group primary name (rail filter key)
    pads_rail: tuple[int, ...]      # indices into extracted.pads
    pads_return: tuple[int, ...]
    # Current-carrying width of each side's pad (its narrow dimension) - the
    # escape term's ``w``. Captured here so the tier engines never need the
    # ExtractedProject.
    pad_width_rail_mm: float
    pad_width_return_mm: float
    vias_rail: tuple[EscapeVia, ...]
    vias_return: tuple[EscapeVia, ...]
    cavity: CavityRef | None
    capacitance_f: float | None
    voltage_rating_v: float | None
    design_voltage_v: float | None
    target_label: str | None        # directive label ("U5" / "U5#1")
    target_pins: tuple[dict, ...]   # metadata pin dicts of the target's P terminal
    target_pins_n: tuple[dict, ...]  # …and its return terminal (Tier-3 IC loop)
    target_is_override: bool
    flags: tuple[str, ...]
    included: bool = True
    # True when detection alone (two rail-grouped nets) would have found
    # this cap - False when only a force-include override admitted it. The
    # GUI needs the distinction: clearing the override on a forced cap
    # removes it from the analysis entirely, so re-checking its box must
    # write ``include=True``, not ``None``.
    auto_detected: bool = True
    # Dielectric code read from the part's parameters ("X7R", "C0G", …), for
    # DC-bias derating and the dissipation factor; None when none is named.
    dielectric: str | None = None
    # Manufacturer part number from the part's parameters, for grouping
    # capacitors by part on Capacitor Models; None when none is named.
    part_number: str | None = None
    # Where the part's current meets each pad - the middle of the end that
    # faces the other pad, rail then return - and how wide the pads are across
    # that line. None when the pads have no outline.
    body_ends: tuple[tuple[float, float], tuple[float, float]] | None = None
    body_width_mm: float | None = None
    # Outlines of the pads, rail side then return side, and the thickness of
    # the copper they are in.
    pad_outlines: tuple[tuple[tuple[tuple[float, float], ...], ...],
                        tuple[tuple[tuple[float, float], ...], ...]] | None = None
    mount_copper_mm: float = 0.0


# --- part-value parsing ---------------------------------------------------

def _ci_param(params: dict[str, str], key: str) -> str | None:
    """Case-insensitive, whitespace-trimmed parameter lookup (Altium sheets
    routinely carry stray spaces on names and values)."""
    key_l = key.strip().lower()
    for k, v in params.items():
        if str(k).strip().lower() == key_l:
            text = str(v).strip()
            return text or None
    return None


def _case_folded_first(token: str) -> bool:
    """Whether ``token``'s lower-cased reading should be tried before its literal.

    SI prefixes are case-sensitive ("n" is nano, "N" is nothing) but Altium
    comments are routinely upper-cased, so a folded retry is needed either way.
    It cannot be a blind *fallback*, though: :func:`_apply_si_suffix` silently
    drops a leading letter it does not recognise, so "0.1UF" parses literally
    as 0.1 - farads, and inside the capacitance band - and the correct 1e-7
    reading is never reached. That is a factor of a million on the commonest
    decoupling values (only magnitudes ≤ 1.0 stay in band, so 0.1/0.22/0.47/1
    break while 2.2 and 10 do not).

    So when the token carries an upper-case letter whose lower-case form is a
    real SI prefix, the folded reading is what the author meant. "M" is
    excluded: M(ega) and m(illi) are both valid, genuinely ambiguous, and the
    band is what disambiguates them.
    """
    return any(
        c != "M" and c.isupper() and c.lower() in _SI_PREFIXES
        for c in token
    )


def _parse_banded_tokens(
    text: str,
    band: tuple[float, float],
    require_char: str | None = None,
    exclude_char: str | None = None,
    merge_unit: str | None = None,
) -> float | None:
    """First token of ``text`` that parses inside ``band``.

    Tokens are split on whitespace and common separators so composite value
    strings ("0.1uF/16V", "CAP CER 100NF 25V X7R") yield their parts. A token
    must contain a letter (an SI prefix or unit) - a bare number like "0.1"
    is unit-ambiguous (µF by convention, F by SI) and is skipped rather than
    guessed. ``require_char`` restricts to tokens containing that character
    (only "16V"-style tokens count as voltages); ``exclude_char`` drops
    tokens containing it (a "0.5V" token must not be read as 0.5 F).

    Every token is tried **standalone first**, and only if none parses are
    bare numbers retried joined to the token that follows. The order matters:
    an Altium comment often puts the case code before the value ("CAP CER 0402
    100N 50V"), and merging first makes "0402"+"100N" parse as 402100 n → 4e-4
    F, beating the 100 nF the author wrote - 4000× high, and fed straight into
    the impedance model by :func:`~fypa.caploop.impedance.cap_branch`.

    ``merge_unit`` enables that fallback and names the unit letter the partner
    token must end with ("f" for capacitance, "v" for voltage). Without it a
    tolerance field ("0.1 %"), a neighbouring value ("0.1 5") or an unrelated
    quantity ("100 mOhm") would all be read as a capacitance.
    """
    lo, hi = band
    text = str(text).strip()
    if not text:
        return None

    def _try_token(token: str) -> float | None:
        if not token:
            return None
        token_l = token.lower()
        if require_char is not None and require_char not in token_l:
            return None
        if exclude_char is not None and exclude_char in token_l:
            return None
        candidates = (
            (token_l, token) if _case_folded_first(token) else (token, token_l)
        )
        for candidate in candidates:
            try:
                value = parse_si_value(candidate)
            except ValueError:
                continue
            if lo <= value <= hi:
                return value
        return None

    tokens = [t for t in _TOKEN_SPLIT_RE.split(text) if t]

    # Pass 1 - each token on its own. Magnitude and unit are already together
    # in the common case, and going first is what stops a numeric case code
    # from swallowing the value token behind it.
    for token in tokens:
        if any(c.isalpha() for c in token):
            hit = _try_token(token)
            if hit is not None:
                return hit

    # Pass 2 - nothing stood alone, so an Altium ``Value`` field has probably
    # separated magnitude from unit ("100 nF", "2.2 µF", "1e3 uF").
    if merge_unit is None:
        return None
    for number, unit in zip(tokens, tokens[1:]):
        if not _BARE_NUMBER_RE.match(number):
            continue
        if not _UNIT_TOKEN_RE.match(unit):
            continue
        if not unit.lower().endswith(merge_unit):
            continue
        hit = _try_token(f"{number} {unit}")
        if hit is not None:
            return hit
    return None


# Parameter names a manufacturer part number is stored under, most specific
# first (Altium libraries, octopart / supplier plug-ins, KiCad fields). The
# viewer lets the user edit this list (Settings > Capacitor part number); this
# is the built-in default it starts from and resets to.
DEFAULT_PART_NUMBER_KEYS: tuple[str, ...] = (
    "Manufacturer Part Number", "Manufacturer Part Number 1",
    "Mfr Part Number", "Mfr. Part Number", "MPN", "Manufacturer_PN",
    "Part Number", "PartNumber", "MFR_PN", "Mfr_PN", "PN",
    # Some Altium libraries keep the MPN here.
    "Part Name",
)


def part_number_of(*param_dicts, keys: Sequence[str] | None = None) -> str | None:
    """The part's manufacturer part number, or None.

    ``keys`` are the parameter names tried, in priority order (matched
    without regard to case); ``None`` uses :data:`DEFAULT_PART_NUMBER_KEYS`.
    Each dict is searched with every key before the next dict is tried."""
    keys = DEFAULT_PART_NUMBER_KEYS if keys is None else keys
    for params in param_dicts:
        if not params:
            continue
        for key in keys:
            text = _ci_param(params, key)
            if text and text.strip() and text.strip() not in ("*", "-"):
                return text.strip()
    return None


def parse_cap_params(
    pcb_comp: RawPcbComponent,
    sch_params: dict[str, str] | None,
) -> tuple[float | None, float | None]:
    """Heuristic (capacitance_F, voltage_rating_V) from component parameters.

    Unparseable values return ``None`` (blank cell), not an error.

    ``capacitance_F`` is NOT informational: :func:`fypa.caploop.impedance.
    cap_branch` feeds it straight into ``branch_impedance``, so a wrong parse
    is a wrong PDN impedance curve rather than a wrong table cell. Guessing is
    therefore worse than returning ``None`` - a blank excludes the part from
    the model and says so. (``voltage_rating_V`` is display-only.)
    """
    param_dicts = [d for d in (sch_params, pcb_comp.parameters) if d]

    capacitance = None
    for params in param_dicts:
        for key in _CAPACITANCE_KEYS:
            text = _ci_param(params, key)
            if text is None:
                continue
            capacitance = _parse_banded_tokens(
                text, _CAPACITANCE_BAND_F, exclude_char="v",
                merge_unit="f")
            if capacitance is not None:
                break
        if capacitance is not None:
            break

    voltage = None
    for params in param_dicts:
        for key in _VOLTAGE_KEYS + _CAPACITANCE_KEYS:
            text = _ci_param(params, key)
            if text is None:
                continue
            voltage = _parse_banded_tokens(
                text, _VOLTAGE_BAND_V, require_char="v", merge_unit="v")
            if voltage is not None:
                break
        if voltage is not None:
            break

    return capacitance, voltage


# --- escape-via association -------------------------------------------------

def _via_arrays(extracted: ExtractedProject
                ) -> tuple[np.ndarray, np.ndarray]:
    """Via centres and nets as arrays. Callers that look up many parts
    compute this once and pass it to :func:`associate_escape_vias`. (A
    module-level cache holding the design alive was tried and dropped: it
    kept every loaded design - and what hangs off it - reachable, which
    corrupted the heap at garbage collection in the Qt test suite.)"""
    vias = extracted.vias
    xy = np.asarray([(v.center.x, v.center.y) for v in vias],
                    dtype=np.float64).reshape(-1, 2)
    net = np.asarray([v.net_index for v in vias], dtype=np.int64)
    return xy, net


def associate_escape_vias(
    pads: list[RawPad],
    extracted: ExtractedProject,
    side_net_indices: set[int],
    enabled_layers: list[int],
    settings: CapLoopSettings,
    mount_layer_id: int | None = None,
    via_arrays: tuple[np.ndarray, np.ndarray] | None = None,
) -> tuple[EscapeVia, ...]:
    """Escape vias serving one side (one net group) of a capacitor.

    Distance-threshold clustering: candidate vias share the side's net group
    and lie within ``escape_via_search_mm`` of a pad centre. The cluster
    keeps candidates within ``escape_via_max_dist_mm`` AND within
    ``escape_cluster_slack ×`` the nearest candidate's distance (floored at
    a pad-adjacent 0.3 mm so a via-in-pad at distance 0 doesn't collapse the
    window) - the slack window is what rejects a stitching field that
    happens to fall inside the search radius. With nothing inside the tight
    radius, the single nearest candidate within the search radius is used
    (the caller flags it as a long escape). Through-hole pads are their own
    escape at distance 0.

    ``mount_layer_id`` is the layer the pads sit on. A via whose barrel does
    not reach that layer cannot take current off the pad, however close it
    looks from above - buried and far-side vias routinely sit within a
    millimetre of a pad on the opposite face. Without this filter a
    bottom-mounted cap happily "escapes" through a layer 2-15 buried via and
    is charged the full board thickness of escape inductance. Only *direct*
    escapes are returned; a stacked continuation via (pad → L15 → L3) is not
    a parallel barrel and is found instead by :func:`expand_reachable_layers`.

    Trace-following was considered and rejected: at sub-3 mm length scales it
    duplicates the geometry-union work for marginal accuracy.
    """
    escapes: list[EscapeVia] = []
    for pad in pads:
        if pad.hole_mm > 0.0 and pad.is_plated and (
                pad.is_through_hole
                or pad.layer_id == MULTI_LAYER_PAD_LAYER_ID):
            escapes.append(EscapeVia(
                via_index=-1,
                x_mm=pad.center.x, y_mm=pad.center.y,
                dist_mm=0.0, escape_mm=0.0,
                drill_mm=pad.hole_mm,
                span=tuple(enabled_layers),
                is_pad_hole=True,
            ))

    # Pad outlines, for the edge distance. Falls back to the pad's inscribed
    # radius when the polygon can't be built, so a missing outline degrades
    # to a slightly conservative escape length rather than crashing.
    pad_polys = []
    for pad in pads:
        try:
            poly = _pad_polygon(pad, pad.layer_id)
        except Exception:  # pragma: no cover - defensive
            poly = None
        pad_polys.append(poly)

    def _edge_distances(xy: np.ndarray) -> np.ndarray:
        """Distance from each point to the nearest pad edge (0 inside a
        pad), all points at once: on a device with hundreds of pins the
        point-by-point loop was the slowest step of placing a probe."""
        best = np.full(xy.shape[0], np.inf)
        if xy.shape[0] == 0:
            return best
        pts = shapely.points(xy)
        polys = [p for p in pad_polys if p is not None and not p.is_empty]
        if polys:
            d = shapely.distance(np.asarray(polys, dtype=object)[:, None],
                                 pts[None, :])
            best = np.minimum(best, np.min(d, axis=0))
        for pad, poly in zip(pads, pad_polys):
            if poly is None or poly.is_empty:
                inscribed = 0.5 * min(pad.width_mm, pad.height_mm)
                centre = np.hypot(xy[:, 0] - pad.center.x,
                                  xy[:, 1] - pad.center.y)
                best = np.minimum(best, np.maximum(0.0, centre - inscribed))
        return np.where(np.isinf(best), 0.0, best)

    candidates: list[EscapeVia] = []
    via_xy, via_net = (via_arrays if via_arrays is not None
                       else _via_arrays(extracted))
    if pads and via_xy.shape[0] and side_net_indices:
        pad_xy = np.asarray([(p.center.x, p.center.y) for p in pads])
        wanted = np.fromiter(side_net_indices, dtype=np.int64,
                             count=len(side_net_indices))
        idx = np.flatnonzero(np.isin(via_net, wanted))
        # Nearest pad centre per same-net via - the min over pads the
        # per-via loop took, as array operations in chunks.
        dists = np.full(idx.size, np.inf)
        for k in range(0, idx.size, 4096):
            chunk = via_xy[idx[k:k + 4096]]
            dd = np.hypot(chunk[:, None, 0] - pad_xy[None, :, 0],
                          chunk[:, None, 1] - pad_xy[None, :, 1])
            dists[k:k + 4096] = dd.min(axis=1)
        near = dists <= settings.escape_via_search_mm
        kept: list[tuple[int, float, tuple[int, ...]]] = []
        for vi, dist in zip(idx[near].tolist(), dists[near].tolist()):
            v = extracted.vias[vi]
            span = tuple(_via_pad_layer_span(
                v.layer_start, v.layer_end, enabled_layers))
            if mount_layer_id is not None and mount_layer_id not in span:
                continue
            kept.append((vi, dist, span))
        if kept:
            escape = _edge_distances(via_xy[[k[0] for k in kept]])
            for (vi, dist, span), esc in zip(kept, escape.tolist()):
                v = extracted.vias[vi]
                candidates.append(EscapeVia(
                    via_index=vi,
                    x_mm=v.center.x, y_mm=v.center.y,
                    dist_mm=dist,
                    escape_mm=esc,
                    drill_mm=v.hole_diameter_mm,
                    span=span,
                ))

    if candidates:
        candidates.sort(key=lambda e: e.dist_mm)
        nearest = min(candidates[0].dist_mm,
                      escapes[0].dist_mm if escapes else math.inf)
        if nearest <= settings.escape_via_max_dist_mm:
            window = max(nearest, 0.3) * settings.escape_cluster_slack
            escapes.extend(
                e for e in candidates
                if e.dist_mm <= settings.escape_via_max_dist_mm
                and e.dist_mm <= window
            )
        elif not escapes:
            # Nothing local - keep the single nearest so the model has a
            # current path at all; the caller raises "long-escape".
            escapes.append(candidates[0])

    escapes.sort(key=lambda e: e.dist_mm)
    return tuple(escapes)


# --- reference-cavity selection ----------------------------------------------

# --- the run from a capacitor to its vias -----------------------------------

_RUN_SAMPLES = 9


def _extent_across(poly, ux: float, uy: float) -> float:
    """Width of an outline measured across the direction (ux, uy)."""
    c = shapely.get_coordinates(poly)
    t = c[:, 1] * ux - c[:, 0] * uy
    return float(t.max() - t.min())


class _SurfaceCopper:
    """How wide the copper is along a run on a mounting layer. Outlines are
    turned into arrays once and kept for the length of one identification."""

    def __init__(self, extracted: ExtractedProject, net_layer_shapes) -> None:
        self._shapes = net_layer_shapes or {}
        self._tracks = extracted.tracks
        self._edges: dict[tuple[int, int], np.ndarray] = {}
        self._ends: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}

    def _segments(self, key: tuple[int, int]) -> np.ndarray:
        """Every edge of a shape's outline, as x0 y0 x1 y1."""
        if key not in self._edges:
            shape = self._shapes[key]
            shapely.prepare(shape)
            rings = shapely.get_rings(shapely.get_parts(shape))
            c, ring = shapely.get_coordinates(rings, return_index=True)
            same = ring[1:] == ring[:-1]
            self._edges[key] = np.hstack([c[:-1][same], c[1:][same]])
        return self._edges[key]

    def _chords(self, key, pts: np.ndarray, nx: float, ny: float,
                reach: float) -> np.ndarray:
        """Copper across each point along (nx, ny); NaN off the copper.
        Edges further than ``reach`` are not looked for, and copper that has
        none within it counts as endless."""
        out = np.full(len(pts), np.nan)
        inside = shapely.contains_xy(self._shapes[key], pts)
        if not inside.any():
            return out
        e = self._segments(key)
        (x0, y0), (x1, y1) = pts.min(axis=0) - reach, pts.max(axis=0) + reach
        near = np.maximum(e[:, 0], e[:, 2]) >= x0
        near &= np.minimum(e[:, 0], e[:, 2]) <= x1
        near &= np.maximum(e[:, 1], e[:, 3]) >= y0
        near &= np.minimum(e[:, 1], e[:, 3]) <= y1
        e = e[near]
        for i in np.flatnonzero(inside):
            dx0, dy0 = e[:, 0] - pts[i, 0], e[:, 1] - pts[i, 1]
            dx1, dy1 = e[:, 2] - pts[i, 0], e[:, 3] - pts[i, 1]
            s0, s1 = nx * dy0 - ny * dx0, nx * dy1 - ny * dx1
            hit = (s0 > 0.0) != (s1 > 0.0)
            f = s0[hit] / (s0[hit] - s1[hit])
            t0, t1 = nx * dx0 + ny * dy0, nx * dx1 + ny * dy1
            t = t0[hit] + f * (t1[hit] - t0[hit])
            out[i] = (t[t > 0.0].min(initial=np.inf)
                      - t[t <= 0.0].max(initial=-np.inf))
        return out

    def _track_width(self, x: float, y: float, reach: float, layer: int,
                     nets: set[int]) -> float | None:
        """The widest track of these nets that ends at a via."""
        if layer not in self._ends:
            tr = [t for t in self._tracks if t.layer_id == layer
                  and not t.is_keepout and t.width_mm > 0.0]
            self._ends[layer] = (
                np.array([(t.a.x, t.a.y, t.b.x, t.b.y) for t in tr],
                         dtype=float).reshape(-1, 4),
                np.array([t.net_index for t in tr], dtype=np.int64),
                np.array([t.width_mm for t in tr], dtype=float))
        ends, net, width = self._ends[layer]
        near = np.minimum(np.hypot(ends[:, 0] - x, ends[:, 1] - y),
                          np.hypot(ends[:, 2] - x, ends[:, 3] - y)) <= reach
        near &= np.isin(net, list(nets))
        return float(width[near].max()) if near.any() else None

    def width(self, entry: tuple[float, float], via: EscapeVia, reach: float,
              layer: int, nets: set[int], pad_width: float) -> float:
        """Width of the run from ``entry`` to a via, never more than the
        pad's: the mean of the logarithms along it, since that is what the
        inductance follows. A run that is not a straight line of copper takes
        the width of the track ending at the via, else the pad's."""
        vx, vy = via.x_mm - entry[0], via.y_mm - entry[1]
        run = math.hypot(vx, vy)
        if run <= 1e-6:
            return pad_width
        t = (np.arange(_RUN_SAMPLES) + 0.5) / _RUN_SAMPLES
        pts = np.column_stack([entry[0] + t * vx, entry[1] + t * vy])
        best = np.full(_RUN_SAMPLES, np.nan)
        for ni in nets:
            if (layer, ni) in self._shapes:
                best = np.fmax(best, self._chords(
                    (layer, ni), pts, -vy / run, vx / run, pad_width))
        found = best[best > 0.0]
        if 2 * found.size > _RUN_SAMPLES:
            return float(np.exp(np.mean(np.log(
                np.minimum(found, pad_width)))))
        track = self._track_width(via.x_mm, via.y_mm, reach, layer, nets)
        return pad_width if track is None else min(track, pad_width)


def _pad_outlines(pads: list[RawPad]) -> list:
    """Outlines of the pads that have one."""
    out = []
    for pad in pads:
        try:
            poly = _pad_polygon(pad, pad.layer_id)
        except Exception:  # pragma: no cover - defensive
            continue
        if poly is not None and not poly.is_empty and poly.area > 0.0:
            out.append(poly)
    return out


def _outline_xy(outlines: list) -> tuple[tuple[tuple[float, float], ...], ...]:
    """The corners of pads, a rounded one's to a hundredth of a millimetre."""
    return tuple(tuple((float(x), float(y)) for x, y in
                       p.simplify(0.01).exterior.coords[:-1])
                 for p in outlines if p.geom_type == "Polygon")


def _body_end(outlines: list, other_xy: tuple[float, float]):
    """The pad of one side nearest the other side, and the point of it that
    is: the middle of the end the part's current comes from."""
    target = shapely.geometry.Point(other_xy)
    pad = min(outlines, key=lambda p: p.distance(target))
    p = shapely.ops.nearest_points(pad, target)[0]
    return pad, (float(p.x), float(p.y))


def _with_runs(vias: tuple[EscapeVia, ...], outlines: list,
               extracted: ExtractedProject, copper: _SurfaceCopper,
               layer: int, nets: set[int]) -> tuple[EscapeVia, ...]:
    """The vias with where and how wide their run from the pad is."""
    out = []
    for v in vias:
        at = shapely.geometry.Point(v.x_mm, v.y_mm)
        pad = min(outlines, key=lambda p: p.distance(at))
        p = shapely.ops.nearest_points(pad, at)[0]
        entry = (float(p.x), float(p.y))
        run = math.hypot(v.x_mm - entry[0], v.y_mm - entry[1])
        # In the pad the current needs no more than the pad's own width.
        width = trace = None
        reach = 0.5 * (extracted.vias[v.via_index].diameter_mm
                       if v.via_index >= 0 else v.drill_mm)
        if run > 1e-6:
            across = _extent_across(pad, (v.x_mm - entry[0]) / run,
                                    (v.y_mm - entry[1]) / run)
            width = trace = copper.width(entry, v, reach, layer, nets, across)
            if run > reach + 0.05:
                k = 1.0 - reach / run
                short = dataclasses.replace(
                    v, x_mm=entry[0] + k * (v.x_mm - entry[0]),
                    y_mm=entry[1] + k * (v.y_mm - entry[1]))
                trace = copper.width(entry, short, reach, layer, nets, across)
        out.append(dataclasses.replace(v, entry_xy=entry, width_mm=width,
                                       trace_mm=trace, land_mm=reach))
    return tuple(out)


def expand_reachable_layers(
    direct: tuple[EscapeVia, ...],
    extracted: ExtractedProject,
    side_net_indices: set[int],
    enabled_layers: list[int],
    settings: CapLoopSettings,
    max_hops: int = 3,
) -> frozenset[int]:
    """Copper layers this side's current can reach from its escape vias.

    A direct escape via may only get part-way down the stack; boards route
    the rest with a stacked or staggered continuation (pad → L15 via one via,
    L15 → L3 via another). Those continuations are *series* barrels, not
    parallel escape paths, so they must not join the escape cluster (they
    would inflate the parallel-pair count and understate the loop). They do,
    however, decide which reference planes the capacitor can actually see.

    Walks same-net vias near the cluster whose span overlaps the layers
    already reached, unioning their spans, until nothing new is found.
    """
    if not direct:
        return frozenset()
    reach: set[int] = set()
    for e in direct:
        reach.update(e.span)
    cx = sum(e.x_mm for e in direct) / len(direct)
    cy = sum(e.y_mm for e in direct) / len(direct)

    nearby: list[tuple[int, ...]] = []
    for v in extracted.vias:
        if v.net_index not in side_net_indices:
            continue
        if math.hypot(v.center.x - cx, v.center.y - cy) \
                > settings.escape_via_search_mm:
            continue
        nearby.append(tuple(_via_pad_layer_span(
            v.layer_start, v.layer_end, enabled_layers)))

    for _ in range(max_hops):
        grew = False
        for span in nearby:
            if reach.isdisjoint(span) or reach.issuperset(span):
                continue
            reach.update(span)
            grew = True
        if not grew:
            break
    return frozenset(reach)


def _probe_region(vias: tuple[EscapeVia, ...],
                  settings: CapLoopSettings
                  ) -> shapely.geometry.base.BaseGeometry | None:
    """A small disc around each of a side's escape vias.

    Coverage is tested against this region, not against a bare point, for
    two reasons. A plane sheet is built with ``include_vias=False``, so it
    carries an anti-pad (foreign net) or a thermal-relief air gap (same net)
    *hole* exactly where the via is - a point probe at the via would report
    "no copper here". And the midpoint between two vias of a cluster often
    falls in one of those holes too. Asking "does this net have copper within
    a via-clearance of its own via?" is the question we actually mean.
    """
    if not vias:
        return None
    margin = settings.plane_antipad_clearance_mm + 0.25
    discs = [
        shapely.geometry.Point(v.x_mm, v.y_mm).buffer(
            0.5 * max(v.drill_mm, 0.2) + margin)
        for v in vias
    ]
    return shapely.union_all(discs)


def _is_sheet_like(shape, probe_xy: tuple[float, float],
                   settings: CapLoopSettings) -> bool:
    """Does this net's copper form a *plane* here, rather than a pad or a
    trace stub?

    A reference plane must span the cap, not merely touch it. Measured as the
    fraction of a disc around the via cluster that the copper fills: an
    anti-pad-perforated plane still fills most of it, an 0402 pad fills a few
    percent. Deliberately shape-based rather than ``is_plane``-based, because
    plenty of boards build their power/ground references as pours on signal
    layers (Altium never marks those as internal planes).
    """
    r = settings.plane_probe_radius_mm
    if r <= 0.0:
        return True
    disc = shapely.geometry.Point(probe_xy).buffer(r)
    return shape.intersection(disc).area >= \
        settings.plane_probe_coverage * disc.area


def select_reference_cavity(
    vias_rail: tuple[EscapeVia, ...],
    vias_return: tuple[EscapeVia, ...],
    reach_rail: frozenset[int],
    reach_return: frozenset[int],
    probe_rail_xy: tuple[float, float],
    probe_return_xy: tuple[float, float],
    mount_layer_id: int,
    extracted: ExtractedProject,
    enabled_layers: list[int],
    z_centers: dict[int, float],
    rail_net_indices: set[int],
    return_net_indices: set[int],
    net_layer_shapes: dict[tuple[int, int],
                           shapely.geometry.base.BaseGeometry] | None,
    settings: CapLoopSettings,
) -> CavityRef | None:
    """Pick the plane pair the cap's loop closes through.

    Candidates are layer pairs (L_rail, L_return) that the side's current can
    reach (``reach_*``, which follows stacked via chains) and where the side's
    copper forms a sheet at *that side's own* via cluster (``net_layer_shapes``
    lookup - plane sheets in those shapes are already perforated with anti-pads
    and pullback by the geometry build). Probing each side at its own cluster
    matters: the midpoint between a rail via and a return via 2 mm away
    frequently lands in the other net's anti-pad, which would spuriously
    report "no cavity".

    Ranking is **depth first**, then dielectric gap, then plane-vs-pour. The
    capacitor's loop closes through the nearest plane pair it can reach, not
    through whichever pair on the board happens to be most tightly coupled -
    ranking by gap first once picked a pair on the far side of a 16-layer
    board (1.7 mm away) over the pair directly beneath the part, because its
    dielectric was 15 µm thinner. Depth is quantised to 50 µm so a hair's
    difference doesn't outrank a genuinely tighter cavity.
    """
    if net_layer_shapes is None or not z_centers:
        return None
    stackup_by_id = {s.layer_id: s for s in extracted.stackup}

    def _covered_layers(vias: tuple[EscapeVia, ...],
                        reachable: frozenset[int],
                        net_indices: set[int],
                        probe_xy: tuple[float, float]) -> list[int]:
        region = _probe_region(vias, settings)
        if region is None:
            region = shapely.geometry.Point(probe_xy).buffer(0.3)
        out = []
        for lid in reachable:
            # The cap's own mounting layer is never its reference plane: the
            # loop leaves the pads and goes *down* into the stack, and the
            # escape term already accounts for the run across the pad. Without
            # this, a cap's own pad qualifies as a "plane" and the cavity
            # collapses onto the pads themselves.
            if lid == mount_layer_id or lid not in z_centers:
                continue
            for ni in net_indices:
                shape = net_layer_shapes.get((lid, ni))
                if shape is None or shape.is_empty:
                    continue
                if shape.intersects(region) \
                        and _is_sheet_like(shape, probe_xy, settings):
                    out.append(lid)
                    break
        return out

    rail_layers = _covered_layers(vias_rail, reach_rail, rail_net_indices,
                                  probe_rail_xy)
    return_layers = _covered_layers(vias_return, reach_return,
                                    return_net_indices, probe_return_xy)
    if not rail_layers or not return_layers:
        return None

    z_mount = z_centers.get(
        mount_layer_id, min(z_centers.values())
        if mount_layer_id == TOP_LAYER_ID else max(z_centers.values()))
    mount = stackup_by_id.get(mount_layer_id)
    t_mount = mount.copper_thickness_mm if mount else 0.0

    best: tuple | None = None
    for la in rail_layers:
        sa = stackup_by_id.get(la)
        for lb in return_layers:
            if la == lb:
                continue
            sb = stackup_by_id.get(lb)
            t_cu_a = sa.copper_thickness_mm if sa else 0.0
            t_cu_b = sb.copper_thickness_mm if sb else 0.0
            h_cav = abs(z_centers[la] - z_centers[lb]) - 0.5 * (t_cu_a + t_cu_b)
            if h_cav <= 0.0:
                continue
            plane_penalty = 2 - int(bool(sa and sa.is_plane)) \
                - int(bool(sb and sb.is_plane))
            # Between the faces that look at each other: that is where the
            # current of the escape and its image in the plane run.
            depth = max(0.0, min(
                abs(z_centers[la] - z_mount) - 0.5 * (t_cu_a + t_mount),
                abs(z_centers[lb] - z_mount) - 0.5 * (t_cu_b + t_mount)))
            # Depth dominates (quantised, so near-ties fall through to the
            # tighter cavity); see the docstring.
            key = (round(depth / 0.05), round(h_cav, 4), plane_penalty)
            if best is None or key < best[0]:
                best = (key, la, lb, h_cav, depth,
                        plane_penalty == 0)
    if best is None:
        return None
    _, la, lb, h_cav, depth, both_planes = best
    sa = stackup_by_id.get(la)
    sb = stackup_by_id.get(lb)
    return CavityRef(
        layer_rail=la,
        layer_return=lb,
        name_rail=sa.name if sa else f"L{la}",
        name_return=sb.name if sb else f"L{lb}",
        z_rail_mm=z_centers[la],
        z_return_mm=z_centers[lb],
        h_cav_mm=h_cav,
        depth_mm=depth,
        near_copper_mm=((sa if abs(z_centers[la] - z_mount)
                         <= abs(z_centers[lb] - z_mount) else sb)
                        .copper_thickness_mm if sa and sb else 0.0),
        both_planes=both_planes,
    )


# --- rail metadata lookups ----------------------------------------------------

def _terminal_nets(term: dict) -> set[str]:
    nets = {p.get("net") for p in term.get("pins", []) if p.get("net")}
    req = term.get("requested_net")
    if req and not term.get("resolved_via_local"):  # REPEAT local label: per room
        nets.add(req)
    return nets


def design_voltage_for_rail(
    rail_members: set[str],
    directives: list[dict] | None,
) -> float | None:
    """Rail voltage from the annotated SOURCE (or REGULATOR output) driving
    any member net of the cap's rail group."""
    if not directives:
        return None
    for want_role, term_name in (("SOURCE", "P"), ("REGULATOR", "OUT_P")):
        for d in directives:
            if d.get("role") != want_role:
                continue
            term = (d.get("terminals") or {}).get(term_name) or {}
            if _terminal_nets(term) & rail_members:
                value = d.get("value")
                if value is not None:
                    return float(value)
    return None


def _directive_pins(d: dict) -> tuple[tuple[dict, ...], tuple[dict, ...]]:
    """(power-side pins, return-side pins) of a SINK / REGULATOR directive.
    An ideal-return terminal (``PDN_NET`` with no copper N side) yields an
    empty return tuple - the IC-side via loop is then unmodellable."""
    terms = d.get("terminals") or {}
    p_term = terms.get("P") or terms.get("OUT_P") or {}
    n_term = terms.get("N") or terms.get("OUT_N") or {}
    return (tuple(p_term.get("pins", [])), tuple(n_term.get("pins", [])))


def default_target_for_rail(
    rail_members: set[str],
    directives: list[dict] | None,
) -> tuple[str | None, tuple[dict, ...], tuple[dict, ...]]:
    """The default loop endpoint: the largest-current SINK whose P terminal
    lands on the cap's rail group. Returns
    ``(label, P-terminal pins, N-terminal pins)`` - the N pins locate the
    IC's return vias for the Tier-3 loop.
    """
    if not directives:
        return None, (), ()
    best: dict | None = None
    for d in directives:
        if d.get("role") != "SINK":
            continue
        term = (d.get("terminals") or {}).get("P") or {}
        if not (_terminal_nets(term) & rail_members):
            continue
        if best is None or float(d.get("value") or 0.0) > \
                float(best.get("value") or 0.0):
            best = d
    if best is None:
        return None, (), ()
    p_pins, n_pins = _directive_pins(best)
    return best.get("label"), p_pins, n_pins


def eligible_target_labels(
    rail_members: set[str],
    directives: list[dict] | None,
) -> list[str]:
    """Directive labels a cap on this rail may target: every SINK or
    REGULATOR whose consuming terminal lands on a member net. Feeds the
    Capacitors tab's target picker."""
    out: list[str] = []
    for d in directives or []:
        if d.get("role") not in ("SINK", "REGULATOR"):
            continue
        terms = d.get("terminals") or {}
        term = terms.get("P") or terms.get("OUT_P") or {}
        label = d.get("label")
        if label and (_terminal_nets(term) & rail_members) \
                and label not in out:
            out.append(label)
    return out


def resolve_target_by_label(
    label: str,
    directives: list[dict] | None,
) -> tuple[tuple[dict, ...], tuple[dict, ...]]:
    """(power pins, return pins) of the directive with ``label``. Both empty
    when the label no longer resolves (a stale override)."""
    for d in directives or []:
        if d.get("label") == label:
            return _directive_pins(d)
    return (), ()


# --- orientation ---------------------------------------------------------------

def _rail_priority(net_name: str) -> int:
    """Lower = more rail-like (power side); higher = more return-like."""
    if is_gnd_alias(net_name):
        return 3
    if net_name.startswith("+"):
        return 0
    if net_name.upper().startswith(("VDD", "VCC", "VPWR")):
        return 1
    return 2


# --- main entry ------------------------------------------------------------------

def has_flag(flags: tuple[str, ...] | list[str], name: str) -> bool:
    """Is ``name`` among ``flags``, ignoring any parenthesised detail?

    The side-specific flags carry the offending pad's net -
    ``"no-escape-via (GND)"`` - so a plain ``"no-escape-via" in flags`` would
    silently miss them. Match the base token instead.
    """
    return any(f == name or f.startswith(f"{name} (") for f in flags)


def apply_cap_overrides(
    caps: list[CapInstance],
    rail_to_members: dict[str, list[str]],
    metadata_directives: list[dict] | None,
    include_overrides: dict[str, bool] | None = None,
    target_overrides: dict[str, str] | None = None,
) -> list[CapInstance]:
    """Re-apply the include / target overrides to an already-identified list.

    Overrides change nothing about the board: the escape vias, the reference
    cavity and the pad geometry are all identical. Re-running
    :func:`identify_capacitors` for a checkbox click would redo the copper
    coverage tests for every capacitor - seconds on a real board, on the GUI
    thread. This applies just the parts that actually moved.

    Note that a *force-include* is not applied here: admitting a capacitor
    whose nets aren't rail-grouped changes which capacitors exist at all, so
    it belongs to the identification pass and is keyed into its cache.
    """
    include_overrides = include_overrides or {}
    target_overrides = target_overrides or {}

    out: list[CapInstance] = []
    for cap in caps:
        members = set(rail_to_members.get(cap.rail_group, [cap.rail_group]))
        label = target_overrides.get(cap.designator)
        if label:
            pins, pins_n = resolve_target_by_label(label, metadata_directives)
            is_override = True
        else:
            label, pins, pins_n = default_target_for_rail(
                members, metadata_directives)
            is_override = False

        flags = tuple(f for f in cap.flags if f != "no-target")
        if label is None:
            flags += ("no-target",)

        out.append(dataclasses.replace(
            cap,
            target_label=label,
            target_pins=pins,
            target_pins_n=pins_n,
            target_is_override=is_override,
            flags=flags,
            included=include_overrides.get(cap.designator, True),
        ))
    return out


def identify_capacitors(
    extracted: ExtractedProject,
    rail_to_members: dict[str, list[str]],
    metadata_directives: list[dict] | None = None,
    settings: CapLoopSettings | None = None,
    net_layer_shapes: dict[tuple[int, int],
                           shapely.geometry.base.BaseGeometry] | None = None,
    include_overrides: dict[str, bool] | None = None,
    target_overrides: dict[str, str] | None = None,
    footprint_convention: str = "auto",
    part_number_keys: Sequence[str] | None = None,
) -> list[CapInstance]:
    """Find every decoupling capacitor and bundle its analysis geometry.

    ``rail_to_members`` is :func:`fypa.rail_groups.compute_rail_groups`
    output; ``metadata_directives`` is the solve metadata's ``directives``
    list (design voltage + default targets come from it - both stay ``None``
    without it). ``net_layer_shapes`` is
    :func:`fypa.altium_geometry.build_net_layer_shapes` output and is only
    needed for cavity selection (``None`` ⇒ every cap gets the ``no-cavity``
    flag). Overrides are keyed by physical designator: ``include_overrides``
    forces a structurally-valid cap in (``True``) or drops a detected one
    (``False``); ``target_overrides`` repoints the loop endpoint at another
    directive label. ``part_number_keys`` are the parameter names the part
    number is read from (see :func:`part_number_of`; ``None`` = defaults).
    """
    settings = settings or CapLoopSettings()
    include_overrides = include_overrides or {}
    target_overrides = target_overrides or {}

    net_names = [n.name for n in extracted.nets]
    enabled_layers = extracted.enabled_copper_layer_ids()
    z_centers = _layer_z_centers_mm(extracted, enabled_layers)
    copper_mm = {s.layer_id: s.copper_thickness_mm for s in extracted.stackup}

    # net name → rail-group primary. Un-grouped GND aliases count as their
    # own rail so boards whose directives never name GND still classify
    # GND-referenced caps.
    member_to_rail: dict[str, str] = {}
    for primary, members in rail_to_members.items():
        for m in members:
            member_to_rail[m] = primary
    rail_members_by_primary = {p: set(ms) for p, ms in rail_to_members.items()}
    for name in net_names:
        if name not in member_to_rail and is_gnd_alias(name):
            member_to_rail[name] = name
            rail_members_by_primary.setdefault(name, {name})

    # Net-group member indices per net name (all nets sharing its rail group,
    # so escape vias on e.g. PGND count for a GND-side pad after a merge).
    name_to_index = {n: i for i, n in enumerate(net_names)}

    def _group_indices(net_name: str) -> set[int]:
        primary = member_to_rail.get(net_name)
        members = rail_members_by_primary.get(primary, {net_name}) \
            if primary is not None else {net_name}
        return {name_to_index[m] for m in members if m in name_to_index}

    # Pads by component (real nets only).
    pads_by_comp: dict[int, list[int]] = {}
    for pi, pad in enumerate(extracted.pads):
        if pad.component_index >= 0 and pad.net_index != NO_NET:
            pads_by_comp.setdefault(pad.component_index, []).append(pi)

    sch_params_by_designator = {
        sc.designator: sc.parameters for sc in extracted.sch_components
    }

    caps: list[CapInstance] = []
    via_arrays = _via_arrays(extracted)      # once for every capacitor
    copper = _SurfaceCopper(extracted, net_layer_shapes)
    for ci, comp in enumerate(extracted.pcb_components):
        name_for_match = comp.source_designator or comp.designator
        if not name_for_match or not _CAP_DESIGNATOR_RE.match(name_for_match):
            continue
        pad_indices = pads_by_comp.get(ci, [])
        nets_here = sorted({extracted.pads[pi].net_index for pi in pad_indices})
        if len(nets_here) != 2:
            continue

        name_a, name_b = (net_names[nets_here[0]], net_names[nets_here[1]])
        forced = include_overrides.get(comp.designator) is True
        on_rails = name_a in member_to_rail and name_b in member_to_rail
        if not on_rails and not forced:
            continue

        # Orientation: the more GND-ish side is the return.
        if _rail_priority(name_a) <= _rail_priority(name_b):
            rail_net, return_net = name_a, name_b
        else:
            rail_net, return_net = name_b, name_a
        rail_idx_set = _group_indices(rail_net)
        return_idx_set = _group_indices(return_net)
        rail_group = member_to_rail.get(rail_net, rail_net)

        pads_rail = tuple(
            pi for pi in pad_indices
            if extracted.pads[pi].net_index in rail_idx_set)
        pads_return = tuple(
            pi for pi in pad_indices
            if extracted.pads[pi].net_index in return_idx_set)

        def _pad_width(indices: tuple[int, ...]) -> float:
            """The pad's narrow dimension - the width the escape current
            crosses. Zero-size pads fall back to a plausible 0402 land."""
            widths = [min(extracted.pads[pi].width_mm,
                          extracted.pads[pi].height_mm)
                      for pi in indices]
            widths = [w for w in widths if w > 0.0]
            return sum(widths) / len(widths) if widths else 0.5

        mount_layer_id = (
            BOTTOM_LAYER_ID
            if str(comp.layer_name).upper().startswith("B")
            else TOP_LAYER_ID)

        vias_rail = associate_escape_vias(
            [extracted.pads[pi] for pi in pads_rail], extracted,
            rail_idx_set, enabled_layers, settings, mount_layer_id,
            via_arrays=via_arrays)
        vias_return = associate_escape_vias(
            [extracted.pads[pi] for pi in pads_return], extracted,
            return_idx_set, enabled_layers, settings, mount_layer_id,
            via_arrays=via_arrays)
        reach_rail = expand_reachable_layers(
            vias_rail, extracted, rail_idx_set, enabled_layers, settings)
        reach_return = expand_reachable_layers(
            vias_return, extracted, return_idx_set, enabled_layers, settings)

        def _cluster_xy(vias: tuple[EscapeVia, ...]) -> tuple[float, float]:
            if not vias:
                return (comp.center.x, comp.center.y)
            return (sum(e.x_mm for e in vias) / len(vias),
                    sum(e.y_mm for e in vias) / len(vias))

        cavity = select_reference_cavity(
            vias_rail, vias_return, reach_rail, reach_return,
            _cluster_xy(vias_rail), _cluster_xy(vias_return),
            mount_layer_id, extracted, enabled_layers, z_centers,
            rail_idx_set, return_idx_set, net_layer_shapes, settings)

        body_ends = body_width_mm = pad_outlines = None
        out_rail = _pad_outlines([extracted.pads[pi] for pi in pads_rail])
        out_return = _pad_outlines([extracted.pads[pi] for pi in pads_return])
        if out_rail and out_return:
            mid_rail, mid_return = (
                shapely.geometry.MultiPoint(
                    [p.centroid for p in side]).centroid
                for side in (out_rail, out_return))
            pad_a, end_a = _body_end(out_rail, (mid_return.x, mid_return.y))
            pad_b, end_b = _body_end(out_return, (mid_rail.x, mid_rail.y))
            along = math.hypot(mid_return.x - mid_rail.x,
                               mid_return.y - mid_rail.y)
            if along > 0.0:
                body_ends = (end_a, end_b)
                pad_outlines = (_outline_xy(out_rail), _outline_xy(out_return))
                ux = (mid_return.x - mid_rail.x) / along
                uy = (mid_return.y - mid_rail.y) / along
                body_width_mm = 0.5 * (_extent_across(pad_a, ux, uy)
                                       + _extent_across(pad_b, ux, uy))
                vias_rail = _with_runs(vias_rail, out_rail, extracted, copper,
                                       mount_layer_id, rail_idx_set)
                vias_return = _with_runs(vias_return, out_return, extracted,
                                         copper, mount_layer_id,
                                         return_idx_set)

        capacitance_f, voltage_rating_v = parse_cap_params(
            comp,
            sch_params_by_designator.get(comp.source_designator)
            or sch_params_by_designator.get(comp.designator))
        part_number = part_number_of(
            sch_params_by_designator.get(comp.source_designator)
            or sch_params_by_designator.get(comp.designator),
            comp.parameters, keys=part_number_keys)
        from fypa.acpdn.derate import detect_dielectric
        dielectric = detect_dielectric(
            sch_params_by_designator.get(comp.source_designator)
            or sch_params_by_designator.get(comp.designator),
            comp.parameters)

        rail_member_names = rail_members_by_primary.get(
            rail_group, {rail_net})
        design_voltage_v = design_voltage_for_rail(
            set(rail_member_names), metadata_directives)

        override_label = target_overrides.get(comp.designator)
        if override_label:
            target_label = override_label
            target_pins, target_pins_n = resolve_target_by_label(
                override_label, metadata_directives)
            target_is_override = True
        else:
            target_label, target_pins, target_pins_n = \
                default_target_for_rail(
                    set(rail_member_names), metadata_directives)
            target_is_override = False

        # Three of the flags describe one *pad* of the capacitor, not the part
        # as a whole: a cap can escape cleanly on its ground side and not at
        # all on its rail side. Name the offending side's net, or the user has
        # to work out which pad to go and look at.
        sides = ((vias_rail, rail_net), (vias_return, return_net))

        flags: list[str] = []
        missing = [net for vias, net in sides if not vias]
        if missing:
            flags.append(f"no-escape-via ({', '.join(missing)})")
        else:
            thin = [net for vias, net in sides if len(vias) == 1]
            if thin:
                flags.append(f"single-via ({', '.join(thin)})")
        # Each side's shortest escape run, measured from the pad edge - a
        # via-in-pad escapes in 0 mm and must never flag.
        long_sides = [
            net for vias, net in sides
            if vias and min(e.escape_mm for e in vias)
            > settings.long_escape_warn_mm
        ]
        if long_sides:
            flags.append(f"long-escape ({', '.join(long_sides)})")
        if cavity is None:
            flags.append("no-cavity")
        elif cavity.depth_mm > settings.far_plane_warn_mm:
            flags.append("far-plane")
        if target_label is None:
            flags.append("no-target")

        caps.append(CapInstance(
            component_index=ci,
            designator=comp.designator,
            source_designator=comp.source_designator,
            footprint=comp.footprint,
            package=detect_package(
                comp.footprint, convention=footprint_convention),
            center_xy=(comp.center.x, comp.center.y),
            mount_layer_id=mount_layer_id,
            rail_net=rail_net,
            return_net=return_net,
            rail_group=rail_group,
            pads_rail=pads_rail,
            pads_return=pads_return,
            pad_width_rail_mm=_pad_width(pads_rail),
            pad_width_return_mm=_pad_width(pads_return),
            vias_rail=vias_rail,
            vias_return=vias_return,
            cavity=cavity,
            capacitance_f=capacitance_f,
            voltage_rating_v=voltage_rating_v,
            design_voltage_v=design_voltage_v,
            target_label=target_label,
            target_pins=target_pins,
            target_pins_n=target_pins_n,
            target_is_override=target_is_override,
            flags=tuple(flags),
            included=include_overrides.get(comp.designator, True),
            auto_detected=on_rails,
            dielectric=dielectric,
            part_number=part_number,
            body_ends=body_ends,
            body_width_mm=body_width_mm,
            pad_outlines=pad_outlines,
            mount_copper_mm=copper_mm.get(mount_layer_id, 0.0),
        ))

    caps.sort(key=lambda c: (c.rail_group, c.designator))
    return caps

"""Manual setup: the logic behind the Sources & Sinks tab's tables.

The wizard edits a working list of FYPA editor directives - supplies
(SOURCE / REGULATOR) and loads (SINK) bound to parts - the way KiPI's PI
setup panel edits VRMs and loads: pick a net, then a part on it (busiest
first), then optionally its pins; empty fields are filled from the design
(voltage from the net name, ground from the part, a regulator's input from
its one other rail). Nothing here touches Qt or the project; the dialog
owns that.
"""

from __future__ import annotations

import copy
import re
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass

from fypa.autosetup.design import DesignView, Part
from fypa.autosetup.nets import (
    CONNECTOR_PREFIXES,
    IC_PREFIXES,
    is_supply_pin,
    looks_like_rail,
    rail_voltage,
)
from fypa.project_file import EditorDirective

IDEAL_RETURN = "(ideal return)"
SUPPLY_TYPES = ("Source", "LDO", "Switcher")
SUPPLY_ROLES = ("SOURCE", "REGULATOR")


# --- entries ---------------------------------------------------------------------


@dataclass
class Entry:
    """One row of the wizard: an editor directive, or a locked schematic one."""

    directive: EditorDirective
    locked: bool = False            # defined in the schematic, not editable
    schematic: dict | None = None   # the metadata directive, when locked

    @property
    def is_supply(self) -> bool:
        return self.directive.role in SUPPLY_ROLES

    @property
    def is_free(self) -> bool:
        """A copper (free) marker placed on the Board: no part, a fixed
        net and location; only its values are edited here."""
        return self.directive.kind == "free"

    def title(self) -> str:
        d = self.directive
        kind = supply_type(d) if self.is_supply else "Sink"
        net = d.p_net or "?"
        val = ""
        if d.role == "SINK" and d.current is not None:
            val = f" · {_fmt(d.current, 'A')}"
        elif d.voltage is not None:
            val = f" · {_fmt(d.voltage, 'V')}"
        if self.is_free:
            name = f"{d.name} " if d.name else ""
            return f"◎ {name}{free_marker_where(d)}  {kind}  {net}{val}"
        lock = "🔒 " if self.locked else ""
        return f"{lock}{d.designator or '?'}  {kind}  {net}{val}"


def free_marker_where(d: EditorDirective, *, layer: bool = False) -> str:
    """Short location of a free marker: ``(34.2, 18.7)``, with the layer
    in front when ``layer`` is set (``Top Layer (34.2, 18.7) mm``)."""
    if d.anchor_xy is None:
        at = "(?)"
    else:
        at = f"({d.anchor_xy[0]:.1f}, {d.anchor_xy[1]:.1f})"
    if not layer:
        return at
    return f"{d.layer or 'copper'} {at} mm"


def is_listed_free_marker(d: EditorDirective) -> bool:
    """Free markers the wizard lists: sources and sinks (series ones
    belong to the Bridges tab)."""
    return d.kind == "free" and d.role in ("SOURCE", "SINK")


def _fmt(v: float, unit: str) -> str:
    a = abs(v)
    if a >= 1 or a == 0:
        return f"{v:.4g} {unit}"
    if a >= 1e-3:
        return f"{v * 1e3:.4g} m{unit}"
    return f"{v * 1e6:.4g} µ{unit}"


def supply_type(d: EditorDirective) -> str:
    if d.role == "SOURCE":
        return "Source"
    return "Switcher" if (d.regulator_type or "").upper() == "SMPS" else "LDO"


def set_supply_type(d: EditorDirective, kind: str) -> None:
    """Switch a supply between Source / LDO / Switcher, keeping its output."""
    if kind == "Source":
        d.role = "SOURCE"
        d.in_p_net = d.in_n_net = None
        d.in_p_pins = d.in_n_pins = None
        d.regulator_type = d.efficiency = d.smps_topology = None
        d.dropout = d.vin_min = d.vin_max = None
        d.phase_in_des = d.phase_out_des = d.phase_ret_des = None
    else:
        d.role = "REGULATOR"
        d.single_net = False
        d.regulator_type = "SMPS" if kind == "Switcher" else "LDO"
        if kind == "LDO":
            d.efficiency = None
            d.smps_topology = None
            d.phase_in_des = d.phase_out_des = d.phase_ret_des = None


# What separates the two ends of an output range typed as "3.1 to 3.5 V".
# A plain hyphen is not one: it is the sign in a "+3/-5%" tolerance.
_RANGE_SEPARATOR = re.compile(r"\s*(?:\.{2,}|…|–|—|\bto\b)\s*", re.IGNORECASE)


def output_range_text(d: EditorDirective) -> str:
    """A supply's output range as one editable line: its tolerance as typed
    (``"5%"``), or ``"3.135 to 3.465 V"``; ``""`` when it has none."""
    if d.v_tol:
        return d.v_tol
    if d.v_min is None and d.v_max is None:
        return ""
    lo = d.v_min if d.v_min is not None else d.voltage
    hi = d.v_max if d.v_max is not None else d.voltage
    if lo is None or hi is None:
        return ""
    return f"{lo:.4g} to {hi:.4g} V"


def set_output_range(d: EditorDirective, text: str, parse) -> None:
    """Store a supply's output range from one typed line: a tolerance
    (``5%``, ``50 mV``, ``+3/-5%``) or the two ends (``3.1 to 3.5 V``,
    ``3.1 .. 3.5``); blank clears it. ``parse`` turns one voltage into a
    float or ``None``. Whether the range fits the output voltage is
    :func:`validate`'s job, so the text survives a later voltage edit."""
    t = (text or "").strip()
    d.v_tol = d.v_min = d.v_max = None
    if not t:
        return
    ends = _RANGE_SEPARATOR.split(t)
    lo = parse(ends[0]) if len(ends) == 2 else None
    hi = parse(ends[1]) if len(ends) == 2 else None
    if lo is not None and hi is not None:
        d.v_min, d.v_max = min(lo, hi), max(lo, hi)
    else:
        d.v_tol = t


def new_supply() -> EditorDirective:
    return EditorDirective(kind="component", role="SOURCE", single_net=False)


def new_load() -> EditorDirective:
    return EditorDirective(kind="component", role="SINK", single_net=False)


def duplicate_keep_id(d: EditorDirective) -> EditorDirective:
    """Working copy of an existing directive (same id, so Apply updates it)."""
    return copy.deepcopy(d)


def duplicate(d: EditorDirective) -> EditorDirective:
    out = copy.deepcopy(d)
    out.id = EditorDirective().id
    out.overrides_designator = None
    return out


def set_ground(d: EditorDirective, gnd: str | None) -> None:
    """Ground pick: a net, or IDEAL_RETURN (single-net, sources / loads only)."""
    if gnd == IDEAL_RETURN and d.role != "REGULATOR":
        d.single_net = True
        d.n_net = None
        # An ideal return has no copper to sense.
        d.sense_n_des = d.sense_n_pins = None
    else:
        d.single_net = False
        d.n_net = gnd or None
        if d.role == "REGULATOR":
            d.in_n_net = gnd or None


def sense_pin_choices(view: DesignView, designators: list[str] | None,
                      net: str | None) -> list[tuple[str, str]]:
    """``[(pad, label)]`` the sense parts have on ``net``: pad and pin name
    for one part, pad and the parts carrying it for several (the sense pin
    filter applies to all of them, as ``PDN_SENSE_PINS`` does)."""
    if not designators or not net:
        return []
    several = len(designators) > 1
    owners: dict[str, list[str]] = {}
    names: dict[str, str] = {}
    order: list[str] = []
    for des in designators:
        for pad, name in pins_of(view.part(des), net):
            if pad.upper() not in owners:
                owners[pad.upper()] = []
                names[pad.upper()] = name
                order.append(pad)
            owners[pad.upper()].append(des)
    return [(pad, ", ".join(owners[pad.upper()]) if several else names[pad.upper()])
            for pad in order]


def drop_stale_sense(d: EditorDirective, view: DesignView) -> None:
    """Back to local sense on a side whose sense parts no longer have a pin
    on its net (after the output or ground net changed), or whose net is
    gone (an ideal return has no copper to sense)."""
    for des_attr, pins_attr, net in (
            ("sense_des", "sense_pins", d.p_net),
            ("sense_n_des", "sense_n_pins",
             None if d.single_net and d.role != "REGULATOR" else d.n_net)):
        des = getattr(d, des_attr)
        if not des:
            continue
        on_net = bool(net) and all(
            (part := view.part(x)) is not None and part.pins_on(net) for x in des)
        if not on_net:
            setattr(d, des_attr, None)
            setattr(d, pins_attr, None)


def ground_of(d: EditorDirective) -> str | None:
    if d.single_net and d.role != "REGULATOR":
        return IDEAL_RETURN
    return d.n_net


# --- pickers ---------------------------------------------------------------------


def net_choices(view: DesignView) -> list[str]:
    """Every net with a part pin on it: rails first (named like one, drawn
    with a power port, or on a supply pin), then the rest; grounds last."""
    used: set[str] = set()
    supply_nets: set[str] = set()
    for part in view.parts:
        for p in part.pins:
            if p.net:
                used.add(p.net)
                if is_supply_pin(p.name):
                    supply_nets.add(p.net)

    def rank(n: str) -> tuple:
        if view.is_gnd(n):
            return (2, n)
        railish = (looks_like_rail(n) or n.upper() in view.power_ports
                   or n in supply_nets)
        return (0 if railish else 1, n)

    return sorted(used, key=rank)


# Parts that are plausibly a load: ICs and connectors. Passives (decoupling
# caps, pull-ups…) sit on every rail but are rarely what draws its current.
LOAD_PREFIXES = IC_PREFIXES | CONNECTOR_PREFIXES


def is_likely_load(part: Part) -> bool:
    return part.prefix in LOAD_PREFIXES


def load_candidates(view: DesignView, net: str, used: Collection[str] = ()) -> set[str]:
    """Designators (upper) of likely loads on ``net`` (:func:`is_likely_load`)
    that aren't in ``used`` (parts already on this net as a load, source or
    regulator). The Topology tab's ``+ SINK (n)`` counts the same set."""
    used_up = {u.upper() for u in used}
    return {p.designator.upper() for p in view.parts_on(net)
            if is_likely_load(p) and p.designator.upper() not in used_up}


def likely_loads_by_net(view: DesignView) -> dict[str, set[str]]:
    """net (upper) -> designators (upper) of :func:`is_likely_load` parts with
    a pin on it, grounds left out: the Topology tab's ``+ SINK`` candidates."""
    out: dict[str, set[str]] = {}
    for part in view.parts:
        if not is_likely_load(part):
            continue
        for net in part.nets():
            if not view.is_gnd(net):
                out.setdefault(net.upper(), set()).add(part.designator.upper())
    return out


def premerge_parts_by_net(view: DesignView) -> dict[str, set[str]]:
    """Pre-merge net (upper) -> designators (upper) with a pin on it, for
    nets the loader merged through a 0 Ω link - both the absorbed side and
    the side that kept its name. Lets the Topology tab draw a link's far
    side (``+ETH_2V5`` past ``R106``) and hang its parts there, though both
    sides are one net after the merge. Nets nothing was merged into are
    left out."""
    merged = {pin.net.upper() for p in view.parts for pin in p.pins
              if pin.net and pin.sch_net and pin.sch_net.upper() != pin.net.upper()}
    out: dict[str, set[str]] = {}
    for part in view.parts:
        for pin in part.pins:
            if pin.net and pin.net.upper() in merged and pin.sch_net:
                out.setdefault(pin.sch_net.upper(), set()).add(part.designator.upper())
    return out


# Small sidecar in the project's cache folder so a project reopened from its
# solve cache (no design in memory) still gets its "+ SINK" handles without
# unpickling the whole design-info cache.
LOAD_CANDIDATES_FILE = "load-candidates.json"
_LOAD_CANDIDATES_FORMAT = "fypa-load-candidates/1"


def save_load_candidates(path, by_net: dict[str, set[str]],
                         premerge: dict[str, set[str]] | None = None) -> None:
    """Write :func:`likely_loads_by_net` output (and optionally
    :func:`premerge_parts_by_net`'s) to ``path`` (JSON)."""
    import json
    from pathlib import Path

    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data: dict = {"format": _LOAD_CANDIDATES_FORMAT,
                  "nets": {n: sorted(d) for n, d in sorted(by_net.items())}}
    if premerge is not None:
        data["premerge"] = {n: sorted(d) for n, d in sorted(premerge.items())}
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    tmp.replace(p)


def read_load_candidates(path) -> dict[str, set[str]] | None:
    """The map :func:`save_load_candidates` wrote; ``None`` if missing,
    unreadable or another format."""
    return _read_sidecar_map(path, "nets")


def read_premerge_parts(path) -> dict[str, set[str]] | None:
    """The :func:`premerge_parts_by_net` map :func:`save_load_candidates`
    wrote; ``None`` if missing (an older sidecar) or unreadable."""
    return _read_sidecar_map(path, "premerge")


def _read_sidecar_map(path, key: str) -> dict[str, set[str]] | None:
    import json
    from pathlib import Path

    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("format") != _LOAD_CANDIDATES_FORMAT:
        return None
    nets = data.get(key)
    if not isinstance(nets, dict):
        return None
    return {str(n).upper(): {str(d).upper() for d in ds}
            for n, ds in nets.items() if isinstance(ds, list)}


def parts_on_net(view: DesignView, net: str, *, prefer: str = "",
                 taken: Collection[str] = ()) -> list[tuple[str, str]]:
    """``(designator, label)`` for parts with a pin on ``net``, busiest first
    (``U4  TPS62130  (3)``). ``prefer`` ("supply" / "load") floats the likely
    kind of part to the top among equals. Parts in ``taken`` (designators,
    any case: already a load on this net) go last, marked as such."""
    taken_up = {t.upper() for t in taken}
    rows = []
    for part in view.parts_on(net):
        n = len(part.pins_on(net))
        if prefer == "supply":
            kind = 0 if part.prefix in IC_PREFIXES | CONNECTOR_PREFIXES else 1
        elif prefer == "load":
            kind = 0 if part.prefix in IC_PREFIXES else 1
        else:
            kind = 0
        is_taken = part.designator.upper() in taken_up
        label = f"{part.designator}  {part.mpn or part.value_text}".rstrip() + f"  ({n})"
        if is_taken:
            label += "  - already a sink here"
        rows.append(((is_taken, kind, -n, part.designator), part.designator, label))
    rows.sort()
    return [(des, label) for _k, des, label in rows]


def ground_choices(view: DesignView, part: Part | None) -> list[str]:
    """Ground nets, the part's own first, then any other ground-named net."""
    seen: list[str] = []
    if part is not None:
        g = view.gnd_net_of(part)
        if g:
            seen.append(g)
        for n in sorted(part.nets()):
            if view.is_gnd(n) and n not in seen:
                seen.append(n)
    for n in sorted(view.net_names):
        if n and view.is_gnd(n) and n not in seen:
            seen.append(n)
    return seen


def pins_of(part: Part | None, net: str | None) -> list[tuple[str, str]]:
    """``[(pad, pin name)]`` of ``part`` on ``net``, in natural pad order."""
    if part is None or not net:
        return []
    import re

    def key(pad: str) -> list:
        return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", pad.upper())]

    seen: dict[str, str] = {}
    for p in part.pins_on(net):
        seen.setdefault(p.pad, p.name)
    return [(pad, seen[pad]) for pad in sorted(seen, key=key)]


def input_net_choices(view: DesignView, part: Part | None, out_net: str | None) -> list[str]:
    """A regulator's possible inputs: the part's own nets, not ground and not
    its output - rails first (named like one / drawn with a power port), then
    the rest, so a feedback / enable net is still pickable if it really is
    the input."""
    if part is None:
        return []
    from fypa.autosetup.nets import REG_IN_PINS, SW_PINS, pin_base

    nets = [n for n in part.nets() if n != out_net and not view.is_gnd(n)]

    def rank(n: str) -> tuple:
        pins = {pin_base(p.name) for p in part.pins_on(n)}
        # A net on a Vin-named pin first; a switch node last of the rails
        # (NetU9_VCC_HDIO_7 reads like a rail by name but sits on SW pins).
        if pins & REG_IN_PINS:
            tier = 0
        elif pins & SW_PINS:
            tier = 2
        else:
            tier = 1 if (looks_like_rail(n) or n.upper() in view.power_ports) else 2
        return (tier, -len(part.pins_on(n)), n)

    return sorted(nets, key=rank)


def other_rails(view: DesignView, part: Part, net: str) -> list[str]:
    """The part's other power rails - named like a rail or drawn with a power
    port - so a bypass / feedback / enable net doesn't count (falling back to
    every non-ground net when none of them reads like a rail)."""
    nets = [n for n in part.nets() if n != net and not view.is_gnd(n)]
    rails = [n for n in nets if looks_like_rail(n) or n.upper() in view.power_ports]
    return sorted(rails or nets)


# --- autofill ----------------------------------------------------------------------


def autofill(d: EditorDirective, view: DesignView, *,
             taken: Collection[str] = ()) -> list[str]:
    """Fill the directive's empty fields from the design; returns what changed.

    Only empty fields are touched, so anything the user typed stays. A load's
    part is only guessed among :func:`load_candidates`, never from ``taken``
    (parts already on its net as a load, source or regulator)."""
    filled: list[str] = []
    net = d.p_net
    if not net:
        return filled
    if d.role in SUPPLY_ROLES and d.voltage is None:
        v = rail_voltage(net)
        if v is not None:
            d.voltage = v
            filled.append("voltage")
    if d.kind == "free":
        return filled        # a free marker has no part to guess
    if not d.designator:
        prefer = "supply" if d.role in SUPPLY_ROLES else "load"
        cands = parts_on_net(view, net, prefer=prefer)
        if d.role == "SINK":
            ok = load_candidates(view, net, taken)
            cands = [c for c in cands if c[0].upper() in ok]
        if len(cands) == 1 or (cands and d.role == "SINK"):
            d.designator = cands[0][0]
            filled.append("part")
    part = view.part(d.designator) if d.designator else None
    if part is None:
        return filled
    if not d.n_net and not d.single_net:
        g = view.gnd_net_of(part)
        if g:
            set_ground(d, g)
            filled.append("ground")
    if d.role == "REGULATOR" and not d.in_p_net:
        # The one net on input-named pins (VIN_1…VIN_14 on a module), else the
        # part's one other rail.
        from fypa.autosetup.nets import REG_IN_PINS, pin_base

        by_name = {p.net for p in part.pins
                   if p.net and p.net != net and not view.is_gnd(p.net)
                   and pin_base(p.name) in REG_IN_PINS}
        others = sorted(by_name) if by_name else other_rails(view, part, net)
        if len(others) == 1:
            d.in_p_net = others[0]
            filled.append("input")
    return filled


def preset(view: DesignView, net: str, role: str, suggestion=None, *,
           taken: Collection[str] = ()) -> EditorDirective:
    """New supply / load on ``net`` for the Topology tab's click-to-add.

    ``role`` is SOURCE, REGULATOR (output on ``net``) or SINK. A classifier
    ``suggestion`` for that net (an auto-setup
    :class:`~fypa.autosetup.classify.Suggestion`) supplies the part and its
    values; without one only the net is set and :func:`autofill` does the
    rest (it picks the part itself when there's one obvious choice, and for
    a load never one in ``taken``: parts already on the net)."""
    d = new_load() if role == "SINK" else new_supply()
    if role == "REGULATOR":
        set_supply_type(d, "LDO")
    d.p_net = net
    s = suggestion
    if s is not None and s.role == role and s.p_net == net:
        part = view.part(s.designator)
        # Kept even when the part has no pin on the net: a buck's output
        # is the far side of its inductor.
        if part is not None:
            d.designator = part.designator
            if role == "SINK":
                d.current = s.current
            else:
                d.voltage = s.voltage
            if role == "REGULATOR":
                set_supply_type(d, "Switcher" if (s.regulator_type or "").upper() == "SMPS"
                                else "LDO")
                if s.in_p_net and s.in_p_net != net and part.pins_on(s.in_p_net):
                    d.in_p_net = s.in_p_net
                if d.regulator_type == "SMPS":
                    d.efficiency = s.efficiency
                    d.smps_topology = s.smps_topology
            if s.single_net and role != "REGULATOR":
                set_ground(d, IDEAL_RETURN)
            elif s.n_net:
                set_ground(d, s.n_net)
    autofill(d, view, taken=taken)
    return d


def split_load(view: DesignView, designator: str, total: float,
               ground: str | None = None) -> list[EditorDirective]:
    """One load per supply net of a part, sharing ``total`` amps by how many
    supply pins sit on each net (KiPI's "Split across nets…")."""
    part = view.part(designator)
    if part is None:
        return []
    counts: dict[str, int] = defaultdict(int)
    for p in part.pins:
        if p.net and not view.is_gnd(p.net) and is_supply_pin(p.name):
            counts[p.net] += 1
    if not counts:   # no supply-named pins: every non-ground rail it touches
        for n in other_rails(view, part, ""):
            counts[n] = len(part.pins_on(n))
    pins = sum(counts.values()) or 1
    gnd = ground or view.gnd_net_of(part)
    out = []
    for net, n in sorted(counts.items()):
        d = new_load()
        d.designator = part.designator
        d.p_net = net
        d.current = total * n / pins
        set_ground(d, gnd or IDEAL_RETURN)
        out.append(d)
    return out


# --- schematic directives ---------------------------------------------------------


def _term_net(term: dict | None) -> str | None:
    if not term or term.get("ideal_return"):
        return None
    if term.get("requested_net"):
        return term["requested_net"]
    for p in term.get("pins") or []:
        if p.get("net"):
            return p["net"]
    return None


def _term_pads(term: dict | None) -> list[str] | None:
    pads = sorted({str(p["pad"]) for p in (term or {}).get("pins") or []
                   if p.get("pad") and not str(p["pad"]).startswith("(")})
    return pads or None


def sense_from_terminal(term: dict | None, all_pads=None
                        ) -> tuple[list[str] | None, list[str] | None]:
    """``(designators, pins)`` of a metadata remote-sense terminal (one side
    of a directive's ``remote_sense``), as an editor directive's
    ``sense_des`` / ``sense_pins``; ``(None, None)`` when that side senses
    locally.

    ``all_pads(designators)`` - every pad those parts have on the sense net,
    or ``None`` when unknown - lets a sense point on all of them come back
    as ``pins=None`` ("all of its pins") rather than as a hand-picked list
    that happens to hold every pad."""
    if not term:
        return None, None
    des: list[str] = []
    pads: list[str] = []
    for p in term.get("pins") or []:
        comp, pad = p.get("component"), p.get("pad")
        if comp and comp not in des:
            des.append(str(comp))
        if pad and not str(pad).startswith("(") and str(pad) not in pads:
            pads.append(str(pad))
    if not des:
        return None, None
    if all_pads is not None and pads:
        every = all_pads(des)
        if every and {x.upper() for x in pads} >= {x.upper() for x in every}:
            return des, None
    return des, pads or None


def _part_pads(view: DesignView | None, net: str | None):
    """``all_pads`` for :func:`sense_from_terminal` from a design view."""
    if view is None or not net:
        return None

    def every(designators: list[str]) -> list[str] | None:
        out: list[str] = []
        for des in designators:
            part = view.part(des)
            if part is None:
                return None
            out += [p.pad for p in part.pins_on(net)]
        return out
    return every


def from_schematic(md: dict, view: DesignView | None = None
                   ) -> EditorDirective | None:
    """Editable copy of a schematic SOURCE / SINK / REGULATOR (metadata
    dict) that overrides it on the next solve - the wizard's Override."""
    role = md.get("role")
    terms = md.get("terminals") or {}
    des = md.get("designator")
    if role == "SOURCE" or role == "SINK":
        n_term = terms.get("N")
        single = n_term is None or bool((n_term or {}).get("ideal_return"))
        d = EditorDirective(kind="component", role=role, designator=des,
                            single_net=single, p_net=_term_net(terms.get("P")),
                            n_net=None if single else _term_net(n_term),
                            p_pins=_term_pads(terms.get("P")),
                            n_pins=None if single else _term_pads(n_term))
        if role == "SOURCE":
            d.voltage = md.get("value")
        else:
            d.current = md.get("value")
            d.min_voltage = md.get("min_voltage")
            d.max_voltage = md.get("max_voltage")
    elif role == "REGULATOR":
        d = EditorDirective(kind="component", role="REGULATOR", designator=des,
                            single_net=False,
                            p_net=_term_net(terms.get("OUT_P")),
                            n_net=_term_net(terms.get("OUT_N")),
                            in_p_net=_term_net(terms.get("IN_P")),
                            in_n_net=_term_net(terms.get("IN_N")),
                            p_pins=_term_pads(terms.get("OUT_P")),
                            in_p_pins=_term_pads(terms.get("IN_P")),
                            voltage=md.get("value"),
                            regulator_type=(md.get("regulator_type") or "LDO").upper(),
                            efficiency=md.get("efficiency"),
                            smps_topology=md.get("smps_topology"),
                            dropout=md.get("dropout"),
                            vin_min=md.get("vin_min"),
                            vin_max=md.get("vin_max"))
    else:
        return None
    if role in ("SOURCE", "REGULATOR"):
        # The metadata carries the resolved range, so a schematic PDN_V_TOL
        # comes across as explicit limits.
        d.v_min = md.get("v_min")
        d.v_max = md.get("v_max")
        # Remote sense comes across as the parts and pads it landed on.
        sense = md.get("remote_sense") or {}
        d.sense_des, d.sense_pins = sense_from_terminal(
            sense.get("P"), _part_pads(view, d.p_net))
        if not d.single_net:
            d.sense_n_des, d.sense_n_pins = sense_from_terminal(
                sense.get("N"), _part_pads(view, d.n_net))
    d.overrides_designator = des
    return d


def schematic_entries(metadata: dict | None, editor_directives,
                      view: DesignView | None = None) -> list[Entry]:
    """Locked rows for schematic supplies / loads not already overridden."""
    overridden = {ed.overrides_designator for ed in editor_directives
                  if getattr(ed, "overrides_designator", None)}
    out = []
    for md in (metadata or {}).get("directives") or []:
        if md.get("schdoc") in ("(editor)", "(auto-bridge)"):
            continue
        if md.get("role") not in ("SOURCE", "SINK", "REGULATOR"):
            continue
        if md.get("designator") in overridden:
            continue
        d = from_schematic(md, view)
        if d is not None:
            out.append(Entry(directive=d, locked=True, schematic=md))
    return out


# --- validation -------------------------------------------------------------------


@dataclass
class Issue:
    level: str          # "error" blocks Apply; "warning" doesn't
    entry_id: str
    text: str


def _bridge_groups(view: DesignView, bridges: Sequence[tuple[str, str]] = ()):
    """``find(net) -> group root`` over the view's bridges (SERIES directives,
    0 Ω links) plus ``bridges``; case-insensitive."""
    parent: dict[str, str] = {}

    def find(n: str) -> str:
        n = n.upper()
        parent.setdefault(n, n)
        while parent[n] != n:
            parent[n] = parent[parent[n]]
            n = parent[n]
        return n

    for a, b in list(bridges) + list(view.bridges):
        parent[find(a)] = find(b)
    return find


# Two-pin parts a supply reaches its rail through without a pin on it: a
# buck's inductor (SW pin -> L -> VOUT), an output ferrite.
SERIES_PART_PREFIXES = ("L", "FB", "FL")


def reach_through_series(view: DesignView, part: Part, net: str,
                         bridges: Sequence[tuple[str, str]] = ()) -> str | None:
    """How ``part`` reaches ``net`` with no pin on it, or ``None``.

    ``"L5"`` when one of its nets is the far end of a two-pin inductor /
    ferrite on ``net`` (the classifier puts a buck's output past its
    inductor); ``"a series link"`` when one of its nets is bridged to
    ``net`` by a SERIES directive or a 0 Ω link."""
    find = _bridge_groups(view, bridges)
    target = find(net)
    mine = {find(n) for n in part.nets() if not view.is_gnd(n)}
    if target in mine:
        return "a series link"
    for other in view.parts:
        if other is part or other.prefix not in SERIES_PART_PREFIXES:
            continue
        ends = other.nets()
        if len(ends) != 2:
            continue
        a, b = (find(n) for n in ends)
        if (a == target and b in mine) or (b == target and a in mine):
            return other.designator
    return None


def parts_on_bridged_nets(view: DesignView, net: str, *, prefer: str = "",
                          taken: Collection[str] = (),
                          ) -> list[tuple[str, str, str]]:
    """``(designator, label, its net)`` for parts with no pin on ``net`` but
    a pin on a net shorted to it (a SERIES directive, a Net Tie / 0 Ω
    auto-bridge, a link the loader absorbed), ordered as
    :func:`parts_on_net`. ``its net`` is the shorted net the part has the
    most pins on: a sink on that part belongs on that net, since the solve
    finds its pads by net."""
    find = _bridge_groups(view)
    target = find(net)
    here = {p.designator.upper() for p in view.parts_on(net)}
    others = sorted({n for p in view.parts for n in p.nets()
                     if n.upper() != net.upper() and not view.is_gnd(n)
                     and find(n) == target})
    if not others:
        return []
    taken_up = {t.upper() for t in taken}
    rows = []
    for part in view.parts:
        if part.designator.upper() in here:
            continue
        counts = [(len(part.pins_on(n)), n) for n in others]
        counts = [c for c in counts if c[0]]
        if not counts:
            continue
        n, on = max(counts, key=lambda c: (c[0], c[1]))
        if prefer == "supply":
            kind = 0 if part.prefix in IC_PREFIXES | CONNECTOR_PREFIXES else 1
        elif prefer == "load":
            kind = 0 if part.prefix in IC_PREFIXES else 1
        else:
            kind = 0
        is_taken = part.designator.upper() in taken_up
        label = (f"{part.designator}  {part.mpn or part.value_text}".rstrip()
                 + f"  ({n})  - on {on} (shorted)")
        if is_taken:
            label += ", already a sink there"
        rows.append(((is_taken, kind, -n, part.designator), part.designator, label, on))
    rows.sort()
    return [(des, label, on) for _k, des, label, on in rows]


def validate(entries: list[Entry], view: DesignView,
             bridges: Sequence[tuple[str, str]] = ()) -> list[Issue]:
    issues: list[Issue] = []
    seen: dict[tuple, str] = {}
    for e in entries:
        if e.locked:
            continue
        d = e.directive
        if e.is_free:
            name = f"Free marker {free_marker_where(d)}"
        else:
            name = d.designator or "new entry"

        def err(text: str, _id=d.id, _name=name) -> None:
            issues.append(Issue("error", _id, f"{_name}: {text}"))

        if not d.p_net:
            err("pick a net")
            continue
        if e.is_free:
            _validate_free(err, d)
            continue
        if not d.designator:
            err("pick the part")
            continue
        part = view.part(d.designator)
        if part is None:
            err(f"{d.designator} isn't on the board")
            continue
        # A multi-phase regulator's power flows through its phases' stages
        # and inductors; the row's own part is the controller.
        multi = bool(d.role == "REGULATOR"
                     and (d.phase_in_des or d.phase_out_des
                          or d.phase_ret_des))
        if multi:
            _check_phases(err, view, d, bridges)
        elif not part.pins_on(d.p_net):
            via = reach_through_series(view, part, d.p_net, bridges)
            if via is None:
                err(f"has no pin on {d.p_net}")
            elif d.role != "REGULATOR":
                # Solvable (it couples at the part's centre on the net), but
                # the series part between them is then left out of the path.
                issues.append(Issue(
                    "warning", d.id,
                    f"{name}: reaches {d.p_net} through {via}, not a pin of "
                    f"its own - set it on the net its pins are on so {via} "
                    "stays in the current path"))
            # A regulator's output past its inductor is how it's built.
        if part.pins_on(d.p_net):
            _check_pins(err, part, d.p_net, d.p_pins, "pins")
        if d.role in SUPPLY_ROLES:
            if d.voltage is None or d.voltage == 0:
                err("enter the output voltage")
            elif d.v_tol or d.v_min is not None or d.v_max is not None:
                from fypa.altium.annotations import resolve_voltage_range
                try:
                    resolve_voltage_range(d.voltage, d.v_tol, d.v_min, d.v_max)
                except ValueError as e:
                    err(f"output range: {e}")
            # A negative output is a negative rail; a sign that disagrees
            # with the rail's name is almost always a slip, and it turns the
            # current round on every load on that rail.
            named = rail_voltage(d.p_net)
            if d.voltage and named and (named < 0) != (d.voltage < 0):
                issues.append(Issue(
                    "warning", d.id,
                    f"{name}: {d.p_net} reads as a {named:g} V rail, but the "
                    f"output is set to {d.voltage:g} V - check the sign"))
        elif d.current is None or d.current <= 0:
            err("enter the current")
        elif any(v is not None and v < 0
                 for v in (d.min_voltage, d.max_voltage)):
            err("voltage limits are sizes (distance from 0 V) - on a "
                "negative rail leave out the minus sign")
        elif (d.min_voltage is not None and d.max_voltage is not None
              and d.max_voltage < d.min_voltage):
            err("max voltage is below min voltage")
        gnd = d.n_net
        if not d.single_net:
            if not gnd:
                err("pick the ground / return net")
            elif gnd == d.p_net:
                err("ground and supply are the same net")
            elif not part.pins_on(gnd) and not multi:
                issues.append(Issue("warning", d.id,
                                    f"{name}: has no pin on {gnd} - the return "
                                    "couples at the part's centre"))
        if d.role == "REGULATOR":
            if not d.in_p_net:
                err("pick the input net")
            elif d.in_p_net == d.p_net:
                err("input and output are the same net")
            elif not multi:
                if part.pins_on(d.in_p_net):
                    _check_pins(err, part, d.in_p_net, d.in_p_pins, "input pins")
                elif reach_through_series(view, part, d.in_p_net, bridges) is None:
                    err(f"has no pin on its input {d.in_p_net}")
            if (d.regulator_type or "") == "SMPS" and d.efficiency is not None \
                    and not (0 < d.efficiency <= 1):
                err("efficiency must be between 0 and 100 %")
            if (d.voltage is not None and d.voltage < 0
                    and (d.smps_topology or "") == "INVERTER"):
                # INVERTER is the motor / bridge-driver model: its input
                # current ignores the input voltage, so a +5 V to -15 V
                # converter would draw a third of what it should.
                issues.append(Issue(
                    "warning", d.id,
                    f"{name}: INVERTER is for motor and bridge drivers, and "
                    "its input current ignores the input voltage - clear "
                    "the topology for an inverting converter"))
            if any(v is not None and v < 0
                   for v in (d.dropout, d.vin_min, d.vin_max)):
                err("dropout and input limits are sizes (distance from "
                    "0 V) - on a negative rail leave out the minus sign")
            elif (d.vin_min is not None and d.vin_max is not None
                  and d.vin_max < d.vin_min):
                err("input max is below input min")
        if d.role in SUPPLY_ROLES:
            _check_sense(err, view, d)
        key = (d.designator, d.role, d.p_net)
        if key in seen:
            err(f"duplicates another {d.role.lower()} on {d.p_net}")
        seen[key] = d.id

    # Loads on rails nothing supplies (warning: the solve skips open rails).
    find = _bridge_groups(view, bridges)
    # The rows (locked schematic ones included) are the whole supply side -
    # not view.driven, which still counts editor supplies being removed here.
    supplied = {find(e.directive.p_net) for e in entries
                if e.is_supply and e.directive.p_net}
    # Rails a source with an ideal return sits on, and the return nets of
    # the rest (copper-return sources and regulators) for the message.
    ideal_supplied = {find(e.directive.p_net) for e in entries
                      if e.directive.role == "SOURCE" and e.directive.single_net
                      and e.directive.p_net}
    copper_returns: dict[str, set[str]] = {}
    for e in entries:
        s = e.directive
        if e.is_supply and s.p_net and not (s.role == "SOURCE" and s.single_net):
            if s.n_net:
                copper_returns.setdefault(find(s.p_net), set()).add(s.n_net)
    for e in entries:
        d = e.directive
        if e.locked or d.role != "SINK" or not d.p_net:
            continue
        who = (f"Free marker {free_marker_where(d)}" if e.is_free
               else d.designator or "sink")
        rail = find(d.p_net)
        if rail not in supplied:
            issues.append(Issue("warning", d.id,
                                f"{who}: nothing supplies {d.p_net} yet"))
        elif d.single_net and rail not in ideal_supplied:
            # Its current flows into an ideal 0 V node that only an
            # ideal-return source can take it back from (see
            # fypa.open_loop): the solve would skip it.
            gnds = sorted(copper_returns.get(rail, ()))
            hint = (f"pick {' or '.join(gnds)} as its ground" if gnds
                    else "pick its ground net")
            issues.append(Issue(
                "error", d.id,
                f"{who}: has an ideal return, but {d.p_net} is supplied "
                f"through copper, so its current has no way back - {hint}"))
    return issues


def _check_phases(err, view: DesignView, d: EditorDirective,
                  bridges: Sequence[tuple[str, str]] = ()) -> None:
    """A multi-phase REGULATOR's phases: two or more, each a power stage on
    the IN and GND nets and an inductor on the OUT net. Discrete FETs split
    the stage: the high-side FET (in the stages list) on IN, the low-side
    FET (``phase_ret_des``) on GND."""
    stages, inductors = d.phase_in_des or [], d.phase_out_des or []
    lows = d.phase_ret_des
    if (d.regulator_type or "") != "SMPS":
        err("a multi-phase regulator is a switcher - set the type to Switcher")
        return
    if len(stages) != len(inductors):
        err(f"give one inductor per power stage ({len(stages)} stages, "
            f"{len(inductors)} inductors)")
        return
    if len(stages) < 2:
        err("a multi-phase regulator needs two or more phases")
        return
    if lows is not None and len(lows) != len(stages):
        err(f"give one low-side FET per high-side FET ({len(stages)} "
            f"high-side, {len(lows)} low-side)")
        return
    gnd = d.n_net
    stage_word = "power stage" if lows is None else "high-side FET"
    for k, (stage, inductor) in enumerate(zip(stages, inductors), start=1):
        sp, lp = view.part(stage), view.part(inductor)
        if sp is None:
            err(f"phase {k}: {stage_word} {stage} isn't on the board")
        else:
            if d.in_p_net and not sp.pins_on(d.in_p_net) and \
                    reach_through_series(view, sp, d.in_p_net, bridges) is None:
                err(f"phase {k}: {stage} has no pin on the input {d.in_p_net}")
            if lows is None and gnd and not sp.pins_on(gnd):
                err(f"phase {k}: {stage} has no pin on {gnd} - for discrete "
                    "FETs list the low-side FETs too")
        if lows is not None:
            low = lows[k - 1]
            rp = view.part(low)
            if rp is None:
                err(f"phase {k}: low-side FET {low} isn't on the board")
            elif gnd and not rp.pins_on(gnd):
                err(f"phase {k}: low-side FET {low} has no pin on {gnd}")
        if lp is None:
            err(f"phase {k}: inductor {inductor} isn't on the board")
        elif d.p_net and not lp.pins_on(d.p_net):
            err(f"phase {k}: {inductor} has no pin on the output {d.p_net}")


def _validate_free(err, d: EditorDirective) -> None:
    """A free marker's values: the net and location are the Board's, so
    only the value, output range / voltage limits and return are checked."""
    if d.role == "SOURCE":
        if d.voltage is None or d.voltage == 0:
            err("enter the voltage")
        elif d.v_tol or d.v_min is not None or d.v_max is not None:
            from fypa.altium.annotations import resolve_voltage_range
            try:
                resolve_voltage_range(d.voltage, d.v_tol, d.v_min, d.v_max)
            except ValueError as e:
                err(f"output range: {e}")
    elif d.current is None or d.current <= 0:
        err("enter the current")
    elif (d.min_voltage is not None and d.max_voltage is not None
          and d.max_voltage < d.min_voltage):
        err("max voltage is below min voltage")
    if not d.single_net:
        if not d.n_net:
            err("pick the ground / return net")
        elif d.n_net == d.p_net:
            err("ground and supply are the same net")


def _check_sense(err, view: DesignView, d: EditorDirective) -> None:
    """A supply's remote-sense parts and pins: what the resolve would refuse
    (see ``_resolve_sense`` in :mod:`fypa.editor_directives`)."""
    two_net = not d.single_net or d.role == "REGULATOR"
    for what, des_list, pins, net in (
            ("sense", d.sense_des, d.sense_pins, d.p_net),
            ("return sense", d.sense_n_des, d.sense_n_pins,
             d.n_net if two_net else None)):
        if not net:
            continue
        if not des_list:
            if pins:
                err(f"{what} pins are set but not the part they're on")
            continue
        have: set[str] = set()
        bad = False
        for des in des_list:
            part = view.part(des)
            if part is None:
                err(f"{what} part {des} isn't on the board")
                bad = True
            elif not part.pins_on(net):
                err(f"{what} part {des} has no pin on {net}")
                bad = True
            else:
                have |= {p.pad.upper() for p in part.pins_on(net)}
        if bad or pins is None:
            continue
        if not pins:
            err(f"tick at least one {what} pin on {net} (or tick All)")
            continue
        missing = [p for p in pins if p.upper() not in have]
        if missing:
            err(f"{what} pins {', '.join(missing)} aren't on {net}")


def _check_pins(err, part: Part, net: str, pins: list[str] | None, what: str) -> None:
    if pins is None:
        return   # all of its pins on the net
    if not pins:
        err(f"tick at least one of its {what} on {net} (or tick All)")
        return
    have = {p.pad.upper() for p in part.pins_on(net)}
    missing = [p for p in pins if p.upper() not in have]
    if missing:
        err(f"{what} {', '.join(missing)} aren't on {net}")

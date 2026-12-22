"""Gather one rail's AC inputs from the loaded design, Qt-free.

The viewer's capacitor rows (``_compute_cap_report``) already carry each
part's identification bundle and Tier-1 breakdown; this module adds the
capacitor model (library / group / override), the probes, the regulator and
the plane pair, and packs them into :class:`fypa.acpdn.rail.RailInputs`.
"""

from __future__ import annotations

import logging
import math
from collections import Counter

from fypa.acpdn import library
from fypa.acpdn.cavity import Physics
from fypa.acpdn.rail import CapInput, CavityInput, LinkInput, PortInput, \
    RailInputs, SeriesInput
from fypa.acpdn.setup import AcSetup, Probe, RailAc
from fypa.acpdn.targets import TargetMask
from fypa.acpdn.vrm import VrmModel, preset_for_directive

log = logging.getLogger(__name__)


# --- capacitor models -----------------------------------------------------------

def row_type_and_package(row: dict) -> tuple[str | None, str | None]:
    cap = row.get("cap")
    footprint = getattr(cap, "footprint", "") if cap is not None else \
        row.get("footprint", "")
    return library.classify(footprint, row.get("package"))


def resolve_row(row: dict, setup: AcSetup | None, package_library=None
                ) -> tuple[library.ResolvedModel, str]:
    """The model a capacitor row ends up with, and its group key."""
    cap_type, pkg = row_type_and_package(row)
    c = row.get("capacitance_f")
    group_by = setup.group_by if setup is not None else "package_value"
    cap = row.get("cap")
    key = library.group_key(cap_type, pkg, c, group_by,
                            getattr(cap, "part_number", None))
    group = setup.groups.get(key) if setup is not None else None
    res = library.resolve(
        cap_type, pkg, c, group,
        esl_override=(row.get("esl_override_h")
                      if row.get("esl_is_override") else None),
        esr_override=(row.get("esr_override_ohm")
                      if row.get("esr_is_override") else None),
        package_library=package_library)
    return res, key


def row_model_kwargs(row: dict) -> dict:
    """The model fields a CapInput takes from a capacitor row: the derated
    capacitance, the dissipation factor and any imported impedance."""
    table = row.get("model_table")
    kw = {
        "capacitance_f": row.get("capacitance_eff_f",
                                 row.get("capacitance_f")),
        "df": float(row.get("df") or 0.0),
        "tolerance_pct": float(row.get("tolerance_pct") or 10.0),
    }
    if table is not None and getattr(table, "is_table", False):
        kw["table_f"] = tuple(table.table_f)
        kw["table_z"] = tuple(complex(a, b) for a, b in
                              zip(table.table_re, table.table_im))
    return kw


def rating(row: dict, limit_nh: float) -> tuple[str, str]:
    """Per-capacitor rating with a plain reason, no solve needed."""
    if not row.get("included", True):
        return "Excluded", "Not part of the analysis (Use is unticked)."
    if not row.get("model_known", True):
        return "No model", ("No ESL / ESR for this part's type - set a model "
                            "on Capacitor Models.")
    if not row.get("capacitance_f"):
        return "No model", "No capacitance value was parsed."
    cap = row.get("cap")
    if cap is not None and cap.cavity is None:
        return "Not on a plane", ("No plane pair reachable from its vias; "
                                  "its loop is a fallback estimate.")
    l_best = None
    for k in ("l3_nh", "l2_nh", "l1_nh"):
        if row.get(k) is not None:
            l_best = row[k]
            break
    flags = row.get("flags") or ()
    if l_best is None:
        return "Marginal", "No loop inductance yet."
    if l_best > 2.0 * limit_nh:
        return "Poorly connected", (
            f"Loop {l_best:.2g} nH is over twice the {limit_nh:g} nH limit"
            + (f" ({', '.join(flags)})" if flags else "") + ".")
    if l_best > limit_nh or flags:
        why = f"loop {l_best:.2g} nH" + (
            f" over the {limit_nh:g} nH limit" if l_best > limit_nh else "")
        if flags:
            why += ("; " if why else "") + ", ".join(flags)
        return "Marginal", why[0].upper() + why[1:] + "."
    return "Good", f"Loop {l_best:.2g} nH, within the {limit_nh:g} nH limit."


# --- probes and the regulator ---------------------------------------------------

def rail_directives(directives: list[dict], members: set[str], role: str
                    ) -> list[dict]:
    from fypa.caploop.identify import _terminal_nets
    term_name = {"SINK": "P", "SOURCE": "P", "REGULATOR": "OUT_P"}[role]
    out = []
    for d in directives or []:
        if d.get("role") != role:
            continue
        term = (d.get("terminals") or {}).get(term_name) or {}
        if _terminal_nets(term) & members:
            out.append(d)
    return out


def regulator_inputs(directives: list[dict], members: set[str]
                     ) -> list[dict]:
    """REGULATOR directives whose *input* is on the rail - loads on it."""
    from fypa.caploop.identify import _terminal_nets
    out = []
    for d in directives or []:
        if d.get("role") != "REGULATOR":
            continue
        term = (d.get("terminals") or {}).get("IN_P") or {}
        if _terminal_nets(term) & members:
            out.append(d)
    return out


def default_probes(rail: str, rail_ac: RailAc, directives: list[dict],
                   members: set[str], voltage_v: float | None) -> list[Probe]:
    """One probe per load on the rail - each SINK, and each regulator fed
    from it - made once and then kept (the user's edits persist)."""
    pd = rail_ac.probe_defaults or {}
    sinks = rail_directives(directives, members, "SINK")
    sinks.sort(key=lambda d: -float(d.get("value") or 0.0))
    loads = [(d, "") for d in sinks] + [
        (d, "IN") for d in regulator_inputs(directives, members)]
    out = []
    for d, terminal in loads:
        label = d.get("label") or d.get("designator") or "load"
        t = TargetMask(voltage_v=float(voltage_v or 0.0),
                       ripple_pct=float(pd.get("ripple_pct", 5.0)),
                       # A SINK's value is its current (half of it as the
                       # step); a regulator's value is a voltage, so its
                       # input takes the rail default (1 A).
                       transient_current_a=float(
                           pd.get("transient_current_a",
                                  (max(float(d.get("value") or 0.0) * 0.5,
                                       0.0) or 1.0) if not terminal
                                  else 1.0)),
                       f_cutoff_hz=float(pd.get("f_max_hz", 100e6)))
        t.recompute()
        out.append(Probe(name=str(label) + (" input" if terminal else ""),
                         label=str(label), auto=True, target=t,
                         terminal=terminal))
    return out


def ensure_vrm(rail_ac: RailAc, directives: list[dict], members: set[str]
               ) -> dict | None:
    """The directive that drives the rail, and the VRM preset for it while
    the user hasn't chosen one."""
    drivers = (rail_directives(directives, members, "REGULATOR")
               + rail_directives(directives, members, "SOURCE"))
    d = None
    if rail_ac.vrm.label:
        d = next((x for x in drivers if x.get("label") == rail_ac.vrm.label),
                 None)
    if d is None and drivers:
        d = drivers[0]
    if rail_ac.vrm_from_preset and rail_ac.vrm.assumed:
        preset = preset_for_directive(d)
        if rail_ac.vrm.preset != preset or not rail_ac.vrm.label:
            keep_adv = rail_ac.vrm.advanced
            rail_ac.vrm = VrmModel.from_preset(
                preset, label=(d.get("label") if d else "") or "")
            rail_ac.vrm.advanced = keep_adv
    elif d is not None and not rail_ac.vrm.label:
        rail_ac.vrm.label = d.get("label") or ""
    return d


# --- geometry -------------------------------------------------------------------

def _pins_for(d: dict | None, probe: Probe | None = None
              ) -> tuple[tuple[dict, ...], tuple[dict, ...]]:
    from fypa.caploop.identify import _directive_pins
    if d is None:
        return (), ()
    if probe is not None and probe.terminal == "IN":
        terms = d.get("terminals") or {}
        p = tuple((terms.get("IN_P") or {}).get("pins", []))
        n = tuple((terms.get("IN_N") or {}).get("pins", []))
    else:
        p, n = _directive_pins(d)
    if probe is not None and probe.kind in ("pin_group", "pin_pair") \
            and probe.pins:
        want = {x.strip().upper() for x in probe.pins}

        def _keep(pin: dict) -> bool:
            names = {str(pin.get("pad", "")).upper(),
                     str(pin.get("pad_label", "")).upper()}
            return bool(names & want)
        p = tuple(x for x in p if _keep(x)) or p
        n = tuple(x for x in n if _keep(x)) or n
        if probe.kind == "pin_pair":
            p, n = p[:1], n[:1]
    return p, n


def _port_from_pins(label: str, p_pins, n_pins, extracted, rail_idx: set[int],
                    return_idx: set[int], settings, cav_depth_fn,
                    h_cav_mm: float, via_arrays=None) -> PortInput:
    """Port at the escape vias of a device's rail pins, plus the via-pair
    inductance from its pins down to the cavity."""
    from fypa.caploop.identify import associate_escape_vias
    from fypa.caploop.partial import via_group_loop_h
    from fypa.caploop.tier2_fem import _MIN_PORT_RADIUS_MM, _pads_at, \
        _via_radius
    from fypa.caploop.tier3 import barrels

    enabled = extracted.enabled_copper_layer_ids()
    layer = int(p_pins[0].get("layer_id") or 1) if p_pins else 1
    pads = _pads_at(extracted, tuple(p_pins))
    vias = associate_escape_vias(pads, extracted, rail_idx, enabled, settings,
                                 layer, via_arrays=via_arrays) if pads else ()
    if vias:
        xys = tuple((v.x_mm, v.y_mm) for v in vias)
        radius = _via_radius(vias, settings)
    else:
        xys = tuple((float(p["x_mm"]), float(p["y_mm"])) for p in p_pins)
        radius = _MIN_PORT_RADIUS_MM + settings.plane_antipad_clearance_mm
    note = ""
    l_via = 0.0
    rvias = ()
    if n_pins:
        rpads = _pads_at(extracted, tuple(n_pins))
        rvias = associate_escape_vias(rpads, extracted, return_idx, enabled,
                                      settings, layer,
                                      via_arrays=via_arrays) if rpads else ()
    if vias and rvias:
        l_via = via_group_loop_h(barrels(vias), barrels(rvias),
                                 cav_depth_fn(layer) + 0.5 * h_cav_mm)
    elif not vias:
        note = "no escape vias found - port placed at the pins"
    return PortInput(label=label, port_xys=xys, port_radius_mm=radius,
                     l_via_h=l_via, note=note)


def _dominant_cavity(rows: list[dict]):
    counts = Counter((r["cap"].cavity.layer_rail, r["cap"].cavity.layer_return)
                     for r in rows if r.get("cap") is not None
                     and r["cap"].cavity is not None)
    if not counts:
        return None, None
    key = max(counts, key=lambda k: counts[k])
    cap = next(r["cap"] for r in rows if r.get("cap") is not None
               and r["cap"].cavity is not None
               and (r["cap"].cavity.layer_rail,
                    r["cap"].cavity.layer_return) == key)
    return key, cap


def _stackup_value(extracted, layer_id: int, attr: str):
    for s in extracted.stackup:
        if s.layer_id == layer_id:
            return getattr(s, attr, None)
    return None


def build(rail: str, rows: list[dict], extracted, net_layer_shapes,
          rail_to_members: dict[str, list[str]], directives: list[dict],
          settings, rail_ac: RailAc, setup: AcSetup,
          include_virtual: bool = True) -> RailInputs:
    """All of one rail's AC inputs."""
    from fypa.caploop.identify import BOTTOM_LAYER_ID, TOP_LAYER_ID
    from fypa.caploop.impedance import DEFAULT_DK, plane_capacitance_f
    from fypa.caploop.tier2_fem import Tier2Error, _via_radius, \
        build_cavity_sheet

    notes: list[str] = []
    members = set(rail_to_members.get(rail, [rail])) | {rail}
    rail_rows = [r for r in rows if r.get("rail") == rail
                 and r.get("included", True)]
    voltage = next((r.get("design_voltage_v") for r in rail_rows
                    if r.get("design_voltage_v")), None)
    if voltage is None:
        from fypa.caploop.identify import design_voltage_for_rail
        voltage = design_voltage_for_rail(members, directives)

    # --- capacitors
    caps: list[CapInput] = []
    for r in rail_rows:
        cap = r.get("cap")
        t1 = r.get("tier1")
        l_best = None
        for k in ("l3_nh", "l2_nh", "l1_nh"):
            if r.get(k) is not None:
                l_best = r[k] * 1e-9
                break
        l_mount = None
        xys: tuple = ()
        radius = 0.3
        cav_key = None
        if t1 is not None and not t1.is_fallback:
            l_mount = t1.escape_rail_h + t1.escape_return_h + t1.via_loop_h
        pad_attached = False
        if cap is not None and cap.vias_rail and cap.vias_return:
            xys = tuple((v.x_mm, v.y_mm)
                        for v in cap.vias_rail + cap.vias_return)
            radius = _via_radius(cap.vias_rail + cap.vias_return, settings)
        elif cap is not None and (cap.pads_rail or cap.pads_return):
            # No via of its own on one side: its current reaches the planes
            # through surface copper (typically a regulator's output caps on
            # a top-layer pour). Attach it at its pads with the fallback
            # mounting inductance rather than leaving it out.
            pads = [extracted.pads[i] for i in cap.pads_rail + cap.pads_return
                    if 0 <= i < len(extracted.pads)]
            xys = tuple((p.center.x, p.center.y) for p in pads)
            radius = 0.3
            l_mount = settings.fallback_via_loop_nh * 1e-9
            pad_attached = bool(xys)
        if cap is not None and cap.cavity is not None:
            cav_key = (cap.cavity.layer_rail, cap.cavity.layer_return)
        caps.append(CapInput(
            designator=r["designator"], **row_model_kwargs(r),
            esl_h=r.get("esl_h"), esr_ohm=r.get("esr_ohm"),
            cap_type=r.get("cap_type"), package=r.get("lib_package"),
            model_origin=r.get("model_origin", "library"),
            source_text=r.get("model_source", ""),
            includes_mounting=bool(r.get("includes_mounting")),
            cost=r.get("cost"), group_key=r.get("group_key", ""),
            l_lumped_h=l_best, l_mount_h=l_mount, port_xys=xys,
            port_radius_mm=radius, cavity_key=cav_key,
            pad_attached=pad_attached))

    # --- plane pair
    cav_in = None
    c_plane = 0.0
    c_note = "No reference cavity on this rail."
    cav_key, ref_cap = _dominant_cavity(rail_rows)
    if cav_key is not None and ref_cap is not None:
        cav = ref_cap.cavity
        net_index = {n.name: i for i, n in enumerate(extracted.nets)}
        rail_idx = {net_index[m] for m in members if m in net_index}
        return_nets = {r["cap"].return_net for r in rail_rows
                       if r.get("cap") is not None
                       and r["cap"].cavity is not None
                       and (r["cap"].cavity.layer_rail,
                            r["cap"].cavity.layer_return) == cav_key}
        return_idx = {net_index[n] for n in return_nets if n in net_index}
        try:
            sheet = build_cavity_sheet(
                cav.layer_rail, cav.layer_return, rail_idx, return_idx,
                net_layer_shapes, cav.h_cav_mm,
                f"{cav.name_rail}/{cav.name_return}")
            upper = (cav.layer_rail if cav.z_rail_mm <= cav.z_return_mm
                     else cav.layer_return)
            dk = _stackup_value(extracted, upper, "dielectric_dk")
            df = _stackup_value(extracted, upper, "dielectric_df")
            t_r = _stackup_value(extracted, cav.layer_rail,
                                 "copper_thickness_mm") or 0.035
            t_g = _stackup_value(extracted, cav.layer_return,
                                 "copper_thickness_mm") or 0.035
            phys = Physics(h_mm=cav.h_cav_mm, er=float(dk or DEFAULT_DK),
                           tand=float(df) if df else 0.02,
                           t_rail_mm=float(t_r), t_return_mm=float(t_g))
            cav_notes = []
            if not dk:
                cav_notes.append(f"Plane pair Dk not in the stackup - "
                                 f"{DEFAULT_DK} assumed.")
            if not df:
                cav_notes.append("Plane pair loss tangent not in the "
                                 "stackup - 0.02 assumed.")
            cav_in = CavityInput(key=cav_key,
                                 name=f"{cav.name_rail} ↔ {cav.name_return}",
                                 shape=sheet.shape, physics=phys,
                                 notes=cav_notes, z_rail_mm=cav.z_rail_mm,
                                 z_return_mm=cav.z_return_mm)
            area = sheet.shape.area
            c_plane = plane_capacitance_f(area, cav.h_cav_mm, dk)
            c_note = (f"{c_plane * 1e9:.3g} nF - {cav.name_rail} ↔ "
                      f"{cav.name_return}, {area:.0f} mm² at "
                      f"{cav.h_cav_mm:.3f} mm, Dk "
                      + (f"{dk:.2f}" if dk else f"{DEFAULT_DK} (assumed)"))
        except Tier2Error as e:
            c_note = f"No plane-pair capacitance: {e}."
            notes.append(f"Plane pair unavailable: {e}.")

    # --- geometry helpers for ports
    enabled = extracted.enabled_copper_layer_ids()
    try:
        from fypa.altium.loader import _layer_z_centers_mm
        z_centers = _layer_z_centers_mm(extracted, enabled)
    except Exception:  # noqa: BLE001
        z_centers = {}

    def _z_mount(layer_id: int) -> float:
        if not z_centers:
            return 0.0
        if layer_id == BOTTOM_LAYER_ID:
            return max(z_centers.values())
        if layer_id == TOP_LAYER_ID:
            return 0.0
        return z_centers.get(layer_id, 0.0)

    net_index = {n.name: i for i, n in enumerate(extracted.nets)}
    rail_idx = {net_index[m] for m in members if m in net_index}
    ret_names = {r["cap"].return_net for r in rail_rows
                 if r.get("cap") is not None} or {"GND"}
    return_idx = {net_index[n] for n in ret_names if n in net_index}

    # --- every plane pair the rail uses, and the vias joining them
    cavities: list[CavityInput] = []
    links: list[LinkInput] = []
    if cav_in is not None:
        try:
            cavities = discover_plane_pairs(
                extracted, net_layer_shapes, rail_idx, return_idx, z_centers,
                enabled, cav_in)
            links = discover_links(extracted, cavities, rail_idx, return_idx,
                                   enabled, settings)
        except Exception as e:  # noqa: BLE001 - fall back to one pair
            log.warning("Plane-pair discovery failed: %s", e)
            cavities = [cav_in]
            links = []

    def _cav_for(xys, layer_id: int, radius: float = 0.3):
        """The plane pair a part attaches to: among those its vias actually
        land on (at least half of them), the one nearest its mounting
        surface."""
        if not cavities:
            return None
        if not xys:
            return cav_in
        import numpy as _np
        import shapely as _sh
        pts = _sh.points(_np.asarray(xys, dtype=float))
        reach = max(2.0 * radius, 0.5)
        z_m = _z_mount(layer_id)
        under = []
        for c in cavities:
            hit = _np.asarray(_sh.distance(c.shape, pts)) <= reach
            if hit.sum() >= max(1, 0.5 * len(xys)):
                under.append(c)
        if not under:
            return cav_in
        return min(under, key=lambda c: c.depth_from(z_m))

    def _depth_fn(cav):
        def _d(layer_id: int) -> float:
            if cav is None:
                return 0.0
            return cav.depth_from(_z_mount(layer_id))
        return _d

    from fypa.caploop.identify import _via_arrays
    via_arrays = _via_arrays(extracted)      # once for every port

    def _port_on(label, pp, nn, rail_set, ret_set):
        layer = int(pp[0].get("layer_id") or 1) if pp else 1
        # Escape vias first (their position decides the plane pair), then
        # the via inductance down to the chosen pair.
        first = _port_from_pins(label, pp, nn, extracted, rail_set, ret_set,
                                settings, _depth_fn(cav_in),
                                cav_in.physics.h_mm if cav_in else 0.1,
                                via_arrays=via_arrays)
        cav = _cav_for(first.port_xys, layer, first.port_radius_mm)
        if cav is None or cav is cav_in:
            first.cavity_key = cav.key if cav is not None else None
            return first
        port = _port_from_pins(label, pp, nn, extracted, rail_set, ret_set,
                               settings, _depth_fn(cav), cav.physics.h_mm,
                               via_arrays=via_arrays)
        port.cavity_key = cav.key
        return port

    keys = {c.key for c in cavities}
    for c, r in zip(caps, rail_rows):
        if c.cavity_key in keys:
            c.attach_key = c.cavity_key
        else:
            cap = r.get("cap")
            cav = _cav_for(c.port_xys, cap.mount_layer_id if cap else 1,
                           c.port_radius_mm)
            c.attach_key = cav.key if cav is not None else None

    # --- probes
    if not rail_ac.probes:
        rail_ac.probes = default_probes(rail, rail_ac, directives, members,
                                        voltage)
    for p in rail_ac.probes:
        if p.target.voltage_v <= 0 and voltage:
            p.target.voltage_v = float(voltage)
            p.target.recompute()
    by_label = {d.get("label"): d for d in (directives or [])}
    probes: list[tuple[Probe, PortInput | None]] = []
    for p in rail_ac.probes:
        port = None
        try:
            if p.kind == "point" and p.x_mm is not None and p.y_mm is not None:
                port = PortInput(p.name, ((p.x_mm, p.y_mm),), 0.3, 0.0)
            else:
                d = by_label.get(p.label)
                pp, nn = _pins_for(d, p)
                if pp:
                    port = _port_on(p.name, pp, nn, rail_idx, return_idx)
        except Exception as e:  # noqa: BLE001 - one probe must not sink all
            log.warning("Probe %s could not be placed: %s", p.name, e)
        probes.append((p, port))

    # --- regulator
    drv = ensure_vrm(rail_ac, directives, members)
    vrm_port = None
    if drv is not None:
        terms = drv.get("terminals") or {}
        pp = tuple((terms.get("OUT_P") or terms.get("P") or {}).get("pins",
                                                                     []))
        nn = tuple((terms.get("OUT_N") or terms.get("N") or {}).get("pins",
                                                                    []))
        if pp:
            try:
                vrm_port = _port_on(drv.get("label") or "VRM", pp, nn,
                                    rail_idx, return_idx)
            except Exception as e:  # noqa: BLE001
                log.warning("Regulator port could not be placed: %s", e)
    if rail_ac.vrm.includes_output_caps and rail_ac.vrm.output_caps:
        drop = {x.strip().upper() for x in rail_ac.vrm.output_caps}
        kept = [c for c in caps if c.designator.upper() not in drop]
        if len(kept) != len(caps):
            notes.append(f"{len(caps) - len(kept)} output capacitor(s) left "
                         "out: the VRM model already includes them.")
        caps = kept

    # --- virtual capacitors
    if include_virtual:
        for v in setup.virtual_caps:
            if v.rail != rail:
                continue
            dm = library.default_model(v.cap_type, v.package, v.capacitance_f)
            esl = v.esl_h if v.esl_h is not None else dm.esl_h
            esr = v.esr_ohm if v.esr_ohm is not None else dm.esr_ohm
            caps.append(CapInput(
                designator=v.name or f"virtual-{v.id}",
                capacitance_f=v.capacitance_f, esl_h=esl, esr_ohm=esr,
                cap_type=v.cap_type, package=v.package,
                model_origin="virtual", source_text="Virtual capacitor",
                l_lumped_h=v.mount_l_h, l_mount_h=v.mount_l_h,
                port_xys=((v.x_mm, v.y_mm),), port_radius_mm=0.3,
                cavity_key=cav_key, virtual=True, virtual_id=v.id,
                attach_key=(lambda c: c.key if c else None)(
                    _cav_for(((v.x_mm, v.y_mm),), 1)),
                count=v.count))

    # --- series parts (beads, sense resistors) inside the rail
    series = []
    for d in directives or []:
        if d.get("role") != "RESISTOR" or d.get("is_open"):
            continue
        terms = d.get("terminals") or {}
        from fypa.caploop.identify import _terminal_nets
        nets_p = _terminal_nets(terms.get("P") or {})
        nets_n = _terminal_nets(terms.get("N") or {})
        if not (nets_p & members and nets_n & members) or nets_p == nets_n:
            continue
        des = str(d.get("designator") or d.get("label") or "")
        model = series_model_for(des, d, setup)
        ports = []
        for term, nets in ((terms.get("P") or {}, nets_p),
                           (terms.get("N") or {}, nets_n)):
            pins = tuple(term.get("pins", []))
            idx = {net_index[n] for n in nets if n in net_index}
            port = None
            if pins and idx:
                try:
                    port = _port_on(f"{des} {sorted(nets)[0]}", pins, (),
                                    idx, return_idx)
                except Exception as e:  # noqa: BLE001
                    log.warning("Series part %s port: %s", des, e)
            ports.append(port)
        series.append(SeriesInput(des, model, ports[0], ports[1]))

    if len(cavities) > 1:
        c_plane = sum(plane_capacitance_f(c.shape.area, c.physics.h_mm,
                                          c.physics.er) for c in cavities)
        c_note += (f"; the rail spans {len(cavities)} plane pairs, "
                   f"{c_plane * 1e9:.3g} nF in all")
    return RailInputs(rail=rail, voltage_v=voltage, caps=caps, probes=probes,
                      vrm_port=vrm_port, cavity=cav_in, c_plane_f=c_plane,
                      c_plane_note=c_note, notes=notes, series=series,
                      cavities=cavities, links=links)


# --- plane pairs and the vias between them ---------------------------------------

_MIN_PAIR_AREA_MM2 = 20.0
_MAX_PAIRS = 6
_MAX_LINKS_PER_PAIR = 12
_MAX_LINKS = 60
# A return via further than this from a rail via does not serve it.
_MAX_RETURN_VIA_MM = 5.0


def discover_plane_pairs(extracted, shapes, rail_idx: set[int],
                         return_idx: set[int], z_centers: dict[int, float],
                         enabled: list[int], dominant: CavityInput
                         ) -> list[CavityInput]:
    """Every (rail layer, return layer) pair the rail's copper forms: for
    each layer carrying rail copper, the nearest return layer above and
    below it whose copper faces it. The dominant pair (the one most of the
    rail's capacitors reference) comes first; the rest by area, at most
    six in all. Rail copper that is only traces over a ground layer forms
    a (thin) pair too - which is how a rail fed through traces on another
    layer stays connected."""
    import shapely as _sh

    from fypa.caploop.impedance import DEFAULT_DK
    from fypa.caploop.tier2_fem import Tier2Error, build_cavity_sheet

    def _union(layer: int, nets: set[int]):
        parts = [shapes[(layer, n)] for n in nets if (layer, n) in shapes
                 and not shapes[(layer, n)].is_empty]
        return _sh.union_all(parts) if parts else None

    rail_by = {L: _union(L, rail_idx) for L in enabled}
    ret_by = {L: _union(L, return_idx) for L in enabled}
    found: list[CavityInput] = [dominant]
    seen = {dominant.key}
    candidates: list[CavityInput] = []
    for L, rg in rail_by.items():
        if rg is None or rg.area < _MIN_PAIR_AREA_MM2 or L not in z_centers:
            continue
        above = [R for R in ret_by if ret_by[R] is not None and R != L
                 and R in z_centers and z_centers[R] < z_centers[L]]
        below = [R for R in ret_by if ret_by[R] is not None and R != L
                 and R in z_centers and z_centers[R] > z_centers[L]]
        picks = []
        if above:
            picks.append(max(above, key=lambda R: z_centers[R]))
        if below:
            picks.append(min(below, key=lambda R: z_centers[R]))
        for R in picks:
            key = (L, R)
            if key in seen:
                continue
            inter = rg.intersection(ret_by[R])
            if inter.area < max(_MIN_PAIR_AREA_MM2, 0.05 * rg.area):
                continue
            t_l = _stackup_value(extracted, L, "copper_thickness_mm") or 0.035
            t_r = _stackup_value(extracted, R, "copper_thickness_mm") or 0.035
            h = abs(z_centers[L] - z_centers[R]) - 0.5 * (t_l + t_r)
            if h <= 0:
                continue
            upper = L if z_centers[L] <= z_centers[R] else R
            dk = _stackup_value(extracted, upper, "dielectric_dk")
            df = _stackup_value(extracted, upper, "dielectric_df")
            try:
                sheet = build_cavity_sheet(L, R, rail_idx, return_idx, shapes,
                                           h, f"{L}/{R}")
            except Tier2Error:
                continue
            names = {s.layer_id: s.name for s in extracted.stackup}
            candidates.append(CavityInput(
                key=key, name=f"{names.get(L, L)} ↔ {names.get(R, R)}",
                shape=sheet.shape,
                physics=Physics(h_mm=h, er=float(dk or DEFAULT_DK),
                                tand=float(df) if df else 0.02,
                                t_rail_mm=float(t_l), t_return_mm=float(t_r)),
                z_rail_mm=z_centers[L], z_return_mm=z_centers[R]))
            seen.add(key)
    candidates.sort(key=lambda c: -c.shape.area)
    found.extend(candidates[:_MAX_PAIRS - 1])
    return found


def discover_links(extracted, cavities: list[CavityInput], rail_idx: set[int],
                   return_idx: set[int], enabled: list[int], settings
                   ) -> list[LinkInput]:
    """Via clusters joining each two plane pairs of the rail, as series
    inductances. Between pairs on different rail layers the rail's vias
    carry the current (with the return's vias beside them when the return
    layers differ too); between pairs sharing the rail layer, the return
    vias do. Vias are grouped on a grid so a via field becomes a few dozen
    links, each with its vias in parallel."""
    import itertools

    import numpy as np
    import shapely as _sh
    from scipy.spatial import cKDTree

    from fypa.altium.loader import _via_pad_layer_span
    from fypa.caploop.identify import _via_arrays
    from fypa.caploop.partial import (
        via_group_local_return_h,
        via_group_loop_h,
    )

    if len(cavities) < 2:
        return []
    xy, net = _via_arrays(extracted)
    if xy.shape[0] == 0:
        return []
    vias = extracted.vias

    def _spanning(nets: set[int], need: set[int]) -> np.ndarray:
        idx = np.flatnonzero(np.isin(net, np.fromiter(nets, dtype=np.int64,
                                                      count=len(nets))))
        keep = []
        for i in idx.tolist():
            v = vias[i]
            span = set(_via_pad_layer_span(v.layer_start, v.layer_end,
                                           enabled))
            if need <= span:
                keep.append(i)
        return np.asarray(keep, dtype=np.int64)

    links: list[LinkInput] = []
    per_pair = max(2, min(_MAX_LINKS_PER_PAIR,
                          _MAX_LINKS // max(len(cavities) - 1, 1)))
    for a, b in itertools.combinations(cavities, 2):
        (la, ra), (lb, rb) = a.key, b.key
        need_rail, need_ret = la != lb, ra != rb
        prim = (_spanning(rail_idx, {la, lb}) if need_rail
                else _spanning(return_idx, {ra, rb}))
        if prim.size == 0:
            continue
        # Only vias where both pairs have copper.
        ga = a.shape.buffer(1.0)
        gb = b.shape.buffer(1.0)
        inside = (_sh.contains_xy(ga, xy[prim, 0], xy[prim, 1])
                  & _sh.contains_xy(gb, xy[prim, 0], xy[prim, 1]))
        prim = prim[inside]
        if prim.size == 0:
            continue
        other = (_spanning(return_idx, {ra, rb})
                 if need_rail and need_ret else np.empty(0, dtype=np.int64))
        other_tree = cKDTree(xy[other])
        cell = max(2.0, math.sqrt(max(min(a.shape.area, b.shape.area), 1.0))
                   / 6.0)
        while True:
            cells: dict[tuple[int, int], list[int]] = {}
            for i in prim.tolist():
                key = (int(xy[i, 0] // cell), int(xy[i, 1] // cell))
                cells.setdefault(key, []).append(i)
            if len(cells) <= per_pair:
                break
            cell *= 1.5
        h = abs(a.z_mid_mm - b.z_mid_mm)
        for members in cells.values():
            pts = xy[members]
            drills = [vias[i].hole_diameter_mm for i in members
                      if vias[i].hole_diameter_mm > 0]
            r = 0.5 * (float(np.median(drills)) if drills else 0.3)

            def _barrels(idx) -> list[tuple[float, float, float]]:
                return [(float(xy[i, 0]), float(xy[i, 1]),
                         0.5 * vias[i].hole_diameter_mm
                         if vias[i].hole_diameter_mm > 0 else r)
                        for i in idx]
            back: list[int] = []
            # With no return via near, the return current is taken as spread
            # round each via: at 5 mm between separate return planes, at about
            # a via-to-antipad distance where the plane is shared.
            s = 1.0
            if other.size:
                s = _MAX_RETURN_VIA_MM
                # The nearest four of each: further ones carry little.
                dist, near = other_tree.query(pts, k=[1, 2, 3, 4],
                                              distance_upper_bound=s)
                back = sorted({int(other[k])
                               for k in near[np.isfinite(dist)].tolist()})
            l_h = (via_group_loop_h(_barrels(members), _barrels(back), h)
                   if back else
                   via_group_local_return_h(_barrels(members), h, s))
            links.append(LinkInput(
                key_a=a.key, key_b=b.key,
                xys=tuple((float(p[0]), float(p[1])) for p in pts[:12]),
                radius_mm=r + settings.plane_antipad_clearance_mm,
                l_h=max(l_h, 1e-13), n_vias=len(members)))
    return links


def series_model_for(designator: str, directive: dict | None, setup):
    """The AC model of a series part: the user's, else its DC resistance
    plus 1 nH (a resistor's typical mounted inductance). A ferrite bead
    needs its datasheet values to be modelled properly - see
    ``is_probably_bead``."""
    from fypa.acpdn.network import SeriesModel
    saved = (setup.series_models or {}).get(designator)
    if saved:
        return SeriesModel.from_dict(saved)
    r = 0.0
    if directive is not None:
        try:
            r = float(directive.get("value") or 0.0)
        except (TypeError, ValueError):
            r = 0.0
    return SeriesModel(designator=designator, kind="rl", r_ohm=r, l_h=1e-9)


def is_probably_bead(designator: str) -> bool:
    d = designator.upper()
    return d.startswith(("FB", "L", "FL"))

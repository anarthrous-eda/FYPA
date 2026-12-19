"""Live topology preview - merge solve metadata with pending editor edits."""

from __future__ import annotations

# Matches ``fypa.editor_directives._EDITOR_SCHDOC`` (``"(editor)"``) without
# importing the editor module.
_EDITOR_PREVIEW_SCHDOC = "(editor)"


def _editor_directive_to_metadata_dict(ed) -> dict | None:
    """Best-effort metadata directive when no LoadedProject is available."""
    role = getattr(ed, "role", "")
    if role not in ("SOURCE", "SINK", "SERIES", "REGULATOR"):
        return None
    meta_role = "RESISTOR" if role == "SERIES" else role
    desig = ed.designator or f"EDIT_{ed.id}"
    common: dict = {
        "role": meta_role,
        "designator": desig,
        "channel_index": None,
        "label": desig,
        "schdoc": _EDITOR_PREVIEW_SCHDOC,
    }
    if role == "SOURCE":
        voltage = float(ed.voltage or 0.0)
        common.update(
            {
                "value": voltage,
                "unit": "V",
                "value_str": f"{voltage:.4g} V",
            }
        )
    elif role == "REGULATOR":
        voltage = float(ed.voltage or 0.0)
        kind = (getattr(ed, "smps_topology", None)
                or getattr(ed, "regulator_type", None) or "")
        common.update(
            {
                "value": voltage,
                "unit": "V",
                "value_str": f"V={voltage:.4g} V" + (f", topo={kind}" if kind else ""),
                "regulator_type": getattr(ed, "regulator_type", None),
                "smps_topology": getattr(ed, "smps_topology", None),
            }
        )
    elif role == "SINK":
        current = float(ed.current or 0.0)
        common.update(
            {
                "value": current,
                "unit": "A",
                "value_str": f"{current * 1000:.4g} mA",
            }
        )
        for name in ("min_voltage", "max_voltage"):
            limit = getattr(ed, name, None)
            if limit is not None:
                common[name] = float(limit)
    else:
        resistance = float(ed.resistance or 0.0)
        common.update(
            {
                "value": resistance,
                "unit": "Ohm",
                "value_str": f"{resistance * 1000:.4g} mOhm",
            }
        )

    if role in ("SOURCE", "REGULATOR"):
        # The output range, as the solve will see it; an unusable one is
        # reported at solve time, so it is simply left out here.
        try:
            from fypa.altium.annotations import resolve_voltage_range
            v_min, v_max = resolve_voltage_range(
                float(ed.voltage or 0.0), getattr(ed, "v_tol", None),
                getattr(ed, "v_min", None), getattr(ed, "v_max", None))
        except ValueError:
            v_min = v_max = None
        if v_min is not None:
            common["v_min"] = float(v_min)
        if v_max is not None:
            common["v_max"] = float(v_max)
    if role == "REGULATOR":
        for name in ("dropout", "vin_min", "vin_max"):
            limit = getattr(ed, name, None)
            if limit is not None:
                common[name] = float(limit)

    def _terminal(net: str | None, *, ideal: bool = False) -> dict:
        if ideal:
            return {"pin_count": 0, "pins": [], "ideal_return": True}
        pins: list[dict] = []
        if net and ed.kind == "free" and ed.anchor_xy and net == ed.p_net:
            pins.append(
                {
                    "pad": "(editor)",
                    "layer_id": ed.layer_id,
                    "net": net,
                    "x_mm": float(ed.anchor_xy[0]),
                    "y_mm": float(ed.anchor_xy[1]),
                }
            )
        elif net:
            pins.append(
                {
                    "pad": "(editor)",
                    "layer_id": ed.layer_id,
                    "net": net,
                }
            )
        return {
            "pin_count": len(pins),
            "pins": pins,
            "requested_net": net,
        }

    if role == "REGULATOR":
        common["terminals"] = {
            "OUT_P": _terminal(ed.p_net),
            "OUT_N": _terminal(ed.n_net or getattr(ed, "in_n_net", None)),
            "IN_P": _terminal(getattr(ed, "in_p_net", None)),
            "IN_N": _terminal(getattr(ed, "in_n_net", None) or ed.n_net),
        }
        return common

    two_net = (not ed.single_net) or role == "SERIES"
    terms: dict[str, dict] = {"P": _terminal(ed.p_net)}
    if two_net:
        terms["N"] = _terminal(ed.n_net)
    else:
        terms["N"] = _terminal(None, ideal=True)
    common["terminals"] = terms
    return common


def _supply_voltage(directives: list[dict], members: set[str]) -> float | None:
    """Voltage of the first SOURCE / REGULATOR output on ``members``."""
    from fypa.rail_currents import pin_nets, to_float

    for d in directives:
        term = {"SOURCE": "P", "REGULATOR": "OUT_P"}.get(str(d.get("role")))
        if term and pin_nets(d, term) & members:
            v = to_float(d.get("value"))
            if v:
                return v
    return None


def editor_directives_for_rail_currents(
    editor_directives: list,
    base_directives: list[dict],
    rail_to_members: dict[str, list[str]],
) -> list[dict]:
    """Metadata dicts for ``editor_directives``, each regulator given the
    gain the re-solve would derive for it, so a
    :class:`~fypa.rail_currents.RailCurrents` over ``base_directives`` plus
    these gives the loads the Topology tab's live preview shows, without
    re-applying the edits to a copy of the design. A regulator the re-solve
    would skip is left out. ``base_directives`` must already exclude the
    solved copies of editor directives and the schematic ones they override.
    """
    from fypa.editor_directives import editor_regulator_gain
    from fypa.rail_currents import to_float
    from fypa.worst_case import rail_polarity

    pairs = [(ed, d) for ed in editor_directives
             if (d := _editor_directive_to_metadata_dict(ed)) is not None]
    everything = list(base_directives) + [d for _, d in pairs]
    net_to_rail = {n: rail for rail, members in rail_to_members.items()
                   for n in members}
    out: list[dict] = []
    for ed, d in pairs:
        if d["role"] == "SINK" and ed.p_net:
            # As the solve does (fypa.altium.loader.
            # _reverse_sinks_on_negative_rails): a load on a negative
            # rail carries a negative current, so a negative regulator's
            # negative gain turns it into a positive draw on its input.
            rail = net_to_rail.get(ed.p_net, ed.p_net)
            current = to_float(d.get("value"))
            if current and current > 0 and rail_polarity(
                    everything,
                    set(rail_to_members.get(rail, [ed.p_net]))) < 0:
                d["value"] = -current
                d["value_str"] = f"{-current * 1000:.4g} mA"
        if d["role"] == "REGULATOR":
            in_net = getattr(ed, "in_p_net", None)
            if not in_net or not ed.p_net:
                continue
            rail = net_to_rail.get(in_net, in_net)
            vin = _supply_voltage(
                everything, set(rail_to_members.get(rail, [in_net])))
            gain = editor_regulator_gain(ed, vin)
            if gain is None:
                continue
            d["gain"] = gain
        out.append(d)
    return out


def _merge_editor_fallback(
    base: dict,
    editor_directives: list,
) -> dict:
    """Merge pending editor directives into metadata without a LoadedProject."""
    out = dict(base)
    overridden = {
        ed.overrides_designator
        for ed in editor_directives
        if getattr(ed, "overrides_designator", None)
    }
    kept = [
        d
        for d in (base.get("directives") or [])
        if d.get("designator") not in overridden and d.get("schdoc") != _EDITOR_PREVIEW_SCHDOC
    ]
    synth = []
    for ed in editor_directives:
        d = _editor_directive_to_metadata_dict(ed)
        if d is not None:
            synth.append(d)
    out["directives"] = kept + synth
    return out


def metadata_for_topology(
    base: dict | None,
    *,
    loaded=None,
    editor_directives: list | None = None,
    copper_names: list | None = None,
    live_preview: bool = False,
) -> dict | None:
    """Return metadata suitable for :func:`build_topology_model`.

    When ``live_preview`` is true, pending editor directives (and copper
    renames when a ``loaded`` project is available) are applied on top of
    the last-solved metadata bundle so the topology tab tracks unsaved edits.
    """
    if not live_preview:
        return base
    if base is None and loaded is None:
        return None
    base = dict(base or {})

    eds = list(editor_directives or [])
    cns = list(copper_names or [])
    if loaded is None:
        if not eds:
            return base
        return _merge_editor_fallback(base, eds)

    from fypa.altium.loader import build_solve_metadata, clone_loaded_for_edit
    from fypa.editor_directives import apply_copper_names, apply_editor_directives

    loaded_copy = clone_loaded_for_edit(loaded)
    if cns:
        apply_copper_names(loaded_copy, cns)
    apply_editor_directives(loaded_copy, eds)
    fresh = build_solve_metadata(loaded_copy, None)
    out = dict(base)
    out["directives"] = fresh.get("directives") or []
    if fresh.get("net_canonical"):
        out["net_canonical"] = fresh["net_canonical"]
    if fresh.get("annotation_errors") is not None:
        out["annotation_errors"] = fresh.get("annotation_errors")
    return out

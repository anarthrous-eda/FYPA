"""Turn FYPA editor-mode directives into solver-ready annotation specs.

Editor mode (see :mod:`fypa.project_file`) lets the user place PDN sources /
sinks without editing the Altium schematic. Those edits live in the ``.fypa``
project file as :class:`~fypa.project_file.EditorDirective` records.

Before a re-solve, :func:`apply_editor_directives` converts each editor
directive into a real :class:`~fypa.altium.annotations.SourceSpec` /
:class:`~fypa.altium.annotations.SinkSpec` / :class:`~fypa.altium.annotations.ResistorSpec`
and appends it to the loaded
project's :class:`~fypa.altium.annotations.AnnotationResult`. From there
:func:`fypa.altium.loader.build_problem` treats it exactly like a schematic
directive - it meshes the referenced nets and stamps the lumped element.
"""

from __future__ import annotations

import logging
import math

log = logging.getLogger(__name__)

# Base id for editor-directive return groups. Each electrically-connected
# rail of single-net editor directives gets its own id (BASE, BASE+1, …) so
# its point-to-point loop closes through an ideal-0 V return that is NOT
# shared with any other rail. Sharing one return node across unconnected
# rails wires their copper together through a phantom conductive path and
# drives the FEM matrix near-singular. Numbered high to stay clear of the
# schematic parser's return-group ids, which start at 0.
_EDITOR_RETURN_GROUP_BASE = 9001

_EDITOR_SCHDOC = "(editor)"
# Stands in for a pad designator when a terminal couples at a free marker's
# anchor instead of a real pad.
_ANCHOR_PAD = "(editor)"


def merged_net_targets(loaded) -> dict[int, int]:
    """``{merged-away net index: the net index its copper carries now}``.

    The loader's low-Ω merge rewrites every primitive onto the surviving net
    but leaves ``extracted.nets`` alone, so the old index still resolves by
    name while owning nothing. Read back from the pre-merge records the
    loader keeps (pads, then the other primitives); a merged-away net with
    neither (an old design-info pickle) is left out."""
    ex = loaded.extracted
    out: dict[int, int] = {}
    pre_pads = getattr(loaded, "premerge_pad_nets", None) or {}
    if pre_pads:
        now = {(int(p.component_index), (p.designator or "").strip().upper()):
               int(p.net_index)
               for p in ex.pads if getattr(p, "component_index", -1) >= 0}
        for key, old in pre_pads.items():
            new = now.get(key)
            if new is not None and new != old:
                out.setdefault(int(old), new)
    for kind, moved in (getattr(loaded, "premerge_primitive_nets", None) or {}).items():
        items = getattr(ex, kind, None)
        if kind == "planes" or not items:
            continue
        for i, old in moved.items():
            if 0 <= i < len(items):
                new = int(items[i].net_index)
                if new != old:
                    out.setdefault(int(old), new)
    return out


def merging_bridges(loaded, a: int, b: int) -> list[str]:
    """Designators of the auto-bridged low-Ω parts that merged net ``a``
    and net ``b`` (indices, as drawn) into one: every parallel part on each
    hop of the shortest chain of bridges between them. Empty when no
    recorded bridge joins them (an old design-info pickle)."""
    from collections import deque

    hops: dict[int, dict[int, set[str]]] = {}
    for br in getattr(loaded, "absorbed_bridges", None) or ():
        p = getattr(br, "p_net_index", None)
        n = getattr(br, "n_net_index", None)
        des = getattr(br, "designator", None)
        if p is None or n is None or p == n or not des:
            continue
        hops.setdefault(p, {}).setdefault(n, set()).add(des)
        hops.setdefault(n, {}).setdefault(p, set()).add(des)
    came: dict[int, int] = {a: a}
    todo = deque([a])
    while todo and b not in came:
        net = todo.popleft()
        for nxt in hops.get(net, {}):
            if nxt not in came:
                came[nxt] = net
                todo.append(nxt)
    if b not in came:
        return []
    out: set[str] = set()
    net = b
    while net != a:
        out |= hops[came[net]][net]
        net = came[net]
    return sorted(out, key=lambda d: (len(d), d))


def apply_editor_directives(loaded, editor_directives) -> list[str]:
    """Append synthetic SourceSpec / SinkSpec / ResistorSpec specs to
    ``loaded.annotations.directives`` - one per editor directive.

    ``loaded`` is a :class:`fypa.altium.loader.LoadedProject`; it is mutated
    in place (the caller owns a fresh copy loaded from the design-info
    pickle). Returns a list of human-readable warnings for directives that
    could not be resolved - those are skipped rather than aborting the solve.
    """
    from fypa.altium.annotations import (
        ResistorSpec,
        SinkSpec,
        SourceSpec,
        TerminalPin,
        TerminalSpec,
        _overlap_pad_names,
        _terminal_pin_overlap_key,
    )
    from fypa.altium.extract import Pt2D

    extracted = loaded.extracted
    enabled = extracted.enabled_copper_layer_ids()
    if not enabled:
        return ["Editor directives skipped: board has no enabled copper layers."]
    top_layer = enabled[0]

    # net name (upper-cased) -> net index
    net_index: dict[str, int] = {}
    for i, net in enumerate(extracted.nets):
        nm = getattr(net, "name", None)
        if nm:
            net_index.setdefault(nm.upper(), i)

    # Nets the low-Ω merge folded away keep their names (and indices) in
    # ``extracted.nets`` but own no copper: their pads and primitives now
    # carry the surviving net. Auto setup names nets as drawn (a module's
    # ``VOUT_PS1V8``, not the ``+PS_1V8`` a 0 Ω link merged it into), so a
    # directive on a merged-away name has to land on the surviving net - at
    # the pads that were on the named net before the merge.
    premerge_pads: dict[tuple[int, str], int] = (
        getattr(loaded, "premerge_pad_nets", None) or {})
    merged_to = merged_net_targets(loaded)

    def _comp_indices(designator: str | None) -> list[int]:
        """All PCB placements matching ``designator``.

        Mirrors schematic :func:`~fypa.altium.annotations._find_pcb_instances`:
        prefer ``source_designator`` (multi-channel logical name), then fall
        back to physical ``designator``. Returns every matching index so
        multi-DES terminals merge pads from all channel placements.
        """
        if not designator:
            return []
        target = designator.upper()
        hits = [
            i for i, c in enumerate(extracted.pcb_components)
            if getattr(c, "source_designator", None)
            and str(c.source_designator).upper() == target
        ]
        if hits:
            return hits
        return [
            i for i, c in enumerate(extracted.pcb_components)
            if (getattr(c, "designator", None) or "").upper() == target
        ]

    def _comp_idx(designator: str | None) -> int | None:
        indices = _comp_indices(designator)
        return indices[0] if indices else None

    # --- Per-rail return groups for single-net editor directives ----------
    # Each electrically-connected rail needs its OWN ideal-0 V return node.
    # One return group shared across the whole board lets a SINK on rail A
    # close its loop through a SOURCE on rail B - a path the copper can't
    # carry, so the FEM matrix goes near-singular. Mirror fypa.altium.annotations'
    # _assign_return_groups: union connected nets, one return id per group.
    _uf: dict[str, str] = {}

    def _uf_find(name: str) -> str:
        _uf.setdefault(name, name)
        root = name
        while _uf[root] != root:
            root = _uf[root]
        while _uf[name] != root:        # path-compress
            _uf[name], name = root, _uf[name]
        return root

    def _uf_union(a: str, b: str) -> None:
        ra, rb = _uf_find(a), _uf_find(b)
        if ra != rb:
            _uf[rb] = ra

    # SERIES directives bridge two nets - keep a point-to-point check that
    # spans a ferrite / 0 Ω link inside a single rail group.
    for _d in loaded.annotations.directives:
        if not isinstance(_d, ResistorSpec):
            continue
        bridged: list[str] = []
        for term in (_d.p, _d.n):
            for pin in getattr(term, "pins", ()):
                ni = pin.net_index
                if 0 <= ni < len(extracted.nets):
                    nm = getattr(extracted.nets[ni], "name", None)
                    if nm:
                        bridged.append(nm.upper())
        for other in bridged[1:]:
            _uf_union(bridged[0], other)

    # Editor SERIES directives bridge two nets as well - they aren't in
    # ``loaded.annotations.directives`` yet (they get appended below), so
    # union their P / N nets here, same reasoning as the schematic
    # ResistorSpec loop above: a single-net SOURCE / SINK on either side of
    # the bridge then shares one rail return group.
    for _ed in editor_directives:
        if (getattr(_ed, "role", "") or "").upper() == "SERIES" \
                and _ed.p_net and _ed.n_net:
            _uf_union(_ed.p_net.upper(), _ed.n_net.upper())

    # A merged-away net is the same copper as the net it was merged into.
    for _old, _new in merged_to.items():
        _uf_union(extracted.nets[_new].name.upper(),
                  extracted.nets[_old].name.upper())

    _rail_return_group: dict[str, int] = {}
    # A rail the schematic already gives an ideal return (PDN_NET) keeps that
    # group: an editor sink with an ideal return on it must close its loop
    # through the schematic source's 0 V node, not a fresh node of its own
    # that nothing else touches (an empty row - singular FEM matrix).
    for _d in loaded.annotations.directives:
        if (not isinstance(_d, (SourceSpec, SinkSpec)) or _d.n is not None
                or getattr(_d, "return_group", None) is None):
            continue
        for pin in getattr(_d.p, "pins", ()):
            ni = pin.net_index
            if 0 <= ni < len(extracted.nets):
                nm = getattr(extracted.nets[ni], "name", None)
                if nm:
                    _rail_return_group.setdefault(_uf_find(nm.upper()),
                                                  _d.return_group)

    def _return_group_for(net_name: str) -> int:
        """Return-group id for the rail ``net_name`` sits on, minting a fresh
        id (kept clear of the schematic ids) the first time a rail is seen."""
        root = _uf_find(net_name.upper())
        gid = _rail_return_group.get(root)
        if gid is None:
            gid = _EDITOR_RETURN_GROUP_BASE + len(_rail_return_group)
            _rail_return_group[root] = gid
        return gid

    def _component_center(designator: str | None) -> tuple[float, float] | None:
        ci = _comp_idx(designator)
        if ci is None:
            return None
        pts = [p.center for p in extracted.pads if p.component_index == ci]
        if not pts:
            return None
        return (sum(p.x for p in pts) / len(pts),
                sum(p.y for p in pts) / len(pts))

    def _pads_on_component(ci: int, nidx: int, wanted_pins):
        """Pads of component ``ci`` on net ``nidx``, optionally pin-filtered.

        For a merged-away ``nidx`` these are the pads that were on it before
        the merge, on the net they carry now."""
        out: list = []
        pcb_des = extracted.pcb_components[ci].designator or None
        merged = nidx in merged_to
        for p in extracted.pads:
            if p.component_index != ci:
                continue
            if merged:
                key = (ci, (p.designator or "").strip().upper())
                if premerge_pads.get(key) != nidx:
                    continue
            elif p.net_index != nidx:
                continue
            if wanted_pins is not None and \
                    (p.designator or "").upper() not in wanted_pins:
                continue
            through = getattr(p, "is_through_hole", False)
            lid = top_layer if through else p.layer_id
            out.append(TerminalPin(
                pad_designator=p.designator or _ANCHOR_PAD,
                layer_id=lid,
                net_index=p.net_index,
                point=p.center,
                pad_polygon=None,
                component_designator=pcb_des,
            ))
        return out

    def _resolve_terminal(net_name, *, designator, fallback_xy,
                          fallback_layer_id, pin_filter=None):
        """Build a TerminalSpec on ``net_name``. A component-bound directive
        with real pads on that net gets one pin per pad; otherwise a single
        synthetic pin at ``fallback_xy`` (free-marker anchor or component
        centre). Returns ``None`` when the net name is unknown.

        ``pin_filter`` is the directive's optional pad-designator restriction
        (the PDN_PINS equivalent): when set, only the component's pads whose
        designator is in the set couple - so a source declared on pin 1 stays
        on pin 1 instead of spreading to every pad on the net."""
        if not net_name:
            return None
        nidx = net_index.get(net_name.upper())
        if nidx is None:
            return None
        wanted_pins = ({str(p).upper() for p in pin_filter}
                       if pin_filter else None)
        pins: list = []
        ci = _comp_idx(designator)
        if ci is not None:
            pins = _pads_on_component(ci, nidx, wanted_pins)
        if not pins:
            # Free marker, or a component with no pad on this net - couple
            # at the supplied fallback point on the net's copper.
            fx, fy = fallback_xy
            pins.append(TerminalPin(
                pad_designator=_ANCHOR_PAD,
                layer_id=fallback_layer_id or top_layer,
                net_index=merged_to.get(nidx, nidx),
                point=Pt2D(float(fx), float(fy)),
                pad_polygon=None,
                component_designator=designator or None,
            ))
        return TerminalSpec(pins=tuple(pins), requested_net=net_name)

    def _resolve_terminal_multi_des(net_name, *, designators, pin_filter=None,
                                    label="", side=""):
        """Resolve a terminal from pads on the listed designators only.

        Mirrors schematic ``PDN_*_DES`` semantics: the host is not
        auto-included. Returns ``(TerminalSpec | None, warning | None)``.
        """
        if not net_name:
            return None, f"{label}: {side} net is empty; skipped."
        nidx = net_index.get(net_name.upper())
        if nidx is None:
            return None, (
                f"{label}: {side} net {net_name!r} not found on the board; "
                "skipped."
            )
        if not designators:
            return None, (
                f"{label}: {side}-DES list is empty; skipped."
            )
        wanted_pins = ({str(p).upper() for p in pin_filter}
                       if pin_filter else None)
        # Preserve author order; ignore duplicate names (case-insensitive).
        seen: set[str] = set()
        unique: list[str] = []
        for des in designators:
            key = des.upper()
            if key in seen:
                continue
            seen.add(key)
            unique.append(des)

        all_pins: list = []
        for des in unique:
            indices = _comp_indices(des)
            if not indices:
                return None, (
                    f"{label}: designator {des!r} not found on the board; "
                    "skipped."
                )
            des_pins: list = []
            for ci in indices:
                des_pins.extend(_pads_on_component(ci, nidx, wanted_pins))
            if not des_pins:
                on_net = wanted_pins is not None and any(
                    _pads_on_component(ci, nidx, None) for ci in indices)
                what = (f"none of pins {sorted(wanted_pins)}" if on_net
                        else "no pad")
                return None, (
                    f"{label}: designator {des!r} has {what} on net "
                    f"{net_name!r}; skipped."
                )
            all_pins.extend(des_pins)
        # Mirror schematic ``_resolve_terminal_multi``: every *_PINS entry
        # must appear on at least one listed designator.
        if wanted_pins and all_pins:
            found = {p.pad_designator.upper() for p in all_pins}
            missing = wanted_pins - found
            if missing:
                return None, (
                    f"{label}: pin overrides not found on listed "
                    f"designators: {sorted(missing)}; skipped."
                )
        return (
            TerminalSpec(pins=tuple(all_pins), requested_net=net_name),
            None,
        )

    def _resolve_sense(ed, p_net, n_net, two_net, label):
        """Remote-sense terminals of an editor SOURCE / REGULATOR output
        (the ``PDN_SENSE_DES`` / ``PDN_SENSE_N_DES`` equivalent): pads of the
        listed parts on the output P (N) net, narrowed by ``sense_pins`` /
        ``sense_n_pins``. A side left blank senses locally (``None``); the N
        side needs a copper return. Free markers always sense locally.

        Returns ``((sense_p, sense_n), None)`` or ``(None, warning)``."""
        out = []
        for des_list, pins, net, side, two_only in (
                (ed.sense_des, ed.sense_pins, p_net, "sense +", False),
                (ed.sense_n_des, ed.sense_n_pins, n_net, "sense −", True)):
            if ed.kind == "free" or (two_only and not two_net):
                out.append(None)
                continue
            if not des_list:
                if pins:
                    return None, (f"{label}: {side} pins are set but not the "
                                  "part they are on; skipped.")
                out.append(None)
                continue
            term, warn = _resolve_terminal_multi_des(
                net, designators=des_list, pin_filter=pins, label=label,
                side=side)
            if warn:
                return None, warn
            out.append(term)
        return (out[0], out[1]), None

    warnings: list[str] = []

    # Drop schematic directives that an unlocked editor directive overrides,
    # so the two don't both stamp a lumped element on the same component.
    override_desigs = {
        ed.overrides_designator for ed in editor_directives
        if getattr(ed, "overrides_designator", None)
    }
    if override_desigs:
        kept = [d for d in loaded.annotations.directives
                if d.designator not in override_desigs]
        dropped = len(loaded.annotations.directives) - len(kept)
        loaded.annotations.directives = kept
        if dropped:
            log.info("apply_editor_directives: dropped %d schematic "
                     "directive(s) overridden by the editor.", dropped)

    applied = 0
    # Several directives on one part (a load on two rails, a dual-output
    # regulator) become channels of it, like a schematic PDN1_* / PDN2_*
    # part - so each gets its own label (U1#1, U1#2) instead of two results
    # both called U1. That includes an editor directive added to a part the
    # schematic already sets up for another rail: it numbers on from the
    # schematic's channels.
    sch_channels: dict[str, list] = {}
    for _d in loaded.annotations.directives:
        if getattr(_d, "designator", None):
            sch_channels.setdefault(_d.designator.upper(), []).append(
                getattr(_d, "channel_index", None))
    by_part: dict[str, list[str]] = {}
    for _ed in editor_directives:
        if _ed.kind == "component" and _ed.designator:
            by_part.setdefault(_ed.designator.upper(), []).append(_ed.id)
    channel_of: dict[str, int] = {}
    for _des, ids in by_part.items():
        existing = sch_channels.get(_des)
        if len(ids) < 2 and not existing:
            continue
        start = max((c for c in existing or () if c is not None), default=0) + 1
        for i, eid in enumerate(ids):
            channel_of[eid] = start + i
    # Regulators are resolved in the loop but built after it: an SMPS needs
    # its input voltage for the gain, and that comes from whichever source
    # or regulator feeds its input - possibly another editor directive.
    pending_regulators: list[tuple] = []
    for ed in editor_directives:
        label = (ed.designator
                 or (f"marker {ed.name}" if ed.name else f"editor:{ed.id}"))
        if ed.role == "REGULATOR":
            terms, reg_warn = _resolve_regulator_terminals(
                ed, label, _component_center, _resolve_terminal, top_layer)
            if reg_warn:
                warnings.append(reg_warn)
                continue
            sense, sense_warn = _resolve_sense(
                ed, ed.p_net, ed.n_net or ed.in_n_net, True, label)
            if sense_warn:
                warnings.append(sense_warn)
                continue
            pending_regulators.append(
                (ed, label, terms, channel_of.get(ed.id), sense))
            continue
        if ed.role not in ("SOURCE", "SINK", "SERIES"):
            warnings.append(
                f"{label}: role {ed.role!r} is not supported by the editor "
                "re-solve; skipped."
            )
            continue
        if ed.kind == "free":
            fallback_xy = ed.anchor_xy or (0.0, 0.0)
            fallback_lid = ed.layer_id
        else:
            center = _component_center(ed.designator)
            if center is None:
                # The bound component is gone from the PCB (renamed / deleted).
                # Falling back to (0, 0) would silently anchor the terminal at
                # the origin - and if any copper of its net happens to sit
                # there, the solve succeeds with a wrong injection point. Skip
                # with a warning instead.
                warnings.append(
                    f"{label}: component {ed.designator!r} not found on the "
                    "board (renamed or deleted); skipped."
                )
                continue
            fallback_xy = center
            fallback_lid = top_layer

        # Pin restrictions only apply to a component-bound terminal that
        # actually has pads to pick from; a free marker couples at its anchor.
        # Multi-DES lists (PDN_*_DES) likewise apply only to component-bound
        # two-net SOURCE/SINK - listed designators only, host not included.
        p_pins = getattr(ed, "p_pins", None) if ed.kind != "free" else None
        n_pins = getattr(ed, "n_pins", None) if ed.kind != "free" else None
        p_des = getattr(ed, "p_des", None) if ed.kind != "free" else None
        n_des = getattr(ed, "n_des", None) if ed.kind != "free" else None
        # SERIES always bridges two real nets; SOURCE / SINK honour the
        # directive's single-net flag.
        two_net = (not ed.single_net) or ed.role == "SERIES"
        # *_DES is SOURCE/SINK two-net only (mirrors schematic).
        use_des = two_net and ed.role in ("SOURCE", "SINK")
        if not use_des:
            p_des = None
            n_des = None

        if p_des is not None:
            p_term, des_warn = _resolve_terminal_multi_des(
                ed.p_net, designators=p_des, pin_filter=p_pins,
                label=label, side="P",
            )
            if des_warn:
                warnings.append(des_warn)
                continue
        else:
            p_term = _resolve_terminal(
                ed.p_net, designator=ed.designator,
                fallback_xy=fallback_xy, fallback_layer_id=fallback_lid,
                pin_filter=p_pins,
            )
            if p_term is None:
                warnings.append(
                    f"{label}: P net {ed.p_net!r} not found on the board; "
                    "skipped."
                )
                continue
        n_term = None
        if two_net:
            if ed.role == "SERIES" and not ed.n_net:
                warnings.append(
                    f"{label}: SERIES needs both a P net and an N net; "
                    "skipped."
                )
                continue
            if n_des is not None:
                n_term, des_warn = _resolve_terminal_multi_des(
                    ed.n_net, designators=n_des, pin_filter=n_pins,
                    label=label, side="N",
                )
                if des_warn:
                    warnings.append(des_warn)
                    continue
            else:
                n_term = _resolve_terminal(
                    ed.n_net, designator=ed.designator,
                    fallback_xy=fallback_xy, fallback_layer_id=fallback_lid,
                    pin_filter=n_pins,
                )
                if n_term is None:
                    warnings.append(
                        f"{label}: N net {ed.n_net!r} not found on the "
                        "board; skipped."
                    )
                    continue
            # The same short the annotation path arbitrates, which this path
            # never called: a lumped element with both terminals on one node.
            # Two shapes reach it - both terminals on one real pad (overlapping
            # pin filters), or both on one net (a free marker whose P and N
            # nets are the same). Anchor pins carry the ``_ANCHOR_PAD``
            # placeholder rather than a pad name, so comparing designators
            # alone would flag every legitimate free marker.
            #
            # Compare on the annotation path's composite component+pad key,
            # not the bare pad name: with *_DES the two terminals sit on
            # different components, and single-pin lab jacks all call their
            # one pad "1". Bare names made every banana-jack return look like
            # a short with the host's own pin 1.
            p_keys = {_terminal_pin_overlap_key(pin) for pin in p_term.pins
                      if pin.pad_designator != _ANCHOR_PAD}
            n_keys = {_terminal_pin_overlap_key(pin) for pin in n_term.pins
                      if pin.pad_designator != _ANCHOR_PAD}
            shared_pads = _overlap_pad_names(p_term, p_keys & n_keys)
            same_net = (
                {pin.net_index for pin in p_term.pins}
                == {pin.net_index for pin in n_term.pins}
            )
            p_idx = net_index.get((ed.p_net or "").upper())
            n_idx = net_index.get((ed.n_net or "").upper())
            if (shared_pads or same_net) and p_idx is not None \
                    and n_idx is not None and p_idx != n_idx \
                    and merged_to.get(p_idx, p_idx) == merged_to.get(n_idx, n_idx):
                # Two names, one net: a low-Ω part the loader bridged
                # merged them, so the overlap is that merge, not a typo.
                links = merging_bridges(loaded, p_idx, n_idx)
                by = (f"by {', '.join(links)}" if links
                      else "by a low-resistance link")
                warnings.append(
                    f"{label}: {ed.p_net} and {ed.n_net} are already one net "
                    f"- they were joined {by} when the design loaded - so "
                    f"this SERIES row has nothing to connect. Skipped. To "
                    f"model the connection between them, give "
                    f"{', '.join(links) or 'that link'} a resistance on the "
                    f"Bridges tab."
                )
                continue
            if shared_pads or same_net:
                where = (f"pad(s) {', '.join(shared_pads)}" if shared_pads
                         else f"net {ed.p_net!r}")
                warnings.append(
                    f"{label}: P ({ed.p_net!r}) and N ({ed.n_net!r}) both "
                    f"resolve to {where}, which would short the element; "
                    f"give them different nets or pin filters. Skipped."
                )
                continue
        # Single-net directives get their rail's own return group; two-net
        # directives carry a real N terminal and need none.
        return_group = (_return_group_for(ed.p_net)
                        if not two_net and ed.p_net else None)
        spec_designator = ed.designator or f"EDIT_{ed.id}"

        if ed.role == "SOURCE":
            if ed.voltage is None:
                warnings.append(f"{label}: SOURCE has no voltage; skipped.")
                continue
            sense, sense_warn = _resolve_sense(
                ed, ed.p_net, ed.n_net, two_net, label)
            if sense_warn:
                warnings.append(sense_warn)
                continue
            v_min, v_max = _editor_voltage_range(ed, label, warnings)
            spec = SourceSpec(
                designator=spec_designator, schdoc_name=_EDITOR_SCHDOC,
                voltage=float(ed.voltage), p=p_term, n=n_term,
                channel_index=channel_of.get(ed.id), return_group=return_group,
                sense_p=sense[0], sense_n=sense[1],
                v_min=v_min, v_max=v_max,
            )
        elif ed.role == "SINK":
            if ed.current is None:
                warnings.append(f"{label}: SINK has no current; skipped.")
                continue
            min_v = (float(ed.min_voltage)
                     if getattr(ed, "min_voltage", None) is not None
                     else None)
            spec = SinkSpec(
                designator=spec_designator, schdoc_name=_EDITOR_SCHDOC,
                current=float(ed.current), p=p_term, n=n_term,
                channel_index=channel_of.get(ed.id), return_group=return_group,
                min_voltage=min_v,
                max_voltage=_opt_float(getattr(ed, "max_voltage", None)),
            )
        else:  # SERIES - a lumped resistance bridging the two nets
            if ed.resistance is None:
                warnings.append(f"{label}: SERIES has no resistance; skipped.")
                continue
            if ed.resistance <= 0:
                warnings.append(
                    f"{label}: SERIES resistance must be positive, got "
                    f"{ed.resistance}; skipped."
                )
                continue
            # n_term is guaranteed non-None here: SERIES forces two_net and
            # the missing-N-net case was caught above.
            spec = ResistorSpec(
                designator=spec_designator, schdoc_name=_EDITOR_SCHDOC,
                resistance=float(ed.resistance), p=p_term, n=n_term,
                channel_index=channel_of.get(ed.id),
            )
        loaded.annotations.directives.append(spec)
        applied += 1

    if pending_regulators:
        # A regulator's input and output rails are separate return groups'
        # worth of copper, but SERIES bridges join rails: look supplies up by
        # the bridged group so a regulator fed through a sense resistor still
        # finds its source's voltage.
        applied += _append_editor_regulators(
            loaded, pending_regulators, _uf_find, warnings)

    # A load on a negative rail has its current turned round by the loader
    # (fypa.altium.loader._reverse_sinks_on_negative_rails), schematic loads
    # and these alike.

    # Open-loop rails (only sources or only sinks) are detected centrally in
    # :func:`fypa.altium.loader._flag_open_loop_rails`, which runs over the
    # merged schematic + editor directive list at solve time - so a rail
    # closed by a mix of schematic and editor markers is recognised, and the
    # offending rail is skipped (not solved as an unreliable open loop) while
    # the rest of the board still solves.

    log.info("apply_editor_directives: applied %d, skipped %d.",
             applied, len(warnings))
    return warnings


def _opt_float(value) -> float | None:
    return None if value is None else float(value)


def _editor_voltage_range(ed, label: str, warnings: list[str]
                          ) -> tuple[float | None, float | None]:
    """An editor SOURCE / REGULATOR's output range as ``(v_min, v_max)``.

    A range that can't be used (a tolerance that doesn't parse, a limit on
    the wrong side of the nominal) is dropped with a warning: the directive
    still solves, only the worst-case check is lost."""
    from fypa.altium.annotations import resolve_voltage_range

    try:
        return resolve_voltage_range(
            float(ed.voltage), getattr(ed, "v_tol", None),
            _opt_float(getattr(ed, "v_min", None)),
            _opt_float(getattr(ed, "v_max", None)))
    except ValueError as e:
        warnings.append(f"{label}: output range ignored - {e}.")
        return None, None


_REGULATOR_TYPES = ("LDO", "SMPS")
_SMPS_TOPOLOGIES = ("BUCK", "BOOST", "BUCKBOOST", "INVERTER")


def _resolve_regulator_terminals(ed, label, component_center, resolve_terminal,
                                 top_layer):
    """Resolve an editor REGULATOR's four terminals.

    Returns ``((out_p, out_n, in_p, in_n), None)`` or ``(None, warning)``.
    A regulator is a real part with input and output pins, so it must be
    component-bound; the return nets default to each other (most regulators
    share one ground)."""
    if ed.kind != "component" or not ed.designator:
        return None, f"{label}: a REGULATOR must be bound to a component; skipped."
    if ed.voltage is None:
        return None, f"{label}: REGULATOR has no output voltage; skipped."
    # A negative output (an inverting converter's -15 V) is fine: OUT stays
    # on the rail and the return on GND, and the element holds
    # V(OUT) - V(GND) = -15. Only 0 V is no output at all.
    if ed.voltage == 0:
        return None, (f"{label}: REGULATOR output ({ed.p_net or '?'}) is set to "
                      "0 V; a regulator's output can't be 0 V; skipped.")
    center = component_center(ed.designator)
    if center is None:
        return None, (f"{label}: component {ed.designator!r} not found on the "
                      "board (renamed or deleted); skipped.")
    out_n_net = ed.n_net or ed.in_n_net
    in_n_net = ed.in_n_net or ed.n_net
    if (ed.p_net or "").upper() == (ed.in_p_net or "").upper():
        return None, (f"{label}: REGULATOR input and output are both on "
                      f"{ed.p_net!r}; skipped.")
    if (getattr(ed, "phase_in_des", None) or getattr(ed, "phase_out_des", None)
            or getattr(ed, "phase_ret_des", None)):
        return _resolve_phase_terminals(ed, label, component_center,
                                        resolve_terminal, top_layer,
                                        out_n_net, in_n_net)
    wanted = (("OUT net", ed.p_net, ed.p_pins), ("OUT return", out_n_net, ed.n_pins),
              ("IN net", ed.in_p_net, ed.in_p_pins), ("IN return", in_n_net, ed.in_n_pins))
    terms = []
    for what, net, pins in wanted:
        if not net:
            return None, f"{label}: REGULATOR {what} is not set; skipped."
        term = resolve_terminal(net, designator=ed.designator, fallback_xy=center,
                                fallback_layer_id=top_layer, pin_filter=pins)
        if term is None:
            return None, (f"{label}: REGULATOR {what} {net!r} not found on the "
                          "board; skipped.")
        terms.append(term)
    return (*terms, ()), None


def _resolve_phase_terminals(ed, label, component_center, resolve_terminal,
                             top_layer, out_n_net, in_n_net):
    """A multi-phase editor REGULATOR's terminals: ``(out_p, out_n, in_p,
    in_n, phases)``. The first four are phase 1's - its inductor's pads on
    the OUT net, its return part's on GND, its input part's on IN, and the
    return part's on GND again - where the element sits; ``phases`` holds
    ``(designator, out_p, gnd, in_p)`` for every other phase, which become
    legs (see :func:`_phase_legs`). The input part is the power stage (or
    the high-side FET); the return part is its low-side FET when the phase
    is built from discrete FETs, else the stage itself."""
    phases = ed.phases
    if not phases:
        return None, (f"{label}: a multi-phase REGULATOR needs two or more "
                      "phases, each a power stage and an inductor; skipped.")
    for what, net in (("OUT net", ed.p_net), ("GND net", out_n_net),
                      ("IN net", ed.in_p_net)):
        if not net:
            return None, f"{label}: REGULATOR {what} is not set; skipped."
    resolved = []
    for stage, ret, inductor in phases:
        terms = []
        for des, net in ((inductor, ed.p_net), (ret, out_n_net),
                         (stage, ed.in_p_net), (ret, in_n_net)):
            center = component_center(des)
            if center is None:
                return None, (f"{label}: phase part {des!r} not found on the "
                              "board (renamed or deleted); skipped.")
            term = resolve_terminal(net, designator=des, fallback_xy=center,
                                    fallback_layer_id=top_layer)
            if term is None:
                return None, (f"{label}: REGULATOR net {net!r} not found on "
                              "the board; skipped.")
            terms.append(term)
        resolved.append((inductor, *terms))
    first = resolved[0]
    others = tuple((des, out_p, gnd, in_p)
                   for des, out_p, gnd, in_p, _in_n in resolved[1:])
    return (first[1], first[2], first[3], first[4], others), None


def _phase_legs(phases, gain: float):
    """The legs of a multi-phase editor REGULATOR's phases 2..N: each phase's
    ``1/N`` of the output current leaves its power stage's GND pads for its
    inductor's OUT pads, and ``gain/N`` of it is drawn from the stage's IN
    pads into its GND pads. Returns ``(legs, share)``."""
    from fypa.altium.annotations import SwitchPathLeg

    share = 1.0 / (len(phases) + 1)
    legs = []
    for des, out_p, gnd, in_p in phases:
        legs.append(SwitchPathLeg(designator=des, kind="phase", resistance=0.0,
                                  p=gnd, n=out_p, coeff=share))
        legs.append(SwitchPathLeg(designator=des, kind="phase_in",
                                  resistance=0.0, p=in_p, n=gnd,
                                  coeff=gain * share))
    return tuple(legs), share


def smps_gain(vout: float, vin: float | None, eff: float,
              topo: str | None) -> float:
    """Input-to-output current ratio of an SMPS: ``Vout / (Vin · η)``, or
    ``±1/η`` for an inverter or when nothing gives the input voltage.

    Signed, so power balances on a negative rail: a +5 V → -15 V converter
    has a negative gain, its output current is negative (the loads push
    current into the -15 V copper), and the input draw ``gain · i_out``
    comes out positive. Without a Vin the input is taken as positive, so
    the sign follows ``vout``."""
    if topo != "INVERTER" and vin:
        return vout / (vin * eff)
    return math.copysign(1.0 / eff, vout)


def editor_regulator_gain(ed, vin: float | None) -> float | None:
    """The gain :func:`_append_editor_regulators` gives an editor REGULATOR
    whose input rail sits at ``vin`` (``None`` when nothing drives it), or
    ``None`` for one it would skip. Lets the viewer estimate rail loads with
    pending regulators without re-running the resolve."""
    if ed.voltage is None or ed.voltage == 0:
        return None
    efficiency = getattr(ed, "efficiency", None)
    topology = getattr(ed, "smps_topology", None)
    reg_type = (getattr(ed, "regulator_type", None) or "").upper() or (
        "SMPS" if (efficiency or topology) else "LDO")
    if reg_type == "LDO":
        return 1.0
    if reg_type != "SMPS":
        return None
    eff = float(efficiency) if efficiency else 1.0
    if not (0.0 < eff <= 1.0):
        return None
    topo = (topology or "").upper() or None
    if topo not in _SMPS_TOPOLOGIES:
        topo = None
    return smps_gain(float(ed.voltage), vin, eff, topo)


def _append_editor_regulators(loaded, pending, rail_root, warnings) -> int:
    """Build a RegulatorSpec for each resolved editor regulator.

    Gain follows the schematic rules (:func:`fypa.altium.annotations.
    _resolve_regulator_gain`): an LDO draws its output current (gain 1); an
    SMPS draws ``Vout / (Vin · η)`` of it, with ``Vin`` taken from whatever
    drives the input rail - a source, or another regulator's output, looked
    up across SERIES bridges via ``rail_root``. The SMPS is marked
    adaptive-gain eligible like a schematic SMPS without PDN_GAIN, so the
    solve can refine the gain from the input voltage it actually finds.
    """
    from fypa.altium.annotations import RegulatorSpec, SourceSpec

    def _rail(term) -> str | None:
        name = getattr(term, "requested_net", None)
        return rail_root(name.upper()) if name else None

    supply: dict[str, float] = {}
    for d in loaded.annotations.directives:
        if isinstance(d, SourceSpec):
            key = _rail(d.p)
        elif isinstance(d, RegulatorSpec):
            key = _rail(d.out_p)
        else:
            continue
        if key:
            supply.setdefault(key, float(d.voltage))
    # Editor regulators can feed each other: settle output rails first so a
    # cascade (12 V → 3.3 V → 1.8 V) resolves in any list order.
    for _ in range(len(pending)):
        changed = False
        for ed, _label, terms, _ch, _sense in pending:
            key = _rail(terms[0])
            if key and key not in supply:
                supply[key] = float(ed.voltage)
                changed = True
        if not changed:
            break

    count = 0
    for ed, label, terms, channel, sense in pending:
        reg_type = (ed.regulator_type or "").upper() or None
        if reg_type is None:
            reg_type = "SMPS" if (ed.efficiency or ed.smps_topology) else "LDO"
            warnings.append(f"{label}: REGULATOR type not set; using {reg_type}.")
        if reg_type not in _REGULATOR_TYPES:
            warnings.append(f"{label}: REGULATOR type {reg_type!r} must be LDO "
                            "or SMPS; skipped.")
            continue
        topo = (ed.smps_topology or "").upper() or None
        if topo is not None and topo not in _SMPS_TOPOLOGIES:
            warnings.append(f"{label}: SMPS topology {topo!r} is not one of "
                            f"{', '.join(_SMPS_TOPOLOGIES)}; ignored.")
            topo = None
        vout = float(ed.voltage)
        eff = 1.0
        adaptive = False
        if reg_type == "LDO":
            gain = 1.0
        else:
            eff = float(ed.efficiency) if ed.efficiency else 1.0
            if not (0.0 < eff <= 1.0):
                warnings.append(f"{label}: efficiency must be in (0, 1], got "
                                f"{eff}; skipped.")
                continue
            if topo == "INVERTER":
                gain = smps_gain(vout, None, eff, topo)
            else:
                adaptive = True
                vin = supply.get(_rail(terms[2]) or "")
                gain = smps_gain(vout, vin, eff, topo)
                if not vin:
                    warnings.append(
                        f"{label}: nothing drives the input rail "
                        f"{ed.in_p_net!r}, so the SMPS gain can't be derived "
                        "from Vin; starting from 1/η.")
        v_min, v_max = _editor_voltage_range(ed, label, warnings)
        legs, share = (_phase_legs(terms[4], gain) if terms[4] else ((), 1.0))
        loaded.annotations.directives.append(RegulatorSpec(
            designator=ed.designator, schdoc_name=_EDITOR_SCHDOC,
            voltage=vout, gain=gain,
            out_p=terms[0], out_n=terms[1], in_p=terms[2], in_n=terms[3],
            channel_index=channel,
            regulator_type=reg_type,
            efficiency=eff,
            adaptive_gain_eligible=adaptive,
            smps_topology=topo,
            switch_path_legs=legs, phase_share=share,
            out_sense_p=sense[0], out_sense_n=sense[1],
            v_min=v_min, v_max=v_max,
            dropout=_opt_float(getattr(ed, "dropout", None)),
            vin_min=_opt_float(getattr(ed, "vin_min", None)),
            vin_max=_opt_float(getattr(ed, "vin_max", None)),
        ))
        count += 1
    return count


# ``p_net`` / ``n_net`` value the editor writes for copper that has no net.
_UNNAMED_NET = "(none)"


def _survivor_keys(loaded) -> dict[str, str]:
    """``{merged-away net name: surviving net name}``, both upper-cased.

    A net the low-Ω merge folded away keeps its name in ``extracted.nets``
    but its copper is on the surviving net now, and the solve (net indices
    after the merge) sees only that one. The open-loop model keys a
    merged-away name as the survivor so a SINK on ``X_CON`` and a REGULATOR
    out on ``X`` share a rail, as they do in the solve."""
    nets = list(getattr(loaded.extracted, "nets", ()) or ())
    out: dict[str, str] = {}
    for old, new in merged_net_targets(loaded).items():
        if 0 <= old < len(nets) and 0 <= new < len(nets):
            a = (getattr(nets[old], "name", "") or "").upper()
            b = (getattr(nets[new], "name", "") or "").upper()
            if a and b and a != b:
                out.setdefault(a, b)
    return out


def _pdn_loop_items(loaded, editor_directives, p_net_resolver=None):
    """The :mod:`fypa.open_loop` items for the schematic + editor directives,
    as the re-solve would see them, and the editor directive id behind each
    item (``None`` for a schematic one). Shared by
    :func:`has_closed_pdn_loop` and :func:`stranded_ideal_sinks`."""
    m = _pdn_loop_model(loaded, editor_directives, p_net_resolver)
    return m.items, m.ids, m.OL


def _pdn_loop_model(loaded, editor_directives, p_net_resolver=None):
    """:func:`_pdn_loop_items`, plus a display label per item and the
    editor rows the re-solve would skip (``skipped``: one reason each), for
    :func:`pdn_loop_blockers`."""
    from types import SimpleNamespace

    from fypa.altium.annotations import (
        RegulatorSpec,
        ResistorSpec,
        SinkSpec,
        SourceSpec,
    )
    from fypa.altium.extract import NO_NET

    extracted = loaded.extracted
    nets = list(getattr(extracted, "nets", ()) or ())

    def _net_key(name) -> str | None:
        if not name or name == _UNNAMED_NET:
            return None
        return str(name).upper()

    from fypa import open_loop as OL

    survivor = _survivor_keys(loaded)

    def _keys(*names) -> set[str]:
        return {survivor.get(k, k) for k in (_net_key(n) for n in names) if k}

    def _term_keys(term) -> set[str]:
        out: set[str] = set()
        pins = (getattr(term, "pins", None) or ()) if term is not None else ()
        for pin in pins:
            idx = pin.net_index
            if idx != NO_NET and 0 <= idx < len(nets):
                k = _net_key(getattr(nets[idx], "name", None))
                if k:
                    out.add(survivor.get(k, k))
        return out

    from fypa.altium.loader import directive_label

    items: list[OL.Item] = []
    # Editor directive id per item (None for schematic directives).
    ids: list[str | None] = []
    labels: list[str] = []
    skipped: list[str] = []

    override_desigs = {
        ed.overrides_designator for ed in editor_directives
        if getattr(ed, "overrides_designator", None)
    }
    for d in getattr(loaded.annotations, "directives", ()):
        if getattr(d, "designator", None) in override_desigs:
            continue
        n_before = len(items)
        if isinstance(d, SourceSpec):
            items.append(OL.Item("source", out=_term_keys(d.p), ret=_term_keys(d.n),
                                 ideal=d.n is None))
        elif isinstance(d, SinkSpec):
            items.append(OL.Item("sink", inp=_term_keys(d.p), ret=_term_keys(d.n),
                                 ideal=d.n is None))
        elif isinstance(d, RegulatorSpec):
            items.append(OL.Item("regulator", out=_term_keys(d.out_p),
                                 inp=_term_keys(d.in_p),
                                 ret=_term_keys(d.out_n) | _term_keys(d.in_n)))
        elif isinstance(d, ResistorSpec):
            items.append(OL.Item("series", out=_term_keys(d.p), inp=_term_keys(d.n)))
        ids.extend([None] * (len(items) - n_before))
        labels.extend([directive_label(d)] * (len(items) - n_before))

    for ed in editor_directives:
        label = (ed.designator
                 or (f"marker {ed.name}" if ed.name else "a marker"))
        if ed.role == "REGULATOR":
            # The same rules as _resolve_regulator_terminals.
            if ed.voltage is None:
                skipped.append(f"{label}: the REGULATOR row has no output "
                               "voltage, so it is left out.")
                continue
            # A negative output (-15 V) is a real regulator; 0 V is none.
            if ed.voltage == 0:
                skipped.append(
                    f"{label}: the REGULATOR row for {ed.p_net or '?'} is set "
                    "to 0 V. A regulator's output can't be 0 V, so it is "
                    "left out.")
                continue
            if ed.kind != "component" or not ed.p_net or not ed.in_p_net:
                continue
            items.append(OL.Item("regulator", out=_keys(ed.p_net),
                                 inp=_keys(ed.in_p_net),
                                 ret=_keys(ed.n_net or ed.in_n_net,
                                           ed.in_n_net or ed.n_net)))
            ids.append(ed.id)
            labels.append(label)
            continue
        if ed.role == "SOURCE" and ed.voltage is None:
            skipped.append(f"{label}: the SOURCE row has no voltage, so it "
                           "is left out.")
            continue
        if ed.role == "SINK" and ed.current is None:
            skipped.append(f"{label}: the SINK row has no current, so it is "
                           "left out.")
            continue
        if ed.role == "SERIES" and (ed.resistance is None or ed.resistance <= 0):
            continue
        if ed.role not in ("SOURCE", "SINK", "SERIES"):
            continue  # unsupported role - apply_editor_directives skips it
        p_name = ed.p_net
        if p_name == _UNNAMED_NET and p_net_resolver is not None:
            try:
                p_name = p_net_resolver(ed) or p_name
            except Exception:  # lookup is best-effort
                log.debug("p_net_resolver failed for %s", ed.id, exc_info=True)
        two_net = ed.role == "SERIES" or not ed.single_net
        names = [p_name] + ([ed.n_net] if two_net else [])
        # A terminal on unnamed copper can't be solved - treat the whole
        # directive as unresolved, as apply_editor_directives drops it.
        if len({_net_key(nm) for nm in names} - {None}) != len(names):
            if ed.role in ("SOURCE", "SINK"):
                skipped.append(f"{label}: the {ed.role} sits on copper with no "
                               "net name, so it is left out.")
            continue
        p, n = _keys(p_name), (_keys(ed.n_net) if two_net else set())
        if ed.role == "SERIES" and p == n:
            continue  # across two nets the merge made one: re-solve skips it
        if ed.role == "SOURCE":
            items.append(OL.Item("source", out=p, ret=n, ideal=not two_net))
        elif ed.role == "SINK":
            items.append(OL.Item("sink", inp=p, ret=n, ideal=not two_net))
        else:
            items.append(OL.Item("series", out=p, inp=n))
        ids.append(ed.id)
        labels.append(label)

    return SimpleNamespace(items=items, ids=ids, labels=labels,
                           skipped=skipped, OL=OL)


def has_closed_pdn_loop(loaded, editor_directives, *,
                        p_net_resolver=None) -> bool:
    """True when the schematic + editor directives together form at least
    one **closed** rail - a connected group of nets carrying both a source
    (schematic ``SourceSpec`` / ``RegulatorSpec`` or an editor SOURCE) and a
    sink (``SinkSpec`` or an editor SINK). This is the condition
    :attr:`fypa.altium.loader.LoadedProject.is_solveable` checks *after*
    :func:`apply_editor_directives` has run, evaluated here without mutating
    ``loaded`` so the viewer can grey out Solve when a click would only
    produce the "Project is not solveable" dialog.

    Mirrors the two functions it stands in for:

    * like :func:`apply_editor_directives`, it drops schematic directives an
      editor directive overrides (``overrides_designator``) and skips editor
      directives the re-solve would skip - unsupported roles, a SOURCE with
      no voltage, a SINK with no current, a SERIES with no positive
      resistance, or a terminal still on unnamed ``"(none)"`` copper;
    * like :func:`fypa.altium.loader._analyze_open_loop_rails`, it applies
      the :mod:`fypa.open_loop` rules - rails joined by series elements but
      not through return nets, a sink fed by a source (through regulators) -
      and is true when any sink survives them.

    ``p_net_resolver(ed) -> str | None`` may supply a net name for a free
    marker whose ``p_net`` is still ``"(none)"`` - the viewer passes its
    :class:`~fypa.project_file.CopperName` lookup so copper the user named
    after placing the marker still counts, exactly as the resolve path
    promotes it.
    """
    if not loaded.extracted.enabled_copper_layer_ids():
        return False
    items, _ids, OL = _pdn_loop_items(loaded, editor_directives, p_net_resolver)
    dropped, _rails = OL.analyse(items)
    return any(it.kind == "sink" and i not in dropped for i, it in enumerate(items))


def pdn_loop_blockers(loaded, editor_directives, *,
                      p_net_resolver=None) -> list[str]:
    """Why :func:`has_closed_pdn_loop` is False, in words for the Run
    button's tooltip and its refusal: the :mod:`fypa.open_loop` reason each
    source, regulator and sink can carry no current, most basic first, then
    the rows the re-solve would leave out. Empty when there is a closed
    rail. The solve's own version of these, worded for its failure dialog,
    is :func:`fypa.altium.loader.solve_blocker_reasons`."""
    if not loaded.extracted.enabled_copper_layer_ids():
        return ["The board has no enabled copper layers."]
    m = _pdn_loop_model(loaded, editor_directives, p_net_resolver)
    OL, items, labels = m.OL, m.items, m.labels
    dropped, rails = OL.analyse(items)
    if any(it.kind == "sink" and i not in dropped
           for i, it in enumerate(items)):
        return []

    spelling: dict[str, str] = {}
    for n in getattr(loaded.extracted, "nets", ()) or ():
        name = getattr(n, "name", "") or ""
        spelling.setdefault(name.upper(), name)

    def names(keys) -> str:
        shown = sorted(spelling.get(str(k), str(k)) for k in keys)
        return " / ".join(shown) if shown else "?"

    reasons: list[str] = []
    kinds = {it.kind for it in items}
    if "source" not in kinds:
        if kinds & {"regulator", "sink"}:
            reasons.append(
                "There is no SOURCE anywhere: power has to enter the board "
                "through a SOURCE (a connector or supply pin), directly or "
                "through regulators.")
        else:
            reasons.append("There are no sources, regulators or sinks yet.")
    def left_out(nets) -> str:
        """The ideal-return sources on that rail left out for their return."""
        return ", ".join(sorted({labels[j] for j in
                                 OL.ideal_feeders(items, dropped, rails, nets)}))

    # A source left out for its ideal return strands everything below it,
    # so it goes first; then regulators, sources, sinks (a sink is usually
    # stranded by the regulator above it).
    order = {"regulator": 0, "source": 1, "sink": 2}
    for i in sorted(dropped, key=lambda i: (
            dropped[i] != OL.COPPER_LOAD, order.get(items[i].kind, 3), i)):
        it, why, label = items[i], dropped[i], labels[i]
        fed_by = left_out(it.inp) if it.kind in ("regulator", "sink") else ""
        if it.kind == "regulator" and why == OL.INPUT_UNFED and fed_by:
            reasons.append(
                f"Regulator {label} ({names(it.inp)} to {names(it.out)}): "
                f"its input {names(it.inp)} is supplied only by {fed_by}, "
                "which is left out (see above).")
        elif it.kind == "regulator":
            if why == OL.INPUT_UNFED:
                reasons.append(
                    f"Regulator {label} ({names(it.inp)} to {names(it.out)}): "
                    f"nothing supplies its input {names(it.inp)}. Add a "
                    f"SOURCE on {names(it.inp)}.")
            else:
                reasons.append(
                    f"Regulator {label} ({names(it.inp)} to {names(it.out)}): "
                    f"nothing draws from its output {names(it.out)}. Add a "
                    f"SINK on {names(it.out)}.")
        elif it.kind == "source" and why == OL.COPPER_LOAD:
            loads = OL.copper_loads(items, rails, it.out)
            who = sorted({labels[j] for j in loads})
            gnd = names({n for j in loads for n in (
                items[j].ret or (items[j].out | items[j].inp) & rails.returns)})
            gnd = gnd if gnd != "?" else "a ground net"
            shown = ", ".join(who[:4]) + (", ..." if len(who) > 4 else "")
            reasons.append(
                f"Source {label} on {names(it.out)} has an ideal return (no "
                f"ground net), but {shown or 'a load'} on that rail "
                f"return{'s' if len(who) == 1 else ''} through {gnd}, so "
                f"that current cannot get back to the source. Give it a "
                f"ground net ({gnd}).")
        elif it.kind == "source":
            reasons.append(
                f"Source {label} on {names(it.out)}: nothing draws current "
                f"from this rail. Add a SINK on it.")
        elif why == OL.NO_RETURN:
            reasons.append(
                f"Sink {label} on {names(it.inp)} has an ideal return, but "
                "everything supplying its rail returns through copper (e.g. "
                "GND). Give it a ground net.")
        else:
            rail = rails.of(it.inp)
            feeders = sorted({
                labels[j] for j, other in enumerate(items)
                if other.kind == "regulator" and rails.of(other.out) & rail
            })
            if fed_by:
                reasons.append(
                    f"Sink {label} on {names(it.inp)}: its only supply "
                    f"{fed_by} is left out (see above).")
            elif feeders:
                reasons.append(
                    f"Sink {label} on {names(it.inp)}: the regulator that "
                    f"supplies it ({', '.join(feeders)}) has no supply itself.")
            else:
                reasons.append(
                    f"Sink {label} on {names(it.inp)}: nothing supplies this "
                    "rail. Add a SOURCE (or a regulator) on it.")
    if not reasons:
        reasons.append("No rail has both a supply and a load.")
    # The rows left out last: one may be why a rail has no supply, but
    # most are unrelated to it.
    return reasons + list(m.skipped)


def stranded_ideal_sinks(loaded, editor_directives, *,
                         p_net_resolver=None) -> dict[str, list[str]]:
    """Editor SINKs with an ideal return the solve would skip because
    everything supplying their rail returns through copper (see
    :data:`fypa.open_loop.NO_RETURN`): ``{directive id: [return nets]}``,
    the return nets of the rail's supplies (e.g. ``["GND"]``) being the
    ground to suggest for it. Empty when every ideal-return sink has an
    ideal-return source on its rail."""
    items, ids, OL = _pdn_loop_items(loaded, editor_directives, p_net_resolver)
    dropped, rails = OL.analyse(items)
    out: dict[str, list[str]] = {}
    for i, why in dropped.items():
        if why != OL.NO_RETURN or ids[i] is None:
            continue
        rail = rails.of(items[i].inp)
        gnds: set[str] = set()
        for it in items:
            if it.kind in ("source", "regulator") and not it.ideal                     and rails.of(it.out) & rail:
                gnds |= {str(n) for n in it.ret}
        out[ids[i]] = sorted(gnds)
    return out


def rail_copper_return(loaded, editor_directives, net: str) -> str | None:
    """The return net a new SOURCE / SINK marker on ``net`` should use, or
    ``None`` for an ideal return.

    ``None`` unless the rail already has sources, sinks or regulators and
    none of them uses an ideal return - then the return net most of them
    use (``"GND"``): a marker with an ideal return there would be cut off
    from the rest of the rail's current loop."""
    from collections import Counter

    if not net or net == _UNNAMED_NET:
        return None
    items, _ids, OL = _pdn_loop_items(loaded, editor_directives)
    rails = OL.Rails(items)
    key = net.upper()
    rail = rails.of({_survivor_keys(loaded).get(key, key)})
    if not rail:
        return None
    seen = Counter()
    for it in items:
        if it.kind not in ("source", "sink", "regulator"):
            continue
        if not rails.of(it.out | it.inp) & rail:
            continue
        if it.ideal:
            return None
        seen.update(it.ret)
    if not seen:
        return None
    # Keys are upper-cased; hand back the net's own spelling.
    key = seen.most_common(1)[0][0]
    for n in getattr(loaded.extracted, "nets", ()) or ():
        if (getattr(n, "name", "") or "").upper() == key:
            return n.name
    return str(key)


# (substring of an apply_copper_names warning, short reason for the summary).
_COPPER_NAME_SKIP_REASONS: tuple[tuple[str, str], ...] = (
    ("no unnamed copper on layer", "no unnamed copper on their layer"),
    ("is not on a NO_NET copper polygon", "anchor not on unnamed copper"),
    ("is not in the enabled copper stack", "layer not in the copper stack"),
)


def summarize_copper_name_warnings(warnings: list[str]) -> str | None:
    """One-line summary of :func:`apply_copper_names` skip warnings,
    counted by reason, or ``None`` when there are none.

    A board's auto-minted ``$NET_xxx`` names routinely include hundreds
    of isolated no-net pads the solver cannot rename (they carry no
    current, so skipping them changes nothing). Logging each one buried
    the rest of the resolve log; callers log this summary instead and
    keep the per-name lines at DEBUG."""
    if not warnings:
        return None
    counts: dict[str, int] = {}
    for w in warnings:
        reason = next((label for key, label in _COPPER_NAME_SKIP_REASONS
                       if key in w), "other")
        counts[reason] = counts.get(reason, 0) + 1
    parts = ", ".join(f"{n} {reason}"
                      for reason, n in sorted(counts.items(),
                                              key=lambda kv: -kv[1]))
    return (f"{len(warnings)} copper name(s) not applied ({parts}); "
            "run with --debug for the per-name list.")


def apply_copper_names(loaded, copper_names) -> list[str]:
    """Promote user-named unnamed-copper pieces into real nets on
    ``loaded.extracted``, in place.

    Each :class:`~fypa.project_file.CopperName` pins a single anchor on
    a single copper layer to a user-given net name. ``loaded.extracted``
    surfaces unassigned copper with ``net_index == NO_NET``; this
    function finds the connected component of NO_NET geometry on the
    rename's layer that contains the anchor, appends a fresh
    :class:`~fypa.altium.extract.RawNet` carrying the new name, and
    re-points every NO_NET primitive overlapping that component at the
    new net. The bucketing in
    :func:`fypa.altium_geometry.build_net_layer_shapes` then routes
    those primitives into the new net's FEM slab instead of dropping
    them as NO_NET.

    Returns a list of human-readable warnings for renames whose anchor
    didn't sit on a NO_NET polygon (e.g. the user named copper and then
    the underlying design changed); the rename is skipped, not fatal.

    The mutation uses :func:`dataclasses.replace` because
    :class:`~fypa.altium.extract.ExtractedProject` is a frozen
    dataclass - the result is a brand-new tuple of nets / regions /
    tracks / etc., and ``loaded.extracted`` is rebound to it.
    """
    import dataclasses
    import time

    import shapely.geometry as _sg
    import shapely.ops as _sops
    import shapely.strtree as _st

    from fypa.altium.extract import NO_NET, RawNet
    from fypa.altium_geometry import (
        _arc_polygon,
        _fill_polygon,
        _pour_outline_is_artwork,
        _region_polygon,
        _shape_based_region_polygon,
        _track_polygon,
    )

    warnings: list[str] = []
    if not copper_names:
        return warnings

    t_total0 = time.monotonic()
    timings: dict[str, float] = {}
    extracted = loaded.extracted
    nets = list(extracted.nets)
    name_to_index: dict[str, int] = {n.name: i for i, n in enumerate(nets)}

    # Per-rename: ``layer_id`` and a prepared polygon representing one
    # connected component of NO_NET copper. After flood-filling across
    # vias / through-hole pads, a single rename can produce many match
    # records (one per electrically-connected NO_NET component reached
    # across layers). Primitives matching ``net_index == NO_NET`` and
    # overlapping any of these polygons get re-pointed at the rename's
    # net_index.
    matches: list[tuple[int, _sg.base.BaseGeometry, int]] = []
    enabled = extracted.enabled_copper_layer_ids()

    from fypa.altium.extract import via_connected_layers
    from fypa.altium_geometry import MULTI_LAYER_PAD_LAYER_ID

    def _bridge_layers_for_via(v) -> list[int]:
        lo = min(v.layer_start, v.layer_end)
        hi = max(v.layer_start, v.layer_end)
        return via_connected_layers(
            v, [lid for lid in enabled if lo <= lid <= hi])

    def _bridge_layers_for_pad(p) -> list[int]:
        if p.is_through_hole or p.layer_id == MULTI_LAYER_PAD_LAYER_ID:
            return list(enabled)
        return [p.layer_id]

    # Cross-layer bridges: vias + through-hole pads currently labelled
    # NO_NET (Gerber-sourced projects haven't tagged them yet). Each
    # bridge has a centre and the set of enabled layers it spans, so the
    # flood-fill below can step from one layer's component to another's
    # along the bridge.
    t0 = time.monotonic()
    no_net_bridges: list[tuple[_sg.Point, list[int]]] = []
    for v in extracted.vias:
        if v.net_index != NO_NET:
            continue
        layers = _bridge_layers_for_via(v)
        if len(layers) <= 1:
            continue
        no_net_bridges.append(
            (_sg.Point(float(v.center.x), float(v.center.y)), layers))
    for p in extracted.pads:
        if p.net_index != NO_NET:
            continue
        if not (p.is_through_hole or p.layer_id == MULTI_LAYER_PAD_LAYER_ID):
            continue
        layers = _bridge_layers_for_pad(p)
        if len(layers) <= 1:
            continue
        no_net_bridges.append(
            (_sg.Point(float(p.center.x), float(p.center.y)), layers))
    timings["bridge collection"] = time.monotonic() - t0

    # Single-pass collection of NO_NET primitives across all enabled
    # layers. Building each primitive's shapely polygon ONCE and caching
    # it by primitive id lets the retag step at the end skip the
    # rebuild - on a Gerber-sourced board with tens of thousands of SBRs
    # the rebuild used to be the dominant cost of the resolve.
    t0 = time.monotonic()
    pieces_by_layer: dict[int, list[_sg.base.BaseGeometry]] = {}
    prim_poly_cache: dict[int, _sg.base.BaseGeometry] = {}
    enabled_set = set(enabled)

    def _take(prim, poly):
        if poly is None or poly.is_empty:
            return
        prim_poly_cache[id(prim)] = poly
        pieces_by_layer.setdefault(prim.layer_id, []).append(poly)

    for t in extracted.tracks:
        if (t.layer_id in enabled_set and t.net_index == NO_NET
                and not t.is_keepout and not _pour_outline_is_artwork(t)
                and t.width_mm > 0):
            try:
                _take(t, _track_polygon(t))
            except Exception:
                continue
    for a in extracted.arcs:
        if (a.layer_id in enabled_set and a.net_index == NO_NET
                and not a.is_keepout and a.width_mm > 0):
            try:
                _take(a, _arc_polygon(a))
            except Exception:
                continue
    for r in extracted.regions:
        if (r.layer_id in enabled_set and r.net_index == NO_NET
                and not r.is_keepout and not r.is_polygon_outline
                and not r.is_board_cutout and r.kind == 0
                and len(r.outline) >= 3):
            try:
                _take(r, _region_polygon(r))
            except Exception:
                continue
    # SBRs are the bulk of a Gerber-sourced board's geometry (tens of
    # thousands per project). The straight-edge / no-hole-with-arcs case
    # (every Gerber-rendered SBR, plus most Altium ShapeBasedRegions6
    # entries) goes through a vectorised batch path: one
    # ``shapely.linearrings`` + one ``shapely.polygons`` C call builds all
    # exteriors + holes at once, dropping ~10× the per-instance Python
    # overhead. SBRs with arc edges fall through to the slow path -
    # discretising arcs has to happen per-region anyway.
    import numpy as _np
    import shapely as _shp
    from fypa._pour_repair import is_valid

    sbr_fast: list = []          # (prim, outline_xy, [hole_xy, ...])
    sbr_slow: list = []          # primitives that need the slow path
    for r in extracted.shape_based_regions:
        if not (r.layer_id in enabled_set and r.net_index == NO_NET
                and not r.is_keepout and not r.is_polygon_outline
                and not r.is_board_cutout and r.kind == 0
                and len(r.outline) >= 3):
            continue
        if any(v.is_arc and v.radius_mm > 0.0 for v in r.outline):
            sbr_slow.append(r)
            continue
        sbr_fast.append(r)

    if sbr_fast:
        # One numpy array per ring; concat once. Per-vertex tuple gather
        # is still in Python, but the shapely construction itself is one
        # vectorised C dispatch. The whole batch path is wrapped in
        # try/except - any shapely / numpy upset (API drift, malformed
        # ring, etc.) falls back to the per-region builder so the resolve
        # still completes instead of bubbling up as an opaque crash.
        batch_polys = None
        try:
            ext_arrays = [
                _np.asarray([(v.pos.x, v.pos.y) for v in r.outline],
                            dtype=_np.float64)
                for r in sbr_fast
            ]
            ext_sizes = _np.fromiter((len(a) for a in ext_arrays),
                                     dtype=_np.int64, count=len(ext_arrays))
            ext_coords = _np.concatenate(ext_arrays, axis=0)
            ext_indices = _np.repeat(_np.arange(len(sbr_fast)), ext_sizes)
            ext_rings = _shp.linearrings(ext_coords, indices=ext_indices)

            hole_arrays: list = []
            hole_owner: list[int] = []
            for i, r in enumerate(sbr_fast):
                for ring in r.holes:
                    if not ring:
                        continue
                    hole_arrays.append(_np.asarray(
                        [(p.x, p.y) for p in ring], dtype=_np.float64))
                    hole_owner.append(i)

            if hole_arrays:
                # shapely 2.x: when ``indices=`` is given, ALL rings
                # (exterior + holes) live in the same flat array, the
                # first occurrence of each index becomes the shell, and
                # indices must be in increasing order. So: stack
                # exteriors then holes, then stable-sort by index - the
                # exterior of polygon i keeps its position before any
                # holes that target i. Passing ``holes=`` alongside
                # ``indices=`` is explicitly disallowed.
                hole_sizes = _np.fromiter(
                    (len(a) for a in hole_arrays),
                    dtype=_np.int64, count=len(hole_arrays))
                hole_coords = _np.concatenate(hole_arrays, axis=0)
                hole_ring_indices = _np.repeat(
                    _np.arange(len(hole_arrays)), hole_sizes)
                hole_rings = _shp.linearrings(
                    hole_coords, indices=hole_ring_indices)
                all_rings = _np.concatenate([ext_rings, hole_rings])
                all_indices = _np.concatenate([
                    _np.arange(len(sbr_fast), dtype=_np.int64),
                    _np.asarray(hole_owner, dtype=_np.int64),
                ])
                order = _np.argsort(all_indices, kind="stable")
                batch_polys = _shp.polygons(
                    all_rings[order], indices=all_indices[order])
            else:
                batch_polys = _shp.polygons(ext_rings)
        except Exception:
            log.warning(
                "apply_copper_names: SBR batch polygon build failed; "
                "falling back to per-region build", exc_info=True)
            batch_polys = None

        if batch_polys is not None:
            # Validity check is a single vectorised call. Most polys come
            # from GEOS boolean output (Gerber) and are valid by
            # construction; the rare invalid ones fall back to the
            # per-instance sanitiser.
            valid_mask = is_valid(batch_polys)
            for i, prim in enumerate(sbr_fast):
                poly = batch_polys[i]
                if poly is None or poly.is_empty:
                    continue
                if not bool(valid_mask[i]):
                    try:
                        poly = _shape_based_region_polygon(prim)
                    except Exception:
                        continue
                _take(prim, poly)
        else:
            for prim in sbr_fast:
                try:
                    _take(prim, _shape_based_region_polygon(prim))
                except Exception:
                    continue

    for r in sbr_slow:
        try:
            _take(r, _shape_based_region_polygon(r))
        except Exception:
            continue
    for f in extracted.fills:
        if (f.layer_id in enabled_set and f.net_index == NO_NET
                and not f.is_keepout):
            try:
                _take(f, _fill_polygon(f))
            except Exception:
                continue
    timings["primitive polygon build"] = time.monotonic() - t0

    # Per-layer NO_NET geometry, decomposed into one polygon per
    # electrically-disjoint copper piece, plus an STRtree for fast
    # point-in-polygon queries. Each layer's ``unary_union`` is the
    # dominant cost on a Gerber board (thousands of disjoint pieces per
    # layer, 16 layers) - shapely 2 releases the GIL inside union_all,
    # so we fan out across a thread pool the same way
    # :func:`fypa.altium_geometry._parallel_union_buckets` does.
    t0 = time.monotonic()
    import shapely

    def _union_layer(lid_pieces):
        lid, pieces = lid_pieces
        try:
            unioned = shapely.union_all(pieces)
        except Exception:
            unioned = _sops.unary_union(pieces)
        if unioned.is_empty:
            return lid, None
        comps = (list(unioned.geoms)
                 if unioned.geom_type == "MultiPolygon"
                 else [unioned])
        comps = [c for c in comps if not c.is_empty]
        if not comps:
            return lid, None
        return lid, {"shapes": comps, "tree": _st.STRtree(comps)}

    layer_index: dict[int, dict] = {}
    big_layers = sum(1 for v in pieces_by_layer.values() if len(v) > 200)
    if big_layers >= 2 and len(pieces_by_layer) >= 2:
        import concurrent.futures
        import os
        # Cap workers - union_all releases the GIL but still pegs a core
        # per task; min(8, cpu_count()) is plenty.
        max_workers = min(8, (os.cpu_count() or 4),
                          len(pieces_by_layer))
        with concurrent.futures.ThreadPoolExecutor(
                max_workers=max_workers) as ex:
            for lid, data in ex.map(_union_layer, pieces_by_layer.items()):
                if data is not None:
                    layer_index[lid] = data
    else:
        for item in pieces_by_layer.items():
            lid, data = _union_layer(item)
            if data is not None:
                layer_index[lid] = data
    timings["per-layer union + STRtree"] = time.monotonic() - t0

    if not layer_index:
        # Nothing to rename - every rename will hit the "no unnamed copper"
        # warning path. Skip the heavy setup.
        for c in copper_names:
            layer_id = int(c.layer_id)
            if layer_id not in enabled:
                warnings.append(
                    f"Copper rename {c.name!r}: layer {layer_id} is not "
                    "in the enabled copper stack; skipped.")
            else:
                warnings.append(
                    f"Copper rename {c.name!r}: no unnamed copper on "
                    f"layer {layer_id}; skipped.")
        return warnings

    # Union-find over (layer_id, component_idx) keys. Each via / THP-pad
    # unions the components its centre falls inside, so a flood query for
    # a rename's anchor component collapses to a single union-find lookup.
    parent: dict[tuple[int, int], tuple[int, int]] = {}
    for lid, data in layer_index.items():
        for i in range(len(data["shapes"])):
            parent[(lid, i)] = (lid, i)

    def _uf_find(x):
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def _uf_union(a, b):
        ra, rb = _uf_find(a), _uf_find(b)
        if ra != rb:
            parent[rb] = ra

    def _component_for(layer_id: int, point) -> int | None:
        """Index of the layer's NO_NET component containing ``point``,
        or ``None``. STRtree-prefiltered."""
        data = layer_index.get(layer_id)
        if data is None:
            return None
        try:
            cand = data["tree"].query(point)
        except Exception:
            return None
        shapes = data["shapes"]
        for j in cand:
            try:
                idx = int(j)
            except Exception:
                continue
            try:
                if shapes[idx].intersects(point):
                    return idx
            except Exception:
                continue
        return None

    t0 = time.monotonic()
    for centre, span_layers in no_net_bridges:
        hits: list[tuple[int, int]] = []
        for lid in span_layers:
            idx = _component_for(lid, centre)
            if idx is not None:
                hits.append((lid, idx))
        for h in hits[1:]:
            _uf_union(hits[0], h)

    members_of: dict[tuple[int, int], set[tuple[int, int]]] = {}
    for key in parent:
        root = _uf_find(key)
        members_of.setdefault(root, set()).add(key)
    timings["bridge union-find"] = time.monotonic() - t0

    # Assign a rename's net_idx to every component in its anchor's
    # union-find root. First rename wins on overlap (a later rename
    # whose anchor lands on an already-claimed component is skipped).
    t0 = time.monotonic()
    component_net: dict[tuple[int, int], int] = {}

    for c in copper_names:
        layer_id = int(c.layer_id)
        if layer_id not in enabled:
            warnings.append(
                f"Copper rename {c.name!r}: layer {layer_id} is not in "
                "the enabled copper stack; skipped.")
            continue
        data = layer_index.get(layer_id)
        if data is None:
            warnings.append(
                f"Copper rename {c.name!r}: no unnamed copper on layer "
                f"{layer_id}; skipped.")
            continue
        anchor = _sg.Point(float(c.anchor_xy[0]), float(c.anchor_xy[1]))
        anchor_idx = _component_for(layer_id, anchor)
        if anchor_idx is None:
            warnings.append(
                f"Copper rename {c.name!r}: anchor "
                f"({c.anchor_xy[0]:g}, {c.anchor_xy[1]:g}) is not on a "
                f"NO_NET copper polygon on layer {layer_id}; skipped.")
            continue
        if c.name in name_to_index:
            net_idx = name_to_index[c.name]
        else:
            nets.append(RawNet(name=c.name))
            net_idx = len(nets) - 1
            name_to_index[c.name] = net_idx
        root = _uf_find((layer_id, anchor_idx))
        for key in members_of.get(root, ()):
            if key in component_net:
                continue
            component_net[key] = net_idx

    # Flatten to the (layer_id, component_polygon, net_idx) tuples the
    # retag helpers below already know how to consume.
    for (lid, idx), net_idx in component_net.items():
        matches.append((lid, layer_index[lid]["shapes"][idx], net_idx))
    timings["rename closure"] = time.monotonic() - t0

    if not matches:
        # No anchors landed on NO_NET copper - every rename was a no-op
        # (warned above). ``nets`` is still a fresh copy of the original
        # tuple; no replacement needed.
        log.info("apply_copper_names: applied 0, %d warning(s), %.2fs",
                 len(warnings), time.monotonic() - t_total0)
        return warnings

    # Component-key → net_idx for direct primitive lookup. A primitive
    # whose polygon belongs to a renamed component gets that component's
    # net_idx, so the retag step doesn't have to re-test geometry.
    # Build a per-layer STRtree of *all* layer components (not just the
    # renamed ones) so a primitive's polygon can be matched back to a
    # component in O(log components).
    t0 = time.monotonic()
    rename_layers: set[int] = {lid for (lid, _), _ in component_net.items()}

    def _retag_from_polygon(primitive, poly):
        """Look up which renamed component ``poly`` falls in (one query
        against the layer's STRtree) and re-point the primitive's
        net_index. Returns ``primitive`` unchanged when nothing claims
        ``poly``."""
        if primitive.net_index != NO_NET or poly is None or poly.is_empty:
            return primitive
        data = layer_index.get(primitive.layer_id)
        if data is None:
            return primitive
        try:
            cand = data["tree"].query(poly)
        except Exception:
            return primitive
        shapes = data["shapes"]
        for j in cand:
            try:
                idx = int(j)
            except Exception:
                continue
            net_idx = component_net.get((primitive.layer_id, idx))
            if net_idx is None:
                continue
            try:
                if shapes[idx].intersects(poly):
                    return dataclasses.replace(
                        primitive, net_index=net_idx)
            except Exception:
                continue
        return primitive

    def _maybe(prim):
        """Retag a NO_NET primitive on a rename layer using the cached
        polygon - never rebuilds the polygon, never iterates matches."""
        if prim.net_index != NO_NET or prim.layer_id not in rename_layers:
            return prim
        poly = prim_poly_cache.get(id(prim))
        if poly is None:
            return prim
        return _retag_from_polygon(prim, poly)

    new_tracks = tuple(_maybe(t) for t in extracted.tracks)
    new_arcs = tuple(_maybe(a) for a in extracted.arcs)
    new_regions = tuple(_maybe(r) for r in extracted.regions)
    new_sbr = tuple(_maybe(r) for r in extracted.shape_based_regions)
    new_fills = tuple(_maybe(f) for f in extracted.fills)
    timings["primitive retag"] = time.monotonic() - t0

    # Vias and through-hole pads also start out NO_NET on a Gerber-sourced
    # project (Gerber + Excellon carry no net info). Retag any whose
    # ``center`` lies inside a renamed component on a layer the via/pad
    # spans. Without this, the via-coupling network in build_problem
    # drops these terminals and multi-layer rails stay disconnected. On
    # Altium-sourced projects vias arrive pre-tagged so this loop is a
    # no-op.
    t0 = time.monotonic()

    def _retag_point_centred(span_layers: list[int], centre):
        """Find a renamed component on one of ``span_layers`` whose
        polygon contains ``centre``. Returns the rename's ``net_idx`` or
        ``None``. STRtree-prefiltered via the per-layer component tree."""
        for lid in span_layers:
            if lid not in rename_layers:
                continue
            idx = _component_for(lid, centre)
            if idx is None:
                continue
            net_idx = component_net.get((lid, idx))
            if net_idx is not None:
                return net_idx
        return None

    def _retag_via(v):
        if v.net_index != NO_NET:
            return v
        v_layers = _bridge_layers_for_via(v)
        if not any(lid in rename_layers for lid in v_layers):
            return v
        net_idx = _retag_point_centred(
            v_layers, _sg.Point(float(v.center.x), float(v.center.y)))
        if net_idx is None:
            return v
        return dataclasses.replace(v, net_index=net_idx)

    def _retag_pad(p):
        if p.net_index != NO_NET:
            return p
        p_layers = _bridge_layers_for_pad(p)
        if not any(lid in rename_layers for lid in p_layers):
            return p
        net_idx = _retag_point_centred(
            p_layers, _sg.Point(float(p.center.x), float(p.center.y)))
        if net_idx is None:
            return p
        return dataclasses.replace(p, net_index=net_idx)

    new_vias = tuple(_retag_via(v) for v in extracted.vias)
    new_pads = tuple(_retag_pad(p) for p in extracted.pads)
    timings["via/pad retag"] = time.monotonic() - t0

    loaded.extracted = dataclasses.replace(
        extracted,
        nets=tuple(nets),
        tracks=new_tracks,
        arcs=new_arcs,
        regions=new_regions,
        shape_based_regions=new_sbr,
        fills=new_fills,
        vias=new_vias,
        pads=new_pads,
    )

    # If the loaded project cached its lazy unioned geometry, it's stale
    # now - drop the cache so the next access rebuilds against the
    # renamed primitives.
    loaded.__dict__.pop("geometry", None)

    total = time.monotonic() - t_total0
    log.info(
        "apply_copper_names: applied %d rename(s), %d warning(s), %.2fs "
        "(%s)",
        len(matches), len(warnings), total,
        ", ".join(f"{k}={v*1000:.0f}ms" for k, v in timings.items()),
    )
    return warnings

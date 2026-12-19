"""Test boards for plane connection styles (issue #64), built from the
Sandbox example at test time so no binary fixture is committed.

The Sandbox board has two internal planes: L2 (layer 39, P1V_PLANE_TEST) and
L3 (layer 40, GND), with 22 through pads on GND. Each board built here adds a
4x4 array of GND stitching vias and makes the PlaneConnect rules say "Relief
for pads, Direct for vias", in one of two ways:

* ``"advanced"`` - one rule whose PAD and VIA settings blocks differ, as
  Altium's Advanced connect style saves it (``PAD.PLANECONNECTSTYLE=Relief``,
  ``VIA.PLANECONNECTSTYLE=Direct``);
* ``"scoped"`` - the board's Relief rule (scope All) plus a higher-priority
  Direct rule scoped ``IsVia``.

``current`` decides the values Altium saves on each via and pad: True saves
them as Altium does after evaluating the rules (marked current), False as it
leaves them after a rule edit (zeroed and marked stale), so the rule decides.

:func:`make_all_cases_board` puts every case on one board instead: Direct
saved and stale, a Relief with its own values, NoConnect, a pad with its own
rule, and foreign-net antipads.

Run ``python tests/plane_connect_boards.py <folder>`` to write all five
boards for opening in Altium.
"""
from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SANDBOX_PCB = REPO_ROOT / "ExampleDesigns" / "Sandbox" / "Sandbox.PcbDoc"

GND_PLANE = 40
P1V_PLANE = 39
# Stitching-via array, mils: clear of the board's other copper.
VIA_ARRAY_MILS = tuple((2600.0 + 100.0 * i, 1800.0 + 100.0 * j)
                       for i in range(4) for j in range(4))
VIA_DIAMETER_MILS = 23.622
VIA_HOLE_MILS = 7.874

_RELIEF = {"RELIEFEXPANSION": "20mil", "RELIEFENTRIES": "4",
           "RELIEFCONDUCTORWIDTH": "10mil", "RELIEFAIRGAP": "10mil"}
_IU_10MIL = 100_000      # Altium internal units: 10 000 per mil


def _plane_connect_rule(name: str, priority: int, scope: str, unique_id: str,
                        fields: dict[str, str], index: int):
    from altium_monkey.altium_pcb_rule import AltiumPcbRule
    record = {
        "SELECTION": "FALSE", "LAYER": "TOP", "LOCKED": "FALSE",
        "POLYGONOUTLINE": "FALSE", "USERROUTED": "TRUE", "KEEPOUT": "FALSE",
        "UNIONINDEX": "0", "RULEKIND": "PlaneConnect", "NETSCOPE": "AnyNet",
        "LAYERKIND": "SameLayer", "SCOPE1EXPRESSION": scope,
        "SCOPE2EXPRESSION": "All", "NAME": name, "ENABLED": "TRUE",
        "PRIORITY": str(priority), "COMMENT": "", "UNIQUEID": unique_id,
        "DEFINEDBYLOGICALDOCUMENT": "FALSE", **fields,
    }
    return AltiumPcbRule.from_record(record, index=index)


def _set_saved_values(pcb, current: bool) -> None:
    """The plane values Altium saves on each via and through pad."""
    for v in pcb.vias:
        v.plane_connect_style = 2 if current else 0
        v.thermal_relief_airgap = _IU_10MIL
        v.thermal_relief_conductorcount = 4
        v.thermal_relief_conductorwidth = _IU_10MIL
        for i in (60, 61, 62, 63, 64):
            setattr(v, f"cache_valid_{i}", int(current))
    for p in pcb.pads:
        if not p.is_through_hole:
            continue
        p.plane_connection_style = 1 if current else 0
        p.cache_relief_air_gap = _IU_10MIL
        p.cache_relief_conductor_width = _IU_10MIL
        p.cache_relief_entries = 4
        for name in ("cache_plane_connection_valid", "cache_relief_air_gap_valid",
                     "cache_relief_conductor_width_valid",
                     "cache_relief_entries_valid"):
            setattr(p, name, int(current))


def make_board(path: Path, *, mode: str, current: bool) -> Path:
    """Write a Sandbox-derived PcbDoc to ``path`` (see the module notes)."""
    from altium_monkey.altium_pcbdoc import AltiumPcbDoc

    # Two saves: adding vias moves the document onto altium_monkey's authoring
    # builder, whose save keeps the loaded rule records and drops an added
    # one, so the rules are edited on a fresh load of the saved board.
    path.parent.mkdir(parents=True, exist_ok=True)
    pcb = AltiumPcbDoc.from_file(SANDBOX_PCB)
    for x, y in VIA_ARRAY_MILS:
        pcb.add_via(position_mils=(x, y), diameter_mils=VIA_DIAMETER_MILS,
                    hole_size_mils=VIA_HOLE_MILS, net="GND")
    pcb.save(path)

    pcb = AltiumPcbDoc.from_file(path)
    at = next(i for i, r in enumerate(pcb.rules) if r.rule_kind == "PlaneConnect")
    old = pcb.rules[at]
    if mode == "advanced":
        pcb.rules[at] = _plane_connect_rule(
            "PlaneConnect", 1, "All", old.unique_id, {
                "PLANECONNECTSTYLE": "Relief", **_RELIEF,
                "PAD.PLANECONNECTSTYLE": "Relief",
                **{f"PAD.{k}": v for k, v in _RELIEF.items()},
                "VIA.PLANECONNECTSTYLE": "Direct",
                **{f"VIA.{k}": v for k, v in _RELIEF.items()},
            }, old.index)
    elif mode == "scoped":
        pcb.rules[at] = _plane_connect_rule(
            "PlaneConnect", 2, "All", old.unique_id,
            {"PLANECONNECTSTYLE": "Relief", **_RELIEF}, old.index)
        pcb.rules.append(_plane_connect_rule(
            "PlaneConnect_Vias", 1, "IsVia", "PCVIASDC",
            {"PLANECONNECTSTYLE": "Direct", **_RELIEF}, len(pcb.rules)))
    else:
        raise ValueError(f"unknown mode {mode!r}")
    _set_saved_values(pcb, current)
    pcb.save(path)
    return path


# --- one board with every case -------------------------------------------------

# Rows of four GND vias, 100 mil apart, mils, each labelled on the top overlay
# to its right. ``expect`` is how each joins the GND plane (L3); on the
# P1V_PLANE_TEST plane (L2) every one is a foreign net and gets an antipad.
# All rows are GND: the board's bottom layer is one GND pour, so a via of
# another net would short to it (altium_monkey does not repour). The rows
# keep clear of the board's other-net copper.
ALL_CASES_ROWS = {
    "A": {"y": 1800.0, "net": "GND", "plane": GND_PLANE, "current": True,
          "expect": "direct", "label": "A GND vias DIRECT (VIA block), saved"},
    "B": {"y": 2000.0, "net": "GND", "plane": GND_PLANE, "current": False,
          "expect": "direct", "label": "B GND vias DIRECT (VIA block), stale"},
    "C": {"y": 2200.0, "net": "GND", "plane": GND_PLANE, "current": True,
          "expect": "relief", "label": "C GND vias RELIEF 2x12mil, 15mil gap"},
    "D": {"y": 1600.0, "net": "GND", "plane": GND_PLANE, "current": True,
          "expect": "noconnect", "label": "D GND vias NO CONNECT"},
}
ALL_CASES_X_MILS = (2600.0, 2700.0, 2800.0, 2900.0)
# Row F: the Sandbox GND through pad at (4331, 2205) mil, Direct by its own
# rule and saved stale; every other through pad stays Relief (PAD block).
PAD_F_MILS = (4331.0, 2205.0)
ROW_C_RELIEF = (15.0, 12.0, 2)        # air gap mil, conductor mil, spokes


def _region(y: float) -> str:
    return f"InRegion(2550, {y - 50:g}, 2950, {y + 50:g})"


def _rule_outcome(pcb, primitive):
    """``(style, air_gap_iu, conductor_iu, entries)`` the board's rules give a
    via or pad, as altium_monkey's Gerber-accurate plane film chooses them."""
    from altium_monkey.fab.view import pcb_fab_view as fv

    net, component, _ = fv._source_relationships(primitive, pcb, None)
    choice = fv._hole_plane_rule_choice(pcb, primitive, (net, component), {})
    if choice.connect is None:
        return 0, _IU_10MIL, _IU_10MIL, 4
    s = fv._plane_connect_settings(choice.connect, primitive)
    style = {"noconnect": 0, "relief": 1, "direct": 2}[
        fv._plane_connect_style(s["connect_style"])]

    def iu(text: str) -> int:
        return round(float(text.lower().removesuffix("mil")) * 10_000)
    return (style, iu(s["relief_air_gap"]), iu(s["relief_conductor_width"]),
            int(s["relief_entries"] or 4))


def make_all_cases_board(path: Path) -> Path:
    """One Sandbox-derived PcbDoc holding every plane connection case, row by
    row (:data:`ALL_CASES_ROWS`, row F the pad at :data:`PAD_F_MILS`).

    Rules, highest priority first: row F's pad Direct; row C's vias Relief
    with their own values; row D's vias NoConnect; then the board's rule in
    Advanced style, Relief for pads and Direct for vias. Every via and through
    pad saves the values those rules give it, marked current, except row B's
    vias and row F's pad, saved stale so FYPA must choose their rule."""
    from altium_monkey.altium_pcbdoc import AltiumPcbDoc

    path.parent.mkdir(parents=True, exist_ok=True)
    pcb = AltiumPcbDoc.from_file(SANDBOX_PCB)
    for row in ALL_CASES_ROWS.values():
        for x in ALL_CASES_X_MILS:
            pcb.add_via(position_mils=(x, row["y"]), diameter_mils=VIA_DIAMETER_MILS,
                        hole_size_mils=VIA_HOLE_MILS, net=row["net"])
        pcb.add_text(text=row["label"], position_mils=(3000.0, row["y"] - 15.0),
                     height_mils=30.0)
    pcb.add_text(text="F GND pad DIRECT (IsPad rule), stale",
                 position_mils=(PAD_F_MILS[0] + 60.0, PAD_F_MILS[1] - 15.0),
                 height_mils=30.0)
    pcb.save(path)

    pcb = AltiumPcbDoc.from_file(path)
    at = next(i for i, r in enumerate(pcb.rules) if r.rule_kind == "PlaneConnect")
    old = pcb.rules[at]
    ag, cw, n = ROW_C_RELIEF
    pcb.rules[at] = _plane_connect_rule(
        "PlaneConnect", 4, "All", old.unique_id, {
            "PLANECONNECTSTYLE": "Relief", **_RELIEF,
            "PAD.PLANECONNECTSTYLE": "Relief",
            **{f"PAD.{k}": v for k, v in _RELIEF.items()},
            "VIA.PLANECONNECTSTYLE": "Direct",
            **{f"VIA.{k}": v for k, v in _RELIEF.items()},
        }, old.index)
    x, y = PAD_F_MILS
    for name, prio, scope, uid, fields in (
            ("PlaneConnect_PadF", 1,
             f"IsPad and InRegion({x - 50:g}, {y - 50:g}, {x + 50:g}, {y + 50:g})",
             "PCPADFDC", {"PLANECONNECTSTYLE": "Direct", **_RELIEF}),
            ("PlaneConnect_RowC", 2, f"IsVia and {_region(ALL_CASES_ROWS['C']['y'])}",
             "PCROWCRL", {"PLANECONNECTSTYLE": "Relief", "RELIEFEXPANSION": "20mil",
                          "RELIEFENTRIES": str(n), "RELIEFCONDUCTORWIDTH": f"{cw:g}mil",
                          "RELIEFAIRGAP": f"{ag:g}mil"}),
            ("PlaneConnect_RowD", 3, f"IsVia and {_region(ALL_CASES_ROWS['D']['y'])}",
             "PCROWDNC", {"PLANECONNECTSTYLE": "NoConnect", **_RELIEF})):
        pcb.rules.append(_plane_connect_rule(name, prio, scope, uid, fields,
                                             len(pcb.rules)))

    stale_vias = {(x, row["y"]) for row in ALL_CASES_ROWS.values()
                  if not row["current"] for x in ALL_CASES_X_MILS}
    for v in pcb.vias:
        style, gap, width, entries = _rule_outcome(pcb, v)
        current = (round(v.x_mils), round(v.y_mils)) not in stale_vias
        v.plane_connect_style = style if current else 0
        v.thermal_relief_airgap = gap
        v.thermal_relief_conductorcount = entries
        v.thermal_relief_conductorwidth = width
        for i in (60, 61, 62, 63, 64):
            setattr(v, f"cache_valid_{i}", int(current))
    for p in pcb.pads:
        if not p.is_through_hole:
            continue
        style, gap, width, entries = _rule_outcome(pcb, p)
        current = (round(p.x_mils), round(p.y_mils)) != PAD_F_MILS
        p.plane_connection_style = style if current else 0
        p.cache_relief_air_gap = gap
        p.cache_relief_conductor_width = width
        p.cache_relief_entries = entries
        for name in ("cache_plane_connection_valid", "cache_relief_air_gap_valid",
                     "cache_relief_conductor_width_valid",
                     "cache_relief_entries_valid"):
            setattr(p, name, int(current))
    pcb.save(path)
    return path


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    out = Path(argv[1])
    for mode in ("advanced", "scoped"):
        for current in (True, False):
            name = f"PlaneConnect_{mode}_{'saved' if current else 'stale'}.PcbDoc"
            print(make_board(out / name, mode=mode, current=current))
    print(make_all_cases_board(out / "PlaneConnect_all_cases.PcbDoc"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

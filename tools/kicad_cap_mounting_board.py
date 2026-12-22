"""Write the ``ExampleDesigns/KiCad_CapMounting`` example: one capacitor
mounted five ways, and a trace into a component's pad.

The board is for checking FYPA's AC side against answers from outside it.

    VDD / GND      five 0402 capacitors in an arc of 8 mm radius round the
                   load U1, over one plane pair. Each repeats the pads, vias
                   and traces of a case of ``studies/fasthenry_cases.py``:
                   C1 ``in_pad_0.2``, C2 ``end_0.2``, C3 ``side_0.2``,
                   C4 ``double_0.2``, C5 ``long_0.2``
    LEAD_PAD       a 0.3 mm trace into a component's pad, the copper of
                   ``lead_w0.3_cu35_fillet`` in ``studies/elmer_cases.py``,
                   on a net of its own and clear of the planes

``studies/cap_board_cases.py`` solves the capacitors again in FastHenry with
this board's own planes, holes and copper thickness, and holds the answers
printed on the board.

Run it with KiCad 9's own Python, which fills the zones and writes the file:

    "C:\\Program Files\\KiCad\\9.0\\bin\\python.exe" tools/kicad_cap_mounting_board.py [folder]

It overwrites the board, the schematic and the project in the folder. Every
run writes the same bytes. The dimensions are written out here, because
KiCad's Python cannot import the studies; ``tests/test_kicad_cap_mounting.py``
checks them against both.
"""
from __future__ import annotations

import json
import math
import sys
import uuid
from pathlib import Path

# Only KiCad's own Python has it.
import pcbnew  # ty: ignore[unresolved-import]

NAME = "KiCad_CapMounting"
LIBRARY = "CapMounting"
FOLDER = Path(__file__).resolve().parent.parent / "ExampleDesigns" / NAME
TITLE = "FYPA example: one capacitor mounted five ways"
COMMENT = "The answers are from FastHenry and Elmer, not from FYPA. See README.md"

COPPER = 0.035                                 # mm, all four layers
DIELECTRICS = ((0.2, "prepreg"), (0.1, "core"), (1.1, "prepreg"))
DRILL, VIA_PAD, CLEARANCE = 0.3, 0.5, 0.2
F, VDD_LAYER, GND_LAYER, B = (pcbnew.F_Cu, pcbnew.In1_Cu, pcbnew.In2_Cu,
                              pcbnew.B_Cu)

# Everything is in KiCad's mm (Y down).
BOARD_AT, BOARD_SIZE = (100.0, 60.0), (100.0, 60.0)
PLANES = (100.5, 60.5, 176.5, 119.5)           # both, left top right bottom
LOAD_AT = (138.0, 98.0)                        # U1's VDD via
LOAD_PITCH, LOAD_PAD = 1.0, 0.6
RING_R = 8.0
SOURCE_AT, SOURCE_PITCH, SOURCE_PAD = (107.0, 112.0), 3.0, (2.0, 2.0)
PAD, GAP = 0.5, 0.5                            # the 0402's pads
PAD_X = GAP / 2 + PAD / 2
# designator, value, angle round U1 (counter-clockwise from the right),
# via (+/- x, y...) from the part's centre, trace width
CAPS = [
    ("C1", 180.0, PAD_X, (0.0,), 0.0),
    ("C2", 135.0, 1.25, (0.0,), 0.5),
    ("C3", 90.0, PAD_X, (0.65,), 0.5),
    ("C4", 45.0, PAD_X, (-0.65, 0.65), 0.5),
    ("C5", 0.0, 1.75, (0.0,), 0.2),
]
# The pad's edge where the trace comes in, and the trace, which runs in from
# the source's pad on the left.
LEAD_AT, LEAD_RUN, LEAD_W, LEAD_PAD, LEAD_END = (188.0, 90.0), 2.0, 0.3, (1.5, 0.6), 0.5
NETS = ("VDD", "GND", "LEAD_PAD")

# Text, the left end of its baseline, height. Lower left is where FYPA begins
# a text whatever its justification, so the board says the same in both.
TEXTS = [
    ("ONE 0402, MOUNTED FIVE WAYS", 104.0, 66.5, 1.8),
    ("Mounting + plane inductance to U1, part's own ESL left out", 104.0, 69.5, 1.0),
    ("The answers are FastHenry's. How to compare: README.md", 104.0, 71.5, 1.0),
    ("C1  VIAS IN THE PADS", 110.0, 96.5, 1.0),
    ("@C1@", 110.0, 98.5, 1.0),
    ("C2  OFF THE PAD ENDS", 111.0, 87.5, 1.0),
    ("@C2@", 111.0, 89.5, 1.0),
    ("C3  BESIDE THE PADS", 130.0, 83.0, 1.0),
    ("@C3@", 130.0, 85.0, 1.0),
    ("C4  BOTH SIDES", 147.5, 88.0, 1.0),
    ("@C4@", 147.5, 90.0, 1.0),
    ("C5  LONG THIN TRACE", 149.5, 97.5, 1.0),
    ("@C5@", 149.5, 99.5, 1.0),
    ("U1  LOAD", 140.0, 100.5, 1.0),
    ("J1  SOURCE 1 V", 104.0, 116.0, 1.0),
    ("LEAD_PAD, 1 A", 179.5, 82.0, 1.2),
    ("Elmer (3D):", 179.5, 94.0, 1.0),
    ("@LEAD@", 179.5, 96.0, 1.0),
    ("FYPA reads", 179.5, 99.0, 1.0),
    ("7 % low here:", 179.5, 101.0, 1.0),
    ("a known limit", 179.5, 103.0, 1.0),
]
ANSWERS = {"C1": "0.29 nH", "C2": "0.65 nH", "C3": "0.43 nH", "C4": "0.26 nH",
           "C5": "1.11 nH", "LEAD": "3.47 mV"}

# designator, symbol, value, footprint, pin 1's net, pin 2's, PDN fields
PARTS = [
    ("J1", "TwoPin", "SOURCE_1V", "PAD_2x2mm", "VDD", "GND",
     {"PDN_ROLE": "SOURCE", "PDN_V": "1", "PDN_P_NET": "VDD", "PDN_N_NET": "GND"}),
    ("U1", "TwoPin", "LOAD", "PAD_0.6x0.6mm", "VDD", "GND",
     {"PDN_ROLE": "SINK", "PDN_I": "0.5", "PDN_P_NET": "VDD", "PDN_N_NET": "GND"}),
    *((ref, "C", "100nF", "C_0402_1005Metric", "VDD", "GND", {})
      for ref, *_ in CAPS),
    ("J2", "OnePin", "TRACE_END", "PAD_0.5x0.3mm", "LEAD_PAD", None,
     {"PDN_ROLE": "SOURCE", "PDN_V": "1", "PDN_NET": "LEAD_PAD"}),
    ("U2", "OnePin", "LEAD", "PAD_1.5x0.6mm", "LEAD_PAD", None,
     {"PDN_ROLE": "SINK", "PDN_I": "1", "PDN_NET": "LEAD_PAD"}),
]


def uid(what: str) -> str:
    """The same identifier for the same thing on every run."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"fypa/{NAME}/{what}"))


def write_text(path: Path, text: str) -> None:
    """With the line endings KiCad on Windows gives the board."""
    path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))


# --------------------------------------------------------------------- board

def at(x: float, y: float) -> pcbnew.VECTOR2I:
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


def rules(board) -> None:
    """The project's clearances. KiCad's Python does not read them from the
    project, and would fill the zones with its own default round each hole."""
    settings = board.GetDesignSettings()
    settings.m_MinClearance = pcbnew.FromMM(CLEARANCE)
    settings.m_HoleClearance = pcbnew.FromMM(CLEARANCE)


def zone(board, net, layer, points) -> None:
    z = pcbnew.ZONE(board)
    z.SetLayer(layer)
    z.SetNet(net)
    outline = z.Outline()
    outline.NewOutline()
    for x, y in points:
        outline.Append(at(x, y))
    z.SetLocalClearance(pcbnew.FromMM(CLEARANCE))
    z.SetMinThickness(pcbnew.FromMM(0.1))
    z.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
    z.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_NEVER)
    board.Add(z)


def via(board, net, x: float, y: float) -> None:
    """No pad on the plane it passes, so the hole there is the drill plus the
    clearance: 0.7 mm across, as in the study."""
    v = pcbnew.PCB_VIA(board)
    v.SetPosition(at(x, y))
    v.SetDrill(pcbnew.FromMM(DRILL))
    v.SetWidth(pcbnew.FromMM(VIA_PAD))
    v.SetRemoveUnconnected(True)
    v.SetKeepStartEnd(True)
    v.SetNet(net)
    board.Add(v)


def track(board, net, a, b, width: float) -> None:
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(at(*a))
    t.SetEnd(at(*b))
    t.SetWidth(pcbnew.FromMM(width))
    t.SetLayer(F)
    t.SetNet(net)
    board.Add(t)


def part(board, nets, ref: str, centre, pads, angle: float = 0.0) -> None:
    """A part on Top. Each pad is (number, x, y, width, height), in the
    part's own frame, which is turned by ``angle`` about ``centre``."""
    _, _, value, footprint, net1, net2, fields = next(p for p in PARTS if p[0] == ref)
    fp = pcbnew.FOOTPRINT(board)
    fp.SetFPID(pcbnew.LIB_ID(LIBRARY, footprint))
    fp.SetReference(ref)
    fp.SetValue(value)
    fp.SetAttributes(pcbnew.FP_SMD)
    fp.SetPosition(at(*centre))
    fp.SetLayer(F)
    fp.SetOrientation(pcbnew.EDA_ANGLE(angle, pcbnew.DEGREES_T))
    fp.SetPath(pcbnew.KIID_PATH("/" + uid(f"symbol {ref}")))
    fp.SetSheetname("/")
    fp.SetSheetfile(f"{NAME}.kicad_sch")
    for number, x, y, w, h in pads:
        p = pcbnew.PAD(fp)
        p.SetNumber(number)
        p.SetPinFunction("" if ref[0] == "C" else {"1": "P", "2": "N"}[number])
        p.SetPinType("passive")
        p.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        p.SetShape(pcbnew.PAD_SHAPE_RECT)
        p.SetSize(at(w, h))
        p.SetPosition(at(*place(centre, angle, x, y)))
        p.SetOrientation(pcbnew.EDA_ANGLE(angle, pcbnew.DEGREES_T))
        layers = pcbnew.LSET()
        for layer in (F, pcbnew.F_Mask, pcbnew.F_Paste):
            layers.AddLayer(layer)
        p.SetLayerSet(layers)
        p.SetNet(nets[net1 if number == "1" else net2])
        fp.Add(p)
    for key, text in fields.items():
        fp.SetField(key, text)
    for item in fp.GetFields():
        item.SetVisible(False)
        item.SetPosition(at(*centre))
        item.SetLayer(pcbnew.F_Fab)
    board.Add(fp)


def place(centre, angle: float, x: float, y: float) -> tuple[float, float]:
    """A point of a part's own frame on the board. Angles are KiCad's,
    counter-clockwise on the screen, where Y runs down."""
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    return centre[0] + c * x + s * y, centre[1] - s * x + c * y


def capacitor(board, nets, ref, angle, via_x, via_y, trace) -> None:
    """Pad 2 (GND) faces U1 and pad 1 (VDD) faces away."""
    a = math.radians(angle)
    centre = (LOAD_AT[0] + RING_R * math.cos(a), LOAD_AT[1] - RING_R * math.sin(a))
    turn = (angle + 180.0) % 360.0
    part(board, nets, ref, centre,
         [("1", -PAD_X, 0.0, PAD, PAD), ("2", PAD_X, 0.0, PAD, PAD)], turn)
    for sign, net in ((-1, nets["VDD"]), (1, nets["GND"])):
        for y in via_y:
            spot = place(centre, turn, sign * via_x, y)
            via(board, net, *spot)
            if trace:
                track(board, net, place(centre, turn, sign * PAD_X, 0.0), spot, trace)


def build_board(path: Path) -> None:
    pcbnew.KIID.SeedGenerator(1)               # the same identifiers every run
    board = pcbnew.CreateEmptyBoard()
    board.SetCopperLayerCount(4)
    rules(board)
    board.GetDesignSettings().SetBoardThickness(
        pcbnew.FromMM(4 * COPPER + sum(d for d, _ in DIELECTRICS)))
    nets = {}
    for name in NETS:
        nets[name] = pcbnew.NETINFO_ITEM(board, name)
        board.Add(nets[name])

    edge = pcbnew.PCB_SHAPE(board)
    edge.SetShape(pcbnew.SHAPE_T_RECT)
    edge.SetStart(at(*BOARD_AT))
    edge.SetEnd(at(BOARD_AT[0] + BOARD_SIZE[0], BOARD_AT[1] + BOARD_SIZE[1]))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(pcbnew.FromMM(0.1))
    board.Add(edge)

    x0, y0, x1, y1 = PLANES
    outline = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    zone(board, nets["VDD"], VDD_LAYER, outline)
    zone(board, nets["GND"], GND_LAYER, outline)

    for cap in CAPS:
        capacitor(board, nets, *cap)

    # U1: a via in each pad, GND straight below VDD.
    x, y = LOAD_AT
    part(board, nets, "U1", LOAD_AT,
         [("1", 0.0, 0.0, LOAD_PAD, LOAD_PAD), ("2", 0.0, LOAD_PITCH, LOAD_PAD, LOAD_PAD)])
    via(board, nets["VDD"], x, y)
    via(board, nets["GND"], x, y + LOAD_PITCH)

    # J1: two vias in each pad.
    x, y = SOURCE_AT
    half = SOURCE_PITCH / 2
    part(board, nets, "J1", SOURCE_AT, [("1", -half, 0.0, *SOURCE_PAD),
                                        ("2", half, 0.0, *SOURCE_PAD)])
    for dy in (-0.5, 0.5):
        via(board, nets["VDD"], x - half, y + dy)
        via(board, nets["GND"], x + half, y + dy)

    # The trace into a pad. The source's pad begins where Elmer's trace ends.
    x, y = LEAD_AT
    start, middle = x - LEAD_RUN - LEAD_END / 2, x + LEAD_PAD[0] / 2
    part(board, nets, "J2", (start, y), [("1", 0.0, 0.0, LEAD_END, LEAD_W)])
    part(board, nets, "U2", (middle, y), [("1", 0.0, 0.0, *LEAD_PAD)])
    track(board, nets["LEAD_PAD"], (start, y), (middle, y), LEAD_W)

    for text, tx, ty, height in TEXTS:
        t = pcbnew.PCB_TEXT(board)
        t.SetText(ANSWERS.get(text.strip("@"), text))
        t.SetPosition(at(tx, ty))
        t.SetHorizJustify(pcbnew.GR_TEXT_H_ALIGN_LEFT)
        t.SetVertJustify(pcbnew.GR_TEXT_V_ALIGN_BOTTOM)
        t.SetLayer(pcbnew.F_SilkS)
        t.SetTextSize(at(height, height))
        t.SetTextThickness(pcbnew.FromMM(0.15 * height))
        board.Add(t)

    title = board.GetTitleBlock()
    title.SetTitle(TITLE)
    title.SetComment(0, COMMENT)
    pcbnew.SaveBoard(str(path), board)

    # The stackup is not in KiCad's Python: write it, then let KiCad read the
    # file, fill the zones and save it in its own words. (Filling the zones of
    # a board that has not been saved crashes KiCad's Python.)
    rows = []
    for k, name in enumerate(("F.Cu", "In1.Cu", "In2.Cu", "B.Cu")):
        rows.append(f'(layer "{name}" (type "copper") (thickness {COPPER}))')
        if k < len(DIELECTRICS):
            thick, kind = DIELECTRICS[k]
            rows.append(f'(layer "dielectric {k + 1}" (type "{kind}") (thickness {thick})'
                        ' (material "FR4") (epsilon_r 4.3) (loss_tangent 0.02))')
    stackup = """(setup
  (stackup
   (layer "F.SilkS" (type "Top Silk Screen"))
   (layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))
   {}
   (layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))
   (layer "B.SilkS" (type "Bottom Silk Screen"))
   (copper_finish "None")
   (dielectric_constraints no))""".format("\n   ".join(rows))
    text = path.read_text(encoding="utf-8")
    path.write_bytes(text.replace("(setup", stackup, 1).encode("utf-8"))
    board = pcbnew.LoadBoard(str(path))
    rules(board)
    if not pcbnew.ZONE_FILLER(board).Fill(board.Zones()):
        raise RuntimeError("KiCad did not fill the zones")
    pcbnew.SaveBoard(str(path), board)


# ----------------------------------------------------------------- schematic

EFFECTS = "(effects (font (size 1.27 1.27)){})"
SHOWN, HIDDEN = EFFECTS.format(""), EFFECTS.format(" (hide yes)")


def symbol(name: str, letter: str, what: str, body: str, pins) -> str:
    """One library symbol. Each pin is (number, name, x, angle, length)."""
    drawn = "\n".join(
        f"""				(pin passive line (at {x:g} 0 {angle}) (length {length:g})
					(name "{label}" {SHOWN}) (number "{number}" {SHOWN}))"""
        for number, label, x, angle, length in pins)
    return f"""		(symbol "{LIBRARY}:{name}"
			(pin_names (offset 1.016){' (hide yes)' if letter == 'C' else ''})
			(exclude_from_sim no)
			(in_bom yes)
			(on_board yes)
			(property "Reference" "{letter}" (at 0 5.08 0) {SHOWN})
			(property "Value" "{name}" (at 0 2.54 0) {SHOWN})
			(property "Footprint" "" (at 0 0 0) {HIDDEN})
			(property "Datasheet" "" (at 0 0 0) {HIDDEN})
			(property "Description" "{what}" (at 0 0 0) {HIDDEN})
			(symbol "{name}_0_1"
{body}
			)
			(symbol "{name}_1_1"
{drawn}
			)
			(embedded_fonts no)
		)"""


def box(x: float, y: float) -> str:
    return (f"				(rectangle (start {-x:g} {y:g}) (end {x:g} {-y:g})\n"
            "					(stroke (width 0.254) (type default)) (fill (type background)))")


PLATES = "\n".join(
    f"				(polyline (pts (xy {x:g} -2.032) (xy {x:g} 2.032))\n"
    "					(stroke (width 0.508) (type default)) (fill (type none)))"
    for x in (-0.762, 0.762))
SYMBOLS = [
    symbol("TwoPin", "J", "A source or a load between two nets", box(5.08, 1.905),
           [("1", "P", -7.62, 0, 2.54), ("2", "N", 7.62, 180, 2.54)]),
    symbol("C", "C", "Capacitor", PLATES,
           [("1", "", -7.62, 0, 6.858), ("2", "", 7.62, 180, 6.858)]),
    symbol("OnePin", "J", "A source or a load on one net", box(5.08, 1.905),
           [("1", "P", -7.62, 0, 2.54)]),
]
# Where each part sits on the sheet.
SHEET = {"J1": (60.96, 50.8), "U1": (60.96, 86.36), "J2": (60.96, 129.54),
         "U2": (60.96, 160.02),
         **{f"C{k + 1}": (152.4, 45.72 + 20.32 * k) for k in range(5)}}
NOTES = [
    ("The supply and the load of the plane pair.", 45.72, 33.02),
    ("The same capacitor, mounted five ways, 8 mm from U1.\\n"
     "C1 vias in the pads, C2 off the pad ends, C3 beside the pads,\\n"
     "C4 on both sides of each pad, C5 on a long thin trace.", 132.08, 33.02),
    ("A trace into a component's pad, on its own.", 45.72, 114.3),
]


def build_schematic(path: Path) -> None:
    root = uid("sheet")
    out = [f"""(kicad_sch
	(version 20250114)
	(generator "eeschema")
	(generator_version "9.0")
	(uuid "{root}")
	(paper "A4")
	(title_block
		(title "{TITLE}")
		(comment 1 "{COMMENT}")
	)
	(lib_symbols"""]
    out += SYMBOLS
    out.append("	)")
    for text, x, y in NOTES:
        out.append(f"""	(text "{text}"
		(exclude_from_sim no)
		(at {x:g} {y:g} 0)
		(effects (font (size 1.524 1.524)) (justify left bottom))
		(uuid "{uid(f'note {text}')}")
	)""")
    for ref, lib, value, footprint, net1, net2, pdn in PARTS:
        x, y = SHEET[ref]
        fields = {"Reference": ref, "Value": value, "Footprint": f"{LIBRARY}:{footprint}",
                  "Datasheet": "", "Description": "", **pdn}
        props = []
        for k, (key, text) in enumerate(fields.items()):
            show = key in ("Reference", "Value") or key.startswith("PDN_")
            dy = {"Reference": -5.588, "Value": -3.302}.get(key, 4.318 + 1.905 * (k - 5))
            name = " (show_name yes)" if key.startswith("PDN_") else ""
            props.append(f'		(property "{key}" "{text}" (at {x:g} {y + dy:g} 0)'
                         f'{name} {SHOWN if show else HIDDEN})')
        pins = [("1", net1, -7.62)] + ([("2", net2, 7.62)] if net2 else [])
        numbers = "\n".join(f"""		(pin "{n}" (uuid "{uid(f'pin {ref}.{n}')}"))"""
                            for n, _net, _dx in pins)
        out.append(f"""	(symbol
		(lib_id "{LIBRARY}:{lib}")
		(at {x:g} {y:g} 0)
		(unit 1)
		(exclude_from_sim no)
		(in_bom yes)
		(on_board yes)
		(dnp no)
		(uuid "{uid(f'symbol {ref}')}")
{chr(10).join(props)}
{numbers}
		(instances
			(project "{NAME}"
				(path "/{root}" (reference "{ref}") (unit 1))
			)
		)
	)""")
        for n, net, dx in pins:
            left = dx < 0
            out.append(f"""	(global_label "{net}"
		(shape passive)
		(at {x + dx:g} {y:g} {180 if left else 0})
		(effects (font (size 1.27 1.27)) (justify {'right' if left else 'left'}))
		(uuid "{uid(f'label {ref}.{n}')}")
	)""")
    out.append("""	(sheet_instances
		(path "/" (page "1"))
	)
	(embedded_fonts no)
)
""")
    write_text(path, "\n".join(out))


def build_project(path: Path) -> None:
    """Rules, and two checks turned off on each side: the parts are drawn by
    this script, so there is no library for KiCad to compare them with."""
    project = {
        "board": {"design_settings": {
            "defaults": {},
            "rule_severities": {"lib_footprint_issues": "ignore",
                                "lib_footprint_mismatch": "ignore"},
            "rules": {"min_clearance": CLEARANCE, "min_hole_clearance": CLEARANCE,
                      "min_track_width": 0.2, "min_via_diameter": VIA_PAD,
                      "min_through_hole_diameter": DRILL,
                      "min_via_annular_width": 0.1, "min_copper_edge_clearance": 0.5},
        }},
        "erc": {"rule_severities": {"lib_symbol_issues": "ignore",
                                    "footprint_link_issues": "ignore"}},
        "meta": {"filename": path.name, "version": 3},
        "net_settings": {"classes": [{
            "name": "Default", "clearance": CLEARANCE, "track_width": LEAD_W,
            "via_diameter": VIA_PAD, "via_drill": DRILL}], "meta": {"version": 4}},
        "sheets": [[uid("sheet"), "Root"]],
    }
    write_text(path, json.dumps(project, indent=2) + "\n")


def main() -> None:
    folder = Path(sys.argv[1]) if len(sys.argv) > 1 else FOLDER
    folder.mkdir(parents=True, exist_ok=True)
    build_project(folder / f"{NAME}.kicad_pro")
    build_schematic(folder / f"{NAME}.kicad_sch")
    build_board(folder / f"{NAME}.kicad_pcb")
    # Saving a board can write its project too: put ours back.
    build_project(folder / f"{NAME}.kicad_pro")
    (folder / f"{NAME}.kicad_prl").unlink(missing_ok=True)


if __name__ == "__main__":
    main()

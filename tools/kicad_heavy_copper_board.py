"""Write the ``ExampleDesigns/KiCad_HeavyCopper`` example: vias in 2 oz copper.

The board shows where FYPA's via model is weakest. It draws two of the
cases of ``studies/elmer_cases.py``, and one more for contrast, as a real
KiCad project, so FYPA's figures on it can be put beside the answers of
Elmer (3D finite elements) stored in ``studies/elmer_reference.json``:

    VIA_ARRAY      A: 5 x 5 vias at a 1 mm pitch between two round planes,
                   fed at the rim of one and collected at the rim of the
                   other (``array5x5_planes_cu70_diel0.2``)
    VIA_LADDER     B: eight vias along two overlapping strips fed at
                   opposite ends (``ladder_cu70_diel0.2``)
    LAYER_CHANGE   C: one via between two 0.3 mm traces, which FYPA gets
                   right in the same copper (``layer_change_w0.3_cu70_diel0.2``)

Elmer holds a whole face of copper at one voltage: the rim of each plane, or
the end of a strip or trace. The board does the same with pads. A pad is one
voltage in FYPA, so a pad that begins where Elmer's copper ends puts that
edge at one voltage. The rim is a ring of 128 rectangular pads, all numbered
1, each with its inner edge on one side of the 128-sided polygon that Elmer
was given. (One ring-shaped custom pad would not do: FYPA connects a custom
pad at its anchor only.)

Run it with KiCad 9's own Python, which fills the zones and writes the file:

    "C:\\Program Files\\KiCad\\9.0\\bin\\python.exe" tools/kicad_heavy_copper_board.py [folder]

It overwrites the board, the schematic and the project in the folder. Every
run writes the same bytes. The dimensions are written out here, because
KiCad's Python cannot import the study; ``tests/test_kicad_heavy_copper.py``
checks them against it.
"""
from __future__ import annotations

import json
import math
import sys
import uuid
from pathlib import Path

# Only KiCad's own Python has it.
import pcbnew  # ty: ignore[unresolved-import]

NAME = "KiCad_HeavyCopper"
FOLDER = Path(__file__).resolve().parent.parent / "ExampleDesigns" / NAME

COPPER, DIELECTRIC = 0.070, 0.2                # mm
DRILL, VIA_PAD, CLEARANCE = 0.3, 0.6, 0.2
F, B = pcbnew.F_Cu, pcbnew.B_Cu

# Board corner and size, and where each structure sits, in KiCad's mm (Y down).
BOARD_AT, BOARD_SIZE = (100.0, 80.0), (64.0, 44.0)
ARRAY_AT, ARRAY_N, ARRAY_PITCH = (113.0, 105.0), 5, 1.0
RIM_R, RIM_WIDTH, RIM_SIDES = 8.0, 0.5, 128
LADDER_AT = (129.0, 97.5)                      # top left corner of the upper strip
LADDER_N, LADDER_PITCH, LADDER_W, LADDER_LEAD, LADDER_PAD = 8, 2.5, 1.0, 5.0, 1.0
CHANGE_AT, CHANGE_RUN, CHANGE_W, CHANGE_PAD = (131.5, 113.0), 2.0, 0.3, 0.5

# designator, net, side, role, amps or volts, value
PARTS = [
    ("J1", "VIA_ARRAY", F, "SOURCE", "1", "RIM_TOP"),
    ("J2", "VIA_ARRAY", B, "SINK", "10", "RIM_BOTTOM"),
    ("J3", "VIA_LADDER", F, "SOURCE", "1", "END_TOP"),
    ("J4", "VIA_LADDER", B, "SINK", "10", "END_BOTTOM"),
    ("J5", "LAYER_CHANGE", F, "SOURCE", "1", "END_TOP"),
    ("J6", "LAYER_CHANGE", B, "SINK", "1", "END_BOTTOM"),
]
NETS = ("VIA_ARRAY", "VIA_LADDER", "LAYER_CHANGE")

# Text, the left end of its baseline, height. Lower left is where FYPA begins
# a text whatever its justification, so the board says the same in both.
TEXTS = [
    ("2 OZ COPPER: FYPA'S WEAK CASE", 103.0, 84.2, 1.8),
    ("A known limit of the via model, not a bug. See README.md", 103.0, 87.0, 1.0),
    ("70 um copper, 0.2 mm dielectric, 0.3 mm drills", 103.0, 89.0, 1.0),
    ("A  VIA_ARRAY, 10 A", 104.5, 94.0, 1.2),
    ("3D answer: 1.03 mV", 104.5, 116.5, 1.0),
    ("corner via 0.780 A", 104.5, 118.5, 1.0),
    ("centre via 0.078 A", 104.5, 120.5, 1.0),
    ("B  VIA_LADDER, 10 A", 129.0, 94.0, 1.2),
    ("3D answer: 41.7 mV", 129.0, 101.0, 1.0),
    ("end via 4.41 A", 129.0, 103.0, 1.0),
    ("C  LAYER_CHANGE, 1 A", 129.0, 109.0, 1.2),
    ("3D answer: 3.24 mV", 129.0, 116.0, 1.0),
    ("FYPA is right on this one", 129.0, 118.0, 1.0),
]


def uid(what: str) -> str:
    """The same identifier for the same thing on every run."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"fypa/{NAME}/{what}"))


def write_text(path: Path, text: str) -> None:
    """With the line endings KiCad on Windows gives the board."""
    path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))


def directives(role: str, amount: str, net: str) -> dict[str, str]:
    """The part's PDN fields. One net and an ideal return, so the drop is
    the structure's own. PDN_PIN_R ties the pads of the sink together as
    closely as FYPA ties a source's: one voltage round the whole rim."""
    if role == "SOURCE":
        return {"PDN_ROLE": role, "PDN_V": amount, "PDN_NET": net}
    return {"PDN_ROLE": role, "PDN_I": amount, "PDN_NET": net, "PDN_PIN_R": "0.000001"}


# --------------------------------------------------------------------- board

def at(x: float, y: float) -> pcbnew.VECTOR2I:
    return pcbnew.VECTOR2I(pcbnew.FromMM(x), pcbnew.FromMM(y))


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


def rectangle(x0: float, y0: float, x1: float, y1: float):
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def via(board, net, x: float, y: float) -> None:
    v = pcbnew.PCB_VIA(board)
    v.SetPosition(at(x, y))
    v.SetDrill(pcbnew.FromMM(DRILL))
    v.SetWidth(pcbnew.FromMM(VIA_PAD))
    v.SetNet(net)
    board.Add(v)


def track(board, net, layer, a, b, width: float) -> None:
    t = pcbnew.PCB_TRACK(board)
    t.SetStart(at(*a))
    t.SetEnd(at(*b))
    t.SetWidth(pcbnew.FromMM(width))
    t.SetLayer(layer)
    t.SetNet(net)
    board.Add(t)


def terminal(board, net, part, centre, pads) -> None:
    """A part whose pads are all number 1. Each pad is (x, y, width, height,
    angle in degrees), about the part's centre."""
    ref, net_name, side, role, amount, value = part
    fp = pcbnew.FOOTPRINT(board)
    fp.SetFPID(pcbnew.LIB_ID("HeavyCopper", value))
    fp.SetReference(ref)
    fp.SetValue(value)
    fp.SetAttributes(pcbnew.FP_SMD | pcbnew.FP_EXCLUDE_FROM_BOM
                     | pcbnew.FP_EXCLUDE_FROM_POS_FILES)
    fp.SetPosition(at(*centre))
    fp.SetLayer(side)
    fp.SetPath(pcbnew.KIID_PATH("/" + uid(f"symbol {ref}")))
    fp.SetSheetname("/")
    fp.SetSheetfile(f"{NAME}.kicad_sch")
    for x, y, w, h, angle in pads:
        p = pcbnew.PAD(fp)
        p.SetNumber("1")
        p.SetPinFunction("T")
        p.SetPinType("passive")
        p.SetAttribute(pcbnew.PAD_ATTRIB_SMD)
        p.SetShape(pcbnew.PAD_SHAPE_RECT)
        p.SetSize(at(w, h))
        p.SetPosition(at(centre[0] + x, centre[1] + y))
        p.SetOrientation(pcbnew.EDA_ANGLE(angle, pcbnew.DEGREES_T))
        layers = pcbnew.LSET()
        layers.AddLayer(side)
        layers.AddLayer(pcbnew.F_Mask if side == F else pcbnew.B_Mask)
        p.SetLayerSet(layers)
        p.SetNet(net)
        fp.Add(p)
    for key, text in directives(role, amount, net_name).items():
        fp.SetField(key, text)
    for item in fp.GetFields():
        item.SetVisible(False)
        item.SetPosition(at(*centre))
        item.SetLayer(pcbnew.F_Fab if side == F else pcbnew.B_Fab)
    board.Add(fp)


def rim_vertex(sides: int, radius: float) -> float:
    """The corner radius of the polygon with a circle's area."""
    a = 2 * math.pi / sides
    return radius * math.sqrt(a / math.sin(a))


def rim_pads():
    a = 2 * math.pi / RIM_SIDES
    corner = rim_vertex(RIM_SIDES, RIM_R)
    side, middle = 2 * corner * math.sin(a / 2), corner * math.cos(a / 2) + RIM_WIDTH / 2
    return [(middle * math.cos((k + 0.5) * a), middle * math.sin((k + 0.5) * a),
             RIM_WIDTH, side, -math.degrees((k + 0.5) * a)) for k in range(RIM_SIDES)]


def build_board(path: Path) -> None:
    pcbnew.KIID.SeedGenerator(1)               # the same identifiers every run
    board = pcbnew.CreateEmptyBoard()
    board.SetCopperLayerCount(2)
    board.GetDesignSettings().SetBoardThickness(pcbnew.FromMM(2 * COPPER + DIELECTRIC))
    nets = {}
    for name in NETS:
        nets[name] = pcbnew.NETINFO_ITEM(board, name)
        board.Add(nets[name])
    parts = {p[0]: p for p in PARTS}

    edge = pcbnew.PCB_SHAPE(board)
    edge.SetShape(pcbnew.SHAPE_T_RECT)
    edge.SetStart(at(*BOARD_AT))
    edge.SetEnd(at(BOARD_AT[0] + BOARD_SIZE[0], BOARD_AT[1] + BOARD_SIZE[1]))
    edge.SetLayer(pcbnew.Edge_Cuts)
    edge.SetWidth(pcbnew.FromMM(0.1))
    board.Add(edge)

    # A: the planes reach to the outside of the ring of pads.
    net, (cx, cy) = nets["VIA_ARRAY"], ARRAY_AT
    r = RIM_R + RIM_WIDTH
    disc = [(cx + r * math.cos(2 * math.pi * k / 256),
             cy + r * math.sin(2 * math.pi * k / 256)) for k in range(256)]
    zone(board, net, F, disc)
    zone(board, net, B, disc)
    half = (ARRAY_N - 1) / 2
    for j in range(ARRAY_N):
        for i in range(ARRAY_N):
            via(board, net, cx + (i - half) * ARRAY_PITCH, cy + (j - half) * ARRAY_PITCH)
    terminal(board, net, parts["J1"], ARRAY_AT, rim_pads())
    terminal(board, net, parts["J2"], ARRAY_AT, rim_pads())

    # B: the upper strip on Top, fed at its left end, and the lower one on
    # Bottom, collected at its right end.
    net, (x0, y0) = nets["VIA_LADDER"], LADDER_AT
    last = LADDER_LEAD + (LADDER_N - 1) * LADDER_PITCH
    total, mid = last + LADDER_LEAD, y0 + LADDER_W / 2
    zone(board, net, F, rectangle(x0, y0, x0 + last + LADDER_PITCH, y0 + LADDER_W))
    zone(board, net, B, rectangle(x0 + LADDER_LEAD - LADDER_PITCH, y0,
                                  x0 + total, y0 + LADDER_W))
    for k in range(LADDER_N):
        via(board, net, x0 + LADDER_LEAD + k * LADDER_PITCH, mid)
    pad = [(0.0, 0.0, LADDER_PAD, LADDER_W, 0.0)]
    terminal(board, net, parts["J3"], (x0 + LADDER_PAD / 2, mid), pad)
    terminal(board, net, parts["J4"], (x0 + total - LADDER_PAD / 2, mid), pad)

    # C: a trace on Top from the left, a via, a trace on Bottom to the right.
    net, (cx, cy) = nets["LAYER_CHANGE"], CHANGE_AT
    reach = CHANGE_RUN + CHANGE_PAD / 2
    track(board, net, F, (cx - reach, cy), (cx, cy), CHANGE_W)
    track(board, net, B, (cx, cy), (cx + reach, cy), CHANGE_W)
    via(board, net, cx, cy)
    pad = [(0.0, 0.0, CHANGE_PAD, CHANGE_W, 0.0)]
    terminal(board, net, parts["J5"], (cx - reach, cy), pad)
    terminal(board, net, parts["J6"], (cx + reach, cy), pad)

    for text, x, y, height in TEXTS:
        t = pcbnew.PCB_TEXT(board)
        t.SetText(text)
        t.SetPosition(at(x, y))
        t.SetHorizJustify(pcbnew.GR_TEXT_H_ALIGN_LEFT)
        t.SetVertJustify(pcbnew.GR_TEXT_V_ALIGN_BOTTOM)
        t.SetLayer(pcbnew.F_SilkS)
        t.SetTextSize(at(height, height))
        t.SetTextThickness(pcbnew.FromMM(0.15 * height))
        board.Add(t)

    title = board.GetTitleBlock()
    title.SetTitle("FYPA example: vias in 2 oz copper")
    title.SetComment(0, "A known limit of FYPA's via model, not a bug. See README.md")
    pcbnew.SaveBoard(str(path), board)

    # The stackup is not in KiCad's Python: write it, then let KiCad read the
    # file, fill the zones and save it in its own words. (Filling the zones of
    # a board that has not been saved crashes KiCad's Python.)
    text = path.read_text(encoding="utf-8")
    stackup = f"""(setup
  (stackup
   (layer "F.SilkS" (type "Top Silk Screen"))
   (layer "F.Mask" (type "Top Solder Mask") (thickness 0.01))
   (layer "F.Cu" (type "copper") (thickness {COPPER}))
   (layer "dielectric 1" (type "core") (thickness {DIELECTRIC}) (material "FR4")
    (epsilon_r 4.5) (loss_tangent 0.02))
   (layer "B.Cu" (type "copper") (thickness {COPPER}))
   (layer "B.Mask" (type "Bottom Solder Mask") (thickness 0.01))
   (layer "B.SilkS" (type "Bottom Silk Screen"))
   (copper_finish "None")
   (dielectric_constraints no))"""
    path.write_bytes(text.replace("(setup", stackup, 1).encode("utf-8"))
    board = pcbnew.LoadBoard(str(path))
    if not pcbnew.ZONE_FILLER(board).Fill(board.Zones()):
        raise RuntimeError("KiCad did not fill the zones")
    pcbnew.SaveBoard(str(path), board)


# ----------------------------------------------------------------- schematic

def build_schematic(path: Path) -> None:
    root = uid("sheet")
    effects = "(effects (font (size 1.27 1.27)){})"
    hidden = effects.format(" (hide yes)")
    shown = effects.format("")
    out = [f"""(kicad_sch
	(version 20250114)
	(generator "eeschema")
	(generator_version "9.0")
	(uuid "{root}")
	(paper "A4")
	(title_block
		(title "FYPA example: vias in 2 oz copper")
		(comment 1 "A known limit of FYPA's via model, not a bug. See README.md")
	)
	(lib_symbols
		(symbol "HeavyCopper:Terminal"
			(pin_names (offset 1.016))
			(exclude_from_sim no)
			(in_bom no)
			(on_board yes)
			(property "Reference" "J" (at 0 5.08 0) {shown})
			(property "Value" "Terminal" (at 0 2.54 0) {shown})
			(property "Footprint" "" (at 0 0 0) {hidden})
			(property "Datasheet" "" (at 0 0 0) {hidden})
			(property "Description" "A source or a load on one net" (at 0 0 0) {hidden})
			(symbol "Terminal_0_1"
				(rectangle (start -5.08 1.27) (end 2.54 -1.27)
					(stroke (width 0.254) (type default)) (fill (type background)))
			)
			(symbol "Terminal_1_1"
				(pin passive line (at 5.08 0 180) (length 2.54)
					(name "T" {shown}) (number "1" {shown}))
			)
			(embedded_fonts no)
		)
	)"""]
    notes = {
        "VIA_ARRAY": "A: 5 x 5 vias between two round planes,\\nin at the rim of one and out at the rim of the other.",
        "VIA_LADDER": "B: eight vias along two overlapping strips,\\nfed at opposite ends.",
        "LAYER_CHANGE": "C: one via between two narrow traces.\\nFYPA is right on this one.",
    }
    for row, net in enumerate(NETS):
        y = 50.8 + 40.64 * row
        out.append(f"""	(text "{notes[net]}"
		(exclude_from_sim no)
		(at 50.8 {y - 15.24:g} 0)
		(effects (font (size 1.524 1.524)) (justify left bottom))
		(uuid "{uid(f'note {net}')}")
	)""")
        for ref, part_net, _side, role, amount, value in PARTS:
            if part_net != net:
                continue
            right = role == "SINK"
            x = 116.84 if right else 60.96
            tip = x - 5.08 if right else x + 5.08
            fields = {"Reference": ref, "Value": value,
                      "Footprint": f"HeavyCopper:{value}", "Datasheet": "",
                      "Description": "", **directives(role, amount, net)}
            props = []
            for k, (key, text) in enumerate(fields.items()):
                show = key in ("Reference", "Value") or key.startswith("PDN_")
                dy = {"Reference": -5.08, "Value": -2.54}.get(key, 3.81 + 1.905 * (k - 5))
                name = " (show_name yes)" if key.startswith("PDN_") else ""
                props.append(f'		(property "{key}" "{text}" (at {x:g} {y + dy:g} 0)'
                             f'{name} {shown if show else hidden})')
            # Turned about for the sink, so that both face the net's label.
            out.append(f"""	(symbol
		(lib_id "HeavyCopper:Terminal")
		(at {x:g} {y:g} {180 if right else 0})
		(unit 1)
		(exclude_from_sim no)
		(in_bom no)
		(on_board yes)
		(dnp no)
		(uuid "{uid(f'symbol {ref}')}")
{chr(10).join(props)}
		(pin "1" (uuid "{uid(f'pin {ref}')}"))
		(instances
			(project "{NAME}"
				(path "/{root}" (reference "{ref}") (unit 1))
			)
		)
	)
	(global_label "{net}"
		(shape passive)
		(at {tip:g} {y:g} {180 if right else 0})
		(effects (font (size 1.27 1.27)) (justify {'right' if right else 'left'}))
		(uuid "{uid(f'label {ref}')}")
	)""")
    out.append("""	(sheet_instances
		(path "/" (page "1"))
	)
	(embedded_fonts no)
)
""")
    write_text(path, "\n".join(out))


def build_project(path: Path) -> None:
    """Rules, and two checks turned off: the parts are drawn by this script,
    so there is no library for KiCad to compare them with."""
    project = {
        "board": {"design_settings": {
            "defaults": {},
            "rule_severities": {"lib_footprint_issues": "ignore",
                                "lib_footprint_mismatch": "ignore"},
            "rules": {"min_clearance": CLEARANCE, "min_track_width": 0.2,
                      "min_via_diameter": 0.5, "min_through_hole_diameter": 0.3,
                      "min_via_annular_width": 0.13, "min_copper_edge_clearance": 0.5},
        }},
        "erc": {"rule_severities": {"lib_symbol_issues": "ignore",
                                    "footprint_link_issues": "ignore"}},
        "meta": {"filename": path.name, "version": 3},
        "net_settings": {"classes": [{
            "name": "Default", "clearance": CLEARANCE, "track_width": CHANGE_W,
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

# KiCad_HeavyCopper: where FYPA is weakest

This board shows a known limit of FYPA, on purpose. It is not a bug in the
board, and not a fault you need to report. **FYPA is least accurate on vias
that stand close together in heavy copper on a thin dielectric**, and here
are two such structures, with the right answers beside them. A third
structure, in the same copper, is one that FYPA gets right.

Two layers, 64 x 44 mm: 70 µm (2 oz) copper on both, 0.2 mm of dielectric
between them, plated through vias of 0.3 mm drill with 25 µm of plating.

Open `KiCad_HeavyCopper.kicad_pro` (or the `.kicad_pcb`) in FYPA and press
**Run**. The sources and loads come with the design. Every FYPA figure below
is from that solve at the default settings (Standard quality). The same
figures come out of the command line:

```sh
uv run FYPA.py check ExampleDesigns/KiCad_HeavyCopper/KiCad_HeavyCopper.kicad_pcb
```

## In short

| | Busiest via | Quietest via | Drop |
|---|---|---|---|
| A, 5 x 5 array | 3.5 % low | 22 % high | 1.0 % high |
| B, ladder of eight | 1.9 % low | 49 % high | 1.3 % low |
| C, one via in a narrow trace | right | - | right |
| A again, in 1 oz copper | 0.1 % low | 1.6 % high | 0.1 % high |

The busiest via is the one that decides whether there are enough vias, and
**it reads low, which is the unsafe side**. In copper like this, allow 5 % on
it. The large percentages are on vias that carry very little: in amps, no via
here is out by more than 0.9 % of the current through its structure.

## The reference

The right answers are from **Elmer FEM 26.1**, a finite element program from
CSC, Finland (elmerfem.org), which solves the copper as a solid: sheets with
thickness, holes with plated walls. It shares nothing with FYPA. Its answers
are stored in
[studies/elmer_reference.json](../../studies/elmer_reference.json), solved on
three meshes each; the last refinement moved no figure used here by more than
0.2 %.

The copper on this board is the copper Elmer was given, to the nanometre
KiCad works in, apart from the two rounded details listed at the end.
[tests/test_kicad_heavy_copper.py](../../tests/test_kicad_heavy_copper.py)
checks that, and every figure on this page.

Elmer's cases hold a whole edge of copper at one voltage. The board does that
with pads, because FYPA holds each component pad at one voltage. That is
why the array has a **ring of 128 small pads round the rim of each plane**:
their inner edges are the rim. All of them are pin 1 of one part. It is a
test fixture, not a layout to copy.

## Where to look

Coordinates are in mm as FYPA shows them. KiCad's Y runs down the page, so
KiCad shows the same Y without the minus sign.

- **Via currents.** The **Vias** tab, *Rail* set to the structure's net.
  Column *|I| max (A)*. X and Y say which via it is.
- **Drop.** The **Nodes** tab, the row of the structure's load: *Drop (V)*,
  in volts and with a minus sign. All the pads of a ring read the
  same. Or on the Board tab, Mode **Voltage**, hover over the source's pad and
  then the load's.
- **The notes on the board.** Board tab, *Board Features*, the eye beside
  **Overlay**. They give Elmer's answers, so you can compare on the spot.

Each net has a 1 V source and an ideal return, so the drop is the structure's
own.

FYPA will warn that two vias are over their current limit, and its report says
**FAIL**. That is expected: the ladder's two end vias carry 4.3 A each, and
FYPA's default limit is 1 A per via. It has nothing to do with accuracy.

## A. `VIA_ARRAY`: 25 vias between two planes

Two round planes of 8 mm radius, one on each layer, joined by 5 x 5 vias at a
1 mm pitch centred on (113, -105). 10 A goes in all round the rim of the top
plane (J1) and comes out all round the rim of the bottom one (J2). The
current arrives from outside, so the outer vias take most of it.

Elmer's case: `array5x5_planes_cu70_diel0.2`.

| Figure | Where | Elmer | FYPA | Error |
|---|---|---|---|---|
| Drop, rim to rim | J2 | 1.027 mV | 1.037 mV | +1.0 % |
| Corner vias (4) | (111, -103) | 0.7802 A | 0.7531 A | -3.5 % |
| Beside a corner (8) | (112, -103) | 0.4822 A | 0.4779 A | -0.9 % |
| Middle of a side (4) | (113, -103) | 0.4239 A | 0.4205 A | -0.8 % |
| Inner corners (4) | (112, -104) | 0.1824 A | 0.2001 A | +9.7 % |
| Beside the centre (4) | (113, -104) | 0.1297 A | 0.1470 A | +13.4 % |
| Centre via | (113, -105) | 0.0777 A | 0.0945 A | +21.6 % |

## B. `VIA_LADDER`: eight vias along two strips

A 1 mm strip on Top from J3 at (129.5, -98) and a 1 mm strip on Bottom to J4
at (156, -98), overlapping, with eight vias at a 2.5 mm pitch along the
overlap. 10 A goes in at the left and out at the right. The two end vias
carry nearly all of it.

Elmer's case: `ladder_cu70_diel0.2`.

| Figure | Where | Elmer | FYPA | Error |
|---|---|---|---|---|
| Drop, pad to pad | J4 | 41.689 mV | 41.156 mV | -1.3 % |
| End vias (2) | (134, -98), (151.5, -98) | 4.4116 A | 4.3276 A | -1.9 % |
| Second from each end (2) | (136.5, -98), (149, -98) | 0.5192 A | 0.5820 A | +12.1 % |
| Third from each end (2) | (139, -98), (146.5, -98) | 0.0612 A | 0.0784 A | +28.2 % |
| Middle two (2) | (141.5, -98), (144, -98) | 0.0080 A | 0.0119 A | +48.6 % |

## C. `LAYER_CHANGE`: one via, and no error

A 0.3 mm trace on Top from J5, one via at (131.5, -113), a 0.3 mm trace on
Bottom to J6; 2 mm from the via to each pad. 1 A. Same copper, same via, and
FYPA is right: the via stands alone, and most of the drop is in the traces.

Elmer's case: `layer_change_w0.3_cu70_diel0.2`.

| Figure | Where | Elmer | FYPA | Error |
|---|---|---|---|---|
| Drop, pad to pad | J6 | 3.239 mV | 3.239 mV | 0.0 % |

## Why

FYPA treats each copper layer as a sheet with no thickness, and a via as a
resistor between two sheets. Two things are left out, and both grow with the
thickness of the copper:

- **The hole is not cut out of the sheet.** In the real board current has to
  go round each hole. In FYPA it goes straight across, so it reaches the
  inner vias too easily.
- **The barrel is counted half a layer too long at each end.** FYPA measures
  it from the middle of one layer to the middle of the other, 0.27 mm here,
  where only the 0.2 mm between the layers carries the whole current.

Both make the vias look more alike than they are, so the busy ones read low
and the quiet ones high. A finer mesh does not help: it is the model, not the
mesh.

## In 1 oz copper it is much better

In ordinary 35 µm copper both effects are half the size, and the copper
itself resists twice as much, so they matter less. Against Elmer the busiest
via of every array tried in 1 oz is within 0.4 %, and every via within 2 %.

Try it here: **Properties > Board > Stackup**, set both copper layers to
35 µm, and press **Run**. Structure A is then Elmer's case
`array5x5_planes_cu35_diel0.2`:

| Figure | Where | Elmer | FYPA | Error |
|---|---|---|---|---|
| Drop, rim to rim | J2 | 1.943 mV | 1.946 mV | +0.1 % |
| Corner vias | (111, -103) | 0.8775 A | 0.8769 A | -0.1 % |
| Centre via | (113, -105) | 0.0355 A | 0.0360 A | +1.6 % |

There is no Elmer answer for B or C in 1 oz on this 0.2 mm dielectric, so do
not compare those with the tables above.

## Small print

- FYPA's figures need its default copper conductivity (5.95 × 10⁷ S/m at
  20 °C) and through-via plating (25 µm), under **Properties > Board**. KiCad
  stores neither.
- The vias are tented, as KiCad does by default. FYPA still takes them as
  hollow. If you set **Conductive via fill** to fill every via, they become
  solid and the comparison no longer holds.
- KiCad rounds the free corners of the ladder's strips by 0.05 mm, where no
  current flows, and FYPA draws the layer change's round via pads with
  straight sides, 2 µm inside the circle.
- The drop of structure A is quoted elsewhere as 2.4 % high
  ([Validation](../../docs/validation.md#copper-that-is-truly-three-dimensional-against-elmer)).
  That is the same model built in code, where the default mesh follows the
  rim less closely; with a 0.075 mm mesh it is down to 1.2 %. The via currents
  are the same in both.
- The loads carry `PDN_PIN_R` = 1 µΩ, which ties the pads of a ring together,
  as the edge in Elmer's case is.
- The board was written by
  [tools/kicad_heavy_copper_board.py](../../tools/kicad_heavy_copper_board.py)
  and passes KiCad's design rule check in versions 9.0.6 and 10.0.9. Its parts
  have no library, so two library checks are turned off in the project.

More on this limit: known limit 12 in
[docs/validation.md](../../docs/validation.md#known-limits).

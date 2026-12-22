# Sandbox: test structures you can check by hand

The Sandbox is a small four-layer Altium project whose copper is a set of
simple test structures. Each structure is its own net, fed by a 1 V source
at one end and loaded by a 1 A sink at the other, so **the drop in
millivolts is the resistance in milliohms**, and a hand calculation can be
put beside FYPA's number.

Open `Sandbox.PrjPcb` in FYPA and press **Run** (it solves in a few
seconds). Every FYPA figure below is from that solve at the default
settings (Standard quality). The same figures come out of the command line:

```sh
uv run FYPA.py check ExampleDesigns/Sandbox/Sandbox.PrjPcb
```

## What you need for the hand calculations

| Quantity | Value | Where it comes from |
|---|---|---|
| Top and Bottom copper | 35.56 µm | The board's stackup (Properties > Board > Stackup) |
| Copper conductivity | 5.95 × 10⁷ S/m (1.68 µΩ·cm), 20 °C | Properties > Board > Copper and via plating |
| Sheet resistance `Rs` of Top and Bottom | 0.47263 mΩ per square | `1 / (σ t)` |
| Via plating (through) | 25 µm | Properties > Board > Copper and via plating |
| Source and sink pads | 0.5 mm round | The footprints |

Coordinates below are in mm as FYPA shows them in the status bar.

## How to read FYPA's numbers

- **Drop in a structure's own copper.** Board tab, Mode **Voltage**. Hover
  over the source pad, then the sink pad; the difference is the drop.
- **Drop in the design report.** The report (and `check`) gives each load's
  *drop* from the 1 V setpoint, which **includes the return path**: most
  structures return through the GND copper (the L3 plane and the Bottom
  pour), which adds about 1.6 to 2.3 mV. The report also gives each layer's
  drop across the structure's own copper. The tables below give the
  structure's own drop.
- **Current density.** Mode **Current Density**, hover in the middle of the
  structure, away from the pads. The heatmap shows A/mm² of copper
  cross-section.
- **Via current.** The **Vias** tab, column *Current (A)*.

## The structures

### `P1V_1W100L`, `P1V_1W50L`, `P1V_1W10L`, `P1V_10W100L`: rectangular pours

Rectangular pours on Top. Each pad is centred on the pour's end edge
(source J1, J3, J5, J7 at x = 10; sink J2, J4, J6, J8 at the far end).

| Net | Size (W x L) | Squares `L/W` | `Rs · L / W` | FYPA | Difference |
|---|---|---|---|---|---|
| `P1V_1W100L` | 1 mm x 100 mm | 100 | 47.2630 mV | 47.1183 mV | -0.31 % |
| `P1V_1W50L` | 1 mm x 50 mm | 50 | 23.6315 mV | 23.4868 mV | -0.61 % |
| `P1V_1W10L` | 1 mm x 10 mm | 10 | 4.7263 mV | 4.5825 mV | -3.04 % |
| `P1V_10W100L` | 10 mm x 100 mm | 10 | 4.7263 mV | 5.2729 mV | +11.57 % |

`Rs · L / W` assumes the current crosses the full width all the way. At the
ends it does not: on a 1 mm pour the pad shorts out a little of the length
(reads low), and on the 10 mm pour the current has to spread out from a
0.5 mm pad and gather again (reads high). Both have a closed form: a round
pad of radius `a` centred on the end of a strip of width `W` adds
`(1/π) ln(W / 2πa)` squares at each end. With `a` = 0.25 mm that is
-0.144 squares per end on the 1 mm pours and +0.589 on the 10 mm pour:

| Net | `Rs (L/W + 2 · (1/π) ln(W/2πa))` | FYPA | Difference |
|---|---|---|---|
| `P1V_1W100L` | 47.1271 mV | 47.1183 mV | -0.02 % |
| `P1V_1W50L` | 23.4956 mV | 23.4868 mV | -0.04 % |
| `P1V_1W10L` | 4.5904 mV | 4.5825 mV | -0.17 % |
| `P1V_10W100L` | 5.2832 mV | 5.2729 mV | -0.19 % |

The simplest check of all needs no end correction: two pours of the same
width have the same ends, so their difference is pure sheet resistance.
`P1V_1W100L` minus `P1V_1W50L` is 50 squares, 23.6315 mV, and FYPA gives
47.1183 - 23.4868 = 23.6315 mV.

**Current density**, `J = I / (W t)`, in the middle of the pour:

| Net | `I / (W t)` | FYPA heatmap |
|---|---|---|
| 1 mm pours | 1 A / (1 mm x 0.03556 mm) = 28.12 A/mm² | 28.12 A/mm² |
| `P1V_10W100L` | 1 A / (10 mm x 0.03556 mm) = 2.812 A/mm² | 2.812 A/mm² |

Near the pads the density is higher (the current crowds into the pad); the
report's peak for these layers is taken there.

### `P1V_TRACE`: a 1 mm track

One track on Top, 1 mm wide, from (10, 20) to (40, 20), with a pad at each
end of its centre line (J11 source, J12 sink).

| Hand | FYPA | Difference |
|---|---|---|
| `Rs · L / W` = 0.47263 x 30 = 14.1789 mV | 14.0283 mV | -1.06 % |
| `J = I / (W t)` = 28.12 A/mm² | 28.12 A/mm² mid-track | 0.00 % |

The drop reads low for the same reason as the 1 mm pours: each pad is an
equipotential patch that shorts out part of the length. (The track's round
ends put the pad inside the copper rather than on an edge, so the pours'
end formula does not apply exactly.)

### `P1V_SINGLE_NET`: a 2 mm track with an ideal return

One track on Top, 2 mm wide, from (204, 46) to (216, 46); source J21,
sink J22. Its return is ideal (0 Ω), so the report's drop is the track's
drop alone.

| Hand | FYPA | Difference |
|---|---|---|
| `Rs · L / W` = 0.47263 x 6 = 2.8358 mV | 2.8472 mV | +0.40 % |
| `J = I / (W t)` = 14.06 A/mm² | 14.06 A/mm² mid-track | 0.00 % |

Here the 0.5 mm pad is small against the 2 mm width, so spreading from the
pad outweighs the shortening, and the drop reads a little high.

### `P1V_FILL`: a 4 mm fill

A rectangular fill on Top, 149 to 182 mm by 22 to 26 mm (4 mm wide), with
the source pad J17 at (150, 24), 1 mm in from one end, and the sink pad J18
at (180, 24), 2 mm in from the other.

| Hand | FYPA | Difference |
|---|---|---|
| `Rs · L / W` = 0.47263 x 30 / 4 = 3.5447 mV | 3.6769 mV | +3.73 % |
| with the spreading at each pad (below) = 3.6888 mV | 3.6769 mV | -0.32 % |
| `J = I / (W t)` = 7.030 A/mm² | 7.030 A/mm² mid-fill | 0.00 % |

The spreading term for a pad of radius `a` on the centre line of a strip of
width `W`, a distance `d` from the strip's end, by images in the strip's
edges and its end, is
`-(1/2π) [ln(2πa/W) + ln(2 sinh(2πd/W))] + d/W` squares: 0.1558 squares
for the source pad (`d` = 1 mm) and 0.1491 for the sink pad (`d` = 2 mm).

### `P1V_ARC`: a chain of four 0.254 mm arcs

Four arcs on Top, 0.254 mm wide, joined end to end from J9 at (10, 44) to
J10 at (40, 44). Their centre line is 53.15 mm long (radius times angle,
added over the four arcs: radii 4.929, 6.373, 6.768 and 6.704 mm).

| Hand | FYPA | Difference |
|---|---|---|
| `Rs · L / W` = 0.47263 x 53.146 / 0.254 = 98.8920 mV | 97.5761 mV | -1.33 % |
| `J = I / (W t)` = 110.7 A/mm² | 110.8 A/mm² mid-arc | +0.04 % |

The drop reads low mainly because each 0.5 mm pad is wider than the
0.254 mm track and shorts out about its own radius of it: taking 0.25 mm
off each end gives 97.9617 mV, 0.39 % above FYPA. For an arc this narrow
the curvature itself changes the resistance by under 0.1 %.

The report's peak current density for this net (136.5 A/mm²) sits at the
joint between two arcs, where the copper turns a corner. A corner has no
finite peak, so the highest triangle there depends on the mesh (219.7 A/mm²
at the default mesh). The report's figure is the mean over the hottest
0.05 mm² of copper, which measures the crowding at the joints and moves by
0.4 % when every element is halved (see
[Peak current density](../../docs/validation.md#peak-current-density)).
The load J10 also has a minimum voltage of 0.95 V set in the schematic, so
the report marks it as failing; that is the design's setting, not a solver
problem.

### `P1V_VIA`: down and back up through two vias

A 1 mm strip on Top from J19 at (150, 54) to a via at (159, 54); a 1 mm
strip on Bottom from that via to a second via at (171, 54); a 1 mm strip on
Top from there to J20 at (180, 54). Both vias have a 0.2 mm drill.

**Via current.** The vias are in series, so each carries the whole 1 A.
FYPA's Vias tab: **1.0000 A** for each.

**Via barrel.** The hop runs between the centres of Top and Bottom:
17.78 + 71.12 + 35.00 + 320.04 + 35.00 + 71.12 + 17.78 µm = 0.56784 mm (the
two inner layers count in full, though the via does not connect to them).
The plated wall is `π (r² - (r - t)²)` with `r` = 0.1 mm and `t` = 25 µm,
0.013744 mm². So `R_barrel = ρ L / A` = 0.69436 mΩ, and the Vias report
shows the same 0.6944 mV across each via at 1 A.

**Drop.** 9 + 12 + 9 = 30 squares of 1 mm strip between pad and via
centres, plus two barrels:

| Hand | FYPA | Difference |
|---|---|---|
| 0.47263 x 30 + 2 x 0.69436 = 15.5676 mV | 15.5385 mV | -0.19 % |
| `J = I / (W t)` = 28.12 A/mm² on both layers | 28.12 A/mm² on Top and on Bottom | 0.00 % |

The small difference is the end effects at the pads and the vias, which
this sum leaves out.

### `P1V_VIAS`: two pours on Top joined through Bottom

Three octagonal pours on Top and one on Bottom, with two vias (0.2 mm
drill) at (207, 19) and (213, 17). The source J23 drives only pin 1, at
(204, 21), on the lower-left Top pour; the sink J24 draws through both its
pins, (217, 21) on Top and the through-hole pin 2 at (217, 13). The return
is ideal.

**Via current.** The pour J23-1 sits on is joined to the rest only through
the via at (207, 19), so that via carries the whole 1 A. FYPA: **1.0000 A**.
The second via, at (213, 17), shares the current with sink pin 2's own
plated hole, so it has no simple figure; FYPA gives 0.4891 A.

**Drop.** No simple formula (irregular pours, two sink pins). FYPA:
2.6157 mV from J23-1 to J24-1.

### `P1V_REGION`: an irregular region

A ten-sided copper region on Top between J13 at (120, 20) and J14 at
(130, 20). No simple formula. FYPA: 1.3574 mV.

### `P1V_PLANE_TEST`: through the L2 plane

The internal layer L2 is a plane of this net covering the whole board but
the via strip along its top edge (see below). The
source J25 drives pin 1, at (237, 65) on Top, which reaches the
through-hole pin 2 at (229, 65) by an 8 mm track 0.254 mm wide; the current
crosses the board in the plane to J26's through-hole pin at (230, 6), and the
sink J26 draws through both of its pins. The return is ideal.

No simple formula: the plane is pierced by the other nets' holes, and the
0.5 mm pads at the ends of the 0.254 mm tracks are wider than the tracks.
FYPA: 22.65 mV from J25-1 to J26-1. Of that, 14.25 mV is in J25's track,
1.86 mV from J25 pin 2 to J26 pin 2 (1.60 mV of it across the plane) and
6.55 mV in J26's track. Most of the drop is in the narrow tracks, not the
plane.

### `P1V_MANUAL`

A 40 mm disc of copper (drawn as a full-circle arc 20 mm wide) with J15 and
J16 on it. Neither part has a source or sink, so this net is not solved.

## Validation structures

Four more structures sit on Top in the area marked VALIDATION, below
`P1V_10W100L`. They differ from the ones above in two ways. Each terminal
is a rectangular pad as wide as the copper it feeds, so the current enters
and leaves evenly across the width and no correction for a small pad is
needed. And each net is solved on its own, with an ideal return, so the
report's drop is the structure's drop alone. They were added with
[tools/sandbox_validation_structures.py](../../tools/sandbox_validation_structures.py);
they use surface-mount pads and Top copper only, so the planes, the Bottom
pour and every structure above are exactly as they were.

### `P1V_HATCH`: a hatched pour

A hatched polygon pour, 0.2 mm tracks on a 0.6 mm pitch, 8.0 mm long and
5.0 mm wide, between two solid ends 2 mm long: (50, 44) to (62, 49).
Source J27 and sink J28 are 0.5 x 5 mm pads over the outer 0.5 mm of each
solid end. There is no formula for a hatch, so the reference is FEMM, an
independent field solver, on the same copper: 4.8178 squares from edge to
edge, 4.6178 between the pads.

| Reference | FYPA | Difference |
|---|---|---|
| FEMM: 0.47263 x 4.6178 = 2.1825 mV | 2.1552 mV | -1.25 % |

A hatch is the hard case for a mesh: the current has to turn the inside
corner at every crossing. FYPA meshes copper this narrow five triangles
wide (52,000 triangles for this one small pour). Before it did, a hatch
like this read 12 % low.

### `P1V_NECK`: a neck-down

A strip 25 mm long and 10 mm wide, necked down to 2 mm for 5 mm in the
middle: (50, 30) to (75, 40), the neck from x = 60 to 65. Source J31 and
sink J32 are 0.5 x 10 mm pads at the two ends. FEMM gives 5.2851 squares
from edge to edge, 5.1851 between the pads. A hand estimate that adds the
three rectangles (1 + 2.5 + 1 squares, less the pads) gives 4.4, and is
17 % short because it leaves out the crowding into and out of the neck.

| Reference | FYPA | Difference |
|---|---|---|
| FEMM: 0.47263 x 5.1851 = 2.4506 mV | 2.4210 mV | -1.21 % |
| `J = I / (W t)` in the neck = 14.06 A/mm² | 14.06 A/mm² mid-neck | 0.00 % |

### `P1V_VDP`: a van der Pauw square

A 20 mm square, (88, 32) to (108, 52), with the source J33 in its lower
left corner and the sink J34 in its lower right. Van der Pauw's theorem
says the voltage between the other two corners is `Rs ln 2 / π` for a
square of any size. Hover over the two upper corners (marked D and C on
the board) in Voltage mode and take the difference.

| Hand | FYPA | Difference |
|---|---|---|
| `Rs ln 2 / π` = 0.47263 x 0.22064 = 0.10428 mV | 0.10416 mV | -0.11 % |

### `P1V_HOLE`: a round hole in a pour

A pour 60 mm long and 20 mm wide, (44, 7) to (104, 27), with a round 2 mm
hole at its centre, (74, 17). Source J29 and sink J30 are 1 x 20 mm pads
at the two ends. Far from the hole the current density is `J0 = I / (W t)`
= 1.4061 A/mm². The current that the hole turns aside crowds past its
sides: on the line across the flow through the hole's centre the density
is `1 + a²/y²` times `J0` at a distance `y` from the centre (`a` = 1 mm is
the hole's radius), which is twice `J0` at the hole's edge. Counting the
pour's two edges raises that to 2.017.

Hover in Current Density mode, straight above or below the hole:

| Distance from the hole's edge | Formula | FYPA (one triangle) | Difference |
|---|---|---|---|
| 0.06 mm | 1.911 x J0 = 2.687 A/mm² | 2.568 A/mm² | -4.4 % |
| 0.54 mm | 1.434 x J0 = 2.016 A/mm² | 1.906 A/mm² | -5.5 % |
| 1.00 mm | 1.260 x J0 = 1.771 A/mm² | 1.711 A/mm² | -3.4 % |
| 1.99 mm | 1.122 x J0 = 1.577 A/mm² | 1.560 A/mm² | -1.1 % |

FYPA gives one value per triangle, so within a triangle or two of the
hole a reading is the average over a triangle across which the true value
changes quickly; the formula is taken at the triangle's centre. The drop
from end to end is 1.3797 mV against 1.3781 mV by hand (`Rs` times 2.9
squares between the pads, plus 0.0158 for the hole): +0.12 %.

## Via structures

Three more structures sit in a second area marked VALIDATION, a 30 mm strip
along the top edge: the board was grown from 240 x 130 mm to 240 x 160 mm
for them, by the same tool. Each is its own net, solved on its own with an
ideal return, and runs from a source pad on Top to a sink pad on Bottom (a
part placed on the bottom side) through vias styled as `P1V_VIA`'s. They
repeat three cases that [docs/validation.md](../../docs/validation.md#via-current)
solves on boards built in code.

The internal planes do not reach the strip, so they and every structure
above are exactly as they were: a split line (a 40 mil track on each plane
layer) runs along the old top edge, and each plane's split plane covers the
old area only. FYPA, like Altium, puts no plane copper where no split plane
covers the board. The Bottom GND pour keeps its old outline.

**Reading a via's current.** The **Vias** tab lists every via with its net
and its current. To check one by hand, hover over the via in Voltage mode
on the Top layer and then on the Bottom layer: the difference divided by
the barrel's resistance is the current. The barrel is worked out as for
`P1V_VIA` above, over the same 0.56784 mm hop:

| Drill | Plated wall `π (r² - (r - t)²)` | `R_barrel = ρ L / A` |
|---|---|---|
| 0.2 mm | 0.013744 mm² | 0.69436 mΩ |
| 0.3 mm | 0.021598 mm² | 0.44187 mΩ |
| 0.5 mm | 0.037306 mm² | 0.25582 mΩ |

On this thin board a barrel is small beside the copper round it: most of a
via's resistance is the current spreading out of the hole on each layer.
The references below use two inputs from FYPA's own model, the barrel
resistance above and `Rs`; nothing else they share with FYPA.

### `P1V_VIA_RING`: six equal vias on a ring

Two discs of 8 mm radius centred on (25, 145), one on Top and one on
Bottom, joined by six 0.3 mm vias on a circle of 3 mm radius. The source
J35 is a 1 mm round pad at the centre on Top; the sink J36 is the same pad
at the centre on Bottom. By symmetry each via carries a sixth of the load.

| Reference | FYPA (Vias tab) | Difference |
|---|---|---|
| 1 A / 6 = 0.16667 A each | 0.16659 to 0.16675 A | -0.04 % to +0.05 % |

The spread is the mesh, which is not quite as symmetric as the copper. At
0.16667 A a via shows 0.0736 mV between Top and Bottom.

### `P1V_VIA_PAIR`: two unequal vias in parallel

Two discs of 10.5 mm radius centred on (65, 145), joined by a 0.2 mm via at
(62, 145) and a 0.5 mm via at (68, 145). The source J37 is a ring pad round
the rim of the Top disc, from 10 to 11 mm radius (an Altium custom pad: a
region with a round hole), and the sink J38 is the same ring on Bottom. So
the disc is held at one voltage at 10 mm, and the current divides between
the vias by each path's resistance: its barrel, plus the spreading into its
hole on both layers, less the help each via gets from the other. With the
rim held at one voltage, a disc has an exact answer for both (the method of
images, `_unequal_reference` in `fypa/validation/via_current.py`).

| Via | Barrels alone | Reference | FYPA (Vias tab) | Difference |
|---|---|---|---|---|
| 0.2 mm, at (62, 145) | 0.269 A | 0.35517 A | 0.35483 A | -0.10 % |
| 0.5 mm, at (68, 145) | 0.731 A | 0.64483 A | 0.64517 A | +0.05 % |

### `P1V_VIA_LADDER`: a ladder of eight vias

A 1 mm strip on Top from (95, 144.5) to (120, 145.5) and one on Bottom
from (97.5, 144.5) to (122.5, 145.5), overlapping between eight 0.3 mm vias
at x = 100, 102.5, ... 117.5 on y = 145. The source J39 is a 1 x 1 mm pad
at the left end of the Top strip, the sink J40 the same at the right end of
the Bottom strip. The current crosses mostly at the two ends of the overlap:
vias in the middle of a long overlap do little. Each rung is the barrel
plus the constriction into a hole in a strip on each layer, and the ladder
is a resistor network solved apart from FYPA (`_ladder_reference` in
`fypa/validation/via_current.py`).

| Vias, from the left | Reference | FYPA (Vias tab) | Difference |
|---|---|---|---|
| 1 and 8 | 0.42303 A | 0.42300 A | -0.01 % |
| 2 and 7 | 0.06513 A | 0.06515 A | +0.04 % |
| 3 and 6 | 0.01006 A | 0.01006 A | +0.01 % |
| 4 and 5 | 1.781 mA | 1.782 mA | +0.7 µA |

## Where to go next

- [Validation](../../docs/validation.md): every closed-form, published and
  independent comparison, with the limits.
- `FYPA.py validate` (or `FYPA.exe validate --output tables.md`) solves the
  validation cases on your own machine.
- [Check FYPA yourself in five minutes](../../docs/user-guide/12-check-fypa-yourself.md).

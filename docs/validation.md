# Validation

How FYPA's answers compare with answers known independently, with the
numbers, the sources, and the limits. Four kinds of evidence are kept apart
on this page, because they prove different things:

- **Closed form.** A small board whose answer follows from a formula. Shows
  the solver does the mathematics correctly.
- **Published value.** A figure from a paper, by other authors, for a
  dimensioned shape (or one measured plane). Shows the same, against a
  reference a reviewer will recognise.
- **Independent code.** A different program on the same problem: FEMM (a
  third-party finite element program) on one via in 3D and on shapes with
  no formula, Elmer (another, in full 3D) on via arrays, pads and heavy
  copper, Altium's own Gerber output for the copper geometry, and a
  separate 3D solve of one via. Shows where the copper and the
  sheet-per-layer model are right, and where they are not. For AC,
  FastHenry on inductance and scikit-rf on the lumped network.
- **Measurement.** A real board on the bench. This is what shows the *model*
  is right: that copper thickness, plating, capacitor models and the things
  FYPA leaves out add up to what a meter reads. None has been made yet.

Beside these, FYPA checks every solve of your own board for current and
power balance ([A self-check on every solve](#a-self-check-on-every-solve)).
That shows a solve agrees with itself. It does not show the mesh is fine
enough, which is what the mesh sensitivity tool in the same section is for.

"Default mesh" below always means FYPA's default solve setting (Standard
quality, triangles up to 0.6 mm, finer on narrow copper). A "fine mesh" is
named with its size.

## Check it yourself

Every figure on this page can be printed again. From a source checkout:

```sh
uv run python tools/validation_numbers.py
```

prints every table (the full tables, of which some rows are trimmed here).
With only the packaged program, run

```sh
FYPA.exe validate --output validation-tables.md
```

(or `FYPA.py validate` from a checkout, which prints to the console). It
solves the current density, via current and published-shape cases on your
own machine, each at the default mesh and a fine one, then one check for
each other feature (regulators, series parts, remote sense, electrothermal,
What-If, worst case), writes the same tables, and ends with a line such as
`161 checks, 0 outside their pass mark`. It takes about half a minute and
exits with status 1 if any figure is outside its pass mark. For a hand check on a real board in the app, see
[Check FYPA yourself in five minutes](user-guide/12-check-fypa-yourself.md)
and the [Sandbox README](../ExampleDesigns/Sandbox/README.md).

The same cases are asserted on every commit by the test suite:
[test_validation.py](../tests/test_validation.py),
[test_validation_current_density.py](../tests/test_validation_current_density.py),
[test_validation_via_current.py](../tests/test_validation_via_current.py),
[test_validation_shapes.py](../tests/test_validation_shapes.py),
[test_validation_geometry.py](../tests/test_validation_geometry.py),
[test_validation_sandbox_vias.py](../tests/test_validation_sandbox_vias.py),
[test_selfcheck.py](../tests/test_selfcheck.py),
[test_validation_coverage.py](../tests/test_validation_coverage.py),
[test_sandbox_test_structures.py](../tests/test_sandbox_test_structures.py),
[test_study_via_3d.py](../tests/test_study_via_3d.py),
[test_study_femm.py](../tests/test_study_femm.py),
[test_study_elmer.py](../tests/test_study_elmer.py),
[test_kicad_heavy_copper.py](../tests/test_kicad_heavy_copper.py),
[test_kicad_cap_mounting.py](../tests/test_kicad_cap_mounting.py),
[test_study_ac_references.py](../tests/test_study_ac_references.py) and
[test_acpdn_engine.py](../tests/test_acpdn_engine.py).

## Summary

The worst error in each cell that has evidence. "Not yet" means no
evidence of that kind exists.

| Result | Closed form | Published value | Independent code | Measurement |
|---|---|---|---|---|
| **Voltage drop** | 0.49 % at the default mesh on traces, bends, planes and vias. Two exceptions: two pads 1 mm apart, -2.30 % (-0.24 % at 0.15 mm), and the Motz point nearest the singular point, -4.01 % (-1.94 % at 0.15 mm) | Trefethen's polygons: 0.40 % at the default mesh, 0.26 % at 0.15 mm. van der Pauw: 0.00 % | FEMM, at the default mesh: via array -0.06 %, neck-down -1.30 %, thermal relief -1.40 % (-0.10 % and -0.66 % at 0.15 mm), hatched pour -1.07 % (it read 12.6 % low until the mesher learned to refine thin copper; see [Known limits](#known-limits)). Elmer, in 3D: via arrays within 2.5 %, ladders within 1.3 %, layer changes within 0.2 % (+3.0 % in 4 oz), current past a field of vias -1.4 to -6.2 %. Outside the 5 % mark: that last figure in 2 oz, and half to one square of copper missing at a component pad | Novak's measured plane (DesignCon 2000): -1.67 % at the default mesh, +0.41 % at 0.15 mm. No bench result of our own |
| **Current density** | At the default mesh, per triangle: 1.85 % in traces and far from features, 5.08 % within a few elements of a small pad, hole or corner. At 0.075 mm: 0.27 % and 2.27 %. A sharp inside corner has no finite value (see [Peak current density](#peak-current-density)) | Not yet | FEMM, at the default mesh: 0.00 % and -0.05 % in a neck, +0.06 % in a hatch track, -0.58 % and -2.80 % at two points in the wide part of a neck-down | Not yet |
| **Via current** | 0.14 % at the default mesh, 0.11 % at 0.15 mm, on four arrangements. On the Altium Sandbox: series vias 1.0000 A of 1 A; a ring of six, an unequal pair and a ladder of eight within 0.23 % (or 0.05 mA) | Not yet | FEMM: nine vias in a plane, each within 0.06 %; the four spokes of a thermal relief within 0.67 %. One via in 3D (FEMM, and a solver written for the study, which agree within 0.42 %): FYPA's model within 0.9 % for half- and one-ounce copper, 2 to 7 % high on heavy copper and microvias. Elmer, arrays and ladders in 3D: the busiest via within 0.4 % in 1 oz and 1.2 to 3.5 % low in 2 oz, middle vias high by up to 0.6 % of the total current | Not yet |
| **Geometry** | - | - | Altium's own Gerbers for the Sandbox, Top and Bottom: 0.0031 % of area, worst edge 1.8 µm. KiCad's own for the KiCad Sandbox: 0.0073 %, 0.5 µm | - |
| **Other features** | Regulators, series parts, diodes, remote sense, What-If, worst case and sensitivity: circuit identities to one part per million. Electrothermal rise +0.43 % | - | Worst case against solving every corner outright: 0.00 % | Not yet |
| **AC (plane pair)** | Resonances 0.17 %; transfer impedance 3.5 % across 1 MHz to 2 GHz; spreading inductance 2.3 % | Not yet | FastHenry: spreading inductance within 3.8 % | Not yet |
| **AC (capacitors and network)** | - | Not yet | scikit-rf: network arithmetic within 1e-9. FastHenry: groups of vias within 5 %; capacitor mounting -4 to +14 % on thirty layouts, inside its 25 % mark; six of them (+2 to +10 %) chosen after the model's last change. By a second method, over one plane: -2 to +5 %. The same 0402 on a real board, with thick copper: -5.4 to +3.5 % on five mountings (see [Known limits](#known-limits)) | Not yet |

## What accuracy to expect at the default mesh

Drawn from the results below. The errors are those of the solver on a
correctly drawn board; what a manufactured board adds is in
[What accuracy to expect on a real board](#what-accuracy-to-expect-on-a-real-board).

| Result | Default mesh | Finer mesh |
|---|---|---|
| Voltage drop along traces, pours and planes | within 0.5 % (worst -0.49 %) | within 0.3 % at 0.15 mm |
| Voltage between two pads less than two elements apart | about -2.3 % | -0.24 % at 0.15 mm |
| Voltage across a narrow feature inside wider copper (a 5:1 neck-down, a thermal relief) | 1.3 to 1.4 % low | 0.1 to 0.7 % low at 0.15 mm |
| Voltage across a hatched pour (0.2 mm tracks) | 1.1 % low | 1.3 % low at 0.15 mm, 0.9 % low at 0.04 mm. The worst is a manual 0.1 mm mesh, 2.8 % low (see [Known limits](#known-limits)) |
| Current density in a trace or far from any feature (per triangle) | within 2 % (worst -1.85 %) | within 1 % at 0.075 mm (worst +0.27 %) |
| Current density within a few elements of a small pad, hole or corner | within 6 % (worst -5.08 %) | within 3 % at 0.075 mm (worst -2.27 %) |
| Current density on the heatmap (vertex average) | arc inner edge -0.48 %, peak beside a hole -1.15 % | -0.37 % and -0.04 % at 0.075 mm |
| Current density at a sharp inside corner | no true value to reach: -20 % at 0.4 mm from the corner of a 4 mm trace | -2.27 % at 0.4 mm on a 0.075 mm mesh |
| The report's peak current density (the mean over the hottest 0.05 mm² of a layer's copper) | 4.2 % under the true peak beside a 2 mm hole, 18 % beside a 0.5 mm hole. At a bend's inside corner, where the mesh is coarser than the area, 18 % under the mean it settles at | 2.8 % under the true peak beside the 2 mm hole at 0.075 mm; within 0.1 % of the mean it settles at, at the corner |
| Current through a cut line (Current Cut) | exact | exact |
| Current in each via | within 0.08 % of the sheet model's own answer. Against a 3D solve, the busiest via of a close array reads 0.6 to 6.7 % low (see [Known limits](#known-limits)) | within 0.06 % at 0.15 mm; the 3D difference stays |
| Current in each spoke of a thermal relief | within 0.7 % | within 0.3 % at 0.15 mm |

How a finer mesh changes it: current density is first order in the element
size, so halving the mesh roughly halves its error (this is tested).
Voltage converges faster. **Accurate** quality (0.3 mm) is the setting to
re-check a critical value with. One caution: a pad's outline is placed
every 0.1 mm whatever the mesh size, so going below 0.1 mm does not make a
pad's edge more accurate (see [Known limits](#known-limits)).

## Voltage drop against closed forms

All code-built cases use 1 oz copper (35 µm, 5.95 × 10⁷ S/m, `Rs` = 0.480
mΩ per square) and the default mesh unless a mesh size is given.

### Traces

| Case | FYPA | Closed form | Error |
|---|---|---|---|
| Straight trace, 0.15 mm x 18 mm | 57.6518 mΩ | 57.6230 mΩ | +0.05 % |
| Straight trace, 1 mm x 18 mm | 8.6440 mΩ | 8.6435 mΩ | +0.01 % |
| Straight trace, 5 mm x 18 mm | 1.7289 mΩ | 1.7287 mΩ | +0.01 % |
| Right-angle bend, 1 mm trace, default mesh | 11.3003 mΩ | 11.3127 mΩ | -0.11 % |
| Right-angle bend, 1 mm trace, 0.1 mm mesh | 11.3124 mΩ | 11.3127 mΩ | -0.00 % |
| Arc trace, 4 to 6 mm radius, default mesh | 2.2126 mΩ | 2.2141 mΩ | -0.07 % |
| Arc trace, 4 to 6 mm radius, 0.075 mm mesh | 2.2239 mΩ | 2.2240 mΩ | -0.00 % |
| 30° wedge (a straight taper), default mesh | 1.0247 mΩ | 1.0254 mΩ | -0.07 % |
| 30° wedge (a straight taper), 0.075 mm mesh | 1.0092 mΩ | 1.0091 mΩ | +0.01 % |

A straight trace is `Rs · L / W`. A right-angle bend adds 0.5587 squares
(the conformal-map value for a corner, `1 - 2 ln 2 / π`). The inside corner
is a field singularity, so it is the first thing a mesh gets wrong: about
0.03 squares low per bend at the default mesh, converging as the mesh is
refined. An arc is `R = Rs θ / ln(ro/ri)`, a wedge `R = (Rs/θ) ln(r2/r1)`.
(The arc and wedge references move slightly with the mesh because the
contacts are sampled at mesh points.)

### Planes and vias

| Case | FYPA | Closed form | Error |
|---|---|---|---|
| Two round pads on a 50 mm disc plane, default mesh | 0.6102 mΩ | 0.6132 mΩ | -0.49 % |
| Two round pads on a 50 mm disc plane, 0.2 mm mesh | 0.6123 mΩ | 0.6132 mΩ | -0.14 % |
| Current spreading from a 0.3 mm via into a plane | 0.3160 mΩ | 0.3162 mΩ | -0.06 % |
| Layer change through a row of 5 vias (1 oz to 2 oz) | 2.2599 mΩ | 2.2598 mΩ | +0.01 % |

- **Two pads on a disc:** method of images for an insulated circular edge,
  `R = (Rs/π) · ln((2D/a) · (R0² + D²) / (R0² - D²))`.
- **Via spreading:** `R = Rs/(2π) · ln(R_out / r_drill)`.
- **Via row:** the two strips, the barrels in parallel, and the holes,
  `(Rs_top + Rs_bot) · c / N`, where `c = ln(p / 2πr) / 2π` is the
  constriction of current converging evenly on a hole of radius `r`, for
  holes at pitch `p`. It is exact for a via whose current enters round its
  drill circle, as FYPA's does since 22 Dec 2026. Before that FYPA held
  the circle at one voltage, and the reference carried a second term for
  the length of strip each circle shorted out.

The vias are built through the same code path a real design uses (drill
circle, plating by via type, hop length between layer centres). The barrel
formula itself is in [via_resistance_model.md](via_resistance_model.md).

### The Sandbox example design

[`ExampleDesigns/Sandbox`](../ExampleDesigns/Sandbox) is a real Altium
project carrying rectangular pours fed with 1 A, so the drop in millivolts
is the resistance in milliohms. This runs the whole pipeline: Altium import,
geometry, mesh, solve. `Rs` here is the board's own top-layer value from its
stackup (35.56 µm), 0.4726 mΩ per square. Each pour is fed and loaded
through a 0.5 mm round pad centred on its end edge.

| Case | FYPA | `Rs · L / W` | Difference |
|---|---|---|---|
| `P1V_1W100L` (1 mm x 100 mm) | 47.1183 mV | 47.2630 mV | -0.31 % |
| `P1V_1W50L` (1 mm x 50 mm) | 23.4868 mV | 23.6315 mV | -0.61 % |
| `P1V_1W10L` (1 mm x 10 mm) | 4.5825 mV | 4.7263 mV | -3.04 % |
| `P1V_10W100L` (10 mm x 100 mm) | 5.2729 mV | 4.7263 mV | +11.57 % |

These differences are not solver error. `Rs · L / W` assumes current
crosses the full width everywhere, which is untrue at the pads:

- On the narrow pours each pad is an equipotential patch that shorts out
  part of the length, so the reading is low by a fixed amount (about
  0.145 mV), which matters most on the shortest pour.
- On the 10 mm pour the current has to spread out from a small pad and
  converge again. That constriction resistance is real copper physics, and
  it is the reason to use a field solver instead of counting squares.

Both effects have a closed form. A round pad of radius `a` centred on the
end edge of a strip of width `W` adds `(1/π) ln(W / 2πa)` squares at each
end (by reflection in the end edge, the field of a source in an infinite
strip; exact as `a/W` goes to zero). That is +0.589 squares per end on the
10 mm pour and -0.144 on the 1 mm pours. With it:

| Case | FYPA | `Rs (L/W + 2 · (1/π) ln(W/2πa))` | Difference |
|---|---|---|---|
| `P1V_1W100L` | 47.1183 mV | 47.1271 mV | -0.02 % |
| `P1V_1W50L` | 23.4868 mV | 23.4956 mV | -0.04 % |
| `P1V_1W10L` | 4.5825 mV | 4.5904 mV | -0.17 % |
| `P1V_10W100L` | 5.2729 mV | 5.2832 mV | -0.19 % |

(The small residual on the 1 mm pours is about the same on each, 0.008 to
0.009 mV: the
pad's diameter is half the pour's width, where the formula's neglected
terms start to show.) Subtracting two pours of the same width cancels the
end effects altogether and leaves only the extra copper:

| Case | FYPA | Closed form | Error |
|---|---|---|---|
| `P1V_1W100L` minus `P1V_1W50L` (50 squares) | 23.6315 mV | 23.6315 mV | +0.00 % |
| `P1V_1W50L` minus `P1V_1W10L` (40 squares) | 18.9043 mV | 18.9052 mV | -0.00 % |
| `P1V_1W100L` minus `P1V_1W10L` (90 squares) | 42.5358 mV | 42.5367 mV | -0.00 % |

Four more structures are drawn on the board in the area marked VALIDATION.
Each has a rectangular pad as wide as its copper at each end and is solved
on its own with an ideal return, so the report's drop is the structure's
alone and needs no correction for a small pad.

| Structure | Reference | FYPA | Difference |
|---|---|---|---|
| `P1V_HATCH`: hatched pour, 0.2 mm tracks on a 0.6 mm pitch | FEMM, 2.1825 mV | 2.1552 mV | -1.25 % |
| `P1V_NECK`: 10 mm strip necked down to 2 mm | FEMM, 2.4506 mV | 2.4210 mV | -1.21 % |
| `P1V_VDP`: van der Pauw square, voltage between the far corners | `Rs ln 2 / π` = 0.10428 mV | 0.10416 mV | -0.11 % |
| `P1V_HOLE`: 2 mm hole in a 20 mm pour, drop from end to end | by hand, 1.3781 mV | 1.3797 mV | +0.12 % |
| Same, current density 1.29 mm from the hole's edge | `(1 + a²/y²) J0`, with the pour's edges counted = 1.689 A/mm² | 1.717 A/mm² | +1.7 % |
| Same, 0.06 mm from the hole's edge (one triangle) | 2.687 A/mm² | 2.568 A/mm² | -4.4 % |

Three via structures sit in a second VALIDATION area, a 30 mm strip along
the board's top edge (the board grew from 240 x 130 mm to 240 x 160 mm to
take them). Each runs from a source pad on Top to a sink pad on Bottom (a
part placed on the bottom side) and repeats a case of the [Via
current](#via-current) section on the Altium board. The currents are read
through the Vias table's own code
([test_validation_sandbox_vias.py](../tests/test_validation_sandbox_vias.py));
the pass mark is 0.5 % of the via's current, or 2 mA for a via under 2 %
of the rail.

| Structure | Reference | FYPA, default mesh | Difference |
|---|---|---|---|
| `P1V_VIA_RING`: six 0.3 mm vias on a ring, fed and collected at the centre | 1/6 A each, by symmetry | 0.16659 to 0.16675 A | -0.05 % to +0.05 % |
| `P1V_VIA_PAIR`: 0.2 mm via in parallel with a 0.5 mm via, fed and collected by a ring pad at the rim | disc Green's function, 0.35517 A | 0.35480 A | -0.11 % |
| Same, the 0.5 mm via | 0.64483 A | 0.64520 A | +0.06 % |
| `P1V_VIA_LADDER`: eight 0.3 mm vias joining two overlapping 1 mm strips, end vias | resistor network, 0.42959 A | 0.42940 A | -0.05 % |
| Same, second and seventh vias | 0.06050 A | 0.06064 A | +0.23 % |
| Same, third and sixth vias | 8.542 mA | 8.586 mA | +44 µA |
| Same, middle two vias | 1.368 mA | 1.380 mA | +11 µA |

In each structure the via currents sum to the 1 A load to 4e-8 A. The
references share no code with FYPA, but two of their inputs are FYPA's own
model: each via's barrel resistance (the hop resistance the solve used,
from its plating and the stackup; 0.44 mΩ for a 0.3 mm via on this thin
board) and each layer's sheet resistance (FYPA's conductivity over the
stackup's copper thickness). The ring needs neither. On this 0.6 mm board
the barrels are small beside the spreading into each hole, so the pair
divides 0.355 / 0.645 A where the barrels alone would give 0.27 / 0.73 A.
The pair's ring pads are Altium custom pads, a region with a round hole.

The seven structures were written into the Altium files by
[tools/sandbox_validation_structures.py](../tools/sandbox_validation_structures.py),
which also grows the board; run on the design as committed before them, it
gives the same files byte for byte. The hatch is in the form Altium stores
one (a polygon and its tracks). None has been opened or re-poured in
Altium. The existing copper is untouched: the internal planes keep out of
the new strip (a split line on each plane along the old edge, and each
plane's saved split plane covers the old area only), the Bottom pour keeps
its outline, and every one of the 50 pieces of copper the board had before
meshed identically after, with no voltage moving by more than 2e-12 V.

The other structures on the board, with a hand calculation for each that
has one, are in the [Sandbox README](../ExampleDesigns/Sandbox/README.md).

## Voltage on shapes with published answers

The references here are from the literature, not derived for FYPA:

- **Polygonal resistors.** L. N. Trefethen, "Analysis and design of
  polygonal resistors by conformal mapping", ZAMP 35 (1984) 692-704, gives
  resistances in squares stated as accurate to 12 places, and the slit that
  trims a square to exactly 2 squares.
- **van der Pauw's theorem.** L. J. van der Pauw, Philips Research Reports
  13 (1958) 1-9: for a sheet of any shape without holes and four small
  contacts on its edge, `exp(-π R_AB,CD / Rs) + exp(-π R_BC,DA / Rs) = 1`.
- **Two pads on a rectangular plane.** The Green's function of an insulated
  rectangle as a cosine series (the DC limit of the cavity sum used for AC,
  written again independently).
- **Two round pads close together.** Exact in bipolar coordinates,
  `R = (Rs/π) acosh(d / 2a)`. The same pair was measured by I. Novak,
  "Measuring milliohms and picohenrys in power distribution networks",
  DesignCon 2000: half-ounce plane, 15 mil via radius, centres 70 mil apart,
  0.52 mΩ. Novak's reading was taken with a network analyser at low
  frequency, not 4-wire DC, and the plane's extent is not given, so the
  measured row has a 5 % mark.
- **The Motz problem.** The standard test of a Laplace solver at a
  singular point: a 2 x 1 rectangle with one end at 500, half of one long
  edge at 0 and the rest insulated (the same field as a pad covering half of
  a pour's edge). The reference is the series near the singular point with
  the first five coefficients of Table 1 in arXiv:1006.3630.

| Case | Default mesh | Reference | Error | 0.15 mm mesh | Reference | Error | Pass mark (default / fine) |
|---|---|---|---|---|---|---|---|
| L shape (Trefethen) | 4.5442 squares | 4.5587 squares | -0.32% | 4.5616 squares | 4.5587 squares | +0.06% | 1.0% / 1.0% |
| Regular pentagon (Trefethen) | 1.1202 squares | 1.1158 squares | +0.40% | 1.1187 squares | 1.1158 squares | +0.26% | 1.0% / 1.0% |
| Square trimmed by a slit to 2 squares (Trefethen) | 1.9987 squares | 2.0000 squares | -0.07% | 2.0017 squares | 2.0000 squares | +0.08% | 1.0% / 1.0% |
| van der Pauw: square, contacts at the corners | 0.1059 mΩ | 0.1059 mΩ | +0.00% | 0.1060 mΩ | 0.1059 mΩ | +0.00% | 1.0% / 1.0% |
| van der Pauw: irregular ten-sided shape, sheet resistance returned by the theorem | 0.4802 mΩ/sq | 0.4802 mΩ/sq | -0.00% | 0.4802 mΩ/sq | 0.4802 mΩ/sq | +0.00% | 1.0% / 1.0% |
| Two 1 mm pads on a 50 mm x 30 mm plane | 0.7834 mΩ | 0.7862 mΩ | -0.36% | 0.7859 mΩ | 0.7862 mΩ | -0.05% | 1.0% / 1.0% |
| Two 30 mil pads 70 mil apart, half-ounce plane | 0.5113 mΩ | 0.5234 mΩ | -2.30% | 0.5221 mΩ | 0.5234 mΩ | -0.24% | 3.0% / 1.0% |
| The same pair against Novak's measurement | 0.5113 mΩ | 0.5200 mΩ | -1.67% | 0.5221 mΩ | 0.5200 mΩ | +0.41% | 5.0% / 5.0% |
| Motz: potential 0.05 from the singular point at 0° | 88.4311 | 92.1298 | -4.01% | 90.3431 | 92.1298 | -1.94% | 5.0% / 3.0% |
| Motz: potential 0.1 from the singular point at 60° | 111.8758 | 113.9939 | -1.86% | 109.8087 | 110.6084 | -0.72% | 5.0% / 3.0% |
| Motz: potential 0.2 from the singular point at 90° | 124.6840 | 126.1871 | -1.19% | 120.5869 | 120.7798 | -0.16% | 2.0% / 1.0% |
| Motz: potential 0.25 from the singular point at 135° | 66.8045 | 67.4001 | -0.88% | 68.6869 | 68.3876 | +0.44% | 2.0% / 1.0% |

Two pads 1 mm apart are the weakest voltage result at the default mesh:
the gap between them is less than two elements. A point's reference moves
with the mesh where the figure is read at the nearest mesh point (the Motz
rows).

## Current density

FYPA's current density is compared with closed forms on seven shapes.
Every value is read the way the program reads it: the per-triangle value
(what the design report's peak is taken from) at the triangle's centroid,
and the heatmap's own value (each vertex the average of the triangles round
it) at the vertex. The references:

- **Straight trace:** `J = I / (W t)`. 1 A in 1 mm of 35 µm copper is
  28.57 A/mm².
- **Arc trace:** `J(r) = I / (t r ln(ro/ri))`, highest at the inner edge
  (1.5 times the outer edge for a 4 to 6 mm arc).
- **Spreading from a round pad into a disc, and a wedge:** radial flow,
  `J(r) = I / (2π r t)` and `J(r) = I / (θ r t)`.
- **Round hole in a wide pour:** potential flow past a cylinder,
  `J = J0 (1 + a²/y²)` across the flow, twice the undisturbed `J0` beside
  the hole, with the pour's edges as image holes (peak 2.017 x `J0` for a
  2 mm hole in a 20 mm pour).
- **Two layers in parallel:** 1 oz and 2 oz carry the same A/mm² and divide
  the current 1 : 2.
- **Right-angle bend:** the Schwarz-Christoffel map of a bend in a strip of
  uniform width, which gives `J` along the diagonal from the inside corner
  in closed form. `J` rises as `r^(-1/3)` towards the corner.
- **The report's peak** (the mean over the hottest 0.05 mm² of copper, see
  [Peak current density](#peak-current-density)) is compared with the true
  peak beside the hole, and with the same mean taken over the exact field
  of the hole and of the bend. These two means were worked out with the
  measure and have not been through the second derivation below; the
  bend's agrees with its own closed form near the corner (1.2 times the
  density 0.146 mm from it) to 0.01 %.

The hole, bend diagonal, ladder (below) and unequal-via references were
derived for this work; the derivations are in the docstrings of
[fypa/validation](../fypa/validation). They were then derived again from
the problem statements alone, by a second reviewer who was not shown the
first derivations or FYPA's results, and checked by that reviewer against
separate numerical solves (multipole collocation, particular solutions,
finite differences). The two sets agree:

| Reference | This work | Independent |
|---|---|---|
| Round hole, `J/J0` at the hole's edge | 2.016627 | 2.016668 |
| Round hole, `J/J0` 1.1, 1.5 and 3 radii out | 1.841643, 1.456516, 1.120707 | 1.841671, 1.456524, 1.120708 |
| Bend, `J/J0` at 0.1, 0.25, 0.5 and 1 widths along the diagonal | 1.585016, 1.105478, 0.761425, 0.326055 | 1.585016, 1.105478, 0.761425, 0.326055 |
| Bend, corner worth | 0.5587 squares | 0.558729 squares |
| Ladder, vias 1 to 4, each drill circle held at one voltage (see below) | 0.359670, 0.101153, 0.028981, 0.010197 A | 0.359669, 0.101153, 0.028981, 0.010197 A |
| Unequal vias, 0.2 mm and 0.5 mm | 0.317165, 0.682835 A | 0.317179, 0.682821 A |
| Two pads on a rectangle | 0.786234 mΩ | 0.786194 mΩ |
| Two pads close together | 0.523389 mΩ | 0.523389 mΩ |
| L shape | 4.55872841596 squares (Trefethen) | 4.558728 squares |
| Motz, potential at the four points and the first coefficient | series with the published coefficients | same values; first coefficient 401.162454 |

The second derivation changed three references by under 0.1 % each (a
hole's own term in the unequal-via case, the next term of the
constriction in the ladder, and the effect of a pad's size on the
rectangle).

The ladder and the via row have changed since. Both were derived twice for
a via that holds its drill circle at one voltage, which is how FYPA then
modelled it. FYPA now feeds a via's current in round the circle, and both
references follow: the same resistor network with a simpler leg,
`Rs · ln(W / 2πa) / 2π` and nothing else. The four ladder vias become
0.365877, 0.098306, 0.026852 and 0.008966 A. This form has not been through
a second derivation. The tests against it are FYPA's own convergence
(below) and Elmer, which has no part in either.

| Case | Default mesh | Reference | Error | 0.075 mm mesh | Reference | Error | Pass mark (default / fine) |
|---|---|---|---|---|---|---|---|
| Straight 1 mm trace, worst triangle | 28.5872 A/mm² | 28.5714 A/mm² | +0.06% | 28.5823 A/mm² | 28.5714 A/mm² | +0.04% | 2.0% / 1.0% |
| Straight 1 mm trace, current through a cut | 1.0000 A | 1.0000 A | -0.00% | 1.0000 A | 1.0000 A | -0.00% | 0.1% / 0.1% |
| Arc trace 4 to 6 mm radius, RMS error over the trace | 1.3090 % | 0.0000 % | +1.309 % | 0.2775 % | 0.0000 % | +0.278 % | 2 % / 0.5 % |
| Arc trace, near the inner edge | 16.9066 A/mm² | 17.1423 A/mm² | -1.38% | 17.0165 A/mm² | 17.0240 A/mm² | -0.04% | 2.0% / 1.0% |
| Arc trace, mid-width | 13.8121 A/mm² | 14.0726 A/mm² | -1.85% | 14.1502 A/mm² | 14.1227 A/mm² | +0.19% | 2.0% / 1.0% |
| Arc trace, near the outer edge | 12.0886 A/mm² | 11.9507 A/mm² | +1.15% | 12.1121 A/mm² | 12.0797 A/mm² | +0.27% | 2.0% / 1.0% |
| Arc trace, heatmap value on the inner edge | 17.5327 A/mm² | 17.6165 A/mm² | -0.48% | 17.5516 A/mm² | 17.6165 A/mm² | -0.37% | 2.0% / 1.0% |
| Spreading from a 1 mm pad into a 20 mm disc, RMS error | 2.6224 % | 0.0000 % | +2.622 % | 0.3312 % | 0.0000 % | +0.331 % | 3 % / 0.5 % |
| Spreading, 1 mm from the centre | 4.6815 A/mm² | 4.9319 A/mm² | -5.08% | 4.6329 A/mm² | 4.6038 A/mm² | +0.63% | 6.0% / 3.0% |
| Spreading, 3 mm from the centre | 1.4822 A/mm² | 1.5378 A/mm² | -3.61% | 1.5129 A/mm² | 1.5222 A/mm² | -0.61% | 6.0% / 3.0% |
| Spreading, 6 mm from the centre | 0.7430 A/mm² | 0.7594 A/mm² | -2.16% | 0.7558 A/mm² | 0.7549 A/mm² | +0.11% | 6.0% / 3.0% |
| 30° wedge, 1 mm widening to 6 mm, RMS error | 1.6122 % | 0.0000 % | +1.612 % | 0.2148 % | 0.0000 % | +0.215 % | 2 % / 0.5 % |
| Round 2 mm hole in a 20 mm pour, beside the hole, 0.1 radius out | 2.6080 A/mm² | 2.6589 A/mm² | -1.91% | 2.6610 A/mm² | 2.6287 A/mm² | +1.23% | 6.0% / 3.0% |
| Round 2 mm hole in a 20 mm pour, beside the hole, half a radius out | 1.9278 A/mm² | 1.9898 A/mm² | -3.12% | 2.0803 A/mm² | 2.0971 A/mm² | -0.80% | 6.0% / 3.0% |
| Round 2 mm hole in a 20 mm pour, beside the hole, one diameter out | 1.5797 A/mm² | 1.5876 A/mm² | -0.50% | 1.6008 A/mm² | 1.6016 A/mm² | -0.05% | 2.0% / 1.0% |
| Round hole, in front of the hole (0.3 radius out) over the undisturbed density | 0.2882 x | 0.3244 x | -0.036 x | 0.4180 x | 0.4030 x | +0.015 x | 0.06 x / 0.03 x |
| Round hole, peak on the heatmap over the undisturbed density | 1.9934 x | 2.0166 x | -1.15% | 2.0159 x | 2.0166 x | -0.04% | 2.0% / 1.0% |
| Round hole, highest triangle over the undisturbed density | 2.0041 x | 2.0166 x | -0.62% | 2.0316 x | 2.0166 x | +0.74% | 6.0% / 3.0% |
| Round hole, the report's peak (mean over the hottest 0.05 mm²) over the undisturbed density | 1.9329 x | 2.0166 x | -4.15% | 1.9596 x | 2.0166 x | -2.83% | 5.0% / 5.0% |
| Round hole, the report's peak against the same mean of the exact field | 1.9329 x | 1.9521 x | -0.98% | 1.9596 x | 1.9521 x | +0.39% | 2.0% / 1.0% |
| Two layers in parallel, 1 oz layer | 4.7619 A/mm² | 4.7619 A/mm² | +0.00% | 4.7619 A/mm² | 4.7619 A/mm² | +0.00% | 2.0% / 1.0% |
| Two layers in parallel, 2 oz layer | 4.7619 A/mm² | 4.7619 A/mm² | -0.00% | 4.7619 A/mm² | 4.7619 A/mm² | -0.00% | 2.0% / 1.0% |
| Two layers in parallel, current in the 1 oz layer | 0.3333 A | 0.3333 A | +0.00% | 0.3333 A | 0.3333 A | +0.00% | 0.1% / 0.1% |
| Two layers in parallel, current in the 2 oz layer | 0.6667 A | 0.6667 A | -0.00% | 0.6667 A | 0.6667 A | -0.00% | 0.1% / 0.1% |
| Right-angle bend in a 4 mm trace, 0.4 mm from the inside corner | 9.9167 A/mm² | 12.3829 A/mm² | -19.92% | 10.9325 A/mm² | 11.1868 A/mm² | -2.27% | none / 3.0% |
| Right-angle bend in a 4 mm trace, 1 mm from the inside corner | 7.1781 A/mm² | 7.9295 A/mm² | -9.48% | 7.7529 A/mm² | 7.8335 A/mm² | -1.03% | none / 3.0% |
| Right-angle bend in a 4 mm trace, 2 mm from the inside corner | 5.9950 A/mm² | 5.7245 A/mm² | +4.72% | 5.3656 A/mm² | 5.3990 A/mm² | -0.62% | 6.0% / 3.0% |
| Right-angle bend in a 4 mm trace, 4 mm from the inside corner | 2.2245 A/mm² | 2.1622 A/mm² | +2.88% | 2.3020 A/mm² | 2.3269 A/mm² | -1.07% | 6.0% / 3.0% |
| Right-angle bend, exponent of the rise towards the inside corner | - | - | - | -0.3429 | -0.3333 | -0.010 | - / 0.03 |
| Right-angle bend, the report's peak (mean over the hottest 0.05 mm²) over the undisturbed density | 2.2305 x | 2.7207 x | -18.02% | 2.7228 x | 2.7207 x | +0.07% | none / 3.0% |

What this shows:

- **It is first order.** One triangle carries one value, so the error
  halves when the element size halves. At the default mesh the
  per-triangle value is within 2 % in traces and far from features, and
  within 6 % within a few elements of a small pad, a hole or a corner; at
  0.075 mm, 1 % and 3 %.
- **The heatmap is better than a single triangle**, because each vertex
  averages the triangles round it: -0.48 % on the arc's inner edge, and the
  heatmap's peak beside the hole is 1.993 x at the default mesh and
  2.016 x at 0.075 mm against 2.017 x.
- **Current through a cut is exact** at any mesh: the Current Cut tool uses
  the solve's own edge conductances.
- **The two-layer case is exact**, so a mixed-weight stackup reads in true
  A/mm² of each layer's own cross-section.
- **The report's peak reads a finite peak within 5 % at both meshes**:
  1.93 x and 1.96 x beside the hole against 2.02 x. What is left is the
  area it averages over, not the mesh: against the same mean of the exact
  field it is within 1 %. At the bend's inside corner, where there is no
  finite peak, it reads the same mean of the exact field to 0.07 % at
  0.075 mm.

### Peak current density

Three different numbers are easily confused:

1. **The heatmap** (Current Density mode, hover with the probe) shows each
   vertex's value, the average of the triangles round it.
2. **The highest triangle** is one element's value. It is what the
   per-triangle figures above are.
3. **The report's peak** (design report, per layer and per rail, and the
   `--j-limit` rule) is the **mean over the hottest 0.05 mm² of a layer's
   copper**: the rail's hottest triangles on that layer, wherever they are,
   until their areas add up to 0.05 mm². It is not the highest triangle.
   0.05 mm² is about the area of a 0.25 mm drilled hole, or a patch 0.22 mm
   square. The report marks the peak at the hottest triangle in that area.

**Why a mean over an area.** The figure must not change because triangles
were added somewhere else, and it must stay finite at a sharp corner, where
the true density does not. A mean over a fixed area of copper does both: it
stops changing once the triangles at the hot spot are smaller than the
area. The report used to take the 99.9th percentile of a layer's triangles
by count, which did neither well: a hot spot that is a small part of a
large pour fell below the percentile, and further below as the mesh was
refined. `tools/peak_measure.py` prints the comparison the measure was
chosen on:

| Measure | 2 mm hole (true 2.017 x), default mesh | 0.075 mm | Bend's inside corner, 0.15 mm | 0.075 mm | 0.0375 mm | Sandbox, largest move of a rail when every element is halved |
|---|---|---|---|---|---|---|
| Highest triangle | 2.004 x | 2.032 x | 3.623 x | 4.594 x | 5.618 x | +23.4 % |
| 99.9th percentile of the triangles by count (the report before) | 1.963 x | 1.469 x | 1.873 x | 1.867 x | 1.904 x | -32.2 % |
| Density exceeded over the hottest 0.1 % of the area | 1.461 x | 1.450 x | 1.911 x | 1.902 x | 1.900 x | +11.3 % |
| Density exceeded over the hottest 0.05 mm² | 1.878 x | 1.911 x | 2.221 x | 2.296 x | 2.260 x | +4.2 % |
| Mean over the hottest (5 copper thicknesses)² | 1.957 x | 1.985 x | 2.974 x | 2.958 x | 2.956 x | +6.9 % |
| Mean over the hottest 0.02 mm² | 1.973 x | 2.003 x | 3.258 x | 3.189 x | 3.175 x | +8.5 % |
| **Mean over the hottest 0.05 mm² (the report's peak)** | 1.933 x | 1.960 x | 2.693 x | 2.723 x | 2.722 x | +4.1 % |
| Mean over the hottest 0.1 mm² | 1.892 x | 1.922 x | 2.428 x | 2.426 x | 2.426 x | +1.9 % |

- **A finite peak is read within 5 %.** Beside the 2 mm hole the report
  reads 1.93 x at the default mesh and 1.96 x at 0.075 mm against the true
  2.017 x (-4.2 % and -2.8 %). The mean of the exact field over the same
  area is 1.952 x, so the reading is low by design, 3.2 %, and the mesh
  adds under 1 % either way. The old percentile read 1.96 x and 1.47 x.
- **It settles at a sharp inside corner.** At the inside corner of a bend,
  and at the corner of a rectangular pad, the true current density is
  infinite: it rises as the inverse cube root of the distance `r` to the
  corner (FYPA reproduces the exponent, -0.343 against -1/3), so the
  highest triangle grows with every refinement, without limit. The mean of
  `r^(-1/3)` over an area is finite: 1.2 times the density at
  `r0 = sqrt(4 A / 3π)` from the corner, 0.146 mm for 0.05 mm². For the
  bend in a 4 mm trace that is 2.721 times the undisturbed density, and
  FYPA reads 2.693 x, 2.723 x and 2.722 x at 0.15, 0.075 and 0.0375 mm.
  Real copper has a small radius at a corner, so treat this figure as a
  measure of the crowding there, a number that can be compared between
  designs and meshes, not as the density at a point.
- **It is settled by the mesh on the Sandbox** to between -0.7 % and
  +4.1 % per rail when every element is halved, where the old percentile
  moved by -32 % to +7 % (see [Mesh sensitivity](#mesh-sensitivity)).

**The area is a choice, and it costs something at each end.** A smaller
area follows a small hot spot more closely but needs a finer mesh to
settle; a larger one the reverse (the 0.02 and 0.1 mm² rows above). An
area tied to the copper thickness would be four times smaller on half-ounce
copper and four times larger on two-ounce, while the mesh and the size of a
hole or via do not change with the copper weight, so a fixed area was used.
What follows from 0.05 mm²:

- **A hot spot smaller than the area reads lower than its highest point.**
  Beside a 0.5 mm hole the report reads 1.64 x against a true 2.00 x
  (18 % low; the mean of the exact field over the area is 1.68 x). On the
  Sandbox's `P1V_VIA`, 1 A entering a 0.2 mm via from a 1 mm strip, the
  highest triangle is 68.1 A/mm² and the report's peak 50.9 A/mm²: the
  mean takes in copper up to 0.08 mm, two copper thicknesses, from the
  via's wall. A via's own limit is its current, which the report checks
  separately.
- **Where the copper at the peak is meshed coarser than the area, the
  figure is one triangle's value and reads low.** At the bend's corner the
  default mesh has one 0.1 mm² triangle: 2.23 x against 2.72 x, 18 % low.
  It rises to the figure above as the mesh is refined, and no further. The
  report does not flag this.
  The same holds, less strongly, wherever the mesh at the peak is only a
  few triangles to the area. The Sandbox's four 1 mm test traces peak on
  the edge of a 0.5 mm round pad, where the current crowds in and the
  default mesh has triangles about 0.14 mm across: these are the rails
  that move by 4 % when every element is halved. At a quarter of the size
  (`--divide 4`, 16 million triangles) the largest movement of any rail
  from the default mesh is 6 %.
- **Several equal hot spots share the area.** The figure is the mean over
  the hottest copper wherever it is, so beside ten identical vias it
  averages over a tenth of the area at each and reads closer to the
  highest triangle than beside one (the Sandbox's GND plane, where about a
  dozen places are equally hot: 21.8 A/mm² against a highest triangle of
  22.6 A/mm²).

A triangle too small to hold any copper worth the name (the mesher can
leave slivers 10⁻²⁷ mm² in area, whose gradient is round-off) carries no
weight in the mean, so it can move neither the figure nor its marker.

## Via current

Each via's current is compared with a reference on four arrangements built
in code. The vias are made by the same code a real design uses (drill
circle, plating by via type, hop length between layer centres), and each
via's current is read as the Vias tab reads it: the voltage across the hop
over the hop's resistance.

- **Six equal vias on a ring**, fed at the centre of one layer and
  collected at the centre of the other: one sixth each, by symmetry. One
  via is also read a second, independent way, as the current crossing a
  closed cut round it in the copper; the two agree to six figures.
- **Two unequal vias in parallel** (0.2 mm and 0.5 mm drill) between two
  discs: the current divides by each path's resistance, barrel plus the
  spreading into its hole on both layers (the disc's Green's function). The
  barrels alone would give 0.269 / 0.731 A, so the spreading matters, and
  FYPA gets 0.317 / 0.683 A.
- **A ladder of eight vias** joining two overlapping strips fed at opposite
  ends: each rung is the barrel plus the constriction into a hole in a strip,
  and the ladder is then solved as a resistor network that shares no code
  with FYPA. The end vias carry 0.37 A each, the middle pair 0.009 A:
  adding vias in the middle of a long overlap does little.
- **One via through three layers**, 1 A in at the top, 0.4 A taken off at
  the middle layer: the hops carry 1 A and 0.6 A (Kirchhoff's current law).

| Case | Default mesh | Reference | Error | 0.15 mm mesh | Reference | Error | Pass mark (default / fine) |
|---|---|---|---|---|---|---|---|
| Six vias on a ring, largest | 0.1667 A | 0.1667 A | +0.02% | 0.1667 A | 0.1667 A | +0.01% | 0.5% / 0.5% |
| Six vias on a ring, smallest | 0.1666 A | 0.1667 A | -0.02% | 0.1667 A | 0.1667 A | -0.00% | 0.5% / 0.5% |
| Six vias on a ring, one via read from a cut round it in the copper | 0.1667 A | 0.1667 A | -0.00% | 0.1667 A | 0.1667 A | -0.00% | 0.1% / 0.1% |
| Unequal vias in parallel, 0.2 mm via | 0.3169 A | 0.3172 A | -0.08% | 0.3170 A | 0.3172 A | -0.07% | 0.5% / 0.5% |
| Unequal vias in parallel, 0.5 mm via | 0.6831 A | 0.6828 A | +0.04% | 0.6830 A | 0.6828 A | +0.03% | 0.5% / 0.5% |
| Ladder of 8 vias, via 1 | 0.3658 A | 0.3659 A | -0.03% | 0.3660 A | 0.3659 A | +0.02% | 0.5% / 0.5% |
| Ladder of 8 vias, via 2 | 0.0984 A | 0.0983 A | +0.05% | 0.0983 A | 0.0983 A | -0.04% | 0.5% / 0.5% |
| Ladder of 8 vias, via 3 | 0.0269 A | 0.0269 A | +0.14% | 0.0268 A | 0.0269 A | -0.11% | 0.5% / 0.5% |
| Ladder of 8 vias, via 4 | 0.0090 A | 0.0090 A | +0.000 A | 0.0089 A | 0.0090 A | -0.000 A | 0.002 A / 0.002 A |
| Ladder of 8 vias, via 5 | 0.0090 A | 0.0090 A | +0.000 A | 0.0089 A | 0.0090 A | -0.000 A | 0.002 A / 0.002 A |
| Ladder of 8 vias, via 6 | 0.0269 A | 0.0269 A | +0.14% | 0.0268 A | 0.0269 A | -0.11% | 0.5% / 0.5% |
| Ladder of 8 vias, via 7 | 0.0984 A | 0.0983 A | +0.05% | 0.0983 A | 0.0983 A | -0.05% | 0.5% / 0.5% |
| Ladder of 8 vias, via 8 | 0.3658 A | 0.3659 A | -0.03% | 0.3660 A | 0.3659 A | +0.03% | 0.5% / 0.5% |
| Via through three layers, upper hop | 1.0000 A | 1.0000 A | +0.00% | 1.0000 A | 1.0000 A | +0.00% | 0.1% / 0.1% |
| Via through three layers, lower hop | 0.6000 A | 0.6000 A | +0.00% | 0.6000 A | 0.6000 A | +0.00% | 0.1% / 0.1% |

In every case the via currents sum to the 1 A fed in, to 0.00 % (the sum
rows are in the full tables). A via carrying under 2 % of the rail is judged
against the rail current (2 mA), not against its own few milliamps.

On the Sandbox, through the Vias table's own code: the two vias of
`P1V_VIA` are in series and each shows 1.0000 A, and the via of `P1V_VIAS`
that is the only way out of its pour shows 1.0000 A
([test_validation_sandbox_vias.py](../tests/test_validation_sandbox_vias.py)).
The ring of six, the unequal pair and the ladder above are also drawn on the
Sandbox, Top to Bottom with a part on each side; there every via is within
0.23 % of its reference at the default mesh, or 0.05 mA for the four that
carry under 1 % of the rail (see [The Sandbox example
design](#the-sandbox-example-design)).

### One via in true 3D

FYPA models a via as a lumped barrel between layer centres that lands on
each copper sheet round a circle of the drill radius. To see
what that costs, the same via was solved as a solid of revolution: two
planes with real thickness, a plated hollow barrel, current in at one
plane's rim and out at the other's. It was solved by two programs that
share no code with FYPA or with each other:

- **FEMM 4.2** (femm.info), a third-party finite element program in wide
  use, with its axisymmetric current-flow solver. Its answers are stored
  with its version and mesh sizes in
  [studies/femm_reference.json](../studies/femm_reference.json);
  [studies/femm_cases.py](../studies/femm_cases.py) is the script that made
  them. Each via is solved at two element sizes, which agree within 0.14 %,
  and the figure below is extrapolated one step further.
- **A finite-volume solver written for this study**
  ([studies/via_3d_axisymmetric.py](../studies/via_3d_axisymmetric.py)),
  first checked on two exact cases (radial flow in a disc, +0.04 %; axial
  flow in a tube, 0.000 %).

The two agree within 0.42 % on every via, and within 0.11 % on an ordinary
one.

"FYPA's model" is the model's formula (barrel between layer centres plus
logarithmic spreading from the drill radius on each sheet), which FYPA's own
solve reproduces to under 1 % (the via spreading and via row rows above).
Planes 5 mm in radius.

| Copper | Drill | Plating | Dielectric | FEMM | Own 3D solve | Own against FEMM | FYPA's model | Model against FEMM |
|---|---|---|---|---|---|---|---|---|
| 17.5 µm | 0.3 mm | 25 µm | 1.5 mm | 2.2602 mΩ | 2.2617 mΩ | +0.07 % | 2.2528 mΩ | -0.33 % |
| 35 µm | 0.3 mm | 25 µm | 1.5 mm | 1.7246 mΩ | 1.7257 mΩ | +0.06 % | 1.7304 mΩ | +0.34 % |
| 70 µm | 0.3 mm | 25 µm | 1.5 mm | 1.4624 mΩ | 1.4640 mΩ | +0.11 % | 1.4897 mΩ | +1.87 % |
| 105 µm | 0.3 mm | 25 µm | 1.5 mm | 1.3784 mΩ | 1.3807 mΩ | +0.17 % | 1.4276 mΩ | +3.57 % |
| 140 µm | 0.3 mm | 25 µm | 1.5 mm | 1.3377 mΩ | 1.3410 mΩ | +0.25 % | 1.4102 mΩ | +5.41 % |
| 35 µm | 0.2 mm | 25 µm | 1.5 mm | 2.4649 mΩ | 2.4667 mΩ | +0.07 % | 2.4749 mΩ | +0.41 % |
| 35 µm | 0.5 mm | 25 µm | 1.5 mm | 1.1462 mΩ | 1.1469 mΩ | +0.06 % | 1.1494 mΩ | +0.28 % |
| 35 µm | 0.3 mm | 18 µm | 1.5 mm | 2.1401 mΩ | 2.1414 mΩ | +0.06 % | 2.1538 mΩ | +0.64 % |
| 35 µm | 0.3 mm | 25 µm | 0.2 mm | 0.7129 mΩ | 0.7141 mΩ | +0.18 % | 0.7188 mΩ | +0.84 % |
| 70 µm | 0.3 mm | 25 µm | 0.2 mm | 0.4508 mΩ | 0.4525 mΩ | +0.36 % | 0.4781 mΩ | +6.04 % |
| 35 µm | 0.1 mm | 12 µm | 0.1 mm | 1.2951 mΩ | 1.3005 mΩ | +0.42 % | 1.3878 mΩ | +7.16 % |

Against FEMM the model is within 0.9 % for half-ounce and one-ounce copper
at every drill, plating and dielectric tried (it reads 0.33 % low on
half-ounce copper and up to 0.84 % high on one-ounce). For 2 oz and heavier
copper, for 2 oz on a thin (0.2 mm) dielectric, and for a microvia, the
model reads the via's resistance 2 to 7 % high: it counts half of each
copper layer's thickness as barrel, and on a short hop that half is a large
part of it. A drop through such vias is therefore over-stated a little.
(How current divides between vias close together is another matter: see
[Copper that is truly three-dimensional](#copper-that-is-truly-three-dimensional-against-elmer).)

## Shapes with no formula, against FEMM

A neck-down, a thermal relief, a hatched pour and a via array have no
closed form. For these FYPA is compared with FEMM's planar current-flow
solver on the same copper with the same terminals
([studies/femm_cases.py](../studies/femm_cases.py), asserted by
[test_study_femm.py](../tests/test_study_femm.py)). All are one-ounce
copper; resistances are in squares, currents and current densities per amp
through the shape.

What this does and does not show. FEMM also uses first-order triangles, and
its mesh comes from the same mesh generator (Triangle), so it is an
independent program, not an independent method. It checks FYPA's assembly,
terminals, via coupling and current density on shapes no formula covers.
FEMM was solved at two element sizes; the column "FEMM, coarser" is its own
answer on elements twice the size, which shows how settled the reference
is. FEMM is not needed to run the tests: its answers are stored. To solve
them again, install FEMM 4.2 and run
`uv run python studies/femm_cases.py --run-femm`.

**Via array.** Nine vias (0.3 mm drill, 1 mm pitch) in a 20 x 12 mm plane
fed from one edge, each joined through its barrel (0.99 mΩ) to one node
below. FEMM gives the plane's conductance matrix between the feed edge and
the nine drill circles (ten solves); the barrels are then added as a
resistor network, which is exact for a linear problem. FEMM holds each drill
circle at one voltage, so FYPA's vias are made solid for this one case. The
vias share unequally: the three nearest the feed carry 0.12 to 0.13 A, the
others 0.10 to 0.11 A.

| Figure | FEMM | FEMM, coarser | FYPA, default mesh | Error | FYPA, 0.15 mm | Error |
|---|---|---|---|---|---|---|
| Resistance, feed to the node below | 1.59898 squares | 1.59880 squares | 1.59801 squares | -0.06 % | 1.60045 squares | +0.09 % |
| Via nearest the feed, row nearest the plane edge | 0.12730 A | 0.12730 A | 0.12725 A | -0.04 % | 0.12724 A | -0.04 % |
| Via nearest the feed, middle row | 0.12159 A | 0.12159 A | 0.12158 A | -0.01 % | 0.12156 A | -0.02 % |
| Via nearest the feed, row furthest from the plane edge | 0.13126 A | 0.13125 A | 0.13126 A | +0.01 % | 0.13119 A | -0.05 % |
| Middle column, row nearest the plane edge | 0.10599 A | 0.10600 A | 0.10598 A | -0.00 % | 0.10601 A | +0.02 % |
| Middle via | 0.09988 A | 0.09989 A | 0.09995 A | +0.06 % | 0.09995 A | +0.06 % |
| Middle column, row furthest from the plane edge | 0.11003 A | 0.11003 A | 0.11005 A | +0.02 % | 0.11004 A | +0.00 % |
| Via furthest from the feed, row nearest the plane edge | 0.10145 A | 0.10144 A | 0.10141 A | -0.03 % | 0.10146 A | +0.01 % |
| Via furthest from the feed, middle row | 0.09675 A | 0.09674 A | 0.09677 A | +0.02 % | 0.09679 A | +0.05 % |
| Via furthest from the feed, row furthest from the plane edge | 0.10576 A | 0.10576 A | 0.10575 A | -0.01 % | 0.10576 A | -0.00 % |

Every via's current is within 0.06 % of FEMM's. Read a second way, as the
current crossing a closed cut round each via (the Current Cut tool's
arithmetic), FYPA gives the same nine figures to six places.

**Thermal relief.** A 2 mm pad joined to a 20 x 12 mm plane by four 0.5 mm
spokes across a 0.5 mm gap. The pad is off centre, so the spokes share
unequally. Current enters at the pad's drill circle and leaves along one
edge of the plane.

| Figure | FEMM | FEMM, coarser | FYPA, default mesh | Error | FYPA, 0.15 mm | Error |
|---|---|---|---|---|---|---|
| Resistance, pad to plane edge | 1.77833 squares | 1.77731 squares | 1.75349 squares | -1.40 % | 1.76666 squares | -0.66 % |
| Current in the spoke towards the far edge | 0.29972 A | 0.29942 A | 0.30157 A | +0.62 % | 0.30062 A | +0.30 % |
| Current in the spoke away from it | 0.20666 A | 0.20630 A | 0.20528 A | -0.67 % | 0.20609 A | -0.28 % |
| Current in the spoke towards the near side | 0.23950 A | 0.23934 A | 0.23972 A | +0.09 % | 0.23931 A | -0.08 % |
| Current in the spoke towards the far side | 0.25388 A | 0.25319 A | 0.25343 A | -0.18 % | 0.25398 A | +0.04 % |

**Neck-down.** A 10 mm strip narrowing to 2 mm for 5 mm, with square inside
corners.

| Figure | FEMM | FEMM, coarser | FYPA, default mesh | Error | FYPA, fine mesh | Error |
|---|---|---|---|---|---|---|
| Resistance, end to end | 5.28507 squares | 5.28331 squares | 5.21615 squares | -1.30 % | 5.27964 squares (0.15 mm) | -0.10 % |
| Current density, middle of the neck | 14.2827 A/mm² | 14.2828 A/mm² | 14.2831 A/mm² | +0.00 % | 14.2827 A/mm² (0.075 mm) | -0.00 % |
| Current density in the neck, 1 mm from its mouth | 14.1226 A/mm² | 14.1288 A/mm² | 14.1153 A/mm² | -0.05 % | 14.1183 A/mm² (0.075 mm) | -0.03 % |
| Current density in the wide part, 2 mm before the neck | 4.7420 A/mm² | 4.7201 A/mm² | 4.7143 A/mm² | -0.58 % | 4.6944 A/mm² (0.075 mm) | -1.00 % |
| Current density in the wide part's dead corner | 1.3203 A/mm² | 1.3075 A/mm² | 1.2833 A/mm² | -2.80 % | 1.3120 A/mm² (0.075 mm) | -0.62 % |

Both programs give one current density per triangle, so a single point
moves by up to 1 % between FEMM's own two meshes; the last two rows are no
closer than that.

**Hatched pour.** A strip of square hatch, 0.2 mm tracks on a 0.6 mm pitch,
7.8 mm long and 4.8 mm wide, between two solid ends.

| Figure | FEMM | FEMM, coarser | FYPA, default mesh | Error | FYPA, fine mesh | Error |
|---|---|---|---|---|---|---|
| Resistance, end to end | 5.25845 squares | 5.25271 squares | 5.20228 squares | -1.07 % | 5.18856 squares (0.15 mm) | -1.33 % |
| Current density in the middle of a track | 17.8430 A/mm² | 17.8441 A/mm² | 17.8541 A/mm² | +0.06 % | 17.8706 A/mm² (0.075 mm) | +0.15 % |

This case found a fault, since fixed. **FYPA read the resistance of this
hatched pour 12.6 % low at the default mesh**, outside the 5 % pass mark.
The cause was the mesh, not the model: FYPA chose the element size for a
piece of copper from its outline alone, so the tracks of a hatch got one
element across however narrow they were, and the way current crowds round
the inside corners where tracks cross was not resolved. The error fell
steadily as the whole mesh was refined, which is how it was known to be the
mesh and nothing else.

The mesher now refines thin copper beside sharp inside corners to five
elements across, the rule a narrow track on its own already had
([solve-performance.md](solve-performance.md#narrow-copper-inside-a-pour)),
and the hatch reads 1.1 % low at the default mesh:

| Largest element | 0.6 mm (default) | 0.3 mm (Accurate) | 0.15 mm | 0.1 mm | 0.075 mm | 0.05 mm | 0.04 mm | 0.03 mm | 0.02 mm |
|---|---|---|---|---|---|---|---|---|---|
| Error against FEMM, before | -12.63 % | -12.44 % | -4.94 % | -3.02 % | -2.13 % | -1.16 % | -0.86 % | -0.55 % | -0.27 % |
| Error against FEMM, now | -1.07 % | -1.16 % | -1.33 % | -2.83 % | -2.13 % | -1.16 % | -0.86 % | -0.55 % | -0.27 % |

The worst is now a mesh set by hand to about half the track width (0.1 mm
here, 2.8 % low). It puts three or four elements across a track by itself,
which the mesher takes as resolved, so it refines only parts of the hatch
(0.1 mm) or none of it (0.075 mm and finer, where the two rows agree). At
every size the error is on the low side. The current in each track is right
at any mesh size, because the tracks share the current equally.

The neck-down and the thermal relief still read 1.3 to 1.4 % low at the
default mesh. They are not what this refinement is for: the neck is four
elements wide already, and the relief's spokes are too short to count as
thin copper; in both, the error is at the corners. See
[Known limits](#known-limits).

## Copper that is truly three-dimensional, against Elmer

The FEMM comparisons above are flat, or bodies of revolution. Three things
FYPA assumes can only be tested in full 3D: a layer is a sheet, a via's
current enters each layer evenly round its drill circle, and a component pad
is one voltage. For these FYPA is compared with **Elmer FEM 26.1**, the finite
element program of CSC, Finland (elmerfem.org), on solid models of the same
copper ([studies/elmer_cases.py](../studies/elmer_cases.py), asserted by
[test_study_elmer.py](../tests/test_study_elmer.py)).

Elmer shares nothing with FYPA: the plan view is meshed by gmsh and extruded
to quadratic wedges, thin slices through every copper layer. Each case is
solved on three meshes, each 1.5 times finer than the last, up to 250,000
wedges. The last refinement moves no resistance by more than 0.05 % and no
via current by more than 0.19 %, so the differences below are FYPA's.
Copper is 5.95e4 S/mm in both. Elmer is not needed to run the tests: its
answers are stored with their mesh sizes in
[studies/elmer_reference.json](../studies/elmer_reference.json), and
`studies/elmer_cases.py` prints the whole comparison. The planned pass mark
is 5 %.

**To see it for yourself**, open
[ExampleDesigns/KiCad_HeavyCopper](../ExampleDesigns/KiCad_HeavyCopper/README.md)
in FYPA. It is a KiCad board with three of these cases on it, all in 2 oz on
0.2 mm: the 5 x 5 array between planes and the ladder, which are the weak
case, and the straight-on layer change of a 0.3 mm trace, which is not. Its
copper is the copper Elmer was given, and every via reads as in the tables
below. ([test_kicad_heavy_copper.py](../tests/test_kicad_heavy_copper.py)
checks both.)

**In short.** In 1 oz copper, vias of ordinary size are inside the mark in
everything tried: the busiest via of every array within 0.4 %, every via within
2 %, resistance within 1.7 %. A single 0.1 mm microvia reads 7 % high. In 2 oz copper the busiest via reads 1.2 to
3.5 % low and the lightly loaded middle vias read high; heavy copper on a
thin dielectric is the weak case. Outside the mark whatever the copper:
the last half to one square of copper in a component pad is left out.

These comparisons changed FYPA. Until 22 Dec 2026 it held each via's drill
circle at one voltage, and this section showed what that cost; see
[What was changed](#what-was-changed-the-drill-circle).

**The set-up, checked first.** A plain bar and a square bend in 4 oz copper,
both exact by formula: Elmer is within 0.001 %. The four vias below were
already solved in FEMM: Elmer is within 0.02 % of it. The bend is 0.2 mm
wide and 0.14 mm thick, and FYPA reads it +0.14 %: nothing varies through
the thickness, so thick copper alone is no difficulty for a sheet.

| Case | Elmer | Its last two refinements | FYPA | FYPA against Elmer |
|---|---|---|---|---|
| One via: 35 µm copper, 0.3 mm drill, 25 µm plating, 1.5 mm dielectric | 1.7244 mΩ | +0.020 %, +0.010 % | 1.7304 mΩ | +0.35 % |
| One via: 140 µm copper, 0.3 mm drill, 25 µm plating, 1.5 mm dielectric | 1.3378 mΩ | +0.020 %, +0.010 % | 1.4102 mΩ | +5.40 % |
| One via: 70 µm copper, 0.3 mm drill, 25 µm plating, 0.2 mm dielectric | 0.4508 mΩ | +0.063 %, +0.031 % | 0.4781 mΩ | +6.05 % |
| One via: 35 µm copper, 0.1 mm drill, 12 µm plating, 0.1 mm dielectric | 1.2952 mΩ | +0.062 %, +0.044 % | 1.3878 mΩ | +7.15 % |

**Via arrays.** Vias of 0.3 mm drill at a 1 mm pitch. "Plane to plane": two
round planes 8 mm in radius, in at the rim of one and out at the rim of the
other. "Pad to plane": the top is only a square pad (3 or 5 mm), its whole
face held at one voltage. Amps are per amp through the array.

| Array | Resistance, Elmer | FYPA | Corner via, Elmer | FYPA | Centre via, Elmer | FYPA |
|---|---|---|---|---|---|---|
| 3 x 3, plane to plane, 35 µm, 1.5 mm | 0.4226 mΩ | +0.65 % | 0.12207 A | -0.15 % | 0.08773 A | +0.46 % |
| 3 x 3, plane to plane, 35 µm, 0.2 mm | 0.3060 mΩ | +1.13 % | 0.14479 A | -0.10 % | 0.04169 A | +0.75 % |
| 3 x 3, plane to plane, 70 µm, 0.2 mm | 0.1647 mΩ | +2.43 % | 0.13594 A | -1.77 % | 0.05899 A | +8.67 % |
| 3 x 3, pad to plane, 35 µm, 1.5 mm | 0.2783 mΩ | +0.37 % | 0.11718 A | -0.07 % | 0.09810 A | +0.18 % |
| 3 x 3, pad to plane, 35 µm, 0.2 mm | 0.1645 mΩ | +0.68 % | 0.13556 A | -0.14 % | 0.05987 A | +0.84 % |
| 3 x 3, pad to plane, 70 µm, 0.2 mm | 0.0941 mΩ | +2.46 % | 0.12676 A | -1.20 % | 0.07778 A | +4.30 % |
| 5 x 5, plane to plane, 35 µm, 1.5 mm | 0.2433 mΩ | +1.07 % | 0.05963 A | -0.39 % | 0.02066 A | +1.20 % |
| 5 x 5, plane to plane, 35 µm, 0.2 mm | 0.1943 mΩ | +1.65 % | 0.08775 A | -0.06 % | 0.00355 A | +1.50 % |
| 5 x 5, plane to plane, 70 µm, 0.2 mm | 0.1027 mΩ | +2.40 % | 0.07802 A | -3.46 % | 0.00777 A | +21.52 % |
| 5 x 5, pad to plane, 35 µm, 1.5 mm | 0.1469 mΩ | +0.78 % | 0.05161 A | -0.23 % | 0.02793 A | +0.49 % |
| 5 x 5, pad to plane, 35 µm, 0.2 mm | 0.1025 mΩ | +1.23 % | 0.07764 A | -0.15 % | 0.00805 A | +1.87 % |
| 5 x 5, pad to plane, 70 µm, 0.2 mm | 0.0563 mΩ | +2.18 % | 0.06641 A | -3.04 % | 0.01516 A | +11.19 % |

In 1 oz copper every via of every array is inside 2 %. In 2 oz on 0.2 mm the
corner via, which decides whether the array is big enough, reads 1.2 to
3.5 % low, and the middle vias read high by up to 22 % of their own small
current, or 0.5 % of the array's. What is left there is the hole itself,
which FYPA does not cut out of the sheet, and the barrel, which it counts
half a layer too long at each end; both grow with the copper's thickness.
The second is also why resistance reads 0.4 to 2.5 % high. Part of that is
the mesh at the rim: on the 5 x 5 between planes in 2 oz the model's own
exact answer is 1.1 % high, a 0.075 mm mesh reads 1.2 %, and the KiCad
board, whose pads mark the rim, reads 1.0 % at the default mesh.

**Current passing a field of vias.** Two planes joined by a regular grid of 0.3 mm vias, both fed alike, so the
vias carry nothing and only stand in the way.

| Pitch | Copper | Dielectric | No vias at all | Elmer | FYPA | FYPA against Elmer |
|---|---|---|---|---|---|---|
| 1 mm | 35 µm | 1.5 mm | 2.4010 mΩ | 2.4347 mΩ | 2.3998 mΩ | -1.43 % |
| 0.6 mm | 35 µm | 1.5 mm | 2.4010 mΩ | 2.4960 mΩ | 2.4054 mΩ | -3.63 % |
| 1 mm | 70 µm | 0.2 mm | 1.2005 mΩ | 1.2787 mΩ | 1.1999 mΩ | -6.16 % |

Real vias raise a plane's resistance a little (1 to 7 % here). FYPA has them
do nothing, because the hole is not cut out of the sheet, so it reads low by
that much. It applies only to the ground the vias cover, not to the whole
plane.

The closed forms and the FEMM via array earlier on this page did not find
the old fault: their references held the drill circle at one voltage too.
Only a 3D solve could.

**The ladder of eight vias** ([Via current](#via-current)) as a solid model.
The first column is copper and dielectric.

| Ladder | Resistance, Elmer | FYPA | End via, Elmer | FYPA | Second via, Elmer | FYPA | Fourth via, Elmer | FYPA |
|---|---|---|---|---|---|---|---|---|
| 35 µm, 1.5 mm | 8.5118 mΩ | -0.31 % | 0.36692 A | -0.31 % | 0.09781 A | +0.55 % | 0.00877 A | +2.48 % |
| 70 µm, 1.5 mm | 4.4468 mΩ | -1.06 % | 0.31169 A | -1.28 % | 0.11846 A | +0.91 % | 0.02308 A | +5.85 % |
| 70 µm, 0.2 mm | 4.1689 mΩ | -1.28 % | 0.44116 A | -1.90 % | 0.05192 A | +12.09 % | 0.00080 A | +48.59 % |

The resistance and the end vias, which carry most of the current, are within
2 % and read low. The inner vias read high: by up to 2.5 % of their own
current in 1 oz, 5.9 % in 2 oz on 1.5 mm, and 49 % (0.04 % of the ladder's)
in 2 oz on 0.2 mm, where the second via, at 12 % high, is out by 0.6 % of
the ladder's.

**A pad under a component lead.** A 1.5 x 0.6 mm pad at the end of a 2 mm
trace; a gull-wing lead 0.4 mm wide and 0.2 mm thick, its 0.8 mm foot 0.3 mm
in from where the trace arrives, on 50 µm of solder. Solder is taken as
7.7e3 S/mm (SAC305) and the lead as 3.6e4 S/mm (C194 alloy); both are
handbook figures. FYPA holds the whole pad at one voltage, so its resistance
stops at the pad's edge. Where the current goes up the lead, it is compared
with the board copper's share of Elmer's loss; where it crosses the pad to
a second trace, with the whole.

| Trace | Copper | Solder | Current | Elmer | FYPA | Error | Missing | Pad's voltage range |
|---|---|---|---|---|---|---|---|---|
| 0.3 mm | 35 µm | fillets | up the lead | 3.4673 mΩ | 3.2180 mΩ | -7.19 % | 0.249 mΩ (0.52 squares) | 0.44 mV per A |
| 0.3 mm | 35 µm | under the foot | up the lead | 3.6055 mΩ | 3.2180 mΩ | -10.75 % | 0.388 mΩ (0.81 squares) | 0.53 mV per A |
| 0.6 mm | 35 µm | fillets | up the lead | 1.8193 mΩ | 1.6016 mΩ | -11.97 % | 0.218 mΩ (0.45 squares) | 0.37 mV per A |
| 0.3 mm | 140 µm | fillets | up the lead | 0.9157 mΩ | 0.8045 mΩ | -12.14 % | 0.111 mΩ (0.93 squares) | 0.16 mV per A |
| 0.3 mm | 35 µm | fillets | crosses the pad | 7.2151 mΩ | 6.4477 mΩ | -10.64 % | 0.767 mΩ (1.60 squares) | 0.84 mV per A |

The copper between the pad's edge and the lead is missing from FYPA: half a
square to one square of the layer per pad, 0.11 to 0.39 mΩ here, and 1.6
squares if the current crosses the pad. The percentage depends on how long
the trace is (2 mm here); the milliohms do not. This is on the optimistic
side. FYPA also leaves out the solder and the lead themselves, by design:
0.04 to 0.08 mΩ and 0.32 mΩ here on 1 oz.

**A narrow trace changing layer.** Two 2 mm traces joined by one via (0.3 mm
drill, 0.6 mm pads), where the copper is up to two thirds as thick as the
trace is wide.

| Trace | Copper | Dielectric | Lower trace | Elmer | FYPA | FYPA against Elmer |
|---|---|---|---|---|---|---|
| 0.3 mm | 35 µm | 1.5 mm | straight on | 7.2418 mΩ | 7.2431 mΩ | +0.02 % |
| 0.3 mm | 70 µm | 1.5 mm | straight on | 4.2412 mΩ | 4.2460 mΩ | +0.11 % |
| 0.3 mm | 140 µm | 1.5 mm | straight on | 2.7347 mΩ | 2.7883 mΩ | +1.96 % |
| 0.3 mm | 140 µm | 1.5 mm | turns back | 2.7347 mΩ | 2.7883 mΩ | +1.96 % |
| 0.2 mm | 140 µm | 1.5 mm | straight on | 3.4438 mΩ | 3.4962 mΩ | +1.52 % |
| 0.3 mm | 70 µm | 0.2 mm | straight on | 3.2385 mΩ | 3.2344 mΩ | -0.13 % |
| 0.3 mm | 140 µm | 0.2 mm | straight on | 1.7259 mΩ | 1.7767 mΩ | +2.95 % |

Within 0.2 % in 1 and 2 oz. In 4 oz it reads 1.5 to 3.0 % high, because the
barrel is counted half a layer too long at each end.

**What was not covered.** Filled and capped vias, a via at the edge of a
plane, planes with clearance holes round other nets' vias, copper with
sloping etched sides, and solder voids.

### What was changed: the drill circle

FYPA used to tie the whole drill circle to one voltage on each layer, as if
it were a disc of perfect conductor. Current passing a via was then shorted
across it. The real thing is a hole with a thin plated wall. FYPA now feeds
the via's current into the sheet evenly round the circle and takes the mean
voltage there as the barrel's end, so the copper inside the circle conducts
like any other. The two models on the same cases:

| Case | Drill circle at one voltage | Fed round the circle (now) |
|---|---|---|
| Busiest via of an array, 1 oz | -0.6 to -3.5 % | -0.1 to -0.4 % |
| Busiest via of an array, 2 oz | -2.4 to -6.7 % | -1.2 to -3.5 % |
| Centre via of a 5 x 5, 1 oz on 0.2 mm | +26 and +46 % | +1.9 and +1.5 % |
| Resistance of an array | -0.5 to +1.5 % | +0.4 to +2.5 % |
| Plane crossed by a field of vias | -14 to -34 % | -1.4 to -6.2 % |
| Ladder, resistance | -3.5 to -4.5 % | -0.3 to -1.3 % |
| Layer change, 1 and 2 oz | -1.1 to -1.7 % | -0.1 to +0.1 % |
| Layer change, 4 oz | +0.7 to +1.5 % | +1.5 to +3.0 % |

Two rows are worse: the resistance of an array and the layer change in 4 oz.
In both the old model's short across the circle happened to cancel
part of the over-long barrel. The error that is left is on the pessimistic
side.

The cause had been isolated before the change. Elmer was given the old
model (a solid conductor in the drill circle on each layer, a barrel from
layer centre to layer centre) for the first array in the table above, and FYPA
still agrees with it within 0.06 % on every share when its vias are solid.

Some vias are solid, and are still held at one voltage: a hole with a pin
soldered in it, a via filled with copper or conductive paste, one plated
shut. So is a via inside a component pad (it is part of the pad), and one
whose drill circle is cut by a pad's edge, holds a point contact, or
overlaps another via.

## Geometry against Altium's Gerbers

The copper FYPA meshes is compared with the Gerbers Altium itself writes for
the Sandbox board, layer by layer. The reference set and the exact board
revision it came from are kept together in
[tests/fixtures/sandbox_gerbers](../tests/fixtures/sandbox_gerbers), so the
comparison always uses a matched pair:

    uv run python tools/geometry_vs_gerber.py

FYPA's copper for each net, as the solver meshes it, is unioned per layer
and laid over the Gerber film. Both sides turn arcs into straight segments,
so the pass marks are applied with both tessellated finely (chord error
under 0.1 µm); what is left is real difference.

| Layer | FYPA area | Gerber area | Difference | Worst edge |
|---|---|---|---|---|
| Top | 3325.9948 mm² | 3325.9635 mm² | 0.0031 % | 1.8 µm |
| Bottom | 31192.0250 mm² | 31192.0246 mm² | 0.0000 % | 0.3 µm |

Pass marks: under 0.1 % of the area, no edge more than 10 µm out. The
residual sits only on curved edges (the 1.8 µm is the Gerber renderer's
32-segment round end on a 2 mm track). A check that the measure is not blind:
the same copper moved 15 µm sideways fails both marks by 15 µm.

At FYPA's normal settings (arcs to a 25 µm chord, round features as
32-segment circles) two polygonisations of the same arc differ by up to
20 µm at an edge. Against the true shape this costs 0.1 % of the Top
layer's area (mostly two 10 mm and 20 mm wide full-circle arcs) and moves an
arc-heavy route's resistance by about 0.2 %, the same on every route.

**The same board through the Gerber importer.** The resistance between the
same two pad patches, on the copper of the Altium project and on the copper
FYPA's Gerber importer builds from the same films (same solver, mesh and via
model). Compare the two columns with each other; they are the comparison
tool's own figures, not the drops read at the pad centres elsewhere on this
page.

| Structure | Altium route | Gerber route | Difference |
|---|---|---|---|
| `P1V_1W100L` | 47.1166 mΩ | 47.1166 mΩ | 0.000 % |
| `P1V_1W50L` | 23.4851 mΩ | 23.4851 mΩ | 0.000 % |
| `P1V_1W10L` | 4.5800 mΩ | 4.5800 mΩ | 0.000 % |
| `P1V_10W100L` | 5.2718 mΩ | 5.2718 mΩ | +0.001 % |
| `P1V_VIA`, two layers and two vias | 15.0173 mΩ | 15.0173 mΩ | 0.000 % |
| `P1V_ARC` | 97.5691 mΩ | 97.5743 mΩ | +0.005 % |
| GND pour, farthest pads | 1.6362 mΩ | 1.6362 mΩ | 0.000 % |

Each via of `P1V_VIA` carries 1.0000 A on both routes. The remaining Sandbox
structures (trace, region, fill, manual pour, single-net) agree to 0.001 %.

**Board outline on copper films.** CAD tools can add the board outline to
every plot (in Altium, the Board layer). On a copper film that stroke is not
copper. The Gerber importer leaves out any stroke on a copper film that the
outline film it was given also has (same ends and width), and says so in the
Messages tab ("Ignored the board outline drawn on 2 copper films ...").
Copper that only runs along the edge is kept, and with no outline film
mapped nothing is left out. Before this rule the stroke became a 0.1 mm ring
of copper round the board (74 mm² on the Sandbox's Top, 37 mm² outside the
board joined to the GND pour on Bottom); with it, the importer's Bottom
copper equals the Altium route's exactly and Top differs only by arc
tessellation (0.005 %).

**Not yet covered.** The reference Gerbers predate the Sandbox's internal
planes and the via strip along its top edge, and were made without NC
drill files, so the two planes (L2, L3), the via structures and drill-file
vias on the Gerber route are not compared yet. The
test skips with instructions when the example board no longer matches the
fixture.

### The KiCad Sandbox against KiCad's Gerbers

The same comparison, with the same pass marks, for the KiCad example board
against the copper Gerbers KiCad 10.0.9 writes for it (KiCad 9.0.6 plots the
same shapes). It is asserted by
[test_kicad_copper_vs_gerber.py](../tests/test_kicad_copper_vs_gerber.py),
and the films are in
[tests/fixtures/kicad_sandbox_gerbers](../tests/fixtures/kicad_sandbox_gerbers).

| Layer | FYPA area | Gerber area | Difference | Worst edge |
|---|---|---|---|---|
| F.Cu | 15.8657 mm² | 15.8657 mm² | 0.0073 % | 0.5 µm |
| B.Cu | 647.9845 mm² | 647.9845 mm² | 0.0000 % | 0.5 µm |

Until 22 December 2026 this board's GND zone held a fill but no zone
outline, which KiCad never writes. FYPA solved the fill as a full pour while
KiCad 10 left it out of its Gerbers. The zone now has an outline and KiCad's
own fill. The copper is the same but for the four corners, which KiCad
rounds to 0.12 mm, and the load voltage moved by 0.03 µV. FYPA still solves
such a fill on another board, and now says so in Design issues.

## A self-check on every solve

A closed-form case shows the solver is right on a shape with a known answer.
It cannot show it is right on your board. Conservation laws go some of the
way: current and power must balance on any board, at any mesh size. FYPA
checks them after a solve (`fypa/selfcheck.py`; [when it
runs](#when-the-self-check-runs-and-what-it-costs) is a setting) and prints
the result in the design report under "Solve self-check" (appendix A) and in its JSON
under `self_check`. A balance that does not close adds a warning to the
report and to the Messages log.

| Check | What must hold | Limit |
|---|---|---|
| Current in the copper | The solver's own conductance matrix times the solved voltages is the current entering the copper at each mesh vertex. It must be zero at every vertex that is not under a pad, on a via's drill circle or a point contact. On each separate piece of copper the current in through its pads and vias must equal the current out. | 1 µA per amp of load current |
| Loads | The current the copper carries to a load's pads equals the load's set current. A load on several pads is checked on all of them together. | same |
| Vias and series resistors | The current into one end equals the current out of the other, and both equal the voltage across the part over its resistance. Hops of one via that share a drill circle are checked together on that layer. | same |
| Sources against loads | The solver's reference node carries no current, so the current out of the sources equals the current into the loads. | same |
| Current density against the solve | The copper loss summed from the current density map (the integral of ρJ²) equals `V'KV` from the solver's own matrix. This ties the map to the terminal voltages. | 0.01 % of the copper loss |
| Power into the copper | The power the pads and vias put into the copper equals that loss. | 0.01 % of the copper loss |
| Sliver triangles | How many triangles reached the cotangent clamp, and their share of the copper area. Reported, not judged. | - |

The matrix is rebuilt from the mesh with the weights the solve used, the
sliver clamp included, and with each triangle's own conductance after an
electrothermal solve. Which vertices are pads is worked out again with the
solver's own code.

**Not checked.** A voltage source or regulator: the solve does not keep its
current. A resistor with an end on a node that has no copper (the links that
tie the pads of a multi-pad terminal together). Any part on a pad that also
carries a source, a regulator or such a link. Each is counted as "not
checked" with its reason. A solution whose pads cannot be reproduced (one
saved by an older version) is "not checked", never a warning.

**What real solves give** (default mesh):

| | Sandbox | KiCad Sandbox |
|---|---|---|
| Triangles | 1,136,169 | 12,390 |
| Load current and the limit it sets | 19 A, 19 µA | 1 A, 1 µA |
| Worst current at a vertex away from pads and vias | 7.0 pA | 26.8 pA |
| Worst net current of one piece of copper | 0.08 nA | 0.28 nA |
| Loads checked, worst mismatch | 19 of 19, 34.8 nA | 1 of 1, 13.3 nA |
| Vias and series resistors checked, worst mismatch | 72 of 76, 73 pA | 2 of 2, under 0.1 pA |
| Not checked | 4 pad links to a node with no copper, 19 voltage sources | 1 voltage source |
| Reference-node current | 74.8 nA | 27.7 nA |
| Copper loss | 256.79 mW | 15.985 mW |
| Loss from the current density map against `V'KV` | equal to 16 figures | equal to 16 figures |
| Power into the copper against the loss | 8.5e-12 | 3.4e-11 |
| Triangles at the clamp | 0 | 0 |
| Time taken | 0.34 s | 0.005 s |

The check also passes on every code-built validation board, on an
electrothermal solve and on a board with a regulator
([test_selfcheck.py](../tests/test_selfcheck.py)). The same tests show that
it notices a fault: a 10 nV change at three vertices, a load current 0.1 %
out, a via resistance 5 % out and a current density map 1 % out are each
flagged. So is a map worked out with unheated copper after an
electrothermal solve (6.1 % out on the via ladder at an 82 K rise), the
fault this check found (see [Known limits](#known-limits)).

**Round-off.** The balances close to the round-off of the arithmetic, not to
zero, and that round-off is set by the rail voltage and the size of a pad,
not by the load current. The KiCad Sandbox's 5 V pad of 1,030 vertices
read 142 nA until 15 seed points one rounding step inside a copper edge
were left out of its mesh (see [Known limits](#known-limits), item 4);
it now reads 13.3 nA. On a board with a high voltage and almost no load current a figure can exceed
1 µA per amp with nothing wrong. Each figure is allowed 64 times the
round-off of its own equation on top of the limit, and the report says so
when that allowance was needed.

**Reciprocity** (test only). On a two-layer board with three vias the voltage
at pad B from 1 A injected at pad A equals the voltage at A from 1 A at B:
167.909299 µV both ways.

### When the self-check runs, and what it costs

The check runs when a solve is packaged, not when the report is made. When
is a setting: **Settings > Solver > Performance and GPU > Solve
self-check**, or `--self-check` on `FYPA.py solve` and `check`.

| Settings | `--self-check` | What it does |
|---|---|---|
| Every solve | `always` | Checks after every solve |
| Skip value-only re-solves (default) | `normal` | Checks after every solve that meshes; skips a value-only re-solve |
| Off | `off` | Never checks |

A **value-only re-solve** is a solve that reused the mesh of the solve
before it in the same process, because the copper, the terminals and the
mesh settings had not changed. Only values had: a load current, a voltage, a
resistance, a copper thickness or resistivity. That covers a What-If that
moves no copper, the second and later `check --load-scale` levels, and a
Re-run after such an edit. A design's first solve, a What-If with added
vias, a new mesh size and every solve in a separate process mesh again, so
they are checked. The passes of one solve (adaptive SMPS gain, diode curves)
count as one solve. The report's worst case and copper sensitivity are
worked out within a solve and are not re-solves.

A skipped check is reported as "Skipped (value-only re-solve)", with status
`skipped` and the reason in the JSON and no figures. It is not a pass. The
rule looks only at the mesh, so if the check was off for the solve that
meshed, turning on the default does not check the re-solves that follow;
choose *Every solve* for that.

`--self-check` wins over everything else. Without it, `FYPA_SELFCHECK=0` in
the environment turns the check off, whatever Settings says.

**Cost** (default 0.6 mm mesh, 20 logical CPUs, median of 9 fresh processes
with the check on and 9 with it off, alternating; the range is in brackets).
"First solve" is building the problem, meshing, solving and packaging,
without reading the design files.

| Board | Triangles | Vias and series parts | Check | First solve without it | Check adds |
|---|---:|---:|---|---|---:|
| KiCad Sandbox | 12,443 ¹ | 2 | 0.005 s (0.004 to 0.006) | 0.18 s (0.16 to 0.25) | 3 % |
| Sandbox | 1,136,169 | 76 | 0.34 s (0.27 to 0.47) | 4.03 s (3.25 to 4.59) | 8 % |
| Board 3 | 1,597,938 | 4,455 | 0.72 s (0.70 to 1.12) | 3.73 s (3.67 to 4.84) | 19 % |
| Board 4 | 3,402,839 | 9,064 | 1.57 s (1.55 to 1.63) | 8.19 s (8.11 to 8.28) | 19 % |
| Board 5 | 507,592 | 1,170 | 0.55 s (0.29 to 0.59) | 3.05 s (3.00 to 3.39) | 18 % |
| Board 6 | 33,796 | 93 | 0.15 s (0.15 to 0.36) | 3.30 s (3.21 to 3.46) | 5 % |

¹ Timed before the board's GND pour was filled again by KiCad (22 December
2026), which rounded its four corners. The mesh now has 12,390 triangles.

With the time to read the design files included it is 2 to 12 % of the
whole run. For your own board, allow 0.3 to 0.5 s per million triangles, the
higher figure with thousands of vias, plus up to about 0.4 s on a board with
many vias on nets that are not solved (Boards 5 and 6): the check works out
again which copper each via lands on, for the whole board.

On a value-only re-solve the solve itself is short, so the check weighs far
more. That is what the default saves:

| Board | Re-solve, every solve checked | Re-solve, default (skipped) | Saved |
|---|---:|---:|---:|
| Sandbox | 1.97 s | 1.63 s | 17 % |
| Board 3 | 1.05 s | 0.33 s | 69 % |
| Board 4 | 2.21 s | 0.64 s | 71 % |
| Board 5 | 1.02 s | 0.68 s | 33 % |
| Board 6 | 1.17 s | 0.80 s | 32 % |

In a five-level `check --load-scale` run, levels 2 to 5 together took 0.56 s
instead of 1.86 s on the Sandbox and 1.08 s instead of 4.09 s on Board 3.

### Mesh sensitivity

Current and power balance exactly on a coarse mesh too, so the self-check
does not measure discretisation error. `tools/mesh_sensitivity.py` does: it
solves a design at the default mesh and again with every element half the
size, and prints how far each load's voltage, each rail's largest via
current, peak current density and copper loss moved.

```sh
uv run python tools/mesh_sensitivity.py [design] [--divide N]
```

| Sandbox | 0.6 mm elements | 0.3 mm elements | Moved |
|---|---|---|---|
| Triangles | 1,136,169 | 4,350,294 | |
| Largest drop (J10 on P1V_ARC) | 99.4483 mV | 99.4554 mV | +0.007 % |
| Drop that moved most (J32 on P1V_NECK) | 2.4210 mV | 2.4405 mV | +0.80 % |
| Largest via current (P1V_VIA, P1V_VIAS) | 1.00000 A | 1.00000 A | 0.000 % |
| Copper loss, all rails | 256.7944 mW | 256.9242 mW | +0.051 % |
| Highest peak current density (P1V_ARC) | 136.5 A/mm² | 137.1 A/mm² | +0.4 % |
| Peak current density that moved most (P1V_NECK) | 17.5 A/mm² | 20.6 A/mm² | +17.8 % |

Voltage, via current and loss are settled at the default mesh: of the
nineteen loads, sixteen move their drop by 0.27 % or less. Three test
structures move more: P1V_NECK +0.80 % and P1V_HATCH +0.70 %, whose current
turns sharp inside corners, and P1V_VIA_RING +0.50 %, fed through a 1 mm
pad in the middle of a disc. The via currents of the three via
structures move by 0.03 % or less, and no via that carries a real share of
its rail moves by more; the one via current that moves further is a GND
via carrying 0.38 mA, which moves by 0.05 mA (12 % of almost nothing).
The report's peak current density moves by -0.7 % to +4.1 % on eighteen of
the twenty rails: fourteen by 1.3 % or less, and the four 1 mm test traces
by 3.9 to 4.1 %, their peak being on the edge of a small pad where the
default mesh is coarse (see [Peak current density](#peak-current-density)).
The other two are P1V_HATCH (+11.0 %) and P1V_NECK (+17.8 %): each peaks at
a sharp inside corner meshed coarser than the 0.05 mm² the peak is averaged
over, so the peak rises as the mesh resolves the corner (see
[Known limits](#known-limits), items 2 and 3).

Before the peak was made a mean over a fixed area it was the 99.9th
percentile of a layer's triangles, and moved by -32 % to +7 % on the same
two solves.

The solve quality presets move it less than that, because Accurate (0.3 mm)
keeps Standard's grading at pads and vias and its element count across
narrow copper. Measured on the two public examples (`FYPA.py solve
--quality ...`, then each rail's `peak_j_a_per_mm2` from `FYPA.py report`),
the largest change of any rail's peak from Accurate:

| Design | Standard | Draft |
|---|---|---|
| Sandbox | 0.2 % | 0.7 % |
| KiCad Sandbox | 0.0 % | 0.2 % |

Three of the Sandbox's twenty rails are left out of that row: P1V_NECK
(-15.1 % at both presets), P1V_HATCH (-0.2 % and -8.7 %) and P1V_HOLE
(-1.3 % and -2.4 %). The neck's and the hatch's peaks sit at sharp inside
corners, whose peak keeps rising as the mesh is refined (see
[Known limits](#known-limits), items 2 and 3). The three via structures move
by less than the row's figures.

## The rest of FYPA, one check each

The sections above test the DC copper solve in depth. Every other feature
gets one small check here, so that each has some evidence behind it. Where
the feature lives in the loader (schematic parameters, regulator gain, PATH
stages, worst case), the board is an Altium project built in code and goes
through the same path a real design takes, from the PDN_* parameters to the
Nodes table. Remote sense and the electrothermal strip are solver-level
cases. The What-If rows solve the Sandbox. Currents are read with the
Current Cut tool's arithmetic. `FYPA.py validate` prints these rows; the
cases are in `fypa/validation/coverage.py` and are asserted by
[test_validation_coverage.py](../tests/test_validation_coverage.py).

| Feature | Check | Reference | FYPA | Error |
|---|---|---|---|---|
| Regulators | Buck 12 V to 5 V at 85 %, output | 5 V | 5.0000 V | 0.00 % |
| Regulators | Buck input current, 1.505 A out | 5 × 1.505 / (12 × 0.85) = 0.7377 A | 0.7377 A | 0.00 % |
| Regulators | Buck power out / power from the source | 0.85 | 0.8500 | 0.00 % |
| Regulators | Same, adaptive gain, at the buck's own pins | 0.85 | 0.8505 | +0.05 % |
| Regulators | LDO 3.3 V output | 3.3 V | 3.3000 V | 0.00 % |
| Regulators | LDO input current = load + quiescent | 0.5 + 0.005 = 0.5050 A | 0.5050 A | 0.00 % |
| Regulators | Inverter 5 V to -15 V, output | -15 V | -15.0000 V | 0.00 % |
| Regulators | Inverter input current, 0.2 A load | 15 × 0.2 / (5 × 0.85) = 0.7059 A | 0.7059 A | 0.00 % |
| Regulators | Two-phase buck 12 V to 1 V, 10 A: each inductor | I / 2 = 5 A | 5.0000 A | 0.00 % |
| Regulators | Two-phase buck: each high-side FET | 1 / (12 × 0.9) × 10 / 2 = 0.4630 A | 0.4630 A | 0.00 % |
| Series parts | 0.1 ohm part at 2 A, voltage across | I R = 0.2000 V | 0.2000 V | 0.00 % |
| Diodes | Vf 0.45 V, R 0.05 ohm at 2 A | Vf + I R = 0.5500 V | 0.5500 V | 0.00 % |
| Diodes | Datasheet curve at 2 A | log interpolation, 525.26 mV | 525.26 mV | 0.00 % |
| Freewheel diode | Buck 24 V to 5 V, 2 A, diode current | (1 - 5/24) × 2 = 1.5833 A | 1.5833 A | 0.00 % |
| Freewheel diode | Switch pin current | 5/24 × 2 = 0.4167 A | 0.4167 A | 0.00 % |
| Remote sense | Source sensing at its 2 A load: load voltage | 5 V | 5.0000 V | 0.00 % |
| Remote sense | Rise at the source pins | I × 2 Rs × 18 mm / 1 mm = 34.574 mV | 34.576 mV | +0.01 % |
| Remote sense | Regulator sensing at its load: load voltage | 3.3 V | 3.3000 V | 0.00 % |
| Electrothermal | 2 A strip, h = 20 W/(m² K): peak rise | closed-form fixed point, 26.51 K | 26.62 K | +0.43 % |
| Electrothermal | Hot resistance | R20 (1 + alpha dT) = 26.246 mΩ | 26.246 mΩ | 0.00 % |
| What-If | Sandbox Top copper 1 oz to 2 oz: strip drop ratio | t1 / t2 = 0.5 | 0.5000 | 0.00 % |
| What-If | Board at 85 °C: strip drop ratio | 1 + 0.00393 × 65 = 1.2554 | 1.2554 | 0.00 % |
| What-If | Board at 85 °C: via barrel ratio | 1.2554 | 1.2554 | 0.00 % |
| What-If | Plating 25 to 35 µm: via barrel ratio | wall areas, pi t (2r - t): 0.7576 | 0.7576 | 0.00 % |
| Worst case | 5 V ±5 %, load after a series part: lowest | lowest of 4 corners solved outright, 4.5812 V | 4.5812 V | 0.00 % |
| Worst case | LDO input: lowest | 4 corners, 4.5791 V | 4.5791 V | 0.00 % |
| Worst case | Load on the LDO (3.3 V ±2 %): lowest | 4 corners, 3.2371 V | 3.2371 V | 0.00 % |
| Worst case | Load after the series part: highest | 4 corners at light load, 5.2500 V | 5.2500 V | 0.00 % |
| Sensitivity | Copper value summed over the board, 1 A load | central difference of 2 outright solves, 25.006 mV | 25.006 mV | 0.00 % |
| Sensitivity | Same, 0.5 A load | 5.0764 mV | 5.0764 mV | 0.00 % |

The rows at 0.00 % are circuit identities: the model must hold them exactly,
and they agree to better than one part per million. They show that each
feature does what the user guide says it does and that the parameters reach
the solve as written. They do not show that the model is right for a real
part: a regulator's efficiency, a diode's curve and the cooling coefficient
are inputs, and FYPA is only as good as those figures. The electrothermal
row checks the local cooling model, not the board thermal model, and the
worst-case rows check the linear model FYPA solves, in which a switching
regulator draws a fixed multiple of its output current whatever its input
voltage.

Not covered by these rows: reading remote sense from schematic parameters
(the case is built at solver level), the board-spreading thermal model, the
sensitivity figure for resistors and vias, gate drivers, the motor inverter
topology, buck-boost PATH stages and multi-channel regulators. The diode
model (forward voltage plus series resistance, or a datasheet curve
interpolated on a log scale) is checked against the model as written in the
code; the user guide does not yet describe it.

## AC against closed forms

The plane solve is checked against the textbook rectangular cavity: a
100 mm x 60 mm plane pair, 0.1 mm of FR-4 (εr 4.3, tan δ 0.02), two ports.

![FYPA plane solve against the analytic rectangular cavity](../screenshots/validation_cavity.png)

Across 600 points from 1 MHz to 2 GHz the two curves differ by at most
3.5 %, with the largest differences at the sharp minima.

### Resonances

`f(m,n) = c / (2√εr) · √((m/a)² + (n/b)²)`

| Mode | FYPA | Closed form | Error |
|---|---|---|---|
| (1,0) | 722.78 MHz | 722.86 MHz | -0.01 % |
| (0,1) | 1203.85 MHz | 1204.77 MHz | -0.08 % |
| (1,1) | 1404.59 MHz | 1404.99 MHz | -0.03 % |
| (2,0) | 1445.19 MHz | 1445.73 MHz | -0.04 % |
| (2,1) | 1880.58 MHz | 1881.92 MHz | -0.07 % |
| (3,0) | 2164.90 MHz | 2168.59 MHz | -0.17 % |

### Package and die loading at multiple ports

[test_acpdn_joint.py](../tests/test_acpdn_joint.py) uses a 10 milliohm
rail with one die behind 350 pH and a second probe at the board. At
100 MHz the transfer magnitude is 10 milliohms with no die capacitance
and 0.375030 milliohms with 200 nF. The expected complex transfer is
`R / (1 + s C (R + s L))`, with `s = j 2 pi f`. The test checks both
directions, both self terms and the exported file.

A separate eight-node circuit includes three packages on two linked board
nodes. The tests compare all complex entries and die currents against a
direct nodal solve at mixed and uniform reference points. They also cover
coincident plane connections, an ideal series resonance, capacitor removal
and regulator disconnection. These checks verify the circuit equations.
They do not establish the accuracy of a particular device's package data.

### Transfer impedance between the two ports

Reference: the cavity double sum over 120 x 120 modes with the same loss
model.

| Frequency | FYPA | Closed form | Error |
|---|---|---|---|
| 100 kHz | 696.57 Ω | 696.57 Ω | 0.00 % |
| 5 MHz | 13.932 Ω | 13.932 Ω | 0.00 % |
| 40 MHz | 1.7484 Ω | 1.7484 Ω | 0.00 % |
| 150 MHz | 490.49 mΩ | 490.49 mΩ | 0.00 % |
| 550 MHz | 343.90 mΩ | 343.90 mΩ | 0.00 % |
| 1.2 GHz | 1.0657 Ω | 1.0736 Ω | -0.73 % |

### Spreading inductance between via-sized ports

The plane pair's static inductance between two ports 10 mm apart in the
middle of the same board, against the double sum with each port a
uniform-current square of the same geometric mean radius. This is the term
that sets each capacitor's plane loop, and it depends on the port radius:
the port outline is meshed (as the Tier-2 solve and the DC solver mesh a
pad), so the result follows the via, not the element size.

| Port radius | Speed | Balanced | Accuracy | Double sum | Worst error |
|---|---|---|---|---|---|
| 0.15 mm | 165.84 pH | 166.40 pH | 166.97 pH | 169.78 pH | -2.3 % |
| 0.40 mm | 128.17 pH | 128.77 pH | 129.24 pH | 130.56 pH | -1.8 % |

(0.1 mm dielectric; the inductance scales with the thickness.)

### Low-frequency limit

| Case | FYPA | Closed form | Error |
|---|---|---|---|
| Plane capacitance, `ε0 εr A / h` | 2.2844 nF | 2.2844 nF | 0.00 % |
| Self impedance at 1 kHz, `1 / ωC` | 69.657 kΩ | 69.671 kΩ | -0.02 % |

### Lumped network against scikit-rf

The arithmetic that puts capacitors, their mounting inductance, the
regulator's R and L and the plane capacitance together, checked against
[scikit-rf](https://scikit-rf.org) 2.3.0, an open-source microwave network
library. scikit-rf cascades its own resistor, inductor and capacitor
elements as scattering parameters; FYPA adds admittances. The circuit is the
one in Figure 1-1 of Altera's PDN Tool User Guide (March 2009). The parts
are made up: 50 capacitors of six kinds, 1 nF to 330 µF, on a 1.3 mΩ, 14 nH
regulator.

| Case, 1 kHz to 1 GHz, 241 points | Range of \|Z\| | Worst difference |
|---|---|---|
| Lumped, at the planes | 0.66 mΩ to 3.7 Ω | 7e-13 |
| Lumped, through the device's vias and package | 0.82 mΩ to 1.5 Ω | 5e-13 |
| Four plane nodes in a row, capacitors on three, the regulator behind a ferrite bead (the N-port reduction of the plane levels) | 0.67 mΩ to 3.4 Ω | 1e-9 |

This proves the arithmetic and nothing more: both programs were given the
same values. It is **not** a comparison with the PDN Tool's own output, which
is still to be made (see
[Lumped impedance against the PDN Tool](#lumped-impedance-against-the-intel-pdn-tool)).
([studies/lumped_network.py](../studies/lumped_network.py), asserted by
[test_study_ac_references.py](../tests/test_study_ac_references.py).)

### Inductance against FastHenry

[FastHenry](https://github.com/ediloren/FastHenry2) (MIT) finds the
inductance of three-dimensional conductors by splitting them into filaments.
It shares neither method nor code with FYPA. Its answers are stored, so it
is not needed to run the tests
([studies/fasthenry_cases.py](../studies/fasthenry_cases.py), asserted by
[test_study_ac_references.py](../tests/test_study_ac_references.py)).

The pass marks were set before any comparison: 5 % for plane spreading,
where this page already claimed 2.3 %, and for one via pair, whose formula is
exact; 20 % for via pairs in parallel and 25 % for a whole capacitor
mounting, for which FYPA's documents claim no figure.

**Can the set-up be trusted?** On shapes with a formula FastHenry is within
0.05 %: a straight bar, two parallel bars, a rectangular loop, and a long
pair of barrels (749.54 against 749.53 pH/mm). Plane and mounting cases were
solved on three grids; the last refinement moved them by 0.5 % and 0.9 % at
most. Its iterative and direct solvers agree within 0.01 %. FYPA's models
are for current on the surface of the copper, so the references use 1 µm
copper at 10 GHz, where resistance and depth of current play no part.

**Plane spreading between two ports: inside its mark.** 30 x 20 mm planes.

| Ports | FastHenry | Tier 2 | Error | AC levels | Error |
|---|---|---|---|---|---|
| 0.15 mm radius, 10 mm apart, 0.1 mm dielectric | 186.08 pH | 180.92 pH | -2.8 % | 180.97 pH | -2.7 % |
| 0.40 mm radius, 10 mm apart | 146.47 pH | 143.00 pH | -2.4 % | 142.99 pH | -2.4 % |
| 0.15 mm radius, 3 mm apart | 123.49 pH | 118.82 pH | -3.8 % | 118.99 pH | -3.6 % |
| 0.15 mm radius, 10 mm apart, 0.5 mm dielectric | 912.23 pH | 904.60 pH | -0.8 % | 904.86 pH | -0.8 % |

About 1 % of each difference is FastHenry's own grid: the same grid solved as
a flat network reads 0.8 to 1.2 % above the exact double sum.

**Depth of the current in the planes: the AC levels are right, Tier 2 leaves
it out.** With 35 µm planes on a 0.1 mm dielectric the current also fills
part of the copper, which adds inductance until skin effect pushes it to the
facing surfaces. Ratio to surface current:

| Frequency | FastHenry | AC levels | Difference |
|---|---|---|---|
| 10 kHz | 1.22 | 1.23 | +1.0 % |
| 1 MHz | 1.22 | 1.23 | +0.8 % |
| 10 MHz | 1.20 | 1.20 | -0.4 % |
| 100 MHz | 1.08 | 1.07 | -1.3 % |

The via and mounting figures below are for the model described in
[cap_loop_inductance.md](cap_loop_inductance.md#tier-1---closed-forms). It
replaced two formulas that this comparison found wrong: an escape term
`μ0 h len / w`, which holds only for a strip much wider than its height above
the plane, and a factor `k / N` on `N` via pairs, with `k` 0.8. "Before"
in the next two tables is what those gave. The new model comes from published formulas and was not
fitted to these cases. Rows under **not used to develop it** are layouts for
which FYPA's answer was written down before FastHenry was run on them; they
are the honest test.

**Groups of vias: inside their marks.** Per millimetre of length, each net's
barrels in parallel. Barrels of 0.15 mm radius; 0.1 mm in the last two rows.

| Layout | FastHenry | FYPA | Error | Before |
|---|---|---|---|---|
| One pair, 1 mm apart | 749.5 pH/mm | 749.5 pH/mm | 0.0 % | -20 % |
| One pair, 2 mm apart | 1033.7 pH/mm | 1033.8 pH/mm | 0.0 % | -20 % |
| Two pairs, 2 mm from each other | 395.0 pH/mm | 396.2 pH/mm | +0.3 % | -24 % |
| Two pairs, 1 mm from each other | 437.3 pH/mm | 441.8 pH/mm | +1.0 % | -31 % |
| Two pairs, 0.5 mm from each other | 514.9 pH/mm | 532.0 pH/mm | +3.3 % | -42 % |
| Four pairs in a row, 0.5 mm pitch | 325.4 pH/mm | 340.1 pH/mm | +4.5 % | -54 % |
| **Not used to develop it** | | | | |
| Four vias in a 0.8 mm square, nets in turn | 345.0 pH/mm | 340.2 pH/mm | -1.4 % | -91 % |
| Three rail vias round one return via | 532.3 pH/mm | 531.5 pH/mm | -0.1 % | -25 % |

What is left is that current crowds to one side of a barrel when its
neighbours are close, which the model allows for between opposite nets only.

**The run along the surface: inside its mark.** A 0.5 mm strip:

| Height above the plane | FastHenry | FYPA | Error | Before |
|---|---|---|---|---|
| 0.2 mm | 257 pH/mm | 261 pH/mm | +1.3 % | +95 % |
| 0.5 mm | 417 pH/mm | 422 pH/mm | +1.1 % | +201 % |
| 1.0 mm | 551 pH/mm | 556 pH/mm | +0.9 % | +356 % |

**Capacitor mounting: inside its mark.** A capacitor over a
plane pair, 0.3 mm drills, with the planes shorted 8 mm away. The 0402 rows
have 0.5 mm square pads 0.5 mm apart and a 0.1 mm plane pair unless they say
otherwise. FYPA's figure is
the sum of its escape, via and Tier 2 terms, which leaves out the capacitor
itself. In the reference a flat strip stands for the capacitor, and that
strip's own inductance over the plane has been taken off. "Error before" is
the model that gave each via one straight strip, against the same FastHenry
answers. The column before it leaves the plane pair out and compares the loop
over one plane with a second reference, described below.

| Layout | Planes below | FastHenry | FYPA | Error | Over one plane, against surface currents | Error before |
|---|---|---|---|---|---|---|
| 0402, vias in the pads | 0.2 mm | 293 pH | 283 pH | -4 % | -1 % | +1 % |
| 0402, vias in the pads | 1.0 mm | 798 pH | 788 pH | -1 % | -2 % | +2 % |
| 0402, vias off the pad ends | 0.2 mm | 666 pH | 687 pH | +3 % | 0 % | +3 % |
| 0402, vias off the pad ends | 0.5 mm | 1110 pH | 1144 pH | +3 % | 0 % | +3 % |
| 0402, vias off the pad ends | 1.0 mm | 1715 pH | 1747 pH | +2 % | 0 % | +2 % |
| 0402, 1 mm of 0.2 mm trace to each via | 0.2 mm | 1134 pH | 1253 pH | +11 % | +2 % | +5 % |
| 0402, vias beside the pads | 0.2 mm | 438 pH | 465 pH | +6 % | +1 % | +12 % |
| 0402, vias on both sides of each pad | 0.2 mm | 270 pH | 287 pH | +6 % | +2 % | +12 % |
| 0402, vias on both sides of each pad | 1.0 mm | 527 pH | 553 pH | +5 % | +1 % | +12 % |
| **Not used to develop the straight strips** | | | | | | |
| 0201, vias in the pads, 1.3 mm dielectric | 0.1 mm | 2033 pH | 2073 pH | +2 % | +3 % | +4 % |
| 0402, vias in the pads, 0.6 mm dielectric | 0.12 mm | 1019 pH | 1021 pH | 0 % | -1 % | +1 % |
| 0201, 0.15 mm trace off the pad ends | 0.1 mm | 502 pH | 536 pH | +7 % | +2 % | +7 % |
| 0201, vias on both sides of each pad | 0.3 mm | 342 pH | 389 pH | +14 % | +4 % | +10 % |
| 0603, two vias off each pad's end | 0.3 mm | 722 pH | 738 pH | +2 % | +2 % | -11 % |
| 0603, vias in the pads, 0.5 mm dielectric | 0.4 mm | 1091 pH | 1117 pH | +2 % | -1 % | 0 % |
| 0603, vias on both sides of each pad | 0.8 mm | 686 pH | 724 pH | +6 % | +2 % | +1 % |
| 0805, 0.3 mm trace beside each pad | 0.35 mm | 962 pH | 1048 pH | +9 % | +4 % | -3 % |
| 1206, three vias off each pad's end | 0.7 mm | 1183 pH | 1215 pH | +3 % | +1 % | -7 % |
| **Chosen after the plane gap was put right** | | | | | | |
| 0402, vias in the pads, 0.25 mm dielectric | 0.15 mm | 503 pH | 488 pH | -3 % | -1 % | -1 % |
| 0805, two vias in each pad, 0.3 mm dielectric | 0.5 mm | 713 pH | 724 pH | +2 % | 0 % | -4 % |
| 0603, 0.8 mm trace off the pad ends | 1.2 mm | 2041 pH | 2069 pH | +1 % | 0 % | -1 % |
| 0201, 0.2 mm trace beside each pad, 0.2 mm dielectric | 0.25 mm | 681 pH | 742 pH | +9 % | +3 % | +10 % |
| 1206, 0.5 mm trace beside each pad, 0.4 mm dielectric | 0.15 mm | 991 pH | 1057 pH | +7 % | +3 % | -1 % |
| 0402, 0.3 mm trace off the pad ends, 0.9 mm dielectric | 0.1 mm | 1654 pH | 1746 pH | +6 % | +1 % | +5 % |
| **Chosen after the current was let spread** | | | | | | |
| 1206, one via in each pad | 0.1 mm | 253 pH | 258 pH | +2 % | 0 % | -13 % |
| 0402, vias on both sides of each pad, 0.2 mm dielectric | 0.1 mm | 382 pH | 397 pH | +4 % | +5 % | -1 % |
| 0805, two vias off each pad's end | 0.2 mm | 513 pH | 539 pH | +5 % | +2 % | -11 % |
| 0603, 0.3 mm trace beside each pad | 0.15 mm | 457 pH | 492 pH | +8 % | +3 % | -5 % |
| 1206, vias on both sides of each pad | 0.4 mm | 496 pH | 539 pH | +9 % | +3 % | -9 % |
| 0201, 0.8 mm of 0.15 mm trace to each via | 0.2 mm | 1123 pH | 1230 pH | +10 % | +2 % | +9 % |

FYPA's answers for the last six were written down before either reference was
run on them. Afterwards three things were changed: a coarser mesh, for speed,
which moved these answers by up to 0.7 %; a term for the thickness of the plane,
which is none here; and how a total is shared between escape and vias. The
other twenty-four answers were known while the model was made. Nothing in it is
fitted, but they are not a blind test of it.

The two references do not agree with each other: FastHenry reads lower, by up
to about 10 % on 0201 parts and thin traces, where its grid has few cells across the
copper (see [below](#the-same-mounting-on-a-real-board)). FYPA lies above
FastHenry there and within 5 % of the surface currents. Those have not quite
settled on 0201 parts either: they fell by 2 to 4 % at their last refinement
(1.6 % at most on the others), so FYPA may really be up to about 8 % high there.

**What was wrong: mostly the reference.** These mountings used to read 10 to
25 % high. Most of that was in how the FastHenry models joined a barrel to
a pad. Every grid node within the barrel's circle was tied to its rim, so the
current could step across the barrel's 0.3 mm for nothing, and the loop
came out short. That took 1 to 10 % off the reference, most where the planes
are deep. The barrel now meets the sheet at the eight points of its rim, and
the sheet carries on across it.

A second method was needed to say which is right.
[studies/mount_surface_check.py](../studies/mount_surface_check.py) solves
the same pads and vias over one infinite plane from the currents on the
surface of closed barrels, with nothing tied. It shares no code with either
program, and is within 0.7 % of the formula for a long pair of barrels. FYPA's
present model is of the same kind, though, so a fault in the method would
be in both; FastHenry is the reference of another kind. The
capacitor's strip is included in these figures:

| Over one plane | Surface currents | FastHenry, rim | FastHenry, tied (old) | FYPA |
|---|---|---|---|---|
| 0402, vias in the pads, 0.2 mm | 258 pH | 251 pH (-3 %) | 222 pH (-14 %) | 256 pH (-1 %) |
| 0402, vias in the pads, 1.0 mm | 923 pH | 914 pH (-1 %) | 824 pH (-11 %) | 909 pH (-2 %) |
| 0402, vias off the pad ends, 0.2 mm | 660 pH | 638 pH (-3 %) | 606 pH (-8 %) | 662 pH (0 %) |
| 0402, vias off the pad ends, 1.0 mm | 1875 pH | 1849 pH (-1 %) | 1713 pH (-9 %) | 1870 pH (0 %) |

So the FastHenry figures in the mounting table may still be 1 to 3 % low on
these, and more on the smallest copper.

**What was wrong in FYPA: the plane gap.** Each barrel was charged half of the
gap between the planes, in the form for a pair of barrels. In fact one net's
barrels stop on the nearer plane, only the other net's cross the gap, and the
field round those is already in Tier 2 from the edge of its port outwards.
Only what lies between the barrel and that edge is now added (see
[cap_loop_inductance.md](cap_loop_inductance.md#tier-1---closed-forms)). It
took 3 to 22 pH off the mountings with a 0.1 mm gap and up to 158 pH with a
thicker one, and added 7 pH to the 0201 on 1.3 mm. A Tier 2 solve with its
port at the crossing barrel alone, averaged over the barrel being on either
side of the part, gives the same total within 1.5 %.

**What was wrong in FYPA: how the current crosses the pad.** Each via had one
straight strip from the pad's inner edge. Vias beside a pad were charged for a
detour the current does not make, up to 12 % high. Several vias off a
pad's end were each given copper they share, 7 to 11 % low. One via in a large
pad was not charged for the current closing in on it: 13 % low on a 1206, and
more on the bigger parts of real boards, where planes are close. Now the pads,
the runs and the part are one sheet of triangles and the current finds its
own way over it
([cap_loop_inductance.md](cap_loop_inductance.md#tier-1---closed-forms)).

**What is left.** A long thin trace reads 2 % high against surface currents
and about 10 % against FastHenry, because the mesh is kept coarse for speed.
That is the cautious side. Vias in the pads of a small part read 1 to 4 % low.
Copper the sheet cannot describe (vias whose holes overlap, more than sixteen
vias, no pad outlines) still gets the straight strips, with the errors in the
last column. On copies of two real boards that happened to none of 44
capacitors.

### The same mounting on a real board

**To see it for yourself**, open
[ExampleDesigns/KiCad_CapMounting](../ExampleDesigns/KiCad_CapMounting/README.md)
in FYPA. It is a KiCad board with one 0402 mounted five ways, copied from the
rows of the table above that have planes 0.2 mm below. The answers are printed on it.

The cases above have copper with no thickness, small planes and square via
lands. A board does not, so these five were solved again for the board
([studies/cap_board_cases.py](../studies/cap_board_cases.py)): its own planes,
35 µm copper drawn as closed shells, round lands, and the hole of the load's
return via. FYPA's figures are those of its Capacitors tab: escape, cap vias
and cavity spreading, without the device's own vias.

| | Layout | FastHenry | FYPA | Error |
|---|---|---|---|---|
| C1 | vias in the pads | 286 pH | 271 pH | -5.4 % |
| C2 | vias off the pad ends | 655 pH | 656 pH | +0.2 % |
| C3 | vias beside the pads | 427 pH | 431 pH | +1.0 % |
| C4 | vias on both sides of each pad | 256 pH | 259 pH | +1.3 % |
| C5 | 1 mm of 0.2 mm trace to each via | 1112 pH | 1151 pH | +3.5 % |

**All five are within 6 % and in the right order.** With a straight strip to
each via they read 2.5 % low to 12.6 % high, and C1 and C4 were swapped. The
sides of the copper, 35 µm high, carry current too: they take about 5 % off C5,
and FYPA now allows for them. C1 is the one that reads low, the optimistic
side.

**What the board found.** Two faults in FYPA that the cases above could not
show, both put right in December 2026:

* **The depth of the planes** was taken from the top of the outer copper to the
  middle of the plane, 0.2525 mm here. The current runs on the faces that look
  at each other, 0.2 mm apart. The cases gave both programs 0.2 mm. On this
  board it added 10 to 14 % and the five read 9 to 25.5 % high. The thinner
  the dielectric, the more it mattered.
* **The plane spreading followed the size of the clearance holes.** The part's
  port on the planes is a disc of the drill plus 0.25 mm all round. A hole of
  the same size met it at a few points only, and the spreading term read 2 to
  3.5 times too high. A hole just larger doubled the port, and it read 22 % low.
  The hole round a port's own via is now filled in, and the port keeps its
  size. The Impedance tab's plane model had the same fault on small planes.

Copies of this board with other clearances, C1:

| Clearance | Spreading before | Spreading now |
|---|---|---|
| 0.15 mm | 111 pH | 111 pH |
| 0.20 mm (the board) | 111 pH | 111 pH |
| 0.23 mm | 112 pH | 112 pH |
| 0.25 mm | 350 pH | 112 pH |
| 0.27 mm | 87 pH | 112 pH |
| 0.30 mm | 87 pH | 113 pH |

**A wide hole does add a little, and FYPA leaves it out.** FastHenry, with
wider holes in this board's planes:

| Clearance | C1, vias in the pads | C3, vias beside the pads |
|---|---|---|
| 0.2 mm | 292 pH | 426 pH |
| 0.3 mm | 304 pH (+4 %) | 434 pH (+2 %) |
| 0.4 mm | 323 pH (+11 %) | 448 pH (+5 %) |

FYPA's answer moves by 1 % or less from 0.2 to 0.3 mm. So with wide
clearances it reads lower against the truth than the table above says: C1
would be about 9 % low at 0.3 mm and 14 % low at 0.4 mm.

**The references in the table above are 1 to 3 % low**, as the surface currents
suggested. Its grids have no more than four cells across a pad. The same five
cases on the finer pads used here:

| Case | Less the strip, as above | On finer pads | FYPA | Error |
|---|---|---|---|---|
| C1, vias in the pads | 293 pH | 296 pH | 283 pH | -5 % |
| C2, vias off the pad ends | 666 pH | 675 pH | 687 pH | +2 % |
| C3, vias beside the pads | 438 pH | 449 pH | 465 pH | +4 % |
| C4, vias on both sides of each pad | 270 pH | 278 pH | 287 pH | +3 % |
| C5, 1 mm of 0.2 mm trace to each via | 1134 pH | 1163 pH | 1253 pH | +8 % |

The other twenty-five layouts have not been solved again.

**How good is the reference?** The last refinement of the grid moved the loops
by 1.2 % at most, which is 1.8 % of the answers. FastHenry's iterative solver does
not settle on closed shells, so its equations are written out and
solved by LAPACK; on a model FastHenry can solve itself the two agree to 2 parts in
a million. The sheets of current are 3 µm thick: with the 1 µm used above and
cells this small, rounding in FastHenry's own formulas moved answers by up to
5 %. With 5 µm one answer moved by 0.4 %. With every difference between board
and case switched off, and on the grid and sheets used above, the same code
gives the answers stored for the cases.
([test_kicad_cap_mounting.py](../tests/test_kicad_cap_mounting.py) checks the
board against the models, the errors, and the copper against KiCad's Gerbers.)

### What these AC checks do not cover

They test the plane-pair field solve on an ideal rectangle, the network
arithmetic, and the inductance of vias and of five capacitor sizes on
thirty layouts. They do not test the values that come from data: capacitor ESL
and ESR, whether a regulator behaves as R and L, or DC-bias derating. Nor
do they test coupling between plane pairs, planes with splits, or two
capacitors close together. Those are described,
with what is left out, in [pdn_impedance.md](pdn_impedance.md) and
[cap_loop_inductance.md](cap_loop_inductance.md), and they are what the
bench comparisons below are for.

## What accuracy to expect on a real board

FYPA solves the copper it is given. A manufactured board differs from the
drawing by the fabricator's tolerances, and those, not the mathematics, set
how closely a measurement will agree with FYPA. `tools/error_budget.py`
solves the Sandbox once as drawn, then moves one input at a time across its
published tolerance through the What-If machinery and reports the change.

### Tolerances used

The IPC figures are as quoted by fabricators; the standards themselves were
not read.

| Input | Range used | Source |
|---|---|---|
| Outer copper, finished (drawn 35.56 µm) | 33.4 µm (1/2 oz foil + plating, Class 2 min); 47.9 µm (1 oz foil + plating, Class 2 min) | IPC-6012E Table 3-15, as quoted by fabricators |
| Inner copper (drawn 35.0 µm) | 24.9 µm (1 oz foil after processing, min) | IPC-6012E Table 3-14, as quoted by fabricators |
| Via barrel plating (default 25 µm, Class 3 average) | 20 µm (Class 2 average min); 30 µm (assumed, no citable figure) | IPC-6012 Table 3-4 |
| Copper resistivity (default 1.68 µΩ·cm) | 1.7241 µΩ·cm (IACS annealed); 2.0 µΩ·cm (assumed plated copper, unverified) | IPC-TM-650 2.5.14 |
| Trace width | ±20 % of a 1 mm trace, the same ±0.2 mm on a 10 mm pour | IPC-A-600 acceptance limit, as quoted by a fabricator |
| Board temperature (operating condition) | 25 °C, 70 °C; alpha 0.00393 /°C | IPC-TM-650 2.5.14 |

### Change in FYPA's result, one input at a time (Sandbox, 1 A per structure)

| Input | Value | How | 1 mm x 100 mm drop | 10 mm x 100 mm drop | Two-via path drop (P1V_VIAS) | One-via path drop (P1V_VIA) | Peak J | Via current share |
|---|---|---|---|---|---|---|---|---|
| Outer copper | 33.4 µm | solved | +6.5 % | +6.5 % | +3.7 % | +5.9 % | +6.5 % | -0.1 % |
| Outer copper | 47.9 µm | solved | -25.8 % | -25.8 % | -14.6 % | -23.3 % | -25.8 % | +0.4 % |
| Inner copper | 24.9 µm | solved | 0.0 % | 0.0 % | -1.4 % | -0.3 % | 0.0 % | 0.0 % |
| Via plating | 20 µm | solved | 0.0 % | 0.0 % | +8.6 % | +1.9 % | 0.0 % | +0.2 % |
| Via plating | 30 µm (unverified) | solved | 0.0 % | 0.0 % | -5.7 % | -1.3 % | 0.0 % | -0.2 % |
| Resistivity | 1.7241 µΩ·cm | solved | +2.6 % | +2.6 % | +2.6 % | +2.6 % | 0.0 % | 0.0 % |
| Resistivity | 2.0 µΩ·cm (unverified) | solved | +19.0 % | +19.0 % | +19.0 % | +19.0 % | 0.0 % | 0.0 % |
| Trace width | -20 % / +20 % | analytic (R ~ 1/W) | +25.0 % / -16.7 % | +2.0 % / -2.0 % | - | - | - | - |
| Temperature | 25 °C / 70 °C | solved | +2.0 % / +19.7 % | +2.0 % / +19.7 % | +2.0 % / +19.6 % | +2.0 % / +19.6 % | 0.0 % | 0.0 % |

"Via current share" is the current in the P1V_VIAS via that carries part
of the 1 A (0.489 A). The largest via current (1.000 A, a series path) does
not change in any row. "Peak J" is the highest triangle on the board, on
`P1V_ARC` at a joint between two arcs (not the report's peak, which is a
mean over a small area); its absolute value depends on the mesh (see
[Peak current density](#peak-current-density)), but its relative change
here is meaningful.

### Combined (fabrication inputs at their larger excursion; temperature excluded)

| Stackup states | Statistic | 1 mm trace | 10 mm pour | Two-via path | One-via path | Peak J |
|---|---|---|---|---|---|---|
| Finished copper | root-sum-square | 26 % | 7 % | 10 % | 7 % | 6.5 % |
| Finished copper | worst case | 34 % | 11 % | 16 % | 11 % | 6.5 % |
| Foil weight only | root-sum-square | 36 % | 26 % | 17 % | 24 % | 26 % |
| Foil weight only | worst case | 53 % | 30 % | 27 % | 28 % | 26 % |

Verified tolerances only; including the two unverified rows raises the
foil-weight RSS to 26-41 %.

### What this means

- **Enter finished copper thickness.** A stackup that says "1 oz" on a
  plated outer layer can be 47.9 µm or more on the board, and FYPA will then
  read about 25 % high on drop and current density. This is the largest
  single effect.
- **Narrow traces are set by etching.** At the 20 % width acceptance limit
  a 1 mm trace's drop moves by up to 25 %; a 10 mm pour by 2 %. (The 20 %
  is an acceptance limit, not typical etch loss, which fabricators put at a
  few microns.)
- **Via paths are set by barrel plating.** Class 2 instead of Class 3
  plating adds 8.6 % to the two-via path.
- **How current divides is robust.** Via current shares move by under 1 %
  across every tolerance, because they depend on ratios of resistances.
  Peak current density at a fixed load current depends only on the
  thickness of the layer it sits on, not on resistivity or temperature.
- **Temperature is not a tolerance.** Enter the operating temperature; 70 °C
  adds about 20 % to every drop, and FYPA reproduces 1 + alpha (T - 20)
  exactly.

With finished copper entered and Class 3 plating, expect FYPA to agree with
a measured board to within about 10 % on pours and via paths. On narrow
traces, expect agreement within the fabricator's width tolerance.

**What a measured board looks like elsewhere.** A published study measured
a two-layer test board 4-wire and solved it in a commercial solver: the
solver was within 0.1 to 5 % of measurement on plain traces and 14 to 26 %
out on nets with many vias, and one net varied from 460.7 to 537.1 mV
across five boards of the same design (E. Einarsson, MSc thesis, Chalmers
University of Technology, 2025,
<https://odr.chalmers.se/items/3a402a0e-92d7-4fe8-8d83-56270fd2f845>). The
layout is published only as a figure, so it cannot be rebuilt as a test
here; it is quoted for scale. Board-to-board spread of that size is why
measured copper thickness matters more than the solver's last percent.

## Against measurement

Not yet recorded. The protocols are written so anyone with the equipment
can run them and add a row; results from other people's boards are welcome
as a GitHub issue or pull request.

### DC drop, 4-wire

The Sandbox board is designed for this: each test pour has a known
geometry and its own pads.

1. Fabricate the Sandbox board. Record the fab's stated finished copper
   weight; if you can, measure the actual thickness (a cross-section or the
   fab's report), because finished copper commonly differs from nominal by
   10 % or more and that is the largest error source.
2. Force 1.000 A through a pour from a bench supply in constant-current
   mode, through its source and sink pads.
3. Measure the voltage with a separate pair of probes on the same pads
   (Kelvin connection), using a meter that resolves 10 µV. Reverse the
   current and average the two readings to cancel thermoelectric offsets.
4. Note the board temperature. Copper changes by 0.39 % per °C; set the
   same temperature on FYPA's Properties tab.
5. Enter the measured copper thickness in FYPA, solve, and compare.

| Pour | Measured | FYPA | Difference | Copper thickness used | Temperature |
|---|---|---|---|---|---|
| `P1V_1W100L` | | | | | |
| `P1V_1W50L` | | | | | |
| `P1V_1W10L` | | | | | |
| `P1V_10W100L` | | | | | |

### Lumped impedance against the Intel PDN Tool

A cross-check of the lumped level against a widely used spreadsheet, with
no hardware needed.

No result yet. The tool is a spreadsheet, now published by Altera under a
licence packed with the download, which downloading or using the tool
accepts. That is for the person running the comparison to decide, so the
workbook was not opened for this page. Read the terms first, and check that
they allow this use and publishing the result. The network arithmetic has been checked another way
([Lumped network against scikit-rf](#lumped-network-against-scikit-rf)).

To make the comparison, download "Power Delivery Network (PDN) Tool - Device
agnostic" from Altera's PDN page
(altera.com/design/resource/power/pdn-network). FYPA's default MLCC library
is taken from PDN Tool 2.0, so use identical capacitor values, ESR, ESL,
mounting inductance and regulator R-L in both.

1. Pick a rail and list its capacitors by value and case size.
2. Enter them in the PDN Tool, with its plane spreading and BGA via terms
   removed so that only the capacitors and the regulator remain.
3. In FYPA, set the level to **Lumped** and export the curve as CSV.
4. Compare |Z| at the tool's frequency points.

| Rail | Frequency | PDN Tool | FYPA lumped | Difference |
|---|---|---|---|---|
| | | | | |

### Plane impedance, 2-port shunt VNA

The standard method for milliohm impedances.

1. Use a board with a plane pair and two test points on the rail close
   together (two SMA footprints, or probe pads over a power and ground via
   pair).
2. Calibrate the VNA (SOLT) to the cable ends. Connect port 1 and port 2 to
   the two test points, both across the rail and its return.
3. Measure S21 and convert: `Z = 25 · S21 / (1 - S21)` ohms.
4. Below a few hundred kilohertz the cable shields form a ground loop that
   reads high. Use a common-mode transformer or an isolating amplifier on
   one port.
5. Measure the bare board first, then with capacitors fitted. The bare
   board tests the plane solve alone; the populated board tests the
   capacitor and mounting models as well.
6. In FYPA, add a probe at the test point, run the plane model, and export
   the curve as CSV or Touchstone (or `FYPA.py export-z <design> --rail <rail>
   --level plane` from the command line).

| Board | Condition | Frequency range | Worst difference in a peak's frequency | Worst difference in a peak's height |
|---|---|---|---|---|
| | Bare | | | |
| | Populated | | | |

## Known limits

Faults and limits found during validation, stated plainly. Each says
whether it gives a wrong number or stops the program.

1. **Narrow copper inside a pour reads up to 3 % low** (it read 13 % low
   when this was found). The mesher chooses the element size for a piece
   of copper from its outline, so narrow copper inside a larger piece got
   one element across: a hatched pour of 0.2 mm tracks read 12.6 % low
   against FEMM (see
   [Shapes with no formula](#shapes-with-no-formula-against-femm)). Fixed
   for the copper that matters most: copper at most three elements wide,
   beside a sharp inside corner, in a current path, is now refined to five
   elements across, and that hatch reads 1.1 % low. What is left, each a
   wrong number on the optimistic side (too little drop) with no warning
   unless stated:
   - A mesh set by hand to about half the width of the narrow copper is
     refined only in parts: the same hatch reads 2.8 % low at 0.1 mm.
   - Copper four or more elements wide, and passages too short to count as
     thin, are not refined: the neck-down and the thermal relief still
     read 1.3 to 1.4 % low.
   - Thin copper with no sharp inside corner beside it (the web between
     two round clearances) is not refined: a plane of round holes with
     0.2 mm webs reads 1.1 % low against a 0.06 mm mesh of its own.
   - A stub that leads nowhere and a short web with the same wide copper
     at both ends are not refined.
   - One copper piece may gain at most 2,000,000 elements this way (a 40 x
     40 mm hatch of 0.2 mm tracks reaches that). Past it the copper is
     meshed fewer elements wide and reads lower, 2.3 % at 2.7 across on the
     test hatch. This one is reported: a warning in the solve log and the
     finding "Narrow copper is meshed coarser than intended" in the report.
   The refinement costs solve time where a board has such copper: up to
   9 % on six boards, on one with a lattice of webs under a BGA
   ([solve-performance.md](solve-performance.md#narrow-copper-inside-a-pour)).
   Asserted by [test_mesh_thin_copper.py](../tests/test_mesh_thin_copper.py)
   and [test_study_femm.py](../tests/test_study_femm.py).
2. **The report's peak current density is a mean over the hottest
   0.05 mm² of a layer's copper, not the highest point.** (Fixed: it was
   the 99.9th percentile of a layer's triangles, which read 1.47 x beside a
   hole whose true peak is 2.02 x and moved by -32 % to +7 % per rail on
   the Sandbox when the element size was halved. It now reads 1.93 x and
   1.96 x, and moves by -0.7 % to +4.1 %.) The `--j-limit` rule uses the
   same figure. What is left, and the report gives no warning of any of
   it:
   - A hot spot smaller than the area reads lower than its highest point:
     4 % low beside a 2 mm hole, 18 % beside a 0.5 mm hole, and on the
     Sandbox 25 % under the highest triangle where 1 A enters a 0.2 mm via
     from a 1 mm strip.
   - Where the copper at the peak is meshed coarser than the area the
     figure is one triangle's value: 18 % low at the inside corner of a
     bend in a 4 mm trace at the default mesh. A finer mesh raises it to
     the mean over the area and no further.

   See [Peak current density](#peak-current-density).
3. **A sharp inside corner has no finite peak.** On the heatmap, and in any
   single triangle, the figure within two elements of a sharp corner (of a
   trace or a pad) depends on the mesh and grows without limit as the mesh
   is refined. This is the physics of a sharp corner, not a fault, but no
   single number there is "right". The report's peak is finite there
   because it is a mean over an area (1.2 times the density 0.146 mm from
   the corner); it measures the crowding, not the density at a point.
4. **A pad outline lying along a copper edge could stop the mesher.
   Fixed.** It stopped the program (an access violation in the Triangle
   library with no message, or a solve that never returned); it never gave
   a wrong number. The cause was pad-outline seed points that rounding left
   a hair inside the copper edge (within 1e-31 mm in the reproducer):
   Triangle cannot split the edge finely enough beside such a point. With
   six such points a mesh, 70 of 80 meshes failed; from five representable
   steps inside the copper, none of 480 did. A seed point within a
   picometre (1e-9 mm) of a copper edge is now left out before meshing, as
   a point exactly on the edge always was. The pad stays attached through
   the copper edge's own mesh vertices: the reproducer, an arc trace with
   a pad across each end, reads 3.2227 mΩ against 3.2245 mΩ in closed form
   (0.06 % low). The Altium Sandbox has no seed that close and its mesh is
   unchanged. The KiCad Sandbox had 15 and had been meshing by luck:
   without them its mesh had 12,443 triangles where it had 15,508, and the
   5 V rail's drop (15.04735 mV) and the copper loss (15.9845 mW) are the
   same. The check adds 8 ms (1.6 %) to the Sandbox's meshing time.
   Asserted by
   [test_mesher_pad_near_curved_edge.py](../tests/test_mesher_pad_near_curved_edge.py)
   and [test_mesh_seed_on_edge.py](../tests/test_mesh_seed_on_edge.py).
5. **Pad outlines are seeded every 0.1 mm whatever the mesh size.** A mesh
   finer than 0.1 mm therefore does not follow a pad's edge any better, and
   two pads close together read about 1 % high at 0.075 mm where 0.15 mm
   gave -0.24 %. Tying the seed spacing to the mesh size fixes it (checked
   by experiment: -0.08 %). Not changed yet. Wrong by about 1 %, only on
   meshes finer than 0.1 mm.
6. **Heavy copper and microvias: via resistance reads 2 to 7 % high.** The
   via model counts half of each copper layer's thickness as barrel. Within
   0.9 % of FEMM's 3D solve for half- and one-ounce copper; +1.87 % at 2 oz,
   +5.41 % at 4 oz on a 1.5 mm dielectric, +6.04 % for 2 oz on 0.2 mm, and
   +7.16 % for a 0.1 mm microvia (see [One via in true 3D](#one-via-in-true-3d)).
   Drops through such vias are over-stated.
7. **Gerber import of negative planes.** A negative plane film is flooded
   over the artwork's bounding box plus 0.5 mm, not the board outline. A
   wrong plane outline (too large) on a Gerber import with negative plane
   films. Altium and KiCad imports are not affected.
8. **The geometry check covers Top and Bottom only.** The only Altium
   Gerbers available predate the Sandbox's two internal planes and have no
   drill files.
9. **After an electrothermal solve, loss and current density were
   over-stated in heated copper. Fixed.** The voltages were solved with
   the heated copper's conductance, but the saved power density (which the
   current density map and the report's copper loss are taken from) was
   worked out with the conductance of unheated copper. Each triangle read
   high by the ratio of the two, about 0.4 % per kelvin of its own
   temperature rise: on a test ladder with an 82 K peak rise the saved map
   summed to 8.938 mW against 8.380 mW dissipated (+6.65 %) and its hottest
   triangle read 32 % high. On the two Sandbox designs, which rise less
   than 2 K with the board heat model, the copper loss read 0.44 % and
   0.69 % high. The saved density is now each triangle's own
   conductance times its voltage gradient squared, on a first solve and on
   a re-solve from the cached mesh, and the current density is taken from
   it with that same conductance. The ladder's map sums to 8.380 mW, the
   power its pads and vias put in, to 13 figures. On a 2 A strip at a
   27 K rise the heatmap, the Nodes table, the report, What-If and the
   ParaView export all read `I / (W t)` = 28.571 A/mm² and a copper loss
   equal to the power put in; all read 10.4 % high before. The temperatures
   and the voltages did not move: the loop that finds them already used
   the heated conductance at every step, and the ladder's are the same to
   the last bit before and after. A solve without the electrothermal
   option is unchanged. Found by the self-check, which now takes the saved
   map as it stands and so warns if this comes back
   ([test_electrothermal.py](../tests/test_electrothermal.py),
   [test_selfcheck.py](../tests/test_selfcheck.py),
   [test_thermal_board.py](../tests/test_thermal_board.py)). What is left:
   - An electrothermal result saved by an earlier version keeps its old
     map until it is solved again. Its copper loss still reads high by the
     full ratio and its current density by the square root of it (5.1 %
     for 10.4 % on that strip). Wrong number, no warning.
   - The current arrows are sized from the unheated conductance, so an
     arrow over hot copper is drawn slightly long beside one over cool
     copper. Their direction is right, and no number is read from them.
10. **A value-only re-solve is not self-checked by default.** Its report
    says "Skipped (value-only re-solve)". Choose *Every solve* in Settings >
    Solver, or pass `--self-check always`, to check those too.
11. **The self-check is blunt on a large pad at a high voltage.** Its
    round-off allowance is about 41 µA on the KiCad Sandbox's 5 V load
    pad, so a smaller real imbalance there would pass. Voltage sources and
    regulators are never checked.
12. **A via's hole is not cut out of the copper, and its barrel is counted
    half a layer too long at each end.** Both are small for an ordinary
    via in 1 oz copper and grow with the copper's thickness. A wrong number with no
    warning ([against Elmer](#copper-that-is-truly-three-dimensional-against-elmer)):
    - In 2 oz copper on a 0.2 mm dielectric the busiest via of an array
      reads 1.2 to 3.5 % low, and the lightly loaded middle ones high.
    - A plane crossed by current through a field of its own net's vias
      reads low there: -1.4 % for 0.3 mm drills at a 1 mm pitch in 1 oz,
      -6.2 % in 2 oz, -3.6 % at a 0.6 mm pitch in 1 oz.
    - A single via's resistance reads up to 5 to 7 % high in heavy copper
      and in microvias, a layer change in 4 oz up to 3 % high.

    A finer mesh does not help: it is the model, not the mesh. The
    [KiCad_HeavyCopper](../ExampleDesigns/KiCad_HeavyCopper/README.md)
    example shows it on a board you can open. Until
    22 Dec 2026 a via was also a perfect conductor to current going past
    it, which was much the larger error (up to -34 % and -6.7 % on the
    figures above). It still is one where it is solid, or where its drill
    circle meets a pad, a point contact or another via.
13. **A component pad has no resistance of its own.** The whole pad is one
    voltage, so the copper between its edge and the lead is left out: half
    a square to one square of the layer per pad (0.22 to 0.39 mΩ in 1 oz,
    0.11 mΩ in 4 oz, on a 1.5 x 0.6 mm pad), and 1.6 squares if the current
    crosses the pad to another trace. The drop reads low, with no warning.
    It matters for a short, narrow connection at a high current: 10 A into
    such a pad in 1 oz is 2 to 4 mV more than FYPA shows. Solder and leads are not
    modelled at all.
14. **Capacitor mounting inductance is within 6 % on a real board's five
    mountings and 14 % at worst.** Wrong number, no warning. On the
    [KiCad_CapMounting](../ExampleDesigns/KiCad_CapMounting/README.md) board
    five 0402 mountings read 5.4 % low to 3.5 % high, in the right order. In
    copper of no thickness, thirty layouts read between 4 % low and 14 % high
    against FastHenry, and 2 % low to 5 % high against a second method. Long
    thin traces and the smallest parts are the high ones. Vias in the pads of
    a small part are the low ones, 1 to 5 %, which is the optimistic side.
    Two mountings within about 10 % of each other can still come out in the
    wrong order. Vias whose holes overlap, or more than sixteen on one part,
    are worked out more simply, with errors of -13 to +12 %; the tooltip says
    so. A run that does not go straight from pad to via is counted as if it
    did, and holes in the plane under the part are left out; both make FYPA
    read low.
    The holes round the part's own vias are worth 4 % at 0.3 mm of clearance and
    11 % at 0.4 mm for vias in the pads; the winding run has not been measured.
    Nor has a port made smaller because another is close: the part of the plane gap that the via term adds is worked out for
    a port of drill plus 0.25 mm. See
    [Inductance against FastHenry](#inductance-against-fasthenry). (Until
    December 2026 a run over deep planes read up to five times too high, and
    the plane spreading up to 3.5 times too high with 0.25 mm of clearance
    round the vias.)
15. **Vias that join two plane pairs with a plane in common are a rough
    figure.** Their return current is taken as spread 1 mm round each via.
    There is no reference for it. Where the return planes differ, and for a
    device's vias, the real positions are used and groups are within 5 % of
    FastHenry. (Until December 2026 a factor `k` of 0.8 made via pairs read
    20 to 91 % low.)
16. **Tier 2 leaves out the current's depth in the planes.** It gives the
    high-frequency value. With 35 µm planes on a 0.1 mm dielectric the
    spreading inductance reads 18 % low below about 1 MHz, 17 % at 10 MHz and
    7 % at 100 MHz; less on a thicker dielectric. The Capacitors tab and the
    lumped level use Tier 2; the quasi-static and plane levels include the
    effect and are within 1.3 %. The mounting itself (escape and vias) is a
    high-frequency value at every level.

## Not yet validated

- **Some 3D shapes.** Elmer covers via arrays, a ladder, a lead on a pad
  and a layer change. A via at a plane's edge, filled and capped vias,
  clearance holes round other nets' vias and sloping etched sides have not
  been solved in 3D.
- **No bench measurement.** There is no fabricated board. The protocols
  above are ready.
- **No per-via comparison with a commercial solver** on a real layout.
- **The Sandbox's validation structures have not been opened in Altium.**
  The seven structures (a hatched pour, a pour with a round hole, a
  neck-down, a van der Pauw square, a ring of vias, an unequal via pair and
  a via ladder) and the 30 mm the board grew by were written by a script
  outside Altium. They have not been opened, re-poured or put through
  Altium's design rule check, and Altium has made no Gerbers of them.
- **Current density, voltage and via current against a published
  measurement**, other than Novak's single plane resistance.
- **AC:** the lumped level against the PDN Tool's own output (its licence
  has to be accepted first), and any VNA measurement. Capacitor mounting
  is checked for 0201 to 1206 parts with straight runs on unbroken planes;
  winding traces, planes with splits or many holes under the part, and
  coupling between neighbouring capacitors are not.
- **Regulators, series parts, remote sense, electrothermal, What-If,
  worst case** have one check each
  ([The rest of FYPA](#the-rest-of-fypa-one-check-each)), against hand
  formulas. None is checked against a real part or a measurement, and
  the list under that table says what the rows leave out.
- **The self-check on copper with clamped sliver triangles.** Neither
  Sandbox has any, so that path has not been seen on a real board.

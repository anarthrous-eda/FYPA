# Validation

How FYPA's answers compare with answers known independently. There are two
kinds of evidence, and this page keeps them apart:

- **Against closed-form physics** (below, complete). Small boards whose
  resistance or impedance is known exactly from a formula. These show the
  solver does the mathematics correctly.
- **Against measurement** (protocols below, results not yet recorded). A
  real board on the bench. This is what shows the *model* is right: that
  copper thickness, plating, capacitor models and the things FYPA leaves out
  add up to what a meter reads.

Every figure in the closed-form tables is reproducible:

```sh
uv run python tools/validation_numbers.py
```

The same cases are asserted on every commit by the test suite
([test_validation.py](../tests/test_validation.py),
[test_sandbox_test_structures.py](../tests/test_sandbox_test_structures.py),
[test_acpdn_engine.py](../tests/test_acpdn_engine.py)).

## Summary

| Area | Reference | Worst error |
|---|---|---|
| DC: straight traces | `R = Rs · L / W` | 0.05 % |
| DC: bends, planes, vias | Conformal map, method of images, log spreading | 0.9 % at the default mesh |
| AC: plane-pair resonances | Rectangular cavity modes | 0.17 % (first six modes) |
| AC: transfer impedance | Cavity double sum | 3.5 % across 1 MHz to 2 GHz |
| AC: plane spreading inductance | Cavity double sum, two via-sized ports | 2.3 % at every accuracy setting |
| Bench: DC drop, 4-wire | Measurement | Not yet measured |
| Bench: impedance, 2-port VNA | Measurement | Not yet measured |

## DC against closed forms

All cases use 1 oz copper (35 µm, 5.95 × 10⁷ S/m, `Rs` = 0.480 mΩ per
square) and FYPA's default mesh unless a mesh size is given.

### Traces

| Case | FYPA | Closed form | Error |
|---|---|---|---|
| Straight trace, 0.15 mm x 18 mm | 57.6518 mΩ | 57.6230 mΩ | +0.05 % |
| Straight trace, 1 mm x 18 mm | 8.6440 mΩ | 8.6435 mΩ | +0.01 % |
| Straight trace, 5 mm x 18 mm | 1.7289 mΩ | 1.7287 mΩ | +0.01 % |
| Right-angle bend, 1 mm trace, default mesh | 11.3003 mΩ | 11.3127 mΩ | -0.11 % |
| Right-angle bend, 1 mm trace, 0.1 mm mesh | 11.3124 mΩ | 11.3127 mΩ | -0.00 % |

A straight trace is `Rs · L / W`. A right-angle bend adds 0.5587 squares
(the conformal-map value for a corner). The inside corner is a field
singularity, so it is the first thing a mesh gets wrong: about 0.03 squares
low per bend at the default mesh, converging as the mesh is refined.

### Planes and vias

| Case | FYPA | Closed form | Error |
|---|---|---|---|
| Two round pads on a 50 mm disc plane, default mesh | 0.6102 mΩ | 0.6132 mΩ | -0.49 % |
| Two round pads on a 50 mm disc plane, 0.2 mm mesh | 0.6123 mΩ | 0.6132 mΩ | -0.14 % |
| Current spreading from a 0.3 mm via into a plane | 0.3134 mΩ | 0.3162 mΩ | -0.91 % |
| Layer change through a row of 5 vias (1 oz to 2 oz) | 2.2552 mΩ | 2.2598 mΩ | -0.20 % |

- **Two pads on a disc:** method of images for an insulated circular edge,
  `R = (Rs/π) · ln((2D/a) · (R0² + D²) / (R0² − D²))`.
- **Via spreading:** `R = Rs/(2π) · ln(R_out / r_drill)`.
- **Via row:** the two strips, the barrels in parallel, and the constriction
  into a periodic row of holes, `(Rs_top + Rs_bot) · ln(p / 2πr) / (2πN)`.

The vias are built through the same code path a real design uses (drill
circle, plating by via type, hop length between layer centres). The barrel
formula itself is in [via_resistance_model.md](via_resistance_model.md).

### The Sandbox example design

[`ExampleDesigns/Sandbox`](../ExampleDesigns/Sandbox) is a real Altium
project carrying rectangular pours fed with 1 A, so the drop in millivolts
is the resistance in milliohms. This runs the whole pipeline: Altium import,
geometry, mesh, solve. `Rs` here is the board's own top-layer value from its
stackup, 0.4726 mΩ per square.

| Case | FYPA | `Rs · L / W` | Difference |
|---|---|---|---|
| `P1V_1W100L` (1 mm x 100 mm) | 47.1190 mV | 47.2630 mV | -0.30 % |
| `P1V_1W50L` (1 mm x 50 mm) | 23.4874 mV | 23.6315 mV | -0.61 % |
| `P1V_1W10L` (1 mm x 10 mm) | 4.5823 mV | 4.7263 mV | -3.05 % |
| `P1V_10W100L` (10 mm x 100 mm) | 5.2730 mV | 4.7263 mV | +11.57 % |

These differences are not solver error. `Rs · L / W` assumes current
crosses the full width everywhere, which is untrue at the pads:

- On the narrow pours each pad is an equipotential patch that shorts out its
  own length, so the reading is low by a fixed 0.144 mV, which matters most
  on the shortest pour.
- On the 10 mm pour the current has to spread out from a 1 mm pad and
  converge again. That constriction resistance is real copper physics, and
  it is the reason to use a field solver instead of counting squares.

Subtracting two pours of the same width cancels the end effects and leaves
only the extra copper, which FYPA gets right to the last digit shown:

| Case | FYPA | Closed form | Error |
|---|---|---|---|
| `P1V_1W100L` minus `P1V_1W50L` (50 squares) | 23.6315 mV | 23.6315 mV | 0.00 % |
| `P1V_1W50L` minus `P1V_1W10L` (40 squares) | 18.9052 mV | 18.9052 mV | 0.00 % |
| `P1V_1W100L` minus `P1V_1W10L` (90 squares) | 42.5367 mV | 42.5367 mV | 0.00 % |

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

### What these AC checks do not cover

They test the plane-pair field solve on an ideal rectangle. They do not
test the parts of an impedance result that come from models and data:
capacitor ESL and ESR, the mounted loop inductance, the regulator model,
DC-bias derating, or coupling between plane pairs. Those are described,
with what is left out, in [pdn_impedance.md](pdn_impedance.md) and
[cap_loop_inductance.md](cap_loop_inductance.md), and they are what the
bench comparisons below are for.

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
no hardware needed. FYPA's default MLCC library is taken from the same tool
(PDN Tool 2.0), so use identical capacitor values, ESR, ESL, mounting
inductance and regulator R-L in both.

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
3. Measure S21 and convert: `Z = 25 · S21 / (1 − S21)` ohms.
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

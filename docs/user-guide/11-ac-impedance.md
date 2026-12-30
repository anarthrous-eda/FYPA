# 11. AC impedance - capacitors, probes and the plane pair

This chapter covers the AC side of FYPA: capacitor models, impedance against
frequency at named points on the board, and the plane pair's resonances. It
needs **AC + DC** mode.

## Modes

FYPA has two product modes. **DC** shows the IR-drop tools only.
**AC + DC** adds the Capacitors, Cap Models and Impedance tabs and the
capacitor settings. Pick the mode on the Home screen, or switch at any time
with the mode button at the right-hand end of the menu bar. Switching never
deletes anything: AC setup stays in the project while DC mode hides it.

## 1. Run the capacitor check

Open **Capacitors** and press **Run capacitor check**. FYPA finds every
decoupling capacitor (a C-designator part across two rail nets), its escape
vias and the plane pair it reaches, and gives each a mounted loop inductance.
The **Rating** column says how well each one is connected: Good, Marginal or
Poorly connected against the loop-inductance limit, Not on a plane, or No
model. Hover a rating for the reason.

The mounted inductance takes every escape via at its own position, coupled to
all the others, and the run from the pad at the width of its copper. Earlier
versions had a *via mutual-coupling factor k* in the loop inductance settings.
It is gone, and a value saved in an older project is not used, so inductances
and impedance curves differ from those versions. By how much, and how the new
figures compare with a 3D inductance solver, is in
[validation.md](../validation.md#inductance-against-fasthenry).

**Compute Tier 2/3** refines the loop inductance with a plane-pair FEM. It is
optional for impedance: the quasi-static and plane levels solve the plane pair
themselves.

## 2. Check the capacitor models (Cap Models)

Each group of identical capacitors shares one model. The group's ESL and ESR
come from the built-in library unless you set them:

- **MLCC**: ESL per case size, ESR by capacitance (Intel/Altera PDN Tool 2.0
  library).
- **Tantalum**: ESL by EIA case letter (KYOCERA AVX). ESR is a starting value
  only; it depends on the part number, so check the datasheet.
- **Polymer and aluminium**: one example per family; aluminium ESL by can
  diameter where the footprint gives it.

Double-click **ESL**, **ESR** or **Cost** to set the group's value.
Double-click **Model** to keep several candidate models per group and switch
between them, or to mark a measured model as already including its mounting
inductance. The **Library** page lists every default with its source and a
confidence rating.

> A per-part override on the Capacitors tab still beats the group.

## 3. Probes and targets (Impedance)

A **probe** is where impedance is read. FYPA makes one per SINK on the rail,
at the device's power pins. **Add…** places others: a pin group, a pin pair,
or a point on the plane.

Choose the point where FYPA applies the test current and measures voltage
on each probe. **PCB plane** is the connection to the copper, **IC supply
pad** adds the supply via, and **IC die** also includes package resistance
and inductance. Existing setups default to the die with zero package
resistance. Enter the package resistance in milliohms, inductance in nH
and die capacitance in nF. Zero leaves that element out.

Each enabled probe with die capacitance adds a physical load to the rail.
All those loads stay connected when you change the observation point.
Enter a given die capacitance once. To see three views of one device, use
the comparison under **Ports**. Adding three copies of the device would
triple the load.

Each probe has a target. The rail default is
`Z_target = V · ripple % / I_transient`, checked up to the cut-off frequency
(above it, package and die capacitance take over and board capacitors stop
helping). **Target…** gives a probe its own target: flat, frequency bands, or
points from a CSV file, with TI's 0.5 · I option and a share of the ripple
budget kept for DC drop.

## 4. The regulator

The regulator starts as an **assumed** R-L preset for its type (LDO
1 mΩ / 2 nH, switcher 1 mΩ / 20 nH, from the Intel PDN Tool). While it is
assumed, the band below its loop bandwidth is shaded and not judged, because
the curve there depends on the guess. Enter the regulator's real values and
the shading goes. **Advanced** adds:

- the four-element model;
- an imported output impedance (Touchstone or CSV);
- a phase count;
- an "includes output capacitors" flag, so those parts are not counted twice;
- a helper that derives R-L from a datasheet load-step plot.

## 5. Choose a level

| Level | What it is | When to use it |
|---|---|---|
| Lumped | One shared board node. Individual packages can give different die impedances. | Picking capacitor values. |
| Quasi-static | The plane pair's inductance and resistance between every part and each probe. | Seeing where a capacitor helps; per-probe curves below the first plane resonance. |
| Plane solve | The plane pair as a lossy cavity, with its resonances. | Sign-off; the Map and the Resonances list. |

The two plane levels need **Run plane model**. The first run meshes and
solves the plane pair (seconds on a real board); after that, cases, models
and targets update at once.

## 6. Read the results

- **Impedance**: a curve per probe, with its target, the worst peaks and
  their Q. A peak above 1.57× the target is flagged: a load that switches at
  that frequency can exceed the noise budget even when a step does not.
- **Ports** shows the **Transfer matrix** at a chosen frequency. Select
  **Excite** for the current source (column) and **Observe** for the voltage
  measurement (row). The plot follows that entry over the sweep. Select the
  same probe twice for self impedance. **Plane / pad / die** overlays the
  three self impedances. The quick lumped analysis has no via geometry, so
  the plane and pad coincide. Run a plane model for the via contribution.
- **Bank currents** under **Ports** shows the current supplied by each
  capacitor group, the regulator, the planes and each die capacitor for a
  1 A sinusoidal load at **Excite**. Add the complex contributions to get
  1 A. Magnitudes can exceed 1 A near a resonance when currents oppose one
  another. In a plane model, the plane contribution is the balance after
  the other contributions have been subtracted.
- **Map**: |Z| from a probe to every point of the plane pair at a chosen
  frequency. Click a resonance to see its mode shape.
- **Resonances**: the plane pair's modes and each probe's peaks.
- **Capacitors**: each capacitor's loop inductance to the first probe against
  the limit, and how much that probe's worst peak rises when it is left off.
- **Noise**: the response to a load step, and the noise from a square-wave
  load at the worst peak. The step response keeps the whole sweep and the
  edge (four samples per rise time), extending the curve above the sweep as
  R + L; if that leaves too few points for the regulator's slow recovery, the
  time window is shortened instead and the summary says so.

## 7. Cases

**Cases…** compares AC impedance cases side by side.

- leave capacitors off (**Choose capacitors in this case…**);
- put a group on another candidate model;
- add **virtual capacitors** where there are none, one at a time or as a
  grid;
- start from a preset: bare board, no decoupling, bulk only.

**Compare cases on the plot…** overlays them. **Export → BOM change list**
writes what a case changes.

## 8. Export

**Export** writes curves, bank currents or the case's BOM changes. The bank
CSV includes real and imaginary current, magnitude and phase for the selected
excitation. The design report lists the probe references and verdicts and
identifies the worst ratio to the target within the checked band.

Under **Probe impedance as Touchstone**, choose the network for the next tool.

- **Loaded** keeps all ICs attached. Keep each probe's selected point to
  match the displayed curves, or move all ports to the plane, pad or die.
- **Board only** removes package R and L and die C at every port. Choose
  the pad to retain the supply via or the plane to omit it. Use this option
  if the next tool will add the package and die.

Keep the Touchstone file (`# Hz Z RI R 1`) and its `.ports.json` together.
FYSA uses the map to identify the devices, reference points and elements
already present. Re-export older multiport files that used die capacitance.
Their transfer values did not include the same loading as their self values.

## Model depth: derating, ESR, vendor models, series parts

**Derating.** Ceramic capacitors (X5R, X7R, …) lose capacitance under DC
bias, and the more capacitance a part packs into its case, the more it
loses: a 10 µF 10 V 0603 X5R loses about half at 3.3 V, a 0.1 µF 16 V 0402
X7R only a few percent. FYPA reads the dielectric from the part's parameters
and estimates the loss at the rail voltage from the capacitance, the case
size (at its full standard height), the rating and the dielectric, with a
formula fitted to published DC-bias curves from several vendors. It is
typically within 10 points of the vendor's curve; the **C eff** cell turns
to the warning colour where it is less reliable (Y5V, ratings above 100 V,
cases outside 01005-1210, bias above the rating), and a low-profile part
loses a few points more than estimated. Double-click **C eff** on
Capacitor Models to enter the vendor's figure for a group, plus temperature
and ageing losses and the tolerance. C0G, tantalum and aluminium parts are
not bias-derated. The optimiser derates a candidate of another value for
that value. Untick **Derate capacitance** on the Impedance tab to see the
nominal values.

**Frequency-dependent ESR.** Each ceramic's ESR gains its dielectric loss,
DF/(ωC), which matters at low frequency (typical DF: X7R/X5R 1.5–2 %, C0G
0.1 %).

**Vendor models.** On Capacitor Models, right-click a group (or double-click
**Model**) and choose **Import vendor model**: a 2-port Touchstone file as
vendors publish them (series-through or shunt-through, detected
automatically), a 1-port Touchstone file, or a SPICE subcircuit of R, L and C.
The curve replaces the group's C / ESR / ESL; the board's mounting
inductance is still added. Outside the file's frequency range the curve is
extended as a capacitor below it and an inductor above it (the end point's
resistance held), rather than held flat; the same applies to an imported
regulator or series-part impedance. Download vendor files yourself - their terms
generally forbid redistribution, so FYPA ships none. Derating is not applied
to an imported model: import the vendor's model at your bias.

**Series parts.** Beads, sense resistors and inductors in series inside a
rail (SERIES directives) get an AC model under **Series parts…**: R + L, a
ferrite bead (Rdc in series with L ∥ Rac ∥ C) or an imported impedance. By
default a part is its DC resistance plus 1 nH; a bead needs its datasheet
values. The quasi-static and plane levels place the part between its two
sides' copper, so a load fed through a sense resistor sees the regulator
through it.

**Tolerance envelope.** Tick **Tolerance envelope** to shade the spread of
|Z| at the first probe with every capacitor drawn within its tolerance and
ESR within ±20 %.

## Optimise decoupling

**Cases… → Optimise decoupling…** looks for the fewest capacitors that
still meet every probe's target. It leaves parts off and switches whole
groups to their other candidate models on Capacitor Models, which can
include a part of another value in the same footprint (enter its µF when
you add the candidate). It never adds or moves parts.

- It works on the current result, on the plane solve when one has run, and
  starts from the layout as designed (choose "As designed" first).
- Each target is held with a margin (default 10 %), and only where
  pass/fail judges it (above an assumed regulator's loop bandwidth, up to
  the cut-off). It judges on up to 60 sweep points per decade there and
  interpolates each anti-resonance between its neighbours, so a sharp peak
  between two points is not read low.
- Tick the capacitors to keep. Parts within 5 mm of a regulator or source
  are ticked the first time: they serve the converter's own ripple and
  stability, which a target impedance does not see.
- Cost and part-number weights trade against the count (0 = ignore). Tick
  **The tolerance envelope must pass too** to hold parts back for spread.
- The result is a new case, made active and set to compare; **Export → BOM
  change list** writes what it changes. If no set meets the targets, it
  says so and changes nothing.

The search is greedy with a short local refinement: fast, and good, but
not guaranteed to be the best possible set.

## Rails on several plane pairs

A rail rarely lives on one plane pair. FYPA finds every layer that carries
the rail's copper and pairs it with the nearest return layer above and below
it (pours and traces over a ground layer count), keeping up to six pairs.
Each pair is solved on its own; the vias that pass between two pairs are
grouped into clusters, each a series inductance from a via-pair loop over the
vertical distance between the pairs. Capacitors keep the plane pair their
loop was measured to; probes and the regulator attach to the pair nearest
their mounting surface that their vias actually reach. The notes under the
plot list the pairs and the number of via clusters. The Map shows the plane
pair of the first probe.

## Where the setup is kept

Probes, targets, the regulator model, groups, cases and virtual capacitors
are saved in the `.fypa` project and in the setup file beside the design
(`<Board>.fypa-setup.json`), so a fresh import of the same design gets them
back.

## Limits

- One plane pair per rail: capacitors on another plane pair are attached at
  their own position with their own mounting, and coupling between plane
  pairs is not modelled.
- Rails that are mostly traces, with no plane pair, use the lumped model.
- The DC-bias estimate is generic; for sign-off, enter the vendor's
  figure or import the vendor's model at your bias.
- Series parts are not modelled by the lumped level.
- Gerber imports carry no components, so AC analysis is not available for
  them.

# Validation roadmap: voltage drop, current density and via current

*Written 19 Dec 2026. For what has already been checked, with the numbers, see
[validation.md](validation.md).*

## Status, 19 Dec 2026 (updated 21 Dec 2026)

| Item | State | What exists | What is left |
|---|---|---|---|
| 1. Current density | Done | Seven shapes at two meshes (`tests/test_validation_current_density.py`); first order confirmed. Found that the report's 99.9th-percentile peak under-read a small hot spot and was not settled by the mesh; the peak is now the mean over the hottest 0.05 mm² of a layer's copper (measures compared by `tools/peak_measure.py`; tests on the round hole, on mesh refinement and at a sharp inside corner) | The report gives no warning where the mesh at the peak is coarser than that area; the peak columns of the Draft and Standard comparison in solve-performance.md were measured with the old measure |
| 2. Via current | Done | Ring, unequal pair, ladder of eight, via through three layers, all within 0.15 %; cut read equals barrel read to six figures; Sandbox series vias 1.0000 A through the Vias table's code. The ring, the unequal pair and the ladder are also drawn on the Altium Sandbox, Top to Bottom with a bottom-side sink, and read through the Vias table's code: every via within 0.10 % of its reference at the default mesh (`tests/test_validation_sandbox_vias.py`) | Ladder of ten and four layers were built as eight and three |
| 3. Self-check on every solve | Done | `fypa/selfcheck.py` runs when a solve is packaged (0.34 s on the Sandbox); block in the report (HTML, PDF, JSON) and a warning finding; ok on both Sandbox designs, every code-built case, an electrothermal and a regulator board; four tampered solutions flagged (`tests/test_selfcheck.py`); reciprocity to 3e-14; `tools/mesh_sensitivity.py` | Sources and regulators are not checked. (Done since: a setting for when it runs, which skips value-only re-solves by default; its warning reaches Messages on the separate-process solve path too) |
| 4. More closed-form voltage cases | Done | Trefethen polygons, van der Pauw, two pads on a rectangle, two pads close together, Motz, arc and wedge (`tests/test_validation_shapes.py`) | Hall's slit and notch tables; temperature row |
| 5. Independent solvers | Done | FEMM 4.2 installed and run (`studies/femm_cases.py`, answers stored in `studies/femm_reference.json`, `tests/test_study_femm.py`): one via in 3D on eleven geometries (FEMM and the study's own solver agree within 0.42 %; FYPA's model within 0.9 % at 0.5 and 1 oz, 2 to 7 % high on heavy copper and microvias); via array within 0.06 %; thermal relief spokes within 0.67 %; neck-down -1.3 %; hatched pour -1.1 % (it read 12.6 % low when first run, which found the mesher's sizing fault, since fixed). Elmer FEM 26.1 installed and run in full 3D (`studies/elmer_cases.py`, `studies/elmer_reference.json`, `tests/test_study_elmer.py`): resistance of via arrays within 2.5 %, ladders within 1.3 %, layer changes within 0.2 % in 1 and 2 oz and 3 % in 4 oz; the busiest via of an array within 0.4 % in 1 oz, up to 3.5 % low in 2 oz. The first run found FYPA's drill circle acting as a perfect conductor (busiest via up to 6.7 % low, a plane through a field of vias 14 to 34 % low), since corrected. Outside the 5 % mark: a field of vias in 2 oz (-6.2 %), and half to one square of copper left out at a component pad | Decide whether to give a component pad its own resistance (known limit 13 in validation.md), and whether heavy copper is worth cutting the hole out of the sheet (limit 12) |
| 6. Geometry against Gerbers | Partly | Top and Bottom against Altium's Gerbers (0.0031 %, 1.8 µm); both import routes agree to 0.005 %; outline-stroke importer fault fixed. KiCad example against KiCad's Gerbers (0.0073 %, 0.5 µm) | Internal planes and drill files need fresh Gerbers; negative plane film flooded over the artwork's bounding box |
| 7. Published results | Partly | A (Trefethen), B (Motz), D (Novak, -1.67 % default, +0.41 % fine) built; E quoted in validation.md | - |
| 8. Error budget | Done | `tools/error_budget.py`, tables in validation.md | - |
| 9. Something a user can check | Partly | `FYPA.py validate` with its Help tab entry, Sandbox README for the structures it already has, five-minute walkthrough, validation.md reorganised. Seven new structures drawn in the Altium Sandbox on 21 Dec 2026 by `tools/sandbox_validation_structures.py`, which regenerates the files byte for byte from the committed design: a hatched pour, a round hole, a neck-down and a van der Pauw square on Top, each within its mark against FEMM or its formula (`tests/test_sandbox_validation_structures.py`), and a ring of six vias, an unequal via pair and a ladder of eight in a 30 mm strip the board grew by, each via within 0.10 % (`tests/test_validation_sandbox_vias.py`); Sandbox README. The planes keep out of the strip (a split line, and split planes over the old area only, read as Altium's film reads them), so no older result moved | The new structures and the larger board were written into the Altium files directly and have not yet been opened, re-poured or checked in Altium |
| 10. Bench measurement | Not done | Protocols in validation.md | A board |
| Coverage map | Partly | One check each for regulators, series parts and diodes, remote sense, electrothermal, What-If, worst case and sensitivity (`fypa/validation/coverage.py`, 41 rows, all inside their marks) | The AC lumped level against the PDN Tool's own output, which needs its licence accepted. The inductance solver row is done (FastHenry); it found the escape and via-pair terms outside their marks, and both have been replaced |

Found and since fixed: a hatched pour read about 13 % low at the default
mesh, because the mesher sized elements from a pour's outline and the
hatch tracks got one element across. It now refines thin copper beside
sharp inside corners and the hatch reads 1.1 % low
(`pdnsolver.mesh._refine_thin_copper`, `tests/test_mesh_thin_copper.py`).

Also found and since fixed: the self-check found that after an
electrothermal solve the saved power density used the conductance of
unheated copper, so loss and current density read high in heated copper
(+6.65 % in total and +32 % at the hottest triangle on a test ladder at
82 K rise). The saved density and the current density taken from it now
use each triangle's own conductance, and the ladder's map sums to the power
put in. Temperatures and voltages were right already and did not move
(`pdnsolver.solver.produce_layer_solutions`,
`fypa.lean_solution.current_density_power`, `tests/test_electrothermal.py`).

Found and since fixed (21 Dec 2026): the report's peak current density was
the 99.9th percentile of a layer's triangles by count. It read 1.47 x
beside a hole whose true peak is 2.02 x on a 0.075 mm mesh, and moved by
-32 % to +7 % per rail on the Sandbox when the element size was halved. It
is now the mean over the hottest 0.05 mm² of a layer's copper
(`fypa.report.collect.peak_density`): 1.93 x and 1.96 x beside the hole at
the default mesh and at 0.075 mm, -0.7 % to +4.1 % on the Sandbox, and a
finite figure at a sharp inside corner. A hot spot smaller than the area
reads lower than its highest point (see validation.md, Peak current
density).

Also found and since fixed: the mesher could crash (an access violation in
Triangle, or a solve that never returned) on a pad outline lying along a
copper edge. The cause was not two drawings of one arc a fraction of a
micron apart, as first thought, but pad-outline seed points within rounding
of the edge (1e-31 mm in the reproducer; 70 of 80 such meshes failed). Seed
points within a picometre of a copper edge are now left out
(`pdnsolver.mesh._drop_seeds_on_segments`, `tests/test_mesh_seed_on_edge.py`)
and the reproducer reads 0.06 % low against its closed form.

Smaller faults fixed on 21 Dec 2026: the command line and the viewer now
solve with one default copper conductivity (59,500 S/mm; the viewer's was
59,523.8, 0.04 % apart); the ground-node current warning no longer fires on
a sound solve with a high rail voltage and almost no load current
(`tests/test_ground_current_warning.py`); a regulator stage with its own
switch is no longer reported as fed through a series element
(`tests/test_regulator_series_warning.py`); and diodes are in the user
guide (chapter 3.5).

Also found and not fixed: pad outlines are seeded every 0.1 mm whatever the
mesh size. It is in validation.md's
Known limits.

## Why this is needed

A new user asks three questions before trusting a result: is the voltage drop
right, is the current density right, and is the current in each via right?
Today FYPA can answer the first with evidence and the other two mostly by
implication.

Two kinds of sceptic have to be convinced, and they want different things:

* **The board designer** wants a board they can open, a number they can read
  off the screen, and a hand calculation that gives the same number.
* **The PI engineer** wants an independent solver, a true 3D comparison where
  the sheet model is weakest, measured data, and an honest list of limits.

The aim of this plan is to put an independent number beside each of the three
results, in a form both readers can check for themselves.

## Where FYPA stands

| Result | Now | Gap |
|---|---|---|
| Voltage drop | Straight traces, a bend, two pads on a disc, via spreading, a via row and the Sandbox pours, all within 1 % of closed form | No independent solver, no published or measured data |
| Current density | Units, and that a constant voltage gives zero gradient. One scale check in [solve-current-density.md](solve-current-density.md) | No current density value is compared with a known answer. The report says its peak is a 99.9th percentile, but nothing tells the user what that figure means at a sharp corner |
| Via current | The total resistance of a five-via row. Barrel formula and plating by via type | How current divides between vias is never checked. The figure shown is worked out from sampled voltages and is not checked against the solver's own branch current |
| Geometry | Plane connections and plane shapes match Altium's Gerbers | Not checked for whole boards, layer by layer |
| A user's own board | Residual and ground-node current are computed | Nothing tells the user how far to trust this particular solve |
| Regulators, series parts, thermal, What-If | Unit tests of each | Not gathered where a user can see them |
| AC | Plane solve against the cavity sums and FastHenry (within 3.8 %); network arithmetic against scikit-rf; capacitor mounting and via pairs against FastHenry | Mounting is -4 to +14 % on thirty layouts, inside its mark, and -2 to +5 % against surface currents; the current now spreads over the pads, and the plane gap is no longer counted twice. Lumped level against the PDN Tool |
| Measurement | Protocols written | No results |

## What counts as evidence

Five kinds, from weakest claim to strongest. Each item below says which it
adds.

1. **Geometry.** The copper FYPA solves is the copper the CAD tool makes.
   Everything else depends on this.
2. **Self-consistency.** Current and power balance on every solve. Shows the
   numbers on screen agree with each other, on any board.
3. **Closed form.** A shape whose answer is known from a formula. Shows the
   solver does the mathematics correctly.
4. **An independent solver.** A different code, by different authors, on a
   shape with no formula, including true 3D. Shows what the
   sheet-per-layer model gives up.
5. **Published results and measurement.** Shows the model describes a real
   board.

## Pass marks

| Compared with | Voltage drop | Current density | Via current |
|---|---|---|---|
| Closed form, default mesh | 1 %; 3 % for two pads 1 mm apart; 2 % at the Motz points, 5 % at the two nearest the singular point | 2 % in traces and far from features; 6 % within a few elements of a small pad, hole or corner; none within two elements of a sharp corner | 0.5 % of each via's current (2 mA for a via under 2 % of the rail) |
| Closed form, fine mesh | 1 %; 3 % at the two Motz points nearest the singular point | 1 % and 3 % at 0.075 mm | 0.5 % |
| Self-consistency | - | Power balance closes to 0.01 % | Vias across a complete cut sum to the rail current within 0.1 % |
| Independent 3D solver | 5 % | 5 %, away from singular points | 5 % of each via's current |
| Bench, with measured copper thickness | 10 % | - | 10 % |

These started as one mark per column and were changed when the cases showed
why:

* **Current density** is first order in the element size (one value per
  triangle), so a single "2 % at the default mesh" cannot hold next to a
  feature where the field changes over a few elements. It became 2 % in
  traces and far from features and 6 % near a small pad, hole or corner
  (1 % and 3 % at 0.075 mm). Within two elements of a sharp corner there is
  no finite true value, so there is no mark there.
* **Via current** was tightened from 2 % to 0.5 %, because every case lands
  within 0.15 %.
* **Voltage** stays at 1 %, except two pads 1 mm apart (3 % at the default
  mesh, where the gap is under two elements) and the Motz points (2 % at the
  default mesh, and 5 % default and 3 % fine for the two nearest the
  singular point).

## The work, best value first

Each item gives its reference, what to build, the pass mark and its size.
*Small* is a day or less, *Medium* a few days, *Large* a week or more.

### 1. Current density against known answers

**Reference.** Closed forms for the current density itself. Confirm each
against a cited source before coding it.

| Case | Known answer |
|---|---|
| Straight pour, away from the pads | `J = I / (W t)`. 1 A in 1 mm of 35 µm copper is 28.6 A/mm² |
| Arc trace (current flowing round an annular sector) | `J(r) = I / (t r ln(ro/ri))`, highest at the inner edge. `R = Rs θ / ln(ro/ri)` |
| Spreading from a round pad or via into a disc | `J(r) = I / (2π r t)` |
| Wedge (a taper with straight sides) | `J(r) = I / (θ r t)`, `R = (Rs/θ) ln(r2/r1)` |
| Round hole in a wide pour | Twice the undisturbed value beside the hole, `J(y) = J0 (1 + a²/y²)` on the line across the flow, zero in front of and behind the hole |
| Two layers in parallel, 1 oz and 2 oz | The same A/mm² in both, current divided 1 : 2 |
| Right-angle bend | No finite peak. `J` rises as `r^(-1/3)` towards the inside corner. Check the exponent and the value at set distances from the corner against the conformal map |

**Build.** `tests/test_validation_current_density.py`, cases built in code
the way [tests/test_validation.py](../tests/test_validation.py) builds its
boards. For each case compare three things: the value at sample points, the
error over the whole shape, and how that error falls as the mesh is refined
(first order is expected, because the elements are linear). Check also that
the current through any cut line across the shape equals the known current,
which is what the Current Cut tool reads.

**Peak current density.** The report already says its peak is a 99.9th
percentile, not the highest triangle. Add to validation.md and the user guide
that at a sharp inside corner or a pad corner the true value has no upper
limit, so the figure there depends on the mesh. Add the round hole as the
case where the peak is finite and known, and assert that the reported peak
lands on it. (Done, and the measure changed on the way: the report's peak is
now the mean over the hottest 0.05 mm² of a layer's copper, which is finite
at a corner too.)

**Pass mark.** 2 % at the default mesh for points at least three elements
from a corner or pad edge, 1 % at a fine mesh. Cut currents within 0.1 %.

**What it proves.** That the current density map is right as a number, not
only as a picture, and where its peak can and cannot be trusted.

**Size.** *Medium.*

### 2. Via current against known answers

**Reference.** Cases where each via's share is known.

| Case | Known answer |
|---|---|
| Six equal vias on a circle round a centre feed, collected at the centre of the other layer | One sixth each, by symmetry |
| Vias in series (the Sandbox `P1V_VIAS` and `P1V_VIA` structures) | Each carries the whole rail current |
| Two vias of different drill in parallel between wide pours | Divided by conductance: barrel plus spreading into each hole |
| Ladder: two overlapping strips on two layers joined by ten vias along their length, fed at opposite ends | The exact solution of the resistor ladder. The end vias carry the most; with `λ = 1 / sqrt(g (r1 + r2))`, vias further than a few `λ` from either end carry almost nothing |
| One via through four layers with copper on three of them | Current in each hop, from series and parallel resistances |
| Any set of parallel vias | Their currents sum to the rail current |
| Every via on the Sandbox | The current shown in the table and report equals the solver's own branch current |

The ladder is the case a PI engineer will recognise: adding vias in the
middle of a long overlap does little, and a solver that shares current
equally is wrong. The reference is a 30-line nodal solve of the ladder that
shares no code with FYPA, with each rung being the barrel plus the
constriction term already used for the via row.

**Build.** `tests/test_validation_via_current.py`, cases built in code
through the same path a real design uses. The last row needs the solver to
expose each via's branch current so the displayed figure can be compared
with it.

**Pass mark.** Symmetric vias within 0.5 % of each other. Closed-form cases
within 2 % of each via's current. Sums within 0.1 %. Displayed against
solved: equal to six figures.

**What it proves.** That per-via current is right where vias share
unequally, which is the case that matters for a via current limit.

**Size.** *Medium.*

### 3. A self-check on every solve

**Reference.** Conservation laws, which hold on any board.

* **Current balance.** On each rail, current out of the sources equals
  current into the loads and regulator inputs.
* **Power balance.** Power from the sources equals power into the loads plus
  the loss in the copper (the integral of `ρ J²`), the vias and the series
  parts. For linear elements this closes to solver precision at any mesh
  size, so any gap is a fault in the solve or in how current density is
  worked out, not a meshing error. It ties the current density map to the
  terminal voltages.
* **Clamped triangles.** How many sliver triangles reached the cotangent
  clamp, and their share of the copper area.
* **Mesh sensitivity.** Optionally solve again at half the mesh size and
  report how far each load voltage, the largest via current and the peak
  current density moved. This is the only check here that measures
  discretisation error.
* **Reciprocity** (tests only). The voltage at B from 1 A at A equals the
  voltage at A from 1 A at B.

**Build.** A "Solve self-check" block in the design report and its JSON, with
a warning in Messages when a balance does not close. Assert the balances on
both Sandbox designs in the test suite.

**Pass mark.** Current balance within 1 µA per amp. Power balance within
0.01 % of the copper loss. Reciprocity within 0.01 %.

**What it proves.** It answers "how do I know it is right on *my* board",
where no formula exists. It also guards every future change to the solver.

**Size.** *Medium.*

### 4. More closed-form voltage cases, including recognised benchmarks

**Reference.** Each from its original source, not from memory.

* **van der Pauw's theorem**: for a pour of any shape without holes and four
  small contacts on its edge, `exp(-π RA/Rs) + exp(-π RB/Rs) = 1`. On a
  symmetric shape, `Rs = π R / ln 2`. (van der Pauw, Philips Research
  Reports, 1958.)
* **Rectangular plane, two pads anywhere**: the double cosine series for an
  insulated rectangle. This is the DC limit of the cavity sum already used
  for AC, written again independently.
* **Slit and notch in a strip**, and the other shape corrections tabulated by
  Hall, *Resistance calculations for thin film patterns* (Thin Solid Films,
  1967), the source of the 0.559 squares for a corner.
* **The Motz problem**: the standard benchmark for a Laplace solver at a
  singular point. It is the same field as a pad that covers half of a pour's
  edge.
* **Arc and wedge resistance**, from item 1's table.
* **Temperature**: `R(T) = R(20) (1 + α (T - 20))`.

**Build.** Add to `tests/test_validation.py` and to
[tools/validation_numbers.py](../tools/validation_numbers.py).

**Pass mark.** 1 % at the default mesh.

**What it proves.** Only the solver, which is already well covered. The value
is breadth, and that van der Pauw and Motz are references a reviewer will
recognise. The van der Pauw structure is also what a bench test needs to
measure the real sheet resistance (item 9).

**Size.** *Small.*

### 5. Independent solvers

No commercial solver is available, so the references are free tools that
anyone can run again.

**Reference A: FEMM** (free, Windows, widely used, scriptable from Python).
It solves 2D and axisymmetric current flow.

* 2D shapes with no formula: a neck-down, a rounded inside corner, a hole in
  a narrow strip, a four-spoke thermal relief, one cell of a hatched pour.
* **One via in true 3D**, as an axisymmetric model: pad, barrel wall, plating,
  and a plane with real thickness. This tests the two simplifications FYPA
  makes at every via: a lumped barrel between layer centres, and the drill
  circle as an equipotential patch. Sweep copper weight (0.5 to 4 oz), drill
  and plating, and record where the difference grows.

**Reference B: Elmer FEM** (free, 3D). Cases that are 3D and not
axisymmetric.

* A 3 x 3 and a 5 x 5 via array under a pad between two planes: the share of
  corner, edge and centre vias.
* The ladder of item 2 as a solid model.
* A pad fed through a component lead and solder, to test treating the pad as
  an equipotential.
* Heavy copper where the trace is not much wider than it is thick.

**Build.** A `studies/` folder, as FYTA has, with one script per case that
writes the same geometry for both tools. Store each reference result as a
small data file under `tests/data/`, with the tool version and mesh, so the
test suite compares against it without needing the tool installed. Both are
done; the results are kept in `studies/` beside the scripts, not under
`tests/data/`.

**Not independent.** padne and tools derived from it share FYPA's solver
ancestry. Agreement with them is a regression check, not evidence, and
should not be presented as evidence.

**Pass mark.** 2D cases within 1 % (same physics, different code). 3D cases
within 5 %; where a case falls outside, record it as a limit of the sheet
model with the conditions under which it appears.

**What it proves.** That a second code agrees, and how much accuracy the
sheet-per-layer model gives up at vias and pads. This is the nearest thing
to a commercial comparison without a licence.

**Size.** *Medium* for FEMM, *large* for Elmer.

### 6. The copper FYPA solves is the copper the CAD tool makes

**Reference.** Altium's own Gerber output for the Sandbox.

**Build.** For each copper layer, compare FYPA's geometry with the Gerber
film: area of the difference, and the largest distance between edges. Then
solve the same board twice, once from the Altium project and once from its
Gerbers through the Gerber importer, and compare every load voltage and via
current.

**Pass mark.** Area difference under 0.1 % per layer, no edge more than
10 µm out, load voltages within 0.5 % between the two routes.

**What it proves.** That a correct solver is being given the right copper.
Any difference found here is a major fault and is fixed before anything else
in this plan.

**Size.** *Small to medium.*

### 7. Published results

A search for published boards with results found no public board that has
both design files and measurements, and no table of per-via currents for a
via array from a measurement. What it did find, best first:

**A. Trefethen's polygon resistors.** Trefethen, *Analysis and design of
polygonal resistors by conformal mapping* (ZAMP 35, 1984), gives resistances
in squares, stated as accurate to 12 places, for dimensioned polygons: an L
shape (4.55872841596), a regular pentagon (1.11575250227), an irregular
ten-sided shape (2.05637359003), and the slit lengths that trim a square, a
diamond and an L to exactly 2 squares. Fully reproducible. Build these with
item 4.

**B. The Motz coefficients.** Published to six figures (401.162, 87.6559,
17.2379, ...). Build with item 4.

**D. A measured plane.** Novak, *Measuring milliohms and picohenrys in
power distribution networks* (DesignCon 2000): 0.52 mΩ measured between two
vias of 15 mil radius, 70 mil apart, on a half-ounce plane, against 0.547 mΩ
from a closed form. Reproducible as a two-pads-on-a-plane case, though the
plane's extent is not given and the reading is a low-frequency VNA one, not
4-wire DC.

**E. A measured board with a commercial solver beside it.** Einarsson,
Chalmers MSc thesis, 2025: a 2-layer board with 500 mm serpentine traces of
three widths and 10 mm fills crossing layers through 20 or 40 vias, measured
4-wire and solved in SIwave. The layout is shown only as a figure, so it
cannot be rebuilt as a test. It is worth quoting in item 8 for what it shows
about real boards: the commercial solver was within 0.1 to 5 % on the plain
traces and 14 to 26 % out on the nets with many vias, and one net varied by
15 % across five boards.

**Build.** A and B in item 4's test file. D as one row with the measured
value and the closed form side by side. E in validation.md as context, not
as a test.

**Pass mark.** A: 1 % at the default mesh, 0.1 % at a fine mesh. D: within
5 % of the measured value.

**What it proves.** A and B, the solver, against references that are cited
and exact. D, one measured number.

**Size.** *Small* for A, B, D and E.

### 8. An error budget for a real board

**Reference.** Fabrication tolerances from the standards and from fabricators'
published capabilities: finished copper thickness, barrel plating thickness,
etch loss on narrow traces, temperature.

**Build.** Use What-If to move each input across its tolerance on the Sandbox
and tabulate the change in drop, peak current density and via current. Put
the table in validation.md.

**Pass mark.** None; this is a statement, not a test.

**What it proves.** Nothing about the solver. It tells the reader what
accuracy to expect on a manufactured board, and that the inputs, not the
mathematics, set it. A sceptical PI engineer will ask for this.

**Size.** *Small.*

### 9. Making it something a user can check

**Validation structures in the Sandbox.** Draw the cases of items 1, 2 and 4
that suit a real board as new copper in a labelled "Validation" area of the
Altium Sandbox, each fed with 1 A like the existing pours: a pour with a
round hole, the via ladder, the ring of six vias, two unequal vias in
parallel, a van der Pauw cross, a neck-down. Existing structures are not
moved, because tests refer to their coordinates. The regression golden file
is regenerated once.

*Done 21 Dec 2026*, with a hatched pour added and a van der Pauw square for
the cross. The via structures needed room the board did not have, so the
board grew by 30 mm along its top edge. Each plane got a split line along
the old edge and keeps its saved split plane over the old area, so the
planes do not reach the strip and no older result moved (every piece of the
old copper meshed identically, voltages within 2e-12 V). Doing this found
that FYPA took a split plane's saved outline as the edge of its copper,
while Altium's film ends at the pullback and the split lines and only reads
the outline for the net; Altium saves the outline 0.0968 mil inside. FYPA
now reads it as Altium does, and a plane area that no split plane covers is
no copper (`fypa.altium_geometry._split_plane_regions`,
`tests/test_split_plane.py`). The unequal pair is fed by a ring pad round
each disc's rim, an Altium custom pad with a hole, so it keeps the
code-built case's exact reference.

**A README beside the board**, as FYTA's validation designs have: for each
structure, the formula, the expected number, and where to click to read
FYPA's number (probe, Current Cut, the via table).

**A five-minute walkthrough** in the user guide: open the Sandbox, press Run,
read three numbers, compare with three hand calculations.

**A `validate` command.** `FYPA.py validate`, and a matching entry on the
Help tab, runs the closed-form cases on the user's own machine and prints
the tables. The packaged executable has no access to
`tools/validation_numbers.py`, so today an executable user has to take the
document's word.

**validation.md.** Reorganise its summary by result (voltage drop, current
density, via current) against kind of evidence. Add "Known limits" and "Not
yet validated" sections, as FYTA's has.

**Size.** *Medium.* The Altium drawing is the slow part.

### 10. Bench measurement

Not scheduled: there is no fabricated board. The Sandbox with item 9's
structures is the coupon, and a few choices now make it measurable later by
anyone:

* Kelvin pads (separate force and sense) on every structure.
* The van der Pauw cross, so the real sheet resistance is measured on the
  board itself and no cross-section is needed.
* Sense taps on the strips between the ladder's vias. The voltage along each
  strip segment gives its current, and the difference between neighbouring
  segments is the current in the via between them.

At 1 A the long pours drop about 47 mV, which an ordinary multimeter reads.
The protocols in validation.md stay as they are, with their tables empty
until someone measures.

**Size.** *Large*, mostly bench time.

## Coverage map for everything else

DC in depth is above. The rest gets one check each, enough for a reader to
see that every feature has some evidence behind it.

| Feature | Evidence now | One check to add | Size |
|---|---|---|---|
| Regulators: LDO, switching, multi-phase, negative output | Unit tests of each stamp, power balance | A worked example in validation.md against the hand formulas in the user guide | Small |
| Series parts, diodes, freewheel diode | Unit tests | The same: one worked circuit against a hand calculation | Small |
| Remote sense | Closed form in `test_validation.py` | Add its row to validation.md | Small |
| Electrothermal | Closed form in `test_electrothermal.py` | Add to validation.md; cross-check one board against FYTA | Small |
| What-If: copper weight, temperature, plating | Unit tests | Scaling laws: `R` follows `1/t`, `1 + α ΔT`, and the barrel wall area | Small |
| Worst case and sensitivity | Unit tests | Compare with solving every corner outright | Small |
| Hatched pours | Geometry test; resistance against FEMM (1.1 % low at the default mesh; 12.6 % before the mesher refined thin copper); chamfered and diamond patterns against a fine mesh | Nothing further | - |
| Plane connections and reliefs | Geometry against Altium's Gerbers; one relief against FEMM (spokes within 0.67 %, resistance -1.4 %) | Nothing further | - |
| KiCad and Gerber import | Regression golden, loader tests | Item 6's two-route comparison | With item 6 |
| AC lumped level | Network arithmetic against scikit-rf, within 1e-9 (`studies/lumped_network.py`) | The PDN Tool comparison written up in validation.md; its licence must be accepted by whoever runs it | Small |
| Capacitor loop inductance | FastHenry on thirty mountings, eight via groups and four port pairs (`studies/fasthenry_cases.py`): plane spreading within 3.8 %, via groups within 5 %, mountings -4 to +14 %. Six of the mountings and two of the groups were not used to develop the model. The loop above one plane is checked by a second method (`studies/mount_surface_check.py`), -2 to +5 % | Finer FastHenry grids for the smallest parts, where the two references are up to about 10 % apart. The plane gap at the device's own vias, which is still shared the old way; winding traces and holes in the plane under the part | Small |
| AC plane solve | Cavity sums, within 3.5 %; spreading and current depth against FastHenry, within 3.8 % and 1.3 % | Nothing further without a VNA | - |
| Report pass and fail rules | Unit tests | Nothing further | - |

## Rules for every new case

* Record the source of every number and every assumption in validation.md.
  Say plainly what was not read or not known.
* Never tune the model to pass a case. If a case fails, record the failure
  and its likely cause, then decide separately whether the model should
  change.
* Add each case's numbers to `tools/validation_numbers.py`, so the tables can
  be printed again, and assert them in the test suite.
* A reference from another tool is stored with that tool's version, its mesh
  and the script that produced it.
* No private or third-party design appears in a test, a document or a
  screenshot. Every published case is a board built in code or the Sandbox.
* When a case passes, move its line out of "Not yet validated" in
  validation.md.

## Suggested order

1. **Items 1, 2 and 4, built in code.** No new copper, no new tools, and they
   close the two largest gaps.
2. **Item 3.** It reuses the current density work and then protects
   everything after it.
3. **Item 6.** Small, and a geometry fault would undermine the rest.
4. **Item 9.** Draw the structures once items 1 and 2 have settled which
   shapes are worth having on the board.
5. **Item 5, FEMM first.** The single 3D via is the most valuable case in it.
6. **Items 7 and 8, and the coverage map**, as they fit.
7. **Item 5, Elmer.** Done.
8. **Item 10**, if a board is ever made.

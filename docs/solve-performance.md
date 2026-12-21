# DC solve performance

See the [solve performance handoff](solve-handoff.md) for the decisions
on all eight work packages, the later measurements and the remaining
checks before distribution. The [solid copper display measurements](copper-display.md)
cover the separate wait for the viewer to show all layers.

In the first paired Standard comparison, the sum of the six boards'
median first-solve times fell from **78.34 s to 36.68 s**. For an
unchanged model in the same process, the sum fell from **18.95 s to
4.54 s**. This comparison includes the CPU extension and eight-thread
PARDISO. It predates the additional sharing of repeated hole coordinates.

| Board | Original first | New first | Original repeat | New repeat | New / original peak MB |
|---|---:|---:|---:|---:|---:|
| KiCad Sandbox | 0.352 s | 0.197 s | 0.017 s | 0.005 s | 94 / 97 |
| Sandbox | 4.533 s | 3.046 s | 2.152 s | 0.158 s | 1,104 / 1,357 |
| Board A | 8.449 s | 5.590 s | 1.568 s | 0.345 s | 812 / 1,013 |
| Board B | 12.844 s | 8.481 s | 4.643 s | 0.534 s | 1,474 / 1,822 |
| Board C | 19.120 s | 8.907 s | 4.504 s | 1.720 s | 1,281 / 1,529 |
| Board D | 33.045 s | 10.455 s | 6.068 s | 1.774 s | 1,589 / 2,118 |

Each row uses three paired fresh processes per revision with alternating
order. Peak memory is the Windows high-water mark for the main process
at the end of the first solve. It excludes worker memory. This series
used the profiling environment's Altium reader 2026.8.1. See
[measurement method](#measurement-method) for the timing boundaries.

All 54 electrical comparisons met the original target of less than
10⁻⁶ relative change. There were no verdict or membership changes.
The largest reported relative difference was 1.73 × 10⁻⁹ and the
largest load voltage difference was under 6 × 10⁻¹¹ V. For each board,
the first pair also preserved the ordered coordinates, triangle indices,
layer geometry and viewer overlays. This covered 5,027 meshes and
4,026,755 triangles. The original reader could reopen all six results.
These checks validate agreement with the original solution. They
cannot establish physical accuracy on their own.

## Choosing a mesh

Use **Standard** for the existing FYPA mesh policy. Choose **Draft** to
compare options quickly and **Accurate** to check close decisions. A finer
mesh can still miss a local feature. Check convergence at the location
of interest before relying on a hotspot value.

| Mode | Mesh policy | What to watch |
|---|---|---|
| Standard (default) | 0.6 mm, 20 degrees, width-aware refinement | Manual mesh size, angle and adaptive settings still apply. |
| Accurate | 0.3 mm, 20 degrees, full local refinement | Large planes can require substantially more time and memory. |
| Draft (approximate) | Up to 1.2 mm on large polygons, 0.6 mm below 360 mm², 20 degrees | Coarser traces and planes can change voltage drops, losses and via currents. Hotspots are indicative only. |

Draft targets three elements across the characteristic width where
Standard targets five. All modes keep pad and via grading, double
precision and support for Copper ROI. Peak current density at a sharp
corner or a small pad is mesh-sensitive in every mode. No fixed error bound
applies to a new board.

### Narrow copper inside a pour

The characteristic width is one number for a whole piece of copper, so it
says nothing about narrow copper inside a pour: the tracks of a hatched
pour, a neck off a pour, the lattice of webs a plane is left with between
the clearances under a BGA. Meshed at the pour's size, that copper is one
triangle wide, which is too coarse wherever its outline has a sharp inside
corner: the current crowds there and a single triangle cannot bend it. A
square hatch of 0.2 mm tracks read 12.6 % low in resistance against FEMM,
and the error is always in that direction.

In every mode the mesher now refines such copper to the same number of
triangles across as a narrow track on its own gets (five in Standard and
Accurate, three in Draft). It does so only where all of these hold:

- the copper is at most three triangles wide;
- it is within two triangles of a sharp inside corner (an inside angle of
  210 degrees or more; a round clearance does not count);
- it is in a current path: it joins two wide areas, or leads to a pin, or
  is a large area in its own right. A stub that leads nowhere, and a short
  web with the same wide copper at both ends, are left alone.

Every other mesh is exactly what it was. The same hatch now reads 1.2 % low
in Standard and in Accurate, and 2.1 % low in Draft.

What it costs, measured on six boards, the two public examples and four
others (cold solve, median of three runs, Standard):

| Board | Triangles | Cold solve |
|---|---|---|
| Sandbox | 1,022,493 to 1,023,254 (+0.1 %) | 3.34 s to 3.50 s (+5 %) |
| KiCad Sandbox | 15,508, unchanged | 0.19 s to 0.18 s |
| Board 3 | 507,592, unchanged | 4.15 s to 4.11 s |
| Board 4 | 33,678 to 33,796 (+0.4 %) | 4.04 s to 3.84 s |
| Board 5 | 1,553,660 to 1,597,938 (+3 %) | 5.12 s to 5.52 s (+8 %) |
| Board 6 | 3,171,860 to 3,402,839 (+7 %) | 10.77 s to 11.78 s (+9 %) |

Run to run these solve times vary by 10 % or so, which is the size of the
differences on boards 3 and 4. The Sandbox figure is the median of six
runs: its three 310,000-triangle planes are meshed one after another, and
looking each over costs 20 to 60 ms (meshing 0.58 s to 0.72 s). Boards 5
and 6 gain triangles where a plane has a lattice of 0.25 mm webs between
the clearances under a BGA, which is the copper this is for.

The results that moved most: on board 6 two small copper pieces with
thermal reliefs, a 0.374 mV drop to 0.401 mV (+7 %) and 1.251 mV to
1.299 mV (+4 %); on board 5 a 34.38 mV drop to 34.55 mV (+0.5 %); on the
Sandbox 1.600 mV to 1.604 mV. Every one rose: the coarser mesh had read
them low.

One copper piece may gain at most 2,000,000 triangles this way (a 40 x
40 mm hatch of 0.2 mm tracks reaches that). Past it the narrow copper is
meshed evenly but fewer triangles wide, the solve log says so, and the
report carries the finding "Narrow copper is meshed coarser than
intended" with the width reached. On the test hatch, 2.7 triangles across
read 2.3 % low and 1.4 across read 4.9 % low.

Not refined, and measured: a plane perforated by round clearances with
0.2 mm webs reads 1.1 % low; a 2 mm neck in a 10 mm strip 1.2 % low (it
is already four triangles wide; its error is at the two corners); a
thermal relief about 2 % low. A manual mesh that itself puts three or
four triangles across the narrow copper is refined only in parts or not
at all: the test hatch (0.2 mm tracks) reads 2.9 % low at 0.1 mm and
2.2 % low at 0.075 mm, the worst over all mesh sizes.

**Settings → Solver → Run and copper sensitivity** controls Copper ROI separately.
Skipping sensitivity saves work and removes the ROI ranking. Sharing
a field between identical terminals preserves the per-load result.
One field per rail instead ranks copper by its effect on the group's
current-weighted mean voltage. Individual loads can benefit differently.
Trimming treats very small variations as flat, so it can discard tiny
ROI contributions. Turn off grouping and trimming for full per-load
fields. These options leave the forward voltages unchanged for a fixed
set of active loads. Excluding a load changes the circuit being solved.

**Settings → Solver → Defaults for new designs** sets the quality a design
starts with. Change one design's under **Properties** for its next solve. The manual mesh fields
are available in Standard. Choosing a fixed preset preserves those values.
The title bar identifies a displayed Draft solution even while the form
contains pending edits. HTML, PDF and JSON reports record the solved mode.

```sh
python FYPA.py gui ExampleDesigns/Sandbox/Sandbox.PrjPcb --quality draft
python FYPA.py solve ExampleDesigns/Sandbox/Sandbox.PrjPcb check.pkl --quality accurate
python FYPA.py report check.pkl check.pdf --json
```

Use `--mesh-size` and `--mesh-angle` with Standard. A fixed preset and
manual mesh arguments in one command produce an error. The optional
`--micro-scale` changes the copper grid and pad tolerance independently
of quality. For self-heating, add `--electrothermal` to `gui`, `solve` or
`check`. Use `--heat-transfer` with a value in W/(m²·K) to change the
board's cooling or `--thermal-local` to study local cooling without
board heat spreading. These options change the model. See the
[thermal measurements](solve-thermal.md) for the effect of grid
construction and the limits of the model.

For large DC systems, the [experimental NVIDIA backend](solve-cuda.md)
can accelerate repeated solves without changing the mesh. The CPU is
the default. The GPU's first kernel compilation can be slower than a
complete CPU solve.

## How much accuracy changes

Across six DC boards, Draft and Standard preserved every load and rail
verdict from Accurate. The worst Draft load voltage difference was
0.307 mV. The largest change in a rail's peak current density was 92.7%
in Draft and 70.1% in Standard. A close voltage match says little about
the peak at a sharp corner.

The peak figures in this section and in the full tables were measured when
the report's peak was the 99.9th percentile of a layer's triangles. It is
now the mean over the hottest 0.05 mm² of a layer's copper (see
[Peak current density](validation.md#peak-current-density)), which moves
far less on the two public examples: by 0.7% in Draft and 0.2% in Standard
on Sandbox, and by 0.2% and 0.0% on KiCad Sandbox. Boards A to D have not
been measured again.

These medians cover the solver on prebuilt problems with a warm worker
pool. Each run rebuilt the mesh and factors. The two drop columns show
the largest relative supply-drop change from Accurate, counting loads
with at least 0.1 mV reference drop. Each board has its own maximum.

| Board | Accurate s | Standard s | Draft s | Standard drop | Draft drop | Draft peak J change |
|---|---:|---:|---:|---:|---:|---:|
| KiCad Sandbox | 0.066 | 0.029 | 0.020 | 0.011% | 0.036% | 57.0% |
| Sandbox | 10.386 | 2.678 | 0.821 | 0.270% | 0.280% | 46.6% |
| Board A | 2.238 | 2.039 | 1.407 | 0.079% | 0.178% | 10.6% |
| Board B | 5.600 | 3.619 | 3.011 | 0.314% | 0.571% | 92.7% |
| Board C | 1.536 | 1.345 | 1.017 | 0.175% | 0.429% | 4.0% |
| Board D | 0.344 | 0.318 | 0.317 | 0.895% | 0.895% | 2.6% |

Draft reduced the number of unknowns in Sandbox from 519,990 to 153,071.
Board D has few electrically active pieces. Draft saved about a millisecond
in this trial, well within timing noise. Importing and preparing its
geometry dominate the wait. See the [full experiment tables](solve-quality-results.md)
for the other numerical comparisons and the alternatives that were tested.

### A peak that depends on roundoff

The KiCad Sandbox example exposed a numerical issue in the original
solver. Some triangles have areas near 10⁻²⁷ mm² and identical voltage
at all three vertices. Their interpolated voltage is constant. Subtracting
nearly equal terms in the gradient calculation can still produce an
apparent current. The original 5 V rail peak varied from 930 to
1,062 A/mm² with the MKL thread count. Setting just those currents to
zero gave 48.0 A/mm², as did calculating gradients from voltage
differences. A [follow-up audit](solve-current-density.md) located the
near-edge seeds and compared integrated loss, device currents and both
hotspot measures across thread counts. The maximum face still depends
on mesh refinement.

New solves use voltage differences for the final fields. The thermal
loop retains its original gradient calculation. When opening older
solutions the reports retain the saved values and flag a rail when setting
current to zero on exactly equal-voltage faces reduces its peak by
more than both 1% and 0.001 A/mm². The comparison uses the same measure
as the reported result. Look for the warning at the top of the report and
the second value beside the copper layer table, or read `peak_j_note` in
JSON. This check affected one of the six Standard boards and changed no
electrical verdicts. It cannot catch every mesh artefact.

That count was taken when the reported peak was the 99.9th percentile of a
layer's triangles. The peak is now the mean over the hottest 0.05 mm² of a
layer's copper, in which a face of 10⁻²⁷ mm² carries no weight: on the
KiCad Sandbox solve above the original and the corrected fields both read
48.1 A/mm² and nothing is flagged. The check still runs, for a constant
face that holds real area.

### Alternatives

* Dropping via grading cut Board B's solver time from 3.62 s to 2.36 s
  but moved a supply drop by 12.06%. Enlarging the grading ratio to 1.8
  moved a drop by 7.14%. The three modes retain full grading.
* Skipping the adjoint solves saved 0.76 s on Sandbox and 0.64 s on
  Board B in this trial. That would remove current sensitivity data for
  Copper ROI. Computing these only on first use would require retaining
  the system or solving it again when opening an older result.
* The most aggressive combined trial took 0.53 s on Sandbox and 2.26 s
  on Board B. Across the six boards, the worst supply-drop difference
  reached 1.70% and a peak current density changed by 104%. This trial
  also disabled Copper ROI. It remains an experiment.

## Measurement method

The comparison starts from revision `34b7820`. A cold run uses a new
Python process for each board, reads the design and saved setup, builds
the problem, meshes and solves it, prepares viewer metadata, converts the
solution to its compact form and writes the pickle. The warm run in that
process supplies the previous per-net geometry and solves again through
compact conversion. Report rendering and interpreter startup are outside
those timers. A disk-cache hit and opening the viewer are separate tasks.

The public examples are followed by four anonymised designs in fixed
order. Board B has an unsymmetric system and the most unknowns. Board D
has the largest import and relatively little electrically connected copper.
The number of triangles alone is a poor predictor of import time.

### Repeat a measurement

From the repository root, choose a new output directory for each run.
The helper starts a fresh interpreter for each of three trials. It reads
the saved setup next to the board, like the GUI. The standalone
`FYPA.py solve` and `check` commands use the editor setup only when you
request `--saved-setup`.

```sh
uv run --no-sync python scripts/benchmark_solve.py ExampleDesigns/Sandbox/Sandbox.PrjPcb .cache/bench-standard
uv run --no-sync python scripts/benchmark_solve.py ExampleDesigns/Sandbox/Sandbox.PrjPcb .cache/bench-draft --quality draft
uv run --no-sync python scripts/benchmark_solve.py ExampleDesigns/Sandbox/Sandbox.PrjPcb .cache/bench-accurate --quality accurate
```

The output includes the median times and actual solver method. Each
trial saves `times.json`, `solve.log`, `first.json` and `repeat.json`.
The last two are electrical reports. The timed binary result is temporary.
To time an actual edit, add `--repeat-load-scale 1.05`. This increases
the current of each active current sink by 5% for the repeat only.
It leaves source set points and input files unchanged. Compare repeats
at the same load factor when checking two revisions. A first solve at
nominal load and a scaled repeat describe different operating points.
Keep this directory private because logs and reports contain design data.
Run the same board and settings under both revisions on an otherwise idle
machine. For an older checkout, copy just the script into its `scripts`
directory and select Standard. Check the solver names before comparing
the medians. A machine without MKL may use SuperLU instead of PARDISO.

## Implementation notes

* FYPA draws unsolved copper from its saved outlines and stubs. The
  standalone solver viewer can request the old display meshes with
  `mesh_disconnected=True`.
* Assembly preserves polygon, seed and triangle order. Small Windows
  loads bypass process startup. Large jobs send the costliest pieces
  first and batch small pieces while preserving their error locations.
* Re-solves can skip the copper contact search if the ordered geometry,
  connection groups and source flags still match. The cache retains
  indices into the current network list. If the node groups still match,
  it can also reuse the terminal mapping. Each solve stamps the current
  circuit. Reusing the assembled matrix requires
  the same mesh, ordered numerical stamps and contraction map. Changing a
  load current alone can reuse the matrix and factors. Sensitivity reuse
  also requires matching terminal rows, objective weights and trimming
  settings. Changing a load's share of a rail's current requires a fresh
  rail field. Changing resistance requires new numeric factors.
* The latest DC matrix can use up to 256 MiB with at least 2 GiB free.
  Sensitivity fields above 64 MiB and up to 128 MiB also require 2 GiB free.
  Unsymmetric factors normally stay below 1 GiB and need at least 2 GiB
  free and four times the estimated factor size. Keeping between 1 GiB and
  2 GiB of factors requires at least 8 GiB free. These limits cover
  individual retained entries. A solve can use much more working memory.
* Optional C++ kernels evaluate triangle weights, diagonal entries and
  power density, assemble sparse columns, and prepare the upper triangle
  for the symmetric sparse solver. The same extension can evaluate heat
  generation and update the sparse values during self-heating. The
  [build instructions](developer-guide.md#optional-native-dc-kernels)
  include a switch for the NumPy implementation.
* The result writer can group dense primitive coordinates into double
  precision arrays for transport. The pickle restores the same editable
  lists with standard NumPy and Python operations. Earlier readers need
  no new decoder. The NumPy path can also group dense holes during a
  solve. The optional extension can pack existing lists at write time.

## Isolated measurements

On Board D, skipping the 9,330 display-only pieces removed 6.88 s of
meshing. The overall median fell from 34.06 s to 30.99 s in this
single-change trial. More time was then spent waiting for background
geometry. The main process's peak working set fell from 2,118 to 2,028 MB.
The saved compact solution stayed at 163.26 MB because it already omitted
these meshes. The viewer produced identical grey vertex positions and
colours for 405,501 vertices in an offscreen check.

The following three-run medians cover the complete Laplace assembly on
the same prebuilt meshes, including coordinate collection, indices and
diagonals. The NumPy version limits temporary arrays and writes directly
into the final sparse values. The C++ version also fuses the triangle
arithmetic. All mesh coordinates, triangle indices and assembled triples
matched on all 5,027 connected pieces.

| Design | Triangles | Original, ms | NumPy, ms | C++, ms |
|---|---:|---:|---:|---:|
| KiCad Sandbox | 15,508 | 3.02 | 2.78 | 1.96 |
| Sandbox | 1,042,334 | 309.18 | 180.31 | 130.62 |
| Board A | 873,983 | 222.68 | 150.68 | 112.39 |
| Board B | 1,553,660 | 488.84 | 274.42 | 200.95 |
| Board C | 507,592 | 162.37 | 91.65 | 74.20 |
| Board D | 33,678 | 5.53 | 5.27 | 3.95 |

On Sandbox, extracting the upper triangle of the 519,990-row matrix for
PARDISO took 96.4 ms with SciPy and 19.9 ms with the extension. These are
medians of nine interleaved pairs. The values, offsets and column indices
agreed byte for byte, including explicit zero diagonals. Unsymmetric
systems use the full matrix and skip this step.


### Repeating an edit

For the following measurements each change was enabled separately. Times
include a solve of the changed circuit. Adding the savings from different
trials would count some of the same work twice.

**Current changes.** FYPA can reuse the indices that attach each terminal
to the copper and the map that merges equipotential nodes. It still checks
the current connections and circuit values. On Board B, indexing and
contraction fell from 82.17 to 7.95 ms per edit. The whole request, from
building the circuit through compact viewer data, fell from 398 to 361 ms.
The initial index pass cost 23 ms more and retained an extra 5.52 MiB.
Board D's index pass was already short. Its whole request stayed near
1.12 s.

Three alternating pairs of processes on each design covered current
changes of +3.125%, +9.375% and -3.125%. All 78 comparisons of the matrix
and right-hand side were byte-identical. All 36 checked nominal and edited
reports agreed within the strict tolerance. The largest relative L2
difference across the sampled solution and sensitivity vectors was
1.09 × 10⁻¹⁴.

**Material changes.** A change to temperature or copper thickness can
leave all triangle locations unchanged. With at least 8 GiB available,
FYPA can keep the mesh and rebuild conductances from its original
coordinates. Changed copper outlines, terminal geometry or meshing settings
still invalidate the mesh. With less memory FYPA drops a mismatched model
before building a new one.

The figures below are seconds in the solver, starting with a previously
solved design. Each row compares rebuilding the mesh against reusing it.
The first trial sets ambient temperature to 65, 42 and 75 °C. The second
sets thickness to 110%, 95% and 102.5% of nominal. The median of the three
changed operating points is shown for each trial.

| Board | Temperature, rebuild | Temperature, reuse | Thickness, rebuild | Thickness, reuse |
|---|---:|---:|---:|---:|
| KiCad Sandbox | 0.0186 | 0.0067 | 0.0207 | 0.0066 |
| Sandbox | 1.7483 | 1.1928 | 1.7384 | 1.1987 |
| Board A | 1.4179 | 0.6864 | 1.3767 | 0.7056 |
| Board B | 3.4602 | 2.4593 | 3.4260 | 2.4079 |
| Board C | 0.8614 | 0.4261 | 0.8713 | 0.4282 |
| Board D | 0.3040 | 0.0453 | 0.3127 | 0.0484 |

All 48 report pairs passed. The assembled matrices and triangle data
were identical. On the first changed point of each trial the maximum
absolute voltage difference across all saved vertices was 8 × 10⁻¹⁵ V.
The stored sensitivity deltas and offsets matched exactly.

### Processor-specific code

A separate compiler experiment used the complete set of 4,026,755
triangles. The generic C++ build, a host-specific build and three
alternative memory layouts produced identical arrays. Each ran eleven
times per board, rotating and reversing the order. The sum of the six
median assembly times was 289.4 ms for portable x64, 291.7 ms for the
host-specific build and 288.9 to 292.9 ms for the alternatives. None
showed a useful end-to-end advantage. The distributed build can keep
the baseline instruction set and strict floating-point arithmetic.

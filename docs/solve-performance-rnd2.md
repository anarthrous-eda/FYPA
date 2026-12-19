# Solve performance, round 2: plan

19 December 2026 · Measured on `4627304` (main) · Follows the round 1 work in `8ce09ab`

**Status: every package has been worked on, on branch
`perf/solve-rnd2`.** P3, P4, P8 (item 1) and P9 were done in the
[first pass](#results-of-the-first-pass), and P1 (step 1), P2 (items 1
to 3 and the CLI caches) and P5 (in part) in the
[second pass](#results-of-the-second-pass). P6 and P7 were measured and
ruled out. Most of P10 no longer applies. The rest of this document is
the plan as it was written before that work, with a result note added to
each package.

This document lists what is still worth doing after the round 1 work
described in the [handoff](solve-handoff.md) and
[performance guide](solve-performance.md), with fresh measurements, a
ranked set of work packages and the trials that were run and ruled out
while preparing it.

## Summary

There is still a lot to gain, but it has moved. Round 1 made the solver
itself fast enough that three other things now dominate:

1. **Reading the design is 52% to 68% of a first solve on the three large
   boards.** One function, the binary board read, is more than half of
   that on two of them. A good part of it is work FYPA never uses.
2. **A board with one regulator pays for a fully unsymmetric solve.**
   Board B's system has 747,078 unknowns and a single regulator. That one
   column doubles the factor size and the numeric time, and it switches
   off the reuse that makes value edits fast on symmetric boards.
3. **On a large board, a repeat solve spends 64% to 80% of its time
   rebuilding things the edit did not change** (problem assembly and
   viewer records). The solver's share is around 0.1 s.

Inside the linear solve, the numeric factorisation is no longer the
cost. On Sandbox, PARDISO's analysis takes 0.75 to 0.92 s, the numeric
factorisation 0.15 s and the twelve sensitivity fields 0.70 to 0.75 s.
Work on the analysis and the sensitivity solves has more to give than
any change to the factorisation.

| Rank | Package | Helps | Expected gain | Accuracy |
|---:|---|---|---|---|
| 1 | [P1 Board file read](#p1-board-file-read) | First solve, every large board | 2 to 4 s on boards C and D | Exact |
| 2 | [P2 Schematic and annotation side of import](#p2-schematic-and-annotation-side-of-import) | First solve, schematic-heavy boards | 1 to 3 s on boards A, B and C | Exact |
| 3 | [P3 One factor for unsymmetric boards](#p3-one-symmetric-factor-for-unsymmetric-boards) | Boards with a regulator or remote sense | About half the factor time and memory. Value edits several times faster | Exact to rounding |
| 4 | [P4 Regulator and diode loops](#p4-regulator-gain-and-diode-loops) | Adaptive gain, diode curves | One factorisation instead of up to 12 full solves | Exact to loop tolerance |
| 5 | [P5 Repeat solves on large boards](#p5-repeat-solves-on-large-boards) | Every edit on a large board | 1.4 to 1.8 s down to under 0.5 s | Exact |
| 6 | [P6 Analysis phase](#p6-the-analysis-phase) | First solve, plane-heavy boards | 0.4 to 0.6 s on Sandbox | Exact to rounding |
| 7 | [P7 Sensitivity fields](#p7-sensitivity-fields) | Boards with many loads | Up to 0.7 s sooner on Sandbox | Exact |
| 8 | [P8 Mesh where it matters](#p8-mesh-where-it-matters) | Plane-heavy boards | About 2x on Sandbox at the same drop error | Small, measured |
| 9 | [P9 Electrothermal loop](#p9-electrothermal-loop) | Self-heating solves | Fewer iterations, no repeated analysis | Within loop tolerance |
| 10 | [P10 Smaller items](#p10-smaller-items) | Various | 0.2 to 1 s each | Exact |

Gains are estimates bounded by the measured size of the stage each
package attacks. Several packages overlap, so they do not add.

## Results of the first pass

19 December 2026 · branch `perf/solve-rnd2` against `4627304` · idle machine

**Electrothermal solves and anything involving a regulator are now two to
seven times faster. Plain first solves and load edits are unchanged.**
The table gives seconds for two fresh processes on each side. Times cover
problem assembly, meshing and solving. Reading the design is outside
them. Standard quality, CPU, native kernels and sensitivity fields on.

| Board | Scenario | Main | Branch | Faster by |
|---|---|---:|---:|---:|
| Board B | First solve | 4.05, 3.89 | 3.75, 3.81 | 4% |
| Board B | Resistance edit | 2.26, 2.29 | 1.20, 1.23 | 1.9x |
| Board B | Thermal | 14.72, 15.82 | 3.70, 3.93 | 4.0x |
| Board B | Repeat thermal | 14.82, 15.56 | 2.06, 2.20 | 7.2x |
| Board B | Adaptive gain | 6.06, 5.69 | 2.79, 3.17 | 2.0x |
| Sandbox | Thermal | 2.97, 3.41 | 2.95, 2.69 | 1.1x |
| Sandbox | Repeat thermal | 2.85, 2.86 | 2.13, 2.22 | 1.3x |
| Board A | Thermal | 3.82, 4.09 | 3.31, 3.50 | 1.2x |
| Board A | Repeat thermal | 3.59, 3.88 | 1.59, 1.75 | 2.3x |
| Board C | Thermal | 5.52, 5.17 | 5.06, 5.49 | none |
| Board C | Repeat thermal | 5.04, 5.87 | 1.38, 1.46 | 3.6x |
| Board D | Thermal | 5.64, 6.06 | 5.69, 5.83 | none |
| Board D | Repeat thermal | 5.93, 6.19 | 1.34, 1.25 | 4.7x |

"Faster by" compares the lower time of each pair.

* **First solve**: a cold mesh and solve.
* **Resistance edit**: 50 lumped resistances scaled by 1.25 and solved
  again on the cached mesh.
* **Thermal**: an electrothermal solve with the board heat model on a
  warm mesh. **Repeat thermal**: the same again with every load current
  scaled by 1.05.
* **Adaptive gain**: adaptive SMPS gain on. Board B is the only one of
  the five with an eligible regulator.

First solves, load edits and resistance edits on the four symmetric
boards changed by less than the difference between the two runs. With the
adaptive mesh option on, Sandbox goes from 1,042,334 to 307,085 triangles
and its mesh and solve stage from 2.69 to 1.21 s. The option is still off
by default.

### What was built

| Package | Change | Accuracy, measured |
|---|---|---|
| P3 | An unsymmetric system is solved through its symmetric part plus a rank-k correction (the Woodbury identity), for up to eight regulator and remote-sense terms. The unsymmetric LU stays as the fallback and now keeps its analysis across value edits and thermal iterations. Batches of up to three right-hand sides (six on the LU) are solved one column per call. | Every forward and sensitivity vector on Board B within 2.4 x 10⁻¹² relative of main, in all five scenarios. Synthetic boards with three regulators, remote sense, switch legs and a sensed source within 10⁻¹⁰. |
| P4 | A gain edit needs no factorisation and no forward solve: the symmetric part does not contain the gains. Gain and diode iterations skip the sensitivity fields, and the converged problem is solved once more with them. | Converged gain equal to main within 6 x 10⁻¹⁴. Load voltages within 2 x 10⁻¹² V. |
| P7 | Nothing built beyond the per-column solves above. Subsystem splitting, more solve threads and sparse right-hand sides were measured and ruled out. | Exact. |
| P8 | The adaptive mesh option grades only pours predicted to lose at least 50,000 triangles. Every other piece is meshed as with the option off. | Five boards identical to Standard. Sandbox: see P8. |
| P9 | Anderson acceleration of the temperature update, and the board heat model kept between solves. | Largest load voltage change 17 µV, largest rise change 0.07 K, on six boards. |

### Findings worth knowing

* **Remote sense on main relies on a fallback.** PARDISO's unsymmetric
  factorisation missed the accuracy tolerance on every remote-sensed test
  system tried on unmodified main (a regulator or a source with sense
  pads). SuperLU then gave the right answer, so results were correct, but
  SuperLU is far slower and is not tried above 2,000,000 unknowns. The
  new route solves these systems directly.
* **With its analysis kept, the LU is nearly as fast as the new route on a
  single value edit.** The symmetric route wins clearly where the gains
  change, on the first solve, on remote sense and on memory (half the
  factor). For forward-only thermal iterations with several regulators
  the LU with a kept analysis would be faster. See P3.
* **MKL solves one right-hand side two to four times faster than its
  share of a small batch.** A batch gives each thread whole columns to
  solve serially. See P7.
* **Most of a repeat thermal solve was rebuilding the board heat model.**
  On boards C and D, 3.1 and 4.1 s of about 5 s went on rasterising the
  copper and factorising the heat grid again for an unchanged layout.

### Decisions needed

1. **Should the sensitivity fields arrive after the forward result?** P7
   item 1 changes what the user sees for a moment. It was not built.
2. **Should selective variable density become part of Standard?** At the
   option's factor of 3 Sandbox misses the rail-loss bar by 0.02 points
   (0.12% against 0.1%). At 2.5 it meets every bar with a 1.9x gain. Peak
   current density moves by up to 14% in both cases.
3. **Memory against time for the kept heat model.** Board D's factor is
   2.05 GiB. It is kept only while at least four times its size is free
   (8.2 GiB here) and released when a solve runs with electrothermal off,
   on cancel and when the viewer closes.

### Not done

* P4 item 3: diode updates still refactorise numerically on each
  iteration.
* P8 items 2 and 3: the single-pass graded mesh and the error estimate.
* P9 item 3: the GPU electrothermal prototype was not touched.
* On the LU fallback, a thermal solve still analyses twice (the
  isothermal solve, then the first iterate).
* The limit of eight correction terms is a judgement from Board B's phase
  times, not a measurement on a board with many regulators.

## Results of the second pass

19 December 2026 · branch `perf/solve-rnd2` against a clean checkout of
its base `4627304` · idle machine

**Board C's first solve is 2.1 s faster and its repeat 0.4 s faster. A
warm reopen of board C is 0.6 s faster. The other boards gain less,
because the schematic side of the import now sets their load time.**
Seconds for two fresh processes per side, from `scripts/benchmark_solve.py`
(first solve includes the design read and the result write; no extract
caches) and from a load with the cache folder (cold, then warm with its
caches).

| Board | Scenario | Base | Branch |
|---|---|---:|---:|
| Sandbox | First solve | 4.19, 3.66 | 3.59, 3.73 |
| Board B | First solve | 15.32, 12.82 | 12.50, 13.10 |
| Board B | Repeat | 0.42, 0.32 | 0.33, 0.30 |
| Board C | First solve | 14.60, 14.61 | 12.49, 12.66 |
| Board C | Repeat | 1.65, 1.17 | 0.73, 0.75 |
| Board C | Warm reopen | 2.60, 2.44 | 2.05, 1.85 |
| Board D | First solve | 11.52, 11.03 | 11.65, 11.54 |
| Board D | Repeat | 1.39, 0.90 | 0.92, 0.84 |
| Board D | Cold load | 6.40, 6.35 | 6.00, 5.71 |

Board A's design was edited during the session and is not comparable
with the earlier tables (see below).

### What was built

| Package | Change | Accuracy, measured |
|---|---|---|
| P1 | FYPA's read-only board reader skips three kinds of write-back work: a state signature per record, a second full parse of ShapeBasedRegions6, and the component-body custody record. The record methods are wrapped once and return nothing only on the thread that is reading, and only while it reads. | The extracted project identical field by field (floats by bit pattern) on all five Altium boards. |
| P2 | Child-sheet netlists are kept in memory and in the cache folder, keyed by the sheet's bytes, the netlist options and the extractor. The schematic worker is stopped once its result is in. The GUI imports the reader while the launcher waits. `solve` and `check` use the extract caches, with `--no-cache` to read afresh. | Exact: the same netlist objects or their pickled copies. |
| P3 fix | A system the symmetric route failed for goes straight to the LU on later solves. | Exact. |
| P5 | Garbage collection paused while the problem is built. | Exact. |

### Findings worth knowing

* **The schematic side now sets the cold import time on boards B, C
  and D.** The schematic worker takes about 7.6 s on board B (0.8 s
  import, 5.4 s parsing seven sheets, 1.4 s compiling) and 6.6 s on
  board C (1.9 s parsing 21 sheets, 3.9 s compiling), against 1.8 s and
  5.3 s for the board side. So P1's 2.2 to 2.6 s from the board read
  shows only partly in the load time. Two of board B's sheets take 2.4
  to 2.5 s each, mostly pin records.
* **Parsed sheets cannot be pickled** (the reader's records hold weak
  references), so sheets cannot be parsed in parallel processes and
  handed to the compile without changes to the reader.
* **Main moved during the work.** Commit `07723ff` landed on main and
  makes the open-loop check reject board A's edited design (a source with
  an ideal return whose loads return through GND). This branch's changes
  apply to `07723ff` without conflict, and there pass ruff, ty and 4,202
  tests with the one failure main also has.
* **A near-singular board with regulators pays about 3 s once.** Board A's
  edited design is a 1.57 M-unknown near-singular system with two
  regulator channels. The symmetric route is tried first and fails the
  residual check, so the first solve took 21.3 s against 18.5 s on the
  base. Later solves of the same system skip it: 9.3 s against 8.6 s.
* **Most of P10 no longer applies,** see its result note.
* **The branch was then moved onto main at `92a91d0`.** That commit adds
  multi-phase regulators, whose element delivers only its ``share`` of
  the output current. The symmetric part keeps the full current at the
  output pins and the difference joins the regulator's correction term,
  so a multi-phase stage still takes the symmetric route. The low-rank
  tests now include multi-phase stages and negative outputs. Against
  `92a91d0` the board extraction is again identical on all five boards.
  The timings in this section were taken before the move.

### Decisions needed

1. **Sharing viewer records between solves.** They depend only on the
   design and take 0.32 s on board C and 0.48 s on board D of each
   repeat. The session cache deliberately never keeps them (they are
   mutable), and a pickled copy takes longer to load (0.70 s on board C)
   than to rebuild (0.53 s). Sharing them is the remaining repeat-solve
   gain, if nothing mutates a record after it is built.
2. **A packed result format.** Reading board D's 124 MB result back takes
   1.5 s and writing it 1.0 s, in per-object cost: records of small
   float32 rings and per-primitive dicts. A packed layout would fix that,
   but older readers must still open new results.

### Not done

* P1 step 2 (bulk decoding of fixed-layout records) and step 3. After
  step 1, tracks, vias and pads take 0.5 s on board C and 0.8 s on board
  D, and FYPA reads them through record properties a bulk decoder would
  have to reproduce exactly.
* P2 item 4 (per-sheet schematic extract): the compile needs every
  parsed sheet in one process, see above. Item 5 is answered above: the
  compiled netlist is what annotations resolve pins and local nets
  against, and it is now the critical path.
* P5 caching of design-only problem parts: `build_problem` takes 0.15 to
  0.20 s on a repeat once collection is paused, of which the coupling
  networks are 0.04 to 0.06 s.
* The CLI does not import the reader in the background: it overlaps
  with FYPA's own imports for only 0.2 s, and with the reader already
  loaded a board under 24 MB is read without the worker.

## Where the time goes now

### Read this first: the measurements were taken on a busy machine

Another process used about 8 of the machine's 20 hardware threads for
the whole session. Absolute times below are inflated and noisy. Board B's
benchmark varied from 22 to 44 s for a first solve that round 1 measured
at 8.5 s. The shares, the call trees and the ratios between PARDISO
phases are the evidence used here. The absolute times are not comparable
with the round 1 tables.

**Step 0 of this plan is to repeat the six-board benchmark at this
revision on an idle machine.** That also settles a question this session
could not: whether first solves have become slower since round 1 (the
later feature commits and the 2026.11.26 reader both add import work) or
whether the difference is all contention.

### First solve

Medians of three fresh processes with `scripts/benchmark_solve.py`,
Standard quality, CPU, optional native kernels on.

| Board | First solve | Read design | Build and solve | Viewer records | Write | Read share |
|---|---:|---:|---:|---:|---:|---:|
| Board C, 252,440 unknowns | 13.40 s | 9.13 s | 3.07 s | 0.57 s | 0.47 s | 68% |
| Board D, 11,598 unknowns | 14.73 s | 7.73 s | 4.32 s | 1.21 s | 1.15 s | 52% |
| Board B, 747,078 unknowns | 24.56 s | 16.26 s | 7.81 s | 0.22 s | 0.15 s | 66% |

A sampling profile of one cold run per board shows what is inside the
read. Profiling slows Python-heavy code, so these are larger than the
times above. Use them for proportions.

| Inside "Read design" | Board B | Board C | Board D |
|---|---:|---:|---:|
| Whole stage (profiled) | 9.7 s | 15.7 s | 10.5 s |
| Binary board read (`read_pcbdoc`) | 1.3 s | 9.2 s | 6.8 s |
| Waiting for the schematic worker | 6.0 s | small | small |
| Schematic worker shutdown (`join`) | 0.9 s | 0.5 s | 0.3 s |
| `import altium_monkey` | 0.9 s | 1.1 s | 1.0 s |
| Board fields (`_extract_pcb_fields`) | small | 1.7 s | 1.1 s |
| Annotations (`parse_annotations`) | small | 1.9 s | 0.6 s |

### Repeat solve

| Board | Repeat | Problem assembly | Solver | Viewer records |
|---|---:|---:|---:|---:|
| Board C | 1.42 s | 0.64 s | 0.12 s | 0.50 s |
| Board D | 1.77 s | 0.22 s | 0.09 s | 0.91 s |
| Board B | 0.70 s | 0.09 s | 0.48 s | 0.13 s |

Each row gives the median of three runs per column, so a row does not
sum to its total. Board D's problem assembly ranged from 0.12 to 0.92 s
across the three runs.

### Linear algebra

Timed directly on the reduced systems captured from real solves, eight
MKL threads, best of two or three. Sandbox is symmetric with 519,990
unknowns. Board B has 747,078 and was timed during heavier contention,
so compare its two rows with each other only.

| System and method | Analysis | Numeric | One solve | Factor entries |
|---|---:|---:|---:|---:|
| Sandbox, symmetric indefinite (current) | 0.75 to 0.92 s | 0.15 s | 0.13 s | 18.4 M |
| Sandbox, same with a saved ordering supplied | 0.32 s | 0.15 s | 0.25 s | 18.4 M |
| Board B, unsymmetric LU (current) | 3.03 s | 0.95 s | 0.45 s | 32.9 M |
| Board B, symmetric part only (proxy for P3) | 2.48 s | 0.51 s | 0.30 s | 16.9 M |

Sandbox's twelve sensitivity fields took 0.70 to 0.75 s in one batched
call. That is about five numeric factorisations.

Two structural facts came out of the captured matrices:

* **Board B is unsymmetric because of one regulator.** The system has
  four constraint rows in total. Everything else is symmetric.
* **Sandbox is four independent systems** of 352,604, 162,488, 4,395 and
  503 unknowns that are factorised as one. Board B is a single system.

## Accuracy contract

The tiers are those used in round 1.

* **Exact**: results identical, or every reported metric within 10⁻⁶
  relative. May ship in the default solve.
* **Small, measured**: worst load drop change at most 0.05% relative and
  0.01 mV, rail loss at most 0.1%, maximum via current at most 0.5%, no
  verdict change. May ship in the default solve with the numbers stated.
* Anything larger is an opt-in mode, labelled in the UI and the report.

Every package below names its tier and its proof. Keep the existing
residual check against the original equations in every solver path. It
is the safety net that lets the reformulations below fall back instead
of returning a wrong answer.

## Work packages

### P1 Board file read

**Evidence.** On board C the binary board read is 9.2 s of a 15.7 s
profiled import, and 6.8 s of 10.5 s on board D. The reader is a
general round-trip parser. It builds one Python object per primitive and
keeps what is needed to write the file back. FYPA only reads. Profiled
seconds inside the read:

| Work | Board C | Board D | Used by FYPA? |
|---|---:|---:|---|
| Second full parse of shape-based regions (`_strict_shapebased_region_count`, write-repair bookkeeping) | 1.5 | 1.5 | No |
| Component body records and their pairing (`capture`) | 1.4 | 0.3 | Not from this object. No code in `fypa/` reads them |
| Component parameter and text record decoding | 1.75 | 1.76 | Partly |
| Pad, via, track, region and shape-based region records | 3.9 | 2.5 | Yes, the geometry only |

**Do, in this order.**

1. Extend the existing read-only subclass in
   [fypa/altium/_region_holes.py](../fypa/altium/_region_holes.py) (already
   gated to the two known reader versions, with a retry on the original
   reader) to skip the strict region count, the component body section,
   raw stream storage and per-record state signatures. Confirm first that
   the 3D body loader takes its bodies from its own read.
2. Decode the fixed-layout primitive streams (tracks, arcs, vias, fills
   and the fixed part of pads) in bulk with NumPy structured types,
   straight into the arrays `_extract_tracks` and its siblings build.
   Keep the record-by-record reader as the fallback for any record whose
   size or type byte does not match.
3. If the read is still the largest stage, parse the independent
   primitive streams in the already-warm worker processes. Measure the
   cost of returning the results before committing to this.

**Gain.** Step 1 removes about 30% of the board read on boards C and D
(2.9 of 9.2 s and 1.8 of 6.8 s profiled). Step 2 targets most of the
remaining primitive time.

**Proof.** Exact. The extracted project must be identical field by field
on all reference boards under both pinned reader versions, using the
extraction comparison from round 1, plus identical reports. Test damaged
and truncated streams, since the reader's recovery rules are part of
what is being bypassed.

**Stop rule.** If step 1 gives less than 1 s un-instrumented on boards C
and D, check the profile attribution before starting step 2.

**Result.** Step 1 is done. Un-instrumented, the board read went from
5.32 to 3.14 s on board C and from 5.03 to 2.42 s on board D. Profiled,
the skipped work was: the strict region recount 2.1 s, the record
signatures 2.2 s (pads 0.85, shape-based regions 0.83, regions 0.39,
vias 0.16) and the body custody 0.9 s on board C. Everything FYPA reads
is unchanged, field by field on five boards. The wrappers are installed
only if every expected method exists, and the reader-version gate is
unchanged.

Steps 2 and 3 were not built. After step 1 the reader's own sections
take, warm, 0.67 s for ShapeBasedRegions6 and 0.62 s for Regions6 on
board C, and 0.44 s for Tracks6 on board D. The fixed-layout sections
step 2 targets come to 0.5 s on board C and 0.8 s on board D, and
FYPA's extraction reads them through record properties (layer, net,
flags) that a bulk decoder would have to reproduce exactly.

### P2 Schematic and annotation side of import

**Evidence.**

* Board B waits 6.0 s for the schematic worker while its own board read
  takes 1.3 s. The schematic parse and netlist compile set the import
  time on schematic-heavy designs.
* On board C, annotations spend 1.35 s compiling one child sheet's
  netlist again in the main process
  (`_resolve_local_net_pins_child_sheet`, half reading the sheet and half
  compiling it), after the worker has already read every sheet.
* `import altium_monkey` costs 0.9 to 1.2 s per fresh process. It was
  0.35 s in the round 1 profile. Both the main process and the schematic
  worker pay it.
* Joining the finished schematic worker blocks for 0.3 to 0.9 s.

**Do.**

1. Return per-sheet netlists from the schematic worker, or cache them by
   sheet content, so annotations never recompile a sheet.
2. Start importing the reader on a background thread when the launcher
   opens, and in the CLI before the project file is read. Find out which
   submodules the import pulls in eagerly and whether FYPA needs them.
3. Do not wait for the worker process to exit. Take its result and let
   it finish in the background, or keep one warm worker for the session.
4. Cache the schematic extract per sheet, keyed by content, so editing
   one sheet reparses one sheet. Give the CLI the same extract caches the
   GUI has, for repeated `check` and `solve` runs.
5. Investigate what the solve consumes from the compiled netlist. If a
   design's directives need only component parameters and pin nets that
   the board file already holds, a lighter scan may be enough. This is a
   question to answer, not a change to make yet.

**Gain.** Items 1 to 3 are worth roughly 1 to 3 s on the boards measured.
Item 5 is the only route to a large cut for board B's first import.

**Proof.** Exact: identical extracted project, directives and reports.

**Result.** Items 1 to 3 and the CLI caches of item 4 are done.

* Item 1: the child-sheet netlists are kept rather than returned by the
  worker. Which sheets annotations will need is only known after
  annotations run, and compiling all of them in the worker would add to
  board B's critical path. Board C's warm reopen went from 2.44 to
  1.85 s (annotations 0.48 to 0.11 s). A cold load still compiles them
  once.
* Item 2: the reader's own package import is 0.86 s, spread over many
  eagerly loaded submodules, so FYPA cannot import less of it. The GUI
  starts it when the launcher opens. In the CLI a background import
  overlaps with FYPA's own imports for only 0.2 s (1.35 to 1.14 s
  measured), and it would make a board under 24 MB load without the
  worker, so it is not used there.
* Item 3: the worker is stopped as soon as its result is in. It holds
  no files or locks, and freeing its schematic model took 0.3 to 0.9 s.
* Item 4: `solve` and `check` now use the viewer's extract caches.
  `--no-cache` reads afresh and still refreshes them. Per-sheet caching
  of the schematic extract was not built (see the second-pass results).

### P3 One symmetric factor for unsymmetric boards

**Evidence.** A regulator's input draw, and a remote-sensed source's
constraint row, are the only unsymmetric stamps. On board B that is one
column. Because of it the whole system takes the unsymmetric path, which
today means:

* twice the factor entries (32.9 M against 16.9 M) and about twice the
  numeric time (0.95 s against 0.51 s),
* **no reuse of the analysis.** A changed matrix discards the solver and
  starts again, so every resistance edit, thermal iteration and gain
  iteration pays the analysis as well. In the measurement that is 3.0 s
  of a 4.0 s factorisation. The symmetric path refactorises numerically
  only,
* a second factorisation of the transpose for sensitivity fields after a
  thermal run.

**Do.**

1. **Small first step, independent of the rest:** keep the unsymmetric
   solver object and refactorise numerically when the sparsity pattern is
   unchanged, as the symmetric path does. Caveat to verify: MKL's
   unsymmetric defaults use value-dependent scaling and matching that are
   computed during analysis. Reusing them for changed values is allowed
   but can cost accuracy. The residual check decides, with a fresh
   analysis as the fallback.
2. **The reformulation:** write the system as a symmetric matrix plus a
   correction of rank k, where k is the number of regulators and
   remote-sensed sources. The symmetric matrix is the same circuit with
   each regulator's input draw removed and each sensed source reading its
   own output pins. Factorise that with the existing symmetric path.
   Solve it for the right-hand side and for the k correction columns in
   one batched call, then solve a k by k dense system (the Woodbury
   identity). Sensitivity fields use the same factor with the correction
   transposed.
3. Fall back to the current LU when the symmetric part is singular or
   the corrected solution fails the residual check.

**Gain.** About half the numeric time and half the factor memory on a
first solve, less the cost of k extra solves, so the first-solve gain is
modest when k is small and negative when k is large. Set a limit on k
from measurement. The larger gain is on every later solve: value edits,
thermal iterations and gain iterations become numeric-only or need no
factorisation at all. It also lifts the 8 GiB headroom rule that large
unsymmetric factors need today.

**Proof.** Exact to rounding. Compare every forward and sensitivity
vector with the current path to 10⁻¹⁰ relative on board B and on
synthetic cases with several regulators, remote sense, switch legs and
both together. All reports identical within 10⁻⁶.

**Stop rule.** Drop step 2 if a correct implementation is not faster
than step 1 alone on a value edit.

**Result.** Both steps are implemented. PARDISO phase times on Board B,
idle machine, eight threads:

| Phase | Symmetric part | Unsymmetric LU |
|---|---:|---:|
| Analysis and first factorisation | 0.95 to 0.96 s | 1.13 to 1.72 s |
| Numeric refactorisation | 0.13 to 0.20 s | 0.18 to 0.30 s |
| One right-hand side | 0.10 to 0.11 s | 0.11 to 0.12 s |
| Two in one batch | 0.29 to 0.34 s | 0.54 to 0.85 s |

From these phase times, a value edit with two sensitivity fields costs
one refactorisation and five single solves on the symmetric route (the
load, one correction column each way and the two fields), about 0.67 s,
against one refactorisation and three single solves on the LU, about
0.62 s. **By the
stop rule as written step 2 would be dropped: it is not faster than step 1
on a plain value edit.** It was kept because it is faster everywhere
else that was measured: the first solve (0.2 to 0.7 s less analysis), gain
iterations (no factorisation at all), memory, and remote sense, which the
LU cannot solve to tolerance. Set `PDNSOLVER_LOW_RANK_MAX=0` to compare:
the system then takes the LU.

Each correction term adds one extra solve per new factor in each
direction. Past about four terms a first solve is slower than the LU, and
for thermal iterations past two. The limit is eight because of the gain
loop and remote sense. A cheaper treatment for many terms is to solve the
small correction system iteratively, one sparse solve per step, which
converges in two or three steps when the regulators couple weakly.

### P4 Regulator gain and diode loops

**Evidence.** Adaptive SMPS gain and diode curves run up to 12 complete
solves ([fypa/altium/loader.py](../fypa/altium/loader.py),
`_solve_problem_adaptive_impl`). Each one factorises from scratch, and
each one also computes sensitivity fields and final per-layer results
that are thrown away unless it is the last. Round 1 measured a
three-level adaptive sweep on board B at 22 to 35 s.

**Do.**

1. Run the intermediate iterations without sensitivity targets and
   without building final fields. When the loop has converged, the last
   matrix is already factorised, so the sensitivity pass reuses it.
2. With P3 in place the gain appears only as a scale on a correction
   column. The regulator's input voltage is then a closed-form function
   of the gains, and the fixed point can be solved with dense algebra on
   k unknowns: one factorisation and k + 1 solves for the whole loop.
   Keep the current damping logic as the fallback.
3. Diode updates change a few lumped values. Treat them the same way
   once item 2 works.

**Gain.** Item 1 saves the sensitivity time on every iteration but the
last (0.6 to 1.0 s each on board B). Item 2 replaces up to 12
factorisations with one.

**Proof.** Converged gains and all reports within the loop's existing
tolerance. Check the non-converging and alternating cases keep their
warnings.

**Result.** Items 1 and 2 are done, item 2 in a simpler form than
planned. The loop still calls the solver once per iteration, but an
iteration that changes only gains finds the mesh, the matrix, the
factor, the forward solution and the correction columns already there,
so its linear solve takes 0.03 s on Board B instead of 1.2 to 1.3 s. A
closed-form fixed point would save the remaining 0.1 to 0.2 s per
iteration of indexing and result building and was not built.

The first iteration keeps the sensitivity fields when the design's last
run converged, since it then usually converges at once and nothing is
repeated. Otherwise iterations run without them and one more solve of
the unchanged problem adds them. With electrothermal on, every iteration
keeps them as before, because each one is a whole thermal loop.

### P5 Repeat solves on large boards

**Evidence.** After a value-only edit, board C spends 0.64 s rebuilding
the problem (via and pin coupling networks) and 0.50 s rebuilding viewer
records, against 0.12 s in the solver. Board D spends 0.91 s on viewer
records and 0.1 to 0.9 s on the problem. Round 1 cached the mesh, the matrix and the factors. These two
stages are what is left.

**Do.** Keep the design-only products of `build_problem` and
`_viewer_records` on the loaded design, keyed by the extract identity,
stackup, active nets and merges. On a value edit, restamp the lumped
values and rebuild only the value-dependent records. Split
`_viewer_records` into design-only and solution-dependent parts first so
the profile can see inside it.

**Gain.** Large-board repeats from 1.4 to 1.8 s to under 0.5 s.

**Proof.** Exact: identical problem objects, metadata and reports before
and after, across current, resistance, thickness and temperature edits,
and after a geometry edit that must invalidate the cache.

**Result.** Measured on an idle machine first, which changed the
picture. Board C's repeat was 0.75 to 1.05 s and board D's 0.90 to
1.28 s, made of:

| Stage | Board C | Board D |
|---|---:|---:|
| Viewer records | 0.31 to 0.33 s | 0.48 to 0.51 s |
| Rest of the metadata | 0.14 to 0.17 s | 0.13 to 0.21 s |
| Problem build | 0.12 to 0.41 s | 0.15 to 0.45 s |
| Solver call | 0.09 to 0.13 s | 0.04 to 0.09 s |

The coupling networks take 0.04 to 0.06 s. The 0.3 s spikes were full
garbage collections. Collection is now paused while the problem is
built, as it already was for the metadata, which steadies that stage at
0.14 to 0.20 s. The collection is deferred, not removed, and one landed
in the solver call (0.38 s) in one of the three runs after the change.

The design-only products of the problem build were not cached: there is
at most 0.1 s left in them. The viewer records were not cached either.
See the decision on sharing them in the second-pass results.

### P6 The analysis phase

**Evidence.** On Sandbox the analysis is 0.75 to 0.92 s of about 1.15 s
for the first forward solve, and roughly a quarter of the whole mesh and
solve stage. Supplying a saved ordering cut it to 0.32 s with identical
fill and a solution matching to 2 x 10⁻¹³. One caution from the same
trial: a single solve then took 0.25 s instead of 0.13 s, probably
because the solve loses its parallel structure.

**Do.**

1. Measure the saved-ordering path with a full batch of sensitivity
   right-hand sides. If the slower solves cancel the gain, stop here.
2. If it holds, store the ordering with the mesh assembly and in the
   project cache, keyed by a hash of the sparsity pattern. It then serves
   reopened designs, CLI sweeps, a CPU retry after a GPU failure and any
   solve whose pattern survives a cache eviction.
3. Research trial: build the ordering from geometry. Every copper piece
   is a planar mesh with known coordinates, so a coordinate nested
   dissection can be computed in the mesh workers alongside the mesh and
   cached with it. Order pad, via, lumped and constraint unknowns last.
   Compare fill with the 18.4 M entries PARDISO finds on Sandbox.

**Gain.** 0.4 to 0.6 s on Sandbox's first solve from item 2. Item 3 is
the only one that helps a design never seen before.

**Stop rule.** Abandon item 3 if fill exceeds 1.3 times PARDISO's.

**Result.** Ruled out on an idle machine. Item 1's measurement:

| System | Analysis | Numeric | One solve | Twelve solves |
|---|---:|---:|---:|---:|
| Sandbox, default ordering | 0.65 to 0.73 s | 0.11 to 0.12 s | 0.09 s | 0.53 to 0.55 s |
| Sandbox, saved ordering | 0.59 to 0.63 s | 0.10 to 0.12 s | 0.09 to 0.10 s | 0.53 to 0.56 s |
| Board B symmetric part, default | 0.74 to 0.76 s | 0.17 to 0.22 s | 0.12 s | 0.72 to 0.73 s |
| Board B symmetric part, saved | 0.77 s | 0.16 to 0.17 s | 0.12 to 0.13 s | 0.73 to 0.75 s |

The fill and the solutions were identical. MKL's default is already its
parallel nested dissection (serial METIS took 1.7 to 1.8 s), and a
supplied ordering removes only that part. The rest of the analysis is
the symbolic factorisation, which a geometric ordering (item 3) would
not remove either. The 0.32 s measured while planning was an artefact of
the busy machine.

### P7 Sensitivity fields

**Evidence.** Twelve fields cost 0.70 to 0.75 s on Sandbox, more than
the forward factorisation and solve together once the analysis is
excluded. MKL's multiple right-hand side control made no difference
(0.68 to 0.70 s for both parallel settings, 1.01 s sequential).

**Do.**

1. **Deliver the forward result first.** Compute the fields on a
   background thread from the retained factor and enable Copper ROI when
   they arrive. Total work is unchanged. The result appears sooner. This
   changes what the user sees for a moment and affects reports and the
   subprocess mode, so it needs a decision before it is built.
2. Solve each field on its own subsystem (see below). A load on
   Sandbox's 162,488-unknown system would cost about a third of what it
   costs today.
3. Low-confidence trial: PARDISO's partial solve for sparse right-hand
   sides. A sensitivity right-hand side has two non-zeros. Check the MKL
   documentation for conflicts with the parallel ordering before
   spending time on it.

**Independent subsystems.** Split the reduced system into its connected
components and factorise each separately. Sandbox has four. This gives
parallel factorisations, cheaper sensitivity solves and, most usefully,
a cache per component: an edit to one rail leaves the factors and fields
of the others valid. Board B is a single component and gains nothing, so
count components on the reference boards before building this.

**Proof.** Exact: fields and reports identical within 10⁻⁶.

**Result.** Measured on Sandbox's captured system, idle machine. Only
one change came out of it.

| Trial | Result |
|---|---|
| Twelve fields in one batch, 8 threads | 0.54 s |
| The same with 10, 12, 16 and 20 threads | 0.49, 0.54, 0.55 and 0.56 s |
| Twelve separate solves | 1.07 s |
| One solve with the sparse right-hand side mode | 0.092 s against 0.085 s without |
| Subsystems holding the twelve loads | 9 on the largest, 1 on each of the other three |

Batch time is close to 0.19 s plus 0.03 s a column on Sandbox, and one
solve alone takes 0.085 s. **Batches of up to three columns (six on the
LU) are now solved one call each.** Two columns on Board B's symmetric
factor take 0.29 to 0.34 s as a batch and 0.21 to 0.23 s as two calls.
Nine of Sandbox's twelve loads sit on its largest subsystem,
so solving each field on its own subsystem would save about 0.1 s. The
split is not worth building for these boards. It may be for designs
solved with an ideal return, where every rail is its own subsystem.
Item 1 is a decision, listed in the results.

### P8 Mesh where it matters

**Evidence, from the round 1 quality sweep.** On Sandbox, Standard uses
519,990 unknowns for a 0.270% worst drop error against Accurate. Draft
uses 153,071 for 0.280%, and the existing variable-density setting uses
150,101 for 0.275% in 1.19 s instead of 2.68 s. The extra unknowns in
plane interiors buy nothing for load voltages there. On the other four
boards the variable-density setting matches Standard's error to within
0.05 percentage points but runs slower, because its meshing takes two
passes (board B 1.25 s against 0.78 s).

**Do.**

1. **Per-polygon choice.** Apply variable density only to pieces where
   it pays, judged by area against perimeter and feature count, and mesh
   the rest uniformly as now. Measure the change against Standard
   directly, since the sweep compared both with Accurate and not with
   each other.
2. Make the variable-density mesh single pass, for example by seeding
   interior points on a graded lattice.
3. **Research trial: goal-oriented error estimate.** FYPA already has
   the forward and adjoint fields for every load. Together they give an
   estimate of each load voltage's discretisation error and show which
   triangles cause it. That supports two things: a stated error figure
   per load in the report, and refinement only where a load is affected.
   This is the route to a mode that meets a target error with the fewest
   unknowns. It is a larger piece of work with an uncertain outcome.

**Gain.** About 2x on the mesh and solve stage of plane-heavy boards
from item 1. Little on boards whose triangle count is set by pad and via
grading.

**Accuracy.** If item 1 meets the small, measured tier on all six boards
it can become part of Standard. Otherwise offer it as its own mode. Peak
current density will move and must be reported as it is for Draft.

**Result.** Item 1 is implemented inside the existing adaptive mesh
option, which stays off by default. A piece is graded only when the
grading law, sampled on a lattice over the piece, predicts a saving of at
least 50,000 triangles. Three of Sandbox's 83 pieces qualify and none on
the other five boards, whose results are then identical to Standard.
Before this the option graded every piece and made boards A, B and C
slower (meshing 0.74 to 1.39 s, 0.89 to 2.03 s and 0.66 to 1.88 s).

Sandbox against Standard, mesh and solve stage:

| Mode | Triangles | Time | Worst load drop | Worst load voltage | Worst rail loss | Peak density |
|---|---:|---:|---:|---:|---:|---:|
| Standard | 1,042,334 | 2.69 s | reference | reference | reference | reference |
| Selective, factor 3 (the option) | 307,085 | 1.21 s | 0.026% | 0.0017 mV | 0.12% | 14.3% |
| Selective, factor 2.5 | 341,110 | 1.42 s | 0.022% | 0.0014 mV | 0.096% | 13.7% |
| Selective, factor 2 | 411,847 | 1.97 s | 0.018% | 0.0011 mV | 0.066% | 11.9% |

No verdict changed. Against Accurate, Standard and the factor 3 mesh
have the same worst load drop error (0.270%) and rail loss errors of
0.458% and 0.472%. Factor 3 misses the small, measured tier on rail loss
alone, so it was not made part of Standard. Whether factor 2.5 should be
is listed under decisions. These are one-run times. Factor 2 meshed
slower than factor 3, which was not investigated.

Board B's large planes hold 26,000 to 34,000 triangles at the uniform
size and 40,000 or more grading seeds each. Its 1.55 M triangles come
from pad and via grading, which this package does not touch.

### P9 Electrothermal loop

**Evidence.** The loop is a fixed-point iteration with a constant 0.7
relaxation and a limit of 8. On an unsymmetric board every iteration
runs a full analysis and factorisation, and the sensitivity pass then
factorises the transpose separately. On a symmetric board an iteration
already costs only a numeric refactorisation and a solve.

**Do.**

1. P3 step 1 removes the repeated analysis on unsymmetric boards. With
   P3 step 2 the transpose factorisation goes too.
2. Replace the fixed relaxation with Anderson acceleration of depth two
   or three on the temperature-rise vector, keeping the current scheme as
   the fallback when a step is rejected. Count iterations before and
   after on every reference board, including the case that reaches the
   rise cap.
3. Carried over from round 1: verify the GPU electrical loop prototype
   (board B's warm thermal solve 15.57 to 5.10 s, unverified) and the
   reuse of thermal factors across a sweep.

**Accuracy.** Same fixed point within the loop's 0.25 K tolerance.
Report the largest change in temperature rise and load voltage.

**Result.** Items 1 and 2 are done, and the thermal-factor half of item
3. With the board heat model, default settings:

| Board | Iterations | Largest rise, K | Largest load voltage change |
|---|---:|---:|---:|
| KiCad Sandbox | 3 to 2 | 1.863 to 1.913 | 2.9 µV |
| Sandbox | 3 to 2 | 1.834 to 1.884 | 17 µV |
| Board A | 3 to 2 | 1.824 to 1.874 | 2.5 µV |
| Board B | 7 to 2 | 299.93 to 300.00 | 9.8 µV |
| Board C | 3 to 2 | 1.455 to 1.495 | 3.3 µV |
| Board D | 3 to 2 | 2.193 to 2.252 | 4.0 µV |

The loop takes its first step in full and then extrapolates from the
last two iterates (Anderson acceleration). It stops on the same
criterion as before: the plain relaxed step would move less than the
tolerance. If the mismatch grows, the history is dropped and that step
is the plain relaxed one. The old loop stopped about 3% short of the
fixed point on a cool board, so the new rises are slightly higher and
closer to it. Board B's seven iterations were the fixed relaxation
working toward a triangle held at the 300 K cap. Set
`ThermalConfig.acceleration_depth` to 0 for the old iteration.

Without heat spreading, the old loop ran out of its eight iterations on
all six boards. The new one converges on four (Sandbox in 7, boards A, C
and D in 8) and still runs out on Board B and KiCad Sandbox. Both
versions warn when that happens.

The board heat model and its factor are now kept for the next solve of
the same copper, stackup, outline, barrels and coefficient. That is what
makes repeat thermal solves on boards A, C and D 2.3 to 4.7 times
faster. A solve borrows the model and hands it back, so cancelling a
solve cannot leave a half-used factor in the cache. If memory is short
the model is rebuilt each time, as before.

### P10 Smaller items

Each of these is a contained change with an exact result.

* **Result hand-off.** Writing takes 1.15 s for board D's 124 MB and
  0.47 s for board C's 81 MB. In subprocess mode the parent then reads
  it back. Trial: out-of-band buffers into a memory-mapped file so the
  arrays are written once and mapped, not copied.
* **Grading seeds.** `_add_grading_seeds` runs in the main process for
  0.5 to 0.6 s on boards B and C, mostly in point-in-polygon tests.
* **Mesh hand-back.** `Mesh.from_triangle_arrays` shows 0.55 s on board
  C with 0.44 s inside a single array conversion. That looks like waiting
  for worker data and not copying. Find out which.
* **Board D problem build.** Connectivity graph 0.78 s, stub filtering
  0.6 s, and 0.34 s constructing 16,825 network objects in
  `Network.__post_init__`.
* **Net remap.** `_apply_net_remap` spends 0.33 s on board C calling
  `dataclasses.replace` once per record.

**Result.** Measured un-instrumented on an idle machine, in a first solve:

| Item | Board B | Board C | Board D |
|---|---:|---:|---:|
| Net remap | 0.001 s | 0.014 s | 0.009 s |
| Connectivity graph | 0.004 s | 0.017 s | 0.026 s |
| Mesh hand-back | 0.12 s | 0.05 s | 0.002 s |
| Stub filtering | 0.02 s | 0.07 s | 0.17 s |
| Grading seeds | 0.48 s | 0.39 s | 0.15 s |
| Result write | 0.10 s | 0.44 s | 1.02 s |
| Result read back | 0.11 s | 0.73 s | 1.50 s |

The first four were profiler overhead or have since been fixed. With
the copper built (as the viewer has it), board D's problem build is
0.19 s, its 19,000 networks taking 0.05 s.

Two items remain and were not built:

* **Grading seeds.** 0.34 s of board B's 0.50 s is the containment test
  of 450,000 points, of which creating the point objects is 0.19 s.
  Avoiding them means replacing the spatial tree query, with a risk of
  quadratic cost on long copper pieces, for at most 0.2 s.
* **Result hand-off.** The time is per object, not per byte: records of
  small float32 rings and per-primitive dicts. Out-of-band buffers would
  not help. See the decision on a packed format in the second-pass
  results.

## Carried over from the round 1 handoff

These were listed as remaining in the [handoff](solve-handoff.md) and are
still open. They are release and viewer checks more than solver work.

1. Verify the packaged Windows build on a clean machine: cancellation,
   cache invalidation, CPU fallback with the optional extensions off, and
   the paired six-board timings on the release candidate.
2. Measure time to first paint in the packaged viewer, and profile the
   union used by transparent layers before changing it.
3. Measure the import and viewer pauses as whole user actions, including
   full garbage collections (one cost 0.47 s in round 1).
4. The electrothermal and component-edit experiments, now covered by P3,
   P4 and P9.

## Tried here and ruled out

* **Reformulating to a positive definite system for speed.** On a proxy
  with Sandbox's sparsity, Cholesky took 0.225 s numeric against 0.156 s
  for the current symmetric indefinite factorisation, with the same fill.
  No gain on the CPU.
* **Reusing an old factor as a preconditioner instead of refactorising.**
  A numeric refactorisation (0.15 s) costs about the same as one solve
  (0.13 s), so an iterative scheme would have to converge in a single
  step to break even. The synthetic trial run here did not converge
  quickly either, though its perturbation was not representative. The
  phase ratio is the reason to drop this, and it applies to the CPU only.
* **MKL's multiple right-hand side solve control.** No difference.
* **More threads for a batch of sensitivity solves, PARDISO's sparse
  right-hand side mode, and solving each field on its own subsystem.**
  Measured in the first pass. See the P7 result.
* Still ruled out from round 1: single-precision factors, reduced via
  grading, host-specific machine code and the serial METIS ordering.

## Suggested order

Written before the first pass. Every package has now been worked on.
What remains, in order:

1. The decisions listed in both passes' results.
2. The schematic side of the import, now the critical path on boards
   B, C and D: the reader's sheet parse (pin records) and netlist
   compile. This is work inside the reader, or a way to hand parsed
   sheets between processes.
3. Re-baseline all six boards against the round 1 tables, first and
   repeat including the design read. Both passes compared the branch
   with its base on the same machine, not with round 1.

## How to measure

Use `scripts/benchmark_solve.py` as described in the
[performance guide](solve-performance.md#repeat-a-measurement): three
fresh processes per board, medians, same reader version on both sides.
Check the solver name in each result before comparing. For stage detail
use the solver's own timing breakdown in `solve.log`. The round 1
profiling harness, kept outside the repository, still runs unchanged at
this revision and gives call trees for a cold run and a warm re-solve.

For linear algebra changes, capture the reduced matrix and right-hand
sides from a real solve and time the PARDISO phases on them separately
(analysis, numeric, solve). Whole-solve timings hide a change to one
phase behind the other two.

Do not run `uv run --with`: the overlay environment hides MKL and every
solve falls back to SuperLU without saying so.

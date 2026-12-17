# FYPA solve performance handoff

17 December 2026 · Benchmark baseline `34b7820` · Integration base `b1cdb3e`

**Keep the CPU optimisations and leave Standard as the default.** In the
paired six-board comparison, first solves took **53% less time** and
unchanged repeats took **76% less time**. The original and optimised
Standard runs agreed on every electrical verdict. The most useful gains
for day-to-day editing came from reusing geometry and numerical work.

**The solid copper display change reduced the wait for all layers on
Board D from 3.32 to 0.96 s.** Display preparation starts after the solve.
The paired timings above predate integration with the Run chooser and
per-rail sensitivity settings in `b1cdb3e`. The checks below distinguish
those measurements from the later integration tests.

## What the measurements establish

Each row shows seconds. For each board, three pairs of fresh processes
ran the original and optimised code in alternating order. The last row
sums the six medians. Ratios use unrounded values.

| Board | First, original | First, optimised | Repeat, original | Repeat, optimised |
|---|---:|---:|---:|---:|
| KiCad Sandbox | 0.352 | 0.197 | 0.017 | 0.005 |
| Sandbox | 4.533 | 3.046 | 2.152 | 0.158 |
| Board A | 8.449 | 5.590 | 1.568 | 0.345 |
| Board B | 12.844 | 8.481 | 4.643 | 0.534 |
| Board C | 19.120 | 8.907 | 4.504 | 1.720 |
| Board D | 33.045 | 10.455 | 6.068 | 1.774 |
| **Sum of medians** | **78.34** | **36.68 (2.14×)** | **18.95** | **4.54 (4.18×)** |

The first solve includes reading the design and saved setup, building
geometry, meshing, solving, preparing viewer data and writing the result.
The repeat runs in the same process with the previous copper geometry
and no second write. Neither includes interpreter startup, opening the
window or rendering a report. The machine ran Windows x64, Python 3.12,
an Intel Core Ultra 7 265K and MKL PARDISO with eight threads. The paired
trial used the 2026.8.1 reader and the optional CPU extension. CUDA was off.

* **54 of 54 Standard comparisons passed** the brief's strict tolerance
  of less than 10⁻⁶ relative change. The largest relative report change
  was below 1.73 × 10⁻⁹. Maximum load voltage change was below 6 × 10⁻¹¹ V.
  The ordered vertices and indices matched across 5,027 meshes and
  4,026,755 triangles. The earlier reader reopened all six results.
* The reference designs had **five FAIL verdicts and one UNCHECKED**.
  Those outcomes were preserved. Agreement tests measure regressions
  against the original solver and cannot certify the boards.
* A later compact-data build measured **35.13 s first and 3.45 s repeat**
  in a separate three-run series against the same original baseline.
  Board D's main-process peak fell from 2,118 to 1,328 MB and its file
  from 163.3 to 124.2 MB. The two builds ran in separate blocks, so the
  paired figures above are the stronger comparison.
* As an independent check, the supplied sampling profiler on a later
  revision measured 122.90 to 60.93 s first and 24.02 to 5.36 s repeat.
  All 18 comparisons passed. Profiling adds overhead to both revisions.

## What I would keep

The following results come from separate tests with different timing
boundaries. Several changes accelerate the same work. Adding their savings
would overstate the combined benefit.

| Package | Recommendation and evidence |
|---|---|
| A · Display meshes | **Keep.** FYPA still draws inactive copper from outlines and stubs. The standalone solver viewer can request its own meshes. Skipping 9,330 unused pieces removed 6.88 s of meshing on D. The whole first solve saved 3.07 s because some background geometry then had to finish. |
| B · Import | **Keep the guarded parallel reader.** Schematic processing overlaps PCB parsing. Memoised lookups apply to recognised reader sources. Each reader version passed 219 extraction and annotation checks. Against the preceding parallel implementation, pinned-reader load time on D fell from 8.14 to 6.41 s. The extra worker increased sampled peak memory by up to 165 MB on the four large designs. Retain the serial fallback. |
| C · Meshing | **Keep ordered batching and the small-job serial path.** Reduce repeated polygon repair, seed searches and worker imports. The later spatial search reduced connected meshing from 1.05 to 0.81 s on A, 1.14 to 0.95 s on B and 0.91 to 0.78 s on C. Whole-run results were mixed. Leave the worker count unchanged. |
| D · Copper and problem construction | **Keep the geometry checks, cached contacts and optional parallel Clipper2 extension.** All 50,806 ordered geometry comparisons matched. Three paired first-solve medians on D fell from 9.65 to 7.52 s and on C from 8.81 to 8.11 s. The D repeat was slower in this trial. Garbage collection made repeat timings variable. |
| E · Sparse solves | **Keep one forward factor for compatible transpose solves, direct MKL discovery and memory-limited reuse.** Board B's first adjoint stage fell from 1.78 to 0.62 s. An unchanged matrix can serve a new load current. A changed resistance requires fresh numerical factors. Keep the original-equation residual checks. |
| F · Assembly | **Keep the optional C++ kernels and the NumPy/SciPy fallback.** On B, full Laplace assembly fell from 489 ms to 275 ms with the revised NumPy code and 201 ms with C++. Reusing terminal indices and node groups reduced B's indexing work after current edits from 82 to 8 ms. The matrix and right-hand side matched byte for byte in 78 checks. |
| G · Viewer and saved results | **Keep compact geometry, session reuse and cache limits.** The viewer reuses unchanged copper, preserves holes for picking and writes results that older readers can open. In an offscreen Qt trial, changing copper thickness took 23.45 to 2.30 s on D and 10.62 to 2.59 s on C, including result replacement and collection. All 16 initial and edited reports agreed. |
| H · Quality | **Keep all three named modes.** Standard preserves existing settings. Accurate retains the fine reference mesh. Draft makes an explicit trade in spatial resolution. The UI, command line and reports identify the mode used. |

### Additional changes worth keeping

* **Solid copper display.** Keep the batched fill preparation, bounded
  reuse of matching contours and worker queue fixes. With the viewer
  already constructed, the median wait for all solid layers fell from
  3.32 to 0.96 s on D and 1.01 to 0.46 s on C. All 25,049,643 ordered
  display vertices and the per-polygon counts matched across six boards.
  [Display timings and checks](copper-display.md) cover opening the
  viewer, repeat toggles and the fallback when workers are unavailable.
  These savings occur after the electrical solve.
* **Numerical checks and load sweeps.** `check` omits viewer-only output
  and unused Copper ROI work. Repeating `--load-scale` solves each level
  from the original currents with one import. A three-level Sandbox pilot
  took 10.00 s as separate commands and 4.09 s grouped. On B with adaptive
  regulator gain, the pilot took 35.49 s and 22.34 s. The numerical checks
  passed. Near-zero diagnostics can still differ in the last printed digit.
  Viewer solves keep the fields selected in Run and copper sensitivity.
* **Material edits.** When memory permits, reuse unchanged triangles and
  recompute conductances. Across six boards, the sum of solver medians
  for temperature edits fell from 7.81 to 4.82 s and for thickness edits
  from 7.75 to 4.80 s. All 48 reports matched. These are separate from
  the Qt measurements above.
* **Electrothermal CPU work.** Retain grid batching, repeated sparse
  updates and explicit factor release. Grid construction alone fell from
  5.25 to 1.02 s on D. All 58 real layer masks and matrix entries matched.
  The heat calculations matched the original expressions through 44
  Standard iterations. In a 16-cycle test, retained private memory growth
  between closes two and sixteen changed from +630.4 MiB to -0.8 MiB.
  Continue to display the 300 K rise cap and non-convergence separately.
* **Warning handling.** Keep the fix for overlapping geometry and sparse
  operations that could silence subsequent warnings. Five controlled
  thread schedules reproduced the original failure. The isolated fix
  passed seven focused tests. Recheck the validity helper when upgrading
  Shapely because it uses the underlying GEOS operation directly.

## Accuracy and acceleration choices

| Choice | Intended use | Measured limits |
|---|---|---|
| **Standard** | Everyday work, default 0.6 mm and 20°, manual controls retained | Maximum load voltage difference from Accurate was 0.169 mV. A rail peak current density changed by up to 70.1%. |
| **Accurate** | Close margins and convergence studies, 0.3 mm with full local grading | Higher time and memory on large planes. It is a numerical reference. Local hotspots still need a convergence check. |
| **Draft, approximate** | Screening alternatives, 1.2 mm on large shapes and 0.6 mm on smaller shapes, reduced width refinement | Maximum supply-drop change was 0.895% for reference drops of at least 0.1 mV. Maximum load voltage change was 0.307 mV. Peak current density changed by up to **92.7%**. |
| **CUDA, experimental** | Large repeated DC solves on supported Windows NVIDIA systems | Keeps double precision and the selected mesh. Checks each result and retries on CPU if needed. CPU stays the default. |

The quality sweep covered 21 settings on six boards, three times each.
No load or rail verdict changed between the selected modes. These are
observations on this sample. **Draft carries no general 1% guarantee.**
With prebuilt problems, Sandbox mesh and solve time fell from 2.678 s
in Standard to 0.821 s in Draft. Board D went from 0.318 to 0.317 s
because import and geometry dominate its full solve.

**Watch the KiCad Sandbox 5 V peak.** Nearly zero-area triangles can
amplify roundoff even when all three vertex voltages agree. Four of five
repeated thermal comparisons failed the strict peak check with identical
code at eight MKL threads. Observed peaks ranged from about 48 to
1,063 A/mm². The single-thread comparison passed all six checks. Preserve
the raw values and the warning. Treat the hotspot as unresolved.

On an RTX 5080, six resistance edits per board took a median of 1.128 s
on CPU and 0.618 s on GPU for Sandbox, and 2.289 s and 0.679 s for B.
These times include the solver and its adjoints on an existing mesh.
All 12 comparisons passed. A fresh GPU kernel cache made the first
Sandbox solve slower, 5.91 s against 3.07 s on CPU. Keep the 500,000
equation threshold and the explicit choice of backend.

**Leave out** single-precision factors, reduced via grading, and
host-specific machine code. Single precision failed all eight tested
residual checks. Removing via grading moved a supply drop by 12.06%.
The generic C++ assembly took 289.4 ms across six mesh medians against
291.7 ms for host-specific instructions. No hand-written assembly is
needed on this evidence.

## Checks after integrating the copper viewer

Before the Run chooser integration, the checkout ran a fresh Standard
solve and an unchanged repeat on every board with the 2026.8.1 Altium
reader and the optional CPU kernels. **18 of 18 comparisons passed**
against the stored original first and repeat reports and between the
two new reports.
The largest relative change was below 1.18 × 10⁻⁹. The largest load
voltage change was below 4 × 10⁻¹¹ V. All 5,027 meshes and 4,026,755
triangles retained the original ordered coordinates and indices. The
static viewer geometry checks matched on all six boards. This was a
correctness check while other tests were running. The earlier paired
measurement remains the basis for the solve time claims.

**Keep the reader version fixed when comparing geometry.** With the
locked 2026.11.26 reader and the optional CPU kernels disabled, another
18 of 18 electrical comparisons passed against the first run. The solved
meshes, potentials and power densities matched exactly. The two readers
did produce different ground outlines on 14 layers of C and 15 of D.
Re-enabling the kernels with 2026.11.26 reproduced the same outlines,
metadata and numerical results on both boards. Both viewer versions
agreed on every individual file. Review the imported outlines against
the source designs before using one reader as a reference for the other.

The viewer comparison checked 21 pairs of OpenGL frames, including all
six boards. Every pair matched pixel for pixel on the test machine.
Closing, changing boards, reloading a result and recovery after an
injected worker failure passed. See the [display checks](copper-display.md)
for timings, memory use and reproduction instructions.

The full test suite passed with both Altium readers. With 2026.8.1,
3,895 tests passed and 21 were skipped. With the locked 2026.11.26
reader, 3,897 passed and 19 were skipped. The skips included opt-in
CUDA tests, OpenGL tests unavailable on the headless Qt platform and
missing project fixtures. The runs reported 84 and 108 warnings
respectively, including Qt deprecations and solver warnings in tests
for failure handling and thermal limits. Ruff and ty passed.

## Integration with the Run chooser

The solver batches the distinct sensitivity requests selected in the
Run chooser. Loads sharing a field still have their own voltages and
currents. A change in relative current weights invalidates a shared
rail field. A change in trimming settings also invalidates the stored
fields. See [sensitivity choices](solve-performance.md#choosing-a-mesh)
for the effects on Copper ROI. The subprocess uses the compact writer
both in the chosen result folder and in a fallback folder.

With the 2026.11.26 reader, **all 18 Standard comparisons passed** on
the integrated checkout. The measured electrical report fields matched
the pre-integration results exactly on all six boards. This check covered
first solves, unchanged repeats and agreement between the two. It used
the default load selection. Separate tests covered grouped fields after
current edits, changes to trimming, and recovery of compact results.

The integrated suite passed 3,943 tests with 19 skips. A separate run
with the NVIDIA runtime enabled passed all 23 CUDA tests. A clean
copy of the staged source without the optional native modules passed
592 focused tests with four skips. Ruff and ty passed.

## First-use NVIDIA setup

**Settings → Performance → Use NVIDIA CUDA (experimental)** now sets up
CUDA in the launcher and board viewer. CPU is still the default. The
checkbox changes the next solve and leaves the mesh quality alone.
See [CUDA setup and limits](solve-cuda.md) for prerequisites and recovery.

A packaged Windows test app with a fresh profile completed the driver
check, 812 MiB download, verification, installation and double-precision
test in 41.5 s on the RTX 5080 machine. This includes network time and
is a single observation. Switching off restored the previous subprocess
preference. Switching on again reused the files, and restarting restored
the choice without another download.

A separate build from `packaging/FYPA.spec` included MKL and both native
modules. On a clean PATH the Standard Sandbox check used PARDISO on CPU,
cuDSS with the managed libraries and PARDISO again with the libraries
absent. All three runs agreed on 13 rail and 12 load verdicts, including
the existing P1V_ARC undervoltage. The largest CPU to GPU load voltage
difference was 2.06 × 10⁻¹² V or less. The fallback matched the CPU
load voltages exactly in this run.

The full suite with the locked reader passed 3,965 tests with 19 skips.
A separate NVIDIA-enabled run passed all 47 setup and CUDA tests,
including the two hardware checks skipped by default. The remaining
skips were headless OpenGL checks and three unavailable project probes.
Ruff and ty passed. The GUI checks used isolated preferences and an
offscreen Qt platform on one machine.

## What remains, in priority order

1. **Verify the Windows build before distribution.** Exercise cancellation
   and cache invalidation in the packaged app on a clean Windows machine.
   Repeat the paired six-board solve timings on the release candidate
   with the locked reader and check the CPU fallback with the optional
   extensions disabled.
2. **Resolve the current-density outlier before relaxing accuracy further.**
   Compare gradients based on voltage differences with the current
   formulation on degenerate triangles. Check mesh quality, integrated
   power, device currents and hotspot location across thread counts.
   Any change to reported peaks needs explicit review.
3. **Check the packaged viewer on typical machines.** Measure the time to
   first paint as well as the time for the buffers to become ready. Check
   process startup on a clean Windows installation and slower CPUs.
   Profile the separate union used by transparent layers before changing
   it. Overlapping copper still needs to blend exactly once.
4. **Measure the remaining import and viewer pauses together.** Preparing
   large pours during schematic parsing saved a few tenths of a second
   in early trials. A single full garbage collection could cost 0.47 s.
   Compare whole user actions, including the next interaction. Test
   compact outlines against old project files and verify object lifetimes.
5. **Continue the electrothermal and component-edit experiments separately.**
   A preliminary GPU electrical loop reduced B's warm thermal solver time
   from 15.57 to 5.10 s. That case hit the temperature cap and the timing
   overlapped other work. Verify every heated matrix and final adjoint,
   forced device loss and memory pressure. Evaluate reuse of thermal
   factors across a sweep and low-rank component updates against fresh
   solves including verification costs. These prototypes remain outside
   the working solver. Three late prototype test launches were invalid
   because they loaded the wrong checkout or lacked a fixture. Their
   results carry no weight.

## Reference material

* [Performance guide, measurement method and reproduction commands](solve-performance.md)
* [Solid copper display and viewer checks](copper-display.md)
* [Full quality sweep and per-board errors](solve-quality-results.md)
* [Thermal measurements and model limits](solve-thermal.md)
* [NVIDIA setup, tests and CPU fallback](solve-cuda.md)
* [Building the optional extensions](developer-guide.md#optional-native-dc-kernels)
* [Numerical checks and load sweeps](user-guide/08-design-report.md)

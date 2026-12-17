# Faster solid copper display

On Board D, switching on all 16 layers of solid copper took
**0.96 s**, down from **3.32 s**.
Opening the viewer and preparing every layer together took **4.73 s
before and 2.37 s after**. The same 18,053,367 vertices reached the
viewer in the same order. These times measure display work. The electrical
mesh, solver tolerances and choice of Standard, Accurate or Draft stay
unchanged.

## What the user sees

In **Board → Physical layers**, choose solid fill and click the second eye
on a layer or on **All Layers**. The status bar lists any layers still
being prepared. A requested layer moves ahead of work that has yet to
start. Ready layers can appear while other layers are still being built.
After the first upload, hiding the layer and showing it again with the
same fill reuses its buffer.

## Timings through the viewer

Each entry is a median in seconds. **Wait** runs from the All Layers
second-eye action to the complete set of draw buffers being ready.
**Open + show** starts at viewer construction with a solution already
loaded. Work starts during construction, so the wait is included in the
longer interval. **Show again** measures the same control with warm
buffers. Both builds used FYPA's default worker selection.

| Board | Polygons | Wait before | Wait after | Open + show before | Open + show after | Show again after |
|---|---:|---:|---:|---:|---:|---:|
| KiCad Sandbox | 4 | 0.030 | 0.031 | 0.474 | 0.474 | <0.001 |
| Sandbox | 86 | 0.059 | 0.045 | 0.573 | 0.573 | <0.001 |
| A | 6,095 | 0.299 | 0.133 | 1.110 | 0.947 | 0.004 |
| B | 3,597 | 0.180 | 0.094 | 0.887 | 0.805 | 0.003 |
| C | 32,428 | 1.014 | 0.461 | 2.134 | 1.609 | 0.010 |
| D | 143,305 | 3.315 | 0.961 | 4.734 | 2.369 | 0.022 |

* On D the wait fell by **71%**. The three new waits ranged from 0.95 to
  0.98 s. The previous range was 3.29 to 3.46 s. On C the median fell
  by **54%**. Both small example projects took essentially the same
  time to open as before.
* The eye action itself returned in about 31 ms on D. Waiting for the
  background work accounted for most of the remaining time. Starting
  the queue during viewer construction took longer on D, 149 ms against
  122 ms. The window can still pause briefly on first opening.
* The test hid and restored every board three times in each trial. None
  of the 108 hide/show cycles rebuilt a solid buffer. D needed about 22 ms
  to show the warm layers in both builds.

The comparison used the working checkout immediately before and after the
display change. Each board ran in three pairs of fresh processes, reversing
the order for the middle pair. The machine ran Windows x64, Python 3.12,
Shapely 2.1.2 and Triangle 20250106 on a Core Ultra 7 265K. The test used
the real FYPA viewer in offscreen Qt, with isolated preferences and the
normal physical layer controls. It excludes reading the saved solution,
painting a frame and waiting for the display to refresh. The
[solve timings](solve-performance.md) end before these actions.

## Where the time went

Separate Qt runs timed the queue from starting background preparation to
the last ready layer. The foreground comparison used no worker processes
and included joining all the arrays for each layer. Columns show three-run
medians in seconds. Both small examples normally run in the foreground.
These timings describe work already covered by the viewer measurements.

| Board | Queue before | Queue after | Foreground before | Foreground after |
|---|---:|---:|---:|---:|
| KiCad Sandbox | n/a | n/a | 0.001 | 0.001 |
| Sandbox | n/a | n/a | 0.026 | 0.014 |
| A | 0.525 | 0.363 | 1.136 | 0.375 |
| B | 0.449 | 0.338 | 0.658 | 0.196 |
| C | 1.289 | 0.666 | 6.233 | 2.140 |
| D | 3.552 | 1.356 | 22.178 | 5.133 |

The first ready layer on D arrived after 0.51 s, down from 0.81 s.
Joining all 16 layers into their respective buffers after the queue
finished took a further 0.11 s in the new build.

With eight workers the sampled peak private memory of the parent and
children on D fell from 1,817 to 1,752 MiB. On C it fell from 1,522 to
1,429 MiB. Sampling every 90 ms can miss short peaks. In a separate
two-worker spot check on D the new queue took 2.95 s and peaked at
845 MiB, against 11.94 s and 933 MiB previously. These measurements
exclude GPU memory and the full viewer window.

## What changed

1. The viewer starts larger pours early within each layer. Workers receive
   the coordinates for a large set of holes in one array with offsets.
   The source application can start a display worker without importing
   Qt in that child.
2. Valid, closed arrays are prepared in batches with NumPy and Shapely.
   Triangle still receives double-precision vertices, integer segments,
   a seed for every hole and the same `pQ` options. The display buffers
   remain float32. This code never substitutes a display mesh for a solver
   mesh.
3. Exact repeated small contours reuse the triangles from work that has
   already finished. The key includes every coordinate byte, the ring
   boundaries and their order. A different hole cannot hit the same key.
   Cached bytes are immutable. A 32 MiB budget covers the temporary entries,
   including an allowance for object overhead. The viewer drops this cache
   when the pool goes idle. The foreground cache clears after all solid
   layers are assembled or the design changes. This budget excludes the
   ordinary per-layer geometry and the worker processes.
4. Without workers the viewer uses short batches to let the busy indicator
   repaint. One very large polygon can still occupy the UI thread. The
   viewer falls back to this path if a worker fails to start, a pending
   task is cancelled unexpectedly or a chunk has invalid output. A closed
   or replaced design ignores its old work.

### Geometry checks

The 0.0001 mm topology-preserving simplification tolerance is unchanged.
A plane with at least 8,192 holes can simplify its rings independently
only after a spatial search checks clearance along entire segments,
including the closing ones. A gap of 0.001 mm or less, or too many
candidate pairs, keeps the rings together. FYPA checks the resulting
plane for validity, the expected holes and a simple boundary. Turning
off topology preservation changed 30 boundaries on one plane and was
rejected.

Legacy lists and oversized batches go through per-polygon handling.
Invalid outlines still get a repair attempt. A point contact, a short
distinct edge that survives simplification or an unusable hole marker
can make Triangle unsafe. FYPA then asks GEOS to triangulate the intact
polygon. A collapsed, unrepaired shape contributes no triangles. This can
correct an old display artefact on unusual data, such as a narrow hole
filled over by removing a corner. The six reference boards did not need
that correction.

Across 58 layers, the checks compared 185,515 polygons, 103,094 holes
and 8,514,723 vertices supplied to Triangle. Geometry, segment order
and hole markers matched the previous implementation. The output matched
across all 100 timed viewer, queue and foreground trials. Each run checked
its board's ordered vertices and per-polygon counts. The six boards had
25,049,643 output vertices in total. On D, 17,642,184 of 18,053,367 vertices
were drawn with the chosen rails visible. The heatmap already showed
the remaining copper.

**Compare the same file across builds.** Fresh Standard solves with
the 2026.8.1 Altium reader gave 25,179,342 vertices across the six boards.
The locked 2026.11.26 reader gave 25,343,073. The imported ground outlines
differed on C and D. With either set of files, the original and updated
viewers agreed on every ordered vertex and per-polygon count. The
[electrical checks](solve-handoff.md#checks-after-integrating-the-copper-viewer)
also cover the reader change and the optional CPU kernels.

### Visible output and interruptions

A separate OpenGL test compared 21 pairs of 960 × 640 frames pixel for
pixel. All matched. Each board was checked with solids shown, hidden and
restored. Sandbox also covered outlines, transparency and 3D. This is a
check on one machine and driver. It cannot predict frame rate on other
hardware.

On D, injecting a pool failure while the viewer was waiting produced the
same complete buffers through the foreground path. Replacing D with
Sandbox while eight workers were active produced only Sandbox geometry.
Closing during preparation returned in about 7 ms. The workers finished
exiting within 0.63 s with no further uploads. These are individual
lifecycle checks. Already running jobs can continue briefly after close.

## Repeat the preparation check

Use a trusted FYPA solution file. A pickle can run code while loading.
For example, choose a fresh output path and run these commands in
PowerShell from the FYPA directory.

```powershell
uv run --no-sync python FYPA.py solve ExampleDesigns/Sandbox/Sandbox.PrjPcb .cache/display-example.pkl
uv run --no-sync python scripts/benchmark_copper.py .cache/display-example.pkl
```

The [benchmark](../scripts/benchmark_copper.py) opens the solution,
prepares all solid layers and reports JSON. It times indexing, background
preparation and assembly of the ordered buffers. With no workers,
assembly includes triangulation. The total excludes reading the file and
computing the checksums. Use a freshly solved file for a cold measurement.
A solution with triangles already present can need less work.

Run three pairs of fresh processes on the same solution, reversing the
order for the middle pair. To compare with the build just before this
change, copy the script into that checkout's `scripts` folder.
Compare the number of vertices and both SHA-256
values. The count digest tests the per-polygon ranges used to hide or dim
nets. A geometry comparison alone would miss shifted ranges.

* FYPA uses the foreground path for fewer than 3,000 polygons. On larger
  designs it normally uses up to eight workers, leaving two logical CPUs
  free when possible.
* In a temporary PowerShell session, set `$env:FYPA_COPPER_WORKERS = '2'`
  to limit worker processes. Set `$env:FYPA_COPPER_BACKGROUND = '0'` to
  test foreground preparation. Close that session to restore the defaults
  for later launches.
* For the interactive check, open the same file with `FYPA.py show`,
  turn on all solid layers straight away and wait for **Preparing copper**
  to clear. Hide and restore them, select individual layers and try a
  partly transparent fill. This includes interface work outside the
  benchmark.

# Electrothermal solve measurements

Use board heat spreading when the copper, laminate and plated barrels
should carry heat away from a trace. Each electrical solve gives new
power losses. The heat model turns those losses into temperature rises,
then FYPA updates the electrical conductances and solves again.

```sh
python FYPA.py check ExampleDesigns/Sandbox/Sandbox.PrjPcb --electrothermal --heat-transfer 40 -o heated.json
```

The heat-transfer coefficient is in W/(m²·K), combined over both faces.
This example demonstrates the option. Choose a value appropriate to the
board and its environment.

**Read the temperature warnings before using the result.** The solver
can stop at its iteration limit or cap a temperature rise at 300 K.
A capped solution can still satisfy the iteration tolerance. In the
Standard trial Board B stopped at 299.93 K rise and reported a cap
(300.00 K since the [accelerated iteration](#fewer-iterations-and-a-kept-heat-model)).
That value is a reason to inspect the input, mesh and cooling assumptions.
A narrow trace can also be hotter than the mean temperature of its grid
cell. A finer electrical mesh alone does not resolve that limitation.

`--thermal-local` makes each triangle shed heat directly to ambient.
It removes heat spreading and can change both the temperature and voltage
drop substantially. In trials on the two example boards this model hit
the cap and ran out of iterations. With the accelerated iteration
Sandbox now converges and KiCad Sandbox still runs out. It is a
different physical model.

## Building the thermal grid

Only the grid construction changed in this comparison. The old path
read each ring into individual Python points. The new path reads up to
512 polygons at a time, transforms their double-precision coordinates
and draws the same supersampled masks. An isolated mask for each
perforated polygon keeps its holes from erasing a neighbouring net's
copper. Vertical connections are still summed in the original via order.

| Board | Layers | Plated barrels | Thermal equations | Original grid, s | New grid, s |
|---|---:|---:|---:|---:|---:|
| KiCad Sandbox | 2 | 2 | 79,920 | 0.031 | 0.029 |
| Sandbox | 4 | 31 | 159,936 | 0.061 | 0.060 |
| Board A | 12 | 2,185 | 481,032 | 0.441 | 0.229 |
| Board B | 8 | 754 | 320,256 | 0.265 | 0.148 |
| Board C | 16 | 7,057 | 640,816 | 1.543 | 0.491 |
| Board D | 16 | 9,276 | 637,984 | 5.247 | 1.023 |

Each time is the median of three measurements on the same input with
alternating order. It includes grid and sparse matrix construction.
Factorization, electrical solves, parsing and file output are outside
this timer. All 58 real layer masks, cell fractions, active-cell indices
and sparse matrix entries matched byte for byte. The masks and fractions
also matched in 1,508 generated cases, including overlapping shapes,
clipping, holes and nested collections.

## Repeated iterations

The optional [native kernels](developer-guide.md#optional-native-dc-kernels)
calculate the power in each triangle and update precomputed positions
in the sparse matrix. FYPA locates fixed triangle centroids on the grid
once per solve. Heat from components and vias is recalculated at every
iteration. The NumPy implementation remains available.

In a separate check, a reference calculation ran alongside each new
kernel. Across the first and repeat Standard solves on all six boards,
44 iterations covered 36,589,810 triangle power calculations. Every
checked array matched the original expression byte for byte, including
the resulting heat loads and cell temperatures. These checks establish
agreement with the prior calculations. They cannot validate a board's
thermal assumptions.

### Releasing the factorization

PARDISO keeps both the sparse ordering and its numerical factors outside
Python's heap. Closing a thermal board now releases both, including after
a failed factorization. In 16 consecutive builds, solves and closes of a
67,000-equation test model, the change in process private memory between
closes two and sixteen went from **+630.4 MiB to -0.8 MiB**. An independent
12-repeat check measured growth of 537.0 MiB before and 0.4 MiB after.
Memory fluctuates between samples. These are measurements of retained
memory on one Windows machine, separate from peak working memory.

## Fewer iterations and a kept heat model

19 December 2026 · branch `perf/solve-rnd2`

**The temperature loop now converges in two iterations on all six boards
with the board heat model, and a repeat solve of an unchanged layout no
longer rebuilds that model.** Board B's electrothermal solve went from
14.7 to 3.7 s, and its repeat from 14.8 to 2.1 s. The
[round 2 results](solve-performance-rnd2.md#results-of-the-first-pass)
give every board.

The loop used to move 0.7 of the way toward each new temperature field.
It now takes the first step in full and then extrapolates from the last
two iterates (Anderson acceleration). It stops on the same criterion as
before, and falls back to the 0.7 step whenever the mismatch grows.

| Board | Iterations | Largest rise, K | Largest load voltage change |
|---|---:|---:|---:|
| KiCad Sandbox | 3 to 2 | 1.863 to 1.913 | 2.9 µV |
| Sandbox | 3 to 2 | 1.834 to 1.884 | 17 µV |
| Board A | 3 to 2 | 1.824 to 1.874 | 2.5 µV |
| Board B | 7 to 2 | 299.93 to 300.00 | 9.8 µV |
| Board C | 3 to 2 | 1.455 to 1.495 | 3.3 µV |
| Board D | 3 to 2 | 2.193 to 2.252 | 4.0 µV |

The old loop stopped about 3% short of the converged rise on a cool
board, so the new values are slightly higher and closer to it. With
`--thermal-local` the old loop ran out of its eight iterations on all six
boards. The new one converges on Sandbox and boards A, C and D.
`ThermalConfig.acceleration_depth = 0` restores the old iteration.

The heat model depends only on the copper, the stackup, the outline, the
plated barrels and the heat-transfer coefficient. One model and its
factor are now kept after a solve and borrowed by the next solve whose
inputs are the same objects and values. On boards C and D that was 3.1
and 4.1 s of a 5 s repeat solve.

**The kept factor uses memory between solves: 2.05 GiB on Board D.** It
is kept only while free memory is at least four times its size (and at
least 2 GiB, or 8 GiB for a factor above 1 GiB), and never above 3 GiB.
It is released when a solve runs with electrothermal off, when a solve is
cancelled and when the viewer closes. If it is not kept, the next solve
rebuilds it as before. This extends
[Releasing the factorization](#releasing-the-factorization): one bounded
model stays, and repeated solves still do not accumulate factors.

# KiCad Sandbox current-density audit

18 December 2026 · Original solver `2a038cd` · Windows x64, Python 3.12.13

**The large +5 V peak at the outside edge of U2 is numerical.** On Standard,
voltage differences give **47.992 A/mm² DC** and **48.277 A/mm² heated** at
the trace entrance. A 1 A load on 0.6 mm × 0.035 mm copper gives a useful
scale check of 47.62 A/mm² averaged across the straight trace. The reported
99.9th percentile and the highest individual triangle are different measures.
Neither establishes a mesh-independent physical maximum.

**Since this audit (21 December 2026)** the report's peak is no longer the
99.9th percentile of a layer's triangles. It is the mean over the hottest
0.05 mm² of a layer's copper, which weights each triangle by its area (see
[Peak current density](validation.md#peak-current-density)). The faces
this audit is about hold about 10⁻²⁷ mm² each, so they carry no weight in
it. On the same Standard DC solve the original fields and the difference
fields now both read **48.098 A/mm²** for +5 V, with the marker on the
highest genuine face at (119.363, −99.220) mm and no roundoff warning,
where the percentile of the original fields read 930 to 1,062 A/mm². The
highest triangle of the original fields is still 1,062.5 A/mm². The
percentile figures and markers below are as measured at the time.

**Reviewed change.** New solves use voltage differences when producing
the final power densities used in reports, saved results, the viewer
and exports. The mesh, percentile, electrical equations and heat updates
are unchanged. The solve cache version was advanced. Explicitly opening
an older file preserves its original fields and the existing warning
check. Rerun the solve to obtain updated fields.

**Later change, 21 December 2026.** After an electrothermal solve the
saved power density now uses each triangle's own heated conductance, and
the current density is taken from it with that conductance
([what is saved after the loop](solve-thermal.md#what-is-saved-after-the-loop)).
The heated figures below were taken with the layer's unheated conductance
and read about 0.6 % high. The same solve now gives 47.994 A/mm² at the
trace entrance (48.277 below) and 49.679 A/mm² on the largest face (49.975
below). The DC figures are unchanged. The audit script reads the saved
field as it now is.

**Mesher change, 21 December 2026.** The 15 near-edge seeds behind the
tiny faces are no longer meshed: the mesher now leaves out any seed
within a picometre (10⁻⁹ mm) of a copper edge, because such seeds can
also crash Triangle (validation.md, Known limits, item 4). The +5 V mesh
is now the "mesh control" mesh below, with 4,031 faces and none under
10⁻¹⁵ mm², and the original and difference fields agree. The KiCad
Sandbox's +5 V drop and copper loss are unchanged to seven figures. The
audit script still finds the 15 seeds and still runs its control, which
now meshes exactly as a normal solve does. The figures below describe the
mesh as it was.

**Board change, 22 December 2026.** The example's GND pour was given a
zone outline and filled again by KiCad, which rounds its four corners. The
+5 V copper, its mesh and its current density are unchanged. The load
voltage moved by 0.03 µV and the copper loss from 15.98475 to 15.98478 mW.

## Why this happens

Five U2 outline samples at x = 120.6 mm fall one representable step
(1.421 × 10⁻¹⁴ mm) inside the copper edge. The two ground pads have five
each. The mesher checks for seeds near vertices, but these fall along
segments. Triangle refines the gap. The +5 V mesh has 5,046 faces, no
zero-area faces and a minimum angle of 20.054°. Its shortest edge is
2.01 × 10⁻¹⁴ mm and its smallest area is 2.02 × 10⁻²⁸ mm². All 514 faces
below 10⁻¹⁵ mm² have exactly equal corner voltages. This area bin is
diagnostic only. Both calculations include every face.

On a linear triangle, constant voltage means zero gradient. The original
numerator sums three products of absolute voltages and coordinate
differences. Rounding those products before cancellation can leave a
residual that the tiny determinant amplifies. Changing the last bits of
the common voltage can move the apparent hotspot.

Subtract vertex C from A and B in both coordinates and voltage. Write
these differences as `ax, ay, da` and `bx, by, db`. The same signed
double area is `D = ax*by - bx*ay`. The gradient is
`(by*da - ay*db, ax*db - bx*da) / D`. Both numerators vanish exactly
on constant faces. This preserves genuine gradients on small faces and
the existing zero-power convention for D = 0.

## Standard results before adoption

Five fresh processes per MKL thread setting solved DC and board-spreading
electrothermal cases (20 W/(m²·K)). Each evaluated both formulas on the
same voltages with FYPA's report builder. All original meshes had the
same ordered coordinates and indices. Values below are +5 V report
percentiles in A/mm², rounded after comparison.

| MKL threads | Original DC | Differences DC | Original heated, five runs | Differences heated |
|---:|---:|---:|---|---:|
| 1 | 929.688 | 47.992 | 1062.500 each | 48.277 |
| 2 | 929.688 | 47.992 | 929.688 each | 48.277 |
| 4 | 1062.019 | 47.992 | 1062.500, 1062.500, 233.371, 231.927, 1062.500 | 48.277 |
| 8 | 1062.019 | 47.992 | 1062.500, 929.688, 1062.019, 1062.019, 929.688 | 48.277 |

* All 40 original reports flagged the peak. The existing equal-voltage
  check agreed with differences within 9 × 10⁻¹⁰ A/mm². The verdict stayed
  UNCHECKED. The example has no minimum load voltage.
* The original heated markers moved along x = 120.6 mm. With differences,
  all 40 markers were at (119.37936, −99.07019) mm. The largest face was
  at (119.36285, −99.21984) mm, with 49.680 A/mm² DC and 49.975 A/mm²
  heated. These are solver coordinates. Negate y for KiCad.
* Integrated planar copper power was 15.98455 mW DC and about 16.09252 mW
  heated. Re-evaluating the same solution changed it by less than
  8 × 10⁻¹⁵ W. Equal-voltage +5 V faces contributed less than 9 × 10⁻²⁵ W
  with the original formula and zero with differences. The audit integrates
  with final per-face conductances for heated copper. Report fields use
  the layer's ambient conductance, including for the heated J comparison.
* U2 draws a prescribed 1 A. The solved U1 source current was within
  0.31 µA of 1 A and both via current magnitudes within 0.18 nA.
  Planar loss plus both barrel losses agreed with the prescribed current
  times the measured source-to-load voltage drop within 4.2 nW.
  Switching fields after the solve leaves the device solution identical.

On the separate Altium Sandbox example, comparing both formulas on one
Standard DC solution covered 1,042,334 triangles. The largest relative
change in the 13 rail peaks was 3.50 × 10⁻¹². Integrated planar power
changed by less than 2 × 10⁻¹⁵ W. Every rail status and the board's
existing FAIL verdict were preserved.

## Independent checks

**Thermal feedback.** Twenty additional solves used differences in every
heat update. Both sets converged in three iterations without clamping.
Across paired runs the largest changes were 7.83 nV at U2, 0.517 µA at
U1, 0.305 nA in either via, 1.09 µK in maximum rise and 15.66 nW in
integrated planar power. One four-thread pair changed reported +5 V loss
by 15.77 nW, **1.034 × 10⁻⁶ relative**, above the strict 10⁻⁶ limit.
In another ten triplets each at four and eight threads the largest rail
loss changes were 0.814 × 10⁻⁶ for unchanged repeats and 0.601 × 10⁻⁶
for changed heating. Keep the original tolerance. One repeat gave 48.622
instead of 48.277 A/mm², below the 1% warning threshold.

**Mesh control.** Omitting only the 15 near-edge seeds in 20 separate
heated solves removed all +5 V faces below 10⁻¹⁵ mm². The minimum area
rose to 3.03 × 10⁻¹¹ mm². Both formulas gave 48.425 A/mm² with the same
49.975 A/mm² maximum at the same trace entrance. Reducing the count to
4,031 faces changed the percentile rank and marker. The control does
not justify dropping seeds on other boards.

**Refinement.** One heated solve each at one and eight threads per size,
keeping the original seeds, gave the following results with differences.
At the finest setting the percentile marker switched to the source end.
The maximum stayed at U2. Check spatial convergence before signing off a
local current limit.

| Maximum size, mm | +5 V faces | Percentile, A/mm² | Marker, mm | Maximum, A/mm² | Maximum location, mm |
|---:|---:|---:|---|---:|---|
| 0.300 | 5,012 | 48.279 | 119.379, −99.070 | 49.975 | 119.363, −99.220 |
| 0.120 | 5,151 | 48.273 | 119.371, −99.070 | 49.711 | 119.355, −99.220 |
| 0.075 | 10,343 | 50.788 | 100.650, −99.246 | 53.072 | 119.374, −99.215 |

## Production verification

After rebuilding the native extension, the 20 DC and 20 heated Standard
solves repeated the difference percentiles and locations above across all
four thread counts. Each saved field matched the independent difference
calculation face by face. On one thread all five runs matched the
pre-change device values and solver diagnostics exactly. The same checks
passed with the NumPy fallback in two runs each at one and eight threads.
The thermal kernel still matches the original three-product expression
in both implementations.

## Reproduction

Run [the audit](../scripts/audit_current_density.py) in the project
environment with MKL PARDISO. The driver verifies the configured MKL
thread limit and solver method and clears mesh and factor caches before
each solve. Each line includes the original warning, mesh hash, geometry,
solver diagnostics, device currents and power. The `difference` entry
uses production fields. The audit reconstructs `original` using the
unchanged heat kernel with ambient sheet conductance on the same voltages.
The mesh control and alternate heating run only inside the diagnostic process.

```powershell
python scripts/audit_current_density.py > standard.jsonl
python scripts/audit_current_density.py --threads 4 8 --runs 10 --repeat-control > repeat.jsonl
foreach ($size in '0.3','0.12','0.075') {
    python scripts/audit_current_density.py --threads 1 8 --runs 1 --size $size > "mesh-$size.jsonl"
}
```

With `FYPA_DISABLE_NATIVE=1`, two additional Standard runs each at one
and eight threads reproduced both difference percentiles to three decimals.

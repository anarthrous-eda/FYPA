# Modifications relative to upstream `padne`

This directory is a **modified fork** of [padne](https://github.com/atx/padne)
vendored into FYPA. Upstream is GPL-3.0; see
[LICENSE.upstream](LICENSE.upstream) for the licence text. All modifications
below are © 2025 CuTree Designs and licensed under AGPL-3.0-or-later (matching
the umbrella project's licence).

The motivation for vendoring rather than depending on upstream was a chain
of small porting changes - primarily the mesher and a couple of Python-3.11
compatibility fixes - that haven't been upstreamed yet.

## Summary of changes

### `solver.py` - ground-node selection fix and debug logging

`find_best_ground_node_index()` previously iterated over **all** networks
(`prob.networks`) while the `NodeIndexer` was built only from the
**filtered** networks.  If the highest-voltage `VoltageSource` happened to
be in a dropped network, the function would `KeyError`; even when it
survived, it could select a reference node that was inconsistent with the
active FEM system, producing a large spurious ground-clamp current.

Changes:

* `find_best_ground_node_index` now accepts `networks: list[Network]`
  instead of the whole `Problem`; `solve()` passes `filtered_networks`.
  This guarantees every candidate index exists in `NodeIndexer`.
* Ground selection now votes: it counts how many `VoltageSource`s share
  each GND mesh vertex and picks the most-shared one (i.e. the common
  power-supply GND bus).  Ties are broken by highest source voltage -
  same behaviour as before for single-supply boards, more robust for
  multi-rail boards.
* `_log_network_breakdown()` helper logs a per-element-type count of
  active vs dropped networks at DEBUG level, plus an INFO line if any
  networks were dropped.
* `solve()` logs total active sink current (sum of all `CurrentSource`
  currents in `filtered_networks`) and the ground-vertex mesh coordinates.
* The `SolverWarning` message now includes the imbalance as a percentage
  of total sink current and describes the most likely root causes
  (isolated GND regions, no via path to reference).

### `solver.py` - the ground-node warning no longer fires on round-off

The warning used to fire when the ground-node current exceeded
`max(1e-9 A, 1e-6 x the signed sum of the sink currents)`. That limit knows
nothing of round-off, which follows the rail voltages and the copper's
conductance and not the load: a 48 V rail on a 0.1 mm mesh leaves about
1e-8 A at the reference node whether the board draws 1 uA or 1 A. So a sound solve with
little or no load current warned, and with no sink current the message read
"inf% of total sink current 0 A". A 400 V source on two 40 mm strips warned
with no load, a zero-amp load, a 1 uA load and a resistor load alike.

Now:

* The size of the solve is the sum of the sink currents' magnitudes (a
  signed sum can cancel to nothing) or, when no sink draws current, the
  current the sources and regulators carry in the solution. The limit is
  `max(_GROUND_CURRENT_FLOOR_A, _GROUND_CURRENT_PER_AMP x that)`, still
  1e-9 A and 1e-6.
* A figure over that limit is then compared with the solve's own round-off
  (`_ground_roundoff_a`): machine epsilon times each row's sum of
  |conductance| x |potential| terms, a pad's row taking the sum over its
  vertices times the square root of their number, all rows added as a
  random walk. Up to `_GROUND_ROUNDOFF_FACTOR` (64) times that figure is
  round-off and is not reported. These are the figures and the factor
  `fypa.selfcheck` judges a stored solve by; on the bundled designs and
  the validation coverage boards the ground-node current reaches at most a
  third of the figure. The pass over the matrix entries runs only when the
  first limit is exceeded.
* A real imbalance still warns. The allowance is refused when the solve
  missed its residual tolerance, and the potentials in it are capped at the
  sum of the source voltages, so copper left floating at megavolts by a
  broken loop cannot raise the allowance for its own fault.
* The message never divides by a zero total: it gives the share of the
  sink current, or says that there is no sink current.

### `mesh.py` - meshing backend ported from CGAL to `triangle`

Upstream uses a CGAL-based 2-D mesher exposed via a compiled `padne._cgal`
extension. CGAL wouldn't build on Windows on the development machine, so the
mesher was re-implemented on top of the pure-Python
[`triangle`](https://pypi.org/project/triangle/) PyPI package (a wrapper for
Jonathan Shewchuk's `triangle` C library).

* `_prepare_polygon_for_triangle()` converts a Shapely `Polygon` /
  `MultiPolygon` to the `vertices` / `segments` / `holes` dict that
  `triangle.triangulate` expects.
* `_build_triangle_switches()` builds the `pq{angle}a{area}Q` switch string
  matching the quality + max-area constraints upstream's CGAL mesher used.
* The resulting `Mesh` / `Vertex` / `Face` objects preserve upstream's
  public shape so the rest of the solver is untouched.

### `solver.py` - orphan-vertex guards

The Laplace operator construction (`laplace_operator()`) crashed on meshes
whose `triangle` output contained vertices with no incident half-edges
(`vertex.out is None`). Such vertices appear at sliver-triangle boundaries
on real-world boards.

* `laplace_operator()` now **skips** orphan vertices when accumulating the
  cotangent sum.
* The matrix's diagonal for skipped vertices is **pinned to `1.0`** so the
  linear system stays non-singular. The orphan's voltage is then driven to
  whatever the right-hand side dictates (typically zero).
* `NodeIndexer._construct_kdtrees()` **excludes** orphan vertices from the
  per-layer KDtree used to snap `Connection` points onto mesh vertices.
  Without this, a Connection whose `(x, y)` exactly matched an orphan's
  position (e.g. a SINK pin whose seed point landed FP-just-outside the
  polygon) would snap to the orphan and its CurrentSource / coupling-
  Resistor stamps would attach to the v=0-pinned node. That dumped the
  injected current into the pin term (`σ·v = I`) instead of through real
  copper, dragging any via-coupled copper on the other layer to `≈ I/σ`
  (a few mV) - visible in the viewer as a multi-volt fake "drop" the
  moment the affected layer was enabled.

### `solver.py` - Steiner-ring refinement at current-injection vertices

The 2-D FEM has a log singularity at every point-current source / sink. A
single mesh vertex carrying the injected current produces a voltage that
depends on the area of the triangles incident to it: bigger surrounding
triangles regularise the singularity over a larger area, suppressing the
voltage rise at the injection vertex and biasing the solved end-to-end
resistance **low**. The error grows with conductor length (the share of
total resistance accounted for by the spreading region falls, so the
constant per-pin error becomes a larger fraction of what's left).

Symptoms observed before the fix on a 1 mm wide, 35.56 µm thick copper
trace at the default 0.6 mm mesh size:

| Length | V_FEM | V_theory | Ratio |
|--------|-------|----------|-------|
| 10 mm  | 3.57 mV | 4.73 mV | 0.755 |
| 20 mm  | 6.50 mV | 9.45 mV | 0.688 |
| 100 mm | 25.73 mV | 47.25 mV | 0.545 |

Fix: at the point where each `Connection`'s seed point is confirmed inside
a geometry, also append a small ring of Steiner seed points (8 points,
25 µm radius) around it. The Triangle mesher preserves every input
vertex, so the ring forces fine triangles around the injection regardless
of the global `maximum_size`. Ring points that fall outside the containing
polygon are dropped (handles connections at the very tip of a thin track
or right on its boundary).

After the fix, the same length sweep at 0.6 mm global mesh size barely
moved (the singularity-at-the-injection-vertex was *not* the dominant
error source - see next section). The ring refinement was kept anyway
because it's cheap and is the standard way to regularise 2-D point
sources; it may matter on geometries other than the long thin strip used
for the regression test.

### `mesh.py` / `solver.py` - per-polygon adaptive `maximum_size`

Follow-up to the Steiner-ring change. Re-running the length sweep with
the ring alone showed the bias was nearly unchanged - meaning the FEM
under-estimation on thin conductors comes from the **transverse mesh
resolution across the strip width**, not from the singularity at the
injection vertices. A 1 mm trace meshed at the default 0.6 mm `maximum_size`
only gets ~2-3 vertices across after q20 quality refinement, and the
cotangent Laplacian on such a mesh is biased low for elongated domains.

Fix: derive a per-polygon `max_size` from a local-width estimator and
clamp it to the user-configured global cap:

```
characteristic_width ≈ 2 × polygon.area / polygon.length    # ≈ width for thin shapes
effective_max_size   = min(config_max_size, characteristic_width / 5)
```

A 1 mm × 20 mm trace gets ~0.19 mm automatically; a 50×50 mm pour stays at
the global 0.6 mm. Helper lives in `Mesher.polygon_adaptive_max_size` and
the FEM-bound `generate_meshes_for_problem` path now builds one Triangle
switches string per polygon. The display-only `generate_disconnected_meshes`
path still uses one shared switches string - those meshes aren't solved on.

Plumbing changes:
* `Mesher._build_triangle_switches` now accepts an optional
  `max_size_override` so callers can drop in the adaptive value without
  mutating the shared `Mesher.Config`.
* `_mesh_polygons_in_parallel` now takes `switches: list[str]` (one per
  polygon) instead of a single shared string. Callers that don't need
  per-polygon variation broadcast: `[s] * len(polys)`.

Limitations:
* The estimator averages over the whole polygon. **Composite polygons
  (e.g. a large pour with a thin spur on the same net) get the wide
  pour's averaged width and the spur is still under-refined.** Fixing
  that requires local-width sampling (medial axis) or per-region max-area
  attributes - deferred until real-board profiling shows it matters.
* Holes in the polygon inflate `polygon.length` and shrink the
  characteristic width estimate. For typical via-perforated pours this
  over-refines slightly; for pathologically perforated copper it could
  noticeably slow meshing.
* The refinement factor (5) is hardcoded. Make it a `Mesher.Config`
  field if users start asking for it.

### Correction: the "~5 % under-estimate" is gone

The two sections above (written before the signed-cotangent fix in
`_half_cotangent`) attribute a residual low bias on thin strips to
transverse mesh resolution. P1 elements reproduce a linear field exactly on
any mesh, so a uniform strip's interior cannot be biased by resolution: the
bias came from the unsigned cotangent, which over-conducted obtuse
triangles. Measured now, the interior slope of the strip fixtures matches
ρ/(W·t) to better than 1e-6 at every mesh size, and `tests/test_analytical.py`
holds it to 1e-5. The per-polygon `maximum_size` is still useful (it
resolves current crowding at bends and pads), just not for the reason given.

### `mesh.py` / `solver.py` - thin copper beside a sharp inside corner

Closes the "composite polygons" limitation of the per-polygon size above. A
piece's triangle size comes from its outline, so narrow copper inside a
pour was meshed one triangle wide: the tracks of a hatched pour, a neck off
a pour, the lattice of webs a plane is left with under a BGA. On a straight
run that is harmless (the correction above). At a sharp inside corner the
current crowds, one triangle cannot bend it, and the copper reads more
conductive than it is. A square hatch of 0.2 mm tracks on a 0.6 mm pitch
read **12.6 % low** in resistance against FEMM 4.2 at the default mesh, and
12.7 % low at 0.3 mm.

`mesh._refine_thin_copper` runs after the first Triangle pass:

1. **Sharp inside corners**: copper-edge vertices with an inside angle of
   210 degrees or more, read off the mesh's boundary sides. A circle drawn
   with 16 or more sides never qualifies.
2. **Thin triangles**: copper at most three triangles wide (a side that
   spans it from edge to edge, or no vertex two rows in from the edge
   within two vertices).
3. Thin triangles within two triangles of such a corner get a **width**
   from the mesh (the distance to the nearest piece of copper edge plus the
   distance to the nearest piece facing it, read at the sides that span
   the copper and at the vertices off the edge) and a size of
   `width / width_refinement_factor`, floored at `maximum_size / 50`: the
   rule a narrow track on its own already gets.
4. Of those, only thin copper **in a current path** is refined
   (`_thin_live`): it joins two wide areas, or a wide area to a terminal,
   or is the whole piece, or is extensive (a hatched area inside a solid
   border). A stub that leads nowhere and a short web with the same wide
   copper at both ends are left.
5. One more Triangle pass (`-r` with per-triangle area caps), on the whole
   mesh, or on just the affected patch and a margin when that is under a
   twentieth of the triangles (`_refine_patch`), stitched back in.

Every other mesh is unchanged bit for bit. Measured, default mesh:

| Case | Before | After |
|---|---|---|
| Square hatch, 0.2 mm tracks, against FEMM | -12.6 % | -1.2 % |
| The same in Accurate (0.3 mm) | -12.7 % | -1.2 % |
| The same in Draft (three across) | -12.6 % | -2.1 % |
| Hatch with chamfered holes, against a 0.02 mm mesh | -8.0 % | -0.6 % |
| Diamond holes, tips 0.18 mm apart, against a 0.02 mm mesh | -15.4 % | -0.7 % |

A triangle budget (`Mesher.Config.thin_copper_max_triangles`, 2 000 000
added triangles a copper piece; a 40 x 40 mm hatch of 0.2 mm tracks reaches
it) enlarges every wanted size alike when exceeded. The solve then logs a
warning and sets `SolverInfo.thin_copper_across`, which the report shows as
a finding. If the refining pass fails, the first mesh is kept and a warning
logged.

Plumbing: `Mesher.Config.refine_thin_copper` and `.thin_copper()`;
`mesh.triangulate_piece` is the one entry point the solver's serial and
pooled paths share; `triangulate_worker` returns a third entry only for a
piece that hit the budget; `_mesh_polygons_in_parallel(thin=,
thin_relaxed=)`; `generate_meshes_for_problem(thin_notes=)`;
`_MeshAssembly.thin_copper_across` (so a value-only re-solve reports it
too). `fem.triangulate_config` applies the pass; `fem.triangulate` and the
display-only meshes of disconnected copper do not.

Not covered, by design, and measured:

* Thin copper with no sharp corner beside it. A plane perforated by round
  clearances with 0.2 mm webs reads 1.1 % low; a hatch whose holes are
  filleted (0.1 mm radius) 2.3 % low.
* Copper four or more triangles wide. A 2 mm neck in a 10 mm strip still
  reads 1.2 % low, and a thermal relief about 2 %: their error is at the
  corners and at the pad, not in the width. The same hatch at a manual
  mesh that itself puts three or four triangles across a track is refined
  only in parts (2.9 % low at 0.1 mm) or not at all (2.2 % low at
  0.075 mm): more than at the default mesh, and the worst over all mesh
  sizes.
* A stub that leads nowhere, and a short web with the same wide copper at
  both ends: the one carries nothing, the other is in parallel with the
  wide copper. Refining them as well added over 100 000 triangles to
  single planes on two reference boards and moved those planes' drops by
  under 0.2 %.

### `solver.py` / `problem.py` - drill-circle via contacts and mesh grading

Via hops used to land on a single point at the via centre (plus the
25 µm Steiner ring). A point contact in 2-D is a log singularity, so a via's
spreading resistance into a plane came out +80 % high and grew as the mesh
was refined. A hop now lands on the **drill circle**: `Connection(region=…,
barrel=True)` ties every vertex inside the drill to one node, as the plated
wall does. Barrel patches are claimed after pad patches (a stable sort on
`barrel`), so a via inside a terminal pad joins the pad's group.

Each patch also grades the mesh around it: rings of Steiner seeds at
r·1.4ᵏ (up to 5), spaced to keep triangles near equilateral, stopping at the
global element size or half-way to the next patch. Pads get the same, as
offsets of their outline. Error on a 0.3 mm via into a plane at the default
mesh: point contact +78.5 % → patch −4.1 % → patch + grading −0.02 %; two
pads on a disc (method of images) −1.0 % → −0.5 %. Grading seeds are
generated only for patches on meshed copper and tested in one vectorised
STRtree query per layer, which made seed placement *faster* than before on
boards with many signal vias. `barrel` is part of the mesh-assembly
fingerprint.

### `solver.py` / `problem.py` - hollow vias fed round the drill circle

A drill-circle contact tied every vertex inside the drill to one node, a
perfect conductor to current passing the via. Against 3D solves that made
closely spaced vias share too evenly and a plane full of vias read 14 to
34 % low. `Connection(hollow=True)` marks a barrel that is really a hole.
Its hop is then stamped as `g·u·uᵀ`, where `u` holds weights on the ring
vertices of the two ends (+ at one, - at the other): the current goes in
round each circle and the hop sees the mean voltage there. No unknown is
added and the matrix stays symmetric.

The weights are the discrete harmonic measure of the triangles inside the
circle (`_ring_feeds`), so the centre vertex equals the weighted mean on any
mesh and everything that reads a via's current from its centre voltages is
unchanged. The hop's node still maps to the centre vertex.

The old patch stays where a ring is not possible: `hollow` false, under six
ring vertices or a gap over 75° between them, a pad or a point terminal
inside the circle, or two circles that overlap. Drill outlines are seeded
at 0.1 mm or 0.4 x the element size, whichever is less, so that fine meshes
keep a round ring; the default mesh is seeded as before. `hollow` is part of
the mesh-assembly fingerprint. See `tests/test_via_ring_feed.py`.

### `solver.py` / `problem.py` - remote sense

`VoltageSource` and `VoltageRegulator` take optional `sense_p` / `sense_n`
nodes: the constraint row reads them (`V(sense_p) − V(sense_n) = V`) while
the current column stays on the output pins. The system is then
asymmetric, which `matrix_is_symmetric` now accounts for (PARDISO's
unsymmetric path, LGMRES fallback; the adjoint already solves Lᵀ).

### `thermal.py` - board thermal model

A layered finite-difference board model (every net's copper on every
layer, laminate and plated barrels between layers, convection from both
faces) that the electro-thermal loop uses when `ThermalConfig.board` is
set, in place of the local `p / h`. `Resistor.heat_source` marks real
dissipating parts (vias, series parts); regulators add their conversion
loss. See the module docstring and `tests/test_thermal_board.py`.

### `solver.py` - power density saved after the electro-thermal loop

`produce_layer_solutions` worked the saved power density out with the
layer's own sheet conductance even when the electro-thermal loop had ended
with a lower one per triangle (`tri_conductance`), so the saved density,
and the copper loss and current density read from it, were high by
`1 + alpha * rise` in heated copper (+6.65 % in total on a test ladder at
an 82 K rise). It now uses the per-triangle conductance the last solve
used: `|grad V|^2` from the same kernel, times that conductance. The loop
itself was right and is unchanged, as is every solve without the loop. See
`tests/test_electrothermal.py`.

### `solver.py` - `SolverInfo.mesh_reused`

`SolverInfo` says whether the solve reused the mesh of the solve before it
(a hit on the mesh + Laplacian assembly cache, with or without the
Laplacian rebuilt for new sheet conductances) or meshed. FYPA's solve
self-check uses it to tell a value-only re-solve from a normal one.
Defaulted to `False`, so older pickles still load.

### `ui.py` - Python-3.11 compatibility + minor robustness

* Replaced PEP 695 class-level generic syntax
  (`class Foo[T: HasIndex]: ...`) with explicit `TypeVar` /
  `Generic[T]` declarations so the module loads under Python 3.11.
* Same change applied to other files using PEP 695 generics
  (`mesh.py`, `solver.py`).

> **NB:** The upstream `ui.py` viewer is not currently used by FYPA -
> we ship a custom OpenGL viewer ([../gl_mesh_viewer.py](../gl_mesh_viewer.py))
> driven from [../altium_viewer.py](../altium_viewer.py) instead. `ui.py`
> remains in the tree for now but is unused.

### `fem.py` - public P1 building blocks (FYPA addition)

New module, not in upstream. `solver.solve` assembles its system internally
and returns only the solved fields; the AC plane-pair analysis in
`fypa.acpdn` needs the matrices themselves. `fem.py` exposes:

* `triangulate` - one polygon through the same Triangle path as `mesh.py`
  (uniform or graded), returning plain arrays;
* `assemble_p1` - the cotangent stiffness and the (lumped or consistent)
  mass matrix of linear triangles;
* `merge_dofs` - tie groups of nodes into one equipotential degree of
  freedom (finite-size ports);
* `SpdSolver` - factorise a real SPD matrix once (PARDISO, else SuperLU)
  and solve many right-hand sides;
* `lowest_modes` - the lowest eigenpairs of `K φ = λ M φ` by shift-invert
  Lanczos;
* `triangulate_config` - mesh one polygon exactly as `solver.solve` meshes
  a connected one under a `Mesher.Config` (graded, or uniform with the
  width-aware size cap);
* `patch_seed_xy` - the seeds `solver.solve` places for a pad Connection
  (centre, outline samples, grading rings), so a port built on `fem.py`
  sees the same mesh refinement.

Everything is real-valued: the AC analysis puts frequency into complex
scalars multiplying these real matrices, so PARDISO (whose Python binding is
real-only) stays usable. Nothing in `solver.py` changed. The Tier-2
capacitor solve (`fypa.caploop.tier2_fem`) is built on `fem.py` too: it used
to reach the assembled system by temporarily replacing `_solve_robust`,
which no longer happens. With the same seeds and port vertex groups it gives
the same port matrix as before (to the printed digits on the test cavity).

### Other files

Unchanged from upstream beyond the PEP-695 generic-syntax port. Consult
[upstream's commit history](https://github.com/atx/padne/commits) for the
pre-port behaviour.

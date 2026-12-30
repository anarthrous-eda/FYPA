# Developer guide

Building the Windows executable, publishing a release, and how the code is
laid out. To run FYPA from source, see
[Running from source](../README.md#running-from-source) in the README.

## Building a standalone executable

The project can be packaged into a self-contained Windows folder using
[PyInstaller](https://pyinstaller.org). The recipient needs no Python
installation - they run an installer, or extract a zip and double-click the
`.exe`.

### Prerequisites

PyInstaller is in the opt-in `build` dependency group (not installed by
default `uv sync`) because it is only needed by whoever is doing the build,
not by users of the tool. Pull it in once:

```sh
uv sync --group build
```

### Optional native DC kernels

The standard source checkout runs with NumPy and SciPy. To compile the
double-precision triangle and sparse matrix kernels, install a C++ toolchain
(MSVC Build Tools on Windows) and run these commands in the project root.

```sh
uv run --no-sync python scripts/build_native.py
uv run --no-sync python -c "from pdnsolver import _native; print(_native.__file__)"
uv run --no-sync pytest tests/test_native_kernels.py tests/test_sparse_upper.py
```

On Windows, `uv run --no-sync python scripts/build_native.py --zig C:\path\to\zig.exe`
also works with Zig 0.14.1. The extension targets the active interpreter
and NumPy. The Zig build selects baseline CPU instructions so a package
can run on machines older than the build host. Rebuild after changing
Python, NumPy or `pdnsolver/_native.cpp`.
Keep the compiler's strict floating-point flags. The tests compare output
bytes against the Python kernels.

The resulting local `.pyd` or `.so` is ignored by Git. Build it before
packaging to include it in the executable. The application still runs if
it is absent. Set `FYPA_DISABLE_NATIVE=1` before launch to test the NumPy
and SciPy paths. See [DC solve performance](solve-performance.md) for the measurements.

### Parallel copper union

The optional second extension batches independent nets on up to four
CPU threads per union when there is at least 4 GiB of free memory.
Download the [pyclipr 0.1.8 source archive](https://files.pythonhosted.org/packages/e3/96/c8049cfb9166c1f50d878535f2d1cdae1303e994dea7783a3f9075aa0679/pyclipr-0.1.8.tar.gz)
listed in `uv.lock` and pass its local path when building. FYPA checks
the SHA-256 digest and uses just the Clipper2 engine and headers from
the archive. The build and the solver never fetch compiler dependencies.

```sh
uv run --no-sync python scripts/build_native.py --clipper-sdist pyclipr-0.1.8.tar.gz
uv run --no-sync python -c "from fypa import _clipper_fuse as c; assert c._native_fuse is not None"
uv run --no-sync pytest tests/test_fast_geometry.py
```

This option also works with `--zig`. Rebuild when changing
`fypa/_clipper_native.cpp`. The extension requires a matching pyclipr
and Clipper2 version at run time. Missing extensions, unsupported arrays
and oversized inputs use the regular bindings. In verification mode
(`FYPA_FUSE_BACKEND=verify`) FYPA checks the regular bindings against
Shapely. Verify ordered polygon coordinates and solve results after
compiler or engine changes, including for coincident edges.

### Optional NVIDIA worker

Use the [CUDA verification instructions](solve-cuda.md) to test the
experimental Windows backend. Standard CPU installations require no CUDA
packages. The worker imports versioned libraries in a child process and
returns candidate results through shared memory. Verify changes against
both symmetric and general systems, including transposed solves and a
change in matrix values. A CPU fallback is a successful recovery, but
it cannot serve as evidence that the GPU implementation worked.

### Windows solver packaging

The Windows spec includes the MKL and Intel OpenMP dispatch libraries
and their notices from the installed wheels. MKL selects its CPU kernel
at runtime. PyInstaller's dependency scan alone misses those DLLs.
They add about 519 MB to an uncompressed distribution with MKL 2026.0.0.
To intentionally build a smaller distribution, set `FYPA_BUNDLE_MKL=0`
before packaging. On a machine without MKL this selects SuperLU, which
can take considerably longer on a large system.

For a release smoke test, run the packaged application in a directory
outside the developer environment and check
`%LOCALAPPDATA%\FYPA\log\fypa.log` before launching it again. A solve of the public Sandbox example should log
`method=pardiso-sym` when MKL is present. Check the `Linear solve done`
line even when a result file was written. SuperLU also writes a result.

### Building

From the project root, double-click **`packaging\build_dist.bat`** (or run
it from a terminal). It will:

1. Activate the venv
2. Auto-install PyInstaller if it is not already present
3. Wipe any previous `build/` and `dist/` folders
4. Run `pyinstaller packaging\FYPA.spec`
   (its last step copies the example designs beside `FYPA.exe`)
5. Copy `README.md` into the staged output so it travels with the bundle
6. Delete the intermediate `build/` folder
7. Zip the staged `dist\FYPA\` folder into a single distributable archive
8. Delete the unzipped staging folder so only the zip remains in `dist\`

The first build takes 3-5 minutes while PyInstaller scans all packages.
Subsequent builds are quicker. The final artefact is:

```
dist\
  FYPA.zip          ← share this single file
```

Inside the zip:

```
FYPA\
  FYPA.exe
  README.md
  ExampleDesigns\
    Sandbox\  KiCad_Sandbox\  KiCad_HeavyCopper\  KiCad_CapMounting\
  _internal\
    [DLLs, .pyd files, Python runtime, ...]
    assets\
```

The example designs come from one list, `_EXAMPLES` in `fypa/examples.py`.
`packaging/ship_examples.py`, run by the spec, copies the git-tracked files
of each listed folder and nothing else, so other boards in your
`ExampleDesigns` folder are never shipped. The build stops with an error if a
listed example or one of its files is missing, or if git is not available. To
see what would ship, run `uv run python packaging/ship_examples.py`.

### Distributing

The standard distribution channel is **GitHub Releases**, and publishing one
is automated - pushing a version tag runs
[`.github/workflows/release.yml`](../.github/workflows/release.yml), which lints,
tests, stamps the tag into `__version__`, builds the PyInstaller bundle, packs
it with [Velopack](https://velopack.io), and uploads the installer, the update
packages and `FYPA_v<version>.zip`. A separate job prepares a GitHub summary
and shorter notes for the update window. See [Release notes](release-process.md#release-notes)
for previews, configuration and updating existing descriptions.

```
git tag -a v1.7.0 -m "FYPA v1.7.0"
git push origin v1.7.0
```

Run `uv run ruff check .` and `uv run pytest` **before** tagging - the
workflow runs the same gate, and a failure there means no release is created
and the tag has to be deleted locally and on GitHub before the version number
can be reused. Everything in the release must already be merged to `main`;
the tag is only a pointer to a commit. The release publishes live immediately
(remove the last `gh release edit` command if you'd rather review first).

Users follow the
[Download](../README.md#download)
instructions above.

For the step-by-step version of this - the pre-tag checklist, TortoiseGit
steps for creating and pushing the tag, and how to recover from a failed
run - see [release-process.md](release-process.md).

To build and share a zip without publishing a release, run
`packaging\build_dist.bat` and send `dist\FYPA.zip` directly.

`FYPA.exe` writes nothing beside itself, so its folder can be replaced by a
new build. Cached solves go in `%LOCALAPPDATA%\FYPA\cache`, the log in
`%LOCALAPPDATA%\FYPA\log`, and an example opened from the launcher is first
copied to `%LOCALAPPDATA%\FYPA\ExampleDesigns`. A copy the user has changed is
never overwritten. A source checkout still uses its own `.cache\` and `log\`
folders and opens the examples in place.

### Updates

An installed copy updates itself through Velopack:

| File | Role |
|------|------|
| `fypa/updates.py` | The channels, the check, the download and the hand-over to Velopack. `REPOSITORY` is the only source; no setting, argument or environment variable changes it |
| `fypa/update_guard.py` | Finds every other process of this install, and the windows to name in the message about them |
| `fypa/viewer/update_ui.py` | The automatic check, *Help > Check for updates*, the prompt and *Settings > Updates* |
| `packaging/release_version.py` | Version numbers for release and latest-commit builds |

`updates.is_installed()` is true only for a packaged build in Velopack's
`current` folder beside its `Update.exe`. Everything else, such as a source
checkout or the zip, never contacts anything.

Velopack force-closes **every** process running from the install folder when it
applies an update. So FYPA hands over only when it is the only process of its
install, nothing is running in it and its windows are saved and closed. It
checks before the download, after it, and again right before the hand-over.
Another window or a command-line solve holds the update back even when it is
idle: FYPA can't see from outside whether that one has unsaved changes. A
process it can't identify counts as one too.

Velopack can't stop a download once it has started, so the download runs in a
process of its own, which Cancel ends. Its own progress is coarse (steps of 5 %,
and for deltas nothing until each one is complete), so `updates._Meter` reads the
size of the `.partial` file it writes in the install's `packages` folder. That
gives the amount, speed and time left in the window. The window says *Preparing*
once everything has arrived and Velopack rebuilds the package from the deltas.

The Velopack package ID is `Anarthrous.FYPA`. **Never change it to `FYPA`**:
the package is installed in `%LOCALAPPDATA%\<package ID>` and uninstalling
deletes that folder, while `%LOCALAPPDATA%\FYPA` holds the user's data.

### Customising the build

All PyInstaller settings live in **`packaging\FYPA.spec`**. Notable options:

| Setting | Default | Notes |
|---|---|---|
| `console=True` | `True` | Shows a terminal window - keeps CLI subcommands usable and errors visible on crash. Set to `False` for a GUI-only distribution with no console. |
| `datas` | `assets` | Add extra data files/folders here if needed. |
| `hiddenimports` | PyOpenGL, PySide6 GL, scipy, matplotlib | Extend if the app crashes on launch with `ModuleNotFoundError` - add the missing module name here. |
| `excludes` | `tkinter`, `cadquery`/`OCP`/`vtk`/`casadi`, unused PySide6 modules | Trims ~400 MB by dropping the `altium_monkey` STEP-bounds 3D stack (only used by write-side helpers FYPA never calls) and QML/PDF Qt modules. Extend if you find more bloat. |

After editing the spec, re-run `packaging\build_dist.bat` to rebuild.

## Architecture

```
FYPA.py                  Thin launcher shim (repo root)
fypa/                    Application package:
  cli.py                 CLI entry; orchestrates the pipeline
  altium/                Altium project front-end:
    extract.py             altium_monkey adapter → typed dataclasses (mm-based)
    annotations.py         Parses PDN_* parameters, resolves terminal pins
    loader.py              Orchestrator; assembles the padne Problem
  gerber/                Gerber + Excellon front-end:
    extract.py             Gerber/drill parser → copper geometry
    loader.py              Assembles the padne Problem from Gerber input
    import_ui.py           Layer-mapping / stackup import dialogs
  kicad/                 KiCad (.kicad_pcb / .kicad_sch) front-end:
    sexpr.py               Self-contained S-expression reader (no extra deps)
    extract.py             KiCad files → the shared ExtractedProject
  allegro/               Cadence Allegro (.brd) front-end:
    extract.py             allegro_brd's board model → the shared ExtractedProject
    stackup.py             Layer thicknesses and materials from the raw blocks
  design_source.py       Altium / KiCad / Allegro / Gerber: wording and coordinates
  altium_geometry.py     Builds per-(layer, net) Shapely MultiPolygons
  _clipper_fuse.py       Clipper2-based polygon fuse helper (fast union path)
  editor_directives.py   Editor-mode SOURCE / SINK / SERIES directives
  project_file.py        Read / write the sidecar .fypa project file
  altium_viewer.py       Compatibility facade: re-exports fypa.viewer
  viewer/                Qt viewer, split by feature:
    window.py              PdnViewer main window, assembled from the mixins below
    ui_build.py            Widget tree: sidebar, tab pages, heatmap canvas
    panels/                Sidebar: physical layers / rails, overlays
    render.py              Heatmap rendering, current arrows, scale controller
    markers.py, vias.py    Directive-pin markers, via cylinders / current markers
    viewport.py            Viewport, hover, 3D toggle, hotkeys
    probes.py              Voltage-difference tool and hover probes
    copper_pick.py         Copper click-select and Tab expansion
    editor/                Editor mode: form, selection, marquee, net focus, ...
    tabs/                  One module per tab (properties, nodes, vias, ...)
    file_menu.py           File menu and project save / open
    report_export.py       Reports > Generate Report… dialog and export flow
    settings_tab.py        Settings tab (shared with the launcher) and the
                           Properties tab's editable solve inputs
    scenarios_tab.py       Scenarios overview, design selector and Properties editing
    scenario_mesh.py       Independent base mesh for Swipe and change maps
    swipe.py               Keyboard and pointer control for the divider
    whatif_panel.py        Scenario sidebar, project results and solver lifecycle
    launcher.py, app.py    Launcher window and the main() entry point
    project_open.py        Opening projects / solutions / Altium imports
    solve_worker.py        Background solve + cap-loop workers, solve cache
    session.py             Window registry, background loaders, replace guards
    theme.py, prefs.py     Dark / light theme; persisted preferences
    widgets.py, ...        Shared widgets and helpers (display, overlays, ...)
  gl_mesh_viewer.py      Custom QOpenGLWidget - mesh-on-GPU heatmap canvas
  paraview_export.py     ParaView VTU export
  fyta_export.py         Heat for FYTA: part powers and copper heat as a
                         .fyheat file (File > Export > Heat for FYTA…)
  report/                Design report: model, pass/fail rules, figures,
                         HTML and PDF renderers (Reports > Generate Report…)
  solution_sampling.py   Pin / via voltage sampling shared by the Nodes and
                         Vias tabs and the report
  spacemouse_nav.py      3Dconnexion SpaceMouse integration
  navlib_camera.py       NavLib camera adapter for the SpaceMouse
  log_buffer.py          In-memory log capture for the Messages tab
  lean_solution.py       Compact numeric solution (cache / pickle payload)
  whatif.py              Scenario model, merge onto the base,
                         mesh-to-mesh mapping and row comparison (Qt-free)
pdnsolver/               Vendored fork of padne (FEM solver + mesher)
packaging/               PyInstaller spec, build script, Altium launcher
```

## How the GL viewer works

The FEM triangle mesh (vertices, indices, per-vertex scalar values) lives
in OpenGL vertex / index / value buffers. The vertex shader applies a
model-view-projection matrix and normalises the per-vertex value into
`[0, 1]` using current `vmin`/`vmax` uniforms; the fragment shader looks
up the colour from a 1-D RGBA8 LUT texture (sampled from matplotlib's
`viridis`).

Pan / zoom are pure matrix uniform updates. Colour-scale drag is a uniform
update. Layer / rail / mode changes are a re-upload of the value VBO only
(positions and indices are unchanged within a layer/rail). The CPU keeps a
matplotlib `LinearTriInterpolator` alongside for the hover-probe lookup and
Voltage Drop reference computation, but never touches the GPU rendering
path.

**3Dconnexion SpaceMouse:** optional support via the official NavLib on
Windows/macOS (`uv sync --extra spacemouse` plus [3DxWare](https://3dconnexion.com/service/drivers.html))
or `spacenavd` on Linux (`sudo apt install spacenavd libspnav0`). Translation
pans; push/pull zooms; rotation orbits in 3D mode. Active while the FYPA
window is open so 3Dconnexion Settings keeps the FYPA profile selected.

Marker overlays (SOURCE / SINK / SERIES / REGULATOR / VIA) and the title /
legend chips are drawn via `QPainter` inside `paintGL` so they share the
GL paint engine - no Qt raster-fallback compositor.

## Heat for FYTA (`.fyheat`)

*File > Export > Heat for FYTA…* writes one file holding either or both of
two things from the solved run on screen: each part's power (as supply rails,
the way FYTA's Import Part Data reads them) and the I²R heat in the copper
(planes, traces and vias). FYTA, the thermal analyser, reads it with *File >
Import FYPA Results…*. Neither tool imports the other's code, so this format
is the whole contract; FYTA's developer guide carries the same text.


A `.fyheat` is a zip (deflate) holding:

* `manifest.json`, always:

  ```json
  {"format": "fyheat", "version": 1,
   "producer": "FYPA 1.2.3", "created": "2026-12-18T10:00:00Z",
   "design": {"name": "Board.PcbDoc", "sha256": "…or null"},
   "board_bounds_mm": [xmin, ymin, xmax, ymax],
   "run": "the run's label", "rails": ["+3V3", "GND"],
   "copper_temperature_c": 25.0,
   "layers": [{"id": 1, "name": "Top Layer"}, {"id": 32, "name": "Bottom Layer"}],
   "contents": {"parts": true, "copper": true},
   "totals_w": {"supplies": 12.0, "parts": 10.9, "copper": 0.9, "vias": 0.1}}
  ```

  `design.sha256` is of the board document the run read (the `.PcbDoc`,
  `.kicad_pcb` or `.brd`; null for Gerber designs); `board_bounds_mm` the board
  outline's bounds (null when unknown). `layers` lists every copper layer, top
  to bottom, by the importers' layer id (the same in both tools) and name.
  `copper_temperature_c` is the copper temperature the run's resistance used
  (null when FYPA's own electro-thermal loop set it per triangle). `totals_w`
  are for the energy check (supplies = parts + copper + vias, less what FYPA
  does not model); any may be null.
* `parts.csv`, when `contents.parts`: UTF-8, comma-separated, one header row,
  exactly the columns `Designator,Rail,Voltage (V),Current (A),Output,Power (W),Kind,Note`.
  A part has either rail rows or one total row, one designator per row:
  * a **rail row** gives `Rail` (the net), `Voltage (V)` (across the part's
    pins on that rail, as solved, positive), `Current (A)` (positive) and
    `Output` (`yes` for a rail the part feeds, else blank); `Power (W)` is
    blank. A load has one row per rail it draws from; a regulator a row for
    its input and an output row for what it delivers, so the part's power is
    its loss.
  * a **total row** gives `Power (W)` only: a series part's I²R or a diode's
    forward loss.

  `Kind` is `load`, `regulator`, `series` or `diode`; `Note` is free text.
  FYPA's supplies themselves are not listed (their power leaves the board).
  A name that a spreadsheet would run as a formula (a leading `=` or `@`, or
  `+` or `-` with `(`, `|` or `!` later on) has a `'` in front.
* `copper.npz`, when `contents.copper` (numpy `savez_compressed`): for the
  copper layer at index *k* of `layers` (only those with heat),
  `layer<k>_tri_xy` float32 (M, 3, 2), each solved triangle's corners in mm,
  and `layer<k>_tri_w` float32 (M,), its heat in W (power density × area,
  all nets on the layer together). The vias: `via_xy` float32 (V, 2),
  `via_layers` int32 (V, 2), the indices into `layers` of the via's first and
  last copper layer, and `via_w` float32 (V,), its I²R in W.

A reader refuses another `format` or a higher `version`. Fields may be added
to the manifest in a later version 1 file; readers ignore what they do not
know.

FYPA's side: `fypa/fyta_export.py` (no Qt) works it out and writes it;
`fypa/viewer/fyta_export_dialog.py` is the tick-box dialog and
`_FileMenuMixin._on_menu_export_fyta_heat` the menu entry, which works the
figures out on a worker thread before the dialog opens. The part rows come
through the report's own lookups (`fypa.report.collect.report_context`), so
a regulator's input minus output power is the loss the PDF report gives: the
input current is the report's estimate (gain × output load + quiescent), the
voltages the means of the solved pins. A load's voltage is its P pins' mean
minus its N pins' (or its rail's supply return for a single-net load). A
`RESISTOR` directive is a total row: I²R from the voltage across it, or for
a diode (`forward_v`, now in the directive metadata) V × (V − Vf) / R. A
part that also has rail rows keeps its series loss as one more rail row
(the voltage across it, its current) so it stays rails-only. The switch-path
FETs and freewheel diodes of an external-FET regulator get no row of their
own: their loss is part of the regulator's, which its efficiency sets, and
the regulator's rows name them in `Note`. Channels of one regulator on the
same rail merge into one row, its voltage weighted so V × I is their total.
`totals_w.supplies` is each supply's solved voltage × its rail's load (shared
evenly between supplies on one rail). The copper heat is each solved
triangle's power density × area, triangles with no heat left out; the vias
are the Vias tab's rows (`compute_via_rows`), each between the first and
last layer it couples. `copper_temperature_c` is the Settings temperature,
or null when the electro-thermal loop ran.

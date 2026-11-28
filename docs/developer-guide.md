# Developer guide

Building the Windows executable, publishing a release, and how the code is
laid out. To run FYPA from source, see
[Running from source](../README.md#running-from-source) in the README.

## Building a standalone executable

The project can be packaged into a self-contained Windows folder using
[PyInstaller](https://pyinstaller.org). The recipient needs no Python
installation - they just extract a zip and double-click the `.exe`.

### Prerequisites

PyInstaller is in the opt-in `build` dependency group (not installed by
default `uv sync`) because it is only needed by whoever is doing the build,
not by users of the tool. Pull it in once:

```sh
uv sync --group build
```

### Building

From the project root, double-click **`packaging\build_dist.bat`** (or run
it from a terminal). It will:

1. Activate the venv
2. Auto-install PyInstaller if it is not already present
3. Wipe any previous `build/` and `dist/` folders
4. Run `pyinstaller packaging\FYPA.spec`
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
  _internal\
    [DLLs, .pyd files, Python runtime, ...]
    assets\
```

### Distributing

The standard distribution channel is **GitHub Releases**, and publishing one
is automated - pushing a version tag runs
[`.github/workflows/release.yml`](../.github/workflows/release.yml), which lints,
tests, stamps the tag into `__version__`, builds the PyInstaller bundle, and
uploads `FYPA_v<version>.zip` with auto-generated release notes:

```
git tag -a v1.7.0 -m "FYPA v1.7.0"
git push origin v1.7.0
```

Run `uv run ruff check .` and `uv run pytest` **before** tagging - the
workflow runs the same gate, and a failure there means no release is created
and the tag has to be deleted locally and on GitHub before the version number
can be reused. Everything in the release must already be merged to `main`;
the tag is only a pointer to a commit. The release publishes live immediately
(add `--draft` to the `gh release create` step if you'd rather review first).

Users follow the
[Download](../README.md#download)
instructions above.

For the step-by-step version of this - the pre-tag checklist, TortoiseGit
steps for creating and pushing the tag, and how to recover from a failed
run - see [release-process.md](release-process.md).

To build and share a zip without publishing a release, run
`packaging\build_dist.bat` and send `dist\FYPA.zip` directly.

Cached solves (`.cache\`) are written next to `FYPA.exe`, so they survive
re-extracting a new build over the old folder.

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
  kicad/                 KiCad (.kicad_pcb / .kicad_sch) front-end (beta):
    sexpr.py               Self-contained S-expression reader (no extra deps)
    extract.py             KiCad files → the shared ExtractedProject
  design_source.py       Altium / KiCad / Gerber: wording and coordinates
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
    whatif_panel.py        What-If panel: run, show, difference, compare
    launcher.py, app.py    Launcher window and the main() entry point
    project_open.py        Opening projects / solutions / Altium imports
    solve_worker.py        Background solve + cap-loop workers, solve cache
    session.py             Window registry, background loaders, replace guards
    theme.py, prefs.py     Dark / light theme; persisted preferences
    widgets.py, ...        Shared widgets and helpers (display, overlays, ...)
  gl_mesh_viewer.py      Custom QOpenGLWidget - mesh-on-GPU heatmap canvas
  paraview_export.py     ParaView VTU export
  report/                Design report: model, pass/fail rules, figures,
                         HTML and PDF renderers (Reports > Generate Report…)
  solution_sampling.py   Pin / via voltage sampling shared by the Nodes and
                         Vias tabs and the report
  spacemouse_nav.py      3Dconnexion SpaceMouse integration
  navlib_camera.py       NavLib camera adapter for the SpaceMouse
  log_buffer.py          In-memory log capture for the Messages tab
  lean_solution.py       Compact numeric solution (cache / pickle payload)
  whatif.py              What-If scenario model, merge onto the base,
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

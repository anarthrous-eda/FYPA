# FYPA - FEM Y-parameter Power Analyser

**Free, open-source power-delivery-network (PDN) analysis for PCBs.** FYPA
reads an Altium, KiCad or Allegro design directly and shows you where the board
loses voltage (DC) and whether its decoupling meets its target impedance (AC).
A Gerber package works too, for DC.

![FYPA heatmap viewer](screenshots/viewer.png)

> **Disclaimer:** FYPA is a design-aid tool. Treat its results as guidance
> and validate against measurement. See [Validation](docs/validation.md) for
> how the solver compares with closed-form answers.

## What it does

**DC - voltage drop**

- Voltage, voltage drop, current density and power density on every copper
  layer, as a GPU heatmap you can pan, zoom and probe.
- Per-pin voltages checked against each load's minimum voltage, nominal and
  worst case, and per-via currents.
- Regulators (LDO and switching) with their input and output rails solved
  together, plus series parts such as fuses, ferrites and sense resistors.
- Named scenarios let you change copper weight, temperature or via plating and
  compare with the base design.
- A design report (HTML or PDF) with pass / fail rules, usable in CI.

**AC - impedance** (Altium, KiCad and Allegro designs)

- A capacitor check: every decoupling capacitor's mounted loop inductance,
  rated Good, Marginal or Poorly connected.
- Impedance against frequency at each load, judged against a target
  impedance, with the worst peaks and their Q.
- Three levels: lumped, quasi-static (position-dependent), and a plane solve
  that treats the plane pair as a lossy cavity and finds its resonances.
- A capacitor model library, DC-bias derating, and import of vendor
  Touchstone and SPICE models.
- Cases to compare decoupling options side by side, and a BOM change list.

Based on [padne](https://github.com/atx/padne) (the FEM solver); uses
[altium_monkey](https://github.com/wavenumber-eng/altium_monkey) to read
Altium project files and
[allegro-brd-decoder](https://github.com/anarthrous-eda/allegro-brd-decoder)
to read Allegro board files.

## Download

Windows, no Python needed. Get `Anarthrous.FYPA-win-Setup.exe` from the
[latest release](https://github.com/anarthrous-eda/FYPA/releases/latest) and
run it. It installs FYPA for your user account, without administrator rights,
and adds shortcuts to the desktop and Start menu.

- Windows SmartScreen may show a blue warning, because the installer is
  unsigned: click **More info**, then **Run anyway**.
- To uninstall, use *Windows Settings > Apps > Installed apps*. Your settings,
  cached solves and example copies stay.

**Updates.** An installed FYPA looks for a new version on GitHub each time
it starts, and asks before it downloads or installs anything. *Help > Check for
updates* looks straight away. *Settings > Updates* turns the automatic check
off and picks the channel:

| Channel | You are offered |
|---------|-----------------|
| Stable (the default) | Finished releases |
| Pre-release | Test versions of the next release, and finished releases |
| Latest commit | A build of the newest code that passed the tests. It can be unfinished, and each update downloads the whole program |

After you move to a channel whose newest version is older than yours, *Check
for updates* offers to go back to it. FYPA doesn't update while a solve is
running or another FYPA window is open, and asks about unsaved changes first.
If another window or command is in the way, the message says which one and when
it started, and *Show that window* brings its window to the front.

**Without installing.** `FYPA_v<version>.zip` on the same page is the same
program: extract it somewhere permanent and double-click `FYPA.exe`. Keep
`FYPA.exe` and the `_internal\` folder together. This copy doesn't update
itself.

On Linux or macOS, or to work on the code, see
[Running from source](#running-from-source).

## Quick start

1. **Open your design.** *File > Open Design* (an Altium `.PrjPcb` or a
   KiCad `.kicad_pro` or an Allegro `.brd`), or *File > Import Gerber Files*. The start
   window's **Try an example board** opens one that ships with FYPA.
2. **Say where power comes in and goes out.** Switch to editor mode on the
   Board tab, click a part, and make it a source (a voltage) or a sink (a
   current). Nothing in your schematic changes.
3. **Press Run** (`F5`). Read the heatmap, then the Nodes tab for each
   load's voltage and margin.

For AC, switch to **AC + DC** mode, press **Run capacitor check** on the
Capacitors tab, then open the Impedance tab.

To try it without your own board, open
[`ExampleDesigns/Sandbox/Sandbox.PrjPcb`](ExampleDesigns/Sandbox), in
FYPA's folder and in this repository; it is already set up.

## Documentation

| | |
|---|---|
| [User guide](docs/user-guide/README.md) | Step-by-step walkthroughs, DC and AC |
| [PDN parameter reference](docs/parameter-reference.md) | Every `PDN_*` schematic parameter |
| [Check FYPA yourself in five minutes](docs/user-guide/12-check-fypa-yourself.md) | Three hand calculations against the Sandbox example design |
| [Validation](docs/validation.md) | FYPA against closed-form and published answers, known limits, and how to check it on the bench (`FYPA.py validate`) |
| [DC solve performance](docs/solve-performance.md) | Choosing a quality mode, timing results and accuracy checks |
| [How vias are modelled](docs/via_resistance_model.md) | Barrel resistance, plating, fill |
| [How capacitor loop inductance is modelled](docs/cap_loop_inductance.md) | The three tiers |
| [How PDN impedance is modelled](docs/pdn_impedance.md) | Lumped, quasi-static and plane solve; what is left out |
| [Developer guide](docs/developer-guide.md) | Building the executable, releases, architecture |

## Setting up in the schematic instead

The setup can also live in the schematic, as `PDN_*` parameters on the
parts that define the power topology, so it travels with the design:

```text
J1 (input connector):          U5 (3V3 load):
  PDN_ROLE  = SOURCE             PDN_ROLE  = SINK
  PDN_V     = 5                  PDN_I     = 500mA
  PDN_P_NET = +5V                PDN_P_NET = +3V3
  PDN_N_NET = 0V                 PDN_N_NET = 0V
                                 PDN_MIN_V = 3.2
```

Roles are `SOURCE`, `SINK`, `SERIES`, `PATH` and `REGULATOR`. The
[parameter reference](docs/parameter-reference.md) lists every parameter,
and the bundled Altium script can add them for you.

## Editor mode - sources and sinks without touching the schematic

You don't have to round-trip through the Altium schematic to set up an
analysis. The viewer has an **editor mode** for placing the PDN directly on
the board:

- Click a component to attach a `SOURCE` or `SINK` to it, or drop a *free
  marker* on any copper to load a net with no component in the way.
- Set the role, voltage / current, and net(s) in the side panel - single-net
  or two-net, the same choices the `PDN_*` parameters give you.
- A component that already carries schematic `PDN_*` directives can be
  *unlocked* and overridden, for quick "what-if" values without editing
  Altium.
- Hit **Run** (top right, or `F5`) to re-run the solver with your edits applied - it reuses
  the cached design extraction, so it's far quicker than a cold load.

Editor edits are stored in a small `.fypa` project file beside the board, so
they (and the linked solve) survive a save / reopen and never modify the
Altium source files. See [Sources and sinks in the FYPA editor](docs/user-guide/02-sources-and-sinks-editor.md).

## Scenarios

Choose **New scenario…** to try copper thickness, temperature, via plating,
fill, thermal settings or extra vias. Press **F5**, then compare the same
pin across runs or choose **Compare on Board** to swipe between the base and
scenario. **Change from design** maps the signed difference. See the
[Scenarios guide](docs/user-guide/09-what-if-scenarios.md).

## KiCad designs


Every command that takes a `.PrjPcb` also takes a KiCad `.kicad_pro` or
`.kicad_pcb` (KiCad 7 or newer), and the viewer's **File > Open Design...**
(`Ctrl+O`) takes them too:

```sh
python FYPA.py gui   path\to\YourBoard.kicad_pro     # solve + viewer
python FYPA.py solve path\to\YourBoard.kicad_pcb out.pkl
```

Add the `PDN_*` parameters as **symbol fields** in the KiCad schematic and run
*Tools > Update PCB from Schematic* (F8) so they reach the footprints; run
*Edit > Fill All Zones* before saving so the pours are in the file. No KiCad
installation is needed - FYPA reads the S-expression files itself. See the
[KiCad chapter of the user guide](docs/user-guide/10-kicad-import.md) for what
is read, the Y-axis difference and the known limits, and
[`ExampleDesigns/KiCad_Sandbox/`](ExampleDesigns/KiCad_Sandbox) for a minimal
example. [`ExampleDesigns/KiCad_HeavyCopper/`](ExampleDesigns/KiCad_HeavyCopper)
is a board that shows where FYPA is least accurate: close vias in 2 oz copper.
[`ExampleDesigns/KiCad_CapMounting/`](ExampleDesigns/KiCad_CapMounting) is for
the AC side: one capacitor mounted five ways, with a field solver's answers.

## Allegro designs

Every command that takes a `.PrjPcb` also takes a Cadence Allegro board file
(`.brd`, Allegro 16.0 to 17.5), and so does **File > Open Design...**:

```sh
python FYPA.py gui   path\to\YourBoard.brd     # solve + viewer
```

No Allegro installation is needed. The schematic is not read, so set up sources
and sinks in FYPA: on the board, in the tables or with Auto setup. Newer files
(18.x and later) are refused. See the
[Allegro chapter of the user guide](docs/user-guide/13-allegro-import.md) for
what is read and the known limits.

## Running from source

FYPA uses [uv](https://docs.astral.sh/uv/) for dependency and Python-version
management. Install uv once (Windows):

```sh
winget install astral-sh.uv          # or: pip install uv
```

> **First-time install: restart your terminal.** The installer adds `uv` to
> your `PATH`, but shells that are already open don't see the change - you'll
> get `uv : The term 'uv' is not recognized`. Close and reopen the terminal.
> If you ran the install from the VS Code terminal, close and reopen **VS Code
> itself** (it caches the environment it was launched with; a new terminal tab
> isn't enough). `uv --version` should then work.

Then clone and sync:

```sh
git clone git@github.com:anarthrous-eda/FYPA.git
cd FYPA
uv sync
```

That's it. `uv sync` reads `pyproject.toml` + `uv.lock`, fetches Python 3.12
if it isn't already available (the version is pinned in `.python-version`),
creates a `.venv\` inside the repo, and installs every runtime + dev
dependency - including `altium_monkey`, which uv pulls from PyPI at the
version pinned in `pyproject.toml`.

> **Python version: 3.12 only.** Both FYPA and `altium_monkey` pin
> `requires-python = ">=3.12,<3.13"`. `.python-version` selects 3.12, which
> uv fetches automatically.

Day-to-day commands:

```sh
uv run python FYPA.py gui path\to\YourBoard.PrjPcb   # run the app
uv run pytest -n 4 --dist loadfile                   # tests, four files at a time
uv run ruff check .                                  # lint
```

`uv run` automatically syncs the venv if it's out of date, so you don't need
to `activate` first. If you prefer the classic flow, `.venv\Scripts\activate`
still works.

`PyOpenGL` and `PyOpenGL_accelerate` are required for the GPU viewer.

## Command line

Solve and open the viewer in one step:

```sh
python FYPA.py gui path\to\YourBoard.PrjPcb
```

Choose the **Solve quality** new designs start with under **Settings →
Solver** (in the launcher or a board viewer), or change one board's in
**Properties** after opening it. `gui`, `solve` and `check` accept
`--quality accurate`, `--quality standard` (default) or `--quality draft`.
Draft is approximate. Use it to explore changes, then recheck critical
drops, losses and hotspots in Accurate. Report exports record the mode.

On 64-bit Windows, open **Settings → Solver** in the launcher or
board viewer and tick **Use NVIDIA CUDA (experimental)** to accelerate
large DC solves. FYPA checks the GPU, downloads the NVIDIA libraries if
needed (812 MiB) and runs a test solve. Allow 2 GiB of free space.
The CPU remains the default. See [NVIDIA setup and limits](docs/solve-cuda.md).

Or use the individual subcommands:

```sh
python FYPA.py extract     YourBoard.PrjPcb           # raw record summary
python FYPA.py annotations YourBoard.PrjPcb           # parsed PDN_* directives
python FYPA.py geometry    YourBoard.PrjPcb           # per-layer copper summary
python FYPA.py load        YourBoard.PrjPcb           # full pipeline, readiness report
python FYPA.py solve       YourBoard.PrjPcb out.pkl   # solve + pickle
python FYPA.py check       YourBoard.PrjPcb --fail-on fail  # solve and print numerical JSON
python FYPA.py show        out.pkl                    # open viewer on a saved pickle
python FYPA.py paraview    out.pkl out_dir\           # export to ParaView VTK (writes into a folder)
python FYPA.py report      out.pkl report.pdf         # design report (.html or .pdf); --fail-on fail for CI
python FYPA.py report      out.pkl --json             # only the numbers, as JSON on stdout
python FYPA.py export-z    YourBoard.PrjPcb --rail +3V3  # rail impedance between its probes: Touchstone Z + port map
python FYPA.py gerber-gui  path\to\gerber_folder      # import a board from Gerber + Excellon files
```

Use `check` for a [one-step numerical report](docs/user-guide/08-design-report.md#85-from-the-command-line).
It skips viewer data, Copper ROI and the solution file. Add `--saved-setup`
to `check` or `solve` when the test needs the sources, loads or copper
names saved by the FYPA editor. By default these commands use the imported
design and its annotations.

`export-z` runs the Impedance tab's analysis without the window and writes
what its Export > Touchstone writes: the impedance matrix between the rail's
probes (`.sNp`, Z parameters in ohms, ports named `! Port[n] = <probe>`) and
`<file>.ports.json`, which gives each port's part, pins and position so
another tool (such as FYSA) can map ports to parts. Give it the design: it
uses the design's last solve in FYPA's cache (solve in the viewer first),
and the AC setup saved beside the design. A `.fypa` project or a solution
pickle from `solve` works too. `--level quasi|plane` gives the plane-pair
model with position-dependent transfer impedance, `--case` a saved AC impedance case.
Omit `--rail` to list the rails.

The default export uses each probe's saved reference point with all die
capacitors connected. Keep the matching `.ports.json` beside the file for
FYSA. To attach IC models in another tool, export the board at the pads
with `--board-only` or at the planes with `--board-only --reference-plane plane`.
Use `--reference-plane plane|pad|die` alone for a loaded network with all
ports at the same point. For bank currents at the saved points, use
`--bank-currents banks.csv --excite-port 2` (ports start at 1).

A lone Altium `.PcbDoc` is accepted in place of the `.PrjPcb` when you
don't have the project (board only: no schematic `PDN_*` parameters or
assembly variants - FYPA logs what is missing and names the project if it
finds one beside the board). Use the `.PrjPcb` whenever you have it.

## Solve cache

The GUI saves the solved board in `<project>_<hash>/solve.pkl` in its cache
folder: `%LOCALAPPDATA%\FYPA\cache` for `FYPA.exe`, `.cache/` in the tool
folder when run from source.
It checks the project files, setup, variant, solve settings (including
quality) and solver source fingerprints before reusing the result.
Loading large saved boards can still take a few seconds.

An in-process re-solve also reuses matching geometry and numerical work.
For example, changing a load current can leave the matrix unchanged.
FYPA builds a fresh right-hand side and solves it with the existing
factorisation when available.

To force a fresh solve, pass `--no-cache`:

```sh
python FYPA.py gui YourBoard.PrjPcb --no-cache
```

To clear all cached solutions, delete that cache folder - they'll
regenerate on the next run.

## Launching directly from Altium


A small DelphiScript ([Run_FYPA.pas](packaging/Run_FYPA.pas)) is bundled
that fires the tool against whichever `.PrjPcb` is focused in Altium -
no need to copy paths to a console. One-time setup:

1. **Point the script at this directory.** Open `packaging/Run_FYPA.pas`
   in a text editor and check the `SCRIPT_DIR` constant near the top:
   ```pascal
   SCRIPT_DIR = 'C:\path\to\FYPA';
   ```
   Change it to wherever you cloned the repo. The script expects to find
   `<SCRIPT_DIR>\.venv\Scripts\python.exe` and
   `<SCRIPT_DIR>\FYPA.py`, so the venv from
   [Running from source](#running-from-source) needs to live inside that directory.

2. **Optionally change the subcommand** via the `SUBCOMMAND` constant.
   Defaults to `gui` (solve + open viewer). Set to `load` for a
   solve-readiness report, `annotations` to dump the parsed `PDN_*`
   directives, `extract` for a raw-record summary, etc.

3. **Register the script in Altium.** *DXP > Scripting System > Script
   Projects*, add a new script project (or open an existing one) and
   add `packaging/Run_FYPA.pas` to it.

4. **Run it.** With a `.PrjPcb` open and focused in the *Projects*
   panel, right-click the `Run` procedure in the Script Editor and
   choose *"Run Script"*. A console window opens and runs:
   ```
   <SCRIPT_DIR>\.venv\Scripts\python.exe FYPA.py gui <FocusedPrjPcb>
   ```
   The console stays open after Python exits (uses `cmd /K`) so any
   tracebacks are readable. Close the console window when you're done.

The script will surface a clear `ShowError` dialog if any prerequisite
is missing - wrong path, no project open, project unsaved, or the
focused project isn't a `.PrjPcb`.

## License

AGPL-3.0-or-later. See [LICENSE](LICENSE) and [NOTICE](NOTICE) for upstream
attributions. The vendored padne fork's modifications are documented in
[pdnsolver/CHANGES.md](pdnsolver/CHANGES.md).

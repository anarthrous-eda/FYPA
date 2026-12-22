# 8. Generating a design report

Once a design is solved, FYPA can write up the assessment as a **design
report**: one document a reviewer can read top to bottom, with every rail's
result, every warning, and the setup the numbers came from. Use it to
record a design review, to attach to a release, or to compare one board
revision with the next.

## 8.1 Generating one

1. Solve the design (see [the viewer tour](05-viewer-tour.md)).
2. Choose **Reports ▸ Generate Report…** (<kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>R</kbd>).
3. Pick the format, content and limits (below), then **Generate…** and
   choose where to save it.

The report is built in the background; it opens when it is saved unless you
untick **Open the report when it's saved**. Your choices are remembered in
the `.fypa` project file for next time.

### HTML or PDF?

| Format   | Best for |
|----------|----------|
| **HTML** | Working reviews. One self-contained file (images embedded) that opens in any browser, with links from the summary to each rail's section. |
| **PDF**  | Formal records: design reviews, archiving, sending to customers. A4 pages with page numbers, and table headers repeated across page breaks. |

Tick **Also save the numbers as JSON** to write `<name>.json` next to the
report - the same results as data, for comparing two revisions or checking
them in a script.

Tick **Include the scenarios** to add the whole-board comparison to the
executive summary and JSON. The table shows changes from the base, worst
signed drop, change in drop, minimum margin, copper loss and status.
Run any missing or out-of-date scenarios before export to include their
numbers. The report does not launch solves. The verdict still applies
to the base design.

## 8.2 How the report reads

**1 · Executive summary.** A banner states the outcome plainly - *1 of 5
rails failed*, *All 5 rails passed*, and so on - and says what drove it.
Below it, one row per rail: nominal voltage, load current, lowest load
voltage, worst drop, minimum margin, maximum via current, peak current
density, impedance against target, and status. The cell that caused a
failure is highlighted, not just the row. Then **Issues to resolve** lists
every failure and warning, each linked to its rail.

**2 · Power tree.** The Topology tab's diagram.

**One section per rail**, always in the same order so a reviewer knows where
to look:

| Section | What it shows |
|---------|---------------|
| Headline numbers | Lowest load, worst drop, load, max via current, copper loss, impedance |
| Findings | This rail's failures, warnings and unchecked results |
| Power path | Source and loads with the solved voltage at each load |
| DC voltage at loads | Voltage, drop (and how much of it is in the return path), minimum, margin, status |
| Heatmaps | Voltage drop and current density on the layers that matter, worst points circled |
| Copper by layer | Voltage spread, peak current density and copper loss per layer |
| Vias | The vias carrying the most current, and any over the limit |
| Series elements & regulators | Current, voltage drop and loss in each series part; regulator input / output |
| Decoupling & PDN impedance | \|Z(f)\| against the target mask, and the capacitor summary |
| Thermal | Temperature rise, when the solve ran electrothermal |

A section with nothing to show says why (*Not analysed. Electrothermal
coupling was off for this solve.*) rather than disappearing.

**A · Appendix.** Stackup, solve settings, the pass rules applied, every
load pin, every capacitor, and the warnings from the Messages tab. It
also holds the **Solve self-check**: after a solve FYPA checks that
current and power balance (current into the copper equals current out,
each load receives its set current, the loss in the current density map
equals the power the pads put in). *ok* means the solve agrees with
itself; a balance that does not close is also listed as a warning among
the design's findings. *Skipped* means the check did not run on this solve,
and says why: by default a value-only re-solve (one that keeps the mesh of
the solve before it) is not checked. For a report you will sign off, choose
*Every solve* under Settings → Solver → Performance and GPU and run it
again, or pass `--self-check always` to `FYPA.py solve` or `check`. The
check does not tell you the mesh is fine enough: see
[Validation](../validation.md#a-self-check-on-every-solve). The report
ends with a sign-off block.

## 8.3 Reading the status

| Status | Meaning |
|--------|---------|
| ✖ **FAIL** | A result is outside its limit. |
| ▲ **WARN** | Within limits but worth a look (small margin, flagged capacitor, annotation warning). |
| ✔ **PASS** | Checked against a limit and within it. |
| - **UNCHECKED** | Computed, but there was **no limit** to check it against. |

UNCHECKED matters: a sink with no `PDN_MIN_V` still gets its voltage
calculated, but nothing says whether that voltage is good enough - so the
report shows it grey, never green. Status is always a symbol and a word, so
a black-and-white printout still reads.

## 8.4 The rules

| Check | Result |
|-------|--------|
| Load voltage below its `PDN_MIN_V`, at nominal or with the supply at its minimum | FAIL |
| Load voltage above its `PDN_MAX_V`, with the rail lightly loaded and the supply at its maximum | FAIL |
| Regulator input below what it needs (`PDN_DROPOUT` above its output, or `PDN_VIN_MIN`) or above `PDN_VIN_MAX`, same two cases | FAIL |
| Load meets its minimum by less than the margin setting (default 1 % of nominal), worst case included | WARN |
| LDO with no `PDN_DROPOUT` or `PDN_VIN_MIN` | UNCHECKED |
| Drop above the drop budget (optional, % of nominal) | FAIL |
| A via carrying more than the via current limit | FAIL |
| Peak current density (the mean over the hottest 0.05 mm² of a layer's copper) above the limit (optional, A/mm² of copper cross-section) | WARN |
| \|Z\| above the target mask anywhere up to F_MAX | FAIL |
| Capacitor flagged, or its loop inductance over the warning level | WARN |
| Annotation errors, mesh failures, copper connectivity breaks | FAIL |
| Annotation warnings, unannotated bridges, unsolved rails | WARN |
| The design was edited after the last solve | WARN, plus a banner |

The via limit starts from **Via current warning level** in the Settings tab.
The impedance target and VRM model are the ones set per rail in the
Impedance tab.

### How the numbers are defined

- **Voltage at a load** is the load's lowest supply pin minus its highest
  return pin - the worst differential voltage the part can see.
- **Drop** is the rail's setpoint (its source voltage or regulator output)
  minus that voltage, so it includes the return path. The report shows how
  much of the drop is in the return.
- **Load current** is the sum of the rail's sinks plus the estimated input
  current of any regulator it feeds (gain × output current + quiescent).
- **Worst case** appears when the rail's supply has a tolerance
  (`PDN_V_TOL`, or `PDN_V_MIN` / `PDN_V_MAX`) or a load has an upper
  limit. The lowest is the solved voltage minus *nominal − supply
  minimum*; the highest is the setpoint plus *supply maximum − nominal*,
  the rail lightly loaded. The DC table then gains a **Worst case**
  column, and **Margin** is the smallest margin to any limit. A finding
  that only fails in the worst case says so: *passes at nominal, fails
  in the worst case*. See
  [Source tolerance](01-sources-and-sinks.md#optional-source-tolerance---pdn_v_tol-or-pdn_v_min--pdn_v_max)
  for what the worst case leaves out.
- **Peak current density** is the mean current density over the hottest
  0.05 mm² of the rail's copper on a layer: its hottest triangles, wherever
  they are, until their areas add up to 0.05 mm² (about the area of a
  0.25 mm hole). It is not the highest triangle. The limit (`--j-limit`,
  or *Current density limit* in the dialog) is compared with this figure.
  - The mesh settles it: on the example design it moves by 4 % at most
    when every element is made half the size, and it stays finite at a
    sharp inside corner, where the highest triangle grows with every
    refinement.
  - A hot spot smaller than 0.05 mm² reads lower than its highest point:
    4 % lower beside a 2 mm hole, 18 % beside a 0.5 mm hole.
  - Where the mesh at the peak is coarser than 0.05 mm² the figure is one
    triangle's value, and a finer mesh can raise it. The report does not
    flag this.
  - A report made by an earlier version used the 99.9th percentile of a
    layer's triangles, so the peak of the same solve can differ between
    the two. The JSON gives the area as `peak_j_area_mm2`; a file without
    that field is from the earlier version.

  See [Validation](../validation.md#peak-current-density) for the
  numbers. The figure is in A/mm² of copper cross-section (the sheet
  current divided by the layer's copper thickness), so one limit applies
  fairly to 1 oz and 2 oz layers. Earlier versions used A/mm of width; a
  limit saved in those units is not carried over, so re-enter it in A/mm².
  New solves calculate gradients from voltage differences, so a triangle
  with three equal voltages carries zero current. Older saved solutions
  retain their original fields. If the layer table warns about roundoff,
  check the second value and rerun the solve to update the fields.
- **Temperature rise** is the highest solved rise on the rail's copper
  triangles. The report identifies board heat spreading or local cooling.
  If the solver reached its temperature limit or stopped before convergence,
  a design warning explains the problem. A capped value can understate
  overheating. Older solutions may only have a local estimate.
- **Draft** uses a coarser mesh. Check the solved quality near the top of
  the report and in the JSON `solve_quality` field. Recheck critical
  decisions in Accurate. A small change in load voltage can accompany a
  larger change in peak current density at a sharp corner or a small pad.

> The decoupling section uses the loop inductances already computed in the
> Capacitors tab. Run **Tier 2/3** there first if you want FEM values in the
> report rather than the Tier 1 estimate.

## 8.5 From the command line

For a numerical check without opening the viewer, run one command.

```sh
python FYPA.py check ExampleDesigns/Sandbox/Sandbox.PrjPcb --fail-on fail
python FYPA.py check YourBoard.PrjPcb --saved-setup --quality accurate --fail-on warn
```

By default `check` prints the numerical report as JSON on stdout. To
save the numbers directly, add `--output results.json`. The windowed
Windows program has no console and requires an output file. For example,
run `FYPA.exe check YourBoard.PrjPcb --output results.json`.

`check` solves the same electrical model at the selected quality. It skips
viewer overlays, Copper ROI sensitivities and the saved solution. Board
heat spreading still includes all copper with `--electrothermal`.

Both `check` and `solve` normally use the design's own annotations. Add
`--saved-setup` to require the DC setup saved in the FYPA editor. The
file beside the board takes priority over a per-user copy. Schematic
entries take precedence for parts that now have their own directives.
Missing or unreadable setups and entries that need review stop the
command with status 2. Resolve those in the GUI before checking again.
If you specify `--variant` or `--pdn-json`, `check` also stops if the
named variant is missing or the power tree cannot be loaded.

By default, the command can complete with status 0 even when an
electrical limit fails. Use `--fail-on fail` to return 1 for a failing
report or `--fail-on warn` to include warnings. Always read the verdict.
An unchecked load has no limit to test.

### Checking several load levels

Repeat `--load-scale` to check a range of currents with one board import.
This example checks 87.5%, 100% and 112.5% of each active SINK current.

```sh
python FYPA.py check ExampleDesigns/Sandbox/Sandbox.PrjPcb --load-scale 0.875 --load-scale 1 --load-scale 1.125 -o loads.json
```

Every factor multiplies the original currents. Factors must be finite and
nonnegative. Excluded sinks, source setpoints and resistor values stay
unchanged. Each case gets an electrical solve, including any requested
regulator or thermal iterations. FYPA can reuse the unchanged copper,
mesh and matrix factors. The board and its saved settings stay unchanged.
Cases after the first keep its mesh, so their solve self-check reads
*skipped* unless you add `--self-check always`.

A single factor adds `load_scale` and `scaled_sinks` to one report.
Multiple factors produce an ordered `cases` array of reports.
`--fail-on` applies to every case. A failure in any case sets the exit
status even if a later case passes. A failed solve leaves the old output
file intact. Check the exit status before using a previous file.

The optional [NVIDIA solver](../solve-cuda.md) uses double precision on
eligible systems. Add `--backend cuda` to try it or `--backend cpu` to
request the CPU. Check the solver and CUDA rows in `setup_rows` to see
which device ran.

### Saving a viewer solution or a printable report

To keep a solution for the viewer, a PDF or an HTML report, use two commands.

```sh
python FYPA.py solve  YourBoard.PrjPcb out.pkl
python FYPA.py report out.pkl report.pdf --revision B --author "A. Engineer"
```

`report.html` or `report.pdf` picks the format. Useful options:

| Option | Effect |
|--------|--------|
| `--json` | Also write the numbers to `report.json`. With no report file, print them instead (below) |
| `--detail failing\|all\|summary` | How much of each rail to print |
| `--via-limit A`, `--margin-warn-pct`, `--drop-budget-pct`, `--j-limit` | The limits from 8.4 |
| `--fail-on fail\|warn` | Exit with status 1 on a failure (or a warning) - for CI |

For a script or an AI assistant, leave out the report file to get only the
numbers, as JSON on stdout. No report is written and no figures are drawn:

```sh
python FYPA.py report out.pkl --json
```

The log goes to stderr, so stdout holds nothing but the JSON. It has each
rail's loads, vias and findings, and the overall `verdict`: the same as
`report.json`, apart from the figures' captions, which are empty.

The command-line report leaves out the decoupling analysis, which needs the
viewer's capacitor identification; use **Reports ▸ Generate Report…** for that.

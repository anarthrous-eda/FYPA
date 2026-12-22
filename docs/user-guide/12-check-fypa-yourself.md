# 12. Check FYPA yourself in five minutes

Before you trust a tool's numbers, check a few against a hand calculation.
This page takes you through three: a voltage drop, a current density and
a via current, on the Sandbox example design that comes with FYPA.

## 12.1 Open the Sandbox and solve

1. **File > Open Design** (`Ctrl+O`) and pick
   `ExampleDesigns/Sandbox/Sandbox.PrjPcb`.
2. Press **Run** (`F5`). The solve takes a few seconds.

Each test structure on the board is its own net, fed with 1 V at one end
and loaded with 1 A at the other, so a drop in millivolts is a resistance
in milliohms. The board's Top copper is 35.56 µm thick, which makes its
sheet resistance

`Rs = 1 / (σ t) = 1 / (5.95 × 10⁷ S/m × 35.56 µm) = 0.47263 mΩ per square`.

## 12.2 A voltage drop: `P1V_1W100L`

A pour 1 mm wide and 100 mm long on Top, along y = 124 mm.

- **By hand:** `Rs · L / W = 0.47263 × 100 / 1 = 47.26 mV`.
- **In FYPA:** Board tab, Mode **Voltage**. Hover over the source pad at
  (10, 124), then over the sink pad at (110, 124). The difference is
  **47.12 mV**.

FYPA reads 0.3 % low, and not because of an error: each 0.5 mm pad is an
equipotential patch that shorts out a little of the pour's length. Two
pours of the same width have the same ends, so their difference has no end
effect at all: `P1V_1W100L` minus `P1V_1W50L` is 50 squares, 23.63 mV, and
FYPA gives 47.1183 - 23.4868 = 23.6315 mV.

> The design report's *drop* for this load is larger, 49.4 mV, because it
> also counts the return path through the GND copper (2.3 mV here).

## 12.3 A current density: the same pour

- **By hand:** `J = I / (W t) = 1 A / (1 mm × 0.03556 mm) = 28.12 A/mm²`.
- **In FYPA:** Mode **Current Density**, hover in the middle of the pour,
  say at (60, 124). It reads **28.12 A/mm²**.

Near the pads the density is higher, where the current crowds into the
pad. At a sharp inside corner it has no finite value at all, so the
heatmap's figure there depends on the mesh. The report's peak is a mean
over the hottest 0.05 mm² of copper, which is finite there; see
[Peak current density](../validation.md#peak-current-density) before you
compare a peak with a limit.

## 12.4 A via current: `P1V_VIA`

A 1 mm strip on Top runs from the source at (150, 54) to a via at
(159, 54), a strip on Bottom carries on to a second via at (171, 54), and a
strip on Top finishes at the sink at (180, 54).

- **By hand:** the two vias are in series, the only way from source to
  sink, so each carries the whole **1 A**.
- **In FYPA:** the **Vias** tab, nets `P1V_VIA`: each via shows
  **1.0000 A**.

If you want a harder one, the drop: 30 squares of strip plus two barrels of
0.69 mΩ each is 15.57 mV, and FYPA gives 15.54 mV. The
[Sandbox README](../../ExampleDesigns/Sandbox/README.md) works it through.

## 12.5 Where to go next

- **Every structure on the Sandbox**, with its hand formula and FYPA's
  number: [ExampleDesigns/Sandbox/README.md](../../ExampleDesigns/Sandbox/README.md).
  Two areas marked VALIDATION hold seven harder ones. The one below the
  long pours has a hatched pour and a neck-down checked against an
  independent field solver, a van der Pauw square, and the current density
  beside a round hole. The other, a strip along the board's top edge, has
  three via structures that run from Top to Bottom: six equal vias on a
  ring (a sixth of the current each), a 0.2 mm and a 0.5 mm via in
  parallel, and a ladder of eight vias where the end vias carry most of the
  current. Read them in the **Vias** tab; each via is within 0.23 % of its
  reference, or within 0.05 mA for the four ladder vias that carry under 1 %
  of the load.
- **Where FYPA is weakest**, on a board you can open:
  [ExampleDesigns/KiCad_HeavyCopper](../../ExampleDesigns/KiCad_HeavyCopper/README.md).
  In 2 oz copper on a thin dielectric, the busiest via of a close group reads
  up to 3.5 % low and the quiet ones high. The right answers, from a 3D
  solver, are printed on the board. This is a known limit; in 1 oz copper
  the busiest via is within 0.4 %.
- **The AC side**, on another board:
  [ExampleDesigns/KiCad_CapMounting](../../ExampleDesigns/KiCad_CapMounting/README.md)
  has one 0402 capacitor mounted five ways. The inductance of each, from a field
  solver, is printed on the board, and its README shows which lines of FYPA's
  tooltip to add up. FYPA is within 4 % on four of them and 5 % low on
  the fifth, and puts all five in the right order.
- **Run the validation cases on your own machine.** From a command prompt in
  FYPA's folder:

  ```sh
  FYPA.exe validate --output validation-tables.md
  ```

  (or `uv run FYPA.py validate` from a source checkout). It solves small
  boards with known answers - current density on seven shapes, current in
  vias that share unequally, voltage on shapes with published answers -
  at two mesh sizes, then gives every other feature one check at the
  default mesh (regulators, series parts and diodes, remote sense, the
  electro-thermal model, scenarios, worst case and copper sensitivity). It
  writes the tables and ends with a line such as
  `161 checks, 0 outside their pass mark`. The scenario checks solve the
  Sandbox board, so keep the `ExampleDesigns` folder beside `FYPA.exe`:
  without it the last line reads `NOT RUN: Scenario scaling (4 checks)`.
- **On your own board.** Every design report carries a *Solve self-check*
  in its appendix: current and power must balance on any board, and FYPA
  checks that they do after every solve that meshes (a re-solve that only
  changes values is skipped unless you choose *Every solve* in Settings →
  Solver). To see whether the mesh is fine
  enough, solve again at **Accurate** quality and compare, or from a
  source checkout run `uv run python tools/mesh_sensitivity.py
  path/to/Board.PrjPcb`, which does it for you and prints how far each
  result moved.
- **What has been checked, how well, and what has not:**
  [Validation](../validation.md), including the accuracy to expect at the
  default mesh, on a manufactured board, and the known limits.

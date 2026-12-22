# 9. Scenarios

A scenario lets you try a change without losing the base result. Every
scenario inherits the base design and stores just its own edits. The
**Scenarios** tab compares the same node across the base and every run.
**Compare on Board** shows one scenario alongside the base with a draggable
divider.

### Moving from What If

Existing projects keep their scenarios and saved results. These are the
controls to use in the new layout.

| Previous action | Where to find it |
| --- | --- |
| Open the panel with **W** | Use **W** on Board or Topology. Open **Scenarios** for the full comparison. |
| Edit a trial | Select its name in **Properties → Editing**. The panel also keeps **Edit…** and **Save and Run**. |
| View the difference | Choose **Change from design**. The map now uses the scenario mesh. Other tabs follow the scenario. |
| Check an older result | Choose **Show previous run** on an **Out of date** row. Rerun before using it for a design decision. |
| Add or move vias | Use **Punch vias…**. The panel keeps the grid, clearance, undo, redo and placement export. |
| Try suggested vias | Select **Add via** fixes and choose **Try as scenario**. |
| Keep a change | Choose **Make this the base…**. Added vias still need to be placed in the CAD layout. |

The new **Compare node** table and **Swipe** view work alongside the
per-pin comparison and CSV export. AC impedance **Cases** remain separate.

### Typical uses

- **Cost-down:** would 1 oz inner layers (instead of 2 oz) still meet every
  load's minimum voltage?
- **Margin:** how much does 2 oz outer copper buy on the worst rail?
- **Environment:** what happens in a 70 °C enclosure, or with the
  electro-thermal model switched on?
- **Fabrication:** what if the fab plates vias to IPC Class 2 instead of
  Class 3, or the vias are filled with conductive paste?
- **More vias:** would six more stitching vias next to the regulator fix
  the worst load? (See 9.3, Punching vias.)

## 9.1 Choosing a design

Open **Scenarios** in the Results group. The first row is **Base design**.
Select a row to change which design you are editing and viewing. The design
selector in the menu bar also works without leaving your current tab.
Click **×** there to return to the base.

On Board or Topology, press **W** or click **Scenarios** to open the
resizable side panel. **Overview** takes you back to the full comparison.
Entering the board editor returns to the base and closes the panel.

## 9.2 Making a scenario

1. Click **New scenario…** here or beside **Editing** on Properties. Enter a
   name. New scenarios always start from the base. To keep changes from
   another run, select that row and click **Duplicate…**.
2. On **Properties**, edit the inputs for the selected scenario. A blank
   field inherits its value from the base. For example, try changing the
   top copper from 35 to 70 µm and leave the other layers blank.
3. Click the change count to see **Changes from base**. Click a row to find
   the control. **↺** restores the base value. **Reset all** removes all
   overrides and added vias in that scenario.
4. Press **Run Scenario** or **F5**. FYPA runs the base first if needed.
   The progress dialog offers **Cancel**. Save the project to keep your work.

The available inputs include the following.

- **Physics and vias** include board temperature, copper resistivity and its
  temperature coefficient, plating thickness for through, blind, buried and
  micro vias, via fill mode and fill resistivity, the coupled
  electro-thermal solve, its heat transfer coefficient and heat spreading.
- **Stackup** includes each copper layer's thickness in µm, with ½ / 1 / 1½ / 2 /
  3 oz quick picks (and **Set every layer to…**), and its resistivity.

A scenario is solved with the same design, the same directives and the same
mesh settings as the base, so the comparison reflects only your change.
Load currents, source voltages and copper shapes can't be changed in a
scenario. Vias can be added - see 9.3.

A thickness-only change can reuse the board outlines. FYPA recalculates
the sheet conductance from the edited stackup and runs the electrical
solve again. Vias that punch new holes require new geometry. A Draft
base produces an approximate comparison. Solve the base in Accurate and
rerun the scenario before relying on a marginal result.

The side panel’s **Edit…** dialog also has **Save** and **Save and Run**.
You can keep an empty scenario for adding vias later. To run a scenario,
change at least one input or add a via.

## 9.3 Punching vias

On Fixes, select one or more **Add via** fixes and choose **Try as scenario**.
FYPA places the vias, records the estimate in Notes and runs the scenario.

**Punch vias** in the panel adds vias to the selected scenario by clicking
the Board. It works in 2D on the base view: pressing it switches to both.

- **Click** on copper to add one via on that copper's net.
- **Drag** a box to add a grid of vias at the **Pitch** set beside the
  button, all on the net under the corner you started the drag from.
- **Drag a via you added** to move it, the same way as a SOURCE or SINK
  marker in Edit Mode. This works whenever the panel shows the scenario on
  the 2D Board's base view, whether or not **Punch vias** is on. It keeps
  its net, size and span, follows the cursor while the spot passes the
  rules below, and stops at the last spot that did. Moving a via clears
  the scenario's old result, so it shows **not run** until you run it again.
- **Click a via you added** while **Punch vias** is on to remove it; with
  it off, a click picks the via out in the list. **Shift-drag** a box to
  remove every added via inside it. **Clear (n)** removes them all.
- **Esc**, the button again, switching to 3D or to another view stops it.

**Undo** / **Redo** (or **Ctrl+Z** / **Ctrl+Y** while the panel is open,
outside Edit Mode) step back through the scenario's via changes: a click,
a whole grid, a move, a box removal or **Clear** is one step each. Undoing
a change made after a run brings that run's result back, as long as the
scenario hasn't been run again or had its clearance changed since.

The **list** under the panel buttons shows each added via: its net, X / Y,
size and span, and after a run its current. Click a row to zoom to the via
on the Board. Double-click X or Y to type an exact position; a position
that breaks the placement rules is refused, with the reason in a toast.

**Export** copies the list to the clipboard (paste it into a spreadsheet)
or saves it as CSV, with each via's net, X / Y in mm and mil, drill, pad,
start and end layer, kind and fill. X / Y are the coordinates Altium shows,
measured from the board origin, so the vias can be placed at exactly those
spots in the layout.

**Via** picks what is punched:

- **Nearest on net (auto)**, the default: each new via copies the drill,
  pad, layer span and fill (IPC-4761 type and material) of the nearest via
  already on that net. If the net
  has no vias it copies the board's most common via, and on a board with no
  vias it is a 0.3 / 0.6 mm through via.
- **One of the board's via types**, listed by drill / pad size with their
  kind, fill and how many the board has, most used first, for example
  `0.3 / 0.6 mm through (1234)` or `0.1 / 0.25 mm micro (56)`. A filled
  and an unfilled via of the same size are listed as two types, because a
  conductive fill lowers the via's resistance in the solve.

A type that doesn't run through every layer (blind, buried or micro) shows
a **Span** choice beside it: the layer pairs the board uses that type
between, such as `Top → L2` or `L7 → Bottom`. Only spans the board already
uses are offered; drill, pad and span can't be edited.

The line under the choice says exactly what the next via will be, the
toast after each click repeats it, and hovering an added via shows its
net, size and span.

A via may go through another net's pour or internal plane, such as a
ground plane poured across the whole board. The scenario does what the
layout tool does when it repours: every pour and plane of another net that
the via passes through gets a clearance hole around it. So a row of power
vias through a ground pour helps the power rail and perforates the ground,
and the comparison shows both.

**Clearance** sets the gap between an added via's pad and the copper
around it, so the hole is the pad diameter plus twice the clearance. It
starts at the board's PlaneClearance rule (20 mil when the board has
none), and each scenario keeps its own value. **Board rule** goes back to
the rule. Changing it clears the scenario's old result. On an internal
plane the hole is never smaller than the board's rule, because the plane
already cuts that much.

A via is refused, with the reason in a toast, when:

- its net has copper on fewer than two of the layers it spans, so it would
  carry no current;
- its pad would touch another net's tracks, pads, fills or regions that
  aren't part of a pour, which would be a short a repour can't clear;
- it would overlap another net's via or through-hole pad, or sit inside a
  via already on its net.

On a Gerber import nothing records which copper is a pour, so every
filled area counts as pour; tracks and pads still refuse.

With the panel open, added vias have orange pads and a clearance ring.
**Punch vias** from the base creates a new scenario automatically. After
the run the Vias tab highlights the added vias. Tick **Added by the scenario
only** to filter to those rows. These vias exist only in FYPA. To include
them in the base, place them in the layout tool and re-import the board.

## 9.4 Running and viewing

Choose a solved scenario in the table. **Show on Board** opens that run
alone. **Compare on Board** opens **Swipe** in 2D. Both views keep the
scenario active on other tabs, including Nodes and Vias. Until a scenario
has a current result, Board shows copper and the result tabs prompt for a run.

With a comparable scenario active, open the mode menu on Board. Each row
offers three ways to view a field. Click the name for the scenario alone,
the split rectangles under **Swipe** for a movable divider, or **Δ** under
**Change** for the signed difference from the reference. The highlighted
cell shows the current choice. Its comparison icon also appears beside the
field name when the menu is closed.

**Compare against** at the bottom of the menu starts at **Base design**.
Choose another solved scenario to use it as the Board reference. Switching
fields or leaving the comparison keeps that choice. With two scenarios,
**Swap** in the Board banner exchanges their roles. It changes the active
scenario on all tabs and keeps the divider position. Selecting **Base design**
in the title bar clears the choice. The Scenarios table and reports still
measure changes against the project base.

Voltage, Voltage Drop, Current Density and Power Density support both
comparisons. Temperature needs thermal results in both runs. Via Current
and Copper are single views. Hover over a dimmed icon to see why it is
unavailable.

### Swipe

- The reference is on the left and the active scenario on the right. Drag the divider
  to reveal either result. They share layers, rails, pan, zoom and colour
  scale. Each side uses its own mesh.
- Hover over copper to read both values at the cursor. The change is the
  active scenario value minus the reference value. A missing sample or a different
  layer or net under the cursor gives no change reading.
- Double-click the grip to centre it. With the grip focused, Left and Right
  move it by 1%, or 10% with Shift. Home shows the whole scenario and End
  shows the whole reference.
- Click another field's **Swipe** icon to keep the divider in place while
  changing fields. Swipe uses 2D. Switching to 3D leaves Swipe.

### Change from design

Click **Δ** beside a Board field. The banner shows the subtraction order.
The map shows the signed change on the scenario mesh. Where the meshes
differ, FYPA interpolates the reference field, using the nearest vertex outside
its mesh. Blue means better, red means worse and white means no change.
A positive change in Voltage Drop means the signed drop is closer to zero.

When every change goes the same way, such as a hotter board, which can only
lower voltages, the colour key runs from the largest change to 0 using only
that half of the palette (for example −36 → 0 mV, red to white). When the
change goes both ways, the key is symmetric around 0. Opposite-sign changes
smaller than 1 % of the largest are treated as solver noise and drawn white.

Each run uses its own source reference. The comparison leaves out current
arrows, series bars and unsolved copper stubs. Choose an ordinary field to inspect these overlays
or Via Current for a single run. Circuit editing and design reports use
the base. Saving the project keeps the selected scenario on screen.

## 9.5 Reading the comparison

The upper table in Scenarios shows **Worst cases** across all runs by
default. Choose **Compare node** to track one pin. The drop, change in
drop, margin and voltage then refer to that pin. Use Global Focus to
restrict the comparison to a rail. Board-wide values are omitted while
a rail is in focus.

The headline table compares the selected scenario with the base.

- **Worst sink drop**: the largest drop at any load pin.
- **Worst margin to min V**: the closest any load comes to its `PDN_MIN_V`
  (negative means it fails).
- **Min-V failures**: the number of load pins below their `PDN_MIN_V`.
- **Copper I²R loss**: total power dissipated in the copper.
- **Max temperature rise**: shown only when the electro-thermal model ran.

The **Rail** column says which rail each headline is about: the rail where
the scenario's worst case sits, with the base's in brackets when the worst
case has moved to another rail (hover for the exact pin), every rail with
a failure, or *All rails* for the copper loss and temperature. Each Δ is
marked **▲ better** or **▼ worse**.

The node table below lists every directive pin by the chosen measure
(**Drop**, **Voltage**, **Margin to min V**, **|J| at pin** or **Power
density**), worst change first. **Changed only** hides pins that didn't
move. For *Voltage*, a rise counts as better on a supply pin and worse on a
return (N) pin.

**Export table** copies the node comparison or saves a CSV. The separate
via export keeps the placement coordinates and drill information.
In **Reports → Generate Report…**, tick **Include the scenarios** for a
whole-board comparison in the [design report](08-design-report.md).

## 9.6 Managing scenarios

Use **Rename…**, **Duplicate…** or **Delete** on the active row. Editing
inputs invalidates the previous result. A run against an older base shows
**Out of date**. Choose **Show previous run** to inspect the saved result
and compare it with the last solved base. The warning stays visible.
Rerun it to include it in the current comparison across all scenarios.

**Make this the base…** copies a scenario’s changes into **Base properties**.
A current result becomes the new base result immediately. Otherwise FYPA
solves the design with the new inputs. Save a copy first to keep the old
base. Scenarios with added vias cannot replace the base.

## 9.7 Saving

Scenarios are saved in the project file (`.fypa`). Their results are copied
into a `<project>_whatifs` folder beside it, so the project folder stays
portable. Before the project is first saved, results are kept in the
project's cache folder.

Projects created with the former What If panel open here, including saved
results. The project key and sidecar folder name are unchanged. Keep the
folder beside the project when moving it.

# 2. Sources and sinks in the FYPA editor

The FYPA viewer has an **editor mode** that lets you place sources and
sinks directly on the board, without modifying the Altium schematic. This
is useful for:

- Running "what-if" current or voltage sweeps without round-tripping
  through Altium.
- Annotating a board whose schematic you do not want (or are not allowed)
  to modify.
- Overriding a single schematic `PDN_*` directive for one analysis,
  while leaving the original in place on disk.

Editor edits are saved automatically in a small setup file beside the
board (`<Board>.fypa-setup.json`, see [2.9](#29-the-setup-file-beside-the-board))
and, when you save a project, in its `.fypa` file. The Altium source
files are never written to.

> Read [Section 1](01-sources-and-sinks.md) first if you have not. The
> underlying concepts - sources, sinks, P / N nets, single-net vs two-net
> - are the same. Only the entry method differs.

## 2.1 Schematic or editor - which to use

Both methods produce identical solver inputs. Choose by intent:

| You want…                                                         | Use this   |
|-------------------------------------------------------------------|------------|
| The PDN to be part of the design intent, versioned with the project | Schematic  |
| The same annotations to apply on every future build of this board | Schematic  |
| Quick "what-if" sweeps without touching the schematic             | Editor     |
| To annotate someone else's board (read-only schematic)            | Editor     |
| To override one schematic directive for a single analysis         | Editor (unlock - see 2.5) |

The two can also be mixed: a board can carry schematic `PDN_*` on most
parts and editor directives on a few extras, and the solver will treat
them identically.

## 2.2 Entering editor mode

Open the project in the viewer as usual (see Section 1.6 for the launch
command), then either:

- Click the **edit-mode toggle** button at the top-left of the
  viewport (a pencil square; hover it to see **Edit Mode**), **or**
- Press the **`E`** hotkey.

![Editor toggle button in the top-left of the viewport](screenshots/02-editor-toggle.png)

These things change when editor mode is active:

1. The viewport background dims slightly, and copper not connected to
   the current selection is shown faded - so the rail you are about to
   touch is the visible one.
2. Two extra buttons appear next to the toggle: a red up-triangle
   (**SOURCE**) and a blue down-triangle (**SINK**). These are the free
   marker buttons, covered in 2.4.
3. **Auto setup…** (yellow sparkle) appears under them, as on the
   Topology tab. Like the Edit and Scenarios buttons in viewer mode it is
   an icon-only square; rest the mouse on it for a moment and it widens
   to show its name, shrinking back when the mouse leaves. (To set up
   sources and sinks as a table, use the
   [Sources & Sinks tab](05-viewer-tour.md#53-the-sources--sinks-tab).) The Scenarios button is
   hidden until you leave editor mode.
4. The **PDN Editor** panel slides in on the right-hand side.
5. Left-drag on empty board sweeps a selection box, for editing several
   sinks in one go - see 2.6.

Press `E` again - or click the toggle off - to leave editor mode. Any
edits you applied remain in the project; only the transient selection
is cleared.

## 2.3 Attaching a source or sink to a component

This is the most common path: pick a real PCB component, choose its
role, and fill in the form.

**Step 1 - Click the component on the board.**

In editor mode, single-click the component's footprint in the viewport.
The form on the right populates with the component designator at the
top.

![Component selected, form populated](screenshots/02-component-selected.png)

> If the component already carries `PDN_*` parameters from the
> schematic, the form opens in read-only mode with an **🔓 Unlock to
> edit** button instead. Jump to 2.5 for that flow.

**Step 2 - Pick the role.**

The **PDN role** dropdown offers `SOURCE`, `SINK`, `SERIES` and
`REGULATOR`. The last two are only available when a component is
selected: a series element bridges two of its pins, and a regulator has
an input and an output pin.

A **REGULATOR** asks for its output voltage, its **OUT net**, its **IN
net** and one **GND net** shared by input and output, plus the type:
`LDO` (input current equals output current) or `SMPS` (input current is
Vout·Iout / (Vin·η)). For an SMPS give the efficiency in percent and,
optionally, the topology. Its gain is worked out from the voltage of
whatever drives the IN net when you re-solve, as for a schematic
`PDN_REGULATOR_TYPE=SMPS` regulator, including adaptive gain.

A converter with several outputs (+5 V in, +15 V and -15 V out) is one
REGULATOR row per output on the same part: add a row, pick the output
net, then the part. The rows become the part's channels (`U1#1`,
`U1#2`). A **negative output** is entered as it is: the -15 V net as the
OUT net, GND as the GND net and `-15` as the output voltage. Loads on
that rail take their current as a positive value, as on any rail; the
solve turns it round, because on a negative rail the current flows out
of GND, through the load, into the -15 V copper. Leave the topology
empty for an inverting converter - `INVERTER` is the motor / bridge
driver model, whose input current ignores the input voltage. Voltage
limits are **sizes** (distance from 0 V) on every rail: a -15 V load that
needs at least 14.5 V gets a min of `14.5`, and a regulator fed from
-18 V gets its input min / max the same way. The report, the Nodes table
and the Topology gauges check a negative rail in sizes and show its real,
negative voltages.

A **multi-phase** switcher is one REGULATOR row with its phases listed in
**Phase stages** and **Phase inductors** (shown for a Switcher, in the
Sources & Sinks table and the Board form): each phase's power stage - a
DrMOS, or the controller itself when its FETs are integrated - and its
inductor, in the same order, e.g. `U10, U11, U12` and `L10, L11, L12`.
Each stage's pins on the IN net draw that phase's input current and its
pins on the GND net carry the returns; each inductor's pins on the OUT net
deliver that phase's output. With **discrete FETs** there is no single
part on both IN and GND, so list each phase's high-side FET in **Phase
stages** and its low-side FET in **Phase low-side FETs**: the high-side
FET's pins on IN draw the phase's input, the low-side FET's pins on GND
carry its returns. Leave **Phase low-side FETs** empty for DrMOS stages or
a controller with integrated FETs. The phases share the output current
equally -
what the controller's current balancing does - under the one output
voltage, held at the first inductor (or at the remote-sense point). The
row's own part is the controller; if it has no pin on the output net, pick
the first phase's inductor as the row's part instead. Leave both fields
empty for a single-phase regulator. Do not add one REGULATOR row per phase:
several supplies holding one voltage at one point have no solution, and
the solve refuses them.

**Step 3 - Enter the value.**

The value field's label changes with the role:

| Role     | Field label       | Example   |
|----------|-------------------|-----------|
| `SOURCE` | Voltage (V)       | `5`       |
| `SINK`   | Current (A)       | `0.5`     |
| `SERIES` | Resistance (Ω)    | `0.01`    |
| `REGULATOR` | Output (V)     | `1.8`     |

Values are plain numbers in SI units - no suffixes (`mA`, `kΩ`) here, in
contrast to the schematic parameters. Use `0.5` for 500 mA, `0.01` for
10 mΩ.

**Step 4 - Choose the current model.**

Two radio buttons control how the directive closes its current loop:

- **Single net (point-to-point)** - the directive's return is an
  ideal 0 V node, so the solve reports only the IR drop on the chosen
  net. Use this when there is no real return reference on the board
  (e.g. tracing power on a single rail to a high-side switch).
- **Two nets (full current-path loop)** - current flows through real
  copper on both the supply net and the return net. Use this for a
  normal supply-rail analysis.

A single-net sink's current flows into the ideal 0 V node, and only a
single-net source on the same rail (or one joined to it through series
parts) can take it back. On a rail supplied through return copper - an
Altium connector or regulator returning to GND - a single-net sink has
no way back: **Apply** refuses it and asks for its N net. A free marker
dropped on such a rail starts in two-net mode with the rail's return net
(usually GND) already picked.

`SERIES` always bridges two real nets, so its model is locked to
two-net.

**Step 5 - Pick the net(s).**

- In two-net mode, both **P net** and **N net** dropdowns are shown.
  P net lists the nets this component is connected to (when bound to a
  component) or every net on the board (free marker). For `SOURCE` and
  `SINK`, N net lists every net on the board, since the return can sit
  on another part (**N DES**). For `SERIES`, N net lists only the
  component's own pin nets and defaults to the one that isn't the P
  net.
- In single-net mode, the second dropdown is hidden and the remaining
  one is just labelled **Net**.

Under each net of a component (**Pins** / **P pins**, **N pins**, and a
regulator's **OUT pins**, **GND pins** and **IN pins**) is a pin list,
the same one the Sources & Sinks tab uses. **All of its pins on NET (n)** is ticked
to start with: the directive uses every pad of the part on that net,
including pads a later pinout change adds. Untick it to see the part's
pads on the net (pad number and, when the design is loaded, pin name),
all ticked, and untick the ones the current shouldn't use - the
`PDN_*_PINS` equivalent. A directive you set up earlier opens with its
own pins ticked. Picking a different net starts that list at **All**
again. When **P DES** / **N DES** name other parts, the list shows those
parts' pads instead (each labelled with the parts that have that pad
number), since the pins filter applies to them. **Apply** refuses a
list with nothing ticked. Free markers have no pads, so they have no pin
lists.

**Step 6 - (SINK only) Optional Min V.**

If the role is `SINK`, a **Min V (V)** field appears. This is the
editor-mode equivalent of the schematic `PDN_MIN_V` parameter - the
minimum acceptable rail voltage at this sink's P pins. Leave it blank
to skip the check; fill it in to have the Nodes table flag any pin
below this voltage in red after the solve. **Max V (V)** below it is the
`PDN_MAX_V` equivalent - the most the pins may see, checked with the
rail lightly loaded.

**Step 6b - (SOURCE / REGULATOR) Optional output range.**

**Output range** says how far the output can sit from the voltage you
entered. *None* is the default. *Tolerance* shows one field taking `5%`,
`50mV` or `+3/-5%`; *Min / max* shows **Output min (V)** and **Output
max (V)** instead. The solve still runs at the nominal voltage; loads
are then checked at the nominal and at both ends of the range - see
[Source tolerance](01-sources-and-sinks.md#optional-source-tolerance---pdn_v_tol-or-pdn_v_min--pdn_v_max).

A `REGULATOR` also gets **Dropout (V)**, **IN min (V)** and **IN max
(V)**: the input headroom it needs above its output and its absolute
input range, checked against the solved input voltage - see
[Input headroom](04-regulators.md#input-headroom-pdn_dropout-pdn_vin_min-pdn_vin_max).
All of these are optional.

**Step 6c - (SOURCE / REGULATOR) Optional remote sense.**

**Sense DES** names the part(s) whose pads on the P net (a regulator's
OUT net) are where the supply holds its voltage - usually the load, or
the top resistor of an FB divider tapped at the far end of the rail.
Leave it blank to sense locally, at the supply's own pins. Once it names
a part, **Sense pins** lists that part's pads on the net, with the same
**All** box as the other pin lists; untick it to sense at particular
pins only (the `PDN_SENSE_PINS` equivalent). **Sense N DES** (**Sense
GND DES** on a regulator) and **Sense N pins** do the same for the
return, in two-net mode only - an ideal return has no copper to sense.
The supply's own pins then rise by whatever the copper drops on the way
to the sense point; see
[Remote sense](01-sources-and-sinks.md#remote-sense-pdn_sense_des).
A sense part that isn't on the net, or a sense pin it doesn't have,
skips the directive at Solve with a warning, as in the schematic.
Free markers always sense locally.

**Step 7 - Click Apply.**

The status line at the bottom of the form turns green: *Applied - press
Run to update the results.* A marker appears on the viewport showing the new
directive, the connected copper is highlighted, and the project is
marked dirty.

To delete the directive again, select the same component and click
**Remove**.

## 2.4 Dropping a free marker on copper

When the rail you want to load has no convenient component to anchor to
(a test pad, mid-track point, a stub of copper), drop a **free marker**
instead. A free marker is a SOURCE or SINK that lives at a specific
(x, y) point on a specific layer, not attached to any component.

**Step 1 - Click the red triangle (SOURCE) or blue triangle (SINK)
button.**

The button highlights to show it is armed, and the viewport cursor
carries a small red (SOURCE) or blue (SINK) triangle beside its tip for
as long as it stays armed. A short notice at the bottom of the window reminds you:
*Click copper to drop a free source / sink.* Click the button again, or
press **Esc**, to cancel.

![Free marker buttons in the toolbar](screenshots/02-free-marker-buttons.png)

**Step 2 - Click any copper area in the viewport.**

A marker is placed at the click point. The right-hand form populates
the same way as for a component selection. On a rail whose sources,
sinks and regulators all return through copper (an Altium design
supplied from a connector or regulator to GND), the marker starts in
two-net mode with that return net as its N net, so its current closes
through the same copper; otherwise it starts single-net.

**Step 3 - Fill in the form and Apply.**

The flow is identical to 2.3, with these differences:

- **A name** - a free marker has no designator, so it gets an automatic
  name when you drop it: `SRC1`, `SRC2` ... for sources, `SNK1` ... for
  sinks. Type your own in the **Name** box at the top of the panel (for
  example `Bench PSU`) and **Apply**; clear the box to go back to the
  automatic name. The name is what the Topology tab, the Sources & Sinks tab, the
  Board hover and the design report call the marker. An automatic name
  follows the role: switch `SRC3` to a sink and it becomes the next free
  `SNK` number. Projects saved before markers had names number them in
  the order they were placed.
- **SERIES is not offered** - a free marker is a single point on one
  net, which cannot express a two-net bridge. Use a component for
  SERIES.
- A **location** sub-form appears at the top of the panel with the
  marker's layer (read-only) and editable X / Y boxes - you can also
  drag the marker on the board with the mouse, and undo / redo the
  most recent moves with the buttons there.

> A free marker can be moved later but not changed to a different
> layer. To re-place it on another layer, **Remove** it and drop a new
> one.

## 2.5 Overriding a schematic directive

Selecting a component that already has `PDN_*` parameters from the
schematic opens the form in read-only mode with a summary of the
schematic values and an **🔓 Unlock to edit** button. You can select
the component either by clicking its footprint or by clicking the
SOURCE / SINK marker the schematic directive draws on the board - the
marker is the easier target, and it works even when the footprint sits
on a side whose copper is hidden.

![Read-only schematic info with unlock button](screenshots/02-unlock.png)

Clicking **Unlock** swaps the read-only view for the editable form,
pre-populated from the schematic values. From here it behaves like a
fresh editor directive - change whatever you need, click **Apply**,
then **Run**.

A status line in the form turns orange while unlocked: *Unlocked -
Apply replaces the schematic directive on the next solve.* After
Apply it changes to: *Overrides the schematic directive.*

> The schematic file on disk is **never modified**. The override lives
> only in the `.fypa` project file. To revert to the schematic value,
> select the component and click **Remove** - the schematic directive
> takes over again on the next solve.

### Series elements

The green SERIES and grey BRIDGE squares are click targets
too: clicking either one selects its part, even when the Components
overlay is off. The form opens with a series block above the usual
fields:

- **Where the model came from** - the Altium schematic, an editor
  SERIES, an auto-SERIES low-value resistor, or an auto-bridged 0 Ω
  link / Net Tie (nets merged). FYPA's own models give the reason.
- **What the solve found** - current and its direction, drop (with its
  share of the rail's set voltage), and loss. For a chip resistor the
  loss is compared with the typical rating for its size (e.g. 63 mW for
  an 0402). Values go italic and are marked out of date after an edit,
  until you press Run.
- **A merged link** has no current or drop of its own, because its two
  nets were joined into one. The block says so.

Buttons, depending on the part: **Disable auto-SERIES**, **Make it an
editor SERIES** (pins the part so changing the auto-SERIES limit can't
drop it; a 0 Ω link asks for a resistance), **Re-enable auto-SERIES**,
**Show in Bridges tab**, and **Focus both nets**. A schematic SERIES
keeps its **🔓 Unlock to edit** button.

## 2.6 Editing several sinks at once

Setting the same current on twelve DDR loads one form at a time is the
kind of job that invites a typo. Editor mode borrows Altium's selection
convention so you can do the whole group in one Apply.

**Step 1 - Drag a box on empty viewport.**

Press the left button on bare board (not on a marker) and drag. A dashed
yellow rubber band follows the cursor. Release to select.

Which markers the box takes depends on the direction you drag it:

- **Drag upward** (start below where you finish): a marker joins the
  selection only when **every one of its pins is inside the box**. That
  matters for parts that glyph at several pads - a big connector clipped
  at one corner is not selected, so you never edit something you only
  half-caught.
- **Drag downward** (start above where you finish): every marker the box
  **touches** joins the selection - one pin glyph inside, or just clipped
  by the box's edge, is enough.

The box picks up **PDN markers only** - sources, sinks and series
elements. Copper and components with no PDN role are ignored on purpose:
the board is wall-to-wall copper and passives, so counting them would
make every drag a mixed bag.

> The marquee is 2D only. In the 3D view a swept box would not mean what
> it looks like, so left-drag stays inert there.

**Step 2 - Adjust the selection if you need to.**

| Gesture              | Effect                                  |
|----------------------|-----------------------------------------|
| Drag                 | Replace the selection                   |
| **Shift**+drag       | Add the markers the box takes           |
| **Ctrl**+drag        | Remove the markers the box takes        |
| **Shift**+click      | Add one marker                          |
| **Ctrl**+click       | Toggle one marker out                   |
| Plain click          | Back to a single selection              |

Every selected marker gets a yellow box in the viewport, and each
selected component gets one round its footprint, so you can see exactly
what an Apply would write to before you press it. Copper stays lit for
the union of every selected sink's nets.

**Step 3 - Read the form.**

With two or more markers selected, and **every one of them a SINK**, the
panel shows the same form a single sink gives, headed `4 SINKs selected`
with the designators listed below it:

- A row the sinks **agree** on shows that shared value.
- A row they **disagree** on shows **`*`**. For the current-model radios
  that means neither button is checked.
- A row every sink leaves unset (typically Min V) shows **blank**, not
  `*` - blank is agreement.

Four rows are editable together: **Current (A)**, **Min V (V)**, the
current model, and **P net** / **N net**. The per-part fields - Pins, N
pins, P DES, N DES - are deliberately absent: pushing one pad list
across several different footprints is never what you mean. Role is
shown but not offered, because re-pointing a batch of sinks at SOURCE
would silently reinterpret every Current as a Voltage.

**Step 4 - Edit the rows you care about and Apply.**

**Apply writes only the rows you touched.** A row still showing `*` - or
a shared value you did not retype - is left exactly as it is on every
sink. So you can set one common current across a group whose Min V
limits all differ, without flattening those limits.

> **Current is per sink, not shared between them.** Applying 2 A to four
> sinks adds 8 A of load to the rail, not 2 A split four ways.

To **clear** Min V across the group, empty the field and Apply - an
edited-but-empty Min V writes "no check" to all of them. To leave it
alone, do not touch it.

Two things Apply refuses rather than half-doing:

- A non-numeric Current or Min V - nothing is written.
- Switching to **Two nets** when some selected sink would end up with no
  N net. The whole batch rolls back and the status line names the
  offenders, rather than leaving half the selection unsolvable. Set N
  net in the same Apply, or choose Single net.

Sinks whose values still come from the Altium schematic can be selected
too. The panel warns you how many, and Apply unlocks them in the same
step - each override is seeded from its own schematic values, so rows
you did not touch keep what the schematic said for that part. The
schematic file is never modified.

**Step 5 - One undo step.**

A batch Apply or Remove is a **single** entry on the undo stack:
`Ctrl+Z` puts all of them back at once, and `Ctrl+Shift+Z` / `Ctrl+Y`
redoes the batch. The panel carries **↶ Undo** / **↷ Redo** buttons too.

**Remove** deletes every selected sink's editor directive, after a
confirmation that names the count. Sinks that only exist in the
schematic have nothing to delete and are left alone (the confirmation
says how many). `Delete` / `Backspace` does the same thing.

### When the selection is not all sinks

If the box catches anything other than sinks - a source, a series
element, or a mix - the panel shows just:

> **Multiple objects selected**

with a count and a role tally, and **no controls at all**. There is no
one set of properties that applies across different roles, so offering
a form would only invite a wrong edit. Drag a box round sinks alone, or
click a single object to edit it.

## 2.7 Re-solving and saving

Editor edits do not run the solver themselves - they queue up changes
that the **Run** button then applies.

**Run.** The green **Run** button sits at the right-hand end of
the tab row, in the same place on every tab. It lights up whenever there
are unsolved edits and is greyed out while the result is up to date (its
tooltip says why). Click it, press `F5`, or choose **File > Run** to
re-run the solver with the current editor directives applied. While the
result is up to date a plain click does nothing and **File > Run** and
`F5` are off, but **Ctrl+click** on the button solves again anyway, in
case a change went unnoticed.

Run also goes grey when FYPA's own checks find nothing it could solve:
no rail with both a supply and a load (a regulator whose input nothing
supplies, say), or a Sources & Sinks row with an error. Its tooltip lists
the reasons, a plain click shows them on a notification, and the
**Design issues** panel lists them as **Nothing to solve**. **Ctrl+click**
runs the solver anyway; if it can't run, its message gives the reasons
first, then the setup rows it left out.

A window opened from a saved result loads the design behind it in the
background, with a progress notification, so these checks work without a
click. Pressing Run before that load is done waits for it. The solve reuses
the cached design extraction (geometry, net lookup, mesh) so it is
significantly faster than a cold load - typically a few seconds rather
than the tens of seconds of the first launch.

![Run button visible after an edit](screenshots/02-resolve-button.png)

**Save.** Editor edits and the new solution are not written to
disk until you save. Press **`Ctrl+S`** to bring up the save dialog:

- **Project only** (`S`) - writes the `.fypa` file with your editor
  directives.
- **Project + solution** (`A`) - also writes the latest solver run as
  a sibling pickle, so reopening the project will skip the re-solve.

The first time you save, a file picker asks where to put the `.fypa`.
On subsequent saves it overwrites the existing file silently. *File >
Save Project As…* writes to a new location.

> Closing the viewer with unsaved edits prompts before discarding
> them. The Solve action itself does not save - you can solve as
> many times as you like during one session and only save when you
> are happy with the result.

## 2.8 The `.fypa` project file

The `.fypa` is a small human-readable JSON document. It contains:

- The path to the design it was derived from (an Altium `.PrjPcb` and
  `.PcbDoc`, the KiCad files or an Allegro `.brd`).
- Paths to the design-info and solution pickles (stored relative to
  the `.fypa` when they share its drive, so a project folder is
  portable).
- The list of editor directives - one entry per source / sink /
  series element you placed.
- Viewer settings (current layer, rail, display mode, overlay
  colours).

Opening a `.fypa` from *File > Open Design…* (or by passing it
on the command line in place of a `.PrjPcb`) restores the viewer
exactly as you left it, including all editor edits and - if you saved
"Project + solution" - the most recent solved result, without
re-running the FEM.

> The pickles are referenced, not embedded. If you move a `.fypa` to
> a different machine, copy the sibling `_solve.pkl` and the cached
> `design-info.pkl` (in `%LOCALAPPDATA%\FYPA\cache`, or `.cache/` when run
> from source, in a folder named after the project) along with it. The Altium source files only need to be
> present if you intend to **re-solve** on the new machine; pure
> viewing works from the pickles alone.

## 2.9 The setup file beside the board

Every source, sink, regulator and series element you set up in FYPA -
on the board, with Auto setup or on the Sources & Sinks tab - is also saved
automatically to `<Board>.fypa-setup.json`, next to the `.PcbDoc`. There
is nothing to press: the file is rewritten a moment after each change,
and deleted again if you remove everything. A board imported without its
`.PrjPcb` saves to `<Board>.board-only.fypa-setup.json` instead, so a
board-only setup and the project's setup never mix.

The next time that design is imported (*File > Open Design*,
or from the Recent list), FYPA reads the file back and checks every
entry against the design as it is now. Only an entry's *anchor* - which
part, pins and nets it sits on - is ever re-matched; its values
(current, voltage, limits) are never changed.

*Open Design (Clean)* (and
**Clean** in the Recent list) starts
without it: the file is renamed to `<Board>.fypa-setup.json.bak`,
replacing an older backup, and the design opens as if FYPA had never
seen it. To bring the old setup back, pick the `.bak` in *File > Import
Setup from Another Design…*.

**Applied without asking** - FYPA can show it is the same part:

- **Unchanged** - the same designator, pins and nets. A part that only
  moved is noted in a notice at the bottom of the window.
- **Re-annotated** - the designator changed, but the part's Altium
  unique id (its schematic link, else its PCB id) is now on the new
  designator; or, for parts without ids, exactly one part with the same
  footprint, value and side sits where it was, on the same nets. The
  entry follows it, and a notice lists each `U12 → U14`.

A restored sink with an ideal return on a rail supplied through return
copper (see Step 4 in 2.3) is restored but left out of the solve, and the
notice lists it with the ground net to give it.

**Dropped** - the part now has `PDN_*` parameters in the schematic. The
schematic takes precedence for anything it defines, so the FYPA entry is
removed. (An entry made with *Unlock to edit*, which overrides the
schematic deliberately, is kept.)

**Held for review** - anything less certain is not applied. The
*Review the saved setup* dialog opens with one row per entry:

| Status | Meaning | Suggested |
|---|---|---|
| Net changed | The same part, but a net the entry uses was renamed (read from the pins it used) | Move to that part on the new net |
| Likely match | The part is gone and one other part fits clearly - same footprint, value, pin nets, nearby | Move to that part |
| Several matches | More than one part fits about equally well | Keep held - pick one yourself |
| Not found | Nothing on the board fits | Keep held |

For each row choose **Move to** a suggested part, **Choose another
part…** (FYPA checks it has the pins and nets the entry needs), **Keep
held**, or **Remove from the setup**. ⌖ shows the part on the Board.
Nothing changes until **Apply**; **Decide later** keeps every entry held,
and *Design > Review saved setup…* opens the dialog again. A held entry
stays in the file and is tried again on every import, so it comes back
by itself if the part does.

Pressing **Run** while entries are still held asks first: review
them, or solve without them. A solve that ran without them says so in
the design report - a load left out makes the results look better than
they are.

### Importing a setup from another design

*File > Import Setup from Another Design…* (also linked from the *Set up
sources and sinks* chooser) copies a setup made on another board - or on
another copy or revision of this one - onto the design that is open. Pick
that design's `.fypa-setup.json`, its saved `.fypa`, or its `.PcbDoc` /
`.PrjPcb` (the setup file beside it is used).

Each entry is matched to a part here with the same rules as above. A copy
of the same project keeps its Altium unique ids, so parts are followed
even if they were re-annotated; entries from a `.fypa` carry no part
details and are matched by designator only. What matches is added; the
rest opens the review dialog, where the choice is a part or **Don't
import** - nothing from the other board is kept for later. Entries
placed on copper rather than on a part, and parts already set up the
same way here, are left out and listed. Imported entries are ordinary
setup edits: press **Run** to include them.

If the board's folder can't be written (a read-only checkout, a network
share), the file is kept in FYPA's per-user cache folder for that project
instead. Opening a saved `.fypa` uses the `.fypa`'s own setup and leaves
this file alone. Gerber imports have no setup file; save a `.fypa` to
keep their setup.

## 2.10 Troubleshooting

| Message or symptom                                                           | Likely cause                                                                 | Fix                                                                          |
|------------------------------------------------------------------------------|------------------------------------------------------------------------------|------------------------------------------------------------------------------|
| Run button never appears                                                    | No editor edits are pending, or none have been Applied yet.                  | Edits must be **Applied** (not just typed into the form) to mark the project dirty. |
| `Editor rail '+5V': single-net SINK(s) with no SOURCE - no current can flow` | A single-net sink was placed on a rail with no single-net source.            | Add a single-net SOURCE on the same rail, or switch the sink to two-net mode. |
| `A sink marker on rail '+5V' has an ideal return, but the rail is supplied through copper …` | A single-net sink on a rail whose supplies all return through copper (e.g. a saved setup from before this was checked). The sink is left out of the solve. | Switch the sink to two-net mode with the rail's return net (e.g. GND) as its N net, or give the rail a single-net SOURCE. |
| `Source J3 on rail 'VDDIO' has an ideal return (no ground net), but U1 … return through GND copper …` | A single-net SOURCE feeding a regulator, a sink or a shunt that returns through copper (GND). That current cannot get back to the source's ideal 0 V node, so the rail has no valid solution. The source and everything it feeds are left out. | Switch the source to two-net mode with GND as its N net. For a single-pin jack, put the N side on the matching GND jack (N part). |
| `R4: VDD_CON and VDD are already one net - they were joined by R8, R9 …` | Another 0 Ω link between the same two nets was auto-bridged. That merges the nets when the design loads, so the SERIES row would join a net to itself. | Give the links it names a resistance on the Bridges tab (this stops the merge), or delete the row. |
| Design issues shows **Solve unreliable**, or every voltage on a rail is huge (megavolts) and flat | The solve did not converge: usually a current loop that cannot close. | See the solver's worst-residual lines in the Messages tab, and check the setup for an ideal return paired with a GND return. |
| `P net '+5V' not found on the board; skipped`                                | The chosen net name does not exist in the current PCB extraction.            | Re-check the net name against the dropdown options - only nets present on the PCB are listed. |
| Form opens read-only with an Unlock button even though I want a fresh directive | The component already has a schematic `PDN_*` directive.                   | Click **Unlock** - see 2.5.                                                  |
| `SERIES` option missing from the role dropdown                                | A free marker is selected (SERIES is component-bound only).                  | Click the component instead, or pick a different role.                       |
| My drag box selected nothing                                                  | A marker counts only when *every* one of its pins is inside the box, and copper / roleless parts are never selected. | Draw the box wider so it fully encloses each marker you want. |
| Panel says *Multiple objects selected* with no controls                       | The box caught something other than sinks (a source, a series element, or a mix). | Drag a box round sinks alone, or click one object to edit it. |
| Left-drag does nothing in the 3D view                                         | The marquee is 2D only.                                                      | Switch to the 2D view to use it.                                             |
| Marker dropped on the wrong layer                                             | Free markers are placed on the currently active layer.                       | Select the marker and use the **Layer** drop-down in its Location block to move it to another layer carrying the same net at that spot. If the net only exists on one layer there, remove the marker, switch the active layer in the side panel, and drop a new one. |

## Next steps

The editor covers SOURCE, SINK, SERIES and REGULATOR directives. For
the schematic form of a regulator, and when to use a SOURCE instead,
see the [parameter reference](../parameter-reference.md#source-vs-regulator---when-to-use-which).

Once you have the PDN set up - schematic, editor, or a mix - the rest
of the workflow is reading and acting on the results in the viewer.
The viewer tour (layers, rails, display modes, the Nodes and Vias
tables, colour-scale clamping, hover probes) is covered in a later
section.

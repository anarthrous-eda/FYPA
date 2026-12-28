# 1. Sources and sinks - from Altium to FYPA

Before FYPA can solve your power-delivery network, it needs to know two
things about it:

- **Where the power enters the board** - the *source* (a connector,
  battery, regulator output, etc.).
- **Where the power is consumed** - the *sinks* (ICs, modules, LEDs,
  motors).

There are two ways to give FYPA this information:

- **In the Altium schematic** - add `PDN_*` parameters to the relevant
  components. The annotations live with the design and travel with the
  project files. This is the method covered in this section.
- **In the FYPA editor** - place sources and sinks directly on the board
  in the FYPA viewer, without touching the Altium schematic. The
  annotations are stored in a small `.fypa` project file beside the board.
  Covered in [Section 2 - Sources and sinks in the FYPA editor](02-sources-and-sinks-editor.md).

Use the schematic method when the PDN is a permanent part of the design
intent. Use the editor when you want to experiment, run quick "what-if"
sweeps, or annotate a board whose schematic you would rather not modify.

This section walks through annotating one source and one sink on a small
example, then importing the project into FYPA.

> **Using KiCad?** The same `PDN_*` parameters work as KiCad symbol fields;
> [Section 10](10-kicad-import.md) covers adding them and importing the
> design.

> **Using Allegro?** FYPA does not read the Allegro schematic, so set the
> sources and sinks up in FYPA instead; see
> [Section 13](13-allegro-import.md).

> **You will need:**
> - An Altium project (`.PrjPcb`) that compiles cleanly.
> - At least one component that supplies power to the board.
> - At least one component that consumes power from that supply.
> - FYPA installed (`python FYPA.py --help` should print a help screen).

## 1.1 The parameter shape

Every source or sink uses the same four parameters on one component:

| Parameter   | Purpose                                          | Example     |
|-------------|--------------------------------------------------|-------------|
| `PDN_ROLE`  | `SOURCE` or `SINK`                               | `SOURCE`    |
| `PDN_V` or `PDN_I` | Voltage (sources) or current (sinks)      | `5V` / `500mA` |
| `PDN_P_NET` | The positive / supply net name                   | `+5V`       |
| `PDN_N_NET` | The return / ground net name                     | `0V`        |

Net names must match the schematic exactly - same case, same punctuation.

### Pin overrides (single-net vs two-terminal)

Sources and sinks can tie to copper either by **net name** or by **pin
designator** on the annotated part. The parameter names depend on whether
you use a single-net check (`PDN_NET`) or a two-terminal check
(`PDN_P_NET` + `PDN_N_NET`):

| Mode | Net parameters | Pin overrides |
|------|----------------|---------------|
| Single-net | `PDN_NET` / `PDNn_NET` | `PDN_PINS` / `PDNn_PINS` |
| Two-terminal | `PDN_P_NET` + `PDN_N_NET` | **`PDN_P_PINS`** / **`PDNn_P_PINS`** and **`PDN_N_PINS`** / **`PDNn_N_PINS`** |

`PDNn_PINS` is **not** the same as `PDNn_P_PINS` - the former is for
single-net mode only; for a two-terminal sink or source use `PDNn_P_PINS`
on the P side.

> The walkthrough below adds the parameters to a placed instance, which
> is the right starting point. For parts you expect to reuse across
> designs (a regulator family, a recurring connector, an MCU), it is
> usually worth adding the `PDN_*` parameters to the **library symbol**
> instead - every future placement then arrives pre-annotated, and only
> the per-design net names need filling in. The mechanics are the same;
> you are just editing the part in the `.SchLib` rather than on a sheet.

## 1.2 Annotating a source

Example: a 5 V connector **J1**, with rails labelled `+5V` and `GND`.

**Step 1 - Select J1 in the schematic.**

Open the schematic sheet containing J1 and single-click the component body.

**Step 2 - Open the Parameters panel.**

Press `F11` (or *View > Workspace Panels > SCH > Properties*) to open the
**Properties** panel. Scroll to the **Parameters** section.

![Parameters panel highlighted](screenshots/01-source-params-panel.png)

**Step 3 - Add the four parameters.**

Click **Add** below the parameter list and fill in each row:

| Name        | Value     |
|-------------|-----------|
| `PDN_ROLE`  | `SOURCE`  |
| `PDN_V`     | `3V3`      |
| `PDN_P_NET` | `+3V3`     |
| `PDN_N_NET` | `GND`      |

> `PDN_V` accepts plain numbers (`5`, `3.3`) or numbers with a `V` suffix
> (`5V`, `3.3V`). `PDN_I` accepts `0.5`, `500mA`, `0.5A`. Either form
> works. A space before the unit is tolerated (`100 mA` is the same as
> `100mA`). Engineering shorthand (`3V3`, `4k7`) and scientific notation
> (`1.5E-9`, `2.2e+6`) are also accepted.

The parameters do not have to be visible, they will be hidden by default

![Parameters panel filled out](screenshots/02-source-params-panel_filled.png)

**Step 4 - Save the schematic** (`Ctrl+S`).

## 1.3 Annotating a sink

Example: a microcontroller **U1** drawing 500 mA from the `+5V` rail.

Select U1, open the Parameters panel, and add four rows:

| Name        | Value     |
|-------------|-----------|
| `PDN_ROLE`  | `SINK`    |
| `PDN_I`     | `500mA`   |
| `PDN_P_NET` | `+3V3`     |
| `PDN_N_NET` | `GND`      |

Save the schematic.

> FYPA solves a linear system, so `PDN_I` scales the result directly:
> doubling the current doubles the voltage drop. Use the typical current
> for normal-operation analysis, or the maximum current for worst-case
> headroom.

### Optional: `PDN_MIN_V` - minimum acceptable voltage at the sink

A sink can carry an extra `PDN_MIN_V` parameter giving the lowest
voltage the part is allowed to see at its P pins. FYPA does not change
the solve when this is set - it adds **Min V**, **Margin** and
**Status** columns to the viewer's *Nodes* tab and flags any pin whose
measured voltage falls below `PDN_MIN_V` in red (`Status = FAIL`). Sinks
without `PDN_MIN_V` show `-` in those columns.

Add it alongside the other four parameters:

| Name        | Value     |
|-------------|-----------|
| `PDN_ROLE`  | `SINK`    |
| `PDN_I`     | `500mA`   |
| `PDN_P_NET` | `+3V3`    |
| `PDN_N_NET` | `0V`      |
| `PDN_MIN_V` | `3.2`     |

The example above flags any `+3V3` pin on this sink that solves below
3.2 V. Pick the value from the part's datasheet - typically the minimum
supply voltage in the operating-conditions table.

> `PDN_MIN_V` accepts the same value forms as `PDN_V` - `3.2`, `3.2V`,
> etc. For multi-channel sinks (an IC with several independent supply
> rails on one part), use `PDN<n>_MIN_V` per channel, matching the
> `PDN<n>_I` numbering.

### Optional: `PDN_MAX_V` - maximum acceptable voltage at the sink

`PDN_MAX_V` is the upper counterpart: the highest voltage the part may
see, usually the maximum supply voltage in its operating-conditions
table. Add it the same way (`PDN_MAX_V = 3.6`, or `PDN<n>_MAX_V` per
channel).

The highest voltage a load sees is not in the solved result, which is at
full load. It is with the rail **lightly loaded**, when the copper drops
nothing and the pins sit at the source's setpoint. So FYPA checks
`PDN_MAX_V` against the setpoint (or the solved voltage, where remote
sense lifts a pin above the setpoint), plus however far the source can
sit above its nominal - see the next section.

### Optional: source tolerance - `PDN_V_TOL`, or `PDN_V_MIN` / `PDN_V_MAX`

A real supply is not exactly at its nominal voltage. A SOURCE (and a
REGULATOR, see [Section 4](04-regulators.md)) can say how far off it can
be, in one of two forms - never both on the same channel:

| Name                      | Value            | Meaning |
|---------------------------|------------------|---------|
| `PDN_V_TOL`               | `5%`             | ±5 % of `PDN_V` |
| `PDN_V_TOL`               | `50mV`           | ±50 mV |
| `PDN_V_TOL`               | `+3/-5%`         | 3 % above, 5 % below |
| `PDN_V_TOL`               | `-5%`            | 5 % below only |
| `PDN_V_MIN` / `PDN_V_MAX` | `3.135` / `3.465` | the lowest and highest output, in volts |

A tolerance in volts must carry a unit or prefix (`50mV`, `0.05V`): a
bare `5` could mean volts or percent, so it is rejected. With
`PDN_V_MIN` / `PDN_V_MAX` you may give just one; the other side is then
the nominal.

`PDN_V` stays the **nominal**, and the solve still runs at it - the
heatmap and every drop are unchanged. What changes is the checking: each
load is now checked **at the nominal and in the worst case**, and it
fails if either fails.

- **Supply at its minimum.** Loads draw a fixed current, so a supply that
  sits 165 mV low moves every point on its rail down by exactly 165 mV.
  The worst-case voltage at a load is its solved voltage minus
  `PDN_V − minimum`, checked against `PDN_MIN_V`.
- **Supply at its maximum.** The lightly loaded rail (see `PDN_MAX_V`
  above) plus `maximum − PDN_V`, checked against `PDN_MAX_V`.

Example: `PDN_V = 3.3`, `PDN_V_TOL = 5%`, and a sink with
`PDN_MIN_V = 3.1` that solves at 3.25 V. At nominal it has 150 mV of
margin. With the supply at 3.135 V it sits at 3.085 V, 15 mV under its
limit: **FAIL**, reported as *passes at nominal, fails in the worst
case*.

A source with no tolerance behaves exactly as before.

> - The shift carries through series parts (ferrites, fuses, load
>   switches), whose drop depends on current alone, and stops at a
>   regulator, which holds its own output.
> - Where several sources feed one rail, the largest of their tolerances
>   is used - a safe bound.
> - Not included: a switching regulator fed from the rail draws more
>   current when its input is low, which adds a little to the drop it
>   causes upstream (about the tolerance's share of that drop - 5 % more
>   for a 5 % tolerance).

## 1.4 Multi-pin parts

For a two-pin part such as J1, FYPA infers which pad is which from
connectivity. For an IC with multiple supply and ground pins, FYPA
groups **every pad** on that component that connects to `PDN_P_NET` as
one terminal, and every pad on `PDN_N_NET` as the other. A BGA with
twelve `+5V` balls and twenty `0V` balls works without any pad
enumeration.

Only pads **directly** on the named net are included - FYPA does not
pull in pads from other nets on the same part because a `SERIES`
directive bridges those nets elsewhere on the board. Name the net that
the pad actually sits on in the PCB netlist (see 1.8 if the pin is on
a switching node or pre-inductor net).

To override the inferred pad set for one terminal (e.g. a single rail on
a simple part), use `PDN_P_PINS` / `PDN_N_PINS` as documented in the
[parameter reference](../parameter-reference.md). For multi-rail ICs those lists are awkward
in a SchLib because channel indices (`PDN` / `PDN1` / …) are board-specific.

### Restricting which pins may join (allowlist)

Enable pins hard-tied to a supply, or signal pins pulled to GND, sit on
the same net as the power pads but should not carry load current. Prefer a
**part-wide allowlist** in the library - independent of channel indices -
then let net matching partition pins across rails:

1. **`PDN_PINS_ONLY`** (preferred in the SchLib) - comma/whitespace list of
   pin designators that may join any SOURCE/SINK/SERIES/REGULATOR terminal.
   Pads not on the list are never considered, even when they sit on
   `PDN_P_NET` / `PDN_N_NET`.
2. **`PDN_EXTRA_PINS`** - always **unioned** into the allowlist. Typical use:
   library sets `PDN_PINS_ONLY`, the schematic instance adds one forgotten
   pin via `PDN_EXTRA_PINS` without retyping the list. If **only**
   `PDN_EXTRA_PINS` is set (no `PDN_PINS_ONLY`), that list **is** the full
   allowlist - it does *not* mean “all pads plus these”. Because that
   silently narrows a multi-pin rail to those pins alone, FYPA warns when it
   sees `PDN_EXTRA_PINS` with no `PDN_PINS_ONLY` on the part.
3. **Per-terminal override** - `PDN[_n]_P_PINS` / `PDN[_n]_N_PINS` (or
   single-net `PDN[_n]_PINS`) bypasses the allowlist for that terminal.
4. **Exclude (fine-tuning)** - pin parameter `PDN_IGNORE` = `1` (also
   `TRUE` / `YES` / `IGNORE`; alias name `PDN` value `IGNORE`), or
   component `PDN_IGNORE_PINS` / `PDNn_IGNORE_PINS`, removes pins after
   matching (including from an explicit include list). Prefer
   `PDN_IGNORE_PINS` on the part when pin-owned parameters are not visible
   to FYPA (unusual SchLib hierarchy); the pin-level form needs the
   parameter's OwnerIndex to point at the pin record.

`PDN_PINS_ONLY` / `PDN_EXTRA_PINS` are **unindexed** (part-wide). Indexed
forms such as `PDN1_PINS_ONLY` are ignored with a warning.

The pin filters (`PDN_PINS_ONLY`, `PDN_EXTRA_PINS`, `PDN_IGNORE_PINS`) do not
have to sit on the same document as `PDN_ROLE`. In the Blanket / Parameter-Set
ECO workflow the role and values end up on the PCB instance while the filters
stay on the symbol; FYPA reads the symbol's filters for that PCB directive. A
filter set on the PCB instance wins over the symbol's value for the same key.

Example - multi-rail IC in the SchLib with power pins `1`-`4` and `EP`,
enable pin `EN` hard-tied to `+3V3` on the board:

| Name | Value |
|------|-------|
| `PDN_PINS_ONLY` | `1,2,3,4,EP` |
| `PDN_ROLE` | `SINK` |
| `PDN_I` | `500mA` |
| `PDN_P_NET` | `+3V3` |
| `PDN_N_NET` | `GND` |
| `PDN1_I` | `250mA` |
| `PDN1_P_NET` | `+1V8` |
| `PDN1_N_NET` | `GND` |

`EN` never joins the `+3V3` terminal. To pick up a forgotten sense pin on one
board, set `PDN_EXTRA_PINS` = `SNS` on the placed part: it unions with the
symbol's `PDN_PINS_ONLY`, giving `1,2,3,4,EP,SNS`. Setting `PDN_EXTRA_PINS`
with no `PDN_PINS_ONLY` anywhere on the part would instead restrict the
terminal to `SNS` alone, and is warned about.

### Area-weighted multi-pin coupling

By default each pin of a multi-pin terminal couples through the same
star resistance. For parts with differently sized power pads (or a large
QFN thermal pad on GND), open **Settings** and enable **Weight multi-pin
coupling by pad area**. Coupling resistance then scales as
`R ∝ 1/A`, so larger pads take a larger share of current when copper
access is similar. Off by default.

Marker hover text uses the same area weights as a quick estimate
(`I · A_i / ΣA`). Areas come from each pin's pad outline polygon on its
terminal layer (not a multi-layer copper volume). The FEM can still shift
current when copper access to the pads differs - the hover value is not a
guaranteed pin current.

### Multi-connector / banana-style sources

Some bench setups feed power through one connector and return through
several others (banana jacks, sense returns, distributed ground posts).
Annotate the SOURCE on the **host** connector that carries the value /
role, then list the other designators on the terminal that should pull
pads from them:

| Name         | Value        |
|--------------|--------------|
| `PDN_ROLE`   | `SOURCE`     |
| `PDN_V`      | `5V`         |
| `PDN_P_NET`  | `VIN`        |
| `PDN_N_NET`  | `GND`        |
| `PDN_N_DES`  | `J3,J5,J7`   |

Here J2 is the host (P pads stay on J2). The N terminal uses **only**
pads on J3, J5, and J7 that sit on `GND` - the host is not
auto-included. `PDN_P_DES` works the same way on the P side. Optional
`PDN_P_PINS` / `PDN_N_PINS` still filter pad numbers across the listed
parts - they narrow the net match rather than replace it, so a pin
number that exists on a listed part but sits on another net is reported
as an error instead of quietly moving the terminal onto that net.
Indexed channels use `PDNn_P_DES` / `PDNn_N_DES`. Without `*_DES`,
behaviour is unchanged (host pads only).

On a **multi-channel** part (one schematic component Altium places
several times, e.g. on a repeated sheet), each placement uses its own
copy of every listed part:

1. **By net** - the copy with a pad on a net this terminal reaches on the
   placement itself. A channel-local net (a DAC output, a per-channel
   rail) singles it out.
2. **By sheet** - otherwise, the copy whose sheet path shares the most
   with the placement's (`SL8M3/VDAC1B` pairs with the `J3` on `SL8M3`).

If neither tells the copies apart, the directive is refused with an
error naming them. If a listed part is placed only **once**, every
placement shares its pads and their currents add there. That's correct
when every channel really does return through that one part, and FYPA
warns so you can check.

### Remote sense (`PDN_SENSE_DES`)

A supply whose feedback is taken at the load - a remote-sense pair, or a
regulator's FB divider tapped at the far end of the rail - holds its
voltage **at the load**, and raises its own output pins by whatever the
copper drops on the way. Tell FYPA where the sense line lands:

| Name               | Value  | Meaning |
|--------------------|--------|---------|
| `PDN_SENSE_DES`    | `U5`   | + sense: U5's pads on the source's P net (`PDN_OUT_P_NET` on a regulator) |
| `PDN_SENSE_PINS`   | `12`   | Optional: only these pins of the sense part(s) |
| `PDN_SENSE_N_DES`  | `U5`   | − sense: U5's pads on the N net (two-terminal only) |
| `PDN_SENSE_N_PINS` | `13`   | Optional: only these pins |

Either side may be left out; it then senses locally, at the source's own
pins. The solve holds `V(sense+) − V(sense−) = PDN_V` exactly, so the
sensed load reads ~0 drop and the source pins read high - compare a
locally-sensed source, whose pins hold `PDN_V` and whose load sees the
drop. A sense line carries no current. Sense pads that land on no
meshed copper fall back to local sense for that side, with a warning.
A sense part with no pad on the source's net may sit behind SERIES parts
(a sense resistor, ferrite or load switch): FYPA follows the rail through
them - see [Remote sense](04-regulators.md#remote-sense) on regulators.
Indexed channels use `PDNn_SENSE_DES` and so on. Without the schematic,
set it on a component-bound SOURCE or REGULATOR in the Board editor
(*Sense DES* / *Sense N DES* and their pin lists - see
Step 6c of [Section 2.3](02-sources-and-sinks-editor.md#23-attaching-a-source-or-sink-to-a-component))
or on the [Sources & Sinks tab](05-viewer-tour.md#53-the-sources--sinks-tab) (*Sense at* / *Sense return at*). Overriding a
remote-sensed schematic directive carries its sense parts and pins
across.

### Several rails on one part (multi-channel)

An IC that draws from more than one supply rail is a single part with
several **channels**. Keep the first directive unindexed and add numbered
channels by appending an integer to `PDN` - each channel gets its own
value and its own P/N nets:

| Name        | Value   | Name         | Value  |
|-------------|---------|--------------|--------|
| `PDN_ROLE`  | `SINK`  |              |        |
| `PDN_I`     | `500mA` | `PDN_P_NET`  | `+3V3` |
|             |         | `PDN_N_NET`  | `GND`  |
| `PDN1_I`    | `250mA` | `PDN1_P_NET` | `+1V8` |
|             |         | `PDN1_N_NET` | `GND`  |
| `PDN2_I`    | `50mA`  | `PDN2_P_NET` | `+5V`  |
|             |         | `PDN2_N_NET` | `GND`  |

Each channel becomes its own directive; the viewer labels them `U7`,
`U7#1`, `U7#2`. A channel exists when its value parameter (`PDN<n>_I`
here) or a channel-defining terminal param is set; the value may be
inherited from the unindexed template (`PDN_I` when `PDN1_I` is omitted).
Indices can be sparse (gaps allowed). The same scheme works for every
role - use `PDN<n>_V` for sources/regulators, `PDN<n>_R` for series parts.
See the [parameter reference](../parameter-reference.md#multi-channel-directives) for the
full reference.

When indexed channels exist, the unindexed form stays a directive only if
it is a channel in its own right: its **own** `PDN_I` (or `PDN_V`) *and* a
complete terminal pair (`PDN_P_NET` **and** `PDN_N_NET`, or single-net
`PDN_NET`). Otherwise its parameters are template-only - FYPA does not also
emit a legacy directive. A shared return such as `PDN_N_NET = GND` alone is
a template, and so is a complete `PDN_P_NET` + `PDN_N_NET` pair whose
currents live on `PDN1_I` / `PDN2_I`. Keep a full unindexed value **and**
terminal pair if you want both a legacy channel and indexed ones (as in the
table above).

> Unindexed `PDN_NET` / `PDN_PINS` plus its own value counts as a complete
> single-net channel, so that legacy directive is kept - there is no
> "shared `PDN_NET` template only" mode. Indexed channels beside it are
> free to use either terminal form: the two forms are mutually exclusive
> per channel, so a `PDN1_P_NET` / `PDN1_N_NET` channel never inherits the
> shared `PDN_NET`.

Inheritance follows the part-wide `PDN_ROLE`. A channel that overrides it
with `PDN<n>_ROLE` reads nothing from the unindexed template - a SERIES
channel on a SINK part has to name its own nets rather than silently
borrowing the sink's. Modifiers like `PDN1_MIN_V` tune a channel that
already exists; they never create one on their own.

Parts that use only `PDNn_ROLE` (no part-wide `PDN_ROLE`) may still put
shared values on unindexed `PDN_R` / `PDN_V` / `PDN_I`; those stay
templates for the indexed channels.

> You only need channels for **different** rails. An IC with many pins on
> the *same* rail is still one directive - FYPA already groups every pad
> on `PDN_P_NET` into one terminal (see [Multi-pin parts](#14-multi-pin-parts)
> above).

### A part that both sources and sinks (mixed roles)

`PDN_ROLE` is the part-wide **default**, but any channel can override it
with `PDN<n>_ROLE`. That is how one physical component can draw from
its own supplies **and** drive outputs - for example a DAC whose AVDD /
DVDD pins sink current, and whose two outputs pass a load's current from
its PVDD pin out to a connector (`DRIVER`, see
[Section 4](04-regulators.md#dac-and-driver-outputs-driver)):

| Name        | Value      | Name              | Value      |
|-------------|------------|-------------------|------------|
| `PDN_ROLE`  | `SINK`     |                   |            |
| `PDN_I`     | `80mA`     | `PDN_P_NET`       | `AVDD`     |
|             |            | `PDN_N_NET`       | `GND`      |
| `PDN1_I`    | `20mA`     | `PDN1_P_NET`      | `DVDD`     |
|             |            | `PDN1_N_NET`      | `GND`      |
| `PDN2_ROLE` | `DRIVER`   | `PDN2_I`          | `50mA`     |
|             |            | `PDN2_IN_P_NET`   | `PVDD`     |
|             |            | `PDN2_IN_N_NET`   | `GND`      |
|             |            | `PDN2_OUT_P_NET`  | `DAC_OUT0` |
|             |            | `PDN2_OUT_N_NET`  | `GND`      |
|             |            | `PDN2_LOAD_DES`   | `J4`       |
| `PDN3_ROLE` | `DRIVER`   | `PDN3_I`          | `20mA`     |
|             |            | `PDN3_IN_P_NET`   | `PVDD`     |
|             |            | `PDN3_IN_N_NET`   | `GND`      |
|             |            | `PDN3_OUT_P_NET`  | `DAC_OUT1` |
|             |            | `PDN3_OUT_N_NET`  | `GND`      |
|             |            | `PDN3_LOAD_DES`   | `J4`       |

Channels 0-1 inherit the default `SINK` role (the AVDD/DVDD supplies);
channels 2-3 override to `DRIVER` (the two outputs). The DRIVER channels
don't inherit the SINK template, because a template belongs to the
part-wide role, so they spell out their own nets. Only the channels that
differ from the default carry a `PDN<n>_ROLE` - a plain two-sink part
needs no role overrides at all.

When every active channel has its own role, you may omit `PDN_ROLE`
entirely and set only `PDN<n>_ROLE` on each indexed channel - for example
a part that SERIES-bridges the input rail and SINKs quiescent current on
a separate IC supply:

| Name         | Value          | Name          | Value          |
|--------------|----------------|---------------|----------------|
| `PDN1_ROLE`  | `SERIES`       | `PDN1_R`      | `7m`           |
|              |                | `PDN1_P_NET`  | `VIN`          |
|              |                | `PDN1_N_NET`  | `VOUT`         |
| `PDN2_ROLE`  | `SINK`         | `PDN2_I`      | `10mA`         |
|              |                | `PDN2_P_NET`  | `VCC`          |
|              |                | `PDN2_N_NET`  | `GND`          |

Each indexed channel must then declare its role explicitly; channels
without `PDN<n>_ROLE` and without a part-wide `PDN_ROLE` are rejected.

A few things to keep in mind:

- Mix roles across **different** nets. A source and a sink on the *same*
  net of one part just feed current back into each other.
- If the part is really an input→output **converter** (its output current
  is drawn from an input rail via a gain), model it as a single
  `REGULATOR` instead - see [Section 4](04-regulators.md).
- Don't model a DAC or driver output as a `SOURCE`. A SOURCE is an ideal
  supply: it puts the load's current on the output copper, but the DAC's
  own supply rail never sees it. `DRIVER` draws the same current from
  the supply pin.
- A rail with a SINK but no SOURCE isn't solved. When such a rail runs
  into an annotated IC, the warning names it as the likely driver.

## 1.5 Pre-import checks

Before launching FYPA:

- **Compile the project in Altium** (*Project > Compile PCB Project*).
  FYPA reads the same files Altium does; compile errors block the read.
- **Verify the net names** match the names actually on the PCB. Hover
  over a wire on the schematic to see the net name in the status bar,
  or open *Design > Netlist > Edit Nets* on the PCB to see the
  authoritative list.
- **Save all files** (`File > Save All`). FYPA reads from disk, not
  from unsaved Altium buffers.

### Blanket / Parameter Set workflow

To attach the same `PDN_*` parameters to a group of components without
placing them on every symbol:

1. Draw a **Blanket** around the components on the schematic.
2. Place a **Parameter Set** on the blanket edge and add `PDN_ROLE`,
   `PDN_V` / `PDN_I`, and `PDN_P_NET` / `PDN_N_NET` (or `PDN_NET`).
3. **Compile the project** and **synchronise with the PCB** so Altium
   copies the parameters onto each component (`Project > Compile PCB
   Project`, then apply the ECO).
4. Launch FYPA - it reads the `PDN_*` values from the **PCB component
   parameters** (not from the blanket graphic itself).

A SchLib symbol may already carry part-wide pin filters such as
`PDN_PINS_ONLY` without a `PDN_ROLE`. That is normal: after ECO the role
and values live on the PCB instance, and FYPA does not warn about the
symbol-side pin filter alone. If the PCB still has no role (ECO not
applied), FYPA logs an informational note so the missing sync is visible.

### Local net names (hierarchical / reused sheets)

`PDN_P_NET`, `PDN_N_NET`, and `PDN_NET` may use the **local net name
as it appears on the schematic sheet** where the directive applies
(for example `VCC_EFUSE` on `efuse.SchDoc`, or `+3V3` on a child
sheet). FYPA compiles the schematic netlist and maps that label to the
correct PCB pads **per component instance** - independent of how
Altium names channels on the PCB (`R63.4`, `J3_SL8M7`, `CAN.RX1`, …).

Resolution order:

1. **Direct PCB net name** - if the parameter already names a flattened
   PCB net (e.g. `VCC_EFUSE.4`), FYPA uses it as-is.
2. **Local name via schematic pins** - the compiled netlist finds which
   pin(s) carry the local label on the inferred sheet; FYPA selects the
   matching pad(s) on that PCB instance (primary path for repeated sheets).
3. **Netlist aliases** - when Altium compiles channel-qualified aliases
   (`VDD_5V0.4`, `MDI.TD_P4`, …), FYPA cross-checks pad connectivity.

Physical PCB net names still work unchanged. You do **not** need to look
up flattened PCB net names when authoring on a child sheet.

#### Repeated sheets (REPEAT)

A sheet symbol placed multiple times (e.g. `vip-port.SchDoc` × 4, each
containing `efuse.SchDoc`) creates several PCB instances of the same
schematic designator (`R63` → `R63.1` … `R63.4`). Use the **local**
net label from the child sheet in `PDN_*_NET` - FYPA binds each
instance to its own slot net (`VCC_EFUSE.1` … `VCC_EFUSE.4`) via pin
connectivity, not by parsing your `ChannelDesignatorFormatString`.

Example - a 0 Ω link `R63` on `efuse.SchDoc` inside a repeated VIP port:

| Parameter      | Value        |
|----------------|--------------|
| `PDN_ROLE`     | `SERIES`     |
| `PDN1_R`       | `0.01`       |
| `PDN1_P_NET`   | `VDD_5V0`    |
| `PDN1_N_NET`   | `VCC_EFUSE`  |

The same parameters on every instance; FYPA resolves `VCC_EFUSE` to
`VCC_EFUSE.N` per placement. A log line such as
`resolved local net 'VCC_EFUSE' via schematic pins ['2'] → PCB net(s) VCC_EFUSE.4`
is expected and not an error.

#### Per-instance overrides on sheet symbols

When the **same** child sheet is placed more than once and you need a
**different** current (or voltage / resistance) per placement, put the
shared role and nets on the child component and override the value on
each **sheet symbol**:

On `Port.SchDoc`, component `J1`:

| Parameter    | Value   |
|--------------|---------|
| `PDN_ROLE`   | `SINK`  |
| `PDN_I`      | `500mA` |
| `PDN_P_NET`  | `VBUS`  |
| `PDN_N_NET`  | `GND`   |

(`PDN_I` on the child is an optional default; each sheet symbol may
override it.)

On the parent sheet, sheet symbol `CON-A` (file `Port.SchDoc`):

| Parameter   | Value |
|-------------|-------|
| `PDN_J1_I`  | `1.5A` |

On sheet symbol `CON-B`:

| Parameter   | Value |
|-------------|-------|
| `PDN_J1_I`  | `3A`   |

FYPA binds each override to the PCB instance whose `SOURCEUNIQUEID` path
contains that sheet symbol's UniqueID (`J1.1`, `J1.2`, …). When
`SOURCEUNIQUEID` is empty, FYPA falls back to matching sheet-symbol names
against `SOURCEHIERARCHICALPATH` segments. Only segments that equal a sheet
symbol name are considered; a leading name is kept when it parents a deeper
matched symbol (nested sheets), otherwise a root-like leading collision is
ignored (e.g. a symbol named `main` under path `main\CON-A`). If several
symbols share a matched name, only one is used (sorted by UniqueID) and a
warning is emitted - prefer UniqueID binding or unique sheet-symbol names.
Deeper symbols in a nested UniqueID hierarchy win when both set the same key.

| Form | Meaning |
|------|---------|
| `PDN_<Des>_<Key>` | Override for logical designator (e.g. `PDN_J1_I`) |
| `PDN_<Des>_<n>_<Key>` | Override for indexed PDN channel `n` on that part |
| `PDN_<Des>_<Key>.N` | REPEAT slot `N` when one sheet symbol expands to several channels |

`<Key>` is any normal PDN suffix (`I`, `V`, `R`, `ROLE`, `P_NET`, …). The
designator segment must contain a digit (`J1`, `U12`, `U12A`) so ordinary
keys like `PDN_P_NET` are not misread as overrides.

You can also place a **full** directive on the sheet symbol alone
(`PDN_J1_ROLE`, `PDN_J1_I`, nets) with no `PDN_*` on the child component.
A sheet-symbol `PDN_<Des>_ROLE` may also override the child's role for
that placement only.

Sheet overrides also apply when the shared `PDN_*` parameters live only on
the **PCB** (Blanket / ECO) and the per-instance value is on the sheet
symbol - e.g. PCB has `PDN_ROLE=REGULATOR` and nets, sheet symbol has
`PDN_U1_V=5V`. FYPA merges those into one directive per placement (it does
not create a second source when both PCB-ECO and a full sheet-symbol
directive target the same instance). Different `PDN_<Des>_V` values on
repeated regulator sheets also feed SMPS Vin inference under the
instance-expanded output nets (see [Section 4](04-regulators.md)).

A *partial coverage* warning (`PDN covers … (sheet symbol) … but not …`)
is issued only when FYPA synthesises at least one full sheet-symbol-only
directive and another placement of the same designator still has neither
PCB-ECO/`PDN_ROLE` nor a complete sheet-symbol directive. Covered
placements are labelled `(sheet symbol)` or `(PCB-ECO)` in the message.
Value-only overrides on an ECO'd placement do not trigger that warning for
bare siblings.

#### PCB-only parameters (Blanket / ECO)

When `PDN_*` parameters are pushed to the PCB only (Blanket rule or ECO),
FYPA infers the originating schematic sheet from pad ↔ netlist
connectivity so local-net resolution stays scoped to that instance.
Combine with sheet-symbol `PDN_<Des>_*` overrides as above when values
must differ per placement.

#### Troubleshooting local nets

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `net 'FOO' does not exist on the PCB and could not be resolved as a local schematic net` | Project does not compile / netlist unavailable | Compile the schematic; re-open the project in FYPA |
| Same message, project compiles | Wrong local label or wrong sheet | Check the net label on the child sheet matches `PDN_*_NET` exactly |
| `component … has no pad on net FOO` | Slot-qualified name on the wrong instance (e.g. `FOO.3` on channel 1) | Use the local name `FOO` instead of a channel suffix |
| `resolved local net … via schematic pins` (warning) | Normal for repeated sheets | No action needed - mapping succeeded |
| `P and N terminals both resolve to pin(s) …` | Compiled netlist aliases the same local label onto both sides of a SERIES part | Set `PDN_P_PINS` / `PDN_N_PINS` to the **pad designators** the message lists (`1`, `2` - not `R5:1`), identical on every channel instance. An explicit pin list outranks a net-name match, so naming one side is enough. Channel-qualified PCB net names also work. |
| P-terminal resolves to both PCB nets of a two-pin SERIES | Shared bare alias across hierarchy levels (netlist lists the local label on both nets) | Prefer local labels that FYPA can rank by channel token (`VIN` vs `VIN_L`); if the warning persists, add pin overrides |

> If resolution still fails, verify that the component's schematic
> designator matches the PCB `source_designator` and that the project
> compiles without errors.

## 1.6 Importing into FYPA

### Option A - From the terminal

Open a terminal in the FYPA install directory and run:

```sh
python FYPA.py gui path\to\YourBoard.PrjPcb
```

FYPA will:

1. Read the `.PrjPcb` and every `.PcbDoc` / `.SchDoc` it references.
2. Find every component carrying `PDN_*` parameters (on the schematic
   symbol or on the PCB after a Blanket/Parameter-Set sync).
3. Build a 2-D copper geometry per layer, per net.
4. Run the FEM solve.
5. Open the interactive viewer.

The first solve on a fresh project typically takes ten seconds to a
minute, depending on board size and layer count. Subsequent launches on
the same unchanged project are served from cache in under a second.

> Using the prebuilt executable? Run `FYPA.exe gui path\to\YourBoard.PrjPcb`
> from a terminal in the folder containing `FYPA.exe`, or drag the
> `.PrjPcb` file onto `FYPA.exe` in Explorer.

### Option B - From inside Altium

A DelphiScript launcher (`packaging/Run_FYPA.pas`) runs FYPA against the
currently focused project. Setup is documented in the
[main README](../../README.md#launching-directly-from-altium). Once
registered, right-clicking *Run* in the Script Editor opens a console
window and launches the viewer on the focused `.PrjPcb`.

### Importing a board without its project

If you only have the `.PcbDoc`, *File > Open Design* accepts it too
(the file dialog lists `.PrjPcb` and `.PcbDoc`). **Use the `.PrjPcb` whenever
you have it**: a board on its own has no schematic, so FYPA cannot read

- the `PDN_*` parameters on the schematic (parameters an ECO copied onto the
  board's components are still read, but local sheet net names in them cannot
  be resolved),
- the assembly variants - every part is treated as fitted,
- the part values on the schematic that find 0 Ω links, Net Ties and
  low-value resistors (the values on the board's components are used),
- changes to the schematic - the **DESIGN CHANGED** chip only watches the
  board.

Copper, stackup, nets, parts and pads all come from the board, so once the
sources and sinks are set up (on the board, with Auto setup or with Manual
setup) the results are as accurate as from the project.

When you pick a `.PcbDoc`, FYPA looks for the `.PrjPcb` that lists it, in the
board's folder and the folder above:

- **Project found** - FYPA asks whether to import the project instead
  (**Import Project** is the default). This is always asked.
- **No project found** - a warning lists what will be missing, with
  **Choose Project…** to pick the `.PrjPcb` yourself. Tick *Don't show this
  again* to skip it; *Settings > General options > Warn when importing a
  board without its schematic* turns it back on (the same setting covers a
  KiCad board with no `.kicad_sch`, see 10.3).

A board-only design carries a **Board only (no project)** note in the Design
issues panel, is marked `[board only]` in the Recent list, and its report
names the source. Its setup is saved to `<Board>.board-only.fypa-setup.json`,
apart from the project's `<Board>.fypa-setup.json`, so the two never read or
overwrite each other's setup (see 2.9 of the editor guide). From the command
line, pass the `.PcbDoc` in place of the `.PrjPcb`; the same warning is
logged instead of asked.

### Re-opening recent work

When FYPA starts with no project, the start window has a **Recent**
strip down its left edge. Click it to expand the list (click **«** to
collapse it again - FYPA remembers which way you left it). Entries are
newest first, with a coloured tag for the type:

| Tag | What it is | Icons |
|---|---|---|
| **Altium** | A `.PrjPcb` you imported (or a `.PcbDoc`, marked `[board only]`) | **Load** - import reusing the cached design info / solve; **Clean** - ignore the caches and the saved setup (kept as a `.bak`, see 2.9) and re-extract |
| **KiCad** | A KiCad design you imported | As for Altium |
| **Allegro** | An Allegro `.brd` you imported | As for Altium |
| **Gerber** | A Gerber file set you imported | **Load** - re-import with the same layer mapping and stackup (no dialogs) |
| **Project** | A `.fypa` project file you opened | **Load** - open it |
| **Solution** | A solution `.pkl` you loaded with **Load Solution…** | **Load** - load it |

Double-clicking a row does the same as its **Load** icon. Right-click a
row to open its folder or remove it from the list; **Clear list**
forgets every entry (no files are touched). An entry whose files have
gone is shown greyed out, and is dropped from the list if you try to
open it.

### After changing the design in Altium

FYPA keeps working from the design as it read it: **Run** does not look
at the Altium files again. When you save a change in Altium (a new
`PDN_*` parameter, a moved via, a wider pour) and come back to FYPA, a
**DESIGN CHANGED  Reload** chip appears at the right-hand end of the menu
bar. Hover it to see which files changed. Click it, or choose **File >
Reload Design** (`Ctrl+R`), and FYPA reads the project again and solves it
with the same setup:

- Sources, sinks and regulators you added in FYPA are kept and applied to
  the new design. One whose part or net no longer exists is left out of
  the solve, with a warning in the Messages tab.
- The view, the layer and rail toggles, and the project file you have
  open all stay as they are.
- A design that has not been solved yet is solved only if **Solve
  automatically on import** is on, as on import.

The chip watches the `.PrjPcb` and the `.SchDoc` / `.PcbDoc` files it
lists. It works the same way for a KiCad design's files and for an Allegro
`.brd`, but not for a Gerber import, which has no project to read again. The
design tool has to save the file for FYPA to see the change.

If you choose **Reload Design** when none of those files has changed,
FYPA says so and asks before going ahead, since the reload would take a
full read and solve to give the result already on screen. Choose **Reload
Anyway** to do it regardless.

## 1.7 What you should see

The viewer opens showing one copper layer shaded by voltage. The side
panel lists:

- Every layer in the stackup.
- Every **rail** FYPA inferred from the `PDN_P_NET` / `PDN_N_NET` pairs
  (in this example, `+5V → 0V`).
- A **Nodes** tab with one row per terminal pin and its solved voltage.

Switching the display mode from *Voltage* to *Current Density* shows
the current flow across the copper from source to sink.

## 1.8 Troubleshooting

| Message or symptom                                | Likely cause                                                        | Fix                                                                          |
|---------------------------------------------------|---------------------------------------------------------------------|------------------------------------------------------------------------------|
| `No PDN_* directives found`                        | No component carries `PDN_ROLE`.                                    | Re-check that the schematic was saved. Parameter names are case-sensitive.   |
| `Net "+5V" not found on PCB`                       | The net named in `PDN_P_NET` does not exist on the routed board.    | Check spelling against the PCB net list (see 1.5).                           |
| `component … has no pad on net …`                  | No pad of this part sits on the named net (e.g. buck pin on the switching node, output rail only after the inductor). | Set `PDN_*_NET` to the net the pad is actually on, or place the directive on the correct component. |
| `Open loop on net …` / source without sink         | A rail has a source but no sink, or vice versa.                     | Add the missing end. Every source needs at least one sink on the same rail.  |
| Viewer opens but the layer is blank                | The selected layer has no copper on the selected rail.              | Switch layers or rails in the side panel. If all are blank, check copper net assignments on the PCB. |

For a faster diagnostic without running the full solve, use:

```sh
python FYPA.py load path\to\YourBoard.PrjPcb
```

This prints a solve-readiness report covering parameter parsing, net
resolution, and geometry extraction, then exits.

## Next steps

The same parameter pattern extends to the other directive types:

- Multiple rails - annotate a source and at least one sink per rail.
- On-board regulators (LDO, buck) - use `PDN_ROLE=REGULATOR`.
- Fuses, sense resistors, ferrites - use `PDN_ROLE=SERIES`.
- "What-if" analyses without editing the schematic - use editor mode in
  the viewer.

Each of these is covered in a later section.

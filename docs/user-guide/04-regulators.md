# 4. Regulators - LDOs and buck converters

A `REGULATOR` directive models an on-board voltage regulator: an LDO,
a buck converter, a boost, a switching module. Unlike a `SOURCE`
(which is a supply *edge* - what is upstream of it is assumed to be
infinite), a `REGULATOR` models **both rails it touches**:

- It pins its **output** net at the configured voltage.
- It pulls **input** current from its input net, proportional to the
  output current it delivers.

That second behaviour is the point of having a separate REGULATOR role:
it lets you see the IR drop on the *input* copper too, between the
upstream source and the regulator's input pin. With a `SOURCE` on the
regulator's output, that input-side copper carries no current in the
solve and the input rail looks artificially clean.

> Read [Section 1](01-sources-and-sinks.md) first if you have not - the
> parameter mechanics (where to add them, hiding them, library-symbol
> defaults) are the same.

## 4.1 SOURCE vs REGULATOR - when to use which

| Situation                                                                                  | Use         |
|--------------------------------------------------------------------------------------------|-------------|
| The rail enters the board pre-regulated (connector pin, battery, off-board supply)         | `SOURCE`    |
| The regulator's input rail is **not** part of the PDN you are analysing                    | `SOURCE`    |
| The regulator's input rail **is** part of the PDN, and you want to see drop on its copper  | `REGULATOR` |

If every rail on your board comes in pre-regulated and you do not have
on-board step-up / step-down conversion, you will never need
`REGULATOR` - `SOURCE` for inputs and `SINK` for loads is the whole
story.

## 4.2 The parameter shape

A REGULATOR uses output voltage, gain (manual or auto), regulator type,
and four nets (two output, two input):

| Parameter                  | Purpose                                                | Example   |
|----------------------------|--------------------------------------------------------|-----------|
| `PDN_ROLE`                 | `REGULATOR`                                            | `REGULATOR` |
| `PDN_V`                    | Output voltage (volts)                                 | `3.3`     |
| `PDN_REGULATOR_TYPE`       | `LDO` or `SMPS` - auto-computes gain when `PDN_GAIN` is omitted | `SMPS` |
| `PDN_REGULATOR_EFFICIENCY` | 0-1; SMPS only (default `1.0`)                       | `0.9`     |
| `PDN_GAIN`                 | Optional fixed override (disables auto-gain)             | `0.73`    |
| `PDN_QUIESCENT`            | Optional constant input current (Eigenverbrauch / Iq)    | `5mA`     |
| `PDN_V_TOL`                | Optional output tolerance - or `PDN_V_MIN` / `PDN_V_MAX`   | `2%`      |
| `PDN_DROPOUT`              | Optional: headroom the input needs above the output      | `300mV`   |
| `PDN_VIN_MIN` / `PDN_VIN_MAX` | Optional: lowest / highest input the part accepts     | `4.5` / `18` |
| `PDN_OUT_P_NET`            | Output supply net                                      | `+3V3`    |
| `PDN_OUT_N_NET`            | Output return net                                      | `0V`      |
| `PDN_IN_P_NET`             | Input supply net                                       | `+5V`     |
| `PDN_IN_N_NET`             | Input return net                                       | `0V`      |

There is no auto-inference for REGULATOR - a regulator IC always has
more than two pads, so all four net names must be set explicitly.

### Multi-channel REGULATOR (PMIC)

A multi-output PMIC on one symbol uses indexed channels the same way
multi-rail SINKs use `PDN1_I`:

| Channel | Value params | Net params |
|---------|--------------|------------|
| legacy  | `PDN_V`, `PDN_REGULATOR_TYPE`, `PDN_REGULATOR_EFFICIENCY`, `PDN_QUIESCENT` - *or* `PDN_GAIN` | `PDN_OUT_P_NET`, `PDN_OUT_N_NET`, `PDN_IN_P_NET`, `PDN_IN_N_NET` |
| 1       | `PDN1_V`, `PDN1_REGULATOR_TYPE`, `PDN1_QUIESCENT`, … | `PDN1_OUT_P_NET`, … |
| 2       | `PDN2_V`, … | … |

Unindexed parameters are templates for indexed channels (`PDNn_X` overrides
`PDN_X`). Shared input nets, voltage, type, and quiescent current can stay
on `PDN_*` while each output names only `PDNn_OUT_*`. When indexed
channels exist and the unindexed form lacks its own `PDN_V` or a
**complete** `OUT_*` pair, the legacy channel is not emitted.

A regulator channel is defined by its `OUT_*` pair - `PDN_IN_*` is the side
meant to be shared, so an indexed `PDN1_IN_P_NET` does not by itself create
channel 1. Give each channel its `PDN<n>_OUT_*` (or `PDN<n>_V`).

Example - dual LDO outputs with shared Vin / Vout / type:

```text
U2:
  PDN_ROLE           = REGULATOR
  PDN_V              = 3.3
  PDN_REGULATOR_TYPE = LDO
  PDN_QUIESCENT      = 390uA
  PDN_IN_P_NET       = VIN        PDN_IN_N_NET  = GND
  PDN1_OUT_P_NET     = VOUT_P     PDN1_OUT_N_NET = GND
  PDN2_OUT_P_NET     = GND        PDN2_OUT_N_NET = VOUT_N
```

Example - 3.3 V and 1.8 V outputs, each fully specified (legacy + indexed
both real because each has its own `OUT_*`):

```text
U4:
  PDN_ROLE                  = REGULATOR
  PDN_V                     = 3.3
  PDN_REGULATOR_TYPE        = SMPS
  PDN_REGULATOR_EFFICIENCY  = 0.9
  PDN_OUT_P_NET             = +3V3      PDN_OUT_N_NET = GND
  PDN_IN_P_NET              = +5V       PDN_IN_N_NET  = GND
  PDN1_V                    = 1.8
  PDN1_REGULATOR_TYPE       = SMPS
  PDN1_REGULATOR_EFFICIENCY = 0.85
  PDN1_OUT_P_NET            = +1V8      PDN1_OUT_N_NET = GND
  PDN1_IN_P_NET             = +5V       PDN1_IN_N_NET  = GND
```

Indexed channels appear as `U4#1`, `U4#2` in the viewer.

### Negative outputs

An inverting converter (+5 V in, -15 V out), a negative LDO (-18 V to
-15 V) or a negative bench supply gives a **negative `PDN_V`**, with OUT_P
on its rail and OUT_N on GND like any other output:

```text
U7 (+5 V to +15 V and -15 V):
  PDN_ROLE                 = REGULATOR
  PDN_REGULATOR_TYPE       = SMPS
  PDN_REGULATOR_EFFICIENCY = 0.85
  PDN_IN_P_NET             = +5V      PDN_IN_N_NET   = GND
  PDN1_V = 15                PDN1_OUT_P_NET = +15V   PDN1_OUT_N_NET = GND
  PDN2_V = -15               PDN2_OUT_P_NET = -15V   PDN2_OUT_N_NET = GND
```

- **Gain** is signed: `Vout / (Vin · η)` is negative for +5 V to -15 V,
  and the input draw comes out positive.
- **Loads** on the -15 V rail keep a positive `PDN_I` with `PDN_P_NET` on
  the rail. The solve turns their current round - on a negative rail it
  flows out of GND, through the load, into the rail. A load already written
  with a negative `PDN_I` stays as it is.
- **Limits are sizes**: a -15 V load that needs at least 14.5 V gets
  `PDN_MIN_V = 14.5`, and a regulator fed from -18 V gets its
  `PDN_VIN_MIN` / `PDN_DROPOUT` the same way. The report, the Nodes table
  and the Topology gauges check a negative rail in sizes ("nearer 0 V
  than PDN_MIN_V") and show its real voltages.
- **Topology**: leave `PDN_SMPS_TOPOLOGY` unset for an inverting
  converter - `INVERTER` is the motor / bridge-driver model (see
  [4.7](#inverter-motor--bridge-driver)).

The older form - `PDN_OUT_P_NET = GND`, `PDN_OUT_N_NET = VOUT_N` with a
positive `PDN_V`, and its loads written `P = GND`, `N = VOUT_N` - still
solves as before, but it makes GND look like a supplied rail, which hides
open-loop rails from the Run check. Prefer the negative `PDN_V` form.

## 4.3 Auto-gain from regulator type

When `PDN_GAIN` is omitted, set `PDN_REGULATOR_TYPE`:

| Type   | Initial `PDN_GAIN` | Adaptive eligible |
|--------|--------------------|-------------------|
| `LDO`  | `1.0`              | No                |
| `SMPS` | `PDN_V / (Vin_nom × η)` | Yes          |

For `SMPS`, **Vin_nom** is inferred from an upstream `SOURCE` or
`REGULATOR` whose output is declared on the same net name as
`PDN_IN_P_NET` (exact / instance-expanded names - undirected bridge groups
are not used to expand Vin lookup). Multi-channel child sheets that share
a local switch node name (`LX`) publish per-instance PCB nets (`LX.1`,
`LX.2`) and filter inductors annotated as `SERIES` (`LX` → `VDD_OUT`)
propagate voltage onto the instance rails (`VDD_5V0`, `VDD_12V`). Set
`PDN_REGULATOR_EFFICIENCY` to the datasheet value (default `1.0` = ideal).

Example - 3.3 V buck from a 5 V `SOURCE`:

```text
J1:
  PDN_ROLE  = SOURCE
  PDN_V     = 5
  PDN_P_NET = +5V
  PDN_N_NET = GND

U2:
  PDN_ROLE                  = REGULATOR
  PDN_REGULATOR_TYPE        = SMPS
  PDN_V                     = 3.3
  PDN_REGULATOR_EFFICIENCY  = 0.9
  PDN_OUT_P_NET             = +3V3
  PDN_OUT_N_NET             = GND
  PDN_IN_P_NET              = +5V
  PDN_IN_N_NET              = GND
```

Initial gain: `3.3 / (5 × 0.9) = 0.73`.

### Adaptive SMPS gain in the viewer

After the first solve, check **Adaptive SMPS gain** (*Properties >
Analysis > Model*) and press **Run**. The choice belongs to the design
and its result records it. To have new designs start with it on, tick it
under *Settings > Solver > Defaults for new designs*. FYPA iterates the SMPS gain using the **solved** input
voltage at the regulator pads (includes SERIES drop and input-side copper
IR drop). LDO regulators stay at `PDN_GAIN = 1.0`.

Import with auto-solve always runs a **single** pass; use the checkbox for
iterative refinement. The CLI equivalent is `--adaptive-regulator-gain`.

### Remote sense

A regulator whose feedback is taken at the load takes the same
`PDN_SENSE_DES` / `PDN_SENSE_N_DES` (and optional `*_PINS`) parameters as a
SOURCE, on its OUT nets: the solve holds `PDN_V` across the sense pads and
the OUT pins rise by the output copper's drop. See
[Remote sense](01-sources-and-sinks.md#remote-sense-pdn_sense_des).
For a regulator whose FB divider taps the rail at the far end, name the
divider's top resistor (and its pin on the OUT net) as the sense point.

The sense point may sit **behind SERIES parts**: an LDO sensing at the far
pin of a sense resistor, or past a ferrite or load switch. If the sense
part has no pad on the OUT net, FYPA follows the output through every part
annotated `PDN_ROLE=SERIES` (resistors, load switches and conducting
diodes, one or several in a row) and senses where it lands. The solve then
holds `PDN_V` at that pad exactly, and the OUT pins sit above it by the
drop across the parts and the copper. The report names the sense part,
and the command line's load summary lists the parts FYPA went through.
The same works for the return sense through a low-side shunt.

- Name the pin with `PDN_SENSE_PINS` when the sense part has pads on more
  than one of those nets (a sense resistor itself has one pad each side).
- The walk never crosses into the other output side or the regulator's
  input, so a load's GND pad is not taken as its + sense point.
- If no SERIES path joins the sense part to the OUT net, the regulator is
  not solved and the error says so. Check that the part is on this rail,
  and that every part between the output and the sense point has
  `PDN_ROLE=SERIES` with its resistance.
- This is for schematic parameters. A sense part in the Board editor or
  on the Sources & Sinks tab must still have a pad on the OUT net.

An editor regulator takes the same setting on the Board
(Step 6c of [Section 2.3](02-sources-and-sinks-editor.md#23-attaching-a-source-or-sink-to-a-component))
or on the [Sources & Sinks tab](05-viewer-tour.md#53-the-sources--sinks-tab).

### Quiescent current (`PDN_QUIESCENT`)

Regulators draw a small **standby current** from their input even when the
load is idle - LDO quiescent current (Iq) or an SMPS no-load draw. Set
optional `PDN_QUIESCENT` (or `PDNn_QUIESCENT` per channel) in the same
SI units as `PDN_I` on sinks (`5mA`, `0.005`, …). Omitted defaults to
zero.

The solver adds this as a **constant input current** on `PDN_IN_P_NET` /
`PDN_IN_N_NET`, in addition to the load-proportional `PDN_GAIN × I_out`
term. It increases IR drop on the input rail even when the output load
is zero.

On a multi-channel part, an unindexed `PDN_QUIESCENT` is a template like
every other unindexed parameter: **each** channel that doesn't set its own
draws it. That's right for a per-output standby current, but a datasheet
usually quotes the part's total. In that case, set it on one channel only
(`PDN1_QUIESCENT`). FYPA warns when an unindexed `PDN_QUIESCENT` reaches
more than one channel.

### Output tolerance (`PDN_V_TOL`, or `PDN_V_MIN` / `PDN_V_MAX`)

A regulator's output takes the same optional range as a SOURCE - see
[Source tolerance](01-sources-and-sinks.md#optional-source-tolerance---pdn_v_tol-or-pdn_v_min--pdn_v_max).
The loads on its output rail are then checked at the nominal and at the
ends of the range. The range belongs to this regulator alone: a tolerance
on the supply feeding it does not pass through to its output.

### Input headroom (`PDN_DROPOUT`, `PDN_VIN_MIN`, `PDN_VIN_MAX`)

A regulator only regulates while its input is high enough. Tell FYPA
what it needs and the solved input voltage is checked against it:

- **`PDN_DROPOUT`** - how far the input must stay above the output, in
  volts (`300mV`). The natural form for an LDO. The headroom is counted
  above the output's *maximum* when the output has a range, since a
  regulator at the top of its range needs the most input.
- **`PDN_VIN_MIN`** - the lowest input the part accepts, in volts, such
  as an undervoltage-lockout threshold. The natural form for a switcher.
  With both set, the stricter one applies.
- **`PDN_VIN_MAX`** - the highest input the part accepts.

The input is checked like a load: at the nominal, and in the worst case
when the supply feeding it has a tolerance (lowest against the minimum,
the lightly loaded rail at its highest against `PDN_VIN_MAX`). Either
failing is a **FAIL**. The limits show on the regulator's input pins in
the Nodes tab and on its *regulator input* row in the design report.

`PDN_DROPOUT` is an error on a `BOOST`, `BUCKBOOST` or `INVERTER`, whose
input need not sit above its output - use `PDN_VIN_MIN` there.

An LDO with neither `PDN_DROPOUT` nor `PDN_VIN_MIN` is reported as
UNCHECKED: its input voltage was calculated, but nothing says whether it
is enough.

## 4.4 Manual `PDN_GAIN` (advanced)

`PDN_GAIN` is the ratio of input current to output current. It depends
on the regulator topology:

| Regulator type            | `PDN_GAIN`                                       | Why                                                |
|---------------------------|--------------------------------------------------|----------------------------------------------------|
| **LDO** (linear)          | `1.0`                                            | Output current passes straight through from input. |
| **Buck, 100% efficient**  | `Vout / Vin`                                     | Power balance: `Vin · Iin = Vout · Iout`.          |
| **Buck, realistic**       | `(Vout / Vin) / efficiency`                      | Same, with efficiency divided in.                  |
| **Boost, 100% efficient** | `Vout / Vin`                                     | Same identity - input current is *higher* than output. |
| **Boost, realistic**      | `(Vout / Vin) / efficiency`                      | Same.                                              |

Worked numbers for the common cases:

- LDO any-to-any: `PDN_GAIN = 1.0`
- Ideal buck, 5 V → 3.3 V: `3.3 / 5 = 0.66`
- 90 % buck, 5 V → 3.3 V: `0.66 / 0.9 = 0.73`
- Ideal boost, 5 V → 12 V: `12 / 5 = 2.4`
- 85 % boost, 5 V → 12 V: `2.4 / 0.85 = 2.82`

When in doubt, the regulator's datasheet typically gives a typical or
worst-case efficiency curve - pick the operating point that matches
the load current you are analysing.

> `PDN_GAIN` is a **scalar**, not a function of operating point.
> FYPA's solve is linear, so the input/output current ratio is fixed
> for the whole solve. For a regulator whose efficiency varies
> significantly with load, run separate solves for each operating
> point with the corresponding `PDN_GAIN`.

## 4.5 A worked example

A board with a 5 V barrel-jack input feeding a 3.3 V LDO that supplies a
500 mA load:

```text
J1 (input connector):
  PDN_ROLE   = SOURCE
  PDN_V      = 5
  PDN_P_NET  = +5V
  PDN_N_NET  = 0V

U2 (3V3 LDO):
  PDN_ROLE           = REGULATOR
  PDN_REGULATOR_TYPE = LDO
  PDN_V              = 3.3
  PDN_QUIESCENT      = 5mA
  PDN_OUT_P_NET = +3V3
  PDN_OUT_N_NET = 0V
  PDN_IN_P_NET  = +5V
  PDN_IN_N_NET  = 0V

U5 (3V3 load):
  PDN_ROLE  = SINK
  PDN_I     = 500mA
  PDN_P_NET = +3V3
  PDN_N_NET = 0V
```

What the solver does with this:

- 500 mA flows out of U2's `+3V3` output pin into U5's `+3V3` input
  pins, through whatever `+3V3` copper exists between them. The drop
  on that copper is visible in the `+3V3` rail's heatmap.
- 500 mA also flows out of J1's `+5V` pin into U2's `+5V` input pin
  (`PDN_GAIN = 1.0` because it is an LDO). The drop on that copper is
  visible in the `+5V` rail's heatmap.
- An additional constant **5 mA** (`PDN_QUIESCENT`) is drawn from the
  `+5V` input regardless of load - it adds a small extra drop on the
  input copper even when U5 is removed from the schematic.

Replacing U2's role with `SOURCE` would leave the `+5V` rail at a flat
5 V everywhere - no current is modelled on its copper, so no drop. The
`+3V3` rail's drop would still solve correctly.

## 4.6 Multi-regulator topologies

A board with several regulators in series (e.g. a 12 V input → 5 V
buck → 3.3 V LDO chain) just chains REGULATOR directives:

```text
U2: REGULATOR  +12V → +5V   (PDN_GAIN = 0.5 for an 85% efficient buck)
U3: REGULATOR  +5V  → +3V3  (PDN_GAIN = 1.0 for an LDO)
```

The two regulators are independent directives. The solver propagates
current from each downstream SINK back through every upstream
regulator, so a 500 mA `+3V3` load shows as 500 mA on the `+5V` rail
between U2 and U3, and 250 mA on the `+12V` rail between J1 and U2
(via the buck's gain).

### DAC and driver outputs (`DRIVER`)

A DAC, laser or LED driver, or load switch passes its load's current
from a supply pin to an output pin. The load usually sits off the board,
at a connector. Two simpler models get this wrong:

- **A SINK on the DAC's supply pin** ("folding" the load in) loads the
  supply rail correctly, but no current flows on the output copper out to
  the connector.
- **A SINK at the connector with a SOURCE on the DAC output** puts current
  on the output copper, but the SOURCE is an ideal supply, so the DAC's
  supply rail never sees the load.

`PDN_ROLE = DRIVER` gets both right, and the load current is entered once,
as the load's `PDN_I`. Each DRIVER channel becomes:

- a **gain-1 regulator** on the host part. Its output pins (`OUT_*`) are
  held at `PDN_V`, and its supply pins (`IN_*`) draw exactly what the
  output delivers, plus `PDN_QUIESCENT`.
- a **SINK at the load**, drawing `PDN_I` from the pads of the
  `PDN_LOAD_DES` part(s) on the DAC's output net. The load returns to
  `PDN_LOAD_N_NET` on the same part (default: the DAC's `OUT_N` net,
  usually GND). Use `PDN_LOAD_N_PINS` to name the return pins instead.

| Parameter          | Example        | Meaning |
|--------------------|----------------|---------|
| `PDN_ROLE`         | `DRIVER`       | |
| `PDN_I`            | `200mA`        | Load current (required) |
| `PDN_V`            | `2`            | Output level (optional; defaults to the supply rail's voltage) |
| `PDN_IN_P_NET` / `PDN_IN_P_PINS` | `SOA_VDD` / `16` | Supply pin(s) |
| `PDN_IN_N_NET`     | `GND`          | Supply return |
| `PDN_OUT_P_NET` / `PDN_OUT_P_PINS` | `20` | Output pin(s) - one net per channel |
| `PDN_OUT_N_NET`    | `GND`          | Output reference |
| `PDN_LOAD_DES`     | `J3`           | Part(s) the load sits on |
| `PDN_LOAD_P_PINS`  | `29,30,31,32`  | Optional: narrow the load to these pins on the output net |
| `PDN_LOAD_N_NET` / `PDN_LOAD_N_PINS` | `QXX_R` / `51,54` | Optional: the load's return |
| `PDN_QUIESCENT`, `PDN_MIN_V`, `PDN_MAX_V`, `PDN_PIN_R` | | As on a REGULATOR / SINK |

`PDN_V` doesn't change the copper drops, because the load draws a fixed
current. It sets the absolute output level, the DAC's dissipation
(`(Vin - V) × I`), and the load's `PDN_MIN_V` / `PDN_MAX_V` checks. Left
out, the output sits at the supply rail's voltage (no headroom, no
dissipation), and an info line says so.

The load is found **by net**, not by designator: `PDN_LOAD_DES` picks
the pads of the named part that sit on this channel's output net. On a
repeated sheet, each DAC copy therefore loads the connector copy in its
own channel. Each output pin on its own net needs its own channel; use
`PDN_SPLIT = NET` (below) instead of typing them out.

DRIVER channels mix with the part's other channels like any role. Here a
DAC has two outputs and its own analog supply draw:

| Name          | Value       | Name             | Value   |
|---------------|-------------|------------------|---------|
| `PDN_ROLE`    | `DRIVER`    | `PDN_LOAD_DES`   | `J3`    |
| `PDN_V`       | `2`         | `PDN_IN_P_PINS`  | `16`    |
| `PDN_IN_N_NET`| `GND`       | `PDN_OUT_N_NET`  | `GND`   |
| `PDN1_I`      | `200mA`     | `PDN1_OUT_P_PINS`| `20`    |
| `PDN1_QUIESCENT` | `8mA`    |                  |         |
| `PDN2_I`      | `30mA`      | `PDN2_OUT_P_PINS`| `12`    |
| `PDN3_ROLE`   | `SINK`      | `PDN3_I`         | `28.5mA`|
|               |             | `PDN3_P_NET`     | `AVDD`  |
|               |             | `PDN3_N_NET`     | `GND`   |

The regulator and the load SINK both carry the host's label (`U19#1`).
A gain-1 REGULATOR channel plus a SINK at the connector is the same model
written out by hand, and it still works.

### One channel per net (`PDN_SPLIT = NET`)

A part with several outputs, or a connector with a load on each of
several pins, would otherwise need one channel per net.
`PDN<n>_SPLIT = NET` lists the pins once and lets FYPA make the
channels:

| Role                | Pins split           |
|---------------------|----------------------|
| SOURCE, SINK        | `PDN<n>_P_PINS`      |
| REGULATOR, DRIVER   | `PDN<n>_OUT_P_PINS`  |

The pins are grouped by the net each one sits on. Pins on the same net
stay together, so a load on four paralleled pins remains one load. The
first group stays on the channel; each further group becomes a new
indexed channel, numbered after the highest index the part already uses,
with the same role and parameters. The value is **not** divided:
`PDN_I = 30mA` over eight nets is eight 30 mA loads. `PDN_QUIESCENT`
stays on the original channel only. An info line lists the channels made
and their pins.

```text
J3:  PDN_ROLE = SINK   PDN_I = 30mA   PDN_SPLIT = NET
     PDN_P_PINS = 59,56,53,50,58,55,52,49     PDN_N_NET = QXX_R
→ eight 30 mA sinks, one per MZM net
```

## 4.7 External-FET SMPS (`PATH` + topology)

An integrated SMPS can put `PDN_IN_*` / `PDN_OUT_*` on the same IC: those
pads are the current boundaries. With **external** FETs, shunt, and
inductor, those boundaries sit on the path parts - not on the controller.
A plain `SERIES` chain `VIN → HS → L → HS → VOUT` would bridge two
voltage-forced rails and short them through RDSon.

FYPA keeps the same `VoltageRegulator` element, moves its ports to the
**inductor cut**, and stamps MOSFET / shunt path currents as multiples of
the regulator's output current. Without any `PATH` parts, behaviour is
unchanged (internal FETs on the controller).

A buck with an internal switch and a **diode** for its low side (a
non-synchronous buck) needs no `PATH` parts either. Annotate the diode
with `PDN_ROLE=FREEWHEEL` so that it, and not the switch pin, carries the
off-time share of the inductor current: see
[Section 3.5](03-series-elements.md#a-bucks-freewheel-diode-pdn_rolefreewheel).

### Controller (`REGULATOR`)

Keep the usual SMPS parameters (`PDN_V`, `PDN_REGULATOR_TYPE=SMPS`,
efficiency, `PDN_IN_*` / `PDN_OUT_*`, optional pins and quiescent). Add the
stage map:

| Parameter | Purpose |
|-----------|---------|
| `PDN_SMPS_TOPOLOGY` | `BUCK`, `BOOST`, `BUCKBOOST`, or `INVERTER` |
| `PDN_SW1_NET` / `PDN_SW2_NET` | Switch-node nets (buck-boost: both sides of L) |

Do **not** put RDSon, shunt R, or DCR on the controller - those live on
`PATH` parts.

### Path parts (`PDN_ROLE=PATH`)

On each FET, sense resistor, and inductor in the stage:

| Parameter | Purpose |
|-----------|---------|
| `PDN_ROLE` | `PATH` |
| `PDN_R` | RDSon, shunt, or inductor DCR |
| `PDN_P_PINS` / `PDN_N_PINS` / allowlists | Optional - drop gate or Kelvin pads |

FYPA classifies each part from pad-net intersection with the host stage
nets. One part is the **cut**: the one joining a switch node to `OUT_P`.
The regulator element replaces it, because it is the part that carries the
full output current - the inductor in a buck, the high-side FET in a boost,
the output-side high-side FET in a buck-boost. Parts reaching a ground net
from a switch node become averaged current legs; everything else is an
ordinary resistive bridge. Host binding is automatic when the part's
non-GND pads hit exactly one REGULATOR's stage nets. Set `PDN_SMPS_HOST`
only if that match is ambiguous.

Example - buck-boost controller with external FETs (generic nets):

```text
U2 (controller):
  PDN_ROLE                  = REGULATOR
  PDN_REGULATOR_TYPE        = SMPS
  PDN_SMPS_TOPOLOGY         = BUCKBOOST
  PDN_V                     = 24
  PDN_REGULATOR_EFFICIENCY  = 0.9
  PDN_IN_P_NET  = VIN     PDN_IN_N_NET  = GND
  PDN_OUT_P_NET = VOUT    PDN_OUT_N_NET = GND
  PDN_SW1_NET   = SW1     PDN_SW2_NET   = SW2

Q_HS_IN / Q_HS_OUT / Q_LS_* / R_SHUNT / L1:
  PDN_ROLE = PATH
  PDN_R    = <RDSon or shunt or DCR>
```

Rules of thumb:

- **The part between a switch node and `OUT_P`** is the cut - not a
  rail-merging `SERIES`. That is the inductor in a buck, but the high-side
  FET in a boost, whose inductor carries the *input* current instead.
- **Inductor (when it is not the cut), high-side and shunt** stay island
  bridges (`SERIES`-like); KCL settles their current.
- **Low-side** FETs must not `SERIES` SW to GND (that would short the
  switch node). FYPA stamps them as averaged current sources instead.
- Adaptive Vin senses at the HS_IN / input island, including FET and shunt
  drop.

### Multi-phase stages (`PDN_PHASE_NETS`)

A multi-phase buck or boost runs N power stages into one output. List every
phase's switch node on the controller, first phase first, in place of
`PDN_SW1_NET`:

```text
U2 (controller):
  PDN_ROLE           = REGULATOR
  PDN_REGULATOR_TYPE = SMPS
  PDN_SMPS_TOPOLOGY  = BUCK
  PDN_V              = 1.0
  PDN_PHASE_NETS     = SW_A, SW_B, SW_C
  PDN_IN_P_NET  = +12V    PDN_IN_N_NET  = GND
  PDN_OUT_P_NET = VCORE   PDN_OUT_N_NET = GND

Per phase: Q_HSx, Q_LSx, Lx as PDN_ROLE = PATH with PDN_R
```

Each phase's parts bind by its switch node, as for one phase, and each
phase needs its own output-side part (the inductor of a buck, the
high-side FET of a boost). FYPA keeps **one** regulator element and one
voltage equation - the controller's - and splits the output current
**equally** between the phases, which is what a multi-phase controller's
current balancing does: the element sits on the first phase's inductor
carrying 1/N, every other inductor carries 1/N from its switch node to the
output, and each low-side FET 1/N of a single stage's share. A multi-phase
buck-boost or inverter is not modelled.

Do not set up one REGULATOR per phase: N supplies holding one voltage at
one sense point have no single solution. FYPA refuses that with "both hold
their voltage between the same pads".

In the FYPA editor a multi-phase regulator is one REGULATOR row with
**Phase stages** and **Phase inductors** - see
[Section 2](02-sources-and-sinks-editor.md#23-attaching-a-source-or-sink-to-a-component).
There each phase is a power stage (its IN / GND pins) - or, for discrete
FETs, a high-side FET (IN) and a low-side FET (GND) - and an inductor (its
OUT pins), with the same equal sharing. The FETs' own resistance and the
switch-node copper are not modelled there; for that, use `PDN_PHASE_NETS`
with `PATH` parts in the schematic.

### `INVERTER` (motor / bridge driver)

Same switch-stage idea, different gain: the DC bus is not stepped to a
second `PDN_V`. Use `PDN_SMPS_TOPOLOGY=INVERTER` with one `OUT_*` channel
per phase, and a positive `PDN_V` per phase. Do not model the stage as
`BUCKBOOST`.

An inverting DC-DC converter (+5 V in, -15 V out) is **not** an
`INVERTER`: the inverter's input current ignores the input voltage, so
it would draw a third of what the converter really takes from +5 V.
Leave `PDN_SMPS_TOPOLOGY` unset for it.

Internal FETs need no `PATH` parts. **External HS/LS FETs are not yet
supported on an `INVERTER` host** - a `PATH` bound to one is an error
rather than a silent omission, because the phase net would otherwise solve
with its only conductive path missing.

## 4.8 Troubleshooting

| Message or symptom                                                 | Likely cause                                                                | Fix                                                                          |
|--------------------------------------------------------------------|------------------------------------------------------------------------------|------------------------------------------------------------------------------|
| `REGULATOR has four terminals, use PDN_OUT_P_NET / PDN_OUT_N_NET / PDN_IN_P_NET / PDN_IN_N_NET` | A `PDN_NET` or `PDN_P_NET` / `PDN_N_NET` was used on a REGULATOR.            | Use the four `PDN_OUT_*` / `PDN_IN_*` net parameters.                        |
| `REGULATOR on U2: missing PDN_GAIN or PDN_REGULATOR_TYPE`            | Neither manual gain nor regulator type was set.                               | Add `PDN_REGULATOR_TYPE=LDO` or `SMPS` (and `PDN_REGULATOR_EFFICIENCY` for SMPS), or set `PDN_GAIN` explicitly. |
| Input rail still solves to a flat voltage everywhere                | The regulator was added as a `SOURCE`, not a `REGULATOR`.                   | Change `PDN_ROLE` to `REGULATOR` and add the input-side net parameters.      |
| Output voltage in the solve is not `PDN_V`                          | A SINK on the output rail has its `PDN_P_NET` mis-spelled, so the rail has no closed loop and the solver falls back to a degenerate result. | Check spelling against the PCB netlist (see [1.5](01-sources-and-sinks.md#15-pre-import-checks)). |
| `PATH stage with SW1/SW2 needs exactly one inductor`                | No unique SW1↔SW2 inductor PATH, or SW2 aliased so L looked like HS_OUT.   | Annotate L as `PATH` with pads on SW1 and SW2; fix stage nets.               |
| `PATH … matches multiple regulators; set PDN_SMPS_HOST`           | Pad nets hit more than one stage.                                           | Set `PDN_SMPS_HOST` to the controller designator.                            |
| `… both hold their voltage between the same pads`                  | Two supplies sense or drive the same points - usually one REGULATOR per phase of a multi-phase stage. | Use one REGULATOR with `PDN_PHASE_NETS`, or remove / move one supply.        |
| `no PATH part joins phase … to OUT_P`                              | A phase in `PDN_PHASE_NETS` has no annotated inductor (buck) or output-side FET (boost). | Annotate that phase's part as `PDN_ROLE=PATH`.                               |
| `… must be >= 0 - voltage limits are sizes`                        | A negative `PDN_MIN_V` / `PDN_MAX_V` / input limit, written for a negative rail. | Write the size: `14.5`, not `-14.5`.                                         |

## Next steps

- For series elements (fuses, ferrites, sense resistors) on a rail,
  see [Section 3 - Series elements](03-series-elements.md).
- For a full tour of the viewer panels, tables, and modes, see
  [Section 5 - The viewer tour](05-viewer-tour.md).

> A regulator that is not in the schematic can be added in the FYPA
> editor as a REGULATOR row, negative outputs included - see
> [Section 2](02-sources-and-sinks-editor.md#23-attaching-a-source-or-sink-to-a-component).

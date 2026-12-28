# PDN parameter reference

Every `PDN_*` parameter FYPA reads from an Altium schematic or a KiCad symbol
field. You only need this page when you annotate the schematic; the same
setup can be done inside FYPA with the editor mode and the Topology tab, with
no schematic changes (see the [user guide](user-guide/README.md)). For an
Allegro design that is the only way, since FYPA does not read its schematic.

## Roles

Annotate your Altium schematic with `PDN_*` parameters on the components that
define the power-delivery topology:

| Role         | Required parameters                                                                                     | What it means                                                         |
|--------------|---------------------------------------------------------------------------------------------------------|-----------------------------------------------------------------------|
| `SOURCE`     | `PDN_V`, `PDN_P_NET`, `PDN_N_NET` - *or* `PDN_V`, `PDN_NET`                                              | Voltage source (e.g. a connector pin or regulator)            |
| `SINK`       | `PDN_I`, `PDN_P_NET`, `PDN_N_NET` - *or* `PDN_I`, `PDN_NET`                                              | Current sink  (e.g. an IC load)                   |
| `SERIES`     | `PDN_R`, `PDN_P_NET`\*, `PDN_N_NET`\*; for a diode also `PDN_VF`, optional `PDN_VF_CURVE` (`P` = anode, `N` = cathode) | Series resistance / fuse / ferrite / inductor DCR (rail bridge), or a diode. See [Diodes](user-guide/03-series-elements.md#35-diodes-pdn_vf). |
| `FREEWHEEL`  | `PDN_DUTY`, `PDN_P_NET` (anode, ground), `PDN_N_NET` (cathode, the switch node); optional `PDN_SMPS_HOST`, `PDN_R` | A non-synchronous buck's freewheel diode, bound to its `REGULATOR`. See [A buck's freewheel diode](user-guide/03-series-elements.md#a-bucks-freewheel-diode-pdn_rolefreewheel). |
| `PATH`       | `PDN_R`; optional pin filters; optional `PDN_SMPS_HOST`                                               | External-FET SMPS path (HS/LS/shunt/L) - bound to a REGULATOR stage   |
| `REGULATOR`  | `PDN_V`, `PDN_REGULATOR_TYPE`, `PDN_REGULATOR_EFFICIENCY`, optional `PDN_QUIESCENT` - *or* `PDN_GAIN`, plus `PDN_OUT_*` / `PDN_IN_*` nets; for external FETs also `PDN_SMPS_TOPOLOGY` and `PDN_SW1_NET` / `PDN_SW2_NET`, or `PDN_PHASE_NETS` for a multi-phase stage | On-board regulator (LDO / buck / boost / inverter) - models BOTH input and output rails  |
| `DRIVER`     | `PDN_I` (the load current), `PDN_OUT_*` / `PDN_IN_*` nets or pins, `PDN_LOAD_DES`; optional `PDN_V`, `PDN_QUIESCENT`, `PDN_LOAD_P_PINS`, `PDN_LOAD_N_NET` / `PDN_LOAD_N_PINS` | DAC / driver output: the load's current crosses the output copper to the `LOAD_DES` part **and** is drawn from the supply pin. See [DAC and driver outputs](user-guide/04-regulators.md#dac-and-driver-outputs-driver). |

Optional two-terminal helpers (SOURCE / SINK):

| Parameter | Purpose |
|-----------|---------|
| `PDN_P_PINS` / `PDN_N_PINS` | Restrict which pads on the host (or DES-listed parts) couple |
| `PDN_P_DES` / `PDN_N_DES` | Pull that terminal's pads from other designators only (host not auto-included); for multi-connector / banana-style sources. On a part placed several times, each placement uses the listed part's copy that shares its net, else its sheet |
| `PDN<n>_SPLIT = NET` (`SOURCE`, `SINK`, `REGULATOR`, `DRIVER`) | One channel per net of the channel's `P_PINS` (`OUT_P_PINS` for REGULATOR / DRIVER), same value on each. See [One channel per net](user-guide/04-regulators.md#one-channel-per-net-pdn_split--net) |
| `PDN_SENSE_DES` / `PDN_SENSE_N_DES` (`SOURCE`, `REGULATOR`) | Remote sense: the part(s) whose pads on the output P / N net the supply regulates at (usually the load), or on a net joined to it through `SERIES` parts; optional `PDN_SENSE_PINS` / `PDN_SENSE_N_PINS`. The output pins then rise by the drop on the way. See [Remote sense](user-guide/01-sources-and-sinks.md#remote-sense-pdn_sense_des). |
| `PDN_PIN_R` (`SINK`) | Package pin-to-pin resistance in ohms, used to share current between a multi-pin terminal's pads. Defaults to 100 mΩ - see *Properties → Analysis → Model → Multi-pin coupling resistance*. Set it per part when you know the package: a large BGA's supply grid is far lower than a leadframe's. |

\* `PDN_P_NET` and `PDN_N_NET` are optional for `SERIES` on a 2-pin part - the
tool auto-infers them from the component's pad connectivity.

Add `PDN_ROLE` on the component (e.g. `PDN_ROLE=SOURCE`) and the required parameters for that role. 
For 2-pin parts the tool can auto-infer `PDN_P_NET` /
`PDN_N_NET` from connectivity; for ICs you'll need to set them explicitly.

Pads on a rail net are collected automatically. To keep enable/signal ties
off the terminal - especially on multi-rail ICs in a SchLib - set part-wide
`PDN_PINS_ONLY` (optional `PDN_EXTRA_PINS` adds to that list on the instance;
EXTRA alone is the full allowlist). Per-terminal `PDN_P_PINS` / `PDN_N_PINS`
still override one terminal; `PDN_IGNORE` / `PDN_IGNORE_PINS` fine-tune
exclusions. See
[Restricting which pins may join](user-guide/01-sources-and-sinks.md#restricting-which-pins-may-join-allowlist)
in the user guide.

### `SINK` - minimum-voltage check (`PDN_MIN_V`)

A `SINK` can carry an optional `PDN_MIN_V` parameter giving the **minimum
acceptable rail voltage at the part's P pins**. The viewer's *Nodes* tab adds
*Min V*, *Margin* and *Status* columns: margin is the per-pin measured voltage
minus `PDN_MIN_V`, and rows with a negative margin are highlighted in red
(`Status = FAIL`). Sinks without `PDN_MIN_V` show `-` in those columns; the
check is purely a post-solve report, it doesn't change what the solver does.

```text
U5 (3V3 load):
  PDN_ROLE  = SINK
  PDN_I     = 500mA
  PDN_P_NET = +3V3
  PDN_N_NET = 0V
  PDN_MIN_V = 3.2        # fail if any +3V3 pin drops below 3.2 V
```

Indexed multi-channel sinks support `PDN<n>_MIN_V` per channel, the same way
`PDN<n>_I` works.

Every voltage limit (`PDN_MIN_V`, `PDN_MAX_V`, `PDN_DROPOUT`,
`PDN_VIN_MIN`, `PDN_VIN_MAX`) is a **size** - a distance from 0 V - so it
is never negative. On a negative rail a -15 V load that needs at least
14.5 V says `PDN_MIN_V = 14.5`; the checks then run on the rail's sizes and
the report shows its real, negative voltages. A negative limit is an error.

### Supply tolerance and worst-case checks

Optional, and none of it changes the solve - it runs at the nominal `PDN_V`.

| Parameter | On | Purpose |
|-----------|----|---------|
| `PDN_V_TOL` | `SOURCE`, `REGULATOR` | Output tolerance: `5%`, `50mV`, `+3/-5%` |
| `PDN_V_MIN` / `PDN_V_MAX` | `SOURCE`, `REGULATOR` | The same as explicit limits in volts (use instead of `PDN_V_TOL`, not with it) |
| `PDN_MAX_V` | `SINK` | Maximum acceptable voltage at the part's P pins |
| `PDN_DROPOUT` | `REGULATOR` | Headroom the input needs above the output |
| `PDN_VIN_MIN` / `PDN_VIN_MAX` | `REGULATOR` | Lowest / highest input the part accepts |

With a tolerance on the supply, every load is checked **at the nominal and in
the worst case**, and fails if either fails. Sinks draw a fixed current, so a
supply at its minimum lowers every point on its rail by the same amount: the
worst-case low is the solved voltage minus `nominal − minimum`, compared with
`PDN_MIN_V`. The worst-case high is the lightly loaded rail (no drop) with the
supply at its maximum, compared with `PDN_MAX_V`. A regulator's input is
checked the same way against its dropout and input limits. See
[Source tolerance](user-guide/01-sources-and-sinks.md#optional-source-tolerance---pdn_v_tol-or-pdn_v_min--pdn_v_max)
and [Input headroom](user-guide/04-regulators.md#input-headroom-pdn_dropout-pdn_vin_min-pdn_vin_max).

### Single-net (point-to-point) check - `PDN_NET`

Sometimes a net has no return reference at all - tracing power from a
connector to a high-side switch, say, where the switch has only a supply
pin. For that case give a `SOURCE`/`SINK` a single `PDN_NET` instead of the
`PDN_P_NET` / `PDN_N_NET` pair:

```text
J1 (connector feeding VBATT):     U3 (high-side switch input):
  PDN_ROLE = SOURCE                 PDN_ROLE = SINK
  PDN_V    = 12V                    PDN_I    = 5A
  PDN_NET  = VBATT                  PDN_NET  = VBATT
```

The directive then has one terminal on PCB copper; its other terminal is an
ideal 0 Ω return, so the result reflects only that net's copper voltage drop
- the point-to-point IR drop you're after. (`PDN_PINS` overrides the pad set,
the way `PDN_P_PINS` / `PDN_N_PINS` do for two-terminal directives.)

Rules:

- `PDN_NET` and `PDN_P_NET` / `PDN_N_NET` are mutually exclusive on one
  directive - giving both, or neither, is an error.
- A single-net analysis still needs a closed loop: at least one `SOURCE`
  **and** one `SINK` on the same net (a lone one is an "open loop" error).
- Single-net mode is `SOURCE` / `SINK` only - `SERIES` bridges two nets and
  `REGULATOR` has four terminals.
- Every `SOURCE` and `SINK` that shares a net must use the same mode; a group
  can't mix single-net and two-terminal directives. Independent groups may
  use different modes in the same solve.


### Multi-channel directives

`SOURCE`, `SINK`, `REGULATOR`, and `SERIES` roles support multiple
independent channels on a single part. Channels are addressed by appending
a positive integer to `PDN` in the parameter prefix:

| Channel | SOURCE / REGULATOR | SINK | SERIES | Net params (examples) |
|---------|-------------------|------|--------|------------------------|
| legacy  | `PDN_V` | `PDN_I` | `PDN_R` | `PDN_P_NET`, `PDN_OUT_P_NET`, … |
| 1       | `PDN1_V` | `PDN1_I` | `PDN1_R` | `PDN1_P_NET`, `PDN1_OUT_P_NET`, … |
| 2       | `PDN2_V` | `PDN2_I` | `PDN2_R` | `PDN2_P_NET`, … |
| …       | … | … | … | … |

REGULATOR channels also require the four `PDN<n>_OUT_*` / `PDN<n>_IN_*` net
(or pin) parameters per channel (IN may be inherited from unindexed
`PDN_IN_*`; see templates below).

The legacy unindexed channel and any number of indexed channels can coexist
as independent directives when the unindexed form has its own terminals.
Indices are sparse - gaps are allowed (e.g. just `PDN_V` + `PDN2_V`). A
channel is present when its value parameter or a channel-defining terminal
is set; unset indexed params inherit from the matching unindexed
`PDN_*` template. The part-wide `PDN_ROLE` is the **default** role for every
channel - a channel can override it with `PDN<n>_ROLE` (see [Mixed-role
parts](#mixed-role-parts-a-source-and-a-sink-on-one-component) below).

**Templates:** the unindexed form stays a real directive alongside indexed
channels only when it is a channel in its own right - its **own** value
parameter *and* a *complete* terminal set (both P and N for
SOURCE/SINK/SERIES; both `OUT_*` sides for REGULATOR). Otherwise unindexed
`PDN_*` values are defaults only and no legacy directive is emitted. A
shared `PDN_N_NET = GND` or `PDN_IN_*` alone is a template, and so is a
complete `PDN_P_NET` + `PDN_N_NET` pair with the values on `PDN1_I` /
`PDN2_I`. Unindexed `PDN_NET` / `PDN_PINS` with its own value is a complete
single-net channel and is kept alongside indexed channels.
Indexed-only parts (`PDNn_ROLE` without `PDN_ROLE`) always treat unindexed
values as templates when indexed channels exist.

Inheritance is scoped to the part-wide role: a channel that overrides it
with `PDN<n>_ROLE` reads nothing from the template, so a SERIES channel on
a SINK part cannot pick up the sink's nets. The two terminal forms are also
atomic - a channel that names `PDN1_P_NET` / `PDN1_N_NET` never inherits a
shared `PDN_NET`, and vice versa. Example - shared SERIES resistance:

```text
SW1:
  PDN_ROLE   = SERIES
  PDN_R      = 0.05
  PDN1_P_NET = VIN_A     PDN1_N_NET = VOUT_A
  PDN2_P_NET = VIN_B     PDN2_N_NET = VOUT_B
```

Example - a SINK with three independent supply rails:

```text
U7 (multi-rail IC load):
  PDN_ROLE   = SINK
  PDN_I      = 500mA     PDN_P_NET  = +3V3   PDN_N_NET  = GND
  PDN1_I     = 250mA     PDN1_P_NET = +1V8   PDN1_N_NET = GND
  PDN2_I     = 50mA      PDN2_P_NET = +5V    PDN2_N_NET = GND
```

Example - a PMIC with two regulator outputs on one symbol:

```text
U4:
  PDN_ROLE       = REGULATOR
  PDN_V          = 3.3       PDN_GAIN = 0.9
  PDN_OUT_P_NET  = +3V3      PDN_OUT_N_NET = GND
  PDN_IN_P_NET   = +5V       PDN_IN_N_NET  = GND
  PDN1_V         = 1.8       PDN1_GAIN = 0.85
  PDN1_OUT_P_NET = +1V8      PDN1_OUT_N_NET = GND
  PDN1_IN_P_NET  = +5V       PDN1_IN_N_NET  = GND
```

The Properties tab and the Nodes-tab table label indexed channels as
`U7#1`, `U7#2` so they're easy to tell apart from the legacy `U7` channel.

For `SERIES`, auto-inferred P/N nets (2-pin parts) apply only when the
part carries a single channel; multi-channel SERIES requires explicit
`PDNn_P_NET` / `PDNn_N_NET` or `PDNn_P_PINS` / `PDNn_N_PINS` per channel.

On **repeated schematic sheets** (Altium `REPEAT`), `PDN_*_NET` may use
the local child-sheet net label; FYPA maps each PCB instance to its slot
net via pin connectivity (not via `ChannelDesignatorFormatString`). See
[User guide - Local net names](user-guide/01-sources-and-sinks.md#local-net-names-hierarchical--reused-sheets).
Different values per placement go either on the part itself as
`PDN[<sheet>]_*` keys (see
[Per-instance directives](#per-instance-directives-one-part-several-sheet-placements)
below) or on each sheet symbol as `PDN_<Designator>_*` (e.g. `PDN_J1_I`) -
see
[Per-instance overrides on sheet symbols](user-guide/01-sources-and-sinks.md#per-instance-overrides-on-sheet-symbols).
The sheet-symbol overrides also apply when the shared role/nets live only on
the PCB (Blanket / ECO) and the per-instance value is on the sheet symbol.

### Per-instance directives (one part, several sheet placements)

When a child sheet is placed more than once, every placement shares the same
schematic part and therefore the same parameters. If each copy needs its own
voltage, gain, current or net, add per-instance keys to the part, keyed by
the **sheet-symbol designator** it sits under:

| Form | Meaning |
|------|---------|
| `PDN[<sheet>]_<Key>` | `PDN_<Key>` for the placement(s) under sheet symbol `<sheet>` |
| `PDN<n>[<sheet>]_<Key>` | The same for indexed channel `n` (`PDN<n>_<Key>`) |
| `PDN[<a>/<b>]_<Key>` | Only under sheet `<b>` inside sheet `<a>` (a path; `\` also works) |

`<Key>` is any normal PDN suffix: `V`, `I`, `R`, `GAIN`, `ROLE`, `P_NET`,
`OUT_P_NET`, `REGULATOR_EFFICIENCY`, and so on. Unbracketed `PDN_*` keys stay
the defaults for every placement, and a bracketed key replaces its default
only on the placements it selects. This is the same idea as indexed channels,
except that the index is the sheet instead of a channel number.

Example - one buck-module sheet placed four times on the power page, as
sheet symbols `1V0D`, `1V8D`, `3V3D` and `5V6`, with the regulator `U31` on
the child sheet:

```text
U31 (on the shared child sheet):
  PDN_ROLE             = REGULATOR
  PDN_REGULATOR_TYPE   = SMPS      PDN_REGULATOR_EFFICIENCY = 0.85
  PDN_IN_P_NET         = +12V      PDN_IN_N_NET  = GND
  PDN_OUT_N_NET        = GND
  PDN[1V0D]_V          = 1.0       PDN[1V0D]_OUT_P_NET = VOUT_1V0D
  PDN[1V8D]_V          = 1.8       PDN[1V8D]_OUT_P_NET = VOUT_1V8D
  PDN[3V3D]_V          = 3.3       PDN[3V3D]_OUT_P_NET = VOUT_3V3D
  PDN[5V6]_V           = 5.6       PDN[5V6]_OUT_P_NET  = VOUT_5V6
  PDN[5V6]_GAIN        = 0.5
```

This yields four regulators, `U31_1V0D` … `U31_5V6`, each with its own
output voltage and output net. Three of them compute gain from type and
efficiency, and `U31_5V6` uses the fixed gain.

**How a sheet is matched.** FYPA reads each placement's sheet path from the
PCB's `SOURCEHIERARCHICALPATH` (e.g. `Main\PWR\1V0D`), dropping the top-level
document, so the path above is `PWR` → `1V0D`.

- A selector matches when its segments appear in that path, in order and
  next to each other. `[1V0D]` and `[PWR/1V0D]` both select `U31_1V0D`.
- `[PWR]` selects every placement under the `PWR` sheet.
- Repeated sheets (`REPEAT(SL8M,0,7)`) are selected by their channel name.
  `[SL8M3]` is one module, `[SL8M3/RADC]` is the RTD ADC in that module
  only, and `[RADC]` is the RTD ADC in every module.
- Matching ignores case.
- When the PCB has no hierarchical path, FYPA falls back to the names of the
  sheet symbols bound through `SOURCEUNIQUEID`.

**Which value wins.**

1. The part's plain `PDN_*` keys are the defaults.
2. Bracketed keys that select the placement replace them. Among those, a
   longer path wins over a shorter one, and between equal lengths the one
   that matches deeper wins. So `[SL8M3/RADC]` beats `[RADC]`, which beats
   `[SL8M3]`.
3. A sheet-symbol override `PDN_<Designator>_<Key>` for the same placement
   wins over both. If it disagrees with a bracketed key, FYPA warns.

**Modelling only some placements.** Put the role in brackets, e.g.
`PDN[1V0D]_ROLE = REGULATOR`, with no plain `PDN_ROLE`. Only the selected
placements become directives, and the others are left out of the model. A
bracketed `ROLE` can also change one placement's role, just like a
sheet-symbol `PDN_<Designator>_ROLE`.

**Diagnostics.**

- A bracketed key that selects none of the part's placements is ignored
  with a warning. The warning lists the sheet paths the part actually has,
  so a typo or a renamed sheet symbol shows up.
- An empty selector (`PDN[]_V`) is reported in the same way.
- A misspelt key inside brackets (`PDN[1V0D]_VOLTS`) gets the usual
  *unknown PDN parameter* warning.

**Part or sheet symbol?** Both give the same result, so choose by where you
want the numbers to live:

- **On the part** (`PDN[<sheet>]_*`): all of a part's per-placement values
  sit together, so they are easy to review in one place. The child sheet
  then names its parents, though, so reusing it in another project, or
  renaming a sheet symbol, leaves keys that select nothing (and FYPA warns
  about them).
- **On the sheet symbol** (`PDN_<Designator>_*`): the child sheet stays
  generic, and each placement's values travel with its sheet symbol.

Bracketed keys are read from Altium schematic parts and from PCB-pushed
(Blanket / ECO) parameters. KiCad projects carry no sheet path for FYPA to
match, so there they are not supported yet.

### Mixed-role parts (a source and a sink on one component)

`PDN_ROLE` is the part-wide **default** role, but any channel may override
it with `PDN<n>_ROLE`. That lets a single physical part carry channels of
different roles - the case where **one component is both a source and a
sink**.

The motivating example is a DAC: its supply pins **sink** current from the
power rails, while its outputs pass their loads' current from its PVDD pin
out to a connector (**DRIVER**). Put the part's majority role on `PDN_ROLE`
and override only the channels that differ:

```text
U7 (DAC):
  PDN_ROLE   = SINK                                    # part-wide default
  PDN_I      = 80mA    PDN_P_NET  = AVDD      PDN_N_NET  = GND
  PDN1_I     = 20mA    PDN1_P_NET = DVDD      PDN1_N_NET = GND
  PDN2_ROLE  = DRIVER                                  # this channel overrides
  PDN2_I     = 50mA    PDN2_OUT_P_NET = DAC_OUT0  PDN2_OUT_N_NET = GND
                       PDN2_IN_P_NET  = PVDD      PDN2_IN_N_NET  = GND
                       PDN2_LOAD_DES  = J4
  PDN3_ROLE  = DRIVER
  PDN3_I     = 20mA    PDN3_OUT_P_NET = DAC_OUT1  PDN3_OUT_N_NET = GND
                       PDN3_IN_P_NET  = PVDD      PDN3_IN_N_NET  = GND
                       PDN3_LOAD_DES  = J4
```

Here channels 0-1 are sinks (AVDD, DVDD supplies) and channels 2-3 are
drivers (the two DAC outputs, each loaded at J4). Each channel's effective
role decides which value parameter marks it present (`PDN<n>_V` for a
SOURCE/REGULATOR channel, `PDN<n>_I` for SINK / DRIVER, `PDN<n>_R` for SERIES)
and which net/pin parameters it reads. `PDN<n>_ROLE` must be one of
`SOURCE`, `SINK`, `SERIES`, `REGULATOR`, `DRIVER`, `PATH`, `FREEWHEEL`.

Notes and pitfalls:

- **Uniform parts need nothing new.** Two sinks are still just
  `PDN_ROLE = SINK` + `PDN_I` / `PDN1_I` - you only write `PDN<n>_ROLE` for
  the channels that diverge from the default. Existing designs are
  unaffected.
- **Mix roles across *different* nets.** A SOURCE and a SINK on the *same*
  net of one part simply feed current straight back into each other. The
  mixed-role scheme is for channels on distinct nets (e.g. a supply rail vs
  a DAC output).
- **A genuine input→output converter is a `REGULATOR`, not a mixed part.**
  If the part draws on an input rail and supplies a *derived* output rail
  (with a current gain between them), model it with a single `REGULATOR`
  channel - see below - rather than a hand-paired SOURCE + SINK.
- **Don't model a DAC output as a `SOURCE`.** A SOURCE is an ideal supply:
  it carries the load's current on the output copper, but the DAC's own
  supply rail never sees it. `DRIVER` sets the current once (`PDN_I`, at the
  load) and draws it from the supply pin too.
- **`PDN_QUIESCENT` on a multi-channel part** is a template like any other
  unindexed parameter, so each channel draws it. Put a part-total figure on
  one channel only (`PDN1_QUIESCENT`). FYPA warns when an unindexed
  QUIESCENT reaches several channels.

### `SOURCE` vs `REGULATOR` - when to use which

A `SOURCE` represents a supply *edge* - the voltage just appears on the
specified net and the solver assumes whatever is upstream of it is infinite.
Use it for a connector pin, a battery terminal, or any spot where you don't
care what's upstream.

A `REGULATOR` represents an *on-board regulator* (LDO, buck, etc.) - it
pins its output net at `PDN_V` AND pulls current from its input net
proportional to the output current. Use it when both the input AND the
output rail are part of the PDN you're analyzing, so you can see the
voltage drop the regulator causes on its input side too.

Set `PDN_REGULATOR_TYPE` (`LDO` or `SMPS`) and optionally
`PDN_REGULATOR_EFFICIENCY` to auto-compute gain, or set `PDN_GAIN` manually.
Use **Adaptive SMPS gain** in the viewer (or `--adaptive-regulator-gain` on
the CLI) to refine SMPS gain from the solved input voltage.

External FETs: put `PDN_SMPS_TOPOLOGY` (`BUCK` / `BOOST` / `BUCKBOOST` -
not `INVERTER`, which is internal-FET only) and switch-node nets on the
controller; mark FETs / shunt / L as `PDN_ROLE=PATH` with `PDN_R`. Host
binding is automatic among controllers that declare a switch stage;
`PDN_SMPS_HOST` is only a disambiguation fallback. A multi-phase `BUCK` or
`BOOST` lists every phase's switch node in `PDN_PHASE_NETS` instead of
`PDN_SW1_NET`. See
[External-FET SMPS](user-guide/04-regulators.md#47-external-fet-smps-path--topology).

A negative output (an inverting converter's -15 V) is `PDN_V = -15` with
`PDN_OUT_P_NET` on the -15 V net and `PDN_OUT_N_NET` on GND; leave
`PDN_SMPS_TOPOLOGY` unset. Its loads keep a positive `PDN_I` with `P` on
the -15 V net: the solve turns their current round (it flows out of GND,
through the load, into the rail). See
[Negative outputs](user-guide/04-regulators.md#negative-outputs).

| Regulator type            | Gain                                              |
|---------------------------|---------------------------------------------------|
| LDO                       | `1.0`                                             |
| SMPS (initial)            | `Vout / (Vin_nom × efficiency)`                   |
| SMPS (adaptive re-solve)  | `Vout / (Vin_solved × efficiency)`                |

Worked example - a board with a 5V connector input feeding a 3V3 LDO:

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
  PDN_OUT_P_NET = +3V3
  PDN_OUT_N_NET = 0V
  PDN_IN_P_NET  = +5V
  PDN_IN_N_NET  = 0V

U5 (3V3 load - your IC):
  PDN_ROLE  = SINK
  PDN_I     = 500mA
  PDN_P_NET = +3V3
  PDN_N_NET = 0V
```

With this setup the solver models 500 mA flowing from `+3V3` into U5
(showing drop on the +3V3 copper between U2 and U5) AND 500 mA being
drawn from `+5V` into U2 (showing drop on the +5V copper between J1
and U2). Replacing U2 with a `SOURCE` would zero out that second drop
because no current would flow through the +5V copper.

If every rail on your board comes in pre-regulated (no on-board
regulators), you'll never need `REGULATOR` - `SOURCE` for inputs and
`SINK` for loads is the whole story.

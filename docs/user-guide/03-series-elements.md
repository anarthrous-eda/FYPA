# 3. Series elements - fuses, ferrites, sense resistors

A `SERIES` directive tells FYPA that a real part bridges two nets with a
known resistance. Common examples:

- A **fuse** (DC resistance from the datasheet).
- A **ferrite bead** (DC resistance - FYPA solves DC, not AC).
- A **sense / shunt resistor** (the value printed on the part).
- A **0 Ω jumper** (use the actual measured resistance, not zero - see
  the note below).
- An **inductor's DCR** (the DC resistance of the windings).
- A **diode** in a supply path (a forward drop as well as a resistance -
  see [3.5](#35-diodes-pdn_vf)).

Without a `SERIES` directive, FYPA sees two unconnected nets and the
solver cannot push current between them. With a `SERIES` directive, the
two nets are bridged by a lumped resistance, current flows, and the
voltage drop across the part shows up in the solve.

## 3.0 Altium Net Ties (automatic)

Altium **Net Tie** / **Net Tie (No BOM)** symbols (`Component Kind` on the
schematic part) deliberately short two or more nets. FYPA detects that
kind and auto-bridges the nets with a low-Ω short so they merge in the
FEM - you do **not** need `PDN_ROLE=SERIES` on every Net Tie.

- Override: if the Net Tie already carries any `PDN_*` parameter (for
  example an explicit `SERIES` with a measured resistance, or incomplete
  PDN fields), the auto-bridge is skipped and your annotation wins.
- `0R` resistors and wire links (a zero value such as `0`, `0R`, `0R0`,
  `JUMPER`, or an empty value on a jumper / solder-bridge footprint) are
  auto-bridged the same way, even with `Component Kind = Standard`.
- The kind is read from the PCB footprint as well as the schematic
  symbol, so a Net Tie that only exists on the board (added by ECO, or a
  board opened without its schematics) is bridged too.
- Every auto-bridge is logged. Look for `auto-bridged A <-> B` in
  **Properties -> Annotation log**: that line is your check that the tie
  shorted the nets you expected, not (say) a rail to ground. When the
  bridge cannot be worked out, the reason is logged as a **warning** and
  that tie is left unbridged - auto-detected ties never fail a load or
  `fypa annotations`, because you did not annotate them. Annotate the
  part with explicit `PDN_*` parameters to take over.

## 3.0a Low-value resistors (automatic)

An unannotated resistor whose value is **at or below 100 mΩ** is modelled
as `SERIES` with **its own value** as `PDN_R`. This is mostly for current-sense
shunts. Unlike a Net Tie, the two nets stay separate, so the shunt's drop
shows up in the solve, and a regulator downstream of it can still find its
input voltage through it.

- The value comes from the part's `Resistance` parameter on any part, or
  from `Value` / `Val` / `Comment` on an `R`-designator part. It must be
  ohms and nothing else (`5mR`, `0R005`, `0.005`, `5 mΩ`). Anything else
  (`500mA`, `10uF`, `600R@100MHz`) is ignored.
- Only parts with exactly two pads on two different nets are modelled.
  Otherwise the part is skipped and a warning says why.
- Any `PDN_*` parameter on the part turns this off for that part, and your
  annotation wins.
- The limit is per project: **Bridges** tab, *Auto-SERIES resistors up to
  … Ω*, saved in the `.fypa`. Set it to `0` to turn the feature off.
  *Disable auto-bridge* on a row turns it off for that one part.
- A value at or below 0.6 mΩ still merges the two nets, the same as a `0R`
  link.
- Every auto-SERIES part is logged in **Properties -> Annotation log** as
  `auto-modelled as SERIES`.

The two nets are inferred from the pads, so the part has no direction.
Regulator Vin inference can still cross it, but only when the path is
unambiguous. Annotate the part with `PDN_P_NET` (supply side) and
`PDN_N_NET` (load side) to state the direction explicitly.

> Read [Section 1](01-sources-and-sinks.md) first if you have not - the
> parameter mechanics (where to add them, hiding them, library-symbol
> defaults) are the same.

## 3.1 The parameter shape

| Parameter   | Purpose                                                  | Example   |
|-------------|----------------------------------------------------------|-----------|
| `PDN_ROLE`  | `SERIES`                                                 | `SERIES`  |
| `PDN_R`     | The DC resistance in ohms (must be > 0)                  | `0.01`    |
| `PDN_P_NET` | The net on one side of the part - *optional for 2-pin parts* | `+5V_RAW` |
| `PDN_N_NET` | The net on the other side - *optional for 2-pin parts*   | `+5V`     |

For the resistance, which side is `P` and which is `N` makes no
difference; the model is symmetric. It **does** matter for regulator Vin
inference, which treats `P` as upstream (the supply side) and `N` as
downstream. If an SMPS regulator is fed through this part, put the
supply-side net in `PDN_P_NET`. The labels also appear in the viewer
("voltage on the `P` side of F1 is X V").

> A SERIES resistance of zero is rejected - the solver would treat it as
> a short and merge the two nets, which defeats the purpose of having a
> SERIES directive. For a true 0 Ω jumper, enter a small but realistic
> value (the link's measured resistance, typically a few milliohms).

## 3.2 Annotating a 2-pin part

Example: a 10 mΩ sense resistor **R7** between `+5V_RAW` (from the
input connector) and `+5V` (downstream of the resistor).

Select R7, open the Parameters panel, and add:

| Name        | Value     |
|-------------|-----------|
| `PDN_ROLE`  | `SERIES`  |
| `PDN_R`     | `0.01`    |

The P / N nets are inferred from the two pads' connectivity - FYPA sees
R7's pad 1 on `+5V_RAW`, pad 2 on `+5V`, and uses those automatically.

Save the schematic. R7 is now a bridge between the two rails, and FYPA
will report the IR drop across it (≈ 5 mV at 500 mA) in the solve.

## 3.3 Annotating a 3+ pin part

For a part with more than two pads (e.g. a fused power switch, a
common-mode choke), the auto-inference cannot pick the right two
terminals. Add `PDN_P_NET` and `PDN_N_NET` explicitly:

| Name        | Value          |
|-------------|----------------|
| `PDN_ROLE`  | `SERIES`       |
| `PDN_R`     | `0.05`         |
| `PDN_P_NET` | `+12V_IN`      |
| `PDN_N_NET` | `+12V_FUSED`   |

FYPA will then collect every pad on the part that is on `+12V_IN` as
the P terminal, every pad on `+12V_FUSED` as the N terminal. The
remaining pins (e.g. an enable line on a power-switch IC) are
ignored.

## 3.3.1 Multi-channel SERIES

A part with several independent series paths (e.g. a 4-channel ferrite
bead array) uses indexed parameters, the same way multi-rail SINKs use
`PDN1_I` / `PDN1_P_NET`:

| Channel | Value | Net / pin params |
|---------|-------|------------------|
| legacy  | `PDN_R` | `PDN_P_NET`, `PDN_N_NET` (auto-infer OK on 2-pin) |
| 1       | `PDN1_R` | `PDN1_P_NET`, `PDN1_N_NET` or `PDN1_P_PINS` / `PDN1_N_PINS` |
| 2       | `PDN2_R` | … |

Unindexed `PDN_*` values are **templates** for indexed channels: `PDNn_X`
wins when set, otherwise `PDN_X` is used. When indexed channels exist and
the unindexed form does not carry its own `PDN_R` **and** a complete P/N
(or pin) pair, the legacy channel is not emitted - a shared `PDN_P_NET` or
`PDN_R` alone is template-only.

A shared side inherited this way is a real connection: it bridges its nets
in the series graph the same way an explicit `PDN<n>_P_NET` would, so
downstream regulator Vin inference and rail grouping see it.

Auto-inference from pad connectivity applies only when the part carries
**one** SERIES channel. With two or more channels you must name each
channel's nets or pin overrides explicitly.

Example - shared resistance, two net pairs (multi-pin switch / ferrite):

```text
SW1:
  PDN_ROLE    = SERIES
  PDN_R       = 0.05
  PDN1_P_NET  = VIN_A     PDN1_N_NET = VOUT_A
  PDN2_P_NET  = VIN_B     PDN2_N_NET = VOUT_B
```

Example - shared P-side net, per-channel N side:

```text
SW1:
  PDN_ROLE    = SERIES
  PDN_R       = 0.05
  PDN_P_NET   = VIN
  PDN1_N_NET  = VOUT_A
  PDN2_N_NET  = VOUT_B
```

Example - per-channel resistance and pin overrides:

```text
FB1:
  PDN_ROLE    = SERIES
  PDN1_R      = 0.1
  PDN1_P_PINS = 1
  PDN1_N_PINS = 2
  PDN2_R      = 0.1
  PDN2_P_PINS = 3
  PDN2_N_PINS = 4
```

The viewer labels indexed channels `FB1#1`, `FB1#2`, and so on.

## 3.4 What changes in the viewer

Once a SERIES directive is in place:

- The two nets of **that instance** are treated as **one rail** in the
  side panel - the solver propagates current from a source on one side
  to a sink on the other through the lumped resistor. On repeated
  sheets, a local label such as `P_IN` still resolves per room; it does
  **not** merge rails across rooms that share the same local name but
  are not connected on the PCB.
- A SERIES marker is drawn on the board at the part location.
- The Nodes tab shows the voltage on each side of the SERIES part, and
  hovering over the marker reports the current through it.

> SERIES is also available in editor mode - see
> [Section 2.3](02-sources-and-sinks-editor.md#23-attaching-a-source-or-sink-to-a-component).
> Editor SERIES is component-bound only (it bridges two real pads on
> the same part) and uses an SI-units value (`0.01` for 10 mΩ).

## 3.4 Repeated sheets and local net names

On hierarchical designs with **repeated sheet symbols** (Altium
`REPEAT(...)`), use the **local** net label from the child sheet in
`PDN_P_NET` / `PDN_N_NET` - not the flattened PCB name (`VCC_EFUSE.4`).
FYPA maps each PCB instance to its slot net via schematic pin
connectivity. See [Section 1.5 - Local net names](01-sources-and-sinks.md#local-net-names-hierarchical--reused-sheets)
for the full explanation, VIP example, and troubleshooting table.

Auto-inference of P/N nets on 2-pin SERIES parts (Section 3.2) works per
PCB instance the same way: each repeated `R63.N` infers from its own
pads. Rail grouping follows the same rule: a shared local name does not
create a rail bridge between rooms whose copper is separate on the PCB.

## 3.5 Diodes (`PDN_VF`)

A diode in a supply path (reverse-polarity protection, a diode-OR of two
supplies) is a `SERIES` part with a forward drop. Add `PDN_VF`:

| Parameter      | Purpose                                                        | Example                   |
|----------------|----------------------------------------------------------------|---------------------------|
| `PDN_ROLE`     | `SERIES`                                                       | `SERIES`                  |
| `PDN_VF`       | Forward drop in volts (must be > 0)                            | `0.45`                    |
| `PDN_R`        | Slope resistance in ohms while it conducts (must be > 0)       | `0.05`                    |
| `PDN_P_NET`    | The **anode** net                                              | `+5V_IN`                  |
| `PDN_N_NET`    | The **cathode** net                                            | `+5V`                     |
| `PDN_VF_CURVE` | Optional: the datasheet forward curve, `amps:volts` points separated by `;` | `0.1:0.30;1:0.45;10:0.70` |

Unlike a resistor, a diode has a direction: `P` is the anode and `N` the
cathode. Give both nets (or `PDN_P_PINS` / `PDN_N_PINS`) even on a 2-pin
part. Left to auto-inference, `P` is simply the first of the part's two
pads as FYPA reads them, which may be the cathode. A multi-channel part
takes `PDN1_VF` / `PDN1_VF_CURVE` beside `PDN1_R`.

**While it conducts**, the diode is the straight line `V = Vf + I × R`
from anode to cathode: with the values above, 2 A drops
0.45 + 2 × 0.05 = 0.55 V. Take `PDN_VF` and `PDN_R` from a line drawn
through the datasheet curve around the current you expect.

**With `PDN_VF_CURVE`** you do not have to pick that line. FYPA solves,
reads the diode's current, moves the line to touch the curve at that
current and solves again, until line and curve agree within 0.1 mV.
Between its points the curve is read straight in log current, and beyond
its ends along its first or last two points. It needs two or more points
with positive, distinct currents, and is only read when `PDN_VF` is set
(`PDN_VF` and `PDN_R` are then the first guess).

**Solved as open.** After each solve FYPA compares the voltage from anode
to cathode with the diode's forward drop. If it is lower by more than
0.1 mV the diode cannot be conducting (the line would put current through
it backwards), so it is replaced by 1 MΩ with no forward drop and the
board is solved again. A diode opened this way is closed again if a later
solve puts more than its forward drop across it. This is how a diode-OR
solves: with 5 V and 3.3 V each feeding one rail through a diode, the 5 V
diode carries the load and the 3.3 V diode is solved as open. FYPA says so:

```text
Diode D2 is reverse-biased: solved as open (no current through it)
```

The warning is in **Properties -> Annotation log** and in the design
report. The part reads `open (reverse-biased)` under **Properties -> PDN
directives**, and its two nets are no longer joined into one rail.

### A buck's freewheel diode (`PDN_ROLE=FREEWHEEL`)

A non-synchronous buck has a diode where a synchronous one has its
low-side FET. While the switch is off, the inductor current comes up from
ground through that diode into the switch node, not out of the regulator's
switch pin. Declare the regulator's output at its switch pin
(`PDN_OUT_P_NET` = the switch node), the inductor as a `SERIES` part from
the switch node to the output rail, and the diode as:

| Parameter       | Purpose                                                       | Example |
|-----------------|---------------------------------------------------------------|---------|
| `PDN_ROLE`      | `FREEWHEEL`                                                   | `FREEWHEEL` |
| `PDN_DUTY`      | The duty cycle D = Vout / Vin (between 0 and 1)               | `0.208` |
| `PDN_P_NET`     | The **anode** net (ground)                                    | `GND`   |
| `PDN_N_NET`     | The **cathode** net: the switch node, the regulator's `OUT_P` | `SW`    |
| `PDN_SMPS_HOST` | Optional: the regulator's designator, when the cathode net is the switch node of more than one regulator channel | `U1` |

Averaged over a switching period the switch pin then delivers D of the
output current and the diode 1 - D, from its anode pads into the switch
node. The inductor carries all of it and the input current is unchanged.
A 24 V to 5 V buck at 2 A (D = 0.208) puts 0.417 A through the switch pin
and 1.583 A through the diode. Without the annotation the switch pin
carries the whole 2 A and the diode's ground copper none.

### Limits

- **An open diode is 1 MΩ, and a load is a fixed current.** A load whose
  only supply is through a diode solved as open still draws its current
  through that 1 MΩ, and its rail reads about a megavolt below the supply
  for every amp. The usual cause is `PDN_P_NET` and `PDN_N_NET` the wrong
  way round.
- No reverse leakage other than that 1 MΩ, and no reverse breakdown: a
  Zener or TVS diode is not modelled.
- `PDN_VF` and the curve are the numbers you enter. They do not follow the
  board temperature or the electro-thermal solve.
- A `PDN_VF` of zero or less is ignored without a message, and the part is
  then a plain resistor.
- The diode loop stops after 12 solves. If a diode is still off its curve
  or still changing state, the log says `Diodes did not converge within 12
  iterations` (with adaptive SMPS gain on, `Adaptive SMPS gain did not
  converge within 12 iterations`) and the last solve is shown.
- The FYPA editor has no forward drop: a SERIES part added there has a
  resistance only.
- A freewheel diode's forward drop is not modelled: it only carries its
  share of the current. An optional `PDN_R` on it is the resistance of its
  connection only.
- `PDN_DUTY` is the number you enter. It is not worked out from the solved
  voltages and adaptive SMPS gain does not change it.
- One freewheel diode per regulator, and only on a regulator with
  `PDN_REGULATOR_TYPE=SMPS` that has no `PATH` parts (an external-FET stage
  models its own low side, see
  [Section 4.7](04-regulators.md#47-external-fet-smps-path--topology)).

## 3.6 Troubleshooting

| Message or symptom                                       | Likely cause                                                                | Fix                                                                          |
|----------------------------------------------------------|------------------------------------------------------------------------------|------------------------------------------------------------------------------|
| `PDN_R must be positive`                                  | `PDN_R = 0` or a negative value.                                            | Enter a small positive resistance (milliohms is fine).                       |
| `SERIES on R7: ambiguous nets - please set PDN_P_NET / PDN_N_NET` | A 3+ pin part with auto-inference, or a 2-pin part with both pads on the same net. | Add `PDN_P_NET` and `PDN_N_NET` explicitly.                                  |
| `multi-channel SERIES requires explicit PDNn_P_NET / …` | Two or more `PDNn_R` channels without per-channel nets or pin overrides. | Add `PDNn_P_NET` / `PDNn_N_NET` or `PDNn_P_PINS` / `PDNn_N_PINS` for each channel. |
| `component … has no pad on net …` on a `SERIES` part | `PDN_P_NET` / `PDN_N_NET` name a net none of this part's pads sit on. | Match the parameter to the PCB net on each pad, or use a [local net name](01-sources-and-sinks.md#local-net-names-hierarchical--reused-sheets) on repeated sheets. |
| `net … could not be resolved as a local schematic net` on a repeated sheet | Flattened PCB name used instead of the local child-sheet label. | Use the local name (e.g. `VCC_EFUSE`, not `VCC_EFUSE.4`). |
| The two nets are still not connected in the solve         | The SERIES part was placed on the schematic but does not actually bridge the two nets on the PCB. | Check the PCB netlist: each pad of the SERIES part must be on the corresponding net. |
| `Diode D2 is reverse-biased: solved as open (no current through it)` | The solve put less than `PDN_VF` across the diode, anode to cathode. Expected for the idle supply of a diode-OR. | If the diode should conduct, check that `PDN_P_NET` is its anode net and `PDN_N_NET` its cathode net. |
| A rail behind a diode reads about a megavolt negative     | Its load's only supply is through a diode solved as open (see [3.5](#35-diodes-pdn_vf), Limits). | Usually `PDN_P_NET` / `PDN_N_NET` are swapped on the diode.                  |
| `PDN_VF_CURVE=… - expected two or more amps:volts points with positive, distinct currents` | The curve has one point, a current of zero or less, or text that is not `amps:volts`. | Give two or more points such as `0.1:0.30;1:0.45;10:0.70`.                   |
| `FREEWHEEL on D1: its cathode is not on the switch node (OUT_P) of …` | The diode's `PDN_N_NET` is not the net of its regulator's `PDN_OUT_P_NET`. The diode is left out. | Put the regulator's `PDN_OUT_P_NET` on the switch node and the diode's `PDN_N_NET` on the same net. |
| `PDN_DUTY must be between 0 and 1`                        | `PDN_DUTY` on a `FREEWHEEL` diode is not a fraction.                         | Enter Vout / Vin, e.g. `0.208` for 5 V from 24 V.                            |

## Next steps

- For on-board regulators (LDO / buck) that pin an output rail's
  voltage while pulling current from an input rail, see
  [Section 4 - Regulators](04-regulators.md).
- For a full tour of the viewer panels, tables, and modes, see
  [Section 5 - The viewer tour](05-viewer-tour.md).

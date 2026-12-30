# How FYPA Models PDN Impedance Z(f)

This document describes the **Impedance** tab: what it computes, which inputs
it takes and where they come from, and what it deliberately does not model.

It is the third and last of the classic PDN parameters from TI application
note **SWPA222A**, after DC resistance
([via_resistance_model.md](via_resistance_model.md)) and capacitor loop
inductance ([cap_loop_inductance.md](cap_loop_inductance.md)). It is the one a
designer actually signs off on, and it is only meaningful *because* of the
other two: every capacitor's series resonance sits where its **mounted** loop
inductance puts it, not where its datasheet ESL alone would.

The lumped model lives in [fypa/caploop/impedance.py](../fypa/caploop/impedance.py)
and [fypa/caploop/packages.py](../fypa/caploop/packages.py). The
position-dependent levels - quasi-static and plane solve - live in
[fypa/acpdn/](../fypa/acpdn/) and are described in
[Three levels](#three-levels) below; the user-facing walkthrough is
[user-guide/11-ac-impedance.md](user-guide/11-ac-impedance.md).

## Three levels

| Level | Model | Position | Resonances |
|---|---|---|---|
| Lumped | Every branch in parallel (this document) | No | No |
| Quasi-static | Static plane-pair inductance, resistance and capacitance between every port ([cavity.py](../fypa/acpdn/cavity.py), no modes) | Yes | No |
| Plane solve | The plane pair as a lossy 2-D cavity, by modal expansion | Yes | Yes |

**The plane-pair equation.** Between a rail plane and its return plane, the
inter-plane voltage obeys `∇·(∇V / Z_ser) − Y_sh·V = −J` with
`Z_ser = jωμ0h + Z_s,rail + Z_s,return` (plane inductance plus each plane's
skin-effect surface impedance, `1/(σt)` at DC) and
`Y_sh = jωε0εr(1 − j·tanδ)/h`. On the same P1 triangles the DC solver uses this
is `(K/Z_ser + Y_sh·M)V = I` ([pdnsolver/fem.py](../pdnsolver/fem.py)).

**Why modal.** Every frequency shares the same real `K` and `M`, so one
eigen-decomposition `Kφ = λMφ` gives `V = Z_ser Σ φφᵀI/(λ + Z_ser·Y_sh)` at
all frequencies. The constant mode of each island is the plane capacitance,
handled exactly; modes above twice the top of the sweep are folded into a
static correction (the full static solution minus the kept modes' static
parts). Only real factorisations are needed, which keeps PARDISO usable.

**Ports.** Each capacitor, the regulator and each probe is a finite-size
equipotential port over its escape vias. The outline of each port is meshed,
as a pad is in the DC solve, so the plane inductance between ports follows the
via radius and agrees across the three accuracy settings (within 2.3 % of the
analytic double sum; [validation.md](validation.md)). Branches attach as shunt
admittances: `Z_loaded = (1 + Z·Y_b)⁻¹Z`. Changing a capacitor, a group model
or a case changes only `Y_b`, so it needs no new field solve.

**Validation.** [tests/test_acpdn_engine.py](../tests/test_acpdn_engine.py)
checks the solver against the analytic rectangular-cavity double sum
(transfer impedance within 5 % to 1.2 GHz, resonances within 1 %), the plane
capacitance, the low-frequency limit, reciprocity and the network reduction.

**What changes from the lumped model.** The quasi-static level adds the planes'
own spreading resistance and inductance between the regulator, each capacitor
and the probe, so its low-frequency floor is the regulator *plus* the plane
resistance to that probe, and its curves differ from probe to probe.

## The target mask (SWPA222A §4)

```
Z_target = V_rail · ripple% / I_transient
```

held from DC up to **F_MAX** - the frequency beyond which adding capacitors no
longer brings |Z| down, because plane spreading and package inductance
dominate. Both the ripple budget and the transient current are yours to
declare; FYPA reads the rail's nominal voltage from its `PDN_ROLE=SOURCE`
directive. A rail with no declared transient current has no mask (`Z_target` is
infinite) and the tab says so rather than inventing one.

## The model

Everything sits in parallel between the rail and its return, seen from the IC:

| Branch | Impedance | Sets |
|---|---|---|
| Each capacitor | `ESR + jω(ESL + L_mount) + 1/(jωC)` | the mid-band |
| The VRM | `R + jωL` | the DC floor |
| The plane pair | `1/(jωC_plane)` | the high-frequency tail |

```
Z(f) = 1 / Σ 1/Z_k
```

Two branches that are inductive and capacitive at the same frequency form a
parallel tank: the admittances nearly cancel and |Z| spikes. Those
**anti-resonances**, not the individual minima, are what a decoupling strategy
lives or dies by, so the tab finds them, marks the worst three, and colours any
that breach the mask.

On a typical rail with several dozen capacitors the model reproduces the
textbook shape: a flat VRM floor, a VRM-versus-bulk peak in the hundreds of
kHz, a bulk-versus-ceramic peak in the MHz range, and an inductive rise past
the last self-resonance.

### Where each input comes from

* **C** - parsed from the part's Altium parameters (the Capacitors tab's
  `C (µF)` column), or the per-part override typed into that cell. A capacitor
  with neither is excluded, and said so.
* **L_mount** - the best tier FYPA has for that part: Tier 3 if the cavity
  solve has run, else Tier 2, else the Tier-1 closed form. Press **Compute
  Tier 2/3** on the Capacitors tab and the impedance plot redraws against the
  better numbers.
* **ESL, ESR** - the package library, overridable per part (below).
* **C_plane** - `ε0·εr·A/h` over the rail's dominant reference cavity, using
  the area of the *intersection* of the two planes and the **Dk extracted from
  the stackup**. When the stackup carries no Dk the tab falls back to 4.5 and
  labels the value as such rather than quietly pretending.
* **VRM R, L** - yours to declare, per rail.

Every input above the plot persists per rail in the `.fypa` project file.

## The capacitor library

A capacitor's own ESL and ESR are properties of the *component*, not the board,
so no amount of layout extraction can produce them. Rather than demand a vendor
S-parameter model per part, FYPA ships cited typical values
([fypa/acpdn/library.py](../fypa/acpdn/library.py)), shown on the **Cap
Models** tab's Library page with their source and a confidence rating:

* **MLCC ESL per case size**, from the Intel/Altera PDN Tool 2.0 library where
  it has a value (0201 0.30, 0402 0.40, 0603 0.50, 0805 0.60, 1206 1.00 nH),
  Xilinx UG483 for 1210, and estimates for 01005, 1812, 2220 and the
  reverse-geometry sizes. The other published figures for each size are
  listed beside it: they disagree by up to 3x, mostly because of the
  measurement fixture.
* **MLCC ESR by capacitance**, interpolated on log capacitance from the same
  Intel table (for example 0402: 161 mΩ at 1 nF, 28 mΩ at 100 nF, 7 mΩ at
  4.7 µF). One ESR per case size is right near 100 nF and off by up to 6x at
  1 nF. The Intel digits were read from the user guide's screenshots and are
  marked unverified until checked against the spreadsheet.
* **Tantalum ESL by EIA case letter** (KYOCERA AVX; Vishay's figures listed
  as the alternative) and a starting ESR per case marked *check datasheet*,
  because tantalum ESR is a property of the part number.
* **Polymer and aluminium**: one example per family; aluminium electrolytic
  ESL by can diameter (Vishay) where the footprint gives the diameter.

Capacitors are grouped by type, package and value (or package only), and a
group can hold several candidate models with one in use. Resolution order for
each part: per-part override, then the group's model, then the library.

The MLCC package table (Cap Models > Library) still edits a whole case size:
an edited ESL applies to every part of the size, and an edited ESR replaces
the by-value lookup with that one value. Only edited sizes are written to the
project file, so a project that never touched a value inherits later
revisions of the built-in defaults.

These place a rail's anti-resonances within roughly a factor of two, which is
what a first-pass review needs. **For a sign-off number, set the groups that
set the minimum** from the vendor's model.

### Package detection, and what "SMD only" means

The case size is parsed from the footprint name. FYPA recognises:

* a bare imperial code (`C_0402_SL`, `0603`);
* a bare metric code with optional suffix letters (`1005B`, `1608C`, `1608C-HD`);
* an explicit metric suffix (`C_0402_1005Metric`);
* IPC-7351 land names (`CAPC1608X90N`, whose digits are always metric).

Note that `0603` is both an imperial code *and* the metric code for an 0201.
For that ambiguous pair (`0402` / `0603`), the **Case size convention**
setting - on both the Capacitors and Impedance tabs, one project-wide value -
decides how a bare code is read:

| | bare `0402` / `0603` | metric-only codes (1005, 1608, 3216, …) |
|---|---|---|
| **Auto** (default) | imperial, unless the name marks it otherwise | read as metric |
| **Metric** | metric - so `C0603` is an 0201 | read as metric |
| **Imperial** | imperial | not case codes at all; the part is unsupported |

Under Auto, a name that spells out an imperial land pattern (`C_0402_SL`,
`C0402`) stays imperial. Choosing **Metric** or **Imperial** overrides that
heuristic - it exists to guess which convention a library uses, and an
explicit choice answers the question.

Names that already state their units are never overridden: IPC-7351 land
names (`CAPC1608X90N`) and explicit suffixes (`C_0402_1005Metric`) classify
the same under all three settings.

Pad geometry from the layout is always in millimetres - only the **name**
convention affects classification and how the Pkg column is labelled.

**Only SMD chip packages are supported.** A tantalum D-case brick, an
electrolytic, anything through-hole - none has a case-size code, and none has an
ESL a table could predict. Those capacitors are listed with `-` in the `Pkg`
column and **excluded from the impedance model with a stated reason**, never
silently defaulted.

### Per-part overrides

Four cells on the Capacitors tab are editable per part, all by double-click.
An overridden cell is outlined, shown in bold and marked with a pencil icon, and carries a
tooltip naming the value it replaced; clearing an override restores that value.

| Cell | Editor | Empty / `(automatic)` restores |
|---|---|---|
| `C (µF)` | value entry | the value parsed from the part's parameters |
| `Pkg` | case-size picker | the case size detected from the footprint name |
| `ESL (nH)` | value entry | the package library default |
| `ESR (mΩ)` | value entry | the package library default |

**`C (µF)`** takes a bare number in µF, or a number with its own unit -
`100n`, `4.7uF`, `220pF`. A suffix always wins over the column's unit, so
`100n` is 100 nF and never 100 µF. Use it for a part whose `Comment` no
heuristic can read, and for the effective capacitance after DC-bias and
temperature derating (see [What is not modelled](#what-is-not-modelled)).

**`Pkg`** offers every case size in the library plus `(automatic)`. It is the
one-click fix for a footprint whose name the parser reads wrongly or not at
all: pinning the case size gives the part the library's ESL and ESR, where
`ESL`/`ESR` overrides would have to be typed and sourced. Choosing the case
size that detection *already* found stores nothing, so a later footprint
rename is still free to change it. The canonical imperial key is what
persists, never the metric display label, so the choice survives a change of
**Case size convention**.

**`ESL (nH)` / `ESR (mΩ)`** pin the parasitics themselves. Supplying both is
the way to admit a capacitor with no case size at all - a tantalum brick, an
electrolytic - where the picker has nothing to offer.

Overrides live on the same per-designator record as the include and target
choices, so setting one never disturbs another.

## Probe locations and package loading

A probe can sit at the PCB plane, supply pad or die. Via inductance lies
between plane and pad. Series package R and L connect pad to die. The die
capacitor shunts the die to the return. Every enabled probe defines an
independent branch. Choosing another point moves the stimulus and voltage
measurement while keeping the physical load in place.

Let `Z` be the board matrix at the plane connections, `S` the diagonal
series impedances from plane to each chosen point and `D` the diagonal
series impedances all the way to the dies. With diagonal die admittances
`Y`, the die currents `J` for unit port injections satisfy

```text
[I + Y (Z + D)] J = Y (Z + S)
Z_loaded = (Z + S) (I - J)
```

A row is the observed voltage and a column is the current injection.
All entries use this same circuit, including transfers between different
reference points. The solver works with the active capacitor rows, even
when probes share a plane node. The lumped solver uses the corresponding
single-node reduction. A board-only export omits the IC branches and
retains only the series path up to the chosen board reference.

## What is not modelled

* **Plane resonances** (lumped level). The lumped model cannot see the board
  becoming a cavity a half-wavelength across; the plane-solve level does.
* **Cap↔cap mutual inductance** (lumped level). The quasi-static and plane
  levels include it through the shared plane pair.
* **Coupling between plane pairs** is modelled by the distributed levels as
  series via inductance at via clusters (each via at its own position,
  coupled to the others in its cluster), not by a full 3-D field solve; via barrel resistance between pairs is left out.
* **Skin effect** in capacitor ESR. Dielectric loss (DF/ωC) is modelled, and
  MLCC DC-bias loss is estimated from capacitance per volume (see the user
  guide, *Model depth*); temperature and ageing losses are 0 unless entered
  per group. Override `C (µF)` on the part, or enter the vendor's figure on
  Capacitor Models, when the estimate is not good enough.
* **Internal IC detail** beyond the entered package R and L and shunt die
  capacitance. Mutual coupling between packages and distributed on-die
  networks are outside this model.
* The regulator defaults to a series R + L preset for its type, marked
  *assumed* (the band below its loop bandwidth is not judged). The Impedance
  tab's *Advanced* VRM settings add phases, the four-element model and an
  imported output impedance.

## Reading the plot

* The **blue trace** is |Z(f)| for the selected rail.
* The **red dashed line** is `Z_target`, drawn only as far as F_MAX (the dotted
  vertical).
* **Triangles** mark the worst three anti-resonances below F_MAX - red if they
  breach the mask, amber otherwise.
* **Show individual capacitors** overlays each branch faintly, which is how you
  find out *which* two parts are forming a given peak.

The summary line under the plot states the verdict. When the mask is missed it
reports the frequency at which |Z| **first** breaches it - the honest reading of
how far the decoupling actually holds - rather than only the worst peak.

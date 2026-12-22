# KiCad_CapMounting: check FYPA's capacitor inductances yourself

This board is for people who want to test FYPA before they trust it. One 0402
capacitor is mounted **five ways**, from vias in its pads to a long thin
trace. The inductance of each mounting is known from **FastHenry**, a 3D
field solver from MIT that shares nothing with FYPA. The answers are printed
on the board. On its own at the right is a small DC structure with an answer
from another solver, **Elmer**: a trace into a component's pad, where FYPA
reads low.

Four layers, 100 x 60 mm, 1 oz (35 µm) copper: pads and traces on Top, a VDD
plane 0.2 mm below them, a GND plane 0.1 mm below that. Vias have 0.3 mm
drills.

## In short

| | Mounting | FastHenry | FYPA | Error |
|---|---|---|---|---|
| C1 | vias in the pads | 0.286 nH | 0.271 nH | -5.4 % |
| C2 | vias off the pad ends | 0.655 nH | 0.656 nH | +0.2 % |
| C3 | vias beside the pads | 0.427 nH | 0.431 nH | +1.0 % |
| C4 | vias on both sides of each pad | 0.256 nH | 0.259 nH | +1.3 % |
| C5 | 1 mm of 0.2 mm trace to each via | 1.112 nH | 1.151 nH | +3.5 % |

| | DC structure | Elmer | FYPA | Error |
|---|---|---|---|---|
| LEAD_PAD | 0.3 mm trace into a component's pad, 1 A | 3.467 mV | 3.214 mV | -7.3 % |

**FYPA is within 4 % on four and 5 % low on C1.** Low is the side to watch:
the real mounting is a little worse than FYPA says. The study allows 25 % for a
mounting.

**It puts all five in the right order.** Vias on both sides of each pad (C4)
are the best, by 10 % over vias in the pads (C1); FYPA has it as 4 %. Do not
trust it to choose between two good mountings a few percent apart.

**This board has changed FYPA.** When it was made, C3, C4 and C5 read 11 to
13 % high, and C1 and C4 were in the wrong order. FYPA took the current as a
straight strip to each via and the copper as flat. Now the current spreads
over the pads as it will, and the sides of the copper count.

**What the inductance figure is.** From the capacitor's pads, along the traces,
down the vias and through the plane pair to U1. It leaves out two things: the
capacitor's own ESL, and U1's own vias. **It is not a column in FYPA.** You
add three lines of a tooltip, as shown next. Do not compare the numbers on the
board with L1 or L3 directly: both hold something else as well.

## How to read it in FYPA

1. Open `KiCad_CapMounting.kicad_pro` (or the `.kicad_pcb`) and press **Run**.
   The source and the load come with the design.
2. FYPA must be in **AC + DC** mode, which is the default. The button at the
   right-hand end of the menu bar shows the mode and changes it.
3. Open the **Capacitors** tab and press **Run capacitor check**. Five rows
   appear.
4. Press **Compute Tier 2/3**, above the table. It takes a second or two and
   fills in the columns **L2** and **L3**.
5. Rest the pointer on a cell in the **L3 (nH)** column. For C1 it says:

   ```text
   Full cap→plane→IC loop:
     escape (both pads): 0.045 nH
     cap vias: 0.115 nH
     cavity spreading (FEM): 0.111 nH
     IC via pair ×1: 0.227 nH
   ```

6. **Add the first three lines.** That is the figure to compare. Or take the
   last line, 0.227 nH for every capacitor here, off the L3 column.

All of it, in nH:

| | escape | cap vias | cavity spreading | **the three together** | IC via pair (not checked) | L3 column |
|---|---|---|---|---|---|---|
| C1 | 0.045 | 0.115 | 0.111 | **0.271** | 0.227 | 0.498 |
| C2 | 0.420 | 0.134 | 0.102 | **0.656** | 0.227 | 0.883 |
| C3 | 0.207 | 0.114 | 0.110 | **0.431** | 0.227 | 0.658 |
| C4 | 0.097 | 0.061 | 0.101 | **0.259** | 0.227 | 0.486 |
| C5 | 0.910 | 0.143 | 0.098 | **1.151** | 0.227 | 1.378 |

- **escape**: the run from the end of the part, across the pads and along the
  traces.
- **cap vias**: the capacitor's vias, down to the planes.
- **cavity spreading**: the current spreading through the plane pair from the
  capacitor's vias to U1's. This is also the **L2** column.
- **IC via pair**: U1's own two vias. FastHenry was not asked about these, so
  this board says nothing about them, nor about L3 as a whole.

**The L1 column is something else.** It is what FYPA shows before you press
Compute Tier 2/3: the same escape and vias, with a formula in place of the
solved spreading.

**The drop of LEAD_PAD** is in the **Nodes** tab, the row of **U2**, column
*Drop (V)*: in volts, with a minus sign. No AC step is needed.

**The answers on the board.** Board tab, *Board Features*, the eye beside
**Overlay**.

**What FYPA will say about the board.** Four of the five rows are shown in red
with the flag *single-via*, because one via on each pad is worth improving:
that is a comment on the mounting, not on the accuracy. The design report says
*3 rails assessed, 2 results not checked against a limit*, because the loads
have no minimum voltage set. Nothing fails.

## What is compared, and what is not

**The loop has to be closed somewhere.** On a real board the current goes on
through U1's vias into the chip. In the FastHenry model the two planes are
joined where U1's VDD via is, by a post 0.8 mm across. FYPA's plane solve ends
at the same place at the same size, so the two are alike. That is why U1's own
vias are left out of both.

**The three terms are compared together, not one by one.** FastHenry gives one
number for a loop. How FYPA shares it between escape, vias and spreading is
FYPA's own bookkeeping, and one term could be high where another is low.
The spreading term has been checked on its own elsewhere: within 4 %
([Validation](../../docs/validation.md#inductance-against-fasthenry)).

**The part itself.** FastHenry needs something between the pads for the current
to cross. It was given a flat strip as wide as the pads, and that strip's own
inductance has been taken off again (0.123 nH). FYPA does the same.

**This is the high-frequency value.** Both take the current to be on the
surface of the copper. Below about 100 MHz the current also fills the planes,
and the real spreading term is up to 22 % higher. FYPA's Impedance tab
allows for that in the planes at the *quasi-static* and *plane* levels. The
Capacitors tab does not.

## The references are for this board

Each mounting copies a case in
[studies/fasthenry_cases.py](../../studies/fasthenry_cases.py), with the
same pads, vias and traces. But those cases have small planes and copper with
no thickness, and a real board does not. So the five were solved again for
this board, in
[studies/cap_board_cases.py](../../studies/cap_board_cases.py): its own planes,
35 µm copper, round via lands, and the hole of U1's GND via. The pads and
traces also have a finer grid, which the cases turned out to need.

| | Case it copies | Case's stored answer | The case, with finer pads | This board |
|---|---|---|---|---|
| C1 | `in_pad_0.2` | 0.293 nH | 0.296 nH | 0.286 nH |
| C2 | `end_0.2` | 0.666 nH | 0.675 nH | 0.655 nH |
| C3 | `side_0.2` | 0.438 nH | 0.449 nH | 0.427 nH |
| C4 | `double_0.2` | 0.270 nH | 0.278 nH | 0.256 nH |
| C5 | `long_0.2` | 1.134 nH | 1.163 nH | 1.112 nH |

The changes, one at a time, in nH (FastHenry, on the coarsest of its three grids):

| | the case | the board's planes | round via lands | U1's GND hole | thick plane | thick pads and traces |
|---|---|---|---|---|---|---|
| C1 | 0.307 | 0.288 | 0.287 | 0.287 | 0.296 | 0.292 |
| C2 | 0.685 | 0.668 | 0.666 | 0.666 | 0.677 | 0.657 |
| C3 | 0.457 | 0.438 | 0.434 | 0.435 | 0.444 | 0.426 |
| C4 | 0.283 | 0.265 | 0.262 | 0.263 | 0.267 | 0.257 |
| C5 | 1.174 | 1.160 | 1.165 | 1.165 | 1.176 | 1.111 |

The last refinement of FastHenry's grid moved these answers by 1.8 % at
most, so do not read the errors above more finely than that. They may also be
1 to 3 % low, judging by a second method on simpler mountings.

## LEAD_PAD: where FYPA reads low

A 0.3 mm trace, 2 mm long, runs into a 1.5 x 0.6 mm pad with a component's
lead on it. FYPA treats the whole pad as one voltage, so its answer stops at
the pad's edge. In a real joint the current still has to cross some of the pad
to get to the lead. Elmer solved the copper, the solder and the lead in 3D;
its figure here is the share lost in the board's copper.

| Figure | Where | Elmer | FYPA | Error |
|---|---|---|---|---|
| Drop, end of trace to lead, 1 A | U2 | 3.467 mV | 3.214 mV | -7.3 % |

**This is on the unsafe side**, and FYPA gives no warning. What is missing is
0.25 mΩ for this pad, whatever the length of the trace: 0.25 mV at 1 A,
2.5 mV at 10 A. It is a known limit, not a bug in the board: number 13 in
[Validation](../../docs/validation.md#known-limits).

Nothing on the board shows the lead or the solder. The reference takes a
gull-wing lead 0.4 mm wide with solder fillets all round. With solder only
under the foot, more is missing: 0.39 mΩ.

## What this board does not show

- **Not measured.** The answers are from field solvers, not from an
  instrument. No board has been made.
- **Not the impedance curve.** Z(f) depends on these inductances, but also on
  the capacitors' ESL and ESR, on the regulator and on U1's vias.
- **Only one capacitor size, one stackup and unbroken planes.** Thirty
  mountings from 0201 to 1206 are in
  [Validation](../../docs/validation.md#inductance-against-fasthenry).
- **Not coupling between capacitors.** Each was solved as if the other four
  were not there.

## Small print

- FYPA's DC figure needs its default copper conductivity
  (5.95 × 10⁷ S/m at 20 °C), under **Properties > Board**. KiCad does not
  store it.
- The vias have no pad on the plane they pass through, so the hole there is
  the 0.3 mm drill plus 0.2 mm all round. If you
  widen it, the printed answers no longer apply: C1 goes up by 4 % at 0.3 mm
  and 11 % at 0.4 mm. FYPA leaves that out and stays where it is.
- The holes of the other capacitors and of J1 are not in the FastHenry models.
  They are worth less than 1 pH.
- The parts were drawn by a script and have no library, so KiCad's checks
  against a library are turned off in the project: two on the board
  (*footprint not found in libraries* and *footprint doesn't match copy in
  library*) and two on the schematic (the same for symbols and footprint
  links).
- The board was written by
  [tools/kicad_cap_mounting_board.py](../../tools/kicad_cap_mounting_board.py).
  It passes KiCad's design rule, electrical rule and schematic parity checks in
  versions 9.0.6 and 10.0.9.
- [tests/test_kicad_cap_mounting.py](../../tests/test_kicad_cap_mounting.py)
  checks this board against the solvers' models, and the results and terms in
  the tables above.

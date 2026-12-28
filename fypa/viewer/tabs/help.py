"""The Help tab content."""
from __future__ import annotations

from fypa.viewer.theme import current_theme


def _help_tab_style() -> str:
    """Build the Help-tab inline <style> block using the active theme."""
    t = current_theme()
    return (
        "<style>"
        f"  body {{ font-family: Segoe UI, sans-serif; font-size: 11pt;"
        f"         color: {t['fg']}; background-color: {t['bg']}; }}"
        f"  h2 {{ margin-top: 18px; color: {t['fg_strong']};"
        f"       border-bottom: 1px solid {t['border']}; padding-bottom: 2px; }}"
        f"  h3 {{ margin-top: 14px; color: {t['accent']}; }}"
        f"  p, li {{ color: {t['fg']}; }}"
        f"  table {{ border-collapse: collapse; margin: 6px 0;"
        f"          color: {t['fg']}; background-color: {t['bg']}; }}"
        f"  th, td {{ border: 1px solid {t['border']}; padding: 4px 10px;"
        f"           text-align: left; vertical-align: top; }}"
        f"  th {{ background-color: {t['bg_header']}; color: {t['fg_strong']}; font-weight: 600; }}"
        f"  kbd {{ background-color: {t['bg_input']}; color: {t['code']};"
        f"        border: 1px solid {t['border']}; border-radius: 3px;"
        f"        padding: 1px 6px; font-family: Consolas, monospace; font-size: 10pt; }}"
        f"  .muted {{ color: {t['fg_dim']}; }}"
        "</style>"
    )




# Top-level sections, one per viewer tab in tab-strip order. Each renders
# as a collapsible heading - see :func:`_help_tab_html`.
_HELP_SECTIONS: tuple[tuple[str, str], ...] = (
    ("Board", """
<p>The interactive viewport.</p>

<h3>Keyboard shortcuts</h3>
<table>
  <tr><th>Key</th><th>Action</th></tr>
  <tr><td><kbd>2</kbd></td><td>Switch to 2D mode <span class='muted'>(re-fits to data)</span></td></tr>
  <tr><td><kbd>3</kbd></td><td>Switch to 3D mode <span class='muted'>(re-fits to data)</span></td></tr>
  <tr><td><kbd>Ctrl</kbd>+<kbd>Alt</kbd>+<kbd>2</kbd></td><td>Switch to 2D <i>keeping the current view</i></td></tr>
  <tr><td><kbd>Ctrl</kbd>+<kbd>Alt</kbd>+<kbd>3</kbd></td><td>Switch to 3D <i>keeping the current view</i> (top-down entry)</td></tr>
  <tr><td><kbd>0</kbd></td><td>Reset the 3D view (top-down, refit to data) <span class='muted'>- 3D mode only</span></td></tr>
  <tr><td><kbd>Z</kbd></td><td>Cycle <i>Relief view</i>: off &rarr; per layer &rarr; ignoring layers <span class='muted'>(from 2D, switches to 3D with per-layer relief)</span></td></tr>
  <tr><td><kbd>O</kbd></td><td>Toggle <i>Show layer outlines</i></td></tr>
  <tr><td><kbd>T</kbd></td><td>Toggle <i>Show cursor tooltip</i></td></tr>
  <tr><td><kbd>A</kbd></td><td>Toggle <i>Show current arrows</i></td></tr>
  <tr><td><kbd>V</kbd></td><td>Toggle <i>Heatmap vias/PTH</i> <span class='muted'>- 3D mode only</span></td></tr>
  <tr><td><kbd>M</kbd></td><td>Cycle <i>Mode</i> forward (Voltage &rarr; Voltage Drop &rarr; &hellip;)</td></tr>
  <tr><td><kbd>Shift</kbd>+<kbd>M</kbd></td><td>Cycle <i>Mode</i> backward</td></tr>
  <tr><td><kbd>H</kbd></td><td>Cycle <i>colour scheme</i> forward (Viridis &rarr; Blue&nbsp;&rarr;&nbsp;Red &rarr; &hellip;)</td></tr>
  <tr><td><kbd>Shift</kbd>+<kbd>H</kbd></td><td>Cycle <i>colour scheme</i> backward</td></tr>
  <tr><td><kbd>B</kbd></td><td>Collapse / expand the side panel</td></tr>
  <tr><td><kbd>F5</kbd></td><td><i>Run</i> - the green button at the right-hand end of the tab row, on every tab</td></tr>
  <tr><td><kbd>Ctrl</kbd>+<kbd>R</kbd></td><td><i>Reload Design</i> - read the Altium, KiCad or Allegro design from disk again and solve</td></tr>
  <tr><td><kbd>Ctrl</kbd>+<kbd>O</kbd></td><td><i>Open Design</i> - an Altium, KiCad or Allegro design or a <code>.fypa</code> project; <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>L</kbd> for a clean open</td></tr>
  <tr><td><kbd>Shift</kbd>+<kbd>B</kbd></td><td>Collapse / expand the right-hand editor panel (editor mode)</td></tr>
  <tr><td><kbd>Ctrl</kbd>+<kbd>F</kbd></td><td><i>Find</i> a part by designator or part number, or a pad (<i>U1-1</i>) - see below</td></tr>
  <tr><td><kbd>F3</kbd> / <kbd>Shift</kbd>+<kbd>F3</kbd></td><td>Next / previous Find match</td></tr>
</table>
<p><b>Find a part or pad</b> (<kbd>Ctrl</kbd>+<kbd>F</kbd>, or View &gt; Find
part or pad&hellip;; on the Board tab, in editor mode or out of it): type a
designator or a part number in the bar that opens above the board and press
<kbd>Enter</kbd>. Nothing happens while you type; the bar says how many match. In editor
mode the part found is selected exactly as if you had clicked it (its form
opens and the copper on its nets lights up); a part on a side whose
Components overlay is hidden is selected too, and a note says how to show it.
Outside editor mode the yellow ring marks it. <kbd>Enter</kbd> again (or
<kbd>F3</kbd>, or the down arrow) goes to the next match and
<kbd>Shift</kbd>+<kbd>Enter</kbd> (<kbd>Shift</kbd>+<kbd>F3</kbd>, the up
arrow) to the one before; a designator that is exactly what you typed comes
first, so <i>R1</i> lands on R1 before R10. Letter case does not matter.
<b>*</b> stands for any run of characters and <b>?</b> for any one, and then
the whole designator or part number has to match (<i>U1*</i>); commas separate
several (<i>R1, R5, C3</i>). Part numbers are read by the names set in
Settings, as for the Capacitors tab.</p>
<p>A <b>pad</b> is its part, a dash and the pad name: <i>U1-1</i>, as the pad
form shows it; <i>U1.1</i> works too. Only a real designator counts before the
dash or dot, so on a design whose parts are named <i>R63.4</i>, typing
<i>R63.4</i> finds that part, not pad 4 of an R63 that isn't there. A pad name
you have begun finds every pad it starts (<i>U1-A</i>: A1, A2&hellip;),
<i>U1-*</i> finds them all, and a plain <i>U1</i> finds only the part. The pad
found is selected as a click on it would be (its copper form opens) and the
yellow ring marks it; pads of one part that share a name, such as a split
thermal pad, are one match, outlined together. If a part and a pad read the
same (a part <i>J1-A</i> and pad A of <i>J1</i>), both are listed, the part
first.</p>
<p><i>Zoom to</i> also frames the part or pad; it is remembered, and greyed
in 3D, where Find selects without moving the camera. <kbd>Esc</kbd> closes the
bar and leaves the selection as it is.</p>
<p class='muted'>Shortcuts are window-scoped - they fire when the viewer
window has focus but defer to text inputs (e.g. the Find bar)
when one of those has focus. The editor-mode keys
(<kbd>E</kbd>, <kbd>S</kbd>, <kbd>L</kbd>, <kbd>Delete</kbd>, undo / redo)
are listed under <i>Editor mode</i> below.</p>

<h3>Mouse controls</h3>
<table>
  <tr><th>Gesture</th><th>Action</th></tr>
  <tr><td>Right-button drag</td><td>Pan the view - the point you grab stays under the cursor (in 2D it stops before the board leaves it)</td></tr>
  <tr><td>Mouse wheel</td><td>Zoom in / out around the cursor</td></tr>
  <tr><td>Middle-button drag &uarr;/&darr;</td><td>Exponential zoom around the press point - drag up = zoom in, down = zoom out</td></tr>
  <tr><td>Left click</td><td>Clear the yellow jump highlight (from a Vias/Nodes-tab Go)</td></tr>
</table>

<h3>Shift measure <span class='muted'>(2D only, outside editor mode)</span></h3>
<table>
  <tr><th>Gesture</th><th>Action</th></tr>
  <tr><td>Hold <kbd>Shift</kbd></td><td>Anchor a thin white line at the cursor, drawn to the live
    mouse position. While Shift is held the probe bar adds the cursor's
    offset from there (<code>dx</code>, <code>dy</code>) and, in Voltage or
    Voltage Drop mode, the difference (<code>Δ</code>) of the cursor's
    voltage from the voltage there. Release <kbd>Shift</kbd> to clear
    it.</td></tr>
  <tr><td>Hold <kbd>Shift</kbd>+<kbd>Ctrl</kbd></td><td>Draw a <b>current cut</b>: release
    to leave the line on the board, labelled with the current crossing it on
    each visible layer, per net. The arrow at its middle is the positive
    direction. Only layers and rails on screen count. Draw it across the
    whole branch, both ends in a gap: an end on copper lets current flow
    round it, so that net is marked <i>partial</i>. Across a branch the
    figure is the current its loads draw (the solver's own conductances, so
    two 1 A branches read exactly 2 A).</td></tr>
  <tr><td><kbd>Shift</kbd>+<kbd>C</kbd></td><td>Clear every current cut</td></tr>
</table>

<h3>3D mode only</h3>
<table>
  <tr><th>Gesture</th><th>Action</th></tr>
  <tr><td><kbd>Shift</kbd> + right-button drag</td><td>Rotate around the point under the cursor, which stays where it is on screen</td></tr>
</table>

<h3>Editor mode <span class='muted'>(2D only)</span></h3>
<table>
  <tr><th>Gesture / key</th><th>Action</th></tr>
  <tr><td><kbd>E</kbd></td><td>Enter / leave editor mode</td></tr>
  <tr><td><kbd>S</kbd></td><td>Drop a free <b>SOURCE</b> - same as the red triangle
      button at the top-left of the viewport. Then click copper to place it;
      press <kbd>S</kbd> again or <kbd>Esc</kbd> to cancel.</td></tr>
  <tr><td><kbd>L</kbd></td><td>Drop a free <b>SINK</b> - same as the blue triangle
      button at the top-left of the viewport. Then click copper to place it;
      press <kbd>L</kbd> again or <kbd>Esc</kbd> to cancel.</td></tr>
  <tr><td>Left click</td><td>Select the component, marker or copper under the cursor</td></tr>
  <tr><td>Left drag on a marker</td><td>Move that free marker (constrained to copper)</td></tr>
  <tr><td>Left drag on empty board</td><td>Rubber-band select. Drag <b>upward</b> (start below where you finish) to take every PDN marker <i>fully</i> inside the box; drag <b>downward</b> (start above where you finish) to take every marker the box touches. Copper and roleless parts are never selected.</td></tr>
  <tr><td><kbd>Shift</kbd> + drag / click</td><td>Add to the selection</td></tr>
  <tr><td><kbd>Ctrl</kbd> + drag / click</td><td>Remove from the selection</td></tr>
  <tr><td><kbd>Delete</kbd> / <kbd>Backspace</kbd></td><td>Remove the selected marker(s)</td></tr>
  <tr><td><kbd>Ctrl</kbd>+<kbd>Z</kbd> / <kbd>Ctrl</kbd>+<kbd>Shift</kbd>+<kbd>Z</kbd></td><td>Undo / redo the last editor edit. A multi-sink Apply or Remove undoes as one step.</td></tr>
</table>
<p class='muted'>Select two or more markers that are all SINKs and the
side panel shows the ordinary sink form, with <b>*</b> in every row the
selected sinks disagree on. Apply writes only the rows you edit, to all
of them - rows left showing <b>*</b> keep their per-sink values.
Current is per sink, so 2 A applied to four sinks adds 8 A of load. A
selection holding anything other than sinks offers no controls, because
no one set of properties applies across roles.</p>

<h3>3Dconnexion SpaceMouse</h3>
<ul>
  <li><b>Translation</b> - pan the view (2D and 3D)</li>
  <li><b>Translation Z</b> - zoom in / out</li>
  <li><b>Rotation</b> - orbit the camera (3D mode only)</li>
  <li><b>Menu / fit button</b> - fit board (2D) or reset 3D view</li>
  <li>Requires <b>3DxWare</b> on Windows/macOS
    (<code>uv sync --extra spacemouse</code>) or <b>spacenavd</b> on Linux
    (<code>sudo apt install spacenavd libspnav0</code>)</li>
  <li>Navigation stays active while FYPA is open so 3Dconnexion Settings
    keeps the FYPA profile selected</li>
</ul>

<h3>Side-panel controls</h3>
<ul>
  <li><b>Physical layers</b> - tick checkboxes to stack multiple
    copper layers in the view. Each layer has its own swatch colour
    used by the outline overlay.</li>
  <li><b>Rails</b> - tick one or more bridged rail groups to
    show their copper (e.g. <code>+3V3</code> bundles <code>+3V3</code>
    + <code>3V3_SW</code> if a series resistor / inductor links them).
    Use the <i>All Rails</i> row to toggle every rail at once.
    Right-click a rail for <i>Global Focus on</i> it.</li>
  <li><b>Global Focus</b> - the gold eye on the menu bar, just left of
    the DC / AC + DC button. Pick a rail and every tab shows only that rail: the Board draws
    only its copper, vias and markers, and Nodes, Vias, Bridges, Fixes,
    Capacitors, Impedance, Topology, Properties and the Scenario comparison
    list only its rows. The per-tab rail pickers are hidden and the tab
    warning counts are for that rail. Return nets (GND) and rails upstream
    of a regulator are left out. In editor mode only that rail's copper
    can be picked, its P / IN net pickers list only its nets (the N net
    picker is unchanged), and a new regulator can't be added. Click the
    rail name to switch, <b>&times;</b> to show every rail again. Focus is
    not saved and goes off when another design is opened.</li>
  <li><b>Design issues</b> - the strip along the bottom of the window, on
    every tab, while the design has an error or a warning: a skipped
    directive, a rail left out of the solve, disconnected copper, a failed
    mesh. Click the strip to open the list; the counts are filters
    (Notes start off). Double-click an issue to go to its part or rail -
    on the Topology diagram when that tab is open, else on the Board.
    Right-click to copy. Topology blocks with an issue carry a red or
    amber triangle; rest the mouse on one to read the message. The pop-up
    that announces them after a load can be a toast instead: tick
    <i>Show this as a toast notification from now on</i> in it, or untick
    <i>Show a pop-up message when a design has errors or warnings</i> in
    Settings &gt; General options.</li>
  <li><b>Design changed</b> - a <i>DESIGN CHANGED &nbsp;Reload</i> chip at
    the right-hand end of the menu bar says the Altium, KiCad or Allegro files were saved
    since FYPA read them (hover it for which ones). Solve keeps working
    from the design as read; click the chip, or <b>File &gt; Reload
    Design</b> (<kbd>Ctrl+R</kbd>), to read the project again and solve
    with the same setup. Altium, KiCad and Allegro designs only.</li>
  <li><b>Board only</b> - <i>File &gt; Open Design</i> also takes a
    lone <code>.PcbDoc</code> for when you don't have the project. It has no
    schematic, so schematic <code>PDN_*</code> parameters, assembly variants
    and schematic part values are not read; FYPA offers the board's
    <code>.PrjPcb</code> when it finds one, and warns otherwise (turn the
    warning back on in Settings &gt; General options). Use the
    <code>.PrjPcb</code> whenever you have it. A KiCad board with no
    <code>.kicad_sch</code> of the same name beside it gets a shorter
    warning under the same setting: most of what FYPA needs is on the
    board, but schematic-only fields, DNP marks and power symbols are not
    read. An Allegro <code>.brd</code> (16.0 to 17.5) is read on its own:
    parts, nets, copper and stack-up, with sources and sinks set up in
    FYPA.</li>
  <li><b>Mode</b> - Voltage / Voltage Drop / Current Density /
    Power Density. Voltage Drop measures each rail from its own source
    (0 V there, negative toward the loads), so several rails shown
    together share one scale whatever their voltages.</li>
  <li><b>Layer outlines</b> - the contour button on the
    <i>All Rails</i> row (hotkey <kbd>O</kbd>) traces each visible rail's
    copper polygons in the owning layer's swatch colour.</li>
  <li><b>Vias / Plated TH</b> - Board Features rows for via and
    plated-through-hole markers (2D dots, 3D barrels). The left eye
    follows the layer eyes: a via or PTH shows where a visible layer it
    passes through has its net on a selected rail, or where a layer it
    passes through has its all-copper eye on. The right eye shows every
    one on the board, whatever its net. The swatch sets the plain colour
    (the heatmap colours replace it when <i>Heatmap vias/PTH</i> or Via
    Current is on), and the transparency control fades them. Gerber
    imports have no pads, so only the Vias row appears there.</li>
  <li><b>Transparency control</b> - the white-disc icon sits on
    every Physical layers row and every Board Features row; the
    <i>All Layers</i> row carries a master copy that fans its setting
    out to every physical layer at once. Each click removes a
    quarter-slice of the disc clockwise as the row's transparency
    rises. For a physical layer the transparency fades both the rail
    heatmap mesh AND the per-layer all-copper overlay; for a Board
    Features row it fades that overlay (silkscreen / pads / components
    / vias / plated through holes / non-plated through holes / designators
    / board outline).
    <table>
      <tr><th>Click</th><th>Effect</th></tr>
      <tr><td>Click</td>
          <td>+25 %  <span class='muted'>(coarse, wraps 100&nbsp;%&nbsp;&rarr;&nbsp;0&nbsp;%)</span></td></tr>
      <tr><td><kbd>Shift</kbd>+click <i>or</i> right-click</td>
          <td>&minus;25 %  <span class='muted'>(reverse, wraps 0&nbsp;%&nbsp;&rarr;&nbsp;100&nbsp;%)</span></td></tr>
      <tr><td><kbd>Alt</kbd>+click</td>
          <td>+12.5 %  <span class='muted'>(fine, stops at 100&nbsp;%)</span></td></tr>
      <tr><td><kbd>Alt</kbd>+<kbd>Shift</kbd>+click <i>or</i> <kbd>Alt</kbd>+right-click</td>
          <td>&minus;12.5 %  <span class='muted'>(fine reverse, stops at 0&nbsp;%)</span></td></tr>
    </table></li>
  <li><b>Show cursor tooltip</b> - a small tooltip follows the
    mouse, showing the value of the current mode at that point along
    with the net and layer. Same info as the probe bar under the plot.</li>
  <li><b>Flip board</b> - click the curved arrow over the board in the
    bottom-right corner to look from the other side. It turns blue when
    you are looking from below. In 3D it sits below Home. The same side
    stays in view when you switch between 2D and 3D.</li>
  <li><b>3D view</b> - perspective view of the stacked layers
    with via cylinders. A <i>3D view</i> tag in the bottom-right corner
    of the plot shows while it is on, since 3D opens looking straight
    down and can otherwise look the same as 2D.</li>
  <li><b>Heatmap vias/PTH</b> - colour via and plated-through-hole
    cylinders by the active mode instead of solid orange / light grey.
    Voltage / Voltage Drop interpolate along the barrel's length; Current
    Density and Power Density are constant per inter-layer segment. 3D
    mode only.</li>
  <li><b>Layer spacing slider</b> - 3D only (hidden in 2D). Scales both the
    inter-layer separation and the via cylinder length.</li>
  <li><b>Relief view</b> - 3D only. Raises each point of the copper
    by its value on the colour scale, so the higher the voltage the
    higher it is drawn and voltage drop reads as a slope. The height
    follows the colour bar, so clamping Min / Max clamps it too. The
    <i>Relief height</i> slider sets the full-scale height as a percentage
    of the board's larger side. Two variants:
    <ul>
      <li><b>Per layer</b> - each layer rises from its own plane, so
        layers keep their stackup order.</li>
      <li><b>Ignoring layers</b> (relief view ignoring layer positions)
        - every layer rises from one base at the top copper layer, so
        a higher voltage is always drawn higher whatever layer it is on.
        Layers at the same value keep a tiny stackup-order offset so they
        don't flicker through each other. <i>Layer spacing</i> is hidden in
        this variant, and no-current stub copper sits on the base. The
        hover readout still names the layer.
        <i>Show relief axis</i> (also <i>View &gt; Relief axis</i>) stands
        a ruler beside the copper that shows what value each height is.
        It runs from the colour scale's Min to its Max in the colour
        bar's unit, follows the <i>Relief height</i> slider, and moves to
        whichever corner keeps it clear of the copper as you turn the
        board. Off by default and remembered. Layers below the top one
        sit a touch lower than the ruler reads (the stackup-order
        offset, at most 2% of the full height).</li>
    </ul>
    Layer outlines (<kbd>O</kbd>) follow the raised copper edge, so the
    outline colour still shows which layer each piece of copper is on
    - the main cue in the ignoring-layers variant. Via barrels,
    current arrows and the mesh wireframe are hidden while relief is on
    (they sit on the flat layer planes).
    <br><b>In Via Current mode</b> the copper stays flat and grey, and
    each via on the selected rails gets a <i>pole</i> instead: as tall as
    its current is on the colour scale (the same max segment current the
    Vias tab shows) and in its colour. The poles follow the <i>Relief
    height</i> slider, Min / Max and a log scale the same way the copper
    relief does, and the relief axis reads in amps. A via at the bottom of
    the scale keeps a short stub so it can still be found. <i>Per
    layer</i>: the via barrels stay and each pole stands on its via's top
    end. <i>Ignoring layers</i>: the barrels (and plated through-holes,
    which have no via current) are hidden and every pole rises from one
    base. Far out a pole draws as a one-pixel line in its colour. Hover a
    pole (or, per layer, the barrel under it) to read that via's current
    and voltage in the bottom bar and the cursor tooltip.</li>
  <li><b>Show current arrows</b> - white arrows on a regular
    pixel-spaced grid showing the direction of current flow; shaft
    length scales with &radic;|J| so weak and strong currents are
    both visible. Re-sampled on zoom / rotate. Works in 2D and 3D
    (in 3D each arrow rides the top face of its layer).</li>
  <li><b>Arrow spacing (px)</b> - pixels between adjacent
    arrows on screen. Smaller = denser arrows.</li>
  <li><b>Colour scale</b> - the gradient strip is overlaid on the
    viewer's bottom-left corner (with value ticks); drag its end handles
    to narrow the range, or double-click a handle to type its value: the
    Min stays at or above the bottom of the scale and below the Max, the
    Max above the Min and at or below the top. Drag a handle back to its
    end to restore the full data range.</li>
</ul>
"""),
    ("Sources & Sinks", """
<p>Every source, regulator and sink as a table: one of the four ways to
set them up, beside the Board's editor mode, the Topology tab and Auto
setup. <b>Sources &amp; regulators</b> and <b>Sinks</b> each list their
rows; the form on the right edits the selected one. Pick its net, then the
part on that net, then (optionally) its pins - empty fields fill in from
the design. Click a column header to sort, or its funnel to filter;
click a row's Voltage / Current cell to type the value straight in.</p>
<p><b>Changes apply as you make them</b> - there is no Apply. A row with an
error (no net, no part, no value&hellip;) stays, marked <b>&#10006;</b> in its
Issues column and listed in the Design issues panel, and Run waits until
they are fixed. <b>Undo</b> / <b>Redo</b>
(<kbd>Ctrl</kbd>+<kbd>Z</kbd> / <kbd>Ctrl</kbd>+<kbd>Y</kbd>) step through
this tab's changes and the rows added from the Topology tab's add panel;
any other edit made elsewhere (Board, the Topology part sidebar, Auto
setup) starts a fresh history.</p>
<p>Schematic directives show locked (&#128274;); <b>Override</b> copies one
into an editable FYPA row that replaces it on the next solve, and
<b>Remove</b> on that row brings the schematic one back. Free markers
(&#9678;) are placed on the Board: their values are edited here, and
<b>Show on Board</b> takes you to one to move it or change its net.
<b>Split across nets&hellip;</b> shares one part's total current over its
supply rails. Series elements (sense resistors, ferrites, links) are on the
Bridges tab.</p>
<p class='muted'>A Gerber import has no parts and pins to list: place
sources and sinks on the Board instead.</p>
"""),
    ("Properties", """
<p>Everything that defines this design's solve. <b>Left - Base
properties</b>, in two sections. <b>Board:</b> what the real board is -
assembly variant, copper and via plating, thermal (board temperature, heat
transfer coefficient), conductive via fill and per-layer copper thickness
and resistivity. <b>Analysis:</b> how FYPA solves this design - solve
quality, model options (coupling, adaptive SMPS gain), the electro-thermal
solve and a collapsed <b>Mesh settings</b> section. A design you open
starts its Analysis values from Settings &gt; Solver &gt; Defaults for new
designs, then keeps its own. Edited fields are outlined; <b>Re-run
Solver</b> (or Run) replaces the base result with one solved from the new
values. To try alternatives without changing the base, use Scenarios. The
capacitor loop-inductance settings are on the Capacitors tab.
<b>Right:</b> a read-only
report of what the solver was given: extracted records, stackup, physics
constants, parsed PDN_* directives (collapsible), active nets, solver
diagnostics, warnings / errors.</p>
<p><b>Solve quality</b> defaults to <b>Standard</b> (0.6 mm, with manual
mesh settings under Mesh settings). <b>Accurate</b> uses a finer 0.3 mm mesh.
<b>Draft</b> is approximate. It coarsens planes and traces, which can
change drops, losses and via currents. Its hotspots are indicative only.
Check critical results in Accurate. Peak current density at a sharp corner
or a small pad can change with the mesh in every mode. The title bar marks
a displayed Draft result until
you solve again or open another solution.</p>
<p><b>Assembly variant</b> (under the PcbDoc path) picks which build to
analyse (Altium variants, or KiCad 10 design variants). <i>Altium
default</i> uses the variant last selected in Altium; a KiCad design has no
saved selection, so <i>KiCad default</i> is the base design;
<i>[No Variations]</i> is the base design (every part fitted on an Altium
design; a KiCad design's Do-not-populate parts stay out). A variant's
Not Fitted parts are left open - a 0&nbsp;&Omega; link or option strap that
isn't fitted never joins two nets - and its alternate parts' values replace
the base ones. Saved in the .fypa; applied on the next Solve.</p>
"""),
    ("Topology", """
<p>The power tree of the PDN simulation model (not the PCB layout). Each
source starts a row; each regulator gets its own row under the row that
feeds it, indented one step per conversion stage. Within a row power flows
left to right. A rail that continues on another row ends in a <b>tag</b>
instead of a long wire - click a tag to jump to the other end. Dashed
amber tags mark rails nothing drives; grey tags mark rails with no loads.
Each part has its own ground symbol.</p>
<p><b>Bridges</b> lists 0&nbsp;&Omega; auto-bridges on nets no source, sink
or regulator uses.</p>
<p>Click a component box to open its PDN properties in the sidebar (the
same form as the Board's editor panel); its &#8982; icon jumps to it on
the Board, and <b>Show on Sources &amp; Sinks</b> in the sidebar opens its
row in that tab's table. Click an amber or grey tag, or a <b>+ SINK</b> handle, to add a
source, regulator or sink on that rail: a panel on the right takes the
part and value, and <b>Add</b> puts it in the setup (<b>Esc</b> cancels;
Undo on the Sources &amp; Sinks tab takes it back). <b>Auto setup&hellip;</b> proposes a whole setup from the
design and, optionally, a folder of datasheets, for you to review and apply.
To add and edit them by hand as a table, use the <b>Sources &amp;
Sinks</b> tab.
<b>Scenarios</b> (or <b>W</b>) shows the Scenarios panel on the right, in place of
the part sidebar - open / closed is kept separately from the Board's.
<b>Run</b>, at the right-hand end of the tab row (or <kbd>F5</kbd>),
runs the solver again with your changes.</p>

<h3>Keyboard shortcuts</h3>
<table>
  <tr><th>Key</th><th>Action</th></tr>
  <tr><td><kbd>Ctrl</kbd>+<kbd>+</kbd> / <kbd>Ctrl</kbd>+<kbd>&minus;</kbd></td>
      <td>Zoom in / out (viewport centre)</td></tr>
  <tr><td><kbd>Ctrl</kbd>+<kbd>0</kbd></td><td>Fit the whole diagram in view</td></tr>
  <tr><td>Arrow keys</td><td>Pan; <kbd>Shift</kbd> or <kbd>Ctrl</kbd> for larger steps</td></tr>
</table>

<h3>Mouse controls</h3>
<table>
  <tr><th>Gesture</th><th>Action</th></tr>
  <tr><td>Right-button drag</td><td>Pan the view (stops before the diagram leaves it)</td></tr>
  <tr><td>Mouse wheel</td><td>Zoom in / out around the cursor</td></tr>
  <tr><td>Middle-button drag &uarr;/&darr;</td><td>Exponential zoom - drag up = zoom in, down = zoom out</td></tr>
  <tr><td><b>+</b> / <b>&minus;</b> / <b>Fit</b> toolbar buttons</td><td>Zoom in, zoom out, fit</td></tr>
  <tr><td>Hover</td><td>Tooltip with port / component values</td></tr>
  <tr><td>Left click on a box</td><td>Open its PDN properties in the sidebar</td></tr>
  <tr><td>Left click on a box's &#8982; icon</td><td>Jump to that component on the Board</td></tr>
  <tr><td>Left click on a red / magenta tag</td><td>Jump to where that rail continues</td></tr>
  <tr><td>Left click on an amber / grey tag</td><td>Add a source, regulator or sink on that rail</td></tr>
</table>
<p class='muted'>Topology shortcuts require the Topology tab to be
focused. The diagram is vector-rendered - zoom stays sharp.</p>
"""),
    ("Nodes", """
<p>Sortable table of every directive node with
its voltage, drop, current density, and power density. Filter by
role or rail. The <b>Go &#9654;</b> button jumps to that node in
the Board tab (enables its layer, zooms in, drops a yellow
highlight ring - left-click anywhere to clear).</p>
"""),
    ("Vias", """
<p>Sortable table of every via with worst-segment
current + power dissipation. The <b>Go &#9654;</b> button jumps to
that via in the Board tab (enables its layer, zooms in, drops a
yellow highlight ring - left-click anywhere to clear).
The tab title also shows a warning count if any via current
reaches the threshold.</p>
<p class='muted'>Click a column heading to sort. Click the funnel at the
right of a heading (or right-click the heading) to filter that column: tick
the values to keep, or give a Min / Max on a numeric column. Filtered columns
show a filled funnel; <i>Clear column filters</i> removes them all. The
Bridges and Capacitors tables work the same way.</p>
<p class='muted'><b>Export table</b>, at the right of the filter bar, saves
the table as CSV: the <i>current view</i> (every row the filters let through)
or the <i>full table</i>, both in the current sort order. Numbers go out
<i>as shown</i> or as <i>plain values</i> - unrounded, without the ~ / &ge; /
&#9998; marks - which is the one to pick for a spreadsheet. <i>Copy</i> puts
the current view on the clipboard for pasting. <i>Keep text as text in
Excel</i> (on by default) stops Excel reading a net such as +3V3 as a formula
or dropping the zero from 0603; turn it off for a file another program will
read. The Nodes, Bridges,
Capacitors, Capacitor Models and Messages tables have the same button.</p>
"""),
    ("Bridges", """
<p>Every part that joins two nets, and what FYPA did with it:
modelled as a SERIES element, shorted automatically (Net Ties, 0&nbsp;&Omega;
parts), or not modelled at all. Click a part's designator to jump to it on
the Board.</p>
<p>To model a part as a resistance: select its row, type its real DC
resistance into <i>Selected part</i>, and click <b>Model as SERIES</b>.
<b>Disable auto-bridge</b> leaves an automatically shorted part open at DC;
<b>Remove</b> undoes either. Changes are saved to the .fypa and take effect
on the next Solve.</p>
<p>The banner at the top names the active <b>assembly variant</b>. Parts it
leaves off show as <i>not fitted</i> (struck through, filter <i>Not
fitted</i>) and are never bridged. Change the variant in the Properties
tab.</p>
<p class='muted'>Filter to <i>Affects a solved rail</i> first - those
parts join a solved rail to copper that is not in the solve and are under
100&nbsp;&Omega; (or of unknown value), so they can carry current the solve
misses and the rail's resistance can read high. Parts of 100&nbsp;&Omega; or
more (pull-ups, dividers) show as <i>ignored (high &Omega;)</i>: the current
they carry is too small to matter.</p>
"""),
    ("Capacitors", """
<p>Every decoupling capacitor with its mounted loop inductance,
sorted worst first. The <b>Go &#9654;</b> button jumps to the part on the
Board; untick <b>Use</b> to leave a part out of the analysis. <i>Show on
heatmap</i> colours each included capacitor's pads by its loop inductance.</p>

<h3>Mouse controls</h3>
<table>
  <tr><th>Gesture</th><th>Action</th></tr>
  <tr><td>Double-click <b>C (&micro;F)</b></td><td>Override the capacitance. A part with no readable value is left out of the impedance model until you set one.</td></tr>
  <tr><td>Double-click <b>Pkg</b></td><td>Pin the case size, which picks the default ESL / ESR</td></tr>
  <tr><td>Double-click <b>ESL</b> / <b>ESR</b></td><td>Override the part's own ESL / ESR</td></tr>
  <tr><td>Click <b>Target</b></td><td>Choose which sink the loop closes to (default: the largest-current sink on the rail)</td></tr>
</table>
<p class='muted'>A value you set by hand is outlined, bold and marked with a pencil.
Leave an override field empty to go back to the value read
from the part, its group model or the library default.</p>
<p><b>Rating</b> says how well each part is connected, with the reason on
hover: Good, Marginal or Poorly connected against the loop-inductance limit
(Impedance &rarr; Capacitors), Not on a plane, or No model.</p>

<h3>Tiers</h3>
<p><b>L1</b> is a closed-form estimate, filled in straight away. It takes
every escape via at its own position, with the coupling between them, and the
run from the pad at the width of its copper. (There is no coupling factor k
to set any more; a value saved in an older project is not used.)
<b>Compute Tier 2/3</b> runs a 2-D FEM of the plane-pair spreading
inductance (L2) and assembles the full capacitor &rarr; plane &rarr; IC loop
(L3). It is slower, but accurate on split and perforated planes where L1
is not.</p>
"""),
    ("Cap Models", """
<p>AC + DC mode. One row per group of identical capacitors (same type,
package and value - or package only, see <i>Group by</i>) with the model the
group uses. Double-click <b>ESL</b>, <b>ESR</b> or <b>Cost</b> to set a model
for the whole group, <b>Type</b> or <b>Package</b> to correct what was read
from the footprint, and <b>Model</b> to switch between candidate models, add
one, or mark one as already including its mounting inductance. A per-part
override on the Capacitors tab still wins.</p>
<p>The <b>Library</b> page lists the built-in defaults with their source and
a confidence rating: MLCC ESL per case size and ESR by capacitance (Intel/Altera
PDN Tool 2.0), tantalum ESL by case letter (KYOCERA AVX), polymer and
aluminium examples. Tantalum, polymer and aluminium ESR depends on the part
number - check the datasheet. The MLCC package table below it edits a whole
case size. <b>Export</b> / <b>Import</b> share group models as a file.</p>
<p><b>C eff</b> is the capacitance after DC-bias, temperature and ageing
derating; FYPA estimates the bias loss from the part's capacitance per
volume, case and rating (typically within 10 points of the vendor curve;
shown in the warning colour where the estimate is less reliable) -
double-click it to enter the vendor's figure, the tolerance and the
dielectric. Right-click a
group to <b>Import a vendor model</b> (.s2p, .s1p or a SPICE subcircuit),
which replaces its C / ESR / ESL with the measured curve.</p>
"""),
    ("Impedance", """
<p>AC + DC mode. Impedance against frequency, read at <b>probes</b> - a
device's power pins (one probe per SINK is made for you), a pin group, a pin
pair or a point on the plane - against each probe's target.</p>
<h3>Levels</h3>
<table>
  <tr><th>Level</th><th>What it shows</th></tr>
  <tr><td><b>Lumped</b></td><td>Every capacitor, the regulator and the
  plane capacitance in parallel. Instant, and the same everywhere on the rail
  - it does not say where.</td></tr>
  <tr><td><b>Quasi-static</b></td><td>The plane pair's inductance and
  resistance between every capacitor, the regulator and each probe: a curve
  per probe. Valid below the first plane resonance.</td></tr>
  <tr><td><b>Plane solve</b></td><td>The plane pair as a lossy cavity: adds
  its resonances, the <b>Map</b> and the <b>Resonances</b> list.</td></tr>
</table>
<p>The two plane levels need <b>Run plane model</b>; the result is cached,
so cases, capacitor models and targets update at once afterwards.</p>
<h3>Targets and the regulator</h3>
<p>The rail default target is V &middot; ripple&nbsp;% / I<sub>transient</sub>
up to the cut-off; <b>Target&hellip;</b> sets a probe's own target (flat,
bands or points, with TI's 0.5&middot;I option and a share of the budget kept
for DC drop). The regulator starts as an <i>assumed</i> R-L preset for its
type: below its loop bandwidth the curve depends on that guess, so the band is
shaded and not judged until you enter real values. <i>Advanced</i> adds the
four-element model, an imported output impedance, phases and output-capacitor
handling.</p>
<h3>Cases and views</h3>
<p><b>Cases&hellip;</b> creates AC impedance cases for capacitors left off, groups on
another candidate model, <i>virtual capacitors</i> placed where there are
none, and presets (bare board, no decoupling, bulk only). Overlay cases with
<i>Compare cases</i>. <b>Optimise decoupling&hellip;</b> finds the fewest
capacitors that still meet every target - leaving parts off and swapping
groups to their candidate models, never moving anything - and saves the
result as a new case. The <b>Capacitors</b> view ranks parts by how much the
first probe's worst peak rises without them and gives each one's loop
inductance to the probe; <b>Noise</b> estimates a load step and a resonant
load; <b>Export</b> writes CSV, Touchstone or the case's BOM changes.</p>
<p><b>Capacitor model depth</b> switches derating and the
frequency-dependent ESR (dielectric loss) on or off, and <b>Series
parts&hellip;</b> gives beads and sense resistors in the rail an AC model.
<i>Tolerance envelope</i> shades the spread of |Z| with every capacitor
within its tolerance.</p>
<p><i>Show individual capacitors</i> draws each part's own curve faintly
(lumped level); hover a curve to highlight it and show its designator.</p>
"""),
    ("Messages", """
<p>Every log message since FYPA started (loader, solver, editor),
filterable by level. <b>Clear</b> empties the list without touching
<code>fypa.log</code>.</p>
"""),
    ("Settings", """
<p>Application preferences, saved on this computer: appearance, display
options, general behaviour and the <b>Solver</b> page - defaults for new
designs (solve quality, electro-thermal, adaptive SMPS gain), Run and
copper sensitivity, performance and GPU, and experimental options. The
defaults apply to designs you open later; they never change a result
already on screen. An open design's own inputs are on the Properties
tab.</p>
<p><b>Solve self-check</b> (Solver, under Performance and GPU) sets when
FYPA checks that current and power balance after a solve: <i>Every
solve</i>, <i>Skip value-only re-solves</i> (the default: a solve that
keeps the previous mesh because only values changed is not checked) or
<i>Off</i>. The design report shows the result, or <i>Skipped</i> and
why.</p>
"""),
    ("Scenarios", """
<p>Use <b>Scenarios</b> to compare named changes with the <b>Base design</b>.
Select a row or switch designs in the menu bar from any tab. Click <b>×</b>
to return to the base. Press <kbd>W</kbd> on Board or Topology to open the
resizable Scenarios panel. Use <b>Overview</b> there for the full table.</p>
<h3>Try a change</h3>
<ol>
<li>Choose <b>New scenario…</b>, name it and open <b>Properties</b>.
For example, change Top copper from 35 to 70 µm. Unchanged settings follow
the base. Click the change count to review <b>Changes from base</b>, click
a row to find the field or use <b>↺</b> to reset it. <b>Reset all</b> also
removes added vias. Use <b>Duplicate…</b> to start with another scenario’s edits.</li>
<li>Choose <b>Run Scenario</b> or press <kbd>F5</kbd>. FYPA solves the base
first if needed. The progress window lets you cancel. Return to Scenarios
and choose a load pin under <b>Compare node</b> to compare its drop, voltage
and margin across runs. Choose <b>Worst cases</b> for the board headlines.</li>
<li>Choose <b>Show on Board</b> to inspect one result or <b>Compare on Board</b>
for <b>Swipe</b>. Drag the divider across the copper. The reference is on the left
and the active scenario on the right. Both use the same layers, camera and scale.
Hover for both values and their difference (active minus reference).</li>
</ol>
<p>Double-click to centre the handle. With it focused use Left or Right for
1%, Shift for 10%, Home for all scenario or End for all reference.</p>
<p>In the Board mode menu, <b>Compare against</b> starts at <b>Base design</b>.
Choose another solved scenario to compare the two runs. <b>Swap</b> on the
banner exchanges them and changes the active scenario on all tabs. The
Scenarios table and reports always compare with the project base.</p>
<p>Open the Board mode menu and click a field name for the scenario alone,
the split rectangles under <b>Swipe</b> to compare in 2D, or <b>Δ</b> under
<b>Change</b> for the signed change from the reference. Red means worse
and blue means better. The highlighted cell marks the current choice.
Voltage, Voltage Drop, Current Density and Power Density support both
comparisons. Temperature requires thermal results in both runs. Hover over
a dimmed icon to see why it is unavailable.</p>
<h3>Changing the design</h3>
<p>Scenarios can vary temperature, copper resistivity, via plating, via fill,
the electrothermal model and each layer’s thickness or resistivity. Choose
Base design to edit the shared circuit, sources, loads, bridges and mesh.</p>
<ul>
<li><b>Punch vias</b> adds vias to the selected scenario (2D Board, base
view): click copper for one via, drag for a grid at the <b>Pitch</b> beside
it, drag an added via to move it (any time the panel shows it on the 2D
base view; it clears the scenario's result), click one to remove it, Shift-drag a box to remove those inside, <b>Esc</b> to
stop. <b>Undo</b> / <b>Redo</b> (<kbd>Ctrl+Z</kbd> / <kbd>Ctrl+Y</kbd>)
step back through via changes. The list shows each added via (click to go
to it, double-click X / Y to type a position, current after a run);
<b>Export</b> copies or saves it as CSV in the design tool's coordinates
(Altium's; KiCad's with Y down the page), to place
the vias in the layout. <b>Via</b> picks one of the board's
via types (with a <b>Span</b> choice for blind / buried / micro types), or
copies the nearest via on the net. With no scenario selected it makes a
vias-only one. Other nets' pours and planes the via passes
through are repoured with a hole at the <b>Clearance</b> (per scenario,
starting at the board's PlaneClearance rule; <b>Board rule</b> resets it).
A via is refused when its net has copper on fewer than two of its layers
(it would carry no current), when its pad would touch another net's tracks,
pads or fixed regions, or when it overlaps another via. Added vias exist
only in the scenario; <b>Clear</b> removes them.</li>
<li>The lower table compares each node (drop, voltage, margin, |J|, power) and the
headline numbers (worst drop, failures, copper I&sup2;R loss) against base,
marked better / worse. Use <b>Export table</b> to copy or save the node comparison.</li>
<li>The overview compares every current run. Board and the lower tables
compare one selected run with the base. For an <i>Out of date</i> scenario,
choose <b>Show previous run</b> to inspect the saved result. Run it again
to include it in the overview.</li>
<li><b>Make this the base</b> copies a scenario's changes into the Properties
tab's Base properties and makes its result the base result (re-solving if
the result is missing or out of date). A scenario that adds vias can't be
made the base: they aren't on the board.</li>
<li>Scenarios and their results are saved with the project (.fypa).
In <b>Reports &gt; Generate Report…</b>, tick <b>Include the scenarios</b>
to share current results. Other rows show their status. The report verdict
applies to the base design.</li>
</ul>
"""),
    ("Heat for FYTA", """
<p><b>File &gt; Export &gt; Heat for FYTA…</b> saves the solved run's heat
as a <code>.fyheat</code> file for FYTA, the thermal analyser, which reads
it with <b>File &gt; Import FYPA Results…</b>. Tick either or both:</p>
<ul>
<li><b>Part power</b>: each part's supply rails as solved. A load gives
the voltage across its pins and its current; a regulator its input and its
output, so FYTA books the difference, its loss; a series part or diode its
loss. FYTA shows them for review before applying them.</li>
<li><b>Copper heating</b>: the I&sup2;R heat in every copper triangle and
via, which FYTA adds to the board on top of the parts' power. It needs a
solved run.</li>
</ul>
<p>The file is for the base design, not a scenario. The external switch FETs
and freewheel diodes of a regulator have no figure of their own: their loss
is in the regulator's.</p>
"""),
    ("Check FYPA yourself", """
<p>The <code>validate</code> command solves small boards whose answers are
known and prints FYPA's figure beside each one, so you can see on your own
computer how close FYPA comes. From a command prompt in FYPA's folder:</p>
<pre>FYPA.exe validate --output validation-tables.md</pre>
<p class='muted'>From a source checkout: <code>uv run FYPA.py validate</code>
(without <code>--output</code> it prints the tables).</p>
<ul>
<li><b>The DC copper solve</b>: current density on seven shapes, current in
vias that share unequally, and voltage on shapes with published answers,
each at the default mesh and a fine one.</li>
<li><b>One check for each other feature</b>, at the default mesh:
regulators (LDO, buck, negative output, multi-phase), series parts and
diodes (with a freewheel diode), remote sense, the electro-thermal model,
Scenario scaling on the Sandbox, and worst case and copper sensitivity
against solving every case outright.</li>
</ul>
<p>Each row has its pass mark. The last line counts them, for example
<code>161 checks, 0 outside their pass mark</code>; a row outside its mark
is listed above it and the command exits with code 1. A case that could not
run, because the example boards are not beside FYPA, is listed after it as
NOT RUN. It takes about a
minute. What each reference is: <code>docs/validation.md</code>. To check
FYPA by hand on the Sandbox design, see the user guide's <i>Check FYPA
yourself in five minutes</i>.</p>
"""),
)




def _help_tab_html(expanded: set[str]) -> str:
    """Render the Help tab - theme-aware <style> block + one collapsible
    section per tab. Only the titles in *expanded* show their body; each
    heading is a ``toggle:<title>`` anchor the browser's anchorClicked
    handler flips. ``toggle:*`` expands everything, ``toggle:-`` collapses it."""
    t = current_theme()
    link = f"color:{t['accent']}; text-decoration:none;"
    parts = [
        _help_tab_style(),
        f"<p class='muted'>"
        f"<a href='toggle:*' style='{link}'>Expand all</a> &nbsp;&middot;&nbsp; "
        f"<a href='toggle:-' style='{link}'>Collapse all</a></p>",
    ]
    for title, body in _HELP_SECTIONS:
        is_open = title in expanded
        arrow = "&#9662;" if is_open else "&#9656;"  # ▼ / ▶
        parts.append(
            f"<h2><a href='toggle:{title}' style='color:{t['fg_strong']};"
            f" text-decoration:none;'>{arrow} {title}</a></h2>")
        if is_open:
            parts.append(body)
    return "".join(parts)

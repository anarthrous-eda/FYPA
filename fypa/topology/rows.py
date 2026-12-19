"""Rows layout for the topology diagram: one row per power origin.

The classic layout puts every directive in one left-to-right chain of columns
and routes every net between them, which on a real board turns into a single
very wide row with long wires running over most of it. This layout instead
breaks the PDN into rows a reader can take in one at a time:

* Each SOURCE starts a row. Each REGULATOR starts its own row, placed under the
  row that feeds it and indented one step per conversion stage, so the row
  order reads as the power tree.
* Within a row, nets fan out left to right as a tree: a net's driver on the
  left, everything it feeds stacked in the next column. Tree wiring never
  crosses itself, so there are no bridges and no long horizontal runs.
* A connection that leaves the row is not drawn as a wire. Both ends get a
  power-port tag instead (``→ U6`` where the regulator is fed, the input net
  on the regulator's own row), and clicking a tag pans to the other end.
* With ``cascade`` on, regulators are not given rows of their own: each is
  drawn inline as a child of the rail that feeds it, and its outputs carry
  on to the right in the same row.
* Returns get a local ground symbol on each part instead of a shared rail.
* Rails nothing drives get their own rows, opened by a warning tag.
* 0 Ω auto-bridges on nets no source, sink or regulator touches (I²C pull-up
  links and the like) are listed at the end, hidden unless asked for.

Every port is either wired, tagged or grounded, so no connection is lost when
the tree has to give up on drawing a wire (loops, parts with several rails,
parallel sources).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

from fypa.topology.constants import (
    BODY_PAD,
    GND_NET,
    HEADER_H,
    MARGIN,
    NODE_W,
    PORT_ROW_H,
    TAG_POINT,
    TAG_TEXT_PAD,
)
from fypa.topology.gauges import (
    GAUGE_INSET,
    GAUGE_NODE_W,
    PORT_V_ROOM,
    GaugeSpec,
    base_terminal,
    gauge_row_h,
    gauge_specs,
)
from fypa.topology.metadata.layout_bridge import parse_topology_directives
from fypa.topology.metadata.specs import (
    jump_row_for_directive,
    natural_sort_key,
    spec_port_role,
)
from fypa.topology.metadata_schema import NodeSpec, TopologyMetadata
from fypa.topology.terminal_roles import is_output_port, is_single_net_node
from fypa.topology.types import (
    NodeGauge,
    TopologyBand,
    TopologyModel,
    TopologyNode,
    TopologyPort,
    TopologyTag,
    TopologyWire,
)
from fypa.topology.util import (
    CHIP_MIN_W,
    chip_width,
    estimate_text_width,
    format_directive_value,
    truncate_label,
)
from fypa.worst_case import tolerance_text

# --- geometry ---------------------------------------------------------------

BAND_H = 26.0            # row header text band above a row's content
ROW_GAP = 22.0           # empty space between one row's content and the next band
SIBLING_GAP = 12.0       # between stacked subtrees fed by the same net
DEPTH_INDENT = 32.0      # per regulator stage
BUS_INSET = 22.0         # bus x distance in front of the child column
BUS_SPACING = 14.0       # between buses of one node's sibling output nets
MIN_TRUNK = 56.0         # shortest wire from a driver port to its bus
LABEL_FONT = 8.0
LABEL_PAD = 10.0         # each side of a wire label along its trunk
LABEL_RISE = 7.0         # wire label centre above the wire
TAG_H = 16.0
TAG_STUB = 14.0          # wire between a port and its tag
TAG_FONT = 8.0
VALUE_ROW_H = 14.0       # extra body line showing the directive value
GND_STUB = 8.0           # wire from a bottom GND port down to the symbol
GND_GLYPH_H = 14.0       # height of the three-bar ground symbol
GND_PORT_SPACING = 28.0
CHIP_W = CHIP_MIN_W      # narrowest chip; wider when the designator needs it
CHIP_H = 20.0
CHIP_GAP = 10.0
BRIDGE_WRAP_W = 700.0    # min wrap width of the off-tree bridges list

PASSIVE_ROLES = ("RESISTOR", "SERIES", "AUTO_BRIDGE")
ORIGIN_ROLES = ("SOURCE", "REGULATOR")


def tag_width(text: str) -> float:
    return estimate_text_width(text, TAG_FONT) + 2 * TAG_TEXT_PAD + TAG_POINT


def _label_width(text: str) -> float:
    return estimate_text_width(text, LABEL_FONT) + 2 * LABEL_PAD


def add_sink_text(n: int) -> str:
    return f"+ SINK ({n})"


def add_stub_len(net: str) -> float:
    """Labelled wire from a load-less driver port to its "+ SINK" handle."""
    return max(MIN_TRUNK, _label_width(truncate_label(net)))


# --- parsed parts -----------------------------------------------------------


@dataclass
class _Port:
    name: str
    net: str          # wire net (GND_NET for any ground alias)
    label: str        # display net name
    tooltip: str
    side: str         # side from the spec (flow-oriented)
    sort_key: int
    role: str         # effective role of this port


@dataclass
class _Part:
    spec: NodeSpec
    node_id: str
    kind: str         # "origin" | "passive" | "load"
    ports: list[_Port]
    auto_bridge: bool = False

    @property
    def power_ports(self) -> list[_Port]:
        return [p for p in self.ports if p.net and p.net != GND_NET]

    @property
    def gnd_ports(self) -> list[_Port]:
        return [p for p in self.ports if p.net == GND_NET]

    @property
    def self_bridge(self) -> bool:
        """A passive whose every rail port sits on one net (a 0 Ω link
        between two copper names merged into one rail)."""
        rail = self.power_ports
        if self.kind != "passive" or self.gnd_ports or not rail:
            return False
        # Ports on one net are often deduplicated to a single P row.
        return len({p.net for p in rail}) == 1

    def output_ports(self) -> list[_Port]:
        return [
            p for p in self.power_ports
            if p.role in ORIGIN_ROLES and is_output_port(p.role, p.name, p.side)
        ]

    def propagating(self, p: _Port) -> bool:
        """Does power continue through this part from port ``p``?"""
        return self.kind == "passive" and p.role in PASSIVE_ROLES


def _parts_from_specs(specs: list[NodeSpec]) -> list[_Part]:
    parts: list[_Part] = []
    for s in specs:
        resolved = s.get("resolved_ports") or {}
        ports: list[_Port] = []
        for pname, side, sk in s["port_defs"]:
            rp = resolved.get(pname)
            if rp is None:
                continue
            ports.append(_Port(
                name=pname,
                net=rp.wnet or "",
                label=rp.plabel or rp.wnet or "",
                tooltip=rp.tooltip,
                side=side,
                sort_key=sk,
                role=spec_port_role(s, pname),
            ))
        roles = {p.role for p in ports} | {s["role"]}
        part = _Part(spec=s, node_id=s["node_id"], kind="load", ports=ports)
        if part.output_ports():
            part.kind = "origin"
        elif roles & set(PASSIVE_ROLES):
            part.kind = "passive"
        part.auto_bridge = roles <= {"AUTO_BRIDGE"}
        parts.append(part)
    return parts


# --- logical tree -------------------------------------------------------------


@dataclass
class _Branch:
    """One net fanning out from a driver to the parts it feeds.

    On a rail the loader merged through 0 Ω links, a branch may cover just
    one of its pre-merge nets (``pnet``; "" = the driver's own side): the
    links are drawn with their far side as a branch of its own, so parts
    past ``R106`` hang off ``R106`` even though both sides are one net."""

    net: str
    label: str
    children: list[_Child] = field(default_factory=list)
    driver: str = ""                 # designator (upper) of the driving part
    split: _Split | None = None
    pnet: str = ""                   # pre-merge net (upper) this branch draws


@dataclass
class _Split:
    """How a merged rail divides into its pre-merge nets, from its driver."""

    roots: set[str]                  # the driver's pre-merge net(s), upper
    side: dict[str, str]             # designator -> pre-merge net it hangs on
    far: dict[str, tuple[str, str]]  # link node_id -> (far net upper, label)
    names: dict[str, str] = field(default_factory=dict)  # upper -> as written

    def root_label(self) -> str:
        """The driver's own pre-merge net name, when it sits on exactly one."""
        if len(self.roots) != 1:
            return ""
        (root,) = self.roots
        return self.names.get(root, "")


def _designator(part: _Part) -> str:
    return str(part.spec.get("designator") or "").split("#")[0].upper()


def _shorted_pair(part: _Part) -> tuple[str, str] | None:
    """The two pre-merge nets an auto-bridge shorted (``A ↔ B``), if any."""
    text = str((part.spec.get("directive") or {}).get("shorted_nets") or "")
    if "\u2194" not in text:
        return None
    a, b = (x.strip() for x in text.split("\u2194", 1))
    if not a or not b or a.upper() == b.upper():
        return None
    return a, b


@dataclass
class _Child:
    kind: str                     # "node" | "chip" | "ref"
    part: _Part
    in_ports: list[str] = field(default_factory=list)  # wired to the parent bus
    branches: dict[str, _Branch] = field(default_factory=dict)  # port -> branch

    def size(self) -> int:
        return 1 + sum(c.size() for b in self.branches.values() for c in b.children)


@dataclass
class _Row:
    kind: str                     # "source" | "regulator" | "undriven" | "other"
    depth: int
    root: _Child | None = None    # origin part (source / regulator rows)
    root_branch: _Branch | None = None  # undriven rows: tree from a bare net
    extra: list[_Child] = field(default_factory=list)  # "other" rows


class _TreeBuilder:
    """Claims parts and nets row by row (breadth-first within a row)."""

    def __init__(self, parts: list[_Part]) -> None:
        self.parts = {p.node_id: p for p in parts}
        self.by_net: dict[str, list[tuple[_Part, _Port]]] = defaultdict(list)
        for part in parts:
            for port in part.power_ports:
                self.by_net[port.net].append((part, port))
        self.placed: set[str] = set()
        self.net_done: set[str] = set()
        # regulator node_id -> list of nets on which a "→ U6" ref was placed
        self.refs: dict[str, list[str]] = defaultdict(list)
        self.ref_order: list[str] = []
        # net (upper) -> designators (upper) that could be added as a SINK;
        # None = no "+ SINK" handles at all. Set by build_rows_model.
        self.add_candidates: dict[str, set[str]] | None = None
        # pre-merge net (upper) -> designators (upper) with a pin on it, for
        # rails merged through 0 Ω links; None = draw links as plain chips.
        self.premerge: dict[str, set[str]] | None = None
        # merged rail net -> its pre-merge structure, once a branch on it
        # has planned one (see _plan_split).
        self.splits: dict[str, _Split] = {}
        # Cascade: a regulator is drawn inline where its input rail first
        # reaches it (in the feeding row) instead of on a row of its own.
        self.cascade = False
        # Voltage gauges in SINK / regulator-input blocks with a minimum:
        # "" (none), "bar" or "text".
        self.gauges = ""
        # Port voltage labels are drawn: keep wire runs long enough for them.
        self.port_voltages = False

    def tag_stub(self, has_voltage: bool) -> float:
        """Wire between a port and its tag: long enough for the port's
        voltage label (drawn under the stub) when it gets one."""
        if self.port_voltages and has_voltage:
            return max(TAG_STUB, PORT_V_ROOM)
        return TAG_STUB

    def add_sink_count(self, net: str, branch: _Branch | None = None) -> int:
        """Candidate loads on ``net`` not already drawn on it (any role) -
        only those on ``branch``'s side of a merged rail's links."""
        if self.add_candidates is None or not net or net == GND_NET:
            return 0
        cands = self.add_candidates.get(net.upper())
        if not cands:
            return 0
        if branch is not None and branch.split is not None:
            cands = {d for d in cands if self._on_side(branch, d)}
        drawn = {_designator(part) for part, _ in self.by_net.get(net, [])}
        return len(cands - drawn)

    def _on_side(self, branch: _Branch, designator: str) -> bool:
        sp = branch.split
        if sp is None:
            return True
        where = sp.side.get(designator)
        if where is None or where in sp.roots:
            return not branch.pnet
        return where == branch.pnet

    def _plan_split(self, net: str, driver: str) -> _Split | None:
        """Pre-merge structure of ``net`` seen from ``driver``: each 0 Ω link
        oriented away from the driver's own net, each part on the side
        nearest the driver. ``None`` when nothing is known or nothing splits."""
        if not self.premerge or not driver:
            return None
        links = []
        for part, _ in self.by_net.get(net, []):
            pair = _shorted_pair(part) if part.self_bridge else None
            if pair and all(x.upper() in self.premerge for x in pair):
                links.append((part, pair))
        if not links:
            return None
        links.sort(key=lambda lp: natural_sort_key(lp[0].node_id))
        nets = {x.upper() for _, pair in links for x in pair}
        names = {x.upper(): x for _, pair in links for x in pair}
        roots = {n for n in nets if driver in self.premerge[n]}
        if not roots:
            return None
        depth = dict.fromkeys(roots, 0)
        far: dict[str, tuple[str, str]] = {}
        used: set[str] = set()
        frontier = sorted(roots)
        while frontier:
            nxt: list[str] = []
            for n in frontier:
                for part, (a, b) in links:
                    if part.node_id in used or n not in (a.upper(), b.upper()):
                        continue
                    used.add(part.node_id)
                    other, label = (b.upper(), b) if n == a.upper() else (a.upper(), a)
                    if other in depth:
                        continue  # a loop of links: drawn as a plain chip
                    depth[other] = depth[n] + 1
                    far[part.node_id] = (other, label)
                    nxt.append(other)
            frontier = nxt
        if not far:
            return None
        side: dict[str, str] = {}
        # Deepest first, so a part on several sides keeps the nearest one.
        for n, _ in sorted(depth.items(), key=lambda kv: -kv[1]):
            for des in self.premerge[n]:
                side[des] = n
        return _Split(roots=roots, side=side, far=far, names=names)

    def premerge_side(
        self, part: _Part, net: str, port: str = "",
    ) -> tuple[str, str] | None:
        """``(pre-merge net upper, as written)`` that ``part`` (its ``port``,
        when given) sits on along the merged rail ``net``, when that rail is
        drawn split at its links: a SINK past ``R8`` is on ``VDD_CON``, not
        the ``VDD`` the merge kept. A part with pins on several sides goes by
        the net ``port``'s directive asked for. ``None`` when the rail isn't
        split, ``part`` is one of its links, or no one side fits."""
        sp = self.splits.get(net)
        if sp is None or not self.premerge or part.self_bridge:
            return None
        des = _designator(part)
        on = [n for n in sp.names if des in self.premerge.get(n, ())]
        if len(on) > 1 and port:
            term = (part.spec.get("terms") or {}).get(port) or {}
            asked = str(term.get("requested_net") or "").upper()
            on = [n for n in on if n == asked]
        if len(on) != 1:
            return None
        return on[0], sp.names[on[0]]

    def tag_text(self, part: _Part, port: _Port) -> str:
        """What a tag on ``port`` reads: its pre-merge net when it has one
        (:meth:`premerge_side`), else its rail."""
        side = self.premerge_side(part, port.net, port.name)
        return side[1] if side is not None else port.net

    def _far_port(self, part: _Part, near: list[str], label: str, net: str) -> str:
        """The port a link's far side is drawn from. The two ends of a link
        on one net are usually one port, so add the other end back."""
        rail = [p for p in part.power_ports if p.name not in near]
        if rail:
            return rail[0].name
        names = {p.name for p in part.ports}
        name = next(n for n in ("N", "P", "N2", "P2") if n not in names)
        part.ports.append(_Port(
            name=name, net=net, label=label,
            tooltip=f"{label} (merged into {net} through {part.spec['label']})",
            side="right", sort_key=len(part.ports), role="AUTO_BRIDGE",
        ))
        return name

    def grow(self, branches: list[_Branch]) -> None:
        """Fill ``branches`` (nets already marked done) breadth-first."""
        queue = list(branches)
        while queue:
            branch = queue.pop(0)
            if branch.split is None and not branch.pnet:
                branch.split = self._plan_split(branch.net, branch.driver)
                if branch.split is not None:
                    self.splits.setdefault(branch.net, branch.split)
                # The driver's side of a merged rail goes by its own
                # pre-merge name (J4 → +12V_MEZZ → R80 → +12V_IN), not the
                # name the merge kept.
                if branch.split is not None and (own := branch.split.root_label()):
                    branch.label = own
            seen_ref: set[str] = set()
            for part, port in sorted(
                self.by_net.get(branch.net, []),
                key=lambda pp: natural_sort_key(pp[0].node_id),
            ):
                if not self._on_side(branch, _designator(part)):
                    continue  # past one of this rail's links: drawn there
                if part.kind == "origin":
                    if port in part.output_ports():
                        continue  # a parallel driver: tagged on its own row
                    if part.node_id in seen_ref:
                        continue
                    seen_ref.add(part.node_id)
                    if self.cascade and part.node_id not in self.placed:
                        branch.children.append(self._inline_origin(part, branch))
                        queue.extend(branch.children[-1].branches.values())
                        continue
                    branch.children.append(_Child(kind="ref", part=part))
                    self.refs[part.node_id].append(branch.net)
                    if part.node_id not in self.ref_order:
                        self.ref_order.append(part.node_id)
                    continue
                if part.node_id in self.placed:
                    continue
                self.placed.add(part.node_id)
                in_ports = [p.name for p in part.power_ports if p.net == branch.net]
                if part.self_bridge:
                    chip = _Child(kind="chip", part=part, in_ports=in_ports[:1])
                    sp = branch.split
                    if sp is not None and part.node_id in sp.far:
                        fnet, flabel = sp.far[part.node_id]
                        name = self._far_port(part, chip.in_ports, flabel, branch.net)
                        nb = _Branch(net=branch.net, label=flabel,
                                     driver=_designator(part), split=sp, pnet=fnet)
                        chip.branches[name] = nb
                        queue.append(nb)
                    branch.children.append(chip)
                    continue
                kind = "chip" if _series_chip(part, in_ports) else "node"
                child = _Child(kind=kind, part=part, in_ports=in_ports)
                for p in part.power_ports:
                    if p.net == branch.net or not part.propagating(p):
                        continue
                    if p.net in self.net_done:
                        continue  # loop / already drawn: tagged later
                    self.net_done.add(p.net)
                    nb = _Branch(net=p.net, label=p.net, driver=_designator(part))
                    child.branches[p.name] = nb
                    queue.append(nb)
                branch.children.append(child)
        for b in branches:
            _sort_branch_tree(b)

    def _output_branches(self, part: _Part, child: _Child) -> list[_Branch]:
        """Open a branch on each of ``part``'s output rails not drawn yet."""
        new: list[_Branch] = []
        for p in part.output_ports():
            if p.net in self.net_done:
                continue
            self.net_done.add(p.net)
            nb = _Branch(net=p.net, label=p.net, driver=_designator(part))
            child.branches[p.name] = nb
            new.append(nb)
        return new

    def _inline_origin(self, part: _Part, branch: _Branch) -> _Child:
        """Cascade: a regulator wired straight off the rail that feeds it.
        Its output branches are returned unfilled on the child, for the
        caller's breadth-first queue. Any other input rail it has is tagged
        (and gets a ``→ U6`` ref where that rail is drawn)."""
        self.placed.add(part.node_id)
        outs = part.output_ports()
        in_ports = [
            p.name for p in part.power_ports if p.net == branch.net and p not in outs
        ]
        child = _Child(kind="node", part=part, in_ports=in_ports)
        self._output_branches(part, child)
        return child

    def origin_child(self, part: _Part) -> _Child:
        self.placed.add(part.node_id)
        child = _Child(kind="node", part=part)
        new = self._output_branches(part, child)
        self.grow(new)
        return child


def _series_chip(part: _Part, in_ports: list[str]) -> bool:
    """A plain two-terminal SERIES part (fuse, shunt, ferrite, inductor DCR)
    drawn as a one-line chip like a 0 Ω link: one rail in on the left, one
    out on the right, no return. Multi-channel or grounded SERIES parts keep
    the full card, which has room for their extra ports."""
    rail = part.power_ports
    return (
        part.kind == "passive"
        and not part.auto_bridge
        and not part.gnd_ports
        and not part.spec.get("sections")
        and len(rail) == 2
        and len({p.net for p in rail}) == 2
        and len(in_ports) == 1
        and all(p.role in ("RESISTOR", "SERIES") for p in rail)
    )


def _child_order(c: _Child) -> tuple:
    rank = {"node": 0, "chip": 2, "ref": 1}[c.kind]
    # A SERIES chip sorts like the SERIES card it replaces; only 0 Ω link
    # chips (self-bridges) go to the end.
    series_chip = c.kind == "chip" and not c.part.self_bridge
    if (c.kind == "node" or series_chip) and c.part.kind == "passive":
        return (0, -c.size(), natural_sort_key(c.part.node_id))
    if c.kind == "node":
        return (1, 0, natural_sort_key(c.part.node_id))
    return (1 + rank, 0, natural_sort_key(c.part.node_id))


def _sort_branch_tree(branch: _Branch) -> None:
    branch.children.sort(key=_child_order)
    for c in branch.children:
        for b in c.branches.values():
            _sort_branch_tree(b)


def _pick_undriven_root(parts: list[_Part], builder: _TreeBuilder) -> str | None:
    """Rail an undriven row starts from: the net most parts take power *from*.

    Spec port sides are already flow-oriented (inputs left), so prefer a net
    that appears on left-side ports and not on right-side ones.
    """
    score: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for part in parts:
        if part.node_id in builder.placed or part.auto_bridge:
            continue
        for p in part.power_ports:
            if p.net in builder.net_done:
                continue
            if p.side == "right":
                score[p.net][0] += 1
            else:
                score[p.net][1] += 1
    if not score:
        return None
    return min(
        score,
        key=lambda n: (score[n][0], -score[n][1], natural_sort_key(n)),
    )


def _plan_rows(
    parts: list[_Part], premerge: dict[str, set[str]] | None = None,
    *, cascade: bool = False,
) -> tuple[list[_Row], list[_Part], _TreeBuilder]:
    builder = _TreeBuilder(parts)
    builder.premerge = premerge
    builder.cascade = cascade
    rows: list[_Row] = []
    origins = sorted(
        (p for p in parts if p.kind == "origin"),
        key=lambda p: (
            0 if any(pt.role == "SOURCE" for pt in p.ports) else 1,
            natural_sort_key(p.node_id),
        ),
    )

    def emit(part: _Part, depth: int) -> None:
        kind = "source" if any(pt.role == "SOURCE" for pt in part.output_ports()) else "regulator"
        before = len(builder.ref_order)
        row = _Row(kind=kind, depth=depth, root=builder.origin_child(part))
        rows.append(row)
        for reg_id in list(builder.ref_order[before:]):
            if reg_id not in builder.placed:
                emit(builder.parts[reg_id], depth + 1)

    for part in origins:
        if part.node_id not in builder.placed:
            emit(part, 0)

    # Rails nothing drives: one row each, starting from the input-most net.
    while True:
        root = _pick_undriven_root(parts, builder)
        if root is None:
            break
        builder.net_done.add(root)
        branch = _Branch(net=root, label=root)
        builder.grow([branch])
        rows.append(_Row(kind="undriven", depth=0, root_branch=branch))
        for reg_id in list(builder.ref_order):
            if reg_id not in builder.placed:
                emit(builder.parts[reg_id], 1)

    leftovers = [
        p for p in parts
        if p.node_id not in builder.placed and not p.auto_bridge
    ]
    if leftovers:
        row = _Row(kind="other", depth=0)
        for p in sorted(leftovers, key=lambda p: natural_sort_key(p.node_id)):
            builder.placed.add(p.node_id)
            row.extra.append(_Child(kind="node", part=p))
        rows.append(row)

    hidden = [p for p in parts if p.node_id not in builder.placed]
    return rows, hidden, builder


# --- geometry -----------------------------------------------------------------


@dataclass
class _Shape:
    """A child's local geometry, before it is placed."""

    width: float
    height: float          # body height
    extent: float          # body + anything hanging below (ground symbol)
    port_xy: dict[str, tuple[float, float]]   # local port positions
    port_side: dict[str, str]
    left_tags: float = 0.0     # how far tags reach left of the body
    right_tags: float = 0.0    # how far tags reach right of the body
    tagged: list[str] = field(default_factory=list)
    gauges: list[GaugeSpec] = field(default_factory=list)
    gauge_top: float = 0.0     # local y of the first gauge row


def _node_shape(child: _Child, builder: _TreeBuilder) -> _Shape:
    part = child.part
    if child.kind == "ref":
        w = tag_width(part.spec["label"])
        return _Shape(w, TAG_H, TAG_H, {"in": (0.0, TAG_H / 2)}, {"in": "left"})
    if child.kind == "chip":
        chip_w = _chip_w(part)
        port_xy = {}
        sides = {}
        if child.in_ports:
            port_xy[child.in_ports[0]] = (0.0, CHIP_H / 2)
            sides[child.in_ports[0]] = "left"
        for name in child.branches:  # a link's / SERIES part's far side
            port_xy[name] = (chip_w, CHIP_H / 2)
            sides[name] = "right"
        shape = _Shape(chip_w, CHIP_H, CHIP_H, port_xy, sides)
        shape.right_tags = _empty_branch_reach(child, builder)
        if not part.self_bridge:
            # A SERIES chip whose far rail is already drawn (a loop): its
            # out port is tagged like a card's would be.
            for p in part.power_ports:
                if p.name in port_xy:
                    continue
                port_xy[p.name] = (chip_w, CHIP_H / 2)
                sides[p.name] = "right"
                shape.tagged.append(p.name)
                shape.right_tags = max(
                    shape.right_tags, TAG_STUB + tag_width(truncate_label(
                        builder.tag_text(part, p))))
        return shape

    branch_ports = set(child.branches)
    sides: dict[str, str] = {}
    for p in part.ports:
        if p.net == GND_NET and not part.spec.get("sections"):
            sides[p.name] = "bottom"
        elif p.name in child.in_ports:
            sides[p.name] = "left"
        elif p.name in branch_ports:
            sides[p.name] = "right"
        elif part.kind == "passive" and part.propagating(p) and child.in_ports:
            sides[p.name] = "right"  # flow continues out of the far side
        else:
            sides[p.name] = p.side
    left = sorted((p for p in part.ports if sides[p.name] == "left"), key=_port_order(child))
    right = sorted((p for p in part.ports if sides[p.name] == "right"), key=_port_order(child))
    bottom = [p for p in part.ports if sides[p.name] == "bottom"]
    n_rows = max(len(left), len(right), 1)
    value = _value_text(part)
    gauges = gauge_specs(part.spec) if builder.gauges else []
    gauge_top = HEADER_H + BODY_PAD + n_rows * PORT_ROW_H + 2.0
    h = HEADER_H + BODY_PAD + n_rows * PORT_ROW_H + BODY_PAD
    if gauges:
        h += 2.0 + len(gauges) * gauge_row_h(builder.gauges)
        if not value:
            h += 6.0   # clear of the jump icon in the bottom corner
    if value:
        h += VALUE_ROW_H
    node_w = GAUGE_NODE_W if gauges else NODE_W
    port_xy: dict[str, tuple[float, float]] = {}
    for i, p in enumerate(left):
        port_xy[p.name] = (0.0, HEADER_H + BODY_PAD + i * PORT_ROW_H + PORT_ROW_H / 2)
    for i, p in enumerate(right):
        port_xy[p.name] = (node_w, HEADER_H + BODY_PAD + i * PORT_ROW_H + PORT_ROW_H / 2)
    n_b = len(bottom)
    for i, p in enumerate(bottom):
        port_xy[p.name] = (node_w / 2 + (i - (n_b - 1) / 2) * GND_PORT_SPACING, h)
    extent = h + (GND_STUB + GND_GLYPH_H if bottom else 0.0)

    shape = _Shape(node_w, h, extent, port_xy, sides,
                   gauges=gauges, gauge_top=gauge_top)
    # A side with a voltage label: every tag on it keeps clear of the label
    # (it hangs under its own port's wire, over the next row's tag).
    volt_sides = {sides[p.name] for p in part.ports if _carries_voltage(part, p.name)}
    for p in part.ports:
        if p.net == GND_NET:
            continue
        if p.name in child.in_ports or p.name in branch_ports:
            continue
        shape.tagged.append(p.name)
        reach = (builder.tag_stub(sides[p.name] in volt_sides)
                 + tag_width(truncate_label(builder.tag_text(part, p))))
        if sides[p.name] == "left":
            shape.left_tags = max(shape.left_tags, reach)
        else:
            shape.right_tags = max(shape.right_tags, reach)
    # Branches with nothing on them are tagged once placement is done; keep
    # room for those tags too so wire labels don't land on them.
    shape.right_tags = max(shape.right_tags, _empty_branch_reach(
        child, builder, volts="right" in volt_sides))
    return shape


def _empty_branch_reach(child: _Child, builder: _TreeBuilder, *,
                        volts: bool = False) -> float:
    """How far right the end tag / "+ SINK" handle of ``child``'s load-less
    branches reach past its body (``volts``: the right side has a voltage
    label, so its tags sit further out)."""
    reach = 0.0
    for branch in child.branches.values():
        if branch.children:
            continue
        n_add = builder.add_sink_count(branch.net, branch)
        if n_add:
            r = add_stub_len(branch.label) + tag_width(add_sink_text(n_add))
        else:
            r = builder.tag_stub(volts) + tag_width(truncate_label(branch.label))
        reach = max(reach, r)
    return reach


def _carries_voltage(part, port_name: str) -> bool:
    """Whether a card's port gets a solved voltage label (the same rule as
    the port's ``vkey``: the supply side of a SOURCE / SINK / REGULATOR)."""
    pd = (part.spec.get("port_directives") or {}).get(port_name)
    return (pd is not None
            and base_terminal(port_name) in ("P", "IN_P", "OUT_P")
            and pd.get("role") in ("SOURCE", "SINK", "REGULATOR"))


def _port_order(child: _Child):
    """Wired inputs first, then branch drivers, then by spec order."""
    branch_ports = list(child.branches)

    def key(p: _Port) -> tuple:
        if p.name in child.in_ports:
            return (0, child.in_ports.index(p.name), 0)
        if p.name in branch_ports:
            return (1, branch_ports.index(p.name), 0)
        return (2, p.sort_key, 0)

    return key


def _chip_w(part: _Part) -> float:
    """Chip width that fits this part's designator and value side by side."""
    s = part.spec
    return chip_width(
        s["label"], _value_text(part),
        has_icon=bool(jump_row_for_directive(s["directive"])),
    )


def _value_text(part: _Part) -> str:
    return directive_value_text(part.spec.get("directive") or {})


def directive_value_text(d: dict) -> str:
    """Short value for a metadata directive: ``12 V``, ``5 mΩ``, ``10 A``,
    ``BUCK · 1 V``. Shared by the Topology blocks and the part sidebar so
    both say the same thing."""
    value = format_directive_value(d)
    if value and d.get("role") in ("SOURCE", "REGULATOR"):
        # The output range, as a tolerance: "3.3 V ±5%".
        tol = tolerance_text(d)
        if tol:
            value = f"{value} {tol}"
    if d.get("role") == "REGULATOR":
        kind = str(d.get("smps_topology") or d.get("regulator_type") or "").strip()
        phases = int(d.get("phases") or 0)
        if kind and phases > 1:
            kind = f"{kind} ×{phases}"
        if kind and d.get("value") is not None:
            return f"{kind} · {value}"
        if d.get("value") is None:
            return str(d.get("value_str") or "").strip()
    return value


class _Placer:
    def __init__(
        self,
        builder: _TreeBuilder,
        add_candidates: Mapping[str, Collection[str]] | None = None,
    ) -> None:
        self.builder = builder
        if add_candidates is not None:
            builder.add_candidates = {
                k.upper(): {d.upper() for d in v} for k, v in add_candidates.items()
            }
        self.nodes: list[TopologyNode] = []
        self.wires: list[TopologyWire] = []
        self.tags: list[TopologyTag] = []
        self.gnd_glyphs: list[tuple[float, float]] = []
        self.max_x = 0.0
        # net -> point where it is drawn from (driver port), for tag targets
        self.net_home: dict[str, tuple[float, float]] = {}
        # (merged net, pre-merge net upper) -> a link's far-side port, where
        # that side of the rail is drawn from
        self.far_home: dict[tuple[str, str], tuple[float, float]] = {}
        # regulator node_id -> list of (net, ref tag point)
        self.ref_points: dict[str, list[tuple[str, tuple[float, float]]]] = defaultdict(list)
        self.node_pos: dict[str, tuple[float, float]] = {}
        # deferred tags: (node, port, side) resolved once every net home is known
        self.pending_tags: list[tuple[TopologyNode, TopologyPort, _Part]] = []
        self.feed_tags: list[tuple[TopologyTag, str, str]] = []
        # driver ports whose net has nothing hanging off it in this row
        self.pending_ends: list[tuple[TopologyPort, _Branch | None]] = []

    # -- bookkeeping --------------------------------------------------------

    def _grow_x(self, x: float) -> None:
        self.max_x = max(self.max_x, x)

    def _shape(self, child: _Child) -> _Shape:
        return _node_shape(child, self.builder)

    # -- subtree measurement ------------------------------------------------

    def first_in_offset(self, child: _Child, shape: _Shape) -> float:
        if child.kind == "ref":
            return TAG_H / 2
        if child.in_ports:
            return shape.port_xy[child.in_ports[0]][1]
        return HEADER_H + BODY_PAD + PORT_ROW_H / 2

    # -- placement ------------------------------------------------------------

    def place_child(
        self, child: _Child, x: float, top: float,
    ) -> tuple[float, list[tuple[float, float]]]:
        """Place ``child`` with its left edge at ``x``; return (bottom, in points)."""
        shape = self._shape(child)
        part = child.part
        if child.kind == "ref":
            y = top + TAG_H / 2
            text = part.spec["label"]
            tag = TopologyTag(
                net="",
                text=text,
                kind="ref",
                x=x,
                y=y,
                width=shape.width,
                height=TAG_H,
                target_node=part.node_id,
            )
            self.tags.append(tag)
            self._grow_x(x + shape.width)
            return top + TAG_H, [(x, y)]

        node = self._make_node(child, shape, x, top)
        self.nodes.append(node)
        self.node_pos[part.node_id] = (x, top)
        self._grow_x(x + shape.width + shape.right_tags)
        ports = {p.terminal: p for p in node.ports}
        in_points = [(ports[n].x, ports[n].y) for n in child.in_ports if n in ports]
        bottom = top + shape.extent

        for p in node.ports:
            if p.side == "bottom":
                self.wires.append(TopologyWire(
                    net=GND_NET,
                    path_d=f"M {p.x:.1f},{p.y:.1f} V {p.y + GND_STUB:.1f}",
                    src_node=node.node_id,
                    src_terminal=p.terminal,
                    routing_kind="gnd_local",
                ))
                self.gnd_glyphs.append((p.x, p.y + GND_STUB))
            elif p.terminal in shape.tagged:
                self.pending_tags.append((node, p, part))

        if child.branches:
            bottom = max(bottom, self._place_branches(child, node, shape, x, top))
        return bottom, in_points

    def _place_branches(
        self, child: _Child, node: TopologyNode, shape: _Shape, x: float, top: float,
    ) -> float:
        ports = {p.terminal: p for p in node.ports}
        branches = sorted(
            ((ports[name], b) for name, b in child.branches.items() if name in ports),
            key=lambda pb: pb[0].y,
        )
        if not branches:
            return top
        nb = len(branches)
        child_shapes = {
            id(c): self._shape(c) for _, b in branches for c in b.children
        }
        left_clear = BUS_INSET + max(
            (s.left_tags for s in child_shapes.values()), default=0.0,
        )
        label_need = max(
            (_label_width(truncate_label(b.label)) for _, b in branches), default=0.0,
        )
        right_clear = max(
            MIN_TRUNK,
            shape.right_tags + label_need,
            shape.right_tags + BUS_INSET,
        )
        if self.builder.port_voltages:
            # Room for the driver's port voltage before the bus, and each
            # child's between the bus and the child.
            right_clear = max(right_clear, PORT_V_ROOM)
            left_clear = max(left_clear, PORT_V_ROOM)
        node_right = x + shape.width
        cx = node_right + right_clear + (nb - 1) * BUS_SPACING + left_clear
        cursor = top
        bottom = top
        for bi, (drv, branch) in enumerate(branches):
            bus_x = cx - left_clear - bi * BUS_SPACING
            cursor, b_bottom = self._place_branch(
                branch, drv, cx, bus_x, cursor, child_shapes,
                label_from=node_right + shape.right_tags,
            )
            bottom = max(bottom, b_bottom)
        return bottom

    def _place_branch(
        self,
        branch: _Branch,
        drv: TopologyPort,
        cx: float,
        bus_x: float,
        top: float,
        child_shapes: dict[int, _Shape],
        *,
        label_from: float | None = None,
    ) -> tuple[float, float]:
        """Lay out one net's children; return (next free y, bottom).

        ``label_from`` is the leftmost x the net label may start at (clear of
        tags hanging off the driver's other ports).
        """
        net = branch.net
        self.net_home.setdefault(net, (drv.x, drv.y))
        if branch.pnet:
            self.far_home.setdefault((net, branch.pnet), (drv.x, drv.y))
        taps: list[tuple[float, float]] = []
        cursor = top
        bottom = drv.y
        last_body = top   # bottom of the last load's own body (not its subtree)
        for i, c in enumerate(branch.children):
            shape = child_shapes[id(c)]
            off = self.first_in_offset(c, shape)
            ctop = max(cursor, drv.y - off) if i == 0 else cursor
            c_bottom, pts = self.place_child(c, cx, ctop)
            if c.kind == "ref":
                self.ref_points[c.part.node_id].append((net, pts[0]))
                self.tags[-1].net = net
            taps.extend(pts)
            cursor = c_bottom + SIBLING_GAP
            bottom = max(bottom, c_bottom)
            last_body = ctop + shape.extent
        # "+ SINK" handle one tap below the last load's own body - always the
        # same short stub, however deep that load's subtree runs. The subtree
        # is drawn in later columns, which start past the load's right edge,
        # and the handle is narrower than any load with a subtree, so the
        # space under the load in this column is free. A rail with no loads
        # (e.g. the far side of a SERIES part) gets it at the driver port
        # instead of its "no loads" end tag - see resolve_tags.
        n_add = self.builder.add_sink_count(net, branch) if branch.children else 0
        add_y = last_body + SIBLING_GAP + TAG_H / 2
        if n_add:
            cursor = max(cursor, add_y + TAG_H / 2 + SIBLING_GAP)
            bottom = max(bottom, add_y + TAG_H / 2)
        self._route_net(net, branch.label, drv, bus_x, taps, label_from=label_from,
                        branch=branch)
        if n_add:
            self._add_sink_handle(net, branch.label, drv, bus_x, cx, add_y, taps, n_add)
        return cursor, bottom

    def _add_sink_handle(
        self,
        net: str,
        label: str,
        drv: TopologyPort,
        bus_x: float,
        cx: float,
        y: float,
        taps: list[tuple[float, float]],
        n: int,
    ) -> None:
        """Dashed tap off the bus to a dashed ``+ SINK (n)`` tag at ``y``."""
        from_y = max([drv.y] + [ty for _, ty in taps])
        self.wires.append(TopologyWire(
            net=net,
            path_d=f"M {bus_x:.1f},{from_y:.1f} V {y:.1f} H {cx:.1f}",
            routing_kind="add_tap",
            dashed=True,
        ))
        self._add_sink_tag(net, label, cx, y, n)

    def _add_sink_tag(self, net: str, label: str, x: float, y: float, n: int) -> None:
        text = add_sink_text(n)
        w = tag_width(text)
        self.tags.append(TopologyTag(
            net=net, text=text, kind="add", x=x, y=y, width=w, height=TAG_H,
            tooltip=(
                f"{label}: {n} more part(s) on this rail (ICs, connectors) "
                "could be a load.\nClick to add a SINK on it."
            ),
        ))
        self._grow_x(x + w)

    def _add_sink_at_port(self, drv: TopologyPort, n: int, label: str) -> None:
        """A rail with nothing on it yet: a labelled wire out of ``drv`` to
        its "+ SINK" handle, in place of the "no loads" end tag."""
        text = truncate_label(label)
        x0 = drv.x + add_stub_len(label)
        self.wires.append(TopologyWire(
            net=drv.net,
            path_d=f"M {drv.x:.1f},{drv.y:.1f} H {x0:.1f}",
            label=text,
            label_x=(drv.x + x0) / 2,
            label_y=drv.y - LABEL_RISE,
            src_node=drv.node_id,
            src_terminal=drv.terminal,
            routing_kind="row_trunk",
        ))
        self._add_sink_tag(drv.net, label, x0, drv.y, n)

    def _route_net(
        self,
        net: str,
        label: str,
        drv: TopologyPort,
        bus_x: float,
        taps: list[tuple[float, float]],
        *,
        label_from: float | None = None,
        branch: _Branch | None = None,
    ) -> None:
        text = truncate_label(label)
        straight = len(taps) == 1 and abs(taps[0][1] - drv.y) < 0.5
        if not taps:
            # Nothing hangs off this net here: tag it once every part is
            # placed - "continues at …" if the net reaches a part drawn
            # elsewhere (a loop), else "no loads".
            self.pending_ends.append((drv, branch))
            return
        end_x = taps[0][0] if straight else bus_x
        label_x = (drv.x + min(end_x, bus_x)) / 2
        if label_from is not None:
            label_x = max(label_x, label_from + _label_width(text) / 2)
        trunk = TopologyWire(
            net=net,
            path_d=f"M {drv.x:.1f},{drv.y:.1f} H {end_x:.1f}",
            label=text,
            label_x=label_x,
            label_y=drv.y - LABEL_RISE,
            src_node=drv.node_id,
            src_terminal=drv.terminal,
            routing_kind="row_trunk",
        )
        self.wires.append(trunk)
        if straight:
            return
        ys = [drv.y] + [ty for _, ty in taps]
        self.wires.append(TopologyWire(
            net=net,
            path_d=f"M {bus_x:.1f},{min(ys):.1f} V {max(ys):.1f}",
            routing_kind="row_bus",
            bus_x=bus_x,
        ))
        for tx, ty in taps:
            self.wires.append(TopologyWire(
                net=net,
                path_d=f"M {bus_x:.1f},{ty:.1f} H {tx:.1f}",
                routing_kind="row_tap",
            ))

    def _side_has_voltage(self, port: TopologyPort) -> bool:
        """Whether any port on ``port``'s side of its block gets a voltage
        label (the same rule the shape used to reserve room)."""
        if port.vkey:
            return True
        return any(
            p.vkey for node in self.nodes if node.node_id == port.node_id
            for p in node.ports if p.side == port.side)

    def _add_tag_at_port(
        self, port: TopologyPort, net: str, label: str, *, kind: str,
        tooltip: str = "", target: tuple[float, float] | None = None,
    ) -> TopologyTag:
        text = truncate_label(label)
        w = tag_width(text)
        stub = self.builder.tag_stub(self._side_has_voltage(port))
        if port.side == "left":
            tip = port.x - stub
            x0 = tip - w
            path = f"M {tip:.1f},{port.y:.1f} H {port.x:.1f}"
        else:
            x0 = port.x + stub
            path = f"M {port.x:.1f},{port.y:.1f} H {x0:.1f}"
        self.wires.append(TopologyWire(
            net=net, path_d=path, routing_kind="tag_stub",
            src_node=port.node_id, src_terminal=port.terminal,
        ))
        tag = TopologyTag(
            net=net, text=text, kind=kind, x=x0, y=port.y, width=w,
            height=TAG_H, tooltip=tooltip, target=target,
        )
        self.tags.append(tag)
        self._grow_x(x0 + w)
        return tag

    def _make_node(self, child: _Child, shape: _Shape, x: float, y: float) -> TopologyNode:
        part = child.part
        s = part.spec
        resolved = s.get("resolved_ports") or {}
        compact = child.kind == "chip"
        node = TopologyNode(
            node_id=part.node_id,
            label=s["label"],
            designator=s["designator"],
            role=s["role"],
            x=x,
            y=y,
            width=shape.width,
            height=shape.height,
            config_label="",
            has_error=s["has_error"],
            marker=bool(s.get("marker")),
            tooltip=_node_tooltip(part),
            single_net=(
                is_single_net_node(s["role"], s["port_defs"])
                if not s.get("sections") else False
            ),
            bounds=(x, y, shape.width, shape.height),
            jump_row=jump_row_for_directive(s["directive"]),
            compact=compact,
            value_str=_value_text(part),
        )
        style = self.builder.gauges
        row_h = gauge_row_h(style)
        for i, gs in enumerate(shape.gauges):
            node.gauges.append(NodeGauge(
                key=gs.key, label=gs.label, min_v=gs.min_v, max_v=gs.max_v,
                x=x + GAUGE_INSET, y=y + shape.gauge_top + i * row_h,
                width=shape.width - 2 * GAUGE_INSET, height=row_h,
                style=style,
            ))
        for p in part.ports:
            if p.name not in shape.port_xy:
                continue
            lx, ly = shape.port_xy[p.name]
            rp = resolved.get(p.name)
            two_sided = any(
                abs(oy - ly) < 0.5 and abs(ox - lx) > 0.5
                for name, (ox, oy) in shape.port_xy.items() if name != p.name
            )
            pd = (s.get("port_directives") or {}).get(p.name)
            vkey = ""
            if pd is not None and not compact:
                base = base_terminal(p.name)
                if base in ("P", "IN_P", "OUT_P") and pd.get("role") in (
                        "SOURCE", "SINK", "REGULATOR"):
                    plab = str(pd.get("label") or pd.get("designator") or "?")
                    vkey = f"{pd.get('role')}:{plab}:{base}"
            far = child.branches.get(p.name)
            own = far is not None and (
                far.pnet or (far.split is not None and far.split.root_label()))
            if own:
                plabel = far.label
            elif side := self.builder.premerge_side(part, p.net, p.name):
                plabel = side[1]   # the net its pins are on, before the merge
            else:
                plabel = p.label
            node.ports.append(TopologyPort(
                terminal=p.name,
                net=p.net,
                label=truncate_label(plabel, max_len=10 if two_sided else 22),
                side=shape.port_side.get(p.name, p.side),
                x=x + lx,
                y=y + ly,
                node_id=part.node_id,
                role=p.role,
                tooltip=rp.tooltip if rp is not None else p.tooltip,
                vkey=vkey,
            ))
        return node

    # -- rows -----------------------------------------------------------------

    def place_origin_row(self, row: _Row, x: float, top: float) -> float:
        child = row.root
        assert child is not None
        shape = self._shape(child)
        bottom, _ = self.place_child(child, x + shape.left_tags, top)
        return bottom

    def place_undriven_row(self, row: _Row, x: float, top: float) -> float:
        branch = row.root_branch
        assert branch is not None
        text = truncate_label(branch.label)
        w = tag_width(text)
        shapes = {id(c): self._shape(c) for c in branch.children}
        first = branch.children[0] if branch.children else None
        off = self.first_in_offset(first, shapes[id(first)]) if first else TAG_H / 2
        y = top + max(off, TAG_H / 2)
        tag = TopologyTag(
            net=branch.net,
            text=text,
            kind="undriven",
            x=x,
            y=y,
            width=w,
            height=TAG_H,
            tooltip=(
                f"{branch.label}: nothing drives this rail.\n"
                "No SOURCE or REGULATOR output is on this net or upstream of it."
            ),
        )
        self.tags.append(tag)
        drv = TopologyPort(
            terminal="", net=branch.net, label=branch.label, side="right",
            x=x + w, y=y, node_id="",
        )
        left_clear = BUS_INSET + max((s.left_tags for s in shapes.values()), default=0.0)
        if self.builder.port_voltages:
            left_clear = max(left_clear, PORT_V_ROOM)
        cx = x + w + max(MIN_TRUNK, _label_width(text)) + left_clear
        _, bottom = self._place_branch(branch, drv, cx, cx - left_clear, top, shapes)
        return max(bottom, y + TAG_H / 2)

    def place_other_row(self, row: _Row, x: float, top: float) -> float:
        bottom = top
        for child in row.extra:
            shape = self._shape(child)
            cx = x + shape.left_tags
            b, _ = self.place_child(child, cx, top)
            bottom = max(bottom, b)
            x = cx + shape.width + shape.right_tags + 40.0
        return bottom

    def _others_on_net(
        self, net: str, node_id: str,
    ) -> list[tuple[str, str, tuple[float, float]]]:
        """(node_id, terminal, position) of placed ports on ``net`` not on ``node_id``."""
        out = []
        for node in self.nodes:
            if node.node_id == node_id:
                continue
            for p in node.ports:
                if p.net == net:
                    out.append((node.node_id, p.terminal, (p.x, p.y)))
        return out

    def _others_on_side(
        self, net: str, pnet: str, node_id: str,
    ) -> list[tuple[str, str, tuple[float, float]]]:
        """:meth:`_others_on_net`, but only parts on the pre-merge net
        ``pnet`` (upper) of the merged rail ``net``."""
        out = []
        for nid, terminal, pos in self._others_on_net(net, node_id):
            part = self.builder.parts.get(nid)
            side = (self.builder.premerge_side(part, net, terminal)
                    if part is not None else None)
            if side is not None and side[0] == pnet:
                out.append((nid, terminal, pos))
        return out

    def resolve_tags(self) -> None:
        """Tag every port that is neither wired nor grounded."""
        for drv, branch in self.pending_ends:
            # A link's far side shares its net with the near side by
            # construction: that isn't "continues elsewhere".
            far = branch is not None and bool(branch.pnet)
            label = branch.label if far and branch is not None else drv.net
            # A far side reaches only the parts on its own side - one already
            # drawn on another rail (a SINK with a pin on each) "continues".
            others = (self._others_on_side(drv.net, branch.pnet, drv.node_id)
                      if far and branch is not None
                      else self._others_on_net(drv.net, drv.node_id))
            if others:
                where = ", ".join(f"{n}.{t}" for n, t, _ in others[:4])
                self._add_tag_at_port(
                    drv, drv.net, label, kind="net",
                    tooltip=f"{label} - continues at {where}. Click to jump there.",
                    target=others[0][2],
                )
            elif n_add := self.builder.add_sink_count(drv.net, branch):
                self._add_sink_at_port(
                    drv, n_add, label if far else self._net_label(drv.net),
                )
            else:
                self._add_tag_at_port(
                    drv, drv.net, label, kind="end",
                    tooltip=(
                        f"{label} (part of {drv.net}) - no sink or regulator "
                        "is on this side of the link." if far else
                        f"{drv.net} - no sink or regulator is on this rail."
                    ),
                )
        for node, port, part in self.pending_tags:
            if part.kind == "origin" and port.role == "REGULATOR" and not is_output_port(
                port.role, port.terminal, port.side,
            ):
                refs = [pt for net, pt in self.ref_points.get(part.node_id, []) if net == port.net]
                if refs:
                    target = refs[0]
                    tip = f"{port.net} - fed from the row above. Click to jump there."
                elif port.net in self.net_home:
                    target = self.net_home[port.net]
                    tip = f"{port.net} - drawn elsewhere. Click to jump there."
                else:
                    target = None
                    tip = f"{port.net} - nothing drives this rail."
                kind = "feed" if target is not None else "undriven"
                tag = self._add_tag_at_port(
                    port, port.net, port.net, kind=kind, tooltip=tip, target=target,
                )
                self.feed_tags.append((tag, part.node_id, port.net))
                continue
            # Past a link of a merged rail: name the pre-merge net its pins
            # are on, and jump to that link's far side rather than the rail.
            side = self.builder.premerge_side(part, port.net, port.terminal)
            if side is not None and (where := self.far_home.get((port.net, side[0]))):
                self._add_tag_at_port(
                    port, port.net, side[1], kind="net", target=where,
                    tooltip=(f"{side[1]} (part of {port.net}) - drawn past its "
                             "link elsewhere. Click to jump there."),
                )
                continue
            home = self.net_home.get(port.net)
            if home is not None and (abs(home[0] - port.x) > 0.5 or abs(home[1] - port.y) > 0.5):
                tip = f"{port.net} - drawn elsewhere. Click to jump there."
                kind = "net"
            elif home is not None:
                tip = port.net
                kind = "net"
                home = None
            else:
                others = self._others_on_net(port.net, port.node_id)
                if others:
                    home = others[0][2]
                    where = ", ".join(f"{n}.{t}" for n, t, _ in others[:4])
                    tip = (
                        f"{port.net} - nothing drives this rail; also on {where}."
                        " Click to jump there."
                    )
                else:
                    tip = f"{port.net} - nothing drives this rail."
                kind = "undriven" if part.kind != "origin" else "net"
            self._add_tag_at_port(
                port, port.net, port.net, kind=kind, tooltip=tip, target=home,
            )
        # "→ U6" refs jump to the regulator's node.
        for tag in self.tags:
            if tag.kind != "ref":
                continue
            pos = self.node_pos.get(tag.target_node)
            if pos is not None:
                tag.target = (pos[0] + NODE_W / 2, pos[1] + HEADER_H / 2)
            tag.tooltip = (
                f"{tag.net and self._net_label(tag.net) or ''} feeds regulator "
                f"{tag.text}. Click to jump to its row."
            ).strip()

    def _net_label(self, net: str) -> str:
        for part, port in self.builder.by_net.get(net, []):
            return port.label
        return net


def _node_tooltip(part: _Part) -> str:
    tip = part.spec.get("tooltip") or ""
    d = part.spec.get("directive") or {}
    shorted = d.get("shorted_nets")
    if part.auto_bridge and shorted:
        extra = f"0 Ω link shorting {shorted}"
        tip = f"{tip}\n{extra}" if tip else extra
    return tip


def _band_text(row: _Row) -> tuple[str, str]:
    """Row header: the rail it puts out (the role is the accent colour), then
    the part and its value in the dimmer subtitle."""
    if row.kind in ("source", "regulator") and row.root is not None:
        part = row.root.part
        value = _value_text(part)
        outs = ", ".join(
            truncate_label(b.label if (b := row.root.branches.get(p.name)) else p.net)
            for p in part.output_ports()
        )
        title = outs or part.spec["label"]
        bits = [value]
        if row.kind == "regulator":
            ins = sorted({
                truncate_label(p.net) for p in part.power_ports
                if p not in part.output_ports() and p.role == "REGULATOR"
            })
            bits.insert(0, ", ".join(ins))
        flow = "  →  ".join(b for b in bits if b)
        sub = part.spec["label"] if outs else ""
        return title, "  ·  ".join(b for b in (sub, flow) if b)
    if row.kind == "undriven" and row.root_branch is not None:
        return (
            truncate_label(row.root_branch.label),
            "no source feeds this rail",
        )
    return "Unconnected", "parts with no rail to hang off"


def _band_key(row: _Row) -> str:
    """Stable row id across rebuilds, for remembering collapsed rows."""
    if row.root is not None:
        return f"{row.kind}:{row.root.part.node_id}"
    if row.root_branch is not None:
        return f"{row.kind}:{row.root_branch.label}"
    return row.kind


def _place_hidden_bridges(
    placer: _Placer, hidden: list[_Part], x: float, top: float, wrap_w: float,
) -> tuple[float, list[TopologyBand]]:
    """Auto-bridges on nets with no PDN role, grouped by net.

    Each group is a net name over a run of chips; groups flow left to right
    and wrap at ``wrap_w`` like words, so a dozen one-bridge nets take a
    couple of lines rather than a dozen.
    """
    by_net: dict[str, list[_Part]] = defaultdict(list)
    for part in hidden:
        nets = {p.net for p in part.power_ports} or {"GND"}
        by_net[", ".join(sorted(nets))].append(part)
    bands: list[TopologyBand] = []
    # One column width for the whole list, so the chips line up in a grid.
    col_w = max((_chip_w(p) for p in hidden), default=CHIP_W)
    per_line = max(1, int((wrap_w + CHIP_GAP) // (col_w + CHIP_GAP)))
    group_gap = 2 * CHIP_GAP
    line_top = top
    cx = x
    line_h = 0.0
    for net in sorted(by_net, key=natural_sort_key):
        parts = sorted(by_net[net], key=lambda p: natural_sort_key(p.node_id))
        n_cols = min(len(parts), per_line)
        n_lines = -(-len(parts) // per_line)
        title = truncate_label(net)
        g_w = max(
            n_cols * (col_w + CHIP_GAP) - CHIP_GAP,
            estimate_text_width(title, 9) + 4,
        )
        g_h = 18.0 + n_lines * (CHIP_H + CHIP_GAP) - CHIP_GAP
        if cx > x and cx + g_w > x + wrap_w:
            line_top += line_h + 14.0
            cx = x
            line_h = 0.0
        bands.append(TopologyBand(
            title=title, subtitle="", x=cx, y=line_top, width=0.0, kind="bridge_group",
        ))
        for i, part in enumerate(parts):
            px = cx + (i % per_line) * (col_w + CHIP_GAP)
            py = line_top + 18.0 + (i // per_line) * (CHIP_H + CHIP_GAP)
            child = _Child(kind="chip", part=part)
            shape = _Shape(col_w, CHIP_H, CHIP_H, {}, {})
            placer.nodes.append(placer._make_node(child, shape, px, py))
            placer._grow_x(px + col_w)
        cx += g_w + group_gap
        line_h = max(line_h, g_h)
    return line_top + line_h + 14.0, bands


_STASH_Y = 1.0e6   # collapsed rows are laid out from here, then dropped


def _drop_stashed(
    placer: _Placer, stashed: list[tuple[float, float, TopologyBand]],
) -> None:
    """Remove what collapsed rows placed (everything below ``_STASH_Y``) and
    send tags that jumped into one of them to its header instead."""
    limit = _STASH_Y / 2

    def header_of(py: float) -> TopologyBand | None:
        for top, bottom, band in stashed:
            if top - 1.0 <= py <= bottom + 1.0:
                return band
        return None

    def wire_y(w: TopologyWire) -> float:
        try:
            return float(w.path_d.split(None, 2)[1].split(",")[1])
        except (IndexError, ValueError):
            return 0.0

    placer.nodes[:] = [n for n in placer.nodes if n.y < limit]
    placer.wires[:] = [w for w in placer.wires if wire_y(w) < limit]
    placer.gnd_glyphs[:] = [g for g in placer.gnd_glyphs if g[1] < limit]
    placer.tags[:] = [t for t in placer.tags if t.y < limit]
    for tag in placer.tags:
        if tag.target is None or tag.target[1] < limit:
            continue
        band = header_of(tag.target[1])
        if band is None:
            tag.target = None
            continue
        tag.target = (band.x + 60.0, band.y + BAND_H / 2)
        tag.tooltip = (tag.tooltip.replace("Click to jump there.", "").rstrip()
                       + f" (in collapsed row {band.title}; click to jump there)")


def build_rows_model(
    metadata: TopologyMetadata | None,
    *,
    show_bridges: bool = False,
    add_candidates: Mapping[str, Collection[str]] | None = None,
    premerge_parts: Mapping[str, Collection[str]] | None = None,
    collapsed: Collection[str] = (),
    cascade: bool = False,
    gauges: bool | str = False,
    port_voltages: bool = False,
) -> TopologyModel:
    """Build the rows-layout topology model (see module docstring).

    ``port_voltages`` lengthens wire runs so the solved voltage drawn beside
    each port (:func:`~fypa.topology.gauges.draw_port_voltage`) clears the
    one at the wire's other end, and turns their drawing on.

    ``gauges`` (``"bar"``, ``"text"``; ``True`` = ``"bar"``) gives each SINK
    / regulator-input block that declares a minimum voltage a voltage gauge
    (:mod:`fypa.topology.gauges`); attach the solved readings with
    :func:`~fypa.topology.gauges.apply_readings`.

    ``cascade`` draws each regulator inline, wired straight off the rail that
    feeds it (``J2 → R18 → U6 → J1`` on one row), instead of on a row of its
    own linked by tags. Regulators fed by one rail stack in that rail's
    column. A regulator with a second input rail keeps a tag on that port,
    and a ``→ U6`` ref where that rail is drawn.

    ``add_candidates`` (net -> designators of parts that could be a load on
    it) turns on the "+ SINK (n)" handle under each rail's last load: a
    dashed tap and tag, drawn only where some candidate isn't already on
    that rail. ``None`` (the default, e.g. the design report) draws none.

    ``premerge_parts`` (pre-merge net -> designators with a pin on it, for
    rails the loader merged through 0 Ω links) draws each such link with its
    far side as a branch of its own - ``R106 → +ETH_2V5`` - and hangs the
    parts on that side (and its "+ SINK" handle) there. Without it a link is
    a one-port chip on the merged rail.

    ``collapsed`` (row keys, :attr:`TopologyBand.key`) draws those rows as
    their header alone; the rows below close up.
    """
    if metadata is None:
        return TopologyModel(layout="rows")
    collapsed = set(collapsed)
    parsed = parse_topology_directives(metadata)
    parts = _parts_from_specs(parsed.node_specs)
    premerge = None if premerge_parts is None else {
        k.upper(): {d.upper() for d in v} for k, v in premerge_parts.items()
    }
    rows, hidden, builder = _plan_rows(parts, premerge, cascade=cascade)
    builder.gauges = ("bar" if gauges is True
                      else gauges if gauges in ("bar", "text") else "")
    builder.port_voltages = port_voltages
    placer = _Placer(builder, add_candidates)

    bands: list[TopologyBand] = []
    y = MARGIN
    # Collapsed rows are still laid out (cross-row tags need their ports),
    # but far below the diagram; everything placed there is dropped after
    # the tags resolve, and tags pointing into one point at its header.
    stash_y = _STASH_Y
    stashed: list[tuple[float, float, TopologyBand]] = []
    for row in rows:
        x = MARGIN + row.depth * DEPTH_INDENT
        title, subtitle = _band_text(row)
        key = _band_key(row)
        band = TopologyBand(
            title=title, subtitle=subtitle, x=x, y=y, width=0.0,
            kind=row.kind, depth=row.depth, key=key, collapsed=key in collapsed,
        )
        bands.append(band)
        top = stash_y if band.collapsed else y + BAND_H
        if row.kind in ("source", "regulator"):
            bottom = placer.place_origin_row(row, x, top)
        elif row.kind == "undriven":
            bottom = placer.place_undriven_row(row, x, top)
        else:
            bottom = placer.place_other_row(row, x, top)
        if band.collapsed:
            stashed.append((top, bottom, band))
            stash_y = bottom + ROW_GAP
            y += BAND_H + ROW_GAP / 2
        else:
            y = bottom + ROW_GAP
    placer.resolve_tags()
    if stashed:
        _drop_stashed(placer, stashed)

    notes: list[str] = []
    if hidden:
        if show_bridges:
            bands.append(TopologyBand(
                title="Auto-bridges off the power tree",
                subtitle=(
                    f"{len(hidden)} zero-ohm link(s) on nets no source, sink or "
                    "regulator uses"
                ),
                x=MARGIN, y=y, width=0.0, kind="bridges",
            ))
            wrap = max(BRIDGE_WRAP_W, placer.max_x - MARGIN)
            y, groups = _place_hidden_bridges(placer, hidden, MARGIN, y + BAND_H, wrap)
            bands.extend(groups)
            y += ROW_GAP - 14.0
        else:
            notes.append(
                f"{len(hidden)} auto-bridge(s) on nets with no source, sink or "
                "regulator are hidden - use “Bridges” to show them."
            )

    from fypa.topology.render import rows_legend_width

    width = max(placer.max_x + MARGIN, rows_legend_width() + 24.0)
    for band in bands:
        band.width = width - band.x - MARGIN
    height = y + (20.0 * len(notes)) + 52.0
    return TopologyModel(
        nodes=placer.nodes,
        wires=placer.wires,
        width=width,
        height=height,
        layout="rows",
        tags=placer.tags,
        bands=bands,
        gnd_glyphs=placer.gnd_glyphs,
        notes=notes,
        port_voltages=port_voltages,
    )

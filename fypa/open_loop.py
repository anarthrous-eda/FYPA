"""Which PDN directives sit on a rail that can carry current.

A rail is a set of nets joined by series elements (sense resistors,
ferrites, links). Current only flows on a rail that has both a supply and a
load:

* a SINK needs a supply on its rail, traced back to a real SOURCE - through
  any regulators in between, each of which needs its own input supplied;
* a SOURCE needs something drawing from its rail (a sink, a regulator's
  input, or a series element to ground);
* a REGULATOR needs a supplied input *and* something drawing from its output;
* a SINK with an ideal return (single-net, no return copper) needs a SOURCE
  with an ideal return on its rail: that is the only way back to the ideal
  0 V node its current flows into. Fed only by supplies that return through
  copper (a schematic connector or regulator returning to GND), its current
  has nowhere to go and its return node is a variable no equation touches -
  an empty row that makes the FEM matrix singular.
* the mirror: a SOURCE with an ideal return only gets back the current of
  the ideal-return sinks on its rail. A load there that returns through
  copper (a regulator's input, a sink to GND, a shunt) needs a supply on
  the rail that returns through copper too. With none, the source is the
  only feed for a current that cannot come back to it: the rail has no
  consistent answer, every direct solve fails, and the best-effort result
  floats the rails by megavolts. Checked once the other rules have
  settled, so a source is only blamed for loads that really stay.

Dropping one directive can strand others (a regulator with an unfed input
takes the loads it feeds with it), so the rules repeat until nothing changes.

**Return nets don't join rails.** Every directive's return terminal (N,
OUT_N, IN_N) usually sits on GND. Grouping rails by every net a directive
touches would put every rail on the board into one group through GND, so a
load on a rail nothing feeds looked "closed" as soon as any other rail had a
source. Return nets are therefore left out of the rail grouping; a series
element from a rail to a return net (a shunt) counts as a load on that rail.

Pure logic over hashable net keys (net indices in the solver, upper-cased
names in the editor), shared by :func:`fypa.altium.loader._analyze_open_loop_rails`
and :func:`fypa.editor_directives.has_closed_pdn_loop` so the Run button
and the solve can never disagree.
"""

from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass, field


@dataclass
class Item:
    """One directive, reduced to the nets that matter here.

    ``kind`` is ``source`` (``out`` = its P nets), ``sink`` (``inp`` = its P
    nets), ``regulator`` (``out`` / ``inp`` = its OUT_P / IN_P nets) or
    ``series`` (``out`` / ``inp`` = its two sides); ``ignore`` for anything
    else. ``ret`` is the return terminal's nets (empty for an ideal return
    and for series elements). ``ideal`` marks a source or sink with an ideal
    0 V return (single-net) rather than return copper."""

    kind: str
    out: set[Hashable] = field(default_factory=set)
    inp: set[Hashable] = field(default_factory=set)
    ret: set[Hashable] = field(default_factory=set)
    ideal: bool = False


# Why a directive was dropped.
NO_LOAD = "no_load"              # source / regulator: nothing draws from its output
NO_SUPPLY = "no_supply"          # sink: nothing supplies its rail
INPUT_UNFED = "input_unfed"      # regulator: nothing supplies its input
NO_RETURN = "no_return"          # ideal-return sink: its rail's supplies all return through copper
COPPER_LOAD = "copper_load"      # ideal-return source: a load on its rail returns through copper, no supply there does


class Rails:
    """Union of nets joined by series elements (return nets excluded)."""

    def __init__(self, items: list[Item]) -> None:
        # Nets used only as a return. One that is also some directive's
        # supply side (a sink wired between two rails) stays a rail.
        self.returns: set[Hashable] = set()
        supply_side: set[Hashable] = set()
        for it in items:
            if it.kind in ("source", "sink", "regulator"):
                self.returns |= it.ret
                supply_side |= it.out | it.inp
        self.returns -= supply_side
        self._parent: dict[Hashable, Hashable] = {}
        self.shunt_loads: set[Hashable] = set()
        for it in items:
            if it.kind != "series":
                continue
            a = {n for n in it.out if n not in self.returns}
            b = {n for n in it.inp if n not in self.returns}
            to_return = bool((it.out | it.inp) & self.returns)
            sides = sorted(a | b, key=repr)
            for other in sides[1:]:
                self._union(sides[0], other)
            if to_return:
                # A path to ground draws current from the rail it hangs off.
                self.shunt_loads |= {self.find(n) for n in a | b}
        self.shunt_loads = {self.find(n) for n in self.shunt_loads}

    def find(self, n: Hashable) -> Hashable:
        self._parent.setdefault(n, n)
        while self._parent[n] != n:
            self._parent[n] = self._parent[self._parent[n]]
            n = self._parent[n]
        return n

    def _union(self, a: Hashable, b: Hashable) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[rb] = ra

    def of(self, nets: set[Hashable]) -> set[Hashable]:
        return {self.find(n) for n in nets if n not in self.returns}


def analyse(items: list[Item]) -> tuple[dict[int, str], Rails]:
    """``({index: reason}, rails)`` for every source / sink / regulator that
    can carry no current. Series elements are never dropped."""
    rails = Rails(items)
    active = {i for i, it in enumerate(items)
              if it.kind in ("source", "sink", "regulator")}
    dropped: dict[int, str] = {}
    while True:
        # Supply side: rails a real source reaches, through regulators whose
        # input is itself supplied (a loop of regulators feeding each other
        # with no source is not supplied).
        powered: set[Hashable] = set()
        # Rails an ideal-return source sits on: the only rails whose ideal
        # 0 V node an ideal-return sink's current can get back from.
        # Regulators always return through copper, so they never add one.
        ideal_powered: set[Hashable] = set()
        for i in active:
            if items[i].kind == "source":
                powered |= rails.of(items[i].out)
                if items[i].ideal:
                    ideal_powered |= rails.of(items[i].out)
        grew = True
        while grew:
            grew = False
            for i in active:
                it = items[i]
                if it.kind == "regulator" and rails.of(it.inp) & powered:
                    new = rails.of(it.out) - powered
                    if new:
                        powered |= new
                        grew = True
        # Load side: rails something draws current from.
        loaded = set(rails.shunt_loads)
        for i in active:
            it = items[i]
            if it.kind in ("sink", "regulator"):
                loaded |= rails.of(it.inp)
        drop: dict[int, str] = {}
        for i in active:
            it = items[i]
            if it.kind == "sink":
                if not rails.of(it.inp) & powered:
                    drop[i] = NO_SUPPLY
                elif it.ideal and not rails.of(it.inp) & ideal_powered:
                    drop[i] = NO_RETURN
            elif it.kind == "source":
                if not rails.of(it.out) & loaded:
                    drop[i] = NO_LOAD
            elif it.kind == "regulator":
                if not rails.of(it.inp) & powered:
                    drop[i] = INPUT_UNFED
                elif not rails.of(it.out) & loaded:
                    drop[i] = NO_LOAD
        if not drop:
            drop = _ideal_sources_with_copper_loads(items, active, rails)
        if not drop:
            return dropped, rails
        dropped.update(drop)
        active -= drop.keys()


def _copper_loads_on(items: list[Item], indices, rails: Rails) -> set[Hashable]:
    """Rails (roots) that something in ``indices`` draws current from and
    sends back through return copper."""
    out = set(rails.shunt_loads)
    for i in indices:
        it = items[i]
        if it.kind == "regulator" or (it.kind == "sink" and not it.ideal):
            out |= rails.of(it.inp)
    return out


def _ideal_sources_with_copper_loads(items: list[Item], active: set[int],
                                     rails: Rails) -> dict[int, str]:
    """The :data:`COPPER_LOAD` drops: ideal-return sources on a rail where
    a load returns through copper and no supply does."""
    copper_loaded = _copper_loads_on(items, active, rails)
    copper_fed: set[Hashable] = set()
    for i in active:
        it = items[i]
        if it.kind == "regulator" or (it.kind == "source" and not it.ideal):
            copper_fed |= rails.of(it.out)
    stuck = copper_loaded - copper_fed
    return {i: COPPER_LOAD for i in active
            if items[i].kind == "source" and items[i].ideal
            and rails.of(items[i].out) & stuck}


def copper_loads(items: list[Item], rails: Rails, nets: set[Hashable]) -> list[int]:
    """Indices of the loads on the rail(s) of ``nets`` that return through
    copper - what a :data:`COPPER_LOAD` source cannot take back (for
    messages). Shunts are series items."""
    rail = rails.of(nets)
    out: list[int] = []
    for i, it in enumerate(items):
        if it.kind == "regulator" or (it.kind == "sink" and not it.ideal):
            if rails.of(it.inp) & rail:
                out.append(i)
        elif it.kind == "series" and (it.out | it.inp) & rails.returns:
            if rails.of(it.out | it.inp) & rail:
                out.append(i)
    return out


def ideal_feeders(items: list[Item], dropped: dict[int, str], rails: Rails,
                  nets: set[Hashable]) -> list[int]:
    """Indices of the :data:`COPPER_LOAD` sources on the rail(s) of
    ``nets``: a supply that is there but was left out, so a regulator or
    sink downstream is not "unsupplied" for lack of a source."""
    rail = rails.of(nets)
    return [i for i, why in dropped.items()
            if why == COPPER_LOAD and rails.of(items[i].out) & rail]


def rail_members(rails: Rails, items: list[Item], rail: Hashable) -> set[Hashable]:
    """Every net touched by a directive that lies on ``rail`` (for messages)."""
    out: set[Hashable] = set()
    for it in items:
        for n in it.out | it.inp:
            if n not in rails.returns and rails.find(n) == rail:
                out.add(n)
    return out

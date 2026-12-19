"""The Run button's open-loop check sees a 0 Ω merge as the solve does.

Found on the Signaloid Dreadnought carrier: R11 auto-bridged VDDHVPLL_CON
into VDDHVPLL while the design loaded. Auto setup names nets as drawn, so
the J1 SINK sat on VDDHVPLL_CON and U1's output on VDDHVPLL. The solve
(net indices after the merge) saw one rail and ran, but the editor's model
keyed nets by name and refused Run with "Sink J1 on VDDHVPLL_CON: nothing
supplies this rail" and "Regulator U1 (VDDIO to VDDHVPLL): nothing draws
from its output".
"""
from __future__ import annotations

from types import SimpleNamespace

from fypa.altium.annotations import AnnotationResult
from fypa.altium.extract import Pt2D
from fypa.editor_directives import (
    _pdn_loop_items,
    has_closed_pdn_loop,
    pdn_loop_blockers,
    rail_copper_return,
)
from fypa.project_file import EditorDirective

NETS = ["GND", "VDDIO", "VDDHVPLL", "VDDHVPLL_CON"]
GND, VDDIO, VDDHVPLL, VDDHVPLL_CON = range(4)


def _loaded(*, merged: bool):
    """R11 (component 0) between VDDHVPLL_CON and VDDHVPLL. Merged: both
    its pads are on VDDHVPLL now, pad 2 having been on VDDHVPLL_CON."""
    pads = [
        SimpleNamespace(component_index=0, net_index=VDDHVPLL, designator="1",
                        center=Pt2D(0, 0), layer_id=1, is_through_hole=False),
        SimpleNamespace(component_index=0,
                        net_index=VDDHVPLL if merged else VDDHVPLL_CON,
                        designator="2", center=Pt2D(1, 0), layer_id=1,
                        is_through_hole=False),
    ]
    extracted = SimpleNamespace(
        nets=[SimpleNamespace(name=n) for n in NETS],
        pcb_components=[SimpleNamespace(designator="R11")], pads=pads,
        enabled_copper_layer_ids=lambda: [1],
    )
    return SimpleNamespace(
        extracted=extracted, annotations=AnnotationResult(),
        premerge_pad_nets={(0, "2"): VDDHVPLL_CON} if merged else {},
        merged_net_names=frozenset({"VDDHVPLL_CON"}) if merged else frozenset(),
    )


def _rows() -> list[EditorDirective]:
    return [
        EditorDirective(kind="component", role="SOURCE", designator="J2",
                        single_net=False, p_net="VDDIO", n_net="GND",
                        voltage=3.3),
        EditorDirective(kind="component", role="REGULATOR", designator="U1",
                        single_net=False, p_net="VDDHVPLL", n_net="GND",
                        in_p_net="VDDIO", in_n_net="GND", voltage=1.2),
        EditorDirective(kind="component", role="SINK", designator="J1",
                        single_net=False, p_net="VDDHVPLL_CON", n_net="GND",
                        current=0.1),
    ]


def test_sink_on_a_merged_away_net_is_fed_by_the_survivor() -> None:
    loaded = _loaded(merged=True)
    assert pdn_loop_blockers(loaded, _rows()) == []
    assert has_closed_pdn_loop(loaded, _rows())


def test_without_the_merge_the_two_nets_stay_apart() -> None:
    """The same rows on an unmerged board are still two rails."""
    loaded = _loaded(merged=False)
    assert not has_closed_pdn_loop(loaded, _rows())
    reasons = pdn_loop_blockers(loaded, _rows())
    assert any(r.startswith("Sink J1 on VDDHVPLL_CON: nothing supplies")
               for r in reasons)
    assert any(r.startswith("Regulator U1 (VDDIO to VDDHVPLL): nothing draws")
               for r in reasons)


def test_series_across_merged_nets_joins_nothing() -> None:
    """A SERIES row across the two merged nets is skipped by the re-solve
    (it has nothing to connect), so it must not count as a link here."""
    rows = [*_rows()[:2],
            EditorDirective(kind="component", role="SERIES", designator="R11",
                            single_net=False, p_net="VDDHVPLL_CON",
                            n_net="VDDHVPLL", resistance=0.001)]
    items, _ids, _OL = _pdn_loop_items(_loaded(merged=True), rows)
    assert [it.kind for it in items] == ["source", "regulator"]
    items, _ids, _OL = _pdn_loop_items(_loaded(merged=False), rows)
    assert [it.kind for it in items] == ["source", "regulator", "series"]


def test_new_marker_on_a_merged_away_net_takes_the_rail_ground() -> None:
    rows = _rows()[:2]   # J2 and U1, both returning through GND
    assert rail_copper_return(_loaded(merged=True), rows,
                              "VDDHVPLL_CON") == "GND"

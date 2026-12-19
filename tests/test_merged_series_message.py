"""A SERIES row across two nets a 0 Ω link already merged says so.

Found on the Signaloid Dreadnought carrier: R4-R7 (VDD_CON to VDD) had
their auto-bridge turned off and a 0.5 mΩ resistance set on the Bridges
tab, but R8 and R9, two more 0 Ω links between the same nets, still
auto-bridged and merged VDD_CON into VDD while the design loaded. Each R4-R7
row was then skipped as "P and N both resolve to pad(s) 2, which would short
the element", which reads like a typo in the row rather than the merge
that caused it.
"""
from __future__ import annotations

from types import SimpleNamespace

from fypa.altium.annotations import AnnotationResult, ResistorSpec
from fypa.altium.extract import Pt2D
from fypa.editor_directives import apply_editor_directives, merging_bridges
from fypa.project_file import EditorDirective

NETS = ["GND", "VDD", "VDD_CON", "VDD_SEN"]
GND, VDD, VDD_CON, VDD_SEN = range(4)


def _pad(ci: int, net: int, pad: str, x: float):
    return SimpleNamespace(component_index=ci, net_index=net, designator=pad,
                           center=Pt2D(x, 0), layer_id=1,
                           is_through_hole=False)


def _bridge(des: str, a: int, b: int):
    return SimpleNamespace(designator=des, p_net_index=a, n_net_index=b,
                           canonical_net_index=VDD, resistance=0.0005)


def _loaded(bridges):
    """R4, R8 and R9 all sit between VDD_CON and VDD; R8 / R9 auto-bridged,
    so every pad that was on VDD_CON is on VDD now."""
    comps = [SimpleNamespace(designator=d) for d in ("R4", "R8", "R9")]
    pads = []
    for ci in range(3):
        pads += [_pad(ci, VDD, "1", 10 * ci), _pad(ci, VDD, "2", 10 * ci + 1)]
    extracted = SimpleNamespace(
        nets=[SimpleNamespace(name=n) for n in NETS],
        pcb_components=comps, pads=pads,
        enabled_copper_layer_ids=lambda: [1],
    )
    return SimpleNamespace(
        extracted=extracted, annotations=AnnotationResult(),
        premerge_pad_nets={(ci, "2"): VDD_CON for ci in range(3)},
        absorbed_bridges=bridges,
    )


def _series_r4() -> EditorDirective:
    return EditorDirective(kind="component", role="SERIES", designator="R4",
                           single_net=False, p_net="VDD_CON", n_net="VDD",
                           resistance=0.0005, overrides_designator="R4")


def test_series_across_merged_nets_names_the_links_that_merged_them() -> None:
    loaded = _loaded([_bridge("R9", VDD_CON, VDD), _bridge("R8", VDD_CON, VDD),
                      # Merged into VDD too, but not between these two.
                      _bridge("R20", VDD_SEN, VDD)])
    warnings = apply_editor_directives(loaded, [_series_r4()])
    assert warnings == [
        "R4: VDD_CON and VDD are already one net - they were joined by R8, R9 "
        "when the design loaded - so this SERIES row has nothing to connect. "
        "Skipped. To model the connection between them, give R8, R9 a "
        "resistance on the Bridges tab."]
    assert not [d for d in loaded.annotations.directives
                if isinstance(d, ResistorSpec)]


def test_without_a_recorded_bridge_the_merge_is_still_named() -> None:
    """An old design-info pickle has the merge but not the bridge list."""
    (warning,) = apply_editor_directives(_loaded([]), [_series_r4()])
    assert "already one net" in warning
    assert "joined by a low-resistance link" in warning
    assert "give that link a resistance" in warning
    assert "would short" not in warning


def test_merging_bridges_follows_a_chain_and_keeps_parallel_parts() -> None:
    loaded = SimpleNamespace(absorbed_bridges=[
        _bridge("R1", 10, 11),
        _bridge("R3", 11, 12), _bridge("R2", 11, 12),
        _bridge("R9", 13, 12),          # off the path
        _bridge("R10", 10, 10),         # both sides one net: ignored
    ])
    assert merging_bridges(loaded, 10, 12) == ["R1", "R2", "R3"]
    assert merging_bridges(loaded, 12, 10) == ["R1", "R2", "R3"]
    assert merging_bridges(loaded, 10, 99) == []
    assert merging_bridges(SimpleNamespace(), 10, 12) == []

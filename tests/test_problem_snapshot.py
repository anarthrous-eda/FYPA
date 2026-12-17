"""Guard reuse of physical contacts across edits to a live board."""
from __future__ import annotations

from dataclasses import replace
import math
import weakref

import pytest
import shapely
from shapely.geometry import MultiPolygon, box

from fypa.altium import _problem_geometry as G
from fypa.altium import loader as L
from fypa.altium.extract import ExtractedProject, Pt2D, RawNet, RawPad, RawStackupLayer, RawVia
from fypa.altium_geometry import GeometryLayer, NO_NET
from pdnsolver import solver


def _terminal(lid, x):
    return L.TerminalSpec((L.TerminalPin("1", lid, 0, Pt2D(x, .5)),))


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(G, "_last", None)
    monkeypatch.setattr(solver, "_available_memory", lambda: 8 << 30)
    path = tmp_path / "Tiny.PcbDoc"
    via = RawVia(Pt2D(2., .5), .6, .25, 1, 32, 0)
    first = RawStackupLayer(1, "Top", .035, .8, 32, False, None, True)
    last = RawStackupLayer(32, "Bottom", .035, 0., 0, False, None, True)
    ext = ExtractedProject(
        prjpcb_path=path, pcbdoc_path=path, stackup=(first, last),
        nets=(RawNet("P"), RawNet("Q")), vias=(via,), pads=(), fills=(),
        regions=(), tracks=(), arcs=(), shape_based_regions=(),
        pcb_components=(), sch_components=())
    source = L.SourceSpec("J1", "", 5., _terminal(1, .2), None, return_group=0)
    sink = L.SinkSpec("U2", "", .2, _terminal(32, 3.8), None, return_group=0)
    loaded = L.LoadedProject(ext, L.AnnotationResult(directives=[source, sink]))
    layers = [
        GeometryLayer(1, "Top", MultiPolygon([box(0, 0, 4, 1), box(6, 0, 8, 1)]),
                      1., False, NO_NET, 0),
        GeometryLayer(32, "Bottom", MultiPolygon([box(0, 0, 4, 1)]),
                      1., False, NO_NET, 0),
    ]
    return loaded, layers


def test_reuse_is_physical_only(board, monkeypatch):
    loaded, layers = board
    first, via, stubs, _ = L.build_problem(loaded, layers)
    assert len(stubs[(1, 0)]) == 1 and len(via) == 1
    dropped = stubs[(1, 0)][0].wkb
    layer = first.layers[0]
    connection = first.networks[-1].connections[0]
    first.networks[-1].connections.clear()
    first.networks[-1].nodes.clear()
    stubs[(1, 0)].clear()
    via[0]["resistance_ohm"] = -1.
    loaded.annotations.directives[1] = replace(loaded.annotations.directives[1], current=.35)

    def unexpected(*a, **kw):
        pytest.fail("repeated a geometry query")

    monkeypatch.setattr(L, "_via_site_contacts", unexpected)
    monkeypatch.setattr(L, "_filter_stub_pieces", unexpected)
    second, rs, removed, _ = L.build_problem(loaded, layers)
    assert second.layers[0] is not layer
    assert second.networks[-1] is not first.networks[-1]
    assert second.sensitivity_targets[0][1].current == .35
    assert rs[0]["resistance_ohm"] > 0.
    assert removed[(1, 0)][0].wkb == dropped
    new = second.networks[-1].connections[0]
    assert new.layer is second.layers[0]
    assert new.node_id is not connection.node_id
    assert new.point.wkb == connection.point.wkb
    assert new.region.wkb == connection.region.wkb


def test_physics_changes_use_current_values(board, monkeypatch):
    loaded, layers = board
    monkeypatch.setattr(L, "CONDUCTIVE_FILL_MODE", "none")
    monkeypatch.setattr(L, "PLATING_THICKNESS_MM", .02)
    first, via, *_ = L.build_problem(loaded, layers)
    prior = G._last
    assert prior is not None
    monkeypatch.setattr(L, "PLATING_THICKNESS_MM", .04)
    second = L.build_problem(loaded, layers)[1]
    assert second[0]["resistance_ohm"] < via[0]["resistance_ohm"]
    monkeypatch.setattr(L, "CONDUCTIVE_FILL_MODE", "auto")
    filled = replace(loaded.extracted.vias[0], ipc4761_via_type=12, fill_material="Copper")
    top, bottom = loaded.extracted.stackup
    loaded.extracted = replace(loaded.extracted, vias=(filled,), stackup=(
        replace(top, copper_thickness_mm=.07, dielectric_thickness_mm=.6), bottom))
    layers[0] = replace(layers[0], name="Renamed")
    changed, records, *_ = L.build_problem(loaded, layers)
    assert records[0]["is_conductive_fill"]
    assert records[0]["hop_length_mm"] != via[0]["hop_length_mm"]
    assert changed.layers[0].name == "Renamed"
    assert changed.layers[0].conductance == pytest.approx(2 * first.layers[0].conductance)
    assert G._last is prior


@pytest.mark.parametrize("change", [
    "shape", "order", "net", "span", "location", "drill", "via_net", "pin", "bridge",
])
def test_geometry_edits_reevaluate_contacts(board, change):
    loaded, layers = board
    L.build_problem(loaded, layers)
    prior = G._last
    assert prior is not None
    v = loaded.extracted.vias[0]
    if change == "shape":
        layers[0] = replace(layers[0], shape=shapely.set_precision(layers[0].shape, .1))
    elif change == "order":
        layers.reverse()
    elif change == "net":
        layers[0] = replace(layers[0], net_index=1)
    elif change == "span":
        v = replace(v, layer_end=1)
    elif change == "location":
        v = replace(v, center=Pt2D(math.nextafter(2., 3.), .5))
    elif change == "drill":
        v = replace(v, hole_diameter_mm=.15)
    elif change == "via_net":
        v = replace(v, net_index=1)
    elif change == "pin":
        loaded.annotations.directives[1] = replace(
            loaded.annotations.directives[1], p=_terminal(1, 7.))
    elif change == "bridge":
        loaded.absorbed_bridges = [L._AbsorbedBridge(
            designator="R3", resistance=.001, canonical_net_index=0,
            p_layer_id=1, p_x_mm=7., p_y_mm=.5, n_layer_id=1, n_x_mm=2., n_y_mm=.5)]
    loaded.extracted = replace(loaded.extracted, vias=(v,))

    def result():
        prob, records, stubs, _ = L.build_problem(loaded, layers)
        return ([layer.shape.wkb for layer in prob.layers], records,
                [(key, [p.wkb for p in dropped]) for key, dropped in stubs.items()],
                list(loaded.annotations.connectivity_breaks))

    current = result()
    assert G._last is not prior
    G._last = None
    assert result() == current


def test_diagnostic_names_are_fresh(board):
    loaded, layers = board
    source, sink = loaded.annotations.directives
    loaded.annotations.directives[1] = replace(sink, p=_terminal(1, 7.))
    L.build_problem(loaded, layers)
    saved = G._last
    assert "J1" in loaded.annotations.connectivity_breaks[0]
    loaded.annotations.directives[0] = replace(source, designator="J5")
    L.build_problem(loaded, layers)
    assert G._last is saved
    warning, = loaded.annotations.connectivity_breaks
    assert "J5" in warning and "J1" not in warning
    assert sum("J1" in w for w in loaded.annotations.warnings) == 0


@pytest.mark.parametrize("headroom", [0, (2 << 30) - 1])
def test_pressure_clears_snapshot(board, monkeypatch, headroom):
    loaded, layers = board
    L.build_problem(loaded, layers)
    assert G._last is not None
    monkeypatch.setattr(solver, "_available_memory", lambda: headroom)
    with monkeypatch.context() as patch:
        patch.setattr(L, "_via_site_contacts", lambda *_: pytest.fail("lost a final hit"))
        assert L.build_problem(loaded, layers)[1]
    assert G._last is None
    assert L.build_problem(loaded, layers)[1]
    assert G._last is None


def test_size_cap_and_owner_lifetime(board, monkeypatch):
    loaded, layers = board
    L.build_problem(loaded, layers)
    assert G._last is not None
    with monkeypatch.context() as patch:
        patch.setattr(G, "_MAX_BYTES", G._last.size - 1)
        G._last = None
        L.build_problem(loaded, layers)
        assert G._last is None
    L.build_problem(loaded, layers)
    old = weakref.ref(layers[0].shape)
    layers.clear()
    assert old() is None
    assert G._last is None


def test_pressure_between_acquisition_and_publication(board, monkeypatch):
    loaded, layers = board
    samples = iter((8 << 30, 0))
    monkeypatch.setattr(solver, "_available_memory", lambda: next(samples))
    assert L.build_problem(loaded, layers)[1]
    assert G._last is None


def test_signed_zero_on_a_boundary_preserves_exact_site_bytes(board):
    loaded, layers = board
    v = loaded.extracted.vias[0]
    seen = []
    for x in (0., -0., 0.):
        loaded.extracted = replace(loaded.extracted, vias=(replace(v, center=Pt2D(x, .5)),))
        prob = L.build_problem(loaded, layers)[0]
        seen.append(prob.networks[-1].connections[0].point.wkb)
    assert seen[0] == seen[2] and seen[1] != seen[0]


def test_old_owner_cannot_clear_replacement(board):
    loaded, layers = board
    L.build_problem(loaded, layers)
    original = G._last
    replacement = [replace(g, shape=shapely.from_wkb(g.shape.wkb)) for g in layers]
    L.build_problem(loaded, replacement)
    current = G._last
    assert current is not None and current is not original
    layers.clear()
    assert G._last is current


def test_pth_plating_and_drill_changes(board):
    loaded, layers = board
    pad = RawPad(Pt2D(1., .5), .7, .7, .25, 1, 0., 74, 0, "1", -1, True, False)
    for plated, drill in ((True, .25), (False, .25), (True, .1)):
        loaded.extracted = replace(loaded.extracted, vias=(),
                                   pads=(replace(pad, is_plated=plated, hole_mm=drill),))
        prob, records, *_ = L.build_problem(loaded, layers)
        if not plated:
            assert records == []
            assert loaded.annotations.connectivity_breaks
        else:
            assert len(records) == 1 and records[0]["via_kind"] == "pth"
            assert records[0]["drill_diameter_mm"] == drill
            assert not loaded.annotations.connectivity_breaks
            region = prob.networks[-1].connections[0].region
            assert region.bounds[2] == pytest.approx(1. + .5 * drill)


def test_cache_records_exact_order_inside_one_rounded_micron(board):
    loaded, layers = board
    a = loaded.extracted.vias[0]
    b = replace(a, center=Pt2D(2.0001, .5))
    for vias in ((a, b), (b, a), (b, a)):
        loaded.extracted = replace(loaded.extracted, vias=vias)
        prob, records, *_ = L.build_problem(loaded, layers)
        assert [r["x_mm"] for r in records] == [v.center.x for v in vias]
        assert [n.connections[0].point.x for n in prob.networks[-2:]] == [
            v.center.x for v in vias]

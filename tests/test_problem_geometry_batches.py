"""Keep batched FEM point queries equivalent to individual GEOS predicates."""
from __future__ import annotations

import numpy as np
import pytest
from shapely.geometry import MultiPolygon, Point, Polygon, box

from fypa.altium import loader as L
from pdnsolver import problem as P


def _layer(*polys):
    return P.Layer(MultiPolygon(polys), name="test", conductance=100.0)


def _site(x, y, net=2, span=(1, 41, 32), drill=.25, **kw):
    return L._ViaSite(x, y, span, net, drill, **kw)


def _layers():
    # Deliberately not in physical layer order. The middle layer has a
    # clearance around (3, 3), and the second net has no middle layer.
    plain = box(0, 0, 7, 7)
    hole = Polygon(plain.exterior, [box(2, 2, 4, 4).exterior])
    return {(32, 2): _layer(plain), (41, 3): _layer(),
            (1, 3): _layer(plain), (41, 2): _layer(hole),
            (1, 2): _layer(plain), (32, 3): _layer(plain)}


def test_coupling_matches_scalar_coverage_and_patch_wkb():
    layers = _layers()
    z = {1: 0., 41: .2, 32: 1.6}
    reached = _site(2, 3)  # exactly on the boundary of the clearance
    sites = [
        _site(0, 1), _site(1, 1, net=3), reached,
        _site(3, 3), _site(3, 3, span=(1, 41)),
        _site(1, 1, drill=0.), _site(1, 1, net=L.NO_NET),
        _site(4, 2, span=(41, 32), drill=.12, kind="micro"),
        _site(1, 1, net=99), _site(8, 6), reached,
    ]
    pieces = L._copper_pieces_by_net(layers)
    batch = L._via_site_contacts(sites, pieces)
    assert (batch.missing, batch.outside) == (1, 2)
    points, regions, contacts = batch.points, batch.regions, batch.landed
    networks, records = L._coupling_networks(sites, layers, z, site_contacts=batch)
    expected = []
    for i, s in enumerate(sites):
        point = Point(s.x_mm, s.y_mm)
        span = [lid for lid in s.span
                if (lid, s.net_index) in layers
                and layers[lid, s.net_index].shape.covers(point)]
        assert contacts[i] == (span if len(span) >= 2 else None)
        assert points[i].wkb == point.wkb
        if len(span) >= 2 and s.drill_diameter_mm > 0:
            assert regions[i].wkb == point.buffer(s.drill_diameter_mm / 2, quad_segs=8).wkb
        else:
            assert regions[i] is None
        expected.extend((i, a, b) for a, b in zip(span, span[1:]))

    for (i, a, b), net, rec in zip(expected, networks, records, strict=True):
        s = sites[i]
        assert (rec["net_index"], rec["layer_a"], rec["layer_b"]) == (s.net_index, a, b)
        assert rec["hop_length_mm"] == abs(z[b] - z[a])
        assert isinstance(net.elements[0], P.Resistor)
        assert net.elements[0].resistance == rec["resistance_ohm"]
        assert net.elements[0].heat_source
        for conn, lid, node in zip(net.connections, (a, b), net.elements[0].terminals, strict=True):
            assert conn.layer is layers[lid, s.net_index]
            assert conn.node_id is node
            assert conn.barrel
            assert conn.point.wkb == points[i].wkb
            if regions[i] is None:
                assert conn.region is None
            else:
                assert conn.region is not None
                assert conn.region.wkb == regions[i].wkb


def test_same_sites_pick_up_changes_in_plating_fill_and_stackup(monkeypatch):
    layers = _layers()
    sites = [_site(3., 3., ipc4761_via_type=12, fill_material="Copper")]
    z = {1: 0., 32: 1.5}

    def resistance():
        _, (rec,) = L._coupling_networks(sites, layers, z)
        return rec["resistance_ohm"]

    monkeypatch.setattr(L, "CONDUCTIVE_FILL_MODE", "none")
    monkeypatch.setattr(L, "PLATING_THICKNESS_MM", .02)
    bare = resistance()
    monkeypatch.setattr(L, "CONDUCTIVE_FILL_MODE", "auto")
    monkeypatch.setattr(L, "CONDUCTIVE_FILL_RESISTIVITY_OHM_MM", 1.7e-5)
    assert resistance() < bare
    monkeypatch.setattr(L, "CONDUCTIVE_FILL_MODE", "none")
    monkeypatch.setattr(L, "PLATING_THICKNESS_MM", .04)
    thicker = resistance()
    assert thicker < bare
    z[32] *= 2
    assert resistance() == pytest.approx(2 * thicker)
    del z[32]
    assert resistance() == L.FALLBACK_VIA_RESISTANCE_OHM


def test_anchor_rounding_does_not_round_actual_barrel_contacts():
    # Both points map to the same micron for display anchoring, but lie on
    # opposite sides of a copper boundary in the actual coverage test.
    a, b = (.5001, .4), (.5004, .4)
    shape = box(0, 0, .5002, 1)
    kept, dropped = L._filter_stub_pieces(shape, [], [a, b])
    assert kept.is_empty and len(dropped) == 1
    kept, dropped = L._filter_stub_pieces(shape, [], [b, a])
    assert len(kept.geoms) == 1 and not dropped
    layers = {(lid, 2): _layer(shape) for lid in (1, 32)}
    _, records = L._coupling_networks(
        [_site(*a), _site(*b)], layers, {1: 0., 32: 1.})
    assert [r["x_mm"] for r in records] == [a[0]]


def test_stub_filter_preserves_order_boundaries_and_anchored_slivers():
    islands = [box(5, 0, 6, 1), box(1, 0, 1.0001, .0001),
               box(-5, 0, -4, 1), box(8, 0, 9, 1)]
    shape = MultiPolygon(islands)
    pins = [(1., .00005), (9., 1.)]
    vias = [(5.5, .5)]
    kept, dropped = L._filter_stub_pieces(shape, pins, vias)
    assert kept.wkb == MultiPolygon([islands[i] for i in (0, 1, 3)]).wkb
    assert [p.wkb for p in dropped] == [islands[2].wkb]
    filtered, tiny = L._filter_tiny_pieces(kept, 1e-6, pins, vias)
    assert not tiny and filtered.wkb == kept.wkb
    layer = P.Layer(kept, name="anchored", conductance=1.)
    assert [g.wkb for g in layer.geoms] == [g.wkb for g in kept.geoms]


def test_random_holey_copper_matches_individual_point_queries():
    rng = np.random.default_rng(57)
    layers = _layers()
    sites = [_site(x, y, net=int(net)) for (x, y), net in zip(
        rng.uniform(-1., 8., (300, 2)), rng.choice([2, 3], 300), strict=True)]
    contacts = L._via_site_contacts(sites, L._copper_pieces_by_net(layers)).landed
    for site, actual in zip(sites, contacts, strict=True):
        pt = Point(site.x_mm, site.y_mm)
        hits = [lid for lid in site.span if layers[lid, site.net_index].shape.covers(pt)]
        assert actual == (hits if len(hits) >= 2 else None)
    assert L._coupling_networks([], layers, {}) == ([], [])


def test_piece_hits_retain_exact_sites_but_only_span_adds_contacts():
    # Overlapping imported outlines count as one electrical touchdown, even
    # though both pieces participate in the connectivity check.
    a, b = box(0, 0, 2, 2), box(1, 0, 3, 2)
    layers = {(1, 2): _layer(a, b), (41, 2): _layer(a), (32, 2): _layer(a)}
    sites = [_site(1.5, .5, span=(1, 32)), _site(1.5, .5, span=(1, 41))]
    pieces = L._copper_pieces_by_net(layers)
    batch = L._via_site_contacts(sites, pieces)
    assert batch.landed == [[1, 32], [1, 41]]
    pi, vi = batch.piece_hits[2]
    assert set(zip(pi, vi, strict=True)) == {(i, j) for i in range(4) for j in range(2)}
    z = {1: 0., 41: .2, 32: 1.6}
    _, records = L._coupling_networks(sites, layers, z, site_contacts=batch)
    assert [(r["layer_a"], r["layer_b"]) for r in records] == [(1, 32), (1, 41)]
    assert records == L._coupling_networks(sites, layers, z)[1]

"""Repeated wire searches must own independent component roots."""

from __future__ import annotations

from types import SimpleNamespace

import altium_monkey
import pytest

from fypa.altium import _schematic_worker as worker


@pytest.mark.skipif(altium_monkey.__version__ != "2026.11.26", reason="Pinned reader only")
def test_wire_network_search_and_path_compression():
    from altium_monkey import altium_design_compiler as compiler

    def point(x, y, xf=0, yf=0):
        return SimpleNamespace(x=x, y=y, x_frac=xf, y_frac=yf)

    wires = [
        SimpleNamespace(unique_id="A", points=[point(-100, 0), point(100, 0)]),
        SimpleNamespace(unique_id="B", points=[point(0, -100), point(0, 100)]),
        SimpleNamespace(unique_id="C", points=[point(0, 100), point(30, 100, 19, -11)]),
        SimpleNamespace(unique_id="D", points=[point(200, 0), point(200, 100)]),
    ]

    class Document:
        def get_wires(self):
            return wires

        def get_junctions(self):
            return [SimpleNamespace(location=point(0, 0))]

        def empty(self):
            return []

        get_ports = get_signal_harnesses = get_harness_connectors = empty

    builds = []

    def build(doc):
        builds.append(doc)
        return compiler._wire_network_maps(doc)

    doc = Document()
    graph, original, by_wire, by_root = compiler._wire_network_maps(doc)
    cached = worker._wire_networks(build)
    for _ in range(3):
        fresh, search, roots, representatives = cached(doc)
        assert fresh._parent == graph._parent
        assert roots == by_wire and representatives == by_root
        for p in ((0, 0), (200, 60), (0, 100), (70, -1), (200, 200)):
            for tolerance in (0, 1):
                assert search.find_wire_connection(p, tolerance) == original.find_wire_connection(
                    p, tolerance)
        fresh.union((-100, 0, 0, 0), (200, 100, 0, 0))
        fresh.find((333, 444, 555, 666))
        roots.clear()
        representatives.clear()
    assert builds == [doc]
    for _ in range(4):
        cached(Document())
    cached(doc)
    assert len(builds) == 6  # The first document was evicted.

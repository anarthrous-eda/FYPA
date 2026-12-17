"""Schematic acceleration preserves graph edge order and parser state."""

from __future__ import annotations

from pathlib import Path
from random import Random
from types import SimpleNamespace

import altium_monkey
import pytest

from fypa.altium import _schematic_worker as worker


@pytest.mark.skipif(altium_monkey.__version__ != "2026.11.26", reason="Pinned reader only")
def test_ordered_geometry_filter_preserves_every_connection():
    from altium_monkey import altium_netlist_wire_connectivity as geometry
    from altium_monkey.altium_netlist_single_sheet import AltiumNetlistSingleSheetCompiler

    original = AltiumNetlistSingleSheetCompiler._union_coincident_net_items
    indexed = worker._ordered_net_items(original, geometry)
    rng = Random(8721)
    scale = geometry.ALTIUM_COORD_SCALE
    for _ in range(30):
        width = rng.choice([0, 0, 1, 999, 30000, -1])
        compiler = SimpleNamespace(internal_tolerance=width)
        points = []
        for i in range(rng.choice([13, 23, 24, 35, 60, 80])):
            if i and rng.random() < 0.5:
                x, y, xf, yf = rng.choice(points)
                delta = rng.choice([0, 1, width, width + 1])
                point = (x - 3, y + 1, xf + 3 * scale + delta, yf - scale)
            else:
                point = tuple(rng.randint(-32, 32) for _ in range(4))
            points.append(point)
        results = []
        for routine in (original, indexed):
            edges = []
            flags = [False] * len(points)
            routine(compiler, [(p, "endpoint", None) for p in points], flags,
                    SimpleNamespace(union=lambda *pair: edges.append(pair)))
            results.append((flags, edges))
        assert results[0] == results[1]


def test_unverified_sources_and_worker_exit_leave_compiler_untouched(monkeypatch):
    if altium_monkey.__version__ != "2026.11.26":
        def unexpected():
            pytest.fail("An unsupported reader reached the private compiler index")

        monkeypatch.setattr(worker, "_known_compiler", unexpected)
        with worker._worker_indexes():
            pass
        return
    from altium_monkey import _compiler_source as source
    from altium_monkey import altium_compiled_design_support as support
    from altium_monkey import altium_design_compiler as compiler
    from altium_monkey.altium_netlist_single_sheet import AltiumNetlistSingleSheetCompiler as sheet

    def bindings():
        return (sheet._union_coincident_net_items, support._connected_signal_harness_indexes,
                compiler._project_harness_definition_candidates, source._compiler_document_source)

    originals = bindings()
    if not worker._known_compiler():
        with worker._worker_indexes():
            assert bindings() == originals
        return
    with pytest.raises(RuntimeError, match="trial"), worker._worker_indexes():
        assert all(a is not b for a, b in zip(bindings(), originals, strict=True))
        raise RuntimeError("trial")
    assert bindings() == originals
    for value in (None, __file__, str(Path(__file__).with_suffix(".missing"))):
        with monkeypatch.context() as patch:
            patch.setattr(source, "__file__", value)
            with worker._worker_indexes():
                assert bindings() == originals
    with monkeypatch.context() as patch:
        patch.setattr(altium_monkey, "__version__", "unknown")
        with worker._worker_indexes():
            assert bindings() == originals

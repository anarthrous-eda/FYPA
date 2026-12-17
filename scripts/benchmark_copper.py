"""Measure the first solid copper buffers from a trusted FYPA solution.

Run once per fresh process. See docs/copper-display.md for examples.
No window, solve, GPU upload or change to the saved solution is needed.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import sys
from pathlib import Path
from time import perf_counter


def measure(records: list[dict]) -> dict:
    import numpy as np
    from PySide6.QtCore import QCoreApplication, QEventLoop, QObject, QTimer

    from fypa.viewer import copper_tris as ct
    from fypa.viewer.copper_layers import _CopperLayersMixin
    from fypa.viewer.markers import _MarkerOverlayMixin

    app = QCoreApplication.instance() or QCoreApplication([])
    loop = QEventLoop()
    failed = []

    class Viewer(QObject, _CopperLayersMixin):
        _triangulate_stub = _MarkerOverlayMixin._triangulate_stub

        def _start_copper_triangulation(self, index):
            self.start = perf_counter()
            super()._start_copper_triangulation(index)

        def _pump_busy_ui(self):
            pass

        def _on_copper_layer_ready(self, layer_id=0, kind=""):
            if not self._copper_triangulator.busy():
                loop.quit()

        def _on_copper_triangulation_failed(self, message):
            failed.append(message)
            loop.quit()

    viewer = Viewer()
    viewer.metadata = {"all_copper": records}
    timeout = QTimer()
    timeout.setSingleShot(True)
    timeout.timeout.connect(lambda: viewer._on_copper_triangulation_failed("timeout"))
    vertices = hashlib.sha256()
    counts = hashlib.sha256()
    total = 0
    gc.collect()
    try:
        before = perf_counter()
        index = viewer._copper_layer_index()
        tri = viewer._copper_triangulator
        background = tri is not None and tri.busy()
        if background:
            timeout.start(300_000)
            loop.exec()
            timeout.stop()
        ready = perf_counter()
        if failed:
            raise RuntimeError(f"Background copper failed: {failed[0]}")

        # Assemble in layer order even if a later layer finished earlier.
        # Exclude the buffer and count digests from the timed work.
        assembly = 0.0
        for layer in index.values():
            start = perf_counter()
            xy = viewer._copper_layer_xy(layer, ct.SOLID)
            assembly += perf_counter() - start
            if xy is None:
                raise RuntimeError("Layer still pending at end of queue")
            vertices.update(xy)
            counts.update(np.diff(layer.offsets[ct.SOLID]))
            total += len(xy)
        return {
            "layers": len(index),
            "polygons": sum(len(layer.polys) for layer in index.values()),
            "vertices": total,
            "background": background,
            "index_s": viewer.start - before,
            "background_s": ready - viewer.start if background else 0.0,
            "assembly_s": assembly,
            "total_s": ready - before + assembly,
            "vertices_sha256": vertices.hexdigest(),
            "counts_sha256": counts.hexdigest(),
        }
    finally:
        timeout.stop()
        viewer._shutdown_copper_layers()
        app.processEvents()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("solution", type=Path, help="Trusted FYPA solution pickle")
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from fypa.cli import _load_solution_pickle

    _, metadata = _load_solution_pickle(args.solution)
    records = (metadata or {}).get("all_copper")
    if not records:
        parser.error("The solution has no all-copper geometry")
    print(json.dumps(measure(records), indent=2))


if __name__ == "__main__":
    main()

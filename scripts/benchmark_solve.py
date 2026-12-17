"""Time first and repeat DC solves, writing the two reports for each trial.

Run from the project root. See docs/solve-performance.md for the measurement
boundaries. The supplied output directory must be new. Its reports and logs
contain project information, so keep them private.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import os
import pickle
import subprocess
import sys
from pathlib import Path
from statistics import median
from tempfile import TemporaryFile
from time import perf_counter
from typing import cast


def _apply_saved_setup(loaded):
    from fypa.altium.loader import clone_loaded_for_edit
    from fypa.editor_directives import apply_copper_names, apply_editor_directives
    from fypa.setup_sidecar import load_setup, match_saved

    ex = loaded.extracted
    saved = load_setup(Path(ex.prjpcb_path), Path(ex.pcbdoc_path))
    if saved is not None and not saved.is_empty():
        items = match_saved(saved, ex, loaded.annotations.directives)
        logging.info("Saved setup matched %d directives, held %d",
                     len(items.applied), len(items.held))
        if items.applied or items.copper_names:
            loaded = clone_loaded_for_edit(loaded)
            if items.copper_names:
                apply_copper_names(loaded, items.copper_names)
            if items.applied:
                apply_editor_directives(loaded, items.applied)
    if not loaded.is_solveable:
        raise ValueError(loaded.diagnostic_summary())
    return loaded


def _scaled_sinks(loaded, factor: float):
    """A private current edit. Preserve the first request for the report."""
    from dataclasses import replace

    from fypa.altium.annotations import SinkSpec
    from fypa.altium.loader import clone_loaded_for_edit

    edited = clone_loaded_for_edit(loaded)
    changed = 0
    for i, sink in enumerate(edited.annotations.directives):
        if not isinstance(sink, SinkSpec) or sink.solve_excluded or not sink.current:
            continue
        current = sink.current * factor
        if not math.isfinite(current):
            raise ValueError("Scaled current must be finite.")
        if current != sink.current:
            edited.annotations.directives[i] = replace(sink, current=current)
            changed += 1
    if not changed:
        raise ValueError("No active sink currents changed.")
    return edited, changed


def _trial(design: Path, directory: Path, quality: str, repeat_scale: float) -> None:
    # Import FYPA only in the fresh interpreter. This also works when this
    # script is copied into the scripts/ directory of the original revision.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    directory.mkdir()
    logging.basicConfig(filename=directory / "solve.log", encoding="utf-8",
                        level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

    from fypa import cli
    from fypa.altium import loader
    from fypa.lean_solution import to_lean_solution
    from pdnsolver import mesh, solver
    from inspect import signature

    settings = loader.SolveSettings()
    if hasattr(settings, "mesher_config"):
        settings.quality = quality
        config = settings.mesher_config()
    elif quality == "standard":
        config = mesh.Mesher.Config(minimum_angle=settings.mesh_min_angle_deg,
                                    maximum_size=settings.mesh_max_size_mm)
    else:
        raise ValueError("This revision only supports Standard.")
    write = getattr(cli, "_dump_solution_pickle", None)
    options = ({"compact_primitives": True}
               if "compact_primitives" in signature(loader.build_solve_metadata).parameters else {})
    stats: dict = {"quality": quality, "native": getattr(solver, "_native", None) is not None}

    def solve(loaded, previous, phase):
        start = perf_counter()
        raw, problem, vias, stubs, layers, info = loader.solve_problem_adaptive(
            loaded, config, thermal_config=settings.thermal_config(),
            adaptive_regulator_gain=False, per_net_layers=previous)
        raw = cast(solver.Solution, raw)
        after_solve = perf_counter()
        metadata = loader.build_solve_metadata(
            loaded, problem, mesher_config=config, settings=settings,
            solver_info=raw.solver_info, via_segment_records=vias,
            stub_pieces_by_pair=stubs, per_net_layers=layers,
            regulator_adaptive_gain=info, **options)
        after_metadata = perf_counter()
        lean = to_lean_solution(raw)
        stats[phase] = {
            "build_solve_s": after_solve - start,
            "metadata_s": after_metadata - after_solve,
            "convert_s": perf_counter() - after_metadata,
            "method": raw.solver_info.method,
        }
        return lean, metadata, layers

    try:
        start = perf_counter()
        loaded = loader.load_project(design)
        after_load = perf_counter()
        loaded = _apply_saved_setup(loaded)
        after_setup = perf_counter()
        original = loader.clone_loaded_for_edit(loaded) if repeat_scale != 1 else loaded
        first, metadata, layers = solve(original, None, "first")
        before_write = perf_counter()
        with TemporaryFile(dir=directory) as stream:
            if write is None:
                pickle.dump({"solution": first, "metadata": metadata},
                            stream, protocol=pickle.HIGHEST_PROTOCOL)
            else:
                write(stream, first, metadata)
            size = stream.tell()
        end = perf_counter()
        count = 0
        if repeat_scale != 1:
            loaded, count = _scaled_sinks(loaded, repeat_scale)
        repeat, repeated_metadata, _ = solve(loaded, layers, "repeat")
        stats.update(repeat_load_scale=repeat_scale, changed_sinks=count)
        stats.update(load_s=after_load - start, setup_s=after_setup - after_load,
                     write_s=end - before_write, result_bytes=size,
                     first_s=end - start, repeat_s=perf_counter() - end)

        # Keep rendering and validation outside both solve timers.
        from fypa.report import build_report, report_to_json

        for label, lean, data in (("first", first, metadata),
                                  ("repeat", repeat, repeated_metadata)):
            report = build_report(lean, data, render_figures=False, topology=False)
            (directory / f"{label}.json").write_text(report_to_json(report), encoding="utf-8")
        (directory / "times.json").write_text(json.dumps(stats, indent=2), encoding="utf-8")
    finally:
        solver.shutdown_idle_mesh_pool()
        solver.free_pardiso_cache()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("design", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--trial", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--repeat-load-scale", type=float, default=1.0, metavar="FACTOR",
                        help="Multiply active sink currents only for the repeat, e.g. 1.05 for +5%%.")
    parser.add_argument("--quality", type=str.lower, default="standard",
                        choices=("standard", "draft", "accurate"))
    args = parser.parse_args()
    if args.runs < 1 or not args.design.is_file() or args.output.exists():
        parser.error("Use an existing design file, a new output directory and at least one run.")
    if not math.isfinite(args.repeat_load_scale) or args.repeat_load_scale <= 0:
        parser.error("Choose a positive finite repeat load factor.")
    if args.trial:
        _trial(args.design, args.output, args.quality, args.repeat_load_scale)
        return
    if args.quality == "draft":
        print("Draft is approximate. Verify voltage margins and hotspots in Accurate.",
              file=sys.stderr)
    if args.repeat_load_scale != 1:
        print(f"Repeat only, active sink currents scaled by {args.repeat_load_scale:g}.")
    args.output.mkdir(parents=True)
    rows = []
    for i in range(1, args.runs + 1):
        out = args.output / f"run-{i}"
        # Launch a normal main interpreter. A multiprocessing child would
        # disable the schematic worker and the optional GPU solver.
        command = [sys.executable, __file__, str(args.design.resolve()), str(out),
                   "--trial", "--quality", args.quality,
                   "--repeat-load-scale", str(args.repeat_load_scale)]
        child = subprocess.run(command, env={**os.environ, "PYTHONHASHSEED": "0"})
        if child.returncode:
            raise SystemExit(f"Run {i} failed. See {out / 'solve.log'}.")
        row = json.loads((out / "times.json").read_text(encoding="utf-8"))
        rows.append(row)
        print(f"Run {i} ({row['first']['method']}, native={row['native']})  "
              f"first {row['first_s']:.3f} s  repeat {row['repeat_s']:.3f} s", flush=True)
    print(f"{args.quality.title()} median  first {median(r['first_s'] for r in rows):.3f} s  "
          f"repeat {median(r['repeat_s'] for r in rows):.3f} s")


if __name__ == "__main__":
    main()

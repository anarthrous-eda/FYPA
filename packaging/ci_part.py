# Copied from FYSA (github.com/anarthrous-eda/FYSA) packaging/ci_part.py at commit
# 0468bec, with FYPA's own times. AGPL-3.0-or-later; see NOTICE.
"""The test files that one of several parallel CI jobs runs.

    uv run python packaging/ci_part.py 1 4               # the first of four parts
    uv run python packaging/ci_part.py times times.xml   # how long each file took

Run by .github/workflows/ci.yml. Every ``test_*.py`` under tests/ goes to
exactly one part, so a new test file is picked up without being listed
anywhere. The longest files are dealt out first, each to the part with the
least work so far, and printed first: ci.yml has pytest start them in that order
(``--no-loadscope-reorder``), so that no long one is left running at the end.
"""
from __future__ import annotations

import sys
from pathlib import Path
from xml.etree import ElementTree

REPO = Path(__file__).resolve().parent.parent

# Seconds per file, only to keep the parts about equally long: a wrong or missing
# number never leaves a test out. Measured 2026-12-31 on Linux with four cores,
# files over 5 s. To bring them up to date, copy the times that each part of a CI
# run prints after its tests.
SECONDS = {
    "tests/test_report.py": 57,
    "tests/test_validation_geometry.py": 41,
    "tests/test_validation_coverage.py": 36,
    "tests/test_scenarios.py": 28,
    "tests/test_settings_file_gui.py": 27,
    "tests/test_low_rank.py": 25,
    "tests/test_solve_subprocess.py": 25,
    "tests/test_sensitivity.py": 24,
    "tests/test_validation_shapes.py": 23,
    "tests/test_validation_current_density.py": 19,
    "tests/test_whatif_vias.py": 19,
    "tests/test_acpdn_viewer.py": 19,
    "tests/test_regression.py": 18,
    "tests/test_study_ac_references.py": 16,
    "tests/test_selfcheck.py": 15,
    "tests/test_layer_resistivity.py": 15,
    "tests/test_setup_sidecar.py": 14,
    "tests/test_fyta_export.py": 14,
    "tests/test_caploop_table.py": 14,
    "tests/test_plane_connect_style.py": 13,
    "tests/test_caploop_impedance_tab.py": 13,
    "tests/test_validation_sandbox_vias.py": 12,
    "tests/test_kicad_cap_mounting.py": 12,
    "tests/test_caploop_sheet.py": 12,
    "tests/test_acpdn_engine.py": 11,
    "tests/test_load_caches.py": 11,
    "tests/test_selfcheck_mode.py": 11,
    "tests/test_acpdn_multicavity.py": 10,
    "tests/test_electrothermal.py": 10,
    "tests/test_sandbox_validation_structures.py": 10,
    "tests/test_sandbox_test_structures.py": 10,
    "tests/test_crafted_files.py": 9,
    "tests/test_project_solution_quality.py": 8,
    "tests/test_thermal_board.py": 7,
    "tests/test_caploop_tier1.py": 7,
    "tests/test_release_history.py": 7,
    "tests/test_linear_reuse.py": 6,
    "tests/test_current_density_audit.py": 6,
    "tests/test_board_canvas.py": 6,
    "tests/test_parallel_extract.py": 6,
    "tests/test_session_geometry.py": 5,
    "tests/test_mesh_thin_copper.py": 5,
    "tests/test_variable_density_selection.py": 5,
    "tests/test_study_elmer.py": 5,
}
DEFAULT_SECONDS = 1
# The lint, type check and second regression run that part 1 also does: about 21 s,
# in which its four processes could have run four times as much of the tests.
PART_1_SECONDS = 84


def test_files() -> list[str]:
    """Every test file, relative to the repository."""
    return sorted(p.relative_to(REPO).as_posix() for p in (REPO / "tests").rglob("test_*.py"))


def split(files: list[str], parts: int) -> list[list[str]]:
    """*files* dealt out to *parts* lists of about the same running time."""
    out: list[list[str]] = [[] for _ in range(parts)]
    load = [0.0] * parts
    load[0] = PART_1_SECONDS
    for f in sorted(files, key=lambda f: (-SECONDS.get(f, DEFAULT_SECONDS), f)):
        i = load.index(min(load))
        out[i].append(f)
        load[i] += SECONDS.get(f, DEFAULT_SECONDS)
    return out


def file_times(junit_xml: str) -> dict[str, float]:
    """Seconds per test file in a pytest --junitxml report, longest first."""
    total: dict[str, float] = {}
    for case in ElementTree.parse(junit_xml).iter("testcase"):
        # "tests.test_x", or "tests.test_x.TestClass" for a test in a class.
        module = ".".join(case.get("classname", "").split(".")[:2])
        name = module.replace(".", "/") + ".py"
        total[name] = total.get(name, 0.0) + float(case.get("time", 0))
    return dict(sorted(total.items(), key=lambda t: -t[1]))


def main(part: int, parts: int) -> int:
    if not 1 <= part <= parts:
        raise SystemExit(f"There is no part {part} of {parts}.")
    print("\n".join(split(test_files(), parts)[part - 1]))
    return 0


if __name__ == "__main__":
    if sys.argv[1] == "times":
        for file, seconds in file_times(sys.argv[2]).items():
            if seconds >= 5:
                print(f'    "{file}": {seconds:.0f},')
        sys.exit(0)
    sys.exit(main(int(sys.argv[1]), int(sys.argv[2])))

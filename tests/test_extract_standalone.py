"""The importer layer stands on its own: extracting a design does not pull in
the CLI or the annotation engine, and its summary names layers by id."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

from fypa.altium.extract import (
    RawStackupLayer,
    enabled_layers_label,
    register_project_load_hook,
    run_project_load_hooks,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_extract_module_does_not_import_cli_or_annotations():
    code = (
        "import sys\n"
        "import fypa.altium.extract, fypa.kicad.extract\n"
        "bad = [m for m in ('fypa.cli', 'fypa.altium.annotations', 'fypa.viewer')"
        " if m in sys.modules]\n"
        "print(','.join(bad))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=REPO_ROOT,
                         capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""


def test_annotations_clears_its_caches_on_project_load():
    import fypa.altium.annotations as ann
    import fypa.altium.extract as ex
    assert ann.clear_annotation_caches in ex._PROJECT_LOAD_HOOKS
    ann._netlist_options_cache["x"] = object()
    run_project_load_hooks()
    assert "x" not in ann._netlist_options_cache


def test_project_load_hook_registers_once():
    import fypa.altium.extract as ex
    calls = []

    def hook() -> None:
        calls.append(1)

    try:
        register_project_load_hook(hook)
        register_project_load_hook(hook)
        run_project_load_hooks()
        assert calls == [1]
    finally:
        ex._PROJECT_LOAD_HOOKS.remove(hook)


def test_enabled_layers_are_labelled_by_id_not_list_position():
    """Planes (ids 39+) are spliced in after the signal rows, so the stackup
    list is not indexed by layer id: the Bottom Layer (32) must not be named
    after the 32nd row."""
    def lay(lid, name, nxt):
        return RawStackupLayer(
            layer_id=lid, name=name, copper_thickness_mm=0.035,
            dielectric_thickness_mm=0.1, next_layer_id=nxt, is_plane=False,
            plane_net_name=None, mech_enabled=True)
    rows = [lay(1, "Top Layer", 39)]
    rows += [lay(i, f"Mid-Layer {i - 1}", 0) for i in range(2, 32)]
    rows += [lay(32, "Bottom Layer", 0), lay(39, "L2", 40), lay(40, "L3", 32)]
    proj = SimpleNamespace(stackup=tuple(rows))
    proj.enabled_copper_layer_ids = lambda: [1, 39, 40, 32]
    assert enabled_layers_label(proj) == "1(Top Layer), 39(L2), 40(L3), 32(Bottom Layer)"

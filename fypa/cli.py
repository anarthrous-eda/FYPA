"""FYPA - DC power-delivery-network analysis for Altium PCB designs.

CLI entry point. Subcommands:

  extract       Parse the project, print a summary of extracted records.
  geometry      Build per-layer Shapely geometry; optionally save a quicklook PNG.
  annotations   Parse PDN_* annotations and show resolved terminals.
  load          Full pipeline (extract → geometry → annotations) with a
                solve-readiness verdict.
  solve         Run the FEM solver and pickle the solution.
  check         Solve and print report numbers as JSON without a viewer file.
  show          Open the interactive solution viewer for a pickled solution.
  gui           Open the viewer and import a .PrjPcb (same as File > Import).
  paraview      Export a pickled solution to ParaView VTK.
  report        Write a design report (HTML or PDF) for a pickled solution.
  export-z      Write a rail's PDN impedance matrix (Touchstone Z) and its
                port map, as the Impedance tab's export does, for a design's
                last solve (or a .fypa project, or a solution pickle).
  validate      Solve the validation cases (boards with known answers) on
                this machine and print FYPA's figures beside the references.
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path

import pickle


# Re-exported under its old name for existing callers.
from fypa.pickle_io import GilYieldingWriter as _GilYieldingWriter  # noqa: E402

from fypa import safe_pickle
from fypa.app_dirs import user_data_dir
from fypa.atomic_write import replacing, write_text
from fypa.altium.annotations import _describe_directive, parse_annotations
from fypa.altium.extract import extract_project, paused_gc
from fypa.altium_geometry import _save_quicklook, build_layer_geometries
from fypa.altium.loader import (
    build_solve_metadata,
    load_project,
    solve_problem_adaptive,
)
from fypa.lean_solution import (
    LeanSolution,
    check_mesh_indices,
    dump_with_copper,
    metadata_for_write,
    to_lean_solution,
)
from pdnsolver import mesh as _pdn_mesh
from pdnsolver import solver as _pdn_solver

# This module is ``fypa/cli.py``; the repo-root ``FYPA.py`` is a thin shim
# that calls :func:`main` here. ``_PKG_DIR`` is the fypa/ package directory;
# ``_REPO_ROOT`` is its parent, which holds the FYPA.py shim, pdnsolver/, and
# (in a source checkout) the log/ and .cache/ folders.
_PKG_DIR: Path = Path(__file__).resolve().parent
_REPO_ROOT: Path = _PKG_DIR.parent

# Log file location. When frozen by PyInstaller it goes in the user's own
# FYPA folder (same rationale as _CACHE_DIR below); Help > Open Log opens this
# same path. In a dev checkout it lives in the source tree's log/ folder.
if getattr(sys, "frozen", False):
    _LOG_FILE: Path = user_data_dir() / "log" / "fypa.log"
else:
    _LOG_FILE: Path = _REPO_ROOT / "log" / "fypa.log"

# The FEM connectivity graph includes lumped elements. A tiny island
# reached only through a source and a series resistor still needs its
# terminals and connected mesh. Only the standalone padne viewer needs
# the separate display-only triangulation of powered-off copper.


# The source tree's value is a placeholder. release.yml (from the tag) and
# packaging/build_dist.bat (from `git describe`) overwrite this line in the
# copy they build, so a frozen exe always carries a real version. It also
# keys the frozen build's caches, so it must change from build to build.
# Show users display_version(), not this.
__version__ = "0.0.0+dev"

_display_version: str | None = None


def _find_git() -> str | None:
    """git's full path, from PATH alone. Given just a name, Windows runs a
    git.exe in the current folder first, and that can be a design's."""
    name = "git.exe" if sys.platform == "win32" else "git"
    here = os.path.normcase(os.getcwd())
    for folder in os.environ.get("PATH", "").split(os.pathsep):
        folder = folder.strip('"')
        if not os.path.isabs(folder) or os.path.normcase(os.path.normpath(folder)) == here:
            continue
        path = os.path.join(folder, name)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _git_describe(repo: Path) -> str | None:
    """``git describe`` for *repo*, e.g. ``v2.7.0-4-g92a91d0-dirty`` (4
    commits past v2.7.0, with uncommitted changes). None when *repo* is not
    a git checkout or git is unavailable."""
    if not (repo / ".git").exists():     # a worktree's .git is a file
        return None
    import subprocess
    git = _find_git()
    if git is None:
        return None
    try:
        out = subprocess.run(
            [git, "describe", "--tags", "--dirty", "--always", "--match", "v*"],
            cwd=repo, capture_output=True, text=True, timeout=5,
            # The GUI has no console; don't flash one for git.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = out.stdout.strip()
    return text if out.returncode == 0 and text else None


def display_version() -> str:
    """The version to show users (Help > About, --version, reports, exports).

    A frozen exe reports the version stamped into it at build time. A source
    checkout reports ``git describe`` instead, worked out once per session
    (the code already loaded doesn't change), and falls back to the
    placeholder when git can't say.
    """
    global _display_version
    if _display_version is None:
        described = None if getattr(sys, "frozen", False) else _git_describe(_REPO_ROOT)
        _display_version = described or __version__
    return _display_version


class _VersionAction(argparse.Action):
    """``--version``, resolved only when asked for so that ordinary runs
    don't pay for a git call."""

    def __init__(self, option_strings, dest=argparse.SUPPRESS,
                 default=argparse.SUPPRESS, help="Show FYPA's version and exit"):
        super().__init__(option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        try:
            sys.stdout.write(f"FYPA {display_version()}\n")
        except (AttributeError, OSError):    # windowed exe: no stdout
            pass
        parser.exit()


# --- argparse setup -----------------------------------------------------------

_PROJECT_ARG_HELP = ("Design to load: an Altium .PrjPcb, an Altium .PcbDoc on its "
                     "own (board only: no schematic PDN_* parameters or variants "
                     "- use the .PrjPcb when you have it), a KiCad .kicad_pcb "
                     "/ .kicad_pro, or a Cadence Allegro .brd (16.0 to 17.5)")


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="FYPA",
        description=__doc__.splitlines()[0],
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("-d", "--debug", action="store_true",
                   help="Enable DEBUG-level logging")
    p.add_argument("--version", action=_VersionAction)

    sub = p.add_subparsers(dest="command", required=True)

    def _add_pdn_json_arg(sp_: argparse.ArgumentParser) -> None:
        sp_.add_argument(
            "--pdn-json", type=Path, default=None, metavar="FILE",
            help="A Tomachie power-tree file (<design>.pdn.json): PDN_* sources, "
                 "regulators, series parts and sinks for every component the "
                 "schematic does not annotate itself.")
        sp_.add_argument(
            "--pdn-corner", choices=("typ", "max"), default="typ",
            help="With --pdn-json: solve each load at its typical (default) or "
                 "maximum current, each series part at its typical or maximum "
                 "resistance.")
        # Assembly variant - every subcommand that loads a design with
        # --pdn-json loads a .PrjPcb, so the variant flags ride along.
        grp = sp_.add_mutually_exclusive_group()
        grp.add_argument(
            "--variant", default=None, metavar="NAME",
            help="Altium assembly variant to load (its Not Fitted parts are "
                 "left open, never bridged). Default: the project's current "
                 "variant, as last selected in Altium.")
        grp.add_argument(
            "--no-variant", dest="variant", action="store_const", const="",
            help="Load the base design with every part fitted ([No Variations]).")

    def _add_pcbdoc_arg(sp_: argparse.ArgumentParser) -> None:
        sp_.add_argument(
            "--pcbdoc", default=None,
            help="Which .PcbDoc to use when the project has more than one. "
                 "Accepts an absolute path, project-relative path, filename, "
                 "or filename stem. Default: first PcbDoc in project order.",
        )

    sp = sub.add_parser("extract", help="Extract raw records from a project and summarise")
    sp.add_argument("prjpcb", type=Path, help=_PROJECT_ARG_HELP)
    _add_pcbdoc_arg(sp)

    sp = sub.add_parser("geometry", help="Build per-layer geometry and summarise")
    sp.add_argument("prjpcb", type=Path, help=_PROJECT_ARG_HELP)
    sp.add_argument("--png", type=Path, default=None,
                    help="If given, save a per-layer quicklook PNG here.")
    _add_pcbdoc_arg(sp)

    sp = sub.add_parser("annotations", help="Parse PDN_* annotations and show terminals")
    sp.add_argument("prjpcb", type=Path, help=_PROJECT_ARG_HELP)
    _add_pcbdoc_arg(sp)

    sp = sub.add_parser("load", help="Full pipeline; report solve-readiness")
    sp.add_argument("prjpcb", type=Path, help=_PROJECT_ARG_HELP)
    sp.add_argument("--png", type=Path, default=None,
                    help="Optional path for a per-layer geometry quicklook PNG.")
    _add_pcbdoc_arg(sp)
    _add_pdn_json_arg(sp)

    def _add_mesh_args(
        sp_: argparse.ArgumentParser, *, optional: bool = False,
    ) -> None:
        """Add ``--mesh-angle`` / ``--mesh-size`` / ``--adaptive-regulator-gain``.

        When ``optional`` is True (CLI ``gui``), mesh size/angle default to
        ``None`` so the launcher Settings tab is left alone unless the user
        passes the flags explicitly.
        """
        from fypa.solve_quality import QUALITY_NOTES
        sp_.add_argument(
            "--backend", choices=("cpu", "cuda"), type=str.lower,
            help="Select the linear solver for this session. CUDA is experimental, "
                 "requires the optional NVIDIA runtime on Windows and falls back "
                 "to the CPU. Overrides FYPA_CUDSS and the GUI preference. "
                 "Enable CUDA in Settings > Solver to install the libraries.",
        )
        sp_.add_argument(
            "--quality", choices=tuple(QUALITY_NOTES), type=str.lower,
            default=None if optional else "standard",
            help="Solve quality. Standard uses the manual mesh options. "
                 "Accurate uses 0.3 mm. Draft is approximate and can miss hotspots.",
        )
        sp_.add_argument(
            "--mesh-angle", type=float, default=None,
            help="Minimum-angle constraint (degrees) for mesh triangles"
                 + (" (default: Settings tab)" if optional else " (default 20)"),
        )
        sp_.add_argument(
            "--mesh-size", type=float, default=None,
            help="Maximum edge size for mesh triangles (mm)"
                 + (" (default: Settings tab)" if optional else " (default 0.6)"),
        )
        # Tri-state on ``gui``: unset defers to the persisted Settings-tab
        # preference, so without the negative flag a user whose preference is
        # ON has no way to turn it off for one run.
        sp_.add_argument(
            "--adaptive-regulator-gain", dest="adaptive_regulator_gain",
            action="store_true", default=None,
            help="Iterate SMPS regulator gain from solved input voltage",
        )
        if optional:
            sp_.add_argument(
                "--no-adaptive-regulator-gain",
                dest="adaptive_regulator_gain", action="store_false",
                help="Force adaptive SMPS gain off for this run, whatever the "
                     "Settings-tab preference says",
            )
        # Coupled electro-thermal solve. Off unless asked for, so headless
        # runs reproduce existing numbers exactly by default.
        sp_.add_argument(
            "--electrothermal", dest="electrothermal", action="store_true",
            default=None,
            help="Iterate self-heating: hot copper is more resistive, so the "
                 "drop grows and heats it further",
        )
        sp_.add_argument(
            "--heat-transfer", dest="heat_transfer_w_per_m2k", type=float,
            default=None, metavar="W_PER_M2K",
            help="Board heat transfer coefficient for --electrothermal, both "
                 "faces combined (default 20; 50-100 with forced air)",
        )
        sp_.add_argument(
            "--micro-scale", dest="micro_scale", action="store_true",
            default=False,
            help="Micro-scale geometry: snap copper to 0.1 um instead of "
                 "1 um and keep each terminal within 0.1 um of its pad, for "
                 "thin-film features a few microns wide",
        )
        sp_.add_argument(
            "--thermal-local", dest="thermal_local", action="store_true",
            default=False,
            help="With --electrothermal, shed each piece of copper's heat on "
                 "the spot (the older local model) instead of spreading it "
                 "across the board",
        )

    def _add_report_args(sp: argparse.ArgumentParser) -> None:
        sp.add_argument("--detail", choices=("failing", "all", "summary"),
                        default="failing",
                        help="failing (default): full detail for rails with "
                             "issues; all: every rail in full; summary: "
                             "executive summary only.")
        sp.add_argument("--via-limit", type=float, default=1.0, metavar="A",
                        help="Via current limit in amps (default 1).")
        sp.add_argument("--margin-warn-pct", type=float, default=1.0,
                        metavar="PCT",
                        help="Warn when a load meets PDN_MIN_V by less than this "
                             "share of nominal (default 1).")
        sp.add_argument("--drop-budget-pct", type=float, default=None,
                        metavar="PCT",
                        help="Fail any load whose drop exceeds this share of "
                             "nominal (default: no budget).")
        sp.add_argument("--j-limit", type=float, default=None, metavar="A_PER_MM2",
                        help="Warn when a rail's peak current density is above "
                             "this, in A/mm² of copper cross-section (default: "
                             "no limit). The peak is the mean over the hottest "
                             "0.05 mm² of a layer's copper, not the highest "
                             "triangle.")
        sp.add_argument("--author", default="")
        sp.add_argument("--revision", default="")
        sp.add_argument("--fail-on", choices=("fail", "warn", "never"),
                        default="never",
                        help="Exit with status 1 when the report has a failure "
                             "(fail) or a failure or warning (warn) - for CI.")

    def _add_solve_args(solve_parser: argparse.ArgumentParser) -> None:
        solve_parser.add_argument("prjpcb", type=Path, help=_PROJECT_ARG_HELP)
        _add_mesh_args(solve_parser)
        _add_pcbdoc_arg(solve_parser)
        _add_pdn_json_arg(solve_parser)
        solve_parser.add_argument(
            "--saved-setup", action="store_true",
            help="Require the saved FYPA copper names and editor directives. "
                 "Stop if they are missing or need review.")
        solve_parser.add_argument(
            "--no-cache", action="store_true",
            help="Read the board and schematics afresh instead of from the "
                 "extract caches a previous run or the viewer left. The "
                 "caches are still refreshed.")
        solve_parser.add_argument(
            "--self-check", dest="self_check", type=str.lower,
            choices=("always", "normal", "off"), default=None,
            help="When to run the solve self-check (current and power "
                 "balance): always; normal (the default) skips it on a "
                 "value-only re-solve, one that reuses the previous solve's "
                 "mesh, such as the second and later --load-scale levels; "
                 "off. Given here it wins over FYPA_SELFCHECK=0, which "
                 "otherwise turns the check off.")

    sp = sub.add_parser("solve", help="Solve the FEM problem and pickle the solution")
    _add_solve_args(sp)
    sp.add_argument("output", type=Path, help="Path to write the pickled solution to")

    sp = sub.add_parser(
        "check", help="Solve and print the numerical report as JSON in one process",
        description="Run the electrical solve and print report JSON. Skips viewer "
                    "overlays, Copper ROI sensitivities and the solution file.")
    _add_solve_args(sp)
    _add_report_args(sp)
    sp.add_argument(
        "-o", "--output", type=Path, metavar="FILE.json", dest="json_output",
        help="Write the numerical report to this JSON file instead of stdout. "
             "Required for the windowed FYPA.exe.")
    sp.add_argument(
        "--load-scale", action="append", type=float, metavar="FACTOR",
        help="Multiply active SINK currents by this nonnegative factor. Repeat "
             "to check several levels in one process and write a JSON cases array.")
    sp.set_defaults(output=None, json=True, format=None)

    sp = sub.add_parser("show", help="Open the interactive solution viewer")
    sp.add_argument("solution", type=Path)

    sp = sub.add_parser(
        "gui",
        help="Open the viewer and import a .PrjPcb (same as File > Import)",
    )
    sp.add_argument("prjpcb", type=Path, help=_PROJECT_ARG_HELP)
    sp.add_argument("--no-cache", action="store_true",
                    help="Force a clean import (ignore design-info / solve "
                         "caches) - same as File > Open Design (Clean).")
    _add_mesh_args(sp, optional=True)
    _add_pcbdoc_arg(sp)
    _add_pdn_json_arg(sp)

    sp = sub.add_parser("paraview", help="Export a pickled solution to ParaView VTK")
    sp.add_argument("solution", type=Path)
    sp.add_argument("output_dir", type=Path)

    sp = sub.add_parser(
        "report",
        help="Write a design report (HTML or PDF) for a pickled solution - "
             "same as Reports > Generate Report…, without the capacitor / "
             "impedance analysis, which needs the viewer.")
    sp.add_argument("solution", type=Path)
    sp.add_argument("output", type=Path, nargs="?", default=None,
                    help="Report file; .html or .pdf picks the format. Omit "
                         "it with --json to print only the numbers.")
    sp.add_argument("--format", choices=("html", "pdf"), default=None,
                    help="Override the format the output suffix implies.")
    sp.add_argument("--json", action="store_true",
                    help="Also write the numbers to <output>.json. Without "
                         "an output file, print them to stdout as JSON and "
                         "write no report (no figures are drawn, so it is "
                         "quicker).")
    _add_report_args(sp)

    sp = sub.add_parser(
        "export-z",
        help="Write a rail's PDN impedance between its probes as Touchstone "
             "Z parameters, plus <output>.ports.json naming each port - the "
             "Impedance tab's export, from the command line.")
    sp.add_argument("source", type=Path,
                    help="The design (.PrjPcb, .PcbDoc, .kicad_pcb, "
                         ".kicad_pro or Allegro .brd: its last solve in FYPA's cache is "
                         "used), a .fypa project, or a solution pickle "
                         "(from `solve`).")
    sp.add_argument("output", type=Path, nargs="?", default=None,
                    help="Touchstone file to write (.sNp). Default: "
                         "<rail>-impedance.sNp in the current folder.")
    sp.add_argument("--rail", default=None,
                    help="Rail to export. Omit to list the rails.")
    sp.add_argument("--level", choices=("lumped", "quasi", "plane"),
                    default="lumped",
                    help="lumped (default): one node, fast. quasi / plane: "
                         "the plane-pair model, with position-dependent "
                         "transfer impedance between probes.")
    sp.add_argument("--reference-plane", choices=("selected", "plane", "pad", "die"),
                    help="Set every port to one reference. Defaults to each probe's "
                         "selection, or pad for --board-only.")
    sp.add_argument("--board-only", action="store_true",
                    help="Remove the IC packages and die capacitors. Use plane or pad.")
    sp.add_argument("--bank-currents", type=Path, metavar="CSV",
                    help="Also write complex bank currents at the configured probe "
                         "references for a 1 A load (joint model only).")
    sp.add_argument("--excite-port", type=int, default=1,
                    help="1-based port for --bank-currents (default 1).")
    sp.add_argument("--case", default=None,
                    help="An AC impedance case saved in the project (name or id). "
                         "Default: as designed.")
    sp.add_argument("--project", type=Path, default=None,
                    help="A .fypa project to take the AC setup and capacitor "
                         "overrides from. Default: the .fypa given as the "
                         "source, else the setup saved beside the design.")
    _add_pcbdoc_arg(sp)

    sp = sub.add_parser(
        "validate",
        help="Solve the validation cases on this machine and print FYPA's "
             "figures beside the known answers (docs/validation.md)",
        description="Solve small boards whose answers are known (current "
                    "density, via current and voltage on shapes with "
                    "published answers, each at the default mesh and a "
                    "fine one, then one check for each other feature) and "
                    "print FYPA's figure beside the reference as Markdown "
                    "tables. Exits with status 1 if any figure is outside "
                    "its pass mark.")
    sp.add_argument(
        "-o", "--output", type=Path, metavar="FILE.md", dest="md_output",
        help="Also write the tables to this Markdown file. Required for the "
             "windowed FYPA.exe, which has no console.")

    sp = sub.add_parser(
        "gerber-gui",
        help="Open the viewer and import a board from Gerber + Excellon files",
    )
    sp.add_argument(
        "input", type=Path, nargs="?", default=None,
        help="Folder of Gerber files OR a saved .fypa with source_kind=gerber. "
             "Omit to open the empty launcher (use File > Import Gerber Files…).",
    )

    return p


# --- subcommand implementations ----------------------------------------------

def _setup_logging(debug: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if debug else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )
    global _LOG_FILE
    try:
        _LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        fh = logging.FileHandler(_LOG_FILE, mode="w", encoding="utf-8")
    except OSError as exc:
        # The log folder can't be written (a read-only checkout, a locked
        # profile): log to the temp folder instead of not starting.
        beside = _LOG_FILE
        # A new folder: other users of the computer can write in the temp one.
        _LOG_FILE = Path(tempfile.mkdtemp(prefix="fypa-log-")) / "fypa.log"
        fh = logging.FileHandler(_LOG_FILE, mode="w", encoding="utf-8")
        logging.getLogger(__name__).warning(
            "Couldn't write the log at %s (%s).", beside, exc)
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.getLogger().addHandler(fh)
    # Route Python warnings.warn() through the logging system so the
    # padne solver's SolverWarning (e.g. "Ground node current is not zero…")
    # appears in the log file. Without this, warnings.warn writes only to
    # stderr and is invisible when running through the GUI.
    logging.captureWarnings(True)
    # In-memory mirror of every log record, used by the viewer's Messages
    # tab. Installed here so solve-time warnings emitted before the
    # viewer is imported are still captured.
    from fypa.log_buffer import install as _install_msg_buffer
    _install_msg_buffer()
    logging.getLogger(__name__).info("Log file: %s", _LOG_FILE)


def _force_utf8_console() -> None:
    """Reconfigure stdout/stderr to UTF-8 so non-ASCII characters (paths, net
    names, region vertices' coordinates etc.) don't crash on Windows cp1252."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, OSError):
            pass


def _shown(text: str) -> str:
    """Text from a design, for the console: a terminal acts on the control
    characters in it, so they are written out."""
    return "".join(c if c in "\n\t" or not (ord(c) < 32 or 127 <= ord(c) < 160)
                   else f"\\x{ord(c):02x}" for c in text)


def do_extract(args: argparse.Namespace) -> int:
    from fypa.altium.extract import enabled_layers_label
    proj = extract_project(args.prjpcb, pcbdoc_selector=args.pcbdoc)
    enabled_desc = enabled_layers_label(proj)
    print(f"Project: {proj.prjpcb_path.name}")
    print(f"  tracks         : {len(proj.tracks):>6}")
    print(f"  arcs           : {len(proj.arcs):>6}")
    print(f"  vias           : {len(proj.vias):>6}")
    print(f"  pads           : {len(proj.pads):>6}")
    print(f"  regions        : {len(proj.regions):>6}")
    print(f"  shape_based_regions: {len(proj.shape_based_regions):>6}")
    print(f"  fills          : {len(proj.fills):>6}")
    print(f"  pcb_components : {len(proj.pcb_components):>6}")
    print(f"  nets           : {len(proj.nets):>6}")
    print(f"  stackup rows   : {len(proj.stackup):>6}")
    print(f"  sch_components : {len(proj.sch_components):>6}")
    print(f"  enabled copper layers (Top->Bottom): {enabled_desc}")
    return 0


def do_geometry(args: argparse.Namespace) -> int:
    proj = extract_project(args.prjpcb, pcbdoc_selector=args.pcbdoc)
    layers = build_layer_geometries(proj)
    print(f"Built {len(layers)} copper layer(s):")
    for L in layers:
        n = len(L.shape.geoms) if not L.shape.is_empty else 0
        area = L.shape.area if not L.shape.is_empty else 0.0
        plane = "  [PLANE]" if L.is_plane else ""
        print(f"  id={L.layer_id:>2}  {L.name:<14}  "
              f"{n:>4} polys  {area:>9.2f} mm^2  G={L.conductance:.3g} S{plane}")
    if args.png:
        args.png.parent.mkdir(parents=True, exist_ok=True)
        _save_quicklook(layers, str(args.png))
        print(f"Wrote {args.png}")
    return 0


def do_annotations(args: argparse.Namespace) -> int:
    proj = extract_project(args.prjpcb, pcbdoc_selector=args.pcbdoc)
    result = parse_annotations(proj)
    print(_shown(result.summary()))
    print()
    for d in result.directives:
        print(_shown(_describe_directive(d)))
    return 0 if result.ok else 1


def do_load(args: argparse.Namespace) -> int:
    loaded = load_project(args.prjpcb, pcbdoc_selector=args.pcbdoc,
                          pdn_json=getattr(args, "pdn_json", None),
                          pdn_corner=getattr(args, "pdn_corner", "typ"),
                          variant=getattr(args, "variant", None))
    print(loaded.diagnostic_summary())
    if args.png:
        args.png.parent.mkdir(parents=True, exist_ok=True)
        _save_quicklook(loaded.geometry, str(args.png))
        print(f"\nWrote {args.png}")
    return 0 if loaded.is_solveable else 1


def _require_pyside6(command: str) -> bool:
    """Soft-import PySide6 + matplotlib; print a helpful install hint if missing."""
    try:
        import PySide6  # noqa: F401
        import matplotlib  # noqa: F401  (availability check only)
        return True
    except ImportError as e:
        print(
            f"`{command}` needs PySide6 + matplotlib for the viewer.\n"
            "Install with:  .venv\\Scripts\\python.exe -m pip install PySide6 matplotlib\n"
            f"(import failed: {e})",
            file=sys.stderr,
        )
        return False


def _warn_if_draft(quality: str | None) -> None:
    """Keep the approximation warning separate from machine-readable output."""
    if quality == "draft":
        from fypa.solve_quality import QUALITY_NOTES
        print(f"Draft quality. {QUALITY_NOTES['draft']}", file=sys.stderr)


def _solve_loaded(loaded, args) -> tuple[LeanSolution | None, dict]:
    """One ordinary solve, discarding the transient per-net copper."""
    solution, metadata, _ = _solve_case(loaded, args)
    return solution, metadata


def _solve_case(loaded, args, previous_layers=None):
    """Return the lean solution, metadata and the copper used to build it.

    On mesh failure both the solution and the reusable copper are None.
    Metadata carries the diagnostics. Only the viewer needs a display stub.
    """
    if not loaded.is_solveable:
        print(loaded.diagnostic_summary(), file=sys.stderr)
        raise SystemExit(1)
    from fypa.altium.loader import SolveSettings as _SolveSettings
    settings = _SolveSettings(quality=getattr(args, "quality", None) or "standard")
    if args.mesh_angle is not None:
        settings.mesh_min_angle_deg = float(args.mesh_angle)
    if args.mesh_size is not None:
        settings.mesh_max_size_mm = float(args.mesh_size)
    if previous_layers is None:
        _warn_if_draft(settings.quality)
    if getattr(args, "electrothermal", None):
        settings.electrothermal = True
    if getattr(args, "heat_transfer_w_per_m2k", None) is not None:
        settings.heat_transfer_w_per_m2k = float(args.heat_transfer_w_per_m2k)
    if getattr(args, "thermal_local", False):
        settings.thermal_spreading = False
    # Set both directions. A previous check in this process may have
    # used micro-scale tolerances. Leave other physics constants alone.
    settings.micro_scale = bool(getattr(args, "micro_scale", False))
    settings.apply_geometry_tolerances()
    mesher_config = settings.mesher_config()
    adaptive = bool(getattr(args, "adaptive_regulator_gain", False))
    report_only = getattr(args, "command", None) == "check"
    try:
        (padne_solution, problem, via_segment_records,
         stub_pieces_by_pair, per_net_layers, adaptive_info) = (
            solve_problem_adaptive(
                loaded,
                mesher_config,
                adaptive_regulator_gain=adaptive,
                thermal_config=settings.thermal_config(),
                per_net_layers=previous_layers,
                report_only=report_only,
            )
        )
    except _pdn_mesh.MeshingException as mesh_exc:
        # Headless: do NOT go through package_mesh_failure. It re-runs
        # build_problem over the whole board, builds a stub solution for every
        # copper layer, and runs build_solve_metadata (primitives, all_copper
        # rings, per-plane records, per-stub Triangle pre-triangulation,
        # overlays) - tens of seconds and hundreds of MB on a large board - and
        # ``do_solve`` uses one summary string from it and writes nothing. The
        # GUI needs that packaging to open a viewer; this path does not.
        from fypa.altium.loader import build_mesh_failure_records
        problem = getattr(mesh_exc, "built_problem", None)
        per_net_layers = getattr(mesh_exc, "built_per_net_layers", None)
        records = build_mesh_failure_records(
            mesh_exc, problem, loaded, per_net_layers,
        )
        return None, {"mesh_failures": records, "mesh_failed": True}, None
    # Always log the solver diagnostic stats. ground_node_current should be
    # ~0 for a well-posed problem; a large value indicates either an isolated
    # GND copper region (no via path to the chosen reference vertex) or a
    # phantom current path that the FEM is balancing with an artificial
    # ground injection. When this is non-zero the absolute voltages are
    # unreliable - they're typically offset by a constant.
    si = padne_solution.solver_info
    log = logging.getLogger(__name__)
    log.info("Solver stats: ground_node_current=%.4g A, residual_norm=%.4g",
             si.ground_node_current, si.residual_norm)
    if abs(si.ground_node_current) > 1e-3:
        log.warning(
            "Ground node current is %.4g A - far from zero. The FEM is "
            "injecting / extracting this current at the chosen reference "
            "vertex to balance the system. Likely causes: (1) a GND/return "
            "net has copper regions reachable only via lumped elements, not "
            "via a direct via path to the reference; (2) a directive "
            "terminal lands on a small isolated copper island. Absolute "
            "voltages will be offset by roughly this current × ground-path "
            "resistance.", si.ground_node_current,
        )
    metadata = build_solve_metadata(
        loaded, problem,
        compact_primitives=True, report_only=report_only,
        mesher_config=mesher_config,
        settings=settings,
        solver_info=padne_solution.solver_info,
        via_segment_records=via_segment_records,
        stub_pieces_by_pair=stub_pieces_by_pair,
        per_net_layers=per_net_layers,
        regulator_adaptive_gain=adaptive_info,
    )
    return to_lean_solution(padne_solution), metadata, per_net_layers


def _load_solution_pickle(path, *, lean_ify: bool = True
                          ) -> tuple[object, dict | None]:
    """Load a pickled solve output and return ``(solution, metadata)``.

    Accepted formats:

    * **Lean wrapped** (current default):
      ``{"solution": LeanSolution, "metadata": dict, ...}``
    * **Legacy padne wrapped**:
      ``{"solution": padne.Solution, "metadata": dict}`` - by default
      run through :func:`to_lean_solution` so the viewer always sees a
      LeanSolution. Pass ``lean_ify=False`` to get the raw padne object
      (the ParaView export path needs the full half-edge structure).
    * **Bare** padne ``Solution`` - produced by very old runs;
      metadata is ``None``.
    """
    # The metadata's millions of coordinate lists all survive this load.
    # Avoid scanning them repeatedly while unpickling.
    with open(path, "rb") as f, paused_gc():
        obj = safe_pickle.load(f)
        # Split-format caches (large boards) start with a marker string and
        # stream the rest; dispatch to the chunked reader on that marker so
        # this function can open both auto-cache and Save-Solution pickles.
        if isinstance(obj, str) and obj in _SPLIT_CACHE_MARKERS:
            obj = _load_split_solve_cache(f, obj)
    if isinstance(obj, dict) and "solution" in obj:
        sol = obj["solution"]
        meta = obj.get("metadata")
    else:
        sol = obj
        meta = None
    if lean_ify and not isinstance(sol, LeanSolution):
        sol = to_lean_solution(sol)
    if isinstance(sol, LeanSolution):
        check_mesh_indices(sol)
    return sol, meta


# --- Solve cache --------------------------------------------------------------
#
# The GUI can skip work when the project hasn't changed since the last run.
# Two cache layers live under ``FYPA/.cache/<project_stem>_<hash>/``:
#
#   * ``design-info.pkl`` - pickled :class:`LoadedProject`. Reused when the
#     project files + extract/geometry/annotation/loader sources are
#     unchanged. Skips the ~1-3 s extract+geometry+parse pass.
#   * ``solve.pkl``       - the full FEM solution + metadata. Reused when
#     EVERYTHING (project + all tool sources) is unchanged. Skips the
#     ~10-60 s mesh+solve pass.
#
# "Open Design" tries the solve cache first, then the design-info
# cache, then a full extract+solve. "Open Design (Clean)" and
# "Reload Design" both bypass the cache reads and force a fresh
# extract+solve. Both writes always happen so the next run can still use
# the cache.

# Bump when the cache pickle format changes in an incompatible way so old
# caches are invalidated automatically (a load with a different version
# treats it as a miss).
_CACHE_SCHEMA_VERSION: int = 7

# Bump when a solver/loader/geometry change alters numerical output - even
# whitespace edits to the tool sources used to invalidate the cache because
# their (mtime, size) fingerprint changed. Switching to a content hash
# (below) means cosmetic-only refactors no longer force a re-solve, but
# real semantic changes still must invalidate. Bump this integer when you
# make a change you want to force a recompute for.
_SOLVE_SCHEMA_VERSION: int = 4  # Reported fields use voltage differences.

# Cache files live here, keyed by SHA-1 of the project's absolute path
# (so projects with the same .PrjPcb basename in different directories
# don't collide). Wipe the directory at any time to force a fresh solve.
# When frozen by PyInstaller, keep the cache in the user's own FYPA folder,
# not beside FYPA.exe: an update replaces the whole program folder.
if getattr(sys, "frozen", False):
    _CACHE_DIR: Path = user_data_dir() / "cache"
else:
    _CACHE_DIR: Path = _REPO_ROOT / ".cache"

# Tool-side source files whose CONTENT HASH feeds into the DESIGN-INFO
# fingerprint. If you edit one in a way that changes the bytes, the next
# load invalidates the cached LoadedProject. Anything that affects the
# raw extract / geometry build / annotation parse belongs here.
_DESIGN_TOOL_SOURCES: tuple[Path, ...] = (
    _PKG_DIR / "altium" / "extract.py",
    _PKG_DIR / "altium" / "_region_holes.py",
    _PKG_DIR / "altium" / "_schematic_worker.py",
    _PKG_DIR / "altium" / "annotations.py",
    _PKG_DIR / "altium_geometry.py",
    _PKG_DIR / "_clipper_fuse.py",
    _PKG_DIR / "_clipper_native.cpp",
    _PKG_DIR / "_pour_repair.py",
    _PKG_DIR / "altium" / "loader.py",
    _PKG_DIR / "altium" / "variants.py",
    _PKG_DIR / "gerber" / "extract.py",
    _PKG_DIR / "gerber" / "loader.py",
    _PKG_DIR / "kicad" / "__init__.py",
    _PKG_DIR / "kicad" / "extract.py",
    _PKG_DIR / "kicad" / "sexpr.py",
    _PKG_DIR / "allegro" / "__init__.py",
    _PKG_DIR / "allegro" / "extract.py",
    _PKG_DIR / "allegro" / "stackup.py",
)

# Additional tool-side source files whose CONTENT HASH feeds into the
# SOLVE fingerprint (on top of the design-info sources). Anything that
# affects FEM assembly, meshing, or the solver itself belongs here.
# cli.py and lean_solution.py live in the fypa/ package; the pdnsolver
# modules sit at the repo root next to it.
_SOLVE_TOOL_SOURCES: tuple[Path, ...] = (
    _PKG_DIR / "cli.py",
    _PKG_DIR / "lean_solution.py",
    _PKG_DIR / "solve_quality.py",
    _PKG_DIR / "altium" / "_metadata_geometry.py",
    _PKG_DIR / "altium" / "_problem_geometry.py",
    _REPO_ROOT / "pdnsolver" / "__init__.py",
    _REPO_ROOT / "pdnsolver" / "problem.py",
    _REPO_ROOT / "pdnsolver" / "mesh.py",
    _REPO_ROOT / "pdnsolver" / "solver.py",
    _REPO_ROOT / "pdnsolver" / "thermal.py",
    _REPO_ROOT / "pdnsolver" / "_native.cpp",
)

# Combined list - used by old fingerprint helpers + tests.
_CACHE_TOOL_SOURCES: tuple[Path, ...] = _DESIGN_TOOL_SOURCES + _SOLVE_TOOL_SOURCES


def _stat_fingerprint(path: Path) -> tuple[float, int] | None:
    """``(mtime, size)`` tuple for a file, or None if it doesn't exist."""
    try:
        s = path.stat()
    except OSError:
        return None
    return (s.st_mtime, s.st_size)


def _content_hash(path: Path) -> str | None:
    """SHA-1 of the file's bytes, or None if it doesn't exist.

    Used to fingerprint tool source files. SHA-1 is fine here - we're not
    using it as a security primitive, just a content-equality check, and
    these files are small (low-MB tops) so the hash cost is negligible.
    """
    try:
        with open(path, "rb") as f:
            return hashlib.sha1(f.read()).hexdigest()
    except OSError:
        return None


def _resolve_pcbdoc(prjpcb_path: Path,
                    selector: str | None) -> Path:
    """Return the absolute path of the PcbDoc that this run will solve
    against. ``selector`` is filtered through altium_monkey's matcher;
    ``None`` picks the first PcbDoc in project order. Raises ``ValueError``
    when the selector doesn't match any board in the project.

    Gerber-sourced projects use a synthetic ``.fypa-gerber`` pseudo-path
    in place of a real ``.PrjPcb``; for those there is no PcbDoc to
    resolve, so we return the path unchanged.
    """
    # Non-Altium paths (Gerber import path; a saved .fypa with source_kind
    # == "gerber"; etc.) have no PcbDoc collection to walk.
    if prjpcb_path.suffix.lower() != ".prjpcb":
        return prjpcb_path
    from fypa.altium.extract import list_pcbdoc_paths
    paths = list_pcbdoc_paths(prjpcb_path)
    if not paths:
        raise RuntimeError(
            f"Project {prjpcb_path.name} does not reference any PcbDoc."
        )
    if selector is None:
        return paths[0]
    sel_lower = selector.replace("\\", "/").strip().lower()
    sel_path = Path(selector)
    for p in paths:
        if (p.name.lower() == sel_lower
                or p.stem.lower() == sel_lower
                or str(p).replace("\\", "/").lower() == sel_lower):
            return p
        if sel_path.is_absolute() and p.resolve() == sel_path.resolve():
            return p
    raise ValueError(
        f"--pcbdoc '{selector}' didn't match any PcbDoc in "
        f"{prjpcb_path.name}. Available: "
        f"{', '.join(p.name for p in paths)}"
    )


_FINGERPRINTABLE_DOC_EXTENSIONS: frozenset[str] = frozenset({
    ".schdoc",   # user-edited schematics - PDN_* parameters live here
    ".pcbdoc",   # the board itself
    ".harness",  # harness defs affect netlist compilation
})
# Deliberately EXCLUDED from the fingerprint:
#   .annotation  - Altium auto-generates these on Tools>Annotate; their
#                  existence flaps between runs (the .PrjPcb references
#                  them via DocumentPath= even when the file isn't on
#                  disk), which invalidates the cache for no reason.
#   .outjob      - output-job recipe, doesn't affect the solve.
#   anything else under DocumentPath= that we don't recognise.


# Gerber / Excellon input-file extensions. A Gerber-sourced project's
# synthetic ``<folder>.fypa-gerber`` pseudo-path never exists on disk, so the
# usual .PrjPcb + DocumentPath walk fingerprints nothing - regenerating the
# Gerbers in place (the normal respin: same filenames, new content) would then
# leave the fingerprint unchanged and reuse the stale extract/solution. We
# instead fold in every CAD-output file sitting in the pseudo-path's folder.
# The set matches the fypa.gerber.extract classifier's copper / drill / outline
# / silk extensions (numbered variants like ``.g1`` / ``.gbr3`` / ``.gd2``
# handled by the ``\d*`` groups). Over-including a stray file is safe - it only
# costs a spurious re-extract, never a stale reuse.
_GERBER_INPUT_RE: re.Pattern[str] = re.compile(
    r"\.(?:gbr\d*|g\d+|gtl|gbl|gko|gm1|gto|gbo|gd\d+|gg\d+|sol|cmp"
    r"|drl|xln|tap|nc|txt)$",
    re.IGNORECASE,
)

# Suffix of the synthetic pseudo-path a Gerber import uses in place of a real
# .PrjPcb (see fypa.viewer.gerber_import._pseudo_project_path).
_GERBER_PSEUDO_SUFFIX: str = ".fypa-gerber"


def _gerber_input_fingerprints(folder: Path) -> dict[str, tuple[float, int] | None]:
    """``{absolute_path: (mtime, size)}`` for every Gerber/Excellon-looking
    input file in ``folder`` (non-recursive). Backs the Gerber branch of
    :func:`_project_file_fingerprints`."""
    files: dict[str, tuple[float, int] | None] = {}
    try:
        entries = sorted(folder.iterdir())
    except OSError:
        return files
    for p in entries:
        try:
            if not p.is_file():
                continue
        except OSError:
            continue
        if _GERBER_INPUT_RE.search(p.name):
            files[str(p.resolve())] = _stat_fingerprint(p)
    return files


def _kicad_input_fingerprints(path: Path) -> dict[str, tuple[float, int] | None]:
    """``{absolute_path: (mtime, size)}`` for a KiCad design: the board, the
    ``.kicad_pro`` beside it, and every ``.kicad_sch`` in the board's folder
    and below (hierarchical sheets may sit in sub-folders). KiCad's own
    ``<name>-backups`` folders are skipped. Over-including a schematic only
    costs a spurious re-load, never a stale reuse."""
    board = path.with_suffix(".kicad_pcb")
    files: dict[str, tuple[float, int] | None] = {}
    for p in (board, board.with_suffix(".kicad_pro")):
        fp = _stat_fingerprint(p)
        if fp is not None:
            files[str(p.resolve())] = fp
    try:
        sheets = sorted(board.parent.rglob("*.kicad_sch"))
    except OSError:
        sheets = []
    for p in sheets:
        if any(part.lower().endswith("-backups") for part in p.parent.parts):
            continue
        fp = _stat_fingerprint(p)
        if fp is not None:
            files[str(p.resolve())] = fp
    return files


def _project_file_fingerprints(prjpcb_path: Path) -> dict[str, tuple[float, int] | None]:
    """``{absolute_path: (mtime, size)}`` for the .PrjPcb and every
    solve-relevant document it references. Used by both the design-info
    and solve fingerprints to detect user-edited project changes.

    Project files use stat (mtime + size) - they're large, the user is
    the only one editing them, and "modified means stale" is the right
    semantics.

    Only documents whose extension is in
    :data:`_FINGERPRINTABLE_DOC_EXTENSIONS` are included. Altium-generated
    auxiliaries (``.Annotation`` in particular) get listed in the
    .PrjPcb's ``DocumentPath=`` lines but are created/deleted out from
    under us, which would otherwise flap the fingerprint between runs
    and invalidate the cache.

    Files that don't exist on disk are skipped entirely (rather than
    stored as ``None``) so a referenced-but-missing document can't flap
    the fingerprint either.

    A Gerber-sourced project (``.fypa-gerber`` pseudo-path) has no .PrjPcb
    or DocumentPath references, so we fingerprint the real Gerber/drill/
    outline inputs in its folder instead - otherwise a regenerated-in-place
    Gerber set would silently reuse the stale cached extract.
    """
    prjpcb_abs = prjpcb_path.resolve()
    if prjpcb_abs.suffix.lower() == _GERBER_PSEUDO_SUFFIX:
        return _gerber_input_fingerprints(prjpcb_abs.parent)
    from fypa.kicad import is_kicad_path
    if is_kicad_path(prjpcb_abs):
        return _kicad_input_fingerprints(prjpcb_abs)
    from fypa.allegro import is_allegro_path
    from fypa.design_source import is_board_only_path
    if is_board_only_path(prjpcb_abs) or is_allegro_path(prjpcb_abs):
        # A board imported without its project, or an Allegro .brd: the board
        # is the only input.
        fp = _stat_fingerprint(prjpcb_abs)
        return {str(prjpcb_abs): fp} if fp is not None else {}
    from fypa.limits import key_values
    from fypa.safe_paths import on_other_share
    files: dict[str, tuple[float, int] | None] = {}
    files[str(prjpcb_abs)] = _stat_fingerprint(prjpcb_abs)
    try:
        text = prjpcb_abs.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        text = ""
    for rel in key_values(text, "DocumentPath"):
        if on_other_share(rel, prjpcb_abs):
            continue            # the extractor refuses it with a message
        doc_abs = (prjpcb_abs.parent / rel).resolve()
        if doc_abs.suffix.lower() not in _FINGERPRINTABLE_DOC_EXTENSIONS:
            continue
        fp = _stat_fingerprint(doc_abs)
        if fp is None:
            continue
        files[str(doc_abs)] = fp
    return files


def _tool_source_hashes(sources: tuple[Path, ...]) -> dict[str, str | None]:
    """Identify the installed code used by this cache.

    The frozen build holds its Python code in the executable. In a checkout,
    hash the relevant files and include the reader version for imports.
    """
    if getattr(sys, "frozen", False):
        from fypa.altium.extract import _frozen_tool_hash
        return {sys.executable: _frozen_tool_hash(sys.executable)}
    hashes = {str(src.resolve()): _content_hash(src) for src in sources}
    if sources in (_DESIGN_TOOL_SOURCES, _CACHE_TOOL_SOURCES):
        # The install can switch parser versions without changing FYPA.
        # A top-level hit would bypass the extractor's own version check.
        from importlib.metadata import PackageNotFoundError, version
        for reader in ("altium-monkey", "allegro-brd-decoder"):
            try:
                hashes[reader] = version(reader)
            except PackageNotFoundError:
                hashes[reader] = None
    return hashes


def _design_info_fingerprint(prjpcb_path: Path,
                             pcbdoc_path: Path | None = None) -> dict:
    """Fingerprint for the cached LoadedProject (design-info.pkl).

    Includes project files + the design-side tool source hashes. Edits
    to the FEM/mesher/solver sources alone DO NOT invalidate this layer
    - the LoadedProject only depends on extract/geometry/annotation.
    """
    return {
        "schema_version": _CACHE_SCHEMA_VERSION,
        "files": _project_file_fingerprints(prjpcb_path),
        "tool_source_hashes": _tool_source_hashes(_DESIGN_TOOL_SOURCES),
        "pcbdoc_path": str(pcbdoc_path.resolve()) if pcbdoc_path else None,
    }


def _settings_fingerprint(settings=None) -> dict:
    """The solve-affecting tunables (physics + meshing), folded into the solve
    fingerprint so a solve run with non-default settings is keyed separately
    from a default one. Without this, a Re-run with a custom mesh size or
    conductivity writes the cache under the same key a later plain "Import
    Altium Design" (which uses defaults) reads - serving the wrong solve.

    ``settings`` is a :class:`fypa.altium.loader.SolveSettings`; ``None`` means
    the toolchain defaults, matching what a plain import solves with. Sorted,
    primitives-only, so it hashes stably."""
    from fypa.altium.loader import SolveSettings
    if settings is None:
        settings = SolveSettings()
    from dataclasses import asdict, is_dataclass
    raw = asdict(settings) if is_dataclass(settings) else dict(settings)
    # Added after solves were cached: left out while unused, so those
    # caches keep their key.
    if not raw.get("regulators_lumped"):
        raw.pop("regulators_lumped", None)
    return {k: raw[k] for k in sorted(raw)}


def _pdn_fingerprint(pdn_json, pdn_corner: str | None) -> dict | None:
    if not pdn_json:
        return None
    path = Path(pdn_json)
    try:
        digest = hashlib.sha1(path.read_bytes()).hexdigest()
    except OSError:
        digest = None
    return {"path": str(path.resolve()), "sha1": digest,
            "corner": pdn_corner or "typ"}


def _project_fingerprint(prjpcb_path: Path,
                         pcbdoc_path: Path | None = None,
                         settings=None,
                         pdn_json=None,
                         pdn_corner: str | None = None,
                         variant_name: str | None = None,
                         setup_hash: str | None = None) -> dict:
    """Fingerprint for the cached solve (solve.pkl).

    Includes everything: project files + all tool source hashes + the
    solve-affecting settings. Any semantic edit to the toolchain - or a change
    in mesh/physics settings - invalidates this layer.

    ``variant_name`` is the assembly variant the solve used (resolved, not
    the request). Only a named variant adds a key, so a base-design solve
    keys the same as one cached before variants were supported.

    ``setup_hash`` is :func:`fypa.setup_sidecar.setup_hash` of the setup
    restored from beside the design, when the solve included one. Like the
    variant it only adds a key when set, so a plain solve and a with-setup
    solve can never be served for each other.
    """
    fp = _project_fingerprint_base(prjpcb_path, pcbdoc_path, settings,
                                   pdn_json, pdn_corner)
    if variant_name:
        fp["variant"] = variant_name
    if setup_hash:
        fp["setup"] = setup_hash
    if os.getenv("FYPA_CUDSS") == "1":
        # A verified device result can still differ at roundoff. Keep it
        # out of later CPU-only sessions, including split solve caches.
        fp["experimental_cudss"] = _tool_source_hashes((
            _PKG_DIR / "_cudss.py", _PKG_DIR / "_cudss_worker.py"))
    return fp


def _project_fingerprint_base(prjpcb_path, pcbdoc_path, settings, pdn_json,
                              pdn_corner) -> dict:
    return {
        "schema_version": _CACHE_SCHEMA_VERSION,
        "solve_schema_version": _SOLVE_SCHEMA_VERSION,
        "files": _project_file_fingerprints(prjpcb_path),
        "tool_source_hashes": _tool_source_hashes(_CACHE_TOOL_SOURCES),
        "pcbdoc_path": str(pcbdoc_path.resolve()) if pcbdoc_path else None,
        "solve_settings": _settings_fingerprint(settings),
        "pdn_json": _pdn_fingerprint(pdn_json, pdn_corner),
    }


def _project_cache_dir(prjpcb_path: Path,
                       pcbdoc_path: Path | None = None) -> Path:
    """``.cache/<project_stem>_<hash>/`` - one folder per project +
    selected PcbDoc. Includes the resolved PcbDoc path in the hash so
    multi-PCB projects don't clobber each other's cache slot."""
    abs_prj = str(prjpcb_path.resolve())
    abs_pcb = str(pcbdoc_path.resolve()) if pcbdoc_path else ""
    digest = hashlib.sha1(
        (abs_prj + "\x00" + abs_pcb).encode("utf-8")
    ).hexdigest()[:16]
    stem = prjpcb_path.stem
    if pcbdoc_path is not None and pcbdoc_path.stem != prjpcb_path.stem:
        stem = f"{stem}_{pcbdoc_path.stem}"
    return _CACHE_DIR / f"{stem}_{digest}"


# Tag on the header pickle of a two-part design-info.pkl (header, then the
# LoadedProject). Files without it are the older single-pickle layout.
_DESIGN_INFO_FORMAT = "fypa-design-info/2"


def _design_info_cache_path(prjpcb_path: Path,
                            pcbdoc_path: Path | None = None) -> Path:
    return _project_cache_dir(prjpcb_path, pcbdoc_path) / "design-info.pkl"


def _solve_cache_path(prjpcb_path: Path,
                      pcbdoc_path: Path | None = None) -> Path:
    name = "solve-cudss.pkl" if os.getenv("FYPA_CUDSS") == "1" else "solve.pkl"
    return _project_cache_dir(prjpcb_path, pcbdoc_path) / name


def _recover_solve_path(prjpcb_path: Path, pcbdoc_path: Path | None = None) -> Path:
    """Explicit project recovery and export can use an existing CPU result."""
    path = _solve_cache_path(prjpcb_path, pcbdoc_path)
    if os.getenv("FYPA_CUDSS") == "1" and not path.exists():
        return path.with_name("solve.pkl")
    return path


def _per_net_geometry_cache_path(prjpcb_path: Path,
                                 pcbdoc_path: Path | None = None) -> Path:
    return _project_cache_dir(prjpcb_path, pcbdoc_path) / "per-net-geometry.pkl"


def _layer_geometry_cache_path(prjpcb_path: Path,
                               pcbdoc_path: Path | None = None) -> Path:
    """Per-layer all-nets geometry for the viewer's pre-solve stub; keyed
    with :func:`_per_net_geometry_fingerprint`, as it is derived from it."""
    return _project_cache_dir(prjpcb_path, pcbdoc_path) / "layer-geometry.pkl"


# Primitive collections whose ``net_index`` decides which (layer, net)
# bucket their copper lands in.
_NET_TAGGED_COLLECTIONS = ("tracks", "arcs", "vias", "pads", "regions",
                           "shape_based_regions", "fills", "split_planes")


def _per_net_geometry_fingerprint(extracted) -> dict | None:
    """Identity of ``build_per_net_geometry_layers(extracted)``'s output.

    Deliberately NOT the design-info fingerprint: that changes on every
    schematic save, while the per-net copper only depends on the board plus
    what the load did to it afterwards. So this is the PcbDoc's own
    fingerprint (which fixes every primitive's shape) + a hash of the state
    the post-extract steps can rewrite: each primitive's ``net_index``
    (low-Ω net merges, editor copper names), the net names, and the stackup
    (merged plane-net names, thickness overrides → conductance). A schematic
    edit that leaves the net merges alone keeps hitting the cache.

    ``None`` (no caching) for anything not extracted from a real PcbDoc.
    """
    import numpy as np
    from fypa.altium.extract import pcb_extract_fingerprint

    pcbdoc = Path(extracted.pcbdoc_path)
    if pcbdoc.suffix.lower() != ".pcbdoc":
        return None
    pcb_fp = pcb_extract_fingerprint(pcbdoc)
    if pcb_fp is None:
        return None
    h = hashlib.sha1()
    for name in _NET_TAGGED_COLLECTIONS:
        items = getattr(extracted, name, ()) or ()
        h.update(f"{name}:{len(items)}\x00".encode())
        h.update(np.fromiter((it.net_index for it in items),
                             dtype=np.int64, count=len(items)).tobytes())
    h.update("\x00".join(n.name for n in extracted.nets).encode("utf-8"))
    h.update(repr(extracted.stackup).encode("utf-8"))
    return {
        "schema_version": _CACHE_SCHEMA_VERSION,
        "pcb": pcb_fp,
        "post_extract_state": h.hexdigest(),
        "tool_source_hashes": _tool_source_hashes(_DESIGN_TOOL_SOURCES),
        # The union's snap grid (Settings > Micro-scale geometry) changes
        # every vertex, so copper built on the other grid must not be reused.
        "union_snap_grid_mm": _union_snap_grid_mm(),
    }


def _union_snap_grid_mm() -> float:
    import fypa.altium_geometry as _g
    return float(_g._UNION_SNAP_GRID_MM)


def _per_net_net_state(extracted) -> dict:
    """What :func:`_per_net_geometry_fingerprint` hashes, kept in the clear:
    every primitive's net, the plane-net names, the net names and the rest of
    the stackup. Stored in the per-net geometry cache so a later load whose
    net assignment differs (a Bridges-tab change re-merging nets) can see
    WHICH nets changed and rebuild only those - see
    :func:`incremental_per_net_geometry`."""
    import dataclasses

    import numpy as np
    return {
        "collections": {
            name: np.fromiter(
                (it.net_index for it in getattr(extracted, name, ()) or ()),
                dtype=np.int64)
            for name in _NET_TAGGED_COLLECTIONS
        },
        "planes": {int(s.layer_id): s.plane_net_name
                   for s in extracted.stackup if s.is_plane},
        "nets": tuple(n.name for n in extracted.nets),
        # Everything else about the stackup (thickness → conductance, layer
        # order, plane flags). Must match for old shapes to be reused.
        "stackup": repr(tuple(
            dataclasses.replace(s, plane_net_name=None) if s.is_plane else s
            for s in extracted.stackup)),
    }


def _changed_nets(old: dict, new: dict) -> set[int] | None:
    """Net indices whose copper differs between two :func:`_per_net_net_state`
    snapshots of the same board, or ``None`` when anything but the net
    assignment changed (then only a full rebuild is safe).

    A primitive that moved from net A to net B changes both A's and B's
    copper; a plane whose net name changed changes both planes' sheets.

    Vias appended after the cached ones (a What-If scenario's added vias,
    :mod:`fypa.whatif_vias`) change their own nets' copper. They also cut
    anti-pads in the planes they pass through, which this function can't
    see - :func:`incremental_per_net_geometry` adds those plane nets."""
    import numpy as np
    if (old.get("nets") != new.get("nets")
            or old.get("stackup") != new.get("stackup")
            or set(old.get("planes", {})) != set(new.get("planes", {}))):
        return None
    changed: set[int] = set()
    old_c, new_c = old.get("collections", {}), new.get("collections", {})
    for name in _NET_TAGGED_COLLECTIONS:
        a = np.asarray(old_c.get(name, ()), dtype=np.int64)
        b = np.asarray(new_c.get(name, ()), dtype=np.int64)
        if a.shape != b.shape:
            if name != "vias" or b.shape[0] < a.shape[0]:
                return None
            changed.update(int(x) for x in np.unique(b[a.shape[0]:]))
            b = b[:a.shape[0]]
        moved = a != b
        if moved.any():
            changed.update(int(x) for x in np.unique(a[moved]))
            changed.update(int(x) for x in np.unique(b[moved]))
    index_of: dict[str, int] = {}
    for i, name in enumerate(new["nets"]):
        index_of.setdefault(name, i)
    for lid, name in new["planes"].items():
        before = old["planes"][lid]
        if before != name:
            for n in (before, name):
                if n in index_of:
                    changed.add(index_of[n])
    return changed


def _plane_nets_crossed(extracted, vias) -> set[int]:
    """Nets of the plane layers ``vias`` reach: each plane sheet cuts an
    anti-pad for every other-net via on its layer, so adding a via changes
    those sheets. Same layer rule the plane sheets use (``_via_on_layer``)."""
    from fypa.altium_geometry import _plane_nets, _via_on_layer
    enabled = extracted.enabled_copper_layer_ids()
    pos = {lid: i for i, lid in enumerate(enabled)}
    out: set[int] = set()
    for s in extracted.stackup:
        if not s.is_plane or s.layer_id not in pos:
            continue
        if any(_via_on_layer(v, s.layer_id, enabled, pos) for v in vias):
            out |= _plane_nets(extracted, s)
    return out


def _read_per_net_geometry_file(f):
    """``(net_state | None, layers)`` from a per-net geometry cache file
    positioned after its fingerprint. Files written before net states were
    kept have the layers straight after the fingerprint."""
    nxt = safe_pickle.load(f)
    state = None
    if isinstance(nxt, dict) and "_net_state" in nxt:
        state = nxt["_net_state"]
        with paused_gc():
            nxt = safe_pickle.load(f)
    return state, nxt


def incremental_per_net_geometry(extracted, cache_path: Path,
                                 fingerprint: dict):
    """Per-net copper for ``extracted`` built from a cache of the SAME board
    under a different net assignment, rebuilding only the nets that changed.

    A Bridges-tab change (disable an auto-bridge, change the auto-SERIES
    limit) re-merges a handful of nets and misses the per-net cache, which
    used to rebuild all ~78 000 (layer, net) buckets - 20 s on Mangala - when
    two nets had changed. Each bucket is one net's own copper, and a plane
    sheet depends on other nets only through whether they are the plane's
    net (anti-pads), so the buckets of unchanged nets are reused as they are.
    The changed nets are rebuilt through the same buffering
    (:func:`~fypa.altium_geometry._build_net_layer_buckets` ``only_nets``, a
    pure prefilter of the full sweep) and the same snapped union, so they
    match a full rebuild exactly.

    Returns ``(layers, changed_nets, old_fingerprint)``, or ``None`` when the
    cache is missing, from another board or tool version, written before net
    states were stored, or differs in more than net assignment.
    """
    log = logging.getLogger(__name__)
    if not cache_path.exists():
        return None
    t0 = time.monotonic()
    try:
        with open(cache_path, "rb") as f:
            old_fp = safe_pickle.load(f)
            if not isinstance(old_fp, dict) or any(
                    old_fp.get(k) != fingerprint.get(k)
                    for k in ("schema_version", "pcb", "tool_source_hashes")):
                return None
            state, old_layers = _read_per_net_geometry_file(f)
    except Exception as e:  # noqa: BLE001 - only a missed shortcut
        log.info("Per-net geometry cache unreadable for reuse (%s).", e)
        return None
    if state is None or not isinstance(old_layers, list):
        return None
    changed = _changed_nets(state, _per_net_net_state(extracted))
    if changed is None:
        return None
    n_old_vias = len(state.get("collections", {}).get("vias", ()))
    if len(extracted.vias) > n_old_vias:
        changed |= _plane_nets_crossed(extracted, extracted.vias[n_old_vias:])
    t_read = time.monotonic() - t0
    from fypa.altium_geometry import (
        _build_net_layer_buckets,
        _parallel_union_buckets,
        _shapes_to_geometry_layers,
    )
    rebuilt: list = []
    if changed:
        enabled = extracted.enabled_copper_layer_ids()
        buckets = _build_net_layer_buckets(
            extracted, enabled, include_vias=True, only_nets=changed)
        rebuilt = _shapes_to_geometry_layers(
            extracted, _parallel_union_buckets(buckets, snap=True))
    # Keep the old order: a rebuilt bucket takes the slot its predecessor
    # held; buckets that did not exist before go at the end.
    new_by_key = {(g.layer_id, g.net_index): g for g in rebuilt}
    layers = []
    for g in old_layers:
        key = (g.layer_id, g.net_index)
        if g.net_index not in changed:
            layers.append(g)
        elif key in new_by_key:
            layers.append(new_by_key.pop(key))
    layers.extend(new_by_key.values())
    log.info("Per-net geometry: reused %d of %d bucket(s) from the cache, "
             "rebuilt %d for %d changed net(s) in %.2fs (read %.2fs).",
             len(layers) - len(rebuilt), len(old_layers), len(rebuilt),
             len(changed), time.monotonic() - t0, t_read)
    return layers, changed, old_fp


def incremental_layer_geometry(extracted, cache_path: Path, old_fp: dict,
                               changed_nets: set[int]):
    """Per-layer all-nets copper (the pre-solve stub's layers) for
    ``extracted``, from the layer cache written under ``old_fp`` (same
    board, other net assignment), or ``None``.

    A signal layer's copper is every primitive on it fused regardless of net,
    so moving primitives between nets cannot change it - those layers are
    reused. Two things can: copper gaining or losing a net (multilayer copper
    with no net is not fanned out to every layer), which rebuilds nothing
    here and returns ``None``; and a plane whose own net changed, whose sheet
    (anti-pads) is rebuilt. Rebuilding every layer instead costs ~26 s on
    Mangala.
    """
    from fypa.altium.extract import NO_NET
    if NO_NET in changed_nets:
        return None
    old = _try_load_per_net_geometry(cache_path, old_fp)
    if not old:
        return None
    from fypa.altium_geometry import (
        _ThroughFeatureCache,
        _plane_nets,
        build_layer_geometry,
    )
    enabled = extracted.enabled_copper_layer_ids()
    stack = {s.layer_id: s for s in extracted.stackup}
    by_id = {g.layer_id: g for g in old}
    if [g.layer_id for g in old] != [lid for lid in enabled if lid in stack]:
        return None
    out = []
    through = None
    for lid in [g.layer_id for g in old]:
        s = stack[lid]
        if s.is_plane and set(_plane_nets(extracted, s)) & changed_nets:
            if through is None:
                through = _ThroughFeatureCache(extracted)
            out.append(build_layer_geometry(extracted, lid, enabled, through))
        else:
            out.append(by_id[lid])
    return out


def _try_load_per_net_geometry(cache_path: Path, fingerprint: dict):
    """Cached ``list[GeometryLayer]`` for ``fingerprint``, else ``None``.
    Same two-pickle layout as the PCB extract cache: a stale entry costs one
    small read, not unpickling every layer."""
    log = logging.getLogger(__name__)
    if not cache_path.exists():
        return None
    t0 = time.monotonic()
    try:
        with open(cache_path, "rb") as f:
            if safe_pickle.load(f) != fingerprint:
                log.info("Per-net geometry cache: board or net assignment "
                         "changed - rebuilding.")
                return None
            with paused_gc():
                _state, layers = _read_per_net_geometry_file(f)
    except Exception as e:
        log.warning("Per-net geometry cache at %s couldn't be read (%s); "
                    "rebuilding.", cache_path, e)
        return None
    if not isinstance(layers, list):
        return None
    log.info("Per-net geometry cache hit - %d layer(s), %.1f MB read in "
             "%.2fs.", len(layers), cache_path.stat().st_size / 1e6,
             time.monotonic() - t0)
    return layers


_GEOMETRY_SAVE_LOCK = threading.Lock()


def _save_per_net_geometry(cache_path: Path, fingerprint: dict,
                           layers, extracted=None) -> None:
    """Write ``layers`` under ``fingerprint`` (temp file + replace, so a
    crash can't leave a truncated pickle). Failures are non-fatal.

    With ``extracted``, the board's net state is stored too, so a later
    load of the same board under another net assignment can reuse the
    unchanged nets' copper (:func:`incremental_per_net_geometry`)."""
    log = logging.getLogger(__name__)
    t0 = time.monotonic()
    tmp = cache_path.with_name(cache_path.name + ".tmp")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        state = (_per_net_net_state(extracted)
                 if extracted is not None else None)
        # Saves can run on background threads; two writing one temp file
        # would corrupt it.
        with _GEOMETRY_SAVE_LOCK:
            with open(tmp, "wb") as f, paused_gc():
                w = _GilYieldingWriter(f)
                pickle.dump(fingerprint, w, protocol=pickle.HIGHEST_PROTOCOL)
                if state is not None:
                    pickle.dump({"_net_state": state}, w,
                                protocol=pickle.HIGHEST_PROTOCOL)
                pickle.dump(list(layers), w,
                            protocol=pickle.HIGHEST_PROTOCOL)
            # Inside the lock: another writer must not truncate the temp
            # file between this write and its swap into place.
            os.replace(tmp, cache_path)
    except Exception as e:
        log.warning("Couldn't write per-net geometry cache at %s (%s); "
                    "ignoring.", cache_path, e)
        try:
            tmp.unlink()
        except OSError:
            pass
        return
    log.info("Per-net geometry cache: wrote %.1f MB in %.2fs.",
             cache_path.stat().st_size / 1e6, time.monotonic() - t0)


def per_net_geometry_for_solve(extracted, cache_path: Path,
                               fingerprint: dict, *, read_cache: bool = True,
                               write_cache: bool = True):
    """The board's per-net copper for ``build_problem(loaded, <this>)``, or
    ``None`` to let ``build_problem`` union the active rails itself.

    A solve used to union its rails' copper from the primitives every time,
    though the load had usually just built - and cached - the same shapes.
    This reads that cache (``cache_path`` / ``fingerprint`` as from
    :func:`_per_net_geometry_fingerprint` on the board *as it will be
    solved*, i.e. after copper names and stackup overrides).

    On a miss a large board is built across worker processes and the result
    cached (on a background thread) for the next solve; that costs about
    what the rails-only union did. A small board returns ``None``: building
    every net to save a second or two of union would be a loss.

    ``write_cache=False`` (What-If solves) reads the cache but never writes
    it: there is one cache file per board and it must stay the base
    design's, or the next plain Solve would rebuild every net too.
    """
    log = logging.getLogger(__name__)
    if read_cache:
        layers = _try_load_per_net_geometry(cache_path, fingerprint)
        if layers is not None:
            return layers
    from fypa.altium_geometry import (
        build_per_net_and_layer_geometry,
        parallel_geometry_workers,
    )
    if parallel_geometry_workers(extracted) <= 1:
        return None
    t0 = time.monotonic()
    inc = (incremental_per_net_geometry(extracted, cache_path, fingerprint)
           if read_cache else None)
    if inc is not None:
        layers = inc[0]
    else:
        layers, _ = build_per_net_and_layer_geometry(extracted,
                                                     with_layers=False)
    if not write_cache:
        log.info("Per-net geometry built for the solve in %.2fs (not cached: "
                 "scenario).", time.monotonic() - t0)
        return layers
    log.info("Per-net geometry built for the solve in %.2fs; caching it.",
             time.monotonic() - t0)
    # Not a daemon: a solve subprocess must not exit with the file half
    # written (the save itself goes through a temp file + replace).
    threading.Thread(
        target=_save_per_net_geometry,
        args=(cache_path, fingerprint, layers, extracted),
        name="fypa-per-net-geometry-save", daemon=False,
    ).start()
    return layers


def _cache_path_for(prjpcb_path: Path,
                    pcbdoc_path: Path | None = None) -> Path:
    """Backward-compat alias; returns the solve-cache path."""
    return _solve_cache_path(prjpcb_path, pcbdoc_path)


def _try_load_cached_solution(
    prjpcb_path: Path, current_fp: dict,
    pcbdoc_path: Path | None = None,
) -> tuple[_pdn_solver.Solution | LeanSolution, dict] | None:
    """Return ``(solution, metadata)`` from the on-disk solve cache if
    its embedded fingerprint matches ``current_fp``; ``None`` otherwise.
    Silently treats unreadable / outdated / corrupt cache files as misses,
    and deletes corrupt cache files so we don't keep paying to re-read a
    multi-megabyte truncated pickle on every subsequent run.
    """
    cache_path = _solve_cache_path(prjpcb_path, pcbdoc_path)
    if not cache_path.exists():
        return None
    try:
        with open(cache_path, "rb") as f, paused_gc():
            first = safe_pickle.load(f)
            if isinstance(first, str) and first in _SPLIT_CACHE_MARKERS:
                blob = _load_split_solve_cache(f, first, current_fp=current_fp)
            else:
                blob = first
    except Exception as e:
        logging.getLogger(__name__).warning(
            "Cache at %s couldn't be read (%s); deleting and re-solving.",
            cache_path, e,
        )
        try:
            cache_path.unlink()
        except OSError:
            pass
        return None
    if not isinstance(blob, dict):
        return None
    cached_fp = blob.get("fingerprint")
    if cached_fp != current_fp:
        _log_fingerprint_diff(
            "Solve cache", cache_path, cached_fp, current_fp,
        )
        return None
    solution, metadata = blob.get("solution"), blob.get("metadata")
    if _cache_predates_copper_roi(solution, metadata):
        logging.getLogger(__name__).info(
            "Solve cache at %s predates copper sensitivity (Copper ROI); "
            "re-solving.", cache_path,
        )
        return None
    return solution, metadata


def _cache_predates_copper_roi(solution, metadata) -> bool:
    """True for a cached solve written before solves carried copper
    sensitivity, on a design with loads to rank - serving it would leave the
    Copper ROI mode empty until the user thought to re-solve. A solution
    pickled before the field existed lacks the attribute outright (pickle
    restores the old ``__dict__``); a newer one with no loads has ``{}``."""
    if solution is None or hasattr(solution, "sensitivity"):
        return False
    info = getattr(solution, "solver_info", None)
    if isinstance(info, dict) and info.get("stub"):
        return False  # nothing was solved; there is nothing to add
    return any(d.get("role") == "SINK"
               for d in ((metadata or {}).get("directives") or []))


def _log_fingerprint_diff(
    label: str, cache_path: Path,
    cached_fp: dict | None, current_fp: dict,
) -> None:
    """Log the keys that differ between the cached and current fingerprint.
    Used by the cache-miss path so the user can see *why* the cache was
    invalidated instead of silently re-solving.
    """
    log = logging.getLogger(__name__)
    if not isinstance(cached_fp, dict):
        log.info("%s miss at %s: cached fingerprint not a dict (%r).",
                 label, cache_path, type(cached_fp).__name__)
        return
    diffs: list[str] = []
    for key in sorted(set(cached_fp.keys()) | set(current_fp.keys())):
        c = cached_fp.get(key)
        n = current_fp.get(key)
        if c == n:
            continue
        if isinstance(c, dict) and isinstance(n, dict):
            sub_diffs: list[str] = []
            for sk in sorted(set(c.keys()) | set(n.keys())):
                cv = c.get(sk)
                nv = n.get(sk)
                if cv != nv:
                    sub_diffs.append(f"    {sk}: cached={cv!r} current={nv!r}")
                    if len(sub_diffs) >= 8:
                        sub_diffs.append("    … (more entries differ)")
                        break
            diffs.append(f"  {key}:\n" + "\n".join(sub_diffs))
        else:
            diffs.append(f"  {key}: cached={c!r} current={n!r}")
    log.info("%s miss at %s - fingerprint differs:\n%s",
             label, cache_path, "\n".join(diffs) if diffs else "  (no diff?)")


_SPLIT_CACHE_MARKER = "split-v4"
# v3 had no solution.sensitivity, so a cached reload lost the Fixes ranking.
# Still read, as predating copper sensitivity (re-solved by the cache check).
_SPLIT_CACHE_MARKER_V3 = "split-v3"
_SPLIT_CACHE_MARKERS = (_SPLIT_CACHE_MARKER, _SPLIT_CACHE_MARKER_V3)
_CHUNKED_LIST_MARKER = "__chunked_list__"
# Bound each pickle so the writer has frequent opportunities to yield
# the GIL, even for thousands of small records.
_CACHE_CHUNK_SIZE = 200


def _dump_chunked_value(writer, value, chunk_size: int = _CACHE_CHUNK_SIZE, *,
                        copper=False) -> None:
    """Pickle one value, transparently chunking long sequences.

    A single ``pickle.dump`` of a large list (e.g. ``pads_outline`` on a
    board with 10 000+ pads, or ``solution.layer_solutions`` on a
    multi-layer board with chunky numpy arrays) is a multi-second C
    call that holds the GIL continuously - the GUI's progress dialog
    freezes mid-animation and Windows raises "Not Responding".
    Each chunk reaches GilYieldingWriter independently, so it can yield
    at its normal rate even with small records. Non-list values are
    typically small enough to pickle in one shot.

    ``chunk_size`` can be tuned per call: ``layer_solutions`` entries
    are individually large (each carries multiple numpy arrays), so the
    caller passes ``chunk_size=1`` to pickle them one at a time."""
    if isinstance(value, (list, tuple)) and len(value) > chunk_size:
        n = len(value)
        pickle.dump((_CHUNKED_LIST_MARKER, n),
                    writer, protocol=pickle.HIGHEST_PROTOCOL)
        for i in range(0, n, chunk_size):
            chunk = value[i:i + chunk_size]
            dump_with_copper(writer, chunk, chunk if copper else None)
    else:
        dump_with_copper(writer, value, value if copper else None)


def _load_chunked_value(f):
    """Counterpart of :func:`_dump_chunked_value`. Reads one logical
    value, transparently rejoining chunks if it was split on write."""
    v = safe_pickle.load(f)
    if isinstance(v, tuple) and len(v) == 2 and v[0] == _CHUNKED_LIST_MARKER:
        total = v[1]
        out: list = []
        while len(out) < total:
            out.extend(safe_pickle.load(f))
        return out
    return v


@paused_gc()
def _dump_split_solve_cache(
    f, fingerprint: dict, solution, metadata: dict,
) -> None:
    """Serialise the solve cache as a sequence of independent pickles
    rather than one big nested object.

    Why: a single ``pickle.dump`` of the full ``{fingerprint, solution,
    metadata}`` dict is one long C call that holds the GIL through its
    serialisation loop. On large boards the data is tens of MB and the
    dump runs for several seconds - long enough to freeze the GUI
    progress dialog and trip Windows' "Not Responding" watchdog.

    Each top-level field has its own pickle. We also split the layers
    into one pickle per layer and long lists of metadata into 200-record
    chunks. GilYieldingWriter drops the GIL roughly every 30 ms, including
    during large writes. Sleeping again between all these pickles would
    add a millisecond per layer and per chunk even for tiny records.

    Wire format (each line is one independent pickle in the same file)::

        "split-v4"
        fingerprint
        solution.problem
        solution.solver_info
        solution.sensitivity            (not in split-v3)
        chunked(solution.layer_solutions, chunk_size=1)
        sorted metadata keys
        for each key:
            chunked(metadata[key], chunk_size=200)

    Where ``chunked(value, ...)`` is either the value itself (short
    sequence) or a ``(_CHUNKED_LIST_MARKER, total_len)`` header followed
    by ``ceil(total_len / chunk_size)`` slice pickles.

    Concatenated pickles in one file are read back via repeated
    ``pickle.load(f)``. :func:`_load_split_solve_cache` is the
    counterpart; :func:`_try_load_cached_solution` auto-detects whether
    a file is split-format or the legacy single-dict format."""
    log = logging.getLogger(__name__)
    log.info("Cache write [%s]: START", _SPLIT_CACHE_MARKER)
    t0 = time.monotonic()
    writer = _GilYieldingWriter(f)
    pickle.dump(_SPLIT_CACHE_MARKER, writer, protocol=pickle.HIGHEST_PROTOCOL)
    pickle.dump(fingerprint, writer, protocol=pickle.HIGHEST_PROTOCOL)
    log.info("Cache write: marker+fingerprint done (%.2fs)",
             time.monotonic() - t0)
    # Solution: split into (problem, solver_info, layer_solutions) and
    # chunk layer_solutions one-per-pickle. Without this split, a board
    # with many layers × meshes × numpy arrays pickles as one huge C
    # call that holds the GIL for several seconds.
    t = time.monotonic()
    pickle.dump(solution.problem, writer, protocol=pickle.HIGHEST_PROTOCOL)
    log.info("Cache write: solution.problem done (%.2fs, layers=%d)",
             time.monotonic() - t,
             len(getattr(solution.problem, "layers", []) or []))
    t = time.monotonic()
    pickle.dump(solution.solver_info, writer, protocol=pickle.HIGHEST_PROTOCOL)
    log.info("Cache write: solution.solver_info done (%.2fs)",
             time.monotonic() - t)
    # The Fixes tab's load ranking; small (two floats per SINK).
    pickle.dump(dict(getattr(solution, "sensitivity", None) or {}),
                writer, protocol=pickle.HIGHEST_PROTOCOL)
    t = time.monotonic()
    n_ls = len(solution.layer_solutions)
    _dump_chunked_value(writer, solution.layer_solutions, chunk_size=1)
    log.info("Cache write: solution.layer_solutions done (%.2fs, chunks=%d)",
             time.monotonic() - t, n_ls)
    metadata = metadata_for_write(metadata)
    keys = sorted(metadata.keys())
    pickle.dump(keys, writer, protocol=pickle.HIGHEST_PROTOCOL)
    for k in keys:
        t = time.monotonic()
        v = metadata[k]
        size_hint = (len(v) if hasattr(v, "__len__") else "n/a")
        _dump_chunked_value(writer, v, copper=k == "all_copper")
        elapsed = time.monotonic() - t
        if elapsed >= 0.1:
            log.info("Cache write: metadata[%s] done (%.2fs, len=%s)",
                     k, elapsed, size_hint)
    log.info("Cache write [%s]: DONE in %.2fs", _SPLIT_CACHE_MARKER,
             time.monotonic() - t0)


def _load_split_solve_cache(
    f, marker: str = _SPLIT_CACHE_MARKER, *, current_fp: dict | None = None,
) -> dict:
    """Read a split-format solve cache. ``f`` must be positioned just
    after the ``marker`` pickle (i.e. the caller already peeked that
    marker to dispatch here). If a supplied current fingerprint differs,
    return only the embedded fingerprint so the caller can report a miss."""
    from fypa.lean_solution import LeanSolution
    fingerprint = safe_pickle.load(f)
    if current_fp is not None and fingerprint != current_fp:
        # Preserve the caller's normal mismatch diagnostics without reading
        # the potentially huge solution and metadata of a stale board.
        return {"fingerprint": fingerprint}
    problem = safe_pickle.load(f)
    solver_info = safe_pickle.load(f)
    has_sensitivity = marker != _SPLIT_CACHE_MARKER_V3
    sensitivity = safe_pickle.load(f) if has_sensitivity else {}
    layer_solutions = _load_chunked_value(f)
    solution = LeanSolution(
        problem=problem,
        layer_solutions=layer_solutions,
        solver_info=solver_info,
        sensitivity=sensitivity,
    )
    if not has_sensitivity:
        # Read like a pickle from before the field existed, so
        # _cache_predates_copper_roi re-solves it (default_factory
        # leaves no class attribute to fall back on).
        del solution.sensitivity
    keys = safe_pickle.load(f)
    metadata = {k: _load_chunked_value(f) for k in keys}
    return {
        "fingerprint": fingerprint,
        "solution": solution,
        "metadata": metadata,
    }


def _save_cached_solution(
    prjpcb_path: Path, fingerprint: dict,
    solution: _pdn_solver.Solution | LeanSolution, metadata: dict,
    pcbdoc_path: Path | None = None,
) -> bool:
    """Write the solve output + its fingerprint to the cache. Returns
    True on success, False if the write failed.

    Writes go to a sibling ``*.tmp`` file first and are atomically
    renamed into place on success - an interrupted or failed write
    therefore can never leave a truncated cache pickle behind to confuse
    the next load.
    """
    cache_path = _solve_cache_path(prjpcb_path, pcbdoc_path)
    if "experimental_cudss" in fingerprint:
        info = getattr(solution, "solver_info", {})
        if not isinstance(info, dict):
            info = getattr(info, "__dict__", {})
        if (info.get("method") not in {"cudss", "cudss-sym"}
                and info.get("cudss_skipped") not in {"small", "thermal"}):
            # Keep the latest result for explicit export and linked projects.
            # A CPU retry must not prevent the next automatic GPU attempt.
            fingerprint = dict(fingerprint, cpu_fallback=True)
    tmp_path = cache_path.with_suffix(cache_path.suffix + ".tmp")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp_path, "wb") as f:
            _dump_split_solve_cache(f, fingerprint, solution, metadata)
        os.replace(tmp_path, cache_path)
        return True
    except Exception as e:
        logging.getLogger(__name__).warning(
            "Couldn't write cache at %s (%s: %s); ignoring.",
            cache_path, type(e).__name__, e,
        )
        try:
            tmp_path.unlink()
        except OSError:
            pass
        return False


def _design_cache_stat(cache_path: Path) -> tuple[str, int, int] | None:
    try:
        st = cache_path.stat()
    except OSError:
        return None
    return (str(cache_path), st.st_size, st.st_mtime_ns)


def tag_design_cache_ref(loaded, ref: tuple[str, int, int] | None) -> None:
    """Record on ``loaded`` that the design-info cache file ``ref`` describes
    (``(path, size, mtime_ns)``) holds exactly this LoadedProject.

    A solve subprocess uses it to read the design from that file instead of
    having it pickled across (:func:`fypa.solve_subprocess._slim_job`), which
    is only sound while the file is still that file - the reader re-checks
    size and mtime - and ``loaded`` is the object as loaded / saved, which
    the GUI keeps untouched and edits only clones of. ``None`` clears it.
    """
    try:
        if ref is None:
            loaded.__dict__.pop("_design_cache_ref", None)
        else:
            loaded._design_cache_ref = ref
    except Exception:  # noqa: BLE001 - a missed tag only costs speed
        pass


def load_design_info(prj: Path, pcb: Path | None,
                     no_bridge: set[str] | None = None,
                     variant: str | None = None,
                     *, on_stage=None):
    """The :class:`LoadedProject` behind a solve: the design-info cache when
    it matches (same auto-bridge exclusions and assembly variant), else a
    full load. No Qt - the viewer runs it on a worker thread and
    ``export-z`` calls it directly.

    ``on_stage(text, done, total)`` is told what it is doing (see
    :func:`fypa.altium.loader.load_project`); it runs on the calling thread."""
    loaded = None
    if on_stage is not None:
        on_stage("Reading the saved design info", 0, 0)
    try:
        loaded = _try_load_cached_design_info(prj, None, pcbdoc_path=pcb)
    except Exception:  # noqa: BLE001 - a bad cache just means re-extract
        loaded = None
    if loaded is not None and no_bridge is not None and (
            {d.upper() for d in no_bridge}
            != set(getattr(loaded, "no_auto_bridge_applied", ()) or ())):
        loaded = None
    if loaded is not None:
        from fypa.altium.variants import variant_reload_needed
        if variant_reload_needed(loaded, variant):
            loaded = None
    if loaded is None:
        from fypa.altium.loader import load_project
        from fypa.design_source import is_board_only_path
        cache_dir = (_project_cache_dir(prj, pcb)
                     if pcb is not None and (
                         prj.suffix.lower() == ".prjpcb"
                         or is_board_only_path(prj))
                     else None)
        loaded = load_project(prj, pcbdoc_selector=pcb,
                              no_auto_bridge=no_bridge,
                              cache_dir=cache_dir, variant=variant,
                              on_stage=on_stage)
    return loaded


def _try_load_cached_design_info(
    prjpcb_path: Path, current_fp: dict | None,
    pcbdoc_path: Path | None = None,
):
    """Return the cached :class:`LoadedProject` if its embedded
    design-info fingerprint matches ``current_fp``; ``None`` otherwise.
    Silently treats unreadable / outdated / corrupt cache files as misses.

    Pass ``current_fp=None`` to skip the fingerprint comparison entirely
    and return the cached design info as-is (an absent / corrupt cache is
    still a ``None`` miss). The editor 'Solve' path uses this: a resolve
    re-solves against the design that's already loaded, so re-stat'ing the
    Altium project files to revalidate the cache would be pointless work.
    """
    cache_path = _design_info_cache_path(prjpcb_path, pcbdoc_path)
    if not cache_path.exists():
        return None
    log = logging.getLogger(__name__)
    # Reusing the design extract = unpickling this cached LoadedProject.
    # On a big board (thousands of pads, many layers) that single pickle.load
    # can run well over a minute, so time it explicitly - file size + duration give a
    # reportable number independent of the GUI's stage breakdown.
    try:
        size_mb = cache_path.stat().st_size / 1e6
        _ref_before = _design_cache_stat(cache_path)
        _t0 = time.monotonic()
        with open(cache_path, "rb") as f:
            first = safe_pickle.load(f)
            if isinstance(first, dict) and first.get("format") == _DESIGN_INFO_FORMAT:
                # Fingerprint first, LoadedProject second: a stale cache is
                # rejected after reading only the small header, instead of
                # unpickling ~190 MB (18 s on a big board) to find out.
                if (current_fp is not None
                        and first.get("fingerprint") != current_fp):
                    log.info("Design-info cache: fingerprint mismatch - "
                             "re-extracting.")
                    return None
                with paused_gc():
                    blob = {"fingerprint": first.get("fingerprint"),
                            "loaded": safe_pickle.load(f)}
            else:
                blob = first       # single-pickle file from an older build
        log.info(
            "Design-info cache: unpickled %s (%.1f MB) in %.2fs",
            cache_path.name, size_mb, time.monotonic() - _t0,
        )
    except Exception as e:
        log.warning(
            "Design-info cache at %s couldn't be read (%s); re-extracting.",
            cache_path, e,
        )
        return None
    if not isinstance(blob, dict):
        return None
    if current_fp is not None and blob.get("fingerprint") != current_fp:
        log.info("Design-info cache: fingerprint mismatch - re-extracting.")
        return None
    log.info("Design-info cache hit - reusing the design extract.")
    # Same as extract_project: drop resolvers memoized against a prior
    # ExtractedProject identity so a cache hit cannot reuse stale state.
    from fypa.altium.annotations import clear_annotation_caches
    clear_annotation_caches()
    loaded = blob.get("loaded")
    if loaded is not None:
        # Only if the file did not change under the read.
        tag_design_cache_ref(
            loaded,
            _ref_before if (_ref_before is not None
                            and _ref_before == _design_cache_stat(cache_path))
            else None)
    return loaded


def _save_cached_design_info(
    prjpcb_path: Path, fingerprint: dict, loaded,
    pcbdoc_path: Path | None = None,
) -> None:
    """Write the LoadedProject + its design-info fingerprint to the
    cache. Failures are non-fatal."""
    cache_path = _design_info_cache_path(prjpcb_path, pcbdoc_path)
    tmp = cache_path.with_name(cache_path.name + ".tmp")
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        # Header (format tag + fingerprint) then the LoadedProject, as two
        # pickles - see _try_load_cached_design_info. Written to a temp file
        # and swapped in so an interrupted write can't leave a torn cache.
        with open(tmp, "wb") as f, paused_gc():
            w = _GilYieldingWriter(f)
            pickle.dump({"format": _DESIGN_INFO_FORMAT,
                         "fingerprint": fingerprint},
                        w, protocol=pickle.HIGHEST_PROTOCOL)
            # The tag describes a cache file, so it has no business inside
            # one: drop any earlier tag before pickling.
            tag_design_cache_ref(loaded, None)
            pickle.dump(loaded, w, protocol=pickle.HIGHEST_PROTOCOL)
        os.replace(tmp, cache_path)
        tag_design_cache_ref(loaded, _design_cache_stat(cache_path))
    except Exception as e:
        logging.getLogger(__name__).warning(
            "Couldn't write design-info cache at %s (%s); ignoring.",
            cache_path, e,
        )
        try:
            tmp.unlink()
        except OSError:
            pass


_DESIGN_SAVE_LOCK = threading.Lock()


def save_cached_design_info_in_background(
    prjpcb_path: Path, loaded, *, pcbdoc_path: Path | None = None,
) -> threading.Thread:
    """Write the design-info cache on a background thread.

    The cache only speeds up the *next* load, yet pickling a big board's
    LoadedProject takes 10+ s (13 s on Mangala) - time a Solve used to make
    the user wait for with the progress dialog up. Saving after the result is
    handed over takes it off that path.

    A shallow copy is pickled, so the viewer may use (and lazily extend) the
    original meanwhile without changing the dict being pickled; its nested
    design data is shared and never mutated in place (the GUI edits clones).
    Once the file is written, the ORIGINAL is tagged with it, so a later
    solve subprocess can read the design from the cache. Saves are
    serialised: two in flight would share the temp file. Failures only log.
    """
    import copy

    # Taken HERE, on the caller's thread: copying on the save thread could
    # race the caller adding a lazily-built attribute to ``loaded.__dict__``.
    snapshot = copy.copy(loaded)

    def _save() -> None:
        with _DESIGN_SAVE_LOCK:
            try:
                fp = _design_info_fingerprint(prjpcb_path, pcbdoc_path)
                t0 = time.monotonic()
                _save_cached_design_info(prjpcb_path, fp, snapshot,
                                         pcbdoc_path=pcbdoc_path)
                ref = getattr(snapshot, "_design_cache_ref", None)
                if ref is not None:
                    tag_design_cache_ref(loaded, ref)
                logging.getLogger(__name__).info(
                    "Design-info cache saved in the background in %.2fs",
                    time.monotonic() - t0)
            except Exception as e:  # noqa: BLE001 - only speeds later loads
                logging.getLogger(__name__).warning(
                    "Couldn't write design-info cache (%s); ignoring.", e)

    # Daemon: quitting mid-write leaves only the temp file behind; the
    # atomic replace means the real cache is never torn.
    th = threading.Thread(target=_save, name="design-info-cache-save",
                          daemon=True)
    th.start()
    return th


def sanitize_metadata_for_pickle(metadata: dict | None) -> dict | None:
    """Return a metadata tree safe for :mod:`pickle`.

    The viewer attaches non-picklable ``shapely.prepared`` caches to
    polygon / primitive dicts during a session; strip those before save.
    """
    if metadata is None:
        return None

    def _scrub(obj):
        if isinstance(obj, dict):
            return {
                k: _scrub(v)
                for k, v in obj.items()
                if k not in _PREPARED_GEOM_KEYS
            }
        if isinstance(obj, list):
            return [_scrub(v) for v in obj]
        if isinstance(obj, tuple):
            return tuple(_scrub(v) for v in obj)
        return obj

    return _scrub(metadata)


_PREPARED_GEOM_KEYS = frozenset({
    "_prepared_shape_cache",
    "_prepared_shape",
    "prepared_shape",
})


@paused_gc()
def _dump_solution_pickle(stream, solution, metadata, *, sanitize=False):
    """Write a standalone solution while skipping repeated cyclic GC scans.

    Large boards create hundreds of thousands of transient pickle buffers.
    Keep normal reference counting and restore the caller's GC state even
    if the disk write fails.
    """
    data = metadata_for_write(metadata)
    if sanitize:
        data = sanitize_metadata_for_pickle(data)
    layers = data.get("all_copper") if isinstance(data, dict) else None
    dump_with_copper(stream, {"solution": solution, "metadata": data}, layers)


def save_solution_file(path: Path, solution, metadata: dict | None,
                       status=None) -> None:
    """Write a user-saved solution snapshot to ``path``.

    Format is the same dict layout the auto-cache uses (and that
    :func:`_load_solution_pickle` accepts), without the cache
    fingerprint. ``metadata`` already carries ``prjpcb_path`` and
    ``pcbdoc_path`` (set by :func:`build_solve_metadata`), so reloading
    the file later re-attaches the solution to the right project +
    board for Re-run / Reload Design.

    ``status`` (optional, a :class:`fypa.viewer.save_progress.SaveStatus`)
    is fed the byte count as the pickle is written, for the save dialog.
    The pickle goes to a temp name first so a failed write never clobbers
    an existing good file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if status is not None:
        status.begin(f"Writing solution ({path.name})…")
    with replacing(path) as f:
        out = f
        if status is not None:
            from fypa.viewer.save_progress import counting_writer
            out = counting_writer(f, status)
        _dump_solution_pickle(out, solution, metadata, sanitize=True)


def _restore_cli_setup(loaded):
    """Explicit opt-in. A partial or missing setup must not pass a design check."""
    from fypa.altium.loader import clone_loaded_for_edit
    from fypa.editor_directives import (
        apply_copper_names, apply_editor_directives, stranded_ideal_sinks,
    )
    from fypa.setup_sidecar import load_setup, match_saved

    ex = loaded.extracted
    saved = load_setup(Path(ex.prjpcb_path), Path(ex.pcbdoc_path), strict=True)
    if saved is None or saved.is_empty():
        raise ValueError("No saved FYPA DC setup found for this board.")
    items = match_saved(saved, ex, loaded.annotations.directives)
    stranded = stranded_ideal_sinks(loaded, items.applied)
    if items.held or stranded:
        raise ValueError(
            f"Saved setup needs review in FYPA. {len(items.held)} held entries, "
            f"{len(stranded)} loads without a return path.")
    logging.getLogger(__name__).info(
        "Saved setup %s. Restored %d directives, %d copper names, "
        "%d entries superseded by the schematic.",
        saved.path, len(items.applied), len(items.copper_names), len(items.superseded))
    if items.applied or items.copper_names:
        loaded = clone_loaded_for_edit(loaded)
        warnings = []
        if items.copper_names:
            warnings.extend(apply_copper_names(loaded, items.copper_names))
        if items.applied:
            warnings.extend(apply_editor_directives(loaded, items.applied))
        if warnings:
            raise ValueError("Saved setup needs review in FYPA. " + " ".join(warnings))
    return loaded


def _extract_cache_dir(prjpcb_path: Path, selector) -> Path | None:
    """The viewer's extract cache folder for this project and board, so a
    repeated solve or check reads unchanged files from the cache. ``None``
    (read without caches) for a KiCad, Allegro or Gerber design, or a board that
    cannot be resolved."""
    from fypa.design_source import is_board_only_path

    prjpcb_path = Path(prjpcb_path)
    board_only = is_board_only_path(prjpcb_path)
    if prjpcb_path.suffix.lower() != ".prjpcb" and not board_only:
        return None
    try:
        board = (prjpcb_path.resolve() if board_only
                 else _resolve_pcbdoc(prjpcb_path, str(selector) if selector else None))
    except Exception:  # noqa: BLE001 - the load reports a bad project itself
        return None
    return _project_cache_dir(prjpcb_path, Path(board))


def do_solve(args: argparse.Namespace) -> int:
    check = getattr(args, "command", None) == "check"
    if check:
        import math

        if any(not math.isfinite(x) or x < 0 for x in args.load_scale or ()):
            logging.getLogger(__name__).error("Use a nonnegative finite --load-scale.")
            return 2
        path = args.json_output
        if path is None and sys.stdout is None:
            logging.getLogger(__name__).error("Use check --output FILE.json without a console.")
            return 2
        if path is not None and (path.suffix.lower() != ".json"
                                 or path.name.lower().endswith((".fypa-setup.json", ".pdn.json"))
                                 or (args.pdn_json and path.resolve() == args.pdn_json.resolve())):
            logging.getLogger(__name__).error("Choose a separate .json report as --output.")
            return 2
    try:
        loaded = load_project(args.prjpcb, pcbdoc_selector=args.pcbdoc,
                              pdn_json=getattr(args, "pdn_json", None),
                              pdn_corner=getattr(args, "pdn_corner", "typ"),
                              variant=getattr(args, "variant", None),
                              strict_inputs=check,
                              cache_dir=_extract_cache_dir(args.prjpcb, args.pcbdoc),
                              read_cache=not getattr(args, "no_cache", False))
        if check and args.json_output is not None:
            from fypa.setup_sidecar import fallback_path
            ex = loaded.extracted
            fallback = fallback_path(Path(ex.prjpcb_path), Path(ex.pcbdoc_path))
            if args.json_output.resolve() == fallback.resolve():
                raise ValueError("Choose a report path separate from the saved setup.")
        if getattr(args, "saved_setup", False):
            loaded = _restore_cli_setup(loaded)
    except (OSError, ValueError) as exc:
        if sys.stderr is not None:
            print(exc, file=sys.stderr)
        else:
            logging.getLogger(__name__).error("%s", exc)
        return 2
    if check:
        return _check_loads(args, loaded)
    solution, metadata = _solve_loaded(loaded, args)
    # ``mesh_failed``, not the records list: a failure whose geometry was too
    # degenerate to record leaves the list empty, and testing that would pickle
    # an empty stub to args.output and exit 0 as though the board had solved.
    if metadata.get("mesh_failed"):
        return _mesh_error(metadata)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    # HIGHEST_PROTOCOL: pickle protocol 5 (Python 3.8+) gets out-of-band
    # numpy buffer support automatically for ndarray fields inside the
    # LeanSolution, which shrinks the pickle and speeds up load. Keeps
    # parity with the cache writer below.
    with open(args.output, "wb") as f:
        _dump_solution_pickle(f, solution, metadata)
    print(f"Solution saved to {args.output}")
    return 0


def _mesh_error(metadata) -> int:
    for rec in metadata.get("mesh_failures") or []:
        summary = rec.get("summary") or "Meshing failed."
        print(summary, file=sys.stderr)
    if not metadata.get("mesh_failures"):
        print("Meshing failed; the offending copper could not be "
              "localised.", file=sys.stderr)
    print(
        "Meshing failed - no result written. "
        "Open the project with `gui` to inspect the bad copper.",
        file=sys.stderr,
    )
    return 1


def _check_loads(args, loaded) -> int:
    """Each level starts from the original directives and a fresh nonlinear solve."""
    import json

    from fypa.altium.loader import scaled_current_sinks
    from fypa.report.model import report_numbers

    cases = []
    status = 0
    layers = None
    for factor in args.load_scale or [None]:
        case = loaded
        details = {}
        if factor is not None:
            try:
                case, count = scaled_current_sinks(loaded, factor)
            except ValueError as exc:
                logging.getLogger(__name__).error("%s", exc)
                return 2
            details = {"load_scale": factor, "scaled_sinks": count}
            logging.getLogger(__name__).info("Checking %d SINK currents at %.9g x", count, factor)

        # Only current values changed. Keep the same XY inputs. The solver
        # still checks all numerical stamps before reusing a factor.
        solution, metadata, layers = _solve_case(case, args, layers)
        if metadata.get("mesh_failed"):
            return _mesh_error(metadata)
        report, code = _build_cli_report(args, solution, metadata)
        cases.append({**details, **report_numbers(report)})
        status = max(status, code)
        del solution, metadata, report

    data = cases[0] if len(cases) == 1 else {"cases": cases}
    _write_check(json.dumps(data, indent=2, ensure_ascii=False), args.json_output)
    return status


def _write_check(data: str, dest: Path | None) -> None:
    """Publish only after every case has solved and rendered successfully."""
    if dest is None:
        print(data)
        return

    import tempfile
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=dest.parent, delete_on_close=False) as f:
        f.write(data + "\n")
        f.close()
        Path(f.name).replace(dest)
    logging.getLogger(__name__).info("Report written to %s", dest)


def do_show(args: argparse.Namespace) -> int:
    if not _require_pyside6("show"):
        return 2
    from fypa import altium_viewer  # PySide6 import lives inside the viewer
    solution, metadata = _load_solution_pickle(args.solution)
    return altium_viewer.main(solution, metadata=metadata) or 0


def do_gui(args: argparse.Namespace) -> int:
    """Open the viewer launcher and import ``args.prjpcb`` the same way as
    File > Open Design (progress dialog, ``_SolveWorker``, mesh-
    failure stub, caches).

    Respects the persisted "Solve automatically on Altium import" preference
    - when that is off, the design opens as a stub without meshing (same as
    File > Import). ``--no-cache`` maps to Import (Clean).

    PcbDoc selection stays non-interactive (first board, or ``--pcbdoc``) so
    Altium ``Run_FYPA.pas`` / automation never block on a picker. Mesh
    ``--mesh-angle`` / ``--mesh-size`` are applied only when passed; otherwise
    the launcher Settings-tab values are used.
    """
    if not _require_pyside6("gui"):
        return 2
    from fypa import altium_viewer

    # Always resolve silently - never open the multi-PcbDoc GUI picker.
    pcbdoc_path = _resolve_pcbdoc(
        args.prjpcb, getattr(args, "pcbdoc", None),
    )

    adaptive = getattr(args, "adaptive_regulator_gain", None)
    target: dict = {
        "prjpcb_path": args.prjpcb.resolve(),
        "pcbdoc_path": pcbdoc_path,
        "clean": bool(getattr(args, "no_cache", False)),
        # None only when neither --adaptive-regulator-gain nor its --no-
        # counterpart was passed; the launcher then uses the persisted
        # Settings-tab preference (same as File > Import).
        "adaptive_regulator_gain": adaptive,
        "pdn_json": getattr(args, "pdn_json", None),
        "pdn_corner": getattr(args, "pdn_corner", "typ"),
        # None = follow Altium; "" = --no-variant; else --variant NAME.
        "variant": getattr(args, "variant", None),
    }
    # Only override Settings-tab mesh values when the user passed the flags.
    if getattr(args, "quality", None) is not None:
        target["quality"] = args.quality
    if getattr(args, "mesh_angle", None) is not None:
        target["mesh_min_angle_deg"] = float(args.mesh_angle)
    if getattr(args, "mesh_size", None) is not None:
        target["mesh_max_size_mm"] = float(args.mesh_size)
    if getattr(args, "micro_scale", False):
        target["micro_scale"] = True
    if getattr(args, "electrothermal", False):
        target["electrothermal"] = True
    if getattr(args, "thermal_local", False):
        target["thermal_spreading"] = False
    if getattr(args, "heat_transfer_w_per_m2k", None) is not None:
        target["heat_transfer_w_per_m2k"] = float(args.heat_transfer_w_per_m2k)
    # Explicit solve inputs take precedence over a load-only preference.
    target["force_solve"] = getattr(args, "backend", None) is not None or any(
        target.get(key) is not None for key in (
            "quality", "mesh_min_angle_deg", "mesh_max_size_mm", "adaptive_regulator_gain",
            "micro_scale", "electrothermal", "thermal_spreading", "heat_transfer_w_per_m2k",
        ))
    return altium_viewer.main(None, altium_import_target=target) or 0


def do_gerber_gui(args: argparse.Namespace) -> int:
    """Open the viewer's empty launcher, then immediately trigger the
    Gerber-import flow against ``args.input`` (either a folder of
    Gerbers or a previously-saved ``.fypa`` with ``source_kind=gerber``).

    The actual file-picker + dialog flow lives in the viewer module so
    this subcommand is a thin pre-arrangement around
    :func:`fypa.altium_viewer.main`.
    """
    if not _require_pyside6("gerber-gui"):
        return 2
    from fypa import altium_viewer
    return altium_viewer.main(
        None,
        gerber_import_target=args.input,
    ) or 0


def do_paraview(args: argparse.Namespace) -> int:
    try:
        import lxml.etree  # noqa: F401 - ensure the export dep is present
    except ImportError as e:
        print(f"`paraview` needs the `lxml` package: {e}", file=sys.stderr)
        return 2
    # Export from the lean numeric solution: it carries the flat per-vertex
    # coordinates, per-triangle indices and potentials the VTU writer needs
    # (the half-edge Mesh the old pdnsolver.paraview exporter walked is no
    # longer built by the solver). ``lean_ify=True`` normalises both current
    # lean pickles and legacy padne pickles to that form. This is the same
    # writer File > Export > ParaView uses, so CLI and GUI output match.
    from fypa.altium_geometry import solve_copper_conductivity
    from fypa.paraview_export import export_lean_solution
    solution, metadata = _load_solution_pickle(args.solution, lean_ify=True)
    _warn_if_draft(((metadata or {}).get("mesher_config") or {}).get("quality"))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    n_files = export_lean_solution(
        solution, args.output_dir,
        copper_conductivity=solve_copper_conductivity(metadata),
        metadata=metadata)
    print(f"ParaView export complete: {n_files} file(s) in {args.output_dir}")
    return 0


def do_report(args: argparse.Namespace) -> int:
    json_only = args.output is None
    if json_only and not args.json:
        print("Give a report file to write, or --json to print the numbers.",
              file=sys.stderr)
        return 2
    if json_only and args.format:
        print("--format needs a report file to write.", file=sys.stderr)
        return 2
    solution, metadata = _load_solution_pickle(args.solution, lean_ify=True)
    if metadata is None:
        print("This solution pickle carries no metadata (a very old run); "
              "re-solve it to generate a report.", file=sys.stderr)
        return 2
    from fypa.report import report_to_json, write_report

    report, status = _build_cli_report(args, solution, metadata)
    _warn_if_draft(report.solve_quality)
    if json_only:
        print(report_to_json(report))
    else:
        written = write_report(report, args.output, args.format,
                               json_sidecar=args.json)
        print(f"{report.verdict()[1]}. Report written to "
              + ", ".join(str(p) for p in written))
    return status


def _build_cli_report(args: argparse.Namespace, solution, metadata):
    from fypa.report import ReportSettings, build_report
    from fypa.report.model import FAIL, WARN

    json_only = args.output is None
    settings = ReportSettings(
        via_limit_a=args.via_limit, margin_warn_pct=args.margin_warn_pct,
        drop_budget_pct=args.drop_budget_pct, j_limit_a_per_mm2=args.j_limit,
        detail=args.detail, author=args.author, revision=args.revision)
    report = build_report(
        solution, metadata, settings,
        decoupling_note="Capacitor and impedance analysis runs in the viewer "
                        "(Reports > Generate Report…), not from the command "
                        "line.",
        render_figures=not json_only, topology=not json_only)
    severity, _, _ = report.verdict()
    failed = ((args.fail_on == "fail" and severity == FAIL)
              or (args.fail_on == "warn" and severity in (FAIL, WARN)))
    return report, int(failed)


def _export_z_solution(source: Path, pcbdoc: str | None):
    """``(solution pickle, .fypa project or None)`` for ``export-z``'s
    source: a pickle as given; a ``.fypa`` project's solve; or a design's
    last solve in FYPA's cache (the one the viewer writes and reuses)."""
    from fypa.project_file import ProjectFile

    if not source.exists():
        raise FileNotFoundError(f"Not found: {source}")
    suffix = source.suffix.lower()
    if suffix == ".pkl":
        return source, None
    if suffix == ".fypa":
        proj = ProjectFile.load(source)
        if proj.solve_pickle and Path(proj.solve_pickle).exists():
            return Path(proj.solve_pickle), proj
        if proj.prjpcb_path:
            cand = _recover_solve_path(
                Path(proj.prjpcb_path),
                Path(proj.pcbdoc_path) if proj.pcbdoc_path else None)
            if cand.exists():
                return cand, proj
        raise FileNotFoundError(
            f"{source.name} points to no solve that is still on disk - "
            "open it in FYPA and solve, then export again.")
    if suffix == ".kicad_pro":
        source = source.with_suffix(".kicad_pcb")
    cand = _recover_solve_path(source, _resolve_pcbdoc(source, pcbdoc))
    if not cand.exists():
        raise FileNotFoundError(
            f"No solve of {source.name} in FYPA's cache - solve it in FYPA "
            "(or `FYPA.py gui`) first, or pass a solution pickle.")
    return cand, None


def do_export_z(args: argparse.Namespace) -> int:
    """Run the Impedance tab's AC analysis for one rail with no window and
    write its impedance matrix and port map."""
    if not _require_pyside6("export-z"):
        return 2
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication

    from fypa.acpdn.exports import write_touchstone_z
    from fypa.project_file import ProjectFile
    from fypa.viewer.headless_ac import HeadlessAc

    try:
        sol_path, fypa_project = _export_z_solution(args.source, args.pcbdoc)
    except (FileNotFoundError, ValueError, RuntimeError) as e:
        print(str(e), file=sys.stderr)
        return 2
    solution, metadata = _load_solution_pickle(sol_path, lean_ify=True)
    if fypa_project is not None:
        warning = fypa_project.recovered_solve_warning(sol_path, metadata)
        if warning:
            print(f"Warning: {warning}", file=sys.stderr)
    if metadata is None:
        print("This solution pickle carries no metadata (a very old run); "
              "re-solve it first.", file=sys.stderr)
        return 2
    if metadata.get("source_kind") == "gerber":
        print("Impedance analysis needs component data, which a Gerber "
              "import doesn't carry.", file=sys.stderr)
        return 2
    if args.project:
        project = ProjectFile.load(args.project)
    else:
        project = fypa_project or ProjectFile()
    prj = metadata.get("prjpcb_path")
    if not prj or not Path(prj).exists():
        print(f"The design this solve was made from isn't at {prj!r}.",
              file=sys.stderr)
        return 2
    pcb = Path(metadata["pcbdoc_path"]) if metadata.get("pcbdoc_path") else None
    _app = QApplication.instance() or QApplication([])
    no_bridge = set(project.no_auto_bridge or ()) or None
    loaded = load_design_info(Path(prj), pcb, no_bridge, project.variant)
    ac = HeadlessAc(solution, metadata, loaded, project)
    rails = ac.rails()
    if not args.rail or args.rail not in rails:
        if args.rail:
            print(f"No rail {args.rail!r}.", file=sys.stderr)
        print(_shown("Rails: " + (", ".join(rails) or "none")))
        return 0 if not args.rail else 2
    try:
        result = ac.analyse_rail(args.rail, args.level, args.case)
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 2
    if not result.curves:
        print(f"{args.rail}: nothing to export (no probes).", file=sys.stderr)
        return 1
    n = len(result.curves)
    ext = f".s{n}p"
    output = args.output or Path(
        f"{re.sub(r'[^A-Za-z0-9_.+-]', '_', args.rail)}-impedance{ext}")
    if output.suffix.lower() != ext:
        # Touchstone v1 readers take the port count from the extension.
        print(f"  note: {n} port(s), so the file is written as {ext}")
        output = output.with_suffix(ext)
    board_only = getattr(args, "board_only", False)
    ref = getattr(args, "reference_plane", None) or ("pad" if board_only else "selected")
    csv_path = getattr(args, "bank_currents", None)
    try:
        if csv_path:
            from fypa.acpdn.exports import bank_currents_csv, ports_json_path
            from fypa.atomic_write import write_text
            if ref != "selected" or board_only:
                raise ValueError("Bank currents require the selected joint references.")
            if csv_path.resolve() in (output.resolve(), ports_json_path(output).resolve()):
                raise ValueError("Choose a separate path for the bank-current CSV.")
            csv_text = bank_currents_csv(result, args.excite_port - 1)
        ts, ports = write_touchstone_z(result, output, reference_plane=ref,
                                       board_only=board_only)
        if csv_path:
            csv_path.parent.mkdir(parents=True, exist_ok=True)
            write_text(csv_path, csv_text)
            print(_shown(f"Wrote {csv_path}"))
    except (ValueError, OSError) as e:
        print(str(e), file=sys.stderr)
        return 2
    print(_shown(
        f"{args.rail} ({result.level}, {result.case_name}): {n} port(s) "
        f"- {', '.join(cv.probe.name or cv.probe.label for cv in result.curves)}"))
    print(f"Wrote {ts} and {ports}")
    for note in result.notes:
        print(_shown(f"  note: {note}"))
    return 0


def _write_console(text: str, stream=None) -> None:
    """Write ``text`` to a console that may not have every character the
    tables use (Ω, µ, ², °): those it cannot show come out as ``?``
    instead of stopping the run."""
    stream = sys.stdout if stream is None else stream
    if stream is None:          # windowed exe: no console
        return
    try:
        stream.write(text)
    except UnicodeEncodeError:
        enc = getattr(stream, "encoding", None) or "ascii"
        stream.write(text.encode(enc, "replace").decode(enc))
    stream.flush()


def do_validate(args: argparse.Namespace) -> int:
    """Run :mod:`fypa.validation`'s cases and print the tables, so a user
    with only the executable can reproduce docs/validation.md."""
    from fypa.validation import report as validation_report

    out = getattr(args, "md_output", None)
    if out is None and sys.stdout is None:
        logging.getLogger(__name__).error(
            "Use validate --output FILE.md without a console.")
        return 2
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if reconfigure is not None:
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (OSError, ValueError):
            pass

    t0 = time.monotonic()
    _write_console("Solving the validation cases (about half a minute)...\n")
    # Pass SUITES explicitly: collect()'s default was bound when the module
    # was imported.
    groups = validation_report.collect(validation_report.SUITES)
    failures = validation_report.failures(groups)
    not_run = validation_report.not_run(validation_report.SUITES)
    rows = [row for group_rows in groups.values()
            for _label, coarse, fine, _mesh in group_rows
            for row in (coarse, fine) if row is not None]
    checked = sum(1 for row in rows if row.asserted)
    summary = (f"{checked} checks, {len(failures)} outside their pass mark "
               f"({len(rows) - checked} figures shown without a pass mark; "
               f"{time.monotonic() - t0:.0f} s).")
    # Last, so a short count is never read as a full one.
    summary += "".join(f"\nNOT RUN: {line}." for line in not_run)
    text = (f"# FYPA {display_version()} against known answers\n\n"
            "Each case is solved at FYPA's default mesh and at a fine one. "
            "See docs/validation.md for what each reference is.\n"
            + validation_report.markdown(groups) + "\n"
            + "".join(f"OUTSIDE ITS PASS MARK: {line}\n" for line in failures)
            + summary + "\n")
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        write_text(out, text)
        _write_console(summary + f"\nTables written to {out}\n")
    else:
        _write_console(text)
    return 1 if failures else 0


_DISPATCH = {
    "extract": do_extract,
    "geometry": do_geometry,
    "annotations": do_annotations,
    "load": do_load,
    "solve": do_solve,
    "check": do_solve,
    "show": do_show,
    "gui": do_gui,
    "gerber-gui": do_gerber_gui,
    "paraview": do_paraview,
    "report": do_report,
    "export-z": do_export_z,
    "validate": do_validate,
}


def main(argv: list[str] | None = None) -> int:
    _force_utf8_console()
    parser = _build_parser()
    if argv is None and len(sys.argv) == 1:
        # No arguments - open the empty viewer launcher so the user can
        # pick a .PrjPcb (or .pkl) from the File menu.
        _setup_logging(False)
        if not _require_pyside6("gui"):
            return 2
        from fypa import altium_viewer
        return altium_viewer.main(None) or 0
    args = parser.parse_args(argv)
    if (getattr(args, "quality", None) in ("draft", "accurate")
            and (args.mesh_angle is not None or args.mesh_size is not None)):
        parser.error("Use --quality standard for manual --mesh-size or --mesh-angle values.")
    _setup_logging(args.debug)
    # A KiCad design is keyed by its board everywhere (caches, recents, the
    # .fypa), so a picked .kicad_pro becomes the .kicad_pcb beside it.
    prj = getattr(args, "prjpcb", None)
    if isinstance(prj, Path) and prj.suffix.lower() == ".kicad_pro":
        args.prjpcb = prj.with_suffix(".kicad_pcb")
    if isinstance(prj, Path):
        _warn_if_board_only(args)
    dispatch = _DISPATCH[args.command]
    self_check = getattr(args, "self_check", None)
    if self_check is not None:
        # Scoped to this invocation, like --backend below.
        from fypa import selfcheck
        selfcheck.set_mode(self_check)
        try:
            return _dispatch_backend(dispatch, args)
        finally:
            selfcheck.set_mode(None)
    return _dispatch_backend(dispatch, args)


def _dispatch_backend(dispatch, args: argparse.Namespace) -> int:
    if getattr(args, "backend", None) is None:
        return dispatch(args)

    # The importer, Qt workers and solver must agree on both the backend
    # and its cache file. Scope this process setting to the CLI invocation.
    previous = os.environ.get("FYPA_CUDSS")
    os.environ["FYPA_CUDSS"] = "1" if args.backend == "cuda" else "0"
    try:
        return dispatch(args)
    finally:
        if previous is None:
            os.environ.pop("FYPA_CUDSS", None)
        else:
            os.environ["FYPA_CUDSS"] = previous
        if args.backend == "cuda" and previous != "1":
            _pdn_solver._drop_gpu_cache()


def _warn_if_board_only(args: argparse.Namespace) -> None:
    """A lone .PcbDoc on the command line: say what that leaves out (the GUI
    asks; the command line never blocks, so it logs) and name the project
    beside it when there is one. A KiCad board with no .kicad_sch beside it
    gets its own, shorter warning."""
    from fypa.design_source import (BOARD_ONLY_MISSING, BOARD_ONLY_STILL_READ,
                                    KICAD_NO_SCHEMATIC_MISSING,
                                    KICAD_NO_SCHEMATIC_STILL_READ,
                                    find_owning_project, is_board_only_path,
                                    is_kicad_without_schematic,
                                    kicad_schematic_path)
    log = logging.getLogger(__name__)
    if is_kicad_without_schematic(args.prjpcb):
        sch = kicad_schematic_path(args.prjpcb).name
        lines = [f"No schematic: {sch} is not beside {args.prjpcb.name}, so "
                 "the board is read on its own.", "  Not available:"]
        lines += [f"    - {head}: {body}"
                  for head, body in KICAD_NO_SCHEMATIC_MISSING]
        lines.append(f"  {KICAD_NO_SCHEMATIC_STILL_READ}")
        log.warning("\n".join(lines))
        return
    if not is_board_only_path(args.prjpcb):
        return
    if getattr(args, "pcbdoc", None):
        log.warning("--pcbdoc is ignored: %s is the board itself.",
                    args.prjpcb.name)
        args.pcbdoc = None
    owner = find_owning_project(args.prjpcb)
    lines = [f"Board only: {args.prjpcb.name} is loaded without its .PrjPcb, so "
             "it has no schematic."]
    if owner is not None:
        lines.append(f"  It belongs to {owner} - pass that instead to read the "
                     "schematic PDN parameters and variants.")
    lines.append("  Not available:")
    lines += [f"    - {head}: {body}" for head, body in BOARD_ONLY_MISSING]
    lines.append(f"  {BOARD_ONLY_STILL_READ}")
    log.warning("\n".join(lines))


if __name__ == "__main__":
    # Required on Windows when this script is frozen with PyInstaller.
    # pdnsolver runs the mesher in a ProcessPoolExecutor; on Windows the
    # workers re-launch the same .exe under the 'spawn' start method, and
    # without freeze_support() each child would re-enter main() instead
    # of the worker bootstrap - infinite-loop GUI spawn. No-op in dev
    # (uses Python interpreter directly), no-op on POSIX.
    import multiprocessing
    os.environ["PYTHONSAFEPATH"] = "1"      # see FYPA.py
    multiprocessing.freeze_support()
    sys.exit(main())

"""Data model for the design report.

Everything a renderer needs is on :class:`Report`; the HTML and PDF renderers
only format it, and :func:`report_to_json` dumps it (minus the figures) so two
board revisions can be compared or a CI job can fail on a regression.

Units are SI throughout (V, A, W, Ω, mm); renderers pick display prefixes.
"""
from __future__ import annotations

import dataclasses
import json
import math
from dataclasses import dataclass, field

from fypa.selfcheck import SelfCheck

# Severity, most severe first. UNCHECKED is not a pass: it marks a result that
# was computed but had no limit to be compared against.
FAIL = "FAIL"
WARN = "WARN"
UNCHECKED = "UNCHECKED"
PASS = "PASS"
SEVERITY_ORDER = (FAIL, WARN, UNCHECKED, PASS)

# Report sections, in the order each rail presents them. The key is what the
# export dialog and ``ReportSettings.sections`` use.
SECTIONS: tuple[tuple[str, str], ...] = (
    ("findings", "Findings"),
    ("power_path", "Power path"),
    ("dc", "DC voltage at loads"),
    ("heatmaps", "Heatmaps"),
    ("layers", "Copper by layer"),
    ("vias", "Vias"),
    ("series", "Series elements & regulators"),
    ("decoupling", "Decoupling & PDN impedance"),
    ("thermal", "Thermal"),
)

# How much of each rail to print. "failing": rails with a FAIL or WARN in
# full, the rest as a one-paragraph summary; "all": every rail in full;
# "summary": the executive summary and appendix only.
DETAIL_LEVELS: tuple[tuple[str, str], ...] = (
    ("failing", "Full detail for rails with issues, passing rails condensed"),
    ("all", "Full detail for every rail"),
    ("summary", "Executive summary only"),
)

# The report's peak current density is the mean over the hottest this much of
# a layer's copper (mm²), not the highest triangle: see
# ``fypa.report.collect.peak_density``. 0.05 mm² is about the area of a
# 0.25 mm drilled hole, or a patch 0.22 mm square.
PEAK_AREA_MM2 = 0.05
# The same in words, for the report's labels and notes.
PEAK_J_BASIS = (f"the mean over the hottest {PEAK_AREA_MM2:g} mm² of a "
                "layer's copper")


@dataclass
class ReportSettings:
    """User choices and pass/fail limits. Persisted per project under
    ``viewer_settings["report"]``."""
    via_limit_a: float = 1.0
    # A sink that meets PDN_MIN_V by less than this share of the rail's
    # nominal voltage is a warning.
    margin_warn_pct: float = 1.0
    # Optional: the most drop, as a share of nominal, any load may see.
    drop_budget_pct: float | None = None
    # Optional: current-density limit for copper (A per mm² of cross-section).
    j_limit_a_per_mm2: float | None = None
    detail: str = "failing"
    sections: list[str] = field(
        default_factory=lambda: [k for k, _ in SECTIONS])
    include_appendix: bool = True
    include_topology: bool = True
    author: str = ""
    revision: str = ""
    top_vias: int = 5
    include_scenarios: bool = False

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> ReportSettings:
        out = cls()
        for f in dataclasses.fields(cls):
            if data and f.name in data:
                setattr(out, f.name, data[f.name])
        valid = {k for k, _ in SECTIONS}
        out.sections = [s for s in (out.sections or []) if s in valid]
        if out.detail not in {k for k, _ in DETAIL_LEVELS}:
            out.detail = "failing"
        return out


@dataclass
class Finding:
    severity: str
    title: str
    detail: str = ""
    rail: str | None = None
    # Short phrase for the summary banner ("below minimum voltage").
    short: str = ""
    code: str = ""


@dataclass
class LoadResult:
    """A load on a rail: a SINK, or a regulator drawing its input."""
    label: str
    kind: str                     # "sink" | "regulator input"
    net: str
    pin_count: int
    current_a: float | None
    v_load: float | None          # worst P pin minus worst N pin (a size
                                  # on a negative rail: RailReport.polarity)
    drop_v: float | None          # setpoint - v_load
    return_drop_v: float | None   # share of drop_v lost in the return path
    min_v: float | None
    margin_v: float | None
    status: str                   # PASS | FAIL | WARN | UNCHECKED
    worst_pin: str = ""
    worst_layer: str = ""
    worst_xy: tuple[float, float] | None = None
    # What ``min_v`` / ``max_v`` are, for the findings: a sink's PDN_MIN_V /
    # PDN_MAX_V, or a regulator's input limits (``min_basis`` says how the
    # minimum was arrived at: "3.3 V output + 300 mV dropout").
    min_name: str = "PDN_MIN_V"
    max_name: str = "PDN_MAX_V"
    min_basis: str = ""
    max_v: float | None = None
    # Worst case, from the range of the rail's supply (fypa.worst_case).
    # ``v_low``: the supply at its minimum - set only when the supply gave a
    # range below nominal. ``v_high``: the rail lightly loaded with the supply
    # at its maximum - set when there is a ``max_v`` to compare with or a
    # range above nominal.
    v_low: float | None = None
    margin_low_v: float | None = None    # v_low - min_v
    v_high: float | None = None
    margin_high_v: float | None = None   # max_v - v_high
    regulator_type: str = ""             # regulator inputs: "LDO" / "SMPS"
    # "SINK:U5" / "REGULATOR:U6#1": the directive's role and its label, before
    # ``label`` gains the regulator's "→ rail". The Topology tab's voltage
    # gauges find their load by it.
    key: str = ""

    @property
    def limiting_margin_v(self) -> float | None:
        """The smallest margin to any limit, worst case included; ``None``
        when the load has no limit."""
        low = self.margin_low_v if self.margin_low_v is not None \
            else self.margin_v
        both = [m for m in (low, self.margin_high_v) if m is not None]
        return min(both) if both else None


@dataclass
class LayerResult:
    layer: str
    nets: list[str]
    copper: str                   # "1 oz"
    drop_across_v: float          # max V - min V on this layer's rail copper
    peak_j_a_per_mm2: float       # mean over the hottest PEAK_AREA_MM2
    peak_j_xy: tuple[float, float] | None   # a triangle in that area
    loss_w: float
    share: float                  # of the rail's total copper loss
    checked_peak_j_a_per_mm2: float | None = None


@dataclass
class ViaResult:
    x_mm: float
    y_mm: float
    net: str
    span: str
    drill_mm: float | None
    fill: str
    current_a: float
    delta_v: float
    power_w: float
    over_limit: bool


@dataclass
class SeriesResult:
    designator: str
    kind: str
    resistance_ohm: float
    nets: str
    current_a: float | None
    delta_v: float | None
    loss_w: float | None


@dataclass
class RegulatorResult:
    designator: str
    kind: str                     # "LDO" / "SMPS (buck)" / "Regulator"
    input_rail: str | None
    output_rail: str | None
    v_out_set: float
    v_in: float | None            # measured across IN_P / IN_N
    i_out: float | None
    i_in: float | None            # estimated: gain * i_out + Iq
    loss_w: float | None
    gain: float | None


@dataclass
class DecouplingResult:
    """PDN impedance and capacitor summary for one rail.

    ``analysed`` False means the analysis never ran for this rail; ``reason``
    says why. The figure is a PNG of |Z(f)| against the target.
    """
    analysed: bool
    reason: str = ""
    # True when the capacitor analysis ran but found nothing usable for this
    # rail - worth an UNCHECKED finding. False when it never ran at all.
    flag_missing: bool = False
    target_ohm: float | None = None
    f_max_hz: float | None = None
    meets_target: bool | None = None
    worst_z_ohm: float | None = None
    worst_f_hz: float | None = None
    reached_hz: float | None = None
    n_caps: int = 0
    n_modelled: int = 0
    n_under_1nh: int = 0
    parallel_l_nh: float | None = None
    tier_note: str = ""
    flagged: list[tuple[str, str, float | None]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    # Appendix rows: designator, C (F), package, L best (nH), flags.
    cap_rows: list[dict] = field(default_factory=list)
    z_png: bytes | None = None
    probe_results: list[dict] = field(default_factory=list)


@dataclass
class RailReport:
    name: str
    kind: str                     # "supply" | "return"
    members: list[str]
    nominal_v: float | None
    source_label: str             # "U4 (SMPS buck, from 5V0)"
    load_a: float | None
    # The supply's range when it gave one (PDN_V_TOL / PDN_V_MIN / _MAX).
    source_min_v: float | None = None
    source_max_v: float | None = None
    loads: list[LoadResult] = field(default_factory=list)
    lowest_v: float | None = None
    worst_drop_v: float | None = None
    worst_drop_pct: float | None = None
    min_margin_v: float | None = None
    ground_rise_v: float | None = None   # return rails only
    layers: list[LayerResult] = field(default_factory=list)
    loss_w: float | None = None
    peak_j_a_per_mm2: float | None = None
    worst_point: tuple[str, float, float] | None = None  # layer, x, y
    vias_total: int = 0
    vias: list[ViaResult] = field(default_factory=list)   # top N by current
    vias_over: int = 0
    max_via_a: float | None = None
    series: list[SeriesResult] = field(default_factory=list)
    regulators: list[RegulatorResult] = field(default_factory=list)
    decoupling: DecouplingResult | None = None
    thermal_note: str = ""
    max_temp_rise_c: float | None = None
    findings: list[Finding] = field(default_factory=list)
    status: str = PASS
    # PNGs keyed "power_path", "drop_map", "j_map"; captions alongside.
    figures: dict[str, bytes] = field(default_factory=dict)
    captions: dict[str, str] = field(default_factory=dict)
    # Full appendix listing: every load pin.
    pin_rows: list[dict] = field(default_factory=list)
    peak_j_note: str = ""
    # Why figures are missing, when they could not be drawn.
    figures_note: str = ""
    # -1 on a negative rail (an inverting converter's -15 V). Its voltage
    # fields - ``nominal_v``, ``lowest_v``, the source range and every load's
    # ``v_load`` / ``v_low`` / ``v_high`` - then hold *sizes* (distance from
    # 0 V), like its loads' limits, so every check reads the same on either
    # sign. Show one with :meth:`signed`. Drops and margins are distances on
    # both, and ``load_a`` / ``current_a`` are sizes too.
    polarity: int = 1

    def signed(self, v: float | None) -> float | None:
        """A voltage field as the real (signed) voltage, for display."""
        return None if v is None else self.polarity * v

    def signed_range(self, lo: float | None, hi: float | None
                     ) -> tuple[float | None, float | None]:
        """A size range (``lo`` <= ``hi``) as real voltages, low end first:
        14.5-15.5 on a negative rail is -15.5 to -14.5."""
        a, b = self.signed(lo), self.signed(hi)
        return (b, a) if self.polarity < 0 else (a, b)

    @property
    def worst_word(self) -> str:
        """What the worst load or pin is: the lowest, or on a negative rail
        the one nearest 0 V."""
        return "lowest" if self.polarity > 0 else "nearest 0 V"

    @property
    def anchor(self) -> str:
        return "rail-" + "".join(
            c if c.isalnum() else "-" for c in self.name).strip("-").lower()

    def count(self, severity: str) -> int:
        return sum(1 for f in self.findings if f.severity == severity)


@dataclass
class Report:
    project_name: str
    prjpcb_path: str
    pcbdoc_path: str
    generated: str                # ISO local time, minutes
    fypa_version: str
    settings: ReportSettings
    rails: list[RailReport]
    design_findings: list[Finding]
    solve_stale: bool = False
    source_kind: str = "altium"   # "altium" | "kicad" | "allegro" | "gerber"
    analyses: str = ""            # "DC IR drop, via current, …"
    # Appendix
    setup_rows: list[tuple[str, str]] = field(default_factory=list)
    stackup_rows: list[dict] = field(default_factory=list)
    messages: list[tuple[str, str]] = field(default_factory=list)  # level, text
    topology_svg: str | None = None
    topology_png: bytes | None = None
    solve_quality: str = ""
    quality_note: str = ""
    # Conservation checks on the solve itself (fypa.selfcheck): current and
    # power balance, clamped triangles. ``None`` on a report built without
    # one; its ``status`` is "not checked" for a solve saved without it.
    self_check: SelfCheck | None = None
    # Independent from the base-design checks and verdict. This includes
    # the reference row first and never contains mesh or project paths.
    scenarios: list[dict] = field(default_factory=list)

    @property
    def all_findings(self) -> list[Finding]:
        out = list(self.design_findings)
        for r in self.rails:
            out.extend(r.findings)
        order = {s: i for i, s in enumerate(SEVERITY_ORDER)}
        return sorted(out, key=lambda f: order.get(f.severity, 9))

    def count(self, severity: str) -> int:
        return sum(1 for f in self.all_findings if f.severity == severity)

    def verdict(self) -> tuple[str, str, str]:
        """``(severity, headline, explanation)`` for the summary banner."""
        n = len(self.rails)
        failed = [r for r in self.rails if r.status == FAIL]
        warned = [r for r in self.rails if r.status == WARN]
        design_fail = [f for f in self.design_findings if f.severity == FAIL]
        unchecked = self.count(UNCHECKED)
        rails_word = "rail" if n == 1 else "rails"
        if failed or design_fail:
            if failed:
                head = f"{len(failed)} of {n} {rails_word} failed"
            else:
                head = (f"{len(design_fail)} design check"
                        f"{'s' if len(design_fail) != 1 else ''} failed")
            parts = []
            for r in failed[:3]:
                shorts = _unique(f.short or f.title for f in r.findings
                                 if f.severity == FAIL)
                parts.append(f"{r.name}: {', '.join(shorts)}.")
            if len(failed) > 3:
                parts.append(f"And {len(failed) - 3} more rails.")
            for f in design_fail[:2]:
                parts.append(f"{f.short or f.title}.")
            return FAIL, head, " ".join(parts)
        if warned or self.count(WARN):
            head = (f"{n} of {n} {rails_word} passed, "
                    f"{len(warned)} with warnings" if warned
                    else f"All {n} {rails_word} passed, with design warnings")
            shorts = _unique(f.short or f.title for f in self.all_findings
                             if f.severity == WARN)
            return WARN, head, "Warnings: " + "; ".join(shorts[:4]) + "."
        if unchecked:
            return (UNCHECKED,
                    f"{n} {rails_word} assessed, {unchecked} result"
                    f"{'s' if unchecked != 1 else ''} not checked against a "
                    "limit",
                    "Nothing failed, but some results had no limit to be "
                    "checked against. See the grey items below.")
        return PASS, f"All {n} {rails_word} passed", \
            "Every checked result is within its limit."


def _unique(items) -> list[str]:
    seen: list[str] = []
    for it in items:
        if it and it not in seen:
            seen.append(it)
    return seen


def worst_severity(severities) -> str:
    order = {s: i for i, s in enumerate(SEVERITY_ORDER)}
    best = PASS
    for s in severities:
        if order.get(s, 9) < order[best]:
            best = s
    return best


def report_numbers(report: Report) -> dict:
    """JSON-safe numbers and checks without figures or topology graphics."""
    def strip(obj):
        if isinstance(obj, bytes):
            return None
        if isinstance(obj, float) and not math.isfinite(obj):
            return None
        if isinstance(obj, dict):
            return {k: strip(v) for k, v in obj.items()
                    if k not in ("figures", "z_png", "topology_svg",
                                 "topology_png")}
        if isinstance(obj, (list, tuple)):
            return [strip(v) for v in obj]
        return obj

    data = strip(dataclasses.asdict(report))
    sev, head, why = report.verdict()
    data["verdict"] = {"severity": sev, "headline": head, "explanation": why}
    # What every ``peak_j_a_per_mm2`` below is: the mean over the hottest
    # this many mm² of a layer's copper. A file without this key was written
    # when the peak was the 99.9th percentile of a layer's triangles.
    data["peak_j_area_mm2"] = PEAK_AREA_MM2
    data["format_version"] = 1
    return data


def report_to_json(report: Report) -> str:
    """The report's numbers as JSON, without figures or the topology SVG."""
    return json.dumps(report_numbers(report), indent=2, ensure_ascii=False)


def design_rows(r: Report) -> list[tuple[str, str]]:
    """The report header's design rows: the project, the board when it is a
    separate file (an Altium PcbDoc; a KiCad or Allegro board, or a PcbDoc imported
    without its project, *is* the project path) and, for a design not read
    from an Altium project, where it came from."""
    rows = [("Project", r.prjpcb_path or r.project_name)]
    if r.pcbdoc_path and r.pcbdoc_path != r.prjpcb_path:
        rows.append(("PCB", r.pcbdoc_path))
    source = {"kicad": "KiCad", "allegro": "Allegro",
              "gerber": "Gerber files"}.get(r.source_kind)
    from fypa.design_source import is_board_only_path
    if not source and is_board_only_path(r.prjpcb_path):
        source = ("Altium PcbDoc without its project (no schematic PDN "
                  "parameters or variants)")
    if source:
        rows.append(("Source", source))
    if r.solve_quality:
        rows.append(("Solve quality", f"{r.solve_quality.title()}. {r.quality_note}"))
    affected = [rail.name for rail in r.rails if rail.peak_j_note]
    if affected:
        names = ", ".join(affected[:3])
        if len(affected) > 3:
            names += f" and {len(affected) - 3} more"
        rows.append(("Peak current density",
                     f"Roundoff may inflate the peak on {names}. "
                     "See the copper layer results for details."))
    return rows

"""Heat for FYTA: a solved run's part powers and copper heat as a ``.fyheat``.

FYTA (the FEM Ψ-parameter Thermal Analyser) reads this file with *File >
Import FYPA Results…*. Neither tool imports the other's code, so the format
below is the whole contract; FYTA's developer guide carries the same text.

A ``.fyheat`` is a zip holding ``manifest.json`` (always), ``parts.csv``
(each part's power as supply rails, the way FYTA's Import Part Data reads a
row-per-rail sheet) and ``copper.npz`` (the I²R heat of every solved copper
triangle and via). See ``docs/developer-guide.md``, "Heat for FYTA".

The part figures come through the report's own lookups
(:func:`fypa.report.collect.report_context`), so a regulator's loss here is
the one in the PDF report. No Qt: the viewer's dialog and the tests share it.
"""
from __future__ import annotations

import csv
import datetime as _dt
import hashlib
import io
import json
import math
import re
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from fypa.atomic_write import replacing

FORMAT = "fyheat"
VERSION = 1
SUFFIX = ".fyheat"
FILE_FILTER = "FYTA heat files (*.fyheat)"
COLUMNS = ("Designator", "Rail", "Voltage (V)", "Current (A)", "Output",
           "Power (W)", "Kind", "Note")

KIND_LOAD = "load"
KIND_REGULATOR = "regulator"
KIND_SERIES = "series"
KIND_DIODE = "diode"

# Board documents whose bytes identify the design. A Gerber set has no one
# file, so its hash is null and FYTA falls back to the outline's bounds.
_HASHED_SUFFIXES = (".pcbdoc", ".kicad_pcb", ".brd")


@dataclass
class PartRow:
    """One row of ``parts.csv``: a rail row (rail, voltage, current) or a
    total row (power only)."""
    designator: str
    kind: str
    rail: str = ""
    voltage_v: float | None = None
    current_a: float | None = None
    output: bool = False
    power_w: float | None = None
    note: str = ""

    @property
    def watts(self) -> float:
        """What the row adds to its part: a total, or the rail's V x I
        (negative for a rail the part feeds)."""
        if self.power_w is not None:
            return self.power_w
        p = (self.voltage_v or 0.0) * (self.current_a or 0.0)
        return -p if self.output else p


@dataclass
class CopperHeat:
    """Heat in the copper, by index into the manifest's ``layers``."""
    #: Layer index -> (corners float32 (M, 3, 2) mm, watts float32 (M,)).
    layers: dict[int, tuple[np.ndarray, np.ndarray]] = field(default_factory=dict)
    via_xy: np.ndarray = field(default_factory=lambda: np.zeros((0, 2), np.float32))
    via_layers: np.ndarray = field(default_factory=lambda: np.zeros((0, 2), np.int32))
    via_w: np.ndarray = field(default_factory=lambda: np.zeros(0, np.float32))

    @property
    def planes_w(self) -> float:
        return float(sum(float(np.sum(w, dtype=np.float64)) for _xy, w in self.layers.values()))

    @property
    def vias_w(self) -> float:
        return float(np.sum(self.via_w, dtype=np.float64))

    @property
    def n_triangles(self) -> int:
        return sum(len(w) for _xy, w in self.layers.values())


@dataclass
class HeatExport:
    """Everything one ``.fyheat`` can hold, before the user picks what to
    write."""
    design_name: str
    design_sha256: str | None
    board_bounds_mm: list[float] | None
    run: str
    rails: list[str]
    copper_temperature_c: float | None
    layers: list[dict]
    parts: list[PartRow]
    copper: CopperHeat | None
    supplies_w: float | None
    producer: str = "FYPA"
    #: Parts left out, with why (no solved voltage, an unsolved output ...).
    skipped: list[str] = field(default_factory=list)

    @property
    def parts_w(self) -> float:
        return float(sum(r.watts for r in self.parts))

    @property
    def designators(self) -> list[str]:
        return sorted({r.designator for r in self.parts})

    def manifest(self, *, parts: bool, copper: bool) -> dict:
        has_copper = copper and self.copper is not None
        return {
            "format": FORMAT,
            "version": VERSION,
            "producer": self.producer,
            "created": _dt.datetime.now(_dt.UTC).isoformat(timespec="seconds")
            .replace("+00:00", "Z"),
            "design": {"name": self.design_name, "sha256": self.design_sha256},
            "board_bounds_mm": self.board_bounds_mm,
            "run": self.run,
            "rails": list(self.rails),
            "copper_temperature_c": self.copper_temperature_c,
            "layers": [dict(la) for la in self.layers],
            "contents": {"parts": bool(parts), "copper": bool(has_copper)},
            "totals_w": {
                "supplies": _finite(self.supplies_w),
                "parts": _finite(self.parts_w) if self.parts else None,
                "copper": (_finite(self.copper.planes_w)
                           if self.copper is not None else None),
                "vias": (_finite(self.copper.vias_w)
                         if self.copper is not None else None),
            },
        }

    def write(self, path: str | Path, *, parts: bool = True, copper: bool = True) -> Path:
        """Write the ``.fyheat`` with what is ticked; atomically, so a failed
        write never leaves half a file where FYTA would read it."""
        if not parts and not (copper and self.copper is not None):
            raise ValueError("Nothing to write: tick part power or copper heating.")
        path = Path(path)
        with replacing(path) as f, zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json",
                        json.dumps(self.manifest(parts=parts, copper=copper), indent=2))
            if parts:
                zf.writestr("parts.csv", parts_csv(self.parts))
            if copper and self.copper is not None:
                # Already compressed: store it rather than deflate it twice.
                zf.writestr("copper.npz", copper_npz(self.copper),
                            compress_type=zipfile.ZIP_STORED)
        return path


def _finite(x: float | None) -> float | None:
    return float(x) if x is not None and math.isfinite(x) else None


def _num(x: float | None) -> str:
    return "" if x is None else f"{x:.9g}"


def _name(text: str) -> str:
    """A name from the design, with ' in front if a spreadsheet would run it.
    Names such as +3V3 are left alone: FYTA matches them with its board."""
    if text[:1] in ("=", "@") or (text[:1] in ("+", "-") and re.search(r"[(|!]", text)):
        return "'" + text
    return text


def parts_csv(rows: Iterable[PartRow]) -> str:
    out = io.StringIO()
    w = csv.writer(out, lineterminator="\n")
    w.writerow(COLUMNS)
    for r in rows:
        w.writerow([_name(r.designator), _name(r.rail), _num(r.voltage_v), _num(r.current_a),
                    "yes" if r.output else "", _num(r.power_w), r.kind, _name(r.note)])
    return out.getvalue()


def copper_npz(heat: CopperHeat) -> bytes:
    arrays: dict[str, np.ndarray] = {}
    for k in sorted(heat.layers):
        xy, w = heat.layers[k]
        arrays[f"layer{k}_tri_xy"] = np.asarray(xy, dtype=np.float32).reshape(-1, 3, 2)
        arrays[f"layer{k}_tri_w"] = np.asarray(w, dtype=np.float32).ravel()
    arrays["via_xy"] = np.asarray(heat.via_xy, dtype=np.float32).reshape(-1, 2)
    arrays["via_layers"] = np.asarray(heat.via_layers, dtype=np.int32).reshape(-1, 2)
    arrays["via_w"] = np.asarray(heat.via_w, dtype=np.float32).ravel()
    buf = io.BytesIO()
    # numpy's stub types **kwds as allow_pickle's bool; the names are arrays.
    np.savez_compressed(buf, **arrays)  # ty: ignore[invalid-argument-type]
    return buf.getvalue()


# --- the design ---------------------------------------------------------------------

def manifest_layers(metadata: dict) -> list[dict]:
    """Every copper layer, top to bottom, by the importers' layer id."""
    return [{"id": int(row["layer_id"]), "name": str(row.get("name") or "")}
            for row in metadata.get("stackup", []) or []
            if row.get("layer_id") is not None]


def design_identity(metadata: dict) -> tuple[str, str | None]:
    """``(file name, sha256)`` of the board document the run read."""
    raw = str(metadata.get("pcbdoc_path") or metadata.get("prjpcb_path") or "")
    p = Path(raw) if raw else None
    if p is None:
        return str(metadata.get("project_name") or ""), None
    if p.suffix.lower() not in _HASHED_SUFFIXES or not p.is_file():
        return p.name, None
    h = hashlib.sha256()
    try:
        with p.open("rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return p.name, None
    return p.name, h.hexdigest()


def board_bounds(metadata: dict) -> list[float] | None:
    pts = metadata.get("board_outline") or []
    if len(pts) < 3:
        return None
    a = np.asarray(pts, dtype=np.float64).reshape(-1, 2)
    return [float(a[:, 0].min()), float(a[:, 1].min()),
            float(a[:, 0].max()), float(a[:, 1].max())]


def copper_temperature(metadata: dict) -> float | None:
    """The temperature the copper's resistance was set for; None when the
    electro-thermal loop gave each triangle its own."""
    if (metadata.get("thermal_config") or {}).get("enabled"):
        return None
    t = (metadata.get("physics_constants") or {}).get("temperature_c")
    try:
        return float(t) if t is not None else None
    except (TypeError, ValueError):
        return None


def run_label(metadata: dict) -> str:
    name = str(metadata.get("project_name") or "design")
    variant = metadata.get("variant")
    if isinstance(variant, dict):
        v = str(variant.get("name") or variant.get("label") or "")
        # Altium's "[No Variations]" is the base design: no variant to name.
        if v and not v.startswith("["):
            name += f" ({v})"
    return name


# --- part power ------------------------------------------------------------------------

def _mean(vals: list[float]) -> float | None:
    return sum(vals) / len(vals) if vals else None


def _main_net(d: dict, term: str) -> str:
    """The net most of a terminal's pins are on (a rail row names one net)."""
    counts: dict[str, int] = {}
    for pin in ((d.get("terminals") or {}).get(term) or {}).get("pins", []):
        net = pin.get("net")
        if net:
            counts[net] = counts.get(net, 0) + 1
    if not counts:
        return ""
    return max(sorted(counts), key=lambda n: counts[n])


def _owners(d: dict, term: str, fallback: str) -> list[tuple[str, float]]:
    """The parts *term*'s pads belong to and each one's share of them,
    ``[(fallback, 1.0)]`` when the pads do not say."""
    pins = ((d.get("terminals") or {}).get(term) or {}).get("pins") or []
    count: dict[str, int] = {}
    for pin in pins:
        comp = str(pin.get("component") or "").strip()
        if comp:
            count[comp] = count.get(comp, 0) + 1
    total = sum(count.values())
    if not total:
        return [(fallback, 1.0)]
    return [(c, n / total) for c, n in count.items()]


def _float(x) -> float | None:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _designator(d: dict) -> str:
    return str(d.get("designator") or d.get("label") or "?")


def part_rows(ctx) -> tuple[list[PartRow], float | None, list[str]]:
    """``(rows, supplies_w, skipped)`` from the report's context.

    Loads (SINK) give a rail row each; a regulator an input row and an
    output row, so FYTA books its loss (input minus output power, as the
    report does); a series part or diode a total row (V x I across it). A
    switch-path FET or freewheel diode of an external-FET regulator gets no
    row of its own: its loss is already inside the regulator's, which the
    stated efficiency sets, and the row's note names it."""
    rows: list[PartRow] = []
    series: list[PartRow] = []
    skipped: list[str] = []
    supplies = 0.0
    supplies_known = True
    src_count: dict[str, int] = {}
    for d in ctx.directives:
        if d.get("role") == "SOURCE":
            rail = ctx.rail_of(d, "P")
            if rail:
                src_count[rail] = src_count.get(rail, 0) + 1

    def ret_v(di: int, d: dict, n_term: str, p_term: str) -> float:
        n = _mean(ctx.volts(di, n_term))
        if n is not None:
            return n
        rail = ctx.rail_of(d, p_term)
        sources = ctx.sources_of(rail) if rail else []
        if not sources:
            return 0.0
        s_di, s, _v = max(sources, key=lambda s: s[2])
        return ctx.source_return_v(s_di, s)

    for di, d in enumerate(ctx.directives):
        role = d.get("role")
        des = _designator(d)
        if role == "SOURCE":
            v_p = _mean(ctx.volts(di, "P"))
            rail = ctx.rail_of(d, "P")
            load = ctx.rail_load(rail) if rail else None
            if v_p is None or load is None:
                supplies_known = supplies_known and load == 0.0
                continue
            v = v_p - (_mean(ctx.volts(di, "N")) or 0.0)
            # Sources sharing a rail are taken to share its load evenly.
            supplies += abs(v) * load / max(src_count.get(rail or "", 1), 1)
        elif role == "SINK":
            current = _float(d.get("value"))
            v_p = _mean(ctx.volts(di, "P"))
            if not current:
                continue
            if v_p is None:
                skipped.append(f"{des}: its supply rail was not solved")
                continue
            v = v_p - ret_v(di, d, "N", "P")
            # The heat is where the current is drawn: the part whose pads the
            # load is on. A driver's load (a laser, an LED) carries the
            # driver's designator in the directive, yet dissipates in itself.
            for owner, share in _owners(d, "P", des):
                rows.append(PartRow(owner, KIND_LOAD, rail=_main_net(d, "P"),
                                    voltage_v=abs(v), current_a=abs(current) * share))
        elif role == "REGULATOR":
            # The report's regulator loss (fypa.report.collect), row by row.
            v_in_p = _mean(ctx.volts(di, "IN_P"))
            v_in_n = _mean(ctx.volts(di, "IN_N"))
            v_out_p = _mean(ctx.volts(di, "OUT_P"))
            v_out_n = _mean(ctx.volts(di, "OUT_N"))
            out_rail = ctx.rail_of(d, "OUT_P")
            i_out = ctx.rail_load(out_rail) if out_rail else None
            i_in = ctx.regulator_input_current(d)
            if v_in_p is None or v_out_p is None or i_in is None or i_out is None:
                skipped.append(f"{des}: its input or output rail was not solved")
                continue
            v_in = v_in_p - (v_in_n if v_in_n is not None else 0.0)
            v_out = v_out_p - (v_out_n or 0.0)
            legs = [str(leg.get("designator")) for leg in d.get("switch_path_legs") or []
                    if leg.get("designator")]
            note = (f"loss includes {', '.join(sorted(set(legs)))}" if legs else "")
            if i_in:
                rows.append(PartRow(des, KIND_REGULATOR, rail=_main_net(d, "IN_P"),
                                    voltage_v=abs(v_in), current_a=abs(i_in), note=note))
            if i_out:
                rows.append(PartRow(des, KIND_REGULATOR, rail=_main_net(d, "OUT_P"),
                                    voltage_v=abs(v_out), current_a=abs(i_out),
                                    output=True, note=note))
        elif role == "RESISTOR":
            if d.get("is_open"):
                continue
            r = _float(d.get("value"))
            v_p = _mean(ctx.volts(di, "P"))
            v_n = _mean(ctx.volts(di, "N"))
            if not r or v_p is None or v_n is None:
                continue
            dv = v_p - v_n
            vf = _float(d.get("forward_v"))
            if vf:
                # A conducting diode: I = (V - Vf) / R (the loader's stamp).
                i = max(abs(dv) - vf, 0.0) / r
                kind = KIND_DIODE
            else:
                i = abs(dv) / r
                kind = KIND_SERIES
            if i <= 0.0:
                continue
            series.append(PartRow(des, kind, rail=_main_net(d, "P"),
                                  voltage_v=abs(dv), current_a=i))

    with_rails = {r.designator for r in rows}
    totals: dict[str, PartRow] = {}
    for s in series:
        if s.designator in with_rails:
            # Keep the part rails-only: its series loss as a rail across it.
            s.note = "series loss across the part"
            rows.append(s)
            continue
        # One total row per part: a resistor network's or a multi-element
        # part's elements added up (FYTA reads a part's total from one row).
        t = totals.get(s.designator)
        if t is None:
            totals[s.designator] = PartRow(s.designator, s.kind, power_w=s.watts)
        else:
            t.power_w = (t.power_w or 0.0) + s.watts
    # After the series rows, so a part's elements on one net are one row too.
    _merge_rails(rows)
    rows.extend(totals.values())
    rows.sort(key=lambda r: (_natural(r.designator), r.output, r.rail))
    return rows, (supplies if supplies_known else None), skipped


def _merge_rails(rows: list[PartRow]) -> None:
    """One row per part, rail and direction: a multi-channel regulator's
    channels on one input rail become one row, its voltage the power-weighted
    one, so V x I still gives their total."""
    merged: dict[tuple[str, str, bool], PartRow] = {}
    out: list[PartRow] = []
    for r in rows:
        key = (r.designator, r.rail, r.output)
        old = merged.get(key)
        if old is None:
            merged[key] = r
            out.append(r)
            continue
        p = old.watts * (-1 if old.output else 1) + r.watts * (-1 if r.output else 1)
        old.current_a = (old.current_a or 0.0) + (r.current_a or 0.0)
        old.voltage_v = p / old.current_a if old.current_a else old.voltage_v
        if r.note and r.note not in old.note:
            old.note = "; ".join(n for n in (old.note, r.note) if n)
    rows[:] = out


def _natural(text: str) -> tuple:
    return tuple(int(t) if t.isdigit() else t.upper()
                 for t in re.split(r"(\d+)", text or ""))


# --- copper heat ------------------------------------------------------------------------

def copper_heat(solution, metadata: dict, layers: list[dict],
                via_rows: list[dict] | None = None) -> CopperHeat:
    """The solved I²R heat: each copper triangle's power density x area, all
    nets on a layer together, and each via's hop losses."""
    from fypa.solution_sampling import SolutionSampler, compute_via_rows, split_composite_name

    index_of = {la["id"]: k for k, la in enumerate(layers)}
    name_to_id = {la["name"]: la["id"] for la in layers}
    xy_parts: dict[int, list[np.ndarray]] = {}
    w_parts: dict[int, list[np.ndarray]] = {}
    for layer, ls in zip(solution.problem.layers, solution.layer_solutions):
        phys, _net = split_composite_name(str(getattr(layer, "name", "")))
        lid = name_to_id.get(phys, getattr(layer, "layer_id", None))
        k = index_of.get(lid) if lid is not None else None
        if k is None:
            continue
        for xys, tris, pd in zip(ls.vertex_xys, ls.triangles, ls.power_densities):
            if pd is None:
                continue
            xys = np.asarray(xys, dtype=np.float64)
            tris = np.asarray(tris)
            if tris.size == 0 or xys.shape[0] == 0:
                continue
            corners = xys[tris]
            area = 0.5 * np.abs(
                (corners[:, 1, 0] - corners[:, 0, 0]) * (corners[:, 2, 1] - corners[:, 0, 1])
                - (corners[:, 2, 0] - corners[:, 0, 0]) * (corners[:, 1, 1] - corners[:, 0, 1]))
            pd = np.asarray(pd, dtype=np.float64).ravel()
            if pd.shape[0] != area.shape[0]:
                continue
            w = pd * area
            # A triangle with no heat adds nothing in FYTA: leave it out.
            keep = np.isfinite(w) & (w > 0.0)
            if not keep.any():
                continue
            xy_parts.setdefault(k, []).append(corners[keep].astype(np.float32))
            w_parts.setdefault(k, []).append(w[keep].astype(np.float32))
    heat = CopperHeat()
    for k in xy_parts:
        heat.layers[k] = (np.concatenate(xy_parts[k]), np.concatenate(w_parts[k]))

    if via_rows is None:
        via_rows = compute_via_rows(SolutionSampler(solution, metadata))
    vxy, vlay, vw = [], [], []
    for row in via_rows:
        lids = row.get("layer_ids") or []
        p = _float(row.get("power"))
        if len(lids) < 2 or not p or p <= 0.0:
            continue
        a, b = index_of.get(int(lids[0])), index_of.get(int(lids[-1]))
        if a is None or b is None:
            continue
        vxy.append((float(row.get("x_mm", 0.0)), float(row.get("y_mm", 0.0))))
        vlay.append((min(a, b), max(a, b)))
        vw.append(p)
    if vw:
        heat.via_xy = np.asarray(vxy, dtype=np.float32)
        heat.via_layers = np.asarray(vlay, dtype=np.int32)
        heat.via_w = np.asarray(vw, dtype=np.float32)
    return heat


# --- the whole export --------------------------------------------------------------------

def build_export(solution, metadata: dict, *, via_rows: list[dict] | None = None,
                 producer: str | None = None) -> HeatExport:
    """Work out everything a ``.fyheat`` can hold for one solved run."""
    from fypa.report.collect import report_context

    metadata = metadata or {}
    ctx = report_context(solution, metadata)
    rows, supplies, skipped = part_rows(ctx)
    layers = manifest_layers(metadata)
    solved = set(metadata.get("solved_nets") or metadata.get("active_nets") or [])
    rails = sorted(rail for rail, members in ctx.rail_to_members.items()
                   if not solved or set(members) & solved)
    has_mesh = not getattr(solution, "solver_info", {}).get("stub")
    heat = copper_heat(solution, metadata, layers, via_rows) if has_mesh else None
    name, sha = design_identity(metadata)
    if producer is None:
        try:
            from fypa.cli import display_version
            producer = f"FYPA {display_version()}"
        except Exception:
            producer = "FYPA"
    return HeatExport(
        design_name=name, design_sha256=sha, board_bounds_mm=board_bounds(metadata),
        run=run_label(metadata), rails=rails,
        copper_temperature_c=copper_temperature(metadata), layers=layers,
        parts=rows, copper=heat, supplies_w=supplies, producer=producer, skipped=skipped)


__all__ = ["COLUMNS", "FILE_FILTER", "FORMAT", "SUFFIX", "VERSION", "CopperHeat",
           "HeatExport", "PartRow", "build_export", "copper_heat", "copper_npz",
           "part_rows", "parts_csv"]

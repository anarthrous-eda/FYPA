"""The Impedance tab's results: the |Z| plot at each level, its hover
highlight, the map, modes, capacitors and noise views, and the
exports. Part of :class:`fypa.viewer.tabs.impedance._ImpedanceTabMixin`."""
from __future__ import annotations

import logging
import math
from typing import NamedTuple

import matplotlib
import matplotlib.colors
import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QFileDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QTableWidgetItem,
)

from fypa.safe_paths import file_name
from fypa.viewer.plain_text import plain
from fypa.viewer.tabs.impedance_ports import probe_label
from fypa.viewer.theme import _T
from fypa.viewer.widgets import (
    _esc,
    _make_floating_tooltip,
    _move_tooltip_to_cursor,
    _qt_widget_alive,
)

log = logging.getLogger(__name__)

# Capacitor traces beyond this many carry no legend label. A rail with dozens
# of decoupling caps otherwise produces a legend taller than the axes, hiding
# the |Z| trace and the anti-resonance markers the tab exists to show; the
# unlabelled traces stay identifiable by colour and the hover tooltip.
_IMP_MAX_LEGEND_BRANCHES = 8

_LEVELS = (("lumped", "Lumped - instant, no position"),
           ("quasi", "Quasi-static - below resonances"),
           ("plane", "Plane solve - resonances and maps"))
_ACCURACY = (("speed", "Speed"), ("balanced", "Balanced"),
             ("accuracy", "Accuracy"))



class _ImpBranch(NamedTuple):
    """One capacitor's |Z| trace, plus everything the hover hit-test needs.

    ``log_f`` / ``log_z`` are precomputed per replot: the hit-test runs on
    every mouse-move, and recomputing ``log10`` over the whole sweep there made
    each event O(branches x samples) on the GUI thread. ``color`` is kept so
    the highlight can be undone without re-deriving the palette.
    """

    line: object
    designator: str
    freqs: object
    z: object
    log_f: object
    log_z: object
    color: str


def _branch_colors(n: int) -> list[str]:
    """Distinct colours for the per-capacitor traces (tab20 reads on both
    themes)."""
    cmap = matplotlib.colormaps["tab20"]
    return [matplotlib.colors.to_hex(cmap(i % cmap.N)) for i in range(n)]


def _probe_colors(n: int) -> list[str]:
    cmap = matplotlib.colormaps["tab10"]
    return [matplotlib.colors.to_hex(cmap(i % cmap.N)) for i in range(n)]


class _ImpedanceViewsMixin:
    """Plots and result views of the Impedance tab."""

    def _impedance_empty_reason(self) -> str:
        rows = getattr(self, "_caps_rows_cache", None)
        if rows is None:
            return ("Open the Capacitors tab to analyse this design, then "
                    "come back to plot its impedance.")
        if not rows:
            return (getattr(self, "_caps_empty_reason", "")
                    or "No decoupling capacitors were found on this design.")
        focus = self._global_focus_rail()
        if focus is not None:
            return (f"{focus} has no included decoupling capacitor.\n"
                    "Tick Use on the Capacitors tab to include one, or exit "
                    "Global Focus to plot another rail.")
        return (f"All {len(rows)} detected capacitor(s) are excluded from the "
                f"analysis.\nTick Use on the Capacitors tab to include one.")

    def _ensure_imp_branch_tooltip(self) -> QLabel:
        label = getattr(self, "_imp_branch_tooltip", None)
        if label is not None and _qt_widget_alive(label):
            return label
        label = _make_floating_tooltip(
            self._imp_canvas, font_size="8pt", padding="3px 6px")
        self._imp_branch_tooltip = label
        return label

    def _hide_imp_branch_tooltip(self) -> None:
        label = getattr(self, "_imp_branch_tooltip", None)
        if label is not None and _qt_widget_alive(label):
            label.hide()

    def _reset_imp_branch_highlight(self) -> None:
        for entry in self._imp_branch_artists:
            entry.line.set_linewidth(0.9)
            entry.line.set_alpha(0.55)
            entry.line.set_color(entry.color)
            entry.line.set_zorder(2)
        self._imp_branch_highlighted = None
        self._hide_imp_branch_tooltip()

    def _pick_impedance_branch(self, event):
        if (event.inaxes is not self._imp_axes
                or event.xdata is None or event.ydata is None
                or not self._imp_branch_artists):
            return None
        try:
            ex = math.log10(event.xdata)
            ey = math.log10(event.ydata)
        except ValueError:
            return None
        best = None
        best_d2 = float("inf")
        for entry in self._imp_branch_artists:
            hit, info = entry.line.contains(event)
            if not hit:
                continue
            for i in info.get("ind", ()):
                if not 0 <= i < len(entry.log_f):
                    continue
                d2 = ((entry.log_f[i] - ex) ** 2
                      + (entry.log_z[i] - ey) ** 2)
                if d2 < best_d2:
                    best_d2 = d2
                    best = entry
        return best

    def _highlight_impedance_branch(self, entry, event) -> None:
        restyle = self._imp_branch_highlighted is not entry.line
        if restyle:
            self._reset_imp_branch_highlight()
            entry.line.set_linewidth(2.4)
            entry.line.set_alpha(1.0)
            entry.line.set_zorder(6)
            self._imp_branch_highlighted = entry.line

        idx = int(np.argmin(np.abs(entry.log_f - math.log10(event.xdata))))
        label = self._ensure_imp_branch_tooltip()
        label.setText(
            plain(f"{entry.designator}  |Z|={entry.z[idx] * 1e3:.3g} mΩ @ "
            f"{entry.freqs[idx] / 1e6:.3g} MHz"))
        label.adjustSize()
        _move_tooltip_to_cursor(label)
        label.show()
        label.raise_()
        if restyle:
            self._imp_canvas.draw_idle()

    def _on_imp_branch_leave(self, _event=None) -> None:
        if self._imp_branch_highlighted is not None:
            self._reset_imp_branch_highlight()
            self._imp_canvas.draw_idle()
        else:
            self._hide_imp_branch_tooltip()

    def _on_imp_branch_hover(self, event) -> None:
        if not getattr(self, "imp_show_branches", None):
            return
        if not self.imp_show_branches.isChecked():
            if self._imp_branch_highlighted is not None:
                self._reset_imp_branch_highlight()
                self._imp_canvas.draw_idle()
            return
        entry = self._pick_impedance_branch(event)
        if entry is None:
            if self._imp_branch_highlighted is not None:
                self._reset_imp_branch_highlight()
                self._imp_canvas.draw_idle()
            return
        self._highlight_impedance_branch(entry, event)

    # --- plotting -----------------------------------------------------------------

    def _replot_impedance(self, *_args, from_run: bool = False) -> None:
        """Redraw for the selected rail and level."""
        if getattr(self, "_imp_axes", None) is None:
            return
        rail = self.imp_rail_combo.currentText()
        ax = self._imp_axes
        ax.clear()
        self._imp_branch_artists = []
        self._imp_branch_highlighted = None
        self._hide_imp_branch_tooltip()
        t = _T()

        if not rail:
            self._imp_result = self._imp_lumped = None
            self._redraw_imp_secondary()
            ax.set_axis_off()
            self._style_impedance_axes(ax)
            ax.text(0.5, 0.5, self._impedance_empty_reason(),
                    ha="center", va="center", transform=ax.transAxes,
                    color=t["fg"], fontsize=9, wrap=True)
            self.imp_summary_label.setText("")
            self.imp_ztarget_label.setText("-")
            self.imp_plane_label.setText("-")
            self._imp_canvas.draw_idle()
            return

        level = (self.imp_level_combo.currentData()
                 if getattr(self, "imp_level_combo", None) is not None
                 else "lumped") or "lumped"
        res = self._imp_result
        if level != "lumped" and (
                res is None or res.rail != rail
                or getattr(self, "_imp_result_level", None) != level):
            self._draw_imp_needs_run(ax, rail, level)
            self._redraw_imp_secondary()
            return
        if level == "lumped" or res is None:
            self._replot_impedance_lumped(rail)
        else:
            self._replot_impedance_distributed(rail, res)
        self._redraw_imp_secondary()

    def _draw_imp_needs_run(self, ax, rail: str, level: str) -> None:
        t = _T()
        ax.set_axis_off()
        self._style_impedance_axes(ax)
        name = dict(_LEVELS).get(level, level).split(" - ")[0]
        ax.text(0.5, 0.5,
                f"{name}: press Run plane model to mesh and solve the plane "
                f"pair for {rail}.\nThe result is cached - cases and model "
                "edits then update at once.",
                ha="center", va="center", transform=ax.transAxes,
                color=t["fg"], fontsize=9, wrap=True)
        self.imp_summary_label.setText("")
        self._imp_canvas.draw_idle()

    def _replot_impedance_lumped(self, rail: str) -> None:
        ax = self._imp_axes
        t = _T()
        try:
            self._imp_lumped = self._imp_lumped_result(rail)
        except Exception:  # noqa: BLE001 - the classic plot still shows
            log.debug("lumped engine result failed", exc_info=True)
            self._imp_lumped = None
        result = self._compute_rail_impedance(rail, lumped=self._imp_lumped)
        self.imp_ztarget_label.setText(
            plain("-" if not math.isfinite(result.target.z_target_ohm)
            else f"{result.target.z_target_ohm * 1e3:.4g} mΩ"))
        self.imp_plane_label.setText(plain(self._rail_plane_capacitance_f(rail)[1]))

        freqs = result.freqs_hz
        unlabelled_branches = 0
        if self.imp_show_branches.isChecked():
            from fypa.caploop.impedance import branch_impedance
            omega = 2.0 * math.pi * freqs
            log_f = np.log10(freqs)
            colors = _branch_colors(len(result.branches))
            for i, branch in enumerate(result.branches):
                z_branch = np.abs(branch_impedance(branch, omega))
                labelled = i < _IMP_MAX_LEGEND_BRANCHES
                (line,) = ax.loglog(
                    freqs, z_branch, lw=0.9, alpha=0.55, color=colors[i],
                    label=branch.designator if labelled else "_nolegend_",
                    zorder=2)
                line.set_picker(8)
                self._imp_branch_artists.append(_ImpBranch(
                    line, branch.designator, freqs, z_branch,
                    log_f, np.log10(z_branch), colors[i]))
            unlabelled_branches = max(
                0, len(result.branches) - _IMP_MAX_LEGEND_BRANCHES)

        lumped = getattr(self, "_imp_lumped", None)
        # With a package at any port, the solved self curves can differ
        # even though the board itself has just one node.
        if lumped and any(cv.probe.package_r_ohm or cv.probe.package_l_h
                          or cv.probe.package_c_f or not cv.probe.auto
                          for cv in lumped.curves):
            self._replot_impedance_distributed(rail, lumped)
            return
        ax.loglog(freqs, result.z_mag, lw=1.8, color=t["accent"],
                  label=f"|Z| - {rail}", zorder=3)
        if self.imp_open_loop_check.isChecked() and lumped is not None \
                and lumped.curves:
            zo = lumped.open_loop.get(lumped.curves[0].probe.id)
            if zo is not None:
                ax.loglog(freqs, np.abs(zo), lw=1.0, ls=":",
                          color=t["fg_muted"], label="without the VRM",
                          zorder=2)
        self._shade_assumed_vrm(ax, rail, freqs)
        self._draw_compare_lumped(ax, rail, freqs)
        if lumped is not None:
            self._draw_tolerance(ax, lumped)
            self._draw_imp_transfer(ax, lumped)

        z_t = result.target.z_target_ohm
        if math.isfinite(z_t):
            f_max = result.target.f_max_hz
            ax.hlines(z_t, freqs[0], f_max, colors=t["err"], linestyles="--",
                      lw=1.4, zorder=4,
                      label=f"Z_target {z_t * 1e3:.3g} mΩ to "
                            f"{f_max / 1e6:.3g} MHz")
            ax.axvline(f_max, color=t["err"], ls=":", lw=1.0, alpha=0.6)

        peaks = [a for a in result.antiresonances
                 if a.freq_hz <= result.target.f_max_hz]
        for peak in sorted(peaks, key=lambda a: -a.z_ohm)[:3]:
            ax.plot([peak.freq_hz], [peak.z_ohm], "v", ms=7, zorder=5,
                    color=t["err"] if peak.exceeds_target else t["warn_fg"])
            ax.annotate(f"{peak.freq_hz / 1e6:.3g} MHz\n"
                        f"{peak.z_ohm * 1e3:.3g} mΩ",
                        (peak.freq_hz, peak.z_ohm),
                        textcoords="offset points", xytext=(6, 6),
                        fontsize=7, color=t["fg"])

        ax.set_xlabel("Frequency (Hz)")
        ax.set_ylabel("|Z| (Ω)")
        ax.set_title(f"PDN impedance - {rail} (lumped, shared board node)", fontsize=9)
        ax.set_xlim(freqs[0], freqs[-1])
        ax.grid(True, which="both", alpha=0.25)
        legend_ncol = 1
        if self.imp_show_branches.isChecked() and len(result.branches) > 5:
            legend_ncol = 2
        # The target entry last: the legend reads trace, overlays, mask.
        handles, labels = ax.get_legend_handles_labels()
        order = sorted(range(len(labels)),
                       key=lambda i: labels[i].startswith("Z_target"))
        ax.legend([handles[i] for i in order], [labels[i] for i in order],
                  loc="upper left", fontsize=8, ncol=legend_ncol)
        self._style_impedance_axes(ax)
        self._imp_canvas.draw_idle()
        summary = self._impedance_summary_html(result)
        if unlabelled_branches:
            summary += (
                f"<br><span style='color:{t['fg_muted']};'>Legend names the "
                f"first {_IMP_MAX_LEGEND_BRANCHES} capacitors; "
                f"{unlabelled_branches} more are drawn unlabelled - hover any "
                f"trace to identify it.</span>"
            )
        summary += self._imp_level_note("lumped")
        self.imp_summary_label.setText(summary)

    def _draw_compare_lumped(self, ax, rail: str, freqs) -> None:
        """Overlay the compared cases (lumped)."""
        setup = self._ac_setup()
        if not setup.compare_cases:
            return
        colors = _probe_colors(len(setup.compare_cases) + 2)[2:]
        base = getattr(self, "_imp_lumped", None)
        if base is None:
            return
        for k, cid in enumerate(setup.compare_cases):
            c = setup.case(cid)
            if c is None or cid == setup.active_case:
                continue
            try:
                res = self._imp_lumped_analyse(rail, c)
            except Exception:  # noqa: BLE001
                log.debug("compare case failed", exc_info=True)
                continue
            if res.curves:
                ax.loglog(res.freqs_hz, np.abs(res.curves[0].z), lw=1.2,
                          ls="--", color=colors[k % len(colors)],
                          label=f"case {c.name} at {probe_label(res.curves[0].probe)}",
                          zorder=3)

    def _draw_tolerance(self, ax, res) -> None:
        tol = getattr(res, "tolerance", None)
        if tol is None or not self._ac_setup().show_tolerance:
            return
        f, lo, hi = tol
        name = probe_label(res.curves[0].probe) if res.curves else ""
        ax.fill_between(f, lo, hi, color=_T()["accent"], alpha=0.15,
                        zorder=1, label=f"tolerance envelope {name}".strip())

    def _shade_assumed_vrm(self, ax, rail: str, freqs) -> None:
        from fypa.acpdn.rail import check_from
        t = _T()
        v = self._imp_rail_ac(rail).vrm
        lo = check_from(v)
        if lo > freqs[0]:
            ax.axvspan(freqs[0], min(lo, freqs[-1]), color=t["warn_fg"],
                       alpha=0.08, zorder=0,
                       label=("not judged: assumed VRM" if v.kind != "open"
                              else "not judged: below loop bandwidth"))

    def _imp_level_note(self, level: str) -> str:
        t = _T()
        txt = {
            "lumped": "Lumped model: one shared board node, no probe via inductance. "
                      "Choose Quasi-static or Plane solve to include the layout.",
            "quasi": "Quasi-static: static plane inductance and "
                     "capacitance between every port; no plane resonances.",
            "plane": "Plane solve: lossy plane-pair cavity with its "
                     "resonant modes.",
        }[level]
        return f"<br><span style='color:{t['fg_muted']};'>{txt}</span>"

    def _draw_imp_transfer(self, ax, res) -> None:
        if not self.imp_transfer_check.isChecked() or not res.curves or res.transfer is None:
            return
        src, dst = self.imp_ports.pair(res)
        start = probe_label(res.curves[src].probe)
        end = probe_label(res.curves[dst].probe)
        ax.loglog(res.freqs_hz, np.abs(res.transfer[:, dst, src]), lw=1.4,
                  color=_T()["fg_muted"], ls="-.",
                  label=f"Z[{dst + 1}, {src + 1}] {start} → {end}", zorder=3)

    def _replot_impedance_distributed(self, rail: str, res) -> None:
        ax = self._imp_axes
        t = _T()
        freqs = res.freqs_hz
        colors = _probe_colors(max(len(res.curves), 1))
        if res.level != "lumped":
            self.imp_plane_label.setText(
                f"{res.c_plane_f * 1e9:.3g} nF plane pair (from the mesh)")
        shown = 0
        for k, cv in enumerate(res.curves):
            col = colors[k % len(colors)]
            ax.loglog(freqs, np.abs(cv.z), lw=1.8, color=col,
                      label=f"|Z| at {probe_label(cv.probe)}", zorder=3)
            shown += 1
            if self.imp_open_loop_check.isChecked():
                zo = res.open_loop.get(cv.probe.id)
                if zo is not None:
                    ax.loglog(freqs, np.abs(zo), lw=1.0, ls=":", color=col,
                              alpha=0.8, label=f"{cv.probe.name} without "
                                               "the VRM", zorder=2)
            m = cv.mask
            if np.isfinite(m).any():
                mm = np.where(np.isfinite(m), m, np.nan)
                ax.loglog(freqs, mm, ls="--", lw=1.2, color=col, alpha=0.9,
                          label=f"target {cv.probe.target.describe()}",
                          zorder=4)
            # On a busy rail the resonance table is the legible peak list.
            if len(res.curves) > 3:
                continue
            inband = [p for p in cv.peaks
                      if p.freq_hz <= cv.probe.target.f_cutoff_hz]
            for peak in sorted(inband, key=lambda p: -p.z_ohm)[:3]:
                ax.plot([peak.freq_hz], [peak.z_ohm], "v", ms=7, zorder=5,
                        color=t["err"] if peak.exceeds_target
                        else t["warn_fg"])
                q = f", Q {peak.q:.2g}" if peak.q else ""
                ax.annotate(f"{peak.freq_hz / 1e6:.3g} MHz\n"
                            f"{peak.z_ohm * 1e3:.3g} mΩ{q}",
                            (peak.freq_hz, peak.z_ohm),
                            textcoords="offset points", xytext=(6, 6),
                            fontsize=7, color=t["fg"])
        self._draw_imp_transfer(ax, res)
        comparisons = self._imp_compare
        if self.imp_level_combo.currentData() == "lumped":
            comparisons = {}
            self._draw_compare_lumped(ax, rail, freqs)
        ccolors = _probe_colors(len(comparisons) + 3)[3:]
        setup = self._ac_setup()
        for k, (cid, other) in enumerate(comparisons.items()):
            c = setup.case(cid)
            if other.curves:
                ax.loglog(freqs, np.abs(other.curves[0].z), lw=1.2, ls="--",
                          color=ccolors[k % len(ccolors)],
                          label=f"case {c.name if c else cid} at "
                                f"{probe_label(other.curves[0].probe)}", zorder=3)
        self._draw_tolerance(ax, res)
        if res.check_from_hz > freqs[0]:
            ax.axvspan(freqs[0], min(res.check_from_hz, freqs[-1]),
                       color=t["warn_fg"], alpha=0.08, zorder=0,
                       label="not judged: assumed VRM")
        if res.level == "plane":
            for f, _q in res.modes[:8]:
                if freqs[0] <= f <= freqs[-1]:
                    ax.axvline(f, color=t["fg_dim"], lw=0.6, alpha=0.5,
                               zorder=1)
        ax.set_xlabel("Frequency (Hz)")
        ax.set_ylabel("|Z| (Ω)")
        lvl = dict(_LEVELS)[res.level].split(" - ")[0].lower()
        where = ", ".join(cv.probe.name for cv in res.curves[:3])
        ax.set_title(f"PDN impedance - {rail} ({lvl}; self-impedance at "
                     f"{where}{'…' if len(res.curves) > 3 else ''}; "
                     f"case {res.case_name})", fontsize=9)
        ax.set_xlim(freqs[0], freqs[-1])
        ax.grid(True, which="both", alpha=0.25)
        summary = self._imp_distributed_summary(res)
        if shown:
            handles, labels = ax.get_legend_handles_labels()
            if len(labels) > 12:
                # Prioritise the selected transfer even if many probes and
                # individual target masks precede it.
                keep = sorted(range(len(labels)), key=lambda i: not labels[i].startswith("Z["))
                keep = sorted(keep[:12])
                summary += (f"<br>Legend shows 12 of {len(labels)} traces. "
                            "Inspect any probe in Ports and see peaks in Resonances.")
                handles, labels = [handles[i] for i in keep], [labels[i] for i in keep]
            ax.legend(handles, labels, loc="upper left", fontsize=7,
                      ncol=2 if len(ax.lines) > 8 else 1)
        else:
            ax.text(0.5, 0.5, "No probe lands on the plane pair - see the "
                    "notes below.", ha="center", va="center",
                    transform=ax.transAxes, color=t["fg"], fontsize=9)
        self._style_impedance_axes(ax)
        self._imp_canvas.draw_idle()
        if res.curves:
            z_t = res.curves[0].probe.target.z_ohm
            self.imp_ztarget_label.setText(
                plain("-" if not math.isfinite(z_t) else f"{z_t * 1e3:.4g} mΩ "
                f"({res.curves[0].probe.name})"))
        self.imp_summary_label.setText(summary)

    def _imp_distributed_summary(self, res) -> str:
        t = _T()
        parts = []
        for cv in res.curves:
            v = cv.verdict
            name = _esc(probe_label(cv.probe))
            if not v.has_target:
                parts.append(f"<b>{name}</b>: no target set.")
            elif v.passes:
                parts.append(
                    f"<b>{name}</b>: <span style='color:{t['ok']};'>meets "
                    f"target</span> to {cv.probe.target.f_cutoff_hz / 1e6:.3g}"
                    f" MHz (worst {v.worst_ratio:.2f}× the mask).")
            else:
                parts.append(
                    f"<b>{name}</b>: <span style='color:{t['err']};'>misses "
                    f"target</span> - first breach "
                    f"{(v.first_breach_hz or 0) / 1e6:.3g} MHz, "
                    f"{v.worst_ratio:.2f}× the mask at worst.")
            robust = [p for p in cv.peaks if p.over_robust
                      and p.freq_hz <= cv.probe.target.f_cutoff_hz]
            if robust:
                p = max(robust, key=lambda x: x.z_ohm)
                parts.append(
                    f"<span style='color:{t['warn_fg']};'>{name}: a peak of "
                    f"{p.z_ohm * 1e3:.3g} mΩ at {p.freq_hz / 1e6:.3g} MHz is "
                    "over 1.57× the target - a resonant load can exceed the "
                    "noise budget even though a step does not.</span>")
            if cv.note:
                parts.append(f"<span style='color:{t['fg_muted']};'>{name}: "
                             f"{_esc(cv.note)}</span>")
        extra = []
        extra.append(f"{res.n_caps} capacitor(s)")
        if res.cost_total is not None:
            extra.append(f"cost {res.cost_total:.4g}")
        if res.level == "plane" and res.modes:
            extra.append(f"first plane resonance "
                         f"{res.modes[0][0] / 1e6:.3g} MHz")
        parts.append(" · ".join(extra))
        if res.skipped:
            grouped: dict[str, list[str]] = {}
            for des, reason in res.skipped:
                grouped.setdefault(reason, []).append(des)
            groups = list(grouped.items())
            shown = "; ".join(f"{', '.join(d)} ({r})" for r, d in groups[:3])
            hidden = sum(len(d) for _, d in groups[3:])
            more = f" +{hidden} more" if hidden else ""
            parts.append(f"<span style='color:{t['warn_fg']};'>Excluded: "
                         f"{_esc(shown)}{more}.</span>")
        for n in res.notes[:5]:
            parts.append(f"<span style='color:{t['fg_muted']};'>"
                         f"{_esc(n)}</span>")
        return "<br>".join(parts) + self._imp_level_note(res.level)

    def _style_impedance_axes(self, ax, fig=None) -> None:
        t = _T()
        (fig or self._imp_figure).set_facecolor(t["bg"])
        ax.set_facecolor(t["bg"])
        for spine in ax.spines.values():
            spine.set_color(t["border"])
        ax.tick_params(colors=t["fg"], which="both")
        ax.xaxis.label.set_color(t["fg"])
        ax.yaxis.label.set_color(t["fg"])
        ax.title.set_color(t["fg_strong"])

    def _impedance_summary_html(self, result) -> str:
        t = _T()
        parts: list[str] = []
        if not result.branches:
            parts.append(
                f"<span style='color:{t['warn_fg']};'>No capacitor on this "
                f"rail could be modelled.</span>")
        elif not math.isfinite(result.target.z_target_ohm):
            parts.append(
                f"<span style='color:{t['fg_muted']};'>Set a transient "
                f"current to get a target mask.</span>")
        elif result.meets_target():
            parts.append(
                f"<span style='color:{t['ok']};'><b>Meets target</b></span> - "
                f"|Z| stays below {result.target.z_target_ohm * 1e3:.3g} mΩ "
                f"to {result.target.f_max_hz / 1e6:.3g} MHz.")
        else:
            reached = result.reached_frequency_hz()
            parts.append(
                f"<span style='color:{t['err']};'><b>Misses target</b></span> "
                f"- |Z| first breaches "
                f"{result.target.z_target_ohm * 1e3:.3g} mΩ at "
                f"{reached / 1e6:.3g} MHz "
                f"(needed to {result.target.f_max_hz / 1e6:.3g} MHz).")

        peak = result.worst_peak
        if peak is not None:
            parts.append(
                f"Worst anti-resonance {peak.z_ohm * 1e3:.3g} mΩ at "
                f"{peak.freq_hz / 1e6:.3g} MHz.")
        parts.append(f"{len(result.branches)} capacitor(s) modelled"
                     + (f", plane-pair {result.c_plane_f * 1e9:.3g} nF"
                        if result.c_plane_f > 0 else ""))
        if result.skipped:
            grouped: dict[str, list[str]] = {}
            for des, reason in result.skipped:
                grouped.setdefault(reason, []).append(des)
            groups = list(grouped.items())
            shown = "; ".join(f"{', '.join(d)} ({r})" for r, d in groups[:3])
            hidden = sum(len(d) for _, d in groups[3:])
            more = f" +{hidden} more" if hidden else ""
            parts.append(
                f"<span style='color:{t['warn_fg']};'>Excluded: "
                f"{_esc(shown)}{more}.</span>")
        return "<br>".join(parts)

    # --- secondary views -------------------------------------------------------------

    def _imp_active_result(self):
        level = self.imp_level_combo.currentData() or "lumped"
        if level == "lumped":
            res = getattr(self, "_imp_lumped", None)
        elif level == getattr(self, "_imp_result_level", None):
            res = self._imp_result
        else:
            return None
        return res if res is not None and res.rail == self._imp_current_rail() else None

    def _on_imp_view_changed(self, _i: int) -> None:
        self.imp_summary_scroll.setVisible(self.imp_views.currentWidget() is not self.imp_ports)
        if _i == 0 and self.imp_transfer_check.isChecked():
            self._replot_impedance()
        else:
            self._redraw_imp_secondary()

    def _redraw_imp_secondary(self) -> None:
        idx = self.imp_views.currentIndex() if _qt_widget_alive(
            getattr(self, "imp_views", None)) else 0
        if idx == 1:
            self._redraw_imp_map()
        elif idx == 2:
            self._fill_imp_modes()
        elif idx == 3:
            self._fill_imp_caps_view()
        elif idx == 4:
            self._redraw_imp_noise()
        elif idx == 5:
            self.imp_ports.set_result(self._imp_active_result())

    def _imp_map_freq(self) -> float:
        res = self._imp_result
        f_hi = res.freqs_hz[-1] if res is not None else 1e9
        f_lo = max(res.freqs_hz[0], 1e5) if res is not None else 1e5
        x = self.imp_map_slider.value() / 400.0
        return 10 ** (math.log10(f_lo) + x * (math.log10(f_hi)
                                              - math.log10(f_lo)))

    def _on_imp_map_slider(self, _v: int) -> None:
        self.imp_map_freq_label.setText(f"{self._imp_map_freq() / 1e6:.3g} MHz")
        if not self.imp_map_slider.isSliderDown():
            self._redraw_imp_map()

    def _redraw_imp_map(self, *_a, mode_index: int | None = None) -> None:
        from fypa.acpdn.rail import map_field

        ax = self._imp_map_axes
        fig = self._imp_map_figure
        fig.clear()
        ax = self._imp_map_axes = fig.add_subplot(111)
        t = _T()
        res = self._imp_active_result()
        self.imp_map_freq_label.setText(f"{self._imp_map_freq() / 1e6:.3g} MHz")
        if res is None or res.cavity is None:
            ax.set_axis_off()
            ax.text(0.5, 0.5, "Run the quasi-static or plane model to see "
                    "the map.", ha="center", va="center",
                    transform=ax.transAxes, color=t["fg"], fontsize=9)
            self._style_impedance_axes(ax, fig)
            self._imp_map_canvas.draw_idle()
            return
        model = res.cavity
        mesh = model.mesh
        if mode_index is not None and 0 <= mode_index < model.lam.size:
            vals = model.mode_shape(mode_index)
            title = (f"Plane-pair mode {mode_index + 1} at "
                     f"{model.modes()[mode_index][0] / 1e6:.4g} MHz "
                     "(bare plane pair)")
            cmap = "coolwarm"
            norm = None
        else:
            pid = self.imp_map_probe.currentData()
            if pid is None and res.curves:
                pid = res.curves[0].probe.id
            f = self._imp_map_freq()
            vals = map_field(res, pid, f) if pid is not None else None
            if vals is None:
                ax.set_axis_off()
                ax.text(0.5, 0.5, "That probe is not on the plane pair.",
                        ha="center", va="center", transform=ax.transAxes,
                        color=t["fg"])
                self._style_impedance_axes(ax, fig)
                self._imp_map_canvas.draw_idle()
                return
            name = next((probe_label(cv.probe) for cv in res.curves
                         if cv.probe.id == pid), "")
            title = (f"|Z| from {name} at {f / 1e6:.3g} MHz "
                     f"({'plane solve' if res.level == 'plane' else 'quasi-static'}"
                     f", case {res.case_name})")
            cmap = "viridis"
            finite = vals[np.isfinite(vals)]
            norm = matplotlib.colors.LogNorm(
                vmin=max(float(np.nanmin(finite)), 1e-6),
                vmax=max(float(np.nanmax(finite)), 1e-5)) \
                if finite.size else None
        tri_ok = np.all(np.isfinite(vals[mesh.tris]), axis=1)
        tris = mesh.tris[tri_ok]
        if tris.size:
            pc = ax.tripcolor(mesh.xy[:, 0], mesh.xy[:, 1], tris,
                              np.nan_to_num(vals), shading="gouraud",
                              cmap=cmap, norm=norm)
            cb = fig.colorbar(pc, ax=ax, shrink=0.85)
            cb.set_label("|Z| (Ω)" if mode_index is None else "mode shape",
                         color=t["fg"])
            cb.ax.tick_params(colors=t["fg"])
        # Ports: capacitors as dots, probes as triangles, the VRM as a square.
        for spec_label, d in model.alias.items():
            node = np.flatnonzero(model.node_dof == model.port_dof[d])
            if not node.size:
                continue
            x, y = mesh.xy[node].mean(axis=0)
            kind = model.kinds[d]
            if kind == "probe":
                ax.plot(x, y, "^", ms=8, color=t["err"], mec="white")
            elif kind == "vrm":
                ax.plot(x, y, "s", ms=8, color=t["accent"], mec="white")
            else:
                ax.plot(x, y, ".", ms=4, color="white", alpha=0.8)
        ax.set_aspect("equal")
        # Board coordinates follow the Board view (y up).
        ax.set_title(title, fontsize=9)
        ax.set_xlabel("x (mm)")
        ax.set_ylabel("y (mm)")
        self._style_impedance_axes(ax, fig)
        self._imp_map_canvas.draw_idle()

    def _fill_imp_modes(self) -> None:
        table = self.imp_modes_table
        res = self._imp_active_result()
        rows: list[tuple[str, str, str, str, int | None]] = []
        if res is not None:
            for i, (f, q) in enumerate(getattr(res, "modes", []) or []):
                rows.append((f"Plane mode {i + 1}", f"{f / 1e6:.4g}",
                             f"Q {q:.3g}", "click to show its shape", i))
            for cv in res.curves:
                for p in sorted(cv.peaks, key=lambda p: -p.z_ohm)[:8]:
                    note = []
                    if p.exceeds_target:
                        note.append("over target")
                    if p.over_robust:
                        note.append("over 1.57× target")
                    if p.freq_hz > cv.probe.target.f_cutoff_hz:
                        note.append("above cut-off")
                    rows.append((f"Peak at {probe_label(cv.probe)}",
                                 f"{p.freq_hz / 1e6:.4g}",
                                 f"{p.z_ohm * 1e3:.3g} mΩ"
                                 + (f", Q {p.q:.2g}" if p.q else ""),
                                 ", ".join(note) or "-", None))
        table.setRowCount(len(rows))
        for r, (a, b, c, d, mode) in enumerate(rows):
            for col, text in enumerate((a, b, c, d)):
                item = QTableWidgetItem(text)
                item.setData(Qt.UserRole, mode)
                table.setItem(r, col, item)
        table.resizeColumnsToContents()

    def _on_imp_mode_clicked(self, row: int, _col: int) -> None:
        item = self.imp_modes_table.item(row, 0)
        mode = item.data(Qt.UserRole) if item is not None else None
        if isinstance(mode, int):
            self.imp_views.setCurrentIndex(1)
            self._redraw_imp_map(mode_index=mode)

    def _fill_imp_caps_view(self) -> None:
        if not _qt_widget_alive(getattr(self, "imp_caps_table", None)):
            return
        from fypa.viewer.tabs.messages import _MessagesSortItem

        res = self._imp_active_result()
        table = self.imp_caps_table
        setup = self._ac_setup()
        limit = setup.loop_l_limit_nh
        rows_by = {r["designator"]: r for r in
                   (getattr(self, "_caps_rows_cache", None) or [])}
        table.setSortingEnabled(False)
        if res is None:
            table.setRowCount(0)
            self.imp_caps_note.setText("")
            return
        effect = {e.designator: e for e in res.effect}
        names = sorted(set(res.loop_l) | set(effect) | set(res.esr_window))
        table.setRowCount(len(names))
        for r, name in enumerate(names):
            row = rows_by.get(name, {})
            loop = res.loop_l.get(name)
            if loop is not None and setup.loop_l_includes_esl:
                pass                      # branch L already contains ESL
            elif loop is not None:
                loop = loop - (row.get("esl_h") or 0.0)
            e = effect.get(name)
            values = (
                name,
                None if loop is None else loop * 1e9,
                "-" if loop is None else ("yes" if loop * 1e9 <= limit
                                          else "no"),
                None if e is None else e.peak_change_ohm * 1e3,
                None if e is None or e.z_at_cutoff_change_ohm is None
                else e.z_at_cutoff_change_ohm * 1e3,
                {"low": "below", "high": "above"}.get(
                    res.esr_window.get(name, ""), "ok"
                    if (self._imp_rail_ac(res.rail).esr_min_ohm is not None
                        or self._imp_rail_ac(res.rail).esr_max_ohm
                        is not None) else "-"),
                row.get("model_source") or "-",
            )
            for c, v in enumerate(values):
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    item = _MessagesSortItem(f"{v:.3g}")
                    item.setData(Qt.UserRole, float(v))
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                else:
                    item = QTableWidgetItem("-" if v is None else str(v))
                table.setItem(r, c, item)
        table.setSortingEnabled(True)
        table.sortByColumn(3, Qt.DescendingOrder)
        table.resizeColumnsToContents()
        if res.level == "lumped":
            self.imp_caps_note.setText(
                "Lumped level: loop inductance through the plane pair needs "
                "the quasi-static or plane model. The peak rise is what the "
                "first probe's worst in-band |Z| does when that capacitor is "
                "left off - near zero means it is not pulling its weight.")
        else:
            self.imp_caps_note.setText(
                "Loop to probe: low-frequency loop inductance from the "
                "capacitor through the plane pair to the first probe "
                "(TI SWPA222A §3 extracts this at 50 MHz). Peak rise: how "
                "much the first probe's worst in-band |Z| grows when the "
                "capacitor is left off (a rank-one update, no re-solve).")

    def _redraw_imp_noise(self, *_a) -> None:
        from fypa.acpdn import timedomain

        if not _qt_widget_alive(getattr(self, "_imp_noise_canvas", None)):
            return
        fig = self._imp_noise_figure
        fig.clear()
        ax = self._imp_noise_axes = fig.add_subplot(111)
        t = _T()
        res = self._imp_active_result()
        if res is None or not res.curves:
            ax.set_axis_off()
            ax.text(0.5, 0.5, "No curve yet.", ha="center", va="center",
                    transform=ax.transAxes, color=t["fg"])
            self._style_impedance_axes(ax, fig)
            self._imp_noise_canvas.draw_idle()
            self.imp_noise_label.setText("")
            return
        try:
            rise = self._parse_settings_value(self.imp_rise_edit.text()) * 1e-9
        except ValueError:
            rise = 1e-9
        lines = []
        colors = _probe_colors(len(res.curves))
        for k, cv in enumerate(res.curves):
            i_step = cv.probe.target.transient_current_a or 1.0
            inband = [p for p in cv.peaks
                      if p.freq_hz <= cv.probe.target.f_cutoff_hz]
            worst = max(inband, key=lambda p: p.z_ohm) if inband else None
            est = timedomain.estimate(res.freqs_hz, cv.z, i_step,
                                      rise_s=max(rise, 1e-12),
                                      worst_peak=worst)
            ax.plot(est.times_s * 1e6, -est.response_v * 1e3,
                    color=colors[k % len(colors)], lw=1.4,
                    label=f"{probe_label(cv.probe)}: {i_step:g} A step")
            v = cv.probe.target.voltage_v
            budget = v * cv.probe.target.ripple_pct / 100.0 if v else None
            line = (f"<b>{_esc(probe_label(cv.probe))}</b>: {i_step:g} A step "
                    f"({rise * 1e9:.3g} ns) → droop "
                    f"{est.step_droop_v * 1e3:.3g} mV, recovery overshoot "
                    f"{est.step_overshoot_v * 1e3:.3g} mV")
            if est.resonant_v is not None:
                line += (f"; a square-wave load at the "
                         f"{est.resonant_freq_hz / 1e6:.3g} MHz peak → about "
                         f"{est.resonant_v * 1e3:.3g} mV")
            if budget:
                line += f" (budget {budget * 1e3:.3g} mV)"
            if est.window_short:
                line += (f" - window shortened to "
                         f"{est.window_s * 1e6:.3g} µs to keep the edge "
                         "resolved; a slow regulator recovery may be cut off")
            lines.append(line + ".")
        ax.set_xlabel("Time after the step (µs)")
        ax.set_ylabel("Rail deviation (mV)")
        ax.set_title("Load-step response from Z(f)", fontsize=9)
        ax.grid(True, alpha=0.25)
        ax.legend(fontsize=8)
        self._style_impedance_axes(ax, fig)
        self._imp_noise_canvas.draw_idle()
        self.imp_noise_label.setText(
            "<br>".join(lines) + f"<br><span style='color:{t['fg_muted']};'>"
            "Estimates: an inverse FFT of Z(f)·I(f), and the fundamental of "
            "a square-wave load at the worst peak (Smith, Sandler and "
            "Bogatin: a flat target misses this case).</span>")

    # --- export ------------------------------------------------------------------

    def _on_imp_export_menu(self) -> None:
        menu = QMenu(self)
        menu.addAction("Curves as CSV…").triggered.connect(
            lambda: self._imp_export("csv"))
        res = self._imp_active_result()
        if res is not None and res.curves:
            src, _ = self.imp_ports.pair(res)
            label = probe_label(res.curves[src].probe).replace("&", "&&")
            menu.addAction(f"Bank currents for {label} as CSV…").triggered.connect(
                lambda: self._imp_export("banks"))
        ts = menu.addMenu("Probe impedance as Touchstone")
        for only_board, choices in (
                (False, (("selected", "Each probe’s selected point"), ("plane", "PCB plane"),
                         ("pad", "IC supply pad"), ("die", "IC die"))),
                (True, (("plane", "PCB plane"), ("pad", "IC supply pad")))):
            if only_board:
                ts.addSeparator()
            model = "Board only (no IC packages)" if only_board else "Loaded"
            for ref, label in choices:
                ts.addAction(f"{model} — {label}…").triggered.connect(
                    lambda _checked=False, r=ref, b=only_board:
                    self._imp_export("touchstone", reference_plane=r, board_only=b))
        menu.addAction("BOM change list for this case…").triggered.connect(
            lambda: self._imp_export("bom"))
        menu.addAction("Copy the summary").triggered.connect(
            lambda: self._imp_export("copy"))
        from PySide6.QtGui import QCursor
        menu.exec(QCursor.pos())
        menu.deleteLater()

    def _imp_export(self, what: str, *, reference_plane: str = "selected",
                    board_only: bool = False) -> None:
        from pathlib import Path

        from fypa.acpdn import exports

        res = self._imp_active_result()
        if what == "copy":
            from PySide6.QtGui import QGuiApplication
            from PySide6.QtGui import QTextDocument
            doc = QTextDocument()
            doc.setHtml(self.imp_summary_label.text())
            QGuiApplication.clipboard().setText(doc.toPlainText())
            return
        if what == "bom":
            setup = self._ac_setup()
            case = setup.case(setup.active_case)
            if case is None:
                QMessageBox.information(self, "BOM change list",
                                        "Choose a case first - 'As designed' "
                                        "has no changes.")
                return
            rail = self._imp_current_rail()
            from fypa.acpdn.rail import CapInput
            caps = {r["designator"]: CapInput(
                designator=r["designator"],
                capacitance_f=r.get("capacitance_f"), esl_h=None,
                esr_ohm=None, package=r.get("package")
                or r.get("lib_package"), group_key=r.get("group_key", ""))
                for r in (getattr(self, "_caps_rows_cache", None) or [])
                if r.get("rail") == rail}
            text = exports.bom_change(case, caps, setup.groups,
                                      setup.virtual_caps)
            path, _ = QFileDialog.getSaveFileName(
                self, "Save BOM change list", f"{file_name(case.name)}-bom-changes.txt",
                "Text (*.txt)")
            if path:
                Path(path).write_text(text, encoding="utf-8")
            return
        if res is None or not res.curves:
            QMessageBox.information(self, "Export", "Nothing to export yet.")
            return
        name = file_name(res.rail)
        if what == "banks":
            src, _ = self.imp_ports.pair(res)
            name += f"-bank-currents-port-{src + 1}.csv"
        elif what == "csv":
            name += "-impedance.csv"
        else:
            model = "board" if board_only else "loaded"
            name += f"-{model}-{reference_plane}.s{len(res.curves)}p"
        filt = (f"Touchstone (*.s{len(res.curves)}p)" if what == "touchstone"
                else "CSV (*.csv)")
        path, _ = QFileDialog.getSaveFileName(self, "Export", name, filt)
        if not path:
            return
        try:
            if what == "touchstone":
                # Write the plane and included components into the companion map.
                exports.write_touchstone_z(res, path, reference_plane=reference_plane,
                                           board_only=board_only)
            else:
                text = (exports.bank_currents_csv(res, excite=src) if what == "banks"
                        else exports.curves_csv(res))
                Path(path).write_text(text, encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, "Export failed", plain(str(exc)))
        except (ValueError, np.linalg.LinAlgError) as exc:
            message = str(exc)
            if what == "touchstone":
                message += ("\nCheck that the VRM or board capacitors provide a return "
                            "path across the sweep. Board-only exports omit die capacitance.")
            QMessageBox.warning(self, "Export failed", plain(message))

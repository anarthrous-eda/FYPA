"""The Impedance tab's cases: presets, editing, compare, virtual
capacitors and the decoupling optimiser. Part of
:class:`fypa.viewer.tabs.impedance._ImpedanceTabMixin`."""
from __future__ import annotations

import logging
import math

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QInputDialog,
    QMenu,
    QMessageBox,
    QProgressDialog,
)


log = logging.getLogger(__name__)
from fypa.viewer.tabs.impedance_dialogs import (
    _ChecklistDialog, _FuncWorker, _OptimiseDialog, _VirtualCapsDialog,
)
from fypa.viewer.plain_text import plain


class _ImpedanceCasesMixin:
    """Cases and the optimiser on the Impedance tab."""

    def _on_imp_cases_menu(self) -> None:
        from fypa.acpdn.setup import CASE_PRESETS

        menu = QMenu(self)
        menu.addAction("New case from the current one…").triggered.connect(
            self._imp_new_case)
        sub = menu.addMenu("New preset case")
        for key, label in CASE_PRESETS.items():
            sub.addAction(label).triggered.connect(
                lambda _c=False, k=key, lab=label: self._imp_new_case(k, lab))
        setup = self._ac_setup()
        case = setup.case(setup.active_case)
        menu.addSeparator()
        edit = menu.addAction("Choose capacitors in this case…")
        edit.setEnabled(case is not None)
        edit.triggered.connect(self._imp_edit_case)
        virt = menu.addAction("Virtual capacitors…")
        virt.triggered.connect(self._imp_virtual_caps)
        swap = menu.addAction("Group models in this case…")
        swap.setEnabled(case is not None)
        swap.triggered.connect(self._imp_case_groups)
        opt = menu.addAction("Optimise decoupling…")
        opt.setToolTip("Find the fewest (or cheapest) capacitors that still "
                       "meet every probe's target, by leaving parts off and "
                       "swapping groups to their candidate models. The "
                       "result is a new case.")
        opt.triggered.connect(self._imp_optimise)
        comp = menu.addAction("Compare cases on the plot…")
        comp.triggered.connect(self._imp_compare_cases)
        menu.addSeparator()
        rename = menu.addAction("Rename this case…")
        rename.setEnabled(case is not None)
        rename.triggered.connect(self._imp_rename_case)
        delete = menu.addAction("Delete this case")
        delete.setEnabled(case is not None)
        delete.triggered.connect(self._imp_delete_case)
        from PySide6.QtGui import QCursor
        menu.exec(QCursor.pos())

    def _imp_new_case(self, preset: str = "", label: str = "") -> None:
        from fypa.acpdn.setup import Case

        setup = self._ac_setup()
        base = setup.case(setup.active_case)
        name, ok = QInputDialog.getText(
            self, "New case", "Name:",
            text=label or f"Case {len(setup.cases) + 1}")
        if not ok or not name.strip():
            return
        c = Case(name=name.strip(), preset=preset)
        if base is not None and not preset:
            c.disabled = list(base.disabled)
            c.group_active = dict(base.group_active)
            c.virtual = list(base.virtual)
        setup.cases.append(c)
        setup.active_case = c.id
        self._ac_setup_changed()
        self._fill_imp_cases()
        self._on_imp_case_changed()

    def _imp_edit_case(self) -> None:
        setup = self._ac_setup()
        case = setup.case(setup.active_case)
        rail = self._imp_current_rail()
        if case is None or not rail:
            return
        rows = [r for r in (getattr(self, "_caps_rows_cache", None) or [])
                if r.get("rail") == rail and r.get("included", True)]
        dlg = _ChecklistDialog(
            self, f"Capacitors fitted in {case.name!r}",
            [(r["designator"],
              f"{r['designator']}  {(r.get('capacitance_f') or 0) * 1e6:.3g} "
              f"µF {r.get('package') or r.get('lib_package') or ''}",
              r["designator"] not in set(case.disabled)) for r in rows])
        if dlg.exec() != QDialog.Accepted:
            return
        fitted = set(dlg.checked())
        others = [d for d in case.disabled if d not in {r["designator"]
                                                        for r in rows}]
        case.disabled = others + [r["designator"] for r in rows
                                  if r["designator"] not in fitted]
        self._ac_setup_changed()
        self._on_imp_case_changed()
        self._replot_impedance()
        if self._imp_result is not None and self._imp_result.level != \
                "lumped":
            self._on_imp_run()

    def _imp_case_groups(self) -> None:
        setup = self._ac_setup()
        case = setup.case(setup.active_case)
        if case is None:
            return
        choices = [(k, g) for k, g in setup.groups.items() if g.models]
        if not choices:
            QMessageBox.information(
                self, "Group models", "No group has candidate models yet - "
                "add them on the Capacitor Models tab.")
            return
        keys = [k for k, _g in choices]
        key, ok = QInputDialog.getItem(self, "Group models",
                                       "Group:", keys, 0, False)
        if not ok:
            return
        g = setup.groups[key]
        names = ["(as in the group)"] + [m.name for m in g.models]
        cur = case.group_active.get(key, -2) + 1
        name, ok = QInputDialog.getItem(self, "Group models",
                                        "Model in this case:", names,
                                        max(cur, 0), False)
        if not ok:
            return
        if name == names[0]:
            case.group_active.pop(key, None)
        else:
            case.group_active[key] = names.index(name) - 1
        self._ac_setup_changed(models=True)
        self._imp_result = None
        self._replot_impedance()

    def _imp_compare_cases(self) -> None:
        setup = self._ac_setup()
        if not setup.cases:
            QMessageBox.information(self, "Compare cases",
                                    "Make a case first (Cases… > New).")
            return
        dlg = _ChecklistDialog(
            self, "Cases to overlay on the plot",
            [(c.id, c.name, c.id in set(setup.compare_cases))
             for c in setup.cases])
        if dlg.exec() != QDialog.Accepted:
            return
        setup.compare_cases = dlg.checked()
        self._ac_setup_changed()
        self._imp_compare = {}
        if self._imp_result is not None and self._imp_result.level != \
                "lumped":
            self._on_imp_run()
        else:
            self._replot_impedance()

    def _imp_optimise(self) -> None:
        """Run the decoupling optimiser on the rail's current result."""
        from fypa.acpdn import optimise as _opt

        rail = self._imp_current_rail()
        if not rail:
            return
        level = self.imp_level_combo.currentData() or "lumped"
        res = self._imp_result if level != "lumped" else \
            getattr(self, "_imp_lumped", None)
        if res is None or res.rail != rail or res.opt_base is None:
            QMessageBox.information(
                self, "Optimise decoupling",
                "Run the rail first (Run plane model for the quasi-static or "
                "plane level). The optimiser works on that result.")
            return
        if self._imp_case_for_run() is not None:
            QMessageBox.information(
                self, "Optimise decoupling",
                "The optimiser starts from the layout as designed - choose "
                "'As designed' in the Case list, run, then optimise.")
            return
        setup = self._ac_setup()
        rows = {r["designator"]: r for r in
                (getattr(self, "_caps_rows_cache", None) or [])
                if r.get("rail") == rail}
        dlg = _OptimiseDialog(self, sorted(rows), setup,
                              self._imp_near_regulators(rows))
        if dlg.exec() != QDialog.Accepted:
            return
        settings, locked = dlg.values()
        setup.locked = sorted({x for x in setup.locked
                               if x not in rows} | locked)
        setup.opt_settings = {"w_cost": settings.w_cost,
                              "w_unique": settings.w_unique,
                              "margin": settings.margin,
                              "tolerance": settings.tolerance}
        prob = _opt.build_problem(res, rows, setup, locked)
        if prob is None:
            QMessageBox.information(self, "Optimise decoupling",
                                    "No capacitor on this rail can be "
                                    "varied.")
            return
        if not any(np.isfinite(prob.limits).any(axis=1)):
            QMessageBox.information(self, "Optimise decoupling",
                                    "No probe has a target to meet - set "
                                    "one first.")
            return
        worker = _FuncWorker(lambda prog, cancel: _opt.optimise(
            prob, settings, progress=prog, cancel=cancel), parent=self)
        pd = QProgressDialog("Optimising decoupling…", "Stop", 0, 0, self)
        pd.setWindowTitle("Optimise decoupling")
        pd.setWindowModality(Qt.ApplicationModal)
        pd.setMinimumDuration(200)
        pd.canceled.connect(worker.cancel)
        worker.progress.connect(pd.setLabelText)
        worker.finished_ok.connect(
            lambda out: self._imp_optimise_done(out, res))
        worker.failed.connect(lambda msg: QMessageBox.warning(
            self, "Optimise decoupling", plain(msg)))
        worker.finished.connect(pd.close)
        worker.finished.connect(worker.deleteLater)
        self._imp_opt_worker = worker
        worker.start()

    def _imp_near_regulators(self, rows: dict, within_mm: float = 5.0
                             ) -> set[str]:
        """Capacitors within ``within_mm`` of a regulator's pins: its input
        and output capacitors, which serve the converter's own ripple and
        stability - something a target impedance does not see."""
        pins = []
        for d in (getattr(self, "metadata", None) or {}).get(
                "directives") or []:
            if d.get("role") not in ("REGULATOR", "SOURCE"):
                continue
            for term in (d.get("terminals") or {}).values():
                for p in (term or {}).get("pins", []) or []:
                    if "x_mm" in p and "y_mm" in p:
                        pins.append((float(p["x_mm"]), float(p["y_mm"])))
        out = set()
        for name, r in rows.items():
            x, y = r.get("x_mm"), r.get("y_mm")
            if x is None or y is None:
                continue
            if any(math.hypot(x - px, y - py) <= within_mm
                   for px, py in pins):
                out.add(name)
        return out

    def _imp_optimise_done(self, out, res) -> None:
        from fypa.acpdn.setup import Case

        setup = self._ac_setup()
        lvl = {"lumped": "lumped", "quasi": "quasi-static",
               "plane": "plane solve"}.get(res.level, res.level)
        lines = [
            f"Capacitors: {out.n_before} → {out.n_after}",
            f"Part numbers: {out.unique_before} → {out.unique_after}",
        ]
        if out.cost_before is not None and out.cost_after is not None:
            lines.append(f"Cost: {out.cost_before:.4g} → "
                         f"{out.cost_after:.4g}")
        lines.append(f"Worst |Z| against the allowed limit: "
                     f"{out.worst_ratio_before:.2f}× → {out.worst_ratio:.2f}×"
                     " (≤ 1 meets every target with the margin)")
        lines.append(f"Judged on the {lvl} result, {out.evaluations} trials.")
        lines += out.notes
        if not out.feasible:
            QMessageBox.warning(
                self, "Optimise decoupling",
                plain("No set of the available capacitors and candidate models "
                "meets every target.\n\n" + "\n".join(lines)))
            return
        if not out.removed and not out.group_active:
            QMessageBox.information(
                self, "Optimise decoupling",
                plain("Nothing can be left off or swapped without missing a "
                "target.\n\n" + "\n".join(lines)))
            return
        name = (f"Optimised {res.rail} ({out.n_after} caps)")
        case = Case(name=name, disabled=list(out.removed),
                    group_active=dict(out.group_active))
        setup.cases.append(case)
        setup.active_case = case.id
        if case.id not in setup.compare_cases:
            setup.compare_cases = [case.id]
        self._ac_setup_changed(models=bool(out.group_active))
        self._fill_imp_cases()
        swaps = ", ".join(f"{k.split('|')[1]} {k.split('|')[-1]} → model "
                          f"{v + 1 if v >= 0 else 'library'}"
                          for k, v in out.group_active.items())
        QMessageBox.information(
            self, "Optimise decoupling",
            plain(f"New case {name!r}: leaves off {len(out.removed)} capacitor(s)"
            + (f" and swaps {swaps}" if swaps else "") + ".\n\n"
            + "\n".join(lines)
            + "\n\nIt is now the active case; re-run to see it, and "
            "Export → BOM change list writes the changes."))
        self._imp_result = None
        if res.level != "lumped":
            self._on_imp_run()
        else:
            self._replot_impedance()

    def _imp_rename_case(self) -> None:
        setup = self._ac_setup()
        case = setup.case(setup.active_case)
        if case is None:
            return
        name, ok = QInputDialog.getText(self, "Rename case", "Name:",
                                        text=case.name)
        if ok and name.strip():
            case.name = name.strip()
            self._ac_setup_changed()
            self._fill_imp_cases()

    def _imp_delete_case(self) -> None:
        setup = self._ac_setup()
        setup.cases = [c for c in setup.cases if c.id != setup.active_case]
        setup.compare_cases = [c for c in setup.compare_cases
                               if c != setup.active_case]
        setup.active_case = ""
        self._ac_setup_changed()
        self._fill_imp_cases()
        self._on_imp_case_changed()

    def _imp_virtual_caps(self) -> None:
        rail = self._imp_current_rail()
        if not rail:
            return
        dlg = _VirtualCapsDialog(self, self._ac_setup(), rail)
        if dlg.exec() == QDialog.Accepted:
            self._ac_setup_changed()
            self._imp_result = None
            self._replot_impedance()

    # --- running the distributed levels -------------------------------------------

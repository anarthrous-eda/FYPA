"""The Capacitor Models tab: one row per group of identical capacitors, the
model each group uses, and the cited built-in library.

Groups are keyed on (type, package, value) - or (type, package) - so editing
one row changes every capacitor in it. Each group can hold several candidate
models with one in use (switching updates the impedance at once); a row
with no candidate uses the library default for its type and package. A
per-part override on the Capacitors tab still beats the group.
"""
from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from contextlib import contextmanager
from pathlib import Path

import numpy as np

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from fypa.viewer.theme import _T
from fypa.viewer.widgets import _qt_widget_alive
from fypa.limits import read_model_text
from fypa.viewer.plain_text import plain

log = logging.getLogger(__name__)

_GROUP_ROLE = int(Qt.UserRole) + 7

_GROUP_COLUMNS = ("Type", "Package", "Part number", "C (µF)", "C eff (µF)",
                  "Parts", "ESL (nH)",
                  "ESR (mΩ)", "SRF (MHz)", "Model", "Cost",
                  "Designators", "Source")
_GC = {name: i for i, name in enumerate(_GROUP_COLUMNS)}

_LIB_COLUMNS = ("Type", "Package", "ESL (nH)", "ESR", "ESL source",
                "ESR source", "Confidence", "Other published values")


class _CapModelsTabMixin:
    """The Capacitor Models tab."""

    def _build_capmodels_tab(self) -> QWidget:
        t = _T()
        widget = QWidget(self.tabs)
        outer = QVBoxLayout(widget)
        outer.setContentsMargins(8, 8, 8, 8)

        top = QHBoxLayout()
        top.addWidget(QLabel("Rail:"))
        self.capm_rail_combo = QComboBox()
        self.capm_rail_combo.addItem("All rails")
        for r in getattr(self, "_rails", []) or []:
            self.capm_rail_combo.addItem(r)
        self.capm_rail_combo.currentTextChanged.connect(
            lambda _t: self._populate_capmodels_groups())
        top.addWidget(self.capm_rail_combo)
        top.addSpacing(12)
        top.addWidget(QLabel("Group by:"))
        self.capm_groupby_combo = QComboBox()
        self.capm_groupby_combo.addItem("Package and value", "package_value")
        self.capm_groupby_combo.addItem("Package only", "package")
        self.capm_groupby_combo.addItem("Part number", "part_number")
        self.capm_groupby_combo.setToolTip(
            "Which capacitors share a model. Package and value is the "
            "usual choice; package only is coarser; part number groups by "
            "the part's manufacturer part number (parts that name none fall "
            "back to package and value).")
        self.capm_groupby_combo.currentIndexChanged.connect(
            self._on_capm_groupby_changed)
        top.addWidget(self.capm_groupby_combo)
        top.addSpacing(12)
        imp = QPushButton("Import models…")
        imp.setToolTip("Merge group models from a file exported here (JSON).")
        imp.clicked.connect(self._on_capm_import)
        top.addWidget(imp)
        exp = QPushButton("Export models…")
        exp.setToolTip("Save this design's group models to share with a "
                       "team or reuse on another design.")
        exp.clicked.connect(self._on_capm_export)
        top.addWidget(exp)
        top.addStretch(1)
        self.capm_summary_label = QLabel("")
        self.capm_summary_label.setStyleSheet(
            f"QLabel {{ color: {t['fg_muted']}; }}")
        top.addWidget(self.capm_summary_label)
        outer.addLayout(top)

        inner = QTabWidget()
        # --- groups page
        groups_page = QWidget()
        gl = QVBoxLayout(groups_page)
        note = QLabel(
            "One row per group of identical capacitors. Double-click ESL, "
            "ESR or Cost to set a model for the whole group, Type or "
            "Package to correct what was detected, Model to switch between "
            "candidate models or add one. Right-click for more. A per-part "
            "override on the Capacitors tab still wins.")
        note.setWordWrap(True)
        note.setStyleSheet(f"QLabel {{ color: {t['fg_muted']}; }}")
        gl.addWidget(note)
        self.capm_table = QTableWidget()
        self.capm_table.setColumnCount(len(_GROUP_COLUMNS))
        self.capm_table.setHorizontalHeaderLabels(list(_GROUP_COLUMNS))
        self.capm_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.capm_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.capm_table.setAlternatingRowColors(True)
        self.capm_table.verticalHeader().setVisible(False)
        self.capm_table.horizontalHeader().setStretchLastSection(True)
        self.capm_table.setSortingEnabled(True)
        self.capm_table.cellDoubleClicked.connect(self._on_capm_double_click)
        self.capm_table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.capm_table.customContextMenuRequested.connect(
            self._on_capm_context_menu)
        gl.addWidget(self.capm_table, 1)
        inner.addTab(groups_page, "Groups")
        # The groups table as CSV (Export models… is the JSON to re-import).
        # The Rail pick regroups rather than hides rows, so "full table"
        # regroups over every rail for the length of the export.
        from fypa.viewer.table_export import viewer_table_export
        self.capm_export = viewer_table_export(
            self, self.capm_table, "Capacitor model groups",
            numeric_cols=[_GC[n] for n in (
                "C (µF)", "C eff (µF)", "Parts", "ESL (nH)", "ESR (mΩ)",
                "SRF (MHz)", "Cost")],
            full_view=self._capm_all_rails,
            full_count=lambda: (self.capm_table.rowCount()
                                if self.capm_rail_combo.currentIndex() == 0
                                else None))
        top.addWidget(self.capm_export.make_button())

        # --- library page
        lib_page = QWidget()
        ll = QVBoxLayout(lib_page)
        from fypa.acpdn.library import INTEL_ESR_VERIFIED
        lib_note = QLabel(
            "Built-in defaults: one typical example per package, each with "
            "its source and a confidence rating. MLCC ESR depends on the "
            "capacitance, so it is read by value (Intel/Altera PDN Tool 2.0 "
            "library); tantalum and aluminium ESR depends on the part "
            "number - check the datasheet."
            + ("" if INTEL_ESR_VERIFIED else
               " The Intel ESR digits were read from the user guide's "
               "screenshots and are not yet checked against the "
               "spreadsheet.")
            + " Hover a source for its link.")
        lib_note.setWordWrap(True)
        lib_note.setStyleSheet(f"QLabel {{ color: {t['fg_muted']}; }}")
        ll.addWidget(lib_note)
        self.capm_lib_table = QTableWidget()
        self.capm_lib_table.setColumnCount(len(_LIB_COLUMNS))
        self.capm_lib_table.setHorizontalHeaderLabels(list(_LIB_COLUMNS))
        self.capm_lib_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.capm_lib_table.verticalHeader().setVisible(False)
        self.capm_lib_table.setAlternatingRowColors(True)
        self.capm_lib_table.horizontalHeader().setStretchLastSection(True)
        self._fill_capm_library_table()
        ll.addWidget(self.capm_lib_table, 2)
        ll.addWidget(self._build_package_library_box(), 1)
        inner.addTab(lib_page, "Library")
        outer.addWidget(inner, 1)

        self._capmodels_pages = QStackedWidget(self.tabs)
        self._capmodels_pages.addWidget(self._build_cap_check_run_page(
            "Capacitor models are grouped from the capacitor check, which "
            "hasn't run for this design yet - run it here.",
            self._run_capmodels_cap_check))
        self._capmodels_pages.addWidget(widget)
        self._sync_capmodels_page()
        return self._capmodels_pages

    # --- lifecycle ---------------------------------------------------------------

    def _sync_capmodels_page(self) -> None:
        pages = getattr(self, "_capmodels_pages", None)
        if pages is not None and _qt_widget_alive(pages):
            pages.setCurrentIndex(
                0 if getattr(self, "_caps_rows_cache", None) is None else 1)

    def _run_capmodels_cap_check(self) -> None:
        def _done() -> None:
            self._capmodels_populated = True
            self._sync_capmodels_page()
            self._populate_capmodels_tab()
        self._ensure_cap_rows_async(_done)

    def _populate_capmodels_tab(self) -> None:
        setup = self._ac_setup()
        combo = getattr(self, "capm_groupby_combo", None)
        if combo is not None:
            combo.blockSignals(True)
            idx = combo.findData(setup.group_by)
            if idx >= 0:
                combo.setCurrentIndex(idx)
            combo.blockSignals(False)
        self._populate_capmodels_groups()

    @contextmanager
    def _capm_all_rails(self):
        """The groups over every rail, until the block ends - what a
        full-table export reads. The Rail pick is put back after."""
        combo = self.capm_rail_combo
        prev = combo.currentIndex()
        if prev == 0:
            yield
            return

        def show(index: int) -> None:
            combo.blockSignals(True)
            combo.setCurrentIndex(index)
            combo.blockSignals(False)
            self._populate_capmodels_groups()

        show(0)
        try:
            yield
        finally:
            show(prev)

    def _capm_refresh_if_shown(self) -> None:
        if getattr(self, "_capmodels_populated", False) and _qt_widget_alive(
                getattr(self, "capm_table", None)):
            self._populate_capmodels_groups()

    # --- groups ------------------------------------------------------------------

    def _capm_groups(self) -> list[dict]:
        """Rows grouped by their group key, with what the table shows."""
        from fypa.acpdn.library import srf_hz

        rows = getattr(self, "_caps_rows_cache", None) or []
        rail = getattr(self, "capm_rail_combo", None)
        rail_choice = rail.currentText() if rail is not None else "All rails"
        by_key: dict[str, list[dict]] = defaultdict(list)
        for r in rows:
            if not r.get("included", True):
                continue
            if rail_choice != "All rails" and r.get("rail") != rail_choice:
                continue
            by_key[r.get("group_key") or "?"].append(r)
        setup = self._ac_setup()
        out = []
        for key, members in by_key.items():
            first = members[0]
            # Overrides make members differ; show the group's own model.
            plain = [m for m in members if m.get("model_origin") != "override"]
            ref = plain[0] if plain else first
            esl = ref.get("esl_h")
            caps = Counter(round((m.get("capacitance_f") or 0) * 1e12)
                           for m in members)
            c_f = (caps.most_common(1)[0][0] * 1e-12) if caps else None
            group = setup.groups.get(key)
            l_srf = (esl or 0.0)
            out.append({
                "key": key, "members": members,
                "cap_type": ref.get("cap_type"),
                "package": ref.get("lib_package"),
                "capacitance_f": c_f, "esl_h": esl,
                "esr_ohm": ref.get("esr_ohm"),
                "c_eff": ref.get("capacitance_eff_f"),
                "part_numbers": sorted({getattr(m.get("cap"), "part_number",
                                                None) or "-"
                                        for m in members}),
                "derating": ref.get("derating"),
                "dielectric": ref.get("dielectric"),
                "tolerance_pct": ref.get("tolerance_pct"),
                "imported": ref.get("model_table") is not None,
                "srf_hz": srf_hz(c_f, l_srf) if l_srf else None,
                "origin": ref.get("model_origin"),
                "source": ref.get("model_source"),
                "confidence": ref.get("model_confidence"),
                "check_datasheet": ref.get("check_datasheet"),
                "cost": ref.get("cost"),
                "group": group,
                "overrides": len(members) - len(plain),
                "known": ref.get("model_known", True),
            })
        out.sort(key=lambda g: (g["cap_type"] or "zz", g["package"] or "",
                                -(g["capacitance_f"] or 0)))
        return out

    def _populate_capmodels_groups(self) -> None:
        from fypa.acpdn.library import CAP_TYPES, package_label

        table = getattr(self, "capm_table", None)
        if table is None or not _qt_widget_alive(table):
            return
        t = _T()
        warn = QBrush(QColor(t["warn_fg"]))
        muted = QBrush(QColor(t["fg_muted"]))
        accent = QBrush(QColor(t["accent"]))
        groups = self._capm_groups()
        self._capm_groups_cache = groups
        table.setSortingEnabled(False)
        table.setRowCount(len(groups))
        unknown = 0
        convention = self._footprint_convention()
        for r, g in enumerate(groups):
            grp = g["group"]
            active = grp.active_model() if grp is not None else None
            if active is not None:
                model_txt = f"{active.name} ({len(grp.models)} candidate"
                model_txt += "s)" if len(grp.models) != 1 else ")"
            elif grp is not None and grp.models:
                model_txt = f"Library ({len(grp.models)} candidates)"
            else:
                model_txt = "Library default"
            designators = ", ".join(sorted(m["designator"]
                                           for m in g["members"]))
            cells = (
                CAP_TYPES.get(g["cap_type"] or "", "Unknown"),
                package_label(g["cap_type"], g["package"], convention),
                ", ".join(g.get("part_numbers") or ["-"]),
                None if not g["capacitance_f"] else g["capacitance_f"] * 1e6,
                None if not g.get("c_eff") else g["c_eff"] * 1e6,
                len(g["members"]),
                None if g["esl_h"] is None else g["esl_h"] * 1e9,
                None if g["esr_ohm"] is None else g["esr_ohm"] * 1e3,
                None if not g["srf_hz"] else g["srf_hz"] / 1e6,
                model_txt,
                g["cost"],
                designators,
                (g["source"] or "-") + (
                    f" ({g['confidence']})" if g.get("confidence") else ""),
            )
            for c, value in enumerate(cells):
                if isinstance(value, (int, float)) and value is not None:
                    from fypa.viewer.tabs.messages import _MessagesSortItem
                    item = _MessagesSortItem(
                        f"{value:d}" if isinstance(value, int)
                        else f"{value:.4g}")
                    item.setData(Qt.UserRole, float(value))
                    item.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                else:
                    item = QTableWidgetItem("-" if value is None
                                            else str(value))
                item.setData(_GROUP_ROLE, g["key"])
                if c in (_GC["ESL (nH)"], _GC["ESR (mΩ)"]):
                    if g["origin"] == "library":
                        item.setForeground(muted)
                        tip = f"Library default: {g['source']}."
                        if g.get("check_datasheet"):
                            tip += (" This type's ESR is a property of the "
                                    "part number - check the datasheet.")
                    elif g["origin"] == "group":
                        item.setForeground(accent)
                        tip = "Group model in use."
                    else:
                        tip = "No model."
                    tip += " Double-click to set the group's value."
                    if g["overrides"]:
                        tip += (f"\n{g['overrides']} part(s) have a per-part "
                                "override on the Capacitors tab.")
                    item.setToolTip(plain(tip))
                if not g["known"]:
                    item.setForeground(warn)
                    item.setToolTip(
                        "No library entry for this type and package - set "
                        "ESL and ESR (double-click) to include these parts.")
                if c == _GC["Designators"]:
                    item.setToolTip(plain(designators))
                if c == _GC["C eff (µF)"]:
                    d = g.get("derating")
                    tip = ("Capacitance after DC-bias, temperature and "
                           "ageing derating"
                           + (f" ({g['dielectric']})" if g.get("dielectric")
                              else "") + ".")
                    if g.get("imported"):
                        tip = ("Imported vendor model: its own curve is used "
                               "(take the vendor's model at your bias).")
                    elif d is not None and d.note:
                        tip += "\n" + d.note + "."
                        if d.dc_source == "estimate":
                            item.setForeground(warn if d.low_confidence
                                               else muted)
                    tip += (f"\nTolerance ±{g.get('tolerance_pct') or 0:g} %"
                            " (tolerance envelope). Double-click to set the "
                            "group's derating.")
                    item.setToolTip(plain(tip))
                table.setItem(r, c, item)
            if not g["known"]:
                unknown += len(g["members"])
        table.setSortingEnabled(True)
        table.resizeColumnsToContents()
        n_parts = sum(len(g["members"]) for g in groups)
        txt = f"{len(groups)} group(s), {n_parts} capacitor(s)"
        if unknown:
            txt += f" - {unknown} without a model"
        self.capm_summary_label.setText(plain(txt))

    def _capm_group_at(self, row: int) -> dict | None:
        item = self.capm_table.item(row, 0)
        key = item.data(_GROUP_ROLE) if item is not None else None
        for g in getattr(self, "_capm_groups_cache", []) or []:
            if g["key"] == key:
                return g
        return None

    def _capm_group_model(self, key: str):
        from fypa.acpdn.library import GroupModel
        setup = self._ac_setup()
        g = setup.groups.get(key)
        if g is None:
            g = setup.groups[key] = GroupModel(key=key)
        return g

    def _capm_commit(self) -> None:
        self._ac_setup_changed(models=True)
        # The rows were rebuilt with the new models; re-group them.
        self._get_or_compute_cap_rows()
        self._capm_refresh_if_shown()
        if getattr(self, "_impedance_populated", False):
            self._replot_impedance()

    def _capm_set_value(self, g: dict, what: str) -> None:
        from fypa.acpdn.library import ModelChoice

        label = {"esl": "ESL (nH)", "esr": "ESR (mΩ)", "cost": "Unit cost"}[
            what]
        current = {"esl": (g["esl_h"] or 0) * 1e9,
                   "esr": (g["esr_ohm"] or 0) * 1e3,
                   "cost": g["cost"] or 0.0}[what]
        text, ok = QInputDialog.getText(
            self, "Group model",
            plain(f"{label} for {len(g['members'])} capacitor(s) in this group "
            "(empty = back to the library):"),
            text=self._fmt_settings_value(current) if current else "")
        if not ok:
            return
        grp = self._capm_group_model(g["key"])
        if not text.strip():
            if what == "cost":
                grp.cost = None
                active = grp.active_model()
                if active is not None:
                    active.cost = None
            else:
                grp.active = -1
            self._capm_commit()
            return
        try:
            value = self._parse_settings_value(text)
            if value < 0:
                raise ValueError
        except ValueError:
            QMessageBox.warning(self, "Invalid value",
                                plain(f"{label}: {text.strip()!r} is not a "
                                "non-negative number."))
            return
        if what == "cost":
            active = grp.active_model()
            if active is not None:
                active.cost = value
            else:
                grp.cost = value
            self._capm_commit()
            return
        active = grp.active_model()
        if active is None:
            active = ModelChoice(
                name="User", esl_h=g["esl_h"] or 0.0,
                esr_ohm=g["esr_ohm"] or 0.0, cost=g["cost"])
            grp.models.append(active)
            grp.active = len(grp.models) - 1
        if what == "esl":
            active.esl_h = value * 1e-9
        else:
            active.esr_ohm = value * 1e-3
        self._capm_commit()

    def _capm_set_type(self, g: dict) -> None:
        from fypa.acpdn.library import CAP_TYPES

        names = list(CAP_TYPES.values())
        keys = list(CAP_TYPES.keys())
        cur = keys.index(g["cap_type"]) if g["cap_type"] in keys else 0
        choice, ok = QInputDialog.getItem(
            self, "Capacitor type", "Type for this group:", names, cur, False)
        if not ok:
            return
        grp = self._capm_group_model(g["key"])
        new = keys[names.index(choice)]
        grp.cap_type = new
        # The library package key depends on the type.
        if new in ("tant_mno2", "tant_polymer") and not (
                grp.package or "") in ("A", "B", "C", "D", "E", "V", "X"):
            grp.package = "D"
        self._capm_commit()

    def _capm_set_package(self, g: dict) -> None:
        from fypa.acpdn.library import MLCC_ESL, TANT_ESL

        t = g["cap_type"]
        if t in ("tant_mno2", "tant_polymer"):
            options = list(TANT_ESL)
        elif t in ("al_elec", "al_polymer"):
            options = ["D5", "D6.3", "D8", "D10", "D12.5", "D16"]
        else:
            options = list(MLCC_ESL)
        cur = options.index(g["package"]) if g["package"] in options else 0
        choice, ok = QInputDialog.getItem(
            self, "Package", "Library package for this group:", options, cur,
            False)
        if not ok:
            return
        self._capm_group_model(g["key"]).package = choice
        self._capm_commit()

    def _capm_model_menu(self, g: dict, pos=None) -> None:
        menu = QMenu(self)
        grp = self._ac_setup().groups.get(g["key"])
        lib = menu.addAction("Library default")
        lib.setCheckable(True)
        lib.setChecked(grp is None or grp.active < 0)
        lib.triggered.connect(lambda: self._capm_activate(g["key"], -1))
        if grp is not None:
            for i, m in enumerate(grp.models):
                txt = (f"{m.name} - {m.esl_h * 1e9:.3g} nH, "
                       f"{m.esr_ohm * 1e3:.3g} mΩ"
                       + (f", {m.cost:g}" if m.cost is not None else "")
                       + (" (includes mounting)" if m.includes_mounting
                          else ""))
                act = menu.addAction(txt)
                act.setCheckable(True)
                act.setChecked(grp.active == i)
                act.triggered.connect(
                    lambda _c=False, i=i: self._capm_activate(g["key"], i))
        menu.addSeparator()
        menu.addAction("Import vendor model (.s2p / .s1p / SPICE)…") \
            .triggered.connect(lambda: self._capm_import_model(g))
        menu.addAction("Derating for this group…").triggered.connect(
            lambda: self._capm_derating(g))
        menu.addAction("Add candidate model…").triggered.connect(
            lambda: self._capm_add_candidate(g))
        if grp is not None and grp.active_model() is not None:
            am = grp.active_model()
            mount = menu.addAction("Model already includes mounting")
            mount.setCheckable(True)
            mount.setChecked(am.includes_mounting)
            mount.setToolTip("For a measured or vendor model taken on a "
                             "fixture that includes pads and vias, so the "
                             "mounting inductance is not counted twice.")
            mount.triggered.connect(lambda c: self._capm_toggle_mount(
                g["key"], c))
            menu.addAction("Remove this candidate").triggered.connect(
                lambda: self._capm_remove_active(g["key"]))
        if grp is not None and (grp.cap_type or grp.package):
            menu.addAction("Use the detected type and package").triggered \
                .connect(lambda: self._capm_clear_type(g["key"]))
        menu.addSeparator()
        menu.addAction("Compare candidates on the Impedance tab").setEnabled(
            False)
        if pos is None:
            from PySide6.QtGui import QCursor
            pos = QCursor.pos()
        menu.exec(pos)

    def _capm_import_model(self, g: dict) -> None:
        """Add a vendor model file as a candidate model and use it."""
        from fypa.acpdn.library import ModelChoice
        from fypa.acpdn.model_import import import_file

        path, _ = QFileDialog.getOpenFileName(
            self, "Import capacitor model", "",
            "Capacitor models (*.s2p *.s1p *.lib *.mod *.cir *.sp *.sub "
            "*.txt);;All files (*)")
        if not path:
            return
        try:
            m = import_file(path, read_model_text(path))
        except (OSError, ValueError, np.linalg.LinAlgError) as e:
            QMessageBox.warning(self, "Import failed", plain(str(e)))
            return
        c, l_h, esr = m.estimates()
        grp = self._capm_group_model(g["key"])
        grp.models.append(ModelChoice(
            name=m.name, esl_h=l_h or 0.0, esr_ohm=esr or 0.0,
            note=f"{m.kind}, C ≈ {(c or 0) * 1e6:.3g} µF",
            table_f=[float(x) for x in m.freqs_hz],
            table_re=[float(x.real) for x in m.z],
            table_im=[float(x.imag) for x in m.z],
            source_file=Path(path).name,
            # Vendor fixtures are de-embedded to the part's terminals; the
            # board's mounting is still added.
            includes_mounting=False))
        grp.active = len(grp.models) - 1
        self._capm_commit()
        msg = (f"Imported {m.name} ({m.kind}, {len(m.freqs_hz)} points)"
               + (f" - {len(m.warnings)} element(s) ignored"
                  if m.warnings else "") + ".")
        self.statusBar().showMessage(msg, 10000)
        if c and g.get("capacitance_f") and \
                abs(c / g["capacitance_f"] - 1) > 0.5:
            QMessageBox.information(
                self, "Check the model",
                plain(f"The imported model reads about {c * 1e6:.3g} µF at its "
                f"lowest frequency; the group is {g['capacitance_f'] * 1e6:.3g}"
                " µF. Check it is the right part (or bias condition)."))

    def _capm_derating(self, g: dict) -> None:
        from fypa.acpdn.derate import DIELECTRICS
        grp = self._capm_group_model(g["key"])
        d = g.get("derating")
        cur = [
            grp.dielectric or g.get("dielectric") or "",
            "" if grp.rated_v is None else f"{grp.rated_v:g}",
            "" if grp.dc_bias_pct is None else f"{grp.dc_bias_pct:g}",
            f"{grp.temp_pct:g}", f"{grp.ageing_pct:g}",
            "" if grp.tolerance_pct is None else f"{grp.tolerance_pct:g}",
        ]
        hint = (f"Now: {d.note}." if d is not None and d.note else "")
        text, ok = QInputDialog.getText(
            self, "Derating for this group",
            plain("Dielectric (" + "/".join(DIELECTRICS) + "), rated voltage (V), "
            "DC-bias loss at this rail's voltage (%, from the vendor's curve; "
            "empty = FYPA's estimate), temperature loss (%), ageing "
            "loss (%), tolerance (±%) - comma separated, empty fields keep "
            f"the default.\n{hint}"),
            text=", ".join(cur))
        if not ok:
            return
        parts = [p.strip() for p in text.split(",")] + [""] * 6
        try:
            diel = parts[0].upper() or None
            if diel is not None and diel not in DIELECTRICS:
                raise ValueError(f"dielectric {parts[0]!r} not known")

            def _opt(t):
                return None if not t else self._parse_settings_value(t)
            grp.dielectric = diel
            grp.rated_v = _opt(parts[1])
            grp.dc_bias_pct = _opt(parts[2])
            grp.temp_pct = _opt(parts[3]) or 0.0
            grp.ageing_pct = _opt(parts[4]) or 0.0
            grp.tolerance_pct = _opt(parts[5])
            for v in (grp.dc_bias_pct, grp.temp_pct, grp.ageing_pct):
                if v is not None and not 0 <= v < 100:
                    raise ValueError("percentages must be 0 to <100")
        except ValueError as e:
            QMessageBox.warning(self, "Invalid value", plain(str(e)))
            return
        self._capm_commit()

    def _capm_activate(self, key: str, index: int) -> None:
        self._capm_group_model(key).active = index
        self._capm_commit()

    def _capm_toggle_mount(self, key: str, checked: bool) -> None:
        m = self._capm_group_model(key).active_model()
        if m is not None:
            m.includes_mounting = bool(checked)
            self._capm_commit()

    def _capm_remove_active(self, key: str) -> None:
        grp = self._capm_group_model(key)
        if 0 <= grp.active < len(grp.models):
            grp.models.pop(grp.active)
        grp.active = -1
        self._capm_commit()

    def _capm_clear_type(self, key: str) -> None:
        grp = self._capm_group_model(key)
        grp.cap_type = None
        grp.package = None
        self._capm_commit()

    def _capm_add_candidate(self, g: dict) -> None:
        from fypa.acpdn.library import ModelChoice

        existing = g.get("group")
        n_existing = len(existing.models) if existing is not None else 0
        text, ok = QInputDialog.getText(
            self, "Add candidate model",
            "Name, ESL (nH), ESR (mΩ), optional unit cost and optional "
            "capacitance (µF, for a part of another value in the same "
            "footprint), separated by commas - e.g.  GRM155R61A105, 0.35, "
            "12, 0.006, 1",
            text=(f"Candidate {n_existing + 1}, "
                  f"{(g['esl_h'] or 0) * 1e9:.3g}, "
                  f"{(g['esr_ohm'] or 0) * 1e3:.3g}"))
        if not ok or not text.strip():
            return
        parts = [p.strip() for p in text.split(",")]
        try:
            name = parts[0] or "Candidate"
            esl = self._parse_settings_value(parts[1]) * 1e-9
            esr = self._parse_settings_value(parts[2]) * 1e-3
            cost = (self._parse_settings_value(parts[3])
                    if len(parts) > 3 and parts[3] else None)
            cap_f = (self._parse_settings_value(parts[4]) * 1e-6
                     if len(parts) > 4 and parts[4] else None)
            if esl < 0 or esr < 0 or (cap_f is not None and cap_f <= 0):
                raise ValueError
        except (IndexError, ValueError):
            QMessageBox.warning(self, "Invalid model",
                                "Expected: name, ESL in nH, ESR in mΩ "
                                "[, cost].")
            return
        grp = self._capm_group_model(g["key"])
        grp.models.append(ModelChoice(name=name, esl_h=esl, esr_ohm=esr,
                                      cost=cost, capacitance_f=cap_f))
        grp.active = len(grp.models) - 1
        self._capm_commit()

    def _on_capm_double_click(self, row: int, col: int) -> None:
        g = self._capm_group_at(row)
        if g is None:
            return
        if col == _GC["ESL (nH)"]:
            self._capm_set_value(g, "esl")
        elif col == _GC["ESR (mΩ)"]:
            self._capm_set_value(g, "esr")
        elif col == _GC["Cost"]:
            self._capm_set_value(g, "cost")
        elif col == _GC["Type"]:
            self._capm_set_type(g)
        elif col == _GC["Package"]:
            self._capm_set_package(g)
        elif col == _GC["C eff (µF)"]:
            self._capm_derating(g)
        elif col == _GC["Model"]:
            self._capm_model_menu(g)

    def _on_capm_context_menu(self, pos) -> None:
        row = self.capm_table.rowAt(pos.y())
        g = self._capm_group_at(row) if row >= 0 else None
        if g is None:
            return
        self._capm_model_menu(g, self.capm_table.viewport().mapToGlobal(pos))

    def _on_capm_groupby_changed(self, _index: int = 0) -> None:
        value = self.capm_groupby_combo.currentData()
        setup = self._ac_setup()
        if value and value != setup.group_by:
            setup.group_by = value
            self._capm_commit()

    # --- import / export ------------------------------------------------------------

    def _on_capm_export(self) -> None:
        setup = self._ac_setup()
        doc = {"kind": "fypa-cap-models", "version": 1,
               "group_by": setup.group_by,
               "groups": {k: g.to_dict() for k, g in setup.groups.items()
                          if g.has_settings()}}
        path, _ = QFileDialog.getSaveFileName(
            self, "Export capacitor models", "capacitor-models.json",
            "Capacitor models (*.json)")
        if not path:
            return
        try:
            Path(path).write_text(json.dumps(doc, indent=2), encoding="utf-8")
        except OSError as e:
            QMessageBox.warning(self, "Export failed", plain(str(e)))
            return
        self.statusBar().showMessage(
            f"Exported {len(doc['groups'])} group model(s) to {path}.", 8000)

    def _on_capm_import(self) -> None:
        from fypa.acpdn.library import GroupModel

        path, _ = QFileDialog.getOpenFileName(
            self, "Import capacitor models", "", "Capacitor models (*.json)")
        if not path:
            return
        try:
            doc = json.loads(read_model_text(path))
            if not isinstance(doc, dict) or doc.get("kind") != \
                    "fypa-cap-models":
                raise ValueError("not a FYPA capacitor-models file")
            groups = {str(key): GroupModel.from_dict(str(key), gd)
                      for key, gd in (doc.get("groups") or {}).items()
                      if isinstance(gd, dict)}
            for g in groups.values():
                if not all(0.0 <= v <= 100.0 for v in (
                        g.dc_bias_pct or 0.0, g.temp_pct, g.ageing_pct)):
                    raise ValueError(f"a derating of {g.key} is not 0 to 100 %")
        except (OSError, ValueError, TypeError, AttributeError, OverflowError,
                RecursionError) as e:
            QMessageBox.warning(self, "Import failed", plain(str(e)))
            return
        setup = self._ac_setup()
        setup.groups.update(groups)
        self._capm_commit()
        self.statusBar().showMessage(f"Imported {len(groups)} group model(s).", 8000)

    # --- the library view ---------------------------------------------------------

    def _fill_capm_library_table(self) -> None:
        from fypa.acpdn.library import CAP_TYPES, library_rows, package_label

        rows = library_rows()
        table = self.capm_lib_table
        table.setRowCount(len(rows))
        for r, row in enumerate(rows):
            cells = (
                CAP_TYPES.get(row["type"], row["type"]),
                package_label(row["type"], row["package"])
                if row["package"] != "-" else "-",
                f"{row['esl_nh']:.3g}",
                row["esr"],
                _src_title(row["source"]),
                _src_title(row["esr_source"]),
                row["confidence"],
                "; ".join(row["alternatives"]) or "-",
            )
            for c, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if c == 4 and row["source"].url:
                    item.setToolTip(plain(row["source"].url))
                if c == 5 and row["esr_source"].url:
                    item.setToolTip(plain(row["esr_source"].url))
                table.setItem(r, c, item)
        table.resizeColumnsToContents()


def _src_title(src) -> str:
    if src.key == "estimate":
        return "Estimate (no primary source)"
    return src.title

"""The board summary uses the same pin measurements as Nodes."""

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QComboBox, QFrame, QHBoxLayout, QLabel, QToolButton, QVBoxLayout

from fypa.viewer.chevrons import ChevronToolButton
from fypa.viewer.plain_text import plain


def _key(row):
    return (row.get("net"), row.get("terminal"), row.get("role"), row.get("x_mm"), row.get("y_mm"))


class BoardResults(QFrame):
    def __init__(self, win):
        super().__init__()
        self.w = win
        self.rows = []
        self.nodes = {}
        self.source = None
        self.node_rows = None
        self.warning = ""
        self.choice = QComboBox()
        self.choice.setMinimumContentsLength(12)
        self.choice.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.choice.setAccessibleName("Visible source or load")
        self.choice.currentIndexChanged.connect(self.describe)
        self.summary = QLabel()
        self.summary.setMinimumWidth(0)
        self.summary.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 2, 4, 2)
        top = QHBoxLayout()
        layout.addLayout(top)
        self.expand = ChevronToolButton()
        self.expand.setText("Results")
        self.expand.setCheckable(True)
        top.addWidget(self.expand)
        top.addWidget(self.summary, 1)
        self.detail = QFrame()
        row = QHBoxLayout(self.detail)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.choice, 1)
        for label, fn in [("Locate", self.locate), ("Nodes", self.open_nodes)]:
            btn = QToolButton()
            btn.setText(label)
            btn.clicked.connect(fn)
            row.addWidget(btn)
        layout.addWidget(self.detail)
        self.detail.hide()
        self.expand.toggled.connect(self.detail.setVisible)
        self.hide()

    def locate(self):
        if self.choice.currentIndex() >= 0:
            row = self.rows[self.choice.currentIndex()]
            self.w._jump_to_node(self.nodes.get(_key(row), row))

    def open_nodes(self):
        self.w.tabs.setCurrentIndex(self.w._nodes_tab_index)

    def refresh(self, show, mode):
        self.setVisible(show)
        if not show:
            self.nodes.clear()
            self.source = None
            self.node_rows = None
            self.rows.clear()
            return
        cache = self.w._marker_hover_index_cache or {}
        info = self.w.solution.solver_info or {}
        self.warning = ""
        if mode == "Temperature":
            if info.get("thermal_clamped"):
                self.warning += "Temperature rise capped. "
            if info.get("thermal_converged") is False:
                self.warning += "Thermal solve did not converge. "
        rows = cache.get("rows", [])
        # Two inputs: the markers on show, and the node rows, which are rebuilt
        # when "Reference to source return" is toggled.
        shown = self.rows if self.source is rows else [
            r for r in rows if r.get("role") in ("SOURCE", "SINK")]
        node_rows = self.w._get_or_compute_node_rows() if shown else None
        if self.source is not rows or self.node_rows is not node_rows:
            self.source = rows
            self.node_rows = node_rows
            self.rows = shown
            self.nodes = {_key(r): r for r in node_rows or ()}
            prev = self.choice.currentText()
            with QSignalBlocker(self.choice):
                self.choice.clear()
                for r in self.rows:
                    node = self.nodes.get(_key(r), {})
                    self.choice.addItem(f"{r['label']}  {r.get('net', '')}  {node.get('pad', '')}")
                self.choice.setCurrentIndex(max(0, self.choice.findText(prev)))
        self.describe()

    def describe(self):
        self.w._gl_viewer.update()
        if self.w._solve_stale:
            self.summary.setText("Results are out of date. Run again to update values.")
        elif self.choice.currentIndex() < 0:
            self.summary.setText(plain(self.warning or "No visible source or load"))
        else:
            r = self.rows[self.choice.currentIndex()]
            node = self.nodes.get(_key(r), {})
            net = r.get("net", "")
            rail = next(
                (rail for rail, nets in self.w._rail_to_members.items() if net in nets), net
            )
            parts = [r["label"], rail, net if net != rail else ""]
            if self.w._whatif_view in ("swipe", "diff"):
                ref = self.w._board_reference_scenario()
                if ref:
                    pair = self.w._whatif_rows(ref)
                    rows = pair[1] if pair else []
                else:
                    rows = self.w._scenario_base_rows()
                earlier = next((row for row in rows if _key(row) == _key(r)), {})
                before, after = earlier.get("voltage"), node.get("voltage")
                mesh = self.w._scenario_mesh
                if before is not None and mesh is not None and self.w._source_ref_on():
                    # The scenario tables hold absolute voltages; ``after``
                    # is already on the Board's reference.
                    before -= mesh._source_return_offsets().get(net, 0.0)
                if before is not None and after is not None:
                    parts.extend((f"{'Reference' if ref else 'Base'} {before:.5g} V", f"Scenario {after:.5g} V",
                                  f"Δ {(after - before) * 1000:+.4g} mV"))
                    self.summary.setText(plain(self.warning + "  ·  ".join(p for p in parts if p)))
                    return
            for value, unit in [
                (node.get("voltage"), "V"),
                (node.get("drop"), "V drop"),
                (r.get("directive_current_a"), "A"),
            ]:
                if value is not None:
                    parts.append(f"{value:.5g} {unit}")
            self.summary.setText(plain(self.warning + "  ·  ".join(str(p) for p in parts if p)))

    def select_marker(self, marker):
        for i, row in enumerate(self.rows):
            if _key(row) == _key(marker) and row["label"] == marker["label"]:
                self.choice.setCurrentIndex(i)
                break

    def markers(self):
        i = self.choice.currentIndex()
        if 0 <= i < len(self.rows):
            yield self.rows[i]
        yield from self.rows

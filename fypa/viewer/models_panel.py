"""Visibility groups for the component bodies, by board face."""

from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem


class ModelsPanel(QTreeWidget):
    def __init__(self):
        super().__init__()
        self.setHeaderHidden(True)
        self.setMaximumHeight(180)
        self.setUniformRowHeights(True)
        self.items = {}

    def populate(self, bodies):
        with QSignalBlocker(self):
            self.clear()
            self.items.clear()
            for side in ("top", "bottom"):
                group = QTreeWidgetItem(self, [side.title()])
                group.setFlags(group.flags() | Qt.ItemFlag.ItemIsAutoTristate)
                for name, (face, _mesh, approx) in sorted(bodies.items()):
                    if face == side:
                        item = QTreeWidgetItem(group, [name + (" (outline)" if approx else "")])
                        item.setCheckState(0, Qt.CheckState.Checked)
                        self.items[name] = item
                group.setHidden(group.childCount() == 0)

    def visible(self, name):
        return self.items[name].checkState(0) == Qt.CheckState.Checked

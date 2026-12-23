"""Text from a design is shown as text, never as HTML (fypa.viewer.plain_text)."""
import ast
from pathlib import Path

import pytest

pytest.importorskip("PySide6")

from PySide6.QtGui import Qt, QTextDocument

from fypa.viewer.plain_text import plain
from fypa.viewer.widgets import _esc

HOSTILE = "GND<img src='//server/share/x.png'>\nsecond & last"


@pytest.mark.parametrize("text", ["", "GND", "a & b", "|I| < 5 A", "x\ny", "R<5 and C>3"])
def test_ordinary_text_is_unchanged(text):
    assert plain(text) == text


def test_markup_is_drawn_as_written():
    text = plain(HOSTILE)
    assert Qt.mightBeRichText(text)
    doc = QTextDocument()
    doc.setHtml(text)
    assert doc.toPlainText() == HOSTILE
    assert "<img" not in text


def test_a_second_call_changes_nothing():
    once = plain(HOSTILE)
    assert plain(once) == once


def test_other_values_become_text():
    assert plain(None) == ""
    assert plain(5) == "5"
    assert plain(ValueError("bad")) == "bad"


def test_esc_closes_neither_kind_of_quote():
    assert "'" not in _esc("a'b\"c") and '"' not in _esc("a'b\"c")


# --- every place that shows text goes through plain() ----------------------

_BOXES = {"warning", "critical", "information", "question", "about"}
# These pass on a tooltip that Qt already holds, or HTML with escaped values.
_KNOWN = {
    ("board_mode_menu.py", "item.toolTip()"), ("canvas.py", "item.toolTip()"),
    ("whatif_panel.py", "text"), ("scale_pin.py", "self.bar.toolTip() + '\\nShift+drag to pin a value. Right-click to release.'"),
}


def _is_fixed(node) -> bool:
    """True for text written in the source itself."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.BinOp):
        return _is_fixed(node.left) and _is_fixed(node.right)
    if isinstance(node, ast.IfExp):
        return _is_fixed(node.body) and _is_fixed(node.orelse)
    if isinstance(node, ast.JoinedStr):
        return all(isinstance(v, ast.Constant) for v in node.values)
    return False


def _shown_text(call):
    func = call.func
    if isinstance(func, ast.Attribute):
        if func.attr in ("setToolTip", "setLabelText", "setInformativeText") and call.args:
            return call.args[-1]
        owner = func.value.id if isinstance(func.value, ast.Name) else ""
        if owner == "QMessageBox" and func.attr in _BOXES and len(call.args) > 2:
            return call.args[2]
        if owner == "QInputDialog" and func.attr.startswith("get") and len(call.args) > 2:
            return call.args[2]
    elif isinstance(func, ast.Name) and func.id == "QProgressDialog" and call.args:
        return call.args[0]
    return None


def test_tooltips_and_message_boxes_use_plain():
    root = Path(__file__).resolve().parents[1] / "fypa"
    missing = []
    for path in root.rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "PySide6" not in source:
            continue
        for call in ast.walk(ast.parse(source)):
            text = _shown_text(call) if isinstance(call, ast.Call) else None
            if text is None or _is_fixed(text):
                continue
            if (isinstance(text, ast.Call) and isinstance(text.func, ast.Name)
                    and text.func.id == "plain"):
                continue
            if (path.name, ast.unparse(text)) not in _KNOWN:
                missing.append(f"{path.name}:{text.lineno}: {ast.unparse(text)[:80]}")
    assert not missing, "wrap these in plain():\n" + "\n".join(missing)

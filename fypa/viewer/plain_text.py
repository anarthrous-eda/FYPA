"""Show text from a design file as text, not as HTML.

Qt's labels, tooltips and message boxes guess: text that looks like HTML is
drawn as HTML, and an image tag in it makes Qt open the file it names, on
another computer too. A net or part name, a file name and an error message can
all come from a design someone else made, so every such text goes through
:func:`plain` as the last step before Qt gets it. Text that is HTML on purpose
uses :func:`~fypa.viewer.widgets._esc` on each value put into it instead.
"""
from __future__ import annotations

from html import escape

from PySide6.QtGui import Qt


class _Checked(str):
    """Text :func:`plain` has seen, so that a second call leaves it alone."""

    __slots__ = ()


def plain(text) -> str:
    """*text*, in a form Qt draws exactly as written. Ordinary text comes back
    unchanged; only text that Qt would take for HTML is wrapped and escaped."""
    if isinstance(text, _Checked):
        return text
    text = "" if text is None else str(text)
    if Qt.mightBeRichText(text):
        text = f"<qt>{escape(text)}</qt>".replace("\n", "<br>")
    return _Checked(text)

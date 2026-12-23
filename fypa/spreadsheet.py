"""Text from a design in a CSV file or a copied table.

A spreadsheet runs a cell that starts with = + - or @ as a formula, and net,
part and probe names come from whoever drew the design.
"""
from __future__ import annotations

import re

# Text Excel would turn into a number, a date or a time: a leading zero
# (0603), or digits joined by - / : or an exponent (1-4, 1/2, 10:30, 1E5).
_COERCED = re.compile(r"0\d[\d.]*|\d[\d.]*(?:[-/:eE][\d.]+)+")
# Where a semicolon separates the cells of a CSV file, as it does for Excel
# in much of Europe, this starts a formula in the next cell.
_NEXT_CELL = re.compile(r";\s*[=+\-@]")
# The longest text that a formula may hold between quotes.
_MAX_LITERAL = 255


def excel_text(text: str) -> str:
    """``text`` as Excel will keep it. A cell Excel would read as a formula
    (a leading = + - @, as in the net +3V3) or coerce (0603, 1-4) becomes
    the formula ``="…"``, whose value is the text; a number, and anything
    Excel leaves alone, is returned unchanged."""
    t = text.strip()
    if len(t) < 2:
        return text         # "", "-", a single digit: all safe
    coerced = _COERCED.fullmatch(t) is not None
    if not coerced:
        try:
            float(t)
            return text     # a number stays a number
        except ValueError:
            pass
    # A leading quote mark is taken off when a copied table is pasted.
    if coerced or t[0] in '=+-@"' or _NEXT_CELL.search(t):
        quoted = " ".join(text.split()).replace('"', '""')
        if len(quoted) > _MAX_LITERAL:
            return "'" + text
        return f'="{quoted}"'
    return text

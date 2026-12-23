"""Names from a design in CSV files and copied tables."""
import csv
import io

import pytest

from fypa.fyta_export import PartRow, parts_csv
from fypa.spreadsheet import excel_text
from fypa.whatif_vias import AddedVia, export_text


@pytest.mark.parametrize("text", [
    '=HYPERLINK("http://a","b")', "+3V3", "-5V", "@SUM(A1)", '"=1+1"', "x;=1+1;y",
    "x; @a", "0603", "1-4"])
def test_text_a_spreadsheet_would_run_or_change_is_quoted(text):
    out = excel_text(text)
    assert out.startswith('="') and out.endswith('"')
    assert out[2:-1].replace('""', '"') == text


@pytest.mark.parametrize("text", ["GND", "U1; U2", "-1.5", "1e-3", "", "-", "a=b"])
def test_ordinary_text_is_left_alone(text):
    assert excel_text(text) == text


def test_long_text_is_not_put_in_a_formula():
    assert excel_text("=" + "a" * 300).startswith("'=")


def test_added_vias_export():
    via = AddedVia(1.0, 1.0, "=1+1", 1, 32, 0.5, 0.25)
    names = {1: "Top", 32: "@x"}
    row = next(csv.DictReader(io.StringIO(export_text([via], [1, 32], names))))
    assert row["Net"] == '="=1+1"' and row["End layer"] == '="@x"'
    raw = next(csv.DictReader(io.StringIO(export_text([via], [1, 32], names, excel=False))))
    assert raw["Net"] == "=1+1"


def test_heat_for_fyta_keeps_rail_names():
    rows = [PartRow(designator=d, rail="+3V3", kind="load") for d in ("U1", "=1+1", "+a(b)")]
    out = list(csv.DictReader(io.StringIO(parts_csv(rows))))
    assert [r["Designator"] for r in out] == ["U1", "'=1+1", "'+a(b)"]
    assert {r["Rail"] for r in out} == {"+3V3"}

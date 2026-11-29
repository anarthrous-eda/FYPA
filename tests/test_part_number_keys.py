"""User-editable list of parameter names a capacitor part number is read
from: identification, the persisted preference and the Settings list editor."""
from __future__ import annotations

import os

import pytest

pytest.importorskip("PySide6")
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from fypa.caploop.identify import DEFAULT_PART_NUMBER_KEYS  # noqa: E402
from tests.test_caploop_identify import _comp, _identify, \
    _standard_cap_project  # noqa: E402


@pytest.fixture(scope="module")
def qapp():
    yield QApplication.instance() or QApplication([])


def test_identify_reads_part_number_from_the_given_keys():
    proj = _standard_cap_project(pcb_components=(
        _comp("C1", params={"Part Name": "CL05A104KA5NNNC",
                            "Order Code": "ABC-123"}),))
    assert _identify(proj)[0].part_number == "CL05A104KA5NNNC"
    assert _identify(proj, part_number_keys=["order code"])[0].part_number \
        == "ABC-123"
    assert _identify(proj, part_number_keys=[])[0].part_number is None


def test_part_number_keys_preference_round_trip():
    from fypa.viewer.prefs import load_part_number_keys, save_part_number_keys
    assert load_part_number_keys() == list(DEFAULT_PART_NUMBER_KEYS)
    save_part_number_keys([" Order Code ", "MPN", "mpn", ""])
    assert load_part_number_keys() == ["Order Code", "MPN"]
    save_part_number_keys([])               # every name removed: honoured
    assert load_part_number_keys() == []
    save_part_number_keys(None)             # forget: back to the default
    assert load_part_number_keys() == list(DEFAULT_PART_NUMBER_KEYS)


def test_string_list_editor_add_remove_reset(qapp):
    from fypa.viewer.string_list_editor import StringListEditor
    ed = StringListEditor(["MPN", "PN"], defaults=["MPN"])
    seen: list[list[str]] = []
    ed.changed.connect(seen.append)

    ed.add_edit.setText("  Part Name ")
    ed._add_from_edit()
    assert ed.items() == ["MPN", "PN", "Part Name"]
    ed.add_edit.setText("pn")               # duplicate: not added again
    ed._add_from_edit()
    assert ed.items() == ["MPN", "PN", "Part Name"]
    ed._remove_row(1)
    assert ed.items() == ["MPN", "Part Name"]
    assert ed.reset_btn is not None
    ed.reset_btn.click()
    assert ed.items() == ["MPN"]
    assert seen == [["MPN", "PN", "Part Name"], ["MPN", "Part Name"], ["MPN"]]

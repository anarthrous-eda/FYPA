"""The Shift measure and the probe bar's layout, as FYTA's board readout.

Holding Shift over the 2D board anchors a line; while it is held the probe
bar adds the cursor's offset from it (dx, dy) and, in Voltage or Voltage
Drop mode, the voltage difference (Δ). The bar's items are joined by " · ".
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest


class _GL:
    def __init__(self):
        self.line = None

    def set_measurement_line(self, x0, y0, x1, y1):
        self.line = (x0, y0, x1, y1)

    def clear_measurement_line(self):
        self.line = None


class _Label:
    def __init__(self):
        self.text = ""

    def setText(self, text):  # noqa: N802 - Qt name
        self.text = text


@pytest.fixture
def host():
    """Just enough of the viewer for the measure's methods: a voltage
    field V = x / 10 everywhere on the board."""
    import fypa.altium_viewer as V
    P = V.PdnViewer
    h = SimpleNamespace(
        metadata={}, _editor_mode=False, _measure_anchor_xy=None,
        _gl_viewer=_GL(), probe_label_widget=_Label(),
        view_3d_box=SimpleNamespace(isChecked=lambda: False),
        mode_combo=SimpleNamespace(currentText=lambda: "Voltage"),
        _PROBE_SEP=P._PROBE_SEP)
    h._measure_allowed = lambda: P._measure_allowed(h)
    h._on_shift_released = lambda: P._on_shift_released(h)
    h._voltage_at_world = lambda x, y: x / 10.0
    h.bits = lambda x, y, v: P._measure_bits(h, x, y, v)
    h.line = lambda x, y, bits: P._set_probe_line(h, x, y, bits)
    return h


def test_no_measure_no_words(host):
    assert host.bits(3.0, 4.0, 0.3) == []
    assert host._gl_viewer.line is None


def test_offset_and_voltage_difference_from_the_anchor(host):
    host._measure_anchor_xy = (1.0, 2.0)
    assert host.bits(4.0, 1.5, 0.4) == ["dx +3.000  dy -0.500 mm", "Δ +0.3 V"]
    assert host._gl_viewer.line == (1.0, 2.0, 4.0, 1.5)
    # Off copper at the cursor: the difference is unknown, the offset is not.
    assert host.bits(4.0, 1.5, None) == ["dx +3.000  dy -0.500 mm", "Δ n/a"]


def test_offset_alone_outside_the_voltage_modes(host):
    host.mode_combo = SimpleNamespace(currentText=lambda: "Current Density")
    host._measure_anchor_xy = (0.0, 0.0)
    assert host.bits(1.25, -2.0, 7.0) == ["dx +1.250  dy -2.000 mm"]


@pytest.mark.parametrize("why", ["3d", "editor", "closed"])
def test_ended_where_it_is_not_allowed(host, why):
    host._measure_anchor_xy = (0.0, 0.0)
    host._gl_viewer.line = (0.0, 0.0, 0.0, 0.0)
    if why == "3d":
        host.view_3d_box = SimpleNamespace(isChecked=lambda: True)
    elif why == "editor":
        host._editor_mode = True
    else:
        host.metadata = None
    assert host.bits(1.0, 1.0, 0.1) == []
    assert host._measure_anchor_xy is None and host._gl_viewer.line is None


def test_probe_line_is_joined_as_fytas_readout(host):
    host.line(12.3456, -0.5, ["Top Layer", "Voltage 3.2987 V", "", "net +3V3"])
    assert host.probe_label_widget.text == (
        "x 12.346  y -0.500 mm   ·   Top Layer   ·   Voltage 3.2987 V   ·   net +3V3")


def test_marker_and_via_items_read_without_equals_signs():
    import fypa.altium_viewer as V
    P = V.PdnViewer
    sink = {"role": "SINK", "label": "U3", "current_a": 0.5,
            "directive_current_a": 1.5, "terminal_pin_count": 3}
    assert P._format_marker_hover_text(None, sink) == "SINK U3 0.5 A (1.5 A total)"
    src = {"role": "SOURCE", "label": "U1", "current_a": 2.0,
           "directive_current_a": 2.0, "terminal_pin_count": 1, "pending": True}
    assert P._format_marker_hover_text(None, src) == (
        "SOURCE U1 ≈ 2 A (rail load) [pending - Solve]")
    assert P._format_via_hover_text(None, {"current": 1.5, "v_top": 0.987}) == (
        "via 1.5 A, 0.987 V")
    assert P._format_via_hover_text(None, {}) == ""

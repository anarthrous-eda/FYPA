"""Phase 7 model depth: derating, frequency-dependent ESR, vendor model
import, series parts and the tolerance envelope."""
from __future__ import annotations

import math

import numpy as np
import pytest
import shapely.geometry as g

from fypa.acpdn import derate, network
from fypa.acpdn.cavity import Physics, PortSpec, build_cavity
from fypa.acpdn.model_import import from_s2p, from_spice, import_file


# --- derating -------------------------------------------------------------------

def test_detect_dielectric():
    assert derate.detect_dielectric({"Comment": "100nF 10V X7R 0402"}) == "X7R"
    assert derate.detect_dielectric({"Value": "1nF NP0"}) == "C0G"
    assert derate.detect_dielectric({"Description": "C0G 50V"}) == "C0G"
    assert derate.detect_dielectric({"Comment": "100nF"}) is None


def test_dc_bias_estimate_hits_the_published_anchors():
    # 0.1 µF 10 V X7R at 10 V: about 25 % lost in 0402, 70 % in 0201.
    d402 = derate.derate("mlcc", "0402", "X7R", 10.0, 10.0)
    d201 = derate.derate("mlcc", "0201", "X7R", 10.0, 10.0)
    assert d402.dc_loss == pytest.approx(0.25, abs=0.01)
    assert d201.dc_loss == pytest.approx(0.70, abs=0.01)
    assert d402.factor == pytest.approx(0.75, abs=0.01)
    # Less bias, less loss.
    assert derate.derate("mlcc", "0402", "X7R", 3.3, 10.0).dc_loss < 0.1


def test_dc_bias_is_not_applied_where_it_does_not_exist():
    assert derate.derate("mlcc", "0402", "C0G", 10, 10).factor == 1.0
    assert derate.derate("tant_mno2", "D", None, 10, 16).factor == 1.0
    assert derate.derate("mlcc", "0402", "X7R", 10, 10,
                         enabled=False).factor == 1.0


def test_user_figures_replace_the_estimate():
    d = derate.derate("mlcc", "0402", "X7R", 3.3, 6.3, dc_bias_pct=40,
                      temp_pct=10, ageing_pct=5)
    assert d.dc_source == "user"
    assert d.factor == pytest.approx(0.6 * 0.9 * 0.95)


def test_rating_is_assumed_when_missing():
    d = derate.derate("mlcc", "0603", "X5R", 3.3, None)
    assert d.rated_assumed and d.rated_v == 6.3
    assert "rating assumed" in d.note


def test_dielectric_loss_raises_low_frequency_esr():
    w = 2 * math.pi * np.array([1e3, 1e8])
    b = network.Branch("C", 0, "cap", 1e-6, 0.01, 1e-9, df=0.02)
    z = b.impedance(w)
    assert z[0].real == pytest.approx(0.01 + 0.02 / (w[0] * 1e-6))
    assert z[1].real == pytest.approx(0.01, rel=0.05)


# --- vendor model import ------------------------------------------------------------

def _rlc(f, c=1e-6, esr=0.01, esl=0.5e-9):
    w = 2 * math.pi * f
    return esr + 1j * (w * esl - 1 / (w * c))


def _s2p_text(f, z, fixture, z0=50.0):
    if fixture == "series":
        s21 = 2 * z0 / (2 * z0 + z)
    else:
        s21 = 2 * z / (2 * z + z0)
    lines = ["! test part", "# Hz S RI R 50"]
    for fi, s in zip(f, s21):
        lines.append(f"{fi:.6e} 0 0 {s.real:.12e} {s.imag:.12e} "
                     f"{s.real:.12e} {s.imag:.12e} 0 0")
    return "\n".join(lines)


@pytest.mark.parametrize("fixture", ["series", "shunt"])
def test_s2p_import_recovers_the_part(fixture):
    f = np.logspace(3, 9, 61)
    z = _rlc(f)
    m = from_s2p(_s2p_text(f, z, fixture), "part")
    assert m.kind == f"s2p-{fixture}"
    assert np.allclose(m.z, z, rtol=1e-6)
    c, l_h, esr = m.estimates()
    assert c == pytest.approx(1e-6, rel=0.01)
    assert l_h == pytest.approx(0.5e-9, rel=0.05)
    assert esr == pytest.approx(0.01, rel=0.05)


def test_spice_subcircuit_is_solved():
    text = """* vendor model
.SUBCKT CAP1 1 2
R1 1 3 10m
L1 3 4 0.5n
C1 4 2 1u
K1 L1 L1 0.5
.ENDS CAP1
"""
    f = np.logspace(3, 9, 31)
    m = from_spice(text, freqs_hz=f)
    assert m.name == "CAP1"
    assert np.allclose(m.z, _rlc(f), rtol=1e-6)
    assert any("K1" in w for w in m.warnings)


def test_import_file_dispatches_on_extension():
    f = np.logspace(3, 9, 11)
    m = import_file("C:/x/GRM155.s2p", _s2p_text(f, _rlc(f), "shunt"))
    assert m.name == "GRM155"
    with pytest.raises(ValueError):
        import_file("x.xyz", "nothing")


def test_table_branch_uses_the_imported_curve():
    f = np.logspace(3, 9, 61)
    z = _rlc(f)
    b = network.Branch("C", 0, "cap", l_h=0.0, table_f=tuple(f),
                       table_z=tuple(z))
    w = 2 * math.pi * np.array([1e5, 1e7])
    assert np.allclose(b.impedance(w), _rlc(np.array([1e5, 1e7])),
                       rtol=0.02)


# --- series parts ---------------------------------------------------------------------

def test_series_branch_joins_two_islands():
    """A regulator on one copper island and a load on another, joined by a
    sense resistor: without the series part the load never sees the
    regulator; with it, the low-frequency floor is VRM + R."""
    from fypa.acpdn.network import SeriesModel
    from fypa.acpdn.vrm import VrmModel

    two = g.MultiPolygon([g.box(0, 0, 20, 20), g.box(30, 0, 50, 20)])
    m = build_cavity(two, Physics(h_mm=0.1),
                     [PortSpec("vrm", ((5.0, 5.0),), 0.3, "vrm"),
                      PortSpec("probe", ((40.0, 5.0),), 0.3, "probe"),
                      PortSpec("sa", ((18.0, 10.0),), 0.3, "series"),
                      PortSpec("sb", ((32.0, 10.0),), 0.3, "series")],
                     level="quasi")
    f = np.array([1e3])
    w = 2 * math.pi * f
    z = m.z_matrix(f, "quasi")
    vrm = network.Branch("VRM", m.alias["vrm"], "vrm",
                         vrm=VrmModel(kind="rl", r_ohm=0.001, l_h=1e-12))
    ser = network.Branch("R1", m.alias["sa"], "series", port2=m.alias["sb"],
                         series=SeriesModel(kind="rl", r_ohm=0.010,
                                            l_h=1e-12))
    p = [m.alias["probe"]]
    without = network.reduce_to_probes(z, [vrm], p, w)[0, 0, 0]
    with_r = network.reduce_to_probes(z, [vrm, ser], p, w)[0, 0, 0]
    assert abs(without) > 1.0                       # the plane C only
    # VRM 1 mΩ + R 10 mΩ, plus the planes' own spreading resistance
    # between the small ports (two 35 µm sheets, a few mΩ).
    assert 0.011 < abs(with_r) < 0.02
    assert with_r.real == pytest.approx(abs(with_r), rel=0.01)


def test_bead_model_peaks_at_its_resistance():
    from fypa.acpdn.network import SeriesModel
    bead = SeriesModel(kind="bead", r_ohm=0.05, l_h=1e-6, r_ac_ohm=600,
                       c_par_f=1e-12)
    f0 = 1 / (2 * math.pi * math.sqrt(1e-6 * 1e-12))
    z = bead.impedance(2 * math.pi * np.array([1e3, f0]))
    assert abs(z[0]) == pytest.approx(0.05, rel=0.01)
    assert abs(z[1]) == pytest.approx(600, rel=0.01)


# --- tolerance --------------------------------------------------------------------

def test_lumped_tolerance_envelope_brackets_the_curve():
    from fypa.acpdn.rail import CapInput, RailInputs, analyse
    from fypa.acpdn.setup import Probe, RailAc

    caps = [CapInput(f"C{i}", 100e-9 * (i + 1), 0.5e-9, 0.02,
                     l_lumped_h=0.5e-9, tolerance_pct=20) for i in range(4)]
    inputs = RailInputs("VCC", 1.0, caps, [(Probe(name="U1"), None)], None,
                        None, c_plane_f=1e-9)
    res = analyse(inputs, RailAc(rail="VCC"), with_effect=True)
    f, lo, hi = res.tolerance
    z = np.abs(res.curves[0].z)
    assert np.all(lo <= z * (1 + 1e-9)) and np.all(hi >= z * (1 - 1e-9))
    assert np.max(hi / lo) > 1.05

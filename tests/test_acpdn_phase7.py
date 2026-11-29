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


def test_dc_bias_estimate_meets_the_published_anchors():
    # Not used in the fit: 0.1 µF 10 V X7R at its rated 10 V loses about
    # 25 % in 0402 and about 70 % in 0201 (RS DesignSpark, "Downsizing to
    # smaller MLCCs"). Within the formula's typical 10 points.
    d402 = derate.derate("mlcc", "0402", "X7R", 10.0, 10.0,
                         capacitance_f=0.1e-6)
    d201 = derate.derate("mlcc", "0201", "X7R", 10.0, 10.0,
                         capacitance_f=0.1e-6)
    assert d402.dc_loss == pytest.approx(0.25, abs=0.10)
    assert d201.dc_loss == pytest.approx(0.70, abs=0.10)
    assert d402.factor == pytest.approx(1.0 - d402.dc_loss)
    # Less bias, less loss.
    assert derate.derate("mlcc", "0402", "X7R", 3.3, 10.0,
                         capacitance_f=0.1e-6).dc_loss < 0.1


@pytest.mark.parametrize("package,dielectric,c_f,bias,rated,loss", [
    # The handoff's worked cases (design-review §3.3): the formula's own
    # values, pinned so a change to the constants is deliberate.
    ("0603", "X5R", 10e-6, 3.3, 10.0, 0.473),
    ("0402", "X5R", 10e-6, 3.3, 6.3, 0.759),
    ("0805", "X5R", 22e-6, 5.0, 6.3, 0.593),
    ("0402", "X7R", 0.1e-6, 3.3, 16.0, 0.041),
    ("1210", "X5R", 100e-6, 3.3, 6.3, 0.327),
])
def test_dc_bias_estimate_worked_cases(package, dielectric, c_f, bias,
                                       rated, loss):
    d = derate.derate("mlcc", package, dielectric, bias, rated,
                      capacitance_f=c_f)
    assert d.dc_source == "estimate"
    assert d.dc_loss == pytest.approx(loss, abs=0.005)
    assert d.low_confidence == ()


def test_dc_bias_grows_with_capacitance_in_the_same_case():
    # The point of the capacitance-aware estimate: a 10 µF loses far more
    # than a 1 µF in the same 0603 at the same bias and rating.
    small = derate.derate("mlcc", "0603", "X5R", 3.3, 10.0,
                          capacitance_f=1e-6)
    big = derate.derate("mlcc", "0603", "X5R", 3.3, 10.0,
                        capacitance_f=10e-6)
    assert big.dc_loss > 3 * small.dc_loss
    # A larger case for the same part loses less.
    assert derate.derate("mlcc", "1206", "X5R", 3.3, 10.0,
                         capacitance_f=10e-6).dc_loss < big.dc_loss
    # X7R holds up better than X5R.
    assert derate.derate("mlcc", "0603", "X7R", 3.3, 10.0,
                         capacitance_f=10e-6).dc_loss < big.dc_loss


def test_factor_at_rederates_a_candidate_of_another_value():
    d = derate.derate("mlcc", "0603", "X5R", 3.3, 10.0, capacitance_f=1e-6)
    assert d.factor_at(1e-6) == pytest.approx(d.factor)
    assert d.factor_at(10e-6) == pytest.approx(
        derate.derate("mlcc", "0603", "X5R", 3.3, 10.0,
                      capacitance_f=10e-6).factor)
    assert d.factor_at(None) == d.factor
    # A user figure is the vendor's number: kept for every candidate.
    u = derate.derate("mlcc", "0603", "X5R", 3.3, 10.0, capacitance_f=1e-6,
                      dc_bias_pct=30)
    assert u.factor_at(10e-6) == pytest.approx(0.7)


def test_dc_bias_estimate_flags_its_weak_spots():
    def reasons(**kw):
        args = {"cap_type": "mlcc", "package": "0603", "dielectric": "X7R",
                "bias_v": 3.3, "rated_v": 10.0, "capacitance_f": 1e-6}
        args.update(kw)
        d = derate.derate(**args)
        assert d.dc_source == "estimate"
        return " ".join(d.low_confidence)
    assert reasons() == ""
    assert "outside the fitted" in reasons(package="1812")
    assert "unknown" in reasons(package=None)
    assert "Y5V" in reasons(dielectric="Y5V")
    assert "above 100 V" in reasons(rated_v=250.0)
    assert "above the rating" in reasons(bias_v=12.0)
    d = derate.derate("mlcc", "1812", "Y5V", 30, 25, capacitance_f=1e-6)
    assert "low confidence" in d.note
    assert d.dc_loss <= 0.95


def test_new_dielectric_codes_are_detected():
    assert derate.detect_dielectric({"Comment": "10uF 6.3V X7T"}) == "X7T"
    assert derate.detect_dielectric({"Comment": "4.7uF X8L 16V"}) == "X8L"


def test_dc_bias_is_not_applied_where_it_does_not_exist():
    assert derate.derate("mlcc", "0402", "C0G", 10, 10,
                         capacitance_f=1e-9).factor == 1.0
    assert derate.derate("tant_mno2", "D", None, 10, 16,
                         capacitance_f=10e-6).factor == 1.0
    assert derate.derate("mlcc", "0402", "X7R", 10, 10, capacitance_f=1e-7,
                         enabled=False).factor == 1.0
    # No capacitance, nothing to estimate from.
    assert derate.derate("mlcc", "0402", "X7R", 3.3, 6.3).dc_source == "n/a"


def test_user_figures_replace_the_estimate():
    d = derate.derate("mlcc", "0402", "X7R", 3.3, 6.3, capacitance_f=1e-6,
                      dc_bias_pct=40, temp_pct=10, ageing_pct=5)
    assert d.dc_source == "user"
    assert d.factor == pytest.approx(0.6 * 0.9 * 0.95)


def test_rating_is_assumed_when_missing():
    d = derate.derate("mlcc", "0603", "X5R", 3.3, None, capacitance_f=1e-6)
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

@pytest.mark.parametrize("with_package", [False, True])
def test_lumped_tolerance_envelope_brackets_the_curve(with_package):
    """The envelope is drawn round the probe's own curve, so it carries the
    probe's via inductance and package exactly as the curve does."""
    from fypa.acpdn.rail import CapInput, PortInput, RailInputs, analyse
    from fypa.acpdn.setup import Probe, RailAc

    caps = [CapInput(f"C{i}", 100e-9 * (i + 1), 0.5e-9, 0.02,
                     l_lumped_h=0.5e-9, tolerance_pct=20) for i in range(4)]
    probe, port = Probe(name="U1"), None
    if with_package:
        probe.package_l_h, probe.package_c_f = 0.2e-9, 50e-9
        port = PortInput("U1", ((0.0, 0.0),), 0.3, l_via_h=0.3e-9)
    inputs = RailInputs("VCC", 1.0, caps, [(probe, port)], None,
                        None, c_plane_f=1e-9)
    res = analyse(inputs, RailAc(rail="VCC"), with_effect=True)
    f, lo, hi = res.tolerance
    z = np.abs(res.curves[0].z)
    assert np.all(lo <= z * (1 + 1e-9)) and np.all(hi >= z * (1 - 1e-9))
    assert np.max(hi / lo) > 1.05


# --- Touchstone Z / Y normalisation, table extrapolation ---------------------------

def test_touchstone_y_is_normalised_to_the_reference_resistance():
    """Touchstone 1.0 stores Y as y·R and Z as z/R; 2.0 stores both in
    siemens and ohms. A 10 mΩ part must read 10 mΩ from all four forms."""
    from fypa.acpdn.model_import import from_s1p
    from fypa.acpdn.vrm import parse_impedance_text

    files = {
        "v1 Y": "# Hz Y RI R 50\n1e3 5000 0\n1e6 5000 0\n",       # 100 S x 50
        "v1 Z": "# Hz Z RI R 50\n1e3 0.0002 0\n1e6 0.0002 0\n",   # 0.01 / 50
        "v2 Y": ("[Version] 2.0\n# Hz Y RI R 50\n[Number of Ports] 1\n"
                 "[Network Data]\n1e3 100 0\n1e6 100 0\n[End]\n"),
        "v2 Z": ("[Version] 2.0\n# Hz Z RI R 50\n[Number of Ports] 1\n"
                 "[Network Data]\n1e3 0.01 0\n1e6 0.01 0\n[End]\n"),
    }
    for name, text in files.items():
        m = from_s1p(text)
        assert abs(m.z[0]) == pytest.approx(0.01, rel=1e-9), name
        _f, re_, im_ = parse_impedance_text(text)
        assert re_[0] == pytest.approx(0.01, rel=1e-9), name


def test_imported_table_is_extended_as_c_below_and_l_above():
    """Outside its range a capacitor's table keeps rising as 1/ωC below
    and as ωL above, rather than holding its end values (optimistic)."""
    c, l_h, esr = 1e-6, 1e-9, 0.01
    f_tab = np.logspace(5, 8, 31)                 # 100 kHz to 100 MHz
    w_tab = 2 * math.pi * f_tab
    z_tab = esr + 1j * (w_tab * l_h - 1 / (w_tab * c))
    f = np.array([1e3, 1e4, 1e9, 1e10])
    w = 2 * math.pi * f
    z = network.table_impedance(f_tab, z_tab, w)
    exact = esr + 1j * (w * l_h - 1 / (w * c))
    # Below: the 1/ωC term dominates, so 1/f scaling of the end reactance
    # is within the end point's small ESL share of exact.
    assert np.allclose(np.abs(z[:2]), np.abs(exact[:2]), rtol=0.01)
    assert np.allclose(np.abs(z[2:]), np.abs(exact[2:]), rtol=0.01)
    assert np.all(z.real == pytest.approx(esr))
    # A table that ends inductive below (a regulator) falls to its R.
    zv = network.table_impedance([1e4, 1e6], [0.002 + 0.0001j,
                                              0.002 + 0.01j],
                                 2 * math.pi * np.array([10.0]))
    assert abs(zv[0]) == pytest.approx(0.002, rel=1e-3)


def test_mode_limit_is_reported(monkeypatch):
    """When the eigen-solve stops at its mode limit before the margin, the
    model says how far its resonances reach."""
    from fypa.acpdn import cavity as cav

    monkeypatch.setattr(cav, "_MAX_MODES", 3)
    ports = [PortSpec("A", ((20.0, 15.0),), 0.5, "probe")]
    # About 90 resonances lie below 2 x 5 GHz; the solve returns at least
    # 11 eigenpairs, so the limit cuts it at about 2.8 GHz.
    m = build_cavity(g.box(0, 0, 100, 60), Physics(h_mm=0.1, er=4.3), ports,
                     f_max_hz=5e9, level="plane")
    assert m.lam.size >= 3
    assert m.f_modes_max_hz < 5e9
    assert any("Only the lowest" in n and "below the top of the sweep" in n
               for n in m.notes)

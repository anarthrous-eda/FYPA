"""AC PDN engine: FEM blocks, the cavity solver against the analytic
rectangular cavity, the network reduction, library, VRM, targets, setup
persistence, exports and the noise estimate."""

from __future__ import annotations

import math

import numpy as np
import pytest
import shapely.geometry as g

from fypa.acpdn import exports, library, network, targets, timedomain
from fypa.acpdn.cavity import Physics, PortSpec, build_cavity, \
    rectangular_cavity_loop_l, rectangular_cavity_z
from fypa.acpdn.setup import AcSetup, Case, Probe, VirtualCap, \
    migrate_from_viewer_settings
from fypa.acpdn.vrm import VrmModel, parse_impedance_text, rl_from_step
from pdnsolver import fem


# --- FEM blocks -----------------------------------------------------------------

def test_p1_stiffness_rows_sum_to_zero_and_mass_is_area():
    mesh = fem.triangulate(g.box(0, 0, 10, 5), max_size=1.0)
    K, M = fem.assemble_p1(mesh)
    assert np.allclose(np.asarray(K.sum(axis=1)).ravel(), 0.0, atol=1e-9)
    assert math.isclose(M.diagonal().sum(), 50.0, rel_tol=1e-9)
    assert (K - K.T).nnz == 0 or abs(K - K.T).max() < 1e-12


def test_lowest_modes_match_rectangle():
    mesh = fem.triangulate(g.box(0, 0, 100, 50), max_size=2.0)
    K, M = fem.assemble_p1(mesh)
    lam, phi = fem.lowest_modes(K, M, (2 * math.pi / 40.0) ** 2)
    # Rectangle 100 x 50: λ = (mπ/100)² + (nπ/50)²
    want = sorted((m * math.pi / 100) ** 2 + (n * math.pi / 50) ** 2
                  for m in range(6) for n in range(4))[1:4]
    assert np.allclose(lam[:3], want, rtol=0.02)
    # M-orthonormal
    gram = phi.T @ (M @ phi)
    assert np.allclose(gram, np.eye(gram.shape[0]), atol=1e-6)


# --- cavity vs the analytic double sum ------------------------------------------

@pytest.fixture(scope="module")
def rect_cavity():
    ph = Physics(h_mm=0.1, er=4.3, tand=0.02)
    ports = [PortSpec("A", ((20.0, 15.0),), 0.5, "probe"),
             PortSpec("B", ((75.0, 40.0),), 0.5, "cap")]
    m = build_cavity(g.box(0, 0, 100, 60), ph, ports, f_max_hz=2e9,
                     accuracy="balanced", level="plane")
    return m, ph


def test_cavity_transfer_impedance_matches_analytic(rect_cavity):
    m, ph = rect_cavity
    f = np.array([1e5, 5e6, 40e6, 150e6, 550e6, 1.2e9])
    z = m.z_matrix(f, "plane")
    ref = rectangular_cavity_z(100, 60, ph, (20, 15), (75, 40), f,
                               n_modes=120, port_w_mm=0.9)
    assert np.allclose(np.abs(z[:, 0, 1]), np.abs(ref), rtol=0.05)


def test_cavity_resonances_match_analytic(rect_cavity):
    m, _ph = rect_cavity
    c = 299.792458e9 / math.sqrt(4.3)
    want = sorted(c * math.hypot(a / 100, b / 60) / 2
                  for a in range(4) for b in range(4))[1:5]
    got = [f for f, _q in m.modes()[:4]]
    assert np.allclose(got, want, rtol=0.01)
    assert all(q > 5 for _f, q in m.modes())


def test_cavity_plane_capacitance_and_quasi_limit(rect_cavity):
    m, ph = rect_cavity
    c = 8.8541878128e-15 * 4.3 * 6000 / 0.1
    assert math.isclose(m.plane_capacitance_f(), c, rel_tol=1e-6)
    f = np.array([1e3, 1e5])
    zq = m.z_matrix(f, "quasi")
    zp = m.z_matrix(f, "plane")
    assert np.allclose(zq, zp, rtol=1e-3)
    # At 1 kHz the plane is a capacitor.
    assert math.isclose(abs(zq[0, 0, 0]), 1 / (2 * math.pi * 1e3 * c),
                        rel_tol=1e-3)
    assert np.allclose(zq, np.transpose(zq, (0, 2, 1)))


@pytest.mark.parametrize("r", [0.15, 0.4])
def test_cavity_port_radius_sets_spreading_inductance(r):
    """The port patch is resolved by the mesh, so the plane inductance
    between two ports follows the requested radius and converges with the
    accuracy setting instead of following the element size."""
    h = 0.1
    want = rectangular_cavity_loop_l(100.0, 60.0, h, (40.0, 30.0),
                                     (50.0, 30.0), r)
    got = {}
    for acc in ("speed", "accuracy"):
        ports = [PortSpec("p1", ((40.0, 30.0),), r),
                 PortSpec("p2", ((50.0, 30.0),), r)]
        m = build_cavity(g.box(0, 0, 100, 60), Physics(h_mm=h), ports,
                         accuracy=acc, level="quasi")
        g0 = m.g0
        got[acc] = 4e-10 * math.pi * h * (g0[0, 0] + g0[1, 1]
                                          - 2 * g0[0, 1])
        assert got[acc] == pytest.approx(want, rel=0.03)
    assert got["speed"] == pytest.approx(got["accuracy"], rel=0.015)


def test_cavity_coincident_ports_alias():
    ph = Physics(h_mm=0.1)
    ports = [PortSpec("A", ((10.0, 10.0),), 0.5, "probe"),
             PortSpec("B", ((10.05, 10.0),), 0.5, "cap")]
    m = build_cavity(g.box(0, 0, 30, 30), ph, ports, level="quasi")
    assert m.alias["A"] == m.alias["B"]
    assert m.n_ports == 1


def test_node_voltage_matches_port_matrix(rect_cavity):
    m, _ph = rect_cavity
    f = 300e6
    v = m.node_voltages(f, np.array([1.0, 0.0]), "plane")
    z = m.z_matrix(np.array([f]), "plane")[0]
    node_b = int(np.flatnonzero(m.node_dof == m.port_dof[1])[0])
    assert np.isclose(v[node_b], z[1, 0], rtol=1e-6)


# --- network ------------------------------------------------------------------------

def test_reduce_matches_schur_formula(rect_cavity):
    m, _ph = rect_cavity
    f = np.logspace(5, 9, 50)
    w = 2 * math.pi * f
    z = m.z_matrix(f, "plane")
    b = network.Branch("C1", 1, "cap", 100e-9, 0.02, 1e-9)
    zp = network.reduce_to_probes(z, [b], [0], w)[:, 0, 0]
    zb = b.impedance(w)
    want = z[:, 0, 0] - z[:, 0, 1] * z[:, 1, 0] / (z[:, 1, 1] + zb)
    assert np.allclose(zp, want, rtol=1e-9)


def test_branch_on_probe_port_is_parallel(rect_cavity):
    m, _ph = rect_cavity
    f = np.array([1e6, 1e7])
    w = 2 * math.pi * f
    z = m.z_matrix(f, "quasi")
    b = network.Branch("C1", 0, "cap", 1e-6, 0.01, 0.5e-9)
    zp = network.reduce_to_probes(z, [b], [0], w)[:, 0, 0]
    want = 1 / (1 / z[:, 0, 0] + 1 / b.impedance(w))
    assert np.allclose(zp, want, rtol=1e-9)


def test_find_peaks_q():
    f = np.logspace(5, 8, 2000)
    w = 2 * math.pi * f
    # Parallel RLC: L 1 nH, C 1 µF, R 0.5 Ω -> Q = R / sqrt(L/C) ≈ 15.8
    z = 1 / (1 / 0.5 + 1 / (1j * w * 1e-9) + 1j * w * 1e-6)
    peaks = network.find_peaks(f, z)
    assert len(peaks) == 1
    assert peaks[0].q == pytest.approx(0.5 / math.sqrt(1e-9 / 1e-6), rel=0.05)


# --- library ------------------------------------------------------------------------

@pytest.mark.parametrize("footprint, chip, want", [
    ("C0402", "0402", ("mlcc", "0402")),
    ("CAPC1608X90N", "0603", ("mlcc", "0603")),
    ("C_0508_REV", "0508", ("mlcc_reverse", "0508")),
    ("TANT_D_7343", None, ("tant_mno2", "D")),
    ("CAPMP7343X310N", None, ("tant_mno2", "D")),
    ("C_Tantalum_Case-B_EIA-3528-21", None, ("tant_mno2", "B")),
    ("T520V_POLYMER_7343-20", None, ("tant_polymer", "V")),
    ("CAPAE660X540N", None, ("al_elec", "D6.6")),
    ("CP_Elec_10x10", None, ("al_elec", None)),
    ("POSCAP_B2", None, ("polymer_chip", None)),
    ("RES0402", None, (None, None)),
])
def test_classify(footprint, chip, want):
    assert library.classify(footprint, chip) == want


def test_mlcc_esr_by_value():
    assert library.mlcc_esr_ohm("0402", 100e-9) == pytest.approx(0.028)
    assert library.mlcc_esr_ohm("0402", 1e-9) == pytest.approx(0.161)
    mid = library.mlcc_esr_ohm("0402", 3e-9)
    assert 0.083 < mid < 0.115
    # Clamped beyond the table.
    assert library.mlcc_esr_ohm("0402", 100e-6) == pytest.approx(0.007)
    assert library.mlcc_esr_ohm("1210", 100e-9) == pytest.approx(0.033)
    assert library.mlcc_esr_ohm("nope", 100e-9) is None


def test_resolve_order():
    grp = library.GroupModel("k", [library.ModelChoice("A", 1e-9, 0.05)], 0)
    r = library.resolve("mlcc", "0402", 100e-9, None)
    assert r.origin == "library" and r.esl_h == pytest.approx(0.4e-9)
    r = library.resolve("mlcc", "0402", 100e-9, grp)
    assert r.origin == "group" and r.esr_ohm == 0.05
    r = library.resolve("mlcc", "0402", 100e-9, grp, esr_override=0.2)
    assert r.origin == "override" and r.esr_ohm == 0.2 and r.esl_h == 1e-9
    t = library.resolve("tant_mno2", "D", 47e-6, None)
    assert t.known and t.check_datasheet
    assert t.esl_h == pytest.approx(2.4e-9)
    u = library.resolve(None, None, 1e-6, None)
    assert not u.known and u.origin == "none"


def test_library_rows_have_sources():
    rows = library.library_rows()
    assert len(rows) > 20
    assert all(r["source"].key in library.SOURCES for r in rows)


# --- VRM ------------------------------------------------------------------------------

def test_vrm_models():
    w = 2 * math.pi * np.array([1e3, 1e6])
    rl = VrmModel.from_preset("smps")
    assert rl.assumed and rl.l_h == 20e-9
    assert np.allclose(rl.impedance(w), 0.001 + 1j * w * 20e-9)
    rl.phases = 2
    assert np.allclose(rl.impedance(w), (0.001 + 1j * w * 20e-9) / 2)
    assert VrmModel(kind="open").impedance(w) is None
    four = VrmModel(kind="four")
    z = four.impedance(w)
    assert abs(z[0]) == pytest.approx(0.001, rel=0.5)
    back = VrmModel.from_dict(four.to_dict())
    assert back.kind == "four" and back.rflat_ohm == four.rflat_ohm


def test_vrm_import_touchstone_and_csv():
    ts = "! test\n# MHz Z RI R 1\n0.001 0.002 0.0\n1 0.002 0.12566\n"
    f, re_, im_ = parse_impedance_text(ts)
    assert f == [1e3, 1e6] and re_[0] == pytest.approx(0.002)
    csv = "freq,re,im\n1000,0.003,0\n1e6,0.003,0.1\n"
    f, re_, im_ = parse_impedance_text(csv)
    assert im_[1] == pytest.approx(0.1)
    m = VrmModel(kind="table", table_f=f, table_re=re_, table_im=im_)
    z = m.impedance(2 * math.pi * np.array([1e3, 1e6]))
    assert abs(z[1]) == pytest.approx(abs(complex(0.003, 0.1)), rel=1e-6)
    with pytest.raises(ValueError):
        parse_impedance_text("nothing here")


def test_rl_from_step():
    r, l_h = rl_from_step(0.05, 10e-6, 10.0, 0.01)
    assert l_h == pytest.approx(5e-8) and r == pytest.approx(0.001)


# --- targets -----------------------------------------------------------------------

def test_target_calculator_and_judge():
    assert targets.calculate(1.0, 5, 1.0) == pytest.approx(0.05)
    assert targets.calculate(1.0, 5, 1.0, current_factor=0.5) \
        == pytest.approx(0.1)
    assert targets.calculate(1.0, 5, 1.0, dc_share_pct=40) \
        == pytest.approx(0.03)
    assert targets.calculate(1.0, 5, 0.0) == math.inf
    assert targets.dc_share_from_drop(1.0, 5, 0.025) == pytest.approx(50)
    m = targets.TargetMask(z_ohm=0.05, f_cutoff_hz=1e7)
    f = np.logspace(3, 8, 51)
    z = np.full(f.size, 0.04)
    z[30] = 0.08          # inside the band
    z[45] = 1.0           # above the cut-off: not judged
    v = targets.judge(f, z, m)
    assert not v.passes and v.first_breach_hz == pytest.approx(f[30])
    v2 = targets.judge(f, z, m, check_from_hz=f[31])
    assert v2.passes


def test_target_bands_and_points():
    m = targets.TargetMask(kind="bands", bands=[(0, 1e6, 0.02),
                                                (1e6, 2e7, 0.03)],
                           f_cutoff_hz=5e7)
    vals = m.at(np.array([1e3, 5e6, 1e8]))
    assert vals[0] == 0.02 and vals[1] == 0.03 and math.isinf(vals[2])
    p = targets.TargetMask(kind="points", points=[(1e3, 0.01), (1e7, 0.1)])
    mid = p.at(np.array([1e5]))[0]
    assert mid == pytest.approx(10 ** ((-2 + -1) / 2), rel=1e-6)
    assert targets.parse_points_text("1e3, 0.01\n1e6 0.02\n") == \
        [(1e3, 0.01), (1e6, 0.02)]


# --- setup persistence --------------------------------------------------------------

def test_setup_round_trip():
    s = AcSetup()
    r = s.rail("VCC")
    r.level = "plane"
    r.vrm = VrmModel(kind="four", advanced=True, assumed=False)
    r.probes.append(Probe(name="U1", label="U1",
                          target=targets.TargetMask(kind="bands",
                                                    bands=[(0, 1e6, 0.01)])))
    s.groups["mlcc|0402|1e-07"] = library.GroupModel(
        "mlcc|0402|1e-07", [library.ModelChoice("X", 3e-10, 0.01, cost=0.02)],
        0)
    s.cases.append(Case(name="Fewer", disabled=["C3", "C1"]))
    s.virtual_caps.append(VirtualCap(name="V1", rail="VCC", x_mm=1, y_mm=2))
    back = AcSetup.from_dict(s.to_dict())
    assert back.rail("VCC").level == "plane"
    assert back.rail("VCC").vrm.kind == "four"
    assert back.rail("VCC").probes[0].target.bands == [(0.0, 1e6, 0.01)]
    assert back.groups["mlcc|0402|1e-07"].active_model().cost == 0.02
    assert back.cases[0].disabled == ["C1", "C3"]
    assert back.virtual_caps[0].x_mm == 1.0
    assert AcSetup.from_dict({"rails": {"X": {"level": "bogus"}}}).rail(
        "X").level == "lumped"


def test_migration_from_old_impedance_tab():
    s = AcSetup()
    vs = {"caploop_rails": {"VCC": {"ripple_pct": 3, "transient_current_a": 2,
                                    "f_max_hz": 5e7, "vrm_r_ohm": 0.004,
                                    "vrm_l_h": 7e-9}}}
    assert migrate_from_viewer_settings(s, vs)
    r = s.rail("VCC")
    assert r.vrm.r_ohm == 0.004 and not r.vrm.assumed
    assert r.probe_defaults["transient_current_a"] == 2.0
    assert not migrate_from_viewer_settings(s, vs)   # once only


def test_project_file_and_sidecar_carry_ac_setup(tmp_path):
    from fypa.project_file import ProjectFile
    from fypa.setup_sidecar import load_setup, save_setup

    s = AcSetup()
    s.rail("VCC").level = "quasi"
    proj = ProjectFile(ac_setup=s.to_dict())
    path = tmp_path / "x.fypa"
    proj.save(path)
    back = ProjectFile.load(path)
    assert AcSetup.from_dict(back.ac_setup).rail("VCC").level == "quasi"

    prj = tmp_path / "Board.PrjPcb"
    pcb = tmp_path / "Board.PcbDoc"
    prj.write_text("")
    pcb.write_text("")
    out = save_setup(prj, pcb, [], [], ac_setup=s.to_dict(),
                     cap_overrides=[{"designator": "C1", "include": False}])
    assert out is not None and out.exists()
    saved = load_setup(prj, pcb)
    assert saved is not None and saved.has_ac() and saved.is_empty()
    assert saved.cap_overrides[0]["designator"] == "C1"


# --- exports and noise ---------------------------------------------------------------

class _Result:
    def __init__(self):
        from fypa.acpdn.rail import ProbeCurve
        self.rail = "VCC"
        self.level = "lumped"
        self.case_name = "As designed"
        self.freqs_hz = np.logspace(3, 6, 4)
        z = np.full(4, 0.01 + 0j)
        p = Probe(name="U1")
        mask = p.target.at(self.freqs_hz)
        v = targets.judge(self.freqs_hz, np.abs(z), p.target)
        self.curves = [ProbeCurve(p, z, v, [], mask)]
        self.transfer = None


def test_exports():
    res = _Result()
    text, ext = exports.touchstone_z(res)
    assert ext == ".s1p" and "# Hz Z RI R 1" in text
    assert len([ln for ln in text.splitlines()
                if ln and ln[0].isdigit()]) == 4
    csv = exports.curves_csv(res)
    assert csv.splitlines()[0].startswith("frequency_hz")
    case = Case(name="Trim", disabled=["C2"])
    out = exports.bom_change(case, {})
    assert "Do not fit" in out and "C2" in out


def test_step_response_of_a_resistor():
    f = np.logspace(3, 9, 200)
    z = np.full(f.size, 0.01 + 0j)
    est = timedomain.estimate(f, z, 2.0, rise_s=1e-9)
    assert est.step_droop_v == pytest.approx(0.02, rel=0.02)
    peak = network.Peak(1e6, 0.05, 5.0)
    est = timedomain.estimate(f, z, 2.0, worst_peak=peak)
    assert est.resonant_v == pytest.approx((2 / math.pi) * 2 * 0.05)


def test_step_response_keeps_a_high_frequency_peak():
    """The first droop of a 300 MHz anti-resonance under a 1 ns edge, against
    a direct time-domain solution (the tank's analytic step response
    convolved with the ramp). The FFT grid must keep the edge and the whole
    sweep; it used to stop near 160 MHz and read this droop 4x low."""
    r, q, f0 = 0.2, 5.0, 300e6
    w0 = 2 * math.pi * f0
    lt = r / (q * w0)
    ct = 1 / (w0 * w0 * lt)
    f = np.logspace(3, 9, 601)
    w = 2 * math.pi * f
    z = 0.002 + 1 / (1 / r + 1 / (1j * w * lt) + 1j * w * ct)
    rise = 1e-9
    est = timedomain.estimate(f, z, 1.0, rise_s=rise)
    assert not est.window_short
    assert est.bandwidth_hz >= f[-1]

    # Parallel RLC fed by a unit current step: v = e^(-at) sin(wd t)/(C wd).
    a = 1 / (2 * r * ct)
    wd = math.sqrt(w0 * w0 - a * a)
    t = np.linspace(0, 20e-9, 20001)
    dt = t[1] - t[0]
    h_step = np.exp(-a * t) * np.sin(wd * t) / (ct * wd)
    ramp = np.convolve(h_step, np.full(int(round(rise / dt)), dt / rise)
                       )[: t.size]
    want = 0.002 + float(np.max(ramp))
    assert est.step_droop_v == pytest.approx(want, rel=0.03)


# --- vias joining two plane pairs ---------------------------------------------


@pytest.mark.parametrize("hole", [0.35, 0.4, 0.405, 0.5])
def test_port_does_not_follow_the_size_of_its_own_hole(hole):
    """On a small plane the elements are fine enough for the holes to be kept.
    A port in a hole as big as itself then held on by a vertex or two."""
    ends = [(-4.0, 0.0), (4.0, 0.0)]
    plane = g.box(-8, -6, 8, 6)

    def loop(shape):
        ports = [PortSpec(n, (xy,), 0.4) for n, xy in zip("ab", ends)]
        m = build_cavity(shape, Physics(h_mm=0.1), ports, level="quasi")
        return m.g0[0, 0] + m.g0[1, 1] - 2.0 * m.g0[0, 1]
    holed = plane
    for xy in ends:
        holed = holed.difference(g.Point(xy).buffer(hole))
    assert loop(holed) == pytest.approx(loop(plane), rel=0.02)


def _links(vias, key_b=(40, 32)):
    from shapely.geometry import box

    from fypa.acpdn.inputs import discover_links
    from fypa.acpdn.rail import CavityInput
    from fypa.caploop.constants import CapLoopSettings
    from tests.test_caploop_identify import GND, PWR, _proj, _via
    proj = _proj(vias=tuple(
        _via(x, y, PWR if net == "rail" else GND) for x, y, net in vias))
    sheet = box(-10.0, -10.0, 10.0, 10.0)
    cavs = [CavityInput(key=k, name=str(k), shape=sheet,
                        physics=Physics(h_mm=0.1), z_rail_mm=z,
                        z_return_mm=z + 0.1)
            for k, z in (((1, 39), 0.0), (key_b, 1.0))]
    return discover_links(proj, cavs, {PWR}, {GND}, [1, 39, 40, 32],
                          CapLoopSettings())


def test_link_uses_the_return_vias_where_they_are():
    from fypa.caploop.partial import via_group_loop_h
    (link,) = _links([(1.0, 1.0, "rail"), (1.8, 1.0, "return")])
    assert link.l_h == pytest.approx(via_group_loop_h(
        [(1.0, 1.0, 0.15)], [(1.8, 1.0, 0.15)], 1.0))
    (two,) = _links([(1.0, 1.0, "rail"), (1.8, 1.0, "return"),
                     (1.8, 1.8, "rail"), (1.0, 1.8, "return")])
    assert two.n_vias == 2 and two.l_h < 0.5 * link.l_h


def test_link_without_a_return_via_near_or_with_a_shared_plane():
    near = _links([(1.0, 1.0, "rail"), (1.8, 1.0, "return")])[0].l_h
    far = _links([(1.0, 1.0, "rail"), (-8.0, -8.0, "return")])[0].l_h
    none = _links([(1.0, 1.0, "rail")])[0].l_h
    assert 0.0 < none < far and near < far
    # (mu0/2 pi) ln(5 mm / 0.15 mm) over 1 mm.
    assert far == pytest.approx(0.2e-9 * np.log(5.0 / 0.15), rel=1e-6)
    shared = _links([(1.0, 1.0, "rail"), (1.8, 1.0, "return")],
                    key_b=(40, 39))[0].l_h
    assert shared == pytest.approx(0.2e-9 * np.log(1.0 / 0.15), rel=1e-6)

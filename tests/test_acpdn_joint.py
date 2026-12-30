"""Independent electrical checks of the port model, bank phasors and exports."""
from __future__ import annotations

import csv
import json

import numpy as np
import pytest
from shapely.geometry import box

from fypa.acpdn import exports, ports, rail
from fypa.acpdn.cavity import Physics
from fypa.acpdn.setup import Case, Probe, RailAc, Sweep
from fypa.acpdn.vrm import VrmModel


def _example(c=200e-9, level="lumped"):
    die = Probe(name="U1", label="U1", package_l_h=350e-12, package_c_f=c)
    board = Probe(name="U2", label="U2", reference_plane="plane")
    setup = RailAc("VCC", level=level, vrm=VrmModel(r_ohm=.01, l_h=0, assumed=False),
                   sweep=Sweep(1e6, 1e8, 20), probes=[die, board])
    inp = rail.RailInputs("VCC", 1., [],
                          [(die, rail.PortInput("U1", ((3., 4.),))),
                           (board, rail.PortInput("U2", ((14., 7.),)))],
                          rail.PortInput("VRM", ((8., 5.),)),
                          rail.CavityInput((1, 2), "A", box(0, 0, 16, 10), Physics(h_mm=.12)))
    return inp, setup


@pytest.mark.parametrize("c", [0., 200e-9])
def test_rail_reference_100mhz(c, tmp_path):
    inp, setup = _example(c)
    res = rail.analyse(inp, setup)
    jw = 2j * np.pi * res.freqs_hz
    r, l = .01, 350e-12
    den = 1 + jw * c * (r + jw * l)
    expected = r / den
    np.testing.assert_allclose(res.transfer[:, 0, 1], expected)
    np.testing.assert_allclose(res.transfer[:, 1, 0], expected)
    np.testing.assert_allclose(res.curves[0].z, (r + jw * l) / den)
    np.testing.assert_allclose(res.curves[1].z, r * (1 + jw**2 * l * c) / den)
    assert abs(expected[-1]) * 1e3 == pytest.approx(.3750301902 if c else 10.)
    for k in (0, 1):
        np.testing.assert_allclose(res.transfer[:, k, k], res.curves[k].z)
        np.testing.assert_allclose(sum(res.bank_currents(k).values()), 1.)
    np.testing.assert_allclose(res.bank_currents(0)["VRM"], 1 / den)
    if c:
        np.testing.assert_allclose(res.open_loop[inp.probes[0][0].id], 1 / (jw * c))
    path, sidecar = exports.write_touchstone_z(res, tmp_path / "joint.s2p")
    raw = np.loadtxt(path, comments=("!", "#"))
    z = raw[:, 1::2] + 1j * raw[:, 2::2]
    np.testing.assert_allclose(z.reshape(-1, 2, 2).transpose(0, 2, 1), res.transfer)
    meta = json.loads(sidecar.read_text())
    assert meta["model_version"] == 2 and meta["model"] == "joint"
    assert [p["reference_plane"] for p in meta["ports"]] == ["die", "plane"]
    assert ("package_c_f" in meta["ports"][0]["included_elements"]) == bool(c)
    rows = list(csv.reader(exports.bank_currents_csv(res, 1).splitlines()))
    assert len(rows) == len(res.freqs_hz) + 1
    assert "U2 (plane)" in rows[1][1]


def test_mixed_planes_match_independent_nodal_solve():
    # Two board nodes with a link and three distinct packages. Two share
    # the same plane node. Stamp every pad and die explicitly.
    w = np.geomspace(1e6, 1e10, 51)
    models = [ports.Port(.1e-9, .03, .4e-9, 150e-9, "plane"),
              ports.Port(.3e-9, .01, .5e-9, 230e-9, "pad"),
              ports.Port(.2e-9, .02, .6e-9, 10e-9, "die")]
    y = np.zeros((w.size, 8, 8), complex)

    def stamp(a, b, value):
        y[:, a, a] += value
        y[:, b, b] += value
        y[:, a, b] -= value
        y[:, b, a] -= value

    y[:, 0, 0] = 1 / (.012 + 1j*w*.23e-9)
    stamp(0, 1, 1 / (.006 + 1j*w*.5e-9))
    rows = [0, 0, 1]
    bare = np.linalg.inv(y[:, :2, :2])[:, rows][:, :, rows]
    for i, p in enumerate(models):
        pad, die = 2 + i*2, 3 + i*2
        stamp(rows[i], pad, 1 / (1j*w*p.via_l_h))
        stamp(pad, die, 1 / (p.package_r_ohm + 1j*w*p.package_l_h))
        y[:, die, die] += 1j*w*p.package_c_f
    expected = np.linalg.inv(y)
    for ref, nodes in (("selected", [0, 4, 7]), ("plane", rows),
                       ("pad", [2, 4, 6]), ("die", [3, 5, 7])):
        got, shunts = ports.load_ports(bare, w, models, ref)
        np.testing.assert_allclose(got, expected[:, nodes][:, :, nodes], atol=1e-12)
        np.testing.assert_allclose(got, got.transpose(0, 2, 1), atol=1e-12)
        for i, p in enumerate(models):
            np.testing.assert_allclose(shunts[:, i], expected[:, 3+i*2, nodes]
                                       * (1j*w*p.package_c_f)[:, None], atol=1e-12)


def test_exact_ideal_series_resonance_and_open_rail():
    w = np.array([1e8])
    models = [ports.Port(package_l_h=1e-9, package_c_f=1e-7), ports.Port()]
    shunts = {}
    z, v = ports.lumped(np.array([100.]), w, models, shunts=shunts)
    expected = ports.loaded_matrix(np.full((1, 2, 2), .01+0j), w, models)
    np.testing.assert_allclose(z, expected, atol=1e-13)
    np.testing.assert_allclose(v * 100. + shunts[0], 1., atol=1e-13)
    open_z, _ = ports.lumped(np.array([0.]), w, [ports.Port()])
    assert np.isinf(open_z).all()


def test_export_board_only_has_no_ic_and_stable_unique_names():
    inp, setup = _example()
    a, b = setup.probes
    a.package_r_ohm = .003
    a.name = b.name = "load"
    inp.probes[0][1].l_via_h = .23e-9
    res = rail.analyse(inp, setup)
    w = 2*np.pi*res.freqs_hz
    np.testing.assert_allclose(res.matrix("plane", True), .01)
    np.testing.assert_allclose(res.matrix("pad", True)[:, 0, 0], .01 + 1j*w*.23e-9)
    assert not np.allclose(res.matrix("plane", True), res.matrix("plane"))
    p = exports.port_map(res, reference_plane="pad", board_only=True)
    assert p["model"] == "board_only"
    assert p["ports"][0]["included_elements"] == ["via_l_h"]
    assert p["ports"][0]["package_c_f"] == 0
    assert exports.port_map(res, reference_plane="plane")["ports"][0]["included_elements"] == [
        "via_l_h", "package_r_ohm", "package_l_h", "package_c_f"]
    text, _ = exports.touchstone_z(res, reference_plane="pad", board_only=True)
    assert p["ports"][1]["name"] == "load (2)" and "! Port[2] = load (2)" in text
    with pytest.raises(ValueError, match="plane or pad"):
        exports.touchstone_z(res, reference_plane="die", board_only=True)
    assert Probe.from_dict(a.to_dict()).to_dict() == a.to_dict()
    legacy = Probe.from_dict({"package_l_h": 2e-9})
    assert legacy.reference_plane == "die" and legacy.package_r_ohm == 0


@pytest.mark.parametrize("level", ["lumped", "quasi", "plane"])
def test_currents_tolerance_omission_and_open_loop(level):
    inp, ac = _example(level=level)
    a, b = ac.probes
    a.package_r_ohm = .01
    b.package_c_f = 25e-9
    b.package_l_h = 100e-12
    b.reference_plane = "pad"
    inp.probes[1][1].l_via_h = .09e-9
    inp.caps = [rail.CapInput("C1", 1e-6, .35e-9, .01, l_lumped_h=.3e-9, l_mount_h=.3e-9,
                              group_key="bulk", port_xys=((2., 1.),)),
                rail.CapInput("C2", 1e-6, .35e-9, .01, l_lumped_h=.3e-9, l_mount_h=.3e-9,
                              group_key="bulk", port_xys=((12., 6.),))]
    cache = rail.CavityCache()
    res = rail.analyse(inp, ac, cache=cache, with_effect=True)
    assert res.level == level and res.tolerance is not None
    for i in (0, 1):
        currents = res.bank_currents(i)
        np.testing.assert_allclose(sum(currents.values()), 1., atol=1e-10)
        assert sum("bulk" in name for name in currents) == 1
        assert not np.allclose(currents["VRM"], currents["VRM"][0])
        if level != "lumped":
            assert rail.map_field(res, ac.probes[i].id, 1e8) is not None
    for effect in res.effect:
        omitted = rail.analyse(inp, ac, Case(name="omit", disabled=[effect.designator]), cache)
        delta = np.max(abs(omitted.curves[0].z)) - np.max(abs(res.curves[0].z))
        assert effect.peak_change_ohm == pytest.approx(delta, abs=1e-9)
    ac.vrm.kind = "open"
    other = rail.analyse(inp, ac, cache=cache)
    for cv in other.curves:
        np.testing.assert_allclose(res.open_loop[cv.probe.id], cv.z, atol=1e-9, rtol=1e-7)


def test_summary_uses_worst_port_target_and_reference():
    from fypa.report.impedance import probe_summary

    inp, ac = _example()
    ac.probes[0].target.z_ohm = 1.
    ac.probes[1].target.z_ohm = 1e-4
    solved = rail.analyse(inp, ac)
    dec = probe_summary(solved)
    assert dec.meets_target is False and dec.target_ohm == 1e-4
    assert dec.worst_z_ohm == pytest.approx(max(abs(solved.curves[1].z)))
    assert dec.probe_results[0]["reference_plane"] == "die"
    assert "U2 (plane)" in dec.tier_note and dec.z_png



def test_report_renders_all_ports_even_without_a_target():
    from fypa.report.html import render_html
    from fypa.report.impedance import probe_summary
    from fypa.report.model import report_to_json
    from fypa.report.pdf import render_pdf
    from tests.test_report import _rail, _report

    inp, ac = _example()
    for k in range(3, 10):
        probe = Probe(name=f"U{k} <VDD>", package_r_ohm=.002)
        inp.probes.append((probe, None))
        ac.probes.append(probe)
    dec = probe_summary(rail.analyse(inp, ac))
    assert dec.meets_target is None and len(dec.probe_results) == 9
    report = _report([_rail([], decoupling=dec)])
    report.settings.detail = "all"
    html = render_html(report)
    assert "9. U9 &lt;VDD&gt;" in html and "No target" in html
    assert "Plot limited to six ports" in html
    entries = json.loads(report_to_json(report))["rails"][0]["decoupling"]["probe_results"]
    assert entries[-1]["package_r_ohm"] == .002 and entries[-1]["passes"] is None
    assert render_pdf(report).startswith(b"%PDF-")

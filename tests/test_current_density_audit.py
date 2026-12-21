"""Numerical controls for the KiCad Sandbox gradient comparison."""

from __future__ import annotations

import json
import subprocess
import sys
from itertools import permutations
from types import SimpleNamespace

import numpy as np
import pytest

from pdnsolver import mesh, solver
from scripts import audit_current_density as audit


def _vertices(xy):
    return [mesh.Vertex(mesh.Point(x, y)) for x, y in xy]


def test_constant_voltage_on_pad_scale_triangle(monkeypatch):
    # One representable coordinate step at the U2 pad edge. The historical
    # three-product sum loses cancellation for this voltage and vertex order.
    xy = 120.6 + np.spacing(120.6) * np.array([[0, 0], [2, 1], [-1, 2]])
    tri = np.array(list(permutations(range(3))), dtype=np.int32)
    v = np.full(3, 4.984848450752437)
    area = audit._area(xy[tri])
    assert np.all((area > 0) & (area < 1e-27))
    assert not solver._power_density_kernel(xy, tri, v, 1.0).any()
    assert solver.compute_triangle_gradient(_vertices(xy), list(v)) == mesh.Vector(0.0, 0.0)
    # Older native modules must use the new NumPy field path. Heating still
    # uses the original expression, including its nonzero cancellation error.
    heat = solver.triangle_power_density(xy, tri, np.ones(len(tri)), v)
    assert heat[0] > 0
    monkeypatch.setattr(solver, "_native", SimpleNamespace(power_density=lambda *args: heat))
    assert not solver._power_density_kernel(xy, tri, v, 1.0).any()
    np.testing.assert_array_equal(
        solver.triangle_power_density(xy, tri, np.ones(len(tri)), v), heat
    )


@pytest.mark.parametrize("step", [1.0, np.spacing(120.6)])
def test_nonconstant_affine_field_survives_scale_winding_and_offset(step):
    xy = 120.6 + step * np.array([[0, 0], [2, 1], [-1, 2]])
    tri = np.array(list(permutations(range(3))), dtype=np.int32)
    for offset in (0.0, 5.0):
        v = (xy - xy[0]) @ [3.0, -4.0] + offset
        np.testing.assert_allclose(solver._power_density_kernel(xy, tri, v, 2.0), 50, rtol=1e-14)
        grad = solver.compute_triangle_gradient(_vertices(xy), list(v))
        np.testing.assert_allclose([grad.dx, grad.dy], [3.0, -4.0], rtol=1e-14)


def test_zero_area_matches_both_solver_paths():
    xy = np.array([[0.0, 0.0], [1.0, 1.0], [2.0, 2.0]])
    tri = np.array([[0, 1, 2], [0, 0, 1]], dtype=np.int32)
    v = np.array([1.0, 0.0, 3.0])
    with np.errstate(divide="raise", invalid="raise"):
        assert not audit.difference_power(xy, tri, 1.0, v).any()
        assert not solver._power_density_kernel(xy, tri, v, 1.0).any()
        assert not solver.triangle_power_density(xy, tri, np.ones(2), v).any()
        assert solver.compute_triangle_gradient(_vertices(xy), list(v)) == mesh.Vector(0.0, 0.0)


@pytest.mark.skipif(not solver._HAVE_PARDISO, reason="thread audit requires MKL PARDISO")
def test_sandbox_gradient_audit():
    run = subprocess.run(
        [sys.executable, audit.__file__, "--threads", "1", "--runs", "1"],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    rows = [json.loads(line) for line in run.stdout.splitlines()]
    dc, thermal, coupled, control = rows
    # The mesher now leaves out seeds within a picometre of a copper edge
    # (pdnsolver.mesh._drop_seeds_on_segments), so the control, which drops
    # the 15 near-edge seeds itself, meshes exactly as production does.
    assert (dc["mesh_sha256"] == thermal["mesh_sha256"] == coupled["mesh_sha256"]
            == control["mesh_sha256"])
    for r in rows:
        mesh = r["mesh"]
        assert mesh["zero_area"] == 0
        assert mesh["tiny"] == mesh["tiny_flat"] == 0
        raw, alt = r["original"], r["difference"]
        assert alt["flat_max_j"] == 0
        assert not alt["warning"]
        assert raw["copper_w"] == pytest.approx(alt["copper_w"], rel=1e-10)
        assert raw["verdict"] == alt["verdict"]
        assert 47 < alt["peak"] < 49
        assert 119.3 < alt["max_xy"][0] < 119.4
        if raw["peak"] > 1.01 * alt["peak"]:
            assert raw["warning"]
            assert raw["checked"] == pytest.approx(alt["peak"], rel=1e-6)
        d = r["devices"]
        assert d["source_a"] == pytest.approx(d["load_a"], abs=1e-6)
        np.testing.assert_allclose(np.abs(d["via_a"]), d["load_a"], rtol=1e-6)
        loss = (d["source_v"] - d["load_v"]) * d["load_a"]
        assert alt["copper_w"] + d["via_w"] == pytest.approx(loss, rel=1e-6)
        if r is not dc:
            assert r["solver"]["thermal_spreading"] and r["solver"]["thermal_converged"]
            assert not r["solver"]["thermal_clamped"]
    assert coupled["difference"]["marker"] == thermal["difference"]["marker"]
    assert coupled["difference"]["peak"] == pytest.approx(thermal["difference"]["peak"], rel=1e-6)

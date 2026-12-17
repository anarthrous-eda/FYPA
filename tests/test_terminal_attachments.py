"""Ordered terminal attachment and contraction reuse on actual re-solves."""
from __future__ import annotations

import gc
import weakref
from dataclasses import replace

import numpy as np
import pytest
from shapely.geometry import MultiPolygon, Point, box

from pdnsolver import problem as P
from pdnsolver import solver as S


def _circuit(amps=1., *, through=False, duplicate=False, off=False):
    layer = P.Layer(shape=MultiPolygon([box(0., 0., 12., 2.)]),
                    name="strip", conductance=2000.)
    a, b = P.NodeID(), P.NodeID()
    connections = [
        P.Connection(layer=layer, point=Point(.1, 1.), node_id=a, barrel=True,
                     region=box(0., 0., .6, 2.)),
        P.Connection(layer=layer, point=Point(11.9, 1.), node_id=a if duplicate else b,
                     region=box(11.4, 0., 12., 2.)),
    ]
    elements: list[P.BaseLumped] = [P.CurrentSource(f=a, t=b, current=amps)]
    if through:
        mid = P.NodeID()
        elements += [P.Resistor(a, mid, .003), P.Resistor(mid, b, .002)]
    if off:
        extra = P.NodeID()
        connections.append(P.Connection(layer=layer, point=Point(6., 30.), node_id=extra))
        elements.append(P.CurrentSource(f=extra, t=b, current=.2))
    net = P.Network(connections=connections, elements=elements)
    return P.Problem(layers=[layer], networks=[net], project_name="contacts")


@pytest.fixture(autouse=True)
def _clear(monkeypatch):
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    monkeypatch.setattr(S, "_HAVE_PARDISO", False)
    S.free_mesh_assembly_cache()
    S.free_pardiso_cache()
    yield
    S.free_mesh_assembly_cache()
    S.free_pardiso_cache()


def _potential(prob):
    solution = S.solve(prob)
    return np.concatenate([np.asarray(a.values) for a in solution.layer_solutions[0].potentials])


def test_attachment_rebinds_fresh_nodes_and_shares_immutable_remap(monkeypatch):
    prob = _circuit()
    old = weakref.ref(prob.networks[0].connections[0].node_id)
    a = _potential(prob)
    del prob
    gc.collect()
    assert old() is None
    assembly = S._mesh_assembly_cache
    plan = assembly.attachments
    assert plan is not None
    assert plan.remap[0].base is assembly.dc_matrix[0][-1]
    for array in [*plan.groups, plan.remap[0]]:
        with pytest.raises(ValueError):
            array.setflags(write=True)

    def fail(*args, **kwargs):
        pytest.fail("repeated a geometry-only step")

    monkeypatch.setattr(S, "_vertices_under_pad", fail)
    monkeypatch.setattr(S, "_build_contraction", fail)
    b = _potential(_circuit(2.))
    assert S._mesh_assembly_cache.attachments is plan
    np.testing.assert_allclose(b, a * 2., rtol=1e-10, atol=1e-12)
    # Rewire the same two ordered point/patch pairs to the opposite nodes.
    wired = _circuit()
    p, q = wired.networks[0].connections
    wired.networks[0].connections[:] = [replace(p, node_id=q.node_id),
                                        replace(q, node_id=p.node_id)]
    np.testing.assert_allclose(_potential(wired), -a, rtol=1e-10, atol=1e-12)


def test_duplicate_assignment_rechecked_after_hit():
    _potential(_circuit())
    with pytest.raises(ValueError, match="Duplicate connection vertices"):
        _potential(_circuit(duplicate=True))


def test_added_internal_node_rebuilds_remap_and_matches_fresh_solution():
    original = _potential(_circuit())
    plan = S._mesh_assembly_cache.attachments
    n = len(plan.remap[0])
    changed = _potential(_circuit(through=True))
    assert S._mesh_assembly_cache.attachments is plan
    assert len(plan.remap[0]) == n + 1
    assert not np.allclose(changed, original)
    S.free_mesh_assembly_cache()
    np.testing.assert_array_equal(changed, _potential(_circuit(through=True)))


def test_off_copper_warning_repeats():
    for _ in range(2):
        with pytest.warns(S.SolverWarning, match="from the nearest copper vertex"):
            _potential(_circuit(off=True))
        assert S._mesh_assembly_cache.attachments is None


def test_changed_pad_tolerance_and_memory_pressure(monkeypatch):
    _potential(_circuit())
    assembly = S._mesh_assembly_cache
    plan = assembly.attachments
    monkeypatch.setattr(S, "_PAD_MEMBERSHIP_EPS_MM", S._PAD_MEMBERSHIP_EPS_MM * 2.)
    first = _potential(_circuit())
    assert assembly.attachments is not plan
    assert assembly.attachments.key[0] == S._PAD_MEMBERSHIP_EPS_MM
    monkeypatch.setattr(S, "_available_memory", lambda: 0)
    np.testing.assert_array_equal(_potential(_circuit()), first)
    assert assembly.attachments is None
    assert assembly.dc_matrix is None
    np.testing.assert_array_equal(_potential(_circuit()), first)
    assert assembly.attachments is None
    S.free_mesh_assembly_cache()
    np.testing.assert_array_equal(_potential(_circuit()), first)


def test_attachment_budget_separate_from_csc(monkeypatch):
    monkeypatch.setattr(S, "_ATTACHMENT_CACHE_BYTES", 1)
    a = _potential(_circuit())
    assembly = S._mesh_assembly_cache
    assert assembly.attachments is None
    assert assembly.dc_matrix is not None
    np.testing.assert_array_equal(_potential(_circuit()), a)


def test_unshareable_inverse_view_uses_only_actual_bytes():
    from types import SimpleNamespace

    assembly = SimpleNamespace(mesh_rows=np.array([1, 2], dtype=np.int32),
                               mesh_cols=np.array([0, 1], dtype=np.int32),
                               mesh_vals=np.array([7.0, 8.0]), dc_matrix=None)
    original = np.array([0, 1, 1, 0], dtype=np.int32)
    source = np.frombuffer(original.tobytes(), dtype=np.int32)
    for inverse in (source[:3], source[1:]):
        S._assemble_dc_matrix(assembly, [0], [0], [1.5], 3, 2, inverse, [])
        assert assembly.dc_matrix[0][-1] == inverse.tobytes()


def test_thermal_switch_rebinds_geometry_and_recomputes_heat(monkeypatch):
    prob = _circuit()
    cold = _potential(prob)
    plan = S._mesh_assembly_cache.attachments

    def fail(*args, **kwargs):
        pytest.fail("repeated the pad contraction")

    monkeypatch.setattr(S, "_build_contraction", fail)
    hot = S.solve(_circuit(), thermal=S.ThermalConfig(enabled=True))
    assert hot.solver_info.thermal_iterations > 0
    assert hot.solver_info.max_temperature_rise_c > 0
    assert S._mesh_assembly_cache.attachments is plan
    np.testing.assert_array_equal(_potential(_circuit()), cold)

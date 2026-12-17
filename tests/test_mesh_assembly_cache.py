"""Cached mesh + Laplacian assembly: reuse is correct, gated, and freeable.

``solve()`` caches the meshes and their cotangent-Laplacian triples (the
dominant cost) keyed on a content fingerprint of the geometry, per-layer
conductance, connection seeds, and mesher config - everything that determines
them, and nothing else. A value-only re-solve (only source/sink magnitudes
changed) hashes identically and skips re-meshing + re-assembling the Laplacian;
a geometry change rebuilds both and a sheet edit just the Laplacian. We check that
the reused path gives the right answer (a linear system scales with its RHS and
matches a from-scratch solve), that the fingerprint tracks exactly the mesh-
determining inputs, and that ``free_mesh_assembly_cache`` resets cleanly.
"""
from __future__ import annotations

from dataclasses import replace

import numpy as np
import pytest
from shapely.geometry import MultiPolygon, Point, box

from pdnsolver import mesh as MESH
from pdnsolver import problem as P
from pdnsolver import solver as S

_CU = 5.95e4 * 0.035


def _strip_problem(current: float, *, length: float = 40.0,
                   conductance: float = _CU) -> P.Problem:
    """One copper strip, full-width end pads, a CurrentSource of `current` A.
    The meshes + Laplacian depend on `length` and `conductance` but never on
    `current` (it only enters the RHS), so two problems that differ only in
    `current` share one cached assembly."""
    layer = P.Layer(shape=MultiPolygon([box(0.0, 0.0, length, 4.0)]),
                    name="strip", conductance=conductance)
    src, snk = P.NodeID(), P.NodeID()
    net = P.Network(
        connections=[
            P.Connection(layer=layer, point=Point(0.01, 2.0), node_id=src,
                         region=box(0.0, 0.0, 0.5, 4.0)),
            P.Connection(layer=layer, point=Point(length - 0.01, 2.0),
                         node_id=snk,
                         region=box(length - 0.5, 0.0, length, 4.0)),
        ],
        elements=[P.CurrentSource(f=src, t=snk, current=current)],
    )
    return P.Problem(layers=[layer], networks=[net], project_name="strip")


def _potential_range(sol) -> float:
    vals = np.concatenate([np.asarray(zf.values, np.float64)
                           for ls in sol.layer_solutions for zf in ls.potentials])
    return float(vals.max() - vals.min())


@pytest.fixture(autouse=True)
def _clean_caches():
    S.free_mesh_assembly_cache()
    S.free_pardiso_cache()
    yield
    S.free_mesh_assembly_cache()
    S.free_pardiso_cache()


# Every _strip_problem is one layer (index 0) with one geom (index 0), so the
# meshed set is the same for all of them; the fingerprint differences these
# tests probe come from geometry/conductance/source, not from this set.
_PAIRS = {(0, 0)}


def test_mutating_viewer_arrays_does_not_change_next_solve(monkeypatch):
    from fypa.lean_solution import to_lean_solution

    # A partially upgraded extension should use the per-kernel fallbacks.
    monkeypatch.setattr(S, "_native", object())
    first = S.solve(_strip_problem(1.0))
    view = to_lean_solution(first).layer_solutions[0]
    coords = view.vertex_xys[0].copy()
    triangles = view.triangles[0].copy()
    assert view.power_densities[0] is not None
    power = view.power_densities[0].copy()
    view.vertex_xys[0][:] = 0.0
    view.triangles[0][:] = 0
    first.layer_solutions[0].disconnected_meshes.append(first.layer_solutions[0].meshes[0])
    second = S.solve(_strip_problem(1.0))
    assert not second.layer_solutions[0].disconnected_meshes
    updated = to_lean_solution(second).layer_solutions[0]
    np.testing.assert_array_equal(updated.vertex_xys[0], coords)
    np.testing.assert_array_equal(updated.triangles[0], triangles)
    np.testing.assert_allclose(updated.power_densities[0], power, rtol=1e-10, atol=1e-14)


def test_fingerprint_ignores_source_magnitude():
    """Only source/sink magnitude differs → identical fingerprint (RHS-only)."""
    cfg = MESH.Mesher(None).config
    assert (S._mesh_assembly_fingerprint(_strip_problem(1.0), cfg, _PAIRS)
            == S._mesh_assembly_fingerprint(_strip_problem(7.0), cfg, _PAIRS))


def test_fingerprint_tracks_geometry_and_conductance():
    """Geometry or conductance changes the meshes/Laplacian → different hash."""
    cfg = MESH.Mesher(None).config
    base = S._mesh_assembly_fingerprint(_strip_problem(1.0), cfg, _PAIRS)
    assert S._mesh_assembly_fingerprint(
        _strip_problem(1.0, length=60.0), cfg, _PAIRS) != base
    assert S._mesh_assembly_fingerprint(
        _strip_problem(1.0, conductance=_CU * 2), cfg, _PAIRS) != base


def test_fingerprint_tracks_connected_set():
    """Same geometry/conductance/seeds but a different meshed set → different
    hash (e.g. a source→resistor edit that changes which copper is live)."""
    cfg = MESH.Mesher(None).config
    base = S._mesh_assembly_fingerprint(_strip_problem(1.0), cfg, _PAIRS)
    assert S._mesh_assembly_fingerprint(
        _strip_problem(1.0), cfg, set()) != base


def test_fingerprint_tracks_network_boundaries_and_source_roots():
    cfg = MESH.Mesher.Config()
    prob = _strip_problem(1.0)
    a, b = prob.networks[0].connections
    other = _strip_problem(2.0)
    c, d = other.networks[0].connections
    prob.layers.extend(other.layers)
    source = P.CurrentSource(a.node_id, b.node_id, 1.0)
    link = P.Resistor(b.node_id, c.node_id, 0.5)
    load = P.Resistor(c.node_id, d.node_id, 0.5)
    prob.networks[:] = [P.Network([a, b], [source]), P.Network([c, d], [link, load])]
    old = S._mesh_assembly_fingerprint(prob, cfg)
    # Same four ordered terminals, but the second strip now sees a source.
    prob.networks[1] = other.networks[0]
    assert S._mesh_assembly_fingerprint(prob, cfg) != old
    # Same ordered terminals AND source flags, but the network reaches
    # the first contact on the second strip.
    prob.networks[:] = [P.Network([a, b, c], [source, link]), P.Network([d], [load])]
    assert S._mesh_assembly_fingerprint(prob, cfg) != old


def test_fingerprint_uses_ordered_content_for_shared_regions():
    import shapely

    prob = _strip_problem(1.0)
    cfg = MESH.Mesher.Config()
    a, b = prob.networks[0].connections
    same = replace(b, region=a.region)
    copy = replace(b, region=box(0.0, 0.0, 0.5, 4.0))

    def key(*connections):
        prob.networks[0].connections[:] = connections
        return S._mesh_assembly_fingerprint(prob, cfg, _PAIRS)

    base = key(a, same)
    assert base == key(a, copy)
    snapped = shapely.set_precision(copy.region, 0.25, mode="pointwise")
    assert shapely.to_wkb(snapped) == shapely.to_wkb(copy.region)
    assert base != key(a, replace(copy, region=snapped))
    assert base != key(copy, a)
    assert base != key(a, b)
    assert base != key(a, replace(copy, barrel=True))
    assert base != key(a, replace(copy, point=Point(39.0, 2.0)))
    assert base != key(a, replace(copy, region=None))
    other = replace(prob.layers[0], name="other")
    prob.layers.append(other)
    assert key(a, same) != key(a, replace(same, layer=other))


def test_display_mesh_is_opt_in_and_cache_tracks_mode(monkeypatch):
    from dataclasses import replace

    prob = _strip_problem(1.0)
    layer = replace(prob.layers[0], shape=MultiPolygon([
        *prob.layers[0].geoms, box(50.0, 0.0, 51.0, 1.0)]))
    net = prob.networks[0]
    prob = replace(prob, layers=[layer], networks=[replace(
        net, connections=[replace(c, layer=layer) for c in net.connections])])

    with monkeypatch.context() as context:
        context.setattr(S, "generate_disconnected_meshes",
                        lambda *a, **kw: pytest.fail("unexpected display meshing"))
        normal = S.solve(prob)
    assert normal.layer_solutions[0].disconnected_meshes == []
    display = S.solve(prob, mesh_disconnected=True)
    assert len(display.layer_solutions[0].disconnected_meshes) == 1
    assert _potential_range(display) == pytest.approx(_potential_range(normal), rel=1e-12)
    assert S.solve(prob).layer_solutions[0].disconnected_meshes == []


def test_value_only_resolve_reuses_assembly_and_scales(monkeypatch):
    """A value-only re-solve reuses the cached assembly verbatim and, because
    the matrix is then bit-identical, RHS ×3 → response ×3."""
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    sol1 = S.solve(_strip_problem(1.0))
    cached_first = S._mesh_assembly_cache
    assert cached_first is not None, "cache not populated after first solve"
    first_matrix = cached_first.dc_matrix
    assert first_matrix is not None

    def unexpected(*args, **kwargs):
        pytest.fail("rechecked unchanged copper contacts")

    monkeypatch.setattr(S, "resolve_connection_geoms", unexpected)
    monkeypatch.setattr(S, "network_has_a_dead_terminal", unexpected)
    sol3 = S.solve(_strip_problem(3.0))
    cached_second = S._mesh_assembly_cache
    # Same fingerprint → the cache object is reused, not rebuilt/replaced.
    assert cached_second is cached_first
    assert cached_second.dc_matrix is first_matrix

    dv1 = _potential_range(sol1)
    dv3 = _potential_range(sol3)
    assert dv1 > 0
    assert dv3 == pytest.approx(3.0 * dv1, rel=1e-7)


def test_matrix_rebuild_after_resistor_edit_on_identical_mesh(monkeypatch):
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)

    def circuit(resistance):
        p = _strip_problem(1.0)
        net = p.networks[0]
        a, b = net.connections
        net.elements.append(P.Resistor(a.node_id, b.node_id, resistance))
        return p

    before = S.solve(circuit(0.001))
    assembly = S._mesh_assembly_cache
    first_matrix = assembly.dc_matrix
    after = S.solve(circuit(0.002))
    assert S._mesh_assembly_cache is assembly
    assert assembly.dc_matrix is not first_matrix
    assert _potential_range(after) > _potential_range(before)
    S.free_mesh_assembly_cache()
    S.free_pardiso_cache()
    monkeypatch.setattr(S, "_available_memory", lambda: 0)
    fresh = S.solve(circuit(0.002))
    assert S._mesh_assembly_cache.dc_matrix is None
    assert _potential_range(after) == pytest.approx(_potential_range(fresh), rel=1e-10)


def test_dc_matrix_cache_accounts_for_backing_storage_and_key(monkeypatch):
    from types import SimpleNamespace

    from scipy import sparse

    assembly = SimpleNamespace(dc_matrix=None)
    matrix = sparse.eye(20, format="csc")
    key = (20, 20, b"remapping")
    # Simulate the spare slots retained by SciPy after duplicate removal.
    for name in ("data", "indices", "indptr"):
        part = getattr(matrix, name)
        setattr(matrix, name, np.pad(part, (0, 5))[:len(part)])
    size = matrix.data.nbytes + matrix.indptr.nbytes + matrix.indices.nbytes + len(key[2])
    monkeypatch.setattr(S, "_available_memory", lambda: 2 << 30)
    monkeypatch.setattr(S, "_DC_MATRIX_CACHE_BYTES", size - 1)
    S._retain_dc_matrix(assembly, key, matrix)
    assert assembly.dc_matrix is None
    monkeypatch.setattr(S, "_DC_MATRIX_CACHE_BYTES", size)
    monkeypatch.setattr(S, "_available_memory", lambda: (2 << 30) - 1)
    S._retain_dc_matrix(assembly, key, matrix)
    assert assembly.dc_matrix is None and matrix.data.base is not None
    monkeypatch.setattr(S, "_available_memory", lambda: 2 << 30)
    S._retain_dc_matrix(assembly, key, matrix)
    assert assembly.dc_matrix[0] == key and assembly.dc_matrix[1] is matrix
    for part in (matrix.data, matrix.indices, matrix.indptr):
        assert isinstance(part.base, S._MatrixStorage) and len(part.base) == part.nbytes
        with pytest.raises(ValueError):
            part.setflags(write=True)
    np.testing.assert_array_equal(matrix.toarray(), np.eye(20))


def test_dc_matrix_compaction_is_optional_on_allocation_failure(monkeypatch):
    from types import SimpleNamespace

    def no_room(values):
        raise MemoryError

    assembly = SimpleNamespace(dc_matrix=None)
    data = np.ones(4)[:3]
    matrix = SimpleNamespace(data=data, indices=np.arange(3), indptr=np.arange(4))
    monkeypatch.setattr(S, "_MatrixStorage", no_room)
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    S._retain_dc_matrix(assembly, (3, 3, b""), matrix)
    assert assembly.dc_matrix is None
    assert matrix.data is data


def test_private_digest_matches_fresh_bytes_and_rejects_slices_and_aliases(monkeypatch):
    from types import SimpleNamespace

    from scipy import sparse

    matrix = sparse.csc_matrix([[3.0, 0.0, 2.0], [1.0, 4.0, 0.0], [0.0, -2.0, 5.0]])
    original = S._csr_fingerprint(matrix)
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    S._retain_dc_matrix(SimpleNamespace(), (3, 3), matrix)
    assert S._csr_fingerprint(matrix) == original
    saved = matrix.data
    digest = saved.base.digest
    assert saved.base.digest is digest
    assert S._csr_fingerprint(matrix.copy()) == original

    # A full, reversed view has the same byte count but different order.
    # A contiguous subrange has the same base but different contents.
    extra = S._MatrixStorage(np.r_[0.0, saved])
    other = matrix.copy()
    for view in (saved[::-1], np.frombuffer(extra, dtype=float)[:-1],
                 saved.view(saved.dtype.newbyteorder())):
        matrix.data = view
        assert S._csr_fingerprint(matrix) != original
        other.data = view.copy()
        assert S._csr_fingerprint(matrix) == S._csr_fingerprint(other)
    mutable = saved.copy()
    matrix.data = mutable.view()
    matrix.data.flags.writeable = False
    assert S._csr_fingerprint(matrix) == original
    mutable[1] = np.nextafter(mutable[1], np.inf)
    assert S._csr_fingerprint(matrix) != original


def test_superlu_can_solve_with_read_only_cache_storage(monkeypatch):
    from types import SimpleNamespace

    from scipy import sparse

    matrix = sparse.csc_matrix([[1.0, 2.0], [3.0, 4.0]])
    expected = matrix.copy()
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    monkeypatch.setattr(S, "_HAVE_PARDISO", False)
    S._retain_dc_matrix(SimpleNamespace(), (2, 2), matrix)
    for rhs in (np.array([1.0, 2.0]), np.array([3.0, 1.0])):
        x, method, *_ = S._solve_robust(matrix, rhs)
        assert method == "superlu"
        np.testing.assert_allclose(expected @ x, rhs)
        for name in ("data", "indices", "indptr"):
            assert getattr(expected, name).tobytes() == getattr(matrix, name).tobytes()


@pytest.mark.skipif(not S._HAVE_PARDISO, reason="PARDISO unavailable")
def test_direct_pardiso_transpose_retry_preserves_read_only_buffers(monkeypatch):
    from types import SimpleNamespace

    from scipy import sparse

    S._configure_mkl_threads()
    matrix = sparse.csc_matrix([[1.0, 2.0], [3.0, 4.0]])
    expected = matrix.copy()
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    S._retain_dc_matrix(SimpleNamespace(), (2, 2), matrix)
    rhs = np.array([1.0, 2.0])
    solved = S._pardiso_solve_unsym(matrix.T, rhs)
    np.testing.assert_allclose(expected.T @ solved, rhs)
    for name in ("data", "indices", "indptr"):
        assert getattr(expected, name).tobytes() == getattr(matrix, name).tobytes()


def test_matrix_rebuild_tracks_remap_and_stamp_positions(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    assembly = SimpleNamespace(mesh_rows=np.array([1, 2], dtype=np.int32),
                               mesh_cols=np.array([0, 1], dtype=np.int32),
                               mesh_vals=np.array([7.0, 8.0]), dc_matrix=None)

    def matrix(row, col, inverse):
        return S._assemble_dc_matrix(
            assembly, [row], [col], [1.5], 3, 2, np.array(inverse, dtype=np.int32), [],
        )

    a = matrix(0, 0, [0, 0, 1])
    assert a is matrix(0, 0, [0, 0, 1])
    b = matrix(0, 0, [0, 1, 1])
    c = matrix(2, 0, [0, 1, 1])
    d = matrix(2, 2, [0, 1, 1])
    monkeypatch.setattr(S, "_available_memory", lambda: 0)
    assert d is matrix(2, 2, [0, 1, 1])
    assert assembly.dc_matrix is None
    np.testing.assert_array_equal(a.toarray(), [[8.5, 0], [8, 0]])
    np.testing.assert_array_equal(b.toarray(), [[1.5, 0], [7, 8]])
    np.testing.assert_array_equal(c.toarray(), [[0, 0], [8.5, 8]])
    np.testing.assert_array_equal(d.toarray(), [[0, 0], [7, 9.5]])


def test_cached_resolve_matches_fresh_resolve():
    """The cached value-only re-solve equals a from-scratch solve of the same
    problem - reuse changes speed, never the result."""
    S.solve(_strip_problem(1.0))            # populate the cache
    sol_cached = S.solve(_strip_problem(2.5))   # reuse it (value-only)

    S.free_mesh_assembly_cache()
    sol_fresh = S.solve(_strip_problem(2.5))     # fresh mesh + assembly

    assert _potential_range(sol_cached) == pytest.approx(
        _potential_range(sol_fresh), rel=1e-9)


@pytest.mark.parametrize("available, release", [
    (0, True), ((8 << 30) - 1, True), (8 << 30, False),
])
def test_geometry_miss_checks_pressure_before_connectivity(monkeypatch, available, release):
    import sys
    from types import SimpleNamespace
    import weakref

    monkeypatch.setenv("FYPA_CUDSS", "0")
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    S.solve(_strip_problem(1.0))
    initial = S._mesh_assembly_cache
    assert initial is not None and initial.dc_matrix is not None
    old = weakref.ref(initial)
    matrix = weakref.ref(initial.dc_matrix[1])
    del initial
    S.free_pardiso_cache()
    generation = S._pardiso_generation

    # Exercise the actual cache release path without needing MKL or a GPU.
    retired = []

    def record(which):
        retired.append((which, S._mesh_assembly_lock.locked(), S._sym_solver_lock.locked()))

    monkeypatch.setattr(S, "_unsym_cache", SimpleNamespace(free=lambda: record("LU")))
    monkeypatch.setattr(S, "_adjoint_cache", ((), ()))
    worker = SimpleNamespace(close=lambda *, force: record("forced" if force else "GPU"))
    monkeypatch.setitem(sys.modules, "fypa._cudss", worker)
    monkeypatch.setattr(S, "_available_memory", lambda: available)

    def before_connectivity(layers):
        assert (old() is None) is release
        assert (matrix() is None) is release
        assert (S._unsym_cache is None) is release
        assert (S._adjoint_cache is None) is release
        assert S._pardiso_generation == generation + int(release)
        assert sorted(retired) == ([("GPU", False, False), ("LU", False, False)]
                                   if release else [])
        raise S.SolveCancelled("stop before meshing")

    monkeypatch.setattr(S, "construct_strtrees_from_layers", before_connectivity)
    with pytest.raises(S.SolveCancelled, match="stop before meshing"):
        S.solve(_strip_problem(1.0, length=60.0))
    assert (S._mesh_assembly_cache is None) is release


def test_geometry_hit_skips_pressure_probe_and_preserves_native_state(monkeypatch):
    from types import SimpleNamespace

    previous = SimpleNamespace(fingerprint="same")
    monkeypatch.setattr(S, "_mesh_assembly_cache", previous)
    monkeypatch.setattr(S, "_available_memory", lambda: pytest.fail("probe on hit"))
    with monkeypatch.context() as guard:
        guard.setattr(S, "free_pardiso_cache", lambda: pytest.fail("retired on hit"))
        assert S._lookup_mesh_assembly("same") is previous


def test_low_memory_remesh_retires_factors_left_by_mesh_only_clear(monkeypatch):
    from types import SimpleNamespace

    releases = []
    native = SimpleNamespace(free_memory=lambda *, everything: releases.append(everything))
    monkeypatch.setattr(S, "_sym_solver", native)
    monkeypatch.setattr(S, "_available_memory", lambda: 0)
    assert S._lookup_mesh_assembly("new") is None
    assert S._sym_solver is None
    assert releases == [True]


def test_old_probe_cannot_discard_newer_mesh_or_call_killed_solver(monkeypatch):
    from types import SimpleNamespace

    replacement = SimpleNamespace(fingerprint="replacement")
    monkeypatch.setattr(S, "_mesh_assembly_cache", SimpleNamespace(fingerprint="old"))
    unsafe = SimpleNamespace(free=lambda: pytest.fail("entered a killed native solver"))
    monkeypatch.setattr(S, "_unsym_cache", unsafe)
    generation = S._pardiso_generation

    def reset_while_sampling():
        assert not S._mesh_assembly_lock.locked()
        S.force_reset_caches_after_terminate()
        monkeypatch.setattr(S, "_mesh_assembly_cache", replacement)
        return 0

    monkeypatch.setattr(S, "_available_memory", reset_while_sampling)
    assert S._lookup_mesh_assembly("other") is None
    assert S._mesh_assembly_cache is replacement
    assert S._pardiso_generation == generation + 1


def test_geometry_change_rebuilds_assembly():
    """A different board misses the cache and replaces it, still solving right."""
    S.solve(_strip_problem(1.0, length=40.0))
    first = S._mesh_assembly_cache
    assert first is not None

    sol = S.solve(_strip_problem(1.0, length=60.0))
    second = S._mesh_assembly_cache
    assert second is not first
    assert second.fingerprint != first.fingerprint
    assert _potential_range(sol) > 0


def test_conductance_change_rebuilds_assembly():
    """Same geometry, changed conductance (a stackup edit) rebuilds - the
    Laplacian scales with conductance, so the cached triples can't be reused."""
    S.solve(_strip_problem(1.0))
    first = S._mesh_assembly_cache
    S.solve(_strip_problem(1.0, conductance=_CU * 2))
    second = S._mesh_assembly_cache
    assert second.fingerprint != first.fingerprint


def test_free_mesh_assembly_cache_resets_and_resolves():
    """Dropping the cache must not break the next solve."""
    sol_a = S.solve(_strip_problem(2.0))
    S.free_mesh_assembly_cache()
    assert S._mesh_assembly_cache is None
    sol_b = S.solve(_strip_problem(2.0))  # re-meshes from scratch

    assert _potential_range(sol_a) == pytest.approx(_potential_range(sol_b),
                                                    rel=1e-9)


def test_free_mesh_assembly_cache_is_safe_when_empty():
    """Calling the free hook with nothing cached is a no-op, never raises."""
    S.free_mesh_assembly_cache()
    S.free_mesh_assembly_cache()


@pytest.mark.parametrize("thermal", (False, True))
def test_sheet_edit_reuses_mesh_only_and_matches_clean_remesh(monkeypatch, thermal):
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    setup = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=80.) if thermal else None

    def solve(sigma):
        p = _strip_problem(.5, conductance=sigma)
        p = replace(p, sensitivity_targets=(("load", p.networks[0].elements[0]),))
        return S.solve(p, thermal=setup)

    before = solve(_CU)
    old = S._mesh_assembly_cache
    original = old.mesh_vals.copy()
    old_matrix = old.dc_matrix
    assert old_matrix is not None and before.sensitivity

    def unexpected(*args, **kwargs):
        pytest.fail("Remeshing unchanged geometry on a sheet conductance edit")

    with monkeypatch.context() as m:
        m.setattr(S, "construct_strtrees_from_layers", unexpected)
        m.setattr(S, "generate_meshes_for_problem", unexpected)
        m.setattr(S.NodeIndexer, "_construct_kdtrees", unexpected)
        after = solve(_CU * 1.23)
        warm = S._mesh_assembly_cache
        assert warm is not old and warm.meshes is old.meshes
        assert warm.vindex is old.vindex
        assert warm.layer_to_kdtree is old.layer_to_kdtree
        assert warm.fingerprint.topology == old.fingerprint.topology
        assert warm.fingerprint.conductances != old.fingerprint.conductances
        assert warm.dc_matrix is not old_matrix and old.dc_matrix is old_matrix
        assert old.mesh_vals.tobytes() == original.tobytes()
        assert warm.mesh_vals.tobytes() != original.tobytes()
        assert _potential_range(after) < _potential_range(before)
        repeat = solve(_CU * 1.23)
        assert S._mesh_assembly_cache is warm
        assert _potential_range(repeat) == pytest.approx(_potential_range(after), rel=1e-8)

    S.free_mesh_assembly_cache()
    S.free_pardiso_cache()
    fresh = solve(_CU * 1.23)
    rebuilt = S._mesh_assembly_cache
    assert warm.fingerprint == rebuilt.fingerprint and warm.meshes is not rebuilt.meshes
    assert warm.mesh_vals.tobytes() == rebuilt.mesh_vals.tobytes()
    assert S._csr_fingerprint(warm.dc_matrix[1]) == S._csr_fingerprint(rebuilt.dc_matrix[1])
    assert _potential_range(after) == pytest.approx(_potential_range(fresh), rel=1e-9)
    assert (after.sensitivity["load"]["objective_v"]
            == pytest.approx(fresh.sensitivity["load"]["objective_v"], rel=1e-9))
    assert (after.solver_info.max_temperature_rise_c
            == pytest.approx(fresh.solver_info.max_temperature_rise_c, rel=1e-7))


def test_sheet_edit_cannot_republish_after_cache_reset(monkeypatch):
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    before = S.solve(_strip_problem(1.))
    original = S.process_mesh_laplace_operators

    def interrupt(*args):
        S.free_mesh_assembly_cache()
        return original(*args)

    monkeypatch.setattr(S, "process_mesh_laplace_operators", interrupt)
    after = S.solve(_strip_problem(1., conductance=_CU * 2))
    assert S._mesh_assembly_cache is None
    assert _potential_range(after) == pytest.approx(_potential_range(before) / 2, rel=1e-8)


def test_sheet_edit_failure_never_changes_retained_values(monkeypatch):
    monkeypatch.setattr(S, "_available_memory", lambda: 8 << 30)
    S.solve(_strip_problem(1.))
    old = S._mesh_assembly_cache
    matrix = old.dc_matrix

    def fail(*args):
        raise MemoryError("no more memory")

    monkeypatch.setattr(S, "process_mesh_laplace_operators", fail)
    with pytest.raises(MemoryError):
        S.solve(_strip_problem(1., conductance=_CU * 2))
    assert S._mesh_assembly_cache is old and old.dc_matrix is matrix


def test_sheet_edit_does_not_keep_two_laplacians_under_memory_pressure(monkeypatch):
    S.solve(_strip_problem(1.))
    first = S._mesh_assembly_cache
    monkeypatch.setattr(S, "_available_memory", lambda: (8 << 30) - 1)
    S.solve(_strip_problem(1., conductance=_CU * 2))
    assert S._mesh_assembly_cache.meshes is not first.meshes

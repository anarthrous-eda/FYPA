"""The board thermal model (pdnsolver.thermal) against closed forms."""
from __future__ import annotations

import math

import numpy as np
import pytest
import scipy.special
from shapely.geometry import Point, box

from pdnsolver import thermal as TH

H = 20.0                      # W/(m²·K), both faces combined
T_CU = 0.035


def _uniform_rise(board, layer, watts_per_mm2):
    heat = np.zeros(board.n_unknowns)
    u = board.unknown_of[layer][board.unknown_of[layer] >= 0]
    heat[u] = watts_per_mm2 * board.dx * board.dx
    return board.solve(heat)


def test_uniform_heating_of_one_sheet_is_q_over_h():
    outline = box(0, 0, 50, 40)
    board = TH.build_thermal_board(
        outline, [TH.ThermalLayer(T_CU, outline)], [], H, cell_mm=1.0)
    q = 1e-4                                   # W/mm² = 100 W/m²
    t = _uniform_rise(board, 0, q)
    assert np.allclose(t, q * 1e6 / H, rtol=1e-9)


def test_heat_on_the_top_crosses_the_laminate():
    """Uniform heat on the top of a two-layer board: half the coefficient on
    each face, and the laminate (t / k_z) in between. The bottom's share
    first crosses the laminate (flux h_face·T_bot = k_z/t·(T_top − T_bot)),
    and the two faces together shed q, so with β = h_face·t/k_z

        T_bot = q / (h_face·(2 + β)),  T_top = T_bot·(1 + β)."""
    outline = box(0, 0, 30, 30)
    t_lam = 1.5
    board = TH.build_thermal_board(
        outline, [TH.ThermalLayer(T_CU, outline, dielectric_below_mm=t_lam),
                  TH.ThermalLayer(T_CU, outline)], [], H, cell_mm=1.0)
    q = 1e-4
    t = _uniform_rise(board, 0, q)
    top = t[board.unknown_of[0][board.unknown_of[0] >= 0]]
    bot = t[board.unknown_of[1][board.unknown_of[1] >= 0]]
    h_face = 0.5 * H * 1e-6
    k_z = TH.K_LAMINATE_Z_W_PER_MK * 1e-3
    beta = h_face * t_lam / k_z
    assert np.allclose(bot, q / (h_face * (2 + beta)), rtol=1e-6)
    assert np.allclose(top, bot * (1 + beta), rtol=1e-6)


def test_point_source_spreads_like_a_cooling_fin():
    """A point source on one convecting copper sheet: the rise falls off as

        T(r) = P / (2π·G) · K0(r/λ),   λ = √(G / h),  G = k·t

    (a thin fin). Checked a few cells out, where the grid resolves it."""
    r_board = 120.0
    outline = Point(0, 0).buffer(r_board, quad_segs=64)
    t_cu = 0.070                                # 2 oz, so λ ≈ 37 mm
    board = TH.build_thermal_board(
        outline, [TH.ThermalLayer(t_cu, outline)], [], H, cell_mm=0.5)
    # Centre the source on a cell.
    row, col = board.cell_of(np.array([0.0]), np.array([0.0]))
    xs = board.x0 + (col + 0.5) * board.dx
    ys = board.y0 + (row + 0.5) * board.dx
    p = 1.0
    heat = np.zeros(board.n_unknowns)
    heat[board.unknown_at(np.array([0]), xs, ys)] = p
    t = board.solve(heat)
    g = TH.K_COPPER_W_PER_MK * 1e-3 * t_cu
    lam = math.sqrt(g / (H * 1e-6))
    for r in (5.0, 15.0, 40.0):
        u = board.unknown_at(np.array([0]), xs + r, ys)
        expected = p / (2 * math.pi * g) * scipy.special.k0(r / lam)
        assert t[u][0] == pytest.approx(expected, rel=0.03), r


def test_coverage_counts_any_net_and_holes_do_not_erase_other_copper():
    """A plane with an antipad, and another net's via pad inside it: the
    pad's copper must survive the plane's hole."""
    from shapely.geometry import MultiPolygon
    plane = box(0, 0, 10, 10).difference(Point(5, 5).buffer(1.0))
    pad = Point(5, 5).buffer(0.5)
    cov = TH._coverage(MultiPolygon([plane, pad]), 0, 0, 0.25, 40, 40)
    # Centre cell is the pad's; a cell inside the antipad ring is empty.
    assert cov[20, 20] == pytest.approx(1.0)
    assert cov[20, 23] == pytest.approx(0.0)
    assert cov[2, 2] == pytest.approx(1.0)


# ---------------------------------------------------------------- coupled solve

def _hot_trace_solve(board_model: bool):
    """A 1 mm, 40 mm trace carrying 5 A on the top of a 50 x 50 mm board
    whose bottom layer is a solid plane of another net."""
    from shapely.geometry import MultiPolygon

    from pdnsolver import problem as P
    from pdnsolver import solver as S

    S.free_mesh_assembly_cache()
    g = 5.95e4 * T_CU
    trace = box(5, 24.5, 45, 25.5)
    lay = P.Layer(shape=MultiPolygon([trace]), name="Top|VCC", conductance=g)
    pa, pb = box(5, 24.5, 6, 25.5), box(44, 24.5, 45, 25.5)
    a, b = P.NodeID(), P.NodeID()
    net = P.Network(connections=[
        P.Connection(layer=lay, point=pa.centroid, node_id=a, region=pa),
        P.Connection(layer=lay, point=pb.centroid, node_id=b, region=pb),
    ], elements=[P.CurrentSource(f=b, t=a, current=5.0)])
    board = None
    if board_model:
        outline = box(0, 0, 50, 50)
        board = TH.build_thermal_board(
            outline,
            [TH.ThermalLayer(T_CU, trace, dielectric_below_mm=1.5),
             TH.ThermalLayer(T_CU, outline)],
            [], H, cell_mm=0.5)
        board.problem_layer_map = [0]
    cfg = S.ThermalConfig(enabled=True, heat_transfer_w_per_m2k=H,
                          max_iterations=20, board=board)
    sol = S.solve(P.Problem(layers=[lay], networks=[net]), thermal=cfg)
    S.free_mesh_assembly_cache()
    iso = S.solve(P.Problem(layers=[lay], networks=[net]))
    # The portable viewer result retains spatial values and the run's reference.
    from fypa.lean_solution import to_lean_solution
    from fypa.viewer.display import has_temperature_field
    lean = to_lean_solution(sol)
    assert has_temperature_field(lean)
    assert lean.solver_info["thermal_ambient_c"] == cfg.ambient_c
    assert not has_temperature_field(to_lean_solution(iso))
    rise = np.concatenate([np.asarray(r.values) for r in
                           sol.layer_solutions[0].temperature_rises])

    np.testing.assert_array_equal(np.concatenate(lean.layer_solutions[0].temperature_rises),
                                  rise.astype(np.float32))
    assert lean.layer_solutions[0].max_temperature_rise_c == float(rise.max())

    def _drop(s):
        v = np.concatenate([np.asarray(p.values)
                            for p in s.layer_solutions[0].potentials])
        return v.max() - v.min()
    return sol, rise, _drop(sol), _drop(iso)


def test_board_model_spreads_the_heat_of_a_hot_trace():
    local, rise_local, drop_local, drop_iso = _hot_trace_solve(False)
    spread, rise_board, drop_board, _ = _hot_trace_solve(True)
    assert spread.solver_info.thermal_converged
    # The plane under the trace (and the laminate around it) carry the heat
    # away: the trace runs far cooler than shedding it on the spot.
    assert 0.0 < rise_board.max() < 0.5 * rise_local.max()
    # Still hotter than ambient, so still more resistive than isothermal.
    assert drop_iso < drop_board < drop_local


@pytest.mark.parametrize("board_model", [True, False])
def test_copper_loss_of_a_heated_trace_is_the_power_put_in(board_model):
    """The saved power density is the heated copper's, with either heat
    model: summed over the trace it is the 5 A times the voltage across it.
    With the unheated conductance it reads 9 % high on the board model."""
    sol, rise, drop, _ = _hot_trace_solve(board_model)
    assert rise.max() > 20.0
    loss = 0.0
    for ls in sol.layer_solutions:
        for msh, power in zip(ls.meshes, ls.power_densities, strict=True):
            p = np.asarray(msh._source_xys)[np.asarray(msh._source_tris)]
            e1, e2 = p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]
            loss += float(np.sum(power.values * 0.5 * np.abs(
                e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0])))
    assert loss == pytest.approx(5.0 * drop, rel=1e-9)


def test_lumped_heat_counts_real_parts_and_regulator_loss_only():
    """A heat-source resistor dissipates I²R at its pads, a star-coupling
    resistor nothing, and a regulator its input minus output power."""
    from types import SimpleNamespace

    from pdnsolver import problem as P
    from pdnsolver import solver as S

    lay = SimpleNamespace()
    a, b, c, d = (P.NodeID() for _ in range(4))
    vp, vn, sf, st = (P.NodeID() for _ in range(4))
    part = P.Resistor(a=a, b=b, resistance=0.5, heat_source=True)
    coupling = P.Resistor(a=c, b=d, resistance=0.1)
    reg = P.VoltageRegulator(v_p=vp, v_n=vn, s_f=sf, s_t=st,
                             voltage=1.0, gain=0.25)

    def _conn(node, x):
        return SimpleNamespace(layer=lay, point=Point(x, 0), node_id=node)
    nets = [
        SimpleNamespace(elements=[part, coupling],
                        connections=[_conn(a, 0), _conn(b, 1), _conn(c, 5),
                                     _conn(d, 6)]),
        SimpleNamespace(elements=[reg],
                        connections=[_conn(vp, 10), _conn(sf, 11)]),
    ]
    order = [a, b, c, d, vp, vn, sf, st]
    v = np.zeros(len(order) + 1)
    vals = {a: 2.0, b: 1.0, c: 1.0, d: 0.0, vp: 1.0, vn: 0.0, sf: 5.0, st: 0.0}
    for i, n in enumerate(order):
        v[i] = vals[n]
    v[-1] = 2.0                                    # regulator output current
    indexer = SimpleNamespace(
        node_to_global_index={n: i for i, n in enumerate(order)},
        extra_source_to_global_index={reg: len(order)})
    layers, xs, _ys, watts = S._lumped_heat_sources(
        nets, indexer, v, {id(lay): 0}, np.array([0]))
    by_x = dict(zip(xs.tolist(), watts.tolist()))
    # Part: (1 V)² / 0.5 Ω = 2 W, half at each pad; the coupling: nothing.
    assert by_x[0.0] == pytest.approx(1.0) and by_x[1.0] == pytest.approx(1.0)
    assert 5.0 not in by_x and 6.0 not in by_x
    # Regulator: in 5 V · 0.25 · 2 A = 2.5 W, out 1 V · 2 A = 2 W → 0.5 W.
    assert by_x[10.0] + by_x[11.0] == pytest.approx(0.5)
    assert set(layers.tolist()) == {0}


def test_coverage_reads_a_collection_of_per_net_multipolygons():
    """The loader hands each layer over as a GeometryCollection of per-net
    MultiPolygons; one level of unwrapping read that as no copper at all."""
    import shapely
    from shapely.geometry import MultiPolygon
    a = MultiPolygon([box(0, 0, 5, 10)])
    b = MultiPolygon([box(5, 0, 10, 10)])
    cov = TH._coverage(shapely.GeometryCollection([a, b]), 0, 0, 0.5, 20, 20)
    assert cov.mean() == pytest.approx(1.0)


@pytest.mark.parametrize("missing", [False, True])
def test_prepared_triangle_cells_match_scatter_with_moving_point_sources(missing, monkeypatch):
    # The identity "solve" exposes the exact heat deposited in each cell.
    # A cutout also exercises the nearest-inside fallback.
    unknowns = np.array([[[0, 1, 2], [3, -1, 4]], [[5, 6, 7], [8, -1, 9]]])
    board = TH.ThermalBoard(0., 0., 1., 3, 2, 2, unknowns, 10, _factor=lambda h: h)
    rng = np.random.default_rng(155)
    xy = rng.uniform(-1., 4., size=(2, 2079))
    layers = rng.integers(-1 if missing else 0, 2, size=xy.shape[1])
    original = board.unknown_at
    u = original(layers, *xy)
    known = u >= 0
    visited = []

    def trace(layer, x, y):
        visited.append(len(layer))
        return original(layer, x, y)

    monkeypatch.setattr(board, "unknown_at", trace)
    evaluate = board.prepare_triangles(layers, *xy)
    assert visited == [len(u)]
    for i in range(5):
        watts = rng.random(len(u))
        heat = np.zeros(10)
        np.add.at(heat, u[known], watts[known])
        point_xy = rng.uniform(0., 3., size=(2, 5))
        p = rng.integers(-1, 2, size=5)
        q = rng.random(len(p))
        index = original(p, *point_xy)
        np.add.at(heat, index[index >= 0], q[index >= 0])
        expected = np.zeros(len(u))
        expected[known] = heat[u[known]]
        actual = evaluate(watts, p, *point_xy, q)
        assert actual.tobytes() == expected.tobytes()
        assert visited == [len(u)] + [5] * (i + 1)
    once = board.rise_for(layers, *xy, watts)
    assert once.tobytes() == evaluate(watts).tobytes()
    board.close()
    with pytest.raises(RuntimeError, match="closed"):
        evaluate(watts)


def test_solver_prepares_thermal_centroids_only_once(monkeypatch):
    seen = []
    prepare = TH.ThermalBoard.prepare_triangles

    def trace(self, *args):
        seen.append(len(args[0]))
        return prepare(self, *args)

    monkeypatch.setattr(TH.ThermalBoard, "prepare_triangles", trace)
    sol, rises, _, _ = _hot_trace_solve(True)
    assert sol.solver_info.thermal_iterations > 1
    assert seen == [rises.size]


@pytest.mark.parametrize("scale", (0.1, 1.0, 1.13))
def test_coverage_respects_mask_origins_and_nested_geometry(scale):
    from PIL import Image, ImageDraw
    from shapely.geometry import GeometryCollection, MultiPolygon, Polygon

    # Include clipped holes, a negative origin, subpixel edges and multiple
    # batches. The second net deposits copper inside the first net's hole.
    x0, y0 = -1.7, -0.3
    rim = Polygon(
        [(-1.05, -0.1), (6.1, 0.5), (5.05, 7.99), (0.3, 2.55)],
        holes=[[(0.8, 0.65), (4.11, 1.7), (1.15, 1.75)]],
    )
    pad = box(1.11, 1.1, 1.18, 1.66)
    copper = GeometryCollection([
        GeometryCollection([MultiPolygon([rim]), GeometryCollection([pad])]),
        *[box(0., 0., .25, .13)] * 515, Point(10, 11),
    ])
    ss = TH._COVERAGE_SUPERSAMPLE
    target = Image.new("L", (20 * ss, 15 * ss), 0)

    def px(ring):
        return [((x - x0) * (ss / scale), (y - y0) * (ss / scale))
                for x, y in ring.coords]

    ext = px(rim.exterior)
    a = max(math.floor(min(x for x, y in ext)), 0)
    b = max(math.floor(min(y for x, y in ext)), 0)
    c = min(math.ceil(max(x for x, y in ext)) + 1, target.width)
    d = min(math.ceil(max(y for x, y in ext)) + 1, target.height)
    mask = Image.new("L", (c-a, d-b), 0)
    draw = ImageDraw.Draw(mask)
    draw.polygon([(x-a, y-b) for x, y in ext], fill=255)
    draw.polygon([(x-a, y-b) for x, y in px(rim.interiors[0])], fill=0)
    target.paste(255, (a, b, c, d), mask)
    for shape in (pad, box(0., 0., .25, .13)):
        ImageDraw.Draw(target).polygon(px(shape.exterior), fill=255)
    expected = np.asarray(target, dtype=np.float64).reshape(15, ss, 20, ss)
    actual = TH._coverage(copper, x0, y0, scale, 20, 15)
    np.testing.assert_array_equal(actual, expected.mean(axis=(1, 3)) / 255.0)


def test_thermal_barrels_cover_their_span_in_input_order(monkeypatch):
    records = []

    def capture(matrix):
        records.append(matrix)
        return lambda h: h, None, "test"

    monkeypatch.setattr(TH, "_factorize_spd", capture)
    shape = box(-2, -1, 2, 2)
    layers = [TH.ThermalLayer(t, shape, d)
              for t, d in ((.035, .17), (.07, .28), (.018, 0.))]
    vias = [
        TH.ThermalVia(-1.15, -.25, -2, 7, .035),
        TH.ThermalVia(-1.25, -.45, 0, 1, .0888),
        TH.ThermalVia(2.1, 1.99, 1, 2, .071),
        TH.ThermalVia(-1.15, -.25, 0, 2, .01),
        TH.ThermalVia(1.7, 1.7, 0, 2, 0.),
    ]
    board = TH.build_thermal_board(shape, layers, vias, 20., cell_mm=1.)
    for layer in range(2):
        t = layers[layer].dielectric_below_mm
        length = t + .5 * (layers[layer].copper_thickness_mm +
                           layers[layer + 1].copper_thickness_mm)
        for row, col in np.ndindex(3, 4):
            barrel = 0.
            for via in vias:
                r = int(np.clip(via.y_mm + 1., 0, 2))
                c = int(np.clip(via.x_mm + 2., 0, 3))
                if via.top <= layer < via.bottom and (r, c) == (row, col):
                    barrel += TH.K_COPPER_W_PER_MK * .001 * via.copper_area_mm2 / length
            i, j = board.unknown_of[layer:layer + 2, row, col]
            g = TH.K_LAMINATE_Z_W_PER_MK * .001 / t + barrel
            assert records[0][i, j] == records[0][j, i] == -g
    board.close()


@pytest.mark.parametrize("fails", [False, True])
def test_discarding_thermal_solver_releases_symbolic_and_numeric_storage(monkeypatch, fails):
    import sys
    from types import SimpleNamespace

    events = []

    class Factor:
        def factorize(self, matrix):
            if fails:
                raise ArithmeticError("cannot factor")

        def solve(self, matrix, rhs):
            return rhs

        def free_memory(self, everything=False):
            events.append(everything)

    mock = SimpleNamespace(PyPardisoSolver=lambda mtype: Factor())
    monkeypatch.setitem(sys.modules, "pypardiso", mock)
    shape = box(0, 0, 2, 2)
    layer = TH.ThermalLayer(0.035, shape)
    board = TH.build_thermal_board(shape, [layer], [], 20., cell_mm=1.)
    assert board.info["factor"] == ("superlu" if fails else "pardiso")
    assert events == ([True] if fails else [])
    board.close()
    board.close()
    assert events == [True]


@pytest.mark.parametrize("x, y, area", [(np.nan, 0, 1), (0, np.inf, 1), (0, 0, np.nan)])
def test_invalid_thermal_via_does_not_silently_drop_heat_paths(x, y, area):
    shape = box(0, 0, 2, 2)
    layers = [TH.ThermalLayer(.035, shape, .1), TH.ThermalLayer(.035, shape)]
    via = TH.ThermalVia(x, y, 0, 1, area)
    with pytest.raises(ValueError, match="thermal via"):
        TH.build_thermal_board(shape, layers, [via], 20., cell_mm=1.)


# --- The board model kept between solves ---------------------------------------

@pytest.fixture
def board_cache():
    TH.free_board_cache()
    yield
    TH.free_board_cache()


def _kept_board(events, size=1 << 20):
    shape = box(0, 0, 4, 3)
    board = TH.build_thermal_board(
        shape, [TH.ThermalLayer(T_CU, shape)], [], H, cell_mm=1.0)
    board.info["factor_bytes"] = size
    release = board._release

    def closing():
        events.append("closed")
        if release is not None:
            release()

    board._release = closing
    return board


def test_board_is_borrowed_and_returned_by_key_and_copper_identity(board_cache):
    events = []
    copper = [box(0, 0, 1, 1), box(1, 1, 2, 2)]
    plenty = lambda: 64 << 30  # noqa: E731
    board = _kept_board(events)
    taken, generation = TH.take_board(("k",), copper)
    assert taken is None
    assert TH.return_board(("k",), copper, board, generation, plenty)

    # The same key and the same geometry objects: borrowed, not rebuilt.
    taken, generation = TH.take_board(("k",), copper)
    assert taken is board and TH._cache is None and events == []
    assert TH.return_board(("k",), copper, board, generation, plenty)

    # Equal copper in new objects is different copper as far as this knows.
    taken, generation = TH.take_board(("k",), [box(0, 0, 1, 1), box(1, 1, 2, 2)])
    assert taken is None and events == ["closed"] and board._factor is None

    other = _kept_board(events)
    assert TH.return_board(("k",), copper, other, generation, plenty)
    taken, _ = TH.take_board(("another key",), copper)
    assert taken is None and events == ["closed", "closed"]


def test_board_is_not_kept_when_memory_is_short_or_the_size_unknown(board_cache):
    events = []
    copper = [box(0, 0, 1, 1)]
    _, generation = TH.take_board(("k",), copper)
    small = _kept_board(events, size=100 << 20)
    assert not TH.return_board(("k",), copper, small, generation, lambda: 1 << 30)
    assert TH.return_board(("k",), copper, small, generation, lambda: 2 << 30)
    TH.free_board_cache()
    _, generation = TH.take_board(("k",), copper)

    large = _kept_board(events, size=2 << 30)
    assert not TH.return_board(("k",), copper, large, generation, lambda: 7 << 30)
    assert TH.return_board(("k",), copper, large, generation, lambda: 8 << 30)
    TH.free_board_cache()
    _, generation = TH.take_board(("k",), copper)

    for size in (0, None, TH._BOARD_CACHE_BYTES + 1):
        unknown = _kept_board(events, size=size)
        assert not TH.return_board(("k",), copper, unknown, generation, lambda: 64 << 30)
        unknown.close()
    assert TH._cache is None


def test_freeing_the_cache_stops_a_board_in_flight_from_being_kept(board_cache):
    events = []
    copper = [box(0, 0, 1, 1)]
    plenty = lambda: 64 << 30  # noqa: E731
    board = _kept_board(events)
    _, generation = TH.take_board(("k",), copper)
    TH.free_board_cache()  # a cancelled solve
    assert not TH.return_board(("k",), copper, board, generation, plenty)
    assert TH._cache is None and events == []
    board.close()

    # After a killed solve thread the native factor is never called again.
    kept = _kept_board(events)
    _, generation = TH.take_board(("k",), copper)
    assert TH.return_board(("k",), copper, kept, generation, plenty)
    del events[:]
    TH.forget_board_cache()
    assert TH._cache is None and events == []
    assert not TH.return_board(("k",), copper, kept, generation, plenty)
    kept.close()


def test_repeat_solve_reuses_the_board_model_and_matches(board_cache, monkeypatch, caplog):
    """Loader level: the second solve of the same copper borrows the model,
    gives the same answer, and an isothermal solve frees it."""
    from pathlib import Path

    from fypa.altium import loader
    from pdnsolver import solver as S

    monkeypatch.setattr(S, "_available_memory", lambda: 64 << 30)
    loaded = loader.load_project(
        Path("ExampleDesigns/KiCad_Sandbox/KiCad_Sandbox.kicad_pcb"))
    settings = loader.SolveSettings()
    settings.electrothermal = True
    config = settings.mesher_config()
    built = []
    build = TH.build_thermal_board

    def counting(*args, **kwargs):
        built.append(1)
        return build(*args, **kwargs)

    monkeypatch.setattr(TH, "build_thermal_board", counting)
    try:
        first, _p, _v, _s, layers, _i = loader.solve_problem_adaptive(
            loader.clone_loaded_for_edit(loaded), config,
            thermal_config=settings.thermal_config())
        assert built == [1] and TH._cache is not None
        kept = TH._cache[2]
        with caplog.at_level("INFO", logger="fypa.altium.loader"):
            again, *_ = loader.solve_problem_adaptive(
                loader.clone_loaded_for_edit(loaded), config,
                thermal_config=settings.thermal_config(), per_net_layers=layers)
        assert "Reusing the board thermal model" in caplog.text
        assert built == [1] and TH._cache[2] is kept
        assert first.solver_info.thermal_iterations == again.solver_info.thermal_iterations
        # Rounding only: the warm solve refactorises where the cold one
        # analysed afresh, and threaded factorisations differ run to run.
        assert first.solver_info.max_temperature_rise_c == pytest.approx(
            again.solver_info.max_temperature_rise_c, rel=1e-6)
        for a, b in zip(first.layer_solutions, again.layer_solutions, strict=True):
            for x, y in zip(a.potentials, b.potentials, strict=True):
                np.testing.assert_allclose(x.values, y.values, rtol=0, atol=1e-6)

        # A different coefficient is a different model.
        settings.heat_transfer_w_per_m2k = 55.0
        loader.solve_problem_adaptive(
            loader.clone_loaded_for_edit(loaded), config,
            thermal_config=settings.thermal_config(), per_net_layers=layers)
        assert built == [1, 1] and TH._cache[2] is not kept and kept._factor is None

        # Electro-thermal switched off: nothing is kept for it.
        settings.electrothermal = False
        loader.solve_problem_adaptive(
            loader.clone_loaded_for_edit(loaded), config,
            thermal_config=settings.thermal_config(), per_net_layers=layers)
        assert TH._cache is None
    finally:
        S.free_pardiso_cache()
        S.free_mesh_assembly_cache()

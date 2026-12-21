"""The solver's "Ground node current is not zero" warning.

A sound solve leaves its voltage reference carrying nothing but round-off.
That round-off follows the rail voltage and the copper's conductance, not
the load, so the warning used to fire on a board with a high rail and
little or no load current, and with no sink current at all it read "inf% of
total sink current 0 A". These tests hold three things: such a board is
quiet, a loop that does not close through copper still warns, and the
message never divides by a zero total.
"""
from __future__ import annotations

import types
import warnings

import numpy as np
import pytest
from shapely.geometry import MultiPolygon, Point, box

from pdnsolver import mesh as M
from pdnsolver import problem as P
from pdnsolver import solver as S

G_1OZ = 5.95e4 * 0.035      # sheet conductance of 1 oz copper, S
LENGTH, WIDTH, PITCH = 40.0, 2.0, 4.0
# The limits before the round-off allowance: what the warning used to be
# judged by alone.
OLD_FLOOR_A, OLD_PER_AMP = 1e-9, 1e-6


def _strip(name: str, k: int) -> P.Layer:
    return P.Layer(shape=MultiPolygon([box(0, PITCH * k, LENGTH, PITCH * k + WIDTH)]),
                   name=name, conductance=G_1OZ)


def _board(volts: float, load, *, return_to_island: bool = False) -> P.Problem:
    """A supply strip and a return strip, a voltage source across one end and
    ``load`` across the other: ``None``, ``("I", amps)`` or ``("R", ohms)``.
    With ``return_to_island`` the load returns to a third strip that touches
    nothing else, so its current has no way back to the source."""
    vcc, gnd, island = _strip("VCC", 0), _strip("GND", 1), _strip("ISLAND", 2)
    back = island if return_to_island else gnd
    a, b, c, d = (P.NodeID() for _ in range(4))

    def at(layer: P.Layer, x: float, node: P.NodeID) -> P.Connection:
        y = layer.shape.bounds[1] + WIDTH / 2
        return P.Connection(layer=layer, point=Point(x, y), node_id=node)

    conns = [at(vcc, 1.0, a), at(gnd, 1.0, b)]
    elements: list = [P.VoltageSource(p=a, n=b, voltage=volts)]
    if load is not None:
        conns += [at(vcc, LENGTH - 1.0, c), at(back, LENGTH - 1.0, d)]
        kind, value = load
        elements.append(P.CurrentSource(f=c, t=d, current=value) if kind == "I"
                        else P.Resistor(a=c, b=d, resistance=value))
    layers = [vcc, gnd, island] if return_to_island else [vcc, gnd]
    return P.Problem(layers=layers,
                     networks=[P.Network(connections=conns, elements=elements)])


def _solve(problem: P.Problem, mesh_size: float | None = None):
    """``(solver info, the ground-node warnings it raised)``."""
    S.free_mesh_assembly_cache()
    cfg = M.Mesher.Config(maximum_size=mesh_size) if mesh_size else None
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        solution = S.solve(problem, mesher_config=cfg)
    said = [str(w.message) for w in caught
            if issubclass(w.category, S.SolverWarning)
            and "Ground node current" in str(w.message)]
    return solution.solver_info, said


@pytest.mark.parametrize("load", [
    None, ("I", 0.0), ("I", 1e-6), ("R", 10.0), ("R", 1e6),
], ids=["no load", "0 A load", "1 uA load", "10 ohm load", "1 Mohm load"])
def test_sound_solve_with_little_or_no_load_current_is_quiet(load):
    """400 V across two strips on a 0.1 mm mesh. The reference node carries
    tens of nanoamps of round-off whatever the load, far over a millionth of
    a 1 uA load and over the 1 nA floor, and that is not a fault."""
    info, said = _solve(_board(400.0, load), mesh_size=0.1)
    amps = load[1] if load is not None and load[0] == "I" else 0.0
    # The case is only a test of the allowance if the old limit is exceeded.
    assert abs(info.ground_node_current) > max(OLD_FLOOR_A, OLD_PER_AMP * amps)
    assert info.residual_norm < 1e-6
    assert said == []


@pytest.mark.parametrize("amps", [0.5, 1e-3])
def test_loop_that_does_not_close_through_copper_still_warns(amps):
    """The load's return pin sits on copper that nothing joins to the source,
    so the reference node has to make up the whole load current."""
    info, said = _solve(_board(5.0, ("I", amps), return_to_island=True))
    assert abs(info.ground_node_current) == pytest.approx(amps, rel=0.05)
    assert len(said) == 1
    assert said[0].startswith("Ground node current is not zero")
    assert f"% of total sink current {amps:.4g} A" in said[0]


@pytest.mark.parametrize("load", [None, ("I", 0.0), ("R", 10.0)],
                         ids=["no load", "0 A load", "10 ohm load"])
def test_message_never_divides_by_a_zero_total(monkeypatch, load):
    """With the allowance and the floor taken away every solve warns, which
    shows the message a solve without sink current gets."""
    monkeypatch.setattr(S, "_GROUND_ROUNDOFF_FACTOR", 0.0)
    monkeypatch.setattr(S, "_GROUND_CURRENT_FLOOR_A", 0.0)
    monkeypatch.setattr(S, "_GROUND_CURRENT_PER_AMP", 0.0)
    info, said = _solve(_board(48.0, load))
    assert info.ground_node_current != 0.0
    assert len(said) == 1
    assert "inf" not in said[0] and "nan" not in said[0]
    assert "with no sink current in the solve" in said[0]


def test_loads_of_opposite_sign_do_not_cancel():
    """The size of a solve is each load's magnitude: +1 A and -1 A are 2 A of
    load current, not none."""
    a, b = P.NodeID(), P.NodeID()
    net = types.SimpleNamespace(elements=[
        P.CurrentSource(f=a, t=b, current=1.0),
        P.CurrentSource(f=a, t=b, current=-1.0)])
    indexer = types.SimpleNamespace(extra_source_to_global_index={"source": 1})
    load, source = S._ground_current_scale(
        [net], indexer, np.array([0.0, -0.25]))
    assert (load, source) == (2.0, 0.25)


def test_round_off_figure():
    """Epsilon times each row's sum of |conductance| x |potential|; a pad's
    row is its vertices' sum times the square root of their number; the rows
    add as a random walk. Potentials are capped at ``v_cap``."""
    eps = float(np.finfo(np.float64).eps)
    assembly = types.SimpleNamespace(
        mesh_rows=np.array([0, 0, 1, 1]), mesh_cols=np.array([0, 1, 0, 1]),
        mesh_vals=np.array([2.0, -2.0, -2.0, 2.0]))
    v = np.array([3.0, 1.0])

    def figure(inverse=None, v_cap=0.0, net=((), (), ())):
        return S._ground_roundoff_a(assembly, *net, v, inverse, v_cap)

    # Each row: 2 x 3 + 2 x 1 = 8.
    assert figure() == pytest.approx(eps * np.hypot(8.0, 8.0))
    # One pad of both vertices: (8 + 8) x sqrt(2).
    assert figure(np.array([0, 0])) == pytest.approx(eps * 16.0 * np.sqrt(2.0))
    # Capped at 2 V: 2 x 2 + 2 x 1 = 6 a row.
    assert figure(v_cap=2.0) == pytest.approx(eps * np.hypot(6.0, 6.0))
    # A lumped resistor's stamp counts like the copper's.
    net = ([0, 0, 1, 1], [0, 1, 0, 1], [10.0, -10.0, -10.0, 10.0])
    assert figure(net=net) == pytest.approx(eps * np.hypot(48.0, 48.0))


def test_limits_are_the_self_checks():
    """The solver and the self-check judge the reference-node current by the
    same three figures."""
    selfcheck = pytest.importorskip("fypa.selfcheck")
    assert S._GROUND_CURRENT_PER_AMP == selfcheck.CURRENT_LIMIT_PER_AMP
    assert S._GROUND_CURRENT_FLOOR_A == selfcheck.CURRENT_FLOOR_A
    assert S._GROUND_ROUNDOFF_FACTOR == selfcheck.ROUNDOFF_FACTOR

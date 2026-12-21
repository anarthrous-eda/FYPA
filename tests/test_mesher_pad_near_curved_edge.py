"""A pad whose outline runs along a curved copper edge.

Found while building the validation cases: this solve took the process down
with an access violation inside Triangle, three runs of three, with no
message. The validation cases avoided it by letting such pads overhang the
copper.

What killed it was not the arcs. The two pads are cut into 13 chords where
the copper has 12, so along the arcs their outline samples weave 0.5 to
63 nm inside the copper, and Triangle meshes those (at a cost: 2173 mesh
vertices where 955 would do). The fatal samples were the twelve on the pad's
straight end at 180 degrees. That end is also the copper's end, and it is
not quite square to the axes, because ``sin(pi)`` is 1.2e-16 and not zero:
the samples worked out along it land within 1e-31 mm of the edge, each a
hair inside the copper, where it passes for a seed point. One such seed
alone can be enough. ``pdnsolver.mesh._drop_seeds_on_segments`` now leaves
them out; see ``test_mesh_seed_on_edge.py`` for the cause and its limits.

The trace is an annular sector with a pad across each end, so its resistance
is known: ``theta / (G ln(ro / ri))`` between the pads' inner edges.

The solve runs in a child process because the fault was a hard crash.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

_SCRIPT = textwrap.dedent("""
    import math, sys
    sys.path.insert(0, sys.argv[1])
    import numpy as np
    from shapely.geometry import MultiPolygon, Polygon
    from pdnsolver import problem as P, solver as S

    def sector(r_in, r_out, a0, a1, n):
        ang = np.linspace(a0, a1, n)
        outer = [(r_out * math.cos(a), r_out * math.sin(a)) for a in ang]
        inner = [(r_in * math.cos(a), r_in * math.sin(a)) for a in ang[::-1]]
        return Polygon(outer + inner)

    sweep, pad, g = math.pi, math.radians(12.0), 2082.5
    copper = sector(4.0, 6.0, 0.0, sweep, 181)
    # The pads' arcs are the same circles cut into 13 chords, not 12, so
    # their outlines weave a fraction of a micron in and out of the copper's.
    pa = sector(4.0, 6.0, 0.0, pad, 14)
    pb = sector(4.0, 6.0, sweep - pad, sweep, 14)
    lay = P.Layer(shape=MultiPolygon([copper]), name="F.Cu", conductance=g)
    a, b = P.NodeID(), P.NodeID()
    net = P.Network(
        connections=[
            P.Connection(layer=lay, point=pa.centroid, node_id=a, region=pa),
            P.Connection(layer=lay, point=pb.centroid, node_id=b, region=pb)],
        elements=[P.CurrentSource(f=b, t=a, current=1.0)])
    sol = S.solve(P.Problem(layers=[lay], networks=[net], project_name="repro"))
    print("solved")
    (mesh,) = sol.layer_solutions[0].meshes
    (volts,) = sol.layer_solutions[0].potentials
    xy = np.asarray(mesh._source_xys, dtype=np.float64)
    v = np.asarray(volts.values, dtype=np.float64)
    angle = np.arctan2(xy[:, 1], xy[:, 0])
    under_a, under_b = angle <= pad + 1e-9, angle >= sweep - pad - 1e-9
    # Each pad is one terminal: every mesh vertex under it at one voltage.
    print("spread", max(np.ptp(v[under_a]), np.ptp(v[under_b])))
    exact = (sweep - 2 * pad) / (g * math.log(6.0 / 4.0))
    print("error", abs(v[under_a].mean() - v[under_b].mean()) / exact - 1.0)
""")


def test_pad_outline_near_a_curved_copper_edge_does_not_crash_the_mesher(tmp_path):
    script = tmp_path / "repro.py"
    script.write_text(_SCRIPT, encoding="utf-8")
    try:
        run = subprocess.run(
            [sys.executable, str(script), str(REPO_ROOT)],
            capture_output=True, text=True, timeout=120, check=False)
    except subprocess.TimeoutExpired:
        pytest.fail("the mesher did not return within 120 s")
    assert run.returncode == 0, f"exit code {run.returncode}: {run.stderr[-400:]}"
    assert "solved" in run.stdout
    result = dict(line.split() for line in run.stdout.splitlines()[-2:])
    # Both terminals are attached across the whole trace, and the trace
    # between them reads 3.2227 mOhm against 3.2245: 0.06 % low.
    assert float(result["spread"]) < 1e-12
    assert abs(float(result["error"])) < 0.003

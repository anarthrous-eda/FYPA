"""Via current against known answers (fypa.validation.via_current).

Vias are built through the production path and read as the Vias table reads
them. See the module for what each reference is.
"""
from __future__ import annotations

import numpy as np
import pytest

from fypa.validation import via_current as vc
from fypa.validation.core import FINE_MESH_MM, RS_1OZ
from pdnsolver import solver as S

MESHES = [None, FINE_MESH_MM]
MESH_IDS = ["default", "fine"]


@pytest.fixture(autouse=True)
def _fresh_mesh_cache():
    S.free_mesh_assembly_cache()
    yield
    S.free_mesh_assembly_cache()


@pytest.mark.parametrize("mesh_size", MESHES, ids=MESH_IDS)
@pytest.mark.parametrize("case", vc.CASES, ids=lambda fn: fn.__name__)
def test_via_current_matches_its_reference(case, mesh_size):
    rows = case(mesh_size)
    assert rows
    failed = [r.describe() for r in rows if not r.passed]
    assert not failed, "\n".join(failed)


def test_ladder_reference_is_a_plain_ladder_when_the_holes_vanish():
    """With a vanishing drill the T at each rung disappears, and the
    reference must agree with the textbook ladder: equal strips, so the
    currents are symmetric end for end and sum to the rail current."""
    n, pitch, width, rb = 6, 2.0, 1.0, 1e-3
    ref = vc._ladder_reference(n, pitch, width, 1e-9, rb, RS_1OZ, RS_1OZ)
    assert ref.sum() == pytest.approx(1.0, rel=1e-12)
    np.testing.assert_allclose(ref, ref[::-1], rtol=1e-9)
    assert ref[0] > ref[1] > ref[2] > 0


def test_ladder_crowds_current_into_the_end_vias():
    """The point of the case: the two end vias of eight carry most of the
    current and the middle pair almost none."""
    rows = vc.via_ladder(None)[:8]
    amps = [r.got for r in rows]
    assert amps[0] + amps[-1] > 0.7
    assert amps[3] + amps[4] < 0.03

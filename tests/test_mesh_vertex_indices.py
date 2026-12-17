"""Triangle indices must refer to vertices within their own mesh."""
import numpy as np
import pytest

from pdnsolver.mesh import Mesh, Point


@pytest.fixture(params=["arrays", "soup"])
def construct(request):
    points = [(0., 0.), (1., 0.), (0., 1.), (1., 1.)]

    def build(triangles, halfedges=False):
        if request.param == "arrays":
            return Mesh.from_triangle_arrays(np.asarray(points), np.asarray(triangles),
                                             build_halfedges=halfedges)
        return Mesh.from_triangle_soup([Point(*p) for p in points], triangles,
                                       build_halfedges=halfedges)

    return build


@pytest.mark.parametrize("bad", [-1, -4, 4])
@pytest.mark.parametrize("halfedges", [False, True])
def test_out_of_range_local_vertex_rejected_before_assembly(construct, bad, halfedges):
    with pytest.raises(IndexError):
        construct([(0, 1, 2), (1, bad, 2)], halfedges)


def test_empty_and_valid_triangles_preserve_orphan_mask(construct):
    assert not construct([])._in_triangle_mask.any()
    np.testing.assert_array_equal(construct([(0, 1, 3)])._in_triangle_mask,
                                  [True, True, False, True])

"""Triangular mesher for pdnsolver, ported from padne's CGAL-based mesher.

Upstream (padne) wraps CGAL's Constrained Delaunay + quality refiner in a C++
extension (``padne._cgal``). This module replaces that wrapper with the
:mod:`triangle` PyPI package (Shewchuk's Triangle, Windows wheels available).

Behavioural differences from upstream
-------------------------------------
* **Variable-density meshing is implemented differently.** Upstream leans on
  CGAL's sizing field; here it is a two-pass graded approach on top of
  Triangle (:func:`_triangulate_adaptive`): pass 1 builds a uniform *coarse*
  mesh, then pass 2 refines it with per-triangle area caps graded by each
  triangle's distance to the nearest feature (copper boundary or seed point),
  so the Steiner points Triangle inserts are pre-seeded where the field
  actually varies. It is **off by default** - ``variable_size_maximum_factor``
  defaults to ``1.0``, which means uniform meshing at ``maximum_size`` - and is
  enabled by setting that factor > 1 (the interior may then coarsen up to
  ``factor`` × the fine size). The ``variable_density_*`` fields control the
  grading ramp and are multiples of the local fine element size, not mm; see
  :class:`Mesher.Config`.
* ``MeshingException`` is still raised on geometry that Triangle cannot mesh
  (self-intersections, duplicate vertices, etc.).
"""

import functools
import logging
import math
import os
import re

import numpy as np
import shapely
import shapely.geometry
import shapely.strtree
import triangle as _triangle

from dataclasses import dataclass, field
from typing import Optional, Protocol, TypeVar, Generic
from collections.abc import Iterator


# Spawned uniform-mesh workers need neither the linear solver nor SciPy
# when the optional spatial kernel handles their input.
_nearby_xy = None
if os.environ.get("FYPA_DISABLE_NATIVE") != "1":
    try:
        from ._native import nearby_xy as _nearby_xy
    except ImportError:
        pass

log = logging.getLogger(__name__)


# The purpose of this module is to generate triangular meshes from Shapely
# (multi)polygons

index_type = np.uint64


class HasIndex(Protocol):
    i: index_type


@dataclass(frozen=True)
class Vector:
    dx: float
    dy: float

    def dot(self, other: "Vector") -> float:
        return self.dx * other.dx + self.dy * other.dy

    def __add__(self, other: "Vector") -> "Vector":
        if not isinstance(other, Vector):
            raise TypeError("Addition is only defined for Vectors")
        return Vector(self.dx + other.dx, self.dy + other.dy)

    def __mul__(self, scalar: float) -> "Vector":
        return Vector(self.dx * scalar, self.dy * scalar)

    def __rmul__(self, scalar: float) -> "Vector":
        return self.__mul__(scalar)

    def __neg__(self) -> "Vector":
        return Vector(-self.dx, -self.dy)

    def __xor__(self, other: "Vector") -> float:
        # Should there be a special 2-vector type?
        return self.dx * other.dy - self.dy * other.dx

    def __abs__(self) -> float:
        return np.sqrt(self.dx ** 2 + self.dy ** 2)


@dataclass(frozen=True)
class Point:
    x: float
    y: float

    def distance(self, other: "Point") -> float:
        return np.sqrt((self.x - other.x) ** 2 + (self.y - other.y) ** 2)

    def __sub__(self, other: "Point") -> Vector:
        if not isinstance(other, Point):
            raise TypeError("Subtraction is only defined for Points")
        return Vector(self.x - other.x, self.y - other.y)

    def to_shapely(self) -> shapely.geometry.Point:
        """
        Convert this Point to a shapely.geometry.Point.

        Returns:
            A shapely Point with the same coordinates
        """
        return shapely.geometry.Point(self.x, self.y)


@dataclass(eq=False, repr=False)
class Vertex:
    p: Point
    out: Optional["HalfEdge"] = None
    i: index_type = field(default=index_type(0))

    def orbit(self) -> Iterator["HalfEdge"]:
        edge = self.out
        while True:
            yield edge
            edge = edge.twin.next
            if edge == self.out:
                break


@dataclass(eq=False, repr=False)
class HalfEdge:
    origin: Vertex
    twin: Optional["HalfEdge"] = None
    next: Optional["HalfEdge"] = None
    prev: Optional["HalfEdge"] = None
    face: Optional["Face"] = None
    i: index_type = field(default=index_type(0))

    def __getstate__(self):
        # We _do not_ pickle the twin/next/prev halfedges explicitly
        # to avoid reaching recursion depth limits
        # The Mesh class performs additional bookkeeping and rehydration
        # to ensure that the topology is properly unpickled.
        state = self.__dict__.copy()
        censor_keys = ["next", "prev", "twin"]
        for key in censor_keys:
            state[key] = id(state[key])
        return state

    @property
    def is_boundary(self) -> bool:
        return self.face.is_boundary

    @staticmethod
    def connect(e1: "HalfEdge", e2: "HalfEdge") -> None:
        e1.next = e2
        e2.prev = e1

    def walk(self) -> Iterator["HalfEdge"]:
        edge = self
        while True:
            yield edge
            edge = edge.next
            if edge == self:
                break

    def cotan(self) -> float:
        """Cotangent weight (cot α + cot β)/2 for this edge, summed over its
        (up to two) opposite apex angles.

        cot θ = (vi·vk) / |vi×vk|; the SIGN comes from the dot product, so an
        obtuse apex (vi·vk < 0) correctly contributes a NEGATIVE cotangent.
        Taking ``abs`` of the whole ratio (the previous behaviour) over-conducts
        obtuse triangles and breaks convergence under mesh refinement - see
        ``solver._half_cotangent``, which carries the correct sign. This legacy
        half-edge path is not used by the solve path (which reads the flat
        triangle arrays) but is kept correct for tools that walk the graph.
        """
        vertex_i = self.origin
        # Grab the vertex on the other side of the edge
        vertex_k = self.twin.origin
        ratio = 0.
        for other in [self.next.next, self.twin.next.next]:
            if other.next.face.is_boundary:
                # Do not include boundary edges
                continue
            vi = vertex_i.p - other.origin.p
            vk = vertex_k.p - other.origin.p
            cross = vi ^ vk
            if cross == 0:
                continue  # degenerate (collinear) apex - no finite cotangent
            ratio += (vi.dot(vk) / abs(cross)) / 2
        return ratio


@dataclass(eq=False)
class Face:
    edge: HalfEdge = None
    is_boundary: bool = False
    i: index_type = field(default=index_type(0))

    @property
    def edges(self):
        edge = self.edge
        while True:
            yield edge
            edge = edge.next
            if edge == self.edge:
                break

    @property
    def vertices(self):
        for edge in self.edges:
            yield edge.origin

    @property
    def centroid(self) -> Point:
        """
        Compute the centroid of the face using the average of vertex coordinates.
        """
        x_sum = 0.0
        y_sum = 0.0
        count = 0
        for vertex in self.vertices:
            x_sum += vertex.p.x
            y_sum += vertex.p.y
            count += 1
        return Point(x_sum / count, y_sum / count)

    @property
    def area(self) -> float:
        """
        Compute the area using the shoelace formula.
        Returns the absolute value to ensure positive area regardless of vertex order.
        """
        area = 0.0
        for edge in self.edges:
            p1 = edge.origin.p
            p2 = edge.next.origin.p
            area += (p1.x * p2.y - p2.x * p1.y)
        return 0.5 * abs(area)


_IS_T = TypeVar("_IS_T", bound=HasIndex)


class IndexStore(Generic[_IS_T]):
    """
    A simple class that stores objects with indices.

    Supports a *lazy* mode (see :meth:`init_lazy`): the store is pre-sized to
    a known element count but the per-element objects are constructed only on
    first access. Mesh vertex/face stubs are expensive to materialise in bulk
    - millions of tiny Python objects on a large board - yet the solver
    pipeline only ever needs the element *count* (it reads geometry from the
    flat triangle-soup arrays). Lazy mode skips that cost entirely for the
    solve path; consumers that genuinely walk the stubs (ParaView export,
    etc.) materialise them on demand.
    """

    def __init__(self):
        self._idx_to_obj: list[_IS_T] = []
        # When set, slots holding ``None`` are built on access via
        # ``_builder(i)``. Must stay picklable (a module-level function or a
        # functools.partial of one) so a Mesh can be pickled into the cache.
        self._builder = None

    def init_lazy(self, count: int, builder) -> None:
        """Pre-size the store to ``count`` slots, each built on first access
        by ``builder(i)``. See the class docstring for the rationale."""
        self._idx_to_obj = [None] * count
        self._builder = builder

    @property
    def next_index(self) -> index_type:
        """Get the next available index without adding an object."""
        return index_type(len(self._idx_to_obj))

    def add(self, obj: _IS_T) -> None:
        obj.i = self.next_index
        self._idx_to_obj.append(obj)

    def to_index(self, obj: _IS_T) -> index_type:
        """Get the index of an object. This is for backwards compatibility, otherwise use obj.i directly."""
        return obj.i

    def to_object(self, idx: int | index_type) -> _IS_T:
        """Get the object at a given index, building it if the store is lazy
        and this slot hasn't been materialised yet."""
        i = int(idx)
        obj = self._idx_to_obj[i]
        if obj is None and self._builder is not None:
            obj = self._builder(i)
            self._idx_to_obj[i] = obj
        return obj

    def __len__(self) -> int:
        return len(self._idx_to_obj)

    def __iter__(self) -> Iterator[_IS_T]:
        if self._builder is None:
            return iter(self._idx_to_obj)
        return (self.to_object(i) for i in range(len(self._idx_to_obj)))

    def __contains__(self, obj: _IS_T) -> bool:
        """Check if an object is in the index store."""
        return 0 <= obj.i < len(self._idx_to_obj) and self._idx_to_obj[obj.i] is obj

    def items(self) -> Iterator[tuple[index_type, _IS_T]]:
        for idx in range(len(self._idx_to_obj)):
            yield index_type(idx), self.to_object(idx)


def _build_vertex_stub(xys: np.ndarray, i: int) -> "Vertex":
    """Construct vertex stub ``i`` for a lazily-populated mesh store (see
    :meth:`IndexStore.init_lazy`). Module-level so a ``functools.partial``
    binding it stays picklable when a Mesh is written to the solve cache."""
    v = Vertex(Point(float(xys[i, 0]), float(xys[i, 1])))
    v.i = index_type(i)
    return v


def _build_face_stub(i: int) -> "Face":
    """Construct face stub ``i`` for a lazily-populated mesh store."""
    f = Face()
    f.i = index_type(i)
    return f


class Mesh:
    def __init__(self):
        self.vertices = IndexStore[Vertex]()
        self.halfedges = IndexStore[HalfEdge]()
        self.faces = IndexStore[Face]()
        self.boundaries = IndexStore[Face]()
        self._edge_map: dict[tuple[int, int], HalfEdge] = {}
        # Source triangle-soup arrays, populated by from_triangle_soup. Default
        # to empty so a hand-built Mesh still has these attributes. The
        # vectorised laplace_operator in solver.py reads these directly; an
        # older mesh that lacks them falls back to a half-edge walk.
        self._source_xys: np.ndarray = np.empty((0, 2), dtype=np.float64)
        self._source_tris: np.ndarray = np.empty((0, 3), dtype=np.int64)
        # Bool-per-vertex mask: True iff the vertex appears in any triangle.
        # Replaces the ``vertex.out is None`` orphan test the solver used to
        # do - that test only worked because the half-edge build set
        # ``vertex.out`` for every vertex incident to a triangle, but
        # from_triangle_soup no longer builds half-edges by default.
        self._in_triangle_mask: np.ndarray = np.empty(0, dtype=bool)

    def __getstate__(self):
        state = self.__dict__.copy()
        # Will be important for rehydrating the mesh
        ids_to_hedges = {
            id(hedge): hedge for hedge in state["halfedges"]
        }
        state["_ids_to_hedges"] = ids_to_hedges
        return state

    def __setstate__(self, state):
        _ids_to_hedges = state.pop("_ids_to_hedges")
        # Rehydrate the halfedges
        for hedge in state["halfedges"]:
            # This should be set to id(...) in the __getstate__ method
            # of HalfEdge
            assert isinstance(hedge.next, int) and isinstance(hedge.prev, int) \
                and isinstance(hedge.twin, int), "HalfEdge state is not properly serialized"
            hedge.next = _ids_to_hedges[hedge.next]
            hedge.prev = _ids_to_hedges[hedge.prev]
            hedge.twin = _ids_to_hedges[hedge.twin]

        self.__dict__.update(state)

    def make_vertex(self, p: Point) -> Vertex:
        v = Vertex(p)
        self.vertices.add(v)
        return v

    def connect_vertices(self, v1: Vertex, v2: Vertex) -> HalfEdge:
        """
        Return a half-edge between the two vertices v1 and v2. If the half
        edge does not exist, create it. The twin half-edge is also created.
        """
        key12 = (self.vertices.to_index(v1), self.vertices.to_index(v2))
        key21 = (key12[1], key12[0])
        if key12 in self._edge_map:
            assert key21 in self._edge_map, "Inconsistent half edge state"
            return self._edge_map[key12]

        # Assert that the twin also does not exist. It should not be possible
        # to have one without the other
        assert key21 not in self._edge_map, "Inconsistent half edge state"

        e12 = HalfEdge(v1)
        self.halfedges.add(e12)
        e21 = HalfEdge(v2)
        self.halfedges.add(e21)
        e12.twin = e21
        e21.twin = e12

        self._edge_map[key12] = e12
        self._edge_map[key21] = e21

        # Update the vertex out pointers
        if v1.out is None:
            v1.out = e12
        if v2.out is None:
            v2.out = e21

        return e12

    def euler_characteristic(self) -> int:
        return len(self.vertices) - len(self.halfedges) // 2 + len(self.faces)

    @classmethod
    def from_triangle_arrays(cls,
                             xys: np.ndarray,
                             tris: np.ndarray,
                             build_halfedges: bool = False) -> "Mesh":
        """Build a Mesh straight from numpy triangle-soup arrays.

        Same semantics as :meth:`from_triangle_soup` but takes the raw
        ``(N, 2) float64`` vertex array and ``(M, 3) int64`` triangle
        array directly, skipping the Python-side ``list[Point]`` /
        ``list[tuple[int, int, int]]`` round trip Triangle's output
        would otherwise pay. Called by ``Mesher.poly_to_mesh`` where the
        arrays come straight out of the triangle library.
        """
        mesh = cls()
        xys = np.ascontiguousarray(xys, dtype=np.float64).reshape(-1, 2)
        tris = np.ascontiguousarray(tris, dtype=np.int64).reshape(-1, 3)
        mesh._source_xys = xys
        mesh._source_tris = tris

        n_v = xys.shape[0]
        mask = np.zeros(n_v, dtype=bool)
        if tris.shape[0] > 0:
            # Negative local indices wrap in NumPy and can later point into
            # the previous mesh after the global vertex offset is added.
            if tris.min() < 0:
                raise IndexError("negative triangle vertex index")
            mask[tris.ravel()] = True
        mesh._in_triangle_mask = mask

        # Vertex/Face stubs are populated lazily - the solver pipeline only
        # needs the element counts (it reads geometry from the flat
        # _source_xys / _source_tris arrays), so materialising millions of
        # tiny Python objects up front is pure waste. Consumers that do walk
        # the stubs (ParaView export, …) build them on demand.
        mesh.vertices.init_lazy(n_v, functools.partial(_build_vertex_stub, xys))
        mesh.faces.init_lazy(tris.shape[0], _build_face_stub)

        if build_halfedges:
            mesh._build_halfedges()

        return mesh

    @classmethod
    def from_triangle_soup(cls,
                           points: list[Point],
                           triangles: list[tuple[int, int, int]],
                           build_halfedges: bool = False) -> "Mesh":
        """Build a Mesh from raw Triangle output.

        Stores the flat triangle-soup arrays (``_source_xys`` +
        ``_source_tris``) and lightweight ``Vertex`` / ``Face`` stubs
        (one per input point / triangle, with the right ``.i`` indices
        so ``ZeroForm`` / ``TwoForm`` allocate correctly). The full
        half-edge graph (``halfedges`` + ``boundaries``, plus
        ``vertex.out`` / ``face.edge`` cross-references) is NOT built by
        default - every solver hot path now reads the flat arrays
        directly, which is dramatically faster and uses much less memory.

        Pass ``build_halfedges=True`` to opt into the legacy half-edge
        construction (e.g. for the ParaView export, which walks faces
        and edges in Python). The downstream solver pipeline doesn't
        need it.
        """
        mesh = cls()

        # Stash the flat numpy form of the input first - downstream code
        # (vectorised laplace_operator, compute_power_density,
        # lean_solution conversion) reads these directly. Vertex order
        # matches ``mesh.vertices`` exactly; triangle order matches
        # ``mesh.faces`` (face.i is the triangle row).
        if points:
            mesh._source_xys = np.asarray(
                [(p.x, p.y) for p in points], dtype=np.float64,
            )
        else:
            mesh._source_xys = np.empty((0, 2), dtype=np.float64)
        if triangles:
            mesh._source_tris = np.asarray(triangles, dtype=np.int64)
        else:
            mesh._source_tris = np.empty((0, 3), dtype=np.int64)

        # Membership mask - True iff the vertex appears in any triangle.
        # Replaces the old ``vertex.out is None`` orphan check.
        n_v = len(points)
        mask = np.zeros(n_v, dtype=bool)
        if mesh._source_tris.shape[0] > 0:
            if mesh._source_tris.min() < 0:
                raise IndexError("negative triangle vertex index")
            mask[mesh._source_tris.ravel()] = True
        mesh._in_triangle_mask = mask

        # Lightweight stubs - one Vertex per input point, one Face per
        # triangle. We populate the IndexStores directly (bypassing
        # ``make_vertex`` / ``faces.add``) so the per-element overhead
        # is one Python object allocation + one .i set, not a function
        # call. Crucially, vertex.out stays None for every vertex (no
        # half-edges to point at) - the solver consults
        # ``_in_triangle_mask`` instead.
        v_list = mesh.vertices._idx_to_obj
        for i, p in enumerate(points):
            v = Vertex(p)
            v.i = index_type(i)
            v_list.append(v)

        f_list = mesh.faces._idx_to_obj
        for i in range(mesh._source_tris.shape[0]):
            f = Face()
            f.i = index_type(i)
            f_list.append(f)

        if build_halfedges:
            mesh._build_halfedges()

        return mesh

    def _build_halfedges(self) -> None:
        """Construct the full half-edge graph from the flat triangle soup.

        Idempotent - does nothing if half-edges already exist. The solver
        no longer needs this (every hot path reads ``_source_xys`` +
        ``_source_tris`` directly), so it's only useful for tools that
        genuinely require the half-edge connectivity such as the
        ParaView exporter.

        Builds the interior half-edges by walking ``_source_tris``, then
        threads the boundary half-edges into per-loop boundary faces.
        After this call, ``self.halfedges``, ``self.boundaries``, every
        ``Face.edge``, every ``HalfEdge.next/prev/twin/face`` and every
        ``Vertex.out`` are populated.
        """
        if len(self.halfedges) > 0:
            return  # already built
        if self._source_tris.shape[0] == 0:
            return

        vertices = list(self.vertices)
        faces = list(self.faces)
        triangles = [tuple(int(i) for i in t) for t in self._source_tris]
        # Reset face stubs so connect_vertices can attach them as it goes -
        # they're already in self.faces with the right .i, we just need
        # the edge pointers set.
        for face_idx, tri in enumerate(triangles):
            assert len(tri) == 3
            v1, v2, v3 = vertices[tri[0]], vertices[tri[1]], vertices[tri[2]]
            face = faces[face_idx]

            vertex_edge_pairs = [(v1, v2), (v2, v3), (v3, v1)]
            current_hedges = []
            for u, v in vertex_edge_pairs:
                hedge = self.connect_vertices(u, v)
                u.out = hedge
                face.edge = hedge
                hedge.face = face
                current_hedges.append(hedge)
            for h1, h2 in zip(current_hedges,
                              current_hedges[1:] + [current_hedges[0]]):
                HalfEdge.connect(h1, h2)

        # Boundary face construction - identical to the upstream
        # construction logic, just lifted out so it doesn't run in the
        # default path.
        boundary_hedges = set()
        vertex_to_boundary_hedge = {}
        for hedge in self.halfedges:
            if hedge.face is not None:
                continue
            boundary_hedges.add(hedge)
            if hedge.origin in vertex_to_boundary_hedge:
                raise ValueError("Non-manifold mesh")
            vertex_to_boundary_hedge[hedge.origin] = hedge

        boundary_hedges = {h for h in self.halfedges if h.face is None}
        while boundary_hedges:
            hedge = boundary_hedges.pop()
            face = Face(is_boundary=True)
            self.boundaries.add(face)
            face.edge = hedge
            hedge.face = face

            hedge_prev = hedge
            while True:
                vertex_next = hedge_prev.twin.origin
                hedge_next = vertex_to_boundary_hedge.get(vertex_next)
                if hedge_next not in boundary_hedges:
                    break
                boundary_hedges.remove(hedge_next)
                assert hedge_next.next is None
                HalfEdge.connect(hedge_prev, hedge_next)
                hedge_next.face = face
                hedge_prev = hedge_next
            HalfEdge.connect(hedge_prev, hedge)


@dataclass
class ZeroForm:
    mesh: Mesh
    values: np.ndarray = field(init=False, repr=False)

    def __post_init__(self):
        self.values = np.zeros(len(self.mesh.vertices), dtype=np.float64)

    def __getitem__(self, vertex: Vertex) -> float:
        if vertex not in self.mesh.vertices:
            raise KeyError("Vertex not in mesh")
        return float(self.values[vertex.i])

    def __setitem__(self, vertex: Vertex, value: float) -> None:
        if vertex not in self.mesh.vertices:
            raise KeyError("Vertex not in mesh")
        self.values[vertex.i] = value

    def __add__(self, other: "ZeroForm") -> "ZeroForm":
        """Add two ZeroForms element-wise.

        Args:
            other: The ZeroForm to add to this one

        Returns:
            A new ZeroForm with the sum of values

        Raises:
            ValueError: If the two ZeroForms are on different meshes
        """
        if self.mesh is not other.mesh:
            raise ValueError("Cannot add ZeroForms on different meshes")
        result = ZeroForm(self.mesh)
        result.values = self.values + other.values
        return result

    def __sub__(self, other: "ZeroForm") -> "ZeroForm":
        """Subtract another ZeroForm element-wise.

        Args:
            other: The ZeroForm to subtract from this one

        Returns:
            A new ZeroForm with the difference of values

        Raises:
            ValueError: If the two ZeroForms are on different meshes
        """
        if self.mesh is not other.mesh:
            raise ValueError("Cannot subtract ZeroForms on different meshes")
        result = ZeroForm(self.mesh)
        result.values = self.values - other.values
        return result

    def __mul__(self, scalar: float) -> "ZeroForm":
        """Multiply this ZeroForm by a scalar.

        Args:
            scalar: The scalar value to multiply by

        Returns:
            A new ZeroForm with scaled values
        """
        result = ZeroForm(self.mesh)
        result.values = self.values * scalar
        return result

    def __rmul__(self, scalar: float) -> "ZeroForm":
        """Right multiplication by a scalar.

        Args:
            scalar: The scalar value to multiply by

        Returns:
            A new ZeroForm with scaled values
        """
        return self.__mul__(scalar)

    def __truediv__(self, scalar: float) -> "ZeroForm":
        """Divide this ZeroForm by a scalar.

        Args:
            scalar: The scalar value to divide by

        Returns:
            A new ZeroForm with divided values

        Raises:
            ZeroDivisionError: If scalar is zero
        """
        if scalar == 0:
            raise ZeroDivisionError("Cannot divide ZeroForm by zero")
        result = ZeroForm(self.mesh)
        result.values = self.values / scalar
        return result

    def __neg__(self) -> "ZeroForm":
        """Negate all values in this ZeroForm.

        Returns:
            A new ZeroForm with negated values
        """
        result = ZeroForm(self.mesh)
        result.values = -self.values
        return result

    def d(self) -> "OneForm":
        """
        Compute the exterior derivative (gradient) of this 0-form.

        For a function f on vertices, the exterior derivative df is a 1-form where:
        (df)[edge] = f(target_vertex) - f(source_vertex)

        Returns:
            A OneForm representing the gradient of this function
        """
        one_form = OneForm(self.mesh)

        for hedge in self.mesh.halfedges:
            # For edge from A to B: df[edge] = f(B) - f(A)
            assert hedge.twin is not None
            target_value = self.values[hedge.twin.origin.i]
            source_value = self.values[hedge.origin.i]
            one_form.values[hedge.i] = target_value - source_value

        return one_form


@dataclass
class OneForm:
    """
    A discrete 1-form defined on the (h)edges of a mesh.
    """
    mesh: Mesh
    values: np.ndarray = field(init=False, repr=False)

    def __post_init__(self):
        self.values = np.zeros(len(self.mesh.halfedges), dtype=np.float64)

    def __getitem__(self, hedge: HalfEdge) -> float:
        """Get the value of the 1-form on a half-edge."""
        if hedge not in self.mesh.halfedges:
            raise KeyError("HalfEdge not in mesh")
        return float(self.values[hedge.i])

    def __setitem__(self, hedge: HalfEdge, value: float) -> None:
        """Set the value of the 1-form on a half-edge, ensuring antisymmetry."""
        if hedge not in self.mesh.halfedges:
            raise KeyError("HalfEdge not in mesh")
        assert hedge.twin is not None
        self.values[hedge.i] = value
        self.values[hedge.twin.i] = -value

    def __add__(self, other: "OneForm") -> "OneForm":
        """Add two OneForm objects element-wise."""
        if self.mesh is not other.mesh:
            raise ValueError("Cannot add OneForms on different meshes")
        result = OneForm(self.mesh)
        result.values = self.values + other.values
        return result

    def __sub__(self, other: "OneForm") -> "OneForm":
        """Subtract another OneForm element-wise."""
        if self.mesh is not other.mesh:
            raise ValueError("Cannot subtract OneForms on different meshes")
        result = OneForm(self.mesh)
        result.values = self.values - other.values
        return result

    def __mul__(self, scalar: float) -> "OneForm":
        """Multiply this OneForm by a scalar."""
        result = OneForm(self.mesh)
        result.values = self.values * scalar
        return result

    def __rmul__(self, scalar: float) -> "OneForm":
        """Right multiplication by a scalar."""
        return self.__mul__(scalar)

    def __truediv__(self, scalar: float) -> "OneForm":
        """Divide this OneForm by a scalar."""
        if scalar == 0:
            raise ZeroDivisionError("Cannot divide OneForm by zero")
        result = OneForm(self.mesh)
        result.values = self.values / scalar
        return result

    def __neg__(self) -> "OneForm":
        """Negate all values in this OneForm."""
        result = OneForm(self.mesh)
        result.values = -self.values
        return result


@dataclass
class TwoForm:
    """
    A discrete 2-form defined on the faces of a mesh.
    """
    mesh: Mesh
    values: np.ndarray = field(init=False, repr=False)

    def __post_init__(self):
        self.values = np.zeros(len(self.mesh.faces), dtype=np.float64)

    def __getitem__(self, face: Face) -> float:
        """Get the value of the 2-form on a face."""
        if face not in self.mesh.faces and face not in self.mesh.boundaries:
            raise KeyError("Face not in mesh")
        # Boundary faces always return 0.0
        if face in self.mesh.boundaries:
            return 0.0
        return float(self.values[face.i])

    def __setitem__(self, face: Face, value: float) -> None:
        """Set the value of the 2-form on a face."""
        if face not in self.mesh.faces:
            raise KeyError("Face not in mesh.faces (boundary faces not supported)")
        self.values[face.i] = value

    def __add__(self, other: "TwoForm") -> "TwoForm":
        """Add two TwoForm objects element-wise."""
        if self.mesh is not other.mesh:
            raise ValueError("Cannot add TwoForms on different meshes")
        result = TwoForm(self.mesh)
        result.values = self.values + other.values
        return result

    def __sub__(self, other: "TwoForm") -> "TwoForm":
        """Subtract another TwoForm element-wise."""
        if self.mesh is not other.mesh:
            raise ValueError("Cannot subtract TwoForms on different meshes")
        result = TwoForm(self.mesh)
        result.values = self.values - other.values
        return result

    def __mul__(self, scalar: float) -> "TwoForm":
        """Multiply this TwoForm by a scalar."""
        result = TwoForm(self.mesh)
        result.values = self.values * scalar
        return result

    def __rmul__(self, scalar: float) -> "TwoForm":
        """Right multiplication by a scalar."""
        return self.__mul__(scalar)

    def __truediv__(self, scalar: float) -> "TwoForm":
        """Divide this TwoForm by a scalar."""
        if scalar == 0:
            raise ZeroDivisionError("Cannot divide TwoForm by zero")
        result = TwoForm(self.mesh)
        result.values = self.values / scalar
        return result

    def __neg__(self) -> "TwoForm":
        """Negate all values in this TwoForm."""
        result = TwoForm(self.mesh)
        result.values = -self.values
        return result


# Weld sub-precision vertex clusters before Triangle sees the PSLG - matches
# the viewer's all-copper / stub triangulation repair in altium_viewer.
_MESH_VERTEX_SIMPLIFY_TOL_MM = 1e-4


def _area_switch(max_area: float) -> str:
    """Triangle's ``a<area>`` switch, written as a plain decimal.

    Triangle's switch parser reads only digits and ``.`` after ``a``, so
    ``a1.08e-07`` caps the area at 1.08 mm² and takes ``e`` as a separate
    switch: every triangle cap under 1e-4 mm² (size under ~15 µm) was lost.
    """
    return "a" + np.format_float_positional(
        float(max_area), precision=6, unique=False, fractional=False,
        trim="-")


class MeshingException(RuntimeError):
    """Raised when Triangle cannot mesh a copper polygon.

    Optional context fields identify *which* piece failed so the viewer can
    highlight it on the board and show a useful error dialog.
    """

    def __init__(
        self,
        message: str,
        *,
        layer_index: int | None = None,
        geom_index: int | None = None,
        layer_name: str | None = None,
        piece_index: int | None = None,
        area_mm2: float | None = None,
        bounds: tuple[float, float, float, float] | None = None,
        location_xy: tuple[float, float] | None = None,
        vertex_count: int | None = None,
        segment_count: int | None = None,
        hole_count: int | None = None,
        triangle_cause: str | None = None,
    ) -> None:
        super().__init__(message)
        self.layer_index = layer_index
        self.geom_index = geom_index
        self.layer_name = layer_name
        self.piece_index = piece_index
        self.area_mm2 = area_mm2
        self.bounds = bounds
        self.location_xy = location_xy
        self.vertex_count = vertex_count
        self.segment_count = segment_count
        self.hole_count = hole_count
        self.triangle_cause = triangle_cause

    def with_context(
        self,
        poly: shapely.geometry.Polygon,
        *,
        layer_index: int | None = None,
        geom_index: int | None = None,
        layer_name: str | None = None,
        piece_index: int | None = None,
    ) -> "MeshingException":
        """Return a copy enriched with polygon geometry and caller labels."""
        loc = self.location_xy
        if loc is None:
            loc = _parse_triangle_location(str(self))
        cause = self.triangle_cause or _humanize_triangle_error(str(self))
        return MeshingException(
            str(self),
            layer_index=layer_index if layer_index is not None
            else self.layer_index,
            geom_index=geom_index if geom_index is not None
            else self.geom_index,
            layer_name=layer_name if layer_name is not None
            else self.layer_name,
            piece_index=piece_index if piece_index is not None
            else self.piece_index,
            area_mm2=self.area_mm2 if self.area_mm2 is not None else poly.area,
            bounds=self.bounds if self.bounds is not None else poly.bounds,
            location_xy=loc,
            vertex_count=self.vertex_count,
            segment_count=self.segment_count,
            hole_count=self.hole_count,
            triangle_cause=cause,
        )

    def format_user_message(self) -> str:
        """Human-readable summary for dialogs and logs."""
        lines: list[str] = []
        if self.layer_name:
            where = f'"{self.layer_name}"'
            if self.geom_index is not None:
                where += f" (copper island #{self.geom_index + 1})"
            lines.append(f"Meshing failed on {where}.")
        elif self.piece_index is not None:
            lines.append(
                f"Meshing failed on copper piece #{self.piece_index + 1}."
            )
        else:
            lines.append("Meshing failed on a copper polygon.")
        details: list[str] = []
        if self.area_mm2 is not None:
            details.append(f"area {self.area_mm2:.6g} mm²")
        if self.bounds is not None:
            x0, y0, x1, y1 = self.bounds
            details.append(
                f"bounds ({x0:.3f}, {y0:.3f}) - ({x1:.3f}, {y1:.3f}) mm"
            )
        if details:
            lines.append("  " + ", ".join(details) + ".")
        if self.location_xy is not None:
            lx, ly = self.location_xy
            lines.append(f"  Problem near ({lx:.3f}, {ly:.3f}) mm on the board.")
        if self.triangle_cause:
            lines.append(f"  {self.triangle_cause}")
        else:
            lines.append(f"  {str(self)}")
        lines.append(
            "  This usually means a micro-sliver, self-touching edge, or "
            "near-duplicate vertex in the copper geometry. Simplify or merge "
            "the pour/region near the highlighted area in Altium."
        )
        return "\n".join(lines)


def _parse_triangle_location(message: str) -> tuple[float, float] | None:
    m = re.search(
        r"Ran out of precision at\s*\(\s*([-\d.eE+]+)\s*,\s*([-\d.eE+]+)\s*\)",
        message,
    )
    if not m:
        return None
    try:
        return float(m.group(1)), float(m.group(2))
    except ValueError:
        return None


def _humanize_triangle_error(message: str) -> str:
    low = message.lower()
    if "ran out of precision" in low:
        return (
            "Triangle ran out of floating-point precision - the boundary "
            "has edges or vertices that are too close together for reliable "
            "triangulation."
        )
    if "topological inconsistency" in low:
        return (
            "Triangle detected a topological inconsistency - the polygon "
            "boundary likely self-intersects or has overlapping segments."
        )
    if "invalid geometry on input" in low:
        return (
            "Triangle rejected the polygon as invalid - typically a "
            "self-intersecting, degenerate, or near-zero-area copper shape."
        )
    if "segmentintersection" in low:
        return (
            "Triangle's segment intersection routine failed - the "
            "constrained boundary is probably self-touching."
        )
    return message.splitlines()[0] if message else "Triangulation failed."


def repair_polygon_for_triangulation(
    poly: shapely.geometry.Polygon,
) -> shapely.geometry.Polygon | shapely.geometry.MultiPolygon:
    """Best-effort repair before handing geometry to Triangle.

    Mirrors the viewer stub / all-copper triangulation guards: ``buffer(0)``
    for invalid rings, then a sub-micron ``simplify`` to weld float noise.
    """
    if poly is None or poly.is_empty:
        return shapely.geometry.Polygon()
    # Use the scalar GEOS ufunc. The Shapely 2.1.2 wrapper temporarily
    # ignores every process warning, which races with geometry workers.
    if not shapely.lib.is_valid(poly):
        try:
            repaired = poly.buffer(0)
        except Exception:
            repaired = None
        if repaired is not None and not repaired.is_empty:
            poly = repaired
    try:
        simplified = poly.simplify(
            _MESH_VERTEX_SIMPLIFY_TOL_MM, preserve_topology=True,
        )
    except Exception:
        simplified = None
    if (simplified is not None
            and not simplified.is_empty
            and shapely.lib.is_valid(simplified)):
        poly = simplified
    return poly


def _dedupe_ring_coords(coords: np.ndarray, tol: float) -> np.ndarray:
    """Collapse consecutive ring vertices closer than *tol*.

    Triangle treats near-coincident boundary vertices as a degenerate PSLG
    and may abort the process uncatchably - especially in parallel workers.
    """
    if coords.shape[0] == 0:
        return coords
    tol2 = tol * tol
    out: list[np.ndarray] = [coords[0]]
    for row in coords[1:]:
        dx = float(row[0] - out[-1][0])
        dy = float(row[1] - out[-1][1])
        if dx * dx + dy * dy > tol2:
            out.append(row)
    arr = np.asarray(out, dtype=np.float64)
    if arr.shape[0] >= 2:
        dx = float(arr[0, 0] - arr[-1, 0])
        dy = float(arr[0, 1] - arr[-1, 1])
        if dx * dx + dy * dy <= tol2:
            arr = arr[:-1]
    if arr.shape[0] < 3:
        return np.empty((0, 2), dtype=np.float64)
    return arr


def _weld_shared_ring_vertices(
    vertices: np.ndarray,
    segments: np.ndarray,
    tol: float,
) -> tuple[np.ndarray, np.ndarray]:
    """Give every boundary point Triangle sees exactly one vertex index.

    A valid Shapely polygon may have a hole that touches the exterior (or
    another hole) at a single point - copper that pinches to zero width
    between two clearances, as ``buffer(0)`` produces when it repairs a
    self-touching pour outline. Each ring then lists that point as its own
    vertex, so the PSLG carries two coincident input vertices. Triangle
    discards the second as a duplicate but the segments still name it, and
    inserting those segments reads a vertex that is not in the mesh: an
    intermittent hard crash (segfault) rather than a catchable error.

    Coincident vertices (closer than *tol*) are merged onto the first
    occurrence and the segments remapped; segments that collapse to a
    point or repeat an existing segment are dropped. The copper outline is
    unchanged - only its vertex numbering is.
    """
    n = vertices.shape[0]
    if n < 2:
        return vertices, segments
    rep = _nearby_xy(vertices, None, tol) if _nearby_xy is not None else NotImplemented
    if rep is NotImplemented:
        rep = _boundary_representatives(vertices, tol)
    if rep is None:
        return vertices, segments
    keep = rep == np.arange(n)
    new_index = np.cumsum(keep) - 1
    remap = new_index[rep].astype(np.int32)
    segs = remap[segments]
    segs = segs[segs[:, 0] != segs[:, 1]]
    _, first = np.unique(np.sort(segs, axis=1), axis=0, return_index=True)
    segs = np.ascontiguousarray(segs[np.sort(first)], dtype=np.int32)
    return np.ascontiguousarray(vertices[keep]), segs


def _boundary_representatives(vertices: np.ndarray, tol: float) -> np.ndarray | None:
    import scipy.spatial

    n = len(vertices)
    pairs = scipy.spatial.cKDTree(vertices).query_pairs(
        tol, output_type="ndarray")
    if pairs.shape[0] == 0:
        return None
    parent = np.arange(n)

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for a, b in pairs:
        ra, rb = find(int(a)), find(int(b))
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)
    # Only the vertices participating in a weld can have a parent.
    rep = parent.copy()
    for i in np.flatnonzero(parent != np.arange(n)).tolist():
        rep[i] = find(i)
    return rep


def _drop_seeds_on_vertices(
    seeds: np.ndarray,
    ring_vertices: np.ndarray,
) -> np.ndarray:
    """Remove seed points that sit on a ring vertex or repeat an earlier
    seed, to within ``_MESH_VERTEX_SIMPLIFY_TOL_MM`` (the tolerance the ring
    vertices are welded at). The mesh still has a node at that location, so
    dropping the copy changes no mesh. Seeds further apart than the
    tolerance are kept: they are distinct Triangle inputs.

    The tolerance matters: the same pad or via centre computed two ways
    (e.g. a pad rotated about its footprint) can land ~1e-14 mm from itself.
    Triangle keeps such a pair as two vertices, and its quality refinement
    then chases the sub-picometre edge until it runs out of memory - a hard
    abort of the mesh worker, seen on a KiCad import."""
    if seeds.shape[0] == 0:
        return seeds
    tol = _MESH_VERTEX_SIMPLIFY_TOL_MM
    if _nearby_xy is not None:
        keep = _nearby_xy(ring_vertices, seeds, tol)
        if keep is not NotImplemented:
            return seeds[keep]
    import scipy.spatial

    keep = np.ones(seeds.shape[0], dtype=bool)
    if ring_vertices.shape[0] > 0:
        # Only a near-coincidence matters. A generous bound around tol
        # preserves ties exactly at tol (the query's bound is strict).
        d, _ = scipy.spatial.cKDTree(ring_vertices).query(
            seeds, distance_upper_bound=2.0 * tol)
        keep &= d > tol
    pairs = scipy.spatial.cKDTree(seeds).query_pairs(tol, output_type="ndarray")
    keep[pairs[:, 1]] = False  # query_pairs returns (i, j) with i < j
    return seeds[keep]


# A seed nearer than this to a boundary segment is on the copper edge and is
# not given to Triangle (:func:`_drop_seeds_on_segments`). A picometre: far
# above the few units in the last place at which Triangle fails (4e-13 mm
# at a metre from the origin), far below any distance between two outlines
# that are meant to differ.
_SEED_ON_EDGE_TOL_MM = 1e-9

_CELL_HASH = np.uint64(0x9E3779B97F4A7C15)


def _cell_keys(ix: np.ndarray, iy: np.ndarray) -> np.ndarray:
    """One 64-bit key per grid cell ``(ix, iy)``."""
    return ((ix.astype(np.uint64) << np.uint64(32))
            ^ (iy.astype(np.uint64) & np.uint64(0xFFFFFFFF)))


def _drop_seeds_on_segments(
    seeds: np.ndarray,
    vertices: np.ndarray,
    segments: np.ndarray,
) -> np.ndarray:
    """Remove seed points that lie on the copper edge between two of its
    vertices, to within ``_SEED_ON_EDGE_TOL_MM``. Every other seed is kept
    and the array is returned as it came when none is dropped.

    Such a seed is fatal to Triangle. Its quality pass splits a boundary
    segment beside a vertex that crowds it until the new edge vertices are
    about as far from that vertex as it is from the edge (a seed 1e-12 mm
    inside an edge gets an edge vertex 1.6e-12 mm away). A seed nearer the
    edge than the coordinates can tell apart asks for vertices that cannot
    exist, and Triangle then dies in that pass with an access violation or
    never returns; it raises nothing. Measured with one Triangle call a
    process and six seeds a call: with the seeds as worked out along a
    slanted edge, 70 of 80 calls failed; moved one, two and three
    representable steps into the copper, 79, 51 and 16 of 80; five steps
    or more, none of 480. One step inside an edge along an axis, 15 of 80
    never returned. A picometre or more inside, none of 720 failed.

    The seeds come from a terminal pad whose outline runs along the copper
    edge: its outline samples are worked out along a line that is also the
    edge, and rounding leaves about half of them a hair inside the copper,
    where the solver's strict containment test lets them through. A sample
    exactly on the edge has always been left out by that test, so dropping
    these treats a slanted or curved edge as a square one always was. The
    terminal loses nothing: the copper edge has mesh vertices of its own
    there, and they are under the pad.
    """
    on_edge = _seeds_on_segments(seeds, vertices, segments, _SEED_ON_EDGE_TOL_MM)
    return seeds[~on_edge] if on_edge.any() else seeds


def _seeds_on_segments(
    seeds: np.ndarray,
    vertices: np.ndarray,
    segments: np.ndarray,
    tol: float,
) -> np.ndarray:
    """Which seeds lie within ``tol`` of a boundary segment (a mask).

    In numpy, because a spawned mesh worker does not load SciPy. The
    segments are cut into pieces no longer than a grid cell and each piece
    is entered in the cells it touches; a seed is then measured against the
    segments entered in its own cell only. Most seeds share a cell with no
    piece of the edge, and a table of the occupied cells settles those
    before anything is sorted.
    """
    mask = np.zeros(len(seeds), dtype=bool)
    if not len(seeds) or not len(segments):
        return mask
    a = vertices[segments[:, 0]]
    ab = vertices[segments[:, 1]] - a
    length = np.hypot(ab[:, 0], ab[:, 1])
    # Cells about one boundary segment across.
    h = max(float(length.mean()), 64.0 * tol)
    n = np.maximum(np.ceil(length / h), 1.0).astype(np.intp)
    seg = np.repeat(np.arange(len(a)), n)
    k = np.arange(len(seg)) - np.repeat(np.cumsum(n) - n, n)
    step = ab[seg] / n[seg, None]
    pa = a[seg] + k[:, None] * step
    pb = pa + step
    # The cells each piece touches, with a margin of twice the tolerance so
    # that rounding here cannot hide a seed from the distance test below.
    c0 = np.floor((np.minimum(pa, pb) - 2.0 * tol) / h).astype(np.int64)
    c1 = np.floor((np.maximum(pa, pb) + 2.0 * tol) / h).astype(np.int64)
    span = c1 - c0 + 1
    cells = span[:, 0] * span[:, 1]
    piece = np.repeat(np.arange(len(seg)), cells)
    r = np.arange(len(piece)) - np.repeat(np.cumsum(cells) - cells, cells)
    rows = span[piece, 1]
    key = _cell_keys(c0[piece, 0] + r // rows, c0[piece, 1] + r % rows)
    cs = np.floor(seeds / h).astype(np.int64)
    seed_key = _cell_keys(cs[:, 0], cs[:, 1])
    # Hashed, so two cells may share a slot: that only sends a seed on to
    # the exact test for nothing.
    shift = np.uint64(64 - max(int(len(key) + len(seeds)).bit_length() + 1, 8))
    table = np.zeros(1 << (64 - int(shift)), dtype=bool)
    table[(key * _CELL_HASH) >> shift] = True
    cand = np.flatnonzero(table[(seed_key * _CELL_HASH) >> shift])
    if not len(cand):
        return mask
    seed_key = seed_key[cand]
    table[:] = False
    table[(seed_key * _CELL_HASH) >> shift] = True
    live = np.flatnonzero(table[(key * _CELL_HASH) >> shift])
    order = live[np.argsort(key[live], kind="stable")]
    key = key[order]
    first = np.searchsorted(key, seed_key, "left")
    count = np.searchsorted(key, seed_key, "right") - first
    total = int(count.sum())
    if not total:
        return mask
    which = np.repeat(np.arange(len(cand)), count)
    j = np.arange(total) - np.repeat(np.cumsum(count) - count, count) + first[which]
    s = seg[piece[order[j]]]
    sid = cand[which]
    p, sa, sab = seeds[sid], a[s], ab[s]
    along = np.clip(((p - sa) * sab).sum(axis=1)
                    / np.maximum(length[s] * length[s], 1e-300), 0.0, 1.0)
    foot = sa + along[:, None] * sab - p
    mask[sid[np.hypot(foot[:, 0], foot[:, 1]) <= tol]] = True
    return mask


class Mesher:
    """
    This class is responsible for generating a mesh from a Shapely polygon.
    Works through the triangle library.
    """

    @dataclass(frozen=True)
    class Config:
        """Configuration parameters for mesh generation.

        Variable-density grading
        ------------------------
        ``variable_density_min_distance`` / ``variable_density_max_distance``
        are the ends of the grading ramp used by
        :func:`_triangulate_adaptive`: elements closer to a feature (copper
        boundary or seed point) than the min stay at the fine size, elements
        beyond the max reach the coarse size (fine ×
        ``variable_size_maximum_factor``), and in between the size ramps
        linearly.

        **Units: multiples of the local fine element size, not millimetres.**
        The fine size is per-polygon (see
        :meth:`Mesher.polygon_adaptive_max_size`), so absolute mm distances
        mis-scale - at ``maximum_size=0.1`` a 0.5 mm band is 5+ elements wide
        (wasteful) while at ``maximum_size=1.0`` it is under one element, so
        the ramp has no room to work. Expressing them as multiples makes the
        graded band a fixed number of elements wide at every scale. The
        defaults (0.75 / 5.0) reproduce roughly the previous absolute
        0.5 mm / 3.0 mm behaviour at the default ``maximum_size`` of 0.6 mm.
        """
        minimum_angle: float = 20.0
        maximum_size: float = 0.6
        # Variable density parameters - in units of the local fine element
        # size (see the class docstring), NOT millimetres.
        variable_density_min_distance: float = 0.75
        variable_density_max_distance: float = 5.0
        # 1.0 == uniform meshing (the default). Set > 1 to enable adaptive
        # variable-density meshing - triangles in plane interiors may grow
        # up to this factor larger than the fine size near features.
        variable_size_maximum_factor: float = 1.0
        # With variable density on, apply it only to copper pieces where it
        # is predicted to save at least this many triangles (a large pour
        # with open interior), and mesh every other piece uniformly, exactly
        # as with variable density off. The two-pass mesher costs more than
        # it saves on a piece that is all edges, pads and vias. 0 applies it
        # to every piece.
        variable_density_min_saving: int = 0
        distance_map_quantization: float = 1.0
        # Uniform sizing policy. A separate cap lets large planes coarsen
        # without sacrificing as much resolution on smaller copper pieces.
        width_refinement_factor: float = 5.0
        small_polygon_maximum_size: float = 0.0
        # Copper only a few triangles wide beside a sharp inside corner (the
        # tracks of a hatched pour, a narrow neck off a pour) is re-meshed
        # ``width_refinement_factor`` triangles wide, as a narrow track on its
        # own already is. See :func:`_refine_thin_copper`.
        refine_thin_copper: bool = True
        # The most triangles that refinement may add to one copper piece.
        # Past it the piece is meshed coarser and the solve reports it.
        thin_copper_max_triangles: int = 2_000_000

        def polygon_size(self, poly: shapely.geometry.Polygon) -> float:
            maximum = self.maximum_size
            small = self.small_polygon_maximum_size
            if small > 0 and poly.area < 1000 * small * small:
                maximum = min(small, maximum) if maximum > 0 else small
            return Mesher.polygon_adaptive_max_size(poly, maximum, self.width_refinement_factor)

        def thin_copper(self) -> tuple | None:
            """Settings for :func:`_refine_thin_copper` in a form that crosses
            to a worker process, or ``None`` when it is off: ``(minimum_angle,
            triangles across, smallest triangle size, most triangles added)``.

            The smallest size is the one :meth:`Mesher.polygon_adaptive_max_size`
            allows a narrow piece on its own."""
            if not self.refine_thin_copper or not self.maximum_size > 0:
                return None
            return (self.minimum_angle, self.width_refinement_factor,
                    self.maximum_size / 50.0, self.thin_copper_max_triangles)

        # Static relaxed configuration for disconnected copper triangulation
        RELAXED = None  # Will be initialized after class definition

        @property
        def is_variable_density(self) -> bool:
            """Return True if variable density meshing is enabled."""
            return self.variable_size_maximum_factor != 1.0

        def __post_init__(self):
            """Validate configuration parameters."""
            if not self.width_refinement_factor > 0 or self.small_polygon_maximum_size < 0:
                raise ValueError("Invalid width refinement factor or small polygon size")
            if not (0 <= self.minimum_angle <= 60):
                raise ValueError(f"minimum_angle must be between 0 and 60 degrees, got {self.minimum_angle}")

            if self.maximum_size < 0:
                raise ValueError(f"maximum_size must be non-negative, got {self.maximum_size}")

            if self.variable_density_min_distance < 0:
                raise ValueError(f"variable_density_min_distance must be non-negative, got {self.variable_density_min_distance}")

            if self.variable_density_max_distance <= self.variable_density_min_distance:
                raise ValueError(f"variable_density_max_distance ({self.variable_density_max_distance}) must be greater than variable_density_min_distance ({self.variable_density_min_distance})")

            if self.variable_size_maximum_factor < 1.0:
                raise ValueError(f"variable_size_maximum_factor must be >= 1.0, got {self.variable_size_maximum_factor}")

            if self.variable_density_min_saving < 0:
                raise ValueError("variable_density_min_saving must be non-negative")

            if self.thin_copper_max_triangles < 1:
                raise ValueError("thin_copper_max_triangles must be positive")

            if self.distance_map_quantization <= 0:
                raise ValueError(f"distance_map_quantization must be positive, got {self.distance_map_quantization}")

    def __init__(self, config: Optional['Mesher.Config'] = None):
        self.config = config if config is not None else Mesher.Config()

    def _prepare_polygon_for_triangle(self,
                                      poly: shapely.geometry.Polygon,
                                      seed_points: list[Point] = (),
                                      ) -> tuple[list, list, list]:
        """Convert a Shapely polygon to (vertices, segments, hole_markers).

        Triangle's convention: the polygon's exterior is automatically in
        domain; each hole is identified by one interior point ("hole marker").
        That's the OPPOSITE of CGAL's "seeds mark in-domain" convention used by
        upstream padne, so we walk ``poly.interiors`` and synthesise one
        representative point per hole.

        ``seed_points`` are user-provided locations (typically lumped-element
        attachment points). Triangle preserves all input vertices in its output,
        so we simply append them - no constraint segments needed.
        """
        vertices: list[tuple[float, float]] = []
        segments: list[tuple[int, int]] = []
        holes: list[tuple[float, float]] = []

        def insert_linear_ring(ring: shapely.geometry.LinearRing) -> None:
            assert ring.is_closed
            if not ring.is_ccw:
                ring = shapely.geometry.LinearRing(reversed(ring.coords))
            i_first = len(vertices)
            for p in ring.coords[:-1]:
                vertices.append((float(p[0]), float(p[1])))
            n = len(ring.coords) - 1
            for i in range(n):
                segments.append((i_first + i, i_first + (i + 1) % n))

        insert_linear_ring(poly.exterior)

        for hole_ring in poly.interiors:
            insert_linear_ring(hole_ring)
            # Synthesise a hole marker: representative_point on a Polygon built
            # from this hole's ring guarantees a point strictly inside the hole.
            hole_poly = shapely.geometry.Polygon(hole_ring)
            hp = hole_poly.representative_point()
            holes.append((float(hp.x), float(hp.y)))

        # Append user seed points last; Triangle keeps all input vertices.
        for sp in seed_points:
            vertices.append((float(sp.x), float(sp.y)))

        return vertices, segments, holes

    def _build_triangle_switches(self,
                                  max_size_override: float | None = None) -> str:
        """Build the Triangle switches string from the mesher config.

        ``p`` enables planar straight-line graph input (use ``segments``).
        ``q<angle>`` enforces a minimum angle (quality refinement).
        ``a<area>`` caps triangle area - derived from ``maximum_size`` assuming
        equilateral triangles (area = √3/4 · size²).
        ``Q`` quiets Triangle's stdout noise.

        ``max_size_override`` lets callers pass a per-polygon adaptive value
        (typically from :meth:`polygon_adaptive_max_size`) without mutating
        the shared ``Mesher.Config``. Pass ``None`` (default) to use the
        config value.
        """
        parts = ["p"]
        if self.config.minimum_angle > 0:
            parts.append(f"q{self.config.minimum_angle:g}")
        max_size = (max_size_override if max_size_override is not None
                    else self.config.maximum_size)
        if max_size > 0:
            max_area = (math.sqrt(3.0) / 4.0) * (max_size ** 2)
            parts.append(_area_switch(max_area))
        parts.append("Q")  # quiet
        return "".join(parts)

    @staticmethod
    def polygon_adaptive_max_size(
        polygon: shapely.geometry.Polygon,
        config_max_size: float,
        width_refinement_factor: float = 5.0,
        min_size_divisor: float = 50.0,
    ) -> float:
        """Per-polygon mesh max-size derived from the polygon's local width.

        Why this exists
        ---------------
        The cotangent-Laplacian FEM systematically *under*-estimates the
        end-to-end resistance of a thin conductor when the mesh has only
        one or two triangles across the conductor's width. Refining the
        global ``maximum_size`` fixes it but over-meshes wide pours that
        don't need it. This helper produces a per-polygon cap so narrow
        nets refine themselves and large pours stay at the global value.

        The width estimator
        -------------------
        ``2 × polygon.area / polygon.exterior.length`` ≈ the local width for
        thin shapes (perimeter ≈ 2L for L >> W, area = L·W, so 2·L·W/2·L = W).
        For a 1 mm × 20 mm trace it returns ~0.95 mm; for a 50×50 mm pour
        it returns ~25 mm.

        Only the **exterior** ring contributes to the perimeter, while the
        area stays the true hole-subtracted one - see the Limitation note.

        The width estimate is divided by ``width_refinement_factor`` (5 by
        default - i.e. aim for ~5 triangles across the width) and clamped
        to ``config_max_size`` so the adaptive value never coarsens beyond
        what the user asked for.

        Limitation: composite polygons (e.g. a big pour with a thin spur,
        or a hatched pour) get the pour's averaged estimator, so the thin
        copper in them is meshed too coarsely by this size alone. The
        thin-copper pass (:func:`_refine_thin_copper`) then re-meshes it
        where that matters: beside sharp inside corners, in a current path.

        Holes are excluded from the perimeter (``exterior.length`` rather
        than ``length``). ``polygon.length`` sums *every* ring, so a
        via-perforated ground plane with thousands of clearance holes has an
        enormous perimeter, the estimated width collapses toward zero and the
        mesher over-refines the whole plane - the pathological slowdown this
        docstring used to merely warn about. The exterior ring alone measures
        the outline the "thin shape" approximation is actually about, and
        keeping ``polygon.area`` hole-subtracted still lets perforation pull
        the estimate down honestly (Swiss cheese *is* narrower than solid
        copper), just proportionally instead of catastrophically. Degenerate
        polygons with no usable exterior fall back to ``polygon.length``.

        Lower clamp: a long micro-sliver (e.g. a 5 µm × 20 mm spur that
        survives the loader's stub filter because it's electrically
        connected) drives ``width_based`` toward zero, and the √3/4·size²
        area cap then implies hundreds of thousands of triangles for one
        dust piece - millions of DOF and a possible meshing stall / OOM.
        The size is floored at ``config_max_size / min_size_divisor`` so a
        single sliver can't explode the mesh; it stays coarse but present.
        """
        if polygon.length <= 0.0 or polygon.area <= 0.0:
            return config_max_size  # degenerate; defer to global
        # Exterior ring only: interior rings (via clearances) inflate
        # ``polygon.length`` without making the copper narrower.
        exterior = getattr(polygon, "exterior", None)
        perimeter = float(exterior.length) if exterior is not None else 0.0
        if not (perimeter > 0.0):
            perimeter = float(polygon.length)  # no usable exterior; fall back
        characteristic_width = 2.0 * polygon.area / perimeter
        width_based = characteristic_width / width_refinement_factor
        if config_max_size <= 0:
            return width_based  # no global cap - just use the width-based size
        size = min(config_max_size, width_based)
        if min_size_divisor > 0:
            size = max(size, config_max_size / min_size_divisor)
        return size

    def poly_to_mesh(self,
                     poly: shapely.geometry.Polygon,
                     seed_points: list[Point] = ()) -> Mesh:
        """Convert a Shapely polygon (with optional holes) to a triangular mesh.

        Returns a half-edge :class:`Mesh`. Raises :class:`MeshingException` if
        Triangle reports an unmeshable input (self-intersection, degenerate
        edges, etc.).

        In-process variant: delegates to the module-level
        :func:`_triangulate_arrays` (also used by the multiprocess
        worker), so serial and parallel meshing share one Triangle code
        path with identical numerical output.
        """
        seed_xy = None
        if seed_points:
            seed_xy = np.asarray(
                [(float(p.x), float(p.y)) for p in seed_points],
                dtype=np.float64,
            )
        adaptive = None
        if self.config.is_variable_density:
            adaptive = (self.config.minimum_angle, self.config.maximum_size,
                        self.config.variable_size_maximum_factor,
                        self.config.variable_density_min_distance,
                        self.config.variable_density_max_distance)
        out_vertices, out_triangles, _relaxed = triangulate_piece(
            poly, seed_xy, self._build_triangle_switches(), adaptive,
            self.config.thin_copper(),
        )
        return Mesh.from_triangle_arrays(out_vertices, out_triangles)


# Disconnected copper is display-only - never solved, only drawn - so it needs
# no quality refinement. minimum_angle=0 drops Triangle's ``q`` switch, giving a
# plain constrained Delaunay triangulation (no Ruppert refinement / Steiner
# insertion). Measurably cheaper on pour-heavy boards, visually identical.
Mesher.Config.RELAXED = Mesher.Config(
    minimum_angle=0.0,
    maximum_size=0,
    variable_size_maximum_factor=1.0
)


# --- Parallel mesh helpers ----------------------------------------------------
#
# Module-level (NOT instance-method) so they can be pickled across the
# ProcessPoolExecutor boundary. The solver runs Triangle for each (layer,
# net) copper piece in parallel - each call is independent, no shared
# state, so we feed each polygon into a worker and collect the raw
# (vertices, triangles) numpy arrays back. The Mesh stub assembly
# (Vertex/Face objects) stays in the parent process so we don't pay to
# pickle tens of thousands of tiny Python objects back across.


def _triangle_rings(poly: shapely.geometry.Polygon) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Closed GEOS rings to open CCW rings and cyclic segment indices.

    Keep the exact vertex ordering: remove each closing duplicate *before*
    reversing a clockwise ring. Triangle uses even the starting vertex.
    """
    rings = shapely.get_rings(poly)
    raw = shapely.get_coordinates(rings)
    lengths = shapely.get_num_coordinates(rings) - 1
    if len(rings) > 1:
        holes = shapely.get_coordinates(shapely.point_on_surface(shapely.polygons(rings[1:])))
    else:
        holes = np.empty((0, 2), dtype=np.float64)

    # A normal ring needs no de-duplication. Only the exceptional rings
    # with short edges require the greedy comparison to the *last kept*
    # coordinate. A vectorised adjacent diff alone cannot reproduce it.
    starts = np.cumsum(lengths + 1) - lengths - 1
    delta = np.diff(raw, axis=0)
    tol = _MESH_VERTEX_SIMPLIFY_TOL_MM
    short = delta[:, 0] ** 2 + delta[:, 1] ** 2 <= tol * tol
    short[starts[1:] - 1] = False  # gaps between unrelated closed rings
    ccw = shapely.is_ccw(rings)
    if short.any() or (lengths < 3).any():
        chunks = []
        for start, n, forward in zip(starts, lengths, ccw):
            part = raw[start:start + n]
            chunks.append(_dedupe_ring_coords(part if forward else part[::-1], tol))
        vertices = np.concatenate(chunks)
        lengths = np.asarray([len(c) for c in chunks if len(c)], dtype=np.intp)
    elif len(rings) == 1:
        vertices = raw[:-1] if ccw[0] else raw[-2::-1].copy()
    else:
        # Build a single gather index for every ring, skipping its closure.
        ring = np.repeat(np.arange(len(rings)), lengths)
        idx = np.arange(len(ring)) + ring
        reverse = ~ccw[ring]
        rev = ring[reverse]
        idx[reverse] = 2 * starts[rev] + lengths[rev] - 1 - idx[reverse]
        vertices = raw[idx]
    ends = np.cumsum(lengths)
    segments = np.empty((len(vertices), 2), dtype=np.int32)
    segments[:, 0] = np.arange(len(vertices), dtype=np.int32)
    segments[:, 1] = segments[:, 0] + 1
    segments[ends - 1, 1] = ends - lengths
    return vertices, segments, holes


def _prepare_polygon_for_triangle_arrays(
    poly: shapely.geometry.Polygon,
    seed_xy: np.ndarray | None = None,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Numpy-array form of :meth:`Mesher._prepare_polygon_for_triangle`.

    Same semantics, but builds the per-ring vertex / segment arrays with
    numpy instead of Python lists + tuple appends. The Python-loop
    version costs ~5-15 % on polygons with thousands of boundary vertices
    (large GND copper); the numpy build is a single C-loop per ring.

    Returns ``(vertices, segments, holes)`` where
      * ``vertices`` is ``(N, 2) float64``
      * ``segments`` is ``(M, 2) int32`` (Triangle prefers int32)
      * ``holes`` is ``(H, 2) float64`` (may be empty)

    ``seed_xy`` is an optional ``(K, 2) float64`` array of user-specified
    interior points (lumped-element attachment points); Triangle preserves
    all input vertices, so we just append them after the ring vertices.
    """
    repaired = repair_polygon_for_triangulation(poly)
    if repaired.is_empty:
        return (
            np.empty((0, 2), dtype=np.float64),
            np.empty((0, 2), dtype=np.int32),
            np.empty((0, 2), dtype=np.float64),
        )
    if repaired.geom_type == "MultiPolygon":
        # buffer(0) can split one invalid island into several valid pieces.
        # Mesh the largest surviving fragment - the others are usually
        # noise slivers that Triangle cannot handle anyway.
        parts = [g for g in repaired.geoms if g.geom_type == "Polygon"]
        if not parts:
            return (
                np.empty((0, 2), dtype=np.float64),
                np.empty((0, 2), dtype=np.int32),
                np.empty((0, 2), dtype=np.float64),
            )
        poly = max(parts, key=lambda g: g.area)
        # Only the largest fragment is meshed, so any comparably-sized dropped
        # fragment is real copper vanishing from the FEM (a bowtie / figure-8
        # pour outline can repair into two genuine halves - the smaller may
        # carry the return path). Warn when the dropped area isn't negligible
        # so the loss is visible instead of silent.
        dropped_area = sum(g.area for g in parts) - poly.area
        if dropped_area > 0.01 * poly.area:
            log.warning(
                "Polygon repair split an invalid copper region into %d pieces; "
                "meshing only the largest (%.4g mm²) and dropping %.4g mm² of "
                "copper (%.1f%% of the kept piece) near %s. Reported IR drop "
                "for this net may be wrong - check the source geometry.",
                len(parts), poly.area, dropped_area,
                100.0 * dropped_area / poly.area, poly.bounds,
            )
    else:
        poly = repaired  # type: ignore[assignment]
    vertices, segments, holes = _triangle_rings(poly)
    # A hole touching the exterior (or another hole) at a point puts that
    # point in two rings; Triangle must see it as one vertex.
    vertices, segments = _weld_shared_ring_vertices(
        vertices, segments, _MESH_VERTEX_SIMPLIFY_TOL_MM,
    )

    if seed_xy is not None and seed_xy.size > 0:
        seeds = np.ascontiguousarray(seed_xy, dtype=np.float64).reshape(-1, 2)
        seeds = _drop_seeds_on_vertices(seeds, vertices)
        if seeds.shape[0] > 0:
            # Every mesh path takes its vertices from here, so a seed on the
            # copper edge reaches none of Triangle's passes.
            seeds = _drop_seeds_on_segments(seeds, vertices, segments)
        if seeds.shape[0] > 0:
            vertices = np.vstack([vertices, seeds])
    return vertices, segments, holes


def _triangulate_uniform(
    vertices: np.ndarray,
    segments: np.ndarray,
    holes: np.ndarray,
    switches: str,
    thin: tuple | None,
) -> tuple[np.ndarray, np.ndarray, float]:
    """One Triangle call on prepped arrays, then :func:`_refine_thin_copper`
    when ``thin`` is given. Returns ``(vertices, triangles, relaxed)``; see
    that function for ``relaxed``. Raises :class:`MeshingException` when
    Triangle cannot mesh the input.
    """
    tri_input: dict = {"vertices": vertices, "segments": segments}
    if holes.shape[0] > 0:
        tri_input["holes"] = holes
    try:
        # ``n`` adds the triangle-neighbour list the thin-copper pass reads;
        # the triangulation itself is the same with or without it.
        tri_output = _triangle.triangulate(
            tri_input, switches + "n" if thin is not None else switches)
    except Exception as e:
        loc = _parse_triangle_location(str(e))
        cause = _humanize_triangle_error(str(e))
        raise MeshingException(
            f"triangle.triangulate failed: {e}",
            location_xy=loc,
            vertex_count=int(vertices.shape[0]),
            segment_count=int(segments.shape[0]),
            hole_count=int(holes.shape[0]),
            triangle_cause=cause,
        ) from e
    out_vertices = tri_output.get("vertices")
    out_triangles = tri_output.get("triangles")
    if out_vertices is None or out_triangles is None:
        raise MeshingException(
            "triangle.triangulate returned no vertices/triangles "
            f"(switches={switches!r}, input has {len(vertices)} vertices, "
            f"{len(segments)} segments, {len(holes)} holes)"
        )
    if thin is not None:
        return _refine_thin_copper(tri_output, thin, len(vertices))
    return out_vertices, out_triangles, 1.0


def _triangulate_arrays(
    vertices: np.ndarray,
    segments: np.ndarray,
    holes: np.ndarray,
    switches: str,
) -> tuple[np.ndarray, np.ndarray]:
    """Single Triangle call - given prepped arrays, return raw output
    ``(vertices, triangles)``. Raises :class:`MeshingException` on
    failure. The output vertex array may be larger than the input (Steiner
    points added by quality refinement).
    """
    return _triangulate_uniform(vertices, segments, holes, switches, None)[:2]


# --- Thin copper beside a sharp inside corner ---------------------------------
#
# One triangle size per copper piece suits a piece that is all pour or all
# track. It does not suit a pour with narrow copper in it: the piece's size
# comes from its outline (:meth:`Mesher.polygon_adaptive_max_size`), so the
# 0.2 mm tracks of a hatched pour, or a narrow neck off a pour, are meshed
# one triangle wide. Along a straight run that costs nothing, because the
# potential there is linear and one triangle carries it exactly. At a sharp
# inside corner the current crowds, a mesh that coarse cannot bend it, and
# the copper reads more conductive than it is: a square hatch of 0.2 mm
# tracks read 12 % low in resistance against FEMM, and always low, since a
# mesh that cannot bend the current can only over-state conductance.
#
# The cure is local. Around each sharp inside corner, copper that is at most
# three triangles wide and lies in a current path is re-meshed
# ``width_refinement_factor`` triangles wide, the rule a narrow track on its
# own already gets. Everything else keeps the mesh it had, bit for bit:
#
# * wide copper, and tracks already resolved;
# * thin copper with no sharp corner near it (the web between two round via
#   clearances, a straight spur), where the coarse mesh is a small error;
# * thin copper that is not in a current path (:func:`_thin_live`): a stub
#   that leads nowhere carries nothing, and a short web with the same wide
#   copper at both ends is in parallel with that copper, which takes the
#   current. A real pour has hundreds of such webs between pad clearances;
#   refining them added over 100 000 triangles to single planes on two
#   reference boards and moved those planes' drops by under 0.2 %.

# An inside corner is sharp from this inside angle up. A circle drawn with 16
# or more sides turns less at each vertex and is left alone.
_THIN_SHARP_INSIDE_RAD = math.radians(210.0)
# How far from a sharp inside corner thin copper is refined, in triangles.
_THIN_REACH = 2
# A triangle is refined when its cap is under this share of its area.
_THIN_SLACK = 0.8
# Triangle's mean triangle area under an area cap, as a share of the cap:
# what the budget is counted with.
_THIN_FILL = 0.6
# Points handled at a time when measuring widths: bounds the scratch arrays
# (each point against the edge pieces near it) to a few tens of MB.
_THIN_CHUNK = 16384
# Copper has a width at a point when a second piece of its edge faces the
# nearest one from the other side: within 45 degrees of straight across
# (the cosine of 135 degrees).
_THIN_FACING_COS = -math.sqrt(0.5)
# Wide copper counts as joining the two ends of a thin region when it does
# so within this many triangles of the region.
_THIN_BYPASS_REACH = 24
# A thin region this many times its own width squared in area is not a web
# but copper in its own right (a hatched area inside a solid border).
_THIN_EXTENSIVE = 50.0
# Fewer added triangles than this are not worth a second pass over the piece:
# a triangle or two just over the line, less than one short web's worth.
_THIN_WORTH = 64
# When little of the mesh is to be refined (under one triangle in 20), only
# that part and this many triangles round it are handed back to Triangle.
_THIN_PATCH_MARGIN = 4


def _triangle_areas(v: np.ndarray, triangles: np.ndarray) -> np.ndarray:
    p = v[triangles]
    d1, d2 = p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]
    return 0.5 * np.abs(d1[:, 0] * d2[:, 1] - d1[:, 1] * d2[:, 0])


def _spread(mask: np.ndarray, triangles: np.ndarray) -> np.ndarray:
    """``mask`` over the vertices, plus every vertex that shares a triangle
    of ``triangles`` with a vertex in it."""
    out = mask.copy()
    out[triangles[mask[triangles].any(axis=1)].ravel()] = True
    return out


def _thin_sharp_corners(v: np.ndarray, t: np.ndarray, nb: np.ndarray) -> np.ndarray:
    """Copper-edge vertices at a sharp inside corner (a vertex mask).

    Read off the copper edge alone, so the cost is the edge and not the
    mesh. Triangle lists a triangle's vertices anticlockwise, so each side
    with no neighbour is a piece of copper edge with the copper on its
    left. Walking the edge that way, the edge turns left at an outside
    corner and right at an inside one, and the inside angle is 180 degrees
    plus the right turn.
    """
    row, col = np.nonzero(nb < 0)
    if not len(row):
        return np.zeros(len(v), dtype=bool)
    src = t[row, (col + 1) % 3]
    dst = t[row, (col + 2) % 3]
    d = v[dst] - v[src]
    d /= np.maximum(np.hypot(d[:, 0], d[:, 1]), 1e-300)[:, None]
    arriving = np.zeros((len(v), 2))
    leaving = np.zeros((len(v), 2))
    arriving[dst] = d
    leaving[src] = d
    cross = arriving[:, 0] * leaving[:, 1] - arriving[:, 1] * leaving[:, 0]
    dot = arriving[:, 0] * leaving[:, 0] + arriving[:, 1] * leaving[:, 1]
    # A right turn (cross < 0) of at least the sharp angle less 180 degrees.
    return (cross < 0.0) & (dot <= -math.cos(_THIN_SHARP_INSIDE_RAD))


def _spanning_sides(t: np.ndarray, nb: np.ndarray, on_edge: np.ndarray,
                    rows: np.ndarray) -> np.ndarray:
    """Which sides ``(len(rows), 3)`` of the triangles ``rows`` span the
    copper: both ends on the copper edge and copper on both sides of it.
    Such a side crosses the copper from edge to edge in one go. The side
    that only cuts off an outside corner (the third side of a triangle with
    two sides on the edge) spans nothing and is left out.
    """
    tn = nb[rows]
    ends = on_edge[t[rows]]
    corner = (tn < 0).sum(axis=1) == 2
    corner_beside = (nb[np.maximum(tn, 0)] < 0).sum(axis=2) == 2
    return (ends[:, [1, 2, 0]] & ends[:, [2, 0, 1]] & (tn >= 0)
            & ~corner[:, None] & ~corner_beside)


def _thin_triangles(t: np.ndarray, nb: np.ndarray, on_edge: np.ndarray) -> np.ndarray:
    """Triangles in copper at most three triangles wide (a triangle mask).

    Two signs, either of which will do. A side that spans the copper
    (:func:`_spanning_sides`) shows it is one triangle wide there, however
    short the passage: a thermal-relief spoke is one. And copper four or
    more triangles wide has a vertex two rows in from its edge, so a
    triangle is thin when one of its vertices is not within two vertices of
    such a one; that finds copper two and three triangles wide as well, but
    not a passage so short that the wide copper at its ends is that close.

    The second is worked from the edge inwards, so that after two passes
    over the mesh everything is done on the band of triangles beside the
    edge: a vertex has no deeper vertex next to it when every triangle
    round it lies wholly in the band, which is a count of its triangles in
    the band against the count of all its triangles.
    """
    n = len(on_edge)
    ends = on_edge[t]
    band = on_edge.copy()                       # on the edge, or one row in
    band[t[ends.any(axis=1)]] = True
    beside = np.flatnonzero(band[t].all(axis=1))
    around = np.bincount(t.ravel(), minlength=n)
    tb = t[beside]
    # No vertex two rows in next to it; then none within two vertices.
    far = band & (np.bincount(tb.ravel(), minlength=n) == around)
    keep = far[tb].all(axis=1)
    beside, tb = beside[keep], tb[keep]
    far = far & (np.bincount(tb.ravel(), minlength=n) == around)
    thin = np.zeros(len(t), dtype=bool)
    thin[beside[far[tb].any(axis=1)]] = True
    two = np.flatnonzero(ends.sum(axis=1) >= 2)     # could have a spanning side
    thin[two[_spanning_sides(t, nb, on_edge, two).any(axis=1)]] = True
    return thin


def _triangle_regions(nbr: np.ndarray) -> np.ndarray:
    """Group triangles into regions of triangles that share a side.
    ``nbr`` ``(m, 3)`` holds each triangle's neighbours, ``-1`` for none.
    Returns, for each triangle, the lowest triangle index in its region.

    In numpy, because a spawned mesh worker does not load SciPy (its graph
    module alone takes longer to import than this module). Each round hooks
    every region onto its lowest-numbered neighbour and flattens the result,
    which at least halves the number of regions still merging, and only the
    sides between two different regions go on to the next round.
    """
    m = len(nbr)
    a = np.repeat(np.arange(m), 3)
    b = nbr.ravel()
    once = b > a                        # each shared side once; -1 is no neighbour
    a, b = a[once], b[once]
    root = np.arange(m)
    while len(a):
        ra, rb = root[a], root[b]
        apart = ra != rb
        if not apart.any():
            break
        a, b, ra, rb = a[apart], b[apart], ra[apart], rb[apart]
        np.minimum.at(root, np.maximum(ra, rb), np.minimum(ra, rb))
        while True:
            up = root[root]
            if np.array_equal(up, root):
                break
            root = up
    return root


def _thin_live(v: np.ndarray, t: np.ndarray, nb: np.ndarray, thin: np.ndarray,
               seeded: np.ndarray, idx: np.ndarray, width: np.ndarray,
               ) -> np.ndarray:
    """Which of the thin triangles ``idx`` lie in a current path (a mask
    over ``idx``). ``thin`` is the mask of all thin triangles, ``seeded``
    the mask of seed-point vertices, ``width`` the copper width at each of
    ``idx``.

    Thin triangles that touch form a thin region. Current passes through
    one when:

    * it joins two wide areas (a neck, the tracks of a hatch between two
      solid areas): the wide copper at its ends is not joined up within
      ``_THIN_BYPASS_REACH`` triangles of it;
    * it joins a wide area to a terminal inside it (a track off a pour to a
      pin; the seed points a connection adds mark the terminal);
    * it touches no wide copper: it is the whole piece;
    * it is extensive, a hatched area inside a solid border, say, and so
      copper in its own right however the wide copper round it is joined.

    What is left is a stub that leads nowhere, which carries nothing, or a
    short web with the same wide copper at both ends, which is in parallel
    with that copper. Looked at near the thin region only, so the cost
    follows the thin copper and not the size of the pour; and so a bridge
    whose way round is long counts as a path, which it is.
    """
    n = len(t)
    members = np.flatnonzero(thin)
    local = np.full(n, -1, dtype=np.int64)
    local[members] = np.arange(len(members))
    nb_thin = nb[members]
    region = _triangle_regions(np.where(nb_thin >= 0, local[np.maximum(nb_thin, 0)], -1))
    mine = region[local[idx]]                    # the region of each of idx
    asked = np.zeros(len(members), dtype=bool)
    asked[mine] = True
    asked = asked[region]                        # thin triangles in a region asked about

    # The wide triangles those regions touch, and the wide copper near them.
    side_thin = np.repeat(np.flatnonzero(asked), 3)
    side_wide = nb_thin[asked].ravel()
    contact = side_wide >= 0
    contact[contact] = ~thin[side_wide[contact]]
    side_thin, side_wide = side_thin[contact], side_wide[contact]
    seen = np.zeros(n, dtype=bool)
    front = np.unique(side_wide)
    seen[front] = True
    for _ in range(_THIN_BYPASS_REACH):
        if not len(front):
            break
        nxt = nb[front].ravel()
        nxt = nxt[nxt >= 0]
        front = np.unique(nxt[~thin[nxt] & ~seen[nxt]])
        seen[front] = True
    near = np.flatnonzero(seen)
    local_wide = np.full(n, -1, dtype=np.int64)
    local_wide[near] = np.arange(len(near))
    nb_wide = nb[near]
    wide_region = _triangle_regions(
        np.where(nb_wide >= 0, local_wide[np.maximum(nb_wide, 0)], -1))
    count = len(members)
    pairs = np.unique(region[side_thin] * max(len(near), 1)
                      + wide_region[local_wide[side_wide]])
    wide_beside = np.bincount(pairs // max(len(near), 1), minlength=count)

    has_terminal = np.zeros(count, dtype=bool)
    has_terminal[region[seeded[t[members]].any(axis=1)]] = True
    region_area = np.bincount(region, _triangle_areas(v, t[members]), count)
    mean_width = (np.bincount(mine, width, count)
                  / np.maximum(np.bincount(mine, minlength=count), 1))
    extensive = region_area >= _THIN_EXTENSIVE * mean_width * mean_width
    live = ((wide_beside >= 2) | (has_terminal & (wide_beside >= 1))
            | (wide_beside == 0) | extensive)
    return live[mine]


def _thin_width_at(v: np.ndarray, t: np.ndarray, nb: np.ndarray,
                   tri: np.ndarray, pts: np.ndarray) -> np.ndarray:
    """Width of the copper through each point ``pts[k]``, or ``inf`` where
    it has none: the distance to the nearest piece of copper edge plus the
    distance to the nearest piece that faces it from the other side.

    Looks at the edge pieces of triangle ``tri[k]`` and of those up to two
    triangles away; in thin copper both edges are that close. Without the
    second, facing piece a point is merely near one edge (a sliver triangle
    beside the arc of a clearance), which says nothing about width.
    """
    out = np.full(len(tri), np.inf)
    for start in range(0, len(tri), _THIN_CHUNK):
        part = tri[start:start + _THIN_CHUNK]
        m = len(part)
        ring1 = nb[part]
        ring2 = np.where(ring1[:, :, None] >= 0,
                         nb[np.maximum(ring1, 0)], -1).reshape(m, 9)
        cand = np.concatenate([part[:, None], ring1, ring2], axis=1)  # (m, 13)
        ct = np.maximum(cand, 0)
        on_boundary = ((cand >= 0)[:, :, None] & (nb[ct] < 0)).reshape(m, 39)
        # Only a few of the 39 sides are on the copper edge: bring those to
        # the front of each row and drop the columns no row uses.
        keep = int(on_boundary.sum(axis=1).max())
        if keep == 0:
            continue
        order = np.argsort(~on_boundary, axis=1, kind="stable")[:, :keep]
        on_boundary = np.take_along_axis(on_boundary, order, axis=1)
        tv = t[ct]
        # Triangle's convention: side i of a triangle is opposite its vertex i.
        ia = np.take_along_axis(tv[:, :, [1, 2, 0]].reshape(m, 39), order, axis=1)
        ib = np.take_along_axis(tv[:, :, [2, 0, 1]].reshape(m, 39), order, axis=1)
        a, b = v[ia], v[ib]                                           # (m, keep, 2)
        c = pts[start:start + m, None, :]
        ab = b - a
        along = np.clip(((c - a) * ab).sum(axis=2)
                        / np.maximum((ab * ab).sum(axis=2), 1e-300), 0.0, 1.0)
        foot = a + along[..., None] * ab - c
        dist = np.where(on_boundary, np.hypot(foot[..., 0], foot[..., 1]), np.inf)
        rows = np.arange(m)
        first = dist.argmin(axis=1)
        nearest = dist[rows, first]
        toward = foot[rows, first] / np.maximum(nearest, 1e-300)[:, None]
        cos = (foot * toward[:, None, :]).sum(axis=2) / np.maximum(dist, 1e-300)
        facing = np.where(cos <= _THIN_FACING_COS, dist, np.inf).min(axis=1)
        out[start:start + m] = nearest + facing
    return out


def _thin_widths(v: np.ndarray, t: np.ndarray, nb: np.ndarray,
                 on_edge: np.ndarray, idx: np.ndarray) -> np.ndarray:
    """Width of the copper at each thin triangle in ``idx`` (``inf`` where
    the triangle shows none).

    Read where the triangle crosses the copper (:func:`_thin_width_at`): at
    the middle of each side that spans it (:func:`_spanning_sides`) and at
    each vertex that is off the edge. The smallest of those.
    """
    tt = t[idx]
    p = v[tt]
    spans = _spanning_sides(t, nb, on_edge, idx)
    width = np.full(len(idx), np.inf)
    for use, pts in ((spans, 0.5 * (p[:, [1, 2, 0]] + p[:, [2, 0, 1]])),
                     (~on_edge[tt], p)):
        row, col = np.nonzero(use)
        if len(row):
            np.minimum.at(width, row,
                          _thin_width_at(v, t, nb, idx[row], pts[row, col]))
    return width


def _thin_copper_caps(v: np.ndarray, t: np.ndarray, nb: np.ndarray,
                      on_edge: np.ndarray, seeded: np.ndarray,
                      factor: float, min_size: float, max_triangles: int,
                      ) -> tuple[np.ndarray, float] | None:
    """The area cap of each triangle for the refining pass (``-1`` leaves a
    triangle alone) and how far the caps were relaxed to stay in budget, or
    ``None`` when the mesh needs no refining."""
    sharp = _thin_sharp_corners(v, t, nb)
    if not sharp.any():
        return None
    thin_mask = _thin_triangles(t, nb, on_edge)
    thin = np.flatnonzero(thin_mask)
    if not len(thin):
        return None
    thin_t = t[thin]
    near = sharp
    for _ in range(_THIN_REACH):
        near = _spread(near, thin_t)
    idx = thin[near[thin_t].any(axis=1)]
    if not len(idx):
        return None
    width = _thin_widths(v, t, nb, on_edge, idx)
    # A triangle that shows no width of its own (the corner triangle at the
    # end of a track, a triangle where tracks cross) takes the narrowest
    # beside it, so a crossing is meshed as finely as the tracks meeting there.
    local = np.full(len(t), -1, dtype=np.int64)
    local[idx] = np.arange(len(idx))
    beside = np.where(nb[idx] >= 0, local[np.maximum(nb[idx], 0)], -1)
    width = np.minimum(width, np.where(
        beside >= 0, width[np.maximum(beside, 0)], np.inf).min(axis=1))
    known = np.isfinite(width)
    idx, width = idx[known], width[known]
    if not len(idx):
        return None
    unit = math.sqrt(3.0) / 4.0
    size = np.maximum(width / factor, min_size)
    cap = unit * size * size
    area = _triangle_areas(v, t[idx])
    relaxed = 1.0
    need = cap < _THIN_SLACK * area
    if not need.any():
        return None
    # Of the triangles that would be refined, keep those in a current path.
    need[need] = _thin_live(v, t, nb, thin_mask, seeded, idx[need], width[need])
    added = float((area[need] / (_THIN_FILL * cap[need])).sum())
    if added < _THIN_WORTH:
        return None
    if added > max_triangles:
        # Too many: enlarge every cap alike, so the copper is still meshed
        # evenly, only fewer triangles wide.
        relaxed = math.sqrt(added / max_triangles)
        cap = cap * (relaxed * relaxed)
        need &= cap < _THIN_SLACK * area
    if not need.any():
        return None
    caps = np.full(len(t), -1.0)
    caps[idx[need]] = cap[need]
    return caps, relaxed


def _refine_patch(v: np.ndarray, t: np.ndarray, nb: np.ndarray,
                  caps: np.ndarray, q: str,
                  ) -> tuple[np.ndarray, np.ndarray] | None:
    """Refine the capped triangles by handing Triangle only those and a
    margin of ``_THIN_PATCH_MARGIN`` triangles round them, and put the
    result back into the mesh. A neck off a 300 000 triangle plane then
    costs what the neck costs, not a second pass over the plane.

    The sides the patch shares with the rest of the mesh are given to
    Triangle as segments, like the copper edge, and must come back whole:
    the margin is there so that the grading from fine to coarse fits
    inside it. Returns ``None``, for the caller to refine the whole mesh
    instead, when the patch would be most of the mesh or when Triangle had
    to split one of those sides.
    """
    inside = caps > 0
    front = np.flatnonzero(inside)
    for _ in range(_THIN_PATCH_MARGIN):
        beside = nb[front].ravel()
        beside = beside[beside >= 0]
        front = np.unique(beside[~inside[beside]])
        inside[front] = True
    patch = np.flatnonzero(inside)
    if 2 * len(patch) > len(t):
        return None
    used = np.unique(t[patch])
    local = np.full(len(v), -1, dtype=np.int64)
    local[used] = np.arange(len(used))
    pt = local[t[patch]].astype(np.int32)
    pn = nb[patch]
    # Triangle's convention: side i of a triangle is opposite its vertex i.
    a, b = pt[:, [1, 2, 0]], pt[:, [2, 0, 1]]
    edge = pn < 0
    shared = (pn >= 0) & ~inside[np.maximum(pn, 0)]
    segments = np.concatenate([np.stack([a[edge], b[edge]], axis=1),
                               np.stack([a[shared], b[shared]], axis=1)])
    out = _triangle.triangulate({
        "vertices": v[used], "triangles": pt, "segments": segments,
        "triangle_max_area": np.ascontiguousarray(caps[patch]),
    }, f"rp{q}aQ")
    out_v, out_t = out.get("vertices"), out.get("triangles")
    n = len(used)
    if out_v is None or out_t is None or not np.array_equal(out_v[:n], v[used]):
        return None
    # Every shared side must still be a side of a triangle of the patch.
    sa, sb = a[shared].astype(np.int64), b[shared].astype(np.int64)
    ea = out_t[:, [1, 2, 0]].ravel().astype(np.int64)
    eb = out_t[:, [2, 0, 1]].ravel().astype(np.int64)
    old = (ea < n) & (eb < n)
    kept = np.isin(np.minimum(sa, sb) * n + np.maximum(sa, sb),
                   np.minimum(ea[old], eb[old]) * n + np.maximum(ea[old], eb[old]))
    if not kept.all():
        return None
    index = np.concatenate([used, len(v) + np.arange(len(out_v) - n)])
    rest = np.ones(len(t), dtype=bool)
    rest[patch] = False
    return (np.concatenate([v, out_v[n:]]),
            np.concatenate([t[rest], index[out_t].astype(t.dtype)]))


def _refine_thin_copper(tri: dict, thin: tuple, n_input: int,
                        ) -> tuple[np.ndarray, np.ndarray, float]:
    """Refine thin copper beside sharp inside corners in a Triangle mesh.

    ``tri`` is Triangle's output, made with the ``n`` switch. ``thin`` is
    :meth:`Mesher.Config.thin_copper`. ``n_input`` is how many vertices the
    piece was first given to Triangle with: those of them off the copper
    edge are the seed points of its connections, which tell a track leading
    to a pin from a stub. Returns ``(vertices, triangles,
    relaxed)``: the mesh, refined with one more Triangle pass when it needed
    it and otherwise the one given, and the factor by which the wanted
    triangle size was enlarged to keep within the triangle budget (1.0 when
    it was not).

    If the refining pass fails, the mesh given is returned with a logged
    warning: a coarser mesh, not a failed solve.
    """
    minimum_angle, factor, min_size, max_triangles = thin
    v, t = tri["vertices"], tri["triangles"]
    nb, segs, marks = tri.get("neighbors"), tri.get("segments"), tri.get("vertex_markers")
    if nb is None or segs is None or marks is None or not len(t) or not len(segs):
        return v, t, 1.0
    on_edge = marks.ravel() != 0
    seeded = ~on_edge
    seeded[n_input:] = False
    plan = _thin_copper_caps(v, t, nb, on_edge, seeded,
                             factor, min_size, max_triangles)
    if plan is None:
        return v, t, 1.0
    caps, relaxed = plan
    q = f"q{minimum_angle:g}" if minimum_angle > 0 else ""
    if 20 * int((caps > 0).sum()) < len(t):
        try:
            patched = _refine_patch(v, t, nb, caps, q)
        except Exception:
            patched = None                  # refine the whole mesh instead
        if patched is not None:
            return patched[0], patched[1], relaxed
    try:
        out = _triangle.triangulate({
            "vertices": v, "triangles": t, "segments": segs,
            "triangle_max_area": caps,
        }, f"rp{q}aQ")
    except Exception as e:
        log.warning("Refining thin copper failed (%s); keeping the coarser "
                    "mesh for this copper piece.", e)
        return v, t, 1.0
    out_v, out_t = out.get("vertices"), out.get("triangles")
    if out_v is None or out_t is None or not len(out_t):
        return v, t, 1.0
    return out_v, out_t, relaxed


# Above this many boundary vertices, an unindexed ``shapely.distance`` (roughly
# O(vertices) per centroid) costs more than building a one-off STRtree over the
# boundary segments and querying nearest; below it the tree-build overhead isn't
# worth it. The two paths give bit-identical distances.
_ADAPTIVE_DIST_INDEX_MIN_BOUNDARY_PTS = 2000


def _boundary_distance(boundary, centroids: np.ndarray) -> np.ndarray:
    """Distance from each centroid to the polygon boundary.

    For large boundaries, index the boundary *segments* in an STRtree and take
    the nearest-segment distance - O(M log S) rather than the unindexed
    ``shapely.distance``'s O(M·S), which on a big GND pour (tens of thousands of
    boundary vertices × thousands of pass-1 triangles) is the dominant cost of
    adaptive meshing (measured ~5× at 50 k boundary vertices). Bit-identical to
    ``shapely.distance``: the nearest segment's distance *is* the boundary
    distance. Small boundaries take the direct path (tree build not worth it)."""
    cpts = shapely.points(centroids[:, 0], centroids[:, 1])
    if shapely.get_num_coordinates(boundary) < _ADAPTIVE_DIST_INDEX_MIN_BOUNDARY_PTS:
        return np.asarray(shapely.distance(boundary, cpts), dtype=np.float64)

    lines = (list(boundary.geoms)
             if boundary.geom_type.startswith("Multi") else [boundary])
    seg_arrays = []
    for line in lines:
        c = shapely.get_coordinates(line)
        if len(c) < 2:
            continue
        seg_arrays.append(shapely.linestrings(np.stack([c[:-1], c[1:]], axis=1)))
    if not seg_arrays:
        return np.asarray(shapely.distance(boundary, cpts), dtype=np.float64)

    tree = shapely.strtree.STRtree(np.concatenate(seg_arrays))
    res, dists = tree.query_nearest(
        cpts, return_distance=True, all_matches=False)
    # np.full(inf), not np.empty: query_nearest should return one hit per input
    # point, but if it ever drops one (a degenerate/NaN centroid) that entry is
    # never assigned. Seeding with inf leaves an unmatched point graded as "far"
    # (coarse) rather than reading uninitialised memory that could mis-grade the
    # adaptive mesh either way.
    out = np.full(centroids.shape[0], np.inf, dtype=np.float64)
    out[res[0]] = dists
    return out


def _triangulate_adaptive(
    poly: shapely.geometry.Polygon,
    seed_xy: np.ndarray | None,
    adaptive: tuple,
) -> tuple[np.ndarray, np.ndarray]:
    """Variable-density triangulation: :func:`_triangulate_graded` without
    the thin-copper pass. Returns ``(vertices, triangles)``."""
    return _triangulate_graded(poly, seed_xy, adaptive, None)[:2]


def _triangulate_graded(
    poly: shapely.geometry.Polygon,
    seed_xy: np.ndarray | None,
    adaptive: tuple,
    thin: tuple | None,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Variable-density triangulation - fine near features, coarse in the
    interior of large copper.

    Two Triangle passes. Pass 1 builds a uniform *coarse* mesh (refinement
    can only subdivide, so the first pass must be at the coarsest size).
    Pass 2 refines it with a per-triangle area cap that grades from the
    fine size - within ``min_dist`` of a feature - to the coarse size,
    beyond ``max_dist``; a "feature" is a seed point (directive pin / via
    touchdown) or the copper boundary. PDN potential fields concentrate at
    terminals and geometric features and are near-flat in plane interiors,
    so this keeps full resolution where it matters and far fewer unknowns
    where it doesn't - as accurate as the uniform mesh, far smaller.

    ``adaptive`` = ``(minimum_angle, maximum_size, factor, min_mult,
    max_mult)``. The fine size is the width-aware per-polygon value; the
    coarse size is ``fine * factor``.

    ``min_mult`` / ``max_mult`` are the ends of the grading ramp expressed
    as **multiples of the local fine size**, not absolute mm: the fine size
    is per-polygon, so a fixed-mm ramp is many elements wide on a finely
    meshed board and narrower than a single element on a coarse one. The
    effective distances are therefore ``fine_size * min_mult`` and
    ``fine_size * max_mult``, which keeps the graded band a constant number
    of elements wide at every ``maximum_size``.
    """
    minimum_angle, maximum_size, factor, min_mult, max_mult = adaptive
    fine_size = Mesher.polygon_adaptive_max_size(poly, maximum_size)
    if not (fine_size > 0):
        fine_size = maximum_size if maximum_size > 0 else 0.6
    coarse_size = fine_size * max(factor, 1.0)
    min_dist = fine_size * max(min_mult, 0.0)
    max_dist = fine_size * max(max_mult, 0.0)
    _AREA = math.sqrt(3.0) / 4.0          # equilateral-triangle area / size²
    q = f"q{minimum_angle:g}" if minimum_angle > 0 else ""

    verts, segs, holes = _prepare_polygon_for_triangle_arrays(poly, seed_xy)
    p1_in: dict = {"vertices": verts, "segments": segs}
    if holes.shape[0] > 0:
        p1_in["holes"] = holes
    try:
        p1 = _triangle.triangulate(
            p1_in, f"p{q}{_area_switch(_AREA * coarse_size * coarse_size)}Q")
    except Exception as e:
        raise MeshingException(f"adaptive mesh pass 1 failed: {e}") from e
    p1_v, p1_t = p1.get("vertices"), p1.get("triangles")
    if p1_v is None or p1_t is None or len(p1_t) == 0:
        return (p1_v if p1_v is not None else np.empty((0, 2), np.float64),
                p1_t if p1_t is not None else np.empty((0, 3), np.int64), 1.0)

    # Per-triangle target area from a *conservative* distance to the nearest
    # feature: min over the triangle's vertices, minus the circumradius,
    # clamped at 0. Grading by the centroid distance alone let a coarse
    # pass-1 triangle CONTAINING a feature (a seed / boundary sliver well
    # inside it) stay coarse whenever its centroid was beyond ``max_dist``;
    # the circumradius bounds how far any interior point can be from the
    # nearest vertex, so ``min_vertex_dist − circumradius`` lower-bounds the
    # true feature distance anywhere in the triangle.
    vdist = _boundary_distance(poly.boundary, p1_v)
    if seed_xy is not None and len(seed_xy) > 0:
        import scipy.spatial

        kd = scipy.spatial.cKDTree(
            np.ascontiguousarray(seed_xy, dtype=np.float64).reshape(-1, 2))
        vdist = np.minimum(vdist, kd.query(p1_v)[0])
    tri_pts = p1_v[p1_t]
    ea = np.linalg.norm(tri_pts[:, 1] - tri_pts[:, 2], axis=1)
    eb = np.linalg.norm(tri_pts[:, 2] - tri_pts[:, 0], axis=1)
    ec = np.linalg.norm(tri_pts[:, 0] - tri_pts[:, 1], axis=1)
    d1 = tri_pts[:, 1] - tri_pts[:, 0]
    d2 = tri_pts[:, 2] - tri_pts[:, 0]
    # 2 × triangle area (z of the 2-D cross product; np.cross on 2-D vectors
    # is deprecated in numpy 2.x).
    tri_area2 = np.abs(d1[:, 0] * d2[:, 1] - d1[:, 1] * d2[:, 0])
    # Circumradius R = abc / (4A); degenerate triangles (A ≈ 0) get dist 0
    # → refined at the fine size, the safe direction.
    circumradius = np.divide(
        ea * eb * ec, 2.0 * tri_area2,
        out=np.full(len(p1_t), np.inf), where=tri_area2 > 0.0,
    )
    dist = np.maximum(vdist[p1_t].min(axis=1) - circumradius, 0.0)
    frac = np.clip((dist - min_dist) / max(max_dist - min_dist, 1e-9), 0.0, 1.0)
    size = fine_size + frac * (coarse_size - fine_size)
    target_area = _AREA * size * size

    # Pass 2 - refine the coarse mesh down to the graded per-triangle caps.
    p2_in: dict = {
        "vertices": p1_v,
        "triangles": p1_t,
        "triangle_max_area": np.ascontiguousarray(target_area, dtype=np.float64),
    }
    p1_segs = p1.get("segments")
    if p1_segs is not None and len(p1_segs):
        p2_in["segments"] = p1_segs
    try:
        p2 = _triangle.triangulate(
            p2_in, f"rp{q}aQn" if thin is not None else f"rp{q}aQ")
    except Exception as e:
        raise MeshingException(
            f"adaptive mesh pass 2 (refine) failed: {e}") from e
    out_v, out_t = p2.get("vertices"), p2.get("triangles")
    if out_v is None or out_t is None:
        raise MeshingException("adaptive mesh refine returned no triangles")
    if thin is not None:
        # Near the copper edge the graded mesh is at the fine size, so thin
        # copper is as coarse here as in the uniform mesh.
        return _refine_thin_copper(p2, thin, len(verts))
    return out_v, out_t, 1.0


def variable_density_saving(
    poly: shapely.geometry.Polygon,
    seed_xy: np.ndarray | None,
    adaptive: tuple,
    samples: int = 4000,
) -> float:
    """Triangles the variable-density mesher is predicted to save on ``poly``
    against a uniform mesh at the fine size.

    The grading law of :func:`_triangulate_adaptive` is evaluated on a
    regular lattice of points inside the polygon: each point stands for the
    same area, and that area holds ``1 / target_area`` triangles at the size
    its distance to the nearest feature (copper boundary or seed) allows. A
    pour whose interior is all within a few elements of an edge, a pad or a
    via therefore predicts no saving, however large it is.
    """
    _angle, maximum_size, factor, min_mult, max_mult = adaptive
    area = float(poly.area)
    if not (area > 0.0 and factor > 1.0):
        return 0.0
    fine = Mesher.polygon_adaptive_max_size(poly, maximum_size)
    if not (fine > 0):
        fine = maximum_size if maximum_size > 0 else 0.6
    coarse = fine * factor
    min_dist, max_dist = fine * max(min_mult, 0.0), fine * max(max_mult, 0.0)
    unit = math.sqrt(3.0) / 4.0
    uniform = area / (unit * fine * fine)

    minx, miny, maxx, maxy = poly.bounds
    box_area = max((maxx - minx) * (maxy - miny), 1e-12)
    # Aim for ``samples`` lattice points inside the copper, not the box.
    step = math.sqrt(box_area / max(samples * box_area / area, 1.0))
    step = max(step, 1e-6)
    xs = np.arange(minx + 0.5 * step, maxx, step)
    ys = np.arange(miny + 0.5 * step, maxy, step)
    if xs.size == 0 or ys.size == 0 or xs.size * ys.size > 64 * samples:
        return 0.0
    gx, gy = np.meshgrid(xs, ys)
    shapely.prepare(poly)
    inside = shapely.contains_xy(poly, gx, gy)
    pts = np.column_stack((gx[inside], gy[inside]))
    if len(pts) == 0:
        return 0.0
    dist = _boundary_distance(poly.boundary, pts)
    if seed_xy is not None and len(seed_xy) > 0:
        import scipy.spatial

        kd = scipy.spatial.cKDTree(
            np.ascontiguousarray(seed_xy, dtype=np.float64).reshape(-1, 2))
        dist = np.minimum(dist, kd.query(pts)[0])
    frac = np.clip((dist - min_dist) / max(max_dist - min_dist, 1e-9), 0.0, 1.0)
    size = fine + frac * (coarse - fine)
    graded = area * float(np.mean(1.0 / (unit * size * size)))
    return max(uniform - graded, 0.0)


def warm_mesh_worker() -> None:
    """Import this module and its native dependencies in a spawned worker."""


def triangulate_piece(
    poly: shapely.geometry.Polygon,
    seed_xy: np.ndarray | None,
    switches: str,
    adaptive: tuple | None = None,
    thin: tuple | None = None,
) -> tuple[np.ndarray, np.ndarray, float]:
    """Mesh one copper piece as the solver does: the variable-density
    two-pass mesher when ``adaptive`` is given and otherwise one uniform
    pass from ``switches``, then the thin-copper pass when ``thin``
    (:meth:`Mesher.Config.thin_copper`) is given.

    Returns ``(vertices, triangles, relaxed)``. ``relaxed`` is 1.0 unless
    thin copper was meshed coarser than asked to keep within the triangle
    budget; see :func:`_refine_thin_copper`.
    """
    if adaptive is not None:
        return _triangulate_graded(poly, seed_xy, adaptive, thin)
    vertices, segments, holes = _prepare_polygon_for_triangle_arrays(
        poly, seed_xy,
    )
    return _triangulate_uniform(vertices, segments, holes, switches, thin)


def triangulate_batch(
    jobs: list[tuple],
    adaptive: tuple | None = None,
    thin: tuple | None = None,
) -> list[tuple]:
    """Process a few small pieces per IPC call, retaining failure locations.

    Each job is ``(index, polygon WKB, seeds, switches)``, with an optional
    fifth entry: ``False`` meshes that piece uniformly even when ``adaptive``
    is given. ``thin`` applies to every job. Each output is what
    :func:`triangulate_worker` returns."""
    outputs = []
    for index, poly, seeds, switches, *graded in jobs:
        graded_arg = adaptive if not graded or graded[0] else None
        try:
            outputs.append(
                triangulate_worker(poly, seeds, switches, graded_arg)
                if thin is None else
                triangulate_worker(poly, seeds, switches, graded_arg, thin))
        except MeshingException as exc:
            exc.piece_index = index
            raise
    return outputs


def triangulate_worker(
    poly_wkb: bytes,
    seed_xy: np.ndarray | None,
    switches: str,
    adaptive: tuple | None = None,
    thin: tuple | None = None,
) -> tuple:
    """ProcessPoolExecutor worker entry point.

    Must be top-level (not a method, not a closure) so the spawn-mode
    pool can pickle the function reference. Receives polygon + seeds in
    cheap-to-pickle forms (WKB bytes + numpy array), runs Triangle, and
    returns raw numpy arrays. The parent process rebuilds the
    :class:`Mesh` stubs from these arrays - pickling the full Mesh would
    drag tens of thousands of Vertex / Face Python objects back across
    the boundary and erase the parallelism win.

    Meshes the piece as :func:`triangulate_piece` does and returns
    ``(vertices, triangles)``. In the one case the caller has to hear about,
    thin copper meshed coarser than asked to keep within the triangle
    budget, it returns ``(vertices, triangles, relaxed)`` instead.
    """
    poly = shapely.wkb.loads(poly_wkb)
    vertices, triangles, relaxed = triangulate_piece(
        poly, seed_xy, switches, adaptive, thin)
    if relaxed > 1.0:
        return vertices, triangles, relaxed
    return vertices, triangles


# shapely.wkb isn't pulled in by ``import shapely.geometry`` - touch it
# at module load so the lazy import doesn't fire inside every worker
# (which would defeat much of the spawn-once amortisation).
import shapely.wkb  # noqa: E402

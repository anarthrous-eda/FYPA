// Optional Clipper2 bridge for FYPA. The engine comes from the same
// source distribution as the supported pyclipr wheel. Coordinates are
// still grouped and validated by the existing Shapely path.
#define PY_SSIZE_T_CLEAN
#define NPY_NO_DEPRECATED_API NPY_1_7_API_VERSION
#include <Python.h>
#include <numpy/arrayobject.h>
#include <clipper2/clipper.engine.h>
#include <cmath>
#include <cstring>
#include <vector>

namespace {
using namespace Clipper2Lib;
using I = npy_intp;
using Indices = std::vector<I>;
constexpr I kMaxPoints = 1 << 23;
constexpr I kMaxBuckets = 1 << 17;

// pyclipr's addPaths adds one closed path at a time.
struct Engine : Clipper64 {
    void append(const Path64& p) { AddPath(p, PathType::Subject, false); }
};

// Keep ring and polygon boundaries to let Shapely close the rings.
struct Contours {
    std::vector<double> xy;
    Indices rings;
    Indices polys;

    bool ring(const Path64& p, double inv) {
        if (p.size() > kMaxPoints - xy.size()/2) return false;
        for (const auto& pt : p) {
            xy.push_back(pt.x * inv);
            xy.push_back(pt.y * inv);
        }
        rings.push_back(static_cast<I>(xy.size()/2));
        return true;
    }

    bool collect(const PolyPath64& node, double inv, unsigned depth=0) {
        if (depth > 256) return false;
        for (const auto& child : node) {
            if (!child->IsHole() && child->Polygon().size() >= 3) {
                if (!ring(child->Polygon(), inv)) return false;
                for (const auto& hole : *child) {
                    if (hole->IsHole() && hole->Polygon().size() >= 3 &&
                        !ring(hole->Polygon(), inv)) return false;
                }
                polys.push_back(static_cast<I>(rings.size()));
            }
            if (!collect(*child, inv, depth+1)) return false;
        }
        return true;
    }
};

bool read_indices(PyObject* buffer, Indices& v, I max_size) {
    if (!PyArray_CheckExact(buffer)) return false;
    auto* a = reinterpret_cast<PyArrayObject*>(buffer);
    if (PyArray_NDIM(a) != 1 || !PyArray_ISCARRAY_RO(a) || !PyArray_ISNOTSWAPPED(a)
        || PyArray_SIZE(a) > max_size || PyArray_DESCR(a)->kind != 'i' || PyArray_ITEMSIZE(a) != sizeof(I)) return false;
    v.resize(PyArray_SIZE(a));
    if (!v.empty()) std::memcpy(v.data(), PyArray_DATA(a), v.size()*sizeof(I));
    return true;
}

// A negative ring end asks for reversed traversal, including the closure.
// Validate each offset *before* using it. Only the XY block is borrowed.
bool execute(const double* xy, I points, const Indices& rings, const Indices& buckets,
             double scale, std::vector<Contours>& results) {
    const double inv = 1.0 / scale;
    I begin = 0, path = 0;
    size_t remaining = kMaxPoints;
    Path64 p;
    for (size_t i = 0; i < buckets.size(); ++i) {
        const I stop = buckets[i];
        if (stop < path || stop > static_cast<I>(rings.size())) return false;
        if (stop == path) continue;
        Engine engine;
        for (; path < stop; ++path) {
            const I turn = rings[path];
            if (turn < -points || turn > points) return false;
            const I end = turn < 0 ? -turn : turn;
            if (end - begin < 3) return false;
            p.clear();
            p.reserve(end-begin);
            for (I k = begin; k < end; ++k) {
                const I j = turn < 0 ? (end-1)-(k-begin) : k;
                const double x = xy[2*j] * scale, y = xy[2*j+1] * scale;
                if (!(std::abs(x) < 1.e14 && std::abs(y) < 1.e14)) return false;
                p.emplace_back(x, y);
            }
            engine.append(p);
            begin = end;
        }
        PolyTree64 out;
        if (!engine.Execute(ClipType::Union, FillRule::NonZero, out) || engine.ErrorCode()
            || !results[i].collect(out, inv)) return false;
        if (results[i].xy.size()/2 > remaining) return false;
        remaining -= results[i].xy.size()/2;
    }
    return path == static_cast<I>(rings.size()) && begin == points;
}

PyObject* expand(const std::vector<Contours>& results, const Indices& source) {
    // A shared input may appear on many layers. Bound the expanded
    // coordinate buffer before any allocations or pointer arithmetic.
    I nxy=0, nr=0, np=0;
    for (I i : source) {
        if (i < 0 || i >= static_cast<I>(results.size())) Py_RETURN_NOTIMPLEMENTED;
        const auto& chunk = results[i];
        if (chunk.xy.size()/2 > static_cast<size_t>(kMaxPoints-nxy)) Py_RETURN_NOTIMPLEMENTED;
        nxy += static_cast<I>(chunk.xy.size()/2);
        nr += static_cast<I>(chunk.rings.size());
        np += static_cast<I>(chunk.polys.size());
    }
    if (!np) Py_RETURN_NONE;
    I dims[2] = {nxy, 2};
    ++nr;
    ++np;
    auto* pts = reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(2, dims, NPY_DOUBLE));
    auto* ring = reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(1, &nr, NPY_INTP));
    auto* poly = reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(1, &np, NPY_INTP));
    --np;
    auto* bucket = reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(1, &np, NPY_INTP));
    if (!pts || !ring || !poly || !bucket) {
        Py_XDECREF(pts);
        Py_XDECREF(ring);
        Py_XDECREF(poly);
        Py_XDECREF(bucket);
        return nullptr;
    }
    auto* xy = static_cast<double*>(PyArray_DATA(pts));
    auto* r = static_cast<I*>(PyArray_DATA(ring));
    auto* p = static_cast<I*>(PyArray_DATA(poly));
    auto* owner = static_cast<I*>(PyArray_DATA(bucket));
    *r++ = *p++ = 0;
    I base=0, first=0;
    for (size_t i = 0; i < source.size(); ++i) {
        const auto& chunk = results[source[i]];
        if (chunk.xy.empty()) continue;
        std::memcpy(xy, chunk.xy.data(), chunk.xy.size()*sizeof(double));
        xy += chunk.xy.size();
        for (I x : chunk.rings) *r++ = x + base;
        for (I x : chunk.polys) {
            *p++ = x + first;
            *owner++ = static_cast<I>(i);
        }
        base += static_cast<I>(chunk.xy.size()/2);
        first += static_cast<I>(chunk.rings.size());
    }
    return Py_BuildValue("NNNN", pts, ring, poly, bucket);
}

PyObject* fuse(PyObject*, PyObject* args) {
    PyArrayObject* a;
    PyObject *turns, *ends, *ids;
    double scale;
    if (!PyArg_ParseTuple(args, "O!OOOd", &PyArray_Type, &a, &turns, &ends, &ids, &scale))
        return nullptr;
    if (!PyArray_CheckExact(a) || PyArray_NDIM(a) != 2 || PyArray_DIM(a,1) != 2 ||
        PyArray_TYPE(a) != NPY_DOUBLE || !PyArray_ISCARRAY_RO(a) ||
        !PyArray_ISNOTSWAPPED(a) || !(scale >= 1 && scale <= 1.e9)) Py_RETURN_NOTIMPLEMENTED;
    const I count = PyArray_DIM(a,0);
    if (count > kMaxPoints) Py_RETURN_NOTIMPLEMENTED;
    const auto* xy = static_cast<const double*>(PyArray_DATA(a));
    // Copy index arrays before releasing the GIL. The caller owns a
    // private, contiguous XY buffer that remains alive for this call.
    try {
        Indices rings, buckets, source;
        if (!read_indices(turns, rings, count/3) ||
            !read_indices(ends, buckets, kMaxBuckets) ||
            !read_indices(ids, source, kMaxBuckets)) Py_RETURN_NOTIMPLEMENTED;
        std::vector<Contours> results(buckets.size());
        bool ok;
        Py_BEGIN_ALLOW_THREADS
        try {
            ok = execute(xy, count, rings, buckets, scale, results);
        } catch (...) {
            ok = false;
        }
        Py_END_ALLOW_THREADS
        if (!ok) Py_RETURN_NOTIMPLEMENTED;
        return expand(results, source);
    } catch (...) {
        Py_RETURN_NOTIMPLEMENTED;
    }
}
PyMethodDef methods[] = {
    {"fuse", fuse, METH_VARARGS, "Union complete consecutive batches of 2D copper."},
    {nullptr, nullptr, 0, nullptr}
};
PyModuleDef module = {PyModuleDef_HEAD_INIT, "_clipper_native", nullptr, -1, methods};
}
PyMODINIT_FUNC PyInit__clipper_native() {
    import_array();
    return PyModule_Create(&module);
}

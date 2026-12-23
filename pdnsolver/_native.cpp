// Optional double-precision kernels for solver.py. Keep each expression in
// the same order as the NumPy version. Build with FP contraction disabled.
#define PY_SSIZE_T_CLEAN
#define NPY_NO_DEPRECATED_API NPY_1_7_API_VERSION
#include <Python.h>
#include <numpy/arrayobject.h>
#include <math.h>
#include <stdint.h>
#include <string.h>

namespace {

using Size = npy_intp;

inline double half_cot(double ax, double ay, double bx, double by, double limit) {
    const double cross = ax * by - ay * bx;
    if (cross == 0.0) return 0.0;
    const double weight = (ax * bx + ay * by) / (cross < 0.0 ? -cross : cross) * 0.5;
    return weight > limit ? limit : weight < -limit ? -limit : weight;
}

// The off-diagonal COO blocks are ordered by edge, then direction. Write
// both copies directly, avoiding six gathered coordinate/edge arrays.
struct Cotangents {
    double limit;
    Size n;
    void operator()(double* w, const double* xy, Size a, Size b, Size c) const {
        const double* p = xy + 2 * a;
        const double* q = xy + 2 * b;
        const double* r = xy + 2 * c;
        w[0] = w[n] = half_cot(q[0]-p[0], q[1]-p[1], r[0]-p[0], r[1]-p[1], limit);
        w[2*n] = w[3*n] = half_cot(r[0]-q[0], r[1]-q[1], p[0]-q[0], p[1]-q[1], limit);
        w[4*n] = w[5*n] = half_cot(p[0]-r[0], p[1]-r[1], q[0]-r[0], q[1]-r[1], limit);
    }
};

template<bool Thermal>
struct PowerDensity {
    const double* v;
    double sigma;
    void operator()(double* out, const double* xy, Size a, Size b, Size c) const {
        const double x0 = xy[2*a], x1 = xy[2*b], x2 = xy[2*c];
        const double y0 = xy[2*a+1], y1 = xy[2*b+1], y2 = xy[2*c+1];
        const double d = (y1-y2) * (x0-x2) + (x2-x1) * (y0-y2);
        if (d == 0.0) {
            *out = 0.0;
            return;
        }
        const double inv = 1.0 / d;
        double ex, ey;
        if (Thermal) {
            // Preserve the heat iteration's original floating-point operation order.
            ex = ((y1-y2)*v[a] + (y2-y0)*v[b] + (y0-y1)*v[c]) * inv;
            ey = ((x2-x1)*v[a] + (x0-x2)*v[b] + (x1-x0)*v[c]) * inv;
        } else {
            // Use c as the voltage datum so equipotential pads give exactly zero.
            const double da = v[a] - v[c], db = v[b] - v[c];
            ex = ((y1-y2)*da - (y0-y2)*db) * inv;
            ey = ((x0-x2)*db - (x1-x2)*da) * inv;
        }
        *out = sigma * (ex*ex + ey*ey);
    }
};

template<class Index, class Op>
bool evaluate(const double* xy, Size vertices, const Index* tris, Size n, double* out, Op op) {
    for (Size i = 0; i < n; ++i) {
        const Size a = tris[3*i], b = tris[3*i+1], c = tris[3*i+2];
        if (a < 0 || b < 0 || c < 0 || a >= vertices || b >= vertices || c >= vertices)
            return false;
        op(out + i, xy, a, b, c);
    }
    return true;
}

bool contiguous(PyArrayObject* a, int dims) {
    return PyArray_NDIM(a) == dims && PyArray_ISCARRAY_RO(a) && PyArray_ISNOTSWAPPED(a);
}

// NumPy may use distinct C int and long type numbers for the same
// signed 32-bit dtype on Windows. Check kind and width together.
bool signed_index(PyArrayObject* a, int bytes) {
    return PyArray_DESCR(a)->kind == 'i' && PyArray_ITEMSIZE(a) == bytes;
}

bool vector_of(PyArrayObject* a, int type) {
    return contiguous(a, 1) && (type == NPY_INT32
        ? signed_index(a, 4) : PyArray_TYPE(a) == type);
}

using Index32 = npy_int32;

// Both Laplacian triples and sparse matrices have two integer buffers
// and one double buffer. Keep ownership until all validation succeeds.
struct Triplet {
    PyArrayObject *first, *second, *values;
    Triplet(Size n, Size m) :
        first(reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(1, &n, NPY_INT32))),
        second(first ? reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(1, &m, NPY_INT32)) : nullptr),
        values(second ? reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(1, &n, NPY_DOUBLE)) : nullptr) {}
    Triplet(const Triplet&) = delete;
    Triplet& operator=(const Triplet&) = delete;
    ~Triplet() {
        Py_XDECREF(first);
        Py_XDECREF(second);
        Py_XDECREF(values);
    }
};

template<class Op>
PyObject* compute(PyArrayObject* points, PyArrayObject* triangles, Size blocks, Op op) {
    const bool small = signed_index(triangles, 4);
    if (!contiguous(points, 2) || PyArray_DIM(points, 1) != 2 || PyArray_TYPE(points) != NPY_DOUBLE
        || !contiguous(triangles, 2) || PyArray_DIM(triangles, 1) != 3
        || (!small && !signed_index(triangles, 8))) {
        Py_RETURN_NOTIMPLEMENTED;  // let NumPy handle other layouts
    }
    const Size vertices = PyArray_DIM(points, 0), n = PyArray_DIM(triangles, 0);
    if (n > NPY_MAX_INTP / blocks) return PyErr_NoMemory();
    const Size length = n * blocks;
    auto* result = reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(1, &length, NPY_DOUBLE));
    if (!result) return nullptr;
    const auto* xy = static_cast<const double*>(PyArray_DATA(points));
    const void* tris = PyArray_DATA(triangles);
    auto* out = static_cast<double*>(PyArray_DATA(result));
    bool ok;
    Py_BEGIN_ALLOW_THREADS
    ok = small
        ? evaluate(xy, vertices, static_cast<const npy_int32*>(tris), n, out, op)
        : evaluate(xy, vertices, static_cast<const npy_int64*>(tris), n, out, op);
    Py_END_ALLOW_THREADS
    if (!ok) {
        Py_DECREF(result);
        PyErr_SetString(PyExc_IndexError, "triangle vertex outside mesh");
        return nullptr;
    }
    return reinterpret_cast<PyObject*>(result);
}

PyObject* cotangents(PyObject*, PyObject* args) {
    PyArrayObject *points, *triangles;
    double limit;
    if (!PyArg_ParseTuple(args, "O!O!d", &PyArray_Type, &points, &PyArray_Type, &triangles,
                          &limit)) return nullptr;
    if (PyArray_NDIM(triangles) != 2) Py_RETURN_NOTIMPLEMENTED;
    return compute(points, triangles, 6, Cotangents{limit, PyArray_DIM(triangles, 0)});
}

PyObject* power_density(PyObject*, PyObject* args) {
    PyArrayObject *points, *triangles, *values;
    double sigma;
    if (!PyArg_ParseTuple(args, "O!O!O!d", &PyArray_Type, &points, &PyArray_Type, &triangles,
                          &PyArray_Type, &values, &sigma)) return nullptr;
    if (!contiguous(values, 1) || PyArray_TYPE(values) != NPY_DOUBLE
        || PyArray_NDIM(points) != 2 || PyArray_DIM(values, 0) != PyArray_DIM(points, 0)) {
        Py_RETURN_NOTIMPLEMENTED;
    }
    return compute(points, triangles, 1, PowerDensity<false>{
        static_cast<const double*>(PyArray_DATA(values)), sigma});
}

// The thermal loop has a different sheet conductance on each face.
struct ThermalPower {
    const double* v;
    const double* sigma;
    void operator()(double* out, const double* xy, Size a, Size b, Size c) {
        PowerDensity<true>{v, *sigma++}(out, xy, a, b, c);
    }
};

PyObject* thermal_power(PyObject*, PyObject* args) {
    PyArrayObject *points, *triangles, *values, *sigma;
    if (!PyArg_ParseTuple(args, "O!O!O!O!", &PyArray_Type, &points, &PyArray_Type, &triangles,
                          &PyArray_Type, &values, &PyArray_Type, &sigma)) return nullptr;
    if (!vector_of(values, NPY_DOUBLE) || !vector_of(sigma, NPY_DOUBLE)
        || PyArray_NDIM(points) != 2 || PyArray_NDIM(triangles) != 2
        || PyArray_SIZE(values) < PyArray_DIM(points, 0)
        || PyArray_SIZE(sigma) != PyArray_DIM(triangles, 0)) Py_RETURN_NOTIMPLEMENTED;
    return compute(points, triangles, 1, ThermalPower{
        static_cast<const double*>(PyArray_DATA(values)),
        static_cast<const double*>(PyArray_DATA(sigma))});
}

// The initial solve already has a sorted CSC pattern. Locate the slot of
// each thermal stamp in its column. Require complete, exact coverage before
// skipping the general stable sort. No numerical values are reused.
PyObject* thermal_slots(PyObject*, PyObject* args) {
    PyArrayObject *rows, *cols, *indices, *indptr;
    if (!PyArg_ParseTuple(args, "O!O!O!O!", &PyArray_Type, &rows, &PyArray_Type, &cols,
                          &PyArray_Type, &indices, &PyArray_Type, &indptr)) return nullptr;
    if (!vector_of(rows, NPY_INT32) || !vector_of(cols, NPY_INT32)
        || !vector_of(indices, NPY_INT32) || !vector_of(indptr, NPY_INT32))
        Py_RETURN_NOTIMPLEMENTED;
    const Size n = PyArray_SIZE(indptr)-1, count = PyArray_SIZE(rows), nnz = PyArray_SIZE(indices);
    if (count != PyArray_SIZE(cols) || nnz <= 0 || count < nnz || nnz > INT32_MAX
        || n <= 0 || n > INT32_MAX) Py_RETURN_NOTIMPLEMENTED;
    const auto* r = static_cast<const Index32*>(PyArray_DATA(rows));
    const auto* c = static_cast<const Index32*>(PyArray_DATA(cols));
    const auto* ix = static_cast<const Index32*>(PyArray_DATA(indices));
    const auto* ptr = static_cast<const Index32*>(PyArray_DATA(indptr));
    auto* out = reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(1, &count, NPY_INT32));
    if (!out) return nullptr;
    auto* seen = static_cast<unsigned char*>(PyMem_Calloc(nnz, 1));
    if (!seen) {
        Py_DECREF(out);
        return PyErr_NoMemory();
    }
    auto* slots = static_cast<Index32*>(PyArray_DATA(out));
    Size touched = 0;
    bool ok = ptr[0] == 0 && ptr[n] == nnz;
    Py_BEGIN_ALLOW_THREADS
    for (Size j = 0; ok && j < n; ++j) {
        const Index32 first = ptr[j], stop = ptr[j+1];
        ok = first >= 0 && first <= stop && stop <= nnz;
        Index32 prev = -1;
        for (Index32 k = first; ok && k < stop; ++k) {
            ok = prev < ix[k] && ix[k] < n;
            prev = ix[k];
        }
    }
    for (Size i = 0; ok && i < count; ++i) {
        const Index32 col = c[i], row = r[i];
        if (col < 0 || col >= n) { ok = false; break; }
        Index32 lo = ptr[col], end = ptr[col+1];
        if (lo < 0 || end > nnz) { ok = false; break; }
        Index32 hi = end;
        while (lo < hi) {
            const Index32 mid = lo + (hi - lo) / 2;
            if (ix[mid] < row) lo = mid + 1;
            else hi = mid;
        }
        if (lo >= end || ix[lo] != row) { ok = false; break; }
        slots[i] = lo;
        if (!seen[lo]) { seen[lo] = 1; ++touched; }
    }
    Py_END_ALLOW_THREADS
    PyMem_Free(seen);
    if (!ok || touched != nnz) {
        Py_DECREF(out);
        Py_RETURN_NOTIMPLEMENTED;
    }
    return reinterpret_cast<PyObject*>(out);
}

// Multiply each directed edge weight by its face conductance and accumulate
// both the diagonal and the contracted CSC entries. Keep np.bincount order,
// including pinned orphans, network entries and explicit zeros.
PyObject* thermal_refill(PyObject*, PyObject* args) {
    PyArrayObject *slots, *rows, *weights, *cond, *orphans, *network;
    Size n, nnz;
    if (!PyArg_ParseTuple(args, "O!O!O!O!O!O!nn", &PyArray_Type, &slots, &PyArray_Type, &rows,
                          &PyArray_Type, &weights, &PyArray_Type, &cond,
                          &PyArray_Type, &orphans, &PyArray_Type, &network, &n, &nnz))
        return nullptr;
    if (!vector_of(slots, NPY_INT32) || !vector_of(rows, NPY_INT32)
        || !vector_of(weights, NPY_DOUBLE) || !vector_of(cond, NPY_DOUBLE)
        || !vector_of(orphans, NPY_DOUBLE) || !vector_of(network, NPY_DOUBLE))
        Py_RETURN_NOTIMPLEMENTED;
    const Size m = PyArray_SIZE(slots), edges = PyArray_SIZE(rows), faces = PyArray_SIZE(cond);
    const Size pinned = PyArray_SIZE(orphans), tail = PyArray_SIZE(network);
    if (nnz <= 0 || nnz > m || n <= 0 || n > m || edges > m - n || edges != PyArray_SIZE(weights)
        || edges % 6 || edges/6 != faces || pinned > m-n-edges || tail != m-n-edges-pinned)
        Py_RETURN_NOTIMPLEMENTED;
    const auto* map = static_cast<const Index32*>(PyArray_DATA(slots));
    const auto* r = static_cast<const Index32*>(PyArray_DATA(rows));
    const auto* w = static_cast<const double*>(PyArray_DATA(weights));
    const auto* sigma = static_cast<const double*>(PyArray_DATA(cond));
    const auto* own = static_cast<const double*>(PyArray_DATA(orphans));
    const auto* net = static_cast<const double*>(PyArray_DATA(network));
    auto* out = reinterpret_cast<PyArrayObject*>(PyArray_ZEROS(1, &nnz, NPY_DOUBLE, 0));
    if (!out) return nullptr;
    auto* diag = static_cast<double*>(PyMem_Calloc(n, sizeof(double)));
    if (!diag) {
        Py_DECREF(out);
        return PyErr_NoMemory();
    }
    auto* data = static_cast<double*>(PyArray_DATA(out));
    bool ok = true;
    Py_BEGIN_ALLOW_THREADS
    Size i = 0;
    for (int block = 0; ok && block < 6; ++block) {
        for (Size t = 0; t < faces; ++t, ++i) {
            const Index32 dest = map[i], vertex = r[i];
            if (dest < 0 || dest >= nnz || vertex < 0 || vertex >= n) { ok = false; break; }
            const double v = w[i] * sigma[t];
            diag[vertex] += v;
            data[dest] += v;
        }
    }
    for (; ok && i < m; ++i) {
        const Index32 dest = map[i];
        if (dest < 0 || dest >= nnz) { ok = false; break; }
        const Size j = i - edges;
        data[dest] += j < n ? -diag[j] : (j < n+pinned ? own[j-n] : net[j-n-pinned]);
    }
    Py_END_ALLOW_THREADS
    PyMem_Free(diag);
    if (!ok) {
        Py_DECREF(out);
        Py_RETURN_NOTIMPLEMENTED;
    }
    return reinterpret_cast<PyObject*>(out);
}


// Construct the full DC Laplacian in one set of output buffers. The six
// triangle blocks and the order of additions to each diagonal must match
// the NumPy path. Scale the diagonal only after accumulating the weights.
PyObject* dc_laplacian(PyObject*, PyObject* args) {
    PyArrayObject *points, *triangles, *tri_cond, *vert_cond, *orphans;
    double limit;
    if (!PyArg_ParseTuple(args, "O!O!O!O!O!d", &PyArray_Type, &points,
                          &PyArray_Type, &triangles, &PyArray_Type, &tri_cond,
                          &PyArray_Type, &vert_cond, &PyArray_Type, &orphans, &limit))
        return nullptr;
    if (!contiguous(points, 2) || PyArray_TYPE(points) != NPY_DOUBLE || PyArray_DIM(points, 1) != 2
        || !contiguous(triangles, 2) || !signed_index(triangles, 4)
        || PyArray_DIM(triangles, 1) != 3 || !vector_of(tri_cond, NPY_DOUBLE)
        || !vector_of(vert_cond, NPY_DOUBLE) || !vector_of(orphans, NPY_INT32))
        Py_RETURN_NOTIMPLEMENTED;
    const Size nv = PyArray_DIM(points, 0), n = PyArray_DIM(triangles, 0);
    const Size no = PyArray_DIM(orphans, 0);
    if (!n || nv > INT32_MAX || no > nv || n > (NPY_MAX_INTP - nv - no) / 6
        || PyArray_DIM(tri_cond, 0) != n || PyArray_DIM(vert_cond, 0) != nv)
        Py_RETURN_NOTIMPLEMENTED;

    const Size count = 6*n + nv + no;
    Triplet out(count, count);
    if (!out.values) return nullptr;
    auto* rows = static_cast<Index32*>(PyArray_DATA(out.first));
    auto* cols = static_cast<Index32*>(PyArray_DATA(out.second));
    auto* vals = static_cast<double*>(PyArray_DATA(out.values));
    const auto* xy = static_cast<const double*>(PyArray_DATA(points));
    const auto* t = static_cast<const Index32*>(PyArray_DATA(triangles));
    const auto* tc = static_cast<const double*>(PyArray_DATA(tri_cond));
    const auto* vc = static_cast<const double*>(PyArray_DATA(vert_cond));
    const auto* orphan = static_cast<const Index32*>(PyArray_DATA(orphans));
    const Cotangents weights{limit, n};
    bool valid = true;
    Py_BEGIN_ALLOW_THREADS
    for (Size i = 0; i < n; ++i) {
        const Index32 a = t[3*i], b = t[3*i+1], c = t[3*i+2];
        if (a < 0 || a >= nv || b < 0 || b >= nv || c < 0 || c >= nv) {
            valid = false;
            break;
        }
        rows[i]     = cols[n+i]   = b;
        rows[n+i]   = cols[i]     = c;
        rows[2*n+i] = cols[3*n+i] = c;
        rows[3*n+i] = cols[2*n+i] = a;
        rows[4*n+i] = cols[5*n+i] = a;
        rows[5*n+i] = cols[4*n+i] = b;
        weights(vals + i, xy, a, b, c);
    }
    if (valid) {
        double* diag = vals + 6*n;
        memset(diag, 0, nv * sizeof(double));
        for (Size block = 0; block < 6; ++block) {
            for (Size i = 0; i < n; ++i) {
                const Size k = block*n + i;
                diag[rows[k]] += vals[k];
                vals[k] *= tc[i];
            }
        }
        for (Index32 i = 0; i < nv; ++i) {
            rows[6*n+i] = cols[6*n+i] = i;
            diag[i] = -diag[i] * vc[i];
        }
        for (Size i = 0; i < no; ++i) {
            const Index32 j = orphan[i];
            if (j < 0 || j >= nv) { valid = false; break; }
            rows[6*n+nv+i] = cols[6*n+nv+i] = j;
            vals[6*n+nv+i] = vc[j];
        }
    }
    Py_END_ALLOW_THREADS
    if (!valid) {
        PyErr_SetString(PyExc_IndexError, "Laplacian vertex outside mesh");
        return nullptr;
    }
    return PyTuple_Pack(3, out.first, out.second, out.values);
}

// Stream mesh entries and circuit stamps into column buckets without a
// concatenated / remapped COO copy. Preserve encounter order within each
// column. SciPy still sorts and sums duplicates using its normal code.
struct Stamps {
    const Index32 *rows, *cols;
    const double* vals;
    Size size;
    bool read(PyArrayObject* r, PyArrayObject* c, PyArrayObject* v) {
        if (!vector_of(r, NPY_INT32) || !vector_of(c, NPY_INT32) || !vector_of(v, NPY_DOUBLE))
            return false;
        size = PyArray_DIM(r, 0);
        rows = static_cast<const Index32*>(PyArray_DATA(r));
        cols = static_cast<const Index32*>(PyArray_DATA(c));
        vals = static_cast<const double*>(PyArray_DATA(v));
        return size <= INT32_MAX && size == PyArray_DIM(c, 0) && size == PyArray_DIM(v, 0);
    }
};

PyObject* assemble_csc(PyObject*, PyObject* args) {
    PyArrayObject *mr, *mc, *mv, *nr, *nc, *nv;
    PyObject* inverse;
    Size n, m;
    if (!PyArg_ParseTuple(args, "O!O!O!O!O!O!Onn", &PyArray_Type, &mr, &PyArray_Type, &mc,
                          &PyArray_Type, &mv, &PyArray_Type, &nr, &PyArray_Type, &nc,
                          &PyArray_Type, &nv, &inverse, &n, &m)) return nullptr;
    Stamps parts[2];
    if (n <= 0 || n > INT32_MAX || m <= 0 || m > n
        || !parts[0].read(mr, mc, mv) || !parts[1].read(nr, nc, nv)
        || parts[0].size > INT32_MAX - parts[1].size) Py_RETURN_NOTIMPLEMENTED;
    const Index32* remap = nullptr;
    if (inverse != Py_None) {
        auto* a = reinterpret_cast<PyArrayObject*>(inverse);
        if (!PyArray_Check(inverse) || !vector_of(a, NPY_INT32) || PyArray_DIM(a, 0) != n)
            Py_RETURN_NOTIMPLEMENTED;
        remap = static_cast<const Index32*>(PyArray_DATA(a));
    } else if (n != m) {
        Py_RETURN_NOTIMPLEMENTED;
    }

    Triplet out(parts[0].size + parts[1].size, m+1);
    if (!out.values) return nullptr;
    auto* idx = static_cast<Index32*>(PyArray_DATA(out.first));
    auto* offsets = static_cast<Index32*>(PyArray_DATA(out.second));
    auto* data = static_cast<double*>(PyArray_DATA(out.values));
    auto* next = static_cast<Index32*>(PyMem_Malloc(m * sizeof(Index32)));
    if (!next) return PyErr_NoMemory();
    bool valid = true;
    Py_BEGIN_ALLOW_THREADS
    memset(offsets, 0, (m+1) * sizeof(Index32));
    for (const auto& part : parts) {
        for (Size k = 0; k < part.size; ++k) {
            Index32 c = part.cols[k];
            if (c < 0 || c >= n) { valid = false; break; }
            if (remap) c = remap[c];
            if (c < 0 || c >= m) { valid = false; break; }
            ++offsets[c+1];
        }
    }
    for (Size i = 0; i < m; ++i) {
        offsets[i+1] += offsets[i];
        next[i] = offsets[i];
    }
    for (const auto& part : parts) {
        if (!valid) break;
        for (Size k = 0; k < part.size; ++k) {
            Index32 r = part.rows[k], c = part.cols[k];
            if (r < 0 || r >= n || c < 0 || c >= n) { valid = false; break; }
            if (remap) { r = remap[r]; c = remap[c]; }
            if (r < 0 || r >= m || c < 0 || c >= m || next[c] >= offsets[c+1]) {
                valid = false;
                break;
            }
            const Index32 pos = next[c]++;
            idx[pos] = r;
            data[pos] = part.vals[k];
        }
    }
    Py_END_ALLOW_THREADS
    PyMem_Free(next);
    if (!valid) {
        PyErr_SetString(PyExc_IndexError, "stamp or contraction index outside matrix");
        return nullptr;
    }
    return PyTuple_Pack(3, out.values, out.first, out.second);
}

// Convert canonical square CSC to the upper CSR accepted by PARDISO -2.
// Every row must include a diagonal, even a voltage constraint with no
// diagonal in the original matrix. Visiting columns in ascending order
// produces sorted rows directly, without full-matrix COO intermediates.
PyObject* upper_csr(PyObject*, PyObject* args) {
    PyArrayObject *ptr, *idx, *val;
    if (!PyArg_ParseTuple(args, "O!O!O!", &PyArray_Type, &ptr, &PyArray_Type, &idx,
                          &PyArray_Type, &val)) return nullptr;
    if (!vector_of(ptr, NPY_INT32) || !vector_of(idx, NPY_INT32) ||
        !vector_of(val, NPY_DOUBLE)) Py_RETURN_NOTIMPLEMENTED;
    const Size plen = PyArray_DIM(ptr, 0), n = plen - 1, nnz = PyArray_DIM(idx, 0);
    if (n < 0 || nnz != PyArray_DIM(val, 0)) {
        PyErr_SetString(PyExc_ValueError, "inconsistent CSC buffer lengths");
        return nullptr;
    }
    // Counts include up to n explicit zero diagonals.
    if (nnz > INT32_MAX - n) Py_RETURN_NOTIMPLEMENTED;
    const auto* cp = static_cast<const Index32*>(PyArray_DATA(ptr));
    const auto* ri = static_cast<const Index32*>(PyArray_DATA(idx));
    const auto* data = static_cast<const double*>(PyArray_DATA(val));
    auto* offsets = reinterpret_cast<PyArrayObject*>(PyArray_ZEROS(1, &plen, NPY_INT32, 0));
    if (!offsets) return nullptr;
    auto* rp = static_cast<Index32*>(PyArray_DATA(offsets));

    bool valid = cp[0] == 0 && cp[n] == nnz;
    bool canonical = true;
    Index32 previous_end = 0;
    Py_BEGIN_ALLOW_THREADS
    for (Index32 c = 0; valid && c < n; ++c) {
        const Index32 begin = previous_end, end = cp[c+1];
        previous_end = end;
        if (end < begin || end > nnz) { valid = false; break; }
        Index32 prev = -1;
        for (Index32 k = begin; k < end; ++k) {
            const Index32 r = ri[k];
            if (r < 0 || r >= n) { valid = false; break; }
            if (r <= prev) canonical = false;
            if (r < c) ++rp[r+1];
            prev = r;
        }
    }
    Py_END_ALLOW_THREADS
    if (previous_end != nnz) valid = false;
    if (!valid || !canonical) {
        Py_DECREF(offsets);
        if (!valid) {
            PyErr_SetString(PyExc_ValueError, "invalid CSC row or column pointer");
            return nullptr;
        }
        Py_RETURN_NOTIMPLEMENTED;
    }
    for (Size i = 0; i < n; ++i) rp[i+1] += rp[i] + 1;
    const Size length = rp[n];
    auto* columns = reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(1, &length, NPY_INT32));
    auto* values = reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(1, &length, NPY_DOUBLE));
    auto* next = static_cast<Index32*>(PyMem_Malloc(n * sizeof(Index32)));
    if (!columns || !values || !next) {
        Py_XDECREF(columns);
        Py_XDECREF(values);
        Py_DECREF(offsets);
        PyMem_Free(next);
        return PyErr_NoMemory();
    }
    auto* out_idx = static_cast<Index32*>(PyArray_DATA(columns));
    auto* out_val = static_cast<double*>(PyArray_DATA(values));
    // No earlier column can have contributed an upper entry to row c.
    // Put its diagonal first and scatter strict-upper entries to earlier
    // rows. Check each cursor against the counts from the first pass.
    Py_BEGIN_ALLOW_THREADS
    for (Index32 c = 0; valid && c < n; ++c) {
        const Index32 diag = rp[c];
        next[c] = diag + 1;
        out_idx[diag] = c;
        out_val[diag] = 0.0;
        const Index32 begin = cp[c], end = cp[c+1];
        if (begin < 0 || end < begin || end > nnz) { valid = false; break; }
        for (Index32 k = begin; k < end; ++k) {
            const Index32 r = ri[k];
            if (r > c) break;
            if (r == c) {
                out_val[diag] = 0.0 + data[k];  // SciPy diagonal normalises -0
                break;
            }
            if (r < 0 || next[r] >= rp[r+1]) { valid = false; break; }
            const Index32 pos = next[r]++;
            out_idx[pos] = c;
            out_val[pos] = data[k];
        }
    }
    for (Size i = 0; valid && i < n; ++i) valid = next[i] == rp[i+1];
    Py_END_ALLOW_THREADS
    PyMem_Free(next);
    if (!valid) {
        Py_DECREF(columns);
        Py_DECREF(values);
        Py_DECREF(offsets);
        PyErr_SetString(PyExc_ValueError, "CSC input changed during conversion");
        return nullptr;
    }
    return Py_BuildValue("NNN", values, columns, offsets);
}

// Large Altium planes contain millions of ordinary Python [x,y] lists.
// Copy these into one contiguous block for the pickle writer. Keep the
// GIL while inspecting Python objects and decline any nonstandard input.
PyObject* ring_coordinates(PyObject*, PyObject* rings) {
    if (!PyList_CheckExact(rings)) Py_RETURN_NOTIMPLEMENTED;
    const Size n = PyList_GET_SIZE(rings);
    constexpr Size max_points = NPY_MAX_INTP / (2 * sizeof(double));
    Size total = 0;
    for (Size i = 0; i < n; ++i) {
        PyObject* ring = PyList_GET_ITEM(rings, i);
        if (!PyList_CheckExact(ring)) Py_RETURN_NOTIMPLEMENTED;
        const Size count = PyList_GET_SIZE(ring);
        if (count > max_points - total) Py_RETURN_NOTIMPLEMENTED;
        total += count;
    }
    const Size shape[] = {total, 2};
    auto* xy = reinterpret_cast<PyArrayObject*>(PyArray_SimpleNew(2, shape, NPY_DOUBLE));
    if (!xy) return nullptr;
    auto* out = static_cast<double*>(PyArray_DATA(xy));
    // Array allocation may run a Python memory hook. Check the lengths
    // again before writing into the allocated result.
    if (PyList_GET_SIZE(rings) != n) {
        Py_DECREF(xy);
        Py_RETURN_NOTIMPLEMENTED;
    }
    for (Size i = 0; i < n; ++i) {
        PyObject* ring = PyList_GET_ITEM(rings, i);
        if (!PyList_CheckExact(ring) || PyList_GET_SIZE(ring) > total) {
            Py_DECREF(xy);
            Py_RETURN_NOTIMPLEMENTED;
        }
        total -= PyList_GET_SIZE(ring);
        for (Size j = 0; j < PyList_GET_SIZE(ring); ++j) {
            PyObject* pt = PyList_GET_ITEM(ring, j);
            if (!PyList_CheckExact(pt) || PyList_GET_SIZE(pt) != 2
                || !PyFloat_CheckExact(PyList_GET_ITEM(pt, 0))
                || !PyFloat_CheckExact(PyList_GET_ITEM(pt, 1))) {
                Py_DECREF(xy);
                Py_RETURN_NOTIMPLEMENTED;
            }
            *out++ = PyFloat_AS_DOUBLE(PyList_GET_ITEM(pt, 0));
            *out++ = PyFloat_AS_DOUBLE(PyList_GET_ITEM(pt, 1));
        }
    }
    if (total != 0) {
        Py_DECREF(xy);
        Py_RETURN_NOTIMPLEMENTED;
    }
    return reinterpret_cast<PyObject*>(xy);
}

// A uniform spatial hash for the mesh-preparation tolerance. Each cell
// spans eight tolerances. The quarter-cell guard deliberately searches
// farther than needed, including on both sides of a cell edge. Collisions
// only cause extra exact comparisons, never a change of distance.
inline unsigned cell_hash(int x, int y, unsigned mask) {
    const unsigned hx = static_cast<unsigned>(x) * 0x9e3779b9u;
    const unsigned hy = static_cast<unsigned>(y) * 0x85ebca6bu;
    const unsigned h = hx ^ hy;
    return (h ^ (h >> 16)) & mask;
}

inline Index32 representative(Index32* parent, Index32 i) {
    while (parent[i] != i) {
        parent[i] = parent[parent[i]];
        i = parent[i];
    }
    return i;
}

// With no seed array, join overlapping boundary vertices and return the
// first index in each component. With seeds, discard each seed close to
// the boundary or ANY earlier seed, even one that was already discarded.
PyObject* nearby_xy(PyObject*, PyObject* args) {
    PyArrayObject* rings;
    PyObject* seed_obj;
    double tol;
    if (!PyArg_ParseTuple(args, "O!Od", &PyArray_Type, &rings, &seed_obj, &tol))
        return nullptr;
    const bool weld = seed_obj == Py_None;
    if (!weld && !PyArray_Check(seed_obj)) Py_RETURN_NOTIMPLEMENTED;
    auto* seeds = weld ? nullptr : reinterpret_cast<PyArrayObject*>(seed_obj);
    auto valid = [](PyArrayObject* a) {
        return contiguous(a, 2) && PyArray_DIM(a, 1) == 2 && PyArray_TYPE(a) == NPY_DOUBLE;
    };
    if (!valid(rings) || (!weld && !valid(seeds)) ||
            !(tol > 1.e-100 && tol < 1.e100)) Py_RETURN_NOTIMPLEMENTED;
    const Size nr = PyArray_DIM(rings, 0);
    const Size ns = weld ? 0 : PyArray_DIM(seeds, 0);
    if (nr > 16000000 || ns > 16000000 - nr) Py_RETURN_NOTIMPLEMENTED;
    const Size n = nr + ns;
    unsigned slots = 16;
    while (slots < 2 * n) slots <<= 1;
    auto* heads = static_cast<Index32*>(PyMem_Malloc((slots + n) * sizeof(Index32)));
    if (!heads) Py_RETURN_NOTIMPLEMENTED;
    auto* next = heads + slots;
    const Size length = weld ? nr : ns;
    auto* result = reinterpret_cast<PyArrayObject*>(
        PyArray_SimpleNew(1, &length, weld ? NPY_INT32 : NPY_BOOL));
    if (!result) {
        PyMem_Free(heads);
        return nullptr;
    }
    auto* parent = static_cast<Index32*>(PyArray_DATA(result));
    auto* keep = static_cast<npy_bool*>(PyArray_DATA(result));
    const auto* edge = static_cast<const double*>(PyArray_DATA(rings));
    const auto* seed = weld ? nullptr : static_cast<const double*>(PyArray_DATA(seeds));
    const double scale = 0.125 / tol;
    const double limit = tol * tol;
    bool changed = false, usable = true;
    // A crafted outline can put every vertex in one cell chain. The caller
    // then uses a k-d tree, which has no such worst case.
    long long budget = 1000000 + 64LL * n;
    Py_BEGIN_ALLOW_THREADS
    memset(heads, 0xff, slots * sizeof(Index32));
    for (Index32 i = 0; i < n; ++i) {
        const double* pt = i < nr ? edge + 2*i : seed + 2*(i-nr);
        const double x = pt[0]*scale, y = pt[1]*scale;
        // Also declines NaN and infinities before any integer conversion.
        if (budget < 0 || !(x > -1.e9 && x < 1.e9 && y > -1.e9 && y < 1.e9)) {
            usable = false;
            break;
        }
        if (weld) parent[i] = i;
        bool matched = false;
        if (weld || i >= nr) {
            const int xmin = static_cast<int>(floor(x - 0.25));
            const int xmax = static_cast<int>(floor(x + 0.25));
            const int ymin = static_cast<int>(floor(y - 0.25));
            const int ymax = static_cast<int>(floor(y + 0.25));
            for (int ix = xmin; ix <= xmax && !matched; ++ix) {
                for (int iy = ymin; iy <= ymax && !matched; ++iy) {
                    const unsigned cell = cell_hash(ix, iy, slots-1);
                    for (Index32 j = heads[cell]; j != -1; j = next[j]) {
                        --budget;
                        const double* q = j < nr ? edge + 2*j : seed + 2*(j-nr);
                        const double dx = pt[0]-q[0], dy = pt[1]-q[1];
                        const double d2 = dx*dx + dy*dy;
                        // query() returns the square root, query_pairs()
                        // tests squared distances. Preserve the tie rules.
                        if ((weld || j >= nr) ? d2 > limit : sqrt(d2) > tol) continue;
                        changed = true;
                        if (!weld) {
                            matched = true;
                            break;
                        }
                        const Index32 a = representative(parent, i);
                        const Index32 b = representative(parent, j);
                        parent[a > b ? a : b] = a < b ? a : b;
                        // Exact copies have identical neighbours. The earlier
                        // vertex has joined them already and stays in the grid.
                        if (dx == 0.0 && dy == 0.0) {
                            matched = true;
                            break;
                        }
                    }
                }
            }
            if (weld && matched) continue;
            if (!weld) keep[i-nr] = !matched;
        }
        const unsigned cell = cell_hash(static_cast<int>(floor(x)), static_cast<int>(floor(y)), slots-1);
        next[i] = heads[cell];
        heads[cell] = i;
    }
    if (usable && weld && changed) {
        for (Index32 i = 0; i < nr; ++i) parent[i] = representative(parent, i);
    }
    Py_END_ALLOW_THREADS
    PyMem_Free(heads);
    if (!usable || (weld && !changed)) {
        Py_DECREF(result);
        if (!usable) Py_RETURN_NOTIMPLEMENTED;
        Py_RETURN_NONE;
    }
    return reinterpret_cast<PyObject*>(result);
}

// The all-copper overlay is a sequence of disjoint writable XY views.
// A chunk can share one backing slice only if it covers that slice
// exactly, in order. Do not include other rows from the board.
PyObject* copper_span(PyObject*, PyObject* rings) {
    if (!PyList_CheckExact(rings) || PyList_GET_SIZE(rings) == 0)
        Py_RETURN_NOTIMPLEMENTED;
    PyObject* root = nullptr;
    uintptr_t start = 0, expected = 0, base = 0;
    Size rows = 0;
    for (Size i = 0; i < PyList_GET_SIZE(rings); ++i) {
        auto* r = reinterpret_cast<PyArrayObject*>(PyList_GET_ITEM(rings, i));
        if (!PyArray_CheckExact(r) || PyArray_NDIM(r) != 2 || PyArray_DIM(r, 1) != 2
                || PyArray_DIM(r, 0) <= 0 || PyArray_TYPE(r) != NPY_FLOAT
                || !PyArray_ISCARRAY(r) || !PyArray_ISNOTSWAPPED(r))
            Py_RETURN_NOTIMPLEMENTED;
        auto* owner = PyArray_BASE(r);
        if (!i) {
            if (!owner || !PyArray_CheckExact(owner)) Py_RETURN_NOTIMPLEMENTED;
            auto* a = reinterpret_cast<PyArrayObject*>(owner);
            if (PyArray_NDIM(a) != 2 || PyArray_DIM(a, 1) != 2 || PyArray_TYPE(a) != NPY_FLOAT
                    || !PyArray_ISCARRAY(a) || !PyArray_ISNOTSWAPPED(a)
                    || !PyArray_CHKFLAGS(a, NPY_ARRAY_OWNDATA))
                Py_RETURN_NOTIMPLEMENTED;
            root = owner;
            base = reinterpret_cast<uintptr_t>(PyArray_DATA(a));
            expected = start = reinterpret_cast<uintptr_t>(PyArray_DATA(r));
            rows = PyArray_DIM(a, 0);
            if (start < base || (start - base) % (2 * sizeof(float))) Py_RETURN_NOTIMPLEMENTED;
        }
        Size n = PyArray_DIM(r, 0);
        if (owner != root || reinterpret_cast<uintptr_t>(PyArray_DATA(r)) != expected
                || n > rows || (expected - base) / (2 * sizeof(float)) > static_cast<uintptr_t>(rows - n))
            Py_RETURN_NOTIMPLEMENTED;
        expected += n * (2 * sizeof(float));
    }
    constexpr size_t row_size = 2 * sizeof(float);
    return PySequence_GetSlice(root, static_cast<Size>((start-base)/row_size),
                               static_cast<Size>((expected-base)/row_size));
}

// Compare the common viewer format without allocating a temporary mask.
// Preserve array_equal's floating semantics for signed zero and NaNs.
PyObject* same_xy(PyObject*, PyObject* args) {
    PyObject *a, *b;
    if (!PyArg_ParseTuple(args, "OO", &a, &b)) return nullptr;
    if (!PyArray_CheckExact(a) || !PyArray_CheckExact(b)) Py_RETURN_NOTIMPLEMENTED;
    auto* x = reinterpret_cast<PyArrayObject*>(a);
    auto* y = reinterpret_cast<PyArrayObject*>(b);
    if (!contiguous(x, 2) || PyArray_DIM(x, 1) != 2 || PyArray_TYPE(x) != NPY_FLOAT ||
        !contiguous(y, 2) || PyArray_DIM(y, 1) != 2 || PyArray_TYPE(y) != NPY_FLOAT)
        Py_RETURN_NOTIMPLEMENTED;
    if (PyArray_DIM(x, 0) != PyArray_DIM(y, 0)) Py_RETURN_FALSE;
    const auto* p = static_cast<const float*>(PyArray_DATA(x));
    const auto* q = static_cast<const float*>(PyArray_DATA(y));
    const Size n = PyArray_SIZE(x);
    for (Size i = 0; i < n; ++i) {
        if (p[i] != q[i]) Py_RETURN_FALSE;
    }
    Py_RETURN_TRUE;
}

PyMethodDef methods[] = {
    {"thermal_power", thermal_power, METH_VARARGS, "Compute heating with per-face conductances."},
    {"thermal_slots", thermal_slots, METH_VARARGS, "Map input stamps to a matching CSC pattern."},
    {"thermal_refill", thermal_refill, METH_VARARGS, "Refill thermal CSC values in stamp order."},
    {"same_xy", same_xy, METH_VARARGS, "Compare native float32 XY rings."},
    {"copper_span", copper_span, METH_O, "Return the exact block covered by consecutive XY rings."},
    {"nearby_xy", nearby_xy, METH_VARARGS, "Weld vertices or filter seed points at a fixed tolerance."},
    {"assemble_csc", assemble_csc, METH_VARARGS, "Return unmerged CSC in original COO encounter order."},
    {"dc_laplacian", dc_laplacian, METH_VARARGS, "Return DC Laplacian triples in mesh order."},
    {"ring_coordinates", ring_coordinates, METH_O, "Pack lists of XY rings without changing precision."},
    {"upper_csr", upper_csr, METH_VARARGS, "Return upper CSR arrays for a canonical CSC matrix."},
    {"cotangents", cotangents, METH_VARARGS, "Return six off-diagonal weight blocks."},
    {"field_power_density", power_density, METH_VARARGS, "Compute fields using voltage differences."},
    {"power_density", power_density, METH_VARARGS, "Return power density for each triangle."},
    {nullptr, nullptr, 0, nullptr}
};
PyModuleDef module = {PyModuleDef_HEAD_INIT, "_native", nullptr, -1, methods};
}  // namespace

PyMODINIT_FUNC PyInit__native() {
    import_array();
    return PyModule_Create(&module);
}

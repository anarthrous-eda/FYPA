"""Decoupling optimiser (plan.md decision 9, option C).

Starting from the layout's capacitors, find a set that still meets every
probe's target with the fewest capacitors - or the lowest cost, or the
fewest unique part numbers, by weight - by

* leaving capacitors off (never the ones the user locked), and
* swapping a whole group to another of its candidate models (same
  footprint, so the layout does not change).

Nothing is placed or moved. The result is a case the user reviews.

**How it stays fast.** The rail's network is already reduced to the ports
that carry a capacitor or a probe, with the fixed parts (via links, series
parts, the regulator) attached (:func:`fypa.acpdn.network.reduce_fixed`).
The fixed package shunts are attached together before any capacitor trials.
This retains the coupling from each board capacitor to each selected probe
location, even for several ICs on a single lumped board node.
With every capacitor attached the loaded matrix ``Z_L`` is computed once;
removing or changing one capacitor changes one port's shunt admittance by
``dy``, and the probes then see

    Z'_pp = Z_pp − dy · Z_pc · Z_cp / (1 + dy · Z_cc)

- a rank-one update, so a trial costs a few vector operations. Accepted
moves update the whole of ``Z_L`` the same way.

**Search.** A greedy pass removes, one at a time, the capacitor whose
removal gains most while every probe still passes; then each group's
candidate models are tried (each followed by a greedy pass); then a short
local search re-adds one removed capacitor and tries removing others.
Greedy plus local search is not guaranteed to find the optimum; it finds a
good feasible set quickly and says how far it got.

**Judging.** |Z| at each probe must stay at or below its mask times
``(1 − margin)`` over the band the pass/fail uses (above an assumed
regulator's loop bandwidth, up to the probe's cut-off). Optionally the
tolerance envelope must pass too. The grid is the sweep's own points there,
at most 60 per decade (``fypa.acpdn.rail._opt_grid``), and each local
maximum is interpolated between its neighbours (:func:`_worst`), so a sharp
anti-resonance between two points is not read low.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from fypa.acpdn import network, ports


@dataclass
class Variant:
    """One way a capacitor can be fitted."""
    label: str                  # model name ("" = as designed)
    group_index: int            # index for Case.group_active (-1 = library)
    branch: network.Branch      # at the reduced port
    cost: float | None = None


@dataclass
class OptCap:
    name: str
    group_key: str
    port: int                   # reduced port
    count: int = 1
    locked: bool = False
    tolerance_pct: float = 10.0
    variants: list[Variant] = field(default_factory=list)   # [0] = current


@dataclass
class OptProblem:
    freqs_hz: np.ndarray
    zr: np.ndarray              # (F, m, m) reduced, fixed parts attached
    probe_ports: list[int]
    probe_names: list[str]
    probe_l_via_h: list[float]
    probe_package: list[tuple[float, float]]
    limits: np.ndarray          # (P, F) allowed |Z|, inf where not judged
    caps: list[OptCap]
    probe_r_ohm: list[float] = field(default_factory=list)
    probe_planes: list[str] = field(default_factory=list)


@dataclass
class OptSettings:
    w_count: float = 1.0
    w_cost: float = 0.0
    w_unique: float = 0.0
    margin: float = 0.10
    tolerance: bool = False
    iterations: int = 200
    seed: int = 1


@dataclass
class OptResult:
    feasible: bool
    removed: list[str]
    group_active: dict[str, int]
    n_before: int
    n_after: int
    cost_before: float | None
    cost_after: float | None
    unique_before: int
    unique_after: int
    worst_ratio: float          # max |Z| / allowed, after (≤ 1 passes)
    worst_ratio_before: float
    evaluations: int
    notes: list[str] = field(default_factory=list)


# --- the state --------------------------------------------------------------------

@dataclass(frozen=True)
class _FixedPorts:
    z: np.ndarray               # reduced board, then loaded package probes
    indices: list[int]          # selected measurement port for each probe
    series: np.ndarray          # (P, F) series drops for probes without a shunt


def _fixed_ports(prob: OptProblem, omega: np.ndarray) -> _FixedPorts:
    """Load packages once. Board ports stay put so a trial can vary a cap
    even when it shares a plane node with one or more package branches."""
    m = prob.zr.shape[1]
    nodes = list(range(m))
    models = [ports.Port()] * m
    indices = list(prob.probe_ports)
    series = np.zeros((len(indices), omega.size), dtype=np.complex128)
    for i, node in enumerate(prob.probe_ports):
        l_h, c_f = prob.probe_package[i]
        port = ports.Port(via_l_h=prob.probe_l_via_h[i],
                          package_r_ohm=prob.probe_r_ohm[i] if prob.probe_r_ohm else 0.0,
                          package_l_h=l_h, package_c_f=c_f,
                          reference_plane=prob.probe_planes[i] if prob.probe_planes else "die")
        if c_f > 0:
            indices[i] = len(nodes)
            nodes.append(node)
            models.append(port)
        else:
            # No path to ground. Only this probe's diagonal sees the
            # selected series elements, so keep the board matrix small.
            series[i] = port.series(omega)
    z = prob.zr
    if len(nodes) > m:
        if m == 1 and np.all(z[:, 0, 0] != 0):
            # With an open regulator the fixed board impedance can reach
            # 1e12 ohm. Work in admittance to avoid catastrophic subtraction.
            z, _ = ports.lumped(1.0 / z[:, 0, 0], omega, models)
        else:
            idx = np.asarray(nodes)
            z = ports.loaded_matrix(z[:, idx[:, None], idx], omega, models)
    return _FixedPorts(z, indices, series)


class _State:
    """Which variant each capacitor uses (-1 = off) and the loaded matrix."""

    def __init__(self, prob: OptProblem, choice: list[int],
                 fixed: _FixedPorts | None = None):
        self.prob = prob
        self.omega = 2.0 * math.pi * prob.freqs_hz
        self.fixed = fixed or _fixed_ports(prob, self.omega)
        self.lf = np.log10(prob.freqs_hz)
        self.choice = list(choice)
        self._ys = [[_y(v.branch, self.omega) for v in c.variants]
                    for c in prob.caps]
        m = prob.zr.shape[1]
        y = np.zeros((self.omega.size, m), dtype=np.complex128)
        for k, c in enumerate(prob.caps):
            if self.choice[k] >= 0:
                y[:, c.port] += self._ys[k][self.choice[k]]
        eye = np.eye(m, dtype=np.complex128)
        # Only board nodes carry variable shunts. Solve their rows, then
        # recover the measurement rows from the same capacitor currents.
        z = self.fixed.z
        self.zl = np.linalg.solve(eye[None] + z[:, :m, :m] * y[:, None, :],
                                  z[:, :m, :])
        if z.shape[1] > m:
            extra = z[:, m:, :] - (z[:, m:, :m] * y[:, None, :]) @ self.zl
            self.zl = np.concatenate((self.zl, extra), axis=1)
        self.evals = 0

    def dy(self, k: int, new: int) -> np.ndarray:
        old = self.choice[k]
        zero = np.zeros(self.omega.size, dtype=np.complex128)
        y_old = self._ys[k][old] if old >= 0 else zero
        y_new = self._ys[k][new] if new >= 0 else zero
        return np.asarray(y_new - y_old)

    def probe_z(self, zl: np.ndarray | None = None) -> np.ndarray:
        zl = self.zl if zl is None else zl
        idx = self.fixed.indices
        return zl[:, idx, idx].T + self.fixed.series

    def trial_ratio(self, k: int, new: int) -> float:
        """Worst |Z| / limit if capacitor ``k`` moved to variant ``new``."""
        self.evals += 1
        d = self.dy(k, new)
        c = self.prob.caps[k].port
        zl = self.zl
        denom = 1.0 + d * zl[:, c, c]
        p = self.prob
        worst = 0.0
        for i, port in enumerate(self.fixed.indices):
            zpp = zl[:, port, port] - d * zl[:, port, c] * zl[:, c, port] \
                / denom
            z = zpp + self.fixed.series[i]
            worst = max(worst, _worst(np.abs(z), p.limits[i], self.lf))
        return worst

    def apply(self, k: int, new: int) -> None:
        d = self.dy(k, new)
        c = self.prob.caps[k].port
        zl = self.zl
        denom = (1.0 + d * zl[:, c, c])[:, None, None]
        self.zl = zl - (d[:, None, None] * zl[:, :, c][:, :, None]
                        * zl[:, c, :][:, None, :]) / denom
        self.choice[k] = new

    def ratio(self) -> float:
        z = np.abs(self.probe_z())
        return max(_worst(z[i], self.prob.limits[i], self.lf)
                   for i in range(z.shape[0]))


def _y(branch: network.Branch, omega: np.ndarray) -> np.ndarray:
    z = branch.impedance(omega)
    if z is None:
        return np.zeros(omega.size, dtype=np.complex128)
    return 1.0 / z


# A peak interpolated between samples may read at most this many times the
# highest sample beside it (a guard against a near-zero fitted denominator).
_PEAK_FIT_MAX_GAIN = 3.0


def _worst(z_abs: np.ndarray, limit: np.ndarray,
           lf: np.ndarray | None = None) -> float:
    """Worst |Z| / limit over the judged points. With ``lf`` (log10 of the
    frequencies) each local maximum is also interpolated between its
    neighbours, so a sharp anti-resonance that falls between two grid points
    is not read low: near a resonance ``1/|Z|²`` is a parabola in
    frequency (exactly so for a parallel tank), so a parabola through the
    three samples around the maximum gives the peak's height."""
    ok = np.isfinite(limit) & (limit > 0)
    if not ok.any():
        return 0.0
    worst = float(np.max(z_abs[ok] / limit[ok]))
    if lf is None or z_abs.size < 3:
        return worst
    z = np.maximum(z_abs, 1e-300)
    mid = np.flatnonzero((z[1:-1] >= z[:-2]) & (z[1:-1] > z[2:])) + 1
    mid = mid[ok[mid - 1] & ok[mid] & ok[mid + 1]]
    if not mid.size:
        return worst
    x0, x1, x2 = lf[mid - 1], lf[mid], lf[mid + 1]
    y0, y1, y2 = 1.0 / z[mid - 1] ** 2, 1.0 / z[mid] ** 2,         1.0 / z[mid + 1] ** 2
    # Parabola y = a (x - x1)^2 + b (x - x1) + y1 through the three points.
    d0, d2 = x0 - x1, x2 - x1
    den = d0 * d2 * (d0 - d2)
    a = ((y0 - y1) * d2 - (y2 - y1) * d0) / den
    b = ((y2 - y1) * d0 * d0 - (y0 - y1) * d2 * d2) / den
    with np.errstate(divide="ignore", invalid="ignore"):
        xv = np.where(a > 0, -b / (2.0 * a), 0.0)
        xv = np.clip(xv, d0, d2)
        yv = a * xv * xv + b * xv + y1
        peak = np.where(yv > 0, 1.0 / np.sqrt(yv), np.inf)
    peak = np.minimum(peak, _PEAK_FIT_MAX_GAIN * z[mid])
    peak = np.where(a > 0, peak, z[mid])
    lim = np.minimum(np.minimum(limit[mid - 1], limit[mid]), limit[mid + 1])
    return max(worst, float(np.max(peak / lim)))


# --- objective ---------------------------------------------------------------------

def _measures(prob: OptProblem, choice: list[int]
              ) -> tuple[int, float | None, int]:
    n = 0
    cost = 0.0
    cost_known = True
    parts = set()
    for c, ch in zip(prob.caps, choice):
        if ch < 0:
            continue
        v = c.variants[ch]
        n += c.count
        if v.cost is None:
            cost_known = False
        else:
            cost += v.cost * c.count
        parts.add((c.group_key, v.label))
    return n, (cost if cost_known else None), len(parts)


def _score(prob: OptProblem, s: OptSettings, choice: list[int]) -> float:
    n, cost, unique = _measures(prob, choice)
    return (s.w_count * n + s.w_cost * (cost or 0.0)
            + s.w_unique * unique)


# --- search ------------------------------------------------------------------------

def _greedy_remove(st: _State, prob: OptProblem, s: OptSettings,
                   cancel=None) -> None:
    while True:
        if cancel is not None and cancel():
            return
        best = None
        base = _score(prob, s, st.choice)
        for k, c in enumerate(prob.caps):
            if c.locked or st.choice[k] < 0:
                continue
            r = st.trial_ratio(k, -1)
            if r > 1.0:
                continue
            trial = list(st.choice)
            trial[k] = -1
            gain = base - _score(prob, s, trial)
            if gain <= 0:
                continue
            key = (gain, -r)
            if best is None or key > best[0]:
                best = (key, k)
        if best is None:
            return
        st.apply(best[1], -1)


def _set_group(st: _State, prob: OptProblem, group: str, variant_of) -> bool:
    """Move every fitted capacitor of ``group`` to the variant
    ``variant_of(cap)`` returns. False when a capacitor has no such
    variant."""
    for k, c in enumerate(prob.caps):
        if c.group_key != group or st.choice[k] < 0:
            continue
        v = variant_of(c)
        if v is None:
            return False
        if v != st.choice[k]:
            st.apply(k, v)
    return True


def optimise(prob: OptProblem, settings: OptSettings | None = None,
             progress=None, cancel=None) -> OptResult:
    s = settings or OptSettings()
    if s.margin:
        prob = apply_margin(prob, s.margin)
    rng = np.random.default_rng(s.seed)
    start = [0] * len(prob.caps)
    st = _State(prob, start)
    r0 = st.ratio()
    n0, cost0, uniq0 = _measures(prob, start)
    notes: list[str] = []
    evals = 0

    def _done(state: _State) -> tuple[list[int], float]:
        return list(state.choice), state.ratio()

    # 1. As designed, then greedy removal.
    if progress is not None:
        progress("Removing capacitors that are not needed")
    if r0 > 1.0:
        notes.append(f"The design misses its targets as it stands "
                     f"({r0:.2f}x the allowed |Z|); trying model swaps first.")
    _greedy_remove(st, prob, s, cancel)
    best_choice, best_ratio = _done(st)
    best_score = _score(prob, s, best_choice) if best_ratio <= 1.0 \
        else math.inf
    evals += st.evals

    # 2. Each group on each of its other candidate models.
    groups: dict[str, list[str]] = {}
    for c in prob.caps:
        for v in c.variants[1:]:
            groups.setdefault(c.group_key, [])
            if v.label not in groups[c.group_key]:
                groups[c.group_key].append(v.label)
    for g, labels in groups.items():
        for lab in labels:
            if cancel is not None and cancel():
                break
            if progress is not None:
                progress(f"Trying {lab} for {g}")
            t = _State(prob, best_choice, st.fixed)

            def _pick(c, lab=lab):
                for i, v in enumerate(c.variants):
                    if v.label == lab:
                        return i
                return None
            if not _set_group(t, prob, g, _pick):
                continue
            _greedy_remove(t, prob, s, cancel)
            evals += t.evals
            ch, r = _done(t)
            sc = _score(prob, s, ch) if r <= 1.0 else math.inf
            if sc < best_score or (best_score == math.inf and r < best_ratio):
                best_choice, best_ratio, best_score = ch, r, sc

    # 3. Local search: re-add one removed capacitor, remove others.
    if progress is not None:
        progress("Refining")
    for _it in range(s.iterations):
        if cancel is not None and cancel():
            break
        removed = [k for k, ch in enumerate(best_choice) if ch < 0]
        if not removed:
            break
        t = _State(prob, best_choice, st.fixed)
        k = int(rng.choice(removed))
        t.apply(k, 0)
        _greedy_remove(t, prob, s, cancel)
        evals += t.evals
        ch, r = _done(t)
        sc = _score(prob, s, ch) if r <= 1.0 else math.inf
        if sc < best_score:
            best_choice, best_ratio, best_score = ch, r, sc

    # 4. Optional tolerance check: add capacitors back until the envelope
    # passes too.
    if s.tolerance and best_ratio <= 1.0:
        if progress is not None:
            progress("Checking the tolerance envelope")
        best_choice = _restore_for_tolerance(prob, best_choice, notes, st.fixed)

    # A final full re-evaluation (no accumulated rank-one round-off).
    final = _State(prob, best_choice, st.fixed)
    best_ratio = final.ratio()
    n1, cost1, uniq1 = _measures(prob, best_choice)
    removed_names = [c.name for c, ch in zip(prob.caps, best_choice)
                     if ch < 0]
    group_active: dict[str, int] = {}
    for c, ch in zip(prob.caps, best_choice):
        if ch > 0:
            group_active[c.group_key] = c.variants[ch].group_index
    if cost0 is None:
        notes.append("Some capacitors have no cost; cost is not compared.")
    return OptResult(
        feasible=best_ratio <= 1.0 + 1e-9, removed=removed_names,
        group_active=group_active, n_before=n0, n_after=n1,
        cost_before=cost0, cost_after=cost1, unique_before=uniq0,
        unique_after=uniq1, worst_ratio=best_ratio, worst_ratio_before=r0,
        evaluations=evals, notes=notes)


def _tolerance_ratio(prob: OptProblem, choice: list[int], n: int = 24,
                     seed: int = 11, fixed: _FixedPorts | None = None) -> float:
    """Worst ratio over ``n`` draws of every fitted capacitor within its
    tolerance (ESR within ±20 %)."""
    import dataclasses as _dc
    rng = np.random.default_rng(seed)
    worst = 0.0
    for _ in range(n):
        caps = []
        for c, ch in zip(prob.caps, choice):
            if ch < 0:
                caps.append(c)
                continue
            v = c.variants[ch]
            b = v.branch
            cs = 1.0 + rng.uniform(-1, 1) * c.tolerance_pct / 100.0
            es = 1.0 + rng.uniform(-1, 1) * 0.2
            nb = _dc.replace(b, capacitance_f=b.capacitance_f * cs,
                             esr_ohm=b.esr_ohm * es)
            caps.append(_dc.replace(c, variants=[_dc.replace(v, branch=nb)]
                                    + c.variants[1:]))
        sub = _dc.replace(prob, caps=caps)
        ch0 = [0 if ch >= 0 else -1 for ch in choice]
        # Variant 0 now holds the sampled branch of the chosen variant.
        st = _State(sub, ch0, fixed)
        worst = max(worst, st.ratio())
    return worst


def _restore_for_tolerance(prob: OptProblem, choice: list[int],
                           notes: list[str], fixed: _FixedPorts) -> list[int]:
    choice = list(choice)
    r = _tolerance_ratio(prob, choice, fixed=fixed)
    added = 0
    while r > 1.0:
        removed = [k for k, ch in enumerate(choice) if ch < 0]
        if not removed:
            break
        best = None
        st = _State(prob, choice, fixed)
        for k in removed:
            rr = st.trial_ratio(k, 0)
            if best is None or rr < best[0]:
                best = (rr, k)
        if best is None:
            break
        choice[best[1]] = 0
        added += 1
        r = _tolerance_ratio(prob, choice, fixed=fixed)
    if added:
        notes.append(f"{added} capacitor(s) kept back so the tolerance "
                     "envelope passes too.")
    if r > 1.0:
        notes.append("Even the full design does not pass across the "
                     "tolerance envelope.")
    return choice


# --- building the problem from a rail result ---------------------------------------

def build_problem(result, rows_by_name: dict, setup, locked: set[str]
                  ) -> OptProblem | None:
    """The optimiser's problem for one analysed rail: its reduced network
    (``result.opt_base``), each capacitor's current model and the other
    candidate models of its group (Capacitor Models), the locks and costs.
    ``rows_by_name`` are the capacitor rows (for the nominal value and the
    derating; a candidate of another value is derated for its own value)."""
    import dataclasses as _dc

    from fypa.acpdn.library import default_model
    from fypa.acpdn.rail import _cap_branch_l, cap_branch

    base = getattr(result, "opt_base", None)
    if not base or not base["probe_ports"]:
        return None
    distributed = base["distributed"]
    caps: list[OptCap] = []
    for name, port in base["cap_ports"].items():
        c = base["caps"].get(name)
        if c is None or c.virtual:
            continue
        l_h = _cap_branch_l(c, distributed)
        if l_h is None:
            continue
        row = rows_by_name.get(name, {})
        grp = setup.groups.get(c.group_key)
        cur_index = grp.active if grp is not None else -1
        cur_label = (grp.active_model().name if grp is not None
                     and grp.active_model() is not None else "Library")
        variants = [Variant(cur_label, cur_index, cap_branch(c, port, l_h),
                            c.cost)]
        derating = row.get("derating")
        derate = getattr(derating, "factor", 1.0) or 1.0
        nominal = row.get("capacitance_f") or c.capacitance_f or 0.0
        options: list[tuple[str, int, Any]] = []
        if grp is not None:
            for i, m in enumerate(grp.models):
                if i != cur_index:
                    options.append((m.name, i, m))
            if cur_index >= 0:
                options.append(("Library", -1, None))
        for label, gi, m in options:
            if m is None:
                dm = default_model(c.cap_type, c.package, nominal)
                if not dm.known:
                    continue
                v = _dc.replace(c, esl_h=dm.esl_h, esr_ohm=dm.esr_ohm,
                                table_f=(), table_z=(),
                                capacitance_f=nominal * derate,
                                includes_mounting=False)
                cost = grp.cost if grp is not None else None
            else:
                # A candidate of another value packs more (or less) into
                # the same case, so its bias loss differs: redo the
                # estimate for its own capacitance.
                c_nom = m.capacitance_f or nominal
                c_f = c_nom * (
                    1.0 if m.is_table else
                    derating.factor_at(c_nom)
                    if m.capacitance_f and hasattr(derating, "factor_at")
                    else derate)
                v = _dc.replace(
                    c, esl_h=m.esl_h, esr_ohm=m.esr_ohm, capacitance_f=c_f,
                    includes_mounting=m.includes_mounting,
                    table_f=tuple(m.table_f) if m.is_table else (),
                    table_z=(tuple(complex(a, b) for a, b in
                                   zip(m.table_re, m.table_im))
                             if m.is_table else ()),
                    df=0.0 if m.is_table else c.df)
                cost = m.cost
            lv = _cap_branch_l(v, distributed)
            if lv is None:
                continue
            variants.append(Variant(label, gi, cap_branch(v, port, lv), cost))
        caps.append(OptCap(name=name, group_key=c.group_key, port=port,
                           count=max(c.count, 1), locked=name in locked,
                           tolerance_pct=c.tolerance_pct, variants=variants))
    if not caps:
        return None
    probes = base["probes"]
    return OptProblem(
        freqs_hz=base["freqs"], zr=base["zr"],
        probe_ports=list(base["probe_ports"]),
        probe_names=[p.name for p in probes],
        probe_l_via_h=list(base["l_via"]),
        probe_package=[(p.package_l_h, p.package_c_f) for p in probes],
        probe_r_ohm=[p.package_r_ohm for p in probes],
        probe_planes=[p.reference_plane for p in probes],
        limits=base["limits"], caps=caps)


def apply_margin(prob: OptProblem, margin: float) -> OptProblem:
    """The same problem with every limit tightened by ``margin``."""
    import dataclasses as _dc
    return _dc.replace(prob, limits=prob.limits * (1.0 - margin))

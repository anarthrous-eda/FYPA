"""Reference planes and joint loading of PCB probes.

Each independent branch is plane -- via L -- pad -- package R,L -- die,
with a shunt C at the die. Excite and observe at the same chosen point on
each branch. Changing this point never disconnects the rest of the branch.
"""
from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np

PLANES = ("plane", "pad", "die")


@dataclass(frozen=True)
class Port:
    via_l_h: float = 0.0
    package_r_ohm: float = 0.0
    package_l_h: float = 0.0
    package_c_f: float = 0.0
    reference_plane: str = "die"

    def __post_init__(self):
        if self.reference_plane not in PLANES:
            raise ValueError(f"Unknown PDN reference plane: {self.reference_plane}")
        for x in (self.via_l_h, self.package_r_ohm, self.package_l_h, self.package_c_f):
            if x < 0 or not math.isfinite(x):
                raise ValueError("Port R, L and C must be finite and non-negative")

    def series(self, omega: np.ndarray, reference_plane: str = "selected") -> np.ndarray:
        """Series impedance from the board plane to this reference."""
        ref = self.reference_plane if reference_plane == "selected" else reference_plane
        if ref == "plane":
            return np.zeros_like(omega, dtype=complex)
        if ref == "pad":
            return 1j * omega * self.via_l_h
        if ref == "die":
            return self.package_r_ohm + 1j * omega * (self.via_l_h + self.package_l_h)
        raise ValueError(f"Unknown PDN reference plane: {ref}")

    def included(self, ref: str, board_only: bool) -> list[str]:
        """Nonzero terms electrically present, including paths past a tap."""
        via = ref != "plane" or (not board_only and self.package_c_f > 0)
        names = ["via_l_h"] if via and self.via_l_h else []
        if not board_only and (ref == "die" or self.package_c_f):
            names.extend(k for k in ("package_r_ohm", "package_l_h", "package_c_f")
                         if getattr(self, k))
        return names


def _series(ports, omega, ref):
    return np.column_stack([p.series(omega, ref) for p in ports])


def board_matrix(z, omega, ports, reference_plane):
    """Bare PCB, optionally including the path to the pads, with ICs removed."""
    if reference_plane not in ("plane", "pad"):
        raise ValueError("Board-only export requires the plane or pad reference")
    out = z.copy()
    if reference_plane == "pad":
        d = np.arange(len(ports))
        out[:, d, d] += _series(ports, omega, reference_plane)
    return out


def load_ports(z, omega, ports, reference_plane="selected"):
    """Return measured Z and the die shunt currents per unit excitation.

    With S the diagonal series path to the taps, D the paths to the dies
    and Y their shunt admittances, the die currents J obey
        [I + Y (Z + D)] J = Y (Z + S).
    Only solve for rows carrying a shunt. No inversion of Z is required,
    even if several ports coincide. Use ordinary transpose, not adjoint.
    """
    s = _series(ports, omega, reference_plane)
    idx = np.arange(len(ports))
    m = np.array(z, dtype=complex, copy=True)
    m[:, idx, idx] += s
    active = np.flatnonzero([p.package_c_f for p in ports])
    if not active.size:
        return m, None
    y = 1j * omega[:, None] * np.array([ports[i].package_c_f for i in active])
    d = _series([ports[i] for i in active], omega, "die")
    a = z[:, active[:, None], active].copy().astype(complex, copy=False)
    k = np.arange(active.size)
    a[:, k, k] += d
    a *= y[:, :, None]
    a[:, k, k] += 1.0
    j = np.linalg.solve(a, y[:, :, None] * m[:, active, :])
    m -= m[:, :, active] @ j
    return m, j


def loaded_matrix(z, omega, ports, reference_plane="selected"):
    return load_ports(z, omega, ports, reference_plane)[0]


def lumped(y_board, omega, ports, reference_plane="selected", *, first_only=False,
           diagonal_only=False, shunts=None):
    """Exact star reduction, including the open-board case (Y_board = 0).

    For an external current i at a tap, current into the plane is h*i-g*V.
    Here g=Y/(1+D*Y), h=1-S*g and tap voltage is h*(V+S*i).
    Use these scalar expressions for fast tolerance and removal studies.
    Return the tap Z matrix and common plane voltage per unit excitation.
    """
    s = _series(ports, omega, reference_plane)
    d = _series(ports, omega, "die")
    y = 1j * omega[:, None] * np.array([p.package_c_f for p in ports])
    denom = 1 + y * d
    singular = (np.abs(denom) < 1e-7).any(axis=1)
    with np.errstate(divide="ignore", invalid="ignore"):
        g = y / denom
        h = (1 + (d - s) * y) / denom
        total = y_board + g.sum(axis=1)
        v = h / total[:, None]
        if first_only:
            m = h[:, 0] * (v[:, 0] + s[:, 0])
        elif diagonal_only:
            m = h * (v + s)
        else:
            m = h[:, :, None] * v[:, None, :]
            k = np.arange(len(ports))
            m[:, k, k] += h * s
    if shunts is not None:
        with np.errstate(invalid="ignore"):
            for i in np.flatnonzero([p.package_c_f for p in ports]):
                current = g[:, i, None] * v
                current[:, i] += g[:, i] * s[:, i]
                shunts[i] = current
    m[total == 0] = np.inf
    v[total == 0] = np.inf
    # At an ideal series resonance the equivalent branch admittance has a
    # pole, while the external network can remain perfectly well defined.
    for f in np.flatnonzero(singular):
        n = len(ports)
        a = np.zeros((n+1, n+1), complex)
        a[0, 0] = y_board[f]
        a[0, 1:] = 1
        a[1:, 0] = -y[f]
        a[1:, 1:] = np.diag(denom[f])
        rhs = np.vstack((np.ones(n), np.diag(y[f] * s[f])))
        try:
            x = np.linalg.solve(a, rhs)
        except np.linalg.LinAlgError:
            m[f] = v[f] = np.inf
            continue
        if shunts is not None:
            for i, values in shunts.items():
                values[f] = x[i+1]
        v[f] = x[0]
        zm = x[0] + s[f, :, None] * (np.eye(n) - x[1:])
        m[f] = zm[0, 0] if first_only else (zm.diagonal() if diagonal_only else zm)
    return m, v

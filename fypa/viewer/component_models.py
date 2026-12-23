# Adapted from FYTA fyta/bodies.py at be1b92b for FYPA display and controls.
# AGPL-3.0-or-later. See NOTICE.
"""Resolve and place component bodies in FYPA board coordinates."""

from pathlib import Path
import os
import logging
import re
import numpy as np
from shapely.geometry import Polygon, box
from fypa.altium.extract import embedded_models
from fypa.safe_paths import on_other_share
from fypa.viewer.step_model import placement_matrix, prefetch, read_step
from fypa.viewer.realistic import _tris
from fypa.viewer.lit_surface import flat_vertices, wall_vertices, with_colours, STRIDE

_VAR = re.compile(r"\$\{([^}]+)\}|\$\(([^)]+)\)")

# KICAD9_3DMODEL_DIR, KICAD_USER_3DMODEL_DIR, KISYS3DMOD, KICAD8_3RD_PARTY, ...
_KICAD_MODEL_VAR = re.compile(r"KICAD\w*_3DMODEL_DIR|KISYS3DMOD|KICAD\w*_3RD_PARTY")


class Cancelled(Exception):
    """Raised by a :func:`component_meshes` progress callback to stop it."""


#: Triangles of all the placed models together, about 1.5 GB of vertices. The
#: components past it are drawn as extruded outlines.
MAX_PLACED_TRIANGLES = 10_000_000
MAX_BODIES = 200_000
_MAX_CANDIDATES = 200


def _kicad_model_dirs(name: str) -> list[Path]:
    """Folders a KiCad ``${name}`` may mean: the environment, then KiCad's
    standard install folders (newest first)."""
    if not _KICAD_MODEL_VAR.fullmatch(name):
        # Only KiCad's own names: a design must not be able to put any other
        # environment variable (a password, say) into a path.
        return []
    out = []
    if os.environ.get(name):
        out.append(Path(os.environ[name]))
    if name.endswith("3DMODEL_DIR"):
        for root in (
            os.environ.get("ProgramFiles", r"C:\Program Files"),
            "/usr/share",
            "/Applications/KiCad/KiCad.app/Contents/SharedSupport",
        ):
            base = Path(root) / "KiCad"
            if base.is_dir():
                for ver in sorted(base.iterdir(), reverse=True):
                    out.append(ver / "share" / "kicad" / "3dmodels")
            out.append(Path(root) / "kicad" / "3dmodels")
    return out


def resolve_model_path(model: str, design_dir: Path) -> Path | None:
    """The STEP file a model reference names, or None. Variables are
    expanded; a ``.wrl`` / ``.wrz`` (KiCad's render-only meshes) is looked
    for as ``.step`` / ``.stp``; a bare file name is looked for beside the
    design."""
    if not model:
        return None
    # Absolute, so ${KIPRJMOD} expands to a path the joins below leave alone
    # (a relative design folder was joined on twice).
    design_dir = Path(design_dir).absolute()
    candidates: list[str] = [model]
    folders: list[str | Path] = [design_dir]
    done: set[str] = set()
    for m in _VAR.finditer(model):
        name = m.group(1) or m.group(2)
        if m.group(0) in done:
            continue
        done.add(m.group(0))
        if name == "KIPRJMOD":
            values = [str(design_dir)]
        else:
            values = [str(d) for d in _kicad_model_dirs(name)]
            folders += values
        candidates = [c.replace(m.group(0), v)
                      for c in candidates for v in values][:_MAX_CANDIDATES] or candidates
    paths: list[Path] = []
    for c in candidates:
        if on_other_share(c, *folders):
            continue
        p = Path(c)
        if not p.is_absolute():
            p = design_dir / p
        stem = p.with_suffix("")
        if p.suffix.lower() in (".step", ".stp"):
            paths.append(p)
        paths.extend(
            (
                stem.with_suffix(".step"),
                stem.with_suffix(".stp"),
                stem.with_suffix(".STEP"),
                stem.with_suffix(".STP"),
            )
        )
        paths.append(design_dir / p.name)
    for p in paths:
        if p.suffix.lower() in (".step", ".stp") and p.is_file():
            return p
    return None


def _turn(rot_deg: float) -> tuple[float, float]:
    return float(np.cos(np.radians(rot_deg))), float(np.sin(np.radians(rot_deg)))


def _place(local_xyz: np.ndarray, cx: float, cy: float, rot_deg: float, bottom: bool) -> np.ndarray:
    """Part frame -> board XY (z stays height above the mounting face). A
    bottom-side part is seen through the board: its x is mirrored first."""
    v = np.array(local_xyz, dtype=np.float64)
    if bottom:
        v[:, 0] = -v[:, 0]
    c, s = _turn(rot_deg)
    x, y = v[:, 0].copy(), v[:, 1].copy()
    v[:, 0] = cx + c * x - s * y
    v[:, 1] = cy + s * x + c * y
    return v


def _model(mesh, rec, component, bottom):
    xyz = mesh.vertices
    xf = rec.model_transform
    if rec.source.startswith("altium") and len(xf) >= 7:
        x, y, dz, rx, ry, rz, angle = xf[:7]
        m = placement_matrix(translate=(0.0, 0.0, dz), rotate_deg=(rx, ry, rz))
        xyz = xyz @ m[:3, :3].T + m[:3, 3]
        if bottom:
            xyz[:, 1] *= -1
        xyz = _place(xyz, x, y, angle, False)
    else:
        if len(xf) >= 9:
            dx, dy, dz, rx, ry, rz, sx, sy, sz = xf[:9]
            m = placement_matrix(
                translate=(dx, dy, dz), rotate_deg=(-rx, -ry, -rz), scale=(sx, sy, sz)
            )
            xyz = xyz @ m[:3, :3].T + m[:3, 3]
        xyz = _place(xyz, component.center.x, component.center.y, component.rotation_deg, bottom)
    if bottom:
        xyz[:, 2] *= -1
    triangles = xyz[mesh.triangles]
    normals = np.cross(triangles[:, 1] - triangles[:, 0], triangles[:, 2] - triangles[:, 0])
    normals /= np.maximum(np.linalg.norm(normals, axis=1, keepdims=True), 1e-20)
    out = np.zeros((len(triangles), 3, STRIDE), np.float32)
    out[:, :, :3] = triangles
    out[:, :, 3:6] = normals[:, None, :]
    # The model's own colours (sRGB per triangle, NaN where it gives none).
    rgb = mesh.colors
    if rgb is not None and len(rgb) == len(triangles):
        rgb = np.repeat(np.asarray(rgb, np.float32)[:, :3], 3, axis=0)
    else:
        rgb = None
    return with_colours(out.reshape(-1, STRIDE), rgb)


def _extrude(shape, low, high, bottom):
    z0, z1 = (-high, -low) if bottom else (low, high)
    triangles = _tris(shape)
    top = flat_vertices(triangles, z1)
    base = flat_vertices(triangles, z0)
    base[:, 5] = -1
    return with_colours(np.concatenate([top, base, wall_vertices(shape, z1, z0)]))


def _sources(extract):
    """``[(record, component, side, model source or None)]`` for each body
    of a fitted component."""
    out = []
    embedded = None
    for rec in getattr(extract, "component_bodies", ()):
        if not 0 <= rec.component_index < len(extract.pcb_components):
            continue
        comp = extract.pcb_components[rec.component_index]
        name = comp.designator
        if not name or name in getattr(extract, "not_fitted_designators", ()):
            continue
        source = None
        if rec.model:
            try:
                if rec.model.startswith("embedded:"):
                    if embedded is None:
                        embedded = {}  # not read again for each body if it fails
                        embedded = embedded_models(extract.pcbdoc_path)
                    source = embedded.get(rec.model.split(":", 1)[1])
                else:
                    source = resolve_model_path(rec.model, Path(extract.pcbdoc_path).parent)
            except Exception:
                logging.warning("Cannot find %s for %s", rec.model, name, exc_info=True)
        out.append((rec, comp, comp.layer_name.lower(), source or None))
    return out


def component_meshes(md, extract, progress=None):
    """``{designator: (side, vertices, approximate)}`` for the board's
    components: their 3D models placed on the board, or extruded outlines
    where a model is missing or unreadable. The vertices are lit-surface
    vertices with colours (:data:`fypa.viewer.lit_surface.COLOUR_STRIDE`
    wide): a model's own colours where its STEP file gives them.

    ``progress(stage, done, total)``, when given, is called as the work
    goes: stage ``"convert"`` while models not yet cached are converted
    (several at once), then ``"place"`` per body. It may raise
    :class:`Cancelled` to stop."""
    report = progress or (lambda *_: None)
    jobs = _sources(extract)
    try:
        prefetch([s for *_, s in jobs if s is not None],
                 on_progress=lambda done, total: report("convert", done, total))
    except Cancelled:
        raise
    except Exception:
        # read_step converts them one by one instead.
        logging.warning("Cannot convert 3D models in parallel", exc_info=True)
    parts = {}
    room = MAX_PLACED_TRIANGLES
    meshes = {}  # model source -> Mesh, or None when it cannot be read
    for i, (rec, comp, side, source) in enumerate(jobs):
        report("place", i, len(jobs))
        if i >= MAX_BODIES:
            logging.warning("Only the first %d component bodies are drawn", MAX_BODIES)
            break
        name = comp.designator
        bottom = side == "bottom"
        mesh = None
        if source is not None:
            ident = id(source) if isinstance(source, bytes | bytearray) else str(source)
            try:
                if ident not in meshes:
                    meshes[ident] = None
                    meshes[ident] = read_step(source)
                if meshes[ident] is not None:
                    room -= len(meshes[ident].triangles)
                    if room >= 0:
                        mesh = _model(meshes[ident], rec, comp, bottom)
            except Exception:
                logging.warning("Cannot load %s for %s", rec.model, name, exc_info=True)
        approximate = mesh is None
        if approximate and len(rec.outline) >= 3:
            poly = Polygon([(p.x, p.y) for p in rec.outline]).buffer(0)
            if poly.area:
                mesh = _extrude(
                    poly, rec.z_bottom_mm, max(rec.z_bottom_mm + 0.1, rec.z_top_mm), bottom
                )
        if mesh is not None:
            parts.setdefault(name, []).append((side, mesh, approximate))
    report("place", len(jobs), len(jobs))
    if room < 0:
        logging.warning("The components' 3D models have more than %d triangles; "
                        "the rest are drawn as outlines", MAX_PLACED_TRIANGLES)
    for c in md.get("components") or ():
        name = c.get("designator")
        if not name or name in parts or name in getattr(extract, "not_fitted_designators", ()):
            continue
        bounds = c.get("bbox")
        if bounds is not None and len(bounds) == 4:
            shape = box(*bounds)
            if shape.area:
                side = c.get("side", "top").lower()
                parts[name] = [(side, _extrude(shape, 0.0, 1.0, side == "bottom"), True)]
    return {
        name: (
            pieces[0][0],
            np.concatenate([m for _, m, _ in pieces]),
            any(a for _, _, a in pieces),
        )
        for name, pieces in parts.items()
    }

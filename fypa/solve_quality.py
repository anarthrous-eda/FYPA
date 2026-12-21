"""Solve quality labels shared by the CLI, properties form and reports."""

QUALITY_NOTES = {
    "accurate": (
        "Fine mesh (0.3 mm, 20 degrees). Allow more time and memory. "
        "Peak current density at a sharp corner or a small pad can still "
        "change with the mesh."
    ),
    "standard": (
        "Uses the advanced mesh settings (default 0.6 mm, 20 degrees). "
        "Peak current density at a sharp corner or a small pad can change "
        "with the mesh."
    ),
    "draft": (
        "Approximate. Coarser meshing can change drops, losses and via currents. "
        "On six DC test boards, supply drops of at least 0.1 mV differed from "
        "Accurate by up to 0.90%. Other boards can differ more. Peak current "
        "density and other hotspots are indicative only. "
        "Recheck critical results in Accurate."
    ),
}


def has_draft_result(*records: dict | None) -> bool:
    """Use the displayed result, including mixed-quality comparisons."""
    return any(((data or {}).get("mesher_config") or {}).get("quality") == "draft"
               for data in records)


def mesh_metadata(settings, config) -> dict | None:
    """Record the effective mesh and preserve Standard edits across presets."""
    if config is None:
        return None
    quality = getattr(settings, "quality", "standard")
    result = {
        "quality": quality,
        "minimum_angle_deg": config.minimum_angle,
        "maximum_size_mm": config.maximum_size,
        "adaptive_mesh": config.is_variable_density,
        "micro_scale": bool(getattr(settings, "micro_scale", False)),
    }
    if quality == "draft":
        result.update(width_refinement_factor=config.width_refinement_factor,
                      small_polygon_maximum_size_mm=config.small_polygon_maximum_size)
    if quality != "standard":
        result["standard_mesh"] = {
            "minimum_angle_deg": settings.mesh_min_angle_deg,
            "maximum_size_mm": settings.mesh_max_size_mm,
            "adaptive_mesh": settings.adaptive_mesh,
        }
    return result


def quality_note(quality: str, mesher: dict) -> str:
    """Describe the solved mesh, including manual Standard overrides."""
    if quality == "standard" and mesher.get("adaptive_mesh"):
        return (
            "Adaptive meshing is approximate. Coarser regions away from "
            "terminals can change voltage drops and local peak current density."
        )
    if quality == "standard" and (
        mesher.get("maximum_size_mm", 0.6) != 0.6
        or mesher.get("minimum_angle_deg", 20) != 20
    ):
        return (
            "Manual mesh settings. Check convergence of voltage drops and "
            "peak current density when changing the mesh."
        )
    return QUALITY_NOTES.get(quality, "")


def cuda_note(info: dict) -> str:
    """Explain the path taken for this result, even when reopened on another PC."""
    method = info.get("method") or ""
    if method.startswith("cudss"):
        note = "Experimental NVIDIA cuDSS in double precision."
        if "+cpu-adjoint" in method:
            note += " The sensitivity solve retried on the CPU."
        return note
    return {
        "small": "The system was below the CUDA size threshold. FYPA used the CPU.",
        "thermal": "The coupled thermal solve used the CPU.",
        "retry": "FYPA could not complete the CUDA solve and used the CPU. See the solve log.",
    }.get(info.get("cudss_skipped"), "")

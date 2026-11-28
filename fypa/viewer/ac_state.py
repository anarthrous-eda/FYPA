"""The window's AC setup: one :class:`fypa.acpdn.setup.AcSetup` per project,
loaded lazily, saved back into the project and the sidecar on every change,
and the cavity cache the plane solves share."""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)


class _AcStateMixin:

    def _ac_setup(self):
        """The AC setup of the current project (created on first use).

        Safe on a worker thread: no Qt. Restores from the design's sidecar
        the first time a project with no AC setup asks, and carries the old
        Impedance-tab per-rail inputs over once."""
        from fypa.acpdn.setup import AcSetup, migrate_from_viewer_settings

        proj = getattr(self, "_project", None)
        cached = getattr(self, "_ac_setup_cache", None)
        if cached is not None and cached[0] is proj:
            return cached[1]
        setup = AcSetup()
        if proj is not None:
            if not proj.ac_setup:
                try:
                    from fypa.viewer.setup_restore import \
                        restore_ac_from_sidecar
                    if restore_ac_from_sidecar(self):
                        log.info("AC setup restored from the setup sidecar")
                except Exception:  # noqa: BLE001
                    log.debug("AC sidecar restore failed", exc_info=True)
            setup = AcSetup.from_dict(proj.ac_setup)
            if migrate_from_viewer_settings(setup, proj.viewer_settings):
                proj.ac_setup = setup.to_dict()
        self._ac_setup_cache = (proj, setup)
        return setup

    def _ac_setup_changed(self, *, models: bool = False) -> None:
        """Persist the AC setup. ``models`` = a capacitor model or group
        changed, so the capacitor rows (which carry the resolved ESL / ESR)
        are rebuilt."""
        setup = self._ac_setup()
        proj = self._ensure_project() if hasattr(self, "_ensure_project") \
            else getattr(self, "_project", None)
        if proj is None:
            return
        if getattr(self, "_ac_setup_cache", (None,))[0] is not proj:
            self._ac_setup_cache = (proj, setup)
        proj.ac_setup = setup.to_dict()
        self._display_dirty = True
        try:
            from fypa.viewer.setup_restore import schedule_setup_save
            schedule_setup_save(self)
        except Exception:  # noqa: BLE001 - saving must never break an edit
            log.debug("AC sidecar save failed", exc_info=True)
        if models:
            self._invalidate_caps_cache()

    def _ac_cavity_cache(self):
        from fypa.acpdn.rail import CavityCache

        cache = getattr(self, "_ac_cavity_cache_obj", None)
        if cache is None:
            cache = self._ac_cavity_cache_obj = CavityCache()
        return cache

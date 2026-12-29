# Copied from FYSA fysa/gpu_preference.py at a1f55dc with names changed for FYPA.
# AGPL-3.0-or-later; see NOTICE.
"""On a PC with two graphics cards, ask Windows for the fast one.

Windows picks the card an OpenGL program draws with. Without a preference it
gives an installed FYPA the processor's built-in graphics where the screen is
connected to those, however good the other card is, and a large board in 3D is
then several times slower. The preference is the one Settings > System >
Display > Graphics sets, kept per program: a choice made there is left alone.
"""
from __future__ import annotations

import logging
import sys

log = logging.getLogger(__name__)

_KEY = r"Software\Microsoft\DirectX\UserGpuPreferences"
_HIGH_PERFORMANCE = "GpuPreference=2;"


def with_fast_card(current: str | None) -> str | None:
    """The preference to save over *current* (None: nothing saved), or None to
    leave it. Windows keeps other settings in the same text."""
    if current and "GpuPreference=" in current:
        return None
    return (current or "") + _HIGH_PERFORMANCE


def prefer_fast_card() -> None:
    """Save the preference for this program. It counts from the first OpenGL
    context on, so call this before there is one. Only a packaged FYPA: run
    from source, the program is Python itself, and every other script's too."""
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return
    import winreg
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _KEY, 0,
                                winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            try:
                current = str(winreg.QueryValueEx(key, sys.executable)[0])
            except FileNotFoundError:
                current = None
            value = with_fast_card(current)
            if value is not None:
                winreg.SetValueEx(key, sys.executable, 0, winreg.REG_SZ, value)
    except OSError as e:
        log.debug("Could not ask for the fast graphics card (%s)", e)

"""Help > About reports the altium-monkey version FYPA has loaded."""
from importlib.metadata import version

from fypa.viewer.app_menus import altium_monkey_version


def test_about_reports_installed_altium_monkey_version():
    assert altium_monkey_version() == version("altium-monkey")

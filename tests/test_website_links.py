"""The links to the website: the Help menu and the About dialog."""
from __future__ import annotations

import pytest

pytest.importorskip("PySide6")

from fypa.viewer import app_menus  # noqa: E402

SITE = "https://anarthrous-eda.github.io/fypa/"


@pytest.fixture(scope="module")
def qapp():
    import os
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    yield QApplication.instance() or QApplication([])


@pytest.fixture
def opened(monkeypatch):
    """The addresses handed to the browser, which is never started."""
    urls: list[str] = []
    monkeypatch.setattr(app_menus.QDesktopServices, "openUrl",
                        lambda url: urls.append(url.toString()) or True)
    return urls


def test_help_menu_opens_the_website_and_its_docs(qapp, opened):
    from PySide6.QtWidgets import QMainWindow, QMenu
    window = QMainWindow()
    app_menus._build_help_menu(window)
    menu = next(m for m in window.menuBar().findChildren(QMenu)
                if m.title() == "&Help")
    actions = {a.text().replace("&", ""): a for a in menu.actions()}
    actions["FYPA website"].trigger()
    actions["Online documentation"].trigger()
    assert opened == [SITE, SITE + "docs/"]


def test_about_links_to_the_website(qapp, monkeypatch):
    from PySide6.QtWidgets import QDialog, QLabel, QWidget
    texts: list[str] = []
    monkeypatch.setattr(
        QDialog, "exec",
        lambda self: texts.extend(w.text() for w in self.findChildren(QLabel)))
    parent = QWidget()
    app_menus._show_about_dialog(parent)
    assert any(f"href='{SITE}'" in text for text in texts)


def test_a_browser_that_will_not_open_shows_the_address(qapp, monkeypatch):
    shown: list[str] = []
    monkeypatch.setattr(app_menus.QDesktopServices, "openUrl", lambda url: False)
    monkeypatch.setattr(app_menus.QMessageBox, "warning",
                        lambda parent, title, text: shown.append(text))
    app_menus.open_web_page(None, SITE)
    assert SITE in shown[0]

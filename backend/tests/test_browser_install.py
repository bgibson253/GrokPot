"""Bundled browser setup must not modify the signed application's Python files."""
import sys
from agentdesk.runtime import browser


def test_preinstalled_playwright_only_downloads_the_user_browser(monkeypatch):
    monkeypatch.setattr(browser, 'installed', lambda: True)
    assert browser.install_commands() == [[sys.executable, '-m', 'playwright', 'install', 'chromium']]


def test_developer_environment_can_install_missing_playwright(monkeypatch):
    monkeypatch.setattr(browser, 'installed', lambda: False)
    assert browser.install_commands() == [[sys.executable, '-m', 'pip', 'install', 'playwright'],
                                          [sys.executable, '-m', 'playwright', 'install', 'chromium']]

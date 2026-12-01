"""Loaded for every test file. The browser tests start one Playwright driver and one browser per
engine on first use (test_browser.browser); this stops them when the run ends."""
import sys


def pytest_sessionfinish(session):
    tb = sys.modules.get("test_browser")
    if tb is not None and hasattr(tb, "stop_browsers"):
        tb.stop_browsers()

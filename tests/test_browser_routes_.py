"""Test browser route discovery and verification with fake page readings."""

import unittest
from unittest.mock import patch

from chexsa_engine.browser import browser_, routes_ as routes


def test_route_keys_keep_origin_boundaries():
    """A tab cannot silently change hosts, protocols or ports while planning."""
    home = "https://example.test/"
    assert routes.page_key("https://EXAMPLE.test") == home
    assert routes.same_site(home, home + "projects/active")
    for url in (
        "https://second.test/", "https://example.test:9000/", "http://example.test/",
        "https://user@example.test/", home + "?key=secret", home + "a#login", home + "%2Foutside",
        home + "a//b", home + "x/../y", home + "a\nb", "file:///demo", "javascript:alert(1)",
        "https://example.test:bad/", home + "a" * 150,
    ):
        assert not routes.same_site(home, url), url


def test_map_skips_risky_paths_and_misleading_labels():
    """An ordinary label cannot hide a logout, download or another site."""
    start = "https://example.test/"
    assert routes.eligible_link(start, start + "library", "Library")
    for path, name in (
        ("logout", "Next"), ("checkout/pay", "Home"), ("settings", "Delete account"),
        ("access/1234567890", "Private"), ("me", "test@example.com"), ("files", "Open\nSubmit"),
        ("", "Home"), ("docs", ""), ("new", "Sign out"), ("file.pdf", "File"),
    ):
        assert not routes.eligible_link(start, start + path, name)


def test_link_metadata_stays_local_and_requires_the_latest_reading():
    """A new snapshot invalidates the old link list, including on the same URL."""
    from unittest.mock import Mock

    tab = Mock()
    reading = {"controls": {
        7: {"role": "link", "name": "Docs", "states": {}},
        8: {"role": "button", "name": "Submit", "states": {}},
        9: {"role": "link", "name": "Locked", "states": {"disabled": True}},
    }}
    tree = [
        {"backendDOMNodeId": n, "properties": [{"name": "url", "value": {"value": "https://example.test/docs"}}]}
        for n in (7, 8, 9)
    ]
    with patch.object(browser_, "_observations", {tab: {"observation": reading, "tree": tree}}):
        assert browser_.page_links(tab, reading) == [(7, "Docs", "https://example.test/docs")]
        assert "https" not in str(reading)
        with unittest.TestCase().assertRaises(RuntimeError):
            browser_.page_links(tab, dict(reading))


def load_tests(loader, tests, pattern):
    """Run these plain functions with the existing unittest command."""
    return unittest.TestSuite(
        unittest.FunctionTestCase(function)
        for name, function in globals().items() if name.startswith("test_")
    )

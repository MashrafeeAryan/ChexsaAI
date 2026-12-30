"""Test browser route discovery and verification with fake page readings."""

import unittest
from unittest.mock import patch

from chexsa_engine.browser import routes_ as routes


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


def load_tests(loader, tests, pattern):
    """Run these plain functions with the existing unittest command."""
    return unittest.TestSuite(
        unittest.FunctionTestCase(function)
        for name, function in globals().items() if name.startswith("test_")
    )

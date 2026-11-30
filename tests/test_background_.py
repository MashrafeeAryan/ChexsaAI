"""Check background website tasks without using any real accounts."""

import unittest
from unittest.mock import Mock, patch

import background_


def test_source_origin_uses_the_real_host_and_port():
    """Similar-looking domains and distinct ports are separate approved sources."""
    assert background_.source_origin("https://EXAMPLE.test/class#next") == (
        "https", "example.test", 443
    )
    assert background_.source_origin("https://example.test:8443/") != (
        "https", "example.test", 443
    )
    for invalid in ("file:///notes", "https://name:secret@example.test/", "https://test:0/",
                    "https://test\\\\@example.test/", "https://test/\\nelse"):
        with unittest.TestCase().assertRaises(ValueError):
            background_.source_origin(invalid)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(unittest.FunctionTestCase(test) for test in (
        test_source_origin_uses_the_real_host_and_port,
    ))

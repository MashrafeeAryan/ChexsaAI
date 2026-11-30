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


def test_open_source_refuses_an_external_sign_in_redirect():
    """A login screen must never be used as the requested source."""
    page = Mock(url="https://auth.example.test/sign-in")
    with unittest.TestCase().assertRaisesRegex(RuntimeError, "redirected"):
        background_.open_source(page, "https://example.test/work")
    page.goto.assert_called_once_with(
        "https://example.test/work", wait_until="domcontentloaded", timeout=15000
    )


def test_manual_sign_in_uses_the_background_profile_visibly():
    """Setup leaves login entry to the user and releases the profile afterward."""
    wait = Mock()
    with patch.object(background_, "background_tab") as tab:
        page = tab.return_value.__enter__.return_value
        message = background_.sign_in_background("https://example.test/class", wait=wait)
    tab.assert_called_once_with(visible=True, profile=None)
    page.goto.assert_called_once()
    wait.assert_called_once()
    tab.return_value.__exit__.assert_called_once()
    assert "verify access" in message


def test_open_source_refuses_a_sign_in_form_on_the_same_site():
    """Some services put their sign-in form at the usual source URL."""
    page = Mock(url="https://example.test/work")
    page.goto.return_value.ok = True
    page.locator.return_value.count.return_value = 1
    with unittest.TestCase().assertRaisesRegex(RuntimeError, "asking you to sign in"):
        background_.open_source(page, page.url)


def test_link_filter_keeps_same_origin_and_drops_fragments():
    """Only links back to the approved site can reach the report."""
    origin = background_.source_origin("https://example.test/work")
    assert background_.approved_link("https://example.test/item#info", origin) == "https://example.test/item"
    for url in ("https://else.example.test/item", "http://example.test/item", "javascript:alert(1)"):
        assert background_.approved_link(url, origin) is None


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(unittest.FunctionTestCase(test) for test in (
        test_source_origin_uses_the_real_host_and_port,
        test_open_source_refuses_an_external_sign_in_redirect,
        test_manual_sign_in_uses_the_background_profile_visibly,
        test_open_source_refuses_a_sign_in_form_on_the_same_site,
        test_link_filter_keeps_same_origin_and_drops_fragments,
    ))

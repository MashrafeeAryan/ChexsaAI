"""Run the site map on disposable pages in a fresh Chrome profile."""

from contextlib import contextmanager
from pathlib import Path
import json
import sys
from unittest.mock import patch

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chexsa_engine.browser import agent_, routes_


@contextmanager
def site():
    """Serve a small site inside Chrome. Every network request stays in the fixture."""
    pages = {
        "/": '<h1>Home</h1><nav><a href="/work">Work</a></nav>',
        "/work": '<h1>Work</h1><a href="/work/drafts">Drafts</a><a href="/">Home</a>',
        "/work/drafts": '<h1>Drafts</h1><button>Submit</button><a href="/">Home</a>',
    }
    requests = []

    def respond(route):
        """Return local HTML only for the expected origin."""
        from urllib.parse import urlsplit

        target = urlsplit(route.request.url)
        assert target.netloc == "map.test"
        requests.append(target.path)
        route.fulfill(status=200, content_type="text/html", body=pages.get(target.path, "<h1>Missing</h1>"))

    with sync_playwright() as runtime:
        chrome = runtime.chromium.launch(channel="chrome", headless=True)
        try:
            context = chrome.new_context(service_workers="block", accept_downloads=False)
            context.route("**/*", respond)
            page = context.new_page()
            page.goto("https://map.test/")
            yield {"page": page, "playwright": runtime}, pages, requests
        finally:
            chrome.close()


def follow_example(state, pages, requests):
    """Learn two distinct pages and return to Home before testing a two-hop route."""
    tab = state["page"]
    with (
        patch.object(agent_, "choose_engine", side_effect=AssertionError("No routing call allowed")),
        patch.object(agent_, "get_reply", side_effect=AssertionError("No planning call allowed")),
    ):
        first = json.loads(agent_.run_auto_agent("/map", {}, state, {}))
        assert first["routes"], first
        first_id = first["routes"][0]["id"]
        assert requests == ["/"]
        assert json.loads(agent_.run_agent("/go " + first_id, state))["verified"]
        assert json.loads(agent_.run_agent("/verify " + first_id, state))["verified"]
        tab.goto("https://map.test/")

        row = json.loads(agent_.run_agent("/map drafts", state))["routes"][0]
        assert row["via"] == ["Work", "Drafts"]
        assert len(json.loads(agent_.run_agent("/preview " + row["id"], state))["steps"]) == 2
        result = json.loads(agent_.run_agent("/go " + row["id"], state))
        assert result["verified"] and result["steps"] == 2
        assert state["last_metrics"]["model_calls"] == 0
        assert requests == ["/", "/work", "/", "/work", "/work/drafts"], requests
        assert tab.locator("h1").inner_text() == "Drafts"
        tab.locator("h1").evaluate("node => node.textContent = 'Sign in'")
        assert not json.loads(agent_.run_agent("/verify " + row["id"], state))["verified"]


def main():
    """Exercise site-independent routes without live accounts or API calls."""
    with site() as resources:
        follow_example(*resources)
    print("PASS: mapped, previewed, followed and independently verified a real Chrome route.")


if __name__ == "__main__":
    main()

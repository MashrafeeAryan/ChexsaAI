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


def mcp_example():
    """Connect an external MCP client to disposable Chrome using a loopback-only site."""
    import asyncio
    from functools import partial
    from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
    from tempfile import TemporaryDirectory
    from threading import Thread
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def check(start):
        """Navigate across the real stdio transport and confirm the expected new page."""
        script = Path(__file__).resolve().parents[1] / "mcp_server_.py"
        config = StdioServerParameters(command=sys.executable, args=[str(script), "--map-start", start])
        async with stdio_client(config) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                listed = await session.list_tools()
                assert len(listed.tools) == 4
                found = await session.call_tool("map_site", {"query": "Library"})
                assert not found.isError, found.content
                data = found.structuredContent
                assert data["matches"] == 1 and data["heading"] == "Home", data
                args = {"route_id": data["routes"][0]["id"]}
                for tool in ("preview_route", "follow_route", "verify_arrival"):
                    result = await session.call_tool(tool, args)
                    assert not result.isError, result.content
                    if tool != "preview_route":
                        assert result.structuredContent["verified"]
                for bad in (args, {"route_id": "https://different.test/"}, {"route_id": "Home"}):
                    denied = await session.call_tool("follow_route", bad)
                    assert denied.isError
                result = await session.call_tool("map_site", {})
                assert result.structuredContent["current"] == "/library/"

    with TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "library").mkdir()
        (root / "index.html").write_text(
            '<h1>Home</h1><a href="/library/">Library</a><script>location="/blocked"</script>'
            '<img src="/pixel"><a href="https://elsewhere.test/">External</a>', encoding="utf-8",
        )
        (root / "library" / "index.html").write_text("<h1>Library</h1>", encoding="utf-8")
        handler = partial(SimpleHTTPRequestHandler, directory=directory)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as http:
            thread = Thread(target=http.serve_forever, daemon=True)
            thread.start()
            try:
                asyncio.run(asyncio.wait_for(check(f"http://127.0.0.1:{http.server_port}/"), timeout=45))
            finally:
                http.shutdown()
                thread.join(timeout=3)
    print("PASS: real MCP client and separate Chrome profile, no accounts or file tools.")


def main():
    """Exercise site-independent routes without live accounts or API calls."""
    with site() as resources:
        follow_example(*resources)
        check_changes(*resources)
    print("PASS: mapped, previewed, followed and independently verified a real Chrome route.")


def check_changes(state, pages, requests):
    """Reject stale, deceptive or interrupted paths without sending navigation twice."""
    from threading import Event

    tab = state["page"]
    for replacement in (
        'node => node.href = "/different"',
        'node => node.textContent = "Changed"',
        'node => node.setAttribute("download", "")',
        'node => node.setAttribute("target", "_blank")',
        'node => node.after(node.cloneNode(true))',
        'node => node.replaceWith(document.createElement("button"))',
    ):
        tab.goto("https://map.test/")
        ticket = routes_.browser_map(state)["routes"][0]["id"]
        tab.locator("a").evaluate(replacement)
        try:
            routes_.navigate(state, ticket)
        except RuntimeError:
            pass
        else:
            raise AssertionError(replacement)
        assert tab.url == "https://map.test/" and requests[-1] == "/"

    tab.goto("https://map.test/")
    ticket = routes_.browser_map(state)["routes"][0]["id"]
    tab.reload()
    try:
        routes_.navigate(state, ticket)
    except RuntimeError:
        pass
    else:
        raise AssertionError("Reloaded document accepted a stale route.")

    token = routes_.browser_map(state)["routes"][0]["id"]
    event = Event()
    event.set()
    try:
        routes_.navigate(dict(state, _cancel=event), token)
    except InterruptedError:
        pass
    else:
        raise AssertionError("Cancelled navigation ran.")
    assert tab.url == "https://map.test/"


if __name__ == "__main__":
    if "--mcp" in sys.argv:
        mcp_example()
    else:
        main()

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
        assert target.netloc in ("map.test", "office.test")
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


def check_link_search(state, pages, requests):
    """Find a document from its site home without being given a document URL."""
    from chexsa_engine.browser import llm_
    from unittest.mock import Mock
    from types import SimpleNamespace
    import re

    def choose(**kwargs):
        """Choose each link by the label Chrome actually showed in the model input."""
        payload = json.loads(kwargs["messages"][-1]["content"])
        view = payload["page"]
        name = next(steps)
        if isinstance(name, dict):
            action = name
        elif name:
            displayed = view["elements"] + "\n" + view.get("search", {}).get("elements", "")
            match = re.search(r'^\[(\d+)\] link "' + name + '"', displayed, re.M)
            assert match, displayed
            action = {"action": "follow_link", "backend_node_id": int(match[1])}
        else:
            assert "Due Friday" in json.dumps(view), view
            action = {"action": "reply", "text": "Due Friday"}

        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(action)))])

    client = Mock()
    client.chat.completions.create.side_effect = choose
    pages["/"] = '<h1>Dashboard</h1><a href="/projects">Projects</a>'
    pages["/projects"] = '<h1>Projects</h1><a href="/roadmap">Roadmap</a>'
    pages["/roadmap"] = '<h1>Release plan</h1><p>Due Friday</p>'
    requests.clear()
    state["page"].goto("https://map.test/")

    steps = iter(["Projects", "Roadmap", None])
    with patch.object(llm_, "model_client", return_value=(client, "script")):
        assert agent_.run_agent("When is the roadmap due?", state) == "Due Friday"
    assert requests == ["/", "/projects", "/roadmap"], requests

    # A tool can ask for a missing page. Only the address Chrome reached is returned.
    page = state["page"]
    page.goto("https://map.test/")
    steps = iter(["Projects", "Roadmap", {"action": "found"}])
    with patch.object(llm_, "model_client", return_value=(client, "script")):
        found = routes_.locate_page(state, "Find my roadmap", lambda url: url.endswith("/roadmap"))
        assert found == ("https://map.test/roadmap", "")

    for proposal in (
        {"action": "found", "url": "https://map.test/other"},
        {"action": "click", "backend_node_id": 12},
        {"action": "type", "backend_node_id": 12, "text": "Change"},
        {"action": "batch", "actions": [{"action": "click", "backend_node_id": 12}]},
        {"action": "submit"},
        {"action": "navigate", "url": "https://other.test/"},
        {"action": "follow_link", "backend_node_id": -1},
    ):
        steps = iter([proposal])
        with patch.object(llm_, "model_client", return_value=(client, "script")):
            try:
                routes_.locate_page(state, "Find a plan", lambda url: True)
            except RuntimeError:
                pass
            else:
                raise AssertionError(proposal)
        assert page.url == "https://map.test/roadmap"

    steps = iter([{"action": "found"}])
    with patch.object(llm_, "model_client", return_value=(client, "script")):
        url, question = routes_.locate_page(state, "Find a bill", lambda url: False)
        assert not url and question

    # On a second domain the right link is buried below 80 unrelated buttons.
    pages["/office"] = '<h1>Office</h1>' + "".join(f"<button>Row {i}</button>" for i in range(80))
    pages["/office"] += '<a href="/billing">Statements</a>'
    pages["/billing"] = '<h1>Statements</h1><a href="/april">April</a>'
    pages["/april"] = '<h1>April invoice</h1><p>Due Friday</p>'
    steps = iter([{"action": "find_elements", "query": "Statements"}, "Statements", "April", None])
    requests.clear()
    with (
        patch.dict("os.environ", {"CHEXSA_SITES": '{"Office":"https://office.test/office"}'}),
        patch.object(llm_, "model_client", return_value=(client, "script")),
    ):
        answer = agent_.run_agent("Open Office and find the April invoice deadline", state)
        assert answer == "Due Friday"
        assert requests == ["/office", "/billing", "/april"], requests
        assert state["page"].url == "https://office.test/april"
        assert page.url == "https://map.test/roadmap"

    # Run the same browser search for a tool that needs one exact page.
    pages["/"] = '<h1>Home</h1><a href="/biology">Biology</a>'
    pages["/biology"] = '<h1>Biology</h1><a href="/courses/2/assignments/4">Cells</a>'
    pages["/courses/2/assignments/4"] = '<h1>Cells</h1><button>Submit</button>'
    pages["/courses/1/assignments/5"] = "<h1>Unrelated work</h1>"
    page.goto("https://map.test/courses/1/assignments/5")
    requests.clear()

    steps = iter(["Biology", "Cells", {"action": "found"}])
    with (
        patch.dict("os.environ", {"CANVAS_URL": "https://map.test", "CANVAS_TOKEN": ""}),
        patch.object(llm_, "model_client", return_value=(client, "script")),
    ):
        answer = agent_.run_agent("Open my Biology Cells assignment in Canvas", state)
        assert answer == "Opened https://map.test/courses/2/assignments/4", answer
        assert requests == ["/", "/biology", "/courses/2/assignments/4"], requests
        assert page.url.endswith("/assignments/5")
        assert state["page"].url.endswith("/assignments/4")
        assert "_canvas_review" not in state

    # A deadline question can be answered from a list without an assignment API token.
    pages["/"] = '<h1>Dashboard</h1><a href="/classes">Classes</a>'
    pages["/classes"] = '<h1>Classes</h1><a href="/science">Biology</a>'
    pages["/science"] = '<h1>Biology</h1><p>Cells lab: Due Friday</p>'
    requests.clear()
    steps = iter(["Classes", "Biology", None])
    with (
        patch.dict("os.environ", {"CANVAS_URL": "https://map.test", "CANVAS_TOKEN": ""}),
        patch.object(llm_, "model_client", return_value=(client, "script")),
        patch.object(agent_, "canvas_command", side_effect=AssertionError("No assignment tool needed")),
    ):
        answer = agent_.run_agent("Open Canvas and see what Biology homework is due", state)
        assert answer == "Due Friday"
        assert requests == ["/", "/classes", "/science"], requests

    # Replacing a link with a look-alike must not retarget a decision.
    page.goto("https://map.test/")
    reading = agent_.read_page(page)
    target = next(iter(reading["controls"]))
    page.locator("a").evaluate("link => link.replaceWith(link.cloneNode(true))")
    try:
        routes_.follow_link(page, reading, target)
    except RuntimeError:
        pass
    else:
        raise AssertionError("The browser followed a replacement link.")
    assert requests[-1] == "/"


def check_unclear_pages(state, pages, requests):
    """Avoid guessing between similar results or accepting a changed page."""
    from chexsa_engine.browser import llm_

    page = state["page"]
    pages["/"] = '<h1>Orders</h1><a href="/a">April</a><a href="/b">April</a>'
    page.goto("https://map.test/")
    requests.clear()

    def choose_first(request, reading, *args, **kwargs):
        """Ask for the first link even though the second one has the same name."""
        target = next(iter(reading["controls"]))
        return {"action": "follow_link", "backend_node_id": target}

    with patch.object(llm_, "get_reply", side_effect=choose_first):
        try:
            routes_.locate_page(state, "Find April's bill", lambda url: True)
        except RuntimeError as error:
            assert "Which one" in str(error), error
        else:
            raise AssertionError("The browser guessed between two identical choices.")
        assert not requests

    def change_during_reply(*args, **kwargs):
        """Simulate a site updating the item while the model was deciding."""
        page.locator("h1").evaluate("heading => heading.textContent = 'New order'")
        return {"action": "found"}

    with patch.object(llm_, "get_reply", side_effect=change_during_reply):
        url, question = routes_.locate_page(state, "Find my order", lambda url: True)
        assert not url and question
        assert not requests


def main():
    """Exercise site-independent routes without live accounts or API calls."""
    with site() as resources:
        follow_example(*resources)
        check_changes(*resources)
        check_link_search(*resources)
        check_unclear_pages(*resources)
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
        'node => {const edit = document.createElement("input"); node.after(edit); edit.value = "Unsent";}',
        'node => {const d = document.createElement("dialog"); node.after(d); d.showModal();}',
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


def timed_trip(state, mapped, tokenizer):
    """Run the regular prompt builder or the named route against the same starting page."""
    from time import perf_counter
    from chexsa_engine.browser import llm_
    from types import SimpleNamespace
    from unittest.mock import Mock
    import re

    page = state["page"]
    page.goto("https://map.test/")
    calls = []

    def choose(**kwargs):
        """Use only the control IDs in the real prompt, then check what Chrome reached."""
        history = json.loads(kwargs["messages"][-1]["content"])
        shown = history["page"]
        if page.url.endswith("/work/drafts"):
            assert shown["url"] == page.url and page.locator("h1").inner_text() == "Drafts"
            action = {"action": "reply", "text": "Drafts opened."}
        else:
            name = "Work" if page.url.endswith("/") else "Drafts"
            match = re.search(r'^\[(\d+)\] link "' + name + '"', shown["elements"], re.M)
            assert match, shown["elements"][:240]
            action = {"action": "click", "backend_node_id": int(match[1])}
        reply = json.dumps(action)
        calls.append(([entry["content"] for entry in kwargs["messages"]], reply))
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])

    client = Mock()
    client.chat.completions.create.side_effect = choose
    with patch.object(llm_, "model_client", return_value=(client, "script")):
        start = perf_counter()
        session = state if mapped else {"page": page, "playwright": state["playwright"]}
        answer = agent_.run_agent('Go to "Drafts".', session)
        elapsed = perf_counter() - start

    assert page.url == "https://map.test/work/drafts" and page.locator("h1").inner_text() == "Drafts"
    assert len(calls) == session["last_metrics"]["model_calls"] == (0 if mapped else 3)
    if mapped:
        assert answer == "Opened and verified Drafts at /work/drafts."
        assert session["last_metrics"]["outcome"] == "verified"
    else:
        assert answer == "Drafts opened."
    return {
        "seconds": elapsed, "calls": len(calls), "verified": 1,
        "input_tokens": sum(len(tokenizer.encode(msg).ids) for messages, _ in calls for msg in messages),
        "output_tokens": sum(len(tokenizer.encode(reply).ids) for _, reply in calls),
    }


def benchmark():
    """Compare repeat navigation on a site with many controls and report first-use cost separately."""
    import argparse
    from statistics import median
    from time import perf_counter
    from tokenizers import Tokenizer

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--benchmark", action="store_true")
    parser.add_argument("--tokenizer", type=Path, required=True)
    parser.add_argument("--repeat", type=int, default=5, choices=range(1, 21))
    args = parser.parse_args()
    tokenizer = Tokenizer.from_file(str(args.tokenizer))
    with site() as (state, pages, requests):
        page = state["page"]
        for path in pages:
            pages[path] += "".join(f"<button>Open row {n}</button>" for n in range(200))
        # Put the actual destinations ahead of the long, unrelated list on both runs.
        pages["/"] = pages["/"].replace("<nav>", "").replace("</nav>", "")
        page.reload()
        start = perf_counter()
        for label in ("Work", "Drafts"):
            edge = routes_.browser_map(state, label)["routes"][0]
            assert routes_.navigate(state, edge["id"])["verified"]
        print("Discovery (local seconds, includes two visits):", round(perf_counter() - start, 3))

        runs = {"scripted_loop": [], "known_route": []}
        for index in range(args.repeat):
            for mapped in ((False, True) if index % 2 == 0 else (True, False)):
                requests.clear()
                sample = timed_trip(state, mapped, tokenizer)
                assert requests == ["/", "/work", "/work/drafts"], requests
                runs["known_route" if mapped else "scripted_loop"].append(sample)
        for name, results in runs.items():
            print(json.dumps({
                "version": name, "attempts": len(results),
                "median_ms": round(median(item["seconds"] for item in results) * 1000, 1),
                "totals": {key: sum(item[key] for item in results) for key in results[0]},
            }))


if __name__ == "__main__":
    if "--benchmark" in sys.argv:
        benchmark()
    elif "--mcp" in sys.argv:
        mcp_example()
    else:
        main()

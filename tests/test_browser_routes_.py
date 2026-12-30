"""Test browser route discovery and verification with fake page readings."""

import unittest
from unittest.mock import patch

from chexsa_engine.browser import agent_, browser_, routes_ as routes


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


HOME = "https://example.test/"


def test_map_replaces_outdated_links_and_stays_bounded():
    """Old IDs never enter the graph, and revisiting a page replaces its old edges."""
    state = {"page": object()}
    reading = {"url": HOME}
    link = (73127, "Help", HOME + "help")
    book = routes.remember_page(state, reading, [link, link, (8, "Info", HOME + "info")])
    assert book["pages"][HOME]["links"] == [("Info", HOME + "info")]
    assert "73127" not in str(book)
    routes.remember_page(state, reading, [link])
    assert book["pages"][HOME]["links"] == [("Help", HOME + "help")]
    for index in range(52):
        routes.remember_page(state, {"url": HOME + str(index)}, [])
    assert len(book["pages"]) == 48 and HOME not in book["pages"]
    routes.remember_page(state, {"url": HOME + "?token=X"}, [])
    assert "_site_map" not in state


def reading(path, name, doc=1):
    """Create a fake page with one top-level heading, without connecting to a website."""
    return {"url": HOME + path, "headings": [{"level": 1, "title": name}], "document_id": doc}


def test_destination_needs_one_exact_heading_and_url():
    """A redirect, partial text or duplicate heading cannot confirm arrival."""
    page = reading("work", "My  work")
    assert routes.arrived(page, HOME + "work", "My work")
    assert not routes.arrived(page, HOME + "other", "My work")
    assert not routes.arrived(page, HOME + "work", "work")
    page["headings"].append({"level": 1, "title": "My work"})
    assert not routes.arrived(page, HOME + "work", "My work")
    assert not routes.landmark(reading("", "private@example.com"))


def example_map():
    """The example contains two routes to Drafts and a loop back to Home."""
    state = {"page": object()}
    routes.remember_page(state, reading("", "Home"), [
        (1, "Mail", HOME + "mail"), (2, "Shortcut", HOME + "drafts"),
    ])
    book = routes.remember_page(state, reading("mail", "Mail"), [
        (3, "Home", HOME), (4, "Drafts", HOME + "drafts"), (5, "Inbox", HOME + "inbox"),
    ])
    return state, book


def test_shortest_routes_avoid_cycles_and_unconfirmed_intermediate_pages():
    """Prefer a direct link and stop a plan before a page with no known heading."""
    _, book = example_map()
    paths = list(routes.paths_from(book, HOME))
    assert [[edge[1] for edge in path] for path in paths] == [["Mail"], ["Shortcut"], ["Mail", "Inbox"]]
    book["pages"][HOME + "mail"]["heading"] = None
    assert len(list(routes.paths_from(book, HOME))) == 2


def test_route_length_is_bounded_even_on_large_sites():
    """A cycle or long side path cannot turn one request into endless browsing."""
    state = {"page": object()}
    for index in range(9):
        book = routes.remember_page(state, reading(str(index), "Page"), [(index, "Next", HOME + str(index + 1))])
    assert max(map(len, routes.paths_from(book, HOME + "0"))) == 5


def test_route_search_limits_results_and_expires_old_tickets():
    """A site with many links can be searched without sending all of them."""
    book = routes.remember_page({"page": object()}, reading("", "Home"), [
        (id_, f"Item {id_}", HOME + f"details/{id_}") for id_ in range(28)
    ])
    first = routes.list_routes(book, HOME)
    assert first["matches"] == 28 and first["next"] == len(first["routes"]) == 12
    tickets = set(book["tickets"])
    second = routes.list_routes(book, HOME, offset=12)
    assert second["next"] == 24 and not tickets.intersection(book["tickets"])
    result = routes.list_routes(book, HOME, "item 27")
    assert result["matches"] == 1 and result["routes"][0]["via"] == ["Item 27"]
    assert result["next"] is None and not result["routes"][0]["seen"]
    with unittest.TestCase().assertRaises(ValueError):
        routes.list_routes(book, HOME, offset=-1)


def test_preview_does_not_act_and_cannot_cross_tabs():
    """A guessed ID, switched tab, or newer reading invalidates the preview."""
    state, book = example_map()
    row = routes.list_routes(book, HOME, "Inbox")["routes"][0]
    ticket = row["id"]
    preview = routes.preview(state, ticket)
    assert [step["path"] for step in preview["steps"]] == ["/mail", "/inbox"]
    assert [step["seen"] for step in preview["steps"]] == [True, False]
    with unittest.TestCase().assertRaises(RuntimeError):
        routes.preview(dict(state, page=object()), ticket)
    routes.remember_page(state, reading("", "Home", 2), [])
    with unittest.TestCase().assertRaises(RuntimeError):
        routes.preview(state, ticket)


def test_map_does_not_open_other_pages():
    """Listing candidate destinations is local. The app makes no speculative visits."""
    from unittest.mock import Mock
    page = Mock()
    page.is_closed.return_value = False
    state = {"page": page}
    with (
        patch.object(routes, "read_page", return_value=reading("", "Home")),
        patch.object(routes, "page_links", return_value=[(6, "Help", HOME + "help")]),
    ):
        assert routes.browser_map(state)["routes"][0]["path"] == "/help"
        page.goto.assert_not_called()
        page.is_closed.return_value = True
        with unittest.TestCase().assertRaises(RuntimeError):
            routes.browser_map(state)
        assert "_site_map" not in state


def test_only_the_fresh_exact_link_can_be_confirmed():
    """Old IDs, duplicate links, renamed labels, and an altered href must stop the route."""
    from types import SimpleNamespace
    tab = SimpleNamespace(url=HOME)
    edge = (HOME, "Mail", HOME + "mail", "Mail")
    live = (21, "Mail", HOME + "mail")
    with patch.object(routes, "_node_call", return_value=True) as probe:
        assert routes.checked_link(tab, reading("", "Home"), [live], edge) == 21
        assert probe.call_args.args[1] == 21
        for changed in ([], [live, live], [(21, "Changed", live[2])], [(21, "Mail", HOME + "other")]):
            with unittest.TestCase().assertRaises(RuntimeError):
                routes.checked_link(tab, reading("", "Home"), changed, edge)
        assert probe.call_count == 1
        probe.return_value = False
        with unittest.TestCase().assertRaises(RuntimeError):
            routes.checked_link(tab, reading("", "Home"), [live], edge)


def test_multihop_rechecks_every_page_and_uses_a_ticket_once():
    """One request follows a confirmed route without asking for each click."""
    state, book = example_map()
    ticket = routes.list_routes(book, HOME, "inbox")["routes"][0]["id"]
    pages = [reading("", "Home"), reading("mail", "Mail"), reading("mail", "Mail"), reading("inbox", "Inbox")]
    with (
        patch.object(routes, "refresh", side_effect=[(page, []) for page in pages]),
        patch.object(routes, "checked_link") as guard,
        patch.object(routes, "_visit") as visit,
    ):
        result = routes.navigate(state, ticket)
        assert result["verified"] and result["steps"] == 2
        assert visit.call_count == guard.call_count == 2
        with unittest.TestCase().assertRaises(RuntimeError):
            routes.navigate(state, ticket)
        assert visit.call_count == 2


def test_changed_document_or_wrong_landing_never_replays_a_route():
    """Reject stale tickets before sending input, and stop on a sign-in screen."""
    for start, count in ((reading("", "Home", 12), 0), (reading("", "Home"), 1)):
        state, book = example_map()
        ticket = routes.list_routes(book, HOME, "Inbox")["routes"][0]["id"]
        with (
            patch.object(routes, "refresh", side_effect=[(start, []), (reading("mail", "Sign in"), [])]),
            patch.object(routes, "checked_link"),
            patch.object(routes, "_visit") as visit,
        ):
            with unittest.TestCase().assertRaises(RuntimeError):
                routes.navigate(state, ticket)
            assert visit.call_count == count and "receipt" not in book and not book["tickets"]


def test_pending_input_and_midroute_changes_prevent_more_navigation():
    """No route can override a paused task, or continue through an unexpected dialog."""
    state, book = example_map()
    ticket = routes.list_routes(book, HOME, "inbox")["routes"][0]["id"]
    with patch.object(routes, "_visit") as visit, patch.object(routes, "checked_link"):
        for task in ({"status": "paused"}, {"status": "running"}, {"in_flight": {"action": "click"}}):
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "unfinished"):
                routes.navigate(dict(state, _browser_task=task), ticket)
        visit.assert_not_called()
        pages = [reading("", "Home"), reading("mail", "Mail"), reading("mail", "Please sign in")]
        with patch.object(routes, "refresh", side_effect=[(page, []) for page in pages]):
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "intermediate"):
                routes.navigate(state, ticket)
        visit.assert_called_once()


def test_verify_rechecks_the_live_result_without_another_visit():
    """A previous receipt cannot prove the user is still seeing the destination."""
    state, book = example_map()
    book["receipt"] = ("abc", HOME + "mail", "Mail")
    with (
        patch.object(routes, "refresh", side_effect=[(reading("mail", "Mail"), []), (reading("mail", "Denied"), [])]),
        patch.object(routes, "_visit") as visit,
    ):
        assert routes.verify(state, "abc")["verified"]
        assert not routes.verify(state, "abc")["verified"]
        with unittest.TestCase().assertRaises(RuntimeError):
            routes.verify(state, "abc")
        visit.assert_not_called()


def test_commands_accept_only_current_handles_and_can_forget_everything():
    """No arbitrary URLs, code, or extra actions can be supplied in place of a route."""
    state, book = example_map()
    ticket = routes.list_routes(book, HOME)["routes"][0]["id"]
    assert ticket in routes.map_command(state, ["/PREVIEW", ticket])
    for goal in (HOME, "bad", ticket + " and submit", ""):
        with unittest.TestCase().assertRaises(ValueError):
            routes.map_command(state, ["/verify", goal])
    assert routes.request_map(state, "/forget_map") == {"forgotten": True}
    assert "_site_map" not in state
    with unittest.TestCase().assertRaises(RuntimeError):
        routes.request_map(state, "/go", ticket)


def test_map_commands_bypass_models_and_keep_paused_tasks_intact():
    """Auto and browser mode both serve local commands without consuming a decision."""
    state, book = example_map()
    saved = {"status": "paused", "review_only": True}
    state["_browser_task"] = saved
    with (
        patch.object(agent_, "choose_engine", side_effect=AssertionError("router called")),
        patch.object(agent_, "get_reply", side_effect=AssertionError("planner called")),
        patch.object(routes, "refresh", return_value=(reading("", "Home"), [])),
    ):
        assert "Inbox" in agent_.run_auto_agent("/map inbox", {}, state, {})
        assert state["last_metrics"]["model_calls"] == 0
        ticket = next(iter(book["tickets"]))
        assert "/inbox" in agent_.run_agent("/preview " + ticket, state)
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "unfinished"):
            agent_.run_agent("/go " + ticket, state)
        assert state["_browser_task"] is saved
        assert "forgotten" in agent_.run_agent("/forget_map", state)


def test_the_map_learns_only_after_opt_in_and_clears_on_site_change():
    """Visiting a second page can teach a route without putting links in task history."""
    from unittest.mock import Mock

    state = {"page": Mock(), "playwright": object()}
    state["page"].is_closed.return_value = False
    with (
        patch.object(agent_, "_navigate"),
        patch.object(agent_, "read_page", return_value=reading("mail", "Mail")),
        patch.object(routes, "page_links", return_value=[(11, "Inbox", HOME + "inbox")]) as links,
    ):
        agent_._open_url_locally("Open", HOME + "mail", state)
        links.assert_not_called()
        book = routes.remember_page(state, reading("", "Home"), [(8, "Mail", HOME + "mail")])
        agent_._open_url_locally("Open", HOME + "mail", state)
        assert routes.list_routes(book, HOME, "Inbox")["routes"][0]["via"] == ["Mail", "Inbox"]
        assert "_site_map" not in str(state["_browser_task"])
        routes.learn_if_enabled(state, {"url": "https://different.test/"})
        assert "_site_map" not in state


def test_failed_arrival_cannot_teach_a_route_through_an_error_page():
    """Never use a sign-in page as the new expected heading for the next trip."""
    state, book = example_map()
    ticket = routes.list_routes(book, HOME, "inbox")["routes"][0]["id"]
    with (
        patch.object(routes, "refresh", side_effect=[(reading("", "Home"), []), (reading("mail", "Sign in"), [])]),
        patch.object(routes, "checked_link"),
        patch.object(routes, "_visit"),
    ):
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "Verified 0"):
            routes.navigate(state, ticket)
    assert not routes.list_routes(book, HOME, "inbox")["routes"]


def test_exact_names_require_a_single_known_destination():
    """An unknown link needs a deliberate ID. A duplicate needs an explicit path or ID."""
    state, book = example_map()
    with patch.object(routes, "refresh", return_value=(reading("", "Home"), [])):
        assert routes.preview(state, routes.named_route(state, "MAIL"))["steps"][0]["path"] == "/mail"
        for name in ("mai", "Inbox", "mail and send"):
            with unittest.TestCase().assertRaises(RuntimeError):
                routes.named_route(state, name)
        book["pages"][HOME]["links"].append(("Mail", HOME + "other"))
        with unittest.TestCase().assertRaises(RuntimeError):
            routes.named_route(state, "mail")


def test_agent_session_denies_redirects_scripts_files_and_other_origins():
    """MCP has no general URL fetch or form submission capability."""
    from unittest.mock import Mock

    for method, role, url in (
        ("GET", "document", "https://other.test/"), ("GET", "document", HOME + "logout"),
        ("POST", "document", HOME), ("GET", "script", HOME + "code"),
        ("GET", "document", HOME + "?token=secret"),
    ):
        route = Mock()
        route.request.method, route.request.resource_type, route.request.url = method, role, url
        routes.serve_document(route, HOME)
        route.abort.assert_called_once()
        route.fetch.assert_not_called()

    for status, kind in ((False, "text/html"), (True, "application/pdf"), (True, "text/html")):
        route = Mock()
        route.request.method, route.request.resource_type, route.request.url = "GET", "document", HOME
        reply = route.fetch.return_value
        reply.ok, reply.headers, reply.url = status, {"content-type": kind}, HOME
        routes.serve_document(route, HOME)
        assert route.fulfill.call_count == int(status and kind == "text/html")
        assert route.fetch.call_args.kwargs["max_redirects"] == 0
        reply.dispose.assert_called_once()


def test_sensitive_start_drops_a_previously_open_map():
    """A blocked path must be excluded as a source, too."""
    state, _ = example_map()
    for path in ("logout", "payment/checkout", "reset/token", "private/934758291847"):
        assert routes.remember_page(state, reading(path, "Account"), []) is None
        assert "_site_map" not in state
    assert routes.eligible_page("https://example.test")


def test_tab_switch_during_an_arrival_cannot_prove_completion():
    """Even an identical destination in another tab is outside the approved route."""
    state, book = example_map()
    ticket = routes.list_routes(book, HOME, "Mail")["routes"][0]["id"]

    def switched(page, url):
        """Switch tabs when the navigation leaves the original page."""
        state["page"] = object()

    with (
        patch.object(routes, "refresh", side_effect=[(reading("", "Home"), []), (reading("mail", "Mail"), [])]),
        patch.object(routes, "checked_link"),
        patch.object(routes, "_visit", side_effect=switched) as visit,
    ):
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "tab or site"):
            routes.navigate(state, ticket)
        visit.assert_called_once()
        assert "receipt" not in book


def test_map_refresh_asks_only_for_navigation_content():
    """A form with thousands of rows needs no row descriptions to find a link."""
    from unittest.mock import Mock

    page = Mock()
    page.is_closed.return_value = False
    with (
        patch.object(routes, "read_page", return_value=reading("", "Home")) as observe,
        patch.object(routes, "page_links", return_value=[]),
    ):
        assert routes.browser_map({"page": page})["routes"] == []
        observe.assert_called_once_with(page, map_only=True)


def test_known_route_reuses_only_this_requests_first_reading():
    """A freshly planned name can skip one scan. A later ticket still needs a new reading."""
    state, _ = example_map()
    pages = [(reading("", "Home"), []), (reading("mail", "Mail"), [])]
    with (
        patch.object(routes, "refresh", side_effect=pages) as read,
        patch.object(routes, "checked_link") as validate,
        patch.object(routes, "_visit") as visit,
    ):
        assert routes.request_map(state, "/go", "Mail")["verified"]
        assert read.call_count == 2
        validate.assert_called_once()
        visit.assert_called_once()


def test_cli_can_reach_later_matches_without_exposing_hidden_targets():
    """A terminal user should be able to follow the same next offset as an MCP client."""
    state = {}
    with patch.object(routes, "browser_map", return_value={"routes": []}) as show:
        routes.request_map(state, "/map", "+12 invoice history")
        show.assert_called_once_with(state, "invoice history", 12)
        for term in ("+abc", "+9.8", "+99999999999"):
            with unittest.TestCase().assertRaises(ValueError):
                routes.request_map(state, "/map", term)


def test_same_document_with_different_heading_cannot_reuse_an_old_ticket():
    """A sign-in overlay can change the task without changing the URL or Chrome document."""
    state, book = example_map()
    ticket = routes.list_routes(book, HOME, "Mail")["routes"][0]["id"]
    with patch.object(routes, "refresh", return_value=(reading("", "Session ended"), [])), patch.object(routes, "_visit") as visit:
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "document changed"):
            routes.navigate(state, ticket)
        visit.assert_not_called()


def test_exact_opted_in_goal_skips_both_engine_choice_and_model_planning():
    """Only one quoted navigation goal can use the map. Extra instructions need planning."""
    state, _ = example_map()
    assert routes.named_goal('Go to "Mail"', {}) is None
    for message in ('Go to "Mail" and send', 'Go to "Mail" then save', 'Open Mail', 'Go to ""'):
        assert routes.named_goal(message, state) is None

    with (
        patch.object(agent_, "choose_engine", side_effect=AssertionError("unexpected router call")),
        patch.object(agent_, "get_reply", side_effect=AssertionError("unexpected planner call")),
        patch.object(routes, "open_named", return_value={"page": "/mail", "heading": "Mail"}) as go,
    ):
        assert agent_.run_auto_agent('Go to "Mail".', {}, state, {}) == "Opened and verified Mail at /mail."
        go.assert_called_once_with(state, "Mail")


def load_tests(loader, tests, pattern):
    """Run these plain functions with the existing unittest command."""
    return unittest.TestSuite(
        unittest.FunctionTestCase(function)
        for name, function in globals().items() if name.startswith("test_")
    )

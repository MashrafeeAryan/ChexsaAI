"""Build a short-lived navigation map from pages Chexsa actually sees."""

from collections import deque
import json
import re
from secrets import token_hex
from playwright.sync_api import Error as BrowserError
from urllib.parse import urlsplit

from chexsa_engine.browser.browser_ import _node_call, page_links, read_page
from app_runtime_ import check_cancelled
from chexsa_engine.task_metrics_ import record_outcome, time_step


def page_key(url):
    """Accept simple web paths. Never store credentials, searches or fragments."""
    if not isinstance(url, str) or len(url) > 512 or not url.isascii():
        return None
    if any(char.isspace() or ord(char) < 32 for char in url) or any(c in url for c in "?#\\@"):
        return None
    try:
        address = urlsplit(url)
        if address.scheme not in ("https", "http") or not address.hostname or address.port == 0:
            return None
        if not re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?", address.netloc):
            return None
        if not re.fullmatch(r"/(?:[a-zA-Z0-9_-]{1,48}(?:/[a-zA-Z0-9_-]{1,48}){0,9}/?)?", address.path or "/"):
            return None
        if "//" in address.path:
            return None
        return address.scheme + "://" + address.netloc.lower() + (address.path or "/")
    except ValueError:
        return None


def same_site(source, destination):
    """A change of protocol, host, or port means a different map."""
    return bool(
        page_key(source) and page_key(destination)
        and urlsplit(source).netloc.lower() == urlsplit(destination).netloc.lower()
        and urlsplit(source).scheme == urlsplit(destination).scheme
    )


# Skip routes that look like account operations, downloads or one-time links.
_RISK = re.compile(
    r"(?:^|[^a-z])(?:log[-_ ]?(?:in|out)|sign[-_ ]?(?:in|out|up)|auth|oauth|sso|token|reset|"
    r"password|secret|invite|delete|remove|destroy|unsubscribe|submit|send|pay|purchase|checkout|"
    r"confirm|revoke|approve|accept|reject|cancel|withdraw|download|export|logout|disconnect)(?:$|[^a-z])",
    re.I,
)


def eligible_page(url):
    """Skip account commands and token-like paths, including on a session's first page."""
    if not page_key(url):
        return False
    path = urlsplit(url).path
    return not _RISK.search(path) and not re.search(r"[a-zA-Z0-9_-]{24,}|\d{8,}", path)


def eligible_link(source, destination, name):
    """Only offer short, plain navigation labels on the same site."""
    if not isinstance(name, str) or not 0 < len(name) <= 80:
        return False
    if name != " ".join(name.split()) or not name or "@" in name or "://" in name:
        return False
    return (
        same_site(source, destination) and page_key(source) != page_key(destination)
        and eligible_page(destination) and not _RISK.search(name)
        and not any(ord(char) < 32 or 0x202A <= ord(char) <= 0x202E for char in name)
    )


def landmark(reading):
    """Use one visible main heading as the evidence for a destination."""
    names = [" ".join(item["title"].split()) for item in reading.get("headings", []) if item["level"] == 1]
    if len(names) != 1 or not 0 < len(names[0]) <= 80 or "@" in names[0]:
        return None
    return names[0]


def arrived(reading, url, expected):
    """Both the address and the complete heading have to match."""
    return bool(expected and page_key(reading["url"]) == url and landmark(reading) == expected)


def remember_page(state, reading, links):
    """Record what is visible now, dropping old edges when a page is revisited."""
    url = page_key(reading["url"])
    page = state.get("page")
    book = state.get("_site_map")
    if not eligible_page(url) or page is None:
        state.pop("_site_map", None)
        return None
    if not book or book["tab"] is not page or not same_site(book["root"], url):
        book = {"root": url, "tab": page, "pages": {}, "tickets": {}}
        state["_site_map"] = book

    pages = book["pages"]
    if url not in pages and len(pages) >= 48:
        del pages[next(iter(pages))]

    # Keep names and destinations. Chrome IDs are valid only for this reading.
    exits = {}
    for _, label, destination in links:
        if eligible_link(url, destination, label):
            key = (label, page_key(destination))
            exits[key] = exits.get(key, 0) + 1

    pages[url] = {
        "links": [pair for pair, count in exits.items() if count == 1][:80],
        "heading": landmark(reading),
    }
    book["document"] = reading.get("document_id")
    book["tickets"].clear()
    return book


def paths_from(book, start):
    """Find the shortest known paths. Never guess what lies behind an unseen page."""
    queue = deque([(start, [])])
    visited = {start}
    while queue:
        source, path = queue.popleft()
        page = book["pages"][source]
        for label, destination in page["links"]:
            if destination in visited:
                continue
            visited.add(destination)
            heading = book["pages"].get(destination, {}).get("heading")
            route = [*path, (source, label, destination, heading)]
            yield route
            # A new link may be the last step. Earlier pages need known evidence.
            if heading and len(route) < 5:
                queue.append((destination, route))


def list_routes(book, source, query="", offset=0):
    """Return up to twelve routes, for example Mail > Inbox, with a fresh lookup ticket."""
    if not isinstance(query, str) or len(query) > 100 or type(offset) is not int or offset < 0:
        raise ValueError("Give a short search and a nonnegative whole-number offset.")
    query = query.strip().casefold()
    matches = []
    for route in paths_from(book, source):
        _, name, url, heading = route[-1]
        if query in " ".join((name, heading or "", urlsplit(url).path)).casefold():
            matches.append(route)

    tickets = book["tickets"]
    tickets.clear()
    rows = []
    for path in matches[offset:offset + 12]:
        ticket = token_hex(6)
        tickets[ticket] = (source, book["document"], path, book["pages"][source]["heading"])
        _, label, target, heading = path[-1]
        rows.append({
            "id": ticket, "via": [edge[1] for edge in path],
            "path": urlsplit(target).path, "expect": heading or label, "seen": bool(heading),
        })

    end = offset + len(rows)
    return {
        "version": 1, "site": urlsplit(source).netloc,
        "current": urlsplit(source).path, "heading": book["pages"][source]["heading"],
        "routes": rows, "matches": len(matches), "next": end if end < len(matches) else None,
    }


def lookup(state, ticket):
    """Accept only a handle returned by the newest map in this exact tab."""
    book = state.get("_site_map")
    if not book or book["tab"] is not state.get("page") or ticket not in book["tickets"]:
        raise RuntimeError("This route expired. Request a new map.")
    return book["tickets"][ticket]


def preview(state, ticket):
    """List the steps and expected evidence without opening a page."""
    _, _, path, _ = lookup(state, ticket)
    return {
        "id": ticket,
        "steps": [
            {"link": label, "path": urlsplit(url).path, "expect": heading or label, "seen": bool(heading)}
            for _, label, url, heading in path
        ],
    }


def refresh(state):
    """Read only the selected tab, leaving other tabs and the user profile alone."""
    check_cancelled(state)
    page = state.get("page")
    if page is None or page.is_closed():
        state.pop("_site_map", None)
        raise RuntimeError("Open a website first, then ask for a map.")
    reading = read_page(page, map_only=True)
    check_cancelled(state)
    links = page_links(page, reading)
    book = remember_page(state, reading, links)
    if not book:
        raise RuntimeError("Maps need a plain web address without a query or fragment.")
    return reading, links


def browser_map(state, query="", offset=0):
    """Return the current map as JSON-ready data. This operation sends no input."""
    reading, _ = refresh(state)
    return list_routes(state["_site_map"], page_key(reading["url"]), query, offset)


def checked_link(page, reading, links, edge):
    """Find the current ID again and require a plain visible link in the main document."""
    source, label, url, _ = edge
    if page_key(reading["url"]) != source or page.url != reading["url"]:
        raise RuntimeError("The starting page changed. Request a new map.")
    matches = [node for node, name, href in links if name == label and page_key(href) == url]
    if len(matches) != 1 or not eligible_link(source, url, label):
        raise RuntimeError("The link changed or is ambiguous. Request a new map.")

    # Resolve the fresh ID. Buttons, forms and links that open windows are outside this protocol.
    valid = _node_call(page, matches[0], """function(expected) {
        if (!this.isConnected || this.ownerDocument !== document || window !== window.top) return false;
        if (!this.matches('a[href]') || this.href !== expected) return false;
        // Navigation would discard edits. Check for local changes without reading any values into the map.
        if (document.querySelector('dialog[open], [aria-modal=true], [contenteditable=true]')) return false;
        for (const field of document.querySelectorAll('input, select, textarea')) {
            if (field.matches('input[type=hidden], input[type=submit], input[type=button]')) continue;
            if (field.tagName === 'SELECT') {
                const options = Array.from(field.options);
                const fallback = !field.multiple && !options.some(option => option.defaultSelected);
                if (options.some((opt, i) => opt.selected !== (opt.defaultSelected || (fallback && i === 0)))) return false;
            } else if (field.matches('[type=checkbox], [type=radio]')) {
                if (field.checked !== field.defaultChecked) return false;
            } else if (field.value !== field.defaultValue) {
                return false;
            }
        }
        if (this.closest('form, [inert], [aria-disabled=true], [hidden], [aria-hidden=true]')) return false;
        if (this.matches('[download], [onclick], [ping], [attributionsrc]')) return false;
        if (this.target && this.target.toLowerCase() !== '_self') return false;
        return this.getClientRects().length > 0 && getComputedStyle(this).visibility === 'visible';
    }""", url)
    if valid is not True or page.url != source:
        raise RuntimeError("The live link could not be confirmed. No input was sent.")
    return matches[0]


@time_step("action")
def _visit(page, url):
    """Open the exact web address instead of dispatching page click handlers."""
    response = page.goto(url, wait_until="domcontentloaded", timeout=10000)
    if not response or not response.ok or response.request.redirected_from is not None:
        raise RuntimeError("The destination redirected or failed. Check the tab before continuing.")


def follow_link(page, reading, target):
    """Follow one shown same-site link, e.g. Home -> Billing. Never guess a URL."""
    source = reading["url"]
    links = page_links(page, reading)
    for node, label, url in links:
        if node != target:
            continue

        # Two "April" links in the same section need a clearer choice.
        context = reading["controls"][node]["context"]
        for other, name, href in links:
            if (
                name.casefold() == label.casefold()
                and href != url
                and reading["controls"][other]["context"] == context
            ):
                raise RuntimeError(f'More than one link says "{label}". Which one do you mean?')

        # A script can change a link after we read it. Check its live address too.
        edge = (source, label, url, None)
        if checked_link(page, reading, links, edge) != target:
            break

        _visit(page, url)
        if page.url != url:
            raise RuntimeError("The destination changed. Check the tab before continuing.")
        return label

    raise RuntimeError("That link is no longer available. Read the page again.")


def locate_page(state, request, matches):
    """Find a page on the open site. Return (verified URL, question).

    Example: "Find April's invoice" -> ("https://example.test/bills/4", "").
    The caller supplies the final address check. The model can only pick links.
    """
    from chexsa_engine.browser.llm_ import get_reply
    from chexsa_engine.observations_ import find_page_text

    page = state["page"]
    start = page.url
    history = []
    previous = None
    seen = set()

    for _ in range(10):
        check_cancelled(state)
        if not same_site(start, page.url) or not eligible_page(page.url):
            return "", "Check the sign-in or site address, then try again."

        reading = read_page(page)
        if reading["url"] != page.url or not same_site(start, reading["url"]) or not eligible_page(page.url):
            return "", "The site changed during the search. Check the tab."

        # Text search stays local. Only send matches from the current document.
        if history and history[-1]["action"]["action"] == "find_text":
            search = history[-1]["action"]
            history[-1]["result"] = {
                "source": page.url,
                **find_page_text(reading, search["query"], search.get("offset", 0)),
            }

        choice = get_reply(request, reading, history, previous, locating=True)
        check_cancelled(state)
        if page.url != reading["url"] or state["page"] is not page:
            return "", "The page changed during the search. Check the tab."

        kind = choice["action"]
        if kind == "reply":
            return "", choice["text"]
        if kind == "found":
            # Reloading can replace a document even if the address stays the same.
            fresh = read_page(page)
            if (
                fresh["document_id"] == reading["document_id"]
                and fresh["url"] == reading["url"] == page.url
                and fresh["title"] == reading["title"]
                and fresh["headings"] == reading["headings"]
                and fresh["content"] == reading["content"]
                and matches(page.url)
            ):
                return page.url, ""
            return "", "The page did not match the requested destination. Which page did you mean?"

        # Stop a loop instead of paying for the same search again.
        step = (page.url, tuple(sorted(choice.items())))
        if step in seen:
            return "", "I reached the same search step twice. Which item should I look for?"
        seen.add(step)

        if kind == "follow_link":
            result = follow_link(page, reading, choice["backend_node_id"])
        elif kind in ("find_elements", "find_text"):
            result = "Check the search results."
        else:
            raise RuntimeError("Unsupported page search action.")

        history.append({"action": choice, "result": result})
        previous = reading

    return "", "I reached the search limit. Can you narrow down the item?"


def navigate(state, ticket, *, first_read=None):
    """Use a route once. Stop at the first uncertain step and never replay it."""
    saved = state.get("_browser_task") or {}
    if saved.get("status") in ("paused", "running") or saved.get("in_flight"):
        raise RuntimeError("There is an unfinished browser task. Check it before navigating.")
    source, document, path, source_heading = lookup(state, ticket)
    book = state["_site_map"]
    book["tickets"].clear()
    book.pop("receipt", None)
    page = state["page"]
    completed = 0

    for edge in path:
        # Only a lookup done inside this call can supply the first fresh reading.
        if completed == 0 and first_read is not None:
            before, links = first_read
        else:
            before, links = refresh(state)
        if state.get("_site_map") is not book or state.get("page") is not page:
            raise RuntimeError("The selected tab or site changed. Request a new map.")
        if completed == 0 and (
            page_key(before["url"]) != source or before.get("document_id") != document
            or landmark(before) != source_heading
        ):
            raise RuntimeError("The tab or document changed. Request a new map.")
        if completed and not arrived(before, path[completed - 1][2], path[completed - 1][3]):
            raise RuntimeError(f"Verified {completed} steps. The intermediate page changed.")
        checked_link(page, before, links, edge)
        check_cancelled(state)
        _, label, target, heading = edge
        _visit(page, target)
        check_cancelled(state)
        after, _ = refresh(state)
        if state.get("_site_map") is not book or state.get("page") is not page:
            raise RuntimeError("Navigation left the mapped tab or site. Stopped without retrying.")
        if not arrived(after, target, heading or label):
            # A failed landing must not become the new evidence for another route.
            book["pages"].pop(target, None)
            book["pages"].pop(page_key(after["url"]), None)
            raise RuntimeError(f"Verified {completed} steps. The next page did not match its expected address and heading.")
        completed += 1

    book["receipt"] = (ticket, target, heading or label)
    record_outcome("verified")
    return {"id": ticket, "verified": True, "steps": completed, "page": urlsplit(target).path, "heading": heading or label}


def verify(state, ticket):
    """Check the latest successful arrival again. This cannot trigger another visit."""
    book = state.get("_site_map")
    receipt = book.get("receipt") if book else None
    if not receipt or receipt[0] != ticket or book["tab"] is not state.get("page"):
        raise RuntimeError("No verified arrival for this route in the selected tab.")
    _, url, heading = receipt
    current, _ = refresh(state)
    matches = arrived(current, url, heading)
    if matches:
        record_outcome("verified")
    else:
        book.pop("receipt", None)
        book["pages"].pop(url, None)
    return {"id": ticket, "verified": matches, "expected": heading, "current": landmark(current)}


COMMANDS = {"/map", "/preview", "/go", "/verify", "/forget_map"}


def named_route(state, goal, *, current=None):
    """Accept an exact displayed destination like 'Work > Drafts'. Never use fuzzy matches."""
    if not goal or len(goal) > 160:
        raise ValueError("Give a route ID or an exact destination shown by /map.")
    reading, _ = current if current is not None else refresh(state)
    source = page_key(reading["url"])
    book = state["_site_map"]
    matches = []
    for path in paths_from(book, source):
        labels = [edge[1] for edge in path]
        names = (labels[-1], " > ".join(labels), path[-1][3] or "")
        if any(name.casefold() == goal.casefold() for name in names):
            matches.append(path)
    if len(matches) != 1 or not matches[0][-1][3]:
        raise RuntimeError("Use /map to choose a unique route ID. Named navigation needs a previously visited page.")
    ticket = token_hex(6)
    book["tickets"][ticket] = (source, book["document"], matches[0], book["pages"][source]["heading"])
    return ticket


def named_goal(message, state):
    """Recognize only an opted-in, complete goal like Go to "Drafts"."""
    if not state.get("_site_map"):
        return None
    match = re.fullmatch(r'go to "([^"\r\n]{1,160})"[.!]?', message.strip(), re.I)
    return match[1] if match else None


def open_named(state, goal):
    """Plan and execute one unique known name on the current site."""
    current = refresh(state)
    ticket = named_route(state, goal, current=current)
    return navigate(state, ticket, first_read=current)


def request_map(state, command, argument=""):
    """Run a map command and return structured data usable by another agent."""
    if command == "/forget_map" and not argument:
        state.pop("_site_map", None)
        return {"forgotten": True}
    if command == "/map":
        # Example: /map +12 projects shows the second page of project matches.
        offset = 0
        if argument.startswith("+"):
            skip, _, argument = argument.partition(" ")
            if not re.fullmatch(r"\+[0-9]{1,4}", skip):
                raise ValueError("Use /map +12 followed by an optional search.")
            offset = int(skip)
        return browser_map(state, argument, offset)
    if command == "/go" and not re.fullmatch(r"[a-f0-9]{12}", argument):
        return open_named(state, argument)
    if not re.fullmatch(r"[a-f0-9]{12}", argument):
        raise ValueError("Use one current route ID from /map.")
    if command == "/preview":
        return preview(state, argument)
    if command == "/go":
        return navigate(state, argument)
    if command == "/verify":
        return verify(state, argument)
    raise ValueError("Unknown browser map command.")


def map_command(state, parts):
    """Print one small JSON result. A failed navigation is never replayed."""
    argument = parts[1] if len(parts) == 2 else ""
    try:
        result = request_map(state, parts[0].casefold(), argument)
    except BrowserError:
        raise RuntimeError("Chrome could not confirm the route. Check the tab. No step was retried.") from None
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def learn_if_enabled(state, reading):
    """Remember ordinary visits only after a map request. Failures must not interrupt the task."""
    book = state.get("_site_map")
    if not book:
        return
    page = state.get("page")
    if not reading or book["tab"] is not page or not same_site(book["root"], reading["url"]):
        state.pop("_site_map", None)
        return
    try:
        remember_page(state, reading, page_links(page, reading))
    except (BrowserError, RuntimeError):
        state.pop("_site_map", None)


def serve_document(route, start):
    """An isolated map server may load only same-site HTML, with redirects disabled."""
    request = route.request
    if (
        request.method != "GET" or request.resource_type != "document"
        or not same_site(start, request.url)
        or not eligible_page(request.url)
    ):
        route.abort()
        return
    try:
        response = route.fetch(max_redirects=0, timeout=8000)
        try:
            kind = response.headers.get("content-type", "").partition(";")[0].strip().lower()
            if (
                not response.ok or kind != "text/html"
                or "content-disposition" in response.headers or response.url != request.url
            ):
                route.abort()
                return
            route.fulfill(response=response)
        finally:
            response.dispose()
    except BrowserError:
        route.abort()

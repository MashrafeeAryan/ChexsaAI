"""Open Chrome and read the current page."""

from chexsa_engine.task_metrics_ import time_step
from contextlib import contextmanager

import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

from playwright.sync_api import Error, sync_playwright

from chexsa_engine.observations_ import (
    control_details,
    validate_action_group,
    validate_batch_verification,
    validate_wait,
)

# Remember which Chrome nodes belong to the latest page observation.
_observations = WeakKeyDictionary()
_CONTROL_ROLES = {
    "button",
    "link",
    "textbox",
    "searchbox",
    "combobox",
    "checkbox",
    "radio",
    "switch",
    "spinbutton",
    "slider",
    "tab",
    "menuitem",
    "menuitemcheckbox",
    "menuitemradio",
    "option",
    "treeitem",
}


# Connect to Chrome, or open it with Chexsa's saved browser profile.
def open_browser():
    playwright = sync_playwright().start()

    try:
        try:
            # Chrome must allow remote control for this connection to work.
            browser = playwright.chromium.connect_over_cdp(
                "http://127.0.0.1:9222", timeout=2000
            )
            context = browser.contexts[0] if browser.contexts else browser.new_context()
        except Error:
            # Reuse this folder so logins survive when Chexsa opens Chrome again.
            profile = (
                Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
                / "Chexsa"
                / "chrome"
            )
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile),
                channel="chrome",
                headless=False,
                args=["--no-first-run", "--no-default-browser-check"],
            )

        # context.pages means the open tabs. Keep tabs that are not closed
        # and show a website, a local file, or a blank page; skip Chrome settings.
        pages = [
            page
            for page in context.pages
            if not page.is_closed()
            and page.url.startswith(("http://", "https://", "file://", "about:blank"))
        ]
        page = pages[-1] if pages else context.new_page()

        return playwright, page
    except Exception:
        # Stop the connection if startup fails partway through.
        playwright.stop()
        raise


def background_profile_path():
    """Keep the task browser's sign-ins apart from the regular browser."""
    local_data = Path(os.environ.get("LOCALAPPDATA", str(Path.home())))
    return local_data / "Chexsa" / "background-chrome"


def open_background_browser(*, profile=None, visible=False):
    """Start a dedicated Chrome session. A visible session is only for setup."""
    playwright = sync_playwright().start()
    context = None
    try:
        context = playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile if profile is not None else background_profile_path()),
            channel="chrome",
            headless=not visible,
            # Background request rules must see requests made by the page.
            service_workers="allow" if visible else "block",
            args=["--no-first-run", "--no-default-browser-check"],
        )
        old_pages = list(context.pages)
        page = context.new_page()
        for old in old_pages:
            if not old.is_closed():
                old.close()
        return playwright, page
    except BaseException:
        try:
            if context is not None:
                context.close()
        finally:
            playwright.stop()
        raise


@contextmanager
def background_tab(*, profile=None, visible=False):
    """Use a task tab and release its Chrome profile when the work ends."""
    runtime, page = open_background_browser(profile=profile, visible=visible)
    try:
        yield page
    finally:
        try:
            page.context.close()
        finally:
            runtime.stop()


def list_tabs(current):
    """Return a bounded list of open web tabs and keep their objects separate."""
    targets, descriptions = {}, []
    for tab in current.context.pages:
        if tab.is_closed():
            continue

        url = tab.url
        address = urlsplit(url)
        if address.scheme not in ("http", "https") and url != "about:blank":
            continue
        if len(targets) >= 20:
            continue

        number = len(targets) + 1
        targets[number] = (tab, url)
        # Keep URL credentials, query values, and fragments off the model request.
        short_url = url
        if address.hostname:
            host = address.hostname
            if ":" in host:
                host = f"[{host}]"
            if address.port is not None:
                host += f":{address.port}"
            short_url = f"{address.scheme}://{host}{address.path}"
        descriptions.append({
            "tab": number,
            "url": short_url[:240],
            "current": tab is current,
        })
    return descriptions, targets


def select_tab(listed, number):
    """Select the same still-open tab that was listed, even if tabs were reordered."""
    entry = listed.get(number)
    if entry is None:
        raise RuntimeError("List current tabs before choosing one.")
    tab, url = entry
    if tab.is_closed() or tab.url != url:
        raise RuntimeError("The listed tab closed or changed. List tabs again.")
    return tab


# Read controls using the exact node IDs Chrome already gives us.
# Readable return fields (extra local fields keep identities, controls, and text nodes):
# {
#     "url": "https://example.com/mail",
#     "title": "Inbox",
#     "elements": (
#         '[10] button "Compose" | context: main "Inbox"\n'
#         '[12] textbox "Recipients" | context: dialog "New Message"\n'
#         '[14] textbox "Subject" | context: dialog "New Message"\n'
#         '[16] textbox "Message Body" | context: dialog "New Message"\n'
#         '[18] button "Send" | context: dialog "New Message"'
#     ),
#     "content": "Inbox\nCompose\nRecipients\nSubject\nMessage Body\nSend"
# }
def _ax_states(node):
    """Read control states the same way from a full tree or one Chrome node."""
    states = {
        prop["name"]: prop.get("value", {}).get("value")
        for prop in node.get("properties", [])
        if prop["name"] in ("disabled", "readonly", "checked", "selected", "expanded", "pressed", "focused")
    }
    # Chrome represents some checkbox states as a tri-state string.
    if states.get("checked") in ("true", "false"):
        states["checked"] = states["checked"] == "true"
    return states


@time_step("observation")
def read_page(page, *, map_only=False):
    """Read the live Chrome tree. A map needs just navigation links and headings."""
    previous = _observations.pop(page, None)
    if previous:
        try:
            previous["session"].detach()
        except Error:
            pass  # A closed tab may have already ended its connection.

    # CDP is Chrome's remote-control connection. It exposes exact node IDs.
    session = page.context.new_cdp_session(page)

    try:
        document = session.send("DOM.getDocument", {"depth": 0})["root"][
            "backendNodeId"
        ]
        nodes = session.send("Accessibility.getFullAXTree")["nodes"]
        by_id = {node["nodeId"]: node for node in nodes}
        targets, lines, text_lines = set(), [], []
        controls, text_nodes = {}, {}
        headings = []

        for node in nodes:
            if node.get("ignored"):
                continue

            role = node.get("role", {}).get("value", "").lower()
            name = node.get("name", {}).get("value", "")

            if map_only:
                if role in ("dialog", "alertdialog"):
                    raise RuntimeError("Close the dialog before mapping or following links.")
                if role not in ("heading", "link"):
                    continue  # Skip controls unrelated to this navigation request.

            # Read ordinary text from this same tree. InlineTextBox repeats it.
            if role == "statictext" and name.strip():
                # Chrome also puts field values in text children; keep those values local.
                ancestor = by_id.get(node.get("parentId"))
                while ancestor and ancestor.get("role", {}).get(
                    "value", ""
                ).lower() not in (
                    "textbox",
                    "searchbox",
                    "combobox",
                    "spinbutton",
                ):
                    ancestor = by_id.get(ancestor.get("parentId"))
                if ancestor is None:
                    text_lines.append(name)
                    text_id = node.get("backendDOMNodeId", "ax:" + node["nodeId"])
                    text_nodes[text_id] = name

            if role == "heading" and name.strip():
                level = next(
                    (prop.get("value", {}).get("value") for prop in node.get("properties", [])
                     if prop["name"] == "level"),
                    None,
                )
                headings.append({"level": level, "title": name[:240]})

            target = node.get("backendDOMNodeId")
            if role not in _CONTROL_ROLES or not target:
                continue

            targets.add(target)
            line = f"[{target}] {role} {json.dumps(name, ensure_ascii=False)}"

            # Walk up the page structure to show where duplicate controls belong.
            context = []
            region_id = None
            # Track real parents locally; identical names can belong to different forms.
            ancestors = []
            parent = by_id.get(node.get("parentId"))
            while parent:
                if parent.get("backendDOMNodeId"):
                    ancestors.append(parent["backendDOMNodeId"])
                parent_role = parent.get("role", {}).get("value", "").lower()
                if parent_role in (
                    "dialog",
                    "alertdialog",
                    "main",
                    "form",
                    "navigation",
                    "region",
                ):
                    if region_id is None:
                        region_id = parent.get("backendDOMNodeId", parent["nodeId"])
                    parent_name = parent.get("name", {}).get("value", "")
                    context.append(
                        f"{parent_role} {json.dumps(parent_name, ensure_ascii=False)}"
                    )
                parent = by_id.get(parent.get("parentId"))

            if context:
                line += " | context: " + " > ".join(reversed(context))
            lines.append(line)

            # Keep values and states locally so changes include more than renamed buttons.
            states = _ax_states(node)
            controls[target] = {
                "line": line,
                "role": role,
                "name": name,
                "context": context,
                "region_id": region_id,
                "ancestors": ancestors,
                "value": node.get("value", {}).get("value", ""),
                "states": states,
            }

        result = {
            "url": page.url,
            "title": page.title(),
            # These local fields let us compare the same nodes on the same document.
            "page_id": id(page),
            "document_id": document,
            "controls": controls,
            "text_nodes": text_nodes,
            "headings": headings,
            "elements": "\n".join(lines),
            # Plain accessible text, rather than a second formatted tree snapshot.
            "content": "\n".join(text_lines),
        }

        # Keep the full tree locally too. The AI payload does not include it.
        _observations[page] = {
            "session": session,
            "document": document,
            "nodes": targets,
            "tree": nodes,
            "observation": result,
        }
        return result

    except Exception:
        try:
            session.detach()
        except Error:
            pass  # The tab may have closed while we were reading it.
        raise


@time_step("observation")
def page_links(page, reading):
    """Read link URLs only for the optional map. They stay out of the usual model view."""
    snapshot = _observations.get(page)
    if not snapshot or snapshot["observation"] is not reading:
        raise RuntimeError("Read the current tab again before mapping it.")

    links = []
    for node in snapshot["tree"]:
        target = node.get("backendDOMNodeId")
        control = reading["controls"].get(target)
        if not control or control["role"] != "link" or node.get("ignored"):
            continue
        if control["states"].get("disabled"):
            continue
        for prop in node.get("properties", []):
            if prop.get("name") == "url":
                links.append((target, control["name"], prop.get("value", {}).get("value")))
                break
    return links


@time_step("observation")
def selected_page_text(page):
    """Return selected regular page text without reading a field or clipboard."""
    return page.evaluate("""() => {
        let focus = document.activeElement;
        while (focus?.shadowRoot?.activeElement) focus = focus.shadowRoot.activeElement;
        if (focus?.matches('input, textarea') || focus?.isContentEditable) return '';
        return window.getSelection()?.toString() || '';
    }""")


@time_step("action")
def scroll_page(page, direction):
    """Move about one screen in the active page and return whether it moved."""
    if direction not in ("up", "down"):
        raise ValueError("Choose up or down.")
    return page.evaluate(
        """direction => {
            const before = window.scrollY;
            const distance = Math.round(window.innerHeight * 0.8);
            window.scrollBy({top: direction === "down" ? distance : -distance, behavior: "instant"});
            return window.scrollY !== before;
        }""",
        direction,
    )


@time_step("action")
def press_navigation_key(page, key):
    """Move focus or dismiss a popup with a short list of supported keys."""
    if key not in ("Tab", "Shift+Tab", "Escape"):
        raise ValueError("Use Tab, Shift+Tab, or Escape for browser navigation.")
    page.keyboard.press(key)


@time_step("action")
def scroll_region(page, target, direction):
    """Scroll the nearest scrollable ancestor of a shown control."""
    if direction not in ("up", "down"):
        raise ValueError("Choose up or down.")
    return _node_call(page, target, """function(direction) {
        if (!this.isConnected) return false;
        for (let node = this; node; node = node.parentElement || node.getRootNode().host) {
            const style = getComputedStyle(node);
            if (!['auto', 'scroll'].includes(style.overflowY) ||
                node.scrollHeight <= node.clientHeight) continue;
            const before = node.scrollTop;
            const distance = Math.round(node.clientHeight * 0.8);
            node.scrollBy({top: direction === 'down' ? distance : -distance, behavior: 'instant'});
            return node.scrollTop !== before;
        }
        return false;
    }""", direction)


# Check that a Chrome node was observed in this tab and is still on the page.
def resolve_node(page, backend_node_id):
    observation = _observations.get(page)
    if (
        type(backend_node_id) is not int
        or not observation
        or backend_node_id not in observation["nodes"]
    ):
        raise RuntimeError(
            "This node was not observed in this tab. Read the page again."
        )

    if page.is_closed():
        raise RuntimeError("This tab is closed. Read an open tab again.")

    session = observation["session"]

    try:
        document = session.send("DOM.getDocument", {"depth": 0})["root"][
            "backendNodeId"
        ]
        if document != observation["document"]:
            raise RuntimeError(
                "The page changed. Read it again before using this node."
            )

        # A removed node can still have an ID, so check that it remains on the page.
        node = session.send("DOM.resolveNode", {"backendNodeId": backend_node_id})[
            "object"
        ]["objectId"]

        try:
            connected = session.send(
                "Runtime.callFunctionOn",
                {
                    "objectId": node,
                    "functionDeclaration": "function() { return this.isConnected; }",
                    "returnByValue": True,
                },
            )["result"].get("value")
            if not connected:
                raise RuntimeError("The element was removed. Read the page again.")
        finally:
            session.send("Runtime.releaseObject", {"objectId": node})

        return session, backend_node_id

    except Error:
        raise RuntimeError(
            "This element is no longer available. Read the page again."
        ) from None


def _target_ax_node(session, target):
    """Read the exact visible accessibility node for one Chrome target."""
    reply = session.send(
        "Accessibility.getPartialAXTree",
        {"backendNodeId": target, "fetchRelatives": False},
    )
    for node in reply.get("nodes", []):
        if node.get("backendDOMNodeId") != target or node.get("ignored"):
            continue
        return node
    return None


def _verify_label(page, session, target):
    """Check the current role and label, then return that exact node's details."""
    shown = _observations[page]["observation"]["controls"][target]
    node = _target_ax_node(session, target)
    if node is not None:
        role = node.get("role", {}).get("value", "").lower()
        name = node.get("name", {}).get("value", "")
        if (role, name) == (shown["role"], shown["name"]):
            return node
    raise RuntimeError("The control's role or label changed. Read the page before sending input.")


# Click an observed Chrome node through CDP; this does not move the Windows cursor.
@time_step("action")
def click_node(page, backend_node_id):
    session, target = resolve_node(page, backend_node_id)
    node = None
    pressed = False

    try:
        _verify_label(page, session, target)
        session.send("DOM.scrollIntoViewIfNeeded", {"backendNodeId": target})
        node = session.send("DOM.resolveNode", {"backendNodeId": target})["object"][
            "objectId"
        ]

        # Ask the actual element for a visible point, and check what covers that point.
        check_point = {
            "objectId": node,
            "returnByValue": True,
            "functionDeclaration": """function() {
                if (!this.isConnected) return {error: "The element was removed."};
                if (this.matches(':disabled') || this.closest('[aria-disabled="true"], [inert]'))
                    return {error: "The element is disabled."};
                const style = getComputedStyle(this);
                const r = this.getBoundingClientRect();
                const left = Math.max(0, r.left), right = Math.min(innerWidth, r.right);
                const top = Math.max(0, r.top), bottom = Math.min(innerHeight, r.bottom);
                if (style.visibility !== 'visible' || right <= left || bottom <= top)
                    return {error: "The element is not visible."};
                const x = (left + right) / 2, y = (top + bottom) / 2;
                let hit = this.ownerDocument.elementFromPoint(x, y);
                // Look inside open shadow roots too, such as custom web controls.
                while (hit && hit.shadowRoot) {
                    const inner = hit.shadowRoot.elementFromPoint(x, y);
                    if (!inner || inner === hit) break;
                    hit = inner;
                }
                for (let current = hit; current; current = current.parentNode || current.host) {
                    if (current === this) return {x, y};
                }
                return {error: "Another element is covering the target."};
            }""",
        }
        previous = None

        # Moving over a control can change the page. Check again before pressing.
        for event in ("mouseMoved", "mousePressed"):
            response = session.send("Runtime.callFunctionOn", check_point)
            point = response.get("result", {}).get("value")
            if response.get("exceptionDetails") or not isinstance(point, dict):
                raise RuntimeError("Could not check the target. Read the page again.")

            if "error" in point:
                raise RuntimeError(point["error"] + " Read the page again.")

            if previous and (
                abs(point["x"] - previous["x"]) > 1
                or abs(point["y"] - previous["y"]) > 1
            ):
                raise RuntimeError(
                    "The target moved. Read the page again before clicking."
                )

            arguments = {"type": event, "x": point["x"], "y": point["y"]}
            if event == "mousePressed":
                arguments.update(button="left", clickCount=1)
                pressed = True

            session.send("Input.dispatchMouseEvent", arguments)
            previous = point

        session.send(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseReleased",
                "x": point["x"],
                "y": point["y"],
                "button": "left",
                "clickCount": 1,
            },
        )

    except Error:
        if pressed:
            raise RuntimeError(
                "The click outcome is uncertain. Read the page before retrying."
            ) from None
        raise RuntimeError(
            "Could not click this element. Read the page again."
        ) from None

    finally:
        if node is not None:
            try:
                session.send("Runtime.releaseObject", {"objectId": node})
            except Error:
                pass  # Clicking may have loaded a new page and removed the old node.

        if pressed:
            # Require a new reading before another click; never repeat an uncertain click.
            _observations.pop(page, None)
            try:
                session.detach()
            except Error:
                pass


def inspect_control(page, observation, target):
    """Describe the state and useful operations of an exact observed browser control."""
    if _observations.get(page, {}).get("observation") is not observation:
        raise RuntimeError("This reading is old or already used. Read the page again.")
    resolve_node(page, target)
    control = observation["controls"][target]
    role = control["role"]
    state = control["states"]
    actions = []
    if not state.get("disabled"):
        actions.append("click")
        if role in ("textbox", "searchbox") and not state.get("readonly"):
            actions.append("type")
        if role in ("checkbox", "switch") and type(state.get("checked")) is bool:
            actions.append("set_checked")
        if role == "combobox":
            actions.append("read_options")
    details = control_details(target, role, control["name"], state, actions)
    if control["context"]:
        details["context"] = [name[:120] for name in control["context"][:3]]
    return details


def _node_call(page, target, script, *values):
    """Run one built-in operation on an exact live Chrome node."""
    session, target = resolve_node(page, target)
    node = None
    try:
        node = session.send("DOM.resolveNode", {"backendNodeId": target})["object"]["objectId"]
        response = session.send("Runtime.callFunctionOn", {
            "objectId": node,
            "functionDeclaration": script,
            "arguments": [{"value": value} for value in values],
            "returnByValue": True,
        })
        if "exceptionDetails" not in response and "value" in response.get("result", {}):
            return response["result"]["value"]
    except Error:
        pass
    finally:
        if node is not None:
            try:
                session.send("Runtime.releaseObject", {"objectId": node})
            except Error:
                pass  # The page may have navigated during the operation.
    raise RuntimeError("Could not check the target result. Read the current page again.")


@time_step("action")
def upload_file(page, target, path):
    """Attach a checked local file to one exact native input and verify selection."""
    session, target = resolve_node(page, target)
    _verify_label(page, session, target)
    path = Path(path)
    file_info = path.stat()
    usable = _node_call(page, target, """function() {
        if (!this.isConnected || this.tagName !== 'INPUT' || this.type !== 'file') return false;
        if (this.matches(':disabled') || this.closest('[aria-disabled="true"], [inert]')) return false;
        const rect = this.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0 && getComputedStyle(this).visibility === 'visible';
    }""")
    if usable is not True:
        raise RuntimeError("The observed control is not an enabled, visible file input.")

    session, target = resolve_node(page, target)
    try:
        session.send("DOM.setFileInputFiles", {
            "files": [str(path)],
            "backendNodeId": target,
        })
        attached = _node_call(page, target, """function() {
            const file = this.files && this.files.length === 1 && this.files[0];
            return file ? {name: file.name, size: file.size} : null;
        }""")
        if attached == {"name": path.name, "size": file_info.st_size}:
            return {"filename": path.name, "attached": True}
    except (Error, RuntimeError):
        pass
    finally:
        reading = _observations.pop(page, None)
        if reading:
            try:
                reading["session"].detach()
            except Error:
                pass
    raise RuntimeError("The attachment outcome is uncertain. Read the page before trying again.")


@time_step("observation")
def read_options(page, target, offset=0):
    """Read a page of labels from a native single-choice select."""
    result = _node_call(page, target, """function(offset) {
        if (!this.isConnected || this.tagName !== 'SELECT' || this.multiple) return null;
        const options = Array.from(this.options);
        return {
            options: options.slice(offset, offset + 30).map(option => ({
                label: option.label.slice(0, 240),
                selected: option.selected,
                disabled: option.matches(':disabled')
            })),
            total: options.length
        };
    }""", offset)
    if result is None:
        return {"options": [], "note": "This is not a native single-choice select."}
    end = offset + len(result["options"])
    result["next_offset"] = end if end < result["total"] else None
    return result


@time_step("action")
def select_option(page, target, label):
    """Choose one exact native option and check what the select kept."""
    if not isinstance(label, str) or not label.strip() or len(label) > 240:
        raise ValueError("Provide one exact option label.")
    session, target = resolve_node(page, target)
    _verify_label(page, session, target)
    try:
        result = _node_call(page, target, """function(label) {
            if (!this.isConnected || this.tagName !== 'SELECT' || this.multiple)
                return "This is not a native single-choice select.";
            if (this.matches(':disabled') || this.closest('[aria-disabled="true"], [inert]'))
                return "This select is disabled.";
            const rect = this.getBoundingClientRect();
            if (!rect.width || !rect.height || getComputedStyle(this).visibility !== 'visible')
                return "This select is hidden.";
            const choices = Array.from(this.options).filter(option => option.label === label);
            if (choices.length !== 1 || choices[0].matches(':disabled'))
                return "The option is absent, disabled, or ambiguous.";
            const option = choices[0];
            if (option.selected) return true;
            this.selectedIndex = option.index;
            this.dispatchEvent(new Event('input', {bubbles: true}));
            this.dispatchEvent(new Event('change', {bubbles: true}));
            return this.isConnected && option.isConnected && option.selected
                ? true : "The selected option could not be verified.";
        }""", label)
    finally:
        reading = _observations.pop(page, None)
        if reading:
            try:
                reading["session"].detach()
            except Error:
                pass
    if result is not True:
        raise RuntimeError(str(result) + " Read the page before trying again.")


@time_step("action")
def set_checked(page, reading, target, checked):
    """Click a checkbox only if needed, then check the same node's new state."""
    if type(checked) is not bool:
        raise ValueError("Choose true or false for checked.")
    if _observations.get(page, {}).get("observation") is not reading or page.url != reading["url"]:
        raise RuntimeError("The checkbox reading is old. Read the page again.")
    control = reading["controls"].get(target)
    if not control or control["role"] not in ("checkbox", "switch"):
        raise RuntimeError("The checkbox changed. Read it again.")

    session, target = resolve_node(page, target)
    live = _verify_label(page, session, target)
    before = _ax_states(live).get("checked")
    if type(before) is not bool:
        raise RuntimeError("The checkbox does not expose a definite checked state.")
    if before is not checked:
        click_node(page, target)

    after = read_page(page)
    current = after["controls"].get(target, {})
    state = current.get("states", {}).get("checked")
    if (
        not _same_group_page(reading, after) or state is not checked
        or (current.get("role"), current.get("name")) != (control["role"], control["name"])
    ):
        raise RuntimeError("Checkbox change could not be verified. Read the page before trying again.")
    return after


# Only ordinary fields with a unique ID inside a named native form qualify.
_FIELD_SIGNATURE = """function(field) {
    const form = field.form;
    if (!field.isConnected || field.ownerDocument.defaultView !== window.top ||
        field.getRootNode() !== field.ownerDocument ||
        !form || form !== field.closest('form') || !form.id || !field.id)
        return null;
    if (field.tagName !== 'TEXTAREA' &&
        !(field.tagName === 'INPUT' && ['text', 'email', 'url', 'tel', 'search'].includes(field.type)))
        return null;
    const unique = element => element.ownerDocument.querySelectorAll(
        '#' + CSS.escape(element.id)
    ).length === 1;
    if (!unique(form) || !unique(field)) return null;
    return [form.id, field.id, field.tagName, field.type, field.name, field.autocomplete,
            form.action, form.method, form.target, field.value];
}"""


def _field_signature(page, target):
    """Read stable local field clues, such as form profile and input email."""
    try:
        session, target = resolve_node(page, target)
        handle = session.send("DOM.resolveNode", {"backendNodeId": target})["object"]["objectId"]
        try:
            reply = session.send("Runtime.callFunctionOn", {
                "objectId": handle,
                "functionDeclaration": "function() { return (" + _FIELD_SIGNATURE + ")(this); }",
                "returnByValue": True,
            })
            if not reply.get("exceptionDetails"):
                return reply.get("result", {}).get("value")
        finally:
            session.send("Runtime.releaseObject", {"objectId": handle})
    except (Error, RuntimeError, KeyError):
        # A missing clue makes this redraw ineligible. The group can still stop normally.
        return None
    return None


# Replace a text field's contents, then check that the exact field kept the text.
@time_step("action")
def type_node(page, backend_node_id, text, *, expected_field=None):
    if not isinstance(text, str):
        raise RuntimeError("Typing requires text.")

    session, target = resolve_node(page, backend_node_id)
    node = None
    attempted = False

    try:
        _verify_label(page, session, target)
        session.send("DOM.scrollIntoViewIfNeeded", {"backendNodeId": target})
        node = session.send("DOM.resolveNode", {"backendNodeId": target})["object"][
            "objectId"
        ]
        response = session.send(
            "Runtime.callFunctionOn",
            {
                "objectId": node,
                "returnByValue": True,
                "arguments": [
                    {"value": text.replace("\r\n", "\n").replace("\r", "\n")},
                    {"value": expected_field},
                ],
                "functionDeclaration": """function(text, expectedField) {
                const matchesField = () => expectedField === null ||
                    JSON.stringify((FIELD_SIGNATURE)(this)) === JSON.stringify(expectedField);
                if (!this.isConnected) return "The text field was removed.";
                if (!matchesField()) return "The replacement field changed.";
                const plainInput = this.tagName === 'INPUT' &&
                    ['text', 'search', 'email', 'url', 'tel', 'password'].includes(this.type);
                if (!plainInput && this.tagName !== 'TEXTAREA' && !this.isContentEditable)
                    return "This element is not a supported text field.";
                if (this.readOnly || this.matches(':disabled') ||
                    this.closest('[aria-disabled="true"], [aria-readonly="true"], [inert]'))
                    return "This text field cannot be edited.";
                const r = this.getBoundingClientRect();
                if (!r.width || !r.height || getComputedStyle(this).visibility !== 'visible')
                    return "This text field is not visible.";
                // Accessibility values can be masked. Compare the real value locally.
                const current = this.isContentEditable
                    ? (this.childNodes.length === 1 && this.firstChild.nodeName === 'BR' ? '' : this.innerText)
                    : this.value;
                if (current === text) return true;
                this.focus({preventScroll: true});
                let active = this.ownerDocument.activeElement;
                while (active && active.shadowRoot && active.shadowRoot.activeElement)
                    active = active.shadowRoot.activeElement;
                if (!this.isConnected || active !== this) return "Could not focus this text field.";
                if (!matchesField()) return "The replacement field changed on focus.";
                // Select the old text so the new text replaces it instead of being appended.
                if (this.isContentEditable) {
                    const range = this.ownerDocument.createRange();
                    range.selectNodeContents(this);
                    const selection = this.ownerDocument.getSelection();
                    selection.removeAllRanges();
                    selection.addRange(range);
                } else {
                    this.select();
                }
                return null;
            }""".replace("FIELD_SIGNATURE", _FIELD_SIGNATURE),
            },
        )
        if response.get("exceptionDetails") or "value" not in response.get(
            "result", {}
        ):
            raise RuntimeError(
                "Could not prepare this text field. Read the page again."
            )

        error = response["result"]["value"]
        if error is True:
            return  # The exact editable field already holds the requested text.
        if error:
            raise RuntimeError(error + " Read the page again.")

        attempted = True
        if text:
            session.send("Input.insertText", {"text": text})
        else:
            # Backspace clears selected text when the requested value is empty.
            for event in ("rawKeyDown", "keyUp"):
                session.send(
                    "Input.dispatchKeyEvent",
                    {
                        "type": event,
                        "key": "Backspace",
                        "code": "Backspace",
                        "windowsVirtualKeyCode": 8,
                    },
                )

        response = session.send(
            "Runtime.callFunctionOn",
            {
                "objectId": node,
                "returnByValue": True,
                "functionDeclaration": """function() {
                if (!this.isConnected) return null;
                if (!this.isContentEditable) return this.value;
                // Chrome leaves a placeholder line break in an emptied editable area.
                if (this.childNodes.length === 1 && this.firstChild.nodeName === 'BR') return '';
                return this.innerText;
            }""",
            },
        )

        # Read back this exact node. A changed or missing value is not success.
        expected = text.replace("\r\n", "\n").replace("\r", "\n")
        if (
            response.get("exceptionDetails")
            or response.get("result", {}).get("value") != expected
        ):
            raise RuntimeError(
                "Text entry could not be verified. Read the page before retrying."
            )

    except Error:
        if attempted:
            raise RuntimeError(
                "Text entry is uncertain. Read the page before retrying."
            ) from None
        raise RuntimeError(
            "Could not type into this field. Read the page again."
        ) from None
    finally:
        if node is not None:
            try:
                session.send("Runtime.releaseObject", {"objectId": node})
            except Error:
                pass  # The page may have removed the field during typing.

        if attempted:
            _observations.pop(page, None)
            try:
                session.detach()
            except Error:
                pass


def _changed_group_node(before, after):
    """A routine single-field redraw drops one ID and adds one new ID."""
    removed = before.keys() - after.keys()
    added = after.keys() - before.keys()
    if len(removed) != 1 or len(added) != 1:
        return None
    return next(iter(removed)), next(iter(added))


def _same_group_page(before, after):
    """Keep group actions in the same tab, document, and URL."""
    return all(before[key] == after[key] for key in ("page_id", "document_id", "url"))


def _same_group_control(before, after):
    """Compare identity clues and state while allowing normal focus movement."""
    if before is None or after is None:
        return False
    for key in ("role", "name", "context", "region_id", "ancestors", "value"):
        if before[key] != after[key]:
            return False
    return {key: value for key, value in before["states"].items() if key != "focused"} == {
        key: value for key, value in after["states"].items() if key != "focused"
    }


def _group_control_can_act(action, control):
    """Reject targets whose current state cannot support the planned input."""
    role = control["role"]
    states = control["states"]
    if states.get("disabled"):
        return False
    if action == "set_checked":
        return role in ("checkbox", "switch") and type(states.get("checked")) is bool
    if action == "type":
        return not states.get("readonly") and role in ("textbox", "searchbox", "combobox")
    return True


def _redrawn_field(before, current, target, last_written):
    """Find one replacement in the same form when the rest of the view holds steady."""
    if not _same_group_page(before, current) or before["content"] != current["content"]:
        return None
    old, new = before["controls"], current["controls"]
    change = _changed_group_node(old, new)
    if change is None or change[0] != target:
        return None
    replacement = change[1]
    control = old[target]
    if not control["context"] or not control["context"][0].startswith('form "'):
        return None
    if not _same_group_control(control, new[replacement]):
        return None
    for node in old.keys() & new.keys():
        # Only the just-verified text may differ on a control that stayed put.
        prior = {**old[node], "value": new[node]["value"]} if node == last_written else old[node]
        if not _same_group_control(prior, new[node]):
            return None
    return replacement


def _confirmed_redraw(page, before, current, target, last_written, signature):
    """Require both page structure and real form field identity to agree."""
    if signature is None:
        return None
    replacement = _redrawn_field(before, current, target, last_written)
    if replacement is not None and _field_signature(page, replacement) == signature:
        return replacement
    return None


def run_action_group(page, actions, observation, check_cancel=None, on_progress=None, *, verify=None):
    """Execute a checked group without asking the model between its actions.

    Input: observed type actions, with an optional click at the end.
    Output: completed actions, a stop/error reason, and a fresh local observation.
    A completed click means input was sent; the page must still prove its outcome.
    After a verified write, one pending text field may get a fresh ID.
    verify can wait for exact confirmation text after the complete group.
    on_progress can save partial work before input and after each local check.
    """
    validate_action_group(actions, observation["controls"])
    if verify is not None:
        validate_batch_verification(verify)
    if _observations.get(page, {}).get("observation") is not observation:
        raise RuntimeError("This reading is old or already used. Read the page again.")

    if check_cancel:
        check_cancel()
    expected = {
        action["backend_node_id"]: observation["controls"][action["backend_node_id"]]
        for action in actions
    }
    current = read_page(page)
    group_nodes = set(observation["controls"])
    preceding = None
    signature = None
    result = {
        "completed": [],
        "rebound": 0,
        "remaining": len(actions),
        "stopped": None,
        "error": None,
        "observation": current,
        "attempting": None,
    }
    if on_progress:
        on_progress(result)

    for action in actions:
        control = expected[action["backend_node_id"]]
        if not _group_control_can_act(action["action"], control):
            result["stopped"] = (
                "A planned control cannot perform this action. No actions were sent."
            )
            return result

    def assumptions_hold():
        """Stop on navigation, new controls, or changes to any planned target."""
        if not _same_group_page(observation, current):
            return False
        if current["controls"].keys() != group_nodes:
            return False
        return all(
            _same_group_control(before, current["controls"].get(node))
            for node, before in expected.items()
        )

    for index, planned in enumerate(actions):
        if check_cancel:
            check_cancel()
        if verify is not None and (
            _batch_text_evidence(observation, verify["text"])
            or _batch_text_evidence(current, verify["text"])
        ):
            result["stopped"] = "The expected confirmation was already on the page before the final action."
            break
        action = planned
        node = action["backend_node_id"]
        expected_field = None
        if not assumptions_hold():
            replacement = None
            if preceding is not None and action["action"] == "type" and not result["rebound"]:
                before_write, last_written = preceding
                replacement = _confirmed_redraw(
                    page, before_write, current, node, last_written, signature,
                )
                if replacement is not None:
                    group_nodes.remove(node)
                    group_nodes.add(replacement)
                    expected[replacement] = expected.pop(node)
            if replacement is None or not assumptions_hold():
                result["stopped"] = (
                    "The page or planned controls changed. Choose again from the fresh reading."
                )
                break
            # Keep the original plan untouched. Input and progress use the fresh ID.
            action = {**planned, "backend_node_id": replacement}
            node = replacement
            expected_field = signature
            result["rebound"] = 1

        signature = None
        following = actions[index + 1:index + 2]
        if (
            not result["rebound"] and action["action"] == "type"
            and following and following[0]["action"] == "type"
        ):
            signature = _field_signature(page, following[0]["backend_node_id"])
        if check_cancel:
            check_cancel()
        before_write = current
        preceding = None
        # Check every remaining target's state before the first write too.
        if any(
            control["states"].get("disabled")
            for control in expected.values()
            if control
        ):
            result["stopped"] = (
                "A planned control is disabled. No further actions were sent."
            )
            break
        # Save intent before input, so interruption cannot make a sent action disappear.
        result["attempting"] = action.copy()
        if on_progress:
            on_progress(result)
        try:
            checked_reading = None
            if action["action"] == "type":
                if expected_field is None:
                    type_node(page, node, action["text"])
                else:
                    type_node(page, node, action["text"], expected_field=expected_field)
            elif action["action"] == "set_checked":
                checked_reading = set_checked(page, current, node, action["checked"])
            else:
                click_node(page, node)
            result["completed"].append(action.copy())
            result["remaining"] -= 1
            current = checked_reading if checked_reading is not None else read_page(page)
            result["observation"] = current
            if action["action"] == "type":
                entered = current["controls"].get(node)
                text = action["text"].replace("\r\n", "\n").replace("\r", "\n")
                if entered is None or entered["value"] != text:
                    result["stopped"] = (
                        "The entered value changed before the next action. Read the page again."
                    )
                    break
                expected[node] = entered
                preceding = before_write, node
            elif action["action"] == "set_checked":
                expected[node] = current["controls"][node]
            result["attempting"] = None
        except (RuntimeError, Error) as error:
            # Do not retry or ask the model to repeat an action with an uncertain outcome.
            result["error"] = str(error)
            result["stopped"] = (
                "The action outcome is uncertain. Investigate before trying again."
            )
            break
        finally:
            # This also runs on Ctrl+C and Stop, without swallowing cancellation.
            if on_progress:
                on_progress(result)

    if verify is not None and not result["stopped"] and result["remaining"] == 0:
        try:
            current, confirmation = _wait_for_batch_text(
                page, verify, current, observation, check_cancel,
            )
            result["observation"] = current
            result["verification"] = confirmation
        except (RuntimeError, Error):
            result["verification"] = {
                "matched": False,
                "evidence": None,
                "reason": "Chrome could not read the confirmation after the actions were sent.",
            }
    if on_progress:
        on_progress(result)
    return result


def _poll_page(page, reading, scope, timeout, match, check_cancel, *, probe=None):
    """Check a condition on successive readings of the same page."""
    from time import monotonic

    if _observations.get(page, {}).get("observation") is not reading:
        raise RuntimeError("This reading is old or already used. Read the page again.")
    started = monotonic()
    deadline = started + timeout
    # Refresh periodically so the probe can miss text or state without losing evidence.
    refresh_at = started + 0.35 if probe is not None else started
    current = reading
    while True:
        if check_cancel:
            check_cancel()
        if not _same_group_page(scope, current):
            return current, None, "The page changed while waiting. Review the fresh reading."
        evidence, reason = match(current)
        if evidence or reason:
            return current, evidence, reason
        now = monotonic()
        if now >= deadline:
            return current, None, "Timed out waiting for the condition."
        next_check = min(deadline, now + 0.1)
        if probe is not None:
            next_check = min(next_check, refresh_at)
        # Playwright's wait pumps page events and leaves short gaps for cancellation.
        page.wait_for_timeout(max(0, (next_check - now) * 1000))
        if check_cancel:
            check_cancel()
        if probe is not None and monotonic() < min(refresh_at, deadline) and page.url == scope["url"]:
            try:
                if not probe():
                    continue
            except (Error, RuntimeError):
                pass  # Use the full reading if a light probe cannot read this page.
        current = read_page(page)
        refresh_at = monotonic() + 0.35


def _text_wait_probe(page, expected):
    """Check rendered text in Chrome and bring back one boolean."""
    phrase = " ".join(expected.split()).lower()
    return page.evaluate(
        r"""phrase => (document.body?.innerText || '').replace(/\s+/g, ' ').toLowerCase().includes(phrase)""",
        phrase,
    )


def _wait_state_matches(states, expected):
    """Compare the requested state consistently in a probe and a full reading."""
    if expected in ("enabled", "disabled"):
        return bool(states.get("disabled")) == (expected == "disabled")
    return states.get("checked") is (expected == "checked")


def _state_wait_probe(page, target, expected):
    """Ask Chrome about one node. A missing node needs a full reading."""
    session = _observations[page]["session"]
    node = _target_ax_node(session, target)
    return node is None or _wait_state_matches(_ax_states(node), expected)


def _batch_text_evidence(reading, expected):
    """Find one full page text entry, ignoring case and extra whitespace."""
    expected = " ".join(expected.split()).casefold()
    for text in reading.get("text_nodes", {}).values():
        normalized = " ".join(text.split())
        if normalized.casefold() == expected:
            return normalized
    return None


def _wait_for_batch_text(page, verification, reading, before_batch, check_cancel):
    """Check fresh confirmation text in the document the batch started in."""
    def match(current):
        return _batch_text_evidence(current, verification["text"]), None

    current, evidence, reason = _poll_page(
        page, reading, before_batch, verification.get("timeout", 3), match, check_cancel,
        probe=lambda: _text_wait_probe(page, verification["text"]),
    )
    return current, {"matched": evidence is not None, "evidence": evidence, "reason": reason}


def wait_for_page(page, action, observation, check_cancel=None):
    """Wait briefly for page text or a known control's state."""
    validate_wait(action, observation["controls"])

    def match(current):
        """Look for the requested text fragment or state in this reading."""
        if "text" in action:
            text = current["content"] + chr(10) + chr(10).join(
                control["name"] for control in current["controls"].values()
            )
            return action["text"].casefold() in text.casefold(), None
        control = current["controls"].get(action["backend_node_id"])
        if control is None:
            return False, "The waiting target disappeared. Review the fresh reading."
        return _wait_state_matches(control["states"], action["state"]), None

    def probe():
        if "text" in action:
            return _text_wait_probe(page, action["text"])
        return _state_wait_probe(page, action["backend_node_id"], action["state"])
    current, matched, reason = _poll_page(
        page, observation, observation, action.get("timeout", 3), match, check_cancel, probe=probe,
    )
    return {"matched": bool(matched), "reason": reason, "observation": current}


# Release Playwright; Chrome launched by this file closes too.
def close_browser(playwright):
    _observations.clear()
    playwright.stop()

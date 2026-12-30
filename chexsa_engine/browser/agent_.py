"""Keep asking what to do next until the request ends or the agent must stop."""

import json
import os
from pathlib import Path
from hashlib import sha256
from time import monotonic
import re
from urllib.parse import urlsplit

from playwright.sync_api import Error

from plugins.canvas_ import assignment_path, canvas_command, canvas_intent, canvas_origin

from chexsa_engine.browser import routes_
from chexsa_engine.browser.browser_ import (
    click_node,
    inspect_control,
    list_tabs,
    select_tab,
    select_option,
    selected_page_text,
    set_checked,
    open_browser,
    press_navigation_key,
    read_page,
    read_options,
    scroll_page,
    scroll_region,
    type_node,
    upload_file,
    run_action_group,
    wait_for_page,
)
from chexsa_engine.browser.llm_ import choose_engine, get_reply
from chexsa_engine.observations_ import find_page_text, page_outline
from chexsa_engine.files_ import matches_file_receipt, write_file
from app_runtime_ import (
    check_cancelled,
    delete_browser_checkpoint,
    list_browser_checkpoints,
    read_browser_checkpoint,
    save_browser_checkpoint,
)
from chexsa_engine.task_metrics_ import measure_task, record_outcome, time_step


def _simple_open_url(request):
    """Recognize only an exact Open URL request, including its explicit scheme."""
    match = re.fullmatch(r"\s*open[ \t]+(https?://[^\s]+)\s*", request, re.I)
    if not match:
        return None
    url = match[1]
    try:
        address = urlsplit(url)
        if address.hostname and not address.username and not address.password:
            # Access the port here too so invalid port text cannot reach Chrome.
            _ = address.port
            return url
    except ValueError:
        pass
    return None


def _document_handoff_request(message):
    """Read the explicit file and app in a request ending with 'open it in Notepad'."""
    match = re.search(
        r'\b(?:and|then)\s+open\s+(?:it|(?:the\s+)?(?:saved\s+|exported\s+)?(?:file|document)'
        r'|"(?P<quoted>[^"]+\.(?:txt|md|docx))"|(?P<filename>[\w.-]+\.(?:txt|md|docx)))'
        r'\s+in\s+(?P<app>[\w][\w .()+-]{0,79})[.!?]?\s*$',
        message, re.IGNORECASE,
    )
    if match is None:
        return None

    destination = match["quoted"] or match["filename"]
    if destination is None:
        named = re.findall(
            r'\b(?:as|to)\s+(?:"([^"]+\.(?:txt|md|docx))"|([\w.-]+\.(?:txt|md|docx)))(?![\w.])',
            message[:match.start()], re.IGNORECASE,
        )
        if len(named) == 1:
            destination = named[0][0] or named[0][1]
    return {"app": match["app"].rstrip(" ."), "destination": destination}


def _open_handoff_export(task, state, desktop, program, requested_app):
    """Give Windows only the current verified export's path and receipt."""
    from chexsa_engine.desktop.desktop_ import open_saved_document

    receipts = task.get("file_receipts", {})
    if len(receipts) != 1:
        return None
    path, digest = next(iter(receipts.items()))
    source = task.get("export_sources", {}).get(path)
    if not source:
        return None

    if not matches_file_receipt(path, digest):
        record_outcome("partial")
        return "The saved document changed before the Windows handoff. Check the file before opening it."

    desktop["recent_files"] = [path]
    desktop["_cancel"] = state.get("_cancel")
    state["engine"] = "desktop"
    try:
        window = open_saved_document(program, path, digest, lambda: check_cancelled(state))
    except InterruptedError:
        raise
    except Exception:
        if not matches_file_receipt(path, digest):
            desktop.pop("recent_files", None)
        record_outcome("partial")
        return f"Saved {path}. Windows could not confirm that {requested_app} opened it."

    desktop.update(window=window, process_id=window.process_id(), executable=program.name)
    record_outcome("verified")
    return f"Opened {path} in {requested_app}. Source page {source}"


def _run_document_handoff(message, state, browser, desktop, executable):
    """Save from the browser and open the file in the user-named Windows app."""
    from chexsa_engine.desktop.desktop_ import find_document_app

    export = _document_handoff_request(message)
    if export is None:
        return "Name the Windows app where you want the exported document opened."

    program = find_document_app(executable, export["app"])
    check_cancelled(state)
    state["engine"] = "browser"
    browser["_cancel"] = state.get("_cancel")
    prior = browser.get("_browser_task")
    answer = run_agent(message, browser, export=export)
    task = browser.get("_browser_task")
    if task is prior or task is None or task["status"] != "finished":
        return answer

    check_cancelled(state)
    result = _open_handoff_export(task, state, desktop, program, export["app"])
    if result is not None:
        return result
    record_outcome("unverified")
    return "The Windows handoff needs one verified browser export. Browser stage: " + answer


def run_auto_agent(message, state, browser, desktop):
    """Choose an existing engine and keep that engine's objects in its own state."""
    from chexsa_engine.desktop.desktop_agent_ import run_desktop_agent

    with measure_task(state):
        check_cancelled(state)
        url = _simple_open_url(message)
        if url:
            state["engine"] = "browser"
            browser["_cancel"] = state.get("_cancel")
            return _open_url_locally(message, url, browser)

        saved = browser.get("_browser_task", {})
        resuming = message.strip().casefold() in ("continue", "resume", "/continue", "/resume")
        first_word = message.strip().casefold().split(maxsplit=1)[:1]
        is_checkpoint = first_word in (["/checkpoint"], ["/restore"], ["/forget_task"], ["/remember"], ["/tasks"])
        map_request = first_word and first_word[0] in routes_.COMMANDS
        if map_request or routes_.named_goal(message, browser) or is_checkpoint or (resuming and saved.get("status") == "paused"):
            choice = {"mode": "browser"}
        else:
            choice = choose_engine(message)
        check_cancelled(state)
        state["engine"] = choice.get("mode")
        if "reply" in choice:
            return choice["reply"]
        if choice["mode"] == "browser_file_desktop":
            return _run_document_handoff(message, state, browser, desktop, choice["executable"])
        if choice["mode"] == "browser":
            browser["_cancel"] = state.get("_cancel")
            previous = browser.get("_browser_task")
            previous_count = len(previous.get("history", [])) if previous else 0
            answer = run_agent(message, browser)
            # Pass only exports from this request, not files from an earlier task.
            task = browser.get("_browser_task") or {}
            start = previous_count if task is previous else 0
            paths = [
                item["result"]["saved_path"]
                for item in task.get("history", [])[start:]
                if item["action"]["action"] == "save_capture"
                and isinstance(item["result"], dict) and item["result"].get("verified") is True
            ]
            if paths:
                desktop["recent_files"] = list(dict.fromkeys(paths))
            return answer
        desktop["_cancel"] = state.get("_cancel")
        return run_desktop_agent(message, desktop)


def _record_group_history(entry, planned, progress):
    """Give the next decision actual completed targets and the remaining plan."""
    completed = progress["completed"]
    entry["action"]["actions"] = [*completed, *planned[len(completed):]]
    entry["result"] = {
        "completed": len(completed),
        "remaining": progress["remaining"],
        "stopped": progress["stopped"],
    }
    if "verification" in progress:
        entry["result"]["verification"] = progress["verification"]
    return entry["result"]


def _save_checkpoint(task, browser):
    """Keep what was verified or sent, without storing live browser IDs."""
    actions = dict(task.get("saved_progress", {}))
    for entry in task["history"]:
        kind = entry["action"]["action"]
        result = entry["result"]
        if kind in ("type", "set_checked", "select_option", "upload_file", "click"):
            if result != "Not completed.":
                actions[kind] = actions.get(kind, 0) + 1
        elif kind == "batch" and isinstance(result, dict):
            actions["group_actions"] = actions.get("group_actions", 0) + result.get("completed", 0)

    reading = task.get("_observation") or {}
    # A sent click is still unproven if the process stops before a final answer.
    sent_click = bool(actions.get("click"))
    sent_click = sent_click or any(
        entry["action"]["action"] == "batch"
        and isinstance(entry["result"], dict)
        and any(item["action"] == "click" for item in entry["action"]["actions"][
            :entry["result"].get("completed", 0)
        ])
        for entry in task["history"]
    )
    record = {
        "request": task["request"],
        "url": reading.get("url", task.get("saved_url", "")),
        "status": task["status"],
        "progress": actions,
        "files": task.get("file_receipts", {}),
        "pending": bool(
            task.get("in_flight") or task.get("review_only")
            or (sent_click and task["status"] != "finished")
        ),
    }
    task["checkpoint_id"] = save_browser_checkpoint(
        record, browser.get("_checkpoint_path"), task.get("checkpoint_id")
    )
    return task["checkpoint_id"]


def _save_if_enabled(task, browser):
    """Update a task only after the user has enabled its disk checkpoint."""
    if task.get("checkpoint_id"):
        _save_checkpoint(task, browser)


def _check_saved_files(receipts):
    """Separate changed or missing exports from those with the saved version."""
    checked, changed = [], []
    for name, digest in receipts.items():
        (checked if matches_file_receipt(name, digest) else changed).append(name)
    return checked, changed


def _restore_checkpoint(task_id, browser):
    """Find the saved tab and start a new, inspection-only browser reading."""
    record = read_browser_checkpoint(task_id, browser.get("_checkpoint_path"))
    url = record["url"]
    if not url:
        return "This checkpoint has no saved page to inspect."
    if browser.get("playwright") is None:
        browser["playwright"], browser["page"] = open_browser()

    check_cancelled(browser)
    pages = [
        page for page in browser["page"].context.pages
        if not page.is_closed() and page.url == url
    ]
    if len(pages) != 1:
        return "Open one tab at the saved page in Chexsa's browser, then restore again."

    page = browser["page"] = pages[0]
    observation = read_page(page)
    if observation["url"] != url:
        return "The saved page changed while opening. Restore again after checking the tab."
    receipts = record.get("files", {})
    kept, changed = _check_saved_files(receipts)
    task = {
        "request": record["request"],
        "status": "paused",
        "review_only": True,
        "in_flight": None,
        "_observation": observation,
        "scope": tuple(observation.get(key) for key in ("page_id", "document_id", "url")),
        "checkpoint_id": task_id,
        "saved_progress": record["progress"],
        "file_receipts": receipts,
        "history": [{
            "action": {"action": "observe"},
            "result": {
                "note": "Saved history is historical. Inspect fresh evidence only.",
                "saved_status": record["status"],
                "saved_action_counts": record["progress"],
                "prior_input_may_have_been_sent": record["pending"],
                "verified_files": kept,
                "changed_or_missing_files": changed,
            },
        }],
    }
    browser["_browser_task"] = task
    return "Saved browser task restored for inspection. Enter /continue to check the current page."


# Keep one request and its action history together while working in the browser.
def run_agent(message, browser, *, export=None):
    """Run one browser request and keep its local model call count."""
    with measure_task(browser, share=True):
        return _run_request(message, browser, export=export)


def _run_request(message, browser, *, export=None):
    """Start a request, or continue its saved progress using a new page reading.

    Example: after Stop, enter 'continue' in the same browser session.
    The checkpoint lives only in memory; closing Chexsa clears it.
    """
    check_cancelled(browser)
    parts = message.strip().split(maxsplit=1)
    if parts and parts[0].casefold() in routes_.COMMANDS and export is None:
        return routes_.map_command(browser, parts)

    goal = routes_.named_goal(message, browser) if export is None else None
    if goal:
        result = routes_.open_named(browser, goal)
        return f'Opened and verified {result["heading"]} at {result["page"]}.'

    remember = bool(parts and parts[0].casefold() == "/remember")
    if remember:
        if len(parts) != 2:
            return "Enter /remember followed by a browser request."
        message = parts[1]
    if parts and parts[0].casefold() == "/tasks":
        tasks = list_browser_checkpoints(browser.get("_checkpoint_path"))
        return "\n".join(f"{task_id} {status}" for task_id, status in tasks) or "No saved browser tasks."
    if parts and parts[0].casefold() == "/checkpoint":
        task = browser.get("_browser_task")
        if task is None:
            return "There is no browser task to save."
        task_id = _save_checkpoint(task, browser)
        return f"Saved local browser checkpoint {task_id}."
    if parts and parts[0].casefold() == "/forget_task":
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{32}", parts[1]):
            return "Enter /forget_task followed by the checkpoint ID."
        task = browser.get("_browser_task")
        if task and task.get("checkpoint_id") == parts[1]:
            task.pop("checkpoint_id", None)
        deleted = delete_browser_checkpoint(parts[1], browser.get("_checkpoint_path"))
        return "Saved checkpoint deleted." if deleted else "No saved browser task has that ID."
    if parts and parts[0].casefold() == "/restore":
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{32}", parts[1]):
            return "Enter /restore followed by the saved browser checkpoint ID."
        return _restore_checkpoint(parts[1], browser)
    if parts and parts[0].casefold() == "/canvas":
        return canvas_command(
            parts[1] if len(parts) > 1 else "",
            browser,
            lambda: check_cancelled(browser),
            lambda url: _open_assignment(browser, url),
        )
    route = None if remember or export is not None else _canvas_route(message, browser)
    if route is not None and route[0] != "browse":
        return _run_canvas_request(route, browser, message)

    # A saved site is just a starting page. The normal browser chooses every next step.
    home = route[1] if route else _requested_home(message)
    if home:
        _start_site(browser, home)

    command = message.strip().casefold()
    saved = browser.get("_browser_task")
    resuming = not remember and (
        command in ("/continue", "/resume")
        or (command in ("continue", "resume") and saved is not None and saved["status"] != "finished")
    )
    if resuming:
        task = saved
        if task is None or task["status"] == "finished":
            return "No unfinished browser request to continue. Give a new request."
        if task.get("review_only"):
            task["history"].append(
                {
                    "action": {"action": "observe"},
                    "result": "Recovery is inspection only: previous input may have been sent. Use fresh evidence; do not send new input.",
                }
            )
    else:
        if saved and saved.get("review_only") and message == saved["request"]:
            return "The previous attempt may already have changed the page. Enter /continue to inspect its result before repeating it."
        task = {
            "request": message,
            "history": [],
            "status": "running",
            "in_flight": None,
        }
        if export is not None:
            task["handoff_export"] = export
        browser["_browser_task"] = task
        if remember:
            _save_checkpoint(task, browser)

    if resuming and (browser.get("page") is None or browser["page"].is_closed()):
        return "The saved browser tab is closed. Start a new request; old targets will not be reused."
    task["status"] = "running"
    started = monotonic()
    task["deadline"] = started + max(0, 600 - task.get("active_seconds", 0))
    try:
        answer = _run_browser_task(task, browser, resuming)
        if remember:
            return f"{answer}\nCheckpoint: {task['checkpoint_id']}"
        return answer
    except (Exception, KeyboardInterrupt):
        # Keep progress, but let the CLI or app display the original error or Stop.
        task["status"] = "paused"
        raise
    finally:
        task["active_seconds"] = task.get("active_seconds", 0) + (monotonic() - started)
        task.pop("deadline", None)
        # Limits and repeated-action stops must protect prior input too.
        if task["status"] == "paused":
            task["review_only"] = (
                task.get("review_only", False)
                or task["in_flight"] is not None
                or any(
                    entry["action"]["action"] == "click"
                    or (
                        entry["action"]["action"] == "batch"
                        and any(
                            item["action"] == "click"
                            for item in entry["action"]["actions"][
                                : entry["result"].get("completed", 0)
                            ]
                        )
                    )
                    for entry in task["history"]
                    if isinstance(entry["result"], dict)
                    or entry["action"]["action"] == "click"
                )
            )
            # A pause is useful for recovery, but it does not verify completion.
            record_outcome("uncertain" if task["review_only"] else "paused")
            # A failed write must leave the last durable intent available.
            try:
                _save_if_enabled(task, browser)
            except Exception as error:
                raise RuntimeError("Could not update the local task checkpoint. Check its previous state.") from error


def _canvas_route(message, browser):
    """Check if the user wants to work with a Canvas assignment."""
    known_assignment = bool(browser.get("_canvas_link"))
    page = browser.get("page")
    school = os.getenv("CANVAS_URL", "").strip()
    url = getattr(page, "url", "")
    if not known_assignment and school and isinstance(url, str) and url:
        try:
            assignment_path(url, school)
            known_assignment = True
        except ValueError:
            pass
    route = canvas_intent(message, known_assignment, bool(browser.get("_canvas_review")))
    if school and re.search(r"\bcanvas\b", message, re.I) and not (route and route[1]):
        # A list or deadline question needs the dashboard, not a single file.
        overview = re.search(r"\b(?:due|upcoming|deadlines?|assignments|courses|classes|todo)\b", message, re.I)
        if overview and (route is None or route[0] in ("view", "status", "open")):
            return "browse", canvas_origin(school) + "/"

    if route is None and school and "this assignment" in message.casefold():
        candidate = canvas_intent(message, has_assignment=True)
        if candidate and candidate[0] in ("outline", "open_outline"):
            return candidate
    return route


def is_canvas_request(message, browser):
    """Let Desktop chat send Canvas work to the browser agent."""
    return _canvas_route(message, browser) is not None


def _canvas_tab(browser, school):
    """Use the focused assignment tab or the only matching tab."""
    if browser.get("playwright") is None:
        browser["playwright"], browser["page"] = open_browser()
    pages = []
    for page in browser["page"].context.pages:
        if page.is_closed():
            continue
        try:
            assignment_path(page.url, school)
        except ValueError:
            continue
        pages.append(page)
    if len(pages) == 1:
        return pages[0].url

    focused = []
    for page in pages:
        try:
            if page.evaluate("document.hasFocus()"):
                focused.append(page)
        except Error:
            continue  # The tab may have closed while we checked it.
    if len(focused) == 1:
        return focused[0].url
    return ""


def _requested_home(message):
    """Find the user's own site address. Example: "Open Work" -> "https://work.test/"."""
    words = message.strip().casefold()
    saved = os.getenv("CHEXSA_SITES", "").strip()
    school = os.getenv("CANVAS_URL", "").strip()
    if not saved and not school:
        return ""

    # Only use names the user actually mentioned. Keep the rest of the address book local.
    try:
        sites = json.loads(saved) if saved else {}
    except json.JSONDecodeError:
        raise ValueError("Check your site names and addresses in CHEXSA_SITES.") from None
    if not isinstance(sites, dict):
        raise ValueError('Use a JSON object for CHEXSA_SITES, e.g. {"Work":"https://work.test/"}.')

    if school and re.search(r"\bcanvas\b", words):
        sites["Canvas"] = canvas_origin(school) + "/"

    homes = set()
    for name, address in sites.items():
        if not name.strip():
            continue
        alias = re.escape(name.strip().casefold())
        if not re.search(rf"\b(?:open|visit|go to|on|in|from|at) (?:my )?{alias}(?![\w./-])", words):
            continue
        home = routes_.page_key(address)
        if not home or not home.startswith("https://"):
            raise ValueError("Give this site a plain HTTPS home address without login details.")
        homes.add(home)

    if len(homes) > 1:
        raise ValueError("Which site should I start with?")
    return next(iter(homes), "")


def _start_site(browser, home):
    """Start from a trusted home page. Leave other tabs and unsaved edits alone."""
    check_cancelled(browser)
    if browser.get("playwright") is None:
        browser["playwright"], browser["page"] = open_browser()

    current = browser["page"]
    tabs = [tab for tab in current.context.pages if not tab.is_closed() and tab.url == home]
    if current in tabs:
        return
    if len(tabs) > 1:
        raise ValueError("Several tabs show this site. Select the one you want to use.")
    if tabs:
        browser["page"] = tabs[0]
        return

    # Use a new tab rather than leaving a form the user might be editing.
    page = current.context.new_page()
    if not current.is_closed():
        browser.setdefault("owned_tabs", {})[page] = current
    browser["page"] = page
    _navigate(page, {"action": "navigate", "url": home})
    check_cancelled(browser)


def _find_assignment(browser, school, message):
    """Tell the browser what counts as a destination, without prescribing the steps."""
    def matches(url):
        """Accept only a real assignment address at the configured school."""
        try:
            assignment_path(url, school)
            return True
        except ValueError:
            return False

    _start_site(browser, canvas_origin(school) + "/")
    return routes_.locate_page(browser, "Locate the exact assignment page for: " + message, matches)


def _run_canvas_request(route, browser, message):
    """Find the assignment, then call the Canvas tool for the user."""
    action, arguments = route
    if action == "review_again":
        review = browser["_canvas_review"]
        action = "attach"
        arguments = f"{review['school']}{review['assignment']} | {review['file']}"
    if action == "choose_file":
        return "Ask me to draft the Canvas assignment, or give me the file path in quotes."
    url, separator, extra = arguments.partition("|")
    url = url.strip()
    located = False
    if not url and action != "submit":
        school = os.getenv("CANVAS_URL", "").strip()
        if not school:
            return "Which school site should I use? Set CANVAS_URL in .env or give me its home address."
        if action != "open" and not os.getenv("CANVAS_TOKEN", "").strip():
            return "Set CANVAS_TOKEN in .env and restart Chexsa to read your Canvas assignment."

        # "This assignment" can mean the current tab. A named task may be somewhere else.
        current = re.search(r"\b(?:this|that) (?:canvas )?(?:assignment|homework)\b", message, re.I)
        if current:
            url = _canvas_tab(browser, school)
        elif action == "status" and re.fullmatch(
            r"(?:check|show) (?:my |the )?(?:canvas )?(?:submission )?status[.!?]*",
            message.strip(), re.I,
        ):
            url = browser.get("_canvas_link", "")

        if not url:
            # An unfinished search must never leave a different file ready to submit.
            browser.pop("_canvas_review", None)
            browser.pop("_canvas_link", None)
            url, question = _find_assignment(browser, school, message)
            if not url:
                return question
            located = True

    arguments = url + (" | " + extra.strip() if separator else "")
    return canvas_command(
        f"{action} {arguments}".strip(),
        browser,
        lambda: check_cancelled(browser),
        lambda link: _open_assignment(browser, link, located=located),
    )


def _open_assignment(browser, url, *, located=False):
    """Open the checked Canvas link in the current Chrome session."""
    if browser.get("playwright") is None:
        browser["playwright"], browser["page"] = open_browser()
    elif browser["page"].is_closed():
        browser["page"] = browser["page"].context.new_page()
    check_cancelled(browser)
    if located and browser["page"].url == url:
        return
    browser["page"].goto(url, wait_until="domcontentloaded", timeout=30000)
    check_cancelled(browser)


def _capture_text(task, text, source=None):
    """Keep a bounded string locally and return only a short handle to the model."""
    if not text.strip():
        return {"reason": "No readable text was found."}
    if len(text) > 200_000:
        return {"reason": "The text is too large. Choose a smaller selection."}
    artifacts = task.setdefault("artifacts", {})
    if len(artifacts) >= 3:
        return {"reason": "This task already holds three text captures."}
    number = len(artifacts) + 1
    artifacts[number] = text
    if source:
        task.setdefault("capture_sources", {})[number] = source
    return {"capture": number, "characters": len(text)}


def _save_capture(task, action):
    """Save existing captured text in a new file and verify it through the file tool."""
    text = task.get("artifacts", {}).get(action["capture"])
    if text is None:
        raise RuntimeError("Capture the text in this task before saving it.")
    if "draft" in action:
        draft = action["draft"]
        if (
            "handoff_export" not in task or not isinstance(draft, str)
            or not draft.strip() or len(draft) > 16_000
        ):
            raise RuntimeError("Give a short document based on the captured page.")
        text = draft
    target = Path(action["path"])
    if target.suffix.lower() not in (".txt", ".md", ".docx"):
        raise RuntimeError("Save captured text to a .txt, .md, or .docx file.")
    requested = task.get("handoff_export", {}).get("destination")
    if requested and target != Path(requested):
        raise RuntimeError("Save the document under the filename given in the request.")
    parts = target.parts[1:] if target.is_absolute() else target.parts
    if target.is_reserved() or any(":" in part for part in parts):
        raise RuntimeError("Use the name of a regular text or Word document.")
    if target.is_absolute():
        if (
            len(target.drive) != 2 or target.drive[1] != ":"
            or action["path"] not in re.findall(r'"([^"]+)"', task["request"])
        ):
            raise RuntimeError("Give the full destination path in double quotes, or use a filename.")
    elif len(target.parts) != 1 or target.drive:
        raise RuntimeError("Use one filename in Chexsa's output folder.")
    try:
        path = write_file(str(target), text)
    except FileExistsError:
        raise RuntimeError("That file already exists. Choose a new filename.") from None
    # Keep a version locally so a resumed task can distinguish the saved file from edits.
    task.setdefault("file_receipts", {})[path] = sha256(Path(path).read_bytes()).hexdigest()
    source = task.get("capture_sources", {}).get(action["capture"])
    if source:
        task.setdefault("export_sources", {})[path] = source
    return {"saved_path": path, "verified": True}


def _attachment_path(request, page_url, name):
    """Limit file attachments to a quoted path and a site named by the user."""
    def origin(url):
        """Ignore query, path, and fragment when comparing the allowed site."""
        try:
            address = urlsplit(url)
            if address.scheme in ("http", "https") and address.hostname:
                return (
                    address.scheme,
                    address.hostname,
                    address.port or (443 if address.scheme == "https" else 80),
                )
        except ValueError:
            pass
        return None

    current = origin(page_url)
    links = re.findall(r'https?://[^\s"<>]+', request)
    if current is None or not any(origin(url.rstrip(".,)")) == current for url in links):
        raise RuntimeError("Name the attachment's destination with a full web address.")
    if not any(match == name for match in re.findall(r'"([^"]+)"', request)):
        raise RuntimeError("Give the local file's full path in double quotes.")

    path = Path(name)
    if not path.is_absolute() or len(path.drive) != 2 or path.drive[1] != ":":
        raise RuntimeError("Use an absolute path on a local drive.")
    if path.is_reserved() or any(":" in part for part in path.parts[1:]):
        raise RuntimeError("Use a regular local file.")
    resolved = path.resolve(strict=True)
    if resolved != path or not resolved.is_file():
        raise RuntimeError("Use the full path of a regular file without redirects.")
    return resolved


@time_step("action")
def _navigate(page, action):
    """Navigate within the selected tab and report whether history was available."""
    kind = action["action"]
    options = {"wait_until": "domcontentloaded", "timeout": 30000}
    if kind in ("navigate", "new_tab"):
        page.goto(action["url"], **options)
        return "Navigation finished."
    move = page.go_back if kind == "go_back" else page.go_forward
    old_url = page.url
    response = move(**options)
    moved = response is not None or page.url != old_url
    return "History navigation finished." if moved else "No URL change observed. Read the current page."


def _open_url_locally(request, url, browser):
    """Open a written URL, then report the actual destination without model calls."""
    if browser.get("playwright") is None:
        browser["playwright"], browser["page"] = open_browser()
    elif browser["page"].is_closed():
        browser["page"] = browser["page"].context.new_page()
    page = browser["page"]
    check_cancelled(browser)
    _navigate(page, {"action": "navigate", "url": url})
    check_cancelled(browser)
    reading = read_page(page)
    routes_.learn_if_enabled(browser, reading)
    browser["_browser_task"] = {
        "request": request, "history": [], "status": "finished",
        "in_flight": None, "_observation": reading,
    }
    destination = reading["url"]
    if destination.startswith(("http://", "https://")):
        record_outcome("verified")
        return f"Opened {destination}"
    return "Chrome did not reach a web page. Check the tab."


def _run_browser_task(task, browser, resuming=False):
    """Use saved results for planning, while getting all executable IDs afresh."""
    message, history = task["request"], task["history"]
    # The CLI keeps this dictionary so later requests can reuse the same Chrome tab.
    check_cancelled(browser)
    page = browser.get("page")
    observation = read_page(page) if page is not None and not page.is_closed() else None
    scope = (
        tuple(observation.get(key) for key in ("page_id", "document_id", "url"))
        if observation
        else None
    )
    routes_.learn_if_enabled(browser, observation)
    same_document = task.get("scope") == scope
    if resuming and not same_document:
        task["review_only"] = True
        history.append(
            {
                "action": {"action": "observe"},
                "result": "The saved page/document changed. Earlier progress is historical; inspect only and ask for a new request before sending input.",
            }
        )
    task["scope"] = scope
    last_action = None
    last_observation = None
    listed_tabs = {}
    # Old snapshots are comparison data only. All action IDs come from the new reading.
    previous = task.get("_observation") if resuming and same_document else None
    task["_observation"] = observation
    _save_if_enabled(task, browser)

    # Each turn can make one model call. This fixed limit prevents endless API calls.
    for step in range(10):
        check_cancelled(browser)
        if monotonic() >= task["deadline"]:
            task["status"] = "paused"
            return "This task reached its active time limit. Check the page before continuing."
        used = task.get("decisions_used", 0)
        if used >= 40:
            task["status"] = "paused"
            return "This task reached its total model decision limit. Check the page before starting another request."
        task["decisions_used"] = used + 1
        if "handoff_export" in task:
            action = get_reply(message, observation, history, previous, export=task["handoff_export"])
        else:
            action = get_reply(message, observation, history, previous)
        # Stop or the deadline may have arrived while the model was replying.
        check_cancelled(browser)
        if monotonic() >= task["deadline"]:
            task["status"] = "paused"
            return "This task reached its active time limit before the next action."
        if action["action"] not in ("switch_tab", "list_tabs"):
            listed_tabs = {}
        if action["action"] == "reply":
            # A reply ends the run: an answer, missing information, or a final report.
            task["status"] = "finished"
            _save_if_enabled(task, browser)
            return action["text"]
        if task.get("review_only") and action["action"] not in (
            "find_elements",
            "discover",
            "find_text",
            "inspect_region",
            "outline",
            "list_tabs",
            "read_options",
            "inspect_control",
            "capture_page_text",
            "capture_selection",
            "wait_for",
            "observe",
        ):
            task["status"] = "paused"
            return "The previous input outcome is uncertain. Inspection only: no new input was sent. Check the page before starting another request."
        if action == last_action and observation == last_observation:
            task["status"] = "paused"
            return "Stopped because the AI repeated an action without a page change. Please check the page."

        if action["action"] in ("navigate", "observe", "list_tabs"):
            # Talking to Chexsa alone does not open Chrome.
            if browser.get("playwright") is None:
                browser["playwright"], browser["page"] = open_browser()
            elif browser["page"].is_closed():
                browser["page"] = browser["page"].context.new_page()
            page = browser["page"]

        next_observation = None
        group_error = None
        entry = {"action": action.copy(), "result": "Not completed."}
        history.append(entry)
        # Save input intent before execution. An exception must not erase it.
        if action["action"] in ("click", "type", "set_checked", "select_option", "upload_file"):
            task["in_flight"] = action.copy()
            _save_if_enabled(task, browser)
        # Any action error leaves this function immediately. Uncertain actions are not retried.
        if action["action"] == "observe":
            result = "Browser connected; current page will be read."
        elif action["action"] == "discover":
            result = "See the requested group's tool descriptions in the next decision."
        elif action["action"] in ("find_elements", "find_text", "inspect_region"):
            result = "Local search requested; fresh matches are supplied with the next observation."
        elif action["action"] in ("navigate", "go_back", "go_forward", "new_tab"):
            if action["action"] == "new_tab":
                previous_page = page
                page = page.context.new_page()
                browser.setdefault("owned_tabs", {})[page] = previous_page
                browser["page"] = page
            result = _navigate(page, action)
        elif action["action"] == "close_tab":
            previous_page = browser.get("owned_tabs", {}).get(page)
            if previous_page is None or previous_page.is_closed():
                raise RuntimeError("The current tab was not opened by Chexsa or its original tab is closed.")
            # Let the site handle its own unsaved-change prompts.
            page.close(run_before_unload=True)
            if not page.is_closed():
                try:
                    page.wait_for_event("close", timeout=1500)
                except Error:
                    if not page.is_closed():
                        raise RuntimeError("Chrome did not confirm the tab closed. Check it before continuing.") from None
            browser["owned_tabs"].pop(page)
            page = browser["page"] = previous_page
            result = "Closed the Chexsa tab and returned to the original tab."
        elif action["action"] == "outline":
            result = page_outline(observation, action["offset"])
        elif action["action"] == "list_tabs":
            tabs, listed_tabs = list_tabs(page)
            result = {"tabs": tabs}
        elif action["action"] == "switch_tab":
            page = select_tab(listed_tabs, action["tab"])
            browser["page"] = page
            listed_tabs = {}
            result = "Selected the listed tab. Read its current page."
        elif action["action"] == "save_capture":
            result = _save_capture(task, action)
            if action.get("finish") or "handoff_export" in task:
                entry["result"] = result
                task["status"] = "finished"
                _save_if_enabled(task, browser)
                record_outcome("verified")
                return "Created and verified file: " + result["saved_path"]
        elif action["action"] == "capture_page_text":
            result = _capture_text(task, observation.get("content", ""), observation.get("url"))
        elif action["action"] == "capture_selection":
            result = _capture_text(task, selected_page_text(page), observation.get("url"))
        elif action["action"] == "inspect_control":
            result = inspect_control(page, observation, action["backend_node_id"])
        elif action["action"] == "read_options":
            result = read_options(page, action["backend_node_id"], action.get("offset", 0))
        elif action["action"] == "press_navigation_key":
            press_navigation_key(page, action["key"])
            result = "Navigation key sent. Check the current focus or dialog."
        elif action["action"] == "scroll":
            if "backend_node_id" in action:
                moved = scroll_region(page, action["backend_node_id"], action["direction"])
            else:
                moved = scroll_page(page, action["direction"])
            result = {"moved": moved}
        elif action["action"] == "follow_link":
            label = routes_.follow_link(page, observation, action["backend_node_id"])
            result = f"Followed {label}. Check the new page for the requested result."
        elif action["action"] == "click":
            click_node(page, action["backend_node_id"])
            result = "Click sent. Check the new observation for its outcome."
        elif action["action"] == "upload_file":
            path = _attachment_path(message, page.url, action["path"])
            result = upload_file(page, action["backend_node_id"], path)
        elif action["action"] == "select_option":
            select_option(page, action["backend_node_id"], action["label"])
            result = {"option": action["label"], "verified": True}
        elif action["action"] == "set_checked":
            next_observation = set_checked(
                page, observation, action["backend_node_id"], action["checked"]
            )
            result = {"checked": action["checked"], "verified": True}
        elif action["action"] == "type":
            type_node(page, action["backend_node_id"], action["text"])
            result = "Text entered and the field value verified."
            task["in_flight"] = None
        elif action["action"] == "batch":

            def remember(progress):
                """Keep completed counts even if Stop interrupts this group."""
                _record_group_history(entry, action["actions"], progress)
                task["in_flight"] = progress["attempting"]
                if progress.get("observation") is not None:
                    task["_observation"] = progress["observation"]
                _save_if_enabled(task, browser)

            # The browser rechecks targets between actions without consulting the model.
            group = run_action_group(
                page,
                action["actions"],
                observation,
                lambda: check_cancelled(browser),
                remember,
                **({"verify": action["verify"]} if "verify" in action else {}),
            )
            next_observation = group["observation"]
            result = _record_group_history(entry, action["actions"], group)
            group_error = group["error"]
        elif action["action"] == "wait_for":
            waiting = wait_for_page(
                page, action, observation, lambda: check_cancelled(browser)
            )
            next_observation = waiting["observation"]
            result = {"matched": waiting["matched"], "reason": waiting["reason"]}
        else:
            raise RuntimeError("Unsupported agent action. Nothing was run.")

        entry["result"] = result
        if group_error:
            task["review_only"] = True
            raise RuntimeError(
                f"Stopped after {result['completed']} actions were sent or verified. {group_error} Do not repeat the group automatically."
            )
        last_action, last_observation = action.copy(), observation
        # Observe after every action; the next decision gets current nodes and page state.
        check_cancelled(browser)
        # A tab list needs addresses only. Read the selected page after switching.
        if action["action"] == "list_tabs" and observation is None:
            continue

        previous = observation
        observation = (
            next_observation if next_observation is not None else read_page(page)
        )
        routes_.learn_if_enabled(browser, observation)
        task["in_flight"] = None
        if action["action"] == "find_text":
            entry["result"] = {
                "source": observation["url"],
                **find_page_text(observation, action["query"], action.get("offset", 0)),
            }
        task["_observation"] = observation
        task["scope"] = tuple(
            observation.get(key) for key in ("page_id", "document_id", "url")
        )
        if action["action"] == "batch" and "verification" in result:
            verification = result["verification"]
            if not verification["matched"]:
                task["status"] = "paused"
                # Stop here so a missing result cannot trigger a repeat click.
                return f"The batch ran, but its result could not be verified. {verification['reason']} Use /continue to inspect the page."
            if action["verify"].get("finish", False):
                task["status"] = "finished"
                _save_if_enabled(task, browser)
                record_outcome("verified")
                return f"Completed. The page showed “{verification['evidence']}”."
        _save_if_enabled(task, browser)

    task["status"] = "paused"
    return "Stopped after 10 model decisions. The request may be unfinished; please check the page."

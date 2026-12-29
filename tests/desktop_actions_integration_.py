"""Exercise the rebuilt desktop actions on disposable windows, without an AI API."""

import ctypes
from ctypes import wintypes
from pathlib import Path
import subprocess
import sys

import win32api
import win32con
import win32gui

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pywinauto import Desktop
from pywinauto.timings import wait_until
from chexsa_engine.desktop.desktop_ import click_control, read_window, type_text


# Create a tiny real Windows app with duplicate buttons and ordinary text fields.
def fixture():
    counts = {101: 0, 102: 0}
    popup = None

    def events(handle, message, word, data):
        nonlocal popup
        if message == win32con.WM_COMMAND and (word & 0xFFFF) in counts:
            number = word & 0xFFFF
            counts[number] += 1
            win32gui.SetWindowText(win32gui.GetDlgItem(handle, 301), f"{counts[101]},{counts[102]}")
            return 0
        if message == win32con.WM_APP + 1:
            win32gui.DestroyWindow(win32gui.GetDlgItem(handle, 101))
            return 0
        if message == win32con.WM_APP + 2:
            if word and popup is None:
                popup = win32gui.CreateWindowEx(
                    win32con.WS_EX_TOOLWINDOW | win32con.WS_EX_NOACTIVATE,
                    "STATIC", "Fixture confirmation", win32con.WS_POPUP | win32con.WS_CAPTION | win32con.WS_VISIBLE,
                    140, 140, 280, 90, handle, 0, definition.hInstance, None,
                )
            elif not word and popup is not None:
                win32gui.DestroyWindow(popup)
                popup = None
            return 0
        if message == win32con.WM_APP + 3:
            # Replace the actual editor. Its app ID stays 202 but its runtime ID changes.
            old = win32gui.GetDlgItem(handle, 202)
            win32gui.DestroyWindow(old)
            win32gui.SetWindowText(win32gui.GetDlgItem(handle, 402), "Town" if word else "City")
            edit = win32gui.CreateWindow(
                "EDIT", "Old content", child | win32con.WS_BORDER,
                20, 180, 530, 70, handle, 202, definition.hInstance, None,
            )
            # Keep the original label immediately before the edit in tab order.
            win32gui.SetWindowPos(edit, win32gui.GetDlgItem(handle, 402), 0, 0, 0, 0,
                                  win32con.SWP_NOMOVE | win32con.SWP_NOSIZE | win32con.SWP_NOACTIVATE)
            return 0
        if message == win32con.WM_DESTROY:
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(handle, message, word, data)

    definition = win32gui.WNDCLASS()
    definition.hInstance = win32api.GetModuleHandle(None)
    definition.lpszClassName = "ChexsaDesktopFixture"
    definition.lpfnWndProc = events
    definition.hbrBackground = win32con.COLOR_WINDOW + 1
    win32gui.RegisterClass(definition)
    crowded = "--reading-fixture" in sys.argv
    # The reading benchmark uses native values and never needs to take keyboard focus.
    extra_style = win32con.WS_EX_NOACTIVATE if crowded else 0
    root = win32gui.CreateWindowEx(extra_style, definition.lpszClassName, "Chexsa desktop fixture",
        win32con.WS_OVERLAPPEDWINDOW | win32con.WS_VISIBLE, 80, 80, 620, 360,
        0, 0, definition.hInstance, None)
    child = win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.WS_TABSTOP
    for number, x in ((101, 20), (102, 180)):
        win32gui.CreateWindow("BUTTON", "Write", child, x, 20, 130, 35, root, number, definition.hInstance, None)
    completion = crowded or "--completion-fixture" in sys.argv
    for number, y, flags in ((201, 80, 0), (202, 180, win32con.ES_READONLY)):
        if completion:
            label = {201: "Name", 202: "City"}[number]
            win32gui.CreateWindow("STATIC", label, child, 20, y - 22, 150, 20, root, number + 200,
                                  definition.hInstance, None)
            flags = 0
        # Single-line fields expose a native value, so this benchmark needs no keyboard focus.
        layout = 0 if completion else win32con.ES_MULTILINE
        win32gui.CreateWindow("EDIT", "Old content", child | win32con.WS_BORDER | layout | flags,
            20, y, 530, 70, root, number, definition.hInstance, None)
    win32gui.CreateWindow("STATIC", "0,0", win32con.WS_CHILD | win32con.WS_VISIBLE,
        20, 265, 200, 30, root, 301, definition.hInstance, None)
    if completion:
        win32gui.CreateWindow("BUTTON", "Alerts", child | win32con.BS_AUTOCHECKBOX, 240, 265, 150, 25,
                              root, 302, definition.hInstance, None)
    if crowded:
        for index in range(64):
            win32gui.CreateWindow(
                "STATIC", f"Form detail {index + 1}", child,
                20 + index % 8 * 70, 305 + index // 8 * 3, 70, 14, root,
                500 + index, definition.hInstance, None,
            )
    if "--visual-fixture" in sys.argv:
        from os import getpid

        print(root, getpid(), flush=True)
    else:
        print(root, flush=True)
    win32gui.PumpMessages()


# Cross-process edit text needs WM_GETTEXT; GetWindowText only reads its old caption.
def _edit_text(handle):
    buffer = ctypes.create_unicode_buffer(4096)
    send = ctypes.windll.user32.SendMessageW
    send.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    send(handle, win32con.WM_GETTEXT, len(buffer), ctypes.addressof(buffer))
    return buffer.value


def test_native_window(test_mouse=True):
    "Checks clicking and typing in a disposable Windows test app, including duplicate buttons."
    process = subprocess.Popen([sys.executable, __file__, "--fixture"], stdout=subprocess.PIPE,
                               text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    handle = int(process.stdout.readline())
    try:
        window = Desktop(backend="uia").window(handle=handle).wrapper_object()
        observation = read_window(window)
        buttons = [(node, control) for node, control in observation["controls"].items()
                   if control.element_info.control_type == "Button" and control.element_info.name == "Write"]
        assert len(buttons) == 2
        target = next(node for node, control in buttons if control.element_info.automation_id == "102")
        click_control(observation, target)
        wait_until(5, 0.1, lambda: win32gui.GetWindowText(win32gui.GetDlgItem(handle, 301)) == "0,1")
        try:
            click_control(observation, target)
            raise AssertionError("Old reading was accepted")
        except RuntimeError:
            pass
        observation = read_window(window)
        edit = next(node for node, control in observation["controls"].items() if control.element_info.automation_id == "201")
        if test_mouse:
            click_control(observation, edit)  # Exercise the guarded mouse fallback too.
            observation = read_window(window)
        else:
            print("SKIP: physical mouse fallback; this test process cannot move the cursor.", flush=True)
        literal = "AI + education ^ % ~ (test) {ENTER}\nCaf\u00e9 \U0001f600"
        type_text(observation, edit, literal)
        actual = _edit_text(win32gui.GetDlgItem(handle, 201)).replace("\r\n", "\n")
        assert actual == literal, (repr(actual), repr(literal))
        observation = read_window(window)
        type_text(observation, edit, "")
        assert _edit_text(win32gui.GetDlgItem(handle, 201)) == ""
        observation = read_window(window)
        readonly = next(node for node, control in observation["controls"].items() if control.element_info.automation_id == "202")
        try:
            type_text(observation, readonly, "Must not change")
            raise AssertionError("Readonly field was changed")
        except RuntimeError as error:
            assert "read-only" in str(error)
        assert _edit_text(win32gui.GetDlgItem(handle, 202)) == "Old content"
        removed = next(node for node, control in buttons if control.element_info.automation_id == "101")
        win32gui.SendMessage(handle, win32con.WM_APP + 1, 0, 0)
        try:
            click_control(observation, removed)
            raise AssertionError("Detached target was accepted")
        except RuntimeError:
            pass
        assert win32gui.GetWindowText(win32gui.GetDlgItem(handle, 301)) == "0,1"
        print("PASS: duplicate buttons, stale/detached IDs, literal text, clearing, readonly.", flush=True)
    finally:
        if win32gui.IsWindow(handle):
            win32gui.PostMessage(handle, win32con.WM_CLOSE, 0, 0)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()  # Only our disposable fixture process can be killed here.
            process.wait()


def test_connected_agent():
    "Checks the desktop loop on a real test window with fake model replies."
    import json
    import os
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from chexsa_engine.desktop import desktop_agent_ as agent

    process = subprocess.Popen([sys.executable, __file__, "--fixture"], stdout=subprocess.PIPE,
                               text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    handle = int(process.stdout.readline())
    try:
        window = Desktop(backend="uia").window(handle=handle).wrapper_object()
        initial = read_window(window)
        target = next(node for node, control in initial["controls"].items() if control.element_info.automation_id == "201")
        essay = " ".join(["learning"] * 300)
        payloads = []
        def choose(**kwargs):
            payload = json.loads(kwargs["messages"][-1]["content"])
            payloads.append(payload)
            count = len(payload["previous_actions"])
            if count == 0:
                name, arguments = "type_text", {"node_id": list(target), "text": "Too short"}
            elif count == 1:
                assert "Nothing typed" in payload["previous_actions"][-1]["result"]
                assert payload["previous_actions"][-1]["arguments"]["text"] == "Too short"
                name, arguments = "type_text", {"node_id": list(target), "text": essay}
            else:
                assert all("text" not in action["arguments"] for action in payload["previous_actions"])
                name, arguments = "reply", {"text": "Written and verified", "done": True}
            call = SimpleNamespace(function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))])
        client = Mock()
        client.chat.completions.create.side_effect = choose
        with patch.object(agent, "_client", client), patch.dict(os.environ, {"LLM_MODEL": "fake"}), \
             patch.object(agent, "type_text", wraps=agent.type_text) as entry:
            state = {"window": window, "process_id": process.pid}
            result = agent.run_desktop_agent("Write 300 words in the first field of this open test window", state)
        actual = _edit_text(win32gui.GetDlgItem(handle, 201))
        assert actual == essay and len(actual.split()) == 300
        assert result == "Written and verified"
        assert len(payloads) == 3 and entry.call_count == 1
        print("PASS: native tool calling, wrong-count rejection, real 300-word entry, fresh completion check. Zero API calls.", flush=True)
    finally:
        if win32gui.IsWindow(handle):
            win32gui.PostMessage(handle, win32con.WM_CLOSE, 0, 0)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def test_word():
    "Checks text entry in a new disposable Word document without editing personal documents."
    import win32com.client
    word = win32com.client.DispatchEx("Word.Application")
    existing_documents = word.Documents.Count
    word.Visible = True
    document = word.Documents.Add()
    try:
        document.Content.Text = "Old test content."
        document.Activate()
        word.Activate()
        window = Desktop(backend="uia").window(handle=document.ActiveWindow.Hwnd).wrapper_object()
        print("Word window class:", win32gui.GetClassName(window.handle), "root matches:", win32gui.GetAncestor(window.handle, 2) == win32gui.GetForegroundWindow(), flush=True)
        observation = read_window(window)
        targets = []
        for node, control in observation["controls"].items():
            if control.element_info.control_type == "Document":
                try:
                    if "Old test content." in control.iface_text.DocumentRange.GetText(-1):
                        targets.append(node)
                except Exception:
                    pass
        assert len(targets) == 1, "Could not identify one editable Word document"
        text = "AI impact on education\n\nAI can support learning and help teachers prepare lessons.\nLiteral symbols: + ^ % ~ (test) {ENTER}. Caf\u00e9"
        try:
            result = type_text(observation, targets[0], text)
        except RuntimeError:
            print("Word target foreground:", win32gui.GetForegroundWindow() == window.handle, "editor focused:", observation["controls"][targets[0]].has_keyboard_focus(), flush=True)
            print("Word fixture actual text:", ascii(document.Content.Text), flush=True)
            print("Word fixture expected:", ascii(text), flush=True)
            raise
        actual = document.Content.Text.replace("\r", "\n")
        assert actual in (text, text + "\n"), repr(actual)
        assert "verified" in result
        print("PASS: Word document replaced and independently verified, including literal symbols and Unicode.", flush=True)
    finally:
        document.Close(SaveChanges=0)  # Discard only the document created by this test.
        if not existing_documents:
            word.Quit(SaveChanges=0)


def test_visual_window():
    """Check visual input on our own disposable window with scripted replies."""
    import win32process
    from chexsa_engine.desktop.visual_ import capture_window, physical_pixels, run_visual_task

    process = subprocess.Popen(
        [sys.executable, __file__, "--fixture", "--visual-fixture"],
        stdout=subprocess.PIPE,
        text=True,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    handle = None
    try:
        # A venv launcher can start a second Python process to own the window.
        fixture_handle, fixture_pid = map(int, process.stdout.readline().split())
        assert win32process.GetWindowThreadProcessId(fixture_handle)[1] == fixture_pid
        handle = fixture_handle
        try:
            win32gui.SetForegroundWindow(handle)
        except win32gui.error:
            pass
        if win32gui.GetForegroundWindow() != handle:
            print("SKIP: Windows did not let the disposable fixture take foreground focus.")
            return

        frame = capture_window(handle)
        assert frame["image"].width > 100 and frame["image"].height > 100
        assert frame["image"].getbbox(), "Fixture screenshot was blank."
        print("PASS: Captured a real disposable window in memory.", flush=True)

        with physical_pixels():
            try:
                # Probe input without moving the cursor away from its current point.
                win32api.SetCursorPos(win32api.GetCursorPos())
            except win32api.error:
                print("SKIP: This Windows session does not allow physical cursor input.")
                return

        counter = win32gui.GetDlgItem(handle, 301)
        editor = win32gui.GetDlgItem(handle, 201)
        literal = "Café {ENTER} 😀"
        calls = 0

        def choose(request, frame, history):
            """Supply fixture points while the real engine captures and acts."""
            nonlocal calls
            index = calls
            calls += 1
            if index < 3:
                target = win32gui.GetDlgItem(handle, 102) if index < 2 else editor
                with physical_pixels():
                    left, top, right, bottom = win32gui.GetWindowRect(target)
                x1, y1, x2, y2 = frame["bounds"]
                x = ((left + right) // 2 - x1) * frame["preview"].width // (x2 - x1)
                y = ((top + bottom) // 2 - y1) * frame["preview"].height // (y2 - y1)
                action = {"action": "move", "x": x, "y": y}
                if index:
                    action.update(action="click", button="left", count=1)
            elif index == 3:
                assert win32gui.GetWindowText(counter) == "0,1"
                action = {"action": "press", "keys": ["CTRL", "A"]}
            elif index == 4:
                action = {"action": "type", "text": literal}
            else:
                assert _edit_text(editor) == literal
                action = {
                    "action": "finish",
                    "text": "Fixture updated",
                    "evidence": "Only the second button was pressed, and the field shows the literal text.",
                }
            return {"view": frame["id"], **action}

        result = run_visual_task("Update the disposable fixture", handle, {}, choose)
        assert "Fixture updated" in result and calls == 6
        assert win32gui.GetWindowText(counter) == "0,1"
        print("PASS: Real move, exact duplicate-button click, Ctrl+A, and Unicode typing. Six scripted decisions.")
    finally:
        if handle and win32gui.IsWindow(handle):
            win32gui.PostMessage(handle, win32con.WM_CLOSE, 0, 0)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


_HANDOFF_CASES = (
    {
        "host": "schedule.chexsa.test",
        "app": "Notepad",
        "exe": "notepad.exe",
        "suffix": ".txt",
        "html": "<main><h1>Practice schedule</h1><p>Review the agenda on Friday.</p></main>",
        "expected": "Practice schedule\nReview the agenda on Friday.",
    },
    {
        "host": "workshop.chexsa.test",
        "app": "Microsoft Word",
        "exe": "winword.exe",
        "suffix": ".docx",
        "html": "<main><h1>Workshop</h1><table><tr><th>Bring</th><td>One sample</td></tr></table></main>",
        "draft": "Workshop checklist\n- Bring one sample.",
        "expected": "Workshop checklist\n- Bring one sample.",
    },
)


def run_document_handoff_case(case, runtime, page, folder, filename, opened, *, separate=False, tokenizer=None):
    """Run a request against an isolated website and verify the real Windows document."""
    from hashlib import sha256
    import json
    from time import perf_counter
    from types import SimpleNamespace
    from unittest.mock import Mock, patch
    from chexsa_engine import files_
    from chexsa_engine.browser import agent_, llm_
    from chexsa_engine.desktop import desktop_ as windows
    from chexsa_engine.task_metrics_ import measure_task

    path = Path(folder).resolve() / filename
    url = "https://" + case["host"] + "/"
    operation = "Make a checklist from" if "draft" in case else "Copy the page text from"
    browser_request = f"{operation} {url} and save as {filename}"
    request = f'{browser_request}, then open it in {case["app"]}.'
    messages, replies = [], []
    launch_errors = []
    open_document = windows.open_saved_document

    def inspect_launch(*args):
        try:
            return open_document(*args)
        except Exception as error:
            launch_errors.append(f"{type(error).__name__}: {error}")
            raise

    def answer(**kwargs):
        """Supply decisions while production code performs browser and Windows work."""
        call = kwargs["messages"]
        messages.extend(message["content"] for message in call)
        if call[0]["content"].startswith("Choose"):
            if not separate:
                action = {"mode": "browser_file_desktop", "executable": case["exe"]}
            else:
                action = {"mode": "browser" if call[-1]["content"] == browser_request else "desktop"}
        else:
            payload = json.loads(call[-1]["content"])
            action = {"action": "navigate", "url": url}
            if payload.get("page", {}).get("url") == url:
                history = payload["previous_actions"]
                if history[-1]["action"]["action"] != "capture_page_text":
                    action = {"action": "capture_page_text"}
                else:
                    assert "stage" in payload
                    action = {"action": "save_capture", "capture": 1, "path": filename}
                    if "draft" in case:
                        action["draft"] = case["draft"]
        reply = json.dumps(action, separators=(",", ":"))
        replies.append(reply)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])

    client = Mock()
    client.chat.completions.create.side_effect = answer
    previous = set()
    win32gui.EnumWindows(lambda handle, seen: seen.add(handle), previous)
    state, browser, desktop = {}, {"page": page, "playwright": runtime}, {}
    page.goto("about:blank")
    try:
        started = perf_counter()
        with (
            patch.object(files_, "OUTPUT_DIR", path.parent),
            patch.object(llm_, "model_client", return_value=(client, "fixture")),
            patch.object(windows, "open_saved_document", side_effect=inspect_launch),
        ):
            if not separate:
                reply = agent_.run_auto_agent(request, state, browser, desktop)
            else:
                # Use the same browser export and Windows opener, with a second dispatch.
                with measure_task(state):
                    assert llm_.choose_engine(browser_request) == {"mode": "browser"}
                    agent_.run_agent(browser_request, browser, export={"destination": filename})
                    follow_up = f'Open the saved {filename} in {case["app"]}.'
                    assert llm_.choose_engine(follow_up) == {"mode": "desktop"}
                    program = windows.find_document_app(case["exe"], case["app"])
                    reply = agent_._open_handoff_export(browser["_browser_task"], state, desktop, program, case["app"])
        elapsed = perf_counter() - started
        assert state["last_metrics"]["outcome"] == "verified", (reply, launch_errors)
        assert files_.read_file(path) == case["expected"]
        task = browser["_browser_task"]
        assert task["export_sources"][str(path)] == url
        assert task["file_receipts"][str(path)] == sha256(path.read_bytes()).hexdigest()
        assert str(path) in reply and case["app"] in reply
        assert state["last_metrics"]["model_calls"] == len(replies) == (5 if separate else 4)
        result = {
            "site": case["host"], "app": case["app"], "seconds": round(elapsed, 3),
            "calls": len(replies), "mode": "two requests" if separate else "one request",
        }
        if tokenizer is not None:
            result.update(
                input_tokens=sum(len(tokenizer.encode(text).ids) for text in messages),
                output_tokens=sum(len(tokenizer.encode(text).ids) for text in replies),
            )
        return result
    finally:
        window = desktop.get("window")
        # Keep apps running between pairs. Record only windows created by this test.
        if window is not None and window.handle not in previous and win32gui.IsWindow(window.handle):
            opened.append((window.handle, filename))


def test_document_handoffs(*, compare=False, repeat=1, tokenizer=None):
    """Check both website and app pairs, with optional matched timings and token counts."""
    import json
    from os import getpid
    from tempfile import TemporaryDirectory

    from playwright.sync_api import sync_playwright

    fixtures = {case["host"]: case["html"] for case in _HANDOFF_CASES}
    with TemporaryDirectory(prefix="chexsa-handoff-", ignore_cleanup_errors=True) as folder, sync_playwright() as runtime:
        browser = runtime.chromium.launch(channel="chrome", headless=True)
        page = browser.new_page()

        def serve(route):
            """Serve a local fixture for each test origin and block external requests."""
            from urllib.parse import urlsplit

            html = fixtures.get(urlsplit(route.request.url).hostname)
            if html is None:
                route.abort()
            else:
                route.fulfill(status=200, body=html, content_type="text/html; charset=utf-8")

        page.route("**/*", serve)
        opened = []
        try:
            for trial in range(repeat):
                for index, case in enumerate(_HANDOFF_CASES):
                    policies = (False, True) if trial % 2 == 0 else (True, False)
                    for separate in policies if compare else (False,):
                        filename = f"chexsa-notes-{getpid()}-{trial}-{index}-{int(separate)}" + case["suffix"]
                        result = run_document_handoff_case(
                            case, runtime, page, folder, filename, opened, separate=separate, tokenizer=tokenizer,
                        )
                        if compare:
                            print(json.dumps({"trial": trial + 1, **result}), flush=True)
                        else:
                            print(f"PASS: {result['site']} to {result['app']} with {result['calls']} decisions.")
        finally:
            browser.close()
            for handle, filename in opened:
                if not win32gui.IsWindow(handle):
                    continue
                title = win32gui.GetWindowText(handle).casefold()
                if Path(filename).stem.casefold() in title:
                    win32gui.PostMessage(handle, win32con.WM_CLOSE, 0, 0)


def measure_local_completion(
    engine, window, handle, request, steps, expected, tokenizer, *, read_only=False, opens_popup=False,
    redraw=False, expected_stop=None, reset_first=False,
):
    """Run scripted choices on real controls, then check their values outside Chexsa."""
    import json
    import os
    from time import perf_counter
    from types import SimpleNamespace
    from unittest.mock import Mock, patch

    win32gui.SendMessage(handle, win32con.WM_APP + 2, 0, 0)
    if redraw:
        win32gui.SendMessage(handle, win32con.WM_APP + 3, 0, 0)
    name, city, box = (win32gui.GetDlgItem(handle, number) for number in (201, 202, 302))
    for edit in (name, city):
        win32gui.SendMessage(edit, win32con.WM_SETTEXT, 0, "Old content")
    win32gui.SendMessage(city, win32con.EM_SETREADONLY, int(read_only), 0)
    win32gui.SendMessage(box, win32con.BM_SETCHECK, win32con.BST_UNCHECKED, 0)
    initial = read_window(window)
    ids = {control.element_info.automation_id: list(node) for node, control in initial["controls"].items()}
    choices = {
        "text": ("type_text", {"node_id": ids["201"], "text": "Ada"}),
        "city": ("type_text", {"node_id": ids["202"], "text": "Oslo"}),
        "fields": ("type_fields", {"fields": [
            {"node_id": ids["201"], "text": "Ada"}, {"node_id": ids["202"], "text": "Oslo"},
        ]}),
        "check": ("toggle_control", {"node_id": ids["302"], "checked": True}),
        "reply": ("reply", {"text": "Finished and verified.", "done": True}),
    }
    remaining = iter(steps)
    calls = []

    def choose(**kwargs):
        """Keep only the fixture request and its scripted tool call for token counting."""
        step = next(remaining)
        tool, arguments = choices[step]
        if redraw and step == "city":
            # Read the actual new ID from the prompt. A script cannot see local controls.
            elements = json.loads(kwargs["messages"][-1]["content"])["window"]["elements"]
            matches = [line for line in elements.splitlines() if '] Edit "Town"' in line]
            assert len(matches) == 1, elements
            target = json.loads(matches[0].partition("] ")[0] + "]")
            assert target != ids["202"]
            arguments = dict(arguments, node_id=target)
        assert tool in {item["function"]["name"] for item in kwargs["tools"]}, tool
        # The script must be able to see the IDs it uses, just like a real decision.
        payload = json.loads(kwargs["messages"][-1]["content"])
        shown = payload["window"]["elements"]
        for target in arguments.get("fields", [arguments]):
            if "node_id" in target:
                prefix = json.dumps(target["node_id"], separators=(",", ":"))
                assert any(line.partition("] ")[0].replace(" ", "") + "]" == prefix for line in shown.splitlines())
        call = {"name": tool, "arguments": json.dumps(arguments, ensure_ascii=False)}
        calls.append((
            json.dumps({"messages": kwargs["messages"], "tools": kwargs["tools"]}, ensure_ascii=False),
            json.dumps(call, ensure_ascii=False),
        ))
        return SimpleNamespace(choices=[SimpleNamespace(
            message=SimpleNamespace(tool_calls=[SimpleNamespace(function=SimpleNamespace(**call))]),
        )])

    client = Mock()
    client.chat.completions.create.side_effect = choose
    state = {"window": window, "process_id": window.process_id()}
    error = None
    type_text_input = engine.type_text

    writes = []

    def write_and_update_form(*args):
        """Change the fixture after a verified edit, and count every write attempt."""
        writes.append(args[1])
        result = type_text_input(*args)
        if opens_popup:
            win32gui.SendMessage(handle, win32con.WM_APP + 2, 1, 0)
        if redraw and args[1] == ids["201"]:
            win32gui.SendMessage(handle, win32con.WM_APP + 3, 1, 0)
            if reset_first:
                win32gui.SendMessage(name, win32con.WM_SETTEXT, 0, "Cleared")
        return result

    with (
        patch.object(engine, "_client", client),
        patch.dict(os.environ, {"LLM_MODEL": "fixture"}),
        patch.object(engine, "read_window", wraps=engine.read_window) as full_read,
        patch.object(engine, "type_text", write_and_update_form),
    ):
        start = perf_counter()
        try:
            engine.run_desktop_agent(request, state)
        except RuntimeError as failure:
            error = str(failure)
        elapsed = perf_counter() - start

    if redraw:
        city = win32gui.GetDlgItem(handle, 202)
        assert writes.count(ids["201"]) == 1 and ids["202"] not in writes
        assert len(writes) == (1 if expected[1] == "Old content" else 2), writes

    actual = (_edit_text(name), _edit_text(city), win32gui.SendMessage(box, win32con.BM_GETCHECK, 0, 0))
    outcome = state["last_metrics"]["outcome"]
    assert actual == expected, (request, actual, expected, error)
    assert win32gui.GetWindowText(win32gui.GetDlgItem(handle, 301)) == "0,0"
    assert client.chat.completions.create.call_count == len(calls)
    if expected_stop:
        assert error and expected_stop in error and outcome == "failed", (error, outcome)
    elif read_only:
        assert error and "read-only" in error and outcome == "failed", (error, outcome)
    else:
        assert error is None, (request, error)

    return {
        "calls": len(calls),
        "blocked": error is not None,
        "full_reads": full_read.call_count,
        "observation_seconds": state["last_metrics"]["seconds"].get("observation", 0),
        "seconds": elapsed,
        "native_local_finish": outcome == "verified",
        "input_tokens": sum(len(tokenizer.encode(entry[0]).ids) for entry in calls),
        "output_tokens": sum(len(tokenizer.encode(entry[1]).ids) for entry in calls),
    }


def completion_benchmark_cli():
    """Compare a specified Git version and current code on the same Windows fixture."""
    import argparse
    import json
    from statistics import median
    from types import ModuleType
    from tokenizers import Tokenizer
    from chexsa_engine.desktop import desktop_agent_ as current

    parser = argparse.ArgumentParser(description="Measure verified Windows completion with scripted choices.")
    parser.add_argument("--completion-benchmark", action="store_true")
    parser.add_argument("--reading-benchmark", action="store_true")
    parser.add_argument("--prompt-benchmark", action="store_true")
    parser.add_argument("--redraw-benchmark", action="store_true")
    parser.add_argument("--baseline", required=True, help="Git commit to compare against")
    parser.add_argument("--tokenizer", type=Path, required=True)
    parser.add_argument("--repeat", type=int, choices=range(1, 21), default=5)
    args = parser.parse_args()
    tokenizer = Tokenizer.from_file(str(args.tokenizer))

    baseline = ModuleType("before_desktop_completion")
    path = "chexsa_engine/desktop/desktop_agent_.py"
    code = subprocess.check_output(["git", "show", f"{args.baseline}:{path}"], cwd=Path(__file__).resolve().parents[1])
    exec(compile(code, f"{args.baseline}:{path}", "exec"), baseline.__dict__)

    cases = [
        ("text", 'Set "Name" to "Ada"', ["text", "reply"], ("Ada", "Old content", 0)),
        ("fields", 'Fill "Name" with "Ada" and "City" with "Oslo"', ["fields", "reply"], ("Ada", "Oslo", 0)),
        ("checkbox", 'Check "Alerts"', ["check", "reply"], ("Old content", "Old content", 1)),
        ("extra step", 'Set "Name" to "Ada" and then check "Alerts"', ["text", "check", "reply"], ("Ada", "Old content", 1)),
        ("read-only", 'Set "City" to "Oslo"', ["city", "reply"], ("Old content", "Old content", 0)),
    ]
    if args.prompt_benchmark:
        cases.extend([
            ("separate fields", 'Fill "Name" with "Ada" and "City" with "Oslo"',
             ["text", "city", "reply"], ("Ada", "Oslo", 0)),
            ("ordinary request", "Enter Ada in Name, then turn on Alerts.",
             ["text", "check", "reply"], ("Ada", "Old content", 1)),
        ])
    crowded = args.reading_benchmark or args.prompt_benchmark or args.redraw_benchmark
    if args.redraw_benchmark:
        goal = 'Fill "Name" with "Ada" and "City" with "Oslo"'
        split = ["text", "city", "reply"]
        group = ["fields", "city", "reply"]
        cases = [
            ("stable group", goal, group, ("Ada", "Oslo", 0)),
            ("split redraw", goal, split, ("Ada", "Oslo", 0)),
            ("group redraw", goal, group, ("Ada", "Oslo", 0)),
            ("lost value", goal, split, ("Cleared", "Old content", 0)),
        ]
    elif crowded:
        cases.append(("popup fallback", 'Set "Name" to "Ada"', ["text", "reply"], ("Ada", "Old content", 0)))
    fixture_mode = "--reading-fixture" if crowded else "--completion-fixture"
    with subprocess.Popen(
        [sys.executable, __file__, fixture_mode],
        stdout=subprocess.PIPE, text=True, creationflags=subprocess.CREATE_NO_WINDOW,
    ) as process:
        try:
            handle = int(process.stdout.readline())
            window = Desktop(backend="uia").window(handle=handle).wrapper_object()
            for case, request, steps, expected in cases:
                versions = [("baseline", baseline), ("current", current)]
                samples = {name: [] for name, _ in versions}
                for index in range(args.repeat):
                    order = versions if index % 2 == 0 else versions[::-1]
                    for version, engine in order:
                        expected_stop = None
                        values = expected
                        if args.redraw_benchmark and version == "baseline" and case != "stable group":
                            # The old controller stopped at the new ID or kept the missing old ID pending.
                            expected_stop = "never verified" if case == "group redraw" else "named form"
                            if case == "split redraw":
                                values = ("Ada", "Old content", 0)
                        elif case == "lost value":
                            expected_stop = "changed after typing"

                        sample = measure_local_completion(
                            engine, window, handle, request, steps, values, tokenizer,
                            redraw=args.redraw_benchmark and case != "stable group",
                            expected_stop=expected_stop, reset_first=case == "lost value",
                            read_only=case == "read-only", opens_popup=case == "popup fallback",
                        )
                        samples[version].append(sample)

                for version, results in samples.items():
                    if args.redraw_benchmark:
                        passed = sum(result["native_local_finish"] for result in results)
                        blocked = sum(result["blocked"] for result in results)
                        assert passed + blocked == len(results)
                        print(json.dumps({
                            "case": case, "version": version, "runs": len(results),
                            "verified": passed, "stopped": blocked,
                            "median_ms": round(1000 * median(result["seconds"] for result in results), 1),
                            "totals": {
                                key: sum(result[key] for result in results)
                                for key in ("calls", "input_tokens", "output_tokens", "full_reads", "seconds")
                            },
                        }), flush=True)
                        continue

                    exact = case in ("text", "fields", "checkbox", "popup fallback")
                    early = exact and (version == "current" or crowded)
                    # Older reading runs still use the earlier controller for their baseline.
                    sequence = version == "current" and case in ("extra step", "separate fields")
                    if args.reading_benchmark:
                        baseline_reads = {
                            "text": 2, "fields": 3, "checkbox": 2, "extra step": 3,
                            "read-only": 1, "popup fallback": 2,
                        }[case]
                        saves_scan = version == "current" and exact and case != "popup fallback"
                        assert all(result["full_reads"] == baseline_reads - int(saves_scan) for result in results), results
                    expected_calls = 1 if early or case == "read-only" else len(steps) - int(sequence)
                    assert all(result["calls"] == expected_calls for result in results), results
                    assert all(result["native_local_finish"] is (early or sequence) for result in results), results
                    print(json.dumps({
                        "case": case, "version": version, "runs": len(results),
                        "verified_successes": 0 if case == "read-only" else len(results),
                        "blocked_failures": len(results) if case == "read-only" else 0,
                        "wrong_targets": 0,
                        "totals": {
                            key: sum(result[key] for result in results)
                            for key in ("calls", "input_tokens", "output_tokens", "full_reads")
                        },
                        "median_ms": round(1000 * median(result["seconds"] for result in results), 1),
                        "median_observation_ms": round(
                            1000 * median(result["observation_seconds"] for result in results), 1,
                        ),
                    }), flush=True)
        finally:
            process.terminate()


def handoff_cli():
    """Choose a smoke test or matched handoff measurement."""
    import argparse

    parser = argparse.ArgumentParser(description="Test document handoffs in Notepad and Word.")
    parser.add_argument("--handoff", action="store_true")
    parser.add_argument("--handoff-benchmark", action="store_true")
    parser.add_argument("--repeat", type=int, choices=range(1, 11), default=1)
    parser.add_argument("--tokenizer", type=Path)
    args = parser.parse_args()
    tokenizer = None
    if args.tokenizer:
        from tokenizers import Tokenizer

        tokenizer = Tokenizer.from_file(str(args.tokenizer))
    test_document_handoffs(compare=args.handoff_benchmark, repeat=args.repeat, tokenizer=tokenizer)


if __name__ == "__main__":
    benchmarks = ("--completion-benchmark", "--reading-benchmark", "--prompt-benchmark", "--redraw-benchmark")
    if any(flag in sys.argv for flag in benchmarks):
        completion_benchmark_cli()
    elif "--handoff" in sys.argv or "--handoff-benchmark" in sys.argv:
        handoff_cli()
    elif any(flag in sys.argv for flag in ("--fixture", "--completion-fixture", "--reading-fixture")):
        fixture()
    elif "--visual" in sys.argv:
        test_visual_window()
    else:
        test_native_window()
        test_connected_agent()
        test_word()
        print("Zero model calls. No personal documents used.")

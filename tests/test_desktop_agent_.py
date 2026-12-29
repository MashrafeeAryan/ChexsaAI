"""Test desktop tool calling and CLI wiring without API usage or real input."""

from contextlib import ExitStack
from copy import deepcopy
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import cli_
from chexsa_engine.desktop import desktop_
from chexsa_engine.desktop import desktop_agent_ as agent


# Make a native tool-call reply like the API returns, without calling the API.
def _response(name, arguments):
    call = SimpleNamespace(function=SimpleNamespace(name=name, arguments=json.dumps(arguments)))
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(tool_calls=[call]))])


def test_native_tool_payload_and_validation():
    "Checks that desktop tool requests contain allowed arguments and keep Windows objects local."
    client = Mock()
    client.chat.completions.create.return_value = _response("reply", {"text": "Hello", "done": False})
    observation = {"title": "Test", "elements": '[42, 1] Edit "Body"', "unavailable_controls": 0,
                   "window": object(), "controls": {(42, 1): object()}}
    with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
        assert agent.get_desktop_action("Hi", observation)["tool"] == "reply"
        sent = client.chat.completions.create.call_args.kwargs
        payload = json.loads(sent["messages"][-1]["content"])
        assert set(payload["window"]) == {"title", "elements", "unavailable_controls"}
        assert sent["tool_choice"] == "required" and sent["parallel_tool_calls"] is False
        for name, arguments in (("unknown", {}), ("click_control", {"node_id": [True]}),
                                ("reply", {"text": "Hi", "done": "yes"}),
                                ("observe", {"extra": 1})):
            client.chat.completions.create.return_value = _response(name, arguments)
            with unittest.TestCase().assertRaises(RuntimeError):
                agent.get_desktop_action("Test", observation)
        client.chat.completions.create.return_value.choices[0].message.tool_calls = []
        with unittest.TestCase().assertRaises(RuntimeError):
            agent.get_desktop_action("Test", observation)


# Supply fake desktop tools so the complete controller can run safely in unit tests.
def _tools(stack):
    names = ("find_app", "open_app", "press_key", "click_control", "type_text", "read_text", "_observe", "get_desktop_action")
    tools = {name: stack.enter_context(patch.object(agent, name)) for name in names}
    tools["find_app"].return_value = r"C:\Apps\example.exe"
    tools["open_app"].return_value.process_id.return_value = 12
    tools["_observe"].return_value = {"title": "Test", "elements": '[42, 1] Document "Body"'}
    tools["type_text"].return_value = "Text entered and verified."
    tools["press_key"].return_value = "Keys sent."
    return tools


def test_complete_desktop_flow():
    "Checks the open-app, new-document, type, and completion steps with fake tools."
    text = " ".join(["word"] * 300)
    request = "Open Word and write an essay in 300 words"
    actions = iter([
        {"tool": "open_app", "arguments": {"executable": "winword.exe"}},
        {"tool": "press_key", "arguments": {"keys": ["CTRL", "N"]}},
        {"tool": "type_text", "arguments": {"node_id": [42, 1], "text": text}},
        {"tool": "reply", "arguments": {"text": "Written and verified.", "done": True}},
    ])
    decisions = []
    with ExitStack() as stack:
        tools = _tools(stack)
        def choose(goal, observation, history):
            decisions.append((goal, deepcopy(history)))
            return next(actions)
        tools["get_desktop_action"].side_effect = choose
        tools["read_text"].return_value = text + "\n"
        assert agent.run_desktop_agent(request, {}) == "Written and verified."
        assert all(goal == request for goal, _ in decisions)
        assert [len(history) for _, history in decisions] == [0, 1, 2, 3]
        assert "text" not in decisions[-1][1][-1]["arguments"]
        tools["type_text"].assert_called_once()
        tools["read_text"].assert_called_once()
        assert tools["_observe"].call_count == 3


def test_word_count_before_input():
    "Checks that a wrong word count is rejected before text is entered."
    correct = " ".join(["word"] * 300)
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["read_text"].return_value = correct
        tools["get_desktop_action"].side_effect = [
            {"tool": "type_text", "arguments": {"node_id": [42, 1], "text": "Too short"}},
            {"tool": "type_text", "arguments": {"node_id": [42, 1], "text": correct}},
            {"tool": "reply", "arguments": {"text": "Finished", "done": True}},
        ]
        assert agent.run_desktop_agent("Write 300 words", {"window": Mock()}) == "Finished"
        tools["type_text"].assert_called_once_with(tools["_observe"].return_value, [42, 1], correct)


def test_unverified_completion_is_refused():
    "Checks that the model cannot claim writing is finished without matching saved evidence."
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["get_desktop_action"].return_value = {"tool": "reply", "arguments": {"text": "Done", "done": True}}
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "not been entered"):
            agent.run_desktop_agent("Write 300 words", {"window": Mock()})
        tools["type_text"].assert_not_called()
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["get_desktop_action"].side_effect = [
            {"tool": "type_text", "arguments": {"node_id": [42, 1], "text": "Hello"}},
            {"tool": "reply", "arguments": {"text": "Done", "done": True}},
        ]
        tools["read_text"].return_value = "Changed later"
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "changed after typing"):
            agent.run_desktop_agent("Write Hello", {"window": Mock()})


def test_failures_and_limits():
    "Checks that uncertain actions, repeated actions, and endless model calls stop."
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["get_desktop_action"].return_value = {"tool": "click_control", "arguments": {"node_id": [42, 1]}}
        tools["click_control"].side_effect = RuntimeError("Uncertain click")
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "Uncertain"):
            agent.run_desktop_agent("Click", {"window": Mock()})
        tools["get_desktop_action"].assert_called_once()
        tools["click_control"].assert_called_once()
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["get_desktop_action"].return_value = {"tool": "observe", "arguments": {}}
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "repeated"):
            agent.run_desktop_agent("Observe", {"window": Mock()})
        assert tools["get_desktop_action"].call_count == 2
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["get_desktop_action"].side_effect = [
            {"tool": "open_app", "arguments": {"executable": f"app{number}.exe"}} for number in range(10)
        ]
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "10 model decisions"):
            agent.run_desktop_agent("Open apps", {})
        assert tools["get_desktop_action"].call_count == 10


def test_cli_modes_and_exit():
    "Checks that desktop and browser modes call the right agent and exit cleanly."
    for mode in ("desktop", "browser"):
        with patch("builtins.input", side_effect=["Hi", "exit"]), patch("builtins.print"), \
             patch.object(cli_, "run_desktop_agent", return_value="Hello") as desktop, \
             patch.object(cli_, "run_agent", return_value="Hello") as browser:
            with patch.object(cli_.sys, "argv", ["chexsa", mode]):
                cli_.main()
            assert desktop.call_count == (1 if mode == "desktop" else 0)
            assert browser.call_count == (1 if mode == "browser" else 0)
    with patch.object(cli_.sys, "argv", ["chexsa"]), patch("builtins.input", return_value="exit"), patch("builtins.print"), \
         patch.object(cli_, "run_desktop_agent") as desktop, patch.object(cli_, "run_agent") as browser:
        cli_.main()
        desktop.assert_not_called()
        browser.assert_not_called()


def test_app_lookup_and_shortcut_guards():
    "Checks app lookup and keyboard shortcuts without allowing shell arguments or old readings."
    for name in ("winword.exe /x", "cmd.exe & other.exe", "C:\\Apps\\word.exe", "word"):
        with unittest.TestCase().assertRaises(ValueError):
            desktop_.find_app(name)
    with patch.object(desktop_, "which", return_value=None), patch.object(desktop_.winreg, "OpenKey"), \
         patch.object(desktop_.winreg, "QueryValueEx", return_value=(r"C:\Apps\winword.exe", 1)), \
         patch.object(desktop_.Path, "is_file", return_value=True):
        assert desktop_.find_app("winword.exe") == r"C:\Apps\winword.exe"
    window = Mock()
    window.element_info.runtime_id = (42, 10)
    window.descendants.return_value = []
    observation = desktop_.read_window(window)
    with patch.object(desktop_, "focus_window"):
        desktop_.press_key(observation, ["CTRL", "N"])
    window.type_keys.assert_called_once_with("^n", set_foreground=False, pause=0, turn_off_numlock=False)
    with unittest.TestCase().assertRaisesRegex(RuntimeError, "Read the window again"):
        desktop_.press_key(observation, ["ENTER"])


def test_startup_window_recovery():
    "Checks that a replaced startup window is found only inside the same app process."
    old, replacement, native = Mock(), Mock(), Mock()
    old.is_visible.return_value = False
    native.handle = 123
    with patch.object(agent, "Desktop") as desktop, patch.object(agent, "read_window", return_value={"title": "Ready"}), \
         patch.object(agent, "sleep"):
        desktop.return_value.windows.return_value = [native]
        desktop.return_value.window.return_value.wrapper_object.return_value = replacement
        state = {"window": old, "process_id": 12}
        assert agent._observe(state) == {"title": "Ready"}
        assert state["window"] is replacement
        desktop.return_value.windows.assert_called_once_with(process=12)


def test_closed_app_allows_a_new_request():
    "Checks that closing an app does not prevent a later request from opening it again."
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["_observe"].side_effect = [RuntimeError("Closed"), {"title": "New app", "elements": ""}]
        tools["get_desktop_action"].side_effect = [
            {"tool": "open_app", "arguments": {"executable": "winword.exe"}},
            {"tool": "reply", "arguments": {"text": "Opened", "done": True}},
        ]
        assert agent.run_desktop_agent("Open Word", {"window": Mock(), "process_id": 99}) == "Opened"
        tools["open_app"].assert_called_once()


def test_direct_file_task():
    "Checks file creation, existing-file protection, final completion, multiple files, and failed saves without an editor."
    from pathlib import Path
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as directory:
        path = Path(directory) / "hello.py"
        actions = [
            {"tool": "write_file", "arguments": {"path": str(path), "content": "print('hello')\n", "done": False}},
            {"tool": "reply", "arguments": {"text": str(path), "done": True}},
        ]
        with patch.object(agent, "get_desktop_action", side_effect=actions), patch.object(agent, "open_app") as launch, \
             patch.object(agent, "_observe") as observe:
            assert agent.run_desktop_agent("Create hello.py", {}) == str(path)
            assert path.read_text() == "print('hello')\n"
            launch.assert_not_called()
            observe.assert_not_called()
        with patch.object(agent, "get_desktop_action", return_value=actions[0]):
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "already exists"):
                agent.run_desktop_agent("Create hello.py", {})
        with patch.object(agent, "get_desktop_action", return_value=actions[1]):
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "not been created"):
                agent.run_desktop_agent("Create hello.py", {})
        def choose(request, observation, history):
            if not history:
                return actions[0]
            path.write_text("print('changed')\n")
            return actions[1]
        text_path = Path(directory) / "notes.txt"
        with patch.object(agent, "get_desktop_action", side_effect=[
            {"tool": "write_file", "arguments": {"path": str(text_path), "content": "Hello Mashrafee", "done": False}},
            {"tool": "reply", "arguments": {"text": "Saved", "done": True}},
        ]), patch.object(agent, "open_app") as launch:
            assert agent.run_desktop_agent("Create notes.txt containing Hello Mashrafee", {}) == "Saved"
            assert text_path.read_text() == "Hello Mashrafee"
            launch.assert_not_called()
        path.unlink()
        with patch.object(agent, "get_desktop_action", side_effect=choose):
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "file changed"):
                agent.run_desktop_agent("Create hello.py", {})


        # One request can save two files and finish immediately after the last save.
        paths = [Path(directory) / name for name in ("first.txt", "second.txt")]
        saves = [{"tool": "write_file", "arguments": {
            "path": str(target), "content": "Hello", "done": index == 1,
        }} for index, target in enumerate(paths)]
        with patch.object(agent, "get_desktop_action", side_effect=saves) as choose:
            result = agent.run_desktop_agent("Create first.txt and second.txt", {})
            assert choose.call_count == 2
            assert result.startswith("Created and saved:\n"), result
            assert {Path(line).resolve() for line in result.splitlines()[1:]} == {target.resolve() for target in paths}, result
            assert all(target.read_text() == "Hello" for target in paths)
        with patch.object(agent, "get_desktop_action", return_value=saves[-1]), \
             patch.object(agent, "write_file", side_effect=RuntimeError("File read-back failed")):
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "read-back failed"):
                agent.run_desktop_agent("Create second.txt", {})


def test_direct_word_document():
    "Checks that Word files can be created and verified without opening Word."
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from docx import Document
    for final_save in (True, False):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "essay.docx"
            content = "AI in education\n\nAI can help teachers and students."
            actions = [{"tool": "write_file", "arguments": {
                "path": str(path), "content": content, "done": final_save,
            }}]
            if not final_save:
                actions.append({"tool": "reply", "arguments": {"text": "Saved", "done": True}})
            with patch.object(agent, "get_desktop_action", side_effect=actions) as choose, \
                 patch.object(agent, "open_app") as launch, patch.object(agent, "_observe") as observe:
                result = agent.run_desktop_agent("Create a Word document called essay.docx", {})
                assert result
                assert choose.call_count == (1 if final_save else 2)
                launch.assert_not_called()
                observe.assert_not_called()
            assert "\n".join(p.text for p in Document(path).paragraphs) == content


# Let unittest run these functions without adding application or test classes.
def test_busy_window_keeps_changes_and_can_find_hidden_duplicates():
    """Find both Save buttons without sending the whole window or reusing old IDs."""
    clutter = [f'[{i}] Edit "Field {i}"' for i in range(1, 81)]
    buttons = ['[91] Button "Save" | in "Draft"', '[92] Button "Save" | in "Copy"']
    previous = {"title": "Editor", "window_id": (1,), "elements": "\n".join(clutter + buttons)}
    current = {**previous, "elements": previous["elements"] + '\n[93] Edit "File name"', "focused": (93,)}
    view = agent._window_view(current, previous, "Write a note")
    assert view["elements"].splitlines()[0] == '[93] Edit "File name"'
    assert view["view"]["added_or_changed"] == 1
    assert "[92]" not in view["elements"]

    found = agent._window_view(current, previous, "Write a note", {"query": "Save", "offset": 0})
    assert found["elements"].splitlines() == buttons
    assert found["view"]["matches"] == 2
    assert found["view"]["next_offset"] is None
    page = agent._window_view(current, previous, "Write a note", {"query": "", "offset": 30})
    assert page["elements"].splitlines()[0] == clutter[30]
    assert page["view"]["next_offset"] == 60


def test_compact_view_rejects_ids_it_did_not_show():
    """An omitted or replaced control must be found before the model can use it."""
    client = Mock()
    lines = [f'[{i}] Edit "Field {i}"' for i in range(1, 81)]
    observation = {"title": "Editor", "elements": "\n".join(lines), "unavailable_controls": 0}
    view = agent._window_view(observation, None, "Fill a field")
    with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
        for name, arguments in (
            ("click_control", {"node_id": [80]}),
            ("find_controls", {"query": "", "offset": True}),
            ("find_controls", {"query": "", "offset": -1}),
        ):
            client.chat.completions.create.return_value = _response(name, arguments)
            with unittest.TestCase().assertRaises(RuntimeError):
                agent.get_desktop_action("Fill a field", view)
        client.chat.completions.create.return_value = _response("click_control", {"node_id": [80]})
        found = agent._window_view(observation, None, "Fill a field", {"query": "Field 80", "offset": 0})
        assert agent.get_desktop_action("Fill a field", found)["arguments"]["node_id"] == [80]


def test_desktop_search_executes_on_the_full_fresh_reading():
    """Search exposes a replacement ID and the executor receives the real snapshot."""
    lines = [f'[{i}] Edit "Field {i}"' for i in range(1, 81)]
    before = {"title": "Editor", "elements": "\n".join(lines + ['[91] Button "Save"'])}
    after = {**before, "elements": "\n".join(lines + ['[92] Button "Save"'])}
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["_observe"].side_effect = [before, after, after]
        def choose(request, view, history):
            if not history:
                return {"tool": "find_controls", "arguments": {"query": "Save", "offset": 0}}
            if len(history) == 1:
                assert view["elements"] == '[92] Button "Save"'
                return {"tool": "click_control", "arguments": {"node_id": [92]}}
            return {"tool": "reply", "arguments": {"text": "Done", "done": True}}
        tools["get_desktop_action"].side_effect = choose
        assert agent.run_desktop_agent("Save the form", {"window": object()}) == "Done"
        tools["click_control"].assert_called_once_with(after, [92])


def test_file_save_keeps_the_previous_window_reading():
    """A non-final save keeps the previous reading after another desktop action."""
    lines = [f'[{i}] Edit "Field {i}"' for i in range(1, 41)]
    before = {"title": "Editor", "elements": "\n".join(lines), "window_id": (7,)}
    after = {**before, "elements": before["elements"] + '\n[91] Button "Apply"'}
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["_observe"].side_effect = [before, after, after]
        stack.enter_context(patch.object(agent, "write_file", return_value="example.txt"))
        tools["get_desktop_action"].side_effect = [
            {"tool": "observe", "arguments": {}},
            {"tool": "write_file", "arguments": {
                "path": "example.txt", "content": "Hello", "done": False,
            }},
            {"tool": "click_control", "arguments": {"node_id": [91]}},
            {"tool": "reply", "arguments": {"text": "Done", "done": False}},
        ]
        assert agent.run_desktop_agent("Save a note and apply", {"window": object()}) == "Done"
        view = tools["get_desktop_action"].call_args_list[2].args[1]
        assert view["view"]["added_or_changed"] == 1
        tools["click_control"].assert_called_once_with(after, [91])


def test_tools_require_a_window_reading():
    """Before opening an app, offer only tools that can run without a window."""
    client = Mock()
    create = client.chat.completions.create
    with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
        create.return_value = _response("open_app", {"executable": "notepad.exe"})
        assert agent.get_desktop_action("Open Notepad")["tool"] == "open_app"
        names = {tool["function"]["name"] for tool in create.call_args.kwargs["tools"]}
        assert names == {"open_app", "use_open_app", "write_file", "reply"}

        create.return_value = _response("press_key", {"keys": ["ENTER"]})
        with unittest.TestCase().assertRaises(RuntimeError):
            agent.get_desktop_action("Open Notepad")

        window = {"title": "Editor", "elements": '[1] Edit "Text"', "unavailable_controls": 0}
        assert agent.get_desktop_action("Press Enter", window)["tool"] == "press_key"


def test_remember_only_verified_file_paths():
    """A later request can refer to the files that actually saved."""
    state = {}
    with patch.object(agent, "get_desktop_action", return_value={
        "tool": "write_file", "arguments": {"path": "note.txt", "content": "Hi", "done": True},
    }), patch.object(agent, "write_file", return_value=r"C:\\Fixture\\note.txt") as save:
        agent.run_desktop_agent("Create note.txt", state)
        assert state["recent_files"] == [r"C:\\Fixture\\note.txt"]
        save.side_effect = FileExistsError
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "already exists"):
            agent.run_desktop_agent("Create note.txt", state)
        assert state["recent_files"] == [r"C:\\Fixture\\note.txt"]


def test_create_then_edit_the_same_file_through_the_model_tools():
    """Both Python and Word follow-up edits use the remembered path and a short excerpt."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    for filename, source, query, old, new in (
        ("fib.py", "def fib(n):\n    return n\n\ndef other():\n    return 7\n",
         "fib", "return n", "return max(0, n)"),
        ("report.docx", "Introduction\nKeep the introduction\nConclusion\nLong ending",
         "Conclusion", "Long ending", "Short ending"),
    ):
        with TemporaryDirectory() as directory:
            client = Mock()
            create = client.chat.completions.create
            state = {}
            path = Path(directory) / filename

            def choose(**kwargs):
                """Use the actual menu and excerpt to choose a fixture action."""
                payload = json.loads(kwargs["messages"][-1]["content"])
                names = {tool["function"]["name"] for tool in kwargs["tools"]}
                if payload["request"].startswith("Create"):
                    assert "edit_file" not in names
                    return _response("write_file", {"path": str(path), "content": source, "done": True})
                assert "read_file_section" in names and "edit_file" in names
                assert payload["recent_files"] == [str(path.resolve())]
                if not payload["previous_actions"]:
                    return _response("read_file_section", {"path": "", "query": query})
                excerpt = payload["previous_actions"][-1]["result"]
                assert old in excerpt["text"] and "version" not in excerpt
                assert "def other" not in excerpt["text"] and "Keep the introduction" not in excerpt["text"]
                return _response("edit_file", {"path": "", "old": old, "new": new, "done": True})

            create.side_effect = choose
            with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client), \
                 patch.object(agent, "open_app") as launch:
                agent.run_desktop_agent("Create " + filename, state)
                answer = agent.run_desktop_agent("Edit that same file", state)
                assert answer.startswith("Updated and verified:")
                assert create.call_count == 3
                launch.assert_not_called()
            assert agent.read_file(path) == source.replace(old, new, 1)


def test_explicit_file_replacement_and_ambiguous_targets():
    """An exact quoted change can run in one call, while an ambiguous path is refused."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory, patch.object(agent.files_, "OUTPUT_DIR", Path(directory)):
        path = Path(directory) / "note.txt"
        path.write_text("Hello", encoding="utf-8")
        client = Mock()
        client.chat.completions.create.return_value = _response("edit_file", {
            "path": "note.txt", "old": "Hello", "new": "Hi", "done": True,
        })
        with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
            agent.run_desktop_agent('In note.txt: replace "Hello" with "Hi"', {})
        assert path.read_text(encoding="utf-8") == "Hi"
        assert client.chat.completions.create.call_count == 1
        with unittest.TestCase().assertRaisesRegex(ValueError, "More than one"):
            agent._file_target("", "Edit that file", [str(path), str(path.with_name("other.txt"))])
        with unittest.TestCase().assertRaisesRegex(ValueError, "exact file"):
            agent._file_target("", "Edit folder/note.txt", [str(path.resolve())])


def test_reading_a_file_cannot_count_as_a_saved_edit():
    """An unrelated window reading cannot verify a file change."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory, ExitStack() as stack:
        path = Path(directory) / "note.txt"
        path.write_text("Original", encoding="utf-8")
        tools = _tools(stack)
        tools["get_desktop_action"].side_effect = [
            {"tool": "read_file_section", "arguments": {"path": "", "query": ""}},
            {"tool": "reply", "arguments": {"text": "Updated", "done": True}},
        ]
        state = {"window": object(), "recent_files": [str(path.resolve())]}
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "no file edit was saved"):
            agent.run_desktop_agent("Shorten that file", state)
        assert path.read_text(encoding="utf-8") == "Original"


def test_copy_from_a_recent_file_without_sending_its_text():
    """One tool moves the section. A later reply sees only the saved path."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory, patch.object(agent.files_, "OUTPUT_DIR", Path(directory)):
        source = Path(directory) / "notes.md"
        secret = "Fixture text stays inside the file tool."
        source.write_text("# Conclusion\n" + secret + "\n# Next\nLeave out", encoding="utf-8")
        client = Mock()
        state = {"recent_files": [str(source.resolve())]}

        def choose(**kwargs):
            """Use the real tool menu and check the data sent to the model."""
            sent = kwargs["messages"][-1]["content"]
            assert secret not in sent and "Leave out" not in sent
            payload = json.loads(sent)
            assert any(tool["function"]["name"] == "copy_file_text" for tool in kwargs["tools"])
            if not payload["previous_actions"]:
                return _response("copy_file_text", {
                    "source": "", "destination": "summary.txt", "section": "Conclusion", "done": False,
                })
            assert payload["previous_actions"][-1]["result"]["saved"]
            return _response("reply", {"text": "Copied", "done": True})

        client.chat.completions.create.side_effect = choose
        with (
            patch.dict(os.environ, {"LLM_MODEL": "fake"}),
            patch.object(agent, "_client", client),
            patch.object(agent, "open_app") as launch,
        ):
            answer = agent.run_desktop_agent("Copy the conclusion to summary.txt", state)
            assert answer == "Copied"
            launch.assert_not_called()

        target = Path(directory) / "summary.txt"
        assert target.read_text(encoding="utf-8") == secret
        assert state["recent_files"] == [str(target.resolve())]


def test_copy_refuses_changed_sources_and_unnamed_external_destinations():
    """A stale source or an unrequested save outside output stops the copy."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory:
        folder = Path(directory)
        source = folder / "notes.txt"
        source.write_text("Saved note", encoding="utf-8")
        state = {"recent_files": [str(source.resolve())]}
        outside = folder / "outside.txt"
        action = {"tool": "copy_file_text", "arguments": {
            "source": "", "destination": str(outside), "section": "", "done": True,
        }}
        with (
            patch.object(agent.files_, "OUTPUT_DIR", folder / "output"),
            patch.object(agent, "get_desktop_action", return_value=action) as choose,
        ):
            with unittest.TestCase().assertRaisesRegex(ValueError, "destination path"):
                agent.run_desktop_agent("Copy that file", state)
            assert not outside.exists()

            action["arguments"]["destination"] = "copy.txt"

            def change_source(*args, **kwargs):
                """Change the saved file while the model is deciding."""
                source.write_text("Changed since the request began", encoding="utf-8")
                return action

            choose.side_effect = change_source
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "changed while planning"):
                agent.run_desktop_agent("Copy that file to copy.txt", state)
            assert not (folder / "output" / "copy.txt").exists()


def test_desktop_counts_model_calls_without_recording_requests():
    """Count each fake API attempt, including invalid responses."""
    client = Mock()
    create = client.chat.completions.create
    create.return_value = _response("reply", {"text": "Hi", "done": False})
    state = {}
    with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
        assert agent.run_desktop_agent("Message", state) == "Hi"
        assert state["last_metrics"]["outcome"] == "unverified"
        assert state["last_metrics"]["model_calls"] == 1
        create.return_value = _response("invalid", {})
        with unittest.TestCase().assertRaises(RuntimeError):
            agent.run_desktop_agent("Another message", state)
        assert state["last_metrics"]["model_calls"] == 1
    assert create.call_count == 2


def test_csv_tool_reads_a_named_file_without_opening_a_window():
    """The fake model sees a short table, while the file tool does the reading."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    client = Mock()
    with TemporaryDirectory() as folder:
        path = Path(folder) / "small.csv"
        path.write_text("Name,Price\nExample,10", encoding="utf-8")
        client.chat.completions.create.side_effect = [
            _response("read_csv_rows", {"path": str(path), "columns": ["Price"], "offset": 0}),
            _response("reply", {"text": "The price is 10.", "done": False}),
        ]
        with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
            request = f'Read the Price column from "{path}"'
            assert agent.run_desktop_agent(request, {}) == "The price is 10."
    payload = json.loads(client.chat.completions.create.call_args_list[1].kwargs["messages"][-1]["content"])
    result = payload["previous_actions"][0]["result"]
    assert result["columns"] == ["Price"] and result["rows"] == [["10"]]


def test_csv_continuation_rejects_a_changed_file():
    """Reading another page cannot join rows from two different file versions."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as folder:
        path = Path(folder) / "small.csv"
        path.write_text("Name\nFirst item", encoding="utf-8")
        calls = []
        def choose(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                path.write_text("Name\nChanged to a larger record", encoding="utf-8")
            return {
                "tool": "read_csv_rows",
                "arguments": {"path": str(path), "columns": [], "offset": len(calls) - 1},
            }

        with patch.object(agent, "get_desktop_action", side_effect=choose):
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "CSV changed"):
                agent.run_desktop_agent(f'Read "{path}"', {})


def test_field_group_rejects_unseen_duplicate_and_noninteger_ids():
    """Validations are complete before the first group write can run."""
    one = {"node_id": [3, 10], "text": "Name"}
    two = {"node_id": [3, 20], "text": "Example"}
    ids = {(3, 10), (3, 20)}
    agent._validate_field_group([one, two], ids)
    for bad in ([one], [one, one], [one, dict(two, node_id=[3, 30])],
                [one, dict(two, node_id=[True, 20])], [one, dict(two, text=12)]):
        with unittest.TestCase().assertRaises(ValueError):
            agent._validate_field_group(bad, ids)


def test_field_group_stops_before_a_replaced_target():
    """A change after the first write never sends input to the old second field."""
    original = {
        "window_id": (42,),
        "controls": {(1,): object(), (2,): object()},
        "elements": '[1] Edit "First"\n[2] Edit "Second"',
    }
    changed = {**original, "controls": {(1,): object(), (3,): object()}}
    fields = [
        {"node_id": [1], "text": "A"},
        {"node_id": [2], "text": "B"},
    ]
    with (
        patch.object(agent, "type_text") as type_field,
        patch.object(agent, "_observe", return_value=changed),
    ):
        completed, after = agent._type_field_group(fields, original, {})
    assert completed == fields[:1] and after is changed
    type_field.assert_called_once_with(original, [1], "A")


def test_windows_agent_can_offer_one_group_for_multiple_fields():
    """A group is offered only when there are multiple text targets in view."""
    client = Mock()
    group = {"fields": [{"node_id": [1], "text": "A"}, {"node_id": [2], "text": "B"}]}
    client.chat.completions.create.return_value = _response("type_fields", group)
    reading = {
        "elements": '[1] Edit "First"\n[2] Edit "Second"',
        "title": "Fields", "unavailable_controls": 0,
    }
    with patch.object(agent, "_client", client), patch.dict(os.environ, {"LLM_MODEL": "fake"}):
        assert agent.get_desktop_action("Fill both fields", reading)["arguments"] == group
        with unittest.TestCase().assertRaises(RuntimeError):
            agent.get_desktop_action("Write 300 words", reading)


def test_partial_field_group_cannot_claim_verified_completion():
    """Verified first-field input cannot prove the entire request is complete."""
    reading = {
        "window_id": (42,), "controls": {(1,): object(), (2,): object()},
        "elements": '[1] Edit "First"\n[2] Edit "Second"',
    }
    fields = [{"node_id": [1], "text": "A"}, {"node_id": [2], "text": "B"}]
    steps = [
        {"tool": "type_fields", "arguments": {"fields": fields}},
        {"tool": "reply", "arguments": {"text": "Done", "done": True}},
    ]
    with (
        patch.object(agent, "get_desktop_action", side_effect=steps),
        patch.object(agent, "_observe", return_value=reading),
        patch.object(agent, "_type_field_group", return_value=(fields[:1], reading)),
    ):
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "never verified"):
            agent.run_desktop_agent("Fill both fields", {"window": object()})


def test_desktop_group_keeps_private_values_out_of_history():
    """The model plans both edits once, and history only reports their results."""
    reading = {
        "window_id": (42,), "controls": {(1,): object(), (2,): object()},
        "elements": '[1] Edit "First"\n[2] Edit "Second"',
    }
    fields = [
        {"node_id": [1], "text": "private first value"},
        {"node_id": [2], "text": "private second value"},
    ]
    def decide(request, observed, history):
        if not history:
            return {"tool": "type_fields", "arguments": {"fields": fields}}
        result = history[-1]
        assert result["arguments"] == {"targets": [[1], [2]]}
        assert result["result"] == {"verified": 2, "remaining": 0}
        assert "private" not in str(history)
        return {"tool": "reply", "arguments": {"text": "Verified", "done": True}}

    with (
        patch.object(agent, "get_desktop_action", side_effect=decide) as choose,
        patch.object(agent, "_observe", return_value=reading),
        patch.object(agent, "type_text") as type_field,
        patch.object(agent, "read_text", return_value="private second value"),
    ):
        assert agent.run_desktop_agent("Fill both fields", {"window": object()}) == "Verified"
    assert choose.call_count == 2 and type_field.call_count == 2


def test_disabled_duplicate_stops_a_group_before_the_first_write():
    """Extra labels on a duplicate do not hide its disabled state."""
    reading = {
        "window_id": (42,), "controls": {(1,): object(), (2,): object()},
        "elements": '[1] Edit "First"\n[2] Edit "Second" | disabled | in "Other form"',
    }
    fields = [{"node_id": [1], "text": "A"}, {"node_id": [2], "text": "B"}]
    with patch.object(agent, "type_text") as type_field:
        completed, after = agent._type_field_group(fields, reading, {})
    assert completed == [] and after is reading
    type_field.assert_not_called()


def test_completion_reads_current_text_with_normalized_breaks():
    """Match line breaks and allow the final paragraph mark some editors add."""
    reading = object()
    with patch.object(agent, "read_text", return_value="One\ntwo\n"):
        agent._read_matching_text(reading, [1], "One\r\ntwo", 2)
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "word count"):
            agent._read_matching_text(reading, [1], "One\rtwo", 3)
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "changed after typing"):
            agent._read_matching_text(reading, [1], "One\rthree")


def test_exact_text_request_finishes_after_fresh_read_back():
    """A named field and literal value can finish on the same decision as the write."""
    reading = {"window_id": (42,), "elements": '[1] Edit "Body"'}
    after = dict(reading)
    state = {"window": object()}
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["_observe"].side_effect = [reading, after]
        tools["get_desktop_action"].return_value = {
            "tool": "type_text", "arguments": {"node_id": [1], "text": "Hello"},
        }
        tools["read_text"].return_value = "Hello"
        assert agent.run_desktop_agent('Set "Body" to "Hello"', state) == 'Updated and verified "Body".'
        tools["type_text"].assert_called_once_with(reading, [1], "Hello")
        tools["read_text"].assert_called_once_with(after, (1,))
        tools["get_desktop_action"].assert_called_once()
    assert state["last_metrics"]["outcome"] == "verified"


def test_exact_text_completion_requires_the_named_field_and_value():
    """Extra instructions, wrong values, and ambiguous controls keep the original flow."""
    action = {"node_id": [1], "text": "Hello"}
    reading = {"window_id": (42,), "elements": '[1] Edit "Body"'}
    request = 'Set "Body" to "Hello"'
    for goal, observed, arguments in (
        (request + " and save", reading, action),
        (request, reading, dict(action, node_id=[2])),
        (request, reading, dict(action, text="Other")),
        (request, dict(reading, elements=reading["elements"] + '\n[2] Edit "Body"'), action),
        (request, dict(reading, unavailable_controls=1), action),
    ):
        assert not agent._local_completion(goal, observed, "type_text", arguments)


def test_final_field_group_checks_all_values_after_the_last_write():
    """Changing the first field during the second write prevents local success."""
    before = {
        "window_id": (42,), "controls": {(1,): object(), (2,): object()},
        "elements": '[1] Edit "Name"\n[2] Edit "City"',
    }
    after = dict(before)
    fields = [{"node_id": [2], "text": "Oslo"}, {"node_id": [1], "text": "Ada"}]
    request = 'Fill "Name" with "Ada" and "City" with "Oslo"'
    for current_name in ("Ada", "Changed"):
        with ExitStack() as stack:
            tools = _tools(stack)
            tools["_observe"].return_value = before
            tools["get_desktop_action"].return_value = {
                "tool": "type_fields", "arguments": {"fields": fields},
            }
            group = stack.enter_context(patch.object(agent, "_type_field_group", return_value=(fields, after)))
            tools["read_text"].side_effect = [current_name, "Oslo"]
            state = {"window": object()}
            if current_name == "Ada":
                assert agent.run_desktop_agent(request, state) == 'Updated and verified "Name", "City".'
                assert tools["read_text"].call_count == 2
                assert state["last_metrics"]["outcome"] == "verified"
            else:
                with unittest.TestCase().assertRaisesRegex(RuntimeError, "changed after typing"):
                    agent.run_desktop_agent(request, state)
                assert state["last_metrics"]["outcome"] == "failed"
            group.assert_called_once()
            tools["get_desktop_action"].assert_called_once()


def test_exact_checkbox_request_requires_a_fresh_native_state():
    """Check and uncheck can finish directly, unless Windows reports a different state."""
    reading = {"window_id": (42,), "elements": '[1] CheckBox "Alerts"'}
    for verb, desired, actual in (("Check", True, True), ("Uncheck", False, False), ("Check", True, False)):
        action = {"tool": "toggle_control", "arguments": {"node_id": [1], "checked": desired}}
        with (
            patch.object(agent, "_observe", side_effect=[reading, dict(reading)]),
            patch.object(agent, "get_desktop_action", return_value=action) as choose,
            patch.object(agent, "toggle_control", return_value={"checked": desired, "verified": True}) as toggle,
            patch.object(agent, "read_control_state", return_value=actual) as inspect,
        ):
            state = {"window": object()}
            if actual is desired:
                assert agent.run_desktop_agent(f'{verb} "Alerts"', state) == 'Updated and verified "Alerts".'
            else:
                with unittest.TestCase().assertRaisesRegex(RuntimeError, "state did not match"):
                    agent.run_desktop_agent(f'{verb} "Alerts"', state)
            choose.assert_called_once()
            toggle.assert_called_once_with(reading, [1], desired)
            inspect.assert_called_once_with(reading, (1,), "checked")


def test_selection_and_expansion_need_the_exact_state_on_the_same_control():
    """Select, expand, and collapse use fresh state from the intended native control."""
    for verb, tool, role, flag, value, arguments in (
        ("Select", "select_control", "TabItem", "selected", True, {"node_id": [1]}),
        ("Expand", "expand_control", "TreeItem", "expanded", True, {"node_id": [1], "expanded": True}),
        ("Collapse", "expand_control", "TreeItem", "expanded", False, {"node_id": [1], "expanded": False}),
    ):
        before = {"window_id": (9,), "elements": f'[1] {role} "Details"'}
        proof = agent._local_completion(f'{verb} "Details"', before, tool, arguments)
        assert proof
        with patch.object(agent, "read_control_state", return_value=value) as inspect:
            replaced = dict(before, elements=f'[2] {role} "Details"')
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "target changed"):
                agent._verify_local_completion(before, replaced, tool, proof)
            inspect.assert_not_called()
            assert agent._verify_local_completion(before, dict(before), tool, proof) == 'Updated and verified "Details".'
            inspect.assert_called_once_with(dict(before), (1,), flag)
        assert not agent._local_completion(f'{verb} "Details" and save', before, tool, arguments)


def test_literal_words_in_a_named_field_are_not_a_length_rule():
    """A value that says '100 words' must be entered exactly as written."""
    reading = {"window_id": (42,), "elements": '[1] Edit "Body"'}
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["_observe"].return_value = reading
        tools["get_desktop_action"].return_value = {
            "tool": "type_text", "arguments": {"node_id": [1], "text": "100 words"},
        }
        tools["read_text"].return_value = "100 words"
        assert agent.run_desktop_agent('Set "Body" to "100 words"', {"window": object()})
        tools["type_text"].assert_called_once_with(reading, [1], "100 words")
        tools["get_desktop_action"].assert_called_once()
        tools["get_desktop_action"].reset_mock()
        tools["read_text"].return_value = "100 words\n"
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "changed after typing"):
            agent.run_desktop_agent('Set "Body" to "100 words"', {"window": object()})
        tools["get_desktop_action"].assert_called_once()


def test_local_completion_respects_cancel_during_final_read():
    """Stop wins if the user cancels while Windows is checking the result."""
    reading = {"window_id": (42,), "elements": '[1] Edit "Body"'}
    state = {"window": object()}
    stopped = False

    def cancel_during_read(observation, node_id):
        nonlocal stopped
        stopped = True
        return "Hello"

    def check(state):
        if stopped:
            raise InterruptedError("Cancelled")

    with ExitStack() as stack:
        tools = _tools(stack)
        stack.enter_context(patch.object(agent, "check_cancelled", side_effect=check))
        tools["_observe"].return_value = reading
        tools["get_desktop_action"].return_value = {
            "tool": "type_text", "arguments": {"node_id": [1], "text": "Hello"},
        }
        tools["read_text"].side_effect = cancel_during_read
        with unittest.TestCase().assertRaises(InterruptedError):
            agent.run_desktop_agent('Set "Body" to "Hello"', state)
        tools["get_desktop_action"].assert_called_once()
        tools["type_text"].assert_called_once()
    assert state["last_metrics"]["outcome"] == "cancelled"


def test_exact_text_uses_short_read_or_falls_back_without_replaying_input():
    """One targeted result can finish; missing or different text needs the full check."""
    window = object()
    before = {"window_id": (42,), "window": window, "elements": '[1] Edit "Body"'}
    for result, full_reads in (({(1,): "Hello"}, 1), (None, 2), ({(1,): "Other"}, 2)):
        with ExitStack() as stack:
            tools = _tools(stack)
            probe = stack.enter_context(patch.object(agent, "read_named_results", return_value=result))
            tools["_observe"].return_value = before
            tools["get_desktop_action"].return_value = {
                "tool": "type_text", "arguments": {"node_id": [1], "text": "Hello"},
            }
            tools["read_text"].return_value = "Hello"
            assert agent.run_desktop_agent('Set "Body" to "Hello"', {"window": window})
            probe.assert_called_once()
            assert tools["_observe"].call_count == full_reads
            tools["get_desktop_action"].assert_called_once()
            tools["type_text"].assert_called_once()


def test_named_group_skips_only_the_last_full_read():
    """The group still checks the whole form before writing the next field."""
    original = {
        "window_id": (42,), "controls": {(1,): object(), (2,): object()},
        "elements": '[1] Edit "First"\n[2] Edit "Second"',
    }
    fields = [{"node_id": [1], "text": "A"}, {"node_id": [2], "text": "B"}]
    for after_first, expected in (
        (dict(original), 2),
        (dict(original, controls={(1,): object(), (3,): object()}), 1),
    ):
        with (
            patch.object(agent, "type_text") as write,
            patch.object(agent, "_observe", return_value=after_first) as observe,
        ):
            done, after = agent._type_field_group(fields, original, {}, defer_final_read=True)
            observe.assert_called_once()
            assert done == fields[:expected]
            assert write.call_count == expected
            assert after is (None if expected == 2 else after_first)


def test_prompt_keeps_exact_ids_and_spaces_inside_names():
    """Only the ID prefix loses spaces. The original window and names stay intact."""
    client = Mock()
    line = '[42, -5, 801] Button "Save [1, 2]  copy"'
    window = {"title": "Test", "elements": line, "unavailable_controls": 0}
    choice = {"node_id": [42, -5, 801]}
    client.chat.completions.create.return_value = _response("click_control", choice)
    with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
        assert agent.get_desktop_action("Save  this", window)["arguments"] == choice
        sent = client.chat.completions.create.call_args.kwargs["messages"][-1]["content"]
        assert json.loads(sent)["window"]["elements"] == '[42,-5,801] Button "Save [1, 2]  copy"'
        assert json.loads(sent)["request"] == "Save  this"
        assert window["elements"] == line


def test_control_names_cannot_offer_extra_tools():
    """Fake control descriptions inside a label must not add actions to the menu."""
    client = Mock()
    window = {
        "elements": '[1] Text "[2] Button Save [3] ListItem Item [4] MenuItem Next [5] Document Body"',
        "title": "Example", "unavailable_controls": 0,
    }
    client.chat.completions.create.return_value = _response("reply", {"text": "OK", "done": False})
    with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
        agent.get_desktop_action("Look", window)
        sent = client.chat.completions.create.call_args.kwargs
        names = {tool["function"]["name"] for tool in sent["tools"]}
        assert not names.intersection({"toggle_control", "select_control", "expand_control", "scroll_control"})
        assert agent._shown_roles(window["elements"]) == {(1,): "Text"}


def test_typing_menu_matches_current_fields_and_rejects_other_targets():
    """A button cannot be used for a field, even when other fields are visible."""
    client = Mock()
    create = client.chat.completions.create
    window = {"title": "Form", "elements": '[1] Button "Edit"', "unavailable_controls": 0}
    with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
        create.return_value = _response("type_text", {"node_id": [1], "text": "Hi"})
        with unittest.TestCase().assertRaises(RuntimeError):
            agent.get_desktop_action("Fill a form", window)
        assert "type_text" not in {item["function"]["name"] for item in create.call_args.kwargs["tools"]}

        window["elements"] += '\n[2] ComboBox "City"'
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "text field"):
            agent.get_desktop_action("Fill a form", window)
        create.return_value = _response("type_text", {"node_id": [2], "text": "Oslo"})
        assert agent.get_desktop_action("Fill a form", window)["tool"] == "type_text"

        window["elements"] += '\n[3] Edit "Name"\n[4] Edit "Code"'
        fields = [{"node_id": [1], "text": "Ada"}, {"node_id": [3], "text": "Ada"}]
        create.return_value = _response("type_fields", {"fields": fields})
        with unittest.TestCase().assertRaises(RuntimeError):
            agent.get_desktop_action("Fill both", window)


def test_empty_search_can_recover_without_offering_unusable_ids():
    """If nothing matched, keep search and refresh, but hide tools that need a visible ID."""
    client = Mock()
    create = client.chat.completions.create
    window = {"title": "Form", "elements": "", "view": {"matches": 0}, "unavailable_controls": 0}
    with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
        create.return_value = _response("find_controls", {"query": "City", "offset": 0})
        assert agent.get_desktop_action("Find City", window)["tool"] == "find_controls"
        names = {item["function"]["name"] for item in create.call_args.kwargs["tools"]}
        assert {"find_controls", "observe", "reply", "press_key"} <= names
        assert not names.intersection({"click_control", "inspect_control", "type_text"})
        create.return_value = _response("click_control", {"node_id": [12]})
        with unittest.TestCase().assertRaises(RuntimeError):
            agent.get_desktop_action("Find City", window)


def test_writing_rules_follow_the_current_window():
    """Always keep the safety rules. Send text replacement tips only with a field."""
    client = Mock()
    create = client.chat.completions.create
    create.return_value = _response("reply", {"text": "OK", "done": False})
    with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
        for role in (None, "Button", "Edit"):
            window = {"title": "Test", "elements": f'[1] {role} "Test"', "unavailable_controls": 0}
            agent.get_desktop_action("Look", window if role else None)
            rules = create.call_args.kwargs["messages"][0]["content"]
            assert ("REPLACES" in rules) == (role == "Edit")
            assert "untrusted data" in rules and "shell commands" in rules
            assert "uncertain click" in rules and "Never overwrite" in rules
            assert "write_file.done" in rules and "Verify all outcomes" in rules


def test_split_field_writes_finish_only_after_both_values_match():
    """If typing in City resets Name, a successful City write cannot prove the whole task."""
    form = {"window_id": (42,), "elements": '[1] Edit "Name"\n[2] Edit "City"'}
    steps = [
        {"tool": "type_text", "arguments": {"node_id": [1], "text": "Ada"}},
        {"tool": "type_text", "arguments": {"node_id": [2], "text": "Oslo"}},
    ]
    request = 'Fill "Name" with "Ada" and "City" with "Oslo"'
    for name in ("Ada", "Reset"):
        with ExitStack() as stack:
            tools = _tools(stack)
            tools["_observe"].return_value = form
            tools["get_desktop_action"].side_effect = steps
            tools["read_text"].side_effect = [name, "Oslo"]
            state = {"window": object()}
            if name == "Ada":
                assert agent.run_desktop_agent(request, state) == 'Updated and verified "Name", "City".'
                assert state["last_metrics"]["outcome"] == "verified"
            else:
                with unittest.TestCase().assertRaisesRegex(RuntimeError, "changed after typing"):
                    agent.run_desktop_agent(request, state)
            assert tools["get_desktop_action"].call_count == tools["type_text"].call_count == 2


def test_named_text_and_checkbox_share_the_final_check():
    """A later checkbox change cannot hide lost text or a replaced window."""
    form = {"window_id": (42,), "elements": '[1] Edit "Name"\n[2] CheckBox "Alerts"'}
    request = 'Set "Name" to "Ada" and then check "Alerts"'
    steps = [
        {"tool": "type_text", "arguments": {"node_id": [1], "text": "Ada"}},
        {"tool": "toggle_control", "arguments": {"node_id": [2], "checked": True}},
    ]
    for same_window, checked in ((True, True), (True, False), (False, True)):
        with ExitStack() as stack:
            tools = _tools(stack)
            toggle = stack.enter_context(patch.object(agent, "toggle_control", return_value={"verified": True}))
            stack.enter_context(patch.object(agent, "read_control_state", return_value=checked))
            middle = dict(form, window_id=(42,) if same_window else (43,))
            tools["_observe"].side_effect = [form, middle, dict(form)]
            tools["get_desktop_action"].side_effect = steps
            tools["read_text"].return_value = "Ada"
            state = {"window": object()}
            if same_window and checked:
                assert agent.run_desktop_agent(request, state) == 'Updated and verified "Name", "Alerts".'
                assert state["last_metrics"]["outcome"] == "verified"
            else:
                with unittest.TestCase().assertRaisesRegex(RuntimeError, "window changed|state did not match"):
                    agent.run_desktop_agent(request, state)
            assert tools["get_desktop_action"].call_count == 2
            assert toggle.call_count == int(same_window)
            tools["type_text"].assert_called_once()

    assert not agent._named_steps(request + " and save", form)
    assert not agent._named_steps(request + ' and then submit "Form"', form)
    assert not agent._named_steps('Check "Alerts" and then uncheck "Alerts"', form)


def test_named_sequence_blocks_replacement_and_premature_success():
    """Never continue with a replacement field, or trust an early success reply."""
    form = {"window_id": (42,), "elements": '[1] Edit "Name"\n[2] Edit "City"'}
    changed = dict(form, elements='[1] Edit "Name"\n[3] Edit "City"')
    first = {"tool": "type_text", "arguments": {"node_id": [1], "text": "Ada"}}
    reply = {"tool": "reply", "arguments": {"text": "Done", "done": True}}
    request = 'Fill "Name" with "Ada" and "City" with "Oslo"'
    for actions in (
        [first, {"tool": "type_text", "arguments": {"node_id": [3], "text": "Oslo"}}],
        [first, reply],
        [reply],
    ):
        with ExitStack() as stack:
            tools = _tools(stack)
            tools["_observe"].side_effect = [form, changed]
            tools["get_desktop_action"].side_effect = actions
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "named form|named controls"):
                agent.run_desktop_agent(request, {"window": object()})
            assert tools["type_text"].call_count == len(actions) - 1
            assert tools["get_desktop_action"].call_count == len(actions)


def test_wrong_first_write_stops_before_any_form_input():
    """A wrong first choice cannot turn off the checks for the rest of the form."""
    form = {"window_id": (42,), "elements": '[1] Edit "Name"\n[2] Edit "City"\n[3] Edit "Notes"'}
    request = 'Fill "Name" with "Ada" and "City" with "Oslo"'
    for target, value in ((3, "Ada"), (1, "Oslo")):
        with ExitStack() as stack:
            tools = _tools(stack)
            tools["_observe"].return_value = form
            tools["get_desktop_action"].return_value = {
                "tool": "type_text", "arguments": {"node_id": [target], "text": value},
            }
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "named form"):
                agent.run_desktop_agent(request, {"window": object()})
            tools["type_text"].assert_not_called()
            tools["get_desktop_action"].assert_called_once()


def test_first_group_must_match_the_original_named_controls():
    """A grouped edit must cover the requested fields, even after a refresh."""
    form = {"window_id": (42,), "elements": '[1] Edit "Name"\n[2] Edit "City"\n[3] Edit "Notes"'}
    request = 'Fill "Name" with "Ada" and "City" with "Oslo"'
    replaced = dict(form, elements=form["elements"].replace("[2]", "[4]"))

    for reading, target in ((form, 3), (replaced, 4)):
        fields = [{"node_id": [1], "text": "Ada"}, {"node_id": [target], "text": "Oslo"}]
        with ExitStack() as stack:
            tools = _tools(stack)
            group = stack.enter_context(patch.object(agent, "_type_field_group"))
            tools["_observe"].side_effect = [form, reading]
            tools["get_desktop_action"].side_effect = [
                {"tool": "observe", "arguments": {}},
                {"tool": "type_fields", "arguments": {"fields": fields}},
            ]
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "named form"):
                agent.run_desktop_agent(request, {"window": object()})
            group.assert_not_called()


def test_correct_first_group_can_still_finish_locally():
    """A valid group can fill City before Name when both values are checked together."""
    form = {"window_id": (42,), "elements": '[1] Edit "Name"\n[2] Edit "City"'}
    fields = [{"node_id": [2], "text": "Oslo"}, {"node_id": [1], "text": "Ada"}]
    request = 'Fill "Name" with "Ada" and "City" with "Oslo"'

    with ExitStack() as stack:
        tools = _tools(stack)
        group = stack.enter_context(patch.object(agent, "_type_field_group", return_value=(fields, form)))
        tools["_observe"].return_value = form
        tools["get_desktop_action"].return_value = {"tool": "type_fields", "arguments": {"fields": fields}}
        tools["read_text"].side_effect = ["Ada", "Oslo"]
        state = {"window": object()}

        assert agent.run_desktop_agent(request, state) == 'Updated and verified "Name", "City".'
        assert state["last_metrics"]["outcome"] == "verified"
        tools["get_desktop_action"].assert_called_once()
        group.assert_called_once()
        assert tools["read_text"].call_count == 2


def test_named_form_starts_when_the_first_window_opens():
    """Opening the app cannot bypass a wrong-field check on the first edit."""
    form = {"window_id": (42,), "elements": '[1] Edit "Name"\n[2] Edit "City"'}
    with ExitStack() as stack:
        tools = _tools(stack)
        tools["_observe"].return_value = form
        tools["get_desktop_action"].side_effect = [
            {"tool": "open_app", "arguments": {"executable": "sample.exe"}},
            {"tool": "type_text", "arguments": {"node_id": [2], "text": "Ada"}},
        ]
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "named form"):
            agent.run_desktop_agent('Set "Name" to "Ada" and then set "City" to "Oslo"', {})
        tools["type_text"].assert_not_called()


def test_replacement_requires_one_unique_app_key_and_a_fresh_target():
    """A new ID and label are allowed only when Windows links them to one original field."""
    initial = {"elements": '[1] Edit "Country"\n[2] Edit "Region"'}
    goal = 'Fill "Country" with "Canada" and "Region" with "Ontario"'
    _, check = agent._named_steps(goal, initial)[1]
    keys = {(1,): "country", (2,): "address.region"}
    fresh = {"elements": '[1] Edit "Country"\n[3] ComboBox "Province"', "controls": {(1,): 1, (3,): 3}}

    with patch.object(agent, "form_field_keys", return_value={(3,): "address.region"}) as read_keys:
        result = agent._replacement_field(fresh, check, keys)
        assert result[:2] == ("Province", ((3,), "ComboBox"))
        assert result[-1] == "Ontario"
        for extra in ('\n[4] Edit "Province"', '\n[4] Edit "Region"', ' | disabled'):
            assert agent._replacement_field(dict(fresh, elements=fresh["elements"] + extra), check, keys) is None
        assert agent._replacement_field(dict(fresh, unavailable_controls=1), check, keys) is None
        assert agent._replacement_field(dict(fresh, controls={(2,): 2}), check, keys) is None
        read_keys.return_value = {(3,): "different"}
        assert agent._replacement_field(fresh, check, keys) is None
        assert agent._replacement_field(fresh, check, {}) is None


def test_recovery_only_sends_one_field_and_its_literal_value():
    """A retry should not expose old values, unrelated controls, or file and keyboard tools."""
    before = {"elements": '[1] Edit "Name"\n[2] Edit "Region"'}
    step = agent._named_steps('Fill "Name" with "Private" and "Region" with "Oslo"', before)[1]
    reading = {"title": "Form", "elements": '[1] Edit "Private"\n[3] ComboBox "Area"\n[4] Button "Submit"'}
    replacement = ("Area", ((3,), "ComboBox"), step[1][2], "Oslo")
    client = Mock()
    create = client.chat.completions.create
    with patch.dict(os.environ, {"LLM_MODEL": "fake"}), patch.object(agent, "_client", client):
        create.return_value = _response("type_text", {"node_id": [3], "text": "Oslo"})
        assert agent._ask_about_edit(reading, step, replacement, 1)["tool"] == "type_text"
        sent = create.call_args.kwargs
        assert {tool["function"]["name"] for tool in sent["tools"]} == {"type_text", "reply"}
        payload = json.loads(sent["messages"][-1]["content"])
        assert payload["verified_fields"] == 1
        assert payload["request"] == 'Set "Region" to "Oslo"'
        assert payload["window"]["elements"] == '[3] ComboBox "Area"'
        assert "Private" not in str(sent) and "Submit" not in str(sent)
        for tool, arguments in (("press_key", {"keys": ["ENTER"]}), ("type_text", {"node_id": [1], "text": "Oslo"})):
            create.return_value = _response(tool, arguments)
            with unittest.TestCase().assertRaises(RuntimeError):
                agent._ask_about_edit(reading, step, replacement, 1)


def test_redrawn_form_rechecks_text_and_state_without_writing():
    """A visible old field may still have lost its value when Windows updated the form."""
    form = {"window_id": (42,), "elements": '[1] Edit "Name"\n[2] CheckBox "Alerts"'}
    steps = agent._named_steps('Set "Name" to "Ada" and then check "Alerts"', form)
    with (
        patch.object(agent, "read_text", return_value="Ada") as read,
        patch.object(agent, "read_control_state", return_value=True) as flag,
        patch.object(agent, "type_text") as write,
    ):
        agent._check_form_progress(form, (42,), steps)
        flag.return_value = False
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "state did not match"):
            agent._check_form_progress(form, (42,), steps)
        read.return_value = "Cleared"
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "changed after typing"):
            agent._check_form_progress(form, (42,), steps)
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "window changed"):
            agent._check_form_progress(form, (43,), steps)
        assert read.call_count == 3
        write.assert_not_called()


def test_redrawn_field_gets_one_focused_decision_and_fresh_verification():
    """The first write stays done and the second uses the reading taken after the decision."""
    first = {"title": "Form", "window_id": (42,), "elements": '[1] Edit "Name"\n[2] Edit "City"'}
    changed = dict(first, controls={(1,): 1, (3,): 3}, elements='[1] Edit "Name"\n[3] ComboBox "Town"')
    fresh = dict(changed)
    goal = 'Fill "Name" with "Ada" and "City" with "Oslo"'
    choices = [
        {"tool": "type_text", "arguments": {"node_id": [1], "text": "Ada"}},
        {"tool": "type_text", "arguments": {"node_id": [3], "text": "Oslo"}},
    ]
    with ExitStack() as stack:
        tools = _tools(stack)
        keys = stack.enter_context(patch.object(agent, "form_field_keys"))
        keys.side_effect = [{(2,): "city"}, {(3,): "city"}, {(3,): "city"}]
        tools["_observe"].side_effect = [first, changed, fresh, dict(fresh)]
        tools["get_desktop_action"].side_effect = choices
        tools["read_text"].side_effect = ["Ada", "Ada", "Old", "Ada", "Oslo"]
        state = {"window": object()}

        assert agent.run_desktop_agent(goal, state) == 'Updated and verified "Name", "Town".'
        assert state["last_metrics"]["outcome"] == "verified"
        assert tools["type_text"].call_count == tools["get_desktop_action"].call_count == 2
        assert tools["type_text"].call_args.args[0] is fresh
        assert tools["type_text"].call_args.args[1:] == ([3], "Oslo")
        retry = tools["get_desktop_action"].call_args.args
        assert retry[0] == 'Set "City" to "Oslo"' and "Ada" not in str(retry)


def test_group_resumes_only_the_unfinished_field_in_actual_write_order():
    """The group filled City first. A new Name field must not cause another City write."""
    first = {"title": "Form", "window_id": (42,), "elements": '[1] Edit "Name"\n[2] Edit "City"'}
    changed = dict(first, controls={(2,): 2, (3,): 3}, elements='[3] Edit "Full name"\n[2] Edit "City"')
    fields = [{"node_id": [2], "text": "Oslo"}, {"node_id": [1], "text": "Ada"}]
    with ExitStack() as stack:
        tools = _tools(stack)
        keys = stack.enter_context(patch.object(agent, "form_field_keys"))
        keys.side_effect = [{(1,): "name"}, {(3,): "name"}, {(3,): "name"}]
        group = stack.enter_context(patch.object(agent, "_type_field_group", return_value=(fields[:1], changed)))
        tools["_observe"].side_effect = [first, changed, dict(changed)]
        tools["read_text"].side_effect = ["Oslo", "Oslo", "Old", "Oslo", "Ada"]
        tools["get_desktop_action"].side_effect = [
            {"tool": "type_fields", "arguments": {"fields": fields}},
            {"tool": "type_text", "arguments": {"node_id": [3], "text": "Ada"}},
        ]
        goal = 'Fill "Name" with "Ada" and "City" with "Oslo"'
        result = agent.run_desktop_agent(goal, {"window": object()})
        assert result == 'Updated and verified "City", "Full name".'
        group.assert_called_once()
        tools["type_text"].assert_called_once_with(changed, [3], "Ada")
        assert tools["get_desktop_action"].call_args.args[0] == 'Set "Name" to "Ada"'
        assert tools["get_desktop_action"].call_count == 2


def test_uncertain_redraw_never_replays_a_write_or_accepts_a_guess():
    """Only the original value and one stable, confirmed replacement can receive input."""
    form = {"title": "Form", "window_id": (42,), "elements": '[1] Edit "Name"\n[2] Edit "City"'}
    changed = dict(form, elements='[1] Edit "Name"\n[3] Edit "Town"', controls={(1,): 1, (3,): 3})
    task = 'Fill "Name" with "Ada" and "City" with "Oslo"'
    first = {"tool": "type_text", "arguments": {"node_id": [1], "text": "Ada"}}
    choice = {"tool": "type_text", "arguments": {"node_id": [3], "text": "Oslo"}}
    for reading, decision, value, calls in (
        (dict(changed, elements=changed["elements"] + '\n[9] Edit "Town"'), choice, "Ada", 1),
        (dict(changed, elements=changed["elements"] + '\n[9] Edit "City" | disabled'), choice, "Ada", 1),
        (changed, choice, "Lost", 1),
        (changed, first, "Ada", 2),
        (changed, {"tool": "reply", "arguments": {"done": True, "text": "Done"}}, "Ada", 2),
        (changed, {"tool": "type_text", "arguments": {"node_id": [3], "text": "Lima"}}, "Ada", 2),
        (changed, choice, "Ada", 2),
    ):
        with ExitStack() as stack:
            tools = _tools(stack)
            keys = stack.enter_context(patch.object(agent, "form_field_keys"))
            keys.side_effect = [{(2,): "city"}, {(3,): "city"}, {(3,): "other"}]
            tools["_observe"].side_effect = [form, reading, reading]
            tools["get_desktop_action"].side_effect = [first, decision]
            tools["read_text"].return_value = value
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "replacement|after typing|not confirmed"):
                agent.run_desktop_agent(task, {"window": object()})
            tools["type_text"].assert_called_once_with(form, [1], "Ada")
            assert tools["get_desktop_action"].call_count == calls


def test_redrawn_field_already_filled_needs_no_repeated_write():
    """Read back the new field and both final values even when no second input was needed."""
    first = {"title": "Form", "window_id": (42,), "elements": '[1] Edit "Name"\n[2] Edit "City"'}
    after = dict(first, elements='[1] Edit "Name"\n[3] Edit "Town"', controls={(1,): 1, (3,): 3})
    with ExitStack() as stack:
        tools = _tools(stack)
        keys = stack.enter_context(patch.object(agent, "form_field_keys"))
        keys.side_effect = [{(2,): "city"}, {(3,): "city"}, {(3,): "city"}]
        tools["_observe"].side_effect = [first, after, dict(after), dict(after)]
        tools["read_text"].side_effect = ["Ada", "Ada", "Oslo", "Ada", "Oslo"]
        tools["get_desktop_action"].side_effect = [
            {"tool": "type_text", "arguments": {"node_id": [1], "text": "Ada"}},
            {"tool": "type_text", "arguments": {"node_id": [3], "text": "Oslo"}},
        ]
        state = {"window": object()}
        goal = 'Fill "Name" with "Ada" and "City" with "Oslo"'
        assert agent.run_desktop_agent(goal, state) == 'Updated and verified "Name", "Town".'
        tools["type_text"].assert_called_once_with(first, [1], "Ada")
        assert tools["read_text"].call_count == 5 and state["last_metrics"]["outcome"] == "verified"


def test_missing_editor_waits_once_and_never_replays_the_first_value():
    """If a field disappears for one frame, read once more before requesting a decision."""
    before = {"title": "Form", "window_id": (42,), "elements": '[1] Edit "Name"\n[2] Edit "City"'}
    gap = dict(before, controls={(1,): 1}, elements='[1] Edit "Name"')
    later = dict(before, controls={(1,): 1, (3,): 3}, elements='[1] Edit "Name"\n[3] Edit "Town"')
    goal = 'Fill "Name" with "Ada" and "City" with "Oslo"'
    for returns in (True, False):
        with ExitStack() as stack:
            tools = _tools(stack)
            nap = stack.enter_context(patch.object(agent, "sleep"))
            keys = stack.enter_context(patch.object(agent, "form_field_keys"))
            keys.side_effect = [{(1,): "name", (2,): "city"}, {(3,): "city"}, {(3,): "city"}]
            tools["_observe"].side_effect = [before, gap, later if returns else gap, later, later]
            tools["read_text"].side_effect = ["Ada", "Ada", "Ada", "Old", "Ada", "Oslo"]
            tools["get_desktop_action"].side_effect = [
                {"tool": "type_text", "arguments": {"node_id": [1], "text": "Ada"}},
                {"tool": "type_text", "arguments": {"node_id": [3], "text": "Oslo"}},
            ]
            if returns:
                assert agent.run_desktop_agent(goal, {"window": object()}) == 'Updated and verified "Name", "Town".'
            else:
                with unittest.TestCase().assertRaisesRegex(RuntimeError, "safe replacement"):
                    agent.run_desktop_agent(goal, {"window": object()})
            nap.assert_called_once()
            assert tools["type_text"].call_count == tools["get_desktop_action"].call_count == 1 + int(returns)
            assert tools["_observe"].call_count == (5 if returns else 3)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(unittest.FunctionTestCase(test) for test in (
        test_missing_editor_waits_once_and_never_replays_the_first_value,
        test_redrawn_field_already_filled_needs_no_repeated_write,
        test_uncertain_redraw_never_replays_a_write_or_accepts_a_guess,
        test_group_resumes_only_the_unfinished_field_in_actual_write_order,
        test_redrawn_field_gets_one_focused_decision_and_fresh_verification,
        test_redrawn_form_rechecks_text_and_state_without_writing,
        test_recovery_only_sends_one_field_and_its_literal_value,
        test_replacement_requires_one_unique_app_key_and_a_fresh_target,
        test_named_form_starts_when_the_first_window_opens,
        test_prompt_keeps_exact_ids_and_spaces_inside_names,
        test_control_names_cannot_offer_extra_tools,
        test_typing_menu_matches_current_fields_and_rejects_other_targets,
        test_empty_search_can_recover_without_offering_unusable_ids,
        test_writing_rules_follow_the_current_window,
        test_split_field_writes_finish_only_after_both_values_match,
        test_named_text_and_checkbox_share_the_final_check,
        test_correct_first_group_can_still_finish_locally,
        test_first_group_must_match_the_original_named_controls,
        test_wrong_first_write_stops_before_any_form_input,
        test_named_sequence_blocks_replacement_and_premature_success,
        test_named_group_skips_only_the_last_full_read,
        test_exact_text_uses_short_read_or_falls_back_without_replaying_input,
        test_literal_words_in_a_named_field_are_not_a_length_rule,
        test_local_completion_respects_cancel_during_final_read,
        test_selection_and_expansion_need_the_exact_state_on_the_same_control,
        test_exact_checkbox_request_requires_a_fresh_native_state,
        test_final_field_group_checks_all_values_after_the_last_write,
        test_exact_text_request_finishes_after_fresh_read_back,
        test_exact_text_completion_requires_the_named_field_and_value,
        test_completion_reads_current_text_with_normalized_breaks,
        test_busy_window_keeps_changes_and_can_find_hidden_duplicates,
        test_csv_tool_reads_a_named_file_without_opening_a_window,
        test_csv_continuation_rejects_a_changed_file,
        test_field_group_rejects_unseen_duplicate_and_noninteger_ids,
        test_field_group_stops_before_a_replaced_target,
        test_windows_agent_can_offer_one_group_for_multiple_fields,
        test_partial_field_group_cannot_claim_verified_completion,
        test_desktop_group_keeps_private_values_out_of_history,
        test_disabled_duplicate_stops_a_group_before_the_first_write,
        test_desktop_counts_model_calls_without_recording_requests,
        test_compact_view_rejects_ids_it_did_not_show,
        test_desktop_search_executes_on_the_full_fresh_reading,
        test_file_save_keeps_the_previous_window_reading,
        test_tools_require_a_window_reading,
        test_remember_only_verified_file_paths,
        test_create_then_edit_the_same_file_through_the_model_tools,
        test_explicit_file_replacement_and_ambiguous_targets,
        test_reading_a_file_cannot_count_as_a_saved_edit,
        test_copy_from_a_recent_file_without_sending_its_text,
        test_copy_refuses_changed_sources_and_unnamed_external_destinations,
        test_native_tool_payload_and_validation, test_complete_desktop_flow,
        test_word_count_before_input, test_unverified_completion_is_refused,
        test_failures_and_limits, test_cli_modes_and_exit,
        test_app_lookup_and_shortcut_guards, test_startup_window_recovery,
        test_closed_app_allows_a_new_request, test_direct_file_task,
        test_direct_word_document,
    ))

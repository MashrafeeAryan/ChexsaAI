"""Check the new agent loop without opening Chrome or calling a model."""

from copy import deepcopy
import json
import os
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from pathlib import Path
import unittest
from unittest.mock import DEFAULT, Mock, patch

from chexsa_engine.browser import agent_
from chexsa_engine.browser import browser_
from chexsa_engine.browser import llm_
from chexsa_engine import task_metrics_


class AgentLoopTests(unittest.TestCase):
    def test_browser_model_calls_are_scoped_to_one_request(self):
        """Count real call attempts through the fake client, even on invalid output."""
        self.tools["get_reply"].side_effect = llm_.get_reply
        client = Mock()
        create = client.chat.completions.create
        create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='{"action":"reply","text":"Hello"}'))]
        )
        create.return_value.usage = SimpleNamespace(
            prompt_tokens=40,
            completion_tokens=8,
            prompt_tokens_details=SimpleNamespace(cached_tokens=12),
        )
        state = {}
        with patch.object(llm_, "model_client", return_value=(client, "fake")):
            assert agent_.run_agent("Hello", state) == "Hello"
            assert state["last_metrics"]["model_calls"] == 1
            assert state["last_metrics"]["input_tokens"] == 40
            assert state["last_metrics"]["output_tokens"] == 8
            assert state["last_metrics"]["cached_input_tokens"] == 12
            assert state["last_metrics"]["calls_with_usage"] == 1
            seconds = state["last_metrics"]["seconds"]
            assert 0 <= seconds["model"] <= seconds["task"]
            create.return_value.usage = None
            create.return_value.choices[0].message.content = "invalid"
            with self.assertRaises(RuntimeError):
                agent_.run_agent("Next request", state)
            assert state["last_metrics"]["model_calls"] == 1
        assert state["last_metrics"]["input_tokens"] is None
        assert state["last_metrics"]["calls_with_usage"] == 0
        assert state["last_metrics"]["outcome"] == "failed"
        create.side_effect = RuntimeError("fixture connection error")
        with patch.object(llm_, "model_client", return_value=(client, "fake")):
            with self.assertRaises(RuntimeError):
                agent_.run_agent("One more request", state)
        assert state["last_metrics"]["model_calls"] == 1
        assert state["last_metrics"]["failed_model_calls"] == 1
        assert create.call_count == 3

    def test_nested_ui_timings_only_count_each_interval_once(self):
        """A read inside an action is counted as observation time."""
        observe = task_metrics_.time_step("observation")(lambda: None)
        act = task_metrics_.time_step("action")(observe)
        with patch.object(task_metrics_, "perf_counter", side_effect=[0, 1, 2, 4, 5, 6]):
            with task_metrics_.measure_task({}) as metrics:
                act()
        assert metrics["seconds"] == {"observation": 2, "action": 2, "task": 6}

    def test_checkpoint_saves_progress_without_native_target_ids(self):
        """Only the goal, site, and action counts survive the process."""
        from app_runtime_ import read_browser_checkpoint

        state = {"_browser_task": {
            "request": "Enter supplied information", "status": "paused",
            "_observation": {"url": "https://example.test/form"},
            "history": [
                {"action": {"action": "type", "backend_node_id": 991}, "result": "Verified"},
            ],
            "in_flight": {"action": "click", "backend_node_id": 992},
        }}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.sqlite3"
            state["_checkpoint_path"] = path
            response = agent_.run_agent("/checkpoint", state)
            task_id = response.split()[-1].rstrip(".")
            checkpoint = read_browser_checkpoint(task_id, path)
        assert checkpoint["progress"] == {"type": 1}
        assert checkpoint["pending"] is True
        assert "991" not in str(checkpoint) and "992" not in str(checkpoint)
        self.tools["get_reply"].assert_not_called()

    def test_remember_saves_from_the_first_decision(self):
        """Opting in saves the original goal before the model can propose input."""
        with TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.sqlite3"
            state = {"_checkpoint_path": path}

            def decide(goal, *args):
                task = state["_browser_task"]
                record = agent_.read_browser_checkpoint(task["checkpoint_id"], path)
                assert record["request"] == goal == "Read something"
                return {"action": "reply", "text": "Done"}

            self.tools["get_reply"].side_effect = decide
            assert "Checkpoint:" in agent_.run_agent("/remember Read something", state)
            task_id = state["_browser_task"]["checkpoint_id"]
            assert agent_.read_browser_checkpoint(task_id, path)["status"] == "finished"

    def test_stop_counts_as_cancellation(self):
        """Stopping a task differs from an HTTP or tool failure in metrics."""
        state = {}
        with unittest.TestCase().assertRaises(InterruptedError):
            with task_metrics_.measure_task(state):
                raise InterruptedError("Stop")
        assert state["last_metrics"]["outcome"] == "cancelled"

    def test_text_search_saves_the_evidence_and_its_source(self):
        """The match remains available on the next page as historical evidence."""
        state = {"playwright": object(), "page": self.page}
        self.tools["read_page"].return_value = {
            "url": "https://example.test/receipt", "text_nodes": {7: "Receipt 100"},
        }
        self.tools["get_reply"].side_effect = [
            {"action": "find_text", "query": "receipt"},
            {"action": "reply", "text": "Found"},
        ]
        assert agent_.run_agent("Find a receipt", state) == "Found"
        result = state["_browser_task"]["history"][0]["result"]
        assert result["matches"] == ["Receipt 100"]
        assert result["source"] == "https://example.test/receipt"

    def test_browsing_time_limit_blocks_a_late_model_action(self):
        """A model reply that arrives after the deadline cannot send input."""
        state = {"playwright": object(), "page": self.page}
        self.tools["get_reply"].return_value = {"action": "click", "backend_node_id": 42}
        with patch.object(agent_, "monotonic", side_effect=[0, 1, 601, 602]):
            reply = agent_.run_agent("Click the control", state)
        assert "active time limit" in reply
        self.tools["click_node"].assert_not_called()
        assert state["_browser_task"]["active_seconds"] == 602

    def test_browser_resume_cannot_reset_the_task_budget(self):
        """An in-session retry keeps the earlier decisions in the task budget."""
        state = {"playwright": object(), "page": self.page}
        task = {
            "request": "Continue the job", "status": "paused", "history": [],
            "in_flight": None, "decisions_used": 40, "scope": (None, None, None),
        }
        state["_browser_task"] = task
        result = agent_.run_agent("/continue", state)
        assert "total model decision limit" in result
        self.tools["get_reply"].assert_not_called()

    def test_verified_final_export_needs_no_extra_reply(self):
        """The last file save can prove and finish an export in two decisions."""
        state = {"playwright": object(), "page": self.page}
        self.tools["read_page"].return_value = {"content": "Fixture value"}
        self.tools["get_reply"].side_effect = [
            {"action": "capture_page_text"},
            {"action": "save_capture", "capture": 1, "path": "fixture.txt", "finish": True},
        ]
        with TemporaryDirectory() as folder, patch("chexsa_engine.files_.OUTPUT_DIR", Path(folder)):
            result = agent_.run_agent("Save this page to fixture.txt", state)
            assert "Created and verified file" in result
            saved = Path(folder) / "fixture.txt"
            assert saved.read_text(encoding="utf-8") == "Fixture value"
            assert state["last_metrics"]["outcome"] == "verified"
            state["_checkpoint_path"] = Path(folder) / "tasks.sqlite3"
            checkpoint_id = agent_.run_agent("/checkpoint", state).split()[-1].rstrip(".")
            record = agent_.read_browser_checkpoint(checkpoint_id, state["_checkpoint_path"])
            assert record["files"] == {str(saved.resolve()): agent_.sha256(saved.read_bytes()).hexdigest()}
        assert self.tools["get_reply"].call_count == 2

    def test_page_text_can_stay_local_under_a_short_reference(self):
        """Capture returns only a reference, while the actual content stays in Python."""
        state = {"playwright": object(), "page": self.page}
        text = "Private fixture page text"
        self.tools["read_page"].return_value = {"content": text}
        self.tools["get_reply"].side_effect = [
            {"action": "capture_page_text"}, {"action": "reply", "text": "Captured"},
        ]
        assert agent_.run_agent("Keep the page text", state) == "Captured"
        task = state["_browser_task"]
        assert task["artifacts"][1] == text
        assert task["history"][0]["result"] == {"capture": 1, "characters": len(text)}

    def test_browser_export_stage_finishes_at_verified_save(self):
        """The browser hands over a finished export with no final planning call."""
        state = {"playwright": object(), "page": self.page}
        self.tools["read_page"].return_value = {"content": "Agenda", "url": "https://example.test"}
        self.tools["get_reply"].side_effect = [
            {"action": "capture_page_text"},
            {"action": "save_capture", "capture": 1, "path": "notes.txt"},
        ]
        with TemporaryDirectory() as folder, patch("chexsa_engine.files_.OUTPUT_DIR", Path(folder)):
            result = agent_.run_agent("Make notes.txt and open it", state, export={"destination": "notes.txt"})
            self.assertIn(str((Path(folder) / "notes.txt").resolve()), result)
            self.assertEqual(state["_browser_task"]["status"], "finished")
        self.assertEqual(self.tools["get_reply"].call_count, 2)
        self.assertEqual(self.tools["get_reply"].call_args.kwargs["export"], {"destination": "notes.txt"})

    def test_handoff_can_save_a_derived_document_with_the_same_source_receipt(self):
        """A checklist can use the page's facts while keeping the source available."""
        state = {"playwright": object(), "page": self.page}
        url = "https://example.test/agenda"
        self.tools["read_page"].return_value = {"content": "Agenda reminder", "url": url}
        self.tools["get_reply"].side_effect = [
            {"action": "capture_page_text"},
            {"action": "save_capture", "capture": 1, "path": "agenda.txt", "draft": "- [ ] Review agenda"},
        ]
        with TemporaryDirectory() as folder, patch("chexsa_engine.files_.OUTPUT_DIR", Path(folder)):
            agent_.run_agent("Make agenda.txt", state, export={})
            path = Path(folder).resolve() / "agenda.txt"
            self.assertEqual(path.read_text(encoding="utf-8"), "- [ ] Review agenda")
            self.assertEqual(state["_browser_task"]["export_sources"], {str(path): url})

    def test_save_page_capture_directly_without_sending_content_back(self):
        """The file engine receives the local text. The model sees a saved path."""
        state = {"playwright": object(), "page": self.page}
        text = "Private fixture page text"
        self.tools["read_page"].return_value = {"content": text}
        self.tools["get_reply"].side_effect = [
            {"action": "capture_page_text"},
            {"action": "save_capture", "capture": 1, "path": "example.txt"},
            {"action": "reply", "text": "Saved"},
        ]
        desktop = {}
        with (
            TemporaryDirectory() as folder,
            patch("chexsa_engine.files_.OUTPUT_DIR", Path(folder)),
            patch.object(agent_, "choose_engine", return_value={"mode": "browser"}),
        ):
            message = "Save the page text as example.txt"
            assert agent_.run_auto_agent(message, {}, state, desktop) == "Saved"
            saved = Path(folder) / "example.txt"
            assert saved.read_text(encoding="utf-8") == text
            assert desktop["recent_files"] == [str(saved.resolve())]
            desktop["recent_files"] = ["newer-desktop-file.txt"]
            with patch.object(agent_, "run_agent", return_value="Checked checkpoint"):
                agent_.run_auto_agent("/checkpoint", {}, state, desktop)
            assert desktop["recent_files"] == ["newer-desktop-file.txt"]
        history = state["_browser_task"]["history"]
        assert text not in str(history)
        assert history[1]["result"]["verified"] is True
        with self.assertRaisesRegex(RuntimeError, "regular text"):
            agent_._save_capture(
                {"request": "Save", "artifacts": {1: text}},
                {"capture": 1, "path": "existing.txt:hidden.txt"},
            )

    def test_checkpoint_distinguishes_sent_click_from_verified_completion(self):
        """Even after a fresh reading, a sent click can still be pending."""
        state = {"_browser_task": {
            "request": "Click Save", "status": "running", "history": [
                {"action": {"action": "click", "backend_node_id": 42}, "result": "Click sent."},
            ], "_observation": {"url": "https://example.test/"},
        }}
        with TemporaryDirectory() as folder:
            path = Path(folder) / "tasks.sqlite3"
            state["_checkpoint_path"] = path
            agent_.run_agent("/checkpoint", state)
            task_id = state["_browser_task"]["checkpoint_id"]
            assert agent_.read_browser_checkpoint(task_id, path)["pending"] is True

    def test_saved_task_records_input_intent_before_clicking(self):
        """An interruption during a click leaves the disk record uncertain."""
        state = {"playwright": object(), "page": self.page}
        self.tools["read_page"].return_value = {
            "url": "https://example.test/form", "page_id": 1, "document_id": 2,
        }
        self.tools["get_reply"].return_value = {"action": "click", "backend_node_id": 42}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.sqlite3"
            initial = {
                "request": "Click Save", "status": "paused", "in_flight": None,
                "_observation": self.tools["read_page"].return_value,
                "scope": (1, 2, "https://example.test/form"), "history": [],
            }
            state.update(_checkpoint_path=path, _browser_task=initial)
            agent_.run_agent("/checkpoint", state)

            def click(*args):
                record = agent_.read_browser_checkpoint(initial["checkpoint_id"], path)
                assert record["pending"] is True
                raise KeyboardInterrupt

            self.tools["click_node"].side_effect = click
            with self.assertRaises(KeyboardInterrupt):
                agent_.run_agent("/continue", state)
            assert agent_.read_browser_checkpoint(initial["checkpoint_id"], path)["pending"] is True

    def test_restore_can_distinguish_a_saved_file_from_a_later_edit(self):
        """Recovery checks an export again before reporting that it still matches."""
        with TemporaryDirectory() as folder:
            source = Path(folder).resolve() / "sample.txt"
            source.write_text("Original", encoding="utf-8")
            receipts = {str(source): agent_.sha256(source.read_bytes()).hexdigest()}
            assert agent_._check_saved_files(receipts) == ([str(source)], [])
            source.write_text("Edited after save", encoding="utf-8")
            assert agent_._check_saved_files(receipts) == ([], [str(source)])

    def test_restore_after_restart_never_replays_saved_input(self):
        """Even a new model click cannot escape inspection mode after restore."""
        from app_runtime_ import save_browser_checkpoint

        url = "https://example.test/form"
        self.page.url = url
        self.page.context.pages = [self.page]
        self.tools["open_browser"].return_value = (object(), self.page)
        self.tools["read_page"].return_value = {"url": url, "page_id": 10, "document_id": 20}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "tasks.sqlite3"
            saved = save_browser_checkpoint({
                "request": "Click Save", "status": "paused", "pending": True,
                "url": url, "progress": {"click": 1},
            }, path)
            state = {"_checkpoint_path": path}
            assert "restored" in agent_.run_agent(f"/restore {saved}", state)
            agent_.run_agent("/checkpoint", state)
            assert agent_.read_browser_checkpoint(saved, path)["progress"] == {"click": 1}
            self.tools["get_reply"].return_value = {"action": "click", "backend_node_id": 991}
            assert "no new input was sent" in agent_.run_agent("/continue", state)
        self.tools["click_node"].assert_not_called()
        self.page.goto.assert_not_called()

    def test_auto_opens_the_current_verified_export_in_one_request(self):
        """The same request gives Windows the new path while the text stays on disk."""
        from chexsa_engine.desktop import desktop_

        browser = {"playwright": object(), "page": self.page}
        desktop = {"recent_files": ["old.txt"]}
        state = {}
        source = "https://example.test/tasks"
        self.tools["read_page"].return_value = {"content": "A task", "url": source}
        self.tools["get_reply"].side_effect = [
            {"action": "capture_page_text"},
            {"action": "save_capture", "capture": 1, "path": "task.txt"},
        ]
        route = {"mode": "browser_file_desktop", "executable": "notepad.exe"}
        with (
            TemporaryDirectory() as folder,
            patch("chexsa_engine.files_.OUTPUT_DIR", Path(folder)),
            patch.object(agent_, "choose_engine", return_value=route),
            patch.object(desktop_, "find_document_app", return_value=Path("notepad.exe")) as pick,
            patch.object(desktop_, "open_saved_document") as open_document,
        ):
            result = agent_.run_auto_agent(
                "Save this page as task.txt, then open it in Notepad", state, browser, desktop,
            )
            path = str((Path(folder) / "task.txt").resolve())
            pick.assert_called_once_with("notepad.exe", "Notepad")
            self.assertEqual(open_document.call_args.args[:2], (Path("notepad.exe"), path))
            self.assertEqual(desktop["recent_files"], [path])
            self.assertIn(source, result)
        self.assertEqual(self.tools["get_reply"].call_count, 2)
        self.assertEqual(state["last_metrics"]["outcome"], "verified")

    def test_handoff_does_not_open_an_old_or_unfinished_export(self):
        """A finished receipt from a previous task cannot authorize this app launch."""
        from chexsa_engine.desktop import desktop_

        old_task = {
            "status": "finished", "file_receipts": {"old.txt": "digest"},
            "export_sources": {"old.txt": "https://example.test"},
        }
        with (
            patch.object(agent_, "choose_engine", return_value={
                "mode": "browser_file_desktop", "executable": "notepad.exe",
            }),
            patch.object(desktop_, "find_document_app", return_value=Path("notepad.exe")),
            patch.object(desktop_, "open_saved_document") as launch,
            patch.object(agent_, "run_agent", return_value="The browser needs more information."),
        ):
            result = agent_.run_auto_agent(
                "Save the article, then open it in Notepad", {}, {"_browser_task": old_task}, {},
            )
        self.assertEqual(result, "The browser needs more information.")
        launch.assert_not_called()

    def test_handoff_refuses_to_select_a_changed_export_for_windows(self):
        """A changed export cannot replace the desktop's last known file."""
        from chexsa_engine.desktop import desktop_

        task = {
            "file_receipts": {"changed.txt": "digest"},
            "export_sources": {"changed.txt": "https://example.test/source"},
        }
        desktop = {"recent_files": ["existing.txt"]}
        with (
            patch.object(agent_, "matches_file_receipt", return_value=False),
            patch.object(desktop_, "open_saved_document") as launch,
        ):
            result = agent_._open_handoff_export(task, {}, desktop, Path("notepad.exe"), "Notepad")
        launch.assert_not_called()
        self.assertIn("changed", result)
        self.assertEqual(desktop["recent_files"], ["existing.txt"])

    def test_handoff_keeps_the_saved_file_on_an_unverified_launch(self):
        """If calling Windows is uncertain, do not try opening a second time."""
        from chexsa_engine.desktop import desktop_

        task = {
            "file_receipts": {"saved.txt": "digest"},
            "export_sources": {"saved.txt": "https://example.test/source"},
        }
        state, desktop = {}, {}
        with (
            agent_.measure_task(state),
            patch.object(agent_, "matches_file_receipt", return_value=True),
            patch.object(desktop_, "open_saved_document", side_effect=RuntimeError("fixture")) as launch,
        ):
            result = agent_._open_handoff_export(task, state, desktop, Path("notepad.exe"), "Notepad")
        self.assertIn("Saved saved.txt", result)
        self.assertEqual(desktop["recent_files"], ["saved.txt"])
        self.assertEqual(state["last_metrics"]["outcome"], "partial")
        launch.assert_called_once()

    def test_document_handoff_identifies_only_an_explicit_file_and_app(self):
        read = agent_._document_handoff_request
        self.assertEqual(read("Save results as agenda.txt, then open it in Notepad."), {
            "app": "Notepad", "destination": "agenda.txt",
        })
        self.assertEqual(read('Read the page and open "Team Agenda.docx" in Microsoft Word'), {
            "app": "Microsoft Word", "destination": "Team Agenda.docx",
        })
        for message in ("Open Notepad", "Save the news", "Open it in Notepad",
                        "Read the page and open it in Notepad & run a command"):
            self.assertIsNone(read(message))

    def test_terminal_auto_accepts_requests_without_opening_an_app_on_start(self):
        """Only the entered request reaches the Auto dispatcher."""
        import cli_

        with (
            patch("builtins.input", side_effect=["Search the web", "exit"]),
            patch("builtins.print"),
            patch.object(cli_, "run_auto_agent", return_value="Done") as dispatch,
        ):
            cli_.main("auto")
        assert dispatch.call_args.args[0] == "Search the web"
        assert dispatch.call_count == 1

    def test_auto_dispatch_keeps_routing_and_engine_calls_in_one_measurement(self):
        """Auto reuses the browser state and counts the whole request."""
        client = Mock()
        create = client.chat.completions.create
        create.side_effect = [
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"mode":"browser"}'))]),
            SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"action":"reply","text":"Hi"}'))]),
        ]
        self.tools["get_reply"].side_effect = llm_.get_reply
        state, browser = {}, {}
        with patch.object(llm_, "model_client", return_value=(client, "fake")):
            assert agent_.run_auto_agent("Look at the web", state, browser, {}) == "Hi"
        assert state["last_metrics"]["model_calls"] == 2
        assert browser["last_metrics"] is state["last_metrics"]
        assert state["engine"] == "browser"

    def test_auto_opens_an_explicit_url_without_a_model_call(self):
        """A checked direct action reports what Chrome actually opened."""
        session = {"playwright": object(), "page": self.page}
        self.tools["read_page"].return_value = {"url": "https://example.test/final"}
        with patch.object(agent_, "choose_engine") as choose:
            state = {}
            result = agent_.run_auto_agent("Open https://example.test/", state, session, {})
        choose.assert_not_called()
        self.tools["get_reply"].assert_not_called()
        assert result == "Opened https://example.test/final"
        assert state["last_metrics"]["model_calls"] == 0
        assert state["last_metrics"]["outcome"] == "verified"

    def test_direct_open_only_matches_a_clear_single_url_request(self):
        """Typical conversation and multi-step requests still go to the model."""
        assert agent_._simple_open_url("Open https://example.test/") == "https://example.test/"
        for text in (
            "open youtube", "open https://example.test and read it", "open file:///notes",
            "open https://example.test:notaport/", "open https://admin:pass@example.test/",
        ):
            assert agent_._simple_open_url(text) is None

    def test_auto_route_only_accepts_supported_engines(self):
        """A bare route can choose an engine or ask, and cannot launch an action."""
        client = Mock()
        message = SimpleNamespace(content="")
        client.chat.completions.create.return_value = SimpleNamespace(
            choices=[SimpleNamespace(message=message)]
        )
        with patch.object(llm_, "model_client", return_value=(client, "fake")):
            message.content = '{"mode":"desktop"}'
            assert llm_.choose_engine("Open an editor") == {"mode": "desktop"}
            message.content = '{"reply":"Which window?"}'
            assert llm_.choose_engine("Change it") == {"reply": "Which window?"}
            for invalid in ('{"mode":"visual"}', '{"mode":"browser","action":"click"}'):
                message.content = invalid
                with self.assertRaises(RuntimeError):
                    llm_.choose_engine("Test")

    def test_upload_needs_the_exact_user_file_and_site(self):
        """A choice from page text alone cannot name the file or destination."""
        with TemporaryDirectory() as folder:
            file = Path(folder).resolve() / "example.txt"
            file.write_text("test attachment", encoding="utf-8")
            request = f'Attach "{file}" at https://example.test/form'
            assert agent_._attachment_path(request, "https://example.test/next", str(file)) == file
            with self.assertRaisesRegex(RuntimeError, "destination"):
                agent_._attachment_path(request, "https://another.test/form", str(file))
            with self.assertRaisesRegex(RuntimeError, "double quotes"):
                agent_._attachment_path(request, "https://example.test/", str(file.parent / "other.txt"))

    def test_browser_stops_with_unverified_work_in_its_metrics(self):
        """A repeated action ends as a pause, never verified completion."""
        state = {"playwright": object(), "page": self.page}
        self.tools["get_reply"].return_value = {"action": "find_elements", "query": "More"}
        assert "repeated" in agent_.run_agent("Find more", state)
        assert state["last_metrics"]["outcome"] == "paused"

    def test_optional_tools_appear_only_when_relevant_or_requested(self):
        """Simple pages skip extra examples; discovery and visible roles add them."""
        plain = llm_.browser_prompt({}, [], '[12] button "checkbox"')
        assert '"action":"set_checked"' not in plain
        visible = llm_.browser_prompt({}, [], '[12] checkbox "Agree"')
        assert '"action":"set_checked"' in visible
        history = [{"action": {"action": "discover", "group": "navigation"}}]
        discovered = llm_.browser_prompt({}, history, "")
        assert '"action":"switch_tab"' in discovered
        assert '"action":"switch_tab"' not in plain
        recent = [{"action": {"action": "go_forward"}}]
        assert '"action":"go_back"' in llm_.browser_prompt({}, recent, "")

    def test_list_tabs_keeps_objects_and_private_url_parts_local(self):
        """Only live web tabs are listed, with a short URL for disambiguation."""
        other = Mock(url="https://person:secret@example.test:8443/form?key=secret#private")
        other.is_closed.return_value = False
        closed = Mock()
        closed.is_closed.return_value = True
        settings = Mock(url="chrome://settings")
        settings.is_closed.return_value = False
        self.page.url = "https://example.test/"
        self.page.context.pages = [self.page, other, closed, settings]
        summaries, targets = browser_.list_tabs(self.page)
        assert summaries == [
            {"tab": 1, "url": "https://example.test/", "current": True},
            {"tab": 2, "url": "https://example.test:8443/form", "current": False},
        ]
        assert targets[2][0] is other

    def test_two_home_pages_need_a_clear_choice(self):
        """Leave both dashboards alone when the current tab is on another site."""
        home = "https://work.test/"
        state = {"playwright": self.connection, "page": self.page}
        self.page.url = "https://other.test/"
        tabs = [Mock(url=home), Mock(url=home)]
        for tab in tabs:
            tab.is_closed.return_value = False
        self.page.context.pages = tabs

        with self.assertRaisesRegex(ValueError, "Several tabs"):
            agent_._start_site(state, home)
        self.page.context.new_page.assert_not_called()
        assert state["page"] is self.page

    def test_site_names_use_only_the_requested_home(self):
        """A private portal may have a different address for each user."""
        sites = {"Work Portal": "https://office.test/home", "Bills": "https://shop.test/"}
        with patch.dict(os.environ, {"CHEXSA_SITES": json.dumps(sites), "CANVAS_URL": ""}):
            assert agent_._requested_home("Find invoices on Bills") == "https://shop.test/"
            assert agent_._requested_home("Open my work portal and check deadlines") == sites["Work Portal"]
            assert not agent_._requested_home("Open https://other.test/work")
            assert not agent_._requested_home("Look at my work portals")
            with self.assertRaisesRegex(ValueError, "Which site"):
                agent_._requested_home("Open Work Portal and look on Bills")

        with patch.dict(os.environ, {"CHEXSA_SITES": '{"Work":"https://name:secret@office.test/"}'}):
            with self.assertRaisesRegex(ValueError, "HTTPS"):
                agent_._requested_home("Open Work")

    def test_find_an_open_site_before_reading_a_page(self):
        """Look for the right site without reading an unrelated tab."""
        other = Mock(url="https://work.test/dashboard")
        other.is_closed.return_value = False
        self.page.url = "https://unrelated.test/"
        self.page.context.pages = [self.page, other]

        self.tools["get_reply"].side_effect = [
            {"action": "list_tabs"},
            {"action": "switch_tab", "tab": 2},
            {"action": "reply", "text": "Ready"},
        ]

        assert agent_.run_agent("Find my work dashboard", {}) == "Ready"
        self.tools["read_page"].assert_called_once_with(other)

    def test_switch_tab_uses_listed_object_and_fresh_observation(self):
        """Selecting a tab reads that exact tab instead of reusing the old controls."""
        other = Mock(url="https://example.test/other")
        other.is_closed.return_value = False
        self.page.url = "https://example.test/first"
        self.page.context.pages = [self.page, other]
        state = {"playwright": object(), "page": self.page}
        self.tools["get_reply"].side_effect = [
            {"action": "list_tabs"}, {"action": "switch_tab", "tab": 2},
            {"action": "reply", "text": "Done"},
        ]
        assert agent_.run_agent("Look at the other tab", state) == "Done"
        assert state["page"] is other
        self.tools["read_page"].assert_called_with(other)
        with self.assertRaisesRegex(RuntimeError, "closed or changed"):
            browser_.select_tab({2: (other, "https://example.test/past")}, 2)

    def test_close_current_tab_requires_chexsa_ownership(self):
        """Chexsa can close its own tab, but never an existing user tab."""
        parent = Mock()
        parent.is_closed.return_value = False
        state = {"playwright": object(), "page": self.page, "owned_tabs": {self.page: parent}}
        self.tools["get_reply"].side_effect = [
            {"action": "close_tab"}, {"action": "reply", "text": "Done"},
        ]
        self.page.wait_for_event.side_effect = lambda *args, **kwargs: setattr(
            self.page.is_closed, "return_value", True
        )
        assert agent_.run_agent("Close this new tab", state) == "Done"
        self.page.wait_for_event.assert_called_once_with("close", timeout=1500)
        assert state["page"] is parent
        self.page.close.assert_called_once_with(run_before_unload=True)
        self.tools["get_reply"].side_effect = None
        self.tools["get_reply"].return_value = {"action": "close_tab"}
        with self.assertRaisesRegex(RuntimeError, "not opened"):
            agent_.run_agent("Close another tab", state)
        parent.close.assert_not_called()

    def test_new_tab_reads_the_new_page_without_replacing_the_original(self):
        """An extra page opens only when requested by the chosen action."""
        state = {"playwright": object(), "page": self.page}
        other = self.page.context.new_page.return_value
        self.tools["get_reply"].side_effect = [
            {"action": "new_tab", "url": "https://example.test/details"},
            {"action": "reply", "text": "Done"},
        ]
        assert agent_.run_agent("Open a new page", state) == "Done"
        self.page.goto.assert_not_called()
        assert state["page"] is other
        self.tools["read_page"].assert_called_with(other)

    def test_history_navigation_uses_the_selected_tab(self):
        """A history action uses the current page and then gets a new reading."""
        browser = {"playwright": object(), "page": self.page}
        self.tools["get_reply"].side_effect = [
            {"action": "go_back"},
            {"action": "go_forward"},
            {"action": "reply", "text": "Done"},
        ]
        assert agent_.run_agent("Go back then forward", browser) == "Done"
        self.page.go_back.assert_called_once_with(wait_until="domcontentloaded", timeout=30000)
        self.page.go_forward.assert_called_once_with(wait_until="domcontentloaded", timeout=30000)
        assert self.tools["read_page"].call_count == 3

    def setUp(self):
        replacements = patch.multiple(
            agent_,
            get_reply=DEFAULT,
            open_browser=DEFAULT,
            read_page=DEFAULT,
            click_node=DEFAULT,
            type_node=DEFAULT,
            run_action_group=DEFAULT,
            wait_for_page=DEFAULT,
        )
        self.tools = replacements.start()
        self.addCleanup(replacements.stop)
        self.page = Mock()
        self.page.is_closed.return_value = False
        self.connection = Mock()
        self.tools["open_browser"].return_value = (self.connection, self.page)
        self.observation = {
            "url": "https://example.test",
            "title": "Form",
            "elements": '[12] textbox "Subject"',
        }
        self.tools["read_page"].return_value = self.observation

    def test_chat_does_not_open_chrome(self):
        "Checks that saying hello does not open Chrome."
        self.tools["get_reply"].return_value = {"action": "reply", "text": "Hello"}
        self.assertEqual(agent_.run_agent("Hi", {}), "Hello")
        self.tools["open_browser"].assert_not_called()
        self.tools["read_page"].assert_not_called()

    def test_original_request_history_and_fresh_observations_reach_each_decision(self):
        "Checks that the browser agent keeps your request and reads the page after each action."
        request = "Set the subject to Hello and click Continue"
        observations = [
            dict(self.observation, title=f"State {step}") for step in range(3)
        ]
        self.tools["read_page"].side_effect = observations
        actions = iter(
            [
                {"action": "observe"},
                {"action": "type", "backend_node_id": 12, "text": "Hello"},
                {"action": "click", "backend_node_id": 18},
                {"action": "reply", "text": "Finished"},
            ]
        )
        decisions = []

        def choose(message, observation, history, previous=None):
            decisions.append((message, deepcopy(observation), deepcopy(history)))
            return next(actions)

        self.tools["get_reply"].side_effect = choose
        browser = {}
        self.assertEqual(agent_.run_agent(request, browser), "Finished")
        self.assertTrue(all(message == request for message, _, _ in decisions))
        self.assertEqual([item[1] for item in decisions], [None] + observations)
        self.assertEqual([len(item[2]) for item in decisions], [0, 1, 2, 3])
        self.assertIn("verified", decisions[-1][2][1]["result"])
        self.assertIn("Check the new observation", decisions[-1][2][2]["result"])
        self.tools["type_node"].assert_called_once_with(self.page, 12, "Hello")
        self.tools["click_node"].assert_called_once_with(self.page, 18)
        self.assertIs(browser["page"], self.page)

    def test_existing_tab_is_reused(self):
        "Checks that the agent reuses the open browser tab."
        self.tools["get_reply"].return_value = {
            "action": "reply",
            "text": "Need a subject",
        }
        result = agent_.run_agent(
            "Fill the subject", {"playwright": self.connection, "page": self.page}
        )
        self.assertEqual(result, "Need a subject")
        self.tools["read_page"].assert_called_once_with(self.page)
        self.tools["open_browser"].assert_not_called()

    def test_closed_tab_is_replaced_only_when_browser_is_requested(self):
        "Checks that a closed tab is replaced only when a browser task needs it."
        self.page.is_closed.return_value = True
        replacement = Mock()
        self.page.context.new_page.return_value = replacement
        self.tools["get_reply"].side_effect = [
            {"action": "observe"},
            {"action": "reply", "text": "Ready"},
        ]
        browser = {"playwright": self.connection, "page": self.page}
        self.assertEqual(agent_.run_agent("Look at Chrome", browser), "Ready")
        self.assertIs(browser["page"], replacement)
        self.tools["read_page"].assert_called_once_with(replacement)
        self.tools["open_browser"].assert_not_called()

    def test_model_calls_stop_at_ten(self):
        "Checks that a task stops after ten model calls instead of looping forever."
        self.tools["get_reply"].side_effect = [
            {"action": "navigate", "url": f"https://example.test/{step}"}
            for step in range(10)
        ]
        result = agent_.run_agent("Keep going", {})
        self.assertIn("10 model decisions", result)
        self.assertIn("unfinished", result)
        self.assertEqual(self.tools["get_reply"].call_count, 10)
        self.assertEqual(self.page.goto.call_count, 10)
        self.assertEqual(self.tools["read_page"].call_count, 10)

    def test_repeated_click_without_page_change_is_not_executed_twice(self):
        "Checks that the same click is not repeated when the page has not changed."
        self.tools["get_reply"].return_value = {
            "action": "click",
            "backend_node_id": 18,
        }
        browser = {"playwright": self.connection, "page": self.page}
        result = agent_.run_agent("Continue", browser)
        self.assertTrue(browser["_browser_task"]["review_only"])
        self.assertIn("no new input", agent_.run_agent("/continue", browser))
        self.assertIn("without a page change", result)
        self.tools["click_node"].assert_called_once()
        self.assertEqual(self.tools["get_reply"].call_count, 3)

    def test_same_control_can_be_clicked_again_after_page_progress(self):
        "Checks that clicking again is allowed when the page has made progress."
        self.tools["read_page"].side_effect = [
            dict(self.observation, title=str(step)) for step in range(3)
        ]
        self.tools["get_reply"].side_effect = [
            {"action": "click", "backend_node_id": 18},
            {"action": "click", "backend_node_id": 18},
            {"action": "reply", "text": "Finished"},
        ]
        self.assertEqual(
            agent_.run_agent(
                "Go through two pages",
                {"playwright": self.connection, "page": self.page},
            ),
            "Finished",
        )
        self.assertEqual(self.tools["click_node"].call_count, 2)

    def test_uncertain_click_stops_without_retry_or_another_model_call(self):
        "Checks that an uncertain click stops the task without clicking again."
        self.tools["get_reply"].side_effect = [
            {"action": "observe"},
            {"action": "click", "backend_node_id": 18},
        ]
        self.tools["click_node"].side_effect = RuntimeError(
            "Click outcome is uncertain"
        )
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            agent_.run_agent("Send", {})
        self.tools["click_node"].assert_called_once()
        self.assertEqual(self.tools["get_reply"].call_count, 2)
        self.assertEqual(self.tools["read_page"].call_count, 1)

    def test_failed_text_verification_stops_without_retry(self):
        "Checks that typing stops if the entered text cannot be confirmed."
        self.tools["get_reply"].return_value = {
            "action": "type",
            "backend_node_id": 12,
            "text": "Hello",
        }
        self.tools["type_node"].side_effect = RuntimeError(
            "Text entry could not be verified"
        )
        with self.assertRaisesRegex(RuntimeError, "verified"):
            agent_.run_agent(
                "Set subject", {"playwright": self.connection, "page": self.page}
            )
        self.assertEqual(self.tools["get_reply"].call_count, 1)
        self.tools["type_node"].assert_called_once()

    def test_keyboard_interrupt_is_not_swallowed_or_retried(self):
        "Checks that Ctrl+C cancels the browser task without retrying it."
        self.tools["get_reply"].side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            agent_.run_agent("Stop", {})
        self.assertEqual(self.tools["get_reply"].call_count, 1)

    def test_failed_observation_after_click_does_not_repeat_the_click(self):
        "Checks that a failed page reading does not cause a duplicate click."
        self.tools["read_page"].side_effect = [
            self.observation,
            RuntimeError("Tab closed"),
        ]
        self.tools["get_reply"].return_value = {
            "action": "click",
            "backend_node_id": 18,
        }
        with self.assertRaisesRegex(RuntimeError, "Tab closed"):
            agent_.run_agent(
                "Continue", {"playwright": self.connection, "page": self.page}
            )
        self.tools["click_node"].assert_called_once()
        self.assertEqual(self.tools["get_reply"].call_count, 1)

    def test_previous_snapshot_is_passed_to_the_next_decision(self):
        "Checks that the previous page reading is available for finding changes."
        snapshots = [dict(self.observation, title=str(step)) for step in range(2)]
        self.tools["read_page"].side_effect = snapshots
        actions = iter(
            [
                {"action": "observe"},
                {"action": "type", "backend_node_id": 12, "text": "Hello"},
                {"action": "reply", "text": "Finished"},
            ]
        )
        previous_readings = []

        def choose(message, observation, history, previous):
            previous_readings.append(deepcopy(previous))
            return next(actions)

        self.tools["get_reply"].side_effect = choose
        self.assertEqual(agent_.run_agent("Fill subject", {}), "Finished")
        self.assertEqual(previous_readings, [None, None, snapshots[0]])

    def test_local_search_does_not_click_or_type(self):
        "Checks that searching collected controls does not send clicks or text."
        self.tools["get_reply"].side_effect = [
            {"action": "find_elements", "query": "Send", "offset": 0},
            {"action": "reply", "text": "Found it"},
        ]
        self.assertEqual(
            agent_.run_agent(
                "Find Send", {"playwright": self.connection, "page": self.page}
            ),
            "Found it",
        )
        self.tools["click_node"].assert_not_called()
        self.tools["type_node"].assert_not_called()
        self.assertEqual(self.tools["read_page"].call_count, 2)

    def test_group_uses_one_decision_and_returns_partial_progress(self):
        """A stopped group supplies exact progress and a fresh page for replanning."""
        actions = [
            {"action": "type", "backend_node_id": 12, "text": "Hello"},
            {"action": "click", "backend_node_id": 18},
        ]
        after = dict(self.observation, title="Changed")
        self.tools["get_reply"].side_effect = [
            {"action": "batch", "actions": actions},
            {"action": "reply", "text": "Need another choice"},
        ]
        self.tools["run_action_group"].return_value = {
            "completed": actions[:1],
            "remaining": 1,
            "stopped": "Control changed",
            "error": None,
            "observation": after,
        }
        result = agent_.run_agent(
            "Fill and continue", {"playwright": self.connection, "page": self.page}
        )
        self.assertEqual(result, "Need another choice")
        self.assertEqual(self.tools["read_page"].call_count, 1)
        next_call = self.tools["get_reply"].call_args.args
        self.assertEqual(next_call[1], after)
        self.assertEqual(next_call[2][-1]["result"]["completed"], 1)
        self.assertEqual(next_call[2][-1]["result"]["remaining"], 1)

    def test_final_batch_finishes_only_after_fresh_confirmation(self):
        """A verified final group finishes locally; an uncertain click pauses."""
        actions = [{"action": "click", "backend_node_id": 18}]
        condition = {"text": "Results ready", "finish": True}
        for matched in (True, False):
            with self.subTest(matched=matched):
                self.tools["get_reply"].reset_mock()
                self.tools["run_action_group"].reset_mock()
                self.tools["get_reply"].return_value = {
                    "action": "batch", "actions": actions, "verify": condition,
                }
                self.tools["run_action_group"].return_value = {
                    "completed": actions,
                    "remaining": 0,
                    "stopped": None,
                    "error": None,
                    "observation": self.observation,
                    "verification": {
                        "matched": matched, "evidence": "Results ready" if matched else None,
                        "reason": None if matched else "Timed out waiting for the condition.",
                    },
                }
                state = {"playwright": self.connection, "page": self.page}
                result = agent_.run_agent("Apply the filters", state)
                self.assertEqual(self.tools["get_reply"].call_count, 1)
                self.assertEqual(self.tools["run_action_group"].call_args.kwargs["verify"], condition)
                self.assertEqual(state["last_metrics"]["outcome"], "verified" if matched else "uncertain")
                self.assertIn("Completed" if matched else "could not be verified", result)

    def test_group_history_records_fresh_target_without_rewriting_the_plan(self):
        """The history describes the new ID that the browser actually verified."""
        planned = [
            {"action": "type", "backend_node_id": 12, "text": "Hello"},
            {"action": "type", "backend_node_id": 13, "text": "Example"},
            {"action": "click", "backend_node_id": 18},
        ]
        self.tools["get_reply"].side_effect = [
            {"action": "batch", "actions": planned},
            {"action": "reply", "text": "Need another choice"},
        ]
        self.tools["run_action_group"].return_value = {
            "completed": [planned[0], {**planned[1], "backend_node_id": 19}],
            "remaining": 1,
            "stopped": "Control changed",
            "error": None,
            "observation": self.observation,
        }
        agent_.run_agent(
            "Fill and continue", {"playwright": self.connection, "page": self.page}
        )
        history = self.tools["get_reply"].call_args.args[2]
        self.assertEqual(history[-1]["action"]["actions"][1]["backend_node_id"], 19)
        self.assertEqual(history[-1]["action"]["actions"][2], planned[2])
        self.assertEqual(planned[1]["backend_node_id"], 13)

    def test_uncertain_group_stops_without_another_model_call(self):
        """Partial progress cannot cause an uncertain final click to be repeated."""
        actions = [{"action": "click", "backend_node_id": 18}]
        self.tools["get_reply"].return_value = {"action": "batch", "actions": actions}
        self.tools["run_action_group"].return_value = {
            "completed": [],
            "remaining": 1,
            "stopped": "Uncertain",
            "error": "Click outcome uncertain",
            "observation": self.observation,
        }
        with self.assertRaisesRegex(RuntimeError, "uncertain"):
            agent_.run_agent(
                "Continue", {"playwright": self.connection, "page": self.page}
            )
        self.assertEqual(self.tools["get_reply"].call_count, 1)
        self.assertEqual(self.tools["run_action_group"].call_count, 1)

    def test_wait_returns_its_last_reading_without_a_duplicate_capture(self):
        """Polling stays inside the tool; the next model decision gets its final reading."""
        after = dict(self.observation, title="Ready")
        self.tools["get_reply"].side_effect = [
            {"action": "wait_for", "text": "Ready"},
            {"action": "reply", "text": "Ready now"},
        ]
        self.tools["wait_for_page"].return_value = {
            "matched": True,
            "reason": None,
            "observation": after,
        }
        self.assertEqual(
            agent_.run_agent(
                "Wait for Ready", {"playwright": self.connection, "page": self.page}
            ),
            "Ready now",
        )
        self.assertEqual(self.tools["read_page"].call_count, 1)
        self.assertEqual(self.tools["get_reply"].call_args.args[1], after)

    def test_continue_keeps_partial_progress_but_reads_new_targets(self):
        """Stop keeps the request and result; continuation gets a fresh node ID."""
        actions = [
            {"action": "type", "backend_node_id": 12, "text": "Hello"},
            {"action": "click", "backend_node_id": 18},
        ]
        browser = {"playwright": self.connection, "page": self.page}
        self.tools["get_reply"].return_value = {"action": "batch", "actions": actions}

        def interrupted(page, planned, observation, cancel, remember):
            """Simulate Stop after one verified field, without sending the click."""
            remember(
                {
                    "completed": actions[:1],
                    "remaining": 1,
                    "stopped": None,
                    "attempting": None,
                }
            )
            raise InterruptedError("Stop")

        self.tools["run_action_group"].side_effect = interrupted
        with self.assertRaises(InterruptedError):
            agent_.run_agent("Fill and save Hello", browser)
        self.assertEqual(browser["_browser_task"]["status"], "paused")
        self.assertEqual(
            browser["_browser_task"]["history"][0]["result"]["completed"], 1
        )
        fresh = dict(self.observation, elements='[42] button "Continue"')
        self.tools["read_page"].return_value = fresh
        self.tools["get_reply"].side_effect = [
            {"action": "click", "backend_node_id": 42},
            {"action": "reply", "text": "Finished"},
        ]
        self.assertEqual(agent_.run_agent("continue", browser), "Finished")
        decision = self.tools["get_reply"].call_args_list[-2].args
        self.assertEqual(decision[0], "Fill and save Hello")
        self.assertIs(decision[1], fresh)
        self.assertIs(
            decision[3], self.observation
        )  # Comparison only, not executable targets.
        self.tools["type_node"].assert_not_called()
        self.tools["click_node"].assert_called_once_with(self.page, 42)
        self.assertEqual(browser["_browser_task"]["status"], "finished")

    def test_new_request_does_not_inherit_old_progress(self):
        """A different request starts clean; continuation needs an unfinished task."""
        browser = {}
        self.assertIn("No unfinished", agent_.run_agent("/resume", browser))
        self.tools["get_reply"].assert_not_called()
        self.tools["get_reply"].return_value = {"action": "reply", "text": "Hello"}
        agent_.run_agent("Hi", browser)
        old = browser["_browser_task"]
        self.assertIn("No unfinished", agent_.run_agent("/continue", browser))
        agent_.run_agent("Another question", browser)
        self.assertIsNot(browser["_browser_task"], old)
        self.assertEqual(self.tools["get_reply"].call_args.args[2], [])

    def test_api_failure_keeps_verified_progress_for_continue(self):
        """An API error cannot erase fields already verified locally."""
        browser = {"playwright": self.connection, "page": self.page}
        self.tools["get_reply"].side_effect = [
            {"action": "type", "backend_node_id": 12, "text": "Hello"},
            RuntimeError("API unavailable"),
        ]
        with self.assertRaisesRegex(RuntimeError, "API unavailable"):
            agent_.run_agent("Fill subject", browser)
        self.assertEqual(len(browser["_browser_task"]["history"]), 1)
        self.assertIsNone(browser["_browser_task"]["in_flight"])
        self.tools["get_reply"].side_effect = [{"action": "reply", "text": "Verified"}]
        self.assertEqual(agent_.run_agent("resume", browser), "Verified")
        self.tools["type_node"].assert_called_once()

    def test_uncertain_resume_allows_inspection_but_rejects_new_input(self):
        """Even a model that asks to click again cannot repeat uncertain input."""
        browser = {"playwright": self.connection, "page": self.page}
        self.tools["get_reply"].return_value = {
            "action": "click",
            "backend_node_id": 18,
        }
        self.tools["click_node"].side_effect = RuntimeError("Uncertain click")
        with self.assertRaisesRegex(RuntimeError, "Uncertain"):
            agent_.run_agent("Save once", browser)
        self.assertTrue(browser["_browser_task"]["review_only"])
        calls = self.tools["get_reply"].call_count
        self.assertIn("/continue", agent_.run_agent("Save once", browser))
        self.assertEqual(self.tools["get_reply"].call_count, calls)
        self.tools["get_reply"].side_effect = [
            {"action": "wait_for", "text": "Saved"},
            {"action": "click", "backend_node_id": 18},
        ]
        self.tools["wait_for_page"].return_value = {
            "matched": False,
            "reason": "Timeout",
            "observation": self.observation,
        }
        self.assertIn("no new input", agent_.run_agent("/continue", browser))
        self.tools["click_node"].assert_called_once()
        self.tools["wait_for_page"].assert_called_once()
        self.assertEqual(self.tools["read_page"].call_count, 2)

    def test_cancelled_read_after_sent_click_keeps_inspection_only(self):
        """A successful input call is not evidence that submission failed."""
        browser = {"playwright": self.connection, "page": self.page}
        self.tools["get_reply"].return_value = {
            "action": "click",
            "backend_node_id": 18,
        }
        self.tools["read_page"].side_effect = [self.observation, KeyboardInterrupt()]
        with self.assertRaises(KeyboardInterrupt):
            agent_.run_agent("Save", browser)
        self.assertTrue(browser["_browser_task"]["review_only"])
        self.tools["read_page"].side_effect = None
        self.tools["get_reply"].return_value = {
            "action": "reply",
            "text": "Saved evidence reviewed",
        }
        self.assertEqual(
            agent_.run_agent("/continue", browser), "Saved evidence reviewed"
        )
        self.tools["click_node"].assert_called_once()

    def test_continue_cannot_open_a_replacement_tab_or_write_a_changed_document(self):
        """Old progress cannot authorize writes into a new page or replacement tab."""
        browser = {"playwright": self.connection, "page": self.page}
        self.tools["get_reply"].side_effect = RuntimeError("API unavailable")
        with self.assertRaises(RuntimeError):
            agent_.run_agent("Fill subject", browser)
        self.page.is_closed.return_value = True
        self.assertIn("tab is closed", agent_.run_agent("/continue", browser))
        self.tools["open_browser"].assert_not_called()
        self.page.context.new_page.assert_not_called()
        self.page.is_closed.return_value = False
        self.tools["read_page"].return_value = dict(
            self.observation, url="https://example.test/another"
        )
        self.tools["get_reply"].side_effect = None
        self.tools["get_reply"].return_value = {
            "action": "type",
            "backend_node_id": 12,
            "text": "Hello",
        }
        self.assertIn("no new input", agent_.run_agent("/continue", browser))
        self.tools["type_node"].assert_not_called()


class AgentModelPayloadTests(unittest.TestCase):
    def test_long_request_text_is_referenced_without_losing_generated_text(self):
        """Repeated text stays recoverable from the request; new content stays in history."""
        from chexsa_engine.observations_ import compact_history

        supplied = "Example information for the requested document. " * 6
        generated = "New generated content that was not supplied. " * 6
        request = "Enter these notes: " + supplied
        history = [
            {
                "action": {
                    "action": "batch",
                    "actions": [
                        {"action": "type", "backend_node_id": 1, "text": supplied},
                        {"action": "type", "backend_node_id": 2, "text": generated},
                    ],
                },
                "result": {"completed": 1, "remaining": 1, "stopped": "Changed"},
            }
        ]
        original = deepcopy(history)
        compact = compact_history(request, history)
        first = compact[0]["action"]["actions"][0]
        second = compact[0]["remaining_generated"][0]
        start, end = first["text_from_request"]
        self.assertEqual(request[start:end], supplied)
        self.assertEqual(second["text"], generated)
        self.assertEqual(compact[0]["result"], history[0]["result"])
        self.assertEqual(history, original)
        self.assertLess(len(json.dumps(compact)), len(json.dumps(history)))

    def test_partial_history_omits_unsent_supplied_values_without_claiming_success(
        self,
    ):
        """Only the completed prefix is progress; local plans and errors stay intact."""
        from chexsa_engine.observations_ import compact_history

        actions = [
            {"action": "type", "backend_node_id": number, "text": "Supplied value"}
            for number in range(1, 5)
        ] + [{"action": "click", "backend_node_id": 5}]
        history = [
            {
                "action": {"action": "batch", "actions": actions},
                "result": {"completed": 1, "remaining": 4, "stopped": "Target changed"},
            }
        ]
        original = deepcopy(history)
        compact = compact_history("Use Supplied value in all fields", history)
        self.assertEqual(compact[0]["action"]["actions"], actions[:1])
        self.assertEqual(compact[0]["result"], history[0]["result"])
        self.assertNotIn("remaining_generated", compact[0])
        self.assertEqual(history, original)
        self.assertLess(len(json.dumps(compact)), len(json.dumps(history)))

    def test_partial_history_does_not_explain_offsets_when_none_are_used(self):
        """A short completed value does not need the long text-offset instruction."""
        history = [
            {
                "action": {
                    "action": "batch",
                    "actions": [
                        {"action": "type", "backend_node_id": 12, "text": "Hello"},
                        {"action": "click", "backend_node_id": 18},
                    ],
                },
                "result": {"completed": 1, "remaining": 1, "stopped": "Changed"},
            }
        ]
        environment = {
            "LLM_API_KEY": "fixture",
            "LLM_BASE_URL": "https://example.invalid/v1",
            "LLM_MODEL": "fixture",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(llm_, "_client", None),
            patch.object(llm_, "OpenAI") as client,
        ):
            client.return_value.chat.completions.create.return_value = SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"action":"reply","text":"Paused"}'
                        )
                    )
                ]
            )
            llm_.get_reply("Type Hello and save", history=history)
            payload = json.loads(
                client.return_value.chat.completions.create.call_args.kwargs[
                    "messages"
                ][-1]["content"]
            )
        self.assertIn("completed actions", payload["history_note"])
        self.assertNotIn("character offsets", payload["history_note"])
        self.assertEqual(len(payload["previous_actions"][0]["action"]["actions"]), 1)

    def test_group_and_wait_only_accept_targets_shown_to_the_model(self):
        """Every grouped target is checked before the executor can write to any field."""
        observation = {
            "url": "https://example.test",
            "title": "Page",
            "elements": '[12] textbox "Subject"\n[18] button "Continue"',
        }
        environment = {
            "LLM_API_KEY": "fixture",
            "LLM_BASE_URL": "https://example.invalid/v1",
            "LLM_MODEL": "fixture",
        }
        good = {
            "action": "batch",
            "actions": [
                {"action": "type", "backend_node_id": 12, "text": "Hello"},
                {"action": "click", "backend_node_id": 18},
            ],
        }
        bad = {
            "action": "batch",
            "actions": [good["actions"][0], {"action": "click", "backend_node_id": 99}],
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(llm_, "_client", None),
            patch.object(llm_, "OpenAI") as client,
        ):
            create = client.return_value.chat.completions.create
            for action, valid in (
                (good, True),
                ({**good, "verify": {"text": "Ready", "timeout": 2, "finish": True}}, True),
                ({**good, "verify": {"text": "Ready", "timeout": 10}}, False),
                ({**good, "verify": None}, False),
                ({**bad, "verify": {"text": "Ready"}}, False),
                (bad, False),
                ({"action": "wait_for", "text": "Ready"}, True),
                (
                    {"action": "wait_for", "backend_node_id": 99, "state": "enabled"},
                    False,
                ),
            ):
                create.return_value = SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(content=json.dumps(action))
                        )
                    ]
                )
                if valid:
                    self.assertEqual(llm_.get_reply("Continue", observation), action)
                else:
                    with self.assertRaises(RuntimeError):
                        llm_.get_reply("Continue", observation)

    def test_completion_instructions_only_appear_with_browser_actions(self):
        """The planner sees how to ask for fresh final evidence."""
        connected = llm_.browser_prompt({}, [], "")
        self.assertIn('"verify":', connected)
        self.assertIn('after the final action', connected)
        self.assertIn('entire request', connected)
        self.assertNotIn('"verify":', llm_.browser_prompt(None, [], ""))

    def test_link_search_prompt_only_appears_for_links(self):
        """Skip link instructions for a page that only shows a form."""
        search = '"action":"follow_link"'
        assert search in llm_.browser_prompt({}, [], '[3] link "Reports"')
        assert search not in llm_.browser_prompt({}, [], '[3] textbox "Paste link here"')

    def test_start_prompt_only_lists_actions_available_without_a_page(self):
        """Show page tools once the model has a page it can act on."""
        environment = {
            "LLM_API_KEY": "fixture",
            "LLM_BASE_URL": "https://example.invalid/v1",
            "LLM_MODEL": "fixture",
        }
        observation = {"url": "https://example.test", "title": "Page", "elements": ""}
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(llm_, "_client", None),
            patch.object(llm_, "OpenAI") as client,
        ):
            create = client.return_value.chat.completions.create
            create.return_value = SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"action":"observe"}')
                    )
                ]
            )
            request = "Find my work dashboard"
            response = create.return_value.choices[0].message
            response.content = '{"action":"list_tabs"}'
            self.assertEqual(llm_.get_reply(request), {"action": "list_tabs"})

            history = [{"action": {"action": "list_tabs"}, "result": {"tabs": [{"tab": 2}]}}]
            response.content = '{"action":"switch_tab","tab":2}'
            self.assertEqual(llm_.get_reply(request, None, history)["tab"], 2)
            with self.assertRaises(RuntimeError):
                llm_.get_reply(request)

            response.content = '{"action":"observe"}'
            self.assertEqual(llm_.get_reply("Read my open page"), {"action": "observe"})
            first = create.call_args.kwargs["messages"][0]["content"]
            self.assertIn('"action":"observe"', first)
            self.assertNotIn("backend_node_id", first)

            create.return_value = SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"action":"reply","text":"Ready"}'
                        )
                    )
                ]
            )
            llm_.get_reply("Read my open page", observation)
            second = create.call_args.kwargs["messages"][0]["content"]
            self.assertIn("backend_node_id", second)

    def test_page_prompt_keeps_changes_and_nonzero_omission_counts(self):
        """Empty metadata can go away while outcomes and omissions remain visible."""
        view = {
            "elements": '[12] textbox "Subject"',
            "changes": {
                "added_text": ["Saved"],
                "removed_ids": [],
                "omitted_changes": {"controls": 0, "added_text": 3},
            },
        }
        compact = llm_.compact_page_view(view)
        self.assertEqual(
            compact["changes"],
            {
                "added_text": ["Saved"],
                "omitted_changes": {"added_text": 3},
            },
        )
        self.assertIn("removed_ids", view["changes"])
        self.assertNotIn(
            "changes", llm_.compact_page_view({"changes": {"added_ids": []}})
        )

    def test_search_prompt_shows_each_control_once(self):
        """Same-name buttons stay separate, but identical control lines appear once."""
        first = '[12] button "Save" | in "Draft"'
        second = '[18] button "Save" | in "Copy"'
        search = {"elements": first + "\n" + second, "next_offset": 40}
        view = {"elements": first + '\n[19] button "Cancel"', "search": search}
        compact = llm_.compact_page_view(view)
        self.assertEqual(compact["elements"], '[19] button "Cancel"')
        self.assertEqual(compact["search"], search)
        self.assertIn(first, view["elements"])

    def test_request_and_results_are_sent_without_duplicate_page_content(self):
        "Checks that the model gets the goal and results without repeated whole-page readings."
        environment = {
            "LLM_API_KEY": "fake-key",
            "LLM_BASE_URL": "https://example.invalid/v1",
            "LLM_MODEL": "fake-model",
        }
        history = [
            {
                "action": {"action": "type", "backend_node_id": 12, "text": "Hello"},
                "result": "Value verified",
            }
        ]
        observation = {
            "url": "https://example.test",
            "title": "Form",
            "elements": '[12] textbox "Subject"',
            "content": "LOCAL ONLY",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(llm_, "_client", None),
            patch.object(llm_, "OpenAI") as client,
        ):
            client.return_value.chat.completions.create.return_value = SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"action":"reply","text":"Finished"}'
                        )
                    )
                ]
            )
            llm_.get_reply("Original request", observation, history)
            messages = client.return_value.chat.completions.create.call_args.kwargs[
                "messages"
            ]
        payload_text = messages[-1]["content"]
        payload = json.loads(payload_text)
        self.assertEqual(payload_text, json.dumps(payload, ensure_ascii=False, separators=(",", ":")))
        self.assertEqual(payload["request"], "Original request")
        self.assertEqual(payload["previous_actions"], history)
        self.assertNotIn("content", payload["page"])
        self.assertNotIn("LOCAL ONLY", messages[-1]["content"])

    def test_unseen_target_is_rejected_until_local_search_exposes_it(self):
        "Checks that the model cannot click a control it has not been shown."
        observation = {
            "url": "https://example.test",
            "title": "Controls",
            "page_id": 1,
            "document_id": 1,
            "controls": {
                number: {
                    "line": f'[{number}] button "Target {number}"',
                    "role": "button",
                    "name": f"Target {number}",
                    "context": [],
                    "value": "",
                    "states": {},
                }
                for number in range(1, 101)
            },
            "text_nodes": {},
        }
        environment = {
            "LLM_API_KEY": "fake-key",
            "LLM_BASE_URL": "https://example.invalid/v1",
            "LLM_MODEL": "fake-model",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(llm_, "_client", None),
            patch.object(llm_, "OpenAI") as client,
        ):
            client.return_value.chat.completions.create.return_value = SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"action":"click","backend_node_id":99}'
                        )
                    )
                ]
            )
            with self.assertRaises(RuntimeError):
                llm_.get_reply("Continue", observation)
            history = [
                {
                    "action": {
                        "action": "find_elements",
                        "query": "Target 99",
                        "offset": 0,
                    },
                    "result": "Search requested",
                }
            ]
            action = llm_.get_reply("Continue", observation, history, observation)
            self.assertEqual(action["backend_node_id"], 99)
            payload = json.loads(
                client.return_value.chat.completions.create.call_args.kwargs[
                    "messages"
                ][-1]["content"]
            )
            self.assertIn(
                '[99] button "Target 99"', payload["page"]["search"]["elements"]
            )
            self.assertNotIn("controls", payload["page"])

    def test_search_action_requires_valid_query_offset_and_observation(self):
        "Checks that page-search requests have valid details and a current page reading."
        observation = {
            "url": "https://example.test",
            "title": "Page",
            "elements": '[12] button "Send"',
        }
        environment = {
            "LLM_API_KEY": "fake-key",
            "LLM_BASE_URL": "https://example.invalid/v1",
            "LLM_MODEL": "fake-model",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch.object(llm_, "_client", None),
            patch.object(llm_, "OpenAI") as client,
        ):
            create = client.return_value.chat.completions.create
            for query, offset, valid in (
                ("Send", 0, True),
                ("", 40, True),
                ("Send", -1, False),
                ("Send", True, False),
                (12, 0, False),
            ):
                create.return_value = SimpleNamespace(
                    choices=[
                        SimpleNamespace(
                            message=SimpleNamespace(
                                content=json.dumps(
                                    {
                                        "action": "find_elements",
                                        "query": query,
                                        "offset": offset,
                                    }
                                )
                            )
                        )
                    ]
                )
                if valid:
                    self.assertEqual(
                        llm_.get_reply("Find", observation)["action"], "find_elements"
                    )
                else:
                    with self.assertRaises(RuntimeError):
                        llm_.get_reply("Find", observation)
            create.return_value = SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content='{"action":"find_elements","query":"Send"}'
                        )
                    )
                ]
            )
            with self.assertRaises(RuntimeError):
                llm_.get_reply("Find")


if __name__ == "__main__":
    unittest.main()

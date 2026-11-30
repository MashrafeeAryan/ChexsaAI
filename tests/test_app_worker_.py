"""Exercise background tasks using fake engines and no UI or model calls."""

from queue import Queue
from threading import Event, Thread, get_ident
import unittest

from app_runtime_ import run_worker


class AppWorkerTests(unittest.TestCase):
    """The worker retains engine state and never moves actions onto the UI thread."""

    def test_requests_reuse_one_thread_and_state(self):
        """Two requests reuse their selected app state and the same execution thread."""
        jobs, events = Queue(), Queue()
        cancel, shutdown = Event(), Event()
        calls = []

        def run(text, state):
            calls.append(get_ident())
            state["count"] = state.get("count", 0) + 1
            return str(state["count"])

        worker = Thread(
            target=run_worker,
            args=(jobs, events, cancel, shutdown),
            kwargs={"handlers": {"desktop": run}},
        )
        worker.start()
        try:
            self.assertEqual(events.get(timeout=3)["kind"], "ready")
            for expected in ("1", "2"):
                jobs.put({"kind": "task", "mode": "desktop", "text": "example"})
                self.assertEqual(events.get(timeout=3)["kind"], "started")
                self.assertEqual(events.get(timeout=3)["text"], expected)
            self.assertEqual(calls[0], calls[1])
            self.assertNotEqual(calls[0], get_ident())
        finally:
            shutdown.set()
            worker.join(timeout=3)
        self.assertFalse(worker.is_alive())

    def test_auto_requests_run_on_the_automation_worker(self):
        """Auto uses the same queue and worker as the explicit engine choices."""
        jobs, events = Queue(), Queue()
        cancel, shutdown = Event(), Event()
        calls = []

        def run(text, state):
            calls.append((text, state["_cancel"], get_ident()))
            return "Answered"

        worker = Thread(
            target=run_worker,
            args=(jobs, events, cancel, shutdown),
            kwargs={"handlers": {"auto": run}},
        )
        worker.start()
        try:
            self.assertEqual(events.get(timeout=3)["kind"], "ready")
            jobs.put({"kind": "task", "mode": "auto", "text": "Read a page"})
            self.assertEqual(events.get(timeout=3)["kind"], "started")
            result = events.get(timeout=3)
            self.assertEqual(result["text"], "Answered")
            self.assertEqual(result["mode"], "auto")
            self.assertEqual(calls[0][:2], ("Read a page", cancel))
            self.assertNotEqual(calls[0][2], get_ident())
        finally:
            shutdown.set()
            worker.join(timeout=3)

    def test_background_mode_uses_its_own_worker_state(self):
        """The job receives the stop switch and returns a background result."""
        jobs, events = Queue(), Queue()
        cancel, shutdown = Event(), Event()

        def check(text, state):
            assert state["_cancel"] is cancel
            return text.upper()

        worker = Thread(
            target=run_worker, args=(jobs, events, cancel, shutdown),
            kwargs={"handlers": {"background": check}},
        )
        worker.start()
        try:
            self.assertEqual(events.get(timeout=3)["kind"], "ready")
            jobs.put({"mode": "background", "kind": "task", "text": "check"})
            self.assertEqual(events.get(timeout=3)["kind"], "started")
            result = events.get(timeout=3)
            self.assertEqual((result["mode"], result["text"]), ("background", "CHECK"))
        finally:
            shutdown.set()
            worker.join(timeout=3)

    def test_stop_before_queued_action(self):
        """Stop cannot be lost when pressed just before the worker takes a job."""
        jobs, events = Queue(), Queue()
        cancel, shutdown = Event(), Event()
        cancel.set()
        calls = []
        jobs.put({"kind": "task", "mode": "desktop", "text": "example"})
        worker = Thread(
            target=run_worker,
            args=(jobs, events, cancel, shutdown),
            kwargs={"handlers": {"desktop": lambda *args: calls.append(args)}},
        )
        worker.start()
        try:
            self.assertEqual(events.get(timeout=3)["kind"], "ready")
            self.assertEqual(events.get(timeout=3)["kind"], "cancelled")
            self.assertEqual(calls, [])
        finally:
            shutdown.set()
            worker.join(timeout=3)

    def test_new_chat_forgets_targets_but_keeps_login(self):
        """Reset drops draft approval and history without reconnecting the Gmail account."""
        jobs, events = Queue(), Queue()
        cancel, shutdown = Event(), Event()
        connection = object()

        def handler(text, state):
            if text == "seed":
                state.update(
                    service=connection,
                    selected_draft="draft1",
                    pending_send={"id": "draft1"},
                    history=["old"],
                    messages={"mail1"},
                )
                return "Seeded"
            self.assertIs(state["service"], connection)
            self.assertNotIn("pending_send", state)
            self.assertNotIn("selected_draft", state)
            self.assertNotIn("history", state)
            self.assertNotIn("messages", state)
            return "Fresh"

        worker = Thread(
            target=run_worker,
            args=(jobs, events, cancel, shutdown),
            kwargs={"handlers": {"gmail": handler}},
        )
        worker.start()
        try:
            self.assertEqual(events.get(timeout=3)["kind"], "ready")
            for kind, text in (("task", "seed"), ("reset", ""), ("task", "check")):
                jobs.put({"kind": kind, "mode": "gmail", "text": text})
                self.assertEqual(events.get(timeout=3)["kind"], "started")
                result = events.get(timeout=3)
                self.assertEqual(result["kind"], "result")
            self.assertEqual(result["text"], "Fresh")
        finally:
            shutdown.set()
            worker.join(timeout=3)

    def test_switching_chats_forgets_browser_task(self):
        """A new conversation keeps Chrome attached but cannot resume the old task."""
        jobs, events = Queue(), Queue()
        cancel, shutdown = Event(), Event()
        page = object()

        def handler(text, state):
            if text == "seed":
                state.update(page=page, _browser_task={"request": "old task"})
            else:
                self.assertIs(state["page"], page)
                self.assertNotIn("_browser_task", state)
            return "Done"

        worker = Thread(
            target=run_worker,
            args=(jobs, events, cancel, shutdown),
            kwargs={"handlers": {"browser": handler}},
        )
        worker.start()
        try:
            self.assertEqual(events.get(timeout=3)["kind"], "ready")
            for kind, text in (("task", "seed"), ("reset", ""), ("task", "check")):
                jobs.put({"kind": kind, "mode": "browser", "text": text})
                self.assertEqual(events.get(timeout=3)["kind"], "started")
                self.assertEqual(events.get(timeout=3)["kind"], "result")
        finally:
            shutdown.set()
            worker.join(timeout=3)

    def test_stop_during_handler_error_is_still_cancellation(self):
        """A stopped task keeps its uncertain-outcome warning instead of looking completed."""
        jobs, events = Queue(), Queue()
        cancel, shutdown = Event(), Event()

        def handler(text, state):
            cancel.set()
            raise RuntimeError("Input outcome uncertain. Inspect before repeating.")

        worker = Thread(
            target=run_worker,
            args=(jobs, events, cancel, shutdown),
            kwargs={"handlers": {"desktop": handler}},
        )
        worker.start()
        try:
            self.assertEqual(events.get(timeout=3)["kind"], "ready")
            jobs.put({"kind": "task", "mode": "desktop", "text": "fixture"})
            self.assertEqual(events.get(timeout=3)["kind"], "started")
            result = events.get(timeout=3)
            self.assertEqual(result["kind"], "cancelled")
            self.assertIn("uncertain", result["text"])
        finally:
            shutdown.set()
            worker.join(timeout=3)

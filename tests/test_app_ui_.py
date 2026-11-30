"""Exercise a real hidden Tk window with fake task handlers."""

from threading import Event
from time import monotonic, sleep
import tkinter as tk
import unittest
import gc
from unittest.mock import patch

from app_ import build_app
from app_runtime_ import check_cancelled


def pump_until(root, condition):
    """Let Tk process events while waiting up to five seconds for a test result."""
    deadline = monotonic() + 5
    while not condition():
        if monotonic() > deadline:
            raise AssertionError("The app did not process its result in time.")
        root.update()
        sleep(0.01)


class AppWindowTests(unittest.TestCase):
    """Use real widgets without opening personal apps or calling a provider."""

    def tearDown(self):
        """Release old Tk reference cycles on the UI thread before another worker starts."""
        gc.collect()

    def test_chat_and_clean_shutdown(self):
        """Sending text displays its fake result and leaves the window responsive."""
        root = tk.Tk()
        root.withdraw()
        context = build_app(
            root,
            handlers={"desktop": lambda text, state: "Verified: " + text},
            initial_settings={},
        )
        try:
            pump_until(root, lambda: context["ready"])
            context["entry"].insert("1.0", "Example task")
            context["submit"]()
            pump_until(root, lambda: not context["busy"])
            self.assertIn("Verified: Example task", context["chat"].get("1.0", "end"))
            self.assertEqual(context["phase"], "finished")
            self.assertIn("review the result", context["status"].get())
        finally:
            context["close"]()
            pump_until(root, lambda: context.get("closed", False))
            context["worker"].join(timeout=3)
        self.assertFalse(context["worker"].is_alive())

    def test_stop_and_next_request(self):
        """Stop interrupts a cooperative task and the next request still works."""
        started = Event()

        def handler(text, state):
            if text == "wait":
                started.set()
                state["_cancel"].wait(timeout=3)
                check_cancelled(state)
            return "Done"

        root = tk.Tk()
        root.withdraw()
        context = build_app(root, handlers={"desktop": handler}, initial_settings={})
        try:
            pump_until(root, lambda: context["ready"])
            context["submit"]("wait")
            pump_until(root, started.is_set)
            context["stop"]()
            pump_until(root, lambda: not context["busy"])
            self.assertEqual(context["status"].get(), "Stopped")
            context["submit"]("next")
            pump_until(root, lambda: not context["busy"])
            self.assertIn("Done", context["chat"].get("1.0", "end"))
        finally:
            context["close"]()
            pump_until(root, lambda: context.get("closed", False))
            context["worker"].join(timeout=3)

    def test_microphone_fills_input_without_execution(self):
        """Recorded text goes into the editor for review; it does not auto-run a task."""
        calls = []
        root = tk.Tk()
        root.withdraw()
        context = build_app(
            root,
            handlers={"desktop": lambda *args: calls.append(args)},
            initial_settings={},
        )
        try:
            pump_until(root, lambda: context["ready"])
            with patch("app_.record_message", return_value="open a website"):
                context["start_audio"]("record")
                pump_until(root, lambda: not context["audio_busy"])
            self.assertIn("open a website", context["entry"].get("1.0", "end"))
            self.assertEqual(calls, [])
        finally:
            context["close"]()
            pump_until(root, lambda: context.get("closed", False))
            context["worker"].join(timeout=3)

    def test_controls_fit_small_window(self):
        """The message editor and task buttons remain visible at the minimum size."""
        root = tk.Tk()
        context = build_app(
            root, handlers={"desktop": lambda *args: "Done"}, initial_settings={}
        )
        try:
            root.geometry("720x560")
            pump_until(root, lambda: context["ready"])
            root.update()
            # Check the welcome against its own area, not just the whole window.
            # This catches cards hidden behind the message box on smaller screens.
            welcome = context["welcome"]
            self.assertGreaterEqual(welcome.winfo_x(), 0)
            self.assertGreaterEqual(welcome.winfo_y(), 0)
            self.assertLessEqual(
                welcome.winfo_x() + welcome.winfo_width(), welcome.master.winfo_width()
            )
            self.assertLessEqual(
                welcome.winfo_y() + welcome.winfo_height(),
                welcome.master.winfo_height(),
            )
            # Keep space for each label, the arrow, and the dropdown's inner padding.
            from tkinter.font import Font

            selector = context["mode_selector"]
            label_font = Font(root=root, font=selector.cget("font"))
            for label in selector.cget("values"):
                self.assertLessEqual(
                    label_font.measure(label),
                    selector.winfo_width() - 32 * context["scale"],
                )
            editor = context["entry"]
            self.assertLess(
                editor.winfo_rooty() + editor.winfo_height(),
                root.winfo_rooty() + root.winfo_height(),
            )
            buttons = []

            def visit(widget):
                for child in widget.winfo_children():
                    if child.winfo_class() in ("TButton", "Button"):
                        buttons.append(child)
                    visit(child)

            visit(root)
            for button in buttons:
                # Context-only controls are deliberately hidden until useful.
                if button.cget("text") in ("Stop", "Read aloud", "Send reviewed email"):
                    continue
                self.assertTrue(button.winfo_ismapped(), button.cget("text"))
                self.assertLessEqual(
                    button.winfo_rootx() + button.winfo_width(),
                    root.winfo_rootx() + root.winfo_width(),
                    button.cget("text"),
                )
                self.assertLessEqual(
                    button.winfo_rooty() + button.winfo_height(),
                    root.winfo_rooty() + root.winfo_height(),
                )
            # A reply adds Read aloud to the same row. It must still fit.
            context["submit"]("Example request")
            pump_until(root, lambda: not context["busy"])
            actions = editor.master.winfo_children()[1]
            for child in actions.winfo_children():
                if child.winfo_ismapped():
                    self.assertLessEqual(
                        child.winfo_x() + child.winfo_width(), actions.winfo_width()
                    )
                    self.assertGreaterEqual(child.winfo_x(), 0)
        finally:
            context["close"]()
            pump_until(root, lambda: context.get("closed", False))
            context["worker"].join(timeout=3)

    def test_mascots_and_suggestions_are_local(self):
        """All mascot assets render and suggestion chips only prepare an editable request."""
        from app_ import apply_appearance

        root = tk.Tk()
        root.withdraw()
        calls = []
        context = build_app(
            root,
            handlers={"desktop": lambda *args: calls.append(args)},
            initial_settings={},
        )
        try:
            pump_until(root, lambda: context["ready"])
            for name in ("Foxy", "Fluffy", "Bruhhh"):
                apply_appearance(context, {"MASCOT": name, "DISPLAY_NAME": "Example"})
                self.assertEqual(context["mascot_name"].get(), name)
                self.assertEqual(context["greeting"].get(), "Hi Example.")
            context["suggest"]("gmail", "Summarize my work emails")
            self.assertEqual(context["mode"].get(), "gmail")
            self.assertIn("Summarize", context["entry"].get("1.0", "end"))
            self.assertEqual(calls, [])
        finally:
            context["close"]()
            pump_until(root, lambda: context.get("closed", False))
            context["worker"].join(timeout=3)

    def test_icon_labels_select_the_right_engine(self):
        """Pretty labels must still send each request to the matching engine."""
        root = tk.Tk()
        root.withdraw()
        engines = ("desktop", "browser", "gmail")
        handlers = {
            name: (lambda text, state, selected=name: "Used " + selected)
            for name in engines
        }
        context = build_app(root, handlers=handlers, initial_settings={})
        try:
            pump_until(root, lambda: context["ready"])
            selector = context["mode_selector"]
            for index, name in enumerate(engines):
                selector.current(index)
                selector.event_generate("<<ComboboxSelected>>")
                self.assertEqual(context["mode"].get(), name)
                context["submit"]("Example request")
                pump_until(root, lambda: not context["busy"])
                self.assertEqual(context["last_reply"], "Used " + name)
            context["suggest"]("desktop", "Create an example file")
            self.assertEqual(selector.current(), 0)
        finally:
            context["close"]()
            pump_until(root, lambda: context.get("closed", False))
            context["worker"].join(timeout=3)

    def test_new_chat_clears_display(self):
        """New chat resets the visible conversation without executing another task."""
        root = tk.Tk()
        root.withdraw()
        context = build_app(
            root,
            handlers={"desktop": lambda *args: "Example result"},
            initial_settings={},
        )
        try:
            pump_until(root, lambda: context["ready"])
            context["submit"]("Example question")
            pump_until(root, lambda: not context["busy"])
            context["new_chat"]()
            pump_until(root, lambda: not context["busy"])
            self.assertEqual(context["chat"].get("1.0", "end").strip(), "")
            self.assertEqual(context["last_reply"], "")
        finally:
            context["close"]()
            pump_until(root, lambda: context.get("closed", False))
            context["worker"].join(timeout=3)

    def test_gmail_review_uses_existing_confirmation(self):
        """The Send reviewed email button passes the existing /send command to Gmail."""
        calls = []

        def gmail(text, state):
            calls.append(text)
            if text == "review":
                state["pending_send"] = {"id": "fixture-draft"}
                return "Fixture draft ready for review"
            state.pop("pending_send", None)
            return "Fixture confirmation handled"

        root = tk.Tk()
        root.withdraw()
        context = build_app(root, handlers={"gmail": gmail}, initial_settings={})
        try:
            pump_until(root, lambda: context["ready"])
            context["mode"].set("gmail")
            context["submit"]("review")
            pump_until(root, lambda: not context["busy"])
            self.assertEqual(context["review_button"].cget("state"), "normal")
            self.assertEqual(context["phase"], "review")
            context["review_button"].invoke()
            pump_until(root, lambda: not context["busy"])
            self.assertEqual(calls, ["review", "/send"])
            self.assertEqual(context["review_button"].cget("state"), "disabled")
        finally:
            context["close"]()
            pump_until(root, lambda: context.get("closed", False))
            context["worker"].join(timeout=3)

    def test_appearance_error_does_not_freeze_chat(self):
        """An unreadable preference file cannot stop the UI from handling later tasks."""
        root = tk.Tk()
        root.withdraw()
        context = build_app(
            root,
            handlers={"desktop": lambda *args: "Still working"},
            initial_settings={},
        )
        try:
            pump_until(root, lambda: context["ready"])
            context["events"].put(
                {"kind": "result", "operation": "settings", "text": "Settings saved"}
            )
            with patch(
                "app_.load_settings", side_effect=RuntimeError("Unreadable preferences")
            ):
                pump_until(
                    root,
                    lambda: "appearance could not refresh"
                    in context["chat"].get("1.0", "end"),
                )
            context["submit"]("Example")
            pump_until(root, lambda: not context["busy"])
            self.assertIn("Still working", context["chat"].get("1.0", "end"))
        finally:
            context["close"]()
            pump_until(root, lambda: context.get("closed", False))
            context["worker"].join(timeout=3)

    def test_stop_keeps_its_state_until_worker_finishes(self):
        """A late Started event cannot undo Stop or allow another request to run."""
        entered, release = Event(), Event()
        calls = []

        def handler(text, state):
            calls.append(text)
            if text == "wait":
                entered.set()
                release.wait(timeout=5)
                check_cancelled(state)
            return "Fixture done"

        root = tk.Tk()
        root.withdraw()
        context = build_app(root, handlers={"desktop": handler}, initial_settings={})
        try:
            pump_until(root, lambda: context["ready"])
            context["submit"]("wait")
            self.assertTrue(entered.wait(timeout=3))
            # The worker's Started event is still queued when Stop is pressed.
            context["stop"]()
            pump_until(root, lambda: context["events"].empty())
            self.assertEqual(context["phase"], "stopping")
            self.assertEqual(context["stop_button"].cget("state"), "disabled")
            context["submit"]("must not run")
            context["new_chat"]()
            self.assertTrue(context["busy"])
            release.set()
            pump_until(root, lambda: not context["busy"])
            self.assertEqual(context["phase"], "stopped")
            self.assertEqual(calls, ["wait"])
            context["submit"]("next")
            pump_until(root, lambda: not context["busy"])
            self.assertEqual(calls, ["wait", "next"])
            self.assertEqual(context["phase"], "finished")
        finally:
            release.set()
            context["close"]()
            pump_until(root, lambda: context.get("closed", False))
            context["worker"].join(timeout=3)

    def test_background_appears_in_the_mode_picker(self):
        """The desktop app can start an isolated browser task explicitly."""
        from app_ import MODE_LABELS

        self.assertEqual(MODE_LABELS["background"], "Background browser")

    def test_visual_desktop_is_an_explicit_mode(self):
        """Only a confirmed Visual desktop request reaches the visual engine."""
        calls = []

        def visual(text, state):
            """Use the real worker's status queue without taking a screenshot."""
            calls.append(text)
            state["_visual_status"]("Fixture countdown")
            return "Fixture visual result"

        root = tk.Tk()
        root.withdraw()
        context = build_app(root, handlers={"visual": visual}, initial_settings={})
        try:
            pump_until(root, lambda: context["ready"])
            self.assertEqual(context["mode"].get(), "desktop")
            selector = context["mode_selector"]
            selector.current(3)
            selector.event_generate("<<ComboboxSelected>>")
            self.assertEqual(context["mode"].get(), "visual")
            with patch(
                "app_.messagebox.askokcancel", side_effect=[False, True]
            ) as confirm:
                context["submit"]("Check the window")
                self.assertFalse(context["busy"])
                context["submit"]("Check the window")
                pump_until(root, lambda: not context["busy"])
            self.assertEqual(confirm.call_count, 2)
            self.assertEqual(calls, ["Check the window"])
            self.assertEqual(context["last_reply"], "Fixture visual result")
            self.assertEqual(
                context["saved_chats"][context["active_chat"]]["mode"], "visual"
            )
        finally:
            context["close"]()
            pump_until(root, lambda: context.get("closed", False))
            context["worker"].join(timeout=3)

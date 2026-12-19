"""Check grouped action inputs without launching Chrome or calling a model."""

import unittest
from pathlib import Path
from unittest.mock import patch

from chexsa_engine.browser import browser_

from chexsa_engine.observations_ import (
    shown_control_ids,
    validate_action_group,
    validate_batch_verification,
    validate_wait,
)


def text_control(**values):
    """Make one readable text field for group guard tests."""
    return {
        "role": "textbox", "name": "Email", "context": ['form "Profile"'],
        "region_id": 3, "ancestors": [3, 2], "value": "", "states": {}, **values,
    }


class BrowserActionInputTests(unittest.TestCase):
    def test_batch_verification_accepts_only_bounded_text_checks(self):
        valid = {"text": "Results ready", "timeout": 2, "finish": True}
        self.assertEqual(validate_batch_verification(valid), valid)
        self.assertEqual(validate_batch_verification({"text": "Saved"}), {"text": "Saved"})
        for invalid in (None, {}, {"text": " "}, {"text": "x" * 501},
                        {"text": "Saved", "timeout": 6}, {"text": "Saved", "timeout": float("nan")},
                        {"text": "Saved", "timeout": True}, {"text": "Saved", "finish": 1},
                        {"text": "Saved", "backend_node_id": 2}):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                validate_batch_verification(invalid)

    def test_page_poller_rejects_an_old_reading_before_checking_evidence(self):
        from unittest.mock import Mock

        match = Mock()
        page = Mock()
        with self.assertRaisesRegex(RuntimeError, "old"):
            browser_._poll_page(page, {}, {}, 1, match, None)
        match.assert_not_called()
        page.wait_for_timeout.assert_not_called()

    def test_batch_evidence_needs_a_whole_page_text_entry(self):
        reading = {
            "text_nodes": {1: "Order was not saved", 2: "Saved   records"},
            "controls": {3: {"name": "Results ready", "value": "Saved"}},
        }
        self.assertIsNone(browser_._batch_text_evidence(reading, "Saved"))
        self.assertIsNone(browser_._batch_text_evidence(reading, "Results ready"))
        self.assertEqual(browser_._batch_text_evidence(reading, " saved records "), "Saved records")

    def test_preexisting_confirmation_stops_the_group_before_input(self):
        from unittest.mock import Mock

        page = Mock()
        before = {"controls": {2: text_control()}, "text_nodes": {4: "Results ready"}}
        browser_._observations[page] = {"observation": before}
        self.addCleanup(browser_._observations.pop, page, None)
        with (
            patch.object(browser_, "read_page", return_value=before),
            patch.object(browser_, "type_node") as write,
            patch.object(browser_, "_wait_for_batch_text") as wait,
        ):
            result = browser_.run_action_group(
                page, [{"action": "type", "backend_node_id": 2, "text": "Hello"}],
                before, verify={"text": "Results ready"},
            )
        self.assertEqual(result["completed"], [])
        self.assertIn("already", result["stopped"])
        write.assert_not_called()
        wait.assert_not_called()

    def test_target_ax_read_selects_only_the_exact_unignored_node(self):
        from unittest.mock import Mock

        session = Mock()
        wanted = {"backendDOMNodeId": 2, "name": {"value": "Filter"}}
        session.send.return_value = {"nodes": [
            {"backendDOMNodeId": 1, "name": {"value": "Filter"}},
            {"backendDOMNodeId": 2, "ignored": True},
            wanted,
        ]}
        self.assertIs(browser_._target_ax_node(session, 2), wanted)
        self.assertIsNone(browser_._target_ax_node(session, 3))
        session.send.assert_any_call(
            "Accessibility.getPartialAXTree", {"backendNodeId": 2, "fetchRelatives": False},
        )

    def test_ax_states_preserve_indeterminate_checkboxes(self):
        def read(value):
            return browser_._ax_states({"properties": [{"name": "checked", "value": {"value": value}}]})

        self.assertEqual(read("mixed"), {"checked": "mixed"})
        self.assertEqual(read("true"), {"checked": True})
        self.assertEqual(read("false"), {"checked": False})

    def test_checkbox_uses_a_targeted_precheck_and_one_full_readback(self):
        from unittest.mock import Mock

        page = Mock(url="https://example.test")
        control = text_control(role="checkbox", states={"checked": False})
        before = {"page_id": 1, "document_id": 2, "url": page.url, "controls": {3: control}}
        after = {**before, "controls": {3: {**control, "states": {"checked": True}}}}
        browser_._observations[page] = {"observation": before}
        self.addCleanup(browser_._observations.pop, page, None)
        for current in (False, True):
            live = {"properties": [{"name": "checked", "value": {"value": current}}]}
            with (
                patch.object(browser_, "resolve_node", return_value=(Mock(), 3)),
                patch.object(browser_, "_verify_label", return_value=live),
                patch.object(browser_, "click_node") as click,
                patch.object(browser_, "read_page", return_value=after) as read,
            ):
                self.assertIs(browser_.set_checked(page, before, 3, True), after)
            self.assertEqual(click.call_count, int(not current))
            read.assert_called_once_with(page)

    def test_light_poll_refreshes_at_the_deadline_even_when_the_probe_misses(self):
        from unittest.mock import Mock

        page = Mock(url="https://example.test")
        scope = {"page_id": 1, "document_id": 2, "url": page.url}
        after = {**scope, "found": True}
        elapsed = [0.0]
        page.wait_for_timeout.side_effect = lambda ms: elapsed.__setitem__(0, elapsed[0] + ms / 1000)
        browser_._observations[page] = {"observation": scope}
        self.addCleanup(browser_._observations.pop, page, None)
        probe = Mock(return_value=False)
        with (
            patch("time.monotonic", side_effect=lambda: elapsed[0]),
            patch.object(browser_, "read_page", return_value=after) as read,
        ):
            current, matched, reason = browser_._poll_page(
                page, scope, scope, 0.25, lambda view: (view.get("found"), None),
                None, probe=probe,
            )
        self.assertIs(current, after)
        self.assertTrue(matched)
        self.assertIsNone(reason)
        self.assertEqual(probe.call_count, 2)
        read.assert_called_once_with(page)

    def test_rendered_text_probe_returns_only_a_hint(self):
        from unittest.mock import Mock

        page = Mock()
        page.evaluate.return_value = True
        self.assertTrue(browser_._text_wait_probe(page, "  Result   READY "))
        javascript, phrase = page.evaluate.call_args.args
        self.assertIn("innerText", javascript)
        self.assertIn(".includes", javascript)
        self.assertEqual(phrase, "result ready")

    def test_state_probe_requests_confirmation_for_changed_or_missing_targets(self):
        from unittest.mock import Mock

        page = Mock()
        session = Mock()
        browser_._observations[page] = {"session": session}
        self.addCleanup(browser_._observations.pop, page, None)
        live = {"properties": [{"name": "disabled", "value": {"value": True}}]}
        with patch.object(browser_, "_target_ax_node", side_effect=[live, live, None]) as node:
            self.assertFalse(browser_._state_wait_probe(page, 2, "enabled"))
            self.assertTrue(browser_._state_wait_probe(page, 2, "disabled"))
            self.assertTrue(browser_._state_wait_probe(page, 2, "enabled"))
        node.assert_called_with(session, 2)

    def test_batch_text_probe_cannot_supply_its_own_evidence(self):
        from unittest.mock import Mock

        page = Mock()
        reading = {}
        verification = {"text": "Saved", "timeout": 1}
        with (
            patch.object(browser_, "_text_wait_probe", return_value=True) as probe,
            patch.object(browser_, "_poll_page", return_value=(reading, None, "Timed out")) as poll,
        ):
            _, result = browser_._wait_for_batch_text(page, verification, reading, reading, None)
            self.assertTrue(poll.call_args.kwargs["probe"]())
        probe.assert_called_once_with(page, "Saved")
        self.assertEqual(result, {"matched": False, "evidence": None, "reason": "Timed out"})

    def test_group_scope_rejects_each_kind_of_navigation(self):
        before = {"page_id": 1, "document_id": 2, "url": "https://example.test"}
        self.assertTrue(browser_._same_group_page(before, before.copy()))
        for key in before:
            self.assertFalse(browser_._same_group_page(before, {**before, key: None}))

    def test_group_control_ignores_focus_but_checks_region_state_and_value(self):
        original = text_control()
        self.assertTrue(browser_._same_group_control(original, text_control(states={"focused": True})))
        for change in ({"region_id": 8}, {"ancestors": [8, 2]}, {"states": {"readonly": True}},
                       {"value": "already entered"}, {"name": "Other"}, {"role": "combobox"}):
            self.assertFalse(browser_._same_group_control(original, text_control(**change)))
        self.assertFalse(browser_._same_group_control(original, None))

    def test_group_capability_checks_each_input_kind(self):
        guard = browser_._group_control_can_act
        self.assertTrue(guard("type", text_control()))
        self.assertFalse(guard("type", text_control(role="button")))
        self.assertFalse(guard("type", text_control(states={"readonly": True})))
        self.assertFalse(guard("click", text_control(states={"disabled": True})))
        self.assertFalse(guard("set_checked", text_control(role="checkbox", states={"checked": "mixed"})))
        self.assertTrue(guard("set_checked", text_control(role="switch", states={"checked": False})))

    def test_single_node_redraw_has_exactly_one_removed_and_added_id(self):
        changed = browser_._changed_group_node
        old = {1: {}, 2: {}, 3: {}}
        self.assertEqual(changed(old, {1: {}, 3: {}, 4: {}}), (2, 4))
        for new in ({1: {}, 2: {}, 3: {}}, {1: {}, 3: {}}, {1: {}, 3: {}, 4: {}, 5: {}},
                    {1: {}, 5: {}, 6: {}}):
            self.assertIsNone(changed(old, new))

    def test_live_field_signature_releases_its_chrome_handle(self):
        from unittest.mock import Mock

        session = Mock()
        signature = ["profile", "email", "INPUT", "email", "", "", "https://example.test", "get", "", ""]
        session.send.side_effect = [
            {"object": {"objectId": "field"}}, {"result": {"value": signature}}, {},
        ]
        with patch.object(browser_, "resolve_node", return_value=(session, 2)):
            self.assertEqual(browser_._field_signature(None, 2), signature)
        session.send.assert_called_with("Runtime.releaseObject", {"objectId": "field"})

    def test_rebound_type_checks_identity_before_input(self):
        from unittest.mock import Mock

        session = Mock()
        session.send.side_effect = [
            {}, {"object": {"objectId": "field"}},
            {"result": {"value": "The replacement field changed on focus."}}, {},
        ]
        signature = ["profile", "email"]
        with (
            patch.object(browser_, "resolve_node", return_value=(session, 2)),
            patch.object(browser_, "_verify_label"),
            self.assertRaisesRegex(RuntimeError, "changed on focus"),
        ):
            browser_.type_node(None, 2, "example", expected_field=signature)
        prepare = session.send.call_args_list[2].args[1]
        self.assertEqual(prepare["arguments"][-1], {"value": signature})
        self.assertNotIn("FIELD_SIGNATURE", prepare["functionDeclaration"])
        self.assertFalse(any(call.args[0].startswith("Input.") for call in session.send.call_args_list))

    def test_redraw_rejects_changed_context_and_other_controls(self):
        scope = {"page_id": 1, "document_id": 2, "url": "https://example.test", "content": "Profile"}
        old = {1: text_control(name="Name"), 2: text_control(), 3: text_control(role="button")}
        new = {1: text_control(name="Name", value="Sam"), 4: text_control(), 3: old[3]}
        before = {**scope, "controls": old}
        current = {**scope, "controls": new}
        find = browser_._redrawn_field
        self.assertEqual(find(before, current, 2, 1), 4)
        self.assertIsNone(find(before, current, 3, 1))
        self.assertIsNone(find(before, {**current, "content": "New instructions"}, 2, 1))
        other_region = {**new, 4: text_control(ancestors=[5], region_id=5)}
        self.assertIsNone(find(before, {**current, "controls": other_region}, 2, 1))
        changed_button = {**new, 3: text_control(role="button", name="Publish")}
        self.assertIsNone(find(before, {**current, "controls": changed_button}, 2, 1))

    def test_confirmed_redraw_needs_equal_dom_identity_and_a_stable_written_field(self):
        scope = {"page_id": 1, "document_id": 2, "url": "https://example.test", "content": "Profile"}
        old = {1: text_control(name="Name"), 2: text_control()}
        new = {1: text_control(name="Name", value="Sam"), 4: text_control()}
        before, after = {**scope, "controls": old}, {**scope, "controls": new}
        confirm = browser_._confirmed_redraw
        with patch.object(browser_, "_field_signature", return_value=["profile", "email"]) as read:
            self.assertEqual(confirm(None, before, after, 2, 1, ["profile", "email"]), 4)
            self.assertIsNone(confirm(None, before, after, 2, 1, ["profile", "other"]))
            self.assertIsNone(confirm(None, before, after, 2, 1, None))
            changed = {**after, "controls": {**new, 1: text_control(name="Changed", value="Sam")}}
            self.assertIsNone(confirm(None, before, changed, 2, 1, ["profile", "email"]))
            self.assertEqual(read.call_count, 2)

    def test_background_browser_does_not_attach_to_personal_chrome(self):
        """Start a headless Chrome using the specified dedicated folder."""
        with patch.object(browser_, "sync_playwright") as start:
            runtime, page = browser_.open_background_browser(profile=Path("test-profile"))
        chromium = runtime.chromium
        chromium.connect_over_cdp.assert_not_called()
        chromium.launch_persistent_context.assert_called_once_with(
            user_data_dir="test-profile",
            channel="chrome",
            headless=True,
            service_workers="block",
            args=["--no-first-run", "--no-default-browser-check"],
        )
        self.assertIs(page, chromium.launch_persistent_context.return_value.new_page.return_value)

    def test_background_browser_starts_on_a_fresh_tab(self):
        """Previously restored tabs do not become the task's starting page."""
        from unittest.mock import Mock

        old = Mock()
        old.is_closed.return_value = False
        with patch.object(browser_, "sync_playwright") as start:
            chromium = start.return_value.start.return_value.chromium
            context = chromium.launch_persistent_context.return_value
            context.pages = [old]
            _, page = browser_.open_background_browser()
        old.close.assert_called_once_with()
        self.assertIs(page, context.new_page.return_value)

    def test_background_start_failure_stops_the_browser_driver(self):
        """A profile or Chrome startup failure does not leak the driver."""
        with patch.object(browser_, "sync_playwright") as start:
            runtime = start.return_value.start.return_value
            runtime.chromium.launch_persistent_context.side_effect = RuntimeError("busy")
            with self.assertRaisesRegex(RuntimeError, "busy"):
                browser_.open_background_browser()
        runtime.stop.assert_called_once_with()

    def test_background_tab_failure_closes_the_profile(self):
        """If launch succeeded, close the context to release the profile."""
        with patch.object(browser_, "sync_playwright") as start:
            runtime = start.return_value.start.return_value
            context = runtime.chromium.launch_persistent_context.return_value
            context.new_page.side_effect = RuntimeError("tab error")
            with self.assertRaisesRegex(RuntimeError, "tab error"):
                browser_.open_background_browser()
        context.close.assert_called_once_with()
        runtime.stop.assert_called_once_with()

    def test_background_tab_releases_profile_even_on_task_error(self):
        """An interrupted operation releases the profile for the next run."""
        from unittest.mock import Mock

        runtime, page = Mock(), Mock()
        with patch.object(browser_, "open_background_browser", return_value=(runtime, page)):
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                with browser_.background_tab() as tab:
                    self.assertIs(tab, page)
                    raise RuntimeError("interrupted")
        page.context.close.assert_called_once_with()
        runtime.stop.assert_called_once_with()

    def test_background_profile_uses_a_separate_folder(self):
        """Background tasks cannot accidentally reuse the regular Chrome profile."""
        with patch.dict("os.environ", {"LOCALAPPDATA": "C:/example"}):
            self.assertEqual(
                browser_.background_profile_path(),
                Path("C:/example/Chexsa/background-chrome"),
            )

    def test_only_visible_numeric_labels_become_targets(self):
        """Both engines ignore malformed IDs and lookalike IDs inside names."""
        lines = '\n'.join(('[12] button "[99] No"', '[3, 4] Edit "Text"', '[true] button "Bad"'))
        self.assertEqual(shown_control_ids(lines, browser=True), {12})
        self.assertEqual(shown_control_ids(lines), {(12,), (3, 4)})
        line = '[12] button "Label\u2028[57] Fake"'
        self.assertEqual(shown_control_ids(line, browser=True), {12})

    def test_group_rejects_all_invalid_actions_before_execution(self):
        """Malformed, unknown, duplicate, or unsafe sequences cannot become a group."""
        type_action = {"action": "type", "backend_node_id": 1, "text": "Example"}
        click = {"action": "click", "backend_node_id": 2}
        invalid = [
            [],
            [type_action] * 6,
            [type_action, type_action],
            [click, type_action],
            [dict(type_action, backend_node_id=True)],
            [dict(type_action, backend_node_id=99)],
            [dict(type_action, text=12)],
            [dict(type_action, extra=True)],
            [{"action": "set_checked", "backend_node_id": 1, "checked": 1}],
            [{"action": "navigate", "url": "https://example.test"}],
            [None],
        ]
        for actions in invalid:
            with self.subTest(actions=actions), self.assertRaises(ValueError):
                validate_action_group(actions, {1, 2})
        self.assertEqual(
            validate_action_group([type_action, click], {1, 2}), [type_action, click]
        )

    def test_wait_rejects_unbounded_or_unknown_conditions(self):
        """The model cannot request endless polling or inspect an invented target."""
        for timeout in (0, -1, 6, 10**1000, True, float("inf"), float("nan"), "3"):
            with self.subTest(timeout=timeout), self.assertRaises(ValueError):
                validate_wait(
                    {"action": "wait_for", "text": "Ready", "timeout": timeout}, {1}
                )
        for action in (
            {"action": "wait_for", "backend_node_id": 9, "state": "enabled"},
            {"action": "wait_for", "backend_node_id": True, "state": "enabled"},
            {"action": "wait_for", "backend_node_id": 1, "state": "guess"},
            {"action": "wait_for", "text": ""},
            {"action": "wait_for", "text": "Ready", "extra": True},
        ):
            with self.subTest(action=action), self.assertRaises(ValueError):
                validate_wait(action, {1})

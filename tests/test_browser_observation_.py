"""Check that one Chrome tree supplies both controls and ordinary page text."""

from copy import deepcopy
import unittest
from unittest.mock import Mock, call, patch

from chexsa_engine.browser import browser_
from chexsa_engine import observations_


def example_tree():
    return [
        {"nodeId": "1", "backendDOMNodeId": 1, "role": {"value": "RootWebArea"}},
        {"nodeId": "2", "parentId": "1", "role": {"value": "main"}, "name": {"value": "Inbox"}},
        {"nodeId": "3", "parentId": "2", "role": {"value": "heading"}, "name": {"value": "Inbox"}},
        {"nodeId": "4", "parentId": "3", "role": {"value": "StaticText"}, "name": {"value": "Inbox"}},
        {"nodeId": "5", "parentId": "4", "role": {"value": "InlineTextBox"}, "name": {"value": "Inbox"}},
        {"nodeId": "6", "parentId": "2", "backendDOMNodeId": 16, "role": {"value": "button"}, "name": {"value": "Send"}},
        {"nodeId": "7", "parentId": "6", "role": {"value": "StaticText"}, "name": {"value": "Send"}},
        {"nodeId": "8", "parentId": "1", "role": {"value": "dialog"}, "name": {"value": "New Message"}},
        {"nodeId": "9", "parentId": "8", "backendDOMNodeId": 19, "role": {"value": "button"}, "name": {"value": "Send"}},
        {"nodeId": "10", "parentId": "9", "role": {"value": "StaticText"}, "name": {"value": "Send"}},
        {"nodeId": "11", "ignored": True, "role": {"value": "StaticText"}, "name": {"value": "Hidden"}},
        {"nodeId": "12", "role": {"value": "StaticText"}, "name": {"value": "  "}},
        {"nodeId": "13", "parentId": "8", "backendDOMNodeId": 113, "role": {"value": "textbox"}, "name": {"value": "Subject"}, "value": {"value": "Old subject"}},
    ]


class BrowserObservationTests(unittest.TestCase):
    def setUp(self):
        browser_._observations.clear()
        self.addCleanup(browser_._observations.clear)
        self.page = Mock()
        self.page.url = "https://example.test/mail"
        self.page.title.return_value = "Inbox"
        self.session = self.page.context.new_cdp_session.return_value
        self.nodes = example_tree()
        self.session.send.side_effect = self.chrome_response

    def chrome_response(self, command, parameters=None):
        if command == "DOM.getDocument":
            return {"root": {"backendNodeId": 1}}
        if command == "Accessibility.getFullAXTree":
            return {"nodes": self.nodes}
        raise AssertionError(f"Unexpected Chrome command: {command}")

    def test_history_drops_old_lookups_but_keeps_evidence(self):
        """A past tab list grants no targets; an earlier text match stays available."""
        history = [
            {"action": {"action": "list_tabs"}, "result": {"tabs": [{"tab": 1}]}},
            {"action": {"action": "find_text", "query": "receipt"}, "result": {"matches": ["receipt"]}},
            {"action": {"action": "find_elements", "query": "Next"}, "result": "Search"},
        ]
        compact = observations_.compact_history("Find the receipt", history)
        self.assertEqual([entry["action"]["action"] for entry in compact], ["find_text", "find_elements"])
        self.assertEqual(len(history), 3)

    def test_page_text_search_stays_bounded(self):
        """A search finds text beyond the first view without inventing action IDs."""
        observation = {"text_nodes": {i: f"Receipt {i}" for i in range(15)}}
        first = observations_.find_page_text(observation, "receipt")
        second = observations_.find_page_text(observation, "receipt", first["next_offset"])
        self.assertEqual(first["next_offset"], 12)
        self.assertEqual(second["matches"], ["Receipt 12", "Receipt 13", "Receipt 14"])
        self.assertIsNone(second["next_offset"])
        longer = {"text_nodes": {99: "a" * 600 + " Receipt " + "b" * 600}}
        result = observations_.find_page_text(longer, "receipt")
        self.assertIn("Receipt", result["matches"][0])
        self.assertLess(len(result["matches"][0]), 410)

    def test_text_is_preserved_without_inline_or_hidden_duplicates(self):
        "Checks that page text is kept without repeating hidden or duplicate text."
        observation = browser_.read_page(self.page)
        self.assertEqual(observation["content"], "Inbox\nSend\nSend")
        self.assertEqual(observation["url"], self.page.url)
        self.assertEqual(observation["title"], "Inbox")
        self.page.locator.assert_not_called()
        self.assertEqual(self.session.send.call_args_list, [
            call("DOM.getDocument", {"depth": 0}), call("Accessibility.getFullAXTree"),
        ])

    def test_duplicate_controls_keep_their_native_ids_and_parent_context(self):
        "Checks that same-name buttons keep separate IDs and location labels."
        observation = browser_.read_page(self.page)
        self.assertIn('[16] button "Send" | context: main "Inbox"', observation["elements"])
        self.assertIn('[19] button "Send" | context: dialog "New Message"', observation["elements"])
        self.assertIn('[113] textbox "Subject"', observation["elements"])
        self.assertNotIn("heading", observation["elements"])
        self.assertEqual(
            observations_.page_outline(observation, 0)["headings"],
            [{"title": "Inbox", "level": None}],
        )
        self.assertEqual(browser_._observations[self.page]["nodes"], {16, 19, 113})

    def test_control_details_do_not_send_field_contents(self):
        """Inspection exposes useful operations and keeps the previous field contents local."""
        observation = browser_.read_page(self.page)
        with patch.object(browser_, "resolve_node") as resolve:
            details = browser_.inspect_control(self.page, observation, 113)
        resolve.assert_called_once_with(self.page, 113)
        self.assertEqual(details["actions"], ["click", "type"])
        self.assertEqual(details["role"], "textbox")
        self.assertNotIn("Old subject", str(details))
        browser_.read_page(self.page)
        with self.assertRaisesRegex(RuntimeError, "old or already used"):
            browser_.inspect_control(self.page, observation, 113)

    def test_region_inspection_separates_identically_named_sections(self):
        """Two regions can look the same and still have different members."""
        self.nodes[1].update(role={"value": "dialog"}, name={"value": "New Message"})
        observation = browser_.read_page(self.page)
        result = observations_.inspect_region(observation, 19)
        self.assertIn("[19]", result["elements"])
        self.assertIn("[113]", result["elements"])
        self.assertNotIn("[16]", result["elements"])
        observation["controls"][19]["states"]["focused"] = True
        view = observations_.page_context(observation, None, "Handle the dialog", [])
        self.assertLess(view["elements"].index("[113]"), view["elements"].index("[16]"))

    def test_full_original_tree_stays_local_including_values_and_hierarchy(self):
        "Checks that the complete page structure stays on the computer."
        original = deepcopy(self.nodes)
        observation = browser_.read_page(self.page)
        saved = browser_._observations[self.page]
        self.assertEqual(saved["tree"], original)
        self.assertIs(saved["session"], self.session)
        self.assertEqual(saved["document"], 1)
        self.assertNotIn("tree", observation)
        self.assertNotIn("session", observation)

    def test_empty_tree_returns_empty_strings(self):
        "Checks that an empty page can be read without crashing."
        self.nodes = []
        observation = browser_.read_page(self.page)
        self.assertEqual(observation["elements"], "")
        self.assertEqual(observation["content"], "")

    def test_new_read_replaces_previous_text_and_disconnects_previous_session(self):
        "Checks that a new page reading replaces the old reading and releases its connection."
        browser_.read_page(self.page)
        self.nodes = [{"nodeId": "20", "role": {"value": "StaticText"}, "name": {"value": "Message sent"}}]
        observation = browser_.read_page(self.page)
        self.session.detach.assert_called_once()
        self.assertEqual(observation["content"], "Message sent")
        self.assertEqual(browser_._observations[self.page]["nodes"], set())


    def test_focus_moves_the_view_without_creating_control_changes(self):
        self.nodes[8]["properties"] = [{"name": "focused", "value": {"value": True}}]
        before = browser_.read_page(self.page)
        self.nodes[8]["properties"] = []
        self.nodes[12]["properties"] = [{"name": "focused", "value": {"value": True}}]
        after = browser_.read_page(self.page)

        self.assertEqual(observations_.get_changes(before, after)["updated"], [])
        view = observations_.page_context(after, before, "Continue", [])
        self.assertTrue(view["elements"].startswith('[113] textbox "Subject"'))

    def test_remounted_text_ignores_same_content_and_keeps_new_copies(self):
        before = browser_.read_page(self.page)
        before["text_nodes"] = {1: "Waiting", 2: "Shared", 3: "One"}
        after = {**before, "text_nodes": {4: "Ready", 5: "Shared", 6: "Shared", 7: "Two"}}

        changes = observations_.get_changes(before, after)
        self.assertEqual(changes["added_text"], ["Ready", "Shared", "Two"])
        self.assertEqual(changes["removed_text"], ["Waiting", "One"])

        new_document = {**after, "document_id": 99}
        self.assertEqual(
            observations_.get_changes(before, new_document)["added_text"],
            ["Ready", "Shared", "Shared", "Two"],
        )

    def test_partial_batch_keeps_the_recent_control_through_busy_updates(self):
        before = browser_.read_page(self.page)
        extras = {
            node: {**before["controls"][16], "line": f'[{node}] button "Other"'}
            for node in range(200, 245)
        }
        after = {**before, "controls": {**extras, **before["controls"]}}
        history = [{
            "action": {"action": "batch", "actions": [
                {"action": "type", "backend_node_id": 113, "text": "Ready"},
                {"action": "click", "backend_node_id": 16},
            ]},
            "result": {"completed": 1},
        }]
        view = observations_.page_context(after, before, "Continue", history)
        self.assertTrue(view["elements"].startswith('[113] textbox "Subject"'))
        self.assertNotIn("[16]", view["elements"])

    def test_repeated_text_search_keeps_latest_copy_and_distinct_evidence(self):
        action = {"action": "find_text", "query": "receipt"}
        result = {"source": "https://example.test/inbox", "matches": ["receipt one"]}
        duplicate = {"action": {**action, "offset": 0}, "result": result}
        next_page = {"action": {**action, "offset": 12}, "result": result}
        other_site = {"action": action, "result": {**result, "source": "https://example.test/archive"}}
        updated = {"action": action, "result": {**result, "matches": ["receipt two"]}}
        history = [{"action": action, "result": result}, next_page, other_site, duplicate, updated]

        compact = observations_.compact_history("Find receipts", history)
        self.assertEqual(compact, [next_page, other_site, duplicate, updated])
        self.assertEqual(len(history), 5)

    def test_recent_search_results_count_as_visible_changes(self):
        before = browser_.read_page(self.page)
        extras = {
            node: {**before["controls"][16], "line": f'[{node}] button "Other"'}
            for node in range(200, 242)
        }
        extras[241]["line"] = '[241] button "Unique"'
        after = {**before, "controls": {**extras, **before["controls"]}}
        history = [{"action": {"action": "find_elements", "query": "Unique"}}]

        view = observations_.page_context(after, before, "Continue", history)
        self.assertNotIn("[241]", view["elements"])
        self.assertIn("[241]", view["search"]["elements"])
        self.assertIn(241, view["changes"]["added_ids"])
        self.assertEqual(view["changes"]["omitted_changes"]["controls"], 1)
        self.assertEqual(view["omitted_controls"], 4)

    def test_text_redraw_preserves_updates_to_existing_status_nodes(self):
        before = browser_.read_page(self.page)
        before["text_nodes"] = {1: "Waiting", 2: "Ready"}
        after = {**before, "text_nodes": {1: "Ready", 3: "Waiting"}}

        changes = observations_.get_changes(before, after)
        self.assertIn("Ready", changes["added_text"])
        self.assertIn("Waiting", changes["removed_text"])

    def test_reordering_existing_nodes_does_not_create_changes(self):
        "Checks that moving the same controls around does not make them look new."
        before = browser_.read_page(self.page)
        self.nodes.reverse()
        after = browser_.read_page(self.page)
        changes = observations_.get_changes(before, after)
        self.assertFalse(changes["full"])
        for key in ("added", "updated", "removed", "added_text", "removed_text"):
            self.assertEqual(changes[key], [])

    def test_values_states_names_and_text_changes_are_detected(self):
        "Checks that changes to text, names, values, and control state are noticed."
        before = browser_.read_page(self.page)
        self.nodes[8]["name"]["value"] = "Send now"
        self.nodes[12]["value"]["value"] = "New subject"
        self.nodes[12]["properties"] = [{"name": "disabled", "value": {"value": True}}]
        self.nodes[3]["name"]["value"] = "Message sent"
        after = browser_.read_page(self.page)
        changes = observations_.get_changes(before, after)
        self.assertEqual(changes["updated"], [19, 113])
        self.assertEqual(changes["added_text"], ["Message sent"])
        self.assertEqual(changes["removed_text"], ["Inbox"])
        self.assertEqual(changes["added"], [])

    def test_replaced_same_name_button_is_removed_and_added(self):
        "Checks that replacing a button creates a new target even when its name stays the same."
        before = browser_.read_page(self.page)
        self.nodes[8]["backendDOMNodeId"] = 119
        after = browser_.read_page(self.page)
        changes = observations_.get_changes(before, after)
        self.assertEqual(changes["removed"], [19])
        self.assertEqual(changes["added"], [119])
        self.assertEqual(changes["updated"], [])

    def test_new_document_tab_or_url_resets_the_view(self):
        "Checks that changing the page or tab starts a fresh page view."
        before = browser_.read_page(self.page)
        for key, value in (("document_id", 999), ("page_id", 999), ("url", "https://example.test/other")):
            after = dict(before, **{key: value})
            self.assertTrue(observations_.get_changes(before, after)["full"])

    def test_large_unchanged_page_is_not_resent_for_one_changed_control(self):
        "Checks that one small change does not resend a large unchanged page."
        self.nodes.extend({
            "nodeId": str(1000 + number), "parentId": "1", "backendDOMNodeId": 1000 + number,
            "role": {"value": "button"}, "name": {"value": f"Archive {number}"},
        } for number in range(1000))
        before = browser_.read_page(self.page)
        self.nodes[8]["properties"] = [{"name": "disabled", "value": {"value": True}}]
        after = browser_.read_page(self.page)
        view = observations_.page_context(after, before, "Handle the message", [])
        self.assertEqual(view["mode"], "changes")
        self.assertEqual(view["changes"]["updated_ids"], [19])
        self.assertIn('[19] button "Send"', view["elements"])
        self.assertNotIn("Archive 500", view["elements"])
        self.assertGreater(view["omitted_controls"], 900)
        self.assertLessEqual(len(view["elements"].splitlines()), 40)
        self.assertNotIn("New subject", str(view))

    def test_search_finds_omitted_controls_and_supports_continuation(self):
        "Checks that local search finds controls left out of the small view and can show more results."
        self.nodes.extend({
            "nodeId": str(1000 + number), "backendDOMNodeId": 1000 + number,
            "role": {"value": "button"}, "name": {"value": f"Archive {number}"},
        } for number in range(70))
        observation = browser_.read_page(self.page)
        first = observations_.find_elements(observation, "ARCHIVE")
        second = observations_.find_elements(observation, "archive", first["next_offset"])
        self.assertEqual(first["total_matches"], 70)
        self.assertEqual(first["next_offset"], 40)
        self.assertIsNone(second["next_offset"])
        self.assertEqual(len(first["elements"].splitlines()), 40)
        self.assertEqual(len(second["elements"].splitlines()), 30)
        self.assertIn("Archive 69", second["elements"])

    def test_field_values_stay_local_while_value_changes_are_reported(self):
        "Checks that field values stay local while changes to those fields are reported."
        before = browser_.read_page(self.page)
        self.nodes[12]["value"]["value"] = "SENSITIVE VALUE"
        after = browser_.read_page(self.page)
        view = observations_.page_context(after, before, "Fill Subject", [])
        self.assertIn(113, view["changes"]["updated_ids"])
        self.assertNotIn("SENSITIVE VALUE", str(view))
        self.assertEqual(after["controls"][113]["value"], "SENSITIVE VALUE")


    def test_dialog_controls_are_not_crowded_out_by_many_goal_word_matches(self):
        "Checks that a dialog stays visible to the model on a crowded page."
        unrelated = [{
            "nodeId": str(1000 + number), "backendDOMNodeId": 1000 + number,
            "role": {"value": "button"}, "name": {"value": f"Archive {number}"},
        } for number in range(1000)]
        self.nodes = self.nodes[:1] + unrelated + self.nodes[1:]
        current = browser_.read_page(self.page)
        view = observations_.page_context(current, None, "Fill Subject, then Archive 999", [])
        self.assertIn('[113] textbox "Subject"', view["elements"])
        self.assertIn('[19] button "Send"', view["elements"])
        self.assertLessEqual(len(view["elements"].splitlines()), 40)


    def test_text_children_of_fields_do_not_copy_values_into_page_text(self):
        "Checks that text inside a field does not leak its value into ordinary page text."
        self.nodes.append({"nodeId": "99", "parentId": "13", "backendDOMNodeId": 999,
                           "role": {"value": "StaticText"}, "name": {"value": "SENSITIVE VALUE"}})
        observation = browser_.read_page(self.page)
        self.assertNotIn("SENSITIVE VALUE", observation["content"])
        self.assertNotIn("SENSITIVE VALUE", str(observation["text_nodes"]))
        self.assertIn("SENSITIVE VALUE", str(browser_._observations[self.page]["tree"]))


if __name__ == "__main__":
    unittest.main()

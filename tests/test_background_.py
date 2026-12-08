"""Check background website tasks without using any real accounts."""

import sqlite3
from tempfile import TemporaryDirectory
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from chexsa_engine.browser import background_


def test_source_origin_uses_the_real_host_and_port():
    """Similar-looking domains and distinct ports are separate approved sources."""
    assert background_.source_origin("https://EXAMPLE.test/class#next") == (
        "https", "example.test", 443
    )
    assert background_.source_origin("https://example.test:8443/") != (
        "https", "example.test", 443
    )
    for invalid in ("file:///notes", "https://name:secret@example.test/", "https://test:0/",
                    "https://test\\\\@example.test/", "https://test/\\nelse"):
        with unittest.TestCase().assertRaises(ValueError):
            background_.source_origin(invalid)


def test_open_source_refuses_an_external_sign_in_redirect():
    """A login screen must never be used as the requested source."""
    page = Mock(url="https://auth.example.test/sign-in")
    with unittest.TestCase().assertRaisesRegex(RuntimeError, "redirected"):
        background_.open_source(page, "https://example.test/work")
    page.goto.assert_called_once_with(
        "https://example.test/work", wait_until="domcontentloaded", timeout=15000
    )


def test_manual_sign_in_uses_the_background_profile_visibly():
    """Setup leaves login entry to the user and releases the profile afterward."""
    wait = Mock()
    with patch.object(background_, "background_tab") as tab:
        page = tab.return_value.__enter__.return_value
        message = background_.sign_in_background("https://example.test/class", wait=wait)
    tab.assert_called_once_with(visible=True, profile=None)
    page.goto.assert_called_once()
    wait.assert_called_once()
    tab.return_value.__exit__.assert_called_once()
    assert "verify access" in message


def test_open_source_refuses_a_sign_in_form_on_the_same_site():
    """Some services put their sign-in form at the usual source URL."""
    page = Mock(url="https://example.test/work")
    page.goto.return_value.ok = True
    page.locator.return_value.count.return_value = 1
    with unittest.TestCase().assertRaisesRegex(RuntimeError, "asking you to sign in"):
        background_.open_source(page, page.url)


def test_link_filter_keeps_same_origin_and_drops_fragments():
    """Only links back to the approved site can reach the report."""
    origin = background_.source_origin("https://example.test/work")
    assert background_.approved_link("https://example.test/item#info", origin) == "https://example.test/item"
    for url in ("https://else.example.test/item", "http://example.test/item", "javascript:alert(1)"):
        assert background_.approved_link(url, origin) is None


def test_read_rules_allow_same_site_pages_but_block_writes():
    """The task may read ordinary page assets, while writes and other sites' documents stop."""
    page = Mock()
    background_.install_read_rules(page, ("https", "example.test", 443))
    intercept = page.context.route.call_args.args[1]
    for method, url, document, allowed in (
        ("GET", "https://example.test/next", True, True),
        ("GET", "https://else.test/next", True, False),
        ("GET", "https://cdn.example.test/style", False, True),
        ("POST", "https://example.test/update", False, False),
        ("DELETE", "https://example.test/delete", False, False),
    ):
        route = Mock()
        route.request.method = method
        route.request.url = url
        route.request.resource_type = "document" if document else "stylesheet"
        route.request.is_navigation_request.return_value = document
        intercept(route)
        assert route.continue_.called is allowed
        assert route.abort.called is not allowed


def test_source_read_filters_duplicate_and_foreign_links():
    """Only same-site visible labels with their destinations survive."""
    page = Mock(url="https://example.test/work")
    item = {"label": "Report", "nearby": "Due Monday", "url": "https://example.test/item"}
    page.evaluate.return_value = {
        "title": "Course", "text": "Work", "truncated": False,
        "links": [item, {**item, "url": item["url"] + "#end"}, {**item, "url": "https://else.test/"}],
    }
    result = background_.read_source(page, background_.source_origin(page.url))
    assert result["links"] == [item] and result["text"] == "Work"


def test_a_cancelled_check_never_opens_chrome():
    """Stop can prevent a pending task from opening any browser."""
    cancel = Mock()
    cancel.is_set.return_value = True
    with patch.object(background_, "background_tab") as tab:
        with unittest.TestCase().assertRaises(InterruptedError):
            background_.check_source("https://example.test/tasks", {"_cancel": cancel})
    tab.assert_not_called()


def test_plain_report_includes_its_source_and_discloses_limits():
    """Raw evidence is usable without an API key or model call."""
    reading = {"title": "Tasks", "url": "https://example.test/work", "text": "A" * 4500,
               "links": [], "truncated": False}
    report = background_.format_source(reading)
    assert reading["url"] in report and "part of this page" in report
    assert "A" * 4001 not in report


def test_background_command_passes_the_exact_page_to_the_reader():
    """A user-supplied URL goes straight to a checked read."""
    url = "https://example.test/work"
    state = {}
    with (
        patch.object(background_, "check_source", return_value={"links": [], "truncated": False}) as check,
        patch.object(background_, "format_source", return_value="Report"),
    ):
        assert background_.run_background(f"/check {url}", state) == "Report"
    check.assert_called_once_with(url, state)
    assert state["last_metrics"]["model_calls"] == 0
    assert state["last_metrics"]["outcome"] == "verified"


def test_terminal_background_commands_do_not_use_the_foreground_agent():
    """The terminal sends background work to its own engine."""
    import cli_

    command = "/check https://example.test/work"
    with (
        patch("builtins.input", side_effect=[command, "exit"]),
        patch("builtins.print"),
        patch.object(cli_, "run_background", return_value="Done") as run,
        patch.object(cli_, "run_agent") as foreground,
    ):
        cli_.main("background")
    run.assert_called_once_with(command, {"_interactive_signin": True})
    foreground.assert_not_called()


def test_report_uses_visible_line_breaks():
    reading = {"title": "Work", "url": "https://example.test/", "text": "Notes",
               "links": [], "truncated": False}
    assert background_.format_source(reading).splitlines() == [
        "Work", "https://example.test/", "", "Notes",
    ]


def test_watch_names_are_short_normalized_labels():
    assert background_.watch_name("  PSE  ４４０ ") == "PSE 440"
    with unittest.TestCase().assertRaises(ValueError):
        background_.watch_name("two | names")


def test_watch_storage_keeps_urls_private_and_refuses_replacement():
    with TemporaryDirectory() as folder:
        path = Path(folder) / "watches.sqlite3"
        state = {"_background_db": path}
        url = "https://example.test/private-course"
        assert background_.save_watch("Course", url, state)["url"] == url
        with unittest.TestCase().assertRaisesRegex(ValueError, "already saved"):
            background_.save_watch("course", "https://else.test/", state)
        assert b"private-course" not in path.read_bytes()
        with sqlite3.connect(path) as database:
            data = database.execute("SELECT data FROM watches").fetchone()[0]
        assert background_.decode_watch(data)["url"] == url
        database.close()


def test_watch_lookup_and_listing_use_saved_display_names():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        background_.save_watch("Work", "https://example.test/", state)
        background_.save_watch("PSE 440", "https://example.test/class", state)
        assert background_.get_watch(" pse  440 ", state)["name"] == "PSE 440"
        assert [watch["name"] for watch in background_.list_watches(state)] == ["PSE 440", "Work"]
        with unittest.TestCase().assertRaisesRegex(ValueError, "No source"):
            background_.get_watch("Another class", state)


def test_forgetting_one_watch_leaves_other_sources():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        background_.save_watch("PSE 440", "https://example.test/class", state)
        background_.save_watch("Work", "https://example.test/work", state)
        assert background_.forget_watch("pse 440", state)
        assert not background_.forget_watch("pse 440", state)
        assert [watch["name"] for watch in background_.list_watches(state)] == ["Work"]


def test_watch_commands_manage_sources_without_opening_a_browser():
    with TemporaryDirectory() as folder, patch.object(background_, "background_tab") as tab:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        result = background_.run_background("/watch PSE 440 | https://example.test/class", state)
        assert result == "Saved PSE 440. Use /check PSE 440 when ready."
        assert background_.run_background("/watches", state) == "PSE 440"
        assert background_.run_background("/forget-watch PSE 440", state) == "Source removed."
        assert background_.run_background("/watches", state) == "No saved sources."
        tab.assert_not_called()


def test_check_and_sign_in_accept_a_saved_name():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3", "_interactive_signin": True}
        url = "https://example.test/class"
        background_.save_watch("PSE 440", url, state)
        with (
            patch.object(background_, "check_source", return_value={"links": [], "truncated": False}) as check,
            patch.object(background_, "format_source", return_value="Report"),
            patch.object(background_, "sign_in_background") as login,
        ):
            assert background_.run_background("Check PSE 440", state) == "Report"
            background_.run_background("/signin pse 440", state)
        check.assert_called_once_with(url, state)
        login.assert_called_once_with(url, profile=None)


def test_item_status_requires_an_explicit_status_line():
    assert background_.item_status("Report\nStatus: Missing") == "missing"
    assert background_.item_status("Write about missing data") == ""
    assert background_.item_status("Submitted") == "submitted"


def test_due_label_keeps_the_pages_wording():
    assert background_.due_label("Report\nDue Nov 30 at 11:59 PM") == "Due Nov 30 at 11:59 PM"
    assert background_.due_label("This is due when ready") == ""


def test_due_timestamp_requires_a_clear_label_and_time_zone():
    source = {"value": "2026-12-01T23:00:00-06:00", "context": "Due Dec 1"}
    assert background_.due_timestamp([source]) == source["value"]
    assert background_.due_timestamp([{**source, "context": "Opens Dec 1"}]) == ""
    assert background_.due_timestamp([{**source, "value": "2026-12-01"}]) == ""
    assert background_.due_timestamp([source, {**source, "value": "2026-12-02T00:00:00Z"}]) == ""


def test_agenda_uses_rows_with_deadlines_or_status():
    root = "https://example.test"
    reading = {"url": root + "/work", "links": [
        {"label": "Course Home", "url": root + "/", "nearby": "Course Home"},
        {"label": "Report", "url": root + "/report", "nearby": "Report\nDue Dec 2"},
    ]}
    assert background_.agenda_items(reading) == [
        {"label": "Report", "url": root + "/report", "status": "", "due": "Due Dec 2", "timestamp": ""},
    ]


def test_agenda_only_calls_a_past_date_overdue_with_incomplete_status():
    from datetime import datetime

    now = datetime.fromisoformat("2026-12-02T12:00:00+00:00")
    earlier = {"label": "Old", "status": "", "timestamp": "2026-12-01T22:00:00+00:00"}
    future = {"label": "Next", "status": "", "timestamp": "2026-12-03T22:00:00+00:00"}
    groups = background_.agenda_groups(
        [earlier, future, {**earlier, "status": "not submitted"},
         {**earlier, "status": "submitted"}], now=now,
    )
    assert groups["Other visible items"] == [earlier]
    assert groups["Due next"] == [future]
    assert groups["Overdue or missing"][0]["status"] == "not submitted"
    assert groups["Completed"][0]["status"] == "submitted"


def test_agenda_reports_missing_status_and_links():
    reading = {"title": "Course", "url": "https://example.test/work", "truncated": False}
    item = {"label": "Exercise", "url": "https://example.test/item", "status": "",
            "due": "Due Friday", "timestamp": ""}
    report = background_.format_agenda(reading, [item])
    assert "Exercise | Due Friday" in report and item["url"] in report
    assert "no visible completion status" in report
    assert "Overdue or missing" not in report


def test_check_selects_the_agenda_when_the_page_has_work_items():
    root = "https://example.test"
    reading = {"title": "Course", "url": root + "/work", "truncated": False, "links": [
        {"label": "Report", "url": root + "/report", "nearby": "Report\nMissing"},
    ]}
    with patch.object(background_, "check_source", return_value=reading):
        report = background_.run_background(f"/check {reading['url']}", {})
    assert "Overdue or missing" in report and root + "/report" in report


def test_detail_links_stay_inside_the_approved_folder():
    origin = ("https", "example.test", 443)
    prefix = background_.detail_prefix("/classes/440/work/")
    item = "https://example.test/classes/440/work/essay"
    assert background_.detail_link(item + "#result", origin, prefix) == item
    for value in ("https://else.test/classes/440/work/essay", item + "/%2e%2e/else",
                  item + "%2fanother", item + "%252e", "https://example.test/classes/440/workbench/item"):
        assert background_.detail_link(value, origin, prefix) is None
    for value in ("/", "//", "/a/../", "https://example.test/", "/a%2fb/"):
        with unittest.TestCase().assertRaises(ValueError):
            background_.detail_prefix(value)


def test_detail_permission_can_be_set_and_cleared():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        background_.save_watch("Course", "https://example.test/classes/440", state)
        background_.save_details("Course", "/classes/440/work/", state)
        assert background_.get_watch("Course", state)["details"] == "/classes/440/work/"
        background_.save_details("Course", "off", state)
        assert background_.get_watch("Course", state)["details"] == ""


def test_details_command_requires_a_saved_source():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        with unittest.TestCase().assertRaisesRegex(ValueError, "No source"):
            background_.run_background("/details Unknown | /work/", state)
        background_.run_background("/watch Course | https://example.test/work", state)
        assert background_.run_background("/details Course | /work/", state) == "Detail reading enabled for Course."


def test_instructions_excerpts_come_from_labeled_page_text():
    assert background_.instruction_excerpt("Report\nWhat to submit: A PDF\nInclude a chart") == "A PDF Include a chart"
    assert background_.instruction_excerpt("Samples for what to submit") == ""


def test_detail_reads_are_bounded_and_skip_completed_work():
    root = "https://example.test"
    page = Mock()
    items = [
        {"url": f"{root}/work/{i}", "status": "submitted" if i == 0 else "", "timestamp": ""}
        for i in range(7)
    ]

    def navigate(page, link):
        page.url = link

    with (
        patch.object(background_, "open_source", side_effect=navigate) as visit,
        patch.object(background_, "read_source", return_value={"text": "What to submit: One PDF"}),
    ):
        details = background_.read_details(page, background_.source_origin(root), "/work/", items, {})
    assert list(details) == [f"{root}/work/{i}" for i in range(1, 5)]
    assert set(details.values()) == {"One PDF"} and visit.call_count == 4


def test_saved_scope_is_used_only_for_the_named_source():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        url = "https://example.test/work"
        background_.save_watch("Course", url, state)
        background_.save_details("Course", "/work/", state)
        with (
            patch.object(background_, "check_source", return_value={"links": [], "truncated": False}) as check,
            patch.object(background_, "format_source", return_value="Report"),
        ):
            background_.run_background("Check Course", state)
            check.assert_called_once_with(url, state, details="/work/")
            check.reset_mock()
            background_.run_background(f"/check {url}", state)
            check.assert_called_once_with(url, state)


def test_report_shows_instruction_excerpts_and_unavailable_details():
    root = "https://example.test"
    reading = {"title": "Course", "url": root + "/work", "truncated": False,
               "details": {root + "/work/1": "Upload one PDF", root + "/work/2": None}}
    items = [{"label": str(i), "url": root + f"/work/{i}", "due": "", "status": "missing", "timestamp": ""}
             for i in (1, 2)]
    report = background_.format_agenda(reading, items)
    assert "From the instructions: Upload one PDF" in report
    assert "The detail page could not be read." in report


def test_a_recreated_watch_does_not_share_the_old_registration():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        url = "https://example.test/work"
        first = background_.save_watch("Course", url, state)
        background_.forget_watch("Course", state)
        second = background_.save_watch("Course", url, state)
        assert first["id"] != second["id"]


def test_last_report_rejects_older_runs_and_recreated_sources():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        url = "https://example.test/work"
        watch = background_.save_watch("Course", url, state)
        background_.save_report(watch, state, "Latest report", 200)
        background_.save_report(watch, state, "Old report", 100)
        assert background_.get_watch("Course", state)["report"] == "Latest report"
        background_.forget_watch("Course", state)
        background_.save_watch("Course", url, state)
        background_.save_report(watch, state, "Old source", 300)
        assert "report" not in background_.get_watch("Course", state)


def test_last_report_can_be_read_without_opening_chrome():
    with TemporaryDirectory() as folder, patch.object(background_, "background_tab") as tab:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        watch = background_.save_watch("Course", "https://example.test/", state)
        assert "does not have" in background_.run_background("/last Course", state)
        background_.save_report(watch, state, "Report text", 1800000000)
        report = background_.run_background("/last Course", state)
        assert report.startswith("Saved report from") and report.endswith("\n\nReport text")
        tab.assert_not_called()


def test_a_failed_read_keeps_the_last_good_report():
    with TemporaryDirectory() as folder:
        path = Path(folder) / "watches.sqlite3"
        state = {"_background_db": path}
        background_.save_watch("Course", "https://example.test/", state)
        reading = {"title": "Course", "url": "https://example.test/", "truncated": False,
                   "links": [], "text": "Private report text"}
        with patch.object(background_, "check_source", side_effect=[reading, RuntimeError("Signed out")]):
            assert "Private report text" in background_.run_background("Check Course", state)
            with unittest.TestCase().assertRaisesRegex(RuntimeError, "Signed out"):
                background_.run_background("Check Course", state)
        assert "Private report text" in background_.run_background("/last Course", state)
        assert b"Private report text" not in path.read_bytes()


def test_agenda_changes_track_visible_updates_without_inferring_removals():
    a = {"label": "A", "url": "https://example.test/a", "status": "missing"}
    b = {"label": "B", "url": "https://example.test/b", "status": None}
    c = {"label": "C", "url": "https://example.test/c", "status": None}
    updated = {**a, "status": "submitted"}
    assert background_.agenda_changes([a, b], [updated, c]) == ([c], [updated])


def test_partial_reads_do_not_replace_work_evidence():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        watch = background_.save_watch("Course", "https://example.test/", state)
        original = {"label": "Report", "url": "https://example.test/essay", "status": "missing"}
        revised = {**original, "status": "submitted"}
        background_.save_report(watch, state, "First", 10, [original])
        background_.save_report(watch, state, "Partial", 20, [revised], truncated=True)
        assert background_.get_watch("Course", state)["items"] == [original]
        background_.save_report(watch, state, "Full", 30, [revised])
        assert background_.get_watch("Course", state)["changes"]["updated"] == [revised]


def test_change_report_includes_updated_status_and_source_links():
    item = {"label": "Essay", "url": "https://example.test/essay", "due": "Due Friday", "status": "submitted"}
    report = background_.format_changes({"changes": {"added": [], "updated": [item]}})
    assert "Updated items" in report and "Essay | Due Friday | submitted" in report
    assert item["url"] in report


def test_weekly_time_uses_the_next_local_occurrence():
    from datetime import datetime

    day, minute = background_.schedule_time(" mon 09:00 ")
    monday = datetime(2026, 11, 30, 9, 0).timestamp()
    assert background_.next_weekly(day, minute, monday - 1) == monday
    assert datetime.fromtimestamp(background_.next_weekly(day, minute, monday)) == datetime(2026, 12, 7, 9, 0)
    for text in ("Tue 25:00", "Mon 9AM", "Tomorrow 09:00"):
        with unittest.TestCase().assertRaises(ValueError):
            background_.schedule_time(text)


def test_weekly_schedule_can_be_removed_without_forgetting_the_source():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        watch = background_.save_watch("Course", "https://example.test/", state)
        scheduled = background_.save_weekly("Course", "Mon 09:00", state, now=1800000000)
        assert scheduled["schedule"]["next"] > 1800000000
        background_.stop_weekly("Course", state)
        assert background_.get_watch("Course", state) == watch


def test_weekly_commands_register_list_and_cancel_the_schedule():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        background_.save_watch("Course", "https://example.test/", state)
        assert "Weekly check saved" in background_.run_background("/weekly Course | Mon 09:00", state)
        assert "Course: Mon" in background_.run_background("/schedule", state)
        background_.run_background("/unschedule Course", state)
        assert background_.run_background("/schedule", state) == "No weekly checks saved."


def test_due_check_can_only_be_claimed_once():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        background_.save_watch("Course", "https://example.test/", state)
        watch = background_.save_weekly("Course", "Mon 09:00", state, now=1800000000)
        due = watch["schedule"]["next"]
        assert background_.claim_weekly(watch, state, due - 1) is None
        claimed = background_.claim_weekly(watch, state, due)
        assert claimed["schedule"]["next"] > due
        assert background_.claim_weekly(watch, state, due) is None


def test_run_due_executes_the_claimed_source_without_opening_other_sites():
    with TemporaryDirectory() as folder:
        state = {"_background_db": Path(folder) / "watches.sqlite3"}
        url = "https://example.test/private"
        background_.save_watch("Course", url, state)
        watch = background_.save_weekly("Course", "Mon 09:00", state, now=1800000000)
        due = watch["schedule"]["next"]
        with patch.object(background_, "report_source", return_value="Done") as check:
            assert background_.run_due(state, now=due) == "Done"
            assert background_.run_due(state, now=due) == "No weekly check is due."
        assert check.call_count == 1 and check.call_args.args[0] == url


def test_terminal_can_run_one_scheduled_check_and_exit():
    import sys
    import cli_

    with (
        patch.object(sys, "argv", ["cli_.py", "background", "/run-due"]),
        patch("builtins.input") as prompt,
        patch("builtins.print"),
        patch.object(cli_, "run_background", return_value="Done") as run,
    ):
        assert cli_.main() == 0
    run.assert_called_once_with("/run-due", {})
    prompt.assert_not_called()


def test_browser_read_rules_close_websockets():
    page = Mock()
    socket = Mock()
    background_.install_read_rules(page, ("https", "example.test", 443))
    pattern, close_socket = page.context.route_web_socket.call_args.args
    assert pattern == "**/*"
    close_socket(socket)
    socket.close.assert_called_once_with()


def test_task_table_cells_keep_dates_and_status_separate():
    row = "Report\tDeadline: Dec 1\tStatus: Not submitted"
    assert background_.item_status(row) == "not submitted"
    assert background_.due_label(row) == "Deadline: Dec 1"


def test_instructions_stop_at_an_unrelated_heading():
    text = "Instructions: Upload a PDF\nInclude a chart\nDue: Monday\nNo more edits"
    assert background_.instruction_excerpt(text) == "Upload a PDF Include a chart"


def test_browser_failures_return_a_short_message():
    with patch.object(background_, "background_tab", side_effect=background_.Error("private path")):
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "background browser") as error:
            background_.check_source("https://example.test/tasks", {})
    assert "private path" not in str(error.exception)


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(unittest.FunctionTestCase(test) for test in (
        test_report_uses_visible_line_breaks,
        test_watch_names_are_short_normalized_labels,
        test_watch_storage_keeps_urls_private_and_refuses_replacement,
        test_watch_lookup_and_listing_use_saved_display_names,
        test_forgetting_one_watch_leaves_other_sources,
        test_watch_commands_manage_sources_without_opening_a_browser,
        test_check_and_sign_in_accept_a_saved_name,
        test_item_status_requires_an_explicit_status_line,
        test_due_label_keeps_the_pages_wording,
        test_due_timestamp_requires_a_clear_label_and_time_zone,
        test_agenda_uses_rows_with_deadlines_or_status,
        test_agenda_only_calls_a_past_date_overdue_with_incomplete_status,
        test_agenda_reports_missing_status_and_links,
        test_check_selects_the_agenda_when_the_page_has_work_items,
        test_detail_links_stay_inside_the_approved_folder,
        test_detail_permission_can_be_set_and_cleared,
        test_details_command_requires_a_saved_source,
        test_instructions_excerpts_come_from_labeled_page_text,
        test_detail_reads_are_bounded_and_skip_completed_work,
        test_saved_scope_is_used_only_for_the_named_source,
        test_report_shows_instruction_excerpts_and_unavailable_details,
        test_a_recreated_watch_does_not_share_the_old_registration,
        test_last_report_rejects_older_runs_and_recreated_sources,
        test_last_report_can_be_read_without_opening_chrome,
        test_a_failed_read_keeps_the_last_good_report,
        test_agenda_changes_track_visible_updates_without_inferring_removals,
        test_partial_reads_do_not_replace_work_evidence,
        test_change_report_includes_updated_status_and_source_links,
        test_weekly_time_uses_the_next_local_occurrence,
        test_weekly_schedule_can_be_removed_without_forgetting_the_source,
        test_weekly_commands_register_list_and_cancel_the_schedule,
        test_due_check_can_only_be_claimed_once,
        test_run_due_executes_the_claimed_source_without_opening_other_sites,
        test_terminal_can_run_one_scheduled_check_and_exit,
        test_browser_read_rules_close_websockets,
        test_task_table_cells_keep_dates_and_status_separate,
        test_instructions_stop_at_an_unrelated_heading,
        test_browser_failures_return_a_short_message,
        test_source_origin_uses_the_real_host_and_port,
        test_open_source_refuses_an_external_sign_in_redirect,
        test_manual_sign_in_uses_the_background_profile_visibly,
        test_open_source_refuses_a_sign_in_form_on_the_same_site,
        test_link_filter_keeps_same_origin_and_drops_fragments,
        test_read_rules_allow_same_site_pages_but_block_writes,
        test_source_read_filters_duplicate_and_foreign_links,
        test_a_cancelled_check_never_opens_chrome,
        test_plain_report_includes_its_source_and_discloses_limits,
        test_background_command_passes_the_exact_page_to_the_reader,
        test_terminal_background_commands_do_not_use_the_foreground_agent,
    ))

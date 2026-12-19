"""Compare browser decisions on local pages. No account or model API is used."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import patch

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chexsa_engine.browser import agent_
from chexsa_engine.browser import browser_
from chexsa_engine.browser import llm_

FIXTURE = Path(__file__).parent / "fixtures" / "browser_workflows_.html"
CASES = {
    "profile": {
        "fields": {
            "Name": "Sam Example",
            "Email": "sam@example.test",
            "Notes": "A short note",
        },
        "button": "Save",
        "region": 'form "Profile"',
        "evidence": "Profile saved",
        "saved": {
            "name": "Sam Example",
            "email": "sam@example.test",
            "notes": "A short note",
        },
    },
    "filters": {
        "fields": {"Search": "research", "Location": "Boston"},
        "button": "Apply filters",
        "region": 'form "Filters"',
        "evidence": "Matching records ready",
        "saved": {"search": "research", "location": "Boston"},
    },
}

# A longer supplied value checks whether completed text is unnecessarily resent.
CASES["long_note"] = {
    **CASES["profile"],
    "fields": {
        **CASES["profile"]["fields"],
        "Notes": "Community projects help people share knowledge and support each other. "
        * 10,
    },
    "saved": {
        **CASES["profile"]["saved"],
        "notes": "Community projects help people share knowledge and support each other. "
        * 10,
    },
}


def choose_actions(view, case):
    """Read fixture IDs from the actual model view, including duplicate-button context."""
    lines = (
        view["elements"] + "\n" + view.get("search", {}).get("elements", "")
    ).splitlines()
    actions = []
    for name, text in case["fields"].items():
        line = next(
            line
            for line in lines
            if f'textbox "{name}"' in line and case["region"] in line
        )
        actions.append(
            {
                "action": "type",
                "backend_node_id": int(re.match(r"\[(\d+)\]", line)[1]),
                "text": text,
            }
        )
    line = next(
        line
        for line in lines
        if f'button "{case["button"]}"' in line and case["region"] in line
    )
    actions.append(
        {"action": "click", "backend_node_id": int(re.match(r"\[(\d+)\]", line)[1])}
    )
    return actions


def run_case(
    page, runtime, name, grouped=False, tokenizer=None, delay=0, *,
    redraw=False, replan=False, proof=False, extra_nodes=0,
):
    """Run one fixture through the real prompt and executor with scripted model answers."""
    case = CASES[name]
    # The same URL keeps path lengths from biasing the old-versus-new token counts.
    page.goto("about:blank")
    page.set_content(FIXTURE.read_text(encoding="utf-8"))
    page.evaluate("delay => window.delay = delay", delay)
    if extra_nodes:
        page.evaluate("""count => {
            const aside = document.createElement('aside');
            aside.innerHTML = Array.from({length: count}, (_, i) =>
                '<p>Queue entry ' + i + ' pending review <button>Open entry ' + i + '</button></p>'
            ).join('');
            document.body.append(aside);
        }""", extra_nodes)
    if redraw:
        first, following = list(case["saved"])[:2]
        page.evaluate("""([first, following]) => {
            document.getElementById(first).addEventListener('input', () => {
                const field = document.getElementById(following);
                field.replaceWith(field.cloneNode(true));
            }, {once: true});
        }""", [first, following])
    page.evaluate("window.fieldWrites = 0; document.addEventListener('input', () => window.fieldWrites++)")
    payloads, replies = [], []
    planned = []
    request = f'Fill {case["fields"]} in {name}, then click {case["button"]}.'

    def choose(**kwargs):
        """Capture the complete text sent to the model, then choose a fixture action."""
        payloads.append(kwargs["messages"])
        payload = json.loads(kwargs["messages"][-1]["content"])
        if not planned:
            planned.extend(choose_actions(payload["page"], case))
        if grouped and not replies:
            action = {"action": "batch", "actions": planned}
            if proof:
                action["verify"] = {"text": case["evidence"], "timeout": 2, "finish": True}
        elif grouped and redraw and not page.evaluate("window.submissions"):
            completed = payload["previous_actions"][-1]["result"]["completed"]
            assert completed == 1
            action = {"action": "batch", "actions": choose_actions(payload["page"], case)[completed:]}
        elif grouped and delay and len(replies) == 1:
            action = {"action": "wait_for", "text": case["evidence"], "timeout": 2}
        elif not grouped and len(replies) < len(planned):
            action = planned[len(replies)]
        else:
            assert case["evidence"] in page.locator("#status").inner_text()
            action = {"action": "reply", "text": "Fixture verified"}
        replies.append(action)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content=json.dumps(action)))
            ]
        )

    environment = {
        "LLM_API_KEY": "fixture",
        "LLM_BASE_URL": "https://example.invalid/v1",
        "LLM_MODEL": "fixture",
    }
    browser_state = {"playwright": runtime, "page": page}
    baseline = patch.object(browser_, "_field_signature", return_value=None) if replan else nullcontext()
    started = perf_counter()
    with (
        baseline,
        patch.dict(os.environ, environment, clear=True),
        patch.object(llm_, "_client", None),
        patch.object(llm_, "OpenAI") as client,
    ):
        client.return_value.chat.completions.create.side_effect = choose
        result = agent_.run_agent(request, browser_state)
    elapsed = perf_counter() - started
    assert browser_state["last_metrics"]["model_calls"] == len(replies)
    if proof:
        assert result.startswith("Completed.") and case["evidence"] in result, result
        assert browser_state["last_metrics"]["outcome"] == "verified"
        assert len(replies) == 1
    else:
        assert result == "Fixture verified"
        assert len(replies) == (
            3 if grouped and (delay or (redraw and replan)) else 2 if grouped else len(planned) + 1
        )
    assert page.evaluate("window.saved") == case["saved"]
    assert page.evaluate("window.submissions") == 1
    assert page.evaluate("window.wrongClicks") == 0
    field_writes = page.evaluate("window.fieldWrites")
    assert field_writes == len(case["fields"])
    metrics = {
        "case": name,
        "redraw": redraw,
        "replan": replan,
        "field_writes": field_writes,
        "verified": True,
        "mode": "verified_batch" if proof else "grouped" if grouped else "single",
        "model_calls": len(replies),
        "input_characters": sum(
            len(message["content"]) for messages in payloads for message in messages
        ),
        "local_seconds": round(elapsed, 4),
    }
    if tokenizer is not None:
        metrics["input_text_tokens"] = sum(
            len(tokenizer.encode(message["content"]).ids)
            for messages in payloads
            for message in messages
        )
        metrics["output_text_tokens"] = sum(
            len(tokenizer.encode(json.dumps(action)).ids) for action in replies
        )
    return metrics


def run_observation_case(page, runtime, extra_nodes, full_polling):
    """Compare two ways to observe the same delayed, verified browser workflow."""
    read_page = browser_.read_page
    poll_page = browser_._poll_page
    reads = 0

    def count_read(tab):
        nonlocal reads
        reads += 1
        return read_page(tab)

    def poll(*args, probe=None):
        # The baseline refreshes the full tree every time it polls.
        return poll_page(*args, probe=None if full_polling else probe)

    with (
        patch.object(browser_, "read_page", side_effect=count_read),
        patch.object(agent_, "read_page", side_effect=count_read),
        patch.object(browser_, "_poll_page", side_effect=poll),
    ):
        result = run_case(page, runtime, "filters", grouped=True, delay=650, proof=True, extra_nodes=extra_nodes)
    return {
        "page": "large" if extra_nodes else "small",
        "polling": "full" if full_polling else "light",
        "full_reads": reads,
        **result,
    }


def check_form_on_an_unfamiliar_layout(page, runtime):
    """Work through native choices, an attachment, and duplicate submit buttons."""
    url = "https://chexsa-form.test/application"
    html = """
    <main><button onclick="window.wrong += 1">Save</button>
    <form aria-label="Application" id="form">
      <label>Experience<select id="experience"><option>Choose</option><option>Experienced</option></select></label>
      <label><input id="reviewed" type="checkbox"> Reviewed</label>
      <label>Supporting file<input id="file" type="file"></label>
      <label>Applicant<input id="applicant"></label>
      <button>Save</button>
    </form><p id="status"></p></main>
    <script>
      window.wrong = 0;
      window.saved = [];
      document.querySelector('#form').addEventListener('submit', event => {
        event.preventDefault();
        saved.push([document.querySelector('#applicant').value,
                    document.querySelector('#experience').value,
                    document.querySelector('#reviewed').checked,
                    document.querySelector('#file').files[0].name]);
        document.querySelector('#status').textContent = 'Application saved';
      });
    </script>
    """
    page.route(url, lambda route: route.fulfill(body=html, content_type="text/html"))
    try:
        page.goto(url)
        with TemporaryDirectory(prefix="chexsa-form-file-") as folder:
            file = Path(folder).resolve() / "sample.txt"
            file.write_text("Disposable fixture", encoding="utf-8")
            request = f'Fill the application at {url} and attach "{file}".'
            calls = []

            def choose(**kwargs):
                payload = json.loads(kwargs["messages"][-1]["content"])
                lines = payload["page"]["elements"].splitlines()

                def target(role, label, context=""):
                    choices = [
                        int(line.split("]")[0][1:]) for line in lines
                        if f'] {role} "{label}"' in line and context in line
                    ]
                    assert len(choices) == 1
                    return choices[0]

                step = len(calls)
                calls.append(step)
                if step == 0:
                    action = {"action": "select_option", "backend_node_id": target("combobox", "Experience"),
                              "label": "Experienced"}
                elif step == 1:
                    action = {"action": "set_checked", "backend_node_id": target("checkbox", "Reviewed"),
                              "checked": True}
                elif step == 2:
                    action = {"action": "upload_file", "backend_node_id": target("button", "Supporting file"),
                              "path": str(file)}
                elif step == 3:
                    action = {"action": "batch", "actions": [
                        {"action": "type", "backend_node_id": target("textbox", "Applicant"), "text": "Example Applicant"},
                        {"action": "click", "backend_node_id": target("button", "Save", 'form "Application"')},
                    ]}
                else:
                    assert page.locator("#status").inner_text() == "Application saved"
                    action = {"action": "reply", "text": "Verified"}
                return SimpleNamespace(choices=[SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps(action))
                )])

            client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=choose)))
            with patch.object(llm_, "model_client", return_value=(client, "fixture")):
                assert agent_.run_agent(request, {"playwright": runtime, "page": page}) == "Verified"
            assert len(calls) == 5
            assert page.evaluate("window.wrong") == 0
            assert page.evaluate("window.saved") == [["Example Applicant", "Experienced", True, "sample.txt"]]
    finally:
        page.unroute(url)
        page.goto("about:blank")


def check_export_from_another_tab(page, runtime):
    """Choose a listed tab, then save its text directly without another reply."""
    other = page.context.new_page()
    try:
        page.set_content("<main>Original tab</main>")
        other.set_content("<main>Fixture document text</main>")
        choices = iter(("list_tabs", "switch_tab", "capture_page_text", "save_capture"))

        def choose(**kwargs):
            payload = json.loads(kwargs["messages"][-1]["content"])
            action = {"action": next(choices)}
            if action["action"] == "switch_tab":
                tabs = payload["previous_actions"][-1]["result"]["tabs"]
                # This disposable profile has more than one blank page. Use the exact
                # slot that the fixture opened last rather than relying on a label.
                action["tab"] = tabs[-1]["tab"]
            if action["action"] == "save_capture":
                action.update(capture=1, path="excerpt.txt", finish=True)
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(action))
            )])

        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=choose)))
        with (
            TemporaryDirectory(prefix="chexsa-export-") as folder,
            patch("chexsa_engine.files_.OUTPUT_DIR", Path(folder)),
            patch.object(llm_, "model_client", return_value=(client, "fixture")),
        ):
            state = {"playwright": runtime, "page": page}
            answer = agent_.run_agent("Export the other tab to excerpt.txt", state)
            assert "Created and verified file" in answer
            assert state["page"] is other and state["last_metrics"]["model_calls"] == 4
            assert (Path(folder) / "excerpt.txt").read_text(encoding="utf-8") == "Fixture document text"
    finally:
        other.close()


def check_renamed_node(page):
    """A still-attached button whose meaning changed must not receive the old click."""
    page.set_content('<button onclick="window.wrong = true">Preview</button>')
    view = browser_.read_page(page)
    target = next(iter(view["controls"]))
    page.locator("button").evaluate("node => node.innerText = 'Submit'")
    try:
        browser_.click_node(page, target)
    except RuntimeError as error:
        assert "label changed" in str(error)
    else:
        raise AssertionError("A renamed button received the old click.")
    assert page.evaluate("window.wrong") is None
    page.set_content('<label id="label">Notes<input value="old"></label>')
    view = browser_.read_page(page)
    target = next(iter(view["controls"]))
    page.locator("#label").evaluate("label => label.firstChild.textContent = 'Different field'")
    try:
        browser_.type_node(page, target, "new")
    except RuntimeError as error:
        assert "label changed" in str(error)
    else:
        raise AssertionError("A renamed field received the old write.")
    assert page.locator("input").input_value() == "old"


def check_selection(page):
    """Read selected text without copying the rest of the page or using the clipboard."""
    page.set_content("<p id='selected'>Chosen text</p><p>Other text</p>")
    page.evaluate("""() => {
        const range = document.createRange();
        range.selectNodeContents(document.querySelector('#selected'));
        window.getSelection().removeAllRanges();
        window.getSelection().addRange(range);
    }""")
    assert browser_.selected_page_text(page) == "Chosen text"
    page.set_content('<input type="password" value="private fixture">')
    page.locator("input").evaluate("node => {node.focus(); node.select();}")
    assert browser_.selected_page_text(page) == ""


def check_file_attachment(page):
    """Attach only a disposable file and verify the page holds it."""
    with TemporaryDirectory(prefix="chexsa-attach-") as folder:
        file = Path(folder) / "example.txt"
        file.write_text("fixture content", encoding="utf-8")
        page.set_content('<input type="file" aria-label="Document">')
        reading = browser_.read_page(page)
        node = next(iter(reading["controls"]))
        result = browser_.upload_file(page, node, file)
        assert result == {"filename": "example.txt", "attached": True}
        assert page.locator("input").evaluate("node => node.files[0].name") == "example.txt"


def check_options(page):
    """Read visible native labels and selection using Chrome rather than pixels."""
    page.set_content("""<label>Choice
        <select><option>A</option><option disabled>B</option><option selected>C</option></select>
    </label>""")
    reading = browser_.read_page(page)
    target = next(
        node for node, control in reading["controls"].items() if control["role"] == "combobox"
    )
    result = browser_.read_options(page, target)
    assert [(row["label"], row["selected"], row["disabled"]) for row in result["options"]] == [
        ("A", False, False), ("B", False, True), ("C", True, False)
    ]
    browser_.select_option(page, target, "A")
    assert page.locator("select").input_value() == "A"
    browser_.read_page(page)
    try:
        browser_.select_option(page, target, "B")
    except RuntimeError as error:
        assert "disabled" in str(error)
    else:
        raise AssertionError("A disabled option was selected.")
    assert page.locator("select").input_value() == "A"
    browser_.read_page(page)
    page.locator("select").evaluate("node => node.setAttribute('aria-label', 'Changed')")
    try:
        browser_.select_option(page, target, "C")
    except RuntimeError as error:
        assert "label changed" in str(error)
    else:
        raise AssertionError("A renamed dropdown received the old selection.")
    assert page.locator("select").input_value() == "A"


def check_checkbox(page):
    """Read and verify a real checkbox, skipping a second input when it is set."""
    page.set_content('<label><input type="checkbox"> Visible</label>')
    page.evaluate("""() => {
        window.changes = 0;
        document.querySelector('input').addEventListener('change', () => changes++);
    }""")
    first = browser_.read_page(page)
    node = next(iter(first["controls"]))
    checked = browser_.set_checked(page, first, node, True)
    browser_.set_checked(page, checked, node, True)
    assert page.locator('input').is_checked()
    assert page.evaluate("window.changes") == 1
    page.set_content('<label><input type="checkbox"> A</label><label><input type="checkbox"> B</label>')
    reading = browser_.read_page(page)
    actions = [
        {"action": "set_checked", "backend_node_id": target, "checked": True}
        for target in reading["controls"]
    ]
    result = browser_.run_action_group(page, actions, reading)
    assert result["completed"] == actions and not result["error"]
    assert page.locator("input:checked").count() == 2


def check_scroll(page):
    """Scroll a disposable page without coordinates and detect the end."""
    page.set_content('<main style="height: 2400px">Example</main>')
    assert browser_.scroll_page(page, "down") is True
    assert page.evaluate("window.scrollY") > 0
    while browser_.scroll_page(page, "down"):
        pass
    assert browser_.scroll_page(page, "up") is True

    page.set_content("""<section id="panel" style="height:100px;overflow:auto">
        <button>Anchor</button><div style="height:1000px">End</div></section>""")
    reading = browser_.read_page(page)
    target = next(iter(reading["controls"]))
    assert browser_.scroll_region(page, target, "down") is True
    assert page.locator("#panel").evaluate("node => node.scrollTop") > 0
    page.set_content("<button>First</button><button>Second</button>")
    page.get_by_role("button", name="First").focus()
    browser_.press_navigation_key(page, "Tab")
    assert page.evaluate("document.activeElement.innerText") == "Second"


def check_action_groups(page):
    """Exercise real node guards when a page changes between grouped actions."""
    case = CASES["profile"]
    for mode in (
        "normal",
        "reorder",
        "replace",
        "rename",
        "disable",
        "value",
        "dialog",
        "navigate",
        "reparent",
    ):
        page.goto(FIXTURE.resolve().as_uri())
        page.evaluate("mode => window.fixtureMode = mode", mode)
        if mode == "reparent":
            # Same names do not mean the same parent; moving a field must stop the group.
            page.evaluate(
                "document.body.insertAdjacentHTML('beforeend', '<form id=otherProfile aria-label=Profile></form>')"
            )
        before = browser_.read_page(page)
        actions = choose_actions(before, case)
        result = browser_.run_action_group(page, actions, before)
        if mode in ("normal", "reorder", "replace"):
            assert len(result["completed"]) == 4, result
            assert result["remaining"] == 0 and not result["error"]
            assert page.evaluate("window.submissions") == 1
            assert page.evaluate("window.saved") == case["saved"]
            if mode == "replace":
                assert result["rebound"] == 1
                assert result["completed"][1]["backend_node_id"] != actions[1]["backend_node_id"]
        elif mode == "navigate":
            # Navigation may interrupt the first field's readback. Never call it verified.
            assert len(result["completed"]) <= 1, result
            assert result["remaining"] >= 3 and result["stopped"]
        else:
            assert len(result["completed"]) == 1, result
            assert result["remaining"] == 3 and result["stopped"]
            if mode != "navigate":
                assert page.evaluate("window.submissions") == 0
        if mode != "navigate":
            assert page.evaluate("window.wrongClicks") == 0

    page.goto(FIXTURE.resolve().as_uri())
    before = browser_.read_page(page)
    actions = choose_actions(before, case)
    browser_.read_page(page)
    try:
        browser_.run_action_group(page, actions, before)
        raise AssertionError("An old observation was accepted")
    except RuntimeError as error:
        assert "old" in str(error)
    assert page.locator("#name").input_value() == ""

    # A replacement after observation must be rejected before even the first field changes.
    before = browser_.read_page(page)
    actions = choose_actions(before, case)
    page.evaluate(
        "const target = document.querySelector('#email'); target.replaceWith(target.cloneNode(true));"
    )
    result = browser_.run_action_group(page, actions, before)
    assert not result["completed"] and result["stopped"]
    assert page.locator("#name").input_value() == ""

    page.goto(FIXTURE.resolve().as_uri())
    page.evaluate("document.querySelector('#email').readOnly = true")
    before = browser_.read_page(page)
    result = browser_.run_action_group(page, choose_actions(before, case), before)
    assert not result["completed"] and result["stopped"]
    assert page.locator("#name").input_value() == ""

    page.goto(FIXTURE.resolve().as_uri())
    before = browser_.read_page(page)

    def cancel_after_first_field():
        """Simulate Stop between grouped actions, after one field was filled."""
        if page.locator("#name").input_value():
            raise InterruptedError("Fixture cancelled after first field")

    try:
        browser_.run_action_group(
            page, choose_actions(before, case), before, cancel_after_first_field
        )
        raise AssertionError("Mid-group cancellation was ignored")
    except InterruptedError:
        pass
    assert (
        page.locator("#email").input_value() == ""
        and page.evaluate("window.submissions") == 0
    )

    # The same typing tool also supports message editors built with contenteditable.
    page.goto(FIXTURE.resolve().as_uri())
    page.evaluate("""() => {
        const editor = document.createElement('div');
        editor.id = 'notes'; editor.contentEditable = 'true';
        editor.setAttribute('role', 'textbox'); editor.setAttribute('aria-label', 'Notes');
        document.querySelector('#notes').replaceWith(editor);
    }""")
    before = browser_.read_page(page)
    actions = choose_actions(before, case)[:-1]
    result = browser_.run_action_group(page, actions, before)
    assert len(result["completed"]) == 3 and not result["stopped"], result
    assert page.locator("#notes").inner_text() == case["fields"]["Notes"]

    page.goto(FIXTURE.resolve().as_uri())
    before = browser_.read_page(page)
    with patch.object(
        browser_, "click_node", side_effect=RuntimeError("uncertain click")
    ) as click:
        result = browser_.run_action_group(page, choose_actions(before, case), before)
        assert result["error"] == "uncertain click"
        assert len(result["completed"]) == 3 and result["remaining"] == 1
        assert click.call_count == 1 and page.evaluate("window.submissions") == 0
    print(
        "PASS: duplicate buttons, reordered/replaced/changed nodes, navigation, modal, stale reading, uncertain action."
    )


def check_redraw_guards(page):
    """Require a new model decision when the redraw changes meaningful details."""
    scripts = {
        "different id": "next.id = 'other-email'",
        "different field name": "next.name = 'billing'",
        "different value": "next.value = 'external@example.test'",
        "duplicate id": "const copy = next.cloneNode(); copy.hidden = true; next.after(copy)",
        "new instructions": "document.querySelector('#status').textContent = 'Choose a new account'",
        "another target also replaced": "const notes = document.querySelector('#notes'); notes.replaceWith(notes.cloneNode(true))",
        "new submit button": "const save = document.querySelector('#profile button'); save.replaceWith(save.cloneNode(true))",
    }
    for label, script in scripts.items():
        page.goto(FIXTURE.resolve().as_uri())
        page.evaluate("""script => {
            document.querySelector('#name').addEventListener('input', () => {
                const old = document.querySelector('#email');
                const next = old.cloneNode(true);
                old.replaceWith(next);
                Function('next', script)(next);
            }, {once: true});
        }""", script)
        before = browser_.read_page(page)
        actions = choose_actions(before, CASES["profile"])
        result = browser_.run_action_group(page, actions, before)
        assert len(result["completed"]) == 1 and result["stopped"] and not result["rebound"], label
        assert page.evaluate("window.submissions") == 0, label
        assert page.evaluate("window.wrongClicks") == 0, label
    print("PASS: changed, ambiguous, and wider redraws require a fresh decision.")


def check_redraw_limits(page):
    """Check focus-time changes, cancellation, and the one-redraw limit."""
    for scenario in ("focus", "cancel", "twice"):
        page.goto(FIXTURE.resolve().as_uri())
        page.evaluate("""scenario => {
            window.fixtureMode = 'replace';
            document.querySelector('#name').addEventListener('input', () => {
                const email = document.querySelector('#email');
                if (scenario === 'focus')
                    email.addEventListener('focus', () => { email.name = 'billing'; }, {once: true});
                if (scenario === 'twice')
                    email.addEventListener('input', () => {
                        const notes = document.querySelector('#notes');
                        notes.replaceWith(notes.cloneNode(true));
                    }, {once: true});
            }, {once: true});
        }""", scenario)
        before = browser_.read_page(page)
        actions = choose_actions(before, CASES["profile"])

        def stop_after_write():
            if scenario == "cancel" and page.locator("#name").input_value():
                raise InterruptedError("Stopped before recovery")

        if scenario == "cancel":
            try:
                browser_.run_action_group(page, actions, before, stop_after_write)
            except InterruptedError:
                pass
            else:
                raise AssertionError("Cancelled group continued")
        else:
            result = browser_.run_action_group(page, actions, before)
            assert result["rebound"] == 1 and result["stopped"], result
            assert len(result["completed"]) == (1 if scenario == "focus" else 2), result
        assert page.locator("#notes").input_value() == ""
        assert page.locator("#email").input_value() == (CASES["profile"]["fields"]["Email"] if scenario == "twice" else "")
        assert page.evaluate("window.submissions") == 0
    print("PASS: focus changes and cancellation stop local recovery; a second redraw replans.")


def check_group_progress(page):
    """Keep completed work on Stop and remember input whose result is unknown."""
    from copy import deepcopy

    page.goto(FIXTURE.resolve().as_uri())
    before = browser_.read_page(page)
    actions = choose_actions(before, CASES["profile"])
    progress = []

    def remember(result):
        """Save only action progress; Playwright objects remain on this thread."""
        progress.append(
            deepcopy(
                {key: result[key] for key in ("completed", "remaining", "attempting")}
            )
        )

    def stop_after_first():
        """Simulate cancellation after the first field has been verified."""
        if progress and len(progress[-1]["completed"]) == 1:
            raise InterruptedError("Fixture Stop")

    try:
        browser_.run_action_group(page, actions, before, stop_after_first, remember)
        raise AssertionError("Cancellation was ignored")
    except InterruptedError:
        pass
    assert progress[-1]["completed"] == actions[:1]
    assert progress[-1]["remaining"] == 3
    assert progress[-1]["attempting"] is None
    assert any(item["attempting"] == actions[0] for item in progress)
    assert page.evaluate("window.submissions") == 0

    before = browser_.read_page(page)
    progress.clear()
    with patch.object(
        browser_, "click_node", side_effect=RuntimeError("Uncertain click")
    ):
        result = browser_.run_action_group(
            page, [actions[-1]], before, on_progress=remember
        )
    assert result["error"] and progress[-1]["attempting"] == actions[-1]
    assert progress[-1]["completed"] == []
    print("PASS: interrupted groups retain completed work and uncertain input intent.")


def check_unchanged_fields(page):
    """An already-correct field needs no input event, even in a repeated plan."""
    page.goto(FIXTURE.resolve().as_uri())
    for name, text in CASES["profile"]["fields"].items():
        page.get_by_role("textbox", name=name, exact=True).fill(text)
    before = browser_.read_page(page)
    actions = choose_actions(before, CASES["profile"])
    page.evaluate(
        "window.fieldWrites = 0; document.addEventListener('input', () => window.fieldWrites++);"
    )
    result = browser_.run_action_group(page, actions, before)
    assert page.evaluate("window.fieldWrites") == 0
    assert result["remaining"] == 0 and not result["error"]
    assert page.evaluate("window.saved") == CASES["profile"]["saved"]
    assert page.evaluate("window.submissions") == 1
    assert page.evaluate("window.wrongClicks") == 0
    print(
        "PASS: exact current fields already holding requested text are not rewritten."
    )


def check_masked_value(page):
    """Read real password text locally; an accessibility mask is not its value."""
    page.goto("about:blank")
    page.set_content(
        '<label>Secret <input type="password" value="fixture-secret"></label>'
    )
    before = browser_.read_page(page)
    node = next(iter(before["controls"]))
    browser_.type_node(page, node, "••••")
    assert page.locator("input").input_value() == "••••"
    before = browser_.read_page(page)
    page.evaluate(
        "window.fieldWrites = 0; document.addEventListener('input', () => window.fieldWrites++);"
    )
    browser_.type_node(page, node, "••••")
    assert page.evaluate("window.fieldWrites") == 0
    print("PASS: masked accessibility text is never used to skip a real field write.")


def check_batch_confirmation_guards(page):
    """A stale, partial, or out-of-scope confirmation cannot finish a batch."""
    case = CASES["filters"]
    condition = {"text": case["evidence"], "timeout": 0.3, "finish": True}
    for scenario in ("already visible", "before final click", "partial text", "timeout", "navigation"):
        page.goto(FIXTURE.resolve().as_uri())
        page.evaluate("""([scenario, evidence]) => {
            const status = document.querySelector('#status');
            if (scenario === 'already visible') status.textContent = evidence;
            if (scenario === 'before final click') document.querySelector('#search')
                .addEventListener('input', () => { status.textContent = evidence; });
            if (scenario === 'timeout') window.delay = 10000;
            if (scenario === 'navigation') document.querySelector('#filters')
                .addEventListener('submit', () => { location.hash = 'changed'; });
        }""", [scenario, case["evidence"]])
        reading = browser_.read_page(page)
        actions = choose_actions(reading, case)
        verify = {**condition, "text": "records ready"} if scenario == "partial text" else condition
        result = browser_.run_action_group(page, actions, reading, verify=verify)
        assert page.evaluate("window.wrongClicks") == 0
        assert not result.get("verification", {}).get("matched"), (scenario, result)
        if scenario in ("already visible", "before final click"):
            assert "already" in result["stopped"], (scenario, result)
            assert len(result["completed"]) == (0 if scenario == "already visible" else 1)
            assert page.evaluate("window.submissions") == 0
        else:
            assert len(result["completed"]) == len(actions), (scenario, result)
            reason = result["verification"]["reason"]
            assert ("page changed" if scenario == "navigation" else "Timed out") in reason
            assert page.evaluate("window.submissions") == 1
    print("PASS: batch confirmation rejects preexisting text, partial matches, timeouts, and navigation.")


def check_local_waits(page):
    """Check delayed text, state changes, timeouts, replaced targets, and cancellation."""
    page.goto(FIXTURE.resolve().as_uri())
    before = browser_.read_page(page)
    page.evaluate(
        "setTimeout(() => document.querySelector('#status').textContent = 'Delayed result ready', 150)"
    )
    result = browser_.wait_for_page(
        page,
        {"action": "wait_for", "text": "Delayed result ready", "timeout": 1},
        before,
    )
    assert result["matched"] and not result["reason"]

    page.evaluate("document.querySelector('#email').disabled = true")
    before = browser_.read_page(page)
    email = next(
        node
        for node, control in before["controls"].items()
        if control["name"] == "Email"
    )
    page.evaluate(
        "setTimeout(() => document.querySelector('#email').disabled = false, 150)"
    )
    result = browser_.wait_for_page(
        page,
        {
            "action": "wait_for",
            "backend_node_id": email,
            "state": "enabled",
            "timeout": 1,
        },
        before,
    )
    assert result["matched"] and not result["reason"]

    before = result["observation"]
    page.evaluate(
        "setTimeout(() => {const node = document.querySelector('#email'); node.replaceWith(node.cloneNode(true));}, 100)"
    )
    result = browser_.wait_for_page(
        page,
        {
            "action": "wait_for",
            "backend_node_id": email,
            "state": "disabled",
            "timeout": 1,
        },
        before,
    )
    assert not result["matched"] and "disappeared" in result["reason"]

    result = browser_.wait_for_page(
        page,
        {"action": "wait_for", "text": "Never appears", "timeout": 0.15},
        result["observation"],
    )
    assert not result["matched"] and "Timed out" in result["reason"]

    def cancel():
        """Pretend Stop was pressed; waiting must end without another action."""
        raise InterruptedError("Fixture cancelled")

    try:
        browser_.wait_for_page(
            page,
            {"action": "wait_for", "text": "Never appears"},
            result["observation"],
            cancel,
        )
        raise AssertionError("Cancellation was ignored")
    except InterruptedError:
        pass
    print(
        "PASS: local delayed-text/state waits, timeout, replaced target, cancellation."
    )


def check_observation_fallbacks(page):
    """Keep target checks and find accessibility text the light probe cannot see."""
    page.goto("about:blank")
    page.set_content('<button id="result" aria-label="Waiting"></button>')
    before = browser_.read_page(page)
    page.evaluate("""setTimeout(() => {
        document.querySelector('#result').setAttribute('aria-label', 'Accessible result');
    }, 100)""")
    waited = browser_.wait_for_page(page, {
        "action": "wait_for", "text": "Accessible result", "timeout": 1,
    }, before)
    assert waited["matched"] and not browser_._text_wait_probe(page, "Accessible result")

    page.set_content('<label><input id="filter" type="checkbox">Filter</label>')
    before = browser_.read_page(page)
    target = next(iter(before["controls"]))
    page.locator("#filter").evaluate("node => node.setAttribute('aria-label', 'Different filter')")
    try:
        browser_.set_checked(page, before, target, True)
    except RuntimeError as error:
        assert "label changed" in str(error)
    else:
        raise AssertionError("A renamed checkbox received a write.")
    assert not page.locator("#filter").is_checked()
    print("PASS: full observations find accessibility-only evidence and renamed checkboxes stay untouched.")


def run_recovery_case(page, runtime, mode, tokenizer=None, legacy=False, replay=False):
    """Count the interrupted attempt too, then recover on fresh observed targets.

    Before: reissue the original request because the old engine lost its history.
    After: /continue retains the verified prefix; no stored action is replayed.
    """
    from threading import Event

    case = CASES["long_note"]
    page.goto("about:blank")
    page.set_content(FIXTURE.read_text(encoding="utf-8"))
    page.evaluate("mode => window.fixtureMode = mode", mode)
    if mode == "delayed":
        page.evaluate("window.delay = 400")
    page.evaluate(
        "window.fieldWrites = 0; document.addEventListener('input', () => window.fieldWrites++);"
    )
    cancelled = Event()
    state = {"playwright": runtime, "page": page, "_cancel": cancelled}
    request = f'Fill {case["fields"]} in Profile, then click Save.'
    payloads, replies, writes = [], [], []
    first = True
    original_type = browser_.type_node

    def type_and_stop(tab, node, text):
        """Press Stop only after the first real field write has been checked."""
        original_type(tab, node, text)
        writes.append(node)
        if len(writes) == 1:
            cancelled.set()

    def choose(**kwargs):
        """Use current model-visible IDs, never the interrupted plan's IDs."""
        nonlocal first
        payloads.append(kwargs["messages"])
        payload = json.loads(kwargs["messages"][-1]["content"])
        if "Profile saved" in page.locator("#status").inner_text():
            action = {"action": "reply", "text": "Recovery verified"}
        elif page.evaluate("window.submissions"):
            action = {"action": "wait_for", "text": "Profile saved", "timeout": 2}
        else:
            actions = choose_actions(payload["page"], case)
            if not first and not legacy and not replay:
                assert payload["request"] == request
                assert payload["previous_actions"][0]["result"]["completed"] == 1
                actions = actions[1:]
            action = {"action": "batch", "actions": actions}
        first = False
        replies.append(action)
        return SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content=json.dumps(action)))
            ]
        )

    environment = {
        "LLM_API_KEY": "fixture",
        "LLM_BASE_URL": "https://example.invalid/v1",
        "LLM_MODEL": "fixture",
    }
    started = perf_counter()
    with (
        patch.dict(os.environ, environment, clear=True),
        patch.object(llm_, "_client", None),
        patch.object(llm_, "OpenAI") as client,
        patch.object(browser_, "type_node", side_effect=type_and_stop),
    ):
        client.return_value.chat.completions.create.side_effect = choose
        try:
            agent_.run_agent(request, state)
            raise AssertionError("Fixture Stop was ignored")
        except InterruptedError:
            pass
        assert len(writes) == 1 and page.evaluate("window.submissions") == 0
        # Keep the replaced node, but stop replacing it on every future input.
        page.evaluate("window.fixtureMode = 'normal'")
        cancelled.clear()
        result = agent_.run_agent(request if legacy else "/continue", state)
    elapsed = perf_counter() - started
    assert result == "Recovery verified"
    assert page.evaluate("window.saved") == case["saved"]
    assert page.evaluate("window.submissions") == 1
    assert page.evaluate("window.wrongClicks") == 0
    field_writes = page.evaluate("window.fieldWrites")
    assert field_writes == (4 if legacy else 3), (field_writes, writes)
    metrics = {
        "case": mode,
        "mode": "restart" if legacy else "continue",
        "model_calls": len(replies),
        "field_writes": field_writes,
        "local_seconds": round(elapsed, 4),
        "success": True,
    }
    if tokenizer is not None:
        metrics["input_text_tokens"] = sum(
            len(tokenizer.encode(message["content"]).ids)
            for messages in payloads
            for message in messages
        )
        metrics["output_text_tokens"] = sum(
            len(tokenizer.encode(json.dumps(action)).ids) for action in replies
        )
    return metrics


def check_uncertain_recovery(page, runtime):
    """A real fixture submission followed by a read error must never be sent twice."""
    case = CASES["profile"]
    page.goto("about:blank")
    page.set_content(FIXTURE.read_text(encoding="utf-8"))
    state = {"playwright": runtime, "page": page}
    calls = 0
    original_click = browser_.click_node

    def click_then_fail(tab, node):
        """Send the actual fixture click, then pretend the outcome was lost."""
        original_click(tab, node)
        raise RuntimeError("Fixture lost the submission result")

    def choose(**kwargs):
        """Deliberately request a duplicate click during inspection-only recovery."""
        nonlocal calls
        calls += 1
        payload = json.loads(kwargs["messages"][-1]["content"])
        actions = choose_actions(payload["page"], case)
        action = {"action": "batch", "actions": actions} if calls == 1 else actions[-1]
        return SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content=json.dumps(action)))
            ]
        )

    environment = {
        "LLM_API_KEY": "fixture",
        "LLM_BASE_URL": "https://example.invalid/v1",
        "LLM_MODEL": "fixture",
    }
    with (
        patch.dict(os.environ, environment, clear=True),
        patch.object(llm_, "_client", None),
        patch.object(llm_, "OpenAI") as client,
        patch.object(browser_, "click_node", side_effect=click_then_fail) as clicking,
    ):
        client.return_value.chat.completions.create.side_effect = choose
        try:
            agent_.run_agent("Fill the profile and save once", state)
            raise AssertionError("Uncertain input was reported as success")
        except RuntimeError:
            pass
        assert state["_browser_task"]["review_only"]
        assert "no new input" in agent_.run_agent("/continue", state)
        clicking.assert_called_once()
    assert page.evaluate("window.submissions") == 1
    assert page.evaluate("window.wrongClicks") == 0
    assert calls == 2
    print(
        "PASS: uncertain real fixture submission is not repeated or falsely reported as finished."
    )


def main():
    """Check workflows and optionally count text tokens using a local tokenizer JSON."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--single-only",
        action="store_true",
        help="Run just single actions, including when checking an archived baseline.",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="Repeat each workflow to check stable behavior.",
    )
    parser.add_argument(
        "--tokenizer",
        type=Path,
        help="Optional local tokenizer.json; no model API is called.",
    )
    parser.add_argument(
        "--recovery-only",
        action="store_true",
        help="Measure interrupted workflows, including the failed first attempt.",
    )
    parser.add_argument(
        "--legacy-recovery",
        action="store_true",
        help="For an archived baseline only: reissue the lost original request.",
    )
    parser.add_argument("--read-benchmark", action="store_true", help="Compare full and light Chrome polling.")
    parser.add_argument("--proof-only", action="store_true", help="Compare separate waits with verified batches.")
    parser.add_argument("--redraw-only", action="store_true", help="Compare local redraw recovery with replanning.")
    parser.add_argument("--quiet", action="store_true", help="Run checks without printing benchmark measurements.")
    args = parser.parse_args()
    if args.legacy_recovery and not args.recovery_only:
        parser.error("Use --legacy-recovery only with --recovery-only.")
    if not 1 <= args.repeat <= 30:
        parser.error("Choose between 1 and 30 repeats.")
    tokenizer = None
    if args.tokenizer:
        from tokenizers import Tokenizer

        tokenizer = Tokenizer.from_file(str(args.tokenizer))
    with (
        TemporaryDirectory(prefix="chexsa-workflows-") as profile,
        sync_playwright() as runtime,
    ):
        context = runtime.chromium.launch_persistent_context(
            profile, channel="chrome", headless=True
        )
        try:
            page = context.new_page()
            if args.read_benchmark:
                for iteration in range(args.repeat):
                    for extra_nodes in (0, 800):
                        policies = (True, False) if iteration % 2 == 0 else (False, True)
                        for full_polling in policies:
                            stats = run_observation_case(page, runtime, extra_nodes, full_polling)
                            if not args.quiet:
                                print(json.dumps({"run": iteration + 1, **stats}), flush=True)
                return
            if args.proof_only:
                for iteration in range(args.repeat):
                    for name, delay in (("profile", 0), ("filters", 400)):
                        for proof in ((False, True) if iteration % 2 == 0 else (True, False)):
                            stats = run_case(
                                page, runtime, name, grouped=True, tokenizer=tokenizer, delay=delay, proof=proof,
                            )
                            if not args.quiet:
                                print(json.dumps({"run": iteration + 1, **stats}), flush=True)
                return
            if args.redraw_only:
                for iteration in range(args.repeat):
                    for name in ("profile", "filters"):
                        for redraw in (False, True):
                            # Alternate the order to avoid always giving one policy a warm browser.
                            policies = (False, True) if iteration % 2 == 0 else (True, False)
                            for replan in policies:
                                stats = run_case(
                                    page, runtime, name, grouped=True, tokenizer=tokenizer,
                                    redraw=redraw, replan=replan,
                                )
                                if not args.quiet:
                                    print(json.dumps({"run": iteration + 1, **stats}), flush=True)
                return
            if args.recovery_only:
                for iteration in range(args.repeat):
                    for mode in ("normal", "replace", "delayed"):
                        stats = run_recovery_case(
                            page, runtime, mode, tokenizer, args.legacy_recovery,
                        )
                        if not args.quiet:
                            print(json.dumps({"run": iteration + 1, **stats}), flush=True)
                if not args.legacy_recovery:
                    run_recovery_case(page, runtime, "normal", replay=True)
                    check_uncertain_recovery(page, runtime)
                return
            for iteration in range(args.repeat):
                for name in CASES:
                    for grouped in ((False,) if args.single_only else (False, True)):
                        stats = run_case(page, runtime, name, grouped, tokenizer)
                        if not args.quiet:
                            print(json.dumps({"run": iteration + 1, **stats}), flush=True)
            if not args.single_only:
                check_form_on_an_unfamiliar_layout(page, runtime)
                check_export_from_another_tab(page, runtime)
                check_renamed_node(page)
                check_selection(page)
                check_file_attachment(page)
                check_options(page)
                check_checkbox(page)
                check_scroll(page)
                check_action_groups(page)
                check_redraw_guards(page)
                check_redraw_limits(page)
                check_group_progress(page)
                check_unchanged_fields(page)
                check_masked_value(page)
                for mode in ("normal", "replace", "delayed"):
                    run_recovery_case(page, runtime, mode)
                run_recovery_case(page, runtime, "normal", replay=True)
                check_uncertain_recovery(page, runtime)
                check_local_waits(page)
                check_batch_confirmation_guards(page)
                check_observation_fallbacks(page)
                delayed = run_case(page, runtime, "filters", grouped=True, delay=400)
                assert delayed["model_calls"] == 3
                verified = run_case(page, runtime, "filters", grouped=True, delay=400, proof=True)
                assert verified["model_calls"] == 1
                print(
                    "PASS: a verified delayed filter result completes with one decision."
                )
        finally:
            context.close()
            browser_._observations.clear()


if __name__ == "__main__":
    main()

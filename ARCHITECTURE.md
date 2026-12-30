# Current ChexsaAI architecture

Chexsa uses plain functions and dictionaries. Select a manual engine or use
Auto in the desktop app, with `python cli_.py auto`, or with
`python voice_.py auto`. A request of the form `Open https://example.com/`
opens directly and checks the actual destination. Otherwise, one model
decision selects the browser, Windows, or a browser-to-file-to-Windows task.
Both engines retain their own state. In manual modes, the request goes directly
to the selected engine. For an existing editable install,
refresh the launcher after pulling this change with
`python -m pip install --no-deps -e .`. The browser engine can pass captured
page text to the local file engine without sending the full export through
the model. Auto keeps verified export paths available to the Windows engine
for a follow-up request. `voice_.py` accepts spoken requests,
calls the selected agent, and speaks its response.

```text
cli_.py: user request
    |
    +-- desktop (default)
    |     desktop_agent_.py: ask the model for one tool call
    |           -> desktop_.py: validate and execute
    |           -> read the app again -> verify -> next model decision
    |
    +-- browser
          agent_.py -> browser_.py: read the page
                    -> observations_.py: select current controls and changes
                    -> llm_.py: ask for one action or a checked action group
                    -> browser_.py: validate, execute, and check locally
                    -> read again -> next model decision
```

Browser code lives in [`chexsa_engine/browser/`](chexsa_engine/browser/).
Windows and screenshot code lives in [`chexsa_engine/desktop/`](chexsa_engine/desktop/).
See the [file guide](file_use.md) for where to start reading each engine.

## Open a browser export in Windows

In Auto mode, ask for a browser document and name the Windows app in the same
request. For example, "Read my workshop page, save a checklist as workshop.docx,
then open it in Microsoft Word."

Chexsa saves the requested text or checklist as `.txt`, `.md`, or `.docx`. The file
path and a receipt for its contents go to the Windows step. Chexsa checks that
the saved file still matches that receipt and that the named app displays its
document window. If Windows cannot confirm the launch, the saved file is
available to open yourself.

Run `python tests/desktop_actions_integration_.py --handoff` on Windows with
Notepad and Word installed. The test uses two isolated website fixtures and
opens disposable files in the actual apps.

## Finding a page without its link

In Browser mode, try “Find the release deadline on Office.” Chexsa can look for
a matching open tab, read the site, and follow the links it sees. If the target is
unclear, give it the project or course name. Sign in yourself when asked.

You can save private starting addresses in your local `.env`. For example:

```dotenv
CHEXSA_SITES='{"Office":"https://work.example/","Bills":"https://shop.example/account"}'
```

Restart Chexsa. “Open Office and check the roadmap” starts at the saved home page.
Use a plain HTTPS address. Keep login details and temporary links out of this list.
The names only choose the starting page. The browser reads each site to decide where to go.

A tool that needs one exact page can use a narrower search. For example, “Open my
Biology Cells assignment in Canvas” starts at the school set in `CANVAS_URL`.
The search checks visible links on that site for up to ten decisions. It can search
page text and ask a question. It cannot type, submit forms, or supply its own URL.
The tool checks the page Chrome reached before it uses the result. A draft still
needs review and a separate submission request.

Run `python tests/browser_routes_integration_.py` to try the local examples with
Chrome and scripted replies. These examples check browser behavior without live accounts.

## Browser navigation map (version 1)

The map answers "What can I reach from this page?" The first `/map` turns
on learning for the selected tab. It reads the current page without fetching
links in the background. Later browser readings add pages to the same map.

### Try it in Auto or Browser mode

1. Use Auto to open a site, or open it in the connected browser tab.
2. Enter `/map` to list links. `/map drafts` searches locally.
3. Enter `/preview ID` to see the steps. Replace ID with a returned ID.
4. Enter `/go ID` to follow that specific route once. Check the expected
   address and heading at each step before continuing.
5. Use `/verify ID` to check the last arrival again without sending input.
6. Enter `/forget_map` to drop this tab's map and turn off learning.

For example, visit Home, Work and Drafts with mapping on. Return to Home.
If the links are still present, `Go to "Drafts"` or `/go Work > Drafts`
can follow both links locally. Names require one unambiguous previously
visited destination. Additional instructions use the ordinary agent loop.

### Use the same interface from another agent

Install the optional MCP dependency with `python -m pip install -e ".[mcp]"`.
Configure a local stdio client to start the following command with a site
you choose. A fresh Chrome profile opens on the first request.

`python mcp_server_.py --map-start https://example.org/`

| Operation | Browser command | MCP tool | Result |
| --- | --- | --- | --- |
| Discover | `/map` or `/map +12 work` | `map_site(query, offset)` | Current page and up to 12 route choices |
| Plan | `/preview ID` | `preview_route(route_id)` | Link names, paths and expected headings |
| Navigate | `/go ID` | `follow_route(route_id)` | Checked arrival or an error, with no automatic replay |
| Recheck | `/verify ID` | `verify_arrival(route_id)` | Fresh comparison with the previous arrival |

A small example of a discovery result follows. Web labels are untrusted data.
A route marked `seen: false` is only a candidate. Its expected heading comes
from the current link name until the destination can be checked.

```json
{
  "version": 1,
  "site": "example.test",
  "current": "/",
  "heading": "Home",
  "routes": [{
    "id": "1a2b3c4d5e6f",
    "via": ["Work", "Drafts"],
    "path": "/work/drafts",
    "expect": "Drafts",
    "seen": true
  }],
  "matches": 1,
  "next": null
}
```

Route IDs last for one map in the same tab and document. A new map replaces
old tickets. Routes can span five links. Chexsa retains at most 48 pages and
80 unique eligible links per page. It remembers labels, addresses and headings
in memory. Only a fresh Chrome reading supplies browser targets. The map stays
out of saved tasks. A site or tab change drops the learned map on refresh.

The first version covers ordinary same-origin links on simple web paths.
Each destination needs a matching URL and one matching top-level heading.
Chexsa stops on changed or duplicate links, uncertain results, visible dialogs,
or detected unsaved form edits. It opens a checked URL directly. Redirects in
the regular browser can load before Chexsa detects them and stops. Use this
on trusted sites where following a link is safe. A GET can have side effects.

The MCP process exposes only these four tools. Its temporary Chrome session
has separate cookies, disabled scripts, blocked service workers, and a filter
that allows same-origin HTML GET documents and denies redirects. It cannot
reuse personal sign-ins or offer the folder server's tools. Use the normal
browser for script-driven apps, forms and tasks that need your profile.

Check with `python tests/browser_routes_integration_.py` and add `--mcp`
for a separate local client/server test. Both use disposable pages.

## Browser efficiency

If a checked batch fills an ordinary field and the page redraws the next field,
Chexsa can recover once without calling the model. For example, if typing Name
recreates Email, Chexsa uses the fresh Email node only when its field identity,
form, state, and value still match. The completed Name write stays in history.

A replaced button, new dialog, changed page, or second redraw ends the group.
The next decision sees the verified work and a fresh page. An input with an
uncertain outcome is handled as inspection only.

- **Checked groups:** one model decision can request up to five independent actions. Typing can be followed by one final click.
- **Fresh targets:** all IDs must have been shown to the model. Each action still uses Chrome's exact node and a fresh reading.
- **Stop on changes:** navigation, added or removed controls, or changes to planned targets stop the remaining actions. Reordering the same nodes is allowed.
- **Keep progress:** a stopped group reports its completed count and remaining count. An uncertain action stops the task without an automatic retry.
- **Wait locally:** `wait_for` checks for page text or an observed control's enabled/checked state. The model does not need to poll repeatedly.
- **Short waits:** waits default to three seconds and allow at most five seconds, apart from a Chrome command already in progress. Stop is checked between polls and actions.
- **Smaller history:** long text copied from the original request can be represented by character offsets. The original request and new model-generated text are preserved.
- **Same entry points:** the terminal, desktop app, and voice mode all use this browser agent.

Example model action:

```json
{
  "action": "batch",
  "actions": [
    {"action": "type", "backend_node_id": 12, "text": "Example"},
    {"action": "click", "backend_node_id": 18}
  ]
}
```

For a final batch, add `verify` to check the result locally. For example,
`"verify": {"text": "Matching records ready", "timeout": 2, "finish": true}`
checks one complete page text entry on the same document. Chexsa checks that the
text was absent before the final action and waits for it to appear afterward.
Set `finish` to true only when that result completes the whole request.
The default is false, so a successful check can also feed the next step.
If the check times out after a click, the task pauses for inspection.

A completed click only means input was sent. Fresh page evidence is still needed
before reporting that the user's task succeeded. Groups are deliberately
conservative: even unrelated added or removed controls can require another model
decision. Autocomplete choices and dependent fields should be handled separately.

## Windows actions

The desktop agent can inspect an already-open application with one matching
window. It uses accessibility patterns for selection, scrolling, checked
state, focusing, and expanding a control when the app exposes them.

A field group accepts two to four shown text targets. The engine reads the
window again after each write and stops before another field if the window
or its targets change. An interrupted group does not count as completion
until its remaining fields are checked.

Chexsa can finish simple named requests after it reads the result back from
Windows. Try `Set "Name" to "Ada"`, `Fill "Name" with "Ada" and "City" with "Oslo"`,
or `Check "Alerts"` in the selected window. It can also check native selections
and expanded or collapsed controls. Each quoted name must be unique among
eligible controls. The final read must show the same window and controls.

For a group, the final read checks every requested value, including fields
written before the last one.

A request like `Set "Name" to "Ada" and then check "Alerts"` can finish after
two decisions. The model picks each action. Chexsa keeps the original IDs
and checks both results together on the final reading. If checking Alerts
cleared Name, the request fails verification. This also works for separate
edits to a form with up to four uniquely named fields. Extra instructions
such as saving or submitting still need their own checks.
Saving a file requires separate evidence from the file itself.

For the final check, Chexsa can ask Windows for just the named controls. It
checks the same IDs, roles, and values. The short read cannot provide targets
for later input. Missing controls, duplicate names, dialogs, and unavailable
state trigger a full read. Chexsa still reads the full form between group
writes so it can catch a changed layout before the next action.

### When a Windows form redraws

A request like `Fill "Name" with "Ada" and "City" with "Oslo"` can survive
a form that replaces City with Town after the Name edit. This covers exact
named requests of two to four steps, including interrupted groups.

- Check the earlier results in the same window. Stop if any value changed.
- Match the field by its unique app-provided automation ID. Its new runtime
  ID is the only target Chexsa can use for the next input.
- Ask about just the unfinished edit. The decision must use the shown
  replacement and the user's original value. The only other choice is to stop.
- Read the form again before typing. If the replacement already has the value,
  skip the write. Check every requested result before reporting completion.

A missing editor can get one extra reading. Missing identity evidence,
ambiguous matches, protected fields and a second replacement stop the task.
The app must expose an editable field or a writable combo box. Selecting a
choice in a list and submitting the form require separate actions.

## Continuing a browser request

- Enter **`/continue`** (or `/resume`) after Stop, an API error, or the decision limit.
- The current browser session keeps the original request, completed steps, and input intent in memory.
- Chexsa reads the page again. The old snapshot is used only to calculate changes; it never supplies executable targets.
- Completed fields remain progress. The model chooses unfinished work using current IDs.
- If an editable field already contains the requested text, Python checks its real DOM value and skips another input event.
- Unsent supplied values are omitted from model history. Unsent generated text stays available for recovery.
- Uncertain input, a sent click followed by interruption, or a changed document makes recovery **inspection only**. It can read, search, and wait; it cannot send more input.
- Closing the saved tab cannot silently open a replacement during recovery. Start a new request to use another tab.
- A different request starts a new task. An identical request with an uncertain previous outcome is redirected to inspection first.
- In-session history disappears when Chexsa closes unless you opt in to a local checkpoint.
- Enter `/checkpoint` to save existing progress, or start a request with `/remember` to save progress as it happens.
- Use `/tasks` to list the newest checkpoint IDs. Use `/restore ID` to find one open tab at the saved URL, then `/continue` to inspect it. A restored checkpoint can only read, search, and wait.
- Use `/forget_task ID` to delete the local checkpoint. Windows encryption protects the request, page URL, progress counts, and file receipts. Restore checks saved files for later changes.

Example: a group fills Name, then Stop is pressed. `/continue` keeps Name as
completed, reads the current form, and asks for the unfinished Email/Notes/Save
steps. If Save may already have been sent, continuation inspects its outcome
instead of sending Save again.

## Background browser

A check uses its own Chrome profile. The browser and Windows desktop modes
can keep using their existing windows. The background mode reads and reports
the visible page. It uses no model calls.

Open Background browser in the desktop app or run `python cli_.py background`.

1. Save an allowed page with `/watch Example Course | https://example.test/courses/440/assignments`.
2. If the page needs a login, run `/signin Example Course` in the terminal.
   Sign in yourself in the Chrome window, then press Enter in the terminal
   to close that window and save the session.
3. Enter `Check Example Course`. The report includes visible work, deadlines,
   status, and item links. It also tells you when the page left status unclear.
4. To add short instruction excerpts, allow a specific folder with
   `/details Example Course | /courses/440/assignments/`. A check reads up to
   four task pages in that folder. Use `/details Example Course | off` to turn it off.

Use `/last Example Course` for the most recent saved report and
`/changes Example Course` after two comparable checks. Windows protects saved
sources and reports for your local account. `/watches` lists saved names and
`/forget-watch Example Course` removes a source, its report, and its schedule.

### Weekly checks

Use `/weekly Example Course | Mon 09:00` to record a local weekly check.
`/schedule` shows what's due and `/unschedule Example Course` stops it.
`/run-due` runs the oldest due source once. To run it unattended, configure
Windows Task Scheduler under the same Windows user to invoke
`python cli_.py background /run-due` from the repository. Set it to check
periodically and run one copy at a time. The app does not install this Windows
schedule. A missed or failed check can be run manually with `Check Example Course`.

### Background Chrome check

Run `python tests/browser_background_integration_.py` to verify deadline reports,
saved sessions, and scheduled work against local fake websites. A real site
can still require a fresh sign-in or show information that the browser did
not see.

## Browser fixture checks

```powershell
python -m unittest discover -s tests -p "test_*.py" -q
python tests/browser_changes_integration_.py
python tests/browser_workflows_integration_.py
```

The Chrome fixtures use temporary browser profiles and scripted model replies.
They do not use personal accounts or live model API quota. The workflow checks
cover forms, search/filter controls, duplicate buttons, changed targets, delayed
updates, cancellation, and uncertain actions.

For optional offline token counts, install `.[benchmark]` and pass
`--tokenizer C:\path\to\tokenizer.json` to the workflow check. `--repeat 20`
repeats each scenario. Add `--proof-only` to compare verified batches against
separate outcome checks. Add `--recovery-only` to measure interrupted workflows,
including the failed first attempt. `--legacy-recovery` is only for an archived
pre-recovery engine, where the original request had to be reissued. Counts cover serialized system/request/history text and
scripted action/reply text; they are not provider-reported total API usage.

For local comparisons, run `tests/desktop_context_benchmark_.py` with the
same tokenizer. `--field-groups` compares single actions with a checked group.
`--handoff` compares passing text through the model with a direct file copy.
Use `--quiet` for the browser workflow check when collecting only pass/fail.

## Future work

- **Voice:** improve wake-word detection and microphone reliability.
- **Cross-engine plans:** let a single task pass verified work between the browser, Windows apps, and files.
- **Saved skills:** remember successful steps and reuse them.
- **Shared skills:** learn useful workflows from other users.
- **More browser tools:** add tabs, scrolling, uploads, and other actions.
- **Screenshots:** let the model use page images when needed.
- **Better result checks:** confirm that the whole task succeeded.
- **Resume verified steps across restarts:** extend restart inspection into continuation when current evidence proves which steps are safe to take.

# Benchmark results

## Desktop

### Readable-type filtering

| Mode | With `_READABLE_TYPES`: observation tokens | Without `_READABLE_TYPES`: observation tokens | Tokens saved | Reduction |
| :--- | ---: | ---: | ---: | ---: |
| Desktop | 4,270 | 8,252 | 3,982 | 48.25% |

This reduced observation tokens by **48.25%**.

### Hidden-control filtering

| Mode | With hidden controls skipped: observation tokens | Without skipping hidden controls: observation tokens | Tokens saved | Reduction |
| :--- | ---: | ---: | ---: | ---: |
| Desktop | 4,270 | 4,812 | 542 | 11.26% |

This reduced observation tokens by **11.26%**.

### Compact descriptions

| Mode | Compact: observation tokens | Verbose baseline: observation tokens | Tokens saved | Reduction |
| :--- | ---: | ---: | ---: | ---: |
| Desktop | 4,270 | 14,024 | 9,754 | 69.55% |

This reduced observation tokens by **69.55%** against the verbose baseline.

### Local verification

| Mode | Local Python checks: model input tokens | Local verification |
| :--- | ---: | :--- |
| Desktop | 0 | Passed |

Local verification used **0 model tokens**; no percentage comparison was measured.

### Direct file creation (.txt, scripted workflow)

| Route | Decisions | Request-text tokens | Tool-call-text tokens | Total text tokens | Saved file |
| :--- | ---: | ---: | ---: | ---: | :--- |
| Direct file tool | 1 | 1,183 | 152 | 1,335 | Verified |
| Editor fixture | 5 | 7,228 | 243 | 7,471 | Verified |

This reduced text tokens by **82.13%**.

### Finish after verified final save (scripted workflow)

| Route | Decisions | Request-text tokens | Tool-call-text tokens | Total text tokens | Saved file |
| :--- | ---: | ---: | ---: | ---: | :--- |
| Finish immediately | 1 | 1,182 | 151 | 1,333 | Verified |
| Extra completion reply | 2 | 2,456 | 173 | 2,629 | Verified |

This reduced text tokens by **49.30%**.

## browser_.py

### Skip InlineTextBox duplicates

| Mode | With optimization: model-context tokens | Without optimization: model-context tokens | Tokens saved | Reduction |
| :--- | ---: | ---: | ---: | ---: |
| Browser fixture | 1,049 | 1,050 | 1 | 0.10% |

This reduced model-context tokens by **0.10%**.

### Keep input-field text local

| Mode | With optimization: model-context tokens | Without optimization: model-context tokens | Tokens saved | Reduction |
| :--- | ---: | ---: | ---: | ---: |
| Browser fixture | 1,049 | 1,146 | 97 | 8.46% |

This reduced model-context tokens by **8.46%**.

### Compact descriptions (verbose AX baseline)

| Mode | With optimization: model-context tokens | Without optimization: model-context tokens | Tokens saved | Reduction |
| :--- | ---: | ---: | ---: | ---: |
| Browser fixture | 1,049 | 11,053 | 10,004 | 90.51% |

This reduced model-context tokens by **90.51%**.

## observations_.py

### Change summaries (3 updated views)

| Mode | With optimization: model-context tokens | Without optimization: model-context tokens | Tokens saved | Reduction |
| :--- | ---: | ---: | ---: | ---: |
| Browser fixture | 2,382 | 3,147 | 765 | 24.31% |

This reduced model-context tokens by **24.31%**.

### 40-control working view (4 views)

| Mode | With optimization: model-context tokens | Without optimization: model-context tokens | Tokens saved | Reduction |
| :--- | ---: | ---: | ---: | ---: |
| Browser fixture | 3,431 | 71,776 | 68,345 | 95.22% |

This reduced model-context tokens by **95.22%**.

### 30-entry text-change limit (4 views)

| Mode | With optimization: model-context tokens | Without optimization: model-context tokens | Tokens saved | Reduction |
| :--- | ---: | ---: | ---: | ---: |
| Browser fixture | 3,431 | 8,306 | 4,875 | 58.69% |

This reduced model-context tokens by **58.69%**.

### Local search in batches of 40

| Mode | With optimization: model-context tokens | Without optimization: model-context tokens | Tokens saved | Reduction |
| :--- | ---: | ---: | ---: | ---: |
| Browser fixture | 1,493 | 17,827 | 16,334 | 91.63% |

This reduced model-context tokens by **91.63%**.

## Browser workflow improvements — November 2, 2026

20 runs per workflow in isolated Chrome, using scripted model replies and the
GPT-OSS tokenizer. Counts include system/request/history text and action/reply
text, excluding chat framing and hidden reasoning. No model API calls were made.
Before: engine `72db9b0`. After: checked groups, shorter instructions, and compact history.

| Workflow | Model calls before → after | Input text tokens before → after | Output text tokens before → after | Total text tokens before → after |
| :--- | ---: | ---: | ---: | ---: |
| Three-field profile and save | 5 → 2 | 3,707.8 → 1,501.2 | 94.4 → 105.2 | 3,802.2 → 1,606.4 |
| Search and location filters | 4 → 2 | 2,767.4 → 1,416.0 | 69.0 → 79.4 | 2,836.4 → 1,495.4 |
| Profile with a supplied 100-word note | 5 → 2 | 4,466.5 → 1,752.7 | 201.6 → 213.4 | 4,668.1 → 1,966.1 |

Total text tokens fell by **57.8%**, **47.3%**, and **57.9%**, respectively.
Model decisions fell by **60%**, **50%**, and **60%**.

| Workflow | Before: median local seconds | After: single actions | After: grouped actions | Verified grouped runs |
| :--- | ---: | ---: | ---: | ---: |
| Three-field profile and save | 0.5578 | 0.3225 | 0.3435 | 20/20 |
| Search and location filters | 0.3559 | 0.2184 | 0.2575 | 20/20 |
| Profile with a supplied 100-word note | 0.5393 | 0.2920 | 0.3227 | 20/20 |

Times exclude model inference and network waiting. Groups add local checks and
were slower than current single actions locally; fewer model calls are expected
to reduce real API waiting, but that live speedup has not been measured.

All 60 grouped runs saved the exact expected values, with **zero wrong-target
actions and zero duplicate submissions**. A separate delayed-filter check used
three decisions: group, local wait, and evidence-based reply. Replaced nodes,
changed parents, disabled controls, cancellation, and uncertain actions stopped
remaining work. Scripted replies do not measure live model reliability or
performance against other agents.

Tokenizer: `openai/gpt-oss-120b`, revision
`b5c939de8f754692c1647ca79fbf85e8c1e70f8a`. Repeat commands are in
[ARCHITECTURE.md](ARCHITECTURE.md#browser-fixture-checks).

## Browser continuation — November 3, 2026

20 runs per workflow, using scripted replies and the same GPT-OSS tokenizer as above.
Counts include the cancelled first attempt. Before (`a24e99b`), the original request
was reissued because progress was lost; after, `/continue` uses the checkpoint.
These are local text counts, not provider-reported API usage.

| Interrupted workflow | Input text tokens before -> after | Output text tokens before -> after | Total text tokens before -> after | Model calls before -> after |
| :--- | ---: | ---: | ---: | ---: |
| Stop after the first field | 2,595.25 -> 2,589.55 | 412.20 -> 390.55 | 3,007.45 -> 2,980.10 | 3 -> 3 |
| Stop with a replaced next field | 2,595.25 -> 2,589.75 | 412.20 -> 390.55 | 3,007.45 -> 2,980.30 | 3 -> 3 |
| Stop, then delayed confirmation | 3,507.10 -> 3,547.60 | 432.20 -> 410.55 | 3,939.30 -> 3,958.15 | 4 -> 4 |

Total text tokens decreased by **0.91%** and **0.90%** in the first two cases,
and increased by **0.48%** with delayed confirmation. Model-call savings: **0%**.
Token usage was effectively unchanged; this is a recovery improvement.

| Interrupted workflow | Input events before -> after | Verified runs before / after | Median local seconds before -> after |
| :--- | ---: | ---: | ---: |
| Stop after the first field | 4 -> 3 | 20/20 / 20/20 | 0.7997 -> 0.8249 |
| Stop with a replaced next field | 4 -> 3 | 20/20 / 20/20 | 0.6655 -> 0.8297 |
| Stop, then delayed confirmation | 4 -> 3 | 20/20 / 20/20 | 1.1597 -> 1.2891 |

Field input events decreased by **25%** in all three workflows. Both versions
finished all 60 runs with exact saved values, zero wrong-target actions, and
zero duplicate submissions. A separate uncertain-submit check sent the fixture
submission once, then blocked a model-requested repeat during inspection.

Local times exclude model inference, network waiting, and token counting.
No speedup was demonstrated; these were separate captures on the same laptop.
No live API calls or personal accounts were used. Scripted replies do not test
live model reliability. Recovery remains in memory and is cleared on app exit.

## Windows working view — November 4, 2026

Scripted replies with a simulated 181-control window and a real temporary text
file. Counts include model message text, serialized tool definitions, and
scripted tool-call text using the GPT-OSS tokenizer above. They exclude provider
framing and reasoning tokens. The full-view baseline uses the same controller.

| Workflow | Full input + output | Compact input + output | Model calls | Extra searches | Total text-token reduction |
| :--- | ---: | ---: | ---: | ---: | ---: |
| Direct file, no open window | 1,020 + 50 | 1,020 + 50 | 1 to 1 | 0 | 0% |
| Confirm changes, target omitted | 5,712 + 38 | 4,281 + 60 | 2 to 3 | 1 | 24.5% |
| Create a file and click Apply | 8,746 + 88 | 4,674 + 88 | 3 to 3 | 0 | 46.1% |

Both views passed the file and simulated click checks. The compact view used
an extra decision when Apply was absent. A separate native Windows fixture
checked text entry and target handling. These runs did not measure live model
success, end-to-end latency, or a matched Windows MCP comparison.

Run the offline comparison with the optional benchmark dependency and the local tokenizer:

```powershell
python tests/desktop_context_benchmark_.py --tokenizer C:\path\to\tokenizer.json
```

## Smaller browser view experiment — November 5, 2026

The existing 40-control default is retained. An isolated benchmark policy tried
eight controls, retained same-name alternatives from the original view, and used
existing local search to expand to up to 40 matches. Five repeats across two
control-order/name variants produced 70 runs per policy. The second variant was
withheld during policy definition; scripted variants do not establish live model
generalization. All model replies were scripted and no API quota was used.

Both policies completed **60/60 normal runs** and safely stopped **10/10 replaced-node
runs**. Counting the guarded stops as unfinished gives **60/70 completed** for each
policy. There were **zero wrong-target events, duplicate submissions, and false
completion replies** in the fixtures. Costs include those unfinished attempts.

| Case | Current input / output tokens | Small input / output tokens | Calls current -> small | Searches / expansions current -> small | Total text-token reduction |
| :--- | ---: | ---: | ---: | ---: | ---: |
| simple | 1,830.4 / 47.6 | 1,830.4 / 47.6 | 3 -> 3 | 0 -> 0 | 0.00% |
| crowded | 6,885.2 / 85.6 | 3,990.6 / 85.6 | 5 -> 5 | 2 -> 2 | 41.52% |
| unchanged | 2,763.4 / 47.6 | 3,931.6 / 85.6 | 3 -> 5 | 0 -> 2 | -42.91% |
| omitted | 2,771.2 / 47.8 | 4,530.9 / 81.8 | 3 -> 5 | 0 -> 2 | -63.63% |
| duplicate | 2,833.0 / 48.0 | 3,978.0 / 86.0 | 3 -> 5 | 0 -> 2 | -41.06% |
| dialog | 2,789.0 / 48.0 | 3,085.0 / 67.0 | 3 -> 4 | 0 -> 1 | -11.10% |
| replaced | 1,865.0 / 36.0 | 3,114.0 / 74.0 | 2 -> 4 | 0 -> 2 | -67.70% |

The smaller view used **13.08% more total text tokens** across all runs.
Negative reductions in the table mean increased token use. Search/expansion
counts refer to the same find_elements calls and should not be added together.
All retry counts were zero. Counts use the GPT-OSS tokenizer recorded above,
covering system/request/history text and scripted action/reply text.
Provider framing and hidden reasoning are excluded.

| Case | Median local seconds, current -> small |
| :--- | ---: |
| simple | 0.1505 -> 0.1547 |
| crowded | 0.3167 -> 0.2894 |
| unchanged | 0.1603 -> 0.2053 |
| omitted | 0.1681 -> 0.2308 |
| duplicate | 0.1581 -> 0.2253 |
| dialog | 0.1557 -> 0.1837 |
| replaced | 0.1051 -> 0.1633 |

Times cover the local scripted agent loop and browser operations. They exclude
live model inference/network time, fixture reset, and token counting. Policy
order alternated between repeats. These measurements do not demonstrate a
live-agent speedup or establish success-rate equivalence on general websites.

### Playwright MCP observation reference

Playwright MCP **0.0.84** was run headlessly with Chrome and `--isolated`, using a
temporary localhost server with the same fixture HTML and a fresh browser context.
The server reported Playwright version `1.65.0-alpha-2026-10-30`. The initial attempt
to set content via browser_run_code failed because that tool was unavailable;
fixture setup then used browser_navigate. All 14 initial snapshots were captured.

| Fixture | Initial MCP snapshot text tokens, two variants |
| :--- | ---: |
| simple | 130–133 |
| crowded | 1170–1170 |
| unchanged | 360–360 |
| omitted | 360–360 |
| duplicate | 385–385 |
| dialog | 358–358 |
| replaced | 359–359 |

The MCP tools/list JSON contained **5,417 locally counted text tokens**. Snapshot
counts include the textual tool response. These observation counts are separate
from full task costs. An end-to-end MCP agent comparison was not run because a
matched model/tool-call driver was not implemented in this experiment. No claim
of outperforming Playwright MCP follows from these results.

Run the experiment with the optional benchmark dependency and a local tokenizer.

```powershell
python tests/browser_context_benchmark_.py --repeat 5 --tokenizer C:\path\to\tokenizer.json
# Optional snapshot reference using an installed Playwright MCP cli.js
python tests/browser_context_benchmark_.py --mcp-cli C:\path\to\mcp\cli.js --tokenizer C:\path\to\tokenizer.json
```

## Shorter working prompts — November 8, 2026

[You don't need long context](https://arxiv.org/abs/2611.05306) explores keeping
the current working context short while allowing selective access to earlier
information. Chexsa applies that idea by offering tools when they can run and
sending each useful part of the current browser view once.

### Desktop

| Scripted task | Input tokens before | Input tokens after | Input tokens saved | Model calls |
| --- | ---: | ---: | ---: | ---: |
| Create a file with no window | 1,020 | 689 | 32.5% | 1 → 1 |
| Find an omitted button and apply | 4,281 | 4,281 | 0% | 3 → 3 |
| Create a file, then apply in an open window | 4,690 | 4,690 | 0% | 3 → 3 |

All three tasks completed on both versions. Scripted output tokens stayed at
54, 60, and 92 respectively. A separate regression covers saving a file after
a window action and continuing with the correct previous window reading.

### Browser

| Scripted case | Input tokens before | Input tokens after | Input tokens saved | Model calls |
| --- | ---: | ---: | ---: | ---: |
| First decision before Chrome opens | 402 | 88 | 78.1% | 1 → 1 |
| Standard browser view, 28 runs | 86,488 | 82,432 | 4.7% | 88 → 88 |
| Experimental smaller view, 28 runs | 97,629 | 90,509 | 7.3% | 124 → 124 |

For each browser view, both versions completed 24 runs and safely stopped
on all four replaced-control runs. There were zero wrong targets or duplicate
submissions. Searches stayed at 8 for the standard view and 44 for the smaller
view. Scripted output tokens stayed at 15, 1,434, and 2,102 respectively.
The standard view remains the default and used fewer tokens overall.

Baseline: 7cc500b. Counts use the local GPT-OSS tokenizer and include scripted
replies, desktop tool definitions, and all guarded stops. The standard Chrome
fixture totals took 11.18 and 7.24 seconds locally under varying test load.
These results measure fixture outcomes and text usage. Live latency, model
reliability, and provider billing need separate measurements.

## Read one section before editing a file

| Scripted edit | Whole-file input tokens | Section input tokens | Input tokens saved | Model calls |
| --- | ---: | ---: | ---: | ---: |
| Change the Fibonacci function | 3,716 | 2,155 | 42.0% | 2 → 2 |
| Shorten the Word conclusion | 3,914 | 2,114 | 46.0% | 2 → 2 |

Both versions saved and verified the same edit. Scripted outputs used 55 and 58
tokens respectively. The quoted exact-replacement fixture also verified a save
in one decision. Local GPT-OSS counts at d0c2beb compare full-file and excerpt
inputs with the same tools and scripted replies.

## Copy a Word section locally

Both scripted runs copied the same conclusion to a verified text file.

| Method | Input tokens | Output tokens | Total tokens | Model calls | Local time |
| --- | ---: | ---: | ---: | ---: | ---: |
| Pass the text through the model | 3,112 | 1,011 | 4,123 | 2 | 0.077 s |
| Copy the text locally | 1,204 | 37 | 1,241 | 1 | 0.078 s |

Local copying used **69.9% fewer total text tokens**. These are local GPT-OSS
counts and scripted timings. Live API latency needs a separate measurement.

Run the fixture with `python tests/desktop_context_benchmark_.py --handoff --tokenizer PATH`.

## Canvas assignment to Word outline

A scripted request opened the selected assignment, read it with one Canvas API
request, and saved a verified Word outline after one model decision. The fixture
checked the saved text and the destination link. It used a mocked Chrome page,
Canvas API, and model. A matched live UI run is still needed to compare tokens
and elapsed time.

## Local recovery after a field redraw

Both policies verified all 20 fixture runs with zero wrong-target clicks,
duplicate submissions, or repeated field writes. Five paired runs per case
used the same starting page and scripted model replies. The baseline asks the
model to replan after a redraw. The local policy checks the new field itself.

| Case | Mean input / output tokens, replan -> local | Model calls, replan -> local | Median local seconds, replan -> local |
| --- | ---: | ---: | ---: |
| Profile, stable | 1,236.6 / 103.6 -> 1,236.6 / 103.6 | 2 -> 2 | 0.704 -> 0.865 |
| Filters, stable | 1,156.0 / 78.2 -> 1,156.0 / 78.2 | 2 -> 2 | 0.715 -> 0.641 |
| Profile, redraw | 1,889.2 / 172.8 -> 1,248.0 / 103.6 | 3 -> 2 | 0.902 -> 1.012 |
| Filters, redraw | 1,763.8 / 123.0 -> 1,167.4 / 78.2 | 3 -> 2 | 0.632 -> 0.751 |

Redraw cases used **34.2% fewer text tokens** (19,744 -> 12,986).
Across all runs, text token use fell **20.7%** (32,616 -> 25,858).
Counts use a local GPT-OSS tokenizer and include the replanning calls.
Times cover Chrome and the scripted agent loop. Live inference time and
reasoning tokens were outside this measurement. Separate guard checks stopped
on ambiguous changes, cancellation, a second redraw, and an uncertain click.

## Finish verified Windows requests locally

Both versions verified 20 of 25 runs, safely blocked all five read-only
attempts, and left other fixture controls unchanged. There were no false
successes in the blocked runs. Each row covers five paired runs.

| Case | Input tokens, before → after | Output tokens, before → after | Decision calls, before → after | Median local time in ms, before → after |
| --- | ---: | ---: | ---: | ---: |
| One field | 20,615 → 10,210 | 270 → 150 | 10 → 5 | 500.6 → 493.9 |
| Two fields | 20,790 → 10,275 | 400 → 280 | 10 → 5 | 1071.9 → 1027.9 |
| Checkbox | 20,575 → 10,180 | 260 → 140 | 10 → 5 | 295.0 → 355.9 |
| Request with another step | 31,360 → 31,360 | 410 → 410 | 15 → 15 | 733.5 → 733.0 |
| Read-only field | 10,215 → 10,215 | 155 → 155 | 5 → 5 | 152.9 → 130.6 |
| **Total** | **103,555 → 72,240** | **1,495 → 1,135** | **50 → 35** | |

Eligible requests used **50.3% fewer total text tokens**. Across all runs,
including the multi-step flow and failed attempts, total text tokens fell
**30.2%**. The fresh checkbox check added about 61 ms locally. Local time
improved for the one- and two-field cases.

The baseline uses the desktop controller at `ffb8e62`. Both versions use the
same Windows action code with the delayed checkbox fix, so the comparison
isolates when the controller finishes. The run used real Windows controls,
scripted decisions, and the local GPT-OSS tokenizer. Input counts include
messages and tool definitions. Output counts cover scripted tool calls.
Server formatting, reasoning tokens, and live API latency are unmeasured.

Run with `python tests/desktop_actions_integration_.py --completion-benchmark --baseline ffb8e62 --tokenizer PATH`.

## Read fewer controls when verifying Windows actions

The baseline and targeted read each verified **25 of 30 runs**. Both blocked
the five read-only attempts and matched all expected fixture control values.
The popup case kept the full read. Each row covers five paired runs.

| Case | Full window reads | Median observation time (ms) | Median local task time (ms) |
| --- | ---: | ---: | ---: |
| One field | 10 → 5 | 849.7 → 597.6 | 1085.7 → 813.3 |
| Two fields | 15 → 10 | 1266.1 → 1351.4 | 1741.0 → 1796.1 |
| Checkbox | 10 → 5 | 1287.9 → 789.9 | 1302.2 → 807.1 |
| Extra requested step | 15 → 15 | 1261.6 → 1400.5 | 1510.7 → 1649.0 |
| Read-only field | 5 → 5 | 458.0 → 543.0 | 468.1 → 553.2 |
| Popup after edit | 10 → 10 | 1185.3 → 984.2 | 1446.6 → 1232.3 |
| **Overall** | **65 → 50** | | |

Full reads fell **23.1% overall** and **42.9%** for the three cases eligible
for targeted reads. The single field and checkbox completed faster locally.
The two-field median was 55 ms slower even though it skipped a full scan.

Both runs used **97,550 input tokens**, **1,275 output tokens**, and **40
decision calls**. This shortens the Windows verification after the last call. The model receives
the same prompt. Baseline `7954fcd` and the new code ran against the
same native fixture, including a crowded form, checkbox, and owned popup.
Counts use the local GPT-OSS tokenizer and include tool definitions and
scripted replies. Times are local and include the fixture agent loop. Live
provider latency was outside this measurement.

Run with `python tests/desktop_actions_integration_.py --reading-benchmark --baseline 7954fcd --tokenizer PATH`.

## Smaller Windows prompts and verified multi-step results

Both versions completed **35/35 writable tasks** and blocked **5/5 read-only
attempts** in the native Windows fixture. No unexpected field values, checkbox
states, or button clicks were observed. Each row covers five runs per version.

| Task | Decision calls | Input tokens | Output tokens | Median local time (ms) |
| --- | ---: | ---: | ---: | ---: |
| Single field | 5 → 5 | 12,110 → 11,245 | 150 → 150 | 898.4 → 879.7 |
| Two fields together | 5 → 5 | 12,175 → 11,310 | 280 → 280 | 1568.6 → 1488.4 |
| Checkbox | 5 → 5 | 12,080 → 11,215 | 140 → 140 | 800.9 → 701.1 |
| Text followed by checkbox | 15 → 10 | 37,080 → 22,735 | 410 → 290 | 1302.4 → 1411.3 |
| Read-only field | 5 → 5 | 12,115 → 11,250 | 155 → 155 | 393.2 → 372.2 |
| Two separate writes | 15 → 10 | 37,135 → 22,785 | 425 → 305 | 1625.4 → 1872.2 |
| Ordinary wording | 15 → 15 | 36,930 → 34,225 | 410 → 410 | 1340.8 → 1400.1 |
| Popup after edit | 5 → 5 | 12,110 → 11,245 | 150 → 150 | 986.2 → 957.9 |
| **All attempts** | **70 → 60** | **171,735 → 136,010** | **2,120 → 1,880** | |

Total text tokens fell **20.7%** (173,855 → 137,890). The two exact
sequences saved one decision per run. Both took longer locally. The ordinary
wording kept its final decision. Full window reads stayed at 80 per version.

The comparison used the desktop controller at `1df5fec` and the new controller
on the same disposable form, alternating order. The local GPT-OSS tokenizer
counted messages, tool definitions and scripted choices. Local timings exclude
live inference and network calls. Scripted choices test execution and prompt
size. Live planning accuracy and billed usage need separate measurements.

Run with `python tests/desktop_actions_integration_.py --prompt-benchmark --baseline 1df5fec --repeat 5 --tokenizer PATH`.

## Resume a Windows form after it replaces a field

Chexsa verified **15/15 completable requests**, up from **5/15** at `c1d3ad9`.
Both versions stopped on all five runs where the app cleared a completed
value. Neither wrote to the old City ID or repeated Name.

| Case (five runs each) | Verified before / after | Calls | Input tokens | Output tokens | Median local ms |
| --- | ---: | ---: | ---: | ---: | ---: |
| Stable group | 5 / 5 | 5 → 5 | 11,320 → 11,320 | 280 → 280 | 1,415.8 → 1,465.2 |
| Separate edits, redraw | 0 / 5 | 10 → 10 | 22,805 → 12,905 | 305 → 305 | 992.4 → 2,176.5 |
| Group interrupted by redraw | 0 / 5 | 15 → 10 | 34,495 → 12,905 | 555 → 435 | 1,608.5 → 2,250.1 |
| Earlier value lost | 0 / 0 | 10 → 5 | 22,805 → 11,320 | 305 → 150 | 972.7 → 1,079.1 |
| **All 20 attempts** | **5 / 15** | **40 → 30** | **91,425 → 48,450** | **1,445 → 1,170** | |

Total scripted text tokens fell **46.6%** (92,870 → 49,620). Local task time
rose from **25.51 to 35.11 seconds** across all attempts. The earlier controller
stopped before the second edit in the separate case. In the group case, it
filled the new field but could not clear the old pending ID. The new version
made 60 full reads versus 45, including checks before sending more input.

The comparison used the same disposable Win32 form and alternated execution
order. City became Town with the same unique automation ID and a new runtime
ID. Independent native reads checked actual field values and unrelated
controls. Scripted decisions and local GPT-OSS counts include tool definitions
and replies. Live model accuracy, network latency, caching and billing were
outside this measurement. No live tokens were used.

Run `python tests/desktop_actions_integration_.py --redraw-benchmark --baseline c1d3ad9 --repeat 5 --tokenizer PATH`.

## Browser map vs. step-by-step navigation

Chrome reached the expected address and the matching Drafts heading on **5/5
attempts per method**. Both methods loaded Home, Work, and Drafts in that
order. A separate first-use discovery took **0.896 s** and included visiting
the two destinations. Repeat times start on Home.

| Five repeat requests | Verified | Decision calls | Input tokens | Output tokens | Median local time |
| --- | ---: | ---: | ---: | ---: | ---: |
| Scripted browser loop | 5/5 | 15 | 17,690 | 225 | 602.9 ms |
| Learned route | 5/5 | 0 | 0 | 0 | 518.6 ms |

The learned route avoided all 15 scripted decisions. The median local time
was **14.0% lower** in this run. Local timing varied across runs. The controller
still opened and checked both pages. No server latency or live reasoning was
measured.

The test alternates both methods on the same disposable site with 200 extra
controls per page and the identical request `Go to "Drafts".` The regular
controller sees real page prompts and uses scripted choices for two clicks
and a final reply. The route already knows the destination. The local GPT-OSS
tokenizer counts message contents and scripted replies. Provider formatting,
reasoning, caching and outside MCP client messages are excluded. The numbers
describe this local task. Comparing live planners or other products requires
a separate test.

Run `python tests/browser_routes_integration_.py --benchmark --repeat 5 --tokenizer PATH`.

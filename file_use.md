# What each file does

Start with [the terminal chat](cli_.py) or [the desktop app](app_.py).
Both send your request to an engine.

## Where to look first

| Folder or file | What it does |
| --- | --- |
| [`cli_.py`](cli_.py) | Reads a terminal message and sends it to the selected engine. |
| [`app_.py`](app_.py) and [`app_runtime_.py`](app_runtime_.py) | Show the chat window, save settings, and run tasks in the background. |
| [`voice_.py`](voice_.py) | Listens for Hey Chexsa and reads the engine's reply aloud. |
| [`mcp_server_.py`](mcp_server_.py) | Makes Chexsa tools available to other apps through MCP. |
| [`chexsa_engine/browser/`](chexsa_engine/browser/) | Reads pages, runs browser actions, and checks saved websites. |
| [`chexsa_engine/desktop/`](chexsa_engine/desktop/) | Reads Windows apps and carries out desktop actions. |
| [`plugins/`](plugins/) | Keeps Gmail and Canvas service code together. |
| [`tests/`](tests/) | Checks that the tools behave as expected. |
| [`chexsa_assets/`](chexsa_assets/) | Holds the Foxy, Fluffy, and Bruhhh artwork. |

## Inside the engines

| Start here | What it does |
| --- | --- |
| [`browser/agent_.py`](chexsa_engine/browser/agent_.py) | Runs a browser task from the first request through verification. |
| [`browser/browser_.py`](chexsa_engine/browser/browser_.py) | Opens Chrome and checks the exact element before acting. |
| [`browser/background_.py`](chexsa_engine/browser/background_.py) | Reads approved pages in a separate Chrome profile and saves reports. |
| [`browser/llm_.py`](chexsa_engine/browser/llm_.py) | Asks the model what to do and checks its reply. |
| [`desktop/desktop_agent_.py`](chexsa_engine/desktop/desktop_agent_.py) | Runs a Windows task one tool at a time. |
| [`desktop/desktop_.py`](chexsa_engine/desktop/desktop_.py) | Finds Windows controls and clicks or types into the chosen one. |
| [`desktop/visual_.py`](chexsa_engine/desktop/visual_.py) | Handles screenshot and pointer tools in Visual desktop mode. |
| [`observations_.py`](chexsa_engine/observations_.py) | Chooses what page context to send and tracks progress. |
| [`files_.py`](chexsa_engine/files_.py) | Reads, creates, edits, and verifies files directly. |
| [`task_metrics_.py`](chexsa_engine/task_metrics_.py) | Counts model calls, tokens, and task timing. |

## Service plugins

- [Gmail](plugins/gmail/) handles sign-in, search, drafts, and confirmed sending. See the [Gmail setup guide](plugins/gmail/GMAIL_SETUP_.md).
- [Canvas](plugins/canvas_.py) handles Canvas requests and assignment details.

## Setup and docs

| File | Simple purpose |
| --- | --- |
| `pyproject.toml` | Lists required libraries and makes the `chexsa` terminal command. |
| `.gitignore` | Keeps keys, installed libraries, caches, and local browser data out of Git. |
| `.env` (local only) | Stores your API key, model name, and API address. |
| `README.md` | Explains setup, commands, working features, and current limits. |
| `ARCHITECTURE.md` | Explains how the browser and desktop pieces connect. |
| `file_use.md` | This file: explains the purpose of each file. |
| `.github/workflows/ci.yml` | Runs unit tests and an isolated Chrome fixture in GitHub Actions. |
| `.github/workflows/release.yml` | Builds a Python package when a version tag is pushed. |

## Tests

| File | Simple purpose |
| --- | --- |
| `tests/test_agent_.py` | Checks the browser task loop and model action validation with fake replies. |
| `tests/test_browser_observation_.py` | Checks page reading, node identity, changes, search, clicks, and typing. |
| `tests/test_desktop_.py` | Checks Windows control selection, clicking, typing, and stale-target guards. |
| `tests/test_desktop_agent_.py` | Checks desktop model tools, task progress, word counts, limits, and CLI modes. |
| `tests/test_files_.py` | Checks file creation, saved contents, and protection against overwriting existing files. |
| `tests/test_app_runtime_.py` | Checks encrypted app settings and the Stop flag. |
| `tests/test_app_worker_.py` | Checks ordered background work, state reuse, and cancellation before a job. |
| `tests/test_app_cancel_.py` | Checks that a late model reply cannot act after Stop. |
| `tests/test_app_ui_.py` | Checks real Tk widgets, chat, Stop, dictation review, layout, and closing. |
| `tests/test_app_audio_.py` | Checks microphone parsing and stopped speech with fake audio. |
| `tests/test_voice_.py` | Checks wake phrases, spoken replies, agent selection, and cleanup with fake audio. |
| `tests/browser_changes_integration_.py` | Runs the new browser loop on a large local page in isolated Chrome. |
| `tests/browser_context_benchmark_.py` | Compares smaller browser views and optional MCP snapshots without live model calls. |
| `tests/test_browser_actions_.py` | Rejects invalid action groups and unbounded or unknown wait conditions. |
| `tests/browser_workflows_integration_.py` | Checks browser groups, interruptions, recovery, and token counts with fake model replies. |
| `tests/fixtures/browser_workflows_.html` | Provides disposable forms, duplicate controls, and delayed updates for Chrome checks. |
| `tests/desktop_actions_integration_.py` | Manually tests real disposable Windows controls and a temporary Word document. |

`.venv/`, `.chexsa/`, `__pycache__/`, `build/`, `dist/`, and `*.egg-info/` are local
runtime or generated folders, not extra implementations. Do not put API keys in docs.

## Run voice

Install the optional microphone support:

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[voice]"
```

Desktop mode:

```powershell
.\.venv\Scripts\python.exe voice_.py
```

Browser mode:

```powershell
.\.venv\Scripts\python.exe voice_.py browser
```

Say **Hey Chexsa**, wait for the greeting, then give a request. You can also say
**Hey Chexsa, open YouTube** in one sentence when running browser mode.
Chexsa acknowledges the request, runs the selected agent, and speaks its result.

Say **Hey Chexsa, stop** or press **Ctrl+C** to close it. During a running task,
Ctrl+C cancels that task; voice then returns to listening.

- You choose browser or desktop mode at startup; there is no automatic mode choice yet.
- Speech recognition sends recordings to Google's speech service and needs internet.
- The wake phrase is detected from transcribed speech, not by an offline wake-word detector.
- Windows speaks fixed greetings and acknowledgments without an AI model call.
- Agent tasks use your existing model settings and API quota, like terminal tasks.
- Listening pauses during speech and task execution. Spoken stop commands work while listening.
- Voice must be running to hear the wake phrase; it does not start with Windows.

## Create a file without opening an editor

Start desktop mode with `python cli_.py`. For example:

- `Create fibonacci.py with a function that returns the first 10 Fibonacci numbers.`
- `Create notes.txt containing Hello Mashrafee.`
- `Create a Markdown file called ideas.md with my project ideas.`
- `Create ai_essay.docx with a short essay about AI in education.`

The model chooses the path and text. [The file engine](chexsa_engine/files_.py) creates and saves the file.
Relative paths go inside the repository's `output/` folder. You can also request
an absolute path. Chexsa reads the contents back before reporting success.
Existing files are never overwritten, and generated code is not executed.
Python files receive a syntax check. A `.docx` file is a real Word document, with
each line saved as a paragraph; no Word installation is needed to create it.
Other Office formats and images need different tools.

When a save is the final requested step, Chexsa reports the saved paths immediately
after verification. Requests for more files or actions can continue before finishing.

"""Read approved websites in Chexsa's own browser profile."""

import json
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

from unicodedata import normalize
from urllib.parse import unquote, urlsplit, urlunsplit
from uuid import uuid4

from playwright.sync_api import Error

from chexsa_engine.browser.browser_ import background_tab
from app_runtime_ import check_cancelled, settings_path
from chexsa_engine.task_metrics_ import measure_task, record_outcome


def watch_name(name):
    """Turn '  PSE  440 ' into the saved display name 'PSE 440'."""
    name = " ".join(normalize("NFKC", name).split())
    if not name or len(name) > 80 or "|" in name or any(not char.isprintable() for char in name):
        raise ValueError("Give a short source name, such as PSE 440.")
    return name


def watch_database(state):
    """Open the small local store shared by background checks in this account."""
    path = Path(state.get("_background_db") or settings_path().with_name("background.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=2)
    try:
        connection.execute("CREATE TABLE IF NOT EXISTS watches (id TEXT PRIMARY KEY, data BLOB)")
    except sqlite3.Error:
        connection.close()
        raise
    return connection


def watch_key(name):
    """Use the same lookup key for PSE 440 and pse 440."""
    return sha256(watch_name(name).casefold().encode()).hexdigest()


def encode_watch(watch):
    """Ask Windows to protect saved URLs and reports for this account."""
    import win32crypt

    return win32crypt.CryptProtectData(json.dumps(watch).encode(), "Chexsa background",
                                       None, None, None, 1)


def decode_watch(data):
    """Read a saved source using the same Windows account that stored it."""
    import win32crypt

    return json.loads(win32crypt.CryptUnprotectData(data, None, None, None, 1)[1])


def save_watch(name, url, state):
    """Save one explicitly chosen URL. Keep an existing name tied to its source."""
    name = watch_name(name)
    url = approved_link(url, source_origin(url))
    watch = {"name": name, "url": url, "id": uuid4().hex}
    with closing(watch_database(state)) as database, database:
        try:
            database.execute("INSERT INTO watches VALUES (?, ?)", (watch_key(name), encode_watch(watch)))
        except sqlite3.IntegrityError:
            raise ValueError("That source name is already saved. Forget it before changing its URL.") from None
    return watch


def get_watch(name, state):
    """Look up the source the user saved under this name."""
    with closing(watch_database(state)) as database:
        row = database.execute("SELECT data FROM watches WHERE id = ?", (watch_key(name),)).fetchone()
    if row is None:
        raise ValueError("No source has that name. Save it with /watch NAME | URL first.")
    return decode_watch(row[0])


def list_watches(state):
    """Show the saved sources in name order."""
    with closing(watch_database(state)) as database:
        rows = database.execute("SELECT data FROM watches").fetchall()
    return sorted((decode_watch(row[0]) for row in rows), key=lambda watch: watch["name"].casefold())


def forget_watch(name, state):
    """Remove a saved source when asked."""
    with closing(watch_database(state)) as database, database:
        return database.execute("DELETE FROM watches WHERE id = ?", (watch_key(name),)).rowcount == 1


def detail_prefix(prefix):
    """Require an explicit folder path, such as /courses/440/assignments/."""
    segments = prefix.split("/")
    if (
        not prefix.startswith("/") or not prefix.endswith("/") or len(prefix) > 300
        or any(not part or part in {".", ".."} for part in segments[1:-1])
        or not all(re.fullmatch(r"[a-zA-Z0-9_.~-]+", part) for part in segments[1:-1])
        or len(segments) < 3 or not segments[1]
    ):
        raise ValueError("Give a site folder path, such as /courses/440/assignments/.")
    return prefix


def detail_link(url, origin, prefix):
    """Keep follow-up checks inside the approved site and folder."""
    url = approved_link(url, origin)
    if url is None:
        return None
    path = urlsplit(url).path
    decoded = unquote(path)
    if (
        not path.startswith(prefix) or not path[len(prefix):]
        or any(segment in {".", ".."} for segment in decoded.split("/"))
        or decoded.count("/") != path.count("/")
        or "%" in decoded or chr(92) in decoded
    ):
        return None
    return url


def update_watch(name, state, change):
    """Update a saved source in one transaction, keeping concurrent edits intact."""
    with closing(watch_database(state)) as database, database:
        database.execute("BEGIN IMMEDIATE")
        key = watch_key(name)
        row = database.execute("SELECT data FROM watches WHERE id = ?", (key,)).fetchone()
        if row is None:
            raise ValueError("No source has that name. Save it with /watch NAME | URL first.")
        watch = decode_watch(row[0])
        change(watch)
        database.execute("UPDATE watches SET data = ? WHERE id = ?", (encode_watch(watch), key))
    return watch


def save_details(name, prefix, state):
    """Remember an approved folder, or use 'off' to stop following detail links."""
    prefix = "" if prefix.casefold() == "off" else detail_prefix(prefix)
    return update_watch(name, state, lambda watch: watch.update(details=prefix))


def save_report(watch, state, report, checked_at, items=(), *, truncated=False):
    """Keep the last good report. Ignore a run whose source was changed meanwhile."""
    def save(current):
        if (
            (current.get("id"), current["url"], current.get("details"))
            != (watch.get("id"), watch["url"], watch.get("details"))
            or current.get("report_at", 0) > checked_at
        ):
            return
        if not truncated and items:
            prior = current.get("items")
            if prior is not None:
                added, updated = agenda_changes(prior, items)
                current["changes"] = {"added": added, "updated": updated}
            current["items"] = items
        else:
            current.pop("changes", None)
        current.update(report=report, report_at=checked_at)

    try:
        update_watch(watch["name"], state, save)
    except ValueError:
        # A source can be removed while Chrome is still reading it.
        return


def agenda_changes(previous, current):
    """Compare item evidence without guessing that unseen work was completed."""
    before = {(item["url"], item["label"]): item for item in previous}
    added, updated = [], []
    for item in current:
        key = (item["url"], item["label"])
        if key not in before:
            added.append(item)
        elif item != before[key]:
            updated.append(item)
    return added, updated


def format_changes(watch):
    """Show new and changed work from the latest comparable checks."""
    changes = watch.get("changes")
    if changes is None:
        return "Two full checks with visible work are needed to show changes."
    lines = []
    for title, key in (("New items", "added"), ("Updated items", "updated")):
        if changes[key]:
            lines.append(title)
            for item in changes[key][:12]:
                extra = " | ".join(value for value in (item["due"], item["status"]) if value)
                lines.extend([f"- {item['label']}" + (f" | {extra}" if extra else ""), f"  {item['url']}"])
            if len(changes[key]) > 12:
                lines.append(f"  {len(changes[key]) - 12} more.")
    return "\n".join(lines) or "No new or updated work was visible."


WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def schedule_time(value):
    """Read a weekly time such as 'Mon 09:00' in this machine's local time."""
    parts = value.casefold().split()
    if len(parts) == 2 and parts[0] in WEEKDAYS:
        hours = re.fullmatch(r"([01][0-9]|2[0-3]):([0-5][0-9])", parts[1])
        if hours:
            return WEEKDAYS.index(parts[0]), int(hours[1]) * 60 + int(hours[2])
    raise ValueError("Use a weekday and a 24-hour time, such as Mon 09:00.")


def next_weekly(day, minute, after):
    """Find the next local occurrence strictly after a given time."""
    local = datetime.fromtimestamp(after)
    candidate = (local + timedelta(days=(day - local.weekday()) % 7)).replace(
        hour=minute // 60, minute=minute % 60, second=0, microsecond=0,
    )
    if candidate.timestamp() <= after:
        candidate += timedelta(days=7)
    return candidate.timestamp()


def save_weekly(name, value, state, *, now=None):
    """Save a weekly instruction for a source the user has already approved."""
    day, minute = schedule_time(value)
    now = datetime.now().timestamp() if now is None else now
    schedule = {"day": day, "minute": minute, "next": next_weekly(day, minute, now)}
    return update_watch(name, state, lambda watch: watch.update(schedule=schedule))


def stop_weekly(name, state):
    """Turn off a weekly check and leave its saved source and report available."""
    return update_watch(name, state, lambda watch: watch.pop("schedule", None))


def format_schedule(watch):
    """Show when a scheduled source will next become due on this laptop."""
    schedule = watch["schedule"]
    when = datetime.fromtimestamp(schedule["next"]).strftime("%a %Y-%m-%d %H:%M")
    return f"{watch['name']}: {when} local time"


def claim_weekly(watch, state, now):
    """Reserve a due check once, even when two app processes see the same schedule."""
    claimed = False

    def claim(current):
        nonlocal claimed
        schedule = current.get("schedule")
        if (
            current.get("id") != watch.get("id") or schedule is None
            or schedule != watch.get("schedule") or schedule["next"] > now
        ):
            return
        current["schedule"] = {
            **schedule, "next": next_weekly(schedule["day"], schedule["minute"], now),
        }
        claimed = True

    try:
        current = update_watch(watch["name"], state, claim)
    except ValueError:
        return None
    return current if claimed else None


def source_origin(url):
    """Return the site a check may read, such as ('https', 'example.test', 443)."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise ValueError("Give a full http or https page URL.")
    if any(char.isspace() or ord(char) < 32 for char in url) or "\\" in url:
        raise ValueError("Give a full http or https page URL.")
    try:
        address = urlsplit(url)
        port = address.port
        host = address.hostname
    except ValueError:
        raise ValueError("Give a valid website address.") from None
    if (
        address.scheme not in ("http", "https")
        or not host or address.username is not None or address.password is not None
        or port == 0
    ):
        raise ValueError("Give a web page URL without embedded credentials.")
    return address.scheme, host.casefold(), port or (443 if address.scheme == "https" else 80)


def open_source(page, url):
    """Open an approved page and check that it did not lead to another site."""
    origin = source_origin(url)
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=15000)
        if source_origin(page.url) != origin:
            raise RuntimeError("The page redirected to a different site. Check the source or sign in first.")
    except (Error, ValueError):
        raise RuntimeError("Could not open the approved page in the background browser.") from None

    if response is None or not response.ok:
        if response is not None and response.status in (401, 403):
            raise RuntimeError("This page needs access. Sign in with Chexsa's background profile.")
        raise RuntimeError("The approved page did not load successfully.")
    if page.locator('input[type="password"]:visible').count():
        raise RuntimeError("This page is asking you to sign in to the background profile.")
    return page.url


def sign_in_background(url, *, wait=input, profile=None):
    """Let the user sign in to the dedicated profile using a visible window."""
    source_origin(url)
    with background_tab(visible=True, profile=profile) as page:
        # Normal sign-in can temporarily use another site, such as a school login.
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=15000)
        except Error:
            raise RuntimeError("Could not open the sign-in page.") from None
        wait("Sign in in the Chrome window, then return here and press Enter: ")
    return "Background profile closed. Run a check to verify access."


def approved_link(url, origin):
    """Keep only links on the approved site and drop in-page fragments."""
    try:
        if source_origin(url) != origin:
            return None
    except ValueError:
        return None
    address = urlsplit(url)
    return urlunsplit(address._replace(fragment=""))


def install_read_rules(page, origin):
    """Block write methods and main-page navigation to unapproved sites."""
    def intercept(route):
        request = route.request
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            route.abort()
            return
        if request.is_navigation_request() and request.resource_type == "document":
            if approved_link(request.url, origin) is None:
                route.abort()
                return
        route.continue_()

    page.context.route("**/*", intercept)
    # WebSocket messages use a separate channel from normal page requests.
    page.context.route_web_socket("**/*", lambda socket: socket.close())


def read_source(page, origin):
    """Read a bounded piece of the current page and keep its visible same-site links."""
    address = approved_link(page.url, origin)
    if address is None:
        raise RuntimeError("The open page is outside the approved site.")
    reading = page.evaluate("""() => {
        const visible = element => element.getClientRects().length
            && getComputedStyle(element).visibility === 'visible';
        const root = [...document.querySelectorAll('main, [role=main]')].find(visible)
            || document.body;
        const links = [];
        for (const anchor of root.querySelectorAll('a[href]')) {
            if (!visible(anchor)) continue;
            const label = anchor.innerText.trim();
            if (!label) continue;
            const row = anchor.closest('li, tr, article, [role=row], [role=listitem]');
            const area = row && root.contains(row) ? row : null;
            const times = area ? [...area.querySelectorAll('time[datetime]')] : [];
            links.push({
                label: label.slice(0, 250),
                url: anchor.href,
                nearby: area ? area.innerText.slice(0, 900) : '',
                times: times.filter(visible).slice(0, 4).map(time => ({
                    value: time.dateTime.slice(0, 60),
                    label: time.innerText.slice(0, 200),
                    context: time.parentElement.innerText.trim().slice(0, 250),
                })),
            });
            if (links.length === 100) break;
        }
        const content = root.innerText.trim();
        return {
            title: document.title.slice(0, 200),
            text: content.slice(0, 14000),
            truncated: content.length > 14000 || links.length === 100,
            links,
        };
    }""")
    # The site may navigate while its visible text is being read.
    if approved_link(page.url, origin) != address:
        raise RuntimeError("The page changed while being read. Run the check again.")
    links, seen = [], set()
    for link in reading["links"]:
        url = approved_link(link["url"], origin)
        if url is None or (url, link["label"]) in seen:
            continue
        seen.add((url, link["label"]))
        links.append({**link, "url": url})
    return {**reading, "url": address, "links": links}


def instruction_excerpt(text):
    """Keep a short excerpt beneath an explicit instructions or submission heading."""
    lines = evidence_lines(text)
    headings = {"instructions", "submission instructions", "what to submit", "submission type"}
    for index, line in enumerate(lines):
        label, _, rest = line.partition(":")
        if label.strip().casefold() not in headings:
            continue
        excerpt = [rest.strip()]
        for follower in lines[index + 1:index + 4]:
            if follower.partition(":")[0].strip().casefold() in headings | {"status", "due", "deadline"}:
                break
            excerpt.append(follower)
        text = " ".join(part for part in excerpt if part)
        if text:
            return text[:600]
    return ""


def read_details(page, origin, prefix, items, state):
    """Read up to four approved task pages and keep each result tied to its link."""
    results = {}
    for group in agenda_groups(items).values():
        for item in group:
            if item["status"] in {"submitted", "completed"}:
                continue
            link = detail_link(item["url"], origin, prefix)
            if link is None or link in results:
                continue
            if len(results) == 4:
                return results
            check_cancelled(state)
            try:
                open_source(page, link)
                if detail_link(page.url, origin, prefix) != link:
                    raise RuntimeError("The detail page redirected.")
                reading = read_source(page, origin)
            except (RuntimeError, Error):
                results[link] = None
                continue
            results[link] = instruction_excerpt(reading["text"])
    check_cancelled(state)
    return results


def check_source(url, state, *, details=""):
    """Read one source in its own headless browser and close it when done."""
    origin = source_origin(url)
    check_cancelled(state)
    try:
        with background_tab(profile=state.get("_profile")) as page:
            install_read_rules(page, origin)
            open_source(page, url)
            check_cancelled(state)
            reading = read_source(page, origin)
            check_cancelled(state)
            if details:
                reading["details"] = read_details(page, origin, details, agenda_items(reading), state)
    except Error:
        raise RuntimeError("Could not read the page in the background browser. Close any background sign-in window and try again.") from None
    return reading


def evidence_lines(text):
    """Split visual lines and table cells without joining their labels."""
    return [line.strip() for line in text.replace(chr(9), chr(10)).splitlines() if line.strip()]


def item_status(text):
    """Read an explicit status line, such as 'Status: Missing'."""
    states = {"missing", "overdue", "not submitted", "submitted", "completed"}
    for line in evidence_lines(text):
        label = line.casefold()
        if label.startswith("status:"):
            label = label.partition(":")[2].strip()
        if label in states:
            return label
    return ""


def due_label(text):
    """Keep the source's time wording. Example: 'Due Nov 30 at 11:59 PM'."""
    for line in evidence_lines(text):
        if re.fullmatch(r"(?:due|deadline)[: ]+.+", line, re.IGNORECASE):
            return line[:200]
    return ""


def due_timestamp(times):
    """Use a time for sorting only when the page labels it due and gives its time zone."""
    matches = set()
    for time in times:
        if not due_label(time["context"]):
            continue
        try:
            value = datetime.fromisoformat(time["value"])
        except ValueError:
            continue
        if value.tzinfo is not None:
            matches.add(value)
    return next(iter(matches)).isoformat() if len(matches) == 1 else ""


def agenda_items(reading):
    """Turn rows with deadline or status evidence into sourced work items."""
    items, seen = [], set()
    for link in reading["links"]:
        status = item_status(link["nearby"])
        due = due_label(link["nearby"])
        stamp = due_timestamp(link.get("times", []))
        if (not status and not due and not stamp) or link["url"] == reading["url"]:
            continue
        key = (link["url"], link["label"])
        if key in seen:
            continue
        seen.add(key)
        items.append({"label": link["label"], "url": link["url"], "status": status,
                      "due": due, "timestamp": stamp})
    return items


def agenda_groups(items, now=None):
    """Separate overdue, upcoming, completed, and unsorted page items."""
    now = now or datetime.now().astimezone()
    groups = {"Overdue or missing": [], "Due next": [], "Other visible items": [], "Completed": []}
    for item in items:
        status = item["status"]
        stamp = datetime.fromisoformat(item["timestamp"]) if item["timestamp"] else None
        if status in {"submitted", "completed"}:
            group = "Completed"
        elif status in {"overdue", "missing"} or (
            status == "not submitted" and stamp is not None and stamp < now
        ):
            group = "Overdue or missing"
        elif stamp is not None and stamp >= now:
            group = "Due next"
        else:
            group = "Other visible items"
        groups[group].append(item)
    groups["Due next"].sort(key=lambda item: datetime.fromisoformat(item["timestamp"]))
    return groups


def format_agenda(reading, items):
    """Show the work first, with each item's own link and original deadline."""
    lines = [reading["title"] or "Background check", reading["url"]]
    for heading, group in agenda_groups(items).items():
        if not group:
            continue
        lines.extend(["", heading])
        for item in group[:12]:
            summary = " | ".join(value for value in (item["label"], item["due"], item["status"]) if value)
            lines.extend([f"- {summary}", f"  {item['url']}"])
            details = reading.get("details", {})
            if item["url"] in details:
                excerpt = details[item["url"]]
                if excerpt:
                    lines.append(f"  From the instructions: {excerpt}")
                elif excerpt is None:
                    lines.append("  The detail page could not be read.")
                else:
                    lines.append("  No labeled instructions were visible on the detail page.")
        if len(group) > 12:
            lines.append(f"  {len(group) - 12} more items in this group.")
    if any(not item["status"] for item in items):
        lines.extend(["", "Some items have no visible completion status."])
    if reading["truncated"]:
        lines.extend(["", "The report shows only part of this page."])
    return "\n".join(lines)


def format_source(reading):
    """Show the visible text and where it came from, even without an AI model."""
    lines = [reading["title"] or "Background check", reading["url"], ""]
    lines.append(reading["text"][:4000] or "No readable text was visible.")
    if reading["links"]:
        lines.extend(["", "Links from the page"])
        lines.extend(f"{link['label']} - {link['url']}" for link in reading["links"][:15])
    if reading["truncated"] or len(reading["text"]) > 4000 or len(reading["links"]) > 15:
        lines.extend(["", "The report shows only part of this page."])
    return "\n".join(lines)


def resolve_source(target, state):
    """Use a supplied URL or look up an explicitly saved name."""
    if target.casefold().startswith(("https://", "http://")):
        source_origin(target)
        return target
    return get_watch(target, state)["url"]


def report_source(url, state, watch=None):
    """Read and report one specific source, saving the result for named checks."""
    url = watch["url"] if watch else url
    details = watch.get("details", "") if watch else ""
    with measure_task(state):
        reading = check_source(url, state, details=details) if details else check_source(url, state)
        items = agenda_items(reading)
        report = format_agenda(reading, items) if items else format_source(reading)
        check_cancelled(state)
        if watch is not None:
            save_report(watch, state, report, datetime.now().timestamp(), items, truncated=reading["truncated"])
        record_outcome("verified")
        return report


def run_due(state, *, now=None):
    """Run the oldest due source once. A failed check can be run manually."""
    now = datetime.now().timestamp() if now is None else now
    watches = list_watches(state)
    due = sorted(
        (watch for watch in watches if watch.get("schedule", {}).get("next", now + 1) <= now),
        key=lambda watch: watch["schedule"]["next"],
    )
    for watch in due:
        check_cancelled(state)
        claimed = claim_weekly(watch, state, now)
        if claimed is not None:
            return report_source(claimed["url"], state, claimed)
    return "No weekly check is due."


def run_background(message, state):
    """Handle an explicit check or sign-in command. Example: /check https://example.test/work."""
    parts = message.strip().split(maxsplit=1)
    if len(parts) == 2 and parts[0].casefold() == "/watch":
        name, separator, url = parts[1].partition("|")
        if not separator:
            raise ValueError("Use /watch NAME | URL.")
        watch = save_watch(name, url.strip(), state)
        return f"Saved {watch['name']}. Use /check {watch['name']} when ready."
    if len(parts) == 2 and parts[0].casefold() == "/details":
        name, separator, prefix = parts[1].partition("|")
        if not separator:
            raise ValueError("Use /details NAME | /folder/ or /details NAME | off.")
        watch = save_details(name, prefix.strip(), state)
        return f"Detail reading {'enabled' if watch['details'] else 'disabled'} for {watch['name']}."
    if len(parts) == 2 and parts[0].casefold() == "/changes":
        return format_changes(get_watch(parts[1], state))
    if len(parts) == 2 and parts[0].casefold() == "/last":
        watch = get_watch(parts[1], state)
        if "report" not in watch:
            return "This source does not have a saved report yet."
        checked = datetime.fromtimestamp(watch["report_at"]).strftime("%Y-%m-%d %H:%M local time")
        return f"Saved report from {checked}\n\n{watch['report']}"
    if len(parts) == 2 and parts[0].casefold() == "/weekly":
        name, separator, value = parts[1].partition("|")
        if not separator:
            raise ValueError("Use /weekly NAME | Mon 09:00.")
        watch = save_weekly(name, value, state)
        return f"Weekly check saved. Next due: {format_schedule(watch)}."
    if len(parts) == 2 and parts[0].casefold() == "/unschedule":
        stop_weekly(parts[1], state)
        return "Weekly check removed."
    if message.strip().casefold() == "/run-due":
        return run_due(state)
    if message.strip().casefold() == "/schedule":
        return "\n".join(
            format_schedule(watch) for watch in list_watches(state) if "schedule" in watch
        ) or "No weekly checks saved."
    if message.strip().casefold() == "/watches":
        return "\n".join(watch["name"] for watch in list_watches(state)) or "No saved sources."
    if len(parts) == 2 and parts[0].casefold() == "/forget-watch":
        return "Source removed." if forget_watch(parts[1], state) else "No source has that name."
    if len(parts) == 2 and parts[0].casefold() in ("/check", "check"):
        target = parts[1]
        watch = None if target.casefold().startswith(("https://", "http://")) else get_watch(target, state)
        return report_source(target, state, watch)
    if len(parts) == 2 and parts[0].casefold() == "/signin":
        if not state.get("_interactive_signin"):
            return "Run chexsa background in a terminal and use /signin there."
        return sign_in_background(resolve_source(parts[1], state), profile=state.get("_profile"))
    return "Use /check followed by a full page URL, or /signin followed by the site URL."

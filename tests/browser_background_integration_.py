"""Run real background Chrome checks against local websites only."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from wsgiref.simple_server import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from chexsa_engine.browser import background_


PAGES = {
    "/projects": """
        <title>Example projects</title>
        <main><table>
          <tr><th>Project</th><th>Deadline</th><th>Status</th></tr>
          <tr><td><a href="/project/draft">Draft plan</a></td>
              <td>Deadline: March 3</td><td>Completed</td></tr>
          <tr><td><a href="/project/map">Site map</a></td>
              <td>Due <time datetime="2099-03-10T10:00:00+00:00">March 10</time></td>
              <td>Not submitted</td></tr>
        </table></main>
    """,
    "/course/work": """
        <title>Example course</title>
        <main><h1>Assignments</h1><ul>
          <li><a href="/course/work/essay">Field Notes</a>
              <div>Due Nov 20</div><div>Status: Missing</div></li>
          <li><a href="/course/work/reading">Reading Summary</a>
              <div>Due <time datetime="2099-12-10T17:00:00-06:00">Dec 10</time></div></li>
          <li><a href="/course/work/secret" style="visibility: hidden">Hidden Task</a>
              <div>Due Nov 29</div></li>
        </ul></main>
    """,
    "/course/work/essay": """
        <title>Field Notes</title>
        <main><h1>Field Notes</h1>
        <h2>What to submit</h2><p>Upload one PDF with two examples.</p></main>
    """,
    "/course/work/reading": """
        <title>Reading Summary</title>
        <main><h1>Reading Summary</h1><p>Instructions: Submit two paragraphs.</p></main>
    """,
}


def fixture_site(environ, respond):
    """Serve fake pages and nothing from the internet."""
    path = environ["PATH_INFO"]
    page = PAGES.get(path)
    headers = [("Content-Type", "text/html; charset=utf-8")]
    if path == "/sign-in-fixture":
        headers.append(("Set-Cookie", "fixture-session=yes; Max-Age=3600; Path=/; HttpOnly"))
        page = "<main>Fake session ready</main>"
    if path == "/private-fixture":
        page = (
            "<main>Private fixture report</main>"
            if "fixture-session=yes" in environ.get("HTTP_COOKIE", "")
            else "<main><input type='password' aria-label='Password'></main>"
        )
    respond("200 OK" if page else "404 Not Found", headers)
    return [(page or "Page not found").encode()]


def check_course(url, state):
    """Use a named source to verify due dates, status, exact links, and instructions."""
    source = f"{url}/course/work"
    background_.run_background(f"/watch Example Course | {source}", state)
    background_.run_background("/details Example Course | /course/work/", state)
    report = background_.run_background("Check Example Course", state)
    assert "Overdue or missing" in report and "Field Notes | Due Nov 20 | missing" in report, report
    assert "Due next" in report and "Reading Summary | Due Dec 10" in report, report
    assert f"{source}/essay" in report and "Upload one PDF with two examples." in report, report
    assert "Hidden Task" not in report
    assert state["last_metrics"]["model_calls"] == 0


def check_projects(url, state):
    """Read a different site layout through the same browser reader."""
    source = f"{url}/projects"
    report = background_.run_background(f"/check {source}", state)
    assert "Completed" in report and "Draft plan | Deadline: March 3 | completed" in report, report
    assert "Due next" in report and "Site map | Due March 10 | not submitted" in report, report
    assert f"{url}/project/map" in report
    assert state["last_metrics"]["model_calls"] == 0


def check_profile(url, state):
    """A saved fake cookie survives closing Chrome and stays in its own profile."""
    private = f"{url}/private-fixture"
    try:
        background_.run_background(f"/check {private}", state)
    except RuntimeError as error:
        assert "sign in" in str(error)
    else:
        raise AssertionError("The signed-out fixture was accepted.")

    with background_.background_tab(profile=state["_profile"]) as page:
        page.goto(f"{url}/sign-in-fixture")
    report = background_.run_background(f"/check {private}", state)
    assert "Private fixture report" in report, report


def check_saved_and_scheduled_report(state):
    """A due run writes a report once and the report can be read after restart."""
    name = "Example Course"
    watch = background_.save_weekly(name, "Mon 09:00", state, now=datetime.now().timestamp())
    due_at = watch["schedule"]["next"]
    report = background_.run_due(state, now=due_at)
    assert "Field Notes" in report and "Upload one PDF" in report, report
    assert background_.run_due(state, now=due_at) == "No weekly check is due."
    restarted = {"_background_db": state["_background_db"]}
    assert report in background_.run_background(f"/last {name}", restarted)
    assert background_.run_background(f"/changes {name}", restarted) == "No new or updated work was visible."


def check_idle_connection(server):
    """An unused Chrome connection must not block a second request during a profile restart."""
    from http.client import HTTPConnection
    from socket import create_connection

    host, port = server.server_address
    with create_connection((host, port), timeout=3):
        client = HTTPConnection(host, port, timeout=3)
        try:
            client.request("GET", "/projects")
            response = client.getresponse()
            assert response.status == 200 and b"Example projects" in response.read()
        finally:
            client.close()


def main():
    """Run with a fresh temporary Chrome profile and local watch database."""
    with (
        TemporaryDirectory() as directory,
        ThreadPoolExecutor(max_workers=8) as workers,
        make_server("127.0.0.1", 0, fixture_site) as server,
    ):
        def respond(connection, address):
            """Keep a speculative connection off the main loop and close it if it stays idle."""
            try:
                connection.settimeout(6)
                server.finish_request(connection, address)
            except TimeoutError:
                pass  # No HTTP request arrived on this connection.
            except OSError:
                server.handle_error(connection, address)
            finally:
                server.shutdown_request(connection)

        # Chrome can reserve a connection before it needs it. Serve other tabs meanwhile.
        server.process_request = lambda connection, address: workers.submit(respond, connection, address)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            root = Path(directory)
            state = {"_profile": root / "chrome", "_background_db": root / "watch.sqlite3"}
            url = f"http://127.0.0.1:{server.server_port}"
            check_idle_connection(server)
            check_course(url, state)
            check_projects(url, state)
            check_profile(url, state)
            check_saved_and_scheduled_report(state)
        finally:
            server.shutdown()
            thread.join(timeout=5)
    print("Background Chrome fixture checks passed.")


if __name__ == "__main__":
    main()

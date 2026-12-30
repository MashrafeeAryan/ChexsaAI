"""Start a real MCP subprocess and try it with disposable files."""

import asyncio
from importlib.util import find_spec
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import FunctionTestCase, TestSuite, skipUnless


async def exercise(folder, check):
    """Connect as a real MCP client and give the test a session."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    script = Path(__file__).resolve().parents[1] / "mcp_server_.py"
    params = StdioServerParameters(
        command=sys.executable, args=[str(script), "--folder", str(folder)],
    )
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            await check(session)


def test_read_section_and_folder_boundary():
    """Read one function and block paths outside the chosen folder."""
    with TemporaryDirectory() as directory:
        outside = Path(directory)
        folder = outside / "shared"
        folder.mkdir()
        (folder / "example.py").write_text("def fib(n):\n    return n\n", encoding="utf-8")
        (outside / "private.txt").write_text("Private fixture", encoding="utf-8")

        async def check(session):
            """Use MCP for both the read and the rejected requests."""
            tools = await session.list_tools()
            assert "read_section" in {tool.name for tool in tools.tools}
            result = await session.call_tool("read_section", {"path": "example.py", "query": "fib"})
            assert not result.isError
            assert result.structuredContent["text"] == "def fib(n):\n    return n"
            for path in ("../private.txt", str(outside / "private.txt"), "example.py:other"):
                denied = await session.call_tool("read_section", {"path": path})
                assert denied.isError and "Private fixture" not in str(denied.content)

        asyncio.run(asyncio.wait_for(exercise(folder, check), timeout=25))



def test_create_file_keeps_existing_content():
    """The client can save a verified file and cannot overwrite it."""
    with TemporaryDirectory() as directory:
        folder = Path(directory)

        async def check(session):
            """Try the same name twice."""
            args = {"path": "notes.txt", "content": "First note"}
            result = await session.call_tool("create_file", args)
            assert not result.isError, result.content
            assert result.structuredContent == {"path": "notes.txt", "saved": True}
            denied = await session.call_tool("create_file", {**args, "content": "Second note"})
            assert denied.isError
            assert (folder / "notes.txt").read_text(encoding="utf-8") == "First note"

        asyncio.run(asyncio.wait_for(exercise(folder, check), timeout=25))



def test_edit_requires_current_file_version():
    """A small edit succeeds once and a stale version cannot change the file."""
    with TemporaryDirectory() as directory:
        folder = Path(directory)
        path = folder / "fib.py"
        path.write_text("def fib(n):\n    return n\n", encoding="utf-8")

        async def check(session):
            """Read the version, edit, and try to reuse the old version."""
            read = await session.call_tool("read_section", {"path": "fib.py", "query": "fib"})
            args = {"path": "fib.py", "old": "return n", "new": "return n + 1",
                    "version": read.structuredContent["version"]}
            edit = await session.call_tool("edit_file", args)
            assert not edit.isError, edit.content
            stale = await session.call_tool("edit_file", {**args, "new": "return 0"})
            assert stale.isError and "changed since" in str(stale.content)
            assert path.read_text(encoding="utf-8") == "def fib(n):\n    return n + 1\n"

        asyncio.run(asyncio.wait_for(exercise(folder, check), timeout=25))



def test_copy_word_section_without_returning_its_text():
    """One MCP call copies the right section and returns only the save result."""
    from docx import Document

    with TemporaryDirectory() as directory:
        folder = Path(directory)
        report = Document()
        report.add_heading("Conclusion", level=1)
        report.add_paragraph("The report's fixture conclusion.")
        report.add_heading("Appendix", level=1)
        report.add_paragraph("Leave this in the report.")
        report.save(folder / "report.docx")

        async def check(session):
            """Check the receipt and the file saved by the tool."""
            result = await session.call_tool("copy_text", {
                "source": "report.docx", "destination": "summary.txt",
                "section": "Conclusion",
            })
            assert not result.isError, result.content
            assert result.structuredContent == {"path": "summary.txt", "saved": True}
            assert "fixture conclusion" not in str(result.content)
            assert (folder / "summary.txt").read_text(encoding="utf-8") == "The report's fixture conclusion."

        asyncio.run(asyncio.wait_for(exercise(folder, check), timeout=25))


def test_map_server_offers_only_the_scoped_browser_protocol():
    """An MCP browser process cannot read files or run keyboard and shell commands."""
    from mcp_server_ import build_map_server
    calls = []

    async def dispatch(action, value, offset):
        """Collect the exact arguments without starting Chrome."""
        calls.append((action, value, offset))
        return {"version": 1, "verified": action == "/verify"}

    async def exercise_map():
        """Use the real tool schemas and inspect their structured replies."""
        server = build_map_server(dispatch)
        tools = await server.list_tools()
        assert {tool.name for tool in tools} == {"map_site", "preview_route", "follow_route", "verify_arrival"}
        for tool in tools:
            assert tool.annotations.readOnlyHint == (tool.name != "follow_route")
        await server.call_tool("map_site", {"query": "Drafts", "offset": 12})
        for name in ("preview_route", "follow_route", "verify_arrival"):
            await server.call_tool(name, {"route_id": "abc123"})

    asyncio.run(exercise_map())
    assert calls == [("/map", "Drafts", 12), ("/preview", "abc123", 0), ("/go", "abc123", 0), ("/verify", "abc123", 0)]


def test_browser_session_requires_a_user_chosen_start_and_route_ids():
    """A client cannot supply another URL or cause a launch by requesting an unknown ID."""
    import unittest
    from mcp_server_ import map_session

    for url in ("file:///local", "https://user:pass@example.test/", "https://example.test/?secret=x", "https://example.test/logout"):
        with unittest.TestCase().assertRaises(ValueError):
            map_session(url)
    dispatch, stop = map_session("https://example.test/")
    try:
        for value in ("Inbox", "https://other.test/", "abc123"):
            with unittest.TestCase().assertRaises(ValueError):
                asyncio.run(dispatch("/go", value, 0))
        with unittest.TestCase().assertRaisesRegex(RuntimeError, "first"):
            asyncio.run(dispatch("/preview", "abcdef012345", 0))
    finally:
        stop()


def load_tests(loader, tests, pattern):
    """Run the fixtures when the optional SDK is installed."""
    needs_sdk = skipUnless(find_spec("mcp"), "Install the MCP extra for these tests.")
    return TestSuite(FunctionTestCase(needs_sdk(test)) for name, test in globals().items() if name.startswith("test_"))

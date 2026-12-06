"""Headless keyboard and network workflows using Textual's Pilot."""

import asyncio
import json

import httpx
from textual.widgets import Input, Select, Static, TabbedContent, TextArea

from vcsql.tui import VCSQLApp, safe


def test_terminal_controls_are_text_only():
    assert safe("x\x1b[31mred\x1b[0m\x00\x9by") == "xredy"
    assert safe("x\x1b]0;title\x07y") == "xy"


def test_keyboard_workflows(tmp_path):
    calls = []

    def handle(request):
        path = request.url.path
        calls.append((request.method, path))
        payload = {}
        if path.endswith("/login"):
            payload = {"access_token": "token"}
        elif path.endswith("/me"):
            payload = {"email": "a@example.test", "role": "admin", "id": "u"}
        elif path == "/v1/connections":
            payload = [{"name": "demo", "id": "c"}] if request.method == "GET" else {"id": "c"}
        elif path == "/v1/model-profiles":
            payload = {"id": "m"}
        elif path.endswith("/schema") or path.endswith("/test"):
            payload = {"schema": "regions (name)"}
        elif path == "/v1/queries":
            payload = {"id": "j"} if request.method == "POST" else [{"id": "j"}]
        elif path == "/v1/queries/j":
            payload = {"status": "accepted", "trace": [{"sql": "SELECT 1"}, {"sql": "SELECT 2"}]}
        elif path.endswith("/result"):
            payload = {"columns": ["name"], "rows": [["\x1b[31mМосква"]], "truncated": False}
        elif path == "/v1/reviews":
            payload = [{"id": "j"}]
        return httpx.Response(200, json=payload)

    async def scenario():
        app = VCSQLApp("https://example.test", httpx.MockTransport(handle))
        async with app.run_test(size=(110, 40)) as pilot:
            app.query_one("#email", Input).value = "a@example.test"
            app.query_one("#password", Input).value = "password"

            async def perform(action):
                app.perform(action)
                await app.workers.wait_for_complete()
                await pilot.pause()

            await pilot.click("#login")
            await app.workers.wait_for_complete()
            assert app.token == "token"
            assert app.query_one("#password", Input).value == ""
            await perform("doctor")
            app.query_one("#setup-name", Input).value = "demo"
            app.query_one("#setup-target", Input).value = "/demo.db"
            app.query_one("#setup-tables", Input).value = "regions"
            await perform("setup-connection")
            app.query_one("#setup-url", Input).value = "https://example.test/v1"
            app.query_one("#setup-model", Input).value = "m"
            app.query_one("#setup-secret", Input).value = "env:LLM_API_KEY"
            await perform("setup-model-save")
            await perform("setup-finish")
            assert app.setup_connection_id == "c"
            await perform("connections")
            app.query_one("#connection", Select).value = "c"
            await perform("test")
            await perform("schema")
            app.query_one(TabbedContent).active = "query-tab"
            app.query_one("#query-input", TextArea).load_text("SELECT 1")
            app.query_one("#input-kind", Select).value = "sql"
            await pilot.press("ctrl+enter")
            await app.workers.wait_for_complete()
            assert app.job_id == "j"
            await pilot.press("ctrl+r")
            await app.workers.wait_for_complete()
            assert "accepted" in app.query_one("#trace", TextArea).text
            await pilot.press("escape")
            await app.workers.wait_for_complete()
            await perform("result-fetch")
            assert app.result["rows"]
            export = tmp_path / "result.json"
            app.query_one("#export-path", Input).value = str(export)
            await perform("export")
            assert json.loads(export.read_text(encoding="utf-8"))["rows"]
            app.query_one("#export-path", Input).value = str(tmp_path / "result.csv")
            await perform("export")
            await perform("history")
            await perform("reviews")
            app.query_one("#job-id", Input).value = "j"
            await perform("open-job")
            app.query_one("#conclusion", Input).value = "Проверено"
            await perform("review")
            await perform("settings-list")
            app.query_one("#setting-json", TextArea).load_text('{"name":"demo"}')
            await perform("settings-save")
            app.query_one("#setting-id", Input).value = "c"
            await perform("settings-save")
            await pilot.resize_terminal(70, 24)
            await perform("logout")
            assert app.token == ""
            assert app.result is None
            assert ("POST", "/v1/queries/j/cancel") in calls
            assert ("POST", "/v1/queries/j/reviews") in calls
            assert ("PUT", "/v1/connections/c") in calls
            assert app.query_one("#feedback", Static)

    asyncio.run(scenario())

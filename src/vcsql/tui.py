"""Russian terminal client. All decisions are made by the remote API."""

import csv
import difflib
import io
import json
import re
from pathlib import Path
from typing import Any

import httpx
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Select,
    Static,
    TabbedContent,
    TabPane,
    TextArea,
)


def safe(value: Any) -> str:
    value = str(value)
    value = re.sub(r"\x1b\][^\x07]*(?:\x07|\x1b\\)", "", value)
    value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
    return "".join(c for c in value if c in "\n\t" or ord(c) >= 32 and not 127 <= ord(c) <= 159)


class VCSQLApp(App):
    TITLE = "VCSQL — проверка SQL"
    BINDINGS = [("ctrl+q", "quit", "Выход"), ("ctrl+r", "refresh", "Обновить"),
                ("ctrl+enter", "submit", "Запустить"), ("escape", "cancel", "Отменить")]
    CSS = """
    Input, Select, TextArea { margin: 0 1; }
    TextArea { height: 9; }
    Horizontal { height: auto; }
    Button { margin: 1; }
    #feedback { height: 3; margin: 0 1; }
    #result { height: 15; }
    #trace { height: 18; }
    """

    def __init__(self, server: str = "https://localhost", transport: Any = None):
        super().__init__()
        self.server = server
        self.transport = transport
        self.token = ""
        self.job_id = ""
        self.result: dict[str, Any] | None = None
        self.setup_connection: dict[str, Any] = {}
        self.setup_model_id = ""
        self.setup_connection_id = ""

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Укажите сервер и войдите. Настройки и права хранятся на сервере.", id="feedback", markup=False)
        with TabbedContent():
            with TabPane("Вход", id="login-tab"), VerticalScroll():
                yield Input(self.server, placeholder="Адрес сервера HTTPS", id="server")
                yield Input(placeholder="Логин (email)", id="email")
                yield Input(placeholder="Пароль", password=True, id="password")
                with Horizontal():
                    yield Button("Войти", id="login", variant="primary")
                    yield Button("Выйти", id="logout")
                    yield Button("Диагностика", id="doctor")
            with TabPane("Подключения", id="connections-tab"), VerticalScroll():
                yield Button("Обновить подключения", id="connections")
                yield Select([], prompt="Выберите подключение", id="connection")
                with Horizontal():
                    yield Button("Проверить", id="test")
                    yield Button("Схема", id="schema")
                yield Static("", id="schema-output", markup=False)
            with TabPane("Первый запуск", id="setup-tab"), VerticalScroll():
                yield Label("Шаг 1. Подключение: поля заполняет администратор сервера")
                yield Input(placeholder="Название подключения", id="setup-name")
                yield Select([("SQLite", "sqlite"), ("PostgreSQL", "postgres")], value="sqlite", id="setup-dialect")
                yield Input(placeholder="Путь SQLite или env:WAREHOUSE_DSN", id="setup-target")
                yield Input(placeholder="Разрешённые таблицы через запятую", id="setup-tables")
                yield Button("1. Сохранить параметры подключения", id="setup-connection")
                yield Label("Шаг 2. Модель: ключ задаётся на сервере через secret reference")
                yield Input(placeholder="URL модели (https://…/v1)", id="setup-url")
                yield Input(placeholder="Имя модели", id="setup-model")
                yield Input(placeholder="env:LLM_API_KEY или file:/run/secrets/llm", id="setup-secret")
                yield Button("2. Создать модель", id="setup-model-save")
                yield Label("Шаг 3. Создание подключения и диагностика")
                yield Button("3. Создать и проверить подключение", id="setup-finish")
            with TabPane("Запрос", id="query-tab"), VerticalScroll():
                yield Select([("Вопрос", "question"), ("SQL", "sql")], value="question", id="input-kind")
                yield TextArea(id="query-input")
                yield Input(placeholder="Идентификаторы метрик через запятую", id="metric-ids")
                yield Select([("Проверить", "verify"), ("Выполнить", "execute")], value="verify", id="mode")
                with Horizontal():
                    yield Button("Запустить", id="submit", variant="primary")
                    yield Button("Отменить", id="cancel")
                    yield Button("Обновить состояние", id="refresh")
            with TabPane("Проверки", id="checks-tab"), VerticalScroll():
                yield TextArea(read_only=True, id="trace")
                yield TextArea(read_only=True, id="sql-diff")
            with TabPane("Результат", id="result-tab"), VerticalScroll():
                yield Button("Получить результат", id="result-fetch")
                yield DataTable(id="result")
                yield Input(placeholder="Локальный путь экспорта (.json или .csv)", id="export-path")
                yield Button("Экспортировать", id="export")
            with TabPane("История и рецензии", id="history-tab"), VerticalScroll():
                yield Input(placeholder="Поиск по истории", id="history-search")
                with Horizontal():
                    yield Button("История", id="history")
                    yield Button("Очередь рецензента", id="reviews")
                yield TextArea(read_only=True, id="history-output")
                yield Input(placeholder="Идентификатор задания", id="job-id")
                yield Button("Открыть задание", id="open-job")
                yield Input(placeholder="Заключение рецензента", id="conclusion")
                yield TextArea(id="corrected-sql")
                yield Button("Закрыть / создать исправленный запуск", id="review")
            with TabPane("Администрирование", id="admin-tab"), VerticalScroll():
                yield Label("Настройка: пользователи → подключение и права → модель → политика → метрики")
                yield Select([(label, value) for label, value in [
                    ("Пользователи", "users"), ("Подключения", "connections"),
                    ("Модели", "model-profiles"), ("Политики", "policies"),
                    ("Метрики", "metrics")]], value="connections", id="resource")
                yield Input(placeholder="ID для изменения; пусто для создания", id="setting-id")
                yield TextArea("{}", id="setting-json")
                with Horizontal():
                    yield Button("Показать", id="settings-list")
                    yield Button("Сохранить", id="settings-save")
                yield TextArea(read_only=True, id="settings-output")
        yield Footer()

    def feedback(self, message: Any) -> None:
        self.query_one("#feedback", Static).update(Text(safe(message)))

    def output(self, widget: str, value: Any) -> None:
        self.query_one(widget, TextArea).load_text(safe(json.dumps(value, ensure_ascii=False, indent=2)))

    async def api(self, method: str, path: str, **kwargs: Any) -> Any:
        server = self.query_one("#server", Input).value.rstrip("/")
        if not server.startswith(("http://", "https://")):
            raise ValueError("Укажите http:// или https://")
        async with httpx.AsyncClient(base_url=server, timeout=35, transport=self.transport) as client:
            response = await client.request(method, path, headers={"Authorization": f"Bearer {self.token}"}, **kwargs)
            response.raise_for_status()
            return response.json() if response.content else {}

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.perform(event.button.id or "")

    def action_refresh(self) -> None:
        self.perform("refresh")

    def action_submit(self) -> None:
        self.perform("submit")

    def action_cancel(self) -> None:
        self.perform("cancel")

    @work(group="api", exclusive=False)
    async def perform(self, action: str) -> None:
        try:
            self.feedback("Выполняется…")
            connection = self.query_one("#connection", Select).value
            if action == "login":
                data = await self.api("POST", "/v1/auth/login", data={
                    "username": self.query_one("#email", Input).value,
                    "password": self.query_one("#password", Input).value})
                self.token = data["access_token"]
                self.query_one("#password", Input).value = ""
                user = await self.api("GET", "/v1/auth/me")
                self.feedback(f"Вход выполнен: {user['email']} · {user['role']} · ID {user['id']}")
                return
            if action == "setup-connection":
                user = await self.api("GET", "/v1/auth/me")
                if user["role"] != "admin":
                    raise ValueError("Требуется администратор")
                tables = [t.strip() for t in self.query_one("#setup-tables", Input).value.split(",") if t.strip()]
                target = self.query_one("#setup-target", Input).value.strip()
                name = self.query_one("#setup-name", Input).value.strip()
                if not tables or not target or not name:
                    raise ValueError("Заполните подключение и разрешённые таблицы")
                self.setup_connection = {"name": name, "dialect": self.query_one("#setup-dialect", Select).value,
                                         "target": target, "grants": {user["id"]: dict.fromkeys(tables, "*")}}
                self.feedback("Шаг 1 выполнен. Настройте модель на шаге 2.")
                return
            if action == "setup-model-save":
                if not self.setup_connection:
                    raise ValueError("Сначала выполните шаг 1")
                data = await self.api("POST", "/v1/model-profiles", json={
                    "name": self.setup_connection["name"] + " model",
                    "base_url": self.query_one("#setup-url", Input).value,
                    "model": self.query_one("#setup-model", Input).value,
                    "secret_ref": self.query_one("#setup-secret", Input).value})
                self.setup_model_id = data["id"]
                self.feedback("Шаг 2 выполнен. Создайте подключение на шаге 3.")
                return
            if action == "setup-finish":
                if not self.setup_model_id:
                    raise ValueError("Сначала выполните шаг 2")
                if not self.setup_connection_id:
                    data = await self.api("POST", "/v1/connections", json={
                        **self.setup_connection, "model_id": self.setup_model_id})
                    self.setup_connection_id = data["id"]
                data = await self.api("POST", f"/v1/connections/{self.setup_connection_id}/test")
                self.query_one("#schema-output", Static).update(Text(safe(data["schema"])))
                self.feedback(f"Настройка завершена. Подключение {self.setup_connection_id}. Обновите список подключений.")
                return
            if action == "logout":
                await self.api("POST", "/v1/auth/logout")
                self.token, self.job_id, self.result = "", "", None
                self.query_one("#result", DataTable).clear(columns=True)
                for widget in ("#sql-diff", "#query-input", "#corrected-sql", "#setting-json"):
                    self.query_one(widget, TextArea).load_text("")
                self.query_one("#schema-output", Static).update("")
                self.query_one("#connection", Select).set_options([])
                self.output("#trace", {})
                self.output("#history-output", [])
                self.output("#settings-output", [])
            elif action == "doctor":
                await self.api("GET", "/ready")
            elif action == "connections":
                data = await self.api("GET", "/v1/connections")
                self.query_one("#connection", Select).set_options([(safe(c["name"]), c["id"]) for c in data])
            elif action in {"test", "schema"}:
                data = await self.api("POST" if action == "test" else "GET", f"/v1/connections/{connection}/{action}")
                self.query_one("#schema-output", Static).update(Text(safe(data["schema"])))
            elif action == "submit":
                kind = str(self.query_one("#input-kind", Select).value)
                data = await self.api("POST", "/v1/queries", json={
                    "connection_id": connection, kind: self.query_one("#query-input", TextArea).text,
                    "mode": self.query_one("#mode", Select).value,
                    "metric_ids": [s.strip() for s in self.query_one("#metric-ids", Input).value.split(",") if s.strip()]})
                self.job_id = data["id"]
                self.result = None
                self.query_one("#result", DataTable).clear(columns=True)
                self.feedback(f"Создано задание {self.job_id}. Ctrl+R — состояние, Esc — отмена.")
                return
            elif action in {"refresh", "open-job"}:
                if action == "open-job":
                    self.job_id = self.query_one("#job-id", Input).value
                    self.result = None
                    self.query_one("#result", DataTable).clear(columns=True)
                data = await self.api("GET", f"/v1/queries/{self.job_id}")
                self.output("#trace", data)
                previous = ""
                changes: list[str] = []
                for step in data.get("trace", []):
                    current = step["sql"]
                    if previous:
                        changes.extend(difflib.unified_diff(previous.splitlines(), current.splitlines(),
                                                           fromfile="previous", tofile="current", lineterm=""))
                    previous = current
                self.query_one("#sql-diff", TextArea).load_text(safe("\n".join(changes)))
                self.feedback(f"Задание {self.job_id}: {data['status']}")
                return
            elif action == "cancel":
                await self.api("POST", f"/v1/queries/{self.job_id}/cancel")
            elif action == "result-fetch":
                self.result = await self.api("GET", f"/v1/queries/{self.job_id}/result")
                table = self.query_one("#result", DataTable)
                table.clear(columns=True)
                table.add_columns(*(Text(safe(c)) for c in self.result["columns"]))
                for row in self.result["rows"]:
                    table.add_row(*(Text(safe(v)) for v in row))
                self.feedback(f"Строк: {len(self.result['rows'])} · усечение: {self.result['truncated']}")
                return
            elif action == "export":
                if self.result is None:
                    raise ValueError("Сначала получите результат")
                path = Path(self.query_one("#export-path", Input).value)
                if path.suffix.lower() == ".csv":
                    buffer = io.StringIO(newline="")
                    writer = csv.writer(buffer)
                    writer.writerow(self.result["columns"])
                    writer.writerows(self.result["rows"])
                    content = buffer.getvalue()
                elif path.suffix.lower() == ".json":
                    content = json.dumps(self.result, ensure_ascii=False, indent=2)
                else:
                    raise ValueError("Выберите расширение .json или .csv")
                # Export is explicit; existing files require choosing a new name.
                with path.open("x", encoding="utf-8", newline="") as handle:
                    handle.write(content)
            elif action in {"history", "reviews"}:
                data = await self.api("GET", f"/v1/{'queries' if action == 'history' else 'reviews'}",
                                      params={"q": self.query_one("#history-search", Input).value})
                self.output("#history-output", data)
            elif action == "review":
                data = await self.api("POST", f"/v1/queries/{self.job_id}/reviews", json={
                    "conclusion": self.query_one("#conclusion", Input).value,
                    "sql": self.query_one("#corrected-sql", TextArea).text or None})
                self.output("#history-output", data)
            elif action in {"settings-list", "settings-save"}:
                resource = self.query_one("#resource", Select).value
                api_path = f"/v1/{resource}"
                if action == "settings-list":
                    data = await self.api("GET", api_path)
                else:
                    setting_id = self.query_one("#setting-id", Input).value.strip()
                    data = await self.api("PUT" if setting_id else "POST", api_path + (f"/{setting_id}" if setting_id else ""),
                                          json=json.loads(self.query_one("#setting-json", TextArea).text))
                self.output("#settings-output", data)
            self.feedback("Выполнено")
        except httpx.HTTPStatusError as exc:
            self.feedback(f"Ошибка API {exc.response.status_code}: {exc.response.json().get('detail', 'request_failed')}")
        except ValueError as exc:
            self.feedback(f"Ошибка: {exc}")
        except (httpx.HTTPError, OSError, KeyError) as exc:
            self.feedback(f"Ошибка: {type(exc).__name__}")

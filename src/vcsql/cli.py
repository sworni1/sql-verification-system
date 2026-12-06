"""Command line interface: bench, verify, schema."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import audit, metrics, scenarios, schema
from .barriers import Verifier
from .config import Settings
from .llm import LLM, MockLLM, OpenAICompatLLM
from .loop import CorrectionLoop, Outcome

BARRIER_TITLES = {"B1": "AST", "B2": "схема/права", "B3": "сухой прогон",
                  "B4": "семантика", "B5": "результат"}
STATUS_STYLE = {"accepted": "green", "escalated": "yellow", "rejected": "red"}


def _console() -> Console:
    return Console(width=112)


def _settings(args: argparse.Namespace) -> Settings:
    base = Settings.from_env()
    return Settings(
        role=getattr(args, "role", None) or base.role,
        max_attempts=getattr(args, "attempts", None) or base.max_attempts,
        max_rows=base.max_rows,
        db_path=base.db_path,
        audit_log=Path(args.audit) if getattr(args, "audit", None) else base.audit_log,
        openai_api_key=base.openai_api_key,
        openai_base_url=base.openai_base_url,
        openai_model=base.openai_model,
    )


# --------------------------------------------------------------------------- bench
def _render_bench(report: dict, console: Console) -> None:
    overview = Table(title="Сценарии", title_justify="left", box=None, pad_edge=False)
    for column in ("#", "сценарий", "класс", "статус", "попытки", "строк"):
        overview.add_column(column, overflow="fold")
    for i, row in enumerate(report["results"], 1):
        overview.add_row(str(i), row["id"], row["tag"],
                         Text(row["status"], style=STATUS_STYLE[row["status"]]),
                         str(row["attempts"]),
                         str(row["rows"]) if row["status"] == "accepted" else "—")
    console.print(overview)

    for i, row in enumerate(report["results"], 1):
        body = Text()
        body.append(f"Вопрос: {row['question']}\n", style="bold")
        body.append("Модель предложила:\n", style="dim")
        body.append(f"  {row['first_sql']}\n\n", style="dim")
        for step in row["trace"]:
            passed = [v for v in step.verdicts if v.ok]
            failed = [v for v in step.verdicts if not v.ok]
            if passed:
                body.append(f"  попытка {step.attempt}: пройдено "
                            f"{', '.join(v.barrier for v in passed)}\n", style="green")
            for verdict in failed:
                body.append(f"  {verdict.barrier} ({BARRIER_TITLES[verdict.barrier]}): "
                            f"{verdict.message}", style="red")
                if verdict.hint:
                    body.append(f" → {verdict.hint}", style="dim")
                body.append("\n")
        if row["masked"]:
            body.append("  B2: чувствительный столбец заменён литералом\n", style="cyan")
        body.append("\nИтог: ", style="bold")
        body.append(row["status"], style=STATUS_STYLE[row["status"]])
        if row["reason"]:
            body.append(f" — {row['reason']}")
        body.append("\n")
        if row["status"] == "accepted":
            body.append(f"{row['final_sql']}\n", style="white")
            body.append(f"строк в ответе: {row['rows']}", style="dim")
        else:
            body.append("результат не публикуется", style="dim")
        console.print(Panel(body, title=f"[bold]{i}. {row['id']}[/bold]",
                            subtitle=row["note"], border_style="grey37", padding=(0, 1)))

    summary = Table(title="Сводка", title_justify="left", show_header=False, box=None)
    summary.add_column("метрика", style="bold")
    summary.add_column("значение", justify="right")
    summary.add_row("first-pass execution accuracy",
                    f"{report['first_pass_ex']:.1%}  (модель без проверок)")
    summary.add_row("final execution accuracy",
                    f"{report['final_ex']:.1%}  (среди опубликованных)")
    summary.add_row("исправлено циклом", str(report["repaired"]))
    summary.add_row("отклонено", str(report["rejected"]))
    summary.add_row("эскалировано человеку", str(report["escalated"]))
    summary.add_row("harm rate (испорчено корректных)", f"{report['harm']} из {report['total']}")
    summary.add_row("p95 задержки", f"{report['p95_ms']} мс")
    console.print(summary)
    console.print()


def cmd_bench(args: argparse.Namespace) -> int:
    settings = _settings(args)
    if args.live and not settings.uses_live_model:
        print("Для --live нужен OPENAI_API_KEY", file=sys.stderr)
        return 2
    con = schema.build_demo_db(settings.db_path)
    factory = None
    if args.live:
        factory = lambda _sc: OpenAICompatLLM(  # noqa: E731
            settings.openai_base_url, settings.openai_api_key, settings.openai_model)
    report = metrics.run_benchmark(con, role=settings.role, max_attempts=settings.max_attempts,
                                   llm_factory=factory)
    con.close()

    if settings.audit_log:
        for row in report["results"]:
            audit.append(settings.audit_log, audit.build_record(row["outcome"], settings.role))

    if args.json:
        payload = {k: v for k, v in report.items() if k != "results"}
        payload["results"] = [
            {k: v for k, v in r.items() if k not in ("trace", "first_sql", "final_sql", "outcome")}
            for r in report["results"]
        ]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    console = _console()
    console.print()
    console.print(Panel(
        Text.from_markup(
            "[bold]Верификация и самокоррекция SQL-запросов LLM[/bold]\n"
            f"[dim]база: SQLite, 5 таблиц · роль: {settings.role} · "
            f"попыток: {settings.max_attempts} · модель: "
            f"{'live ' + settings.openai_model if args.live else 'mock (scripted, offline)'}"
            "[/dim]"),
        border_style="blue", padding=(0, 2), expand=True))
    _render_bench(report, console)
    return 0


# -------------------------------------------------------------------------- verify
def cmd_verify(args: argparse.Namespace) -> int:
    settings = _settings(args)

    llm: LLM
    scenario = scenarios.by_id(args.scenario) if args.scenario else None
    if scenario is not None:
        question = args.question or scenario.question
        reference = scenario.reference_sql
        llm = MockLLM(scenario.answers)
        label = f"сценарий {scenario.id} (mock)"
    else:
        if not settings.uses_live_model:
            print("Нужен --scenario или OPENAI_API_KEY для живой модели", file=sys.stderr)
            return 2
        question, reference = args.question, None
        if not question:
            print("Пустой вопрос", file=sys.stderr)
            return 2
        llm = OpenAICompatLLM(settings.openai_base_url, settings.openai_api_key,
                              settings.openai_model)
        label = settings.openai_model

    con = schema.build_demo_db()
    try:
        verifier = Verifier(con, settings.role, max_rows=settings.max_rows)
        outcome: Outcome = CorrectionLoop(verifier, llm, settings.max_attempts).run(
            question, reference, scenario.id if scenario else "adhoc")
    finally:
        con.close()

    if settings.audit_log:
        audit.append(settings.audit_log, audit.build_record(outcome, settings.role))

    if args.json:
        print(json.dumps({
            "question": outcome.question,
            "status": outcome.status,
            "attempts": outcome.attempts,
            "final_sql": outcome.final_sql,
            "masked": outcome.masked,
            "reason": outcome.reason,
            "rows": len(outcome.result),
        }, ensure_ascii=False, indent=2))
        return 0 if outcome.status == "accepted" else 3

    console = _console()
    console.print()
    console.print(f"[bold]Вопрос:[/bold] {question}")
    console.print(f"[dim]Модель: {label}[/dim]\n")
    for step in outcome.trace:
        for verdict in step.verdicts:
            console.print(f"  {verdict.barrier} {BARRIER_TITLES[verdict.barrier]:<13} "
                          f"{verdict.message or 'ok'}",
                          style="green" if verdict.ok else "red")
            if not verdict.ok and verdict.hint:
                console.print(f"      → {verdict.hint}", style="dim")
    body = Text()
    body.append(f"Итог: {outcome.status}", style=STATUS_STYLE[outcome.status])
    if outcome.reason:
        body.append(f" — {outcome.reason}")
    body.append(f"\n{outcome.final_sql}\n", style="white")
    body.append(f"строк: {len(outcome.result)} · попыток: {outcome.attempts} · "
                f"{outcome.latency_ms:.0f} мс", style="dim")
    console.print()
    console.print(Panel(body, border_style=STATUS_STYLE[outcome.status], padding=(0, 1)))
    console.print()
    return 0 if outcome.status == "accepted" else 3


# -------------------------------------------------------------------------- schema
def cmd_schema(args: argparse.Namespace) -> int:
    console = _console()
    con = schema.build_demo_db(Settings.from_env().db_path)
    catalog = schema.catalog(con)
    con.close()
    table = Table(title=f"Схема демо-базы · роль: {args.role}", title_justify="left")
    table.add_column("таблица")
    table.add_column("столбцы")
    table.add_column("доступ")
    for name, columns in catalog.items():
        rendered = ", ".join(f"{c}*" if c in schema.PII_COLUMNS else c for c in columns)
        allowed = schema.GRANTS.get(args.role, {}).get(name)
        access = "нет" if allowed == [] else ("все" if allowed == "*" else "частично")
        table.add_row(name, rendered, access)
    console.print(table)
    console.print("[dim]* — столбец скрывается барьером B2 при выборке[/dim]")
    return 0


# ---------------------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--role", help="роль базы (analyst / auditor)")
    common.add_argument("--attempts", type=int, help="бюджет итераций исправления")
    common.add_argument("--audit", help="путь к JSONL-журналу решений")

    parser = argparse.ArgumentParser(prog="vcsql", description="Верификация SQL-запросов LLM")
    sub = parser.add_subparsers(dest="command", required=True)

    bench = sub.add_parser("bench", parents=[common],
                           help="прогнать 7 сценариев и показать метрики")
    bench.add_argument("--json", action="store_true", help="только метрики в JSON")
    bench.add_argument("--live", action="store_true",
                       help="считать метрики на живой модели (нужен OPENAI_API_KEY)")
    bench.set_defaults(func=cmd_bench)

    verify = sub.add_parser("verify", parents=[common], help="проверить один запрос")
    verify.add_argument("question", nargs="?", default="", help="вопрос на естественном языке")
    verify.add_argument("--scenario", help="id сценария для mock-модели")
    verify.add_argument("--json", action="store_true")
    verify.set_defaults(func=cmd_verify)

    show = sub.add_parser("schema", parents=[common], help="таблицы, столбцы и права роли")
    show.set_defaults(func=cmd_schema)

    serve = sub.add_parser("serve", help="запустить сервер (один процесс)")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    serve.set_defaults(func=cmd_serve)
    tui = sub.add_parser("tui", help="терминальный клиент API")
    tui.add_argument("--server", default="http://127.0.0.1:8000")
    tui.set_defaults(func=cmd_tui)
    initialize = sub.add_parser("init", help="явно создать только служебные таблицы")
    initialize.set_defaults(func=cmd_init)
    doctor = sub.add_parser("doctor", help="диагностика служебного хранилища")
    doctor.set_defaults(func=cmd_doctor)
    users = sub.add_parser("users", help="создать пользователя без стандартного пароля")
    users.add_argument("email")
    users.add_argument("--role", choices=["admin", "analyst", "reviewer"], default="analyst")
    users.set_defaults(func=cmd_user)
    return parser


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    uvicorn.run("vcsql.server:create_app", factory=True, host=args.host, port=args.port,
                workers=1, access_log=False)
    return 0


def cmd_tui(args: argparse.Namespace) -> int:
    from .tui import VCSQLApp

    VCSQLApp(args.server).run()
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    from .store import Store

    store = Store(os.environ["VCSQL_SERVICE_URL"])
    try:
        store.initialize()
    finally:
        store.engine.dispose()
    print(json.dumps({"status": "initialized", "schema_version": 1}))
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    from sqlalchemy import select

    from .store import Setting, Store

    try:
        store = Store(os.environ["VCSQL_SERVICE_URL"])
        try:
            with store.sessions() as session:
                session.execute(select(Setting.id).limit(1))
        finally:
            store.engine.dispose()
    except Exception:
        print(json.dumps({"status": "failed", "error": "service_database_unavailable"}))
        return 2
    print(json.dumps({"status": "ok", "schema_version": 1}))
    return 0


def cmd_user(args: argparse.Namespace) -> int:
    from .server import UserInput, create_user
    from .store import Store

    password = getpass.getpass("Password (minimum 12 characters): ")
    if password != getpass.getpass("Confirm password: "):
        print("Пароли не совпадают", file=sys.stderr)
        return 2
    data = UserInput(email=args.email, password=password, role=args.role)
    store = Store(os.environ["VCSQL_SERVICE_URL"])
    try:
        print(json.dumps(create_user(store, data), ensure_ascii=False))
    finally:
        store.engine.dispose()
    return 0


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:] or ["bench"]
    args = build_parser().parse_args(argv)
    if getattr(args, "role", None) is None:
        args.role = Settings.from_env().role
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())

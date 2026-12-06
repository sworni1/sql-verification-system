"""Five deterministic barriers: AST, schema/grants, dry run, semantics, result check."""

import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

import psycopg
import sqlglot
from sqlglot import exp
from sqlglot.errors import OptimizeError, ParseError
from sqlglot.optimizer.qualify import qualify
from sqlglot.optimizer.scope import traverse_scope

from . import schema, semantic
from .execution import PostgreSQLExecutor, QueryResult, SQLiteExecutor

# Functions the demo accepts. Anything else must be reviewed by a human.
ALLOWED_FUNCTIONS = {
    "sum", "count", "avg", "min", "max", "round", "coalesce", "ifnull", "nullif",
    "strftime", "substr", "substring", "lower", "upper", "trim", "ltrim", "rtrim",
    "abs", "cast", "date", "length", "total", "group_concat", "printf",
}

DESTRUCTIVE = tuple(
    node for node in (
        getattr(exp, "Insert", None), getattr(exp, "Update", None),
        getattr(exp, "Delete", None), getattr(exp, "Drop", None),
        getattr(exp, "Create", None), getattr(exp, "Alter", None),
        getattr(exp, "TruncateTable", None),
    ) if node is not None
)

MAX_JOINS = 4


@dataclass
class Verdict:
    barrier: str
    ok: bool
    action: str = "pass"          # pass | repair | reject | mask | escalate
    code: str = ""
    message: str = ""
    sql: str | None = None        # rewritten statement, when a barrier changed it
    severity: str = "objective"   # objective | weak
    hint: str = ""


@dataclass
class Signal:
    """Structured feedback that goes back to the model."""

    code: str
    obj: str
    message: str

    def as_text(self) -> str:
        return f"[{self.code}] {self.obj}: {self.message}"


class Verifier:
    def __init__(self, con: sqlite3.Connection | PostgreSQLExecutor,
                 role: str = "analyst", max_rows: int = 1000, *,
                 grants: dict[str, Any] | None = None,
                 sensitive_columns: set[str] | None = None,
                 mask_columns: set[str] | None = None,
                 metrics: list[dict[str, Any]] | None = None):
        self.con = con.con if isinstance(con, PostgreSQLExecutor) else con
        self.role = role
        self.max_rows = max_rows
        self.max_bytes = 2 * 1024 * 1024
        self.executor = con if isinstance(con, PostgreSQLExecutor) else SQLiteExecutor(con)
        self.dialect = self.executor.dialect
        self.result: QueryResult | None = None
        self.catalog = con.catalog() if isinstance(con, PostgreSQLExecutor) else schema.catalog(con)
        self.grants = schema.GRANTS.get(role, {}) if grants is None else grants
        self.sensitive_columns = schema.PII_COLUMNS if sensitive_columns is None else sensitive_columns
        self.mask_columns = (schema.PII_COLUMNS if grants is None and role == "analyst"
                             else set()) if mask_columns is None else mask_columns
        self.metrics = metrics
        if self.dialect == "sqlite":
            self.catalog = {t.lower(): [c.lower() for c in columns]
                            for t, columns in self.catalog.items()}
            self.grants = {t.lower(): columns if columns == "*" else [c.lower() for c in columns]
                           for t, columns in self.grants.items()}
            self.sensitive_columns = {c.lower() for c in self.sensitive_columns}
            self.mask_columns = {c.lower() for c in self.mask_columns}

    # -- helpers ------------------------------------------------------------
    def allowed_schema(self) -> str:
        """Only authorized, non-sensitive objects may enter model context."""
        tables = []
        for table, columns in self.catalog.items():
            allowed = self.grants.get(table, [])
            visible = [c for c in columns if c not in self.sensitive_columns
                       and (allowed == "*" or c in allowed)]
            if visible:
                tables.append(f"{table} ({', '.join(visible)})")
        if self.metrics:
            tables.extend(f"Metric {m['output_alias']}: {m['expression']}" for m in self.metrics)
        return "\n".join(tables)

    def execute(self, sql: str, limit: int | None = None) -> list[Any]:
        sql = sql.strip().rstrip(";")
        if limit:
            sql = f"SELECT * FROM ({sql}) LIMIT {limit}"
        if isinstance(self.executor, PostgreSQLExecutor):
            return list(self.executor.query(sql, limit or self.max_rows).rows)
        return list(self.con.execute(sql))

    # -- pipeline -----------------------------------------------------------
    def check(self, sql: str, reference_sql: str | None = None, *, mode: str = "execute") -> list[Verdict]:
        if mode not in {"verify", "execute"}:
            raise ValueError("Invalid verification mode")
        self.result = None
        verdicts: list[Verdict] = []
        current = sql.strip().rstrip(";")

        b1, tree = self._b1(current)
        verdicts.append(b1)
        if not b1.ok or tree is None:
            return verdicts

        b2, tree, changed = self._b2(current, tree)
        verdicts.append(b2)
        if not b2.ok:
            return verdicts
        if changed:
            current = b2.sql or current

        b3 = self._b3(current, tree)
        verdicts.append(b3)
        if not b3.ok:
            return verdicts

        b4 = self._b4_tree(tree)
        verdicts.append(b4)
        if not b4.ok:
            return verdicts

        if mode == "verify":
            verdicts.append(Verdict("B5", True, "skip", "not_executed"))
            return verdicts
        b5 = self._b5(current, reference_sql)
        verdicts.append(b5)
        return verdicts

    # -- B1 ----------------------------------------------------------------
    def _b1(self, sql: str) -> tuple[Verdict, exp.Expr | None]:
        try:
            statements = [s for s in sqlglot.parse(sql, read=self.dialect) if s is not None]
        except ParseError as exc:
            return Verdict("B1", False, "repair", "syntax", f"SQL не разобран: {exc}"), None

        if len(statements) != 1:
            return Verdict("B1", False, "reject", "multiple_statements",
                           f"ожидался один запрос, получено {len(statements)}"), None

        tree: exp.Expr = statements[0]
        for node in tree.find_all(*DESTRUCTIVE):
            return Verdict("B1", False, "reject", "destructive",
                           f"деструктивная операция {type(node).__name__.upper()} запрещена"), None

        if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
            return Verdict("B1", False, "reject", "not_a_query",
                           "разрешены только SELECT / WITH"), None

        joins = list(tree.find_all(exp.Join))
        if len(joins) > MAX_JOINS:
            return Verdict("B1", False, "repair", "complexity",
                           f"соединений {len(joins)}, лимит {MAX_JOINS}"), None

        allowed_nodes = {
            "Select", "Union", "Intersect", "Except", "With", "CTE", "Subquery",
            "From", "Table", "TableAlias", "Column", "Identifier", "Star", "Alias",
            "Literal", "Null", "Boolean", "Where", "Group", "Having", "Order",
            "Ordered", "Limit", "Offset", "Join", "Distinct", "Paren", "Tuple",
            "Add", "Sub", "Mul", "Div", "Mod", "Neg", "EQ", "NEQ", "GT", "GTE",
            "LT", "LTE", "And", "Or", "Not", "Is", "In", "Between", "Like", "ILike",
            "Case", "If", "When", "DataType", "DataTypeParam", "Window", "WindowSpec",
            "Filter", "Exists", "Escape",
        }
        for node in tree.walk():
            if isinstance(node, exp.Func):
                name = (node.name if isinstance(node, exp.Anonymous)
                        else node.sql_name()).lower()
                if name not in ALLOWED_FUNCTIONS:
                    return Verdict("B1", False, "reject", "function",
                                   "функция вне списка разрешённых"), None
            elif type(node).__name__ not in allowed_nodes:
                return Verdict("B1", False, "reject", "unsupported_ast",
                               f"конструкция {type(node).__name__} запрещена"), None

        return Verdict("B1", True), tree

    # -- B2 ----------------------------------------------------------------
    def _b2(self, sql: str, tree: exp.Expr) -> tuple[Verdict, exp.Expr, bool]:
        # Resolve every scope independently, including CTEs and UNION branches.
        for table in tree.find_all(exp.Table):
            if (table.db and not (self.dialect == "postgres" and table.db == "public")) or table.catalog:
                return Verdict("B2", False, "reject", "access",
                               "внешние пространства имён запрещены"), tree, False
        tree = tree.copy()
        for table in tree.find_all(exp.Table):
            table.set("db", None)
        try:
            # Access violations must not become repairable schema errors when
            # the same statement also contains an unknown/ambiguous column.
            for scope in traverse_scope(tree):
                physical = {alias: source for alias, (_, source) in scope.selected_sources.items()
                            if isinstance(source, exp.Table) and source.name.lower() in self.catalog}
                for physical_source in physical.values():
                    if not self.grants.get(physical_source.name.lower()):
                        return Verdict("B2", False, "reject", "access",
                                       "доступ к таблице запрещён"), tree, False
                for column in scope.columns:
                    candidates = ([physical[column.table]] if column.table in physical
                                  else list(physical.values()) if not column.table else [])
                    for physical_source in candidates:
                        name, column_name = physical_source.name.lower(), column.name.lower()
                        allowed = self.grants.get(name, [])
                        if column_name in self.catalog[name] and allowed != "*" and column_name not in allowed:
                            return Verdict("B2", False, "reject", "access",
                                           "доступ к столбцу запрещён"), tree, False
            resolved = qualify(tree.copy(), dialect=self.dialect,
                               schema={t: dict.fromkeys(cols, "UNKNOWN")
                                       for t, cols in self.catalog.items()},
                               validate_qualify_columns=True, identify=False)
        except OptimizeError:
            return Verdict("B2", False, "repair", "schema",
                           "не удалось разрешить поля: " + ", ".join(
                               sorted({c.name for c in tree.find_all(exp.Column)})),
                           hint="используйте только разрешённую схему"), tree, False

        masked: list[str] = []
        sensitive_outputs: dict[int, set[str]] = {}
        for scope in traverse_scope(resolved):
            tainted: set[str] = set()
            sensitive_outputs[id(scope)] = tainted
            if isinstance(scope.expression, exp.SetOperation):
                for branch in scope.set_operation_scopes:
                    assert isinstance(branch.expression, exp.Query)
                    for index, projection in enumerate(branch.expression.selects):
                        if projection.alias_or_name in sensitive_outputs.get(id(branch), set()):
                            tainted.add(scope.expression.selects[index].alias_or_name)
            for _, selected_source in scope.selected_sources.values():
                if isinstance(selected_source, exp.Table):
                    name = selected_source.name.lower()
                    if name not in self.catalog:
                        return Verdict("B2", False, "repair", "schema",
                                       "таблица отсутствует в схеме"), tree, False
                    if not self.grants.get(name):
                        return Verdict("B2", False, "reject", "access",
                                       "доступ к таблице запрещён"), tree, False
            for column in scope.columns:
                source = scope.sources.get(column.table)
                name = column.name.lower()
                sensitive = False
                if not isinstance(source, exp.Table):
                    # Derived sources are checked in their own scopes. A missing
                    # source (including unresolved correlated lineage) fails closed.
                    if source is None:
                        return Verdict("B2", False, "reject", "access",
                                       "происхождение поля не определено"), tree, False
                    sensitive = name in sensitive_outputs.get(id(source), set())
                else:
                    table_name = source.name.lower()
                    allowed = self.grants.get(table_name, [])
                    if allowed != "*" and name not in allowed:
                        return Verdict("B2", False, "reject", "access",
                                       "доступ к столбцу запрещён"), tree, False
                    sensitive = name in self.sensitive_columns
                    if sensitive and name not in self.mask_columns:
                        return Verdict("B2", False, "reject", "access",
                                       "чувствительный столбец запрещён"), tree, False
                if not sensitive:
                    continue
                parent = column.parent
                if not (isinstance(parent, exp.Alias)
                        and isinstance(parent.parent, exp.Select)
                        and parent in parent.parent.expressions):
                    return Verdict("B2", False, "reject", "access",
                                   "чувствительное поле допустимо только в прямой проекции"), tree, False
                tainted.add(parent.alias.lower())
                select = parent.parent
                for clause_name in ("order", "group", "having", "qualify"):
                    clause = select.args.get(clause_name)
                    if clause is not None and (
                        any(c.name.lower() == parent.alias.lower() and not c.table
                            for c in clause.find_all(exp.Column))
                        or any(literal.is_int and int(literal.this) == select.expressions.index(parent) + 1
                               for literal in clause.find_all(exp.Literal))
                    ):
                        return Verdict("B2", False, "reject", "access",
                                       "сортировка или группировка чувствительного поля запрещена"), tree, False
                # The demo explicitly permits direct masking for the analyst.
                # Stars remain forbidden even if qualification expanded them.
                if any(select.is_star for select in tree.find_all(exp.Select)):
                    return Verdict("B2", False, "reject", "access",
                                   f"SELECT * раскрывает {name}"), tree, False
                column.replace(exp.Literal.string("***"))
                masked.append(name)

        if masked:
            new_sql = resolved.sql(dialect=self.dialect)
            b1, rewritten = self._b1(new_sql)
            if not b1.ok or rewritten is None:
                return b1, tree, False
            b2, rewritten, _ = self._b2(new_sql, rewritten)
            if not b2.ok:
                return b2, tree, False
            return (Verdict("B2", True, "mask", "pii",
                            "чувствительные проекции замаскированы", sql=new_sql),
                    rewritten, True)
        return Verdict("B2", True), resolved, False

    def _where_column(self, name: str) -> str:
        owners = [t for t, cols in self.catalog.items() if name in cols]
        return f"столбец есть в: {', '.join(owners)}" if owners else ""

    # -- B3 ----------------------------------------------------------------
    def _b3(self, sql: str, tree: exp.Expr) -> Verdict:
        try:
            self.executor.explain(sql)
        except (sqlite3.Error, psycopg.Error) as exc:
            if isinstance(exc, psycopg.errors.InsufficientPrivilege):
                return Verdict("B3", False, "reject", "access", "доступ запрещён СУБД")
            if (isinstance(exc, (psycopg.errors.QueryCanceled, psycopg.errors.LockNotAvailable))
                    or getattr(exc, "sqlite_errorcode", None) in {
                        sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}):
                return Verdict("B3", False, "fail", "timeout_or_cancelled", "планирование прервано")
            return Verdict("B3", False, "repair", "execution",
                           "планирование SQL завершилось ошибкой")
        return Verdict("B3", True)

    # -- B4 ----------------------------------------------------------------
    def _b4_tree(self, tree: exp.Expr) -> Verdict:
        try:
            violations = (semantic.check(tree) if self.metrics is None else
                          semantic.governed_check(tree, self.metrics, self.dialect))
        except (ValueError, KeyError, ParseError):
            return Verdict("B4", False, "escalate", "metric_unavailable",
                           "не удалось проверить происхождение метрики", severity="weak")
        if violations:
            first = violations[0]
            return Verdict("B4", False, "repair", "semantics", first.message, hint=first.hint)
        return Verdict("B4", True)

    # -- B5 ----------------------------------------------------------------
    def _b5(self, sql: str, reference_sql: str | None) -> Verdict:
        try:
            self.result = self.executor.query(sql, self.max_rows, self.max_bytes)
            rows = self.result.rows
        except (sqlite3.Error, psycopg.Error):
            return Verdict("B5", False, "fail", "execution", "ошибка исполнения SQL")

        if self.result.truncated:
            return Verdict("B5", False, "escalate", "truncated",
                           "проверки всего набора недоступны: результат усечён", severity="weak")

        ref_rows = None
        if reference_sql:
            ref_rows = self.execute(reference_sql, limit=self.max_rows)

        def _blank(data: Sequence[Any]) -> bool:
            return not data or all(all(v is None for v in tuple(r)) for r in data)

        if _blank(rows) and ref_rows and not _blank(ref_rows):
            return Verdict("B5", False, "repair", "empty_result",
                           "запрос вернул пустой результат (NULL), хотя эталон возвращает данные",
                           hint="проверьте литералы: возможно, значение в базе хранится иначе")

        if ref_rows is not None and self._multiset(rows) != self._multiset(ref_rows):
            return Verdict("B5", False, "repair", "mismatch",
                           "результат расходится с эталонным запросом",
                           hint="проверьте соединения, фильтры и агрегацию")

        for metric in self.metrics or []:
            constraints = metric.get("constraints", {})
            supported = {"min_value", "max_value", "nullable", "min_rows", "max_rows"}
            if set(constraints) - supported:
                return Verdict("B5", False, "escalate", "constraint_unavailable",
                               "обязательное ограничение не поддерживается", severity="weak")
            index = self.result.columns.index(metric["output_alias"])
            values = [row[index] for row in rows]
            anomaly = (len(rows) < constraints.get("min_rows", 0)
                       or len(rows) > constraints.get("max_rows", self.max_rows))
            for value in values:
                anomaly |= (value is None and not constraints.get("nullable", True))
                if value is not None:
                    try:
                        anomaly |= ("min_value" in constraints and value < constraints["min_value"])
                        anomaly |= ("max_value" in constraints and value > constraints["max_value"])
                    except TypeError:
                        anomaly = True
            if anomaly:
                return Verdict("B5", False, "escalate", "metric_anomaly",
                               "результат нарушает ограничения метрики", severity="weak")

        negatives = [r for r in rows if any(isinstance(v, (int, float)) and v < 0 for v in tuple(r))]
        if negatives:
            return Verdict("B5", False, "escalate", "anomaly",
                           f"есть отрицательные значения (строк: {len(negatives)}) — "
                           f"возможна ошибка в данных или в расчёте",
                           severity="weak")
        return Verdict("B5", True)

    @staticmethod
    def _multiset(rows: Iterable[Any]) -> list[tuple[object, ...]]:
        return sorted(tuple(round(v, 6) if isinstance(v, float) else v for v in row) for row in rows)

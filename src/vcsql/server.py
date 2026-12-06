"""Single-process team API. Rules, sessions and publication live on the server."""

import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, NoReturn
from urllib.parse import urlsplit

import sqlglot
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer, OAuth2PasswordRequestForm
from fastapi_users import BaseUserManager
from fastapi_users.db import BaseUserDatabase
from fastapi_users.password import PasswordHelper
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import delete, select, update
from starlette.responses import JSONResponse
from starlette.staticfiles import StaticFiles

from .barriers import Verifier
from .execution import PostgreSQLExecutor, SQLiteExecutor
from .llm import MockLLM, OpenAICompatLLM
from .loop import CorrectionLoop
from .store import (
    Audit,
    Job,
    LoginSession,
    Review,
    Setting,
    SettingRevision,
    Store,
    User,
    audit,
    identifier,
    now,
)

PASSWORDS = PasswordHelper()
ACTIVE = {"queued", "running"}


def fail(status: int, code: str) -> NoReturn:
    raise HTTPException(status, code)


@dataclass
class AuthUser:
    id: str
    email: str
    hashed_password: str
    is_active: bool
    is_superuser: bool
    is_verified: bool

    @classmethod
    def from_user(cls, user: User) -> "AuthUser":
        return cls(**{key: getattr(user, key) for key in cls.__dataclass_fields__})


class UserDatabase(BaseUserDatabase[AuthUser, str]):
    def __init__(self, store: Store):
        self.store = store

    async def get(self, id: str) -> AuthUser | None:
        with self.store.sessions() as session:
            user = session.get(User, id)
            return AuthUser.from_user(user) if user else None

    async def get_by_email(self, email: str) -> AuthUser | None:
        with self.store.sessions() as session:
            user = session.scalar(select(User).where(User.email == email.lower()))
            return AuthUser.from_user(user) if user else None

    async def update(self, user: AuthUser, update_dict: dict[str, Any]) -> AuthUser:
        with self.store.transaction() as session:
            stored = session.get(User, user.id)
            if stored is None:
                fail(404, "user_not_found")
            for key, value in update_dict.items():
                setattr(stored, key, value)
            assert stored is not None
            session.flush()
            return AuthUser.from_user(stored)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class UserInput(StrictModel):
    email: str
    password: str = Field(min_length=12, max_length=1024)
    role: Literal["admin", "analyst", "reviewer"] = "analyst"
    is_active: bool = True


class ConnectionInput(StrictModel):
    name: str
    dialect: Literal["sqlite", "postgres"]
    target: str
    grants: dict[str, dict[str, list[str] | Literal["*"]]] = Field(default_factory=dict)
    sensitive_columns: list[str] = Field(default_factory=lambda: ["password_hash"])
    mask_columns: list[str] = Field(default_factory=list)
    model_id: str | None = None
    policy_id: str | None = None

    @model_validator(mode="after")
    def secret_reference(self) -> "ConnectionInput":
        if self.dialect == "postgres" and not self.target.startswith(("env:", "file:")):
            raise ValueError("PostgreSQL requires a secret reference")
        return self


class ModelInput(StrictModel):
    name: str
    base_url: str
    model: str
    secret_ref: str

    @model_validator(mode="after")
    def secret_reference(self) -> "ModelInput":
        url = urlsplit(self.base_url)
        if (not self.secret_ref.startswith(("env:", "file:"))
                or url.scheme not in {"http", "https"} or url.username or url.password):
            raise ValueError("Use an HTTP endpoint and a secret reference")
        return self


class PolicyInput(StrictModel):
    name: str
    max_rows: int = Field(default=1000, ge=1, le=1000)
    max_bytes: int = Field(default=2 * 1024 * 1024, ge=128, le=2 * 1024 * 1024)
    sql_timeout: float = Field(default=10, gt=0, le=10)
    llm_timeout: int = Field(default=30, ge=1, le=30)
    job_timeout: int = Field(default=120, ge=1, le=120)
    required_checks: list[str] = Field(default_factory=lambda: ["B1", "B2", "B3", "B4", "B5"])


class MetricInput(StrictModel):
    name: str
    connection_id: str
    output_alias: str
    expression: str
    dimensions: list[str] = Field(default_factory=list)
    constraints: dict[str, Any] = Field(default_factory=dict)


class QueryInput(StrictModel):
    connection_id: str
    question: str | None = Field(default=None, max_length=16000)
    sql: str | None = Field(default=None, max_length=64000)
    mode: Literal["verify", "execute"] = "execute"
    metric_ids: list[str] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def exclusive(self) -> "QueryInput":
        if bool(self.question and self.question.strip()) == bool(self.sql and self.sql.strip()):
            raise ValueError("Exactly one of question or SQL is required")
        return self


class ReviewInput(StrictModel):
    conclusion: str = Field(min_length=1, max_length=8000)
    sql: str | None = Field(default=None, max_length=64000)


def secret(reference: str) -> str:
    if reference.startswith("env:"):
        return os.environ[reference[4:]]
    if reference.startswith("file:"):
        return Path(reference[5:]).read_text(encoding="utf-8").strip()
    raise ValueError("secret_reference_required")


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def public_user(user: User) -> dict[str, Any]:
    return {"id": user.id, "email": user.email, "role": user.role, "is_active": user.is_active}


def create_user(store: Store, data: UserInput) -> dict[str, Any]:
    with store.transaction() as session:
        user = User(email=data.email.lower(), hashed_password=PASSWORDS.hash(data.password),
                    role=data.role, is_active=data.is_active, is_superuser=data.role == "admin")
        session.add(user)
        session.flush()
        audit(session, user.id, user.id, user.id, "user_created")
        return public_user(user)


class ResultCache:
    def __init__(self, max_bytes: int = 128 * 1024 * 1024, ttl: float = 300):
        self.max_bytes, self.ttl = max_bytes, ttl
        self.entries: OrderedDict[str, tuple[float, bytes]] = OrderedDict()
        self.size = 0

    def discard(self, key: str) -> None:
        entry = self.entries.pop(key, None)
        if entry:
            self.size -= len(entry[1])

    def put(self, key: str, result: dict[str, Any]) -> None:
        self.discard(key)
        for expired, (deadline, _) in list(self.entries.items()):
            if deadline <= time.monotonic():
                self.discard(expired)
        payload = json.dumps(result, ensure_ascii=False, default=str).encode()
        if len(payload) > self.max_bytes:
            return
        while self.size + len(payload) > self.max_bytes:
            self.discard(next(iter(self.entries)))
        self.entries[key] = (time.monotonic() + self.ttl, payload)
        self.size += len(payload)

    def get(self, key: str) -> dict[str, Any]:
        entry = self.entries.get(key)
        if entry is None or entry[0] <= time.monotonic():
            self.discard(key)
            fail(410, "result_expired")
        assert entry is not None
        self.entries.move_to_end(key)
        return json.loads(entry[1])


class Service:
    def __init__(self, store: Store):
        self.store = store
        self.queue: asyncio.Queue[str] = asyncio.Queue(maxsize=20)
        self.lock = asyncio.Lock()
        self.cache = ResultCache()
        self.executors: dict[str, SQLiteExecutor | PostgreSQLExecutor] = {}
        self.workers: list[asyncio.Task] = []

    def cleanup(self) -> None:
        cutoff = now() - timedelta(days=30)
        with self.store.transaction() as session:
            for model in (Job, Review, Audit):
                session.execute(delete(model).where(model.created < cutoff))
            session.execute(delete(LoginSession).where(LoginSession.expires < now()))
        for key, (deadline, _) in list(self.cache.entries.items()):
            if deadline <= time.monotonic():
                self.cache.discard(key)

    async def maintain(self) -> None:
        while True:
            await asyncio.sleep(60)
            try:
                self.cleanup()
            except Exception:
                logging.getLogger("vcsql").error('{"event":"retention_failed"}')

    def access(self, job: Job) -> tuple[Setting, dict[str, Any], dict[str, int]]:
        with self.store.sessions() as session:
            connection = session.get(Setting, job.connection_id)
            if connection is None or connection.kind != "connections":
                fail(403, "connection_denied")
            config = ConnectionInput.model_validate(connection.config)
            grants: dict[str, Any] | None = None
            for user_id in {job.author_id, job.actor_id}:
                user = session.get(User, user_id)
                if user is None or not user.is_active:
                    fail(403, "access_revoked")
                current = config.grants.get(user_id, {})
                if not current:
                    fail(403, "connection_denied")
                if grants is None:
                    grants = current
                else:
                    grants = {table: columns if current[table] == "*" else current[table]
                              if columns == "*" else sorted(set(columns) & set(current[table]))
                              for table, columns in grants.items() if table in current}
            versions = {connection.id: connection.version}
            for item_id in [config.policy_id, config.model_id, *job.request.get("metric_ids", [])]:
                if item_id:
                    setting = session.get(Setting, item_id)
                    if setting is None:
                        fail(409, "setting_unavailable")
                    if setting.kind == "metrics":
                        if setting.config["connection_id"] != connection.id:
                            fail(403, "metric_denied")
                        for formula in [setting.config["expression"], *setting.config["dimensions"]]:
                            for column in sqlglot.parse_one(formula).find_all(sqlglot.exp.Column):
                                allowed = (grants or {}).get(column.table, [])
                                if (not allowed or allowed != "*" and column.name not in allowed
                                        or column.name in config.sensitive_columns):
                                    fail(403, "metric_denied")
                    versions[setting.id] = setting.version
            return connection, grants or {}, versions

    async def submit(self, data: QueryInput, author: str, actor: str,
                     key: str | None = None, parent: str | None = None) -> str:
        fingerprint = digest(data.model_dump())
        async with self.lock:
            with self.store.transaction() as session:
                if key:
                    existing = session.scalar(select(Job).where(Job.author_id == author, Job.key == key))
                    if existing:
                        if existing.fingerprint != fingerprint:
                            fail(409, "idempotency_conflict")
                        return existing.id
                jobs = session.scalars(select(Job).where(Job.author_id == author, Job.status.in_(ACTIVE)))
                if len(list(jobs)) >= 2:
                    fail(429, "user_job_limit")
                if self.queue.full():
                    fail(429, "queue_full")
                job = Job(id=identifier(), author_id=author, actor_id=actor, parent_id=parent,
                          connection_id=data.connection_id, key=key, fingerprint=fingerprint,
                          request=data.model_dump())
                _, _, versions = self.access(job)
                job.trace = {"versions": versions}
                session.add(job)
                audit(session, author, actor, job.id, "queued", versions)
                job_id = job.id
            self.queue.put_nowait(job_id)
            return job_id

    def execute(self, job: Job) -> tuple[dict[str, Any], dict[str, Any] | None]:
        connection, grants, versions = self.access(job)
        config = ConnectionInput.model_validate(connection.config)
        executor = (SQLiteExecutor.open(config.target) if config.dialect == "sqlite"
                    else PostgreSQLExecutor(secret(config.target)))
        self.executors[job.id] = executor
        try:
            max_rows = 1000
            policy = PolicyInput(name="default")
            required = ["B1", "B2", "B3", "B4", "B5"]
            with self.store.sessions() as session:
                if config.policy_id:
                    setting = session.get(Setting, config.policy_id)
                    assert setting is not None
                    policy = PolicyInput.model_validate(setting.config)
                    max_rows, required = policy.max_rows, policy.required_checks
                model = session.get(Setting, config.model_id) if config.model_id else None
                metrics = []
                for metric_id in job.request["metric_ids"]:
                    metric = session.get(Setting, metric_id)
                    if metric is None or metric.kind != "metrics" or metric.config["connection_id"] != connection.id:
                        raise ValueError("metric_not_available")
                    metrics.append(metric.config)
            llm = MockLLM([job.request["sql"]]) if job.request.get("sql") else (
                OpenAICompatLLM(model.config["base_url"], secret(model.config["secret_ref"]),
                                model.config["model"]) if model else None)
            if llm is None:
                raise ValueError("model_not_configured")
            if isinstance(llm, OpenAICompatLLM):
                llm.dialect = config.dialect
                llm.timeout = policy.llm_timeout
            if isinstance(executor, PostgreSQLExecutor):
                executor.timeout_ms = int(policy.sql_timeout * 1000)
            else:
                executor.timeout = policy.sql_timeout
            verifier = Verifier(executor if isinstance(executor, PostgreSQLExecutor) else executor.con,
                                max_rows=max_rows, grants=grants,
                                sensitive_columns=set(config.sensitive_columns),
                                mask_columns=set(config.mask_columns), metrics=metrics)
            verifier.max_bytes = policy.max_bytes
            verifier.executor = executor
            unavailable = any(check not in {"B1", "B2", "B3", "B4", "B5"} for check in required)
            outcome = CorrectionLoop(verifier, llm, 1 if job.request.get("sql") else 3).run(
                job.request.get("question") or "", mode="verify" if unavailable else job.request["mode"])
            result = None
            trace = asdict(outcome)
            trace.pop("result")
            trace.pop("reference_result")
            trace["versions"] = versions
            if not metrics:
                trace["coverage"]["B4"] = "no_metrics_selected"
            if outcome.status in {"accepted", "verified"} and unavailable:
                trace["status"] = "escalated"
                trace["reason"] = "mandatory_check_unavailable"
                trace["coverage"]["B4"] = "not_run"
            elif outcome.status == "accepted" and verifier.result:
                result = asdict(verifier.result)
            return trace, result
        finally:
            executor.con.close()
            self.executors.pop(job.id, None)

    async def worker(self) -> None:
        while True:
            job_id = await self.queue.get()
            try:
                with self.store.transaction() as session:
                    job = session.get(Job, job_id)
                    if job is None or job.status != "queued":
                        continue
                    self.access(job)
                    audit(session, job.author_id, job.actor_id, job.id, "running")
                    job.status = "running"
                timeout = 120
                with self.store.sessions() as session:
                    connection = session.get(Setting, job.connection_id)
                    policy_id = connection.config.get("policy_id") if connection else None
                    policy_setting = session.get(Setting, policy_id) if policy_id else None
                    if policy_setting:
                        timeout = PolicyInput.model_validate(policy_setting.config).job_timeout
                execution = asyncio.create_task(asyncio.to_thread(self.execute, job))
                try:
                    trace, result = await asyncio.wait_for(asyncio.shield(execution), timeout)
                except (TimeoutError, asyncio.CancelledError):
                    if job_id in self.executors:
                        self.executors[job_id].cancel()
                    # Keep this worker slot occupied until the bounded operation
                    # exits; cancellation must not increase executor concurrency.
                    await asyncio.gather(execution, return_exceptions=True)
                    raise
                with self.store.transaction() as session:
                    stored = session.get(Job, job_id)
                    assert stored is not None
                    if stored.status == "cancelled":
                        continue
                    _, _, versions = self.access(stored)
                    if versions != trace["versions"]:
                        fail(403, "access_changed")
                    audit(session, job.author_id, job.actor_id, job.id, trace["status"], versions)
                    stored.status, stored.trace = trace["status"], trace
                if result:
                    self.cache.put(job_id, result)
            except asyncio.CancelledError:
                if job_id in self.executors:
                    self.executors[job_id].cancel()
                raise
            except Exception as exc:
                if job_id in self.executors:
                    self.executors[job_id].cancel()
                try:
                    with self.store.transaction() as session:
                        stored = session.get(Job, job_id)
                        if stored and stored.status in ACTIVE:
                            stored.status = "failed"
                            stored.trace = {"error": "timeout" if isinstance(exc, TimeoutError) else "job_failed"}
                except Exception:
                    logging.getLogger("vcsql").error(json.dumps({"event": "service_storage_unavailable", "job_id": job_id}))
            finally:
                logging.getLogger("vcsql").info(json.dumps({"event": "job_finished", "job_id": job_id}))
                self.queue.task_done()


def create_app(url: str | None = None) -> FastAPI:
    store = Store(url or os.environ["VCSQL_SERVICE_URL"])
    service = Service(store)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        lease = store.engine.connect()
        if (store.engine.dialect.name == "postgresql"
                and not lease.exec_driver_sql("SELECT pg_try_advisory_lock(8675309041)").scalar()):
            lease.close()
            raise RuntimeError("another_server_is_running")
        with store.transaction() as session:
            session.execute(update(Job).where(Job.status.in_(ACTIVE)).values(
                status="failed", trace={"error": "server_restarted"}))
        service.cleanup()
        service.workers = [asyncio.create_task(service.worker()) for _ in range(4)]
        maintenance = asyncio.create_task(service.maintain())
        yield
        maintenance.cancel()
        await asyncio.gather(maintenance, return_exceptions=True)
        for worker in service.workers:
            worker.cancel()
        await asyncio.gather(*service.workers, return_exceptions=True)
        if store.engine.dialect.name == "postgresql":
            lease.exec_driver_sql("SELECT pg_advisory_unlock(8675309041)")
        lease.close()
        store.engine.dispose()

    app = FastAPI(title="VCSQL", lifespan=lifespan)
    app.state.service = service
    app.state.store = store
    app.mount("/assets", StaticFiles(directory=Path(__file__).parent / "web"), name="assets")

    @app.get("/", include_in_schema=False)
    def website() -> Any:
        from starlette.responses import FileResponse

        return FileResponse(Path(__file__).parent / "web" / "index.html")

    bearer = HTTPBearer()

    @app.exception_handler(ValidationError)
    async def invalid_setting(request: Any, exc: ValidationError) -> JSONResponse:
        return JSONResponse({"detail": "invalid_setting"}, status_code=422)

    @app.exception_handler(Exception)
    async def technical_error(request: Any, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": "technical_error"}, status_code=503)

    def current(credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer)]) -> User:
        with store.sessions() as session:
            login = session.get(LoginSession, digest(credentials.credentials))
            if login is None or login.expires.replace(tzinfo=UTC) <= now():
                fail(401, "session_expired")
            assert login is not None
            user = session.get(User, login.user_id)
            if user is None or not user.is_active:
                fail(401, "session_revoked")
            assert user is not None
            return user

    def admin(user: Annotated[User, Depends(current)]) -> User:
        if user.role != "admin":
            fail(403, "admin_required")
        return user

    def owned(job_id: str, user: User, reviewer: bool = False) -> Job:
        with store.sessions() as session:
            job = session.get(Job, job_id)
            if job is None or (job.author_id != user.id and not (
                reviewer and user.role in {"admin", "reviewer"})):
                fail(404, "query_not_found")
            assert job is not None
            service.access(job)
            if user.id != job.author_id:
                service.access(Job(author_id=job.author_id, actor_id=user.id,
                                   connection_id=job.connection_id, request=job.request))
            return job

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/ready")
    def ready() -> dict:
        with store.sessions() as session:
            session.execute(select(Setting.id).limit(1))
        return {"status": "ready"}

    @app.post("/v1/auth/login")
    async def login(form: Annotated[OAuth2PasswordRequestForm, Depends()]) -> dict:
        manager = BaseUserManager(UserDatabase(store), PASSWORDS)
        user = await manager.authenticate(form)
        if user is None or not user.is_active:
            fail(401, "invalid_credentials")
        assert user is not None
        token = secrets.token_urlsafe(32)
        with store.transaction() as session:
            session.add(LoginSession(token=digest(token), user_id=user.id,
                                     expires=now() + timedelta(hours=8)))
            audit(session, user.id, user.id, user.id, "login")
        return {"access_token": token, "token_type": "bearer"}

    @app.post("/v1/auth/logout", status_code=204)
    def logout(user: Annotated[User, Depends(current)],
               credentials: Annotated[HTTPAuthorizationCredentials, Depends(bearer)]) -> None:
        with store.transaction() as session:
            session.execute(delete(LoginSession).where(LoginSession.token == digest(credentials.credentials)))
            audit(session, user.id, user.id, user.id, "logout")

    @app.get("/v1/auth/me")
    def me(user: Annotated[User, Depends(current)]) -> dict:
        return public_user(user)

    @app.get("/v1/users")
    def users(user: Annotated[User, Depends(admin)]) -> list[dict]:
        with store.sessions() as session:
            return [public_user(u) for u in session.scalars(select(User))]

    @app.post("/v1/users", status_code=201)
    def add_user(data: UserInput, user: Annotated[User, Depends(admin)]) -> dict:
        return create_user(store, data)

    @app.put("/v1/users/{user_id}")
    def change_user(user_id: str, data: UserInput, user: Annotated[User, Depends(admin)]) -> dict:
        with store.transaction() as session:
            target = session.get(User, user_id)
            if target is None:
                fail(404, "user_not_found")
            assert target is not None
            target.email, target.role, target.is_active = data.email.lower(), data.role, data.is_active
            target.hashed_password = PASSWORDS.hash(data.password)
            target.is_superuser = data.role == "admin"
            session.execute(delete(LoginSession).where(LoginSession.user_id == user_id))
            audit(session, user.id, user.id, user_id, "user_updated")
            return public_user(target)

    schemas: dict[str, type[BaseModel]] = {
        "connections": ConnectionInput, "model-profiles": ModelInput,
        "policies": PolicyInput, "metrics": MetricInput}

    def setting_visible(setting: Setting, user: User) -> bool:
        if user.role == "admin":
            return True
        if setting.kind == "metrics":
            try:
                service.access(Job(author_id=user.id, actor_id=user.id,
                                   connection_id=setting.config["connection_id"],
                                   request={"metric_ids": [setting.id]}))
                return True
            except HTTPException:
                return False
        with store.sessions() as session:
            connection = setting if setting.kind == "connections" else session.get(
                Setting, setting.config.get("connection_id", ""))
            return bool(connection and connection.config.get("grants", {}).get(user.id))

    def settings(kind: str, user: Annotated[User, Depends(current)]) -> list[dict]:
        if kind not in schemas:
            fail(404, "not_found")
        with store.sessions() as session:
            result = []
            for setting in session.scalars(select(Setting).where(Setting.kind == kind)):
                if setting_visible(setting, user):
                    config = dict(setting.config)
                    if user.role != "admin":
                        for key in ("target", "secret_ref", "grants"):
                            config.pop(key, None)
                    result.append({"id": setting.id, "version": setting.version, **config})
            return result

    def add_setting(kind: str, data: dict, user: Annotated[User, Depends(admin)]) -> dict:
        if kind not in schemas:
            fail(404, "not_found")
        validated = schemas[kind].model_validate(data).model_dump()
        with store.transaction() as session:
            setting = Setting(kind=kind, name=validated["name"], config=validated)
            session.add(setting)
            session.flush()
            session.add(SettingRevision(setting_id=setting.id, version=setting.version,
                                        config=validated, actor_id=user.id))
            audit(session, user.id, user.id, setting.id, "setting_created")
            return {"id": setting.id, "version": setting.version}

    def change_setting(kind: str, setting_id: str, data: dict,
                       user: Annotated[User, Depends(admin)]) -> dict:
        if kind not in schemas:
            fail(404, "not_found")
        validated = schemas[kind].model_validate(data).model_dump()
        with store.transaction() as session:
            setting = session.get(Setting, setting_id)
            if setting is None or setting.kind != kind:
                fail(404, "setting_not_found")
            assert setting is not None
            setting.config, setting.name = validated, validated["name"]
            setting.version += 1
            session.add(SettingRevision(setting_id=setting.id, version=setting.version,
                                        config=validated, actor_id=user.id))
            audit(session, user.id, user.id, setting.id, "setting_updated")
            return {"id": setting.id, "version": setting.version}

    @app.post("/v1/queries", status_code=202)
    async def submit(data: QueryInput, user: Annotated[User, Depends(current)],
                     idempotency_key: Annotated[str | None, Header(max_length=200)] = None) -> dict:
        return {"id": await service.submit(data, user.id, user.id, idempotency_key)}

    @app.get("/v1/queries")
    def history(user: Annotated[User, Depends(current)], q: str = "", status: str = "") -> list[dict]:
        with store.sessions() as session:
            jobs = session.scalars(select(Job).where(Job.author_id == user.id).order_by(Job.created.desc()).limit(200))
            return [{"id": j.id, "status": j.status, "created": j.created}
                    for j in jobs if (not status or j.status == status) and q in json.dumps(j.request)]

    @app.get("/v1/queries/{job_id}")
    def query(job_id: str, user: Annotated[User, Depends(current)]) -> dict:
        job = owned(job_id, user, True)
        return {"id": job.id, "status": job.status, "parent_id": job.parent_id, **job.trace}

    @app.get("/v1/queries/{job_id}/result")
    async def result(job_id: str, user: Annotated[User, Depends(current)]) -> dict:
        job = owned(job_id, user)
        if job.status != "accepted":
            fail(409, "result_unavailable")
        _, _, versions = service.access(job)
        if versions != job.trace.get("versions"):
            service.cache.discard(job_id)
            fail(403, "access_changed")
        return service.cache.get(job_id)

    @app.post("/v1/queries/{job_id}/cancel")
    async def cancel(job_id: str, user: Annotated[User, Depends(current)]) -> dict:
        job = owned(job_id, user)
        with store.transaction() as session:
            stored = session.get(Job, job.id)
            assert stored is not None
            if stored.status in ACTIVE:
                audit(session, user.id, user.id, job.id, "cancelled")
                stored.status = "cancelled"
        if job_id in service.executors:
            service.executors[job_id].cancel()
        return {"id": job_id, "status": stored.status}

    @app.get("/v1/reviews")
    def reviews(user: Annotated[User, Depends(current)]) -> list[dict]:
        if user.role not in {"admin", "reviewer"}:
            fail(403, "reviewer_required")
        with store.sessions() as session:
            closed = select(Review.job_id)
            return [{"id": j.id, "status": j.status} for j in session.scalars(
                select(Job).where(Job.status == "escalated", Job.id.not_in(closed)))]

    def inspect_connection(connection_id: str, user: User) -> dict:
        job = Job(author_id=user.id, actor_id=user.id, connection_id=connection_id,
                  request={"metric_ids": []})
        setting, grants, _ = service.access(job)
        config = ConnectionInput.model_validate(setting.config)
        executor = (SQLiteExecutor.open(config.target) if config.dialect == "sqlite" else
                    PostgreSQLExecutor(secret(config.target)))
        try:
            verifier = Verifier(executor if isinstance(executor, PostgreSQLExecutor) else executor.con,
                                grants=grants, sensitive_columns=set(config.sensitive_columns))
            return {"schema": verifier.allowed_schema(), "status": "ok"}
        finally:
            executor.con.close()

    @app.get("/v1/connections/{connection_id}/schema")
    async def connection_schema(connection_id: str, user: Annotated[User, Depends(current)]) -> dict:
        return await asyncio.to_thread(inspect_connection, connection_id, user)

    @app.post("/v1/connections/{connection_id}/test")
    async def connection_test(connection_id: str, user: Annotated[User, Depends(current)]) -> dict:
        return await asyncio.to_thread(inspect_connection, connection_id, user)

    @app.get("/v1/telemetry")
    def telemetry(user: Annotated[User, Depends(admin)]) -> dict:
        from sqlalchemy import func

        with store.sessions() as session:
            counts = session.execute(select(Job.status, func.count()).group_by(Job.status)).all()
            traces = list(session.scalars(select(Job.trace)))
        durations = sorted(float(t.get("latency_ms", 0)) for t in traces)
        return {"jobs": {status: count for status, count in counts}, "queued": service.queue.qsize(),
                "active": len(service.executors), "result_cache_bytes": service.cache.size,
                "attempts": sum(t.get("attempts", 0) for t in traces),
                "timeouts": sum(t.get("error") == "timeout" for t in traces),
                "errors": sum(bool(t.get("error")) for t in traces),
                "duration_ms_total": sum(durations),
                "duration_ms_p95": durations[min(len(durations) - 1, int(len(durations) * 0.95))] if durations else 0}

    @app.post("/v1/queries/{job_id}/reviews")
    async def review(job_id: str, data: ReviewInput,
                     user: Annotated[User, Depends(current)]) -> dict:
        if user.role not in {"admin", "reviewer"}:
            fail(403, "reviewer_required")
        job = owned(job_id, user, True)
        if job.status != "escalated":
            fail(409, "review_unavailable")
        child = None
        if data.sql:
            request = QueryInput(**{**job.request, "question": None, "sql": data.sql})
            child = await service.submit(request, job.author_id, user.id, parent=job.id)
        with store.transaction() as session:
            session.add(Review(job_id=job_id, actor_id=user.id, conclusion=data.conclusion, child_id=child))
            audit(session, job.author_id, user.id, job.id, "review_closed")
        return {"child_id": child}

    app.add_api_route("/v1/{kind}", settings, methods=["GET"])
    app.add_api_route("/v1/{kind}", add_setting, methods=["POST"], status_code=201)
    app.add_api_route("/v1/{kind}/{setting_id}", change_setting, methods=["PUT"])
    return app

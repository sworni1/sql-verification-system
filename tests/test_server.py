"""API isolation, idempotency, revocation and publication contracts."""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from vcsql.schema import build_demo_db
from vcsql.server import ResultCache, UserInput, create_app, create_user
from vcsql.store import Job, Store


@pytest.fixture()
def api(tmp_path):
    target = tmp_path / "target.db"
    build_demo_db(str(target)).close()
    url = "sqlite:///" + (tmp_path / "service.db").as_posix()
    store = Store(url)
    store.initialize()
    admin = create_user(store, UserInput(email="admin@example.test", password="long-secret-123", role="admin"))
    analyst = create_user(store, UserInput(email="analyst@example.test", password="long-secret-123"))
    reviewer = create_user(store, UserInput(email="reviewer@example.test", password="long-secret-123", role="reviewer"))
    app = create_app(url)
    with TestClient(app, raise_server_exceptions=False) as client:
        def login(email):
            response = client.post("/v1/auth/login", data={"username": email, "password": "long-secret-123"})
            assert response.status_code == 200, response.text
            return {"Authorization": "Bearer " + response.json()["access_token"]}

        headers = login(admin["email"])
        config = {"name": "demo", "dialect": "sqlite", "target": str(target),
                  "grants": {u["id"]: {"regions": "*"} for u in (admin, analyst, reviewer)}}
        response = client.post("/v1/connections", json=config, headers=headers)
        assert response.status_code == 201, response.text
        yield client, headers, login(analyst["email"]), login(reviewer["email"]), response.json()["id"], config
    store.engine.dispose()


def wait(client, headers, job_id):
    for _ in range(100):
        response = client.get(f"/v1/queries/{job_id}", headers=headers)
        assert response.status_code == 200, response.text
        if response.json()["status"] not in {"queued", "running"}:
            return response.json()
        time.sleep(0.01)
    pytest.fail("Job did not finish")


def test_website_and_assets(api):
    client, _, _, _, _, _ = api
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert 'lang="ru"' in response.text
    assert 'id="query-form"' in response.text
    for path in ("/assets/style.css", "/assets/app.js"):
        assert client.get(path).status_code == 200
    assert client.get("/assets/missing.js").status_code == 404
    assert client.get("/v1/auth/me").status_code in {401, 403}


def test_query_idempotency_and_isolation(api):
    client, admin, analyst, reviewer, connection, _ = api
    request = {"connection_id": connection, "sql": "SELECT name FROM regions"}
    headers = {**analyst, "Idempotency-Key": "one"}
    response = client.post("/v1/queries", json=request, headers=headers)
    assert response.status_code == 202, response.text
    job = response.json()["id"]
    assert client.post("/v1/queries", json=request, headers=headers).json()["id"] == job
    assert client.post("/v1/queries", json={**request, "sql": "SELECT 1"}, headers=headers).status_code == 409
    outcome = wait(client, analyst, job)
    assert outcome["status"] == "accepted", outcome
    assert outcome["coverage"]["B5"] == "passed"
    assert len(client.get(f"/v1/queries/{job}/result", headers=analyst).json()["rows"]) == 3
    assert client.get(f"/v1/queries/{job}/result", headers=reviewer).status_code == 404
    assert client.get("/v1/queries", headers=admin).json() == []
    with client.app.state.store.sessions() as session:
        stored = session.scalar(select(Job).where(Job.id == job))
        assert "rows" not in stored.trace
        assert "Москва" not in str(stored.trace)


def test_logout_and_permissions(api):
    client, admin, analyst, _, connection, config = api
    assert client.get("/v1/users", headers=analyst).status_code == 403
    assert client.post("/v1/queries", json={"connection_id": connection, "sql": "SELECT 1", "question": "q"}, headers=analyst).status_code == 422
    assert client.get("/health").status_code == 200
    assert client.get("/ready").status_code == 200
    assert "target" not in client.get("/v1/connections", headers=analyst).json()[0]
    denied = {**config, "grants": {}}
    assert client.put(f"/v1/connections/{connection}", json=denied, headers=admin).status_code == 200
    assert client.post("/v1/queries", json={"connection_id": connection, "sql": "SELECT 1"}, headers=analyst).status_code == 403
    assert client.post("/v1/auth/logout", headers=analyst).status_code == 204
    assert client.get("/v1/auth/me", headers=analyst).status_code == 401


def test_verify_rejection_and_expiry(api):
    client, _, analyst, _, connection, _ = api
    response = client.post("/v1/queries", json={"connection_id": connection, "sql": "SELECT name FROM regions", "mode": "verify"}, headers=analyst)
    job = response.json()["id"]
    assert wait(client, analyst, job)["status"] == "verified"
    assert client.get(f"/v1/queries/{job}/result", headers=analyst).status_code == 409
    response = client.post("/v1/queries", json={"connection_id": connection, "sql": "DELETE FROM regions"}, headers=analyst)
    assert wait(client, analyst, response.json()["id"])["status"] == "rejected"


def test_cache_eviction_and_expiration():
    cache = ResultCache(max_bytes=20, ttl=300)
    cache.put("a", {"rows": [1]})
    cache.put("b", {"rows": [2]})
    assert cache.get("b") == {"rows": [2]}
    with pytest.raises(Exception) as exc:
        cache.get("a")
    assert exc.value.status_code == 410
    cache.ttl = -1
    cache.put("c", {})
    with pytest.raises(Exception) as exc:
        cache.get("c")
    assert exc.value.detail == "result_expired"


def test_schema_metrics_and_review(api):
    client, admin, analyst, reviewer, connection, config = api
    assert client.get(f"/v1/connections/{connection}/schema", headers=analyst).json()["schema"] == "regions (id, name)"
    assert client.post(f"/v1/connections/{connection}/test", headers=analyst).status_code == 200
    assert client.get("/v1/telemetry", headers=admin).status_code == 200
    metric = {"name": "region count", "connection_id": connection, "output_alias": "n",
              "expression": "COUNT(regions.id)", "constraints": {"max_value": 1}}
    response = client.post("/v1/metrics", json=metric, headers=admin)
    assert response.status_code == 201
    metric_id = response.json()["id"]
    request = {"connection_id": connection, "sql": "SELECT COUNT(r.id) AS n FROM regions r", "metric_ids": [metric_id]}
    job = client.post("/v1/queries", json=request, headers=analyst).json()["id"]
    outcome = wait(client, analyst, job)
    assert outcome["status"] == "escalated", outcome
    assert outcome["trace"][-1]["verdicts"][-1]["code"] == "metric_anomaly"
    assert client.get("/v1/reviews", headers=analyst).status_code == 403
    assert client.get("/v1/reviews", headers=reviewer).json()[0]["id"] == job
    review = client.post(f"/v1/queries/{job}/reviews", headers=reviewer,
                         json={"conclusion": "Ограничить набор", "sql": "SELECT COUNT(r.id) AS n FROM regions r WHERE r.id=1"})
    assert review.status_code == 200, review.text
    child = review.json()["child_id"]
    assert wait(client, analyst, child)["status"] == "accepted"
    assert client.get(f"/v1/queries/{job}", headers=analyst).json()["status"] == "escalated"
    assert client.get("/v1/reviews", headers=reviewer).json() == []
    assert client.get(f"/v1/queries/{child}/result", headers=analyst).json()["rows"] == [[1]]
    assert client.post(f"/v1/queries/{child}/cancel", headers=analyst).json()["status"] == "accepted"
    config["grants"] = {}
    client.put(f"/v1/connections/{connection}", json=config, headers=admin)
    assert client.get(f"/v1/queries/{child}/result", headers=analyst).status_code == 403


def test_admin_validation_and_users(api):
    client, admin, analyst, _, connection, config = api
    assert client.get("/v1/unknown", headers=admin).status_code == 404
    assert client.post("/v1/unknown", json={}, headers=admin).status_code == 404
    assert client.post("/v1/metrics", json={}, headers=admin).status_code == 422
    response = client.post("/v1/users", json={"email": "new@example.test", "password": "new-password-123"}, headers=admin)
    assert response.status_code == 201
    user_id = response.json()["id"]
    response = client.put(f"/v1/users/{user_id}", json={"email": "new@example.test", "password": "new-password-456", "is_active": False}, headers=admin)
    assert response.status_code == 200
    assert client.get("/v1/users", headers=admin).status_code == 200
    assert client.post("/v1/auth/login", data={"username": "missing", "password": "wrong"}).status_code == 401
    assert client.get("/v1/auth/me", headers={"Authorization": "Bearer missing"}).status_code == 401
    policy = client.post("/v1/policies", json={"name": "mandatory", "required_checks": ["external"]}, headers=admin).json()["id"]
    client.put(f"/v1/connections/{connection}", json={**config, "policy_id": policy}, headers=admin)
    job = client.post("/v1/queries", json={"connection_id": connection, "sql": "SELECT 1"}, headers=analyst).json()["id"]
    assert wait(client, analyst, job)["reason"] == "mandatory_check_unavailable"


def test_result_expiry_without_execution(api):
    client, _, analyst, _, connection, _ = api
    job = client.post("/v1/queries", json={"connection_id": connection, "sql": "SELECT 1"}, headers=analyst).json()["id"]
    assert wait(client, analyst, job)["status"] == "accepted"
    client.app.state.service.cache.discard(job)
    assert client.get(f"/v1/queries/{job}/result", headers=analyst).status_code == 410
    assert client.get(f"/v1/queries/{job}", headers=analyst).json()["attempts"] == 1


def test_audit_failure_blocks_publication(api, monkeypatch):
    from vcsql import server

    client, _, analyst, _, connection, _ = api
    original = server.audit

    def broken(session, author, actor, obj, decision, versions=None):
        if decision == "accepted":
            raise OSError("audit_unavailable")
        original(session, author, actor, obj, decision, versions)

    monkeypatch.setattr(server, "audit", broken)
    job = client.post("/v1/queries", json={"connection_id": connection, "sql": "SELECT 1"}, headers=analyst).json()["id"]
    assert wait(client, analyst, job)["status"] == "failed"
    assert client.get(f"/v1/queries/{job}/result", headers=analyst).status_code == 409
    assert job not in client.app.state.service.cache.entries


def test_user_limit_queue_overflow_and_cancel(api):
    client, _, analyst, _, connection, _ = api
    service = client.app.state.service

    async def suspend():
        for worker in service.workers:
            worker.cancel()
        await asyncio.gather(*service.workers, return_exceptions=True)

    client.portal.call(suspend)
    request = {"connection_id": connection, "sql": "SELECT 1"}
    one = client.post("/v1/queries", json=request, headers=analyst).json()["id"]
    assert client.post("/v1/queries", json=request, headers=analyst).status_code == 202
    assert client.post("/v1/queries", json=request, headers=analyst).json()["detail"] == "user_job_limit"
    assert client.post(f"/v1/queries/{one}/cancel", headers=analyst).json()["status"] == "cancelled"
    while not service.queue.full():
        service.queue.put_nowait("unused")
    assert client.post("/v1/queries", json=request, headers=analyst).json()["detail"] == "queue_full"


def test_restart_marks_unfinished(api):
    client, _, analyst, _, connection, _ = api
    store = client.app.state.store
    user_id = client.get("/v1/auth/me", headers=analyst).json()["id"]
    with store.transaction() as session:
        job = Job(author_id=user_id, actor_id=user_id, connection_id=connection,
                  fingerprint="test", status="running", request={"metric_ids": []})
        session.add(job)
        session.flush()
        job_id = job.id
    with TestClient(create_app(str(store.engine.url))) as restarted:
        response = restarted.get(f"/v1/queries/{job_id}", headers=analyst)
        assert response.json()["status"] == "failed"
        assert response.json()["error"] == "server_restarted"


def test_llm_failure_is_technical(api, monkeypatch):
    from vcsql.llm import OpenAICompatLLM

    client, admin, analyst, _, connection, config = api
    monkeypatch.setenv("TEST_LLM_SECRET", "never-log-me")
    model = client.post("/v1/model-profiles", json={"name": "broken", "base_url": "https://example.test", "model": "model", "secret_ref": "env:TEST_LLM_SECRET"}, headers=admin).json()["id"]
    client.put(f"/v1/connections/{connection}", json={**config, "model_id": model}, headers=admin)

    def fail_generate(*args, **kwargs):
        raise TimeoutError("must-not-be-published")

    monkeypatch.setattr(OpenAICompatLLM, "generate", fail_generate)
    job = client.post("/v1/queries", json={"connection_id": connection, "question": "count"}, headers=analyst).json()["id"]
    response = wait(client, analyst, job)
    assert response["status"] == "failed"
    assert "must-not-be-published" not in str(response)
    assert "never-log-me" not in str(response)


def test_llm_repair_context_excludes_results_and_secrets(api, monkeypatch):
    import json

    client, admin, analyst, _, connection, config = api
    monkeypatch.setenv("TEST_LLM_SECRET", "never-log-me")
    model = client.post("/v1/model-profiles", json={"name": "working", "base_url": "https://example.test", "model": "model", "secret_ref": "env:TEST_LLM_SECRET"}, headers=admin).json()["id"]
    client.put(f"/v1/connections/{connection}", json={**config, "model_id": model}, headers=admin)
    prompts = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            sql = "SELECT nonexistent FROM regions" if len(prompts) == 1 else "SELECT name FROM regions"
            return json.dumps({"choices": [{"message": {"content": sql}}]}).encode()

    def request(req, timeout):
        prompts.append(json.loads(req.data))
        return Response()

    monkeypatch.setattr("urllib.request.urlopen", request)
    job = client.post("/v1/queries", json={"connection_id": connection, "question": "List regions"}, headers=analyst).json()["id"]
    response = wait(client, analyst, job)
    assert response["status"] == "accepted", response
    assert response["attempts"] == 2
    assert len(prompts) == 2
    serialized = json.dumps(prompts, ensure_ascii=False)
    for forbidden in ("Москва", "Казань", "password_hash", "audit_log", "never-log-me"):
        assert forbidden not in serialized
    assert "regions (id, name)" in serialized

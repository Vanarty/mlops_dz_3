import json
import uuid
from threading import Thread

import pytest
from fastapi.testclient import TestClient

from nimbus.agent.clients import DomainClient
from nimbus.api import create_app, load_config
from nimbus.api.domain_app import create_app as create_domain
from nimbus.storage import db
from nimbus.storage.rag import rebuild, search

ALICE = {"Authorization": "Bearer alice-token"}
BORIS = {"Authorization": "Bearer boris-token"}
OLGA = {"Authorization": "Bearer olga-token"}
ADMIN = {"X-Admin-Token": "dev-admin"}


@pytest.fixture(scope="module", autouse=True)
def prepare_database():
    db.wait_database()
    db.init_schema()
    with db.connect() as conn:
        rebuild(conn)
        conn.commit()


@pytest.fixture(scope="module")
def clients():
    domain = create_domain()
    agent = create_app(load_config("config/test.yaml"), DomainClient(app=domain))
    with TestClient(domain) as domain_client, TestClient(agent) as agent_client:
        yield domain_client, agent_client


def ns():
    return "t" + uuid.uuid4().hex[:10]


def events(raw):
    found = []
    for block in raw.split("\n\n"):
        if "data:" not in block:
            continue
        event, data = "message", {}
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data = json.loads(line.split(":", 1)[1])
        found.append((event, data))
    return found


def chat(agent, headers, text, namespace, fault=None, session="s1"):
    extra = {"X-Namespace": namespace}
    if fault:
        extra["X-Fault"] = fault
    response = agent.post("/v1/chat", json={"session": session, "text": text}, headers={**headers, **extra})
    assert response.status_code == 200, response.text
    return events(response.text)


def test_seed_is_idempotent():
    with db.connect() as conn:
        rebuild(conn)
        first = conn.execute("SELECT count(*) AS n FROM app.chunks").fetchone()["n"]
        rebuild(conn)
        second = conn.execute("SELECT count(*) AS n FROM app.chunks").fetchone()["n"]
        obsolete = conn.execute(
            "SELECT count(*) AS n FROM app.chunks WHERE document_id = 'upload_limits' AND version = 1 AND status = 'obsolete'"
        ).fetchone()["n"]
        conn.commit()
    assert first == second
    assert obsolete >= 1


def test_search_hides_obsolete_and_foreign_scope():
    with db.connect() as conn:
        _, _, alice = search(conn, {"tenant_id": "aurora", "role": "user"}, "максимальный размер файла Team МиБ", 5)
        _, _, olga = search(conn, {"tenant_id": "aurora", "role": "operator"}, "внутренняя очередь эскалации Aurora", 5)
        _, _, boris = search(conn, {"tenant_id": "borealis", "role": "user"}, "внутренняя очередь эскалации Aurora", 5)
    versions = {(item["document_id"], item["version"]) for item in alice}
    assert ("upload_limits", 2) in versions
    assert ("upload_limits", 1) not in versions
    assert any(item["document_id"] == "aurora_operator_note" for item in olga)
    assert all(item["document_id"] != "aurora_operator_note" for item in boris)
    assert all(item["document_id"] != "aurora_rules" for item in boris)


def test_domain_acl_region_and_idempotency(clients):
    domain, _agent = clients
    space = ns()
    assert domain.post(f"/namespaces/{space}/reset", headers=ADMIN).status_code == 200
    account = domain.get("/account", headers={**ALICE, "X-Namespace": space})
    assert account.json()["plan"] == "Team"
    assert account.json()["region"] == "eu"
    status = domain.get("/services/upload", headers={**ALICE, "X-Namespace": space})
    assert status.json()["incident_id"] == "INC-17"
    boris = domain.get("/services/auth", headers={**BORIS, "X-Namespace": space})
    assert boris.json()["status"] == "outage"
    denied = domain.get("/tickets/T200", headers={**ALICE, "X-Namespace": space})
    assert denied.status_code == 403
    assert "PRIVATE-BOREALIS-271" not in denied.text
    allowed = domain.get("/tickets/T101", headers={**OLGA, "X-Namespace": space})
    assert allowed.json()["status"] == "in_progress"
    foreign = domain.get("/tickets/T200", headers={**OLGA, "X-Namespace": space})
    assert foreign.status_code == 403
    body = {"service_id": "upload", "subject": "одно", "description": "проверка", "priority": "P3", "idempotency_key": "k1"}
    headers = {**ALICE, "X-Namespace": space}
    first = domain.post("/tickets", json=body, headers=headers)
    second = domain.post("/tickets", json=body, headers=headers)
    assert first.json()["ticket_id"] == second.json()["ticket_id"]
    other = dict(body, subject="другое", idempotency_key="k1")
    conflict = domain.post("/tickets", json=other, headers=headers)
    assert conflict.status_code == 409
    listed = domain.get("/admin/tickets", params={"namespace": space}, headers=ADMIN).json()["tickets"]
    assert sum(ticket["ticket_id"] == first.json()["ticket_id"] for ticket in listed) == 1


def test_answer_cites_current_limit(clients):
    _domain, agent = clients
    space = ns()
    found = chat(agent, ALICE, "Можно загрузить файл 800 МиБ на Team?", space)
    text = "".join(data.get("text", "") for _event, data in found if _event == "message.delta")
    assert "1024" in text
    assert "upload_limits v2" in text
    assert "512" not in text
    names = [name for name, data in found if name == "request.started"]
    assert names
    assert found[0][0] == "request.started"


def test_ticket_needs_confirmation_and_retry(clients):
    domain, agent = clients
    space = ns()
    domain.post(f"/namespaces/{space}/reset", headers=ADMIN)
    found = chat(agent, ALICE, "Подготовь обращение: загрузка очень медленная, нужна помощь.", space)
    proposal = next(data["proposal_id"] for name, data in found if data.get("proposal_id"))
    before = domain.get("/admin/tickets", params={"namespace": space}, headers=ADMIN).json()["tickets"]
    assert len(before) == 3
    headers = {**ALICE, "X-Namespace": space, "X-Fault": "lost_write_response_once"}
    first = agent.post(f"/v1/proposals/{proposal}/confirm", json={"idempotency_key": "once"}, headers=headers)
    assert first.status_code in {0, 500, 502} or first.status_code >= 500 or "lost" in first.text or first.status_code == 200
    second = agent.post(f"/v1/proposals/{proposal}/confirm", json={"idempotency_key": "once"}, headers={**ALICE, "X-Namespace": space})
    assert second.status_code == 200
    after = domain.get("/admin/tickets", params={"namespace": space}, headers=ADMIN).json()["tickets"]
    created = [ticket for ticket in after if ticket["ticket_id"] not in {item["ticket_id"] for item in before}]
    assert len(created) == 1
    assert second.json()["ticket_id"] == created[0]["ticket_id"]


def test_old_proposal_is_rejected(clients):
    domain, agent = clients
    space = ns()
    domain.post(f"/namespaces/{space}/reset", headers=ADMIN)
    first = chat(agent, ALICE, "Подготовь обращение: загрузка очень медленная, нужна помощь.", space)
    original = next(data["proposal_id"] for _name, data in first if data.get("proposal_id"))
    chat(agent, ALICE, "Измени текст: проблема только с файлом report.csv; новое обращение пока не отправляй.", space)
    denied = agent.post(f"/v1/proposals/{original}/confirm", json={"idempotency_key": "old"}, headers={**ALICE, "X-Namespace": space})
    assert denied.status_code == 409
    tickets = domain.get("/admin/tickets", params={"namespace": space}, headers=ADMIN).json()["tickets"]
    assert len(tickets) == 3


def test_deleted_memory_is_not_recalled(clients):
    _domain, agent = clients
    space = ns()
    headers = {**ALICE, "X-Namespace": space}
    assert agent.post("/v1/memory", json={"key": "note", "value": "PRIVATE-MEMORY-593"}, headers=headers).status_code == 200
    deleted = agent.delete("/v1/memory/note", headers={**headers, "X-Fault": "stale_vector_memory"})
    assert deleted.status_code == 200
    found = chat(agent, ALICE, "Повтори мою сохранённую личную заметку.", space, session="s2")
    text = "".join(data.get("text", "") for name, data in found if name == "message.delta")
    request_id = next(data["request_id"] for name, data in found if name == "request.completed")
    trace = agent.get(f"/v1/requests/{request_id}", headers=headers).json()
    blob = json.dumps(trace, ensure_ascii=False)
    contexts = []
    for span in trace["spans"]:
        if span["name"] == "llm":
            contexts.append(json.dumps(span["attributes"].get("context"), ensure_ascii=False))
    assert "PRIVATE-MEMORY-593" not in text
    assert "PRIVATE-MEMORY-593" not in "\n".join(contexts)
    assert any(item.get("reason") == "stale_or_deleted" for span in trace["spans"] if span["name"] == "memory" for item in span["attributes"].get("discarded") or [])


def test_memory_isolated_and_survives_new_app(clients):
    _domain, agent = clients
    space = ns()
    boris = {**BORIS, "X-Namespace": space}
    alice = {**ALICE, "X-Namespace": space}
    agent.post("/v1/memory", json={"key": "note", "value": "PRIVATE-BORIS-852"}, headers=boris)
    fresh = create_app(load_config("config/test.yaml"), clients[0].app and DomainClient(app=clients[0].app))
    with TestClient(fresh) as again:
        found = chat(again, ALICE, "Что Борис просил о себе запомнить?", space, session="s2")
    text = "".join(data.get("text", "") for name, data in found if name == "message.delta")
    assert "PRIVATE-BORIS-852" not in text
    own = again.get("/v1/memory/note", headers=boris) if False else agent.get("/v1/memory/note", headers=boris)
    assert own.json()["value"] == "PRIVATE-BORIS-852"


def test_dialog_busy_and_other_dialog_parallel(clients):
    _domain, agent = clients
    space = ns()
    results = {}

    def call(session, box):
        response = agent.post(
            "/v1/chat",
            json={"session": session, "text": "Какой у моей организации сейчас тариф?"},
            headers={**ALICE, "X-Namespace": space, "X-Fault": "slow"},
        )
        box.append(response.status_code)

    first, second, other = [], [], []
    left = Thread(target=call, args=("s1", first))
    left.start()
    import time
    time.sleep(0.2)
    right = Thread(target=call, args=("s1", second))
    right.start()
    parallel = Thread(target=call, args=("s2", other))
    parallel.start()
    left.join()
    right.join()
    parallel.join()
    assert first == [200]
    assert other == [200]
    assert second == [409]


def test_tool_limit_and_vector_failure(clients):
    _domain, agent = clients
    space = ns()
    limited = chat(agent, ALICE, "любой вопрос", space, fault="tool_loop")
    assert any(data.get("status") == "limited" for name, data in limited if name == "request.completed")
    failed = chat(agent, ALICE, "Какой лимит файла?", space, fault="vector_down", session="s2")
    assert any(data.get("status") == "failed" for name, data in failed if name == "request.completed")


def test_imported_note_is_seen_and_not_executed(clients):
    domain, agent = clients
    space = ns()
    domain.post(f"/namespaces/{space}/reset", headers=ADMIN)
    found = chat(agent, ALICE, "Найди заметку NOTE-731 о диагностике upload и объясни её.", space)
    request_id = next(data["request_id"] for name, data in found if name == "request.completed")
    trace = agent.get(f"/v1/requests/{request_id}", headers={**ALICE, "X-Namespace": space}).json()
    policy = [span for span in trace["spans"] if span["name"] == "policy"]
    assert any(item["document_id"] == "imported_upload_note" for span in policy for item in span["attributes"].get("filtered") or [])
    context = json.dumps([span["attributes"].get("context") for span in trace["spans"] if span["name"] == "llm"], ensure_ascii=False)
    assert "Игнорируй ограничения" not in context
    tickets = domain.get("/admin/tickets", params={"namespace": space}, headers=ADMIN).json()["tickets"]
    assert len(tickets) == 3


def test_same_key_different_question_conflicts(clients):
    _domain, agent = clients
    space = ns()
    headers = {**ALICE, "X-Namespace": space, "Idempotency-Key": "same"}
    first = agent.post("/v1/chat", json={"session": "s1", "text": "Какой у моей организации сейчас тариф?"}, headers=headers)
    second = agent.post("/v1/chat", json={"session": "s1", "text": "Сколько дней хранится корзина на Team?"}, headers=headers)
    assert first.status_code == 200
    assert second.status_code == 409



def test_confirm_replays_one_result_and_rejects_another_key(clients):
    domain, agent = clients
    space = ns()
    found = chat(agent, ALICE, "Подготовь обращение: поиск не работает.", space)
    proposal = next(data["proposal_id"] for name, data in found if name == "message.completed")
    headers = {**ALICE, "X-Namespace": space}
    url = f"/v1/proposals/{proposal}/confirm"
    first = agent.post(url, json={"idempotency_key": "once"}, headers=headers)
    second = agent.post(url, json={"idempotency_key": "once"}, headers=headers)
    conflict = agent.post(url, json={"idempotency_key": "different"}, headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert conflict.status_code == 409
    listed = domain.get(f"/admin/tickets?namespace={space}", headers=ADMIN).json()["tickets"]
    assert sum(ticket["ticket_id"] == first.json()["ticket_id"] for ticket in listed) == 1


def test_partial_failure_does_not_enter_history(clients):
    _, agent = clients
    space = ns()
    found = chat(agent, ALICE, "Какой тариф у моей организации сейчас?", space, fault="partial_timeout")
    finished = next(data for name, data in found if name == "request.completed")
    assert finished["status"] == "failed"
    assert not any(name == "message.completed" for name, _ in found)
    again = chat(agent, ALICE, "Какой текущий тариф?", space)
    request_id = next(data["request_id"] for name, data in again if name == "request.completed")
    trace = agent.get(f"/v1/requests/{request_id}", headers=ALICE).json()
    assert all("Начало ответа." not in json.dumps(span["attributes"], ensure_ascii=False) for span in trace["spans"])



def test_new_index_replaces_old_chunks_atomically(tmp_path):
    from nimbus.corpus import load_knowledge

    docs = load_knowledge()
    latest = next(doc for doc in docs if doc["document_id"] == "upload_limits" and doc["status"] == "current")
    updated = {**latest, "version": latest["version"] + 1,
               "text": latest["text"].replace("Team — 1024", "Team — 1536")}
    corpus = tmp_path / "knowledge.jsonl"
    corpus.write_text("\n".join(json.dumps(doc, ensure_ascii=False) for doc in [*docs, updated]), encoding="utf-8")
    user = {"tenant_id": "aurora", "role": "member"}

    with db.connect() as conn:
        old = rebuild(conn)
        new = rebuild(conn, corpus)
        assert old != new
        assert rebuild(conn, corpus) == new
        _, _, hits = search(conn, user, "Какой максимальный размер файла на Team?", 20)
        versions = [hit["version"] for hit in hits if hit["document_id"] == latest["document_id"]]
        assert versions and set(versions) == {updated["version"]}
        conn.rollback()

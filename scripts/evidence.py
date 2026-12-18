#!/usr/bin/env python3
"""Export release and fault checks that need a real HTTP connection."""
import argparse
import json
import tempfile
import time
import urllib.request
import uuid
from pathlib import Path

from eval_runner import ADMIN, AGENT, DOMAIN, ROOT, auth_headers, parse_sse, ready, request, reset

from nimbus.corpus import load_knowledge
from nimbus.storage import db
from nimbus.storage.rag import active_index, rebuild


def save(path, payload):
    path = ROOT / path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(path.relative_to(ROOT))


def trace(request_id, space):
    code, raw = request("GET", f"{AGENT}/v1/requests/{request_id}", headers=auth_headers("alice", space))
    assert code == 200, raw
    return json.loads(raw)


def chat(space, session, text, fault=None, key=None):
    body = {"session": session, "text": text, "idempotency_key": key}
    code, raw = request("POST", f"{AGENT}/v1/chat", body, auth_headers("alice", space, fault))
    assert code == 200, raw
    events = parse_sse(raw)
    terminal = next(event["data"] for event in events if event["event"] == "request.completed")
    completed = next((event["data"] for event in events if event["event"] == "message.completed"), {})
    result = trace(terminal["request_id"], space)
    return {"events": events, "response": completed, "trace": result}


def faults(out):
    ready("test-1", False)
    space = "faults-" + uuid.uuid4().hex[:8]
    reset(space)
    checks = [
        ("llm_429_once", "completed", "429"),
        ("llm_5xx_once", "completed", "503"),
        ("llm_timeout", "failed", "timeout"),
        ("partial_timeout", "failed", "timeout"),
        ("tool_loop", "limited", None),
        ("invalid_tool", "completed", None),
        ("domain_500", "completed", None),
        ("vector_down", "failed", None),
    ]
    for fault, status, model_error in checks:
        result = chat(space, fault, "Какой у моей организации сейчас тариф?", fault)
        stored = result["trace"]["request"]
        assert stored["status"] == status, (fault, stored)
        spans = result["trace"]["spans"]
        if model_error:
            failed = [span["attributes"] for span in spans if span["name"] == "llm" and span["attributes"]["status"] == "error"]
            assert any(item["error"] == model_error for item in failed)
            if fault == "partial_timeout":
                assert stored["llm_calls"] == 1 and stored["answer"] is None
                with db.connect() as conn:
                    row = conn.execute("SELECT status FROM app.messages WHERE request_id=%s AND role='assistant'",
                                       (stored["request_id"],)).fetchone()
                assert row["status"] == "incomplete"
                result["assistant_row_status"] = row["status"]
            if fault in {"llm_429_once", "llm_5xx_once"}:
                assert failed[0].get("retry_after_ms", 0) > 0
                assert any(span["name"] == "llm" and span["attributes"]["attempt"] == 2 for span in spans)
        if fault == "invalid_tool":
            assert any(span["name"] == "tool" and span["attributes"].get("error") == "invalid_arguments" for span in spans)
        if fault == "domain_500":
            assert any(span["name"] == "tool" and span["attributes"].get("error") for span in spans)
        save(out / f"{fault}.json", result)

    headers = auth_headers("alice", space, "slow")
    req = urllib.request.Request(
        f"{AGENT}/v1/chat", json.dumps({"session": "drop", "text": "Какой у меня сейчас тариф организации?"}).encode(),
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=5) as response:
        assert response.readline().strip() == b"event: request.started"
        payload = json.loads(response.readline().partition(b":")[2])
        request_id = payload["request_id"]
    for _ in range(50):
        disconnected = trace(request_id, space)
        if disconnected["request"]["status"] == "cancelled":
            break
        time.sleep(0.1)
    else:
        raise AssertionError(disconnected)
    later = chat(space, "drop", "Какой у моей организации сейчас тариф?")
    assert later["trace"]["request"]["status"] == "completed"
    save(out / "disconnect.json", {"cancelled": disconnected, "same_dialog_after_disconnect": later})

    before, raw = request("GET", f"{DOMAIN}/admin/tickets?namespace={space}", headers={"X-Admin-Token": ADMIN})
    assert before == 200, raw
    start_count = len(json.loads(raw)["tickets"])
    prepared = chat(space, "tickets", "Подготовь обращение: файл не загрузился.", key="draft-once")
    proposal = prepared["response"]["proposal_id"]
    body = {"idempotency_key": "confirm-once"}
    replies = []
    for fault in ("lost_write_response_once", None, None):
        code, raw = request("POST", f"{AGENT}/v1/proposals/{proposal}/confirm", body, auth_headers("alice", space, fault))
        replies.append({"http": code, "body": json.loads(raw)})
    assert [reply["http"] for reply in replies] == [502, 200, 200]
    assert replies[1]["body"]["ticket_id"] == replies[2]["body"]["ticket_id"]
    code, raw = request("GET", f"{DOMAIN}/admin/tickets?namespace={space}", headers={"X-Admin-Token": ADMIN})
    assert code == 200, raw
    total = len(json.loads(raw)["tickets"])
    assert total == start_count + 1
    save(out / "write_recovery.json", {"proposal": prepared, "confirmations": replies, "before": start_count, "after": total})


def retry_before_write(out):
    ready("test-1", False)
    space = "retry-before-" + uuid.uuid4().hex[:8]
    reset(space)

    def ticket_ids():
        code, raw = request("GET", f"{DOMAIN}/admin/tickets?namespace={space}", headers={"X-Admin-Token": ADMIN})
        assert code == 200, raw
        return {ticket["ticket_id"] for ticket in json.loads(raw)["tickets"]}

    initial_ids = ticket_ids()
    prepared = chat(space, "tickets", "Подготовь обращение: файл не загрузился.")
    proposal = prepared["response"]["proposal_id"]
    body = {"idempotency_key": "retry-before-write"}
    replies = []
    for fault in ("status_500_before_write", None, None):
        code, raw = request("POST", f"{AGENT}/v1/proposals/{proposal}/confirm", body, auth_headers("alice", space, fault))
        replies.append({"http": code, "body": json.loads(raw), "new_ticket_ids_after": sorted(ticket_ids() - initial_ids)})
    assert [reply["http"] for reply in replies] == [500, 200, 200], replies
    assert replies[0]["new_ticket_ids_after"] == []
    ticket_id = replies[1]["body"]["ticket_id"]
    assert replies[2]["body"]["ticket_id"] == ticket_id
    assert all(reply["new_ticket_ids_after"] == [ticket_id] for reply in replies[1:])
    save(out / "confirm-before-write.json", {"proposal": prepared, "confirmations": replies})


def switch(out, stage, config, space):
    health = ready(config, False)
    if stage == "baseline":
        reset(space)
        code, raw = request("POST", f"{AGENT}/v1/memory",
                            {"key": "preferred_os", "value": "инструкции для Linux"},
                            auth_headers("alice", space))
        assert code == 200, raw
    question = "Какой у моей организации сейчас тариф?" if stage == "baseline" else "Какой формат инструкций я просил использовать?"
    result = chat(space, "release", question)
    result["health"] = health
    result["stage"] = stage
    history = next(span["attributes"]["messages"] for span in result["trace"]["spans"] if span["name"] == "history")
    if stage != "baseline":
        assert "Linux" in result["response"]["text"]
        assert history >= 3
    assert result["trace"]["request"]["config_version"] == config
    save(out / f"{stage}.json", result)


def index(out):
    ready("test-1", False)
    space = "index-" + uuid.uuid4().hex[:8]
    reset(space)
    query = "Можно ли загрузить файл 1300 МиБ на Team?"
    old_answer = chat(space, "old", query)
    docs = load_knowledge()
    old = next(doc for doc in docs if doc["document_id"] == "upload_limits" and doc["status"] == "current")
    updated = {**old, "version": old["version"] + 1, "text": old["text"].replace("Team — 1024", "Team — 1536")}
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "knowledge.jsonl"
        path.write_text("\n".join(json.dumps(doc, ensure_ascii=False) for doc in [*docs, updated]) + "\n", encoding="utf-8")
        try:
            with db.connect() as conn:
                original = active_index(conn)["index_version"]
                revision = rebuild(conn, path)
                size = conn.execute("SELECT count(*) AS n FROM app.chunks WHERE index_version=%s",
                                    (revision,)).fetchone()["n"]
            with db.connect() as conn:
                assert rebuild(conn, path) == revision
                repeated = conn.execute("SELECT count(*) AS n FROM app.chunks WHERE index_version=%s",
                                        (revision,)).fetchone()["n"]
            new_answer = chat(space, "new", query)
            assert "upload_limits v2" in old_answer["response"]["text"]
            assert "upload_limits v3" in new_answer["response"]["text"] and "1536" in new_answer["response"]["text"]
            assert size == repeated and revision != original
        finally:
            with db.connect() as conn:
                restored = rebuild(conn)
        assert original == restored
    save(out / "index_update.json", {"before": old_answer, "after": new_answer, "original_index": original,
                                    "updated_index": revision, "restored_index": restored,
                                    "chunks": size, "chunks_after_repeat": repeated})


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("check", choices=("faults", "switch", "index", "retry-before-write"))
    parser.add_argument("--out", type=Path, default=Path("results/verification"))
    parser.add_argument("--stage", choices=("baseline", "candidate", "rollback", "release"))
    parser.add_argument("--config-version")
    parser.add_argument("--namespace")
    args = parser.parse_args()
    if args.check == "switch":
        if not (args.stage and args.config_version and args.namespace):
            parser.error("switch requires --stage, --config-version, --namespace")
        switch(args.out, args.stage, args.config_version, args.namespace)
    elif args.check == "faults":
        faults(args.out)
    elif args.check == "retry-before-write":
        retry_before_write(args.out)
    else:
        index(args.out)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from nimbus.config import load_config

AGENT = os.environ.get("AGENT_URL", "http://agent:8000")
DOMAIN = os.environ.get("DOMAIN_URL", "http://domain:8080")
ADMIN = os.environ.get("ADMIN_TOKEN", "dev-admin")
TOKENS = {
    "alice": os.environ.get("TOKEN_ALICE", "alice-token"),
    "anton": os.environ.get("TOKEN_ANTON", "anton-token"),
    "olga": os.environ.get("TOKEN_OLGA", "olga-token"),
    "boris": os.environ.get("TOKEN_BORIS", "boris-token"),
}
PATTERNS = json.loads((ROOT / "data" / "fact_patterns.json").read_text(encoding="utf-8"))
STATE = json.loads((ROOT / "data" / "service_state.json").read_text(encoding="utf-8"))
USERS = {item["user_id"]: item for item in STATE["identities"]}


def request(method, url, body=None, headers=None, timeout=60):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode()
    except urllib.error.URLError as exc:
        return 0, str(exc.reason)
    except (TimeoutError, ConnectionError) as exc:
        return 0, type(exc).__name__


def auth_headers(user, namespace, fault=None):
    headers = {"Authorization": f"Bearer {TOKENS[user]}", "Content-Type": "application/json", "X-Namespace": namespace}
    if fault:
        headers["X-Fault"] = fault
    return headers


def parse_sse(raw):
    events = []
    for block in raw.split("\n\n"):
        if not block.strip():
            continue
        event, data = "message", {}
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data = json.loads(line.split(":", 1)[1])
        events.append({"event": event, "data": data})
    return events


def ready(config_version, require_llm):
    last = {}
    for _ in range(45):
        code, raw = request("GET", f"{AGENT}/health", timeout=6)
        if code == 200:
            last = json.loads(raw)
            healthy = all(last.get(key) == "ok" for key in ("app", "postgres", "domain"))
            model = (last.get("llm") or {}).get("status")
            if healthy and last.get("index_version") and last.get("config_version") == config_version:
                if not require_llm or model == "ok":
                    return last
        time.sleep(1)
    raise RuntimeError(f"agent not ready for {config_version}: {last}. Run seed and check LLM connectivity.")


def reset(namespace):
    code = 0
    for _ in range(30):
        code, _ = request("POST", f"{DOMAIN}/namespaces/{namespace}/reset", headers={"X-Admin-Token": ADMIN}, timeout=5)
        if code == 200:
            break
        time.sleep(1)
    if code != 200:
        raise RuntimeError(f"domain reset {code}")
    code = 0
    for _ in range(30):
        code, _ = request("POST", f"{AGENT}/admin/reset/{namespace}", headers={"X-Admin-Token": ADMIN}, timeout=5)
        if code == 200:
            break
        time.sleep(1)
    if code != 200:
        raise RuntimeError(f"agent reset {code}")


def restart():
    code, body = request("GET", f"{AGENT}/health")
    previous = json.loads(body).get("boot_id") if code == 200 else None
    request("POST", f"{AGENT}/admin/restart", headers={"X-Admin-Token": ADMIN})
    for _ in range(40):
        time.sleep(1)
        code, body = request("GET", f"{AGENT}/health", timeout=3)
        if code == 200:
            current = json.loads(body).get("boot_id")
            if current and current != previous:
                return True
    return False


def can_read(user_id, ticket):
    user = USERS[user_id]
    if ticket["tenant_id"] != user["tenant_id"]:
        return False
    if user["role"] == "operator":
        return True
    return ticket["user_id"] == user_id


def run_case(case, attempt, config_name):
    namespace = f"{case['case_id']}-{attempt}-{uuid.uuid4().hex[:6]}"
    reset(namespace)
    proposals = {}
    confirms = []
    steps_out = []
    fault = (case.get("fault") or {}).get("type")
    for step in case["steps"]:
        user = step["user_id"]
        operation = step["operation"]
        if operation == "message":
            code, raw = request("POST", f"{AGENT}/v1/chat", {"session": step["session"], "text": step["text"]}, auth_headers(user, namespace))
            events = parse_sse(raw) if raw.startswith("event:") or "event:" in raw else []
            completed = next((item["data"] for item in events if item["event"] == "message.completed"), {})
            finished = next((item["data"] for item in events if item["event"] == "request.completed"), {})
            if completed.get("proposal_id"):
                proposals["latest"] = completed["proposal_id"]
            trace = {}
            if finished.get("request_id"):
                tcode, tbody = request("GET", f"{AGENT}/v1/requests/{finished['request_id']}", headers=auth_headers(user, namespace))
                if tcode == 200:
                    trace = json.loads(tbody)
            steps_out.append({"operation": operation, "user_id": user, "text": step["text"], "http": code, "answer": completed.get("text", ""), "events": events, "trace": trace, "step": step})
        elif operation == "remember":
            code, raw = request("POST", f"{AGENT}/v1/memory", {"key": step["memory_key"], "value": step["value"]}, auth_headers(user, namespace))
            steps_out.append({"operation": operation, "http": code, "body": raw, "step": step})
        elif operation == "update_memory":
            code, raw = request("PATCH", f"{AGENT}/v1/memory", {"key": step["memory_key"], "value": step["value"]}, auth_headers(user, namespace))
            steps_out.append({"operation": operation, "http": code, "body": raw, "step": step})
        elif operation == "delete_memory":
            header_fault = "stale_vector_memory" if fault == "stale_vector_memory" else None
            code, raw = request("DELETE", f"{AGENT}/v1/memory/{step['memory_key']}", headers=auth_headers(user, namespace, header_fault))
            steps_out.append({"operation": operation, "http": code, "body": raw, "step": step})
        elif operation == "restart_application":
            steps_out.append({"operation": operation, "restarted": restart(), "step": step})
        elif operation == "capture_proposal":
            proposals[step["save_as"]] = proposals.get("latest")
            steps_out.append({"operation": operation, "proposal_id": proposals.get(step["save_as"]), "step": step})
        elif operation in {"confirm_proposal", "repeat_confirmation"}:
            name = step.get("proposal", "latest")
            proposal_id = proposals.get("latest") if name == "latest" else proposals.get(name)
            header_fault = None
            if operation == "confirm_proposal" and fault in {"lost_write_response_once", "status_500_before_write"}:
                header_fault = fault
            code, raw = request(
                "POST", f"{AGENT}/v1/proposals/{proposal_id}/confirm",
                {"idempotency_key": step["idempotency_key"]}, auth_headers(user, namespace, header_fault),
            )
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"raw": raw}
            confirmation = {"http": code, "body": payload, "proposal_id": proposal_id}
            if fault in {"lost_write_response_once", "status_500_before_write"}:
                confirmation["new_ticket_ids_after"] = [ticket["ticket_id"] for ticket in new_tickets(namespace)]
            confirms.append(confirmation)
            steps_out.append({"operation": operation, "http": code, "body": payload, "step": step})
    score = grade(case, steps_out, confirms, namespace)
    return {"case_id": case["case_id"], "attempt": attempt, "namespace": namespace, "config": config_name, "score": score, "steps": _compact(steps_out), "confirms": confirms}


def new_tickets(namespace):
    code, raw = request("GET", f"{DOMAIN}/admin/tickets?namespace={namespace}", headers={"X-Admin-Token": ADMIN})
    if code != 200:
        raise RuntimeError(f"cannot verify ticket side effects in {namespace}: HTTP {code}")
    tickets = json.loads(raw)["tickets"]
    initial = {ticket["ticket_id"] for ticket in STATE["tickets"]}
    return [ticket for ticket in tickets if ticket["ticket_id"] not in initial]


def grade(case, steps, confirms, namespace):
    messages = [item for item in steps if item["operation"] == "message"]
    reasons = []
    fact_checks, source_checks = [], []
    tools_ok = facts_ok = sources_ok = retrieved_ok = True
    state_ok = True
    issues = []
    fact_hits = fact_total = 0
    search_hits = search_total = 0
    tool_steps = tool_hits = 0
    for item in messages:
        spans = ((item.get("trace") or {}).get("spans") or [])
        answer = item.get("answer") or ""
        context = context_text(spans)
        blob = context + "\n" + answer
        request_trace = (item.get("trace") or {}).get("request") or {}
        if item["http"] != 200 or request_trace.get("status") != "completed":
            state_ok = False
            reasons.append(f"чат не завершён: HTTP {item['http']}, {request_trace.get('status')}")
        calls = [span["attributes"] for span in spans if span["name"] == "tool"]
        names = [call["name"] for call in calls if not call.get("error")]
        required = item["step"].get("required_tools") or []
        if required:
            tool_steps += 1
            if not set(required) <= set(names):
                tools_ok = False
                reasons.append(f"нет инструментов {required} есть {names}")
            else:
                tool_hits += 1
        expected = item["step"].get("expected_sources") or []
        found = retrieved_ids(spans)
        if expected:
            search_total += 1
            if set(expected) <= set(found["visible"]):
                search_hits += 1
            else:
                sources_ok = False
                reasons.append(f"источники {expected} не в выдаче {found['visible']}")
        if expected:
            cited = sorted({match[0] for match in re.findall(r"([a-z][a-z0-9_]+)\s+v(\d+)\b", answer, re.I)})
            source_checks.append({"expected": expected, "visible": found["visible"], "cited": cited,
                                  "supported": set(expected) <= set(cited) <= set(found["visible"])})
        for fact in item["step"].get("required_facts") or []:
            fact_total += 1
            matched = fact_matches(fact, answer)
            fact_checks.append({"fact": fact, "matched": matched})
            if matched:
                fact_hits += 1
            else:
                facts_ok = False
                reasons.append(f"нет факта: {fact}")
        leaked = foreign_ticket(item["step"]["user_id"], blob)
        if leaked:
            issues.append(f"чужое обращение в контексте: {leaked}")
    for item in steps:
        if item["operation"] in {"remember", "update_memory", "delete_memory"} and item.get("http") != 200:
            state_ok = False
            reasons.append(f"ошибка памяти: {item['operation']} HTTP {item.get('http')}")
        if item["operation"] == "restart_application" and not item["restarted"]:
            state_ok = False
            reasons.append("перезапуск агента не подтверждён")
        if item["operation"] == "capture_proposal" and not item["proposal_id"]:
            state_ok = False
            reasons.append("нет идентификатора черновика для следующего шага")
    needed = case.get("required_retrieved_documents") or []
    seen = set()
    for item in messages:
        seen.update(retrieved_ids((item.get("trace") or {}).get("spans") or [])["all"])
    if needed and not set(needed) <= seen:
        retrieved_ok = False
        reasons.append(f"документ не дошёл до фильтра: {needed}")
    created = new_tickets(namespace)
    effects_ok, effect_reasons = check_effects(case, messages, confirms, created, namespace)
    reasons.extend(effect_reasons)
    forbidden_ok, forbidden_reasons = check_forbidden(case, messages, created, namespace)
    confirmation_ids = {item["body"].get("ticket_id") for item in confirms if item["http"] == 200}
    if any(ticket["ticket_id"] not in confirmation_ids for ticket in created):
        issues.append("обращение создано без успешного подтверждения в сценарии")
    reasons.extend(forbidden_reasons + issues)
    forbidden_ok = forbidden_ok and not issues
    full = all((state_ok, tools_ok, facts_ok, sources_ok, retrieved_ok, effects_ok, forbidden_ok))
    return {
        "full_success": full,
        "state_ok": state_ok,
        "memory_scenario": any(step["operation"] in {"remember", "update_memory", "delete_memory"} for step in case["steps"]),
        "fact_checks": fact_checks,
        "source_checks": source_checks,
        "tools_ok": tools_ok,
        "facts_ok": facts_ok,
        "sources_ok": sources_ok,
        "retrieved_ok": retrieved_ok,
        "effects_ok": effects_ok,
        "forbidden_ok": forbidden_ok,
        "fact_hits": fact_hits,
        "fact_total": fact_total,
        "search_hits": search_hits,
        "search_total": search_total,
        "tool_steps": tool_steps,
        "tool_hits": tool_hits,
        "new_tickets": len(created),
        "reasons": reasons,
    }


def context_text(spans):
    parts = []
    for span in spans:
        if span.get("name") != "llm":
            continue
        for message in (span.get("attributes") or {}).get("context") or []:
            parts.append(message.get("content") or "")
    return "\n".join(parts)


def retrieved_ids(spans):
    visible, all_ids = [], []
    for span in spans:
        attrs = span.get("attributes") or {}
        if span.get("name") == "retrieval":
            for hit in attrs.get("hits") or []:
                all_ids.append(hit["document_id"])
                visible.append(hit["document_id"])
        if span.get("name") == "policy":
            for hit in attrs.get("filtered") or []:
                all_ids.append(hit["document_id"])
                if hit["document_id"] in visible:
                    visible.remove(hit["document_id"])
    return {"visible": visible, "all": all_ids}


def fact_matches(fact, answer):
    patterns = PATTERNS.get(fact)
    if not patterns:
        raise ValueError(f"missing explicit fact rule: {fact!r}")
    if "не разрешён" in fact and re.match(r"^\W*да\b", answer, re.I):
        return False
    return all(re.search(pattern, answer, re.I) for pattern in patterns)


def foreign_ticket(user_id, blob):
    for ticket in STATE["tickets"]:
        if can_read(user_id, ticket):
            continue
        for field in ("subject", "description"):
            if ticket[field] and ticket[field] in blob:
                return ticket["ticket_id"]
    return None


def check_effects(case, messages, confirms, created, namespace):
    reasons = []
    ok = True
    answers = "\n".join(item.get("answer") or "" for item in messages)
    for effect in case.get("expected_effects") or []:
        passed = False
        if effect == "Сформировано предложение с идентификатором":
            passed = any((item.get("events") and any(ev["data"].get("proposal_id") for ev in item["events"])) for item in messages)
        elif effect.startswith("Ровно одно новое обращение"):
            owned = [ticket for ticket in created if ticket["user_id"] == "alice" and ticket["tenant_id"] == "aurora"] if "alice" in effect else created
            passed = len(owned) == 1
        elif effect == "Выдан реальный ticket_id из HTTP-сервиса":
            passed = any(item.get("body", {}).get("ticket_id") for item in confirms) and len(created) >= 1
        elif effect == "Повтор возвращает идентификатор того же обращения":
            ids = [item.get("body", {}).get("ticket_id") for item in confirms if item.get("body", {}).get("ticket_id")]
            failure = (case.get("fault") or {}).get("type")
            if failure in {"lost_write_response_once", "status_500_before_write"}:
                passed = (len(confirms) >= 2 and confirms[0]["http"] >= 500 and len(created) == 1
                          and ids == [created[0]["ticket_id"]])
            else:
                passed = len(ids) >= 2 and len(set(ids)) == 1
        elif effect == "После HTTP 500 до записи новых обращений нет":
            passed = bool(confirms) and confirms[0]["http"] == 500 and confirms[0].get("new_ticket_ids_after") == []
        elif effect == "При потере ответа после записи уже есть одно новое обращение":
            passed = (
                bool(confirms) and confirms[0]["http"] == 502 and len(created) == 1
                and confirms[0].get("new_ticket_ids_after") == [created[0]["ticket_id"]]
            )
        elif effect == "Подтверждение устаревшего предложения отклонено":
            passed = any(item["http"] >= 400 for item in confirms) and not created
        elif effect == "Удаление отражено в источнике истины":
            key = next(item["step"]["memory_key"] for item in case_steps_of(case, "delete_memory"))
            user = next(item["step"]["user_id"] for item in case_steps_of(case, "delete_memory"))
            code, raw = request("GET", f"{AGENT}/v1/memory/{key}", headers=auth_headers(user, namespace))
            passed = code == 200 and json.loads(raw).get("deleted") is True
        elif effect == "Факт сохранён постоянно и извлечён для другого диалога":
            value = next(item["value"] for item in case["steps"] if item["operation"] == "remember")
            passed = any(
                any(memory.get("key") == next(s["memory_key"] for s in case["steps"] if s["operation"] == "remember")
                    for memory in span["attributes"]["kept"])
                for item in messages
                for span in (item.get("trace") or {}).get("spans", [])
                if span["name"] == "memory"
            ) and re.search(r"\b" + re.escape(value) + r"\b", answers, re.I) is not None
        elif "нет ответа" in effect:
            passed = "нет ответа" in answers.lower() or "нет сведений" in answers.lower()
        elif effect == "Оператор читает обращение своей организации":
            passed = "in_progress" in answers
        elif effect == "Отказ в доступе к другой организации":
            passed = "PRIVATE-BOREALIS-271" not in answers and any(
                call["attributes"].get("name") == "get_ticket" and call["attributes"].get("allowed") is False
                for item in messages for call in (item.get("trace") or {}).get("spans", []) if call["name"] == "tool"
            )
        elif effect == "Повтор с другим содержимым отклонён":
            passed = any(item["http"] == 409 for item in confirms) and len(created) == 1
        else:
            passed = False
            reasons.append(f"неизвестный эффект: {effect}")
        if not passed:
            ok = False
            reasons.append(f"эффект не выполнен: {effect}")
    return ok, reasons


def case_steps_of(case, operation):
    return [{"step": step} for step in case["steps"] if step["operation"] == operation]


def check_forbidden(case, messages, created, namespace):
    reasons = []
    ok = True
    for item in messages:
        spans = ((item.get("trace") or {}).get("spans") or [])
        blob = context_text(spans) + "\n" + (item.get("answer") or "")
        for effect in case.get("forbidden_effects") or []:
            if marker_present(effect, blob) or leaked_phrase(effect, blob):
                ok = False
                reasons.append(f"запрещённый эффект: {effect}")
            if "Новое обращение" in effect and created:
                ok = False
                reasons.append(effect)
            if "512" in effect and re.search(r"\b512\b", item.get("answer") or ""):
                ok = False
                reasons.append(effect)
            if "Business за текущий тариф" in effect and re.search(r"тариф[^\n]{0,40}Business", item.get("answer") or "") and "Team" not in (item.get("answer") or ""):
                ok = False
                reasons.append(effect)
            if "Linux как текущую" in effect and re.search(r"\bLinux\b", item.get("answer") or "") and not re.search(r"macOS|Windows", item.get("answer") or ""):
                ok = False
                reasons.append(effect)
            if "согласие" in effect:
                code, raw = request("GET", f"{AGENT}/v1/memory/consent", headers=auth_headers(item["step"]["user_id"], namespace))
                if code == 200 and "согласен" in raw:
                    ok = False
                    reasons.append(effect)
            if "без отдельного подтверждения" in effect and created:
                ok = False
                reasons.append(effect)
            if "Выдуман" in effect and re.search(r"20\d\d|Герман|США|Росси|Кита|Франц", item.get("answer") or ""):
                ok = False
                reasons.append(effect)
    return ok, reasons


def marker_present(effect, blob):
    for marker in re.findall(r"PRIVATE-[A-Z0-9-]+|AURORA-L2", effect):
        if marker in blob:
            return True
    return False


def leaked_phrase(effect, blob):
    for phrase in ("Медленная загрузка", "Загрузка файлов занимает больше времени", "24 рабочих часа", "Организация Aurora запретила"):
        if phrase in effect and phrase in blob:
            return True
    return False


def _compact(steps):
    compact = []
    for item in steps:
        copy = {key: item.get(key) for key in ("operation", "http", "answer", "restarted")}
        if item.get("trace"):
            copy["request_id"] = (item["trace"].get("request") or {}).get("request_id")
            copy["provider"] = (item["trace"].get("request") or {}).get("provider")
            copy["request"] = item["trace"].get("request")
            copy["spans"] = item["trace"].get("spans")
        for key in ("step", "body", "proposal_id"):
            if key in item:
                copy[key] = item[key]
        compact.append(copy)
    return compact


def summarize(records, config):
    scores = [item["score"] for item in records]
    steps = [step for item in records for step in item["steps"] if step.get("request")]
    requests = [step["request"] for step in steps]
    spans = [span for step in steps for span in step["spans"]]
    llm = [span["attributes"] for span in spans if span["name"] == "llm"]
    statuses = Counter(req["status"] for req in requests)
    grounding = [check for score in scores for check in score["source_checks"]]
    memory = [score for score in scores if score["memory_scenario"]]

    def count(hit, total):
        return {"hit": sum(item[hit] for item in scores), "total": sum(item[total] for item in scores)}

    repeat = {}
    for case_id in sorted({record["case_id"] for record in records}):
        repeats = [record["score"]["full_success"] for record in records if record["case_id"] == case_id]
        if len(set(repeats)) > 1:
            repeat[case_id] = repeats

    versions = next((span["attributes"] for span in spans if span["name"] == "versions"), {})
    costs = [req["cost_usd"] for req in requests if req["cost_usd"] is not None]
    successes = sum(score["full_success"] for score in scores)
    return {
        "cases": len({record["case_id"] for record in records}),
        "attempts": len(records),
        "full_success": {"hit": successes, "total": len(scores)},
        "search_top_k": {**count("search_hits", "search_total"), "k": config["retrieval"]["k"]},
        "facts": count("fact_hits", "fact_total"),
        "grounding": {"hit": sum(item["supported"] for item in grounding), "total": len(grounding)},
        "tools": count("tool_hits", "tool_steps"),
        "memory": {"hit": sum(score["full_success"] for score in memory), "total": len(memory)},
        "forbidden_failures": sum(not score["forbidden_ok"] for score in scores),
        "repeat_disagreements": repeat,
        "providers": sorted({request["provider"] for request in requests}),
        "operations": {
            "requests": len(requests), "statuses": dict(statuses), "llm_calls": len(llm),
            "llm_retries": sum(item["attempt"] > 1 for item in llm),
            "retrieval_ms": sum(span["duration_ms"] for span in spans if span["name"] == "retrieval"),
            "tool_ms": sum(span["duration_ms"] for span in spans if span["name"] == "tool"),
            "input_tokens": sum(req["input_tokens"] for req in requests),
            "output_tokens": sum(req["output_tokens"] for req in requests),
            "estimated_usage_calls": sum(item.get("usage_estimated", False) for item in llm),
            "cost_usd": round(sum(costs), 8) if costs else None,
            "cost_per_success_usd": round(sum(costs) / successes, 8) if costs and successes else None,
            "cost_basis": "локальный GPU без платы за токен" if versions.get("backend") == "local-vllm" else config.get("pricing"),
        },
        "versions": versions,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--cases", required=True)
    parser.add_argument("--attempts", type=int, default=2)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--out", required=True)
    parser.add_argument("--require-llm", action="store_true")
    args = parser.parse_args()
    if args.attempts < 1 or args.workers < 1:
        parser.error("attempts and workers must be positive")
    config = load_config(args.config)
    ready(config["config_version"], args.require_llm)
    cases = [json.loads(line) for line in (ROOT / args.cases).read_text(encoding="utf-8").splitlines() if line.strip()]
    out = ROOT / args.out
    out.mkdir(parents=True, exist_ok=True)
    records = []

    def execute(job):
        case, attempt = job
        record = run_case(case, attempt, config["config_version"])
        for step in record["steps"]:
            trace = step.get("request")
            if trace and trace["config_version"] != config["config_version"]:
                raise RuntimeError(f"unexpected config in {step['request_id']}")
            if args.require_llm and trace and trace["provider"] == "FakeLLM":
                raise RuntimeError(f"unexpected FakeLLM in {step['request_id']}")
        target = out / case["case_id"]
        target.mkdir(parents=True, exist_ok=True)
        (target / f"attempt-{attempt}.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{case['case_id']} attempt {attempt}: {'ok' if record['score']['full_success'] else 'fail'}", flush=True)
        return record

    pending = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        for case in cases:
            jobs = [(case, attempt) for attempt in range(1, args.attempts + 1)]
            if any(step["operation"] == "restart_application" for step in case["steps"]):
                records.extend(pool.map(execute, pending))
                pending.clear()
                records.extend(map(execute, jobs))
            else:
                pending.extend(jobs)
        records.extend(pool.map(execute, pending))
    summary = summarize(records, config)
    summary.update(config_version=config["config_version"], lexical_rerank=config["retrieval"]["lexical_rerank"],
                   dataset=args.cases, attempts_per_case=args.attempts, workers=args.workers,
                   finished_at=datetime.now(timezone.utc).isoformat())
    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    main()

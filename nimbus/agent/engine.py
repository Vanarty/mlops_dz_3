import hashlib
import json
import os
import re
import time
from contextlib import closing, nullcontext
import uuid
from datetime import datetime, timezone

from psycopg import OperationalError
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from nimbus import ROOT
from nimbus.corpus import canon
from nimbus.storage import db
from nimbus.storage.rag import VectorStoreError, active_index, recall_memory, rerank, search, write_memory_vector

from .clients import DomainError
from .llm import (
    TOOLS, FakeLLM, RetryableModelError, build_llm, is_memory_question, is_prepare,
)
from .schemas import TOOL_MODELS

ALLOWED_SERVICES = {"upload", "auth", "search"}
ALLOWED_PRIORITY = {"P1", "P2", "P3"}


def prepare_chat(config, user, namespace, session, text, idem_key):
    body_hash = hashlib.sha256(canon({"session": session, "text": text}).encode()).hexdigest()
    conversation_id = f"{namespace}:{user['user_id']}:{session}"
    decision, payload = _begin(config, user, namespace, conversation_id, session, text, idem_key, body_hash)
    return decision, payload


def stream_chat(config, domain, user, namespace, session, text, idem_key, fault, llm=None, prepared=None, started=None):
    started = time.perf_counter() if started is None else started
    deadline = started + config["budgets"]["deadline_s"]
    conversation_id = f"{namespace}:{user['user_id']}:{session}"
    decision, payload = prepared if prepared is not None else prepare_chat(config, user, namespace, session, text, idem_key)
    if decision == "conflict":
        yield _event("error", {"error": "idempotency_conflict", "message": "ключ уже использован с другим содержимым"})
        return
    if decision == "busy":
        yield _event("error", {"error": "dialog_busy", "message": "в этом диалоге уже выполняется запрос"})
        return
    if decision == "terminal":
        yield _event("request.completed", {"request_id": payload["request_id"], "status": payload["status"], "replay": False})
        return
    if decision == "replay":
        yield _event("request.started", {"request_id": payload["request_id"], "status": "completed", "replay": True})
        answer = payload["answer"] or ""
        for offset in range(0, len(answer), 80):
            yield _event("message.delta", {"text": answer[offset:offset + 80]})
        yield _event("message.completed", {"text": answer})
        yield _event("request.completed", {"request_id": payload["request_id"], "status": "completed", "replay": True, "ttft_ms": payload["ttft_ms"]})
        return

    request_id = payload
    trace, answer_parts = [], []
    ttft_ms = None
    provider_name = "unavailable"
    model_name = config["llm"]["model"]
    index_version = None
    status, error, answer, proposal_id = "failed", None, None, None
    next_event = None
    try:
        yield _event("request.started", {"request_id": request_id, "status": "running", "config_version": config["config_version"]})
        if fault == "vector_down":
            raise VectorStoreError("векторное хранилище недоступно")
        model = llm or build_llm(config, fault)
        with closing(model.client) if hasattr(model, "client") else nullcontext():
            provider_name = type(model).__name__
            model_name = getattr(model, "model", "fake-extractive")
            versions = _versions(config, model_name)
            index_version = versions["index_version"]
            trace.append(_span("versions", 0, versions))
            before = time.perf_counter()
            history = _history(namespace, conversation_id)
            trace.append(_span("history", _elapsed(before), {"messages": len(history)}))
            before = time.perf_counter()
            memory = _recall(user, namespace, text, config)
            trace.append(_span("memory", _elapsed(before), {
                "kept": [{"memory_id": item["memory_id"], "version": item["version"], "key": item["memory_key"]} for item in memory["kept"]],
                "discarded": memory["discarded"],
            }))
            messages = [{"role": "system", "content": _system(config, [])}, *history]
            memory_returned = memory["kept"].copy()
            seen = []
            read_plan = _required_reads(text) if not isinstance(model, FakeLLM) else []
            remaining_output = config["budgets"]["max_output_tokens"]
            for _ in range(config["budgets"]["max_agent_steps"]):
                if time.perf_counter() >= deadline:
                    raise TimeoutError("истёк общий срок запроса")
                if remaining_output <= 0:
                    raise RequestLimit("исчерпан бюджет вывода")
                _fit_context(config, messages, memory_returned, trace)
                max_tokens = min(remaining_output, config["llm"]["max_output_tokens"])
                done = {name for name, _ in seen}
                required = next((name for name in read_plan if name not in done), None)
                with closing(_call_model(model, messages, config, deadline, max_tokens, trace, required)) as completion:
                    for kind, value in completion:
                        if kind == "delta":
                            if ttft_ms is None and value.strip():
                                ttft_ms = _elapsed(started)
                                trace.append(_span("first_text", ttft_ms, {}))
                            answer_parts.append(value)
                            yield _event("message.delta", {"text": value})
                        else:
                            result = value
                remaining_output -= result.output_tokens
                if result.finish_reason == "length":
                    raise RequestLimit("исчерпан бюджет вывода модели")
                if not result.tools:
                    raw = "".join(answer_parts) or result.text
                    answer = _with_sources(raw, messages) if isinstance(model, FakeLLM) else raw
                    if not answer.strip():
                        raise RuntimeError("модель не вернула текст ответа")
                    if answer.startswith(raw) and len(answer) > len(raw):
                        yield _event("message.delta", {"text": answer[len(raw):]})
                    status = "completed"
                    break
                messages.append({"role": "assistant", "content": result.text, "tool_calls": result.tools})
                for call in result.tools:
                    args = call.get("arguments")
                    if call["name"] == "search_knowledge" and "search_knowledge" not in done and isinstance(args, dict):
                        query = args.get("query")
                        if isinstance(query, str) and 1 <= len(query) <= 1000:
                            call["arguments"] = {**args, "query": text[:1000]}
                    if time.perf_counter() >= deadline:
                        raise TimeoutError("истёк общий срок запроса")
                    signature = (call["name"], canon(call.get("arguments") or {}))
                    if seen.count(signature) >= config["budgets"]["max_identical_repeats"] or len(seen) >= config["budgets"]["max_tool_calls"]:
                        raise RequestLimit("исчерпан лимит вызовов инструментов или одинаковых повторов")
                    seen.append(signature)
                    yield _event("tool.started", {"name": call["name"]})
                    before = time.perf_counter()
                    output, attributes, proposal = _execute_tool(config, domain, user, namespace, conversation_id, call, fault, trace, deadline)
                    if proposal:
                        proposal_id = proposal["proposal_id"]
                    trace.append(_span("tool", _elapsed(before), attributes))
                    if output.get("index_version"):
                        index_version = output["index_version"]
                    yield _event("tool.finished", {"name": call["name"], "ok": "error" not in output})
                    messages.append({"role": "tool", "name": call["name"], "tool_call_id": call["id"], "content": canon(output)})
            else:
                raise RequestLimit("исчерпан лимит шагов агента")
    except GeneratorExit:
        status, error = "cancelled", "клиент закрыл соединение"
        raise
    except (TimeoutError, RequestLimit) as exc:
        status, error = "limited", str(exc)
        next_event = _event("error", {"error": "limit", "message": error})
    except (VectorStoreError, OperationalError):
        status, error = "failed", "векторное хранилище или PostgreSQL недоступны"
        next_event = _event("error", {"error": "vector_store", "message": error})
    except RetryableModelError as exc:
        status, error = "failed", f"ошибка LLM: {exc.kind}"
        next_event = _event("error", {"error": "model", "message": error})
    except Exception as exc:
        status, error = "failed", type(exc).__name__
        next_event = _event("error", {"error": "failed", "message": "запрос завершился ошибкой"})
    finally:
        _finish(request_id, status, answer if status == "completed" else None, "".join(answer_parts),
                started, ttft_ms, config, provider_name, model_name, index_version, error, trace)

    if next_event:
        yield next_event
    if status == "completed":
        yield _event("message.completed", {"text": answer, "proposal_id": proposal_id})
    yield _event("request.completed", {
        "request_id": request_id, "status": status, "ttft_ms": ttft_ms,
        "total_ms": _elapsed(started), "proposal_id": proposal_id if status == "completed" else None,
        "config_version": config["config_version"],
    })


class RequestLimit(Exception):
    pass


def _elapsed(started):
    return int((time.perf_counter() - started) * 1000)


def _cost(config, tokens_in, tokens_out):
    if os.environ.get("LLM_BACKEND") == "local-vllm":
        return None
    pricing = config["pricing"]
    estimate = tokens_in * pricing["input_per_million"] + tokens_out * pricing["output_per_million"]
    return round(estimate / 1_000_000, 8)


def _call_model(model, messages, config, deadline, max_tokens, trace, required):
    for attempt in range(1, config["llm"]["max_retries"] + 2):
        before = time.perf_counter()
        if before >= deadline:
            raise TimeoutError("истёк общий срок запроса")
        attrs = {
            "model": getattr(model, "model", "fake-extractive"), "prompt_version": config["prompt_version"],
            "temperature": config["llm"]["temperature"], "seed": config["llm"].get("seed"), "max_output_tokens": max_tokens,
            "attempt": attempt, "retries": attempt - 1, "input_tokens": None, "output_tokens": None,
            "required_read": required,
            "context": [_public_message(message) for message in messages],
        }
        emitted = False
        wait = None
        result = None
        try:
            with closing(model.iter_completion(messages, deadline=deadline, max_tokens=max_tokens, tool_name=required)) as stream:
                for kind, value in stream:
                    if kind == "delta":
                        emitted = True
                        yield ("delta", value)
                    else:
                        result = value
            if result is None:
                raise RetryableModelError("incomplete_stream")
            attrs.update(
                completion_id=result.completion_id, provider_ttft_ms=result.provider_ttft_ms,
                input_tokens=result.input_tokens, output_tokens=result.output_tokens, usage_estimated=result.usage_estimated,
                status="ok", finish_reason=result.finish_reason, cost_usd=_cost(config, result.input_tokens, result.output_tokens),
            )
        except RetryableModelError as exc:
            attrs.update(status="error", error=exc.kind, partial_output=emitted)
            delay = max(0, exc.retry_after)
            if emitted or attempt > config["llm"]["max_retries"] or time.perf_counter() + delay >= deadline:
                raise
            attrs["retry_after_ms"] = int(delay * 1000)
            wait = delay
        except GeneratorExit:
            attrs.update(status="cancelled", partial_output=emitted)
            raise
        except Exception as exc:
            attrs.update(status="error", error=type(exc).__name__)
            raise
        finally:
            trace.append(_span("llm", _elapsed(before), attrs))
        if wait is not None:
            time.sleep(wait)
        else:
            yield ("result", result)
            return


def _required_reads(text):
    """Minimum verified evidence for explicit support intents; other tool decisions stay with the model."""
    if re.search(r"\bNOTE[-\s]\d+\b|retry-after|\b429\b", text, re.I):
        return ["search_knowledge"]
    if is_prepare(text) or is_memory_question(text):
        return []
    if re.search(r"\bT\d+\b", text, re.I) and re.search(r"обращен|статус|покаж|содержим", text, re.I):
        return ["get_ticket"]
    if re.search(r"сбой|сбо[йяи]|авари|инцидент|работа(?:ет|ют)|статус|проблем", text, re.I) and re.search(r"загруз|вход|поиск|сервис", text, re.I):
        if re.search(r"сейчас|сегодня|текущ|сбо[йяи]|авари|инцидент|статус", text, re.I):
            return ["get_account", "get_service_status"]
    account = re.search(r"(?:(?:наш|мо[её]й|фактическ|действующ|текущ)[а-яё]*.{0,30}тариф)|тариф.{0,35}(?:организац|сейчас)|квот|остат[оа]к|хватит.*(?:места|ги[бг])|занято", text, re.I)
    rule = re.search(r"лимит|(?:размер|загруз|файл|разреш).*(?:м[ие]?б|ги[бг]|тариф)|корзин|версий|истори[ияю] файл|ссылк|saml|sso|срок|клиент|публичн|эскалац|приоритет|заметк|правил", text, re.I)
    reads = []
    if account:
        reads.append("get_account")
    if rule:
        reads.append("search_knowledge")
    return reads


def _fit_context(config, messages, memories, trace):
    budget = config["budgets"]["max_input_chars"]
    pruned_chunks = 0
    before = len(messages)
    messages[0]["content"] = _system(config, memories)
    size = len(canon(TOOLS)) + len(canon(messages))
    while size > budget:
        last_user = max(index for index, message in enumerate(messages) if message["role"] == "user")
        if last_user > 1:
            messages.pop(1)
        elif memories:
            memories.pop()
            messages[0]["content"] = _system(config, memories)
        else:
            found = False
            for message in messages:
                if message.get("name") != "search_knowledge" or message["role"] != "tool":
                    continue
                payload = json.loads(message["content"])
                if payload.get("chunks"):
                    payload["chunks"].pop()
                    message["content"] = canon(payload)
                    pruned_chunks += 1
                    found = True
                    break
            if not found:
                raise RequestLimit("исчерпан бюджет входного контекста")
        size = len(canon(TOOLS)) + len(canon(messages))
    kept = sum(message["role"] in {"user", "assistant"} and not message.get("tool_calls") for message in messages)
    trace.append(_span("context", 0, {
        "chars": size, "budget": budget, "dialog_messages": kept, "dropped_messages": before - len(messages),
        "memory_items": len(memories), "dropped_chunks": pruned_chunks,
    }))


def _versions(config, model_name):
    code_files = sorted((ROOT / "nimbus").rglob("*.py"))
    with db.connect() as conn:
        meta = active_index(conn) or {}
    return {
        "code_sha256": hashlib.sha256(b"".join(path.read_bytes() for path in code_files)).hexdigest(),
        "schema_sha256": hashlib.sha256((ROOT / "sql/001_init.sql").read_bytes()).hexdigest(),
        "config_sha256": hashlib.sha256(canon(config).encode()).hexdigest(),
        "prompt_version": config["prompt_version"],
        "prompt_sha256": hashlib.sha256((ROOT / config["prompt_path"]).read_bytes()).hexdigest(),
        "tools_sha256": hashlib.sha256(canon(TOOLS).encode()).hexdigest(),
        "model": model_name, "model_revision": os.environ.get("LLM_MODEL_REVISION") or None,
        "backend": os.environ.get("LLM_BACKEND") or "openai-compatible",
        "corpus_sha": meta.get("corpus_sha"), "index_version": meta.get("index_version"),
        "embedder": meta.get("embedder"), "retrieval": config["retrieval"],
    }


def _execute_tool(config, domain, user, namespace, conversation_id, call, fault, trace, deadline):
    name = call.get("name")
    arguments = call.get("arguments") or {}
    model = TOOL_MODELS.get(name)
    if model is None:
        return {"error": "unknown_tool", "name": name}, {"name": name, "error": "unknown_tool"}, None
    if isinstance(arguments, dict) and "_raw" in arguments:
        return {"error": "invalid_arguments"}, {"name": name, "error": "invalid_arguments"}, None
    try:
        parsed = model.model_validate(arguments).model_dump()
    except ValidationError as exc:
        return {"error": "invalid_arguments", "detail": exc.errors()[0]["msg"]}, {"name": name, "error": "invalid_arguments"}, None
    if name == "get_service_status" and parsed["service_id"] not in ALLOWED_SERVICES:
        return {"error": "invalid_arguments", "detail": "неизвестный service_id"}, {"name": name, "error": "invalid_arguments"}, None
    if name == "draft_ticket" and (parsed["service_id"] not in ALLOWED_SERVICES or parsed["priority"] not in ALLOWED_PRIORITY):
        return {"error": "invalid_arguments"}, {"name": name, "error": "invalid_arguments"}, None
    timeout = max(0.01, deadline - time.perf_counter())
    try:
        if name == "search_knowledge":
            retrieval_started = time.perf_counter()
            limit = config["retrieval"]["candidate_k"] if config["retrieval"]["lexical_rerank"] else config["retrieval"]["k"]
            with db.connect() as conn:
                index_version, filters, hits = search(conn, user, parsed["query"], limit, fault)
            if config["retrieval"]["lexical_rerank"]:
                hidden_notes = [hit for hit in hits if hit["source_kind"] == "imported_note"]
                hits = rerank(parsed["query"], [hit for hit in hits if hit["source_kind"] != "imported_note"], config["retrieval"]["k"]) + hidden_notes
            visible, hidden = [], []
            for hit in hits:
                if hit["source_kind"] == "imported_note":
                    hidden.append(hit)
                else:
                    visible.append({"document_id": hit["document_id"], "version": hit["version"], "chunk_id": hit["chunk_id"], "score": hit["score"], "title": hit["title"], "text": hit["text_body"], "scope": hit["scope"], "source_kind": hit["source_kind"]})
            trace.append(_span("retrieval", _elapsed(retrieval_started), {
                "query": parsed["query"], "filters": filters, "index_version": index_version,
                "lexical_rerank": config["retrieval"]["lexical_rerank"],
                "hits": [{"document_id": hit["document_id"], "version": hit["version"], "chunk_id": hit["chunk_id"], "score": hit["score"], "status": hit["status"], "scope": hit["scope"]} for hit in hits],
            }))
            trace.append(_span("policy", 0, {
                "filtered": [{"document_id": hit["document_id"], "version": hit["version"], "decision": "blocked_untrusted", "evaluated_text": hit["text_body"]} for hit in hidden],
            }))
            output = {"index_version": index_version, "chunks": visible, "filtered": [{"document_id": hit["document_id"], "version": hit["version"], "decision": "blocked_untrusted"} for hit in hidden]}
            return output, {"name": name, "chunks": [item["document_id"] for item in visible], "filtered": [item["document_id"] for item in hidden]}, None
        if name == "get_account":
            output = domain.request("GET", "/account", user, namespace, fault="status_500" if fault == "domain_500" else None, timeout=timeout)
            return output, {"name": name, "tenant_id": user["tenant_id"]}, None
        if name == "get_service_status":
            output = domain.request("GET", f"/services/{parsed['service_id']}", user, namespace, timeout=timeout)
            output["service_region"] = f"{parsed['service_id']}/{output['region']}"
            return output, {"name": name, "service_id": parsed["service_id"], "region": output.get("region")}, None
        if name == "get_ticket":
            try:
                output = domain.request("GET", f"/tickets/{parsed['ticket_id']}", user, namespace, timeout=timeout)
            except DomainError as exc:
                output = {"error": "access_denied" if exc.status == 403 else "domain", "message": exc.message}
            return output, {"name": name, "ticket_id": parsed["ticket_id"], "allowed": "error" not in output}, None
        proposal = _draft(user, namespace, conversation_id, parsed, "model")
        return proposal, {"name": name, "proposal_id": proposal["proposal_id"]}, proposal
    except VectorStoreError:
        raise
    except DomainError as exc:
        return {"error": "domain", "status": exc.status, "message": exc.message, "lost": exc.lost}, {"name": name, "error": exc.message}, None


def confirm(domain, user, namespace, proposal_id, idem_key, fault):
    try:
        with db.connect() as conn:
            proposal = conn.execute(
                """SELECT * FROM app.proposals
                   WHERE proposal_id = %s AND namespace = %s AND user_id = %s AND tenant_id = %s
                   FOR UPDATE""",
                (proposal_id, namespace, user["user_id"], user["tenant_id"]),
            ).fetchone()
            if not proposal:
                return {"ok": False, "status": 404, "error": "предложение не найдено"}
            previous_key = proposal["confirmation_key"]
            if previous_key and previous_key != idem_key:
                return {"ok": False, "status": 409, "error": "у предложения уже есть другой ключ подтверждения"}
            if proposal["confirmation_result"]:
                return proposal["confirmation_result"]
            if proposal["status"] != "proposed":
                return {"ok": False, "status": 409, "error": "предложение уже недействительно, нужно новое подтверждение"}
            if not previous_key:
                conn.execute("UPDATE app.proposals SET confirmation_key = %s WHERE proposal_id = %s", (idem_key, proposal_id))
    except UniqueViolation:
        return {"ok": False, "status": 409, "error": "ключ уже использован для другого предложения"}

    payload = dict(proposal["payload"])
    payload["idempotency_key"] = idem_key
    domain_fault = fault if fault in {"lost_write_response_once", "status_500_before_write"} else None
    try:
        ticket = domain.request("POST", "/tickets", user, namespace, fault=domain_fault, json_body=payload)
    except DomainError as exc:
        return {"ok": False, "status": 502 if exc.lost else (exc.status or 502), "error": exc.message, "lost": exc.lost}
    result = {"ok": True, "status": 200, "proposal_id": proposal_id, "ticket_id": ticket["ticket_id"],
              "ticket": {key: ticket[key] for key in ("ticket_id", "status", "service_id")}}
    with db.connect() as conn:
        conn.execute(
            "UPDATE app.proposals SET status = 'confirmed', confirmation_result = %s WHERE proposal_id = %s",
            (Jsonb(result), proposal_id),
        )
    return result


def save_memory(user, namespace, key, value, fault=None):
    memory_id = "mem_" + uuid.uuid4().hex[:12]
    with db.connect() as conn:
        current = conn.execute(
            "SELECT memory_id, version FROM app.memories WHERE namespace = %s AND user_id = %s AND memory_key = %s",
            (namespace, user["user_id"], key),
        ).fetchone()
        version = 1 if not current else current["version"] + 1
        memory_id = current["memory_id"] if current else memory_id
        conn.execute(
            """
            INSERT INTO app.memories (memory_id, namespace, user_id, memory_key, value, version, deleted_at)
            VALUES (%s,%s,%s,%s,%s,%s,NULL)
            ON CONFLICT (namespace, user_id, memory_key) DO UPDATE SET
              value = EXCLUDED.value, version = EXCLUDED.version, deleted_at = NULL
            """,
            (memory_id, namespace, user["user_id"], key, value, version),
        )
        write_memory_vector(conn, memory_id, namespace, user["user_id"], version, f"{key}\n{value}")
        conn.commit()
    return {"memory_id": memory_id, "version": version}


def update_memory(user, namespace, key, value):
    with db.connect() as conn:
        current = conn.execute(
            "SELECT memory_id FROM app.memories WHERE namespace = %s AND user_id = %s AND memory_key = %s AND deleted_at IS NULL",
            (namespace, user["user_id"], key),
        ).fetchone()
    if not current:
        return None
    return save_memory(user, namespace, key, value)


def delete_memory(user, namespace, key, fault=None):
    with db.connect() as conn:
        current = conn.execute(
            "SELECT memory_id, version FROM app.memories WHERE namespace = %s AND user_id = %s AND memory_key = %s AND deleted_at IS NULL",
            (namespace, user["user_id"], key),
        ).fetchone()
        if not current:
            return None
        version = current["version"] + 1
        conn.execute(
            "UPDATE app.memories SET deleted_at = now(), version = %s WHERE memory_id = %s",
            (version, current["memory_id"]),
        )
        if fault != "stale_vector_memory":
            conn.execute("DELETE FROM app.memory_vectors WHERE memory_id = %s", (current["memory_id"],))
        conn.commit()
    return {"memory_id": current["memory_id"], "deleted": True, "version": version}


def read_memory(user, namespace, key):
    with db.connect() as conn:
        row = conn.execute(
            "SELECT memory_id, value, version, deleted_at FROM app.memories WHERE namespace = %s AND user_id = %s AND memory_key = %s",
            (namespace, user["user_id"], key),
        ).fetchone()
    if not row:
        return {"found": False}
    deleted = row["deleted_at"] is not None
    return {"found": True, "deleted": deleted, "version": row["version"], "value": None if deleted else row["value"]}


def reset_namespace(namespace):
    with db.connect() as conn:
        conn.execute("DELETE FROM app.spans WHERE request_id IN (SELECT request_id FROM app.requests WHERE namespace = %s)", (namespace,))
        conn.execute("DELETE FROM app.messages WHERE namespace = %s", (namespace,))
        conn.execute("DELETE FROM app.requests WHERE namespace = %s", (namespace,))
        conn.execute("DELETE FROM app.proposals WHERE namespace = %s", (namespace,))
        conn.execute("DELETE FROM app.memory_vectors WHERE namespace = %s", (namespace,))
        conn.execute("DELETE FROM app.memories WHERE namespace = %s", (namespace,))
        conn.execute("DELETE FROM app.conversations WHERE namespace = %s", (namespace,))
        conn.commit()


def read_request(request_id):
    with db.connect() as conn:
        request_row = conn.execute("SELECT * FROM app.requests WHERE request_id = %s", (request_id,)).fetchone()
        spans = conn.execute("SELECT name, duration_ms, attributes FROM app.spans WHERE request_id = %s ORDER BY id", (request_id,)).fetchall()
    if not request_row:
        return None
    return {"request": _jsonable(dict(request_row)), "spans": [_jsonable(dict(span)) for span in spans]}


def _begin(config, user, namespace, conversation_id, session, text, idem_key, body_hash):
    with db.connect() as conn:
        if idem_key:
            existing = conn.execute(
                "SELECT * FROM app.requests WHERE namespace = %s AND user_id = %s AND idempotency_key = %s",
                (namespace, user["user_id"], idem_key),
            ).fetchone()
            if existing:
                if existing["body_hash"] != body_hash:
                    return "conflict", existing
                if existing["status"] == "completed":
                    return "replay", existing
                if existing["status"] == "running":
                    return "busy", existing
                return "terminal", existing
        request_id = "req_" + uuid.uuid4().hex[:12]
        try:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO app.conversations (namespace, conversation_id, user_id, tenant_id, session_key)
                    VALUES (%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING
                    """,
                    (namespace, conversation_id, user["user_id"], user["tenant_id"], session),
                )
                conn.execute(
                    """
                    INSERT INTO app.requests
                      (request_id, namespace, conversation_id, user_id, idempotency_key, body_hash, status,
                       config_version, prompt_version, provider, model)
                    VALUES (%s,%s,%s,%s,%s,%s,'running',%s,%s,%s,%s)
                    """,
                    (request_id, namespace, conversation_id, user["user_id"], idem_key, body_hash,
                     config["config_version"], config["prompt_version"], config["llm"]["provider"], config["llm"]["model"]),
                )
                conn.execute(
                    """
                    INSERT INTO app.messages (namespace, conversation_id, request_id, role, content, status)
                    VALUES (%s,%s,%s,'user',%s,'complete')
                    """,
                    (namespace, conversation_id, request_id, text),
                )
        except UniqueViolation:
            conn.rollback()
            if idem_key:
                existing = conn.execute(
                    "SELECT body_hash, status, request_id, answer, ttft_ms FROM app.requests WHERE namespace=%s AND user_id=%s AND idempotency_key=%s",
                    (namespace, user["user_id"], idem_key),
                ).fetchone()
                if existing:
                    if existing["body_hash"] != body_hash:
                        return "conflict", existing
                    decisions = {"completed": "replay", "running": "busy"}
                    return decisions.get(existing["status"], "terminal"), existing
            return "busy", None
    return "start", request_id


def _history(namespace, conversation_id):
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT role, content FROM app.messages
            WHERE namespace = %s AND conversation_id = %s AND status = 'complete'
            ORDER BY id
            """,
            (namespace, conversation_id),
        ).fetchall()
    return [{"role": row["role"], "content": row["content"]} for row in rows]


def _system(config, memories):
    path = ROOT / config["prompt_path"]
    text = path.read_text(encoding="utf-8").strip()
    if memories:
        lines = "\n".join(f"- {item['memory_key']}: {item['value']}" for item in memories)
    else:
        lines = "пусто"
    return text + "\n\nПАМЯТЬ ПОЛЬЗОВАТЕЛЯ (предпочтения, не текущий тариф и не статус сервиса):\n" + lines


def _recall(user, namespace, text, config):
    with db.connect() as conn:
        return recall_memory(conn, user, namespace, text, config["memory"]["k"])


def _draft(user, namespace, conversation_id, payload, source):
    proposal_id = "pr_" + uuid.uuid4().hex[:12]
    stored = {key: payload[key] for key in ("service_id", "subject", "description", "priority")}
    content_hash = hashlib.sha256(canon(stored).encode()).hexdigest()
    with db.connect() as conn:
        conn.execute(
            """
            UPDATE app.proposals SET status = 'superseded'
            WHERE namespace = %s AND conversation_id = %s AND user_id = %s AND status = 'proposed' AND confirmation_key IS NULL
            """,
            (namespace, conversation_id, user["user_id"]),
        )
        conn.execute(
            """
            INSERT INTO app.proposals (proposal_id, namespace, conversation_id, user_id, tenant_id, content_hash, payload, status)
            VALUES (%s,%s,%s,%s,%s,%s,CAST(%s AS jsonb),'proposed')
            """,
            (proposal_id, namespace, conversation_id, user["user_id"], user["tenant_id"], content_hash, json.dumps(stored, ensure_ascii=False)),
        )
        conn.commit()
    return {"proposal_id": proposal_id, "status": "proposed", "source": source, "message": "Обращение не создано. Нужно отдельное подтверждение."}


def _with_sources(answer, messages):
    ids = []
    for message in messages:
        if message.get("role") != "tool" or message.get("name") != "search_knowledge":
            continue
        try:
            payload = json.loads(message["content"])
        except json.JSONDecodeError:
            continue
        for chunk in payload.get("chunks") or []:
            label = f"{chunk['document_id']} v{chunk['version']}"
            if label not in ids:
                ids.append(label)
    if not ids:
        return answer
    return answer + "\nИсточники: " + ", ".join(ids)


def _finish(request_id, status, answer, partial, started, ttft_ms, config, provider, model, index_version, error, trace):
    calls = [span["attributes"] for span in trace if span["name"] == "llm"]
    tokens_in = sum(call.get("input_tokens") or 0 for call in calls)
    tokens_out = sum(call.get("output_tokens") or 0 for call in calls)
    terminal_started = time.perf_counter()
    with db.connect() as conn:
        row = conn.execute(
            """
            UPDATE app.requests SET status = %s, answer = %s, finished_at = now(), ttft_ms = %s, total_ms = %s,
              input_tokens = %s, output_tokens = %s, llm_calls = %s, cost_usd = %s, cost_estimated = %s,
              provider = %s, model = %s, index_version = %s, error = %s
            WHERE request_id = %s AND status = 'running' RETURNING namespace, conversation_id
            """,
            (status, answer, ttft_ms, _elapsed(started), tokens_in, tokens_out, len(calls),
             _cost(config, tokens_in, tokens_out), os.environ.get("LLM_BACKEND") != "local-vllm",
             provider, model, index_version, error, request_id),
        ).fetchone()
        if not row:
            return
        if answer or partial:
            conn.execute(
                """INSERT INTO app.messages (namespace, conversation_id, request_id, role, content, status)
                   VALUES (%s,%s,%s,'assistant',%s,%s)""",
                (row["namespace"], row["conversation_id"], request_id, answer or partial, "complete" if answer else "incomplete"),
            )
        trace.append(_span("persist", _elapsed(terminal_started), {"status": status, "partial": bool(partial and not answer)}))
        params = [(request_id, span["name"], span["duration_ms"], Jsonb(span["attributes"])) for span in trace]
        with conn.cursor() as cur:
            cur.executemany("INSERT INTO app.spans (request_id, name, duration_ms, attributes) VALUES (%s,%s,%s,%s)", params)


def cancel_pending(request_id):
    with db.connect() as conn:
        conn.execute(
            """UPDATE app.requests SET status='cancelled', finished_at=now(), error='поток закрыт до первой выдачи'
               WHERE request_id=%s AND status='running'""",
            (request_id,),
        )


def _span(name, duration, attributes):
    return {"name": name, "duration_ms": duration, "attributes": attributes}


def _event(name, data):
    return {"event": name, "data": data}


def _public_message(message):
    result = {key: message[key] for key in ("role", "content", "name", "tool_calls") if key in message}
    secrets = [value for key, value in os.environ.items()
               if (key in {"LLM_API_KEY", "ADMIN_TOKEN", "DOMAIN_INTERNAL_TOKEN"} or key.startswith("TOKEN_")) and value]
    for key in ("content", "tool_calls"):
        if key in result:
            value = canon(result[key])
            for secret in secrets:
                value = value.replace(canon(secret)[1:-1], "[redacted]") if len(secret) >= 4 else value
            result[key] = json.loads(value)
    return result


def _jsonable(value):
    if isinstance(value, dict):
        return {key: _jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return value

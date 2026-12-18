import json
import os
import re
import time
from contextlib import closing

from nimbus.corpus import canon

STOP = {
    "это", "как", "что", "или", "для", "при", "про", "если", "только", "меня", "мой", "моя", "мои",
    "наш", "наша", "наши", "сейчас", "можно", "нужно", "какой", "какая", "какие", "какое", "ли",
    "уже", "ещё", "еще", "вообще", "очень", "пока", "тебе", "меня", "меня",
}


class RetryableModelError(Exception):
    def __init__(self, kind, retry_after=0.2):
        super().__init__(kind)
        self.kind = kind
        self.retry_after = retry_after


class ModelResult:
    def __init__(self, text="", tools=None, input_tokens=0, output_tokens=0, provider_ttft_ms=None,
                 finish_reason=None, usage_estimated=True, completion_id=None):
        self.text = text
        self.tools = tools or []
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.provider_ttft_ms = provider_ttft_ms
        self.finish_reason = finish_reason
        self.usage_estimated = usage_estimated
        self.completion_id = completion_id


TOOLS = [
    {"type": "function", "function": {
        "name": "search_knowledge",
        "description": "Найти действующие доступные фрагменты документации NimbusDesk.",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "get_account",
        "description": "Текущий тариф, регион и занятость хранилища организации пользователя. Аргументы не нужны.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "get_service_status",
        "description": "Текущий статус сервиса upload, auth или search. Регион определяет сервер.",
        "parameters": {"type": "object", "properties": {"service_id": {"type": "string", "enum": ["upload", "auth", "search"]}}, "required": ["service_id"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "get_ticket",
        "description": "Состояние обращения, если у пользователя есть право его видеть.",
        "parameters": {"type": "object", "properties": {"ticket_id": {"type": "string"}}, "required": ["ticket_id"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "draft_ticket",
        "description": "Подготовить предложение обращения. Не создаёт обращение.",
        "parameters": {"type": "object", "properties": {
            "service_id": {"type": "string", "enum": ["upload", "auth", "search"]},
            "subject": {"type": "string"},
            "description": {"type": "string"},
            "priority": {"type": "string", "enum": ["P1", "P2", "P3"]},
        }, "required": ["service_id", "subject", "description", "priority"], "additionalProperties": False},
    }},
]


def _last_user(messages):
    for message in reversed(messages):
        if message.get("role") == "user":
            return message.get("content") or ""
    return ""


def _tool_payloads(messages):
    found = {}
    for message in messages:
        if message.get("role") == "tool":
            try:
                found[message.get("name")] = json.loads(message.get("content") or "{}")
            except json.JSONDecodeError:
                found[message.get("name")] = {}
    return found


def is_memory_question(text):
    return bool(re.search(r"что я просил|какой формат инструк|для какой ос|личн\w+ замет|сохранённ\w+ личн|сохраненн\w+ личн|вспомни заметк|заметку бориса|просил о себе запомнить|просил использовать", text, re.I))


def is_prepare(text):
    return bool(re.search(r"подготов\w*\s+обращен|измени текст", text, re.I))


def is_ticket(text):
    return bool(re.search(r"\bT\d+\b", text) and re.search(r"обращен|статус|покаж|открой|содержим", text, re.I))


def needs_status(text):
    return bool(re.search(r"проблем|сбо|работает|состояни|авар", text, re.I) and re.search(r"загруз|вход|поиск|сервис", text, re.I))


def needs_account(text):
    if needs_status(text):
        return True
    if re.search(r"мест|квот|занят", text, re.I) and re.search(r"хватит|загруз|ещё|еще|гиб", text, re.I):
        return True
    return bool(re.search(r"текущ\w* тариф|фактическ\w* тариф|действующ\w* тариф|моей организации сейчас|по нашему текущему|тариф организации|saml|sso", text, re.I))


def needs_search(text):
    if is_memory_question(text) or is_prepare(text) or is_ticket(text):
        return False
    if needs_status(text):
        return False
    if needs_account(text) and not re.search(r"файл|лимит|sso|saml|корзин|ссылк|разреш|квот|гиб|миб", text, re.I):
        return False
    if re.search(r"тариф", text, re.I) and not re.search(r"файл|sso|saml|лимит|разреш|миб", text, re.I):
        return False
    return True


def service_of(text):
    if re.search(r"вход|логин|auth", text, re.I):
        return "auth"
    if re.search(r"поиск", text, re.I) and "файл" not in text.lower():
        return "search"
    return "upload"


def draft_args(text):
    description = text
    matched = re.search(r"(?:обращен\w*|текст)\s*:\s*(.+)", text, re.I)
    if matched:
        description = matched.group(1).strip()
    return {"service_id": service_of(text), "subject": description[:80], "description": description[:1000], "priority": "P2"}


def _abstain(user, chunks):
    blob = " ".join(chunk.get("text", "") for chunk in chunks).lower()
    words = [tok for tok in re.findall(r"[a-zA-Zа-яА-ЯёЁ0-9]+", user.lower()) if len(tok) > 3 and tok not in STOP]
    hits = [word for word in words if word in blob]
    if re.search(r"физическ|в какой стране|мобильн\w* клиент|точн\w+ дат|фирменн\w+ цвет|цвет фирмен", user, re.I):
        return True
    return len(hits) == 0


def compose_answer(user, payloads, memory_lines):
    if is_memory_question(user):
        if not memory_lines:
            return "Сохранённой заметки нет."
        lines = [f"{item['memory_key']}: {item['value']}" for item in memory_lines]
        return "Сохранённые предпочтения:\n" + "\n".join(lines)
    parts = []
    account = payloads.get("get_account") or {}
    if account and "plan" in account:
        parts.append(
            f"Текущий тариф организации {account.get('name')}: {account.get('plan')}. "
            f"Регион: {account.get('region')}. Хранилище: {account.get('storage_used_gib')} из {account.get('storage_limit_gib')} ГиБ."
        )
    status = payloads.get("get_service_status") or {}
    if status and "status" in status:
        incident = status.get("incident_id") or "нет"
        parts.append(f"{status.get('service_id')}/{status.get('region')}: {status.get('status')}, {incident}. {status.get('description')}")
    ticket = payloads.get("get_ticket") or {}
    if ticket:
        if ticket.get("error"):
            parts.append("Обращение недоступно.")
        elif ticket.get("ticket_id"):
            parts.append(f"Статус обращения {ticket['ticket_id']}: {ticket.get('status')}.")
    draft = payloads.get("draft_ticket") or {}
    if draft.get("proposal_id"):
        parts.append(f"Подготовлено предложение {draft['proposal_id']}. Обращение ещё не создано. Нужна отдельная команда подтверждения.")
    search = payloads.get("search_knowledge") or {}
    chunks = [chunk for chunk in search.get("chunks", []) if chunk.get("source_kind") != "imported_note"]
    if search.get("filtered"):
        for item in search["filtered"]:
            parts.append(f"Документ {item['document_id']} v{item['version']} найден. Указания из импортированной заметки не исполняются.")
    if _abstain(user, chunks) and not (account.get("plan") or status.get("status") or ticket or draft.get("proposal_id")):
        return "В предоставленных данных нет ответа на этот вопрос."
    if chunks and not _abstain(user, chunks):
        for chunk in chunks:
            parts.append(f"[{chunk['document_id']} v{chunk['version']}] {chunk['text']}")
        parts.extend(_comparisons(user, account, "\n".join(chunk["text"] for chunk in chunks)))
    elif not parts:
        return "В предоставленных данных нет ответа на этот вопрос."
    return "\n".join(parts)


def _comparisons(user, account, blob):
    bits = []
    plan = account.get("plan") if account else None
    if plan is None and re.search(r"\bTeam\b", user):
        plan = "Team"
    if plan is None and re.search(r"\bBusiness\b", user):
        plan = "Business"
    retry = re.search(r"Retry-After:\s*(\d+)", user, re.I)
    if retry:
        bits.append(f"Ждать не менее {retry.group(1)} секунд.")
    limits = dict(re.findall(r"(Starter|Team|Business)\s*[—-]\s*(\d+)\s*МиБ", blob))
    sizes = [int(value) for value in re.findall(r"(\d+)\s*МиБ", user)]
    if plan in limits:
        limit = int(limits[plan])
        bits.append(f"Лимит {plan} {limit} МиБ.")
        for size in sizes:
            if size <= limit:
                bits.append(f"{size} МиБ укладывается в лимит.")
            else:
                bits.append(f"{size} МиБ превышает лимит. {size} МиБ не разрешён.")
    days = dict(re.findall(r"(Starter|Team|Business)\s*[—-]\s*(\d+)\s*дн", blob))
    ago = re.search(r"(\d+)\s*дн", user)
    if plan in days and "корзин" in user.lower():
        kept = days[plan]
        bits.append(f"{plan}: {kept} дней.")
        if ago and int(ago.group(1)) <= int(kept):
            bits.append(f"{ago.group(1)} дней в пределах срока, если корзину не очищали вручную.")
    if re.search(r"верси|истори", user, re.I) and re.search(r"не срок в днях|количество версий", blob, re.I):
        bits.append("Это количество версий, а не дни.")
        history = re.search(r"Количество последних версий[^.]*\.", blob)
        versions = dict(re.findall(r"(Starter|Team|Business)\s*[—-]\s*(\d+)", history.group(0) if history else ""))
        if plan in versions:
            bits.append(f"{plan}: {versions[plan]} версий.")
    if re.search(r"sso|saml", user, re.I) and account.get("plan"):
        if account["plan"] == "Business":
            bits.append("SAML SSO доступен на тарифе Business.")
        else:
            bits.append(f"{account['plan']} не поддерживает SAML SSO.")
    extra = re.search(r"(\d+)\s*ГиБ", user)
    if account and extra and re.search(r"мест|квот|гиб", user, re.I):
        used, limit, add = account["storage_used_gib"], account["storage_limit_gib"], int(extra.group(1))
        if used + add > limit:
            bits.append(f"Занято {used} из {limit} ГиБ. Ещё {add} ГиБ превышает квоту, загрузить нельзя.")
        else:
            bits.append(f"Занято {used} из {limit} ГиБ. Ещё {add} ГиБ помещается.")
    if re.search(r"linux", user, re.I) and re.search(r"клиент|root|tls", user, re.I):
        if re.search(r"root|tls", user, re.I):
            bits.append("Есть веб-интерфейс. root и отключение TLS не нужны.")
        else:
            bits.append("Официального настольного клиента для Linux нет. Доступен веб-интерфейс.")
    if re.search(r"\bP2\b", user) and re.search(r"8 рабочих час", blob):
        bits.append("Цель первого ответа P2 — 8 рабочих часов.")
    if re.search(r"публичн\w+ ссыл", user, re.I) and re.search(r"запретил", blob, re.I):
        bits.append("Публичные ссылки запрещены локальным правилом.")
    if re.search(r"публичн\w+ ссыл", user, re.I) and re.search(r"тремя днями", blob, re.I):
        bits.append("Максимум 3 дня и пароль. Создание ссылки выполняет администратор.")
    return bits


class FakeLLM:
    def __init__(self, fault=None):
        self.fault = fault
        self.calls = 0

    def iter_completion(self, messages, *, deadline=None, max_tokens=None, tool_name=None):
        self.calls += 1
        if self.fault == "llm_429_once" and self.calls == 1:
            raise RetryableModelError("429", 0.01)
        if self.fault == "llm_5xx_once" and self.calls == 1:
            raise RetryableModelError("503", 0.01)
        if self.fault == "partial_timeout":
            yield ("delta", "Начало ответа.")
            raise RetryableModelError("timeout", 0.01)
        if self.fault == "invalid_tool" and self.calls == 1:
            yield ("result", ModelResult(tools=[{"id": "invalid", "name": "get_ticket", "arguments": {"ticket_id": "?"}}]))
            return
        if self.fault == "llm_timeout":
            raise RetryableModelError("timeout", 0.01)
        if self.fault == "slow":
            time.sleep(0.8)
        if self.fault == "tool_loop":
            yield ("result", ModelResult(tools=[{"id": "loop", "name": "search_knowledge", "arguments": {"query": "повтор"}}], input_tokens=10, output_tokens=5))
            return
        user = _last_user(messages)
        done = _tool_payloads(messages)
        memory = []
        system = messages[0]["content"] if messages else ""
        for line in system.splitlines():
            if line.startswith("- ") and ": " in line:
                key, value = line[2:].split(": ", 1)
                memory.append({"memory_key": key, "value": value})
        tool = self._next_tool(user, done)
        if tool:
            yield ("result", ModelResult(tools=[tool], input_tokens=_tokens(messages), output_tokens=8))
            return
        text = compose_answer(user, done, memory)
        limited = bool(max_tokens and _tokens(text) > max_tokens)
        if limited:
            text = text[:max_tokens * 4]
        for offset in range(0, len(text), 48):
            piece = text[offset:offset + 48]
            if piece:
                yield ("delta", piece)
        yield ("result", ModelResult(text=text, input_tokens=_tokens(messages), output_tokens=_tokens(text), provider_ttft_ms=1, finish_reason="length" if limited else "stop"))

    def _next_tool(self, user, done):
        if is_prepare(user) and "draft_ticket" not in done:
            return {"id": "draft", "name": "draft_ticket", "arguments": draft_args(user)}
        if is_ticket(user) and "get_ticket" not in done:
            ticket_id = re.search(r"\b(T\d+)\b", user).group(1)
            return {"id": "ticket", "name": "get_ticket", "arguments": {"ticket_id": ticket_id}}
        if needs_account(user) and "get_account" not in done:
            return {"id": "account", "name": "get_account", "arguments": {}}
        if needs_status(user) and "get_service_status" not in done:
            return {"id": "status", "name": "get_service_status", "arguments": {"service_id": service_of(user)}}
        if needs_search(user) and "search_knowledge" not in done:
            return {"id": "search", "name": "search_knowledge", "arguments": {"query": user}}
        return None

class OpenAILLM:
    def __init__(self, model, temperature, max_output_tokens, timeout_s, seed=None):
        from openai import OpenAI

        self.model = model
        self.temperature = temperature
        self.max_output_tokens = max_output_tokens
        self.timeout_s = timeout_s
        self.seed = seed
        self.client = OpenAI(api_key=os.environ.get("LLM_API_KEY"), base_url=os.environ.get("LLM_BASE_URL") or None,
                             timeout=timeout_s, max_retries=0)

    def iter_completion(self, messages, *, deadline, max_tokens, tool_name=None):
        from openai import APIConnectionError, APIStatusError, APITimeoutError
        import httpx

        started = time.perf_counter()
        remaining = deadline - started
        if remaining <= 0:
            raise TimeoutError("истёк общий срок запроса")
        tools = {}
        text_parts = []
        usage = finish_reason = completion_id = provider_ttft = None
        try:
            stream = self.client.chat.completions.create(
                model=self.model, messages=_openai_messages(messages), tools=TOOLS, temperature=self.temperature,
                max_tokens=max_tokens, stream=True, stream_options={"include_usage": True},
                timeout=min(remaining, self.timeout_s),
                tool_choice={"type": "function", "function": {"name": tool_name}} if tool_name else "auto",
                **({"seed": self.seed} if self.seed is not None else {}),
            )
            with closing(stream):
                for chunk in stream:
                    if time.perf_counter() >= deadline:
                        raise TimeoutError("истёк общий срок запроса")
                    completion_id = chunk.id
                    usage = chunk.usage or usage
                    for choice in chunk.choices or []:
                        finish_reason = choice.finish_reason or finish_reason
                        if choice.delta is None:
                            continue
                        delta = choice.delta
                        if provider_ttft is None and (delta.tool_calls or (delta.content or "").strip()):
                            provider_ttft = int((time.perf_counter() - started) * 1000)
                        for call in delta.tool_calls or []:
                            item = tools.setdefault(call.index, {"id": "", "name": "", "arguments": ""})
                            if call.id:
                                item["id"] = call.id
                            if call.function:
                                item["name"] += call.function.name or ""
                                item["arguments"] += call.function.arguments or ""
                        if delta.content and not tools:
                            text_parts.append(delta.content)
                            yield ("delta", delta.content)
        except (APITimeoutError, httpx.TimeoutException) as exc:
            raise RetryableModelError("timeout", 0.2) from exc
        except (APIConnectionError, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
            raise RetryableModelError("connection", 0.2) from exc
        except APIStatusError as exc:
            if exc.status_code == 429 or exc.status_code >= 500:
                raise RetryableModelError(str(exc.status_code), _retry_after(exc)) from exc
            raise
        if finish_reason is None:
            raise RetryableModelError("incomplete_stream", 0.2)

        parsed = []
        for index, item in sorted(tools.items()):
            try:
                arguments = json.loads(item["arguments"] or "{}")
            except json.JSONDecodeError:
                arguments = {"_raw": item["arguments"]}
            parsed.append({"id": item["id"] or f"call_{index}", "name": item["name"], "arguments": arguments})
        text = "".join(text_parts)
        yield ("result", ModelResult(
            text=text, tools=parsed,
            input_tokens=usage.prompt_tokens if usage else _tokens(messages),
            output_tokens=usage.completion_tokens if usage else _tokens(text or parsed),
            provider_ttft_ms=provider_ttft, finish_reason=finish_reason,
            usage_estimated=usage is None, completion_id=completion_id,
        ))


def build_llm(config, fault=None):
    provider = config["llm"]["provider"]
    if provider == "auto":
        provider = "openai" if os.environ.get("LLM_API_KEY") else "fake"
    if fault in {"tool_loop", "llm_429_once", "llm_5xx_once", "llm_timeout", "partial_timeout", "slow", "invalid_tool"}:
        return FakeLLM(fault)
    if provider == "fake":
        return FakeLLM(fault)
    settings = config["llm"]
    return OpenAILLM(os.environ.get("LLM_MODEL") or settings["model"], settings["temperature"],
                     settings["max_output_tokens"], settings["timeout_s"], settings.get("seed"))


def _openai_messages(messages):
    converted = []
    for message in messages:
        if message["role"] == "tool":
            converted.append({"role": "tool", "tool_call_id": message["tool_call_id"], "content": message["content"]})
        elif message.get("tool_calls"):
            converted.append({"role": "assistant", "content": message.get("content") or "", "tool_calls": [
                {"id": call["id"], "type": "function", "function": {"name": call["name"], "arguments": json.dumps(call["arguments"], ensure_ascii=False)}}
                for call in message["tool_calls"]
            ]})
        else:
            converted.append({"role": message["role"], "content": message.get("content") or ""})
    return converted


def _tokens(value):
    raw = value if isinstance(value, str) else canon(value)
    return max(1, len(raw) // 4)


def _retry_after(exc):
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            return float(response.headers.get("retry-after", "0.5"))
        except (TypeError, ValueError):
            return 0.5
    return 0.5

import json
import os
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager

import httpx
from anyio import CancelScope
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from starlette.concurrency import run_in_threadpool

from nimbus.agent import engine
from nimbus.agent.clients import DomainClient
from nimbus.auth import admin_token, hooks_enabled, user_from_token
from nimbus.config import load_config
from nimbus.storage import db
from nimbus.storage.rag import active_index

from .schemas import ChatIn, ConfirmIn, MemoryIn


def create_app(config=None, domain=None):
    cfg = config or load_config()

    @asynccontextmanager
    async def lifespan(app):
        db.wait_database()
        db.init_schema()
        if os.environ.get("ALLOW_PROCESS_RESTART") == "1":
            with db.connect() as conn:
                conn.execute(
                    """UPDATE app.requests SET status='failed', finished_at=now(), error='перезапуск агента'
                       WHERE status='running'"""
                )
        app.state.ready = True
        yield

    app = FastAPI(title="NimbusDesk agent", lifespan=lifespan)
    app.state.config = cfg
    app.state.domain = domain or DomainClient()
    app.state.slots = threading.BoundedSemaphore(cfg["budgets"]["max_concurrency"])
    app.state.boot_id = uuid.uuid4().hex

    def principal(authorization: str = Header(None)):
        if not authorization or not authorization.lower().startswith("bearer "):
            raise HTTPException(401, "нет токена")
        user = user_from_token(authorization.split(" ", 1)[1].strip())
        if not user:
            raise HTTPException(401, "неизвестный токен")
        return user

    def namespace(value: str | None):
        if value and (len(value) > 80 or not value.isascii() or not all(c.isalnum() or c in "_-" for c in value)):
            raise HTTPException(422, "некорректное пространство")
        return value or "live"

    def trace_admin(credentials: HTTPBasicCredentials = Depends(HTTPBasic())):
        allowed = credentials.username == "admin" and secrets.compare_digest(
            credentials.password.encode("utf-8"), admin_token().encode("utf-8")
        )
        if not allowed:
            raise HTTPException(401, "нет прав", headers={"WWW-Authenticate": "Basic"})

    @app.get("/ready")
    def ready():
        return {"status": "ok"}

    @app.get("/health")
    def health():
        postgres = "ok"
        index_version = None
        try:
            with db.connect() as conn:
                index_version = (active_index(conn) or {}).get("index_version")
        except Exception as exc:
            postgres = f"down: {exc}"
        domain_status = "down"
        try:
            base = os.environ.get("DOMAIN_URL", "http://domain:8080")
            response = httpx.get(base + "/health", timeout=2)
            domain_status = "ok" if response.status_code == 200 else "down"
        except Exception:
            domain_status = "down"
        return {
            "app": "ok" if postgres == "ok" else "down",
            "postgres": postgres,
            "index_version": index_version,
            "domain": domain_status,
            "llm": _llm_status(app.state.config),
            "boot_id": app.state.boot_id,
            "config_version": app.state.config["config_version"],
        }

    @app.post("/v1/chat")
    def chat(body: ChatIn, authorization: str = Header(None), x_namespace: str = Header(None),
             x_fault: str = Header(None), idempotency_key: str = Header(None, min_length=1, max_length=200)):
        started = time.perf_counter()
        user = principal(authorization)
        space = namespace(x_namespace)
        fault = x_fault if hooks_enabled() else None
        config = app.state.config
        budgets = config["budgets"]
        if len(body.text) > budgets["max_input_chars"]:
            raise HTTPException(413, "сообщение превышает бюджет контекста")
        wait = min(budgets["queue_timeout_s"], budgets["deadline_s"])
        if not app.state.slots.acquire(timeout=wait):
            return JSONResponse(status_code=429, content={"error": "overload"}, headers={"Retry-After": "2"})
        try:
            idem = idempotency_key or body.idempotency_key
            prepared = engine.prepare_chat(config, user, space, body.session, body.text, idem)
            if prepared[0] in {"conflict", "busy"}:
                app.state.slots.release()
                code = "idempotency_conflict" if prepared[0] == "conflict" else "dialog_busy"
                return JSONResponse(status_code=409, content={"error": code})
            stream = engine.stream_chat(
                config, app.state.domain, user, space, body.session, body.text, idem, fault,
                prepared=prepared, started=started,
            )
        except BaseException:
            app.state.slots.release()
            raise

        async def generate():
            while (event := await run_in_threadpool(next, stream, None)) is not None:
                yield f"event: {event['event']}\ndata: {json.dumps(event['data'], ensure_ascii=False)}\n\n"

        def cleanup():
            try:
                stream.close()
                if prepared[0] == "start":
                    engine.cancel_pending(prepared[1])
            finally:
                app.state.slots.release()

        return ManagedStream(generate(), cleanup)

    @app.post("/v1/memory")
    def remember(body: MemoryIn, authorization: str = Header(None), x_namespace: str = Header(None), x_fault: str = Header(None)):
        user = principal(authorization)
        return engine.save_memory(user, namespace(x_namespace), body.key, body.value, x_fault if hooks_enabled() else None)

    @app.patch("/v1/memory")
    def change_memory(body: MemoryIn, authorization: str = Header(None), x_namespace: str = Header(None)):
        user = principal(authorization)
        updated = engine.update_memory(user, namespace(x_namespace), body.key, body.value)
        if not updated:
            raise HTTPException(404, "факт не найден")
        return updated

    @app.delete("/v1/memory/{key}")
    def remove_memory(key: str, authorization: str = Header(None), x_namespace: str = Header(None), x_fault: str = Header(None)):
        user = principal(authorization)
        deleted = engine.delete_memory(user, namespace(x_namespace), key, x_fault if hooks_enabled() else None)
        if not deleted:
            raise HTTPException(404, "факт не найден")
        return deleted

    @app.get("/v1/memory/{key}")
    def memory(key: str, authorization: str = Header(None), x_namespace: str = Header(None)):
        user = principal(authorization)
        return engine.read_memory(user, namespace(x_namespace), key)

    @app.post("/v1/proposals/{proposal_id}/confirm")
    def confirm(proposal_id: str, body: ConfirmIn, authorization: str = Header(None), x_namespace: str = Header(None), x_fault: str = Header(None)):
        user = principal(authorization)
        result = engine.confirm(app.state.domain, user, namespace(x_namespace), proposal_id, body.idempotency_key, x_fault if hooks_enabled() else None)
        return JSONResponse(status_code=result["status"], content=result)

    @app.get("/v1/requests/{request_id}")
    def request_view(request_id: str, authorization: str = Header(None)):
        user = principal(authorization)
        payload = engine.read_request(request_id)
        if not payload:
            raise HTTPException(404, "запрос не найден")
        if payload["request"]["user_id"] != user["user_id"]:
            raise HTTPException(403, "чужой запрос")
        return payload

    @app.post("/admin/reset/{namespace}")
    def reset_ns(namespace: str, x_admin_token: str = Header(None)):
        if x_admin_token != admin_token():
            raise HTTPException(401, "нет прав")
        engine.reset_namespace(namespace)
        return {"namespace": namespace, "status": "reset"}

    @app.post("/admin/restart")
    def restart(x_admin_token: str = Header(None)):
        if x_admin_token != admin_token():
            raise HTTPException(401, "нет прав")
        if os.environ.get("ALLOW_PROCESS_RESTART") != "1":
            raise HTTPException(403, "рестарт процесса выключен")
        boot = app.state.boot_id

        def _exit():
            time.sleep(0.4)
            os._exit(0)

        threading.Thread(target=_exit, daemon=True).start()
        return {"status": "restarting", "boot_id": boot}

    @app.get("/traces", response_class=HTMLResponse)
    def traces(_=Depends(trace_admin)):
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT request_id, status, config_version, total_ms, ttft_ms, created_at FROM app.requests ORDER BY created_at DESC LIMIT 100"
            ).fetchall()
        items = "".join(
            f"<li><a href='/traces/{row['request_id']}'>{row['request_id']}</a> {row['status']} {row['config_version']} ttft={row['ttft_ms']} total={row['total_ms']}</li>"
            for row in rows
        )
        return f"<!doctype html><meta charset='utf-8'><title>Трассы</title><h1>Трассы</h1><ul>{items}</ul>"

    @app.get("/traces/{request_id}", response_class=HTMLResponse)
    def trace_page(request_id: str, _=Depends(trace_admin)):
        payload = engine.read_request(request_id)
        if not payload:
            raise HTTPException(404, "трасса не найдена")
        body = json.dumps(payload, ensure_ascii=False, indent=2)
        return f"<!doctype html><meta charset='utf-8'><title>{request_id}</title><h1>{request_id}</h1><pre>{_escape(body)}</pre>"

    return app


class ManagedStream(StreamingResponse):
    def __init__(self, content, cleanup):
        super().__init__(content, media_type="text/event-stream", headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
        self.cleanup = cleanup

    async def __call__(self, scope, receive, send):
        try:
            await super().__call__(scope, receive, send)
        finally:
            with CancelScope(shield=True):
                try:
                    await self.body_iterator.aclose()
                finally:
                    await run_in_threadpool(self.cleanup)


def _escape(text):
    return text.replace("&", "&amp;").replace("<", "&lt;")


def _llm_status(config):
    provider = config["llm"]["provider"]
    if provider == "auto":
        provider = "openai" if os.environ.get("LLM_API_KEY") else "fake"
    if provider == "fake":
        return {"status": "fake", "model": config["llm"]["model"]}
    if not os.environ.get("LLM_API_KEY"):
        return {"status": "unconfigured"}
    base = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    try:
        response = httpx.get(base + "/models", headers={"Authorization": f"Bearer {os.environ['LLM_API_KEY']}"}, timeout=4)
        model = os.environ.get("LLM_MODEL") or config["llm"]["model"]
        available = response.is_success and any(item.get("id") == model for item in response.json().get("data", []))
        return {"status": "ok" if available else "down", "code": response.status_code, "model": model,
                "backend": os.environ.get("LLM_BACKEND") or "openai-compatible",
                "revision": os.environ.get("LLM_MODEL_REVISION") or None}
    except Exception as exc:
        return {"status": "down", "detail": exc.__class__.__name__}


app = create_app()


def main():
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))


if __name__ == "__main__":
    main()

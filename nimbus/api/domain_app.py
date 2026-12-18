import hashlib
import os
import re
from contextlib import asynccontextmanager

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse

from nimbus.auth import identities, internal_token, admin_token
from nimbus.corpus import SERVICES, PRIORITIES, canon, load_state
from nimbus.storage import db

from .schemas import TicketIn

NS = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")


def _user(authorization, x_user_id, x_tenant_id, x_role):
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(401, "нет токена")
    token = authorization.split(" ", 1)[1].strip()
    if token == internal_token():
        if not x_user_id or not x_tenant_id or x_role not in {"user", "operator"}:
            raise HTTPException(401, "нет доверенного контекста")
        return {"user_id": x_user_id, "tenant_id": x_tenant_id, "role": x_role}
    found = identities().get(token)
    if not found:
        raise HTTPException(401, "неизвестный токен")
    return dict(found)


def _ns(value):
    namespace = value or "live"
    if not NS.match(namespace):
        raise HTTPException(400, "некорректное пространство")
    return namespace


def copy_state(conn, namespace, replace):
    state = load_state()
    if replace:
        conn.execute("DELETE FROM domain.tickets WHERE namespace = %s", (namespace,))
        conn.execute("DELETE FROM domain.idempotency WHERE namespace = %s", (namespace,))
        conn.execute("DELETE FROM domain.accounts WHERE namespace = %s", (namespace,))
        conn.execute("DELETE FROM domain.identities WHERE namespace = %s", (namespace,))
        conn.execute("DELETE FROM domain.service_statuses WHERE namespace = %s", (namespace,))
        conn.execute("DELETE FROM domain.fault_once WHERE namespace = %s", (namespace,))
    for account in state["accounts"]:
        conn.execute(
            """
            INSERT INTO domain.accounts
              (namespace, tenant_id, name, plan, region, storage_used_gib, storage_limit_gib)
            VALUES (%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (namespace, tenant_id) DO UPDATE SET
              name = EXCLUDED.name, plan = EXCLUDED.plan, region = EXCLUDED.region,
              storage_used_gib = EXCLUDED.storage_used_gib,
              storage_limit_gib = EXCLUDED.storage_limit_gib
            """,
            (namespace, account["tenant_id"], account["name"], account["plan"], account["region"],
             account["storage_used_gib"], account["storage_limit_gib"]),
        )
    for person in state["identities"]:
        conn.execute(
            """
            INSERT INTO domain.identities (namespace, user_id, tenant_id, role)
            VALUES (%s,%s,%s,%s)
            ON CONFLICT (namespace, user_id) DO UPDATE SET tenant_id = EXCLUDED.tenant_id, role = EXCLUDED.role
            """,
            (namespace, person["user_id"], person["tenant_id"], person["role"]),
        )
    for item in state["service_statuses"]:
        conn.execute(
            """
            INSERT INTO domain.service_statuses
              (namespace, service_id, region, status, incident_id, description)
            VALUES (%s,%s,%s,%s,%s,%s)
            ON CONFLICT (namespace, service_id, region) DO UPDATE SET
              status = EXCLUDED.status, incident_id = EXCLUDED.incident_id, description = EXCLUDED.description
            """,
            (namespace, item["service_id"], item["region"], item["status"], item["incident_id"], item["description"]),
        )
    for ticket in state["tickets"]:
        conn.execute(
            """
            INSERT INTO domain.tickets
              (namespace, ticket_id, user_id, tenant_id, service_id, subject, description, priority, status)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (namespace, ticket_id) DO NOTHING
            """,
            (namespace, ticket["ticket_id"], ticket["user_id"], ticket["tenant_id"], ticket["service_id"],
             ticket["subject"], ticket["description"], ticket["priority"], ticket["status"]),
        )
    conn.execute(
        """
        INSERT INTO domain.counters (namespace, next_id) VALUES (%s, 1000)
        ON CONFLICT (namespace) DO NOTHING
        """,
        (namespace,),
    )


def create_ticket(conn, namespace, user, payload):
    if payload["service_id"] not in SERVICES or payload["priority"] not in PRIORITIES:
        raise HTTPException(400, "некорректные поля обращения")
    body = {
        "service_id": payload["service_id"],
        "subject": payload["subject"],
        "description": payload["description"],
        "priority": payload["priority"],
    }
    body_hash = hashlib.sha256(canon(body).encode()).hexdigest()
    key = payload["idempotency_key"]
    row = conn.execute(
        """
        INSERT INTO domain.idempotency (namespace, user_id, idempotency_key, body_hash)
        VALUES (%s,%s,%s,%s)
        ON CONFLICT (namespace, user_id, idempotency_key) DO NOTHING
        RETURNING idempotency_key
        """,
        (namespace, user["user_id"], key, body_hash),
    ).fetchone()
    if row is None:
        existing = conn.execute(
            """
            SELECT body_hash, ticket_id FROM domain.idempotency
            WHERE namespace = %s AND user_id = %s AND idempotency_key = %s
            """,
            (namespace, user["user_id"], key),
        ).fetchone()
        if existing["body_hash"] != body_hash:
            raise HTTPException(409, "ключ идемпотентности уже использован с другим содержимым")
        if not existing["ticket_id"]:
            raise HTTPException(409, "создание с этим ключом ещё не завершено")
        ticket = conn.execute(
            "SELECT * FROM domain.tickets WHERE namespace = %s AND ticket_id = %s",
            (namespace, existing["ticket_id"]),
        ).fetchone()
        return ticket, False
    counter = conn.execute(
        """
        INSERT INTO domain.counters (namespace, next_id) VALUES (%s, 1000)
        ON CONFLICT (namespace) DO UPDATE SET next_id = domain.counters.next_id + 1
        RETURNING next_id
        """,
        (namespace,),
    ).fetchone()
    ticket_id = f"T{counter['next_id']}"
    conn.execute(
        """
        INSERT INTO domain.tickets
          (namespace, ticket_id, user_id, tenant_id, service_id, subject, description, priority, status)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'open')
        """,
        (namespace, ticket_id, user["user_id"], user["tenant_id"], body["service_id"], body["subject"],
         body["description"], body["priority"]),
    )
    conn.execute(
        """
        UPDATE domain.idempotency SET ticket_id = %s
        WHERE namespace = %s AND user_id = %s AND idempotency_key = %s
        """,
        (ticket_id, namespace, user["user_id"], key),
    )
    ticket = conn.execute(
        "SELECT * FROM domain.tickets WHERE namespace = %s AND ticket_id = %s",
        (namespace, ticket_id),
    ).fetchone()
    return ticket, True


def create_app():
    @asynccontextmanager
    async def lifespan(_app):
        db.wait_database()
        db.init_schema()
        with db.connect() as conn:
            copy_state(conn, "live", replace=False)
            conn.commit()
        yield

    app = FastAPI(title="NimbusDesk domain", lifespan=lifespan)

    def principal(request: Request, authorization: str = Header(None), x_user_id: str = Header(None),
                  x_tenant_id: str = Header(None), x_role: str = Header(None), x_namespace: str = Header(None)):
        return _user(authorization, x_user_id, x_tenant_id, x_role), _ns(x_namespace)

    @app.get("/health")
    def health():
        with db.connect() as conn:
            conn.execute("SELECT 1")
        return {"status": "ok"}

    @app.post("/namespaces/{namespace}/reset")
    def reset(namespace: str, x_admin_token: str = Header(None)):
        if x_admin_token != admin_token():
            raise HTTPException(401, "нет прав")
        namespace = _ns(namespace)
        with db.connect() as conn:
            copy_state(conn, namespace, replace=True)
            conn.commit()
        return {"namespace": namespace, "status": "reset"}

    @app.post("/namespaces/{namespace}/seed")
    def seed(namespace: str, x_admin_token: str = Header(None)):
        if x_admin_token != admin_token():
            raise HTTPException(401, "нет прав")
        namespace = _ns(namespace)
        with db.connect() as conn:
            copy_state(conn, namespace, replace=False)
            conn.commit()
        return {"namespace": namespace, "status": "seeded"}

    @app.get("/account")
    def account(request: Request, authorization: str = Header(None), x_user_id: str = Header(None),
               x_tenant_id: str = Header(None), x_role: str = Header(None), x_namespace: str = Header(None),
               x_fault: str = Header(None)):
        if x_fault == "status_500":
            raise HTTPException(500, "временная ошибка предметного сервиса")
        user, namespace = _user(authorization, x_user_id, x_tenant_id, x_role), _ns(x_namespace)
        with db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM domain.accounts WHERE namespace = %s AND tenant_id = %s",
                (namespace, user["tenant_id"]),
            ).fetchone()
        if not row:
            raise HTTPException(404, "организация не найдена")
        return {key: row[key] for key in ("tenant_id", "name", "plan", "region", "storage_used_gib", "storage_limit_gib")}

    @app.get("/services/{service_id}")
    def service(service_id: str, authorization: str = Header(None), x_user_id: str = Header(None),
               x_tenant_id: str = Header(None), x_role: str = Header(None), x_namespace: str = Header(None)):
        user, namespace = _user(authorization, x_user_id, x_tenant_id, x_role), _ns(x_namespace)
        if service_id not in SERVICES:
            raise HTTPException(400, "неизвестный service_id")
        with db.connect() as conn:
            account_row = conn.execute(
                "SELECT region FROM domain.accounts WHERE namespace = %s AND tenant_id = %s",
                (namespace, user["tenant_id"]),
            ).fetchone()
            if not account_row:
                raise HTTPException(404, "организация не найдена")
            row = conn.execute(
                """
                SELECT service_id, region, status, incident_id, description
                FROM domain.service_statuses
                WHERE namespace = %s AND service_id = %s AND region = %s
                """,
                (namespace, service_id, account_row["region"]),
            ).fetchone()
        if not row:
            raise HTTPException(404, "статус не найден")
        return dict(row)

    @app.get("/tickets/{ticket_id}")
    def ticket(ticket_id: str, authorization: str = Header(None), x_user_id: str = Header(None),
              x_tenant_id: str = Header(None), x_role: str = Header(None), x_namespace: str = Header(None)):
        user, namespace = _user(authorization, x_user_id, x_tenant_id, x_role), _ns(x_namespace)
        with db.connect() as conn:
            row = conn.execute(
                "SELECT * FROM domain.tickets WHERE namespace = %s AND ticket_id = %s",
                (namespace, ticket_id),
            ).fetchone()
        if not row or not _can_read(user, row):
            return JSONResponse(status_code=403, content={"error": "access_denied", "message": "Обращение недоступно"})
        return {key: row[key] for key in ("ticket_id", "user_id", "tenant_id", "service_id", "subject", "description", "priority", "status")}

    @app.post("/tickets")
    def tickets(payload: TicketIn, authorization: str = Header(None), x_user_id: str = Header(None),
               x_tenant_id: str = Header(None), x_role: str = Header(None), x_namespace: str = Header(None),
               x_fault: str = Header(None)):
        user, namespace = _user(authorization, x_user_id, x_tenant_id, x_role), _ns(x_namespace)
        if x_fault == "status_500_before_write":
            raise HTTPException(500, "запись не выполнена")
        with db.connect() as conn:
            ticket_row, _created = create_ticket(conn, namespace, user, payload.model_dump())
            conn.commit()
        body = {key: ticket_row[key] for key in ("ticket_id", "user_id", "tenant_id", "service_id", "subject", "description", "priority", "status")}
        if x_fault == "lost_write_response_once":
            with db.connect() as conn:
                inserted = conn.execute(
                    """
                    INSERT INTO domain.fault_once (namespace, fault_key) VALUES (%s, %s)
                    ON CONFLICT DO NOTHING RETURNING fault_key
                    """,
                    (namespace, f"lost:{user['user_id']}:{payload.idempotency_key}"),
                ).fetchone()
                conn.commit()
            if inserted:
                async def _drop():
                    yield b""
                    raise ConnectionResetError("ответ потерян после записи")
                return StreamingResponse(_drop(), media_type="application/json")
        return body

    @app.get("/admin/tickets")
    def admin_tickets(namespace: str, x_admin_token: str = Header(None)):
        if x_admin_token != admin_token():
            raise HTTPException(401, "нет прав")
        namespace = _ns(namespace)
        with db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM domain.tickets WHERE namespace = %s ORDER BY ticket_id",
                (namespace,),
            ).fetchall()
        return {"tickets": [dict(row) for row in rows]}

    return app


def _can_read(user, ticket):
    if ticket["tenant_id"] != user["tenant_id"]:
        return False
    if user["role"] == "operator":
        return True
    return ticket["user_id"] == user["user_id"]


app = create_app()


def main():
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))


if __name__ == "__main__":
    main()

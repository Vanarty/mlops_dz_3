import json
import os

import anyio
import httpx

from nimbus.auth import internal_token


class DomainError(Exception):
    def __init__(self, status, message, lost=False):
        super().__init__(message)
        self.status = status
        self.message = message
        self.lost = lost


class DomainClient:
    def __init__(self, base_url=None, app=None):
        self.token = internal_token()
        self.app = app
        if app is None:
            self.http = httpx.Client(base_url=base_url or os.environ.get("DOMAIN_URL", "http://domain:8080"), timeout=15)
        else:
            self.http = None

    def request(self, method, path, user, namespace, fault=None, json_body=None, timeout=15):
        headers = {
            "Authorization": f"Bearer {self.token}",
            "X-User-Id": user["user_id"],
            "X-Tenant-Id": user["tenant_id"],
            "X-Role": user["role"],
            "X-Namespace": namespace,
        }
        if fault:
            headers["X-Fault"] = fault
        try:
            if self.app is not None:
                response = anyio.run(self._asgi, method, path, headers, json_body)
            else:
                response = self.http.request(method, path, headers=headers, json=json_body, timeout=min(timeout, 15))
        except (httpx.HTTPError, ConnectionResetError, BaseExceptionGroup) as exc:
            raise DomainError(0, "соединение с предметным сервисом потеряно", lost=True) from exc
        if response.status_code >= 400:
            try:
                payload = response.json()
            except json.JSONDecodeError:
                payload = {"message": response.text[:300]}
            raise DomainError(response.status_code, payload.get("message") or payload.get("detail") or "ошибка предметного сервиса")
        try:
            return response.json()
        except json.JSONDecodeError as exc:
            raise DomainError(0, "пустой ответ предметного сервиса", lost=True) from exc

    async def _asgi(self, method, path, headers, json_body):
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://domain", timeout=15) as client:
            return await client.request(method, path, headers=headers, json=json_body)

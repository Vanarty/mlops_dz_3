#!/usr/bin/env python3
"""Проверка живости. Ключ модели не обязателен: LLM печатается отдельной строкой."""
import json
import os
import sys
import urllib.request


def get(url):
    with urllib.request.urlopen(url, timeout=5) as response:
        return json.loads(response.read().decode())


def main():
    agent = os.environ.get("AGENT_URL", "http://127.0.0.1:8000")
    domain = os.environ.get("DOMAIN_URL", "http://127.0.0.1:8081")
    failed = False
    try:
        payload = get(agent + "/health")
    except Exception as exc:
        print(f"app: down ({exc})")
        return 1
    print(f"app: {payload.get('app')}")
    print(f"postgres: {payload.get('postgres')}")
    print(f"domain: {payload.get('domain')}")
    print(f"config: {payload.get('config_version')}")
    llm = payload.get("llm") or {}
    print(f"llm: {llm.get('status')}")
    try:
        remote = get(domain + "/health")
        print(f"domain_http: {remote.get('status')}")
    except Exception as exc:
        print(f"domain_http: down ({exc})")
        failed = True
    if payload.get("app") != "ok" or payload.get("postgres") != "ok" or payload.get("domain") != "ok":
        failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

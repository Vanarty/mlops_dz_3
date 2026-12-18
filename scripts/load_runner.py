#!/usr/bin/env python3
import argparse
import json
import time
import urllib.error
import urllib.request
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

from eval_runner import AGENT, ROOT, auth_headers, ready, request, reset
from nimbus.config import load_config


def elapsed(started):
    return int((time.perf_counter() - started) * 1000)


def post(item, session, namespace):
    req = urllib.request.Request(
        AGENT + "/v1/chat",
        data=json.dumps({"session": session, "text": item["text"]}).encode(),
        headers=auth_headers(item["user"], namespace),
    )
    row = {"user": item["user"], "question": item["text"], "session": session,
           "request_id": None, "ttft_ms": None, "server_ttft_ms": None, "status": "incomplete"}
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=70) as response:
            row["http"] = response.status
            event = None
            for raw in response:
                if raw.startswith(b"event:"):
                    event = raw.partition(b":")[2].strip().decode()
                if not raw.startswith(b"data:"):
                    continue
                payload = json.loads(raw.partition(b":")[2])
                if event == "request.started":
                    row["request_id"] = payload["request_id"]
                if event == "message.delta" and payload.get("text", "").strip() and row["ttft_ms"] is None:
                    row["ttft_ms"] = elapsed(started)
                if event == "request.completed":
                    row["status"] = payload["status"]
                    row["server_ttft_ms"] = payload.get("ttft_ms")
    except urllib.error.HTTPError as error:
        row.update(status=f"http_{error.code}", http=error.code, retry_after=error.headers.get("Retry-After"))
    except (urllib.error.URLError, TimeoutError, ConnectionError):
        row.update(status="unreachable", http=0)
    row["total_ms"] = elapsed(started)
    row["ok"] = row["status"] == "completed" and row["ttft_ms"] is not None
    return row


def add_usage(rows, namespace, config, require_llm):
    for row in rows:
        if not row["request_id"]:
            continue
        code, raw = request("GET", f"{AGENT}/v1/requests/{row['request_id']}", headers=auth_headers(row["user"], namespace))
        if code != 200:
            raise RuntimeError(f"request trace returned HTTP {code}")
        trace = json.loads(raw)
        metadata = trace["request"]
        if metadata["config_version"] != config or (require_llm and metadata["provider"] == "FakeLLM"):
            raise RuntimeError(f"unexpected provider or config for {row['request_id']}")
        row.update({name: metadata[name] for name in ("config_version", "model", "provider", "llm_calls",
                                                      "input_tokens", "output_tokens", "cost_usd")})
        row["retried_calls"] = sum(
            span["name"] == "llm" and span["attributes"].get("attempt", 1) > 1 for span in trace["spans"]
        )


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--concurrency", type=int, required=True, choices=(1, 4, 8))
    parser.add_argument("--out", required=True)
    parser.add_argument("--require-llm", action="store_true")
    args = parser.parse_args()
    config = load_config(args.config)
    health = ready(config["config_version"], args.require_llm)
    mix = json.loads((ROOT / "data" / "load_mix.json").read_text(encoding="utf-8"))
    namespace = f"load-c{args.concurrency}-{uuid.uuid4().hex[:8]}"
    reset(namespace)
    warmup = [post(item, f"warm{i}", namespace) for i, item in enumerate(mix[:5])]
    jobs = [mix[i % len(mix)] for i in range(30)]
    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        rows = list(pool.map(lambda job: post(job[1], f"s{job[0]}", namespace), enumerate(jobs)))
    duration = time.perf_counter() - started
    add_usage(rows, namespace, config["config_version"], args.require_llm)
    totals = [row["total_ms"] for row in rows]
    ttfts = [row["ttft_ms"] for row in rows if row["ttft_ms"] is not None]
    successes = sum(row["ok"] for row in rows)
    costs = [row["cost_usd"] for row in rows if row.get("cost_usd") is not None]
    summary = {
        "config_version": config["config_version"], "llm": health["llm"], "index_version": health["index_version"],
        "concurrency": args.concurrency, "finished_at": datetime.now(timezone.utc).isoformat(),
        "namespace": namespace, "mix": "data/load_mix.json", "warmup": len(warmup), "requests": len(rows),
        "successes": successes, "errors": len(rows) - successes,
        "success_rate": successes / len(rows), "statuses": dict(Counter(row["status"] for row in rows)),
        "p50_ttft_ms": percentile(ttfts, 0.50), "p95_ttft_ms": percentile(ttfts, 0.95),
        "p50_total_ms": percentile(totals, 0.50), "p95_total_ms": percentile(totals, 0.95),
        "ttft_samples": len(ttfts), "throughput_rps": round(len(rows) / duration, 3), "elapsed_s": round(duration, 3),
        "input_tokens": sum(row.get("input_tokens", 0) for row in rows), "output_tokens": sum(row.get("output_tokens", 0) for row in rows),
        "llm_calls": sum(row.get("llm_calls", 0) for row in rows), "llm_retries": sum(row.get("retried_calls", 0) for row in rows),
        "cost_usd": round(sum(costs), 8) if costs else None,
        "note": "p95 по 30 запросам чувствителен к отдельным длинным ответам.",
        "warmup_rows": warmup, "rows": rows,
    }
    out = ROOT / args.out
    out.mkdir(parents=True, exist_ok=True)
    (out / f"c{args.concurrency}.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({key: value for key, value in summary.items() if not key.endswith("rows")}, ensure_ascii=False))


if __name__ == "__main__":
    main()

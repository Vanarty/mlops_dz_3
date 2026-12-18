import json
from pathlib import Path

from nimbus import ROOT

SERVICES = {"upload", "auth", "search"}
PRIORITIES = {"P1", "P2", "P3"}


def load_jsonl(path):
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def load_knowledge(path=None):
    return load_jsonl(path or ROOT / "data" / "knowledge.jsonl")


def load_state():
    return json.loads((ROOT / "data" / "service_state.json").read_text(encoding="utf-8"))


def canon(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

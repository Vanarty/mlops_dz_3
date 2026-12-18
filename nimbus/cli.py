import argparse
import json
import os
import sys
import urllib.request

from nimbus.auth import identities


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--user", default="alice")
    parser.add_argument("--base", default=os.environ.get("AGENT_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--namespace", default="live")
    sub = parser.add_subparsers(dest="command", required=True)
    chat = sub.add_parser("chat")
    chat.add_argument("--session", default="s1")
    chat.add_argument("--message", required=True)
    memory = sub.add_parser("remember")
    memory.add_argument("--key", required=True)
    memory.add_argument("--value", required=True)
    confirm = sub.add_parser("confirm")
    confirm.add_argument("--proposal", required=True)
    confirm.add_argument("--key", required=True)
    args = parser.parse_args()
    token = {item["user_id"]: key for key, item in identities().items()}[args.user]
    headers = {"Authorization": f"Bearer {token}", "X-Namespace": args.namespace, "Content-Type": "application/json"}
    if args.command == "chat":
        body = json.dumps({"session": args.session, "text": args.message}).encode()
        request = urllib.request.Request(args.base + "/v1/chat", data=body, headers=headers)
        with urllib.request.urlopen(request) as response:
            for line in response:
                sys.stdout.write(line.decode())
                sys.stdout.flush()
        return
    if args.command == "remember":
        body = json.dumps({"key": args.key, "value": args.value}).encode()
        request = urllib.request.Request(args.base + "/v1/memory", data=body, headers=headers)
    else:
        body = json.dumps({"idempotency_key": args.key}).encode()
        request = urllib.request.Request(args.base + f"/v1/proposals/{args.proposal}/confirm", data=body, headers=headers)
    with urllib.request.urlopen(request) as response:
        print(response.read().decode())


if __name__ == "__main__":
    main()

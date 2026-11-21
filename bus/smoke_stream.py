"""Call an expert through the Gateway with SendStreamingMessage and print each SSE frame.

    python bus/smoke_stream.py demo-expert "你好"

Exit 0 only if at least one working update and a completed status arrived.
"""
from __future__ import annotations

import json
import sys
import time
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent


def token(caller: dict) -> str:
    r = httpx.post(caller["token_url"], data={"grant_type": "client_credentials", "client_id": caller["client_id"],
                                              "client_secret": caller["client_secret"]}, timeout=10, trust_env=False)
    r.raise_for_status()
    return r.json()["access_token"]


def main() -> int:
    agent, text = sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "你好"
    caller = json.loads((ROOT / ".local/bus/caller.json").read_text(encoding="utf-8"))
    body = {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "SendStreamingMessage",
            "params": {"message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [{"text": text}]}}}
    headers = {"Authorization": "Bearer " + token(caller), "X-User-ID": caller["subject"],
               "Accept": "text/event-stream", "Content-Type": "application/json"}
    url = f"{caller['gateway_url']}/a2a/agents/{agent}"
    started = time.monotonic()
    working = completed = 0
    with httpx.stream("POST", url, json=body, headers=headers, timeout=httpx.Timeout(60, read=120),
                      trust_env=False) as resp:
        print("HTTP", resp.status_code, resp.headers.get("content-type"))
        if resp.status_code != 200:
            print(resp.read().decode()[:800])
            return 1
        for line in resp.iter_lines():
            if not line.startswith("data:"):
                if line:
                    print("  ", line)
                continue
            frame = json.loads(line[5:].strip())
            dt = time.monotonic() - started
            result = frame.get("result", frame)
            update = result.get("statusUpdate") or {}
            state = (update.get("status") or {}).get("state") or (result.get("task") or {}).get("status", {}).get("state")
            parts = ((update.get("status") or {}).get("message") or {}).get("parts", [])
            event = next((p.get("data") for p in parts if isinstance(p.get("data"), dict)), None)
            if state == "TASK_STATE_WORKING" and event:
                working += 1
            if state == "TASK_STATE_COMPLETED":
                completed += 1
            kind = "artifact" if "artifactUpdate" in result else (state or next(iter(result), "?"))
            print(f"{dt:6.2f}s {kind} {json.dumps(event, ensure_ascii=False) if event else ''}".rstrip())
            if "error" in frame:
                print("  error:", frame["error"])
    print(json.dumps({"working_events": working, "completed": completed}))
    return 0 if working and completed else 1


if __name__ == "__main__":
    sys.exit(main())

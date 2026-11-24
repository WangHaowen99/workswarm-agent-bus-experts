"""Same expert, different callers: run the identity matrix against the live bus.

Needs: busctl users (after customer-data is registered) and a customer-data
instance. Prints one line per case and exits non-zero if any case is wrong.

    .venv/bin/python bus/smoke_identity.py [--expert-url http://127.0.0.1:19140]
"""
from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
from busctl import user_token  # noqa: E402

AGENT = "customer-data"
QUESTION = "列出贷款逾期的客户"


def body() -> dict:
    return {"jsonrpc": "2.0", "id": str(uuid.uuid4()), "method": "SendStreamingMessage",
            "params": {"message": {"messageId": str(uuid.uuid4()), "role": "ROLE_USER", "parts": [{"text": QUESTION}]}}}


def outcome(raw: str) -> str:
    """'rows=N' for an answer, else the error / rejection code."""
    for line in raw.splitlines():
        if not line.startswith("data:"):
            continue
        frame = json.loads(line[5:].strip())
        if "error" in frame:
            return (frame["error"].get("data") or {}).get("code") or frame["error"].get("message", "error")
        result = frame.get("result", {})
        status = (result.get("statusUpdate") or {}).get("status") or (result.get("task") or {}).get("status") or {}
        if status.get("state") == "TASK_STATE_REJECTED":
            text = "".join(p.get("text", "") for p in status.get("message", {}).get("parts", []))
            return text.split(":", 1)[0]
        for part in (result.get("artifactUpdate") or {}).get("artifact", {}).get("parts", []):
            data = part.get("data")
            if isinstance(data, dict) and data.get("type") == "result":
                return f"rows={int(data['rows'])}"
    if raw.lstrip().startswith("{"):
        err = json.loads(raw).get("error", {})
        return (err.get("data") or {}).get("code") or err.get("message", raw[:80])
    return "no answer"


def post(client: httpx.Client, url: str, headers: dict[str, str]) -> str:
    with client.stream("POST", url, json=body(), headers={**headers, "Accept": "text/event-stream",
                                                          "Content-Type": "application/json"}) as r:
        return outcome(r.read().decode())


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--expert-url", default="http://127.0.0.1:19140", help="a customer-data instance, for bypass cases")
    args = p.parse_args()
    caller = json.loads((ROOT / ".local/bus/caller.json").read_text(encoding="utf-8"))
    users = json.loads((ROOT / ".local/bus/users.json").read_text(encoding="utf-8"))
    c = httpx.Client(trust_env=False, timeout=httpx.Timeout(30, read=60))
    svc = c.post(caller["token_url"], data={"grant_type": "client_credentials", "client_id": caller["client_id"],
                                            "client_secret": caller["client_secret"]}).json()["access_token"]
    tok = {u: user_token(u) for u in ("wangmin", "liqiang", "intern")}
    uid = {u: users[u]["id"] for u in tok}
    gw = f"{caller['gateway_url']}/a2a/agents/{AGENT}"
    direct = args.expert_url.rstrip("/") + "/a2a/jsonrpc/"

    def via_gateway(token: str, user: str) -> str:
        return post(c, gw, {"Authorization": "Bearer " + token, "X-User-ID": user})

    def bypass(user: str, token: str | None) -> str:
        h = {"x-user-id": user, "A2A-Version": "1.0"}
        if token:
            h["x-origin-authorization"] = "Bearer " + token
        return post(c, direct, h)

    cases = [
        ("经网关：王敏用本人令牌", lambda: via_gateway(tok["wangmin"], uid["wangmin"]), "rows=3"),
        ("经网关：李强用本人令牌", lambda: via_gateway(tok["liqiang"], uid["liqiang"]), "rows=12"),
        ("经网关：实习生用本人令牌", lambda: via_gateway(tok["intern"], uid["intern"]), "CALLER_NOT_AUTHORIZED"),
        ("经网关：服务账号冒充王敏", lambda: via_gateway(svc, uid["wangmin"]), "AUTH_INVALID"),
        ("经网关：服务账号以自己身份", lambda: via_gateway(svc, caller["subject"]), "CALLER_NOT_AUTHORIZED"),
        ("绕过网关：只写王敏的用户 ID", lambda: bypass(uid["wangmin"], None), "IDENTITY_MISSING"),
        ("绕过网关：实习生的真令牌", lambda: bypass(uid["intern"], tok["intern"]), "NOT_ADMITTED"),
        ("绕过网关：王敏的令牌冒充李强", lambda: bypass(uid["liqiang"], tok["wangmin"]), "AUTH_INVALID"),
    ]
    bad = 0
    for label, run, want in cases:
        got = run()
        ok = got == want
        bad += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {label:<18} {got}" + ("" if ok else f"（应为 {want}）"))
    print(f"{len(cases) - bad}/{len(cases)} passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

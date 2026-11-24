"""Provision and inspect the expert-bus Agent Bus (Keycloak realm, RDC, Gateway).

Secrets live in .local/bus (git-ignored). Model credentials are
never read here. Local URLs bypass HTTP proxies on purpose: a system proxy would
otherwise intercept 127.0.0.1 traffic.

    python bus/busctl.py init        # secrets + compose env file
    python bus/busctl.py identity    # realm, roles, clients (Keycloak must be up)
    python bus/busctl.py configure   # rdc.properties / gateway.properties
    python bus/busctl.py grant AGENT_ID...   # let the caller invoke these agents
    python bus/busctl.py clients     # expert.json / caller.json for other components
    python bus/busctl.py users       # demo login users, their roles and what each role may call
    python bus/busctl.py token USER  # print a fresh login token of a demo user (a secret)
    python bus/busctl.py login USER  # log this WorkSwarm in as USER (.local/bus/login.json)
    python bus/busctl.py audit [--user USER] [--plan PLAN_ID] [--limit N]   # who called which expert, read-only
    python bus/busctl.py status
"""
from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import sys
import unicodedata
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
LOCAL = ROOT / ".local" / "bus"
REALM = "expert-bus"
TENANT = "expert-bus"
AUDIENCE = "expert-bus"
CALLER, ADMIN, INTROSPECT = "expert-bus-caller", "expert-bus-admin", "expert-bus-introspect"
EXECUTOR_ROLE = "expert-bus-executor"
LOGIN = "expert-bus-login"  # public client the demo users log in with (password grant: demo only)
DEMO_USERS = Path(__file__).resolve().parent / "demo_users.json"


def session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False  # never route loopback calls through a proxy
    return s


def load(name: str) -> dict:
    path = LOCAL / name
    if not path.exists():
        raise SystemExit(f"{path} missing; run the earlier busctl steps first")
    return json.loads(path.read_text(encoding="utf-8"))


def save(name: str, value: dict) -> None:
    LOCAL.mkdir(parents=True, exist_ok=True)
    path = LOCAL / name
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")
    path.chmod(0o600)


def endpoints(sec: dict) -> dict:
    kc = f"http://127.0.0.1:{sec['ports']['keycloak']}"
    return {
        "keycloak": kc,
        "issuer": f"{kc}/realms/{REALM}",
        "token_url": f"{kc}/realms/{REALM}/protocol/openid-connect/token",
        "rdc": f"http://127.0.0.1:{sec['ports']['rdc']}",
        "gateway": f"http://127.0.0.1:{sec['ports']['gateway']}",
    }


def cmd_init(args: argparse.Namespace) -> None:
    path = LOCAL / "secrets.json"
    sec = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    sec.setdefault("rdc_db_password", secrets.token_urlsafe(24))
    sec.setdefault("kc_admin_password", secrets.token_urlsafe(24))
    sec.setdefault("registry_token", secrets.token_urlsafe(32))
    sec.setdefault("route_handle_secret", secrets.token_urlsafe(40))
    sec.setdefault("ports", {"keycloak": 18180, "rdc": 18092, "gateway": 18080})
    save("secrets.json", sec)
    env = (f"RDC_DB_PASSWORD={sec['rdc_db_password']}\nKC_ADMIN_PASSWORD={sec['kc_admin_password']}\n"
           f"KC_PORT={sec['ports']['keycloak']}\nRDC_PORT={sec['ports']['rdc']}\nGATEWAY_PORT={sec['ports']['gateway']}\n"
           f"EXPERT_BUS_JARS={args.jars}\n")
    (LOCAL / "compose.env").write_text(env, encoding="utf-8")
    (LOCAL / "compose.env").chmod(0o600)
    print(json.dumps({"secrets": str(path), "compose_env": str(LOCAL / "compose.env")}))


def cmd_identity(_: argparse.Namespace) -> None:
    sec = load("secrets.json")
    ep = endpoints(sec)
    s = session()
    token = s.post(ep["keycloak"] + "/realms/master/protocol/openid-connect/token", timeout=15,
                   data={"client_id": "admin-cli", "grant_type": "password",
                         "username": "expert-bus-admin", "password": sec["kc_admin_password"]})
    token.raise_for_status()
    s.headers["Authorization"] = "Bearer " + token.json()["access_token"]
    base = ep["keycloak"] + "/admin/realms"

    def call(method: str, path: str, body: object | None = None, ok: tuple = (200, 201, 204)):
        r = s.request(method, base + path, json=body, timeout=15)
        if r.status_code not in ok:
            raise RuntimeError(f"keycloak {method} {path}: HTTP {r.status_code} {r.text[:300]}")
        return r.json() if r.content else None

    realm = "/" + REALM
    if s.get(base + realm, timeout=10).status_code == 404:
        call("POST", "", {"realm": REALM, "enabled": True, "accessTokenLifespan": 3600, "sslRequired": "none"})
    for role in ("authz-admin", "authz-checker"):
        if s.get(base + realm + "/roles/" + role, timeout=10).status_code == 404:
            call("POST", realm + "/roles", {"name": role})
    clients = {}
    for client_id, role in ((CALLER, "authz-checker"), (ADMIN, "authz-admin"), (INTROSPECT, None)):
        found = call("GET", realm + "/clients?clientId=" + client_id)
        if not found:
            call("POST", realm + "/clients", {
                "clientId": client_id, "enabled": True, "publicClient": False, "serviceAccountsEnabled": True,
                "standardFlowEnabled": False, "fullScopeAllowed": False, "protocol": "openid-connect",
                "secret": secrets.token_urlsafe(32)})
            found = call("GET", realm + "/clients?clientId=" + client_id)
        uid = found[0]["id"]
        mappers = call("GET", realm + "/clients/" + uid + "/protocol-mappers/models")
        # Separate mappers: Keycloak keeps only one audience per mapper.
        for name, cfg in (("bus-audience", {"included.custom.audience": AUDIENCE}),
                          ("introspect-audience", {"included.client.audience": INTROSPECT})):
            if not any(m["name"] == name for m in mappers):
                call("POST", realm + "/clients/" + uid + "/protocol-mappers/models", {
                    "name": name, "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
                    "config": {**cfg, "access.token.claim": "true", "id.token.claim": "false",
                               "introspection.token.claim": "true"}})
        secret = call("GET", realm + "/clients/" + uid + "/client-secret")["value"]
        account = call("GET", realm + "/clients/" + uid + "/service-account-user")
        if role:
            definition = call("GET", realm + "/roles/" + role)
            call("POST", realm + "/users/" + account["id"] + "/role-mappings/realm", [definition])
            call("POST", realm + "/clients/" + uid + "/scope-mappings/realm", [definition])
        clients[client_id] = {"client_id": client_id, "client_secret": secret, "subject": account["id"]}
    save("identity.json", {"issuer": ep["issuer"], "token_url": ep["token_url"], "audience": AUDIENCE,
                           "tenant": TENANT, "clients": clients})
    # Prove the caller token is introspectable with the expected audience.
    tok = s.post(ep["token_url"], timeout=15, data={"grant_type": "client_credentials", "client_id": CALLER,
                                                    "client_secret": clients[CALLER]["client_secret"]})
    tok.raise_for_status()
    info = s.post(ep["issuer"] + "/protocol/openid-connect/token/introspect", timeout=15, data={
        "client_id": INTROSPECT, "client_secret": clients[INTROSPECT]["client_secret"],
        "token": tok.json()["access_token"]}).json()
    aud = info.get("aud", [])
    aud = [aud] if isinstance(aud, str) else aud
    assert info.get("active") and info.get("client_id") == CALLER and AUDIENCE in aud, info
    print(json.dumps({"realm": REALM, "caller_subject": clients[CALLER]["subject"], "introspection": "ok"}))


def props(values: dict) -> str:
    def esc(v: object) -> str:
        return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
    return "".join(f"{k}={esc(v)}\n" for k, v in values.items())


def cmd_configure(_: argparse.Namespace) -> None:
    sec, ident = load("secrets.json"), load("identity.json")
    rdc = {
        "server.address": "0.0.0.0", "server.port": 8092,
        "spring.datasource.url": "jdbc:postgresql://postgres:5432/agent_rdc?ApplicationName=expert-bus-rdc&tcpKeepAlive=true",
        "spring.datasource.username": "agent_rdc", "spring.datasource.password": sec["rdc_db_password"],
        "spring.datasource.hikari.maximum-pool-size": 8,
        "rdc.deployment-discovery.enabled": "false",
        "openjiuwen.registry.route-handle-secret": sec["route_handle_secret"],
        "openjiuwen.registry.auth.token": sec["registry_token"],
        "openjiuwen.authorization.enabled": "true", "openjiuwen.authorization.tenant-id": TENANT,
        "openjiuwen.authorization.identity.keycloak.issuer": ident["issuer"],
        "openjiuwen.authorization.identity.keycloak.introspection-endpoint":
            f"http://keycloak:8080/realms/{REALM}/protocol/openid-connect/token/introspect",
        "openjiuwen.authorization.identity.keycloak.audience": AUDIENCE,
        "openjiuwen.authorization.identity.keycloak.client-id": INTROSPECT,
        "openjiuwen.authorization.identity.keycloak.client-secret": ident["clients"][INTROSPECT]["client_secret"],
        "logging.level.root": "WARN",
    }
    gateway = {
        "server.address": "0.0.0.0", "server.port": 8080, "gateway.path-mode": "direct",
        "gateway.rdc.v2-base-url": "http://rdc:8092", "gateway.rdc.token": sec["registry_token"],
        "gateway.rdc.tenant-id": TENANT, "gateway.authorization.enabled": "true", "logging.level.root": "WARN",
    }
    for name, values in (("rdc.properties", rdc), ("gateway.properties", gateway)):
        (LOCAL / name).write_text(props(values), encoding="utf-8")
        (LOCAL / name).chmod(0o644)  # read by the container user
    print(json.dumps({"configured": ["rdc.properties", "gateway.properties"]}))


def admin_session(sec: dict, ident: dict) -> tuple[requests.Session, str]:
    s = session()
    a = ident["clients"][ADMIN]
    tok = s.post(ident["token_url"], timeout=10, data={"grant_type": "client_credentials",
                                                       "client_id": a["client_id"], "client_secret": a["client_secret"]})
    tok.raise_for_status()
    s.headers.update({"Authorization": "Bearer " + tok.json()["access_token"], "X-Tenant-ID": TENANT})
    return s, endpoints(sec)["rdc"] + "/v2/authorization/admin"


def rdc_admin(sec: dict, ident: dict):
    """A caller for RDC's authorization admin API: call(method, path, body=None, allowed=())."""
    s, base = admin_session(sec, ident)

    def call(method: str, path: str, body: object = None, allowed: tuple = ()):
        r = s.request(method, base + path, json=body, timeout=15, headers={"Idempotency-Key": str(uuid.uuid4())})
        if r.status_code in allowed:
            return None
        if not r.ok:
            raise RuntimeError(f"rdc admin {method} {path}: HTTP {r.status_code} {r.text[:400]}")
        return r.json() if r.content else None
    return call


def cmd_grant(args: argparse.Namespace) -> None:
    sec, ident = load("secrets.json"), load("identity.json")
    call = rdc_admin(sec, ident)

    subject = ident["clients"][CALLER]["subject"]
    call("POST", "/users:sync", {"mode": "INCREMENTAL", "iamDomain": ident["issuer"], "removedUserIds": [],
                                 "users": [{"userId": subject, "displayName": "expert-bus caller", "status": "ACTIVE"}]})
    if call("GET", "/roles/" + EXECUTOR_ROLE, allowed=(404,)) is None:
        call("POST", "/roles", {"roleId": EXECUTOR_ROLE, "name": "expert-bus expert access", "enabled": True,
                                "remark": "expert-bus demo"})
    current = call("GET", "/users/" + subject + "/roles")
    if not any(e.get("roleId") == EXECUTOR_ROLE for e in current.get("entries", [])):
        call("PUT", "/users/" + subject + "/roles", {"entries": current.get("entries", []) + [{"roleId": EXECUTOR_ROLE}],
                                                    "expectedRevision": current["revision"]})
    agents = call("GET", "/roles/" + EXECUTOR_ROLE + "/agents")
    have = {e["agentId"] for e in agents.get("entries", [])}
    want = have | set(args.agents)
    if want != have:
        call("PUT", "/roles/" + EXECUTOR_ROLE + "/agents", {"entries": [{"agentId": a} for a in sorted(want)],
                                                            "expectedRevision": agents["revision"]})
    print(json.dumps({"granted": sorted(want)}))


def cmd_clients(args: argparse.Namespace) -> None:
    """Write the two client configs other components read.

    expert.json  - for experts and node agents: register + heartbeat in RDC.
    caller.json  - for the WorkSwarm member provider, service and recruiter:
                   discover in RDC, call through the Gateway.
    --host rewrites 127.0.0.1 (e.g. for a machine that reaches the bus via a tunnel).
    """
    sec, ident = load("secrets.json"), load("identity.json")
    ep = endpoints(sec)
    host = args.host

    def at(url: str) -> str:
        return url.replace("127.0.0.1", host) if host else url

    expert = {"rdc_url": at(ep["rdc"]), "registry_token": sec["registry_token"], "tenant": TENANT}
    c = ident["clients"][CALLER]
    caller = {**expert, "gateway_url": at(ep["gateway"]), "token_url": at(ident["token_url"]),
              "client_id": c["client_id"], "client_secret": c["client_secret"], "subject": c["subject"]}
    save("expert.json", expert)
    save("caller.json", caller)
    print(json.dumps({"written": ["expert.json", "caller.json"]}))


def kc_admin(sec: dict):
    """A caller for Keycloak's admin API on the expert-bus realm: call(method, path, body=None, ok=...)."""
    ep = endpoints(sec)
    s = session()
    token = s.post(ep["keycloak"] + "/realms/master/protocol/openid-connect/token", timeout=15,
                   data={"client_id": "admin-cli", "grant_type": "password",
                         "username": "expert-bus-admin", "password": sec["kc_admin_password"]})
    token.raise_for_status()
    s.headers["Authorization"] = "Bearer " + token.json()["access_token"]
    base = f"{ep['keycloak']}/admin/realms/{REALM}"

    def call(method: str, path: str, body: object | None = None, ok: tuple = (200, 201, 204), **params):
        r = s.request(method, base + path, json=body, params=params or None, timeout=15)
        if r.status_code not in ok:
            raise RuntimeError(f"keycloak {method} {path}: HTTP {r.status_code} {r.text[:300]}")
        return r.json() if r.content else None
    return call


def cmd_users(_: argparse.Namespace) -> None:
    """Make bus/demo_users.json true: login users in Keycloak, the same users and roles in RDC,
    and exactly the listed agents for each listed role. Passwords stay in .local/bus/users.json."""
    sec, ident = load("secrets.json"), load("identity.json")
    spec = json.loads(DEMO_USERS.read_text(encoding="utf-8"))
    path = LOCAL / "users.json"
    stored = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    kc = kc_admin(sec)
    found = kc("GET", "/clients", clientId=LOGIN)
    if not found:
        kc("POST", "/clients", {"clientId": LOGIN, "enabled": True, "publicClient": True, "protocol": "openid-connect",
                                "directAccessGrantsEnabled": True, "standardFlowEnabled": False,
                                "fullScopeAllowed": False})
        found = kc("GET", "/clients", clientId=LOGIN)
    uid = found[0]["id"]
    mappers = kc("GET", f"/clients/{uid}/protocol-mappers/models")
    # The same two audiences as the service clients: the bus, and the introspection client.
    for name, cfg in (("bus-audience", {"included.custom.audience": AUDIENCE}),
                      ("introspect-audience", {"included.client.audience": INTROSPECT})):
        if not any(m["name"] == name for m in mappers):
            kc("POST", f"/clients/{uid}/protocol-mappers/models", {
                "name": name, "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
                "config": {**cfg, "access.token.claim": "true", "id.token.claim": "false",
                           "introspection.token.claim": "true"}})
    # A demo person has one name (王敏), not a first and a last one. Keycloak's default profile requires a last
    # name, and a placeholder would end up in the token's name claim ("王敏 -"), which is what people are shown.
    profile = kc("GET", "/users/profile")
    last = next((a for a in profile.get("attributes") or [] if a.get("name") == "lastName"), None)
    if last is not None and last.get("required"):
        last.pop("required")
        kc("PUT", "/users/profile", profile)
    for u in spec["users"]:
        name = u["username"]
        got = kc("GET", "/users", username=name, exact="true")
        if not got:
            kc("POST", "/users", {"username": name, "enabled": True, "emailVerified": True, "firstName": u["name"],
                                  "lastName": "", "email": f"{name}@example.com", "requiredActions": []})
            got = kc("GET", "/users", username=name, exact="true")
        elif (got[0].get("firstName") or "", got[0].get("lastName") or "") != (u["name"], ""):
            kc("PUT", f"/users/{got[0]['id']}", {**got[0], "firstName": u["name"], "lastName": ""})
        entry = stored.setdefault(name, {})
        entry["id"] = got[0]["id"]
        entry.setdefault("password", secrets.token_urlsafe(18))
        kc("PUT", f"/users/{entry['id']}/reset-password", {"type": "password", "value": entry["password"],
                                                          "temporary": False})
    save("users.json", stored)

    # RDC refuses grants to agents it has never seen ("register first, grant later").
    r = session().get(endpoints(sec)["rdc"] + "/v2/agents?limit=500", timeout=10,
                      headers={"Authorization": "Bearer " + sec["registry_token"], "X-Tenant-ID": TENANT})
    r.raise_for_status()
    known = {a.get("agentId") or a.get("name") for a in r.json().get("items", r.json().get("agents", []))}
    pending = sorted({a for role in spec["roles"].values() for a in role["agents"]} - known)
    call = rdc_admin(sec, ident)
    call("POST", "/users:sync", {"mode": "INCREMENTAL", "iamDomain": ident["issuer"], "removedUserIds": [],
                                 "users": [{"userId": stored[u["username"]]["id"], "displayName": u["name"],
                                            "status": "ACTIVE"} for u in spec["users"]]})
    for rid, role in spec["roles"].items():
        if call("GET", "/roles/" + rid, allowed=(404,)) is None:
            call("POST", "/roles", {"roleId": rid, "name": role["name"], "enabled": True, "remark": "expert-bus demo"})
        want = set(role["agents"]) & known
        cur = call("GET", f"/roles/{rid}/agents")
        if {e["agentId"] for e in cur.get("entries", [])} != want:
            call("PUT", f"/roles/{rid}/agents", {"entries": [{"agentId": a} for a in sorted(want)],
                                                 "expectedRevision": cur["revision"]})
    for u in spec["users"]:
        user_id = stored[u["username"]]["id"]
        cur = call("GET", f"/users/{user_id}/roles")
        if {e["roleId"] for e in cur.get("entries", [])} != set(u["roles"]):
            call("PUT", f"/users/{user_id}/roles", {"entries": [{"roleId": r} for r in sorted(u["roles"])],
                                                    "expectedRevision": cur["revision"]})
    print(json.dumps({"users": {u["username"]: {"user_id": stored[u["username"]]["id"], "roles": u["roles"]}
                                for u in spec["users"]},
                      "not_registered_yet": pending}, ensure_ascii=False))
    if pending:
        print("start these experts, then run busctl users again: " + ", ".join(pending), file=sys.stderr)


def user_token(username: str) -> str:
    """A fresh login token of a demo user (password grant against the login client)."""
    users = load("users.json")
    if username not in users:
        raise SystemExit(f"unknown demo user {username!r}; run busctl users first")
    r = session().post(load("identity.json")["token_url"], timeout=15, data={
        "grant_type": "password", "client_id": LOGIN, "username": username, "password": users[username]["password"]})
    r.raise_for_status()
    return r.json()["access_token"]


def cmd_token(args: argparse.Namespace) -> None:
    print(user_token(args.user))


def cmd_login(args: argparse.Namespace) -> None:
    """Write the login file the agentbus member provider reads (AGENTBUS_USER_LOGIN).

    One person per WorkSwarm: every expert call this WorkSwarm makes then carries
    that person's token. The provider refreshes it and writes rotated refresh
    tokens back; when the login session ends, run this again.
    """
    users, ident = load("users.json"), load("identity.json")
    if args.user not in users:
        raise SystemExit(f"unknown demo user {args.user!r}; run busctl users first")
    r = session().post(ident["token_url"], timeout=15, data={
        "grant_type": "password", "client_id": LOGIN, "username": args.user, "password": users[args.user]["password"]})
    r.raise_for_status()
    payload = r.json()
    token_url = ident["token_url"].replace("127.0.0.1", args.host) if args.host else ident["token_url"]
    out = Path(args.out) if args.out else LOCAL / "login.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"token_url": token_url, "client_id": LOGIN, "refresh_token": payload["refresh_token"],
                               "username": args.user, "user_id": users[args.user]["id"]}, indent=2), encoding="utf-8")
    out.chmod(0o600)
    print(json.dumps({"login": str(out), "user": args.user}))


# ---- audit (contracts §9.7) ----------------------------------------------------------------------
# Read-only: the transaction is read-only and every value is a psql variable, never pasted into SQL.
AUDIT_SQL = r"""
\set ON_ERROR_STOP on
SET default_transaction_read_only = on;
SELECT coalesce(json_agg(t ORDER BY t.id), '[]'::json) FROM (
  SELECT id, created_at, record_type, decision, original_user_id, current_agent, conversation_id,
         operation, result_code, roles
  FROM authz_audit
  WHERE tenant_id = :'tenant'
    AND (record_type = 'TARGET' OR (record_type = 'IDENTITY' AND decision <> 'ALLOW'))
    AND (:'uid' = '' OR original_user_id = :'uid')
    AND (:'prefix' = '' OR starts_with(conversation_id, :'prefix'))
    AND current_agent IS DISTINCT FROM :'probe'
  ORDER BY id DESC LIMIT :limit
) t;
"""
PLAN_ID = re.compile(r"^[A-Za-z0-9]{1,32}$")
CONTEXT = re.compile(r"^eb-(?P<plan>[A-Za-z0-9]+)-(?P<node>.+)-(?P<attempt>\d+)$")
DECISIONS = {"ALLOW": "放行", "DENY": "拒绝", "ERROR": "出错"}
# operation -> where the decision was made: a call through the Gateway (A2A method names), or a check
# without a call (invocations:check: an expert verifying its caller, the service checking who may use whom).
STEPS = {"invoke": "核验", "select": "选人"}
SELECTION_DECISIONS = {"chosen": "选中", "rejected": "落选", "superseded": "有新版本", "ineligible": "资格不符"}


def node_of(conversation_id: str) -> str:
    """'g1a2b3c · data-customer-data #1' for an expert-bus call (eb-<plan>-<node>-<attempt>), else '—'."""
    m = CONTEXT.match(conversation_id or "")
    return f"{m['plan']} · {m['node']} #{m['attempt']}" if m else "—"


def width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def table(columns: list[str], rows: list[list[str]]) -> str:
    """Left-aligned columns padded by display width (CJK counts twice), for a terminal recording."""
    widths = [max(width(str(r[i])) for r in [columns, *rows]) for i in range(len(columns))]

    def line(cells: list[str]) -> str:
        return "  ".join(str(c) + " " * (w - width(str(c))) for c, w in zip(cells, widths)).rstrip()
    return "\n".join([line(columns), line(["─" * w for w in widths]), *(line(r) for r in rows)])


def run_psql(container: str, sql: str, variables: dict[str, str]) -> str:
    cmd = ["docker", "exec", "-i", container, "psql", "-U", "agent_rdc", "-d", "agent_rdc", "-X", "-q", "-A", "-t"]
    for k, v in variables.items():
        cmd += ["-v", f"{k}={v}"]
    res = subprocess.run(cmd + ["-f", "-"], input=sql, capture_output=True, text=True, timeout=30)
    if res.returncode != 0:
        raise SystemExit(f"audit query failed: {res.stderr.strip()[:300]}")
    return res.stdout.strip()


# The service verifies an initiator's token by asking RDC about an expert that never exists (initiator.py
# PROBE_TARGET); RDC records that check as a refused selection, which is not a decision about anybody's expert.
INITIATOR_PROBE = "expert-bus-initiator-probe"


def fetch_audit(query: Callable[[str, dict[str, str]], str], user_id: str = "", plan: str = "",
                limit: int = 30) -> list[dict]:
    """Audit rows, oldest first: every target decision, plus identity checks that did not pass; never the
    service's token probe. No ``user_id``: every user."""
    out = query(AUDIT_SQL, {"tenant": TENANT, "uid": user_id, "prefix": f"eb-{plan}-" if plan else "",
                            "probe": INITIATOR_PROBE, "limit": str(int(limit))})
    return json.loads(out[out.index("["):]) if "[" in out else []  # json_agg may span lines


def render_audit(rows: list[dict], people: dict[str, str], role_names: dict[str, str]) -> str:
    body = []
    for r in rows:
        at = datetime.fromisoformat(r["created_at"]).astimezone().strftime("%m-%d %H:%M:%S")
        roles = "、".join(role_names.get(x, x) for x in (r.get("roles") or [])) or "—"
        result = DECISIONS.get(r["decision"], r["decision"])
        if r.get("result_code"):
            result += f"（{r['result_code']}）"
        agent = r["current_agent"] if r["record_type"] == "TARGET" else "（身份核验）"
        step = STEPS.get(r.get("operation") or "", "网关调用")
        body.append([at, people.get(r["original_user_id"], r["original_user_id"][:12]), agent, roles, step, result,
                     node_of(r.get("conversation_id", ""))])
    if not body:
        return "没有匹配的审计记录。"
    allowed = sum(1 for r in rows if r["decision"] == "ALLOW")
    return (table(["时间", "人", "专家", "角色", "环节", "结果", "关联节点"], body)
            + f"\n\n共 {len(rows)} 条：放行 {allowed}，拒绝或出错 {len(rows) - allowed}。")


def render_selection(plan: dict, selection: dict, role_names: dict[str, str]) -> str:
    """The selection record behind a graph (contracts §9.5): per step, candidates by rank and who was locked in."""
    initiator = selection.get("initiator") or {}
    login = initiator.get("username") or initiator.get("user_id", "")
    name = initiator.get("display_name") or ""
    who = (f"{name + ' ' if name and name != login else ''}{login}"
           f"（{'、'.join(role_names.get(x, x) for x in initiator.get('roles') or []) or '无角色'}）"
           if initiator else "未知（没有发起人身份）")
    head = [f"编排图 {plan.get('plan_id', '')}  选人记录 {selection.get('selection_id', '')}"
            f"（{selection.get('kind', '')}，{selection.get('at', '')}）",
            f"发起人：{who}    目录版本：{selection.get('catalog_version', '')}"]
    mark = {True: "✓", False: "✗", "unknown": "?"}
    rows = []
    for step in selection.get("steps") or []:
        label = f"{step.get('key', '')} {step.get('title', '')}".strip()
        kind = "取数" if step.get("kind") == "data" else "核验" if step.get("check") else "加工"
        cap = f"{step.get('capability', '')}（{kind}）"
        cands = sorted(step.get("candidates") or [], key=lambda c: (c.get("rank") is None, c.get("rank") or 0))
        if not cands:
            rows.append([label, cap, "—", "—", "", "", "", "", "", f"空缺：{step.get('unfilled') or '没有候选'}"])
            continue
        for i, c in enumerate(cands):
            gates = c.get("gates") or {}
            acc = ((c.get("evidence") or {}).get("acceptance") or {}).get("score")
            decision = SELECTION_DECISIONS.get(c.get("decision", ""), c.get("decision", ""))
            rows.append([label if i == 0 else "", cap if i == 0 else "", str(c.get("rank") or "—"),
                         c.get("agent_id", ""), str(c.get("version", "")),
                         mark.get(gates.get("granted"), "?"), mark.get(gates.get("released"), "?"),
                         mark.get(gates.get("online"), "?"), "—" if acc is None else str(acc), decision])
        if step.get("unfilled"):
            rows.append(["", "", "", "", "", "", "", "", "", f"空缺：{step['unfilled']}"])
        if step.get("model_overruled"):
            rows.append(["", "", "", "", "", "", "", "", "", "模型的选择与规则不同，按规则"])
    # one entry per step: the revision / re-check rows repeat their step's expert and version
    locked = list(dict.fromkeys(f"{n.get('step') or n.get('id')} → {n.get('agent_id')} {n.get('version', '')}".rstrip()
                                for r in plan.get("rows") or [] if not r.get("cond")
                                for n in r.get("nodes") or [] if n.get("version")))
    out = "\n".join(head) + "\n\n" + table(
        ["步骤", "能力", "名次", "候选", "版本", "开通", "发布", "在线", "验收", "结论"], rows)
    if locked:
        out += "\n\n锁定版本：" + "；".join(locked)
    return out


def fetch_selection(service: str, plan_id: str) -> tuple[dict, dict]:
    s = session()
    base = service.rstrip("/") + "/api"
    r = s.get(f"{base}/plans/{plan_id}", timeout=10)
    r.raise_for_status()
    plan = r.json()
    sid = plan.get("selection_id")
    if not sid:
        raise LookupError("这张编排图没有选人记录（旧的六工位流程）")
    r = s.get(f"{base}/selections/{sid}", timeout=10)
    r.raise_for_status()
    return plan, r.json()


def people_names(sec: dict, ids: set[str], display: dict[str, str]) -> dict[str, str]:
    """Keycloak user id -> '王敏 wangmin' (display names from demo_users.json; service accounts -> '服务账号').
    Ids Keycloak does not know are left out (shown shortened)."""
    kc = kc_admin(sec)
    out = {}
    for uid in ids:
        try:
            name = kc("GET", f"/users/{uid}").get("username", "")
        except RuntimeError:
            continue
        out[uid] = "服务账号" if name.startswith("service-account-") else f"{display.get(name, '')} {name}".strip()
    return out


def cmd_audit(args: argparse.Namespace) -> None:
    sec = load("secrets.json")
    spec = json.loads(DEMO_USERS.read_text(encoding="utf-8"))
    role_names = {rid: r["name"] for rid, r in spec["roles"].items()} | {EXECUTOR_ROLE: "服务调用"}
    user_id = ""
    if args.user:
        found = kc_admin(sec)("GET", "/users", username=args.user, exact="true")
        if not found:
            raise SystemExit(f"Keycloak 里没有用户 {args.user}")
        user_id = found[0]["id"]
    if args.plan:
        if not PLAN_ID.match(args.plan):
            raise SystemExit(f"plan id 应为字母数字：{args.plan!r}")
        try:
            plan, selection = fetch_selection(args.service, args.plan)
            print(render_selection(plan, selection, role_names) + "\n")
        except (requests.RequestException, LookupError, ValueError) as exc:
            print(f"（取不到编排图 {args.plan} 的选人记录：{exc}）\n")
    rows = fetch_audit(lambda sql, v: run_psql(args.container, sql, v), user_id, args.plan, args.limit)
    people = people_names(sec, {r["original_user_id"] for r in rows}, {u["username"]: u["name"] for u in spec["users"]})
    scope = "、".join(x for x in (f"用户 {args.user}" if args.user else "", f"编排图 {args.plan}" if args.plan else "")
                     if x) or "全部"
    print(f"授权审计（RDC authz_audit，只读）：{scope}，最近 {args.limit} 条\n")
    print(render_audit(rows, people, role_names))


def cmd_status(_: argparse.Namespace) -> None:
    sec = load("secrets.json")
    ep = endpoints(sec)
    s = session()
    out = {}
    for name, url in (("keycloak", ep["issuer"] + "/.well-known/openid-configuration"),
                      ("rdc", ep["rdc"] + "/v2/agents?limit=50"),
                      ("gateway", ep["gateway"] + "/actuator/health")):
        try:
            r = s.get(url, timeout=5, headers={"Authorization": "Bearer " + sec["registry_token"], "X-Tenant-ID": TENANT})
            out[name] = r.status_code
            if name == "rdc" and r.ok:
                out["agents"] = [a.get("agentId") or a.get("name") for a in r.json().get("items", r.json().get("agents", []))]
        except requests.RequestException as exc:
            out[name] = type(exc).__name__
    print(json.dumps(out, ensure_ascii=False))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--jars", default=str(Path.home() / ".cache/expert-bus/jars"))
    sub.add_parser("identity")
    sub.add_parser("configure")
    g = sub.add_parser("grant")
    g.add_argument("agents", nargs="+")
    c = sub.add_parser("clients")
    c.add_argument("--host", default="")
    sub.add_parser("users")
    t = sub.add_parser("token")
    t.add_argument("user")
    lg = sub.add_parser("login")
    lg.add_argument("user")
    lg.add_argument("--out", default="", help="login file (default .local/bus/login.json)")
    lg.add_argument("--host", default="", help="rewrite 127.0.0.1 in the token URL, as clients --host does")
    au = sub.add_parser("audit", help="RDC authorization audit, with names and graph nodes (read-only)")
    au.add_argument("--user", default="", help="only this login user (username)")
    au.add_argument("--plan", default="", help="only calls of this graph; prints its selection record first")
    au.add_argument("--limit", type=int, default=30)
    au.add_argument("--service", default="http://127.0.0.1:18300", help="expert-bus service (for --plan)")
    au.add_argument("--container", default="expert-bus-postgres-1", help="RDC Postgres container")
    sub.add_parser("status")
    args = p.parse_args()
    {"init": cmd_init, "identity": cmd_identity, "configure": cmd_configure, "grant": cmd_grant,
     "clients": cmd_clients, "users": cmd_users, "token": cmd_token,
     "login": cmd_login, "audit": cmd_audit, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())

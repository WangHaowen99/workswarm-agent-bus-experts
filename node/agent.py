"""expert-bus node agent: report this machine to the service and run expert instances on command.

    python node/agent.py --name mac-local                       # local defaults
    python node/agent.py --name gpu-1 --service http://127.0.0.1:18300 \
        --bus ~/expert-bus/expert.json --advertise-host host.docker.internal --ports 19201-19220

Every 3 s it POSTs /api/nodes/heartbeat (cpu, mem, latency, instances) and runs
the returned launch/stop commands. An instance is
`python -m expertbus_expert.host ...` started in the experts directory; its
stdout (JSON lines with a `state`) goes to a log file the agent tails, which
drives the launch phases (contracts §5):

    queued -> spawning -> loading (starting..serving) -> registering (serving..registered)
           -> heartbeat (registered..first heartbeat) -> online;  failed + detail

The agent never listens on a port. Job events it cannot deliver are kept and
retried, so a service restart loses nothing; instance state is saved under
--state-dir so a restarted agent (with --keep-children) re-adopts its experts.

RDC probes the address an instance registered with, so a registration that was
never removed comes back "online" as soon as anything listens on that port again
(and calls for it reach whoever does). The agent keeps a ledger of what its
experts registered, per port: an expert that ends without deregistering (or one
it stops) is deregistered by the agent itself, and a port's old registration is
removed before a new instance is started on it.
On another machine, reach the service and RDC through SSH tunnels and pass the
tunnelled addresses (--service, and an expert.json written by
`busctl.py clients --host ...`).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx
import psutil

DEMO_ROOT = Path(__file__).resolve().parent.parent
LOG = logging.getLogger("expertbus.node")
PHASES = ("queued", "spawning", "loading", "registering", "heartbeat", "online")
# host stdout state -> phase reached when that line appears
HOST_STATES = {"starting": "loading", "serving": "registering", "registered": "heartbeat", "heartbeat": "online"}
DETAIL = {"queued": "已领取命令", "spawning": "进程已起", "loading": "加载模型和工具", "registering": "登记到 Agent Bus",
          "heartbeat": "已登记，等待首次心跳", "online": "首次心跳成功"}


@dataclass
class Child:
    job_id: str
    role: str
    agent_id: str
    port: int
    pid: int = 0
    state: str = "queued"
    instance_id: str = ""
    last_heartbeat_at: float | None = None
    out_path: str = ""
    err_path: str = ""
    offset: int = 0
    started_at: float = field(default_factory=time.time)
    ended_at: float | None = None
    detail: str = ""
    deregistered: bool = False  # the host said it removed its registration
    stopping: bool = False  # stopped on command: deregister it explicitly as well

    def report(self) -> dict[str, Any]:
        return {"agent_id": self.agent_id, "instance_id": self.instance_id, "port": self.port, "pid": self.pid,
                "state": self.state, "last_heartbeat_at": self.last_heartbeat_at, "job_id": self.job_id}


def phase_index(state: str) -> int:
    return PHASES.index(state) if state in PHASES else -1


def advance(child: Child, line: dict[str, Any]) -> str | None:
    """Apply one host stdout line; return the phase reached, if it moved forward."""
    state = line.get("state")
    if isinstance(line.get("agent"), str) and line["agent"]:
        child.agent_id = line["agent"]
    if line.get("instance_id"):
        child.instance_id = str(line["instance_id"])
    if state == "registered":
        child.deregistered = False
    elif state == "deregistered":
        child.deregistered = True
    if state == "heartbeat":
        child.last_heartbeat_at = time.time()
    phase = HOST_STATES.get(str(state))
    if phase and phase_index(phase) > phase_index(child.state) and child.state not in ("failed", "offline"):
        child.state = phase
        return phase
    return None


def job_phase(children: list[Child]) -> str:
    """A job is as far as its slowest live instance; failed only when every instance failed."""
    live = [c for c in children if c.state != "failed"]
    if not live:
        return "failed"
    return min((c.state for c in live), key=phase_index)


class NodeAgent:
    def __init__(self, args: argparse.Namespace, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.args = args
        self.node_id = args.node_id or args.name
        self.http = httpx.AsyncClient(trust_env=False, transport=transport, timeout=5.0)
        self.children: list[Child] = []
        self.procs: dict[int, subprocess.Popen] = {}
        self.jobs: dict[str, str] = {}  # job_id -> last phase sent
        self.outbox: list[tuple[str, dict[str, Any]]] = []
        self.latency_ms: float | None = None
        self.state_dir = Path(args.state_dir)
        self.state_file = self.state_dir / f"{self.node_id}.json"
        self.roles: dict[str, str] = {}
        self.stop = asyncio.Event()
        self.bus = load_bus(args.bus)  # rdc_url, registry_token, tenant: to remove registrations left behind
        # port -> {agent_id, instance_id}: registrations this machine's experts made that RDC may still hold
        self.registered: dict[str, dict[str, str]] = {}
        self.unregister: list[dict[str, str]] = []  # registrations to remove from RDC (retried until done)
        lo, _, hi = str(args.ports).partition("-")
        self.port_range = range(int(lo), int(hi or lo) + 1)
        psutil.cpu_percent(interval=None)

    # ---- persistence ----------------------------------------------------------------------------
    def save(self) -> None:
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps({"children": [asdict(c) for c in self.children], "jobs": self.jobs,
                                   "registered": self.registered, "unregister": self.unregister}), encoding="utf-8")
        tmp.replace(self.state_file)

    def adopt(self) -> None:
        if not self.state_file.exists():
            return
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        for c in raw.get("children", []):
            child = Child(**c)
            if child.pid and alive(child.pid):
                self.children.append(child)
                LOG.info("re-adopted %s on port %s (pid %s)", child.agent_id, child.port, child.pid)
        self.jobs = {k: v for k, v in raw.get("jobs", {}).items() if any(c.job_id == k for c in self.children)}
        self.unregister = [r for r in raw.get("unregister") or [] if isinstance(r, dict) and r.get("instance_id")]
        live = {str(c.port) for c in self.children}
        for port, reg in (raw.get("registered") or {}).items():
            if not isinstance(reg, dict) or not reg.get("instance_id"):
                continue
            self.registered[str(port)] = reg
            if str(port) not in live:  # its expert died while the agent was away
                self.forget(str(port), reg)

    # ---- talking to the service -----------------------------------------------------------------
    def body(self) -> dict[str, Any]:
        return {"node_id": self.node_id, "name": self.args.name, "address": self.args.address,
                "region": self.args.region, "cpu": psutil.cpu_percent(interval=None),
                "mem": psutil.virtual_memory().percent, "latency_ms": self.latency_ms,
                "instances": [c.report() for c in self.children]}

    async def heartbeat(self) -> list[dict[str, Any]]:
        t0 = time.monotonic()
        r = await self.http.post(self.args.service.rstrip("/") + "/api/nodes/heartbeat", json=self.body())
        r.raise_for_status()
        self.latency_ms = round((time.monotonic() - t0) * 1000, 1)
        return r.json().get("commands", [])

    def emit(self, job_id: str, phase: str, detail: str, agent_id: str) -> None:
        if self.jobs.get(job_id) == phase:
            return
        self.jobs[job_id] = phase
        self.outbox.append((job_id, {"phase": phase, "detail": detail, "agent_id": agent_id}))

    async def flush(self) -> None:
        while self.outbox:
            job_id, body = self.outbox[0]
            url = f"{self.args.service.rstrip('/')}/api/nodes/{self.node_id}/jobs/{job_id}/events"
            try:
                r = await self.http.post(url, json=body)
            except httpx.HTTPError:
                return  # service unreachable; retry on the next tick
            if r.status_code >= 500:
                return
            self.outbox.pop(0)

    # ---- registrations left behind ------------------------------------------------------------------
    def forget(self, port: str, reg: dict[str, str]) -> None:
        """Queue the removal of a registration from RDC (once)."""
        item = {"port": port, "agent_id": str(reg.get("agent_id") or ""), "instance_id": str(reg["instance_id"])}
        if item["agent_id"] and item not in self.unregister:
            self.unregister.append(item)

    async def deregister_pending(self) -> None:
        """Remove the queued registrations from RDC; a failed call stays queued for the next round."""
        if not self.unregister:
            return
        rdc = str(self.bus.get("rdc_url") or "").rstrip("/")
        if not rdc:
            return
        headers = {"Authorization": "Bearer " + str(self.bus.get("registry_token") or ""),
                   "X-Tenant-ID": str(self.bus.get("tenant") or "")}
        left = []
        for item in self.unregister:
            try:
                r = await self.http.delete(f"{rdc}/v2/agents/{item['agent_id']}/instances/{item['instance_id']}",
                                           headers=headers)
                done = r.status_code in (200, 204, 404)
            except httpx.HTTPError:
                done = False
            if not done:
                left.append(item)
                continue
            LOG.info("deregistered %s %s (port %s)", item["agent_id"], item["instance_id"], item["port"])
            if self.registered.get(item["port"], {}).get("instance_id") == item["instance_id"]:
                del self.registered[item["port"]]
        if left != self.unregister:
            self.unregister = left
            self.save()

    def note_registration(self, child: Child) -> None:
        """Keep the ledger in step with what the host says about its registration."""
        port = str(child.port)
        if child.instance_id and not child.deregistered:
            self.registered[port] = {"agent_id": child.agent_id, "instance_id": child.instance_id}
        elif child.deregistered and self.registered.get(port, {}).get("instance_id") == child.instance_id:
            del self.registered[port]

    # ---- commands -------------------------------------------------------------------------------
    def resolve_role(self, agent_id: str) -> str:
        """agent_id -> role key of expertbus_expert.roles (they are equal except for the demo role)."""
        if agent_id in self.roles:
            return self.roles[agent_id]
        code = ("import json\nfrom expertbus_expert.roles import ROLE_MODULES, load_role\nout={}\n"
                "for k in ROLE_MODULES:\n    out[k]=k\n    try:\n        out[load_role(k).agent_id]=k\n"
                "    except Exception:\n        pass\nprint(json.dumps(out))")
        try:
            res = subprocess.run([self.args.python, "-c", code], cwd=self.args.experts_dir, capture_output=True,
                                 text=True, timeout=60)
            self.roles = json.loads(res.stdout.strip().splitlines()[-1]) if res.returncode == 0 else {}
        except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
            self.roles = {}
        return self.roles.get(agent_id, agent_id)

    def pick_ports(self, wanted: list[int], count: int) -> list[int]:
        used = {c.port for c in self.children if c.state not in ("failed", "offline")}
        ports = [p for p in wanted if p in self.port_range and p not in used and port_free(p)][:count]
        for p in self.port_range:
            if len(ports) >= count:
                break
            if p not in used and p not in ports and port_free(p):
                ports.append(p)
        if len(ports) < count:
            raise RuntimeError(f"no free port in {self.args.ports}")
        return ports

    async def launch(self, cmd: dict[str, Any]) -> None:
        job_id, agent_id = str(cmd["id"]), str(cmd.get("agent_id") or "")
        count = max(1, int(cmd.get("count") or 1))
        self.emit(job_id, "queued", DETAIL["queued"], agent_id)
        try:
            role = self.resolve_role(agent_id)
            wanted = [p for p in (cmd.get("ports") or [cmd.get("port")]) if isinstance(p, int)]
            ports = self.pick_ports(wanted, count)
        except RuntimeError as exc:
            self.emit(job_id, "failed", str(exc), agent_id)
            return
        # an old registration on a port would come back online with the new instance: remove it first
        for port in ports:
            if str(port) in self.registered:
                self.forget(str(port), self.registered[str(port)])
        await self.deregister_pending()
        logs = self.state_dir / "logs"
        logs.mkdir(parents=True, exist_ok=True)
        for port in ports:
            child = Child(job_id=job_id, role=role, agent_id=agent_id, port=port,
                          out_path=str(logs / f"{agent_id}-{port}.out"), err_path=str(logs / f"{agent_id}-{port}.err"))
            argv = [self.args.python, "-m", "expertbus_expert.host", "--role", role, "--port", str(port),
                    "--advertise-host", self.args.advertise_host, "--machine", self.args.name,
                    "--bus", str(Path(self.args.bus).resolve())]
            try:
                with open(child.out_path, "wb") as out, open(child.err_path, "wb") as err:
                    proc = subprocess.Popen(argv, cwd=self.args.experts_dir, stdout=out, stderr=err,
                                            stdin=subprocess.DEVNULL, start_new_session=True,
                                            env={**os.environ, "PYTHONUNBUFFERED": "1"})
            except OSError as exc:
                child.state, child.detail, child.ended_at = "failed", f"无法启动：{exc}", time.time()
                self.children.append(child)
                continue
            child.pid, child.state = proc.pid, "spawning"
            self.procs[proc.pid] = proc
            self.children.append(child)
        self.update_job(job_id)
        self.save()

    def stop_children(self, cmd: dict[str, Any]) -> None:
        agent_id, port, iid = cmd.get("agent_id"), cmd.get("port"), cmd.get("instance_id")
        for c in self.children:
            if c.state in ("failed", "offline"):
                continue
            if iid and c.instance_id != iid:
                continue
            if not iid and (c.agent_id != agent_id or (port and c.port != port)):
                continue
            terminate(c.pid)
            c.detail = "已停止"
            c.stopping = True

    # ---- watching children ----------------------------------------------------------------------
    def tail(self, child: Child) -> None:
        try:
            with open(child.out_path, "rb") as f:
                f.seek(child.offset)
                data = f.read()
        except OSError:
            return
        end = data.rfind(b"\n")
        if end < 0:
            return
        child.offset += end + 1
        for raw in data[: end + 1].splitlines():
            try:
                line = json.loads(raw)
            except ValueError:
                continue
            if isinstance(line, dict):
                advance(child, line)

    def exited(self, child: Child) -> bool:
        proc = self.procs.get(child.pid)
        if proc is not None:
            return proc.poll() is not None
        return not alive(child.pid)

    def check_children(self) -> None:
        changed = False
        for pid, proc in list(self.procs.items()):  # reap children that were already marked as ended
            if proc.poll() is not None and all(c.pid != pid or c.state in ("failed", "offline") for c in self.children):
                self.procs.pop(pid, None)
        for c in self.children:
            if c.state in ("failed", "offline"):
                continue
            before = (c.state, c.instance_id)
            self.tail(c)
            self.note_registration(c)
            if self.exited(c):
                if c.state == "online" or c.detail == "已停止":
                    c.state = "offline"
                else:
                    c.state, c.detail = "failed", "进程退出：" + err_tail(c.err_path)
                self.procs.pop(c.pid, None)
            elif c.state != "online" and time.time() - c.started_at > self.args.launch_timeout:
                terminate(c.pid)
                c.state, c.detail = "failed", f"{int(self.args.launch_timeout)} 秒内没有上线"
            if c.state in ("failed", "offline"):
                c.ended_at = time.time()
                if c.instance_id and (c.stopping or not c.deregistered):
                    # stopped on command (explicitly, even if the host did it), or gone without deregistering
                    self.forget(str(c.port), {"agent_id": c.agent_id, "instance_id": c.instance_id})
            if (c.state, c.instance_id) != before:
                changed = True
                self.update_job(c.job_id)
        # report ended instances for a minute, then forget them
        self.children = [c for c in self.children if c.ended_at is None or time.time() - c.ended_at < 60]
        if changed:
            self.save()

    def update_job(self, job_id: str) -> None:
        kids = [c for c in self.children if c.job_id == job_id]
        if not kids:
            return
        phase = job_phase(kids)
        agent = kids[0].agent_id
        if phase == "failed":
            self.emit(job_id, "failed", "；".join(sorted({c.detail for c in kids if c.detail}))[:300], agent)
            return
        last = self.jobs.get(job_id, "")
        for p in PHASES[phase_index(last) + 1: phase_index(phase) + 1]:  # never skip a phase on the wire
            failed = sum(1 for c in kids if c.state == "failed")
            note = DETAIL[p] + (f"（{failed}/{len(kids)} 个实例启动失败）" if failed else "")
            if p == "spawning":
                note = "进程已起：pid " + ", ".join(str(c.pid) for c in kids if c.pid)
            if p == "heartbeat":
                note = "已登记 " + ", ".join(c.instance_id for c in kids if c.instance_id) + "，等待首次心跳"
            self.emit(job_id, p, note, agent)

    # ---- main loop ------------------------------------------------------------------------------
    async def tick(self) -> None:
        self.check_children()
        try:
            commands = await self.heartbeat()
        except httpx.HTTPError as exc:
            LOG.warning("service unreachable: %s", type(exc).__name__)
            commands = []
        for cmd in commands:
            if cmd.get("kind") == "launch":
                await self.launch(cmd)
            elif cmd.get("kind") == "stop":
                self.stop_children(cmd)
        await self.deregister_pending()
        await self.flush()

    async def run(self) -> None:
        self.adopt()
        while not self.stop.is_set():
            await self.tick()
            # fast inner loop so phases are reported promptly; heartbeat every --interval
            deadline = time.monotonic() + self.args.interval
            while time.monotonic() < deadline and not self.stop.is_set():
                await asyncio.sleep(0.25)
                before = list(self.outbox)
                self.check_children()
                if self.unregister:
                    await self.deregister_pending()
                if self.outbox != before:
                    await self.flush()
        if not self.args.keep_children:
            for c in self.children:
                if c.state not in ("failed", "offline"):
                    terminate(c.pid)
            for c in self.children:
                for _ in range(40):
                    self.check_children()
                    if c.state in ("failed", "offline") or not alive(c.pid):
                        break
                    await asyncio.sleep(0.1)
            self.check_children()
            await self.deregister_pending()
            self.children = []
        self.save()
        await self.http.aclose()


def load_bus(path: str) -> dict[str, Any]:
    """expert.json (rdc_url, registry_token, tenant); empty when it cannot be read."""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def alive(pid: int) -> bool:
    try:
        p = psutil.Process(pid)
        return p.status() != psutil.STATUS_ZOMBIE and "expertbus_expert.host" in " ".join(p.cmdline())
    except (psutil.Error, OSError):
        return False


def terminate(pid: int) -> None:
    try:
        os.kill(pid, signal.SIGTERM)  # the host deregisters from RDC on SIGTERM
    except OSError:
        pass


def port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False


def err_tail(path: str, limit: int = 240) -> str:
    try:
        lines = [ln for ln in Path(path).read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]
    except OSError:
        return "无输出"
    return (lines[-1] if lines else "无输出")[-limit:]


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--name", required=True, help="machine name; experts report it to RDC as region")
    p.add_argument("--node-id", default="", help="defaults to --name")
    p.add_argument("--address", default="127.0.0.1", help="address shown for this machine")
    p.add_argument("--region", default="local", help="location label shown for this machine")
    p.add_argument("--service", default="http://127.0.0.1:18300")
    p.add_argument("--bus", default=str(DEMO_ROOT / ".local/bus/expert.json"), help="expert.json (rdc_url, token, tenant)")
    p.add_argument("--advertise-host", default="host.docker.internal", help="address the Gateway uses to reach experts")
    p.add_argument("--experts-dir", default=str(DEMO_ROOT / "experts"))
    p.add_argument("--python", default=sys.executable)
    p.add_argument("--ports", default="19101-19199", help="port range for expert instances")
    p.add_argument("--state-dir", default=str(DEMO_ROOT / ".local/node"))
    p.add_argument("--interval", type=float, default=3.0)
    p.add_argument("--launch-timeout", type=float, default=120.0)
    p.add_argument("--keep-children", action="store_true", help="leave experts running when the agent exits")
    return p.parse_args(argv)


def main() -> None:
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    agent = NodeAgent(args)
    loop = asyncio.new_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, agent.stop.set)
    loop.run_until_complete(agent.run())


if __name__ == "__main__":
    main()

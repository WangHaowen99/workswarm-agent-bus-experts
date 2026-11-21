# expert-bus：Agent Bus 上的动态专家 × WorkSwarm 团队

专家是独立进程，可以在任意机器上启动，登记到 Agent Bus（RDC）并保持心跳；WorkSwarm 的团队负责人发现在线专家，把它们作为团队成员拉进团队，经 Gateway 流式调用。

## 目录

| 目录 | 内容 |
|---|---|
| `bus/` | 独立的 Agent Bus：PostgreSQL、Keycloak、RDC、Gateway（compose），`busctl.py` 负责身份、配置和授权，`smoke_stream.py` 验证经 Gateway 的流式调用 |
| `experts/` | 流式 A2A 专家宿主 `expertbus_expert`：角色、登记与心跳、流事件约定（`stream_profile.py`） |

## 起 Agent Bus

需要 Docker；RDC 和 Gateway 的 jar（agent-solution 0.1.3）放在 `~/.cache/expert-bus/jars`。

```bash
python3 -m venv .venv && .venv/bin/pip install requests "a2a-sdk[http-server]==1.0.0" grpcio uvicorn fastapi httpx
.venv/bin/python bus/busctl.py init
(cd bus && docker compose --env-file ../.local/bus/compose.env up -d postgres keycloak)
.venv/bin/python bus/busctl.py identity
.venv/bin/python bus/busctl.py configure
(cd bus && docker compose --env-file ../.local/bus/compose.env up -d rdc gateway)
.venv/bin/python bus/busctl.py clients
```

端口：Keycloak 18180、RDC 18092、Gateway 18080，都只绑 127.0.0.1。密钥都在 `.local/bus/`，不进 git。

## 起一个专家并验证流式链路

```bash
cd experts && ../.venv/bin/python -m expertbus_expert.host --role demo --port 19101 \
  --bus ../.local/bus/expert.json --advertise-host host.docker.internal --machine mac-local &
cd .. && .venv/bin/python bus/busctl.py grant demo-expert      # 先登记，后授权
.venv/bin/python bus/smoke_stream.py demo-expert "你好"
```

## 已知约束

- RDC 要求 AgentCard 的 `name` 等于登记的 agentId；中文显示名、头像、类别放在能力扩展 `urn:expert-bus:profile:v1` 里。
- Gateway 只转发自己白名单里的请求头，调用方的 `A2A-Version` 到不了专家；专家服务在入口补 `A2A-Version: 1.0`。
- RDC 只显示 15 秒内有心跳的实例，专家每 8 秒心跳一次，收到 404 就重新登记。

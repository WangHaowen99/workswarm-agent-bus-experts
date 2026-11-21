# expert-bus：Agent Bus 上的动态专家 × WorkSwarm 团队

专家是独立进程，可以在任意机器上启动，登记到 Agent Bus（RDC）并保持心跳；WorkSwarm 的团队负责人发现在线专家，把它们作为团队成员拉进团队，经 Gateway 流式调用。

## 目录

| 目录 | 内容 |
|---|---|
| `bus/` | 独立的 Agent Bus：PostgreSQL、Keycloak、RDC、Gateway（compose），`busctl.py` 负责身份、配置和授权，`smoke_stream.py` 验证经 Gateway 的流式调用 |
| `experts/` | 流式 A2A 专家宿主 `expertbus_expert`：角色、登记与心跳、流事件约定（`stream_profile.py`） |
| `service/` | expert-bus 服务（18300）：在线专家、机器与启动、探索与就绪检查、专家团；HTTP + SSE + MCP（卡片） |
| `node/` | 节点代理：上报机器、按命令拉起/停止专家 |
| `recruiter/` | Loop Forest 招募官（18310，Java） |
| `workswarm/` | 接入 WorkSwarm：`provider/` 成员 provider `agentbus`，`plugin/` 应用插件（在线专家页签、在线点、原生专家团），`skills/expert-team` 团队负责人的打法，`env/` 源码运行与安装脚本 |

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

## 接入 WorkSwarm（源码运行）

```bash
service/run.sh &                                   # 18300；招募官在 18310 时自动用它
node/run.sh --name mac-local --keep-children &     # 节点代理
for id in material finance-analyst fin-insight risk-analyst capital-analyst chart visualizer writer \
          numeric-checker citation-checker editor-in-chief disclosure-officer; do
  curl -s --noproxy '*' -X POST http://127.0.0.1:18300/api/launch -H 'content-type: application/json' \
       -d "{\"agent_id\":\"$id\",\"machine_id\":\"mac-local\",\"count\":1}"; done
workswarm/env/start.sh          # 第一次运行先建数据目录
workswarm/env/install.sh        # agentbus provider、MCP、调度方式、插件、技能（可重复执行）
workswarm/env/stop.sh && workswarm/env/start.sh
```

专家经节点代理拉起，`POST /api/stop {agent_id, machine_id}` 才能停掉它（故事二先停图表专家）。

`install.sh` 改的都是这套演示数据目录（`.local/workswarm-home`）里的配置：
- `agentbus` 以自定义 agent 安装并在 `modes.team.jiuwen_team.external_cli_agents` 启用；`start.sh` 给 agent server 导出 `AGENTBUS_CALLER_CONFIG`、`AGENTBUS_SERVICE_URL`。
- MCP 服务 `expert_bus` 写进 `config.yaml mcp.servers`：集群模式按全局列表给团队负责人挂工具（网页单 Agent 模式不读它）。`progressive_tool_enabled: false`，负责人直接看到 MCP 工具。
- `dispatch_mode: scheduled`：负责人按工位建任务并指派，调度器按依赖开工；绑定专家团时不预建成员，就绪检查先于成员出现。
- 负责人怎么走由 MCP 工具说明和 `wait_team` / `wait_check` 的返回决定：这个版本里负责人第一轮只看得到身份段和工具列表（团队准则随 `build_team` 的结果才到，`agents.agent_leader.system_prompt` 到不了它），所以服务把已保存的专家团写进 `check_team` / `explore_team` 的说明，探索或检查结束时把派工方案（`spawn`、`tasks`、`say`）交给负责人照抄。技能 `expert-team` 是同一套打法的文字版，装在技能库里，可以用「/」挂到消息上。
- 插件以链接放进 `domain/application_plugins/expert-bus`，只贡献「专家管理 → 在线专家」页签；保存的专家团同步成原生专家团 `eb-<团 id>`（只有负责人模板，原因见 `workswarm/plugin/native_groups.py`）。

端到端：`/tmp/pwvenv/bin/python workswarm/env/verify/e2e_stories.py story1|story2|online [--record]`，截图和时间线在 `.local/e2e/<故事>/`。

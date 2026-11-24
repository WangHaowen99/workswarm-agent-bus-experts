# workswarm-agent-bus-experts

Agent Bus 上的动态专家 × WorkSwarm 团队。

专家是独立进程，可以在任意机器上启动，登记到 Agent Bus（RDC）并保持心跳。WorkSwarm 的团队负责人按任务在 Agent Bus 上探索在线专家（Loop Forest 按工位分叉、对竞争者试答），把选中的专家作为团队成员拉进团队，经 Gateway 流式调用；组好一次可以存成专家团，下次先做就绪检查，缺人的工位只局部重探。

| 第一次：探索组队 | 专家在团队里干活 | 第二次：就绪检查与局部重探 |
|---|---|---|
| ![](docs/screenshots/story1-03-explore-trial.png) | ![](docs/screenshots/story1-06-member-stream.png) | ![](docs/screenshots/story2-05-readiness-replaced.png) |

设计稿与动画在 [`docs/design/`](docs/design/)，端到端截图在 [`docs/screenshots/`](docs/screenshots/)，组件之间的契约在 [`docs/contracts.md`](docs/contracts.md)。

## 目录

| 目录 | 内容 |
|---|---|
| `bus/` | 独立的 Agent Bus：PostgreSQL、Keycloak、RDC、Gateway（compose）；`busctl.py` 负责身份、配置和授权，`smoke_stream.py` 验证经 Gateway 的流式调用 |
| `experts/` | 流式 A2A 专家宿主 `expertbus_expert`：12 个年报角色、工具、确定性核验（N1–N7、C1–C2）、登记与心跳、流事件约定（`stream_profile.py`） |
| `service/` | expert-bus 服务（18300）：在线专家、机器与启动、探索与就绪检查、专家团；HTTP + SSE + MCP（含两张 MCP App 卡片） |
| `node/` | 节点代理：上报机器资源，按命令拉起 / 停止专家 |
| `recruiter/` | Loop Forest 招募官（18310，Java） |
| `workswarm/` | 接入 WorkSwarm：`provider/` 成员 provider `agentbus`，`plugin/` 应用插件（专家管理里的「在线专家」页签、在线点、原生专家团），`skills/expert-team` 团队负责人的打法，`env/` 源码运行与安装脚本 |
| `patches/` | WorkSwarm（jiuwenswarm）与 openjiuwen（agent-core）的补丁，见 [`patches/README.md`](patches/README.md) |

## 准备

- Docker（Agent Bus、招募官的构建与运行都在容器里）、Python 3.13、Node 20+；端到端检查另需 Playwright 和 Chrome。
- **Agent Bus 的 jar**：openJiuwen agent-solution 0.1.3 的 `agent-rdc-0.1.3.jar` 和 `agent-gateway-0.1.3.jar`（`common/agent-bus` 下用 Maven 构建），放在 `~/.cache/expert-bus/jars`（或用 `EXPERT_BUS_JARS` 指定）。
- **招募官的 Maven 依赖**：`com.openjiuwen:agent-core-ext-react-rails:0.1.3` 等，来自 agent-solution / agent-core-java 的构建，放在 `~/.cache/expert-bus/m2`（或 `RECRUITER_M2`），见 `recruiter/run.sh`。
- **模型**：OpenAI 兼容接口，写在 `~/.config/expert-bus/models.env`（`MODEL_BASE_URL`、`MODEL_API_KEY`、`MODEL_NAME`），只在本机，不进仓库。
- **年报数据**：从工商银行官网下载《中国工商银行 2025 年度报告》PDF，生成分页索引：

  ```bash
  .venv/bin/python -I experts/data/build_index.py --pdf <年报.pdf> --company 中国工商银行 --period 2025
  ```

  结果在 `~/.cache/expert-bus/data`（或 `EXPERT_BUS_DATA`）。
- **WorkSwarm**：用 `patches/` 里的补丁从源码运行，见 `patches/README.md` 和 `workswarm/env/`。

## 起 Agent Bus

```bash
python3 -m venv .venv && .venv/bin/pip install -r experts/requirements.txt -r service/requirements.txt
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

## 同一位专家，不同的人用（调用者身份）

```bash
cd experts && ../.venv/bin/python -m expertbus_expert.host --role customer-data --port 19140 \
  --bus ../.local/bus/expert.json --advertise-host host.docker.internal --machine mac-local &
cd .. && .venv/bin/python bus/busctl.py users        # 演示用户（王敏、李强、实习生）、角色和授权；专家上线后再跑
.venv/bin/python bus/smoke_identity.py               # 同一个问题：王敏 3 户、李强 12 户、实习生被拦，冒充和绕过都被拒
```

演示用户用 Keycloak 的密码模式登录（只为演示），密码在 `.local/bus/users.json`；`busctl.py token <用户名>` 打印一枚新令牌。

让一个 WorkSwarm 以某个人的身份调用专家：`busctl.py login wangmin`（写 `.local/bus/login.json`），再 `workswarm/env/stop.sh && workswarm/env/start.sh`。成员插件的真实链路测试：`AGENTBUS_IT=1 pytest workswarm/provider/tests/integration/test_real_user_login.py`。规则见 `docs/contracts.md` 第 8 节。

## 接入 WorkSwarm（源码运行）

```bash
recruiter/run.sh                                   # 构建并启动招募官（18310），可选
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
- 负责人怎么走由 MCP 工具说明和 `wait_team` / `wait_check` 的返回决定：负责人第一轮只看得到身份段和工具列表（团队准则随 `build_team` 的结果才到），所以服务把已保存的专家团写进 `check_team` / `explore_team` 的说明，探索或检查结束时把派工方案（`spawn`、`tasks`、`say`）交给负责人。技能 `expert-team` 是同一套打法的文字版，装在技能库里，可以用「/」挂到消息上。
- 插件以链接放进 `domain/application_plugins/expert-bus`，贡献「专家管理 → 在线专家」页签；保存的专家团同步成原生专家团 `eb-<团 id>`（只有负责人模板，原因见 `workswarm/plugin/native_groups.py`）。

端到端：`workswarm/env/verify/e2e_stories.py story1|story2|online [--record]`（Playwright），截图和时间线在 `.local/e2e/<故事>/`。

## 已知约束

- RDC 要求 AgentCard 的 `name` 等于登记的 agentId；中文显示名、头像、类别放在能力扩展 `urn:expert-bus:profile:v1` 里。
- Gateway 只转发自己白名单里的请求头，调用方的 `A2A-Version` 到不了专家；专家服务在入口补 `A2A-Version: 1.0`。Gateway 没有 CancelTask。
- RDC 只显示 15 秒内有心跳的实例，专家每 8 秒心跳一次，收到 404 就重新登记；RDC 没有删除专家的接口。
- Loop Forest 库同一进程只能跑一个任务，招募官按先来后到排队。
- WorkSwarm 选中原生专家团时会预建成员，就绪检查做不到「先查后拉人」，所以原生专家团只带负责人模板，成员名单在插件的专家团详情里。

## 许可

Apache-2.0，见 [`LICENSE`](LICENSE)；第三方素材见 [`NOTICE`](NOTICE)。

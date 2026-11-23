# expert-bus 接口约定（各组件之间唯一的契约）

改这里的任何一项，都要同步所有使用方。UI 与动画以效果图为准：
`docs/design/`（`team.png`、`task.png`、`experts.png`、`experts-detail.png`、`team-saved.png`、`discover.html/gif`、`launch.html/gif`、`run.html/gif`；HTML 里的样式和时间线逻辑可直接迁移）。

## 0. 进程与端口（本机开发）

| 组件 | 地址 | 说明 |
|---|---|---|
| Keycloak / RDC / Gateway | 127.0.0.1:18180 / 18092 / 18080 | `bus/`，见 README |
| expert-bus 服务 | 127.0.0.1:18300 | `service/`，HTTP + SSE + MCP（`/mcp`，streamable HTTP） |
| Loop Forest 招募官 | 127.0.0.1:18310 | `recruiter/`（Java） |
| 专家实例 | 各机器 19101 起 | `experts/`，由节点代理拉起 |
| 节点代理 | 不监听端口 | `node/`，主动连服务 |
| WorkSwarm（源码运行） | 由 WorkSwarm 环境脚本决定，避开以上端口 | `workswarm/` 下的插件、成员插件、补丁 |

配置文件（都在仓库根目录的 `.local/`，不进 git）：
- `bus/expert.json`：`rdc_url, registry_token, tenant`（专家、节点代理用）。
- `bus/caller.json`：上面三项 + `gateway_url, token_url, client_id, client_secret, subject`（服务、成员插件、招募官用）。
- 模型：`~/.config/expert-bus/models.env`，键 `MODEL_BASE_URL, MODEL_API_KEY, MODEL_NAME`（OpenAI 兼容，`/chat/completions`）。不得写入仓库或日志。
- 本机访问 127.0.0.1 一律绕过代理（httpx `trust_env=False`，requests `session.trust_env=False`）；访问模型服务要走系统代理。

## 1. 专家目录（agent id → 显示名 → 工位）

| agent_id | 显示名 | 工位 | 头像 |
|---|---|---|---|
| material | 资料专家 | 查数 | Team-3 |
| finance-analyst | 财务分析专家 | 分析 | Team-5 |
| fin-insight | 财务洞察专家（另一团队发布，和财务分析专家竞争同一工位） | 分析 | Team-4 |
| risk-analyst | 风险分析专家 | 分析 | Team-6 |
| capital-analyst | 资本分析专家 | 分析 | Team-6 |
| chart | 图表专家 | 图表 | Team-5 |
| visualizer | 可视化专家（图表工位的替补） | 图表 | Team-4 |
| writer | 写作专家 | 写作 | Team-3 |
| numeric-checker | 数值核验员 | 核验 | Team-6 |
| citation-checker | 引用核验员 | 核验 | Team-5 |
| editor-in-chief | 主编 | 主编 | Team-4 |
| disclosure-officer | 披露专家 | 披露（不在六工位内） | Team-2 |
| customer-data | 客户资料专家（数据管理部发布；按调用者的数据范围查对公客户台账，见第 8 节） | 查数 | Team-2 |

头像名对应 WorkSwarm 前端 `src/assets/Team-*.svg`，取值等于 WorkSwarm 团队区按 member_name 算出的头像（`Team-{2 + h % 5}`，h 为把 `-` 换成 `_` 后的 `h = h*33 + c` 哈希，见 `utils/teamMemberAvatar.ts`）：团队区不读卡片里的头像，两处一致飞入时才不换脸。工位顺序：查数 → 分析 → 图表 → 写作 → 核验 → 主编。

## 2. AgentCard（RDC 登记内容）

- `name` 必须等于 agent_id（RDC 强制）。`description` 是一句中文职责说明。
- `skills[]`：每项 `{id, name, description, tags}`，`name` 是卡片上「能完成的任务」的芯片文字；`tags` 里放 `station:<工位>`。
- `capabilities.streaming = true`；`capabilities.extensions` 里一项 `uri = "urn:expert-bus:profile:v1"`，`params = {display_name, avatar, category, stream_profile: "expert-bus/stream/v1", publisher}`。
- RDC 的 `region` 字段填机器名（节点代理的 `name`）。

## 3. 流事件（专家 → 调用方，A2A SSE）

见 `experts/expertbus_expert/stream_profile.py`。补充：
- 第一条事件固定为 `{"type":"phase","name":"start","instance":<instanceId>,"machine":<机器名>}`。
- 工具名用小写下划线（`query_metrics`、`get_page`、`compose_table`、`render_chart`、`check_numbers`、`check_citations`）。
- 最终产物：artifact `answer`，text part 为正文；data part `{"type":"result", ...}` 为结构化结果（指标表、引用、核验结论等）。
- 调用方请求：A2A `SendStreamingMessage`，message 的 text 为任务说明；`message.metadata` 可带 `{session, team, member, task_id, upstream}`，专家不得依赖它。

## 4. expert-bus 服务 HTTP（base `http://127.0.0.1:18300/api`）

JSON，UTF-8。时间用 ISO8601 + 毫秒，持续时间用秒（float）。

- `GET /overview` → `{bus:{status:"running", heartbeat_interval_s:8}, machines:int, instances_online:int, expert_types_online:int, heartbeat:[{t, count}]}`（最近 120 秒每秒一点，用于心跳曲线）
- `GET /machines` → `[{id, name, address, region, cpu, mem, latency_ms, connected, last_seen_s, instances:[{agent_id, instance_id, display_name, avatar, state}]}]`；`state ∈ queued|spawning|loading|registering|heartbeat|online|offline|failed`
- `GET /experts` → `[{agent_id, display_name, avatar, category, description, publisher, stations:[...], tasks:[{id,name,description}], online:int, total:int, instances:[{instance_id, machine, last_heartbeat_s, busy, current:{session_id, task_title}|null}]}]`；`total` = 曾登记过的实例数（含离线）
- `GET /experts/{agent_id}` → 同上单项
- `POST /launch` `{agent_id, machine_id, count}` → `{job_id}`；`GET /launch/{job_id}` → `{job_id, agent_id, machine_id, phases:[{phase, at}], state}`
- `POST /connect` `{url}`（对方 agent-card 地址）→ `{agent_id, instance_id}`：读卡后代为登记并持续心跳，直到对方健康检查失败
- `GET /events`（SSE）→ `event: <kind>`，`data: <json>`；kind：`instance.online`、`instance.offline`、`instance.heartbeat`、`launch.phase`、`machine.update`、`team.saved`、`explore.event`、`check.event`
- 专家团：`GET /teams`、`GET /teams/{id}`、`POST /teams`（由 `save_team` 调用）、`DELETE /teams/{id}`；团结构：`{id, name, description, created_at, source:"loop-forest", stations:[{station, members:[{agent_id, display_name, avatar, reason, card_digest}]}]}`
- 探索：`POST /explore` `{goal, stations?}` → `{run_id}`；`GET /explore/{run_id}` → `{run_id, state, stations:[{station, branch_id, state, candidates:[{agent_id, display_name, avatar, online, total, load, trial:{score, note}|null, decision:"chosen"|"rejected"|"pending", reason}]}], roster:[...]|null}`
- 就绪检查：`POST /teams/{id}/check` → `{check_id}`；`GET /checks/{check_id}` → `{check_id, team_id, state, stations:[{station, members:[{agent_id, display_name, avatar, status:"checking"|"ready"|"offline"|"changed"|"replaced", replacement:{agent_id, display_name, avatar, machine, reason}|null}]}], roster:[...]|null}`；`POST /checks/{check_id}/apply` `{mode:"once"|"update"}`
- 成员插件用：`GET /resolve/{agent_id}` → `{online:int, instances:[...]}`（只用于提示和换实例判断；真正的调用由 Gateway 选实例）

### 4.1 补充（服务实现后确认）

- `explore.event`（SSE，均带 `run_id`、`seq`）：`run.start {goal, stations, explorer}` → `station.start {station, branch_id}` → `candidate {station, branch_id, candidate}` → `trial.start {station, branch_id, agent_id, question}` → `trial.done {station, branch_id, agent_id, trial, instance, machine}` → `decision {station, branch_id, agent_id, decision, reason}` → `station.done {station, branch_id, state, chosen:[agent_id]}` → `run.done {state, roster}`。
- `check.event`（均带 `check_id`、`seq`）：`check.start {team_id, stations}` → `member {station, agent_id, status, online, machine, detail}`；离线工位先 `branch.start {station, branch_id, replacing}`，再走一遍上面的 explore 事件类型，最后 `member {..., status:"replaced", replacement}`；结束 `check.done {state, roster, pending_decision}`，应用后 `check.applied {mode, team_id}`。
- 卡片从 `<meta name="expert-bus-base">` 取服务地址；`GET /api/cards/{name}` 可在浏览器里直接预览卡片。
- `POST /api/activity` `{instance_id, busy, session_id, task_title}`：成员插件开始/结束一轮时上报，是 `busy`、`current`、`load` 的唯一来源。
- `POST /api/stop` `{agent_id, machine_id}` 停实例。
- `card_digest` 计算时去掉 `supportedInterfaces`（各实例地址不同）。
- 心跳精确时间只对节点代理拉起或 `/connect` 接入的实例可用；其他实例的「最近心跳」= 最近一次在 RDC 看到。
- 节点代理按自己的 `--ports` 范围分配端口（远端经反向隧道时不冲突）。
- `total`：同一台机器上新登记的实例顶替该专家已离开这台机器的旧实例（重启不累加）；没有后继的离线实例仍计入（停掉的图表专家显示 0/1）。
- `DELETE /teams/{id}` 发 SSE `team.deleted {team_id}`。
- 招募官（Loop Forest）的运行由服务镜像成同样的事件：`trial.start` 取自招募官 trace 的「试答 <agent_id>：…」，问题用 `trials.json`，并保证在该候选的 `trial.done` 之前；局部重探向 `POST 18310/api/explore` 显式传 `seat`（离线成员 agent_id）和 `exclude`（团里其他成员）。

## 5. 节点代理协议（节点代理 → 服务）

- `POST /api/nodes/heartbeat` `{node_id, name, address, region, cpu, mem, latency_ms, instances:[{agent_id, instance_id, port, pid, state}]}`，每 3 秒一次 → `{commands:[{id, kind:"launch"|"stop", agent_id, port, count}]}`
- `POST /api/nodes/{node_id}/jobs/{job_id}/events` `{phase, detail}`；阶段与时序：`queued`（收到命令）→ `spawning`（进程已起）→ `loading`（专家宿主输出 starting 到 serving 之间：加载模型和工具）→ `registering`（serving 到 registered）→ `heartbeat`（registered 到第一次 heartbeat 成功）→ `online`；失败为 `failed` + detail。
- 节点代理拉起专家：`python -m expertbus_expert.host --role <agent_id> --port <port> --advertise-host <Gateway 可达的地址> --machine <name> --bus <expert.json>`，按宿主 stdout 的 JSON 行（state 字段）推进阶段。

## 6. 给团队负责人的 MCP 工具（服务 `/mcp`）

工具返回的 `_meta.ui.resourceUri` 指向卡片；卡片是单文件 HTML（`text/html;profile=mcp-app`），`_meta.ui.csp.connectDomains` 包含 `http://127.0.0.1:18300`，卡片自己拉 `/api/explore/{id}` 或 `/api/checks/{id}` 和 `/api/events` 做实时动画。

| 工具 | 参数 | 返回 | 卡片 |
|---|---|---|---|
| `explore_team` | `goal` | `{run_id}`，立即返回 | `ui://expert-bus/explore`：探索树、候选、落工位、「保存为专家团」 |
| `wait_team` | `run_id` | `{roster:[{station, agent_id, display_name, reason}]}`，阻塞到探索结束 | 无 |
| `save_team` | `run_id, name` | `{team_id}`（卡片按钮调用，visibility 含 `app`） | 无 |
| `check_team` | `team, goal?` | `{check_id}`，立即返回；`team` 可以是团 id、`eb-<团 id>` 或团名，`goal` 是用户原话，写进任务说明 | `ui://expert-bus/readiness`：就绪逐行、离线、局部重探、「仅本次 / 更新专家团」 |
| `wait_check` | `check_id` | `{roster:[...]}` | 无 |
| `apply_check` | `check_id, mode` | `{ok}`（卡片按钮调用） | 无 |

拿到 roster 后，团队负责人用原生 `spawn_teammate`：`member_name = agent_id`，`display_name = 显示名`，`cli_agent = "agentbus"`，`desc` 写工位和任务。

`wait_team` / `wait_check` 的返回在 `roster` 之外带上派工方案（`plan.py`），负责人照抄：
- `spawn`：`[{member_name, display_name, cli_agent:"agentbus", desc}]`；
- `tasks`：`[{task_id, title, assignee, depends_on, content}]`，一次 `create_task(tasks=…)`。`task_id` = `<data|ana|chart|draft|check|final>-<agent_id>`，依赖：查数 → 分析（每位分析专家一个，并行）→ 图表 → 写作（也依赖全部分析）→ 核验（两个并行）→ 主编；
- `say`：开工前那一句；`next`：怎么用以上三项。

卡片 → 宿主（需要 WorkSwarm 补丁）：`ui/notifications/member-anchors` `{members:[{member_name, rect:{x,y,w,h}}]}`，rect 是卡片 iframe 内坐标；宿主在这些成员 spawned 时从锚点飞到成员列表。

## 7. WorkSwarm 侧

- 第三方成员 provider 名 `agentbus`（wheel，entry point 组 `openjiuwen.harness_providers`）。member_name 即 agent_id；每轮经 Gateway `SendStreamingMessage` 调 `/a2a/agents/{agent_id}`，把第 3 节事件映射为思考（REASONING 通道）、工具卡（ItemLifecycle STARTED/COMPLETED）、正文（ANSWER 通道）；回合结束以成员身份完成任务（`OPENJIUWEN_TEAM_JOIN` + ExternalTeamClient）。流中断或实例掉线：等待 ≤15 秒让 RDC 剔除后重试一次（Gateway 会选到别的在线实例），并输出一行「实例 X 离线，已切到 Y」。
- 在线状态事件（需要 WorkSwarm 前端补丁）：WS 事件 `team.member.presence`，`{member_name, online:bool, instances:int, machine:str}`，由插件后端（Gateway 进程内）订阅服务 `/api/events` 后广播；前端按 member_name 在头像右下角画点。
- 插件 `expert-bus` 只贡献「专家管理 → 在线专家」页签（补丁 c 的 `agent-management:` 槽位），不占导航栏；新连上的客户端在 2 秒内单独收到一份在线状态快照。
- 成员把专家的正文写进团队共享产物目录（`<team-context>` 里的「最终产物目录」）：`<task_id>-<agent_id>.md`，完成说明第一行是这个路径。
- 原生专家团：每个保存的团同步成 agent_group 包 `eb-<团 id>`（插件经 Agent Server 的 `agent_groups.import_local / uninstall`，启动时和 `team.saved` / `team.deleted` 时；WS 方法 `plugin.expert_bus.sync_groups` 手动重同步）。包里只有 `leader` 模板，AGENT.md 写明先 `check_team(team=<团 id>)`。成员不做模板：这个 WorkSwarm 绑定专家团时会在 `build_team` 把成员模板预建成名册（调度模式下也一样），成员会先于就绪检查出现、离线的换不掉，而且多数按本地模型成员启动而不是 agentbus。`native_groups.build(with_members=True)` 仍能生成成员模板（`runtime = {provider_name: agentbus, config.env.EXPERT_AGENT_ID: <agent_id>}`），留给不预建成员的宿主。
- 负责人第一轮只看得到身份段和工具列表（团队准则随 `build_team` 的结果才到），所以服务把已保存的专家团（名称、团 id、`eb-` 包名、描述）写进 `check_team` 的说明，`explore_team` 的说明写明「只有没有合适的已保存专家团时才调用」；保存、更新、删除专家团时即时刷新。
- 插件页的「使用该专家团 / 重新探索」在宿主里开新的集群模式会话：派发宿主事件 `jiuwen:new-conversation {mode:"team", skillName:"expert-team", suffixText}`（输入框里是技能 chip 加请求文字，用户补全后发送）。

## 8. 调用者身份（同一位专家，不同的人用）

- **谁在用**：调用 Gateway 时 `Authorization` 必须是**用户本人**的登录令牌，`X-User-ID` 是令牌主体（`sub`）。RDC 向身份提供方（Keycloak）核验令牌，主体和 `X-User-ID` 不一致就拒绝（`AUTH_INVALID`），所以服务账号不能替别人声明身份。
- **能不能用**：RDC 按用户在 Agent Bus 上的角色判定能否调用目标专家（角色 → 专家，`busctl users` 按 `bus/demo_users.json` 设置）。没有角色的用户在 Gateway 被拦下（`CALLER_NOT_AUTHORIZED`，阶段 `USER_ADMISSION`），请求到不了专家。RDC 只接受给已登记的专家授权：专家先上线，再跑 `busctl users`。
- **Gateway 转给专家的头**：`x-user-id`、`x-origin-authorization`（`Bearer <用户本人令牌>`）、`x-trusted-context`（base64url JSON + `.none`，Agent Bus 0.1.3 **不签名**）。专家不直接信这三个头：专家端口可以绕过 Gateway 访问，上下文也没有签名。
- **专家核验**（`experts/expertbus_expert/caller.py`）：声明 `requires_caller` 的角色，宿主在开工前拿转来的头调 RDC `POST /v2/authorization/invocations:check`（`targetAgentIds=[自己]`，不需要专家自己的凭据），得到核验过的 `userId`、用户角色和准入结果；缺头、核验不过、不准入、RDC 不可达一律拒绝任务（`TASK_STATE_REJECTED`，文本以错误码开头，不含 `BUSY`，成员插件不会重试）。登录名取自这枚已核验令牌的 `preferred_username`。
- **数据范围归专家**：给多少数据是专家所属部门的业务规则，写在专家自己的数据里（`experts/data/customers.json` 的 `scopes`：`risk-manager` 全分行，`customer-manager` 本人管户，其余角色看不到任何行）。不在范围内的行在拼答案之前就被去掉；问到范围外的指定客户，只回「查不到或不在你的数据范围内」，不透露客户是否存在。
- **WorkSwarm 侧用谁的令牌**（`workswarm/provider/agentbus_harness/a2a.py`）：设了 `AGENTBUS_USER_LOGIN`（`busctl.py login <用户名>` 写的登录文件：`token_url, client_id, refresh_token, username, user_id`，权限 600）时，成员调用专家带这个人的令牌，`X-User-ID` 取令牌的 `sub`；令牌提前 30 秒刷新，换下来的刷新令牌写回文件；登录失效报 `LOGIN_EXPIRED`，**不退回服务账号**。没设时照旧用服务账号（第 7 节），这时需要按人给数据的专家会在 Gateway 被拒（`CALLER_NOT_AUTHORIZED`）。`workswarm/env/start.sh` 在 `.local/bus/login.json` 存在时自动导出它。
- **一个 WorkSwarm 一个人**：登录文件按 WorkSwarm 实例配置，适合个人版（源码运行、单用户）。企业版一个实例服务多人，要按会话取发起人的令牌：WorkSwarm 企业版每条用户请求带 `X-User-Token`，但成员常驻、只拿得到被拉起时的上下文快照，后端也不续期这个令牌，需要在 WorkSwarm 里按会话登记最新令牌再给成员读，未做。
- **验证**：`bus/smoke_identity.py` 在真实总线上跑 8 种情况（三个用户经 Gateway、服务账号冒充、服务账号自身、三种绕过 Gateway 直连专家）；`workswarm/provider/tests/integration/test_real_user_login.py` 用真实成员插件和登录文件跑王敏、李强、实习生和服务账号。

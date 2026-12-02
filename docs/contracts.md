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

| agent_id | 显示名 | 工位 | 能力（9.1） | 负责团队 | family | 头像 |
|---|---|---|---|---|---|---|
| material | 资料专家 | 查数 | report.metrics@1 | 数据管理部 | material | Team-3 |
| finance-analyst | 财务分析专家 | 分析 | analysis.finance@1 | 财务部 | finance-analyst | Team-5 |
| fin-insight | 财务洞察专家（另一团队发布，和财务分析专家竞争同一工位） | 分析 | analysis.finance@1 | 洞见数据工作室 | fin-insight | Team-4 |
| risk-analyst | 风险分析专家 | 分析 | analysis.risk@1 | 风险管理部 | risk-analyst | Team-6 |
| capital-analyst | 资本分析专家 | 分析 | analysis.capital@1 | 资产负债管理部 | capital-analyst | Team-6 |
| chart | 图表专家 | 图表 | chart.render@1 | 金融科技部 | chart | Team-5 |
| visualizer | 可视化专家（图表工位的替补） | 图表 | chart.render@1 | 数字化运营部 | visualizer | Team-4 |
| writer | 写作专家 | 写作 | report.write@1 | 办公室 | writer | Team-3 |
| report-writer | 报告撰写专家（另一部门发布，和写作专家竞争 report.write@1） | —（只按能力选） | report.write@1 | 战略研究部 | report-writer | Team-3 |
| numeric-checker | 数值核验员 | 核验 | check.numeric@1 | 财务部 | numeric-checker | Team-6 |
| numeric-checker-v2 | 数值核验员（第 2 版） | —（只按能力选） | check.numeric@1 | 财务部 | numeric-checker | Team-6 |
| citation-checker | 引用核验员 | 核验 | check.citation@1 | 内控合规部 | citation-checker | Team-5 |
| editor-in-chief | 主编 | 主编 | report.edit@1 | 办公室 | editor-in-chief | Team-4 |
| disclosure-officer | 披露专家 | 披露（不在六工位内） | 无（目录里没有披露能力，核对会标出问题） | 董事会办公室 | disclosure-officer | Team-2 |
| customer-data | 客户资料专家（按调用者的数据范围查对公客户台账，见第 8 节） | 查数 | customer.overdue@1、customer.profile@1 | 数据管理部 | customer-data | Team-2 |
| credit-records | 信贷记录专家（老系统加一层 A2A 接口，`experts/legacy_credit/`，经 `POST /api/connect` 接入；数据范围同第 8 节） | —（只按能力选） | credit.history@1 | 信贷管理部 | credit-records | Team-3 |

头像名对应 WorkSwarm 前端 `src/assets/Team-*.svg`，取值等于 WorkSwarm 团队区按 member_name 算出的头像（`Team-{2 + h % 5}`，h 为把 `-` 换成 `_` 后的 `h = h*33 + c` 哈希，见 `utils/teamMemberAvatar.ts`）：团队区不读卡片里的头像，两处一致飞入时才不换脸。member_name 是 family（9.2），所以 numeric-checker-v2 的头像按 `numeric-checker` 算，和 v1 相同。工位顺序：查数 → 分析 → 图表 → 写作 → 核验 → 主编。工位为「—」的专家名片不带 `station:` 标签，旧的六工位流程看不到它们。

联系方式（profile `contact`）按负责团队取，见 `experts/expertbus_expert/roles/__init__.py` 的 `CONTACTS`（虚构地址）。

## 2. AgentCard（RDC 登记内容）

- `name` 必须等于 agent_id（RDC 强制）。`description` 是一句中文职责说明。
- `skills[]`：每项 `{id, name, description, tags}`，`name` 是卡片上「能完成的任务」的芯片文字；`tags` 里放 `station:<工位>`。
- `capabilities.streaming = true`；`capabilities.extensions` 里一项 `uri = "urn:expert-bus:profile:v1"`，`params = {display_name, avatar, category, stream_profile: "expert-bus/stream/v1", publisher}`。
- RDC 的 `region` 字段填机器名（节点代理的 `name`）。
- **9.2 新字段的落地**（`experts/expertbus_expert/host.py` 的 `profile_params`）：
  - `skills[]`：`id` 是能力编号，`name` 取目录里的名字（`roles/__init__.py` 的 `CAPABILITIES`，与 `service/capabilities.json` 一致，专家测试会比对）；`description` 是这位专家怎么做这项工作。六工位流程里的专家每项技能仍带 `station:<工位>`，其余专家 `tags` 为空（JSON 里不出现 `tags` 键）。
  - profile `params` 新增 `owner`（与 `publisher` 相同）、`family`（缺省等于 agent_id）、`contact`（负责团队的联系地址）、`max_concurrency`（这个实例的并发槽数，取宿主 `--max-concurrency`；protobuf Struct 存数字，JSON 里是 `1.0` 这样的浮点数，读的一方按整数用）。
  - 名片 `version`：第一个版本 `1.0.0`，numeric-checker-v2 为 `2.0.0`。
  - 卡片摘要（`card_digest`）包含这些字段，所以同一专家的各实例要用相同的 `--max-concurrency`，否则会被当成名片变了。
- **调用关联**：专家宿主核验调用者时把这次调用的 A2A `contextId` 作为 `conversationId` 交给 RDC（`invocations:check`），专家侧的核验记录和 Gateway 的记录在 `authz_audit` 里是同一个 `conversation_id`（9.7）。

## 3. 流事件（专家 → 调用方，A2A SSE）

见 `experts/expertbus_expert/stream_profile.py`。补充：
- 第一条事件固定为 `{"type":"phase","name":"start","instance":<instanceId>,"machine":<机器名>,"model":<模型名>}`。`model` 是专家这次用的模型（`--model`、`EXPERT_MODEL` 或 `models.env` 的 `MODEL_NAME`），不用模型的角色为空串；成员插件把它记进正式结果，卡片的节点记录显示它。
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
- `GET /events`（SSE）→ `event: <kind>`，`data: <json>`；kind：`instance.online`、`instance.offline`、`instance.heartbeat`、`launch.phase`、`machine.update`、`team.saved`、`explore.event`、`check.event`、`plan.event`（见 4.2）
- 专家团：`GET /teams`、`GET /teams/{id}`、`POST /teams`（由 `save_team` 调用）、`DELETE /teams/{id}`；团结构：`{id, name, description, created_at, source:"loop-forest", stations:[{station, members:[{agent_id, display_name, avatar, reason, card_digest}]}]}`。两个 `GET` 另附 `graph:{rows}`：这份名单得到的编排图（4.2 视图的 `rows`，节点都是 `pending`、没有 `online`/`record`），按名单算出、不存盘；工位不在六个之内时 `rows` 为空。插件的专家团详情据此画图。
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

### 4.2 编排图与正式结果（`service/expertbus_service/runs.py`）

服务是编排图和正式结果的唯一保存方。团队负责人建的任务板只是待办清单：每一步能不能执行、专家收到什么说明、结果以哪份为准，都由服务判定。服务是单进程，每次改动在事件循环里一次做完、写盘后才回复，不需要租约。

**接口**（base 同上；`POST /plans/...` 都返回视图；出错时 HTTP 状态取自 `PlanError`，`detail` 是原因）

| 接口 | 说明 |
|---|---|
| `GET /plans/source/{run_id 或 check_id}` | 探索结束（`done` 且有名单）或就绪检查结束（不在 `running` 且有名单）后，第一次请求时生成编排图，同一来源总是同一张图；返回视图。来源没结束 409，来源不存在 404 |
| `GET /plans/{plan_id}` | 视图 |
| `POST /plans/{plan_id}/confirm` | `proposed` → `confirmed`，在 `confirmations[]` 记一次 `{at, digest, reason:"confirm"}`（`digest` 是图形状的摘要）；其他状态下调用无副作用 |
| `POST /plans/{plan_id}/pause` · `resume` | 置 `paused`；`proposed`、`ready`、`delivered`、`stopped` 时 409。暂停只拦还没开工的节点（判定 `wait/paused`，节点显示 `held`），已发出的调用照常做完 |
| `POST /plans/{plan_id}/review` `{decision: "continue"\|"stop"}` | 只在审阅节点处于 `review` 时可用，否则 409；`decision` 取值不对 400 |
| `POST /plans/{plan_id}/approve` | 只在 `ready` 时可用；写 `report.approved_at` 和 `report.approved_digest`（等于报告摘要），转 `delivered`；已交付时原样返回 |
| `POST /plans/{plan_id}/swap` `{node_id, agent_id}` | 只对 `offline` 节点；把原专家所有还没有正式结果的节点换成新专家（任务板上的执行人不变，判定 `run` 里的 `agent_id` 是新专家），记一次确认 `reason:"swap <旧> -> <新>"`。按下按钮就是重新确认 |
| `GET /plans/{plan_id}/report` | `text/markdown` 附件 `<plan_id>.md`：最终稿（有修订稿用修订稿）+ `## 主编定稿意见`；主编没完成时 404 |
| `POST /claims` `{task_id, member, wait_s}` | 判定，见下。`wait_s` 默认 20、上限 25：判定为 `wait` 时最多挂起这么久，期间图一有变化就重新判定 |
| `POST /calls/{call_id}/remote` `{remote_task_id, instance, machine}` | 拿到远端任务号立即上报 → `{ok:true}` |
| `POST /calls/{call_id}/querying` | 开始查询原调用 → `{ok:true}`；调用和节点转 `querying` |
| `POST /calls/{call_id}/lost` `{reason}` | 调用没拿到结果就结束了，见「断线」 |
| `POST /calls/{call_id}/commit` `{text, result, instance, machine, model, elapsed_s}` | 提交正式结果 → `{ok:true, board:[...]}`。这一步已有另一次调用的正式结果时 → `{ok:false, duplicate:true, text, result, board}`，以已有的为准；调用已是 `lost` / `unknown` 时 409 |

SSE `plan.event` `{plan_id, kind, node_id?, agent_id?}`，`kind ∈ proposed | confirmed | paused | resumed | review.continue | review.stop | delivered | swapped | node | call`。卡片收到后重新拉视图。

**视图**

```
{plan_id, state, paused, goal, confirmed_at, source:{kind:"explore"|"check", id},
 rows:[{key, label, cond, active, nodes:[node]}],
 taken:{fail, pass, refail, repass},
 review:{decision:null|"continue"|"stop", at?, issues:[{agent_id, rule, name, text, detail}]}|null,
 report:{title, digest, chars, open_issues, at, approved_at?, approved_digest?}|null}
node = {id, member, agent_id, display_name, avatar, state, active, issues, online, title,
        inputs:[node_id], replacement:{agent_id, display_name, avatar}|null, record?}
record = 有正式结果时 {instance, machine, model, elapsed_s, attempt, reused}；只有调用时 {attempt, instance, machine}
```

- `rows` 自上而下：`data` 查数、`ana` 分析、`chart` 图表、`draft` 写作、`check` 核验、`revise` 修订、`recheck` 复核、`review` 审阅、`final` 主编；没有节点的行不出现。`cond` 标出修订、复核、审阅三条条件行，只在核验不通过时执行。
- `state`（图）：`proposed` → `confirmed` → `running` →（`review`）→ `ready` → `delivered`；用户选「停止」时为 `stopped`。
- `state`（节点）：`pending`、`running`、`querying`、`done`、`skipped`、`held`、`offline`、`unknown`、`review`、`stopped`。`issues` 是核验 / 复核节点的问题数（通过为 0）；`member` 是任务板上的执行人（换人后不变），`agent_id` 是实际调用的专家；`online` 是专家在线实例数（审阅节点为 `null`）；`replacement` 是 `offline` 节点可换的同工位在线专家。

**编号与存盘**

- `plan_id` = `g` + `sha1(run_id 或 check_id)` 的前 6 位十六进制。
- 节点号 = `<行>-<agent_id>`，行取 `data`、`ana`、`chart`、`draft`、`check`、`revise`、`recheck`、`final`（如 `draft-writer`、`final-editor-in-chief`）；审阅节点固定为 `review`，执行人是用户（`agent_id = "user"`）。
- 任务板的任务号 = `<plan_id>-<节点号>`。
- 每张图一个文件 `<state_dir>/plans/<plan_id>.json`，先写 `.<plan_id>.json.tmp` 再改名；服务启动时读回全部 `g*.json`。

**图的形状**（按名单算出，确认后不变）：每行依赖上一行的全部节点；写作还依赖全部分析；主编依赖全部核验。条件行：修订（写作专家）依赖全部核验，每位核验员的复核依赖修订，审阅依赖全部复核；分支触发后主编也要等全部复核。

**判定**（`POST /claims` 的返回，除 `not_in_graph` 外都带 `plan_id`、`node_id`；按下表从上到下判断）

| decision | 何时 | 其他字段 |
|---|---|---|
| `reject` | `not_in_graph`（任务号不在任何图上，或是审阅节点）、`not_assignee`（`member` 不是这一步的执行人）、`unconfirmed`（图还没确认）、`stopped`（用户已停止）、`branch_not_taken`（条件行没有触发） | `reason, message` |
| `reuse` | 这一步已有正式结果（重启后、重复通知时）；第一次复用记 `reused` | `text, result` |
| `query` | 有一次没结束的调用，且报过远端任务号 | `call_id, attempt, agent_id, remote_task_id, instance` |
| `wait` | `upstream`（`waiting_for` 列出缺的上游节点）、`review`（主编等用户审阅）、`paused`、`offline`（专家没有在线实例；节点转 `offline` 并算出 `replacement`） | `reason` |
| `run` | 以上都不是：新建一次调用，节点转 `running`，图转 `running` | `call_id, attempt, agent_id, title, brief` |

`brief` 由服务从正式结果拼出，不读任务板上的内容：普通工位是本工位说明加上游交付（正文和结构化结果）；核验 / 复核是说明加最新稿（有修订稿用修订稿）；修订是说明、第一轮核验意见和初稿；主编是说明、核验结论（分支触发时用复核结论）、用户选「继续汇总」时的未解决问题，以及最新稿。

**断线**（`POST /calls/{call_id}/lost` 的 `reason`）

- `not_started` / `instance_gone` / `remote_failed`：原调用不可能再出结果。调用记 `lost`，节点回 `pending`，返回重新判定的结果，通常是 `attempt` 加 1 的新 `run`。
- `unknown`：原调用可能还在执行。调用和节点记 `unknown`，返回 `{decision:"stop", reason:"unknown", message}`，不再发新的调用。
- 调用已经结束：`{decision:"reject", reason:"closed", message}`。
- 已知窗口：调用已发出、还没报远端任务号时有人重新判定，服务把它当作没发出（记 `lost`）并给新的 `run`。这个窗口通常不到 1 秒。

**核验结论与分支**

- 结论直接取核验专家的结构化结果 `result.checks.*.rules[]`（专家进程里的确定性规则 N1–N7、C1–C2），服务不重算。没有任何规则结果按不通过处理。问题数 = 各个 `fail` 规则的 `failed` 之和（每条至少算 1）。
- 第一轮任一核验不通过：激活修订和全部核验员的复核。之后每次 `commit` 返回的 `board` 列出这些条件任务 `{task_id, title, content, assignee, depends_on, depended_by:[主编任务号]}`，由提交核验的成员插件插进任务板。
- 第一轮全部通过：三条条件行记 `skipped`。
- 复核任一不通过：激活审阅（节点 `review`），图转 `review`，`review.issues` 汇总复核问题，主编的判定为 `wait/review`。用户选：
  - `continue`：审阅记 `done`，图回 `running`；主编说明里写入未解决的问题，`report.open_issues` 等于问题数，交付件不算通过。
  - `stop`：图转 `stopped`，之后的判定都是 `reject/stopped`，成员插件取消这条任务。
- 复核全部通过：审阅记 `skipped`。修订最多一轮。
- 主编提交后生成报告，图转 `ready`；用户在卡片上点「批准并交付」调 `approve`。

## 5. 节点代理协议（节点代理 → 服务）

- `POST /api/nodes/heartbeat` `{node_id, name, address, region, cpu, mem, latency_ms, instances:[{agent_id, instance_id, port, pid, state}]}`，每 3 秒一次 → `{commands:[{id, kind:"launch"|"stop", agent_id, port, count}]}`
- `POST /api/nodes/{node_id}/jobs/{job_id}/events` `{phase, detail}`；阶段与时序：`queued`（收到命令）→ `spawning`（进程已起）→ `loading`（专家宿主输出 starting 到 serving 之间：加载模型和工具）→ `registering`（serving 到 registered）→ `heartbeat`（registered 到第一次 heartbeat 成功）→ `online`；失败为 `failed` + detail。
- 节点代理拉起专家：`python -m expertbus_expert.host --role <agent_id> --port <port> --advertise-host <Gateway 可达的地址> --machine <name> --bus <expert.json>`，按宿主 stdout 的 JSON 行（state 字段）推进阶段。
- **遗留登记**：RDC 按实例登记的地址探测健康，没注销的登记会在同一端口又有进程监听时重新显示在线，调用会落到占着这个端口的别的专家。节点代理按端口记下宿主报的登记（`registered` 行的 `instance_id`，存在 `--state-dir`）：停实例时显式注销（宿主收到 SIGTERM 也会自己注销，RDC 对重复注销回 404，视为完成）；宿主没报 `deregistered` 就退出时由节点代理注销；在某个端口拉起新实例前先注销这个端口的旧登记。RDC 不可达时排队重试，节点代理重启后接着做。节点代理之外留下的旧登记（换了 state 目录、别的机器）它不知道，RDC 的实例列表也不列离线实例，只能用注册令牌按 agent_id 和 instance_id 删除。

## 6. 给团队负责人的 MCP 工具（服务 `/mcp`）

工具返回的 `_meta.ui.resourceUri` 指向卡片；卡片是单文件 HTML（`text/html;profile=mcp-app`），`_meta.ui.csp.connectDomains` 包含 `http://127.0.0.1:18300`，卡片自己拉 `/api/explore/{id}` 或 `/api/checks/{id}`、`/api/plans/...` 和 `/api/events` 做实时动画。

负责人分两轮：`wait_team` / `wait_check` 只交回编排图的 `plan_id` 和一句 `say`，这时不拉人、不建任务；用户在卡片上确认后，`start_plan` 才交回要拉入的成员和要建的任务。

| 工具 | 参数 | 返回 | 卡片 |
|---|---|---|---|
| `explore_team` | `goal, stations?` | `{run_id, explorer, next}`，立即返回 | `ui://expert-bus/explore`：探索、候选、落工位，结束后显示编排图 |
| `wait_team` | `run_id` | 阻塞到探索结束 → `{run_id, state, roster:[{station, agent_id, display_name, reason}], unfilled?, plan_id, say:"编排图已出，确认后开工。", next}`；没有名单时没有 `plan_id` 和 `say`，`next` 说明先启动专家；按步骤组队时 `unfilled` 列出每一步的原因，`next` 让负责人把原因转告用户（离线、未开通、未发布都可能） | 无 |
| `save_team` | `run_id, name, description?` | `{team_id}`（卡片按钮调用，visibility 含 `app`） | 无 |
| `check_team` | `team, goal?` | `{check_id, team_id, next}`，立即返回；`team` 可以是团 id、`eb-<团 id>` 或团名，`goal` 是用户原话 | `ui://expert-bus/readiness`：就绪逐行、离线、局部重探、「仅本次 / 更新专家团」，结束后显示编排图 |
| `wait_check` | `check_id` | `{check_id, state, roster, changes:[{station, agent_id, status, replacement}], plan_id, say:"全员就绪，编排图已出，确认后开工。", next}` | 无 |
| `start_plan` | `plan_id` | 用户确认后 → `{plan_id, spawn:[{member_name, display_name, cli_agent:"agentbus", desc}], tasks:[{task_id, title, assignee, depends_on, content}], say, next}`；确认前返回错误（`isError`），提示只回复「确认后开工」 | 无 |
| `apply_check` | `check_id, mode` | `{ok, mode, team_id}`（卡片按钮调用） | 无 |

- `next` 的文字在 `service/expertbus_service/plan.py`：`WAIT_CONFIRM`（等确认时只回复 `say` 并结束本轮）和 `NEXT`（`build_team` → 对 `spawn` 逐个 `spawn_teammate` → 一次 `create_task(tasks=…)` → 只回复 `say`；修订和复核由系统加入；主编完成后回复「主编汇总完成，待你在卡片上批准。」）。
- `spawn` 每项照抄给原生 `spawn_teammate`：`member_name = agent_id`，`cli_agent = "agentbus"`，`desc` 是工位和职责。
- `tasks` 只含非条件节点，`task_id` = `<plan_id>-<节点号>`，`depends_on` 同样换成任务号（4.2）。修订、复核由提交核验的成员插件插入，负责人不建。
- 编排图的按钮（确认开工、暂停 / 继续、换人、继续汇总 / 停止、批准并交付、下载）直接调 4.2 的 HTTP 接口，不经 MCP 工具。点「确认开工」后卡片发 `ui/message` `{role:"user", content:[{type:"text", text:"确认开工"}]}`，以用户消息唤醒负责人。

卡片 → 宿主（需要 WorkSwarm 补丁）：`ui/notifications/member-anchors` `{members:[{member_name, rect:{x,y,w,h}}]}`，rect 是卡片 iframe 内坐标；宿主在这些成员 spawned 时从锚点飞到成员列表。成员在确认后才拉入，所以锚点取编排图上节点的头像（同一成员有多个节点时取第一个，`member_name` 取节点的 `member`）：编排图出现时、点「确认开工」时各发一次，确认后 3 分钟内每次刷新视图再发一次（宿主的锚点 60 秒过期）。

## 7. WorkSwarm 侧

- 第三方成员 provider 名 `agentbus`（wheel，entry point 组 `openjiuwen.harness_providers`）。member_name 即 agent_id；每轮经 Gateway `SendStreamingMessage` 调 `/a2a/agents/{agent_id}`，把第 3 节事件映射为思考（REASONING 通道）、工具卡（ItemLifecycle STARTED/COMPLETED）、正文（ANSWER 通道）；回合结束以成员身份完成任务（`OPENJIUWEN_TEAM_JOIN` + ExternalTeamClient）。
- 团队任务只按确认后的编排图执行（4.2），成员插件每个任务按下面的顺序走：
  1. **先判定**：调专家前 `POST /api/claims {task_id, member, wait_s:20}`。`wait` 时继续问，每种原因只在对话里输出一行（`upstream` 等上游完成、`paused` 已暂停、`review` 复核仍不通过等用户审阅、`offline` 专家已下线等用户在卡片上换人）。`reject` 时本轮失败、不重试（错误码 `GRAPH_<REASON>`）；原因是 `stopped` 时先取消这条任务。`reuse` 时不调专家，直接用正式结果完成任务。
  2. **按服务给的说明调用**：`run` 时用判定里的 `brief` 和 `agent_id` 调专家，不用任务板上的任务内容；`message.metadata` 带 `{session, team, member, task_id}`。
  3. **报远端任务号**：流里一出现远端任务号（或实例变化）就 `POST /api/calls/{call_id}/remote`。
  4. **断线先查询**：流断开时，有远端任务号就先 `querying`，输出一行「连接中断，正在查询原调用，不会重做」，然后每 `probe_interval_s`（默认 1 秒）经 Gateway `GetTask`（`params:{id:<远端任务号>}`，Gateway 按任务号路由回原实例）读原调用，最长 `query_timeout_s`（默认 300 秒，环境变量 `AGENTBUS_QUERY_TIMEOUT_S`）。读到完成就用它的结果；远端任务以失败结束报 `remote_failed`；`GetTask` 出错且原实例已不在 `/api/resolve/{agent_id}` 的在线列表里报 `instance_gone`；一直没有结果报 `unknown`。没拿到远端任务号就断开报 `not_started`。判定为 `query` 时（之前的调用报过任务号）不发新调用，直接进入查询。
  5. **lost 之后**：`POST /api/calls/{call_id}/lost {reason}`。服务给出新的 `run` 且错误可重试时，等原实例离开注册表（≤ `failover_wait_s`，默认 15 秒）后按新的 `call_id` 和 `brief` 再发一次，每轮最多重发一次，换到别的实例时输出「实例 X 离线，已切到 Y」；服务给 `stop`（`unknown`）时本轮失败，不重发（错误码 `REMOTE_UNKNOWN`）。
  6. **提交正式结果**：`POST /api/calls/{call_id}/commit {text, result, instance, machine, model, elapsed_s}`。返回 `duplicate` 时改用服务给的正式结果。返回的 `board` 不为空时，先 `add_tasks`（成员身份的 `TeamTaskManager.add_graph`，一批原子写入；已在任务板上的跳过，所以两位核验员都提交时也只插一次；`depended_by` 让主编任务等复核），再完成自己的任务。
  7. **服务不可用时不执行**：服务没配置（`CONTROL_MISSING`）或请求失败、返回 4xx/5xx（`CONTROL_UNAVAILABLE`，可重试）时本轮失败，不退回按任务板直接调用。服务地址取 `service_url`（环境变量 `AGENTBUS_SERVICE_URL`，默认 `http://127.0.0.1:18300`）。
- 不在团队里的调用（没有 join 描述）不经服务：流中断或实例掉线时等待 ≤15 秒让 RDC 剔除后重试一次（Gateway 会选到别的在线实例），并输出一行「实例 X 离线，已切到 Y」。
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

## 9. 选专家的规约与动态编排（2026-11-24 起）

目标：任务按难易拆成几步，每一步按同一套规则选专家；规则只认平台测到的证据，模型只写理由；每次选人留记录，能重跑复查。未写到的行为沿用前面各节。

### 9.1 能力目录（`service/capabilities.json`，平台维护）

```json
{"version": "2026-11-24.1", "capabilities": [
 {"id": "customer.overdue@1", "name": "查逾期客户", "kind": "data", "owner": "数据管理部", "family": "customer-data"},
 {"id": "customer.profile@1", "name": "查客户资料", "kind": "data", "owner": "数据管理部", "family": "customer-data"},
 {"id": "credit.history@1", "name": "查历史审批记录", "kind": "data", "owner": "信贷管理部", "family": "credit-records"},
 {"id": "report.metrics@1", "name": "查年报经营指标", "kind": "data", "owner": "数据管理部", "family": "material",
  "note": "上市银行年报里的经营指标，不含对公客户"},
 {"id": "analysis.finance@1", "name": "财务分析", "kind": "process"},
 {"id": "analysis.risk@1", "name": "风险分析", "kind": "process"},
 {"id": "analysis.capital@1", "name": "资本分析", "kind": "process"},
 {"id": "chart.render@1", "name": "做图表", "kind": "process"},
 {"id": "report.write@1", "name": "写报告", "kind": "process"},
 {"id": "check.numeric@1", "name": "数值核验", "kind": "process", "check": true},
 {"id": "check.citation@1", "name": "引用核验", "kind": "process", "check": true},
 {"id": "report.edit@1", "name": "主编定稿", "kind": "process"}
]}
```

- **能力**：平台统一定义的一项工作，`id` = `<域>.<名>@<主版本>`。
- **两类**：`data`（取数据）只认 `family` 指定的那一族专家，不排名；`process`（加工数据）谁声明都行，按证据排名。
- `check: true` 的能力是核验步骤：不通过时按 4.2 触发修订、复核、审阅，被修订的是核验步骤所依赖的那一步。
- `note`（可选）：这项能力覆盖什么、不含什么，给拆步骤的人看；`explore_team` 说明里的能力表照登（`- <id> <name>（数据|加工|核验）：<note>`）。
- 目录改动（含改名、改说明）都换 `version`；选人记录记下当时的 `catalog_version`。

### 9.2 名片（在第 2 节之上新增）

- `skills[].id` = 能力编号，必须在目录里；`skills[].name` 用目录里的 `name`。`station:` 标签保留，只给旧的六工位流程用。
- profile 扩展 `params` 新增：`family`（专家族，默认等于 agent_id）、`owner`（负责团队，和 `publisher` 相同）、`contact`、`max_concurrency`；版本用名片的 `version`。
- **版本**：一族专家的第一个版本 agent_id = family；之后的主版本另行登记为 `<family>-v<主版本>`（如 `numeric-checker-v2`），显示名、头像沿用。团队里的成员名（member_name）始终是 family；编排图节点的 `agent_id` 是锁定的那一版（4.2 已支持节点 `agent_id` 与 `member` 不同）。
- **平台核对**（服务同步 RDC 名片时做）：能力编号都在目录里；`data` 能力只能由目录指定的 family 声明；`owner`、`version` 不为空。结果放进 `GET /experts` 每项的 `review: {ok, problems:[str]}`。核对不过的专家照常列出，但不能被选。
- `GET /experts` 每项在第 4 节字段之外还有：`family`（缺省等于 agent_id）、`version`、`owner`、`capabilities:[能力编号]`、`review`。

### 9.3 发起人身份

- **发起人**：发出任务的人，即这个 WorkSwarm 登录的用户（第 8 节：一个 WorkSwarm 一个人）。
- WorkSwarm 侧起一个本地 MCP 身份代理（`workswarm/env/mcp_auth_proxy.py`，`start.sh` 拉起，只监听 127.0.0.1）。WorkSwarm 配置里 expert-bus 的 MCP 地址指向它；它把请求和响应（含 SSE）原样转给服务 `/mcp`，只加一个头：`Authorization: Bearer <发起人的用户令牌>`（读 `AGENTBUS_USER_LOGIN`，用成员插件同一套续期逻辑）。没有登录文件时不加。
- 服务拿这个令牌问 RDC 核验（做法同 `experts/expertbus_expert/caller.py`），得到 `initiator = {user_id, username, roles}`；令牌只在这次运行里用于资格判定，不落盘、不写日志。
- 服务配置 `require_initiator`（默认 `false`）：为 `true` 时没有发起人就没有候选能过「已开通」一关；为 `false` 时「已开通」记 `unknown` 并视为通过（旧流程兼容），选人记录里写明。

### 9.4 选人：三关

对每一步（一项能力），候选 = 名片声明了这项能力的全部专家版本：

1. **资格**，三项都过才进入下一关：
   - `granted`：用发起人的令牌调 RDC `POST /v2/authorization/invocations:check`（`targetAgentIds=[agent_id]`），准入为允许；
   - `released`：名片核对通过（9.2），并且有验收成绩、`score ≥ 60`；
   - `online`：至少一个在线实例。
2. **证据**（只读，平台测得）：
   - `acceptance = {score, at, suite}`：验收成绩，存 `<state_dir>/acceptance.json`，键是 agent_id。`POST /api/acceptance/{agent_id}` 用该专家声明的每项能力的验收题（`service/trials.json` 按能力编号取，没有题的能力记 60 分「无标准答案」）、以服务账号经 Gateway 调用、按 `trials.py` 的规则判分后写入；一项能力有几道题取平均，专家的分数取各能力中最低的。发布新版本后跑一次，选人时不再现场考。
   - `runs = {calls, ok, avg_s, check_pass}`：服务按 agent_id 从 4.2 的调用记录统计：`calls` 调用次数、`ok` 拿到正式结果的次数、`avg_s` 平均耗时、`check_pass` 下游核验步骤对它产出的通过率（没有核验过为 `null`）。
3. **排名**（只对 `process` 能力）：同一族有几个版本都有资格时，只留最高版本（其余记 `superseded`）；再按 `acceptance.score` 降序 → `check_pass` 降序（`null` 排后）→ `ok/calls` 降序 → `avg_s` 升序 → `agent_id` 升序，取第一名。**负载不参与**。`data` 能力：取指定 family 有资格的最高版本，不排名；没有就这一步 `unfilled`，原因写清。

招募官（Loop Forest）按步分支，每个分支向服务取这一步的候选、三关结果和排名（`POST /api/selections/{run_id}/steps/{key}/rank`），只能写 `reason`。决定以规则为准；模型给的选择与规则不同时，记录里标 `model_overruled: true`。招募官不在时，服务内置的探索器走同样的规则，理由用模板句。

### 9.5 选人记录

- `GET /api/selections/{selection_id}`，`selection_id` = 探索的 `run_id` 或就绪检查的 `check_id`；存 `<state_dir>/selections/<selection_id>.json`，写法同 4.2（先写临时文件再改名）。
- 结构：

```
{selection_id, kind:"explore"|"check", at, goal, catalog_version,
 state:"running"|"done", notes:[str], explorer?,
 initiator:{user_id, username, display_name, roles}|null, require_initiator,
 steps:[{key, title, capability, capability_name, kind, family, owner, check, depends_on, duty,
         state:"pending"|"scanning"|"ranked"|"done"|"empty",
         candidates:[{agent_id, family, version, display_name, avatar,
                      gates:{granted:true|false|"unknown", released:bool, online:bool},
                      evidence:{acceptance:{score, at, suite}|null, runs:{calls, ok, avg_s, check_pass}},
                      review:{ok, problems:[str]}, instances:{online, total, load},
                      rank:int|null, decision:"chosen"|"rejected"|"superseded"|"ineligible", reason}],
         order:[agent_id], chosen:{agent_id, family, version, display_name, avatar}|null, unfilled:str|null,
         model_reason:str|null, model_overruled:bool}]}
```

- 记录层：`state` 在选人结束时转 `done`；`notes` 写下发起人缺失、令牌核验失败这类影响「已开通」一关的情况；`explorer` 是实际完成选人的探索器（`loop-forest` 或 `built-in`），结束时写入。
- `initiator.display_name`：发起人令牌（RDC 核验过的那一枚）里的 `name` 声明，没有时用 `given_name`、`family_name` 拼，再没有用 `username`。只给人看，判定只用 `user_id` 和 `roles`。
- 步骤层：`capability_name` 是目录里的 `name`；`family`、`owner` 只对 `data` 能力有值（目录指定的族和负责团队），`process` 为 `null`；`check` 是目录的 `check`；`state` 是这一步的进度；`order` 是规则的排名（`data` 只有选中的那一位）。
- 候选层：`review` 是 9.2 的名片核对；`instances` 是选人那一刻的在线实例数、曾登记实例数和忙碌占比（只展示，负载不参与排名）。
- 探索视图 `GET /explore/{run_id}` 和就绪检查视图在步骤模式下另有 `selection_id` 和 `steps`（同上面的步骤）；按分支的 `stations` / `branches` 每项带 `step`、`capability`、`capability_name`。SSE `run.start` 的 `steps` 每项是 `{key, title, capability, capability_name}`。
- `POST /api/selections/{selection_id}/replay` 用记录里的候选快照（三关结果、证据）重算排名 → `{same:bool, diff:[...]}`。
- 编排图视图（4.2）新增 `selection_id`；节点新增 `version`、`capability`、`step`。

### 9.6 按难易拆步骤

- MCP `explore_team(goal, steps?)`：`steps = [{key, title, capability, depends_on:[key], duty}]`，1～12 步，`key` 是 `[a-z][a-z0-9-]{0,23}`，依赖无环，`capability` 在目录里。不给 `steps` 时走旧的六工位流程（年报）。
- 拆法写进工具说明（团队负责人照做）：只要一项能力的任务只拆一步；要几个专业的，先取数据，再加工（能并行的不互相依赖），再写，最后核验；核验步骤用 `check` 能力，依赖被核验的那一步；`duty` 写这一步要交什么。
- 编排图按步骤生成：一步一行（`key`、`label` = `title`），按依赖排序；有核验步骤时在后面加修订、复核、审阅三条条件行（同 4.2）。节点号 = `<step key>-<member>`。`start_plan` 的任务一步一个，`content` = `duty` + 用户原话。
- `wait_team` 的 `roster` 每项增加 `step`、`capability`、`version`；保存专家团时连同 `steps` 一起保存，就绪检查按保存的步骤逐步重走三关。

### 9.7 调用和审计关联

- 成员插件每次调用在 A2A message 里带 `contextId = "eb-<plan_id>-<node_id>-<attempt>"`。Gateway 把它记为审计的 `conversation_id`（`authz_audit` 表）。
- `bus/busctl.py audit [--user 用户名] [--plan plan_id] [--limit N]`：只读查询 RDC 的 `authz_audit`，把 `user_id` 换成用户名，按时间列出：时间、人、专家、角色、放行/拒绝（原因码）、关联的编排图节点；带 `--plan` 时先打印这张图的选人记录摘要（每步候选、名次、选中谁、锁定版本）。不带 `--user` 时列全部用户。服务核验发起人令牌时问的探测目标（`expert-bus-initiator-probe`，从不登记，RDC 记为一次被拒的选人）不列出。

## 10. 能力契约（草案，2026-12-02，未实现）

目标：专家之间交接时，程序要读的部分用固定字段，不从一段话里找。契约挂在能力上，声明这项能力的专家都按它交付，所以换一位专家，交付格式不变。服务保存正式结果时按契约检查，不合格的不往下传。

现状（第 3 节、4.2）：调用方发给专家的是一段文字（`_brief` 把上游正文和 JSON 拼进去）；专家回正文 + 自由格式的 `result`；只有核验结论有固定格式（`checks.*.rules[]`）。

### 10.1 契约放在能力目录里

草案数据在 `service/capability_contracts.draft.json`（讲解片的快照模拟和插件页 `?mock=bank` 读它）；实现时并入 `capabilities.json` 每项能力的 `contract` 字段。

```
contract = {version, input:[field], output:[field], rows?: true}
field    = {key, label, type: string|number|integer|date|enum, unit?, values?, required?: bool（缺省 true）, source?}
```

- `source`：这个字段的权威出处名（如「对公贷款台账」）。交付时每个字段的值都带具体出处 `{name, as_of}`。
- `rows: true`：交付是多行（如查逾期客户，每户一行），每行都按 `output` 的字段。
- 改动规则：加选填字段算兼容，契约 `version` 次版本加一；改字段、删字段、选填改必填，能力升主版本（`@1` → `@2`），新旧并存，沿用 9.2 的版本做法。
- 哪些字段写进契约：有程序要读的（下游专家的确定性代码、服务的规则、审计）才写；只给人或模型看的留在正文。

### 10.2 交付

专家最终产物不变（artifact `answer`：text part 正文 + data part `{"type":"result", ...}`），`result` 里加：

```
{"capability": "<能力编号>", "fields": {<key>: {"value": ..., "source": {"name", "as_of"}}}, "uses": [{"step", "fields": [<key>]}]}
```

`rows: true` 的能力，`fields` 换成 `rows: [{<key>: {...}}]`。`uses` 是这一步取用了哪一步的哪些字段（下游专家声明）。

### 10.3 检查

服务在 `POST /calls/{call_id}/commit` 时，按这一步能力的契约检查 `result.fields`：必填都有、类型和枚举对、每个字段带出处。

- 通过：照 4.2 存正式结果。
- 不通过：这次调用记 `nonconforming`，不存正式结果；节点转 `nonconforming`，带 `contract_fail = {attempt, missing:[label], invalid:[label]}`；服务随即按 4.2 的断线做法给出 `attempt` 加 1 的新 `run`，节点回 `running`（`contract_fail` 保留到这一步有正式结果）。同一步第二次仍不通过：节点停在 `nonconforming`，下游判定 `wait/upstream`，卡片给出换人（同 `swap`）或停止。
- 验收（9.4）：验收题的输出先过契约检查，不通过记 0 分。
- 契约只管交接的格式和出处；内容对不对仍由核验步骤查。

### 10.4 视图与接口

- `GET /experts/{agent_id}`：`tasks[]` 每项加 `contract`（能力目录里的契约，没有时为 `null`）。专家详情里点任务展开契约：收什么、交付字段、单位、出处。
- 编排图节点（4.2 视图）：`state` 新值 `nonconforming`；新字段 `contract_fail`（见 10.3）。卡片在节点上标「不符合契约」，页脚写「<专家>交付不符合契约：缺少<字段>，重新调用」。
- `GET /plans/{plan_id}/nodes/{node_id}/delivery`：这一步的正式交付 → `{node_id, capability, contract_version, text, fields:[{key, label, value, unit?, source:{name, as_of}}], check:{ok}, uses:[{step, title, fields:[label]}]}`；没有正式结果时 404。卡片选中已完成的节点时取它，显示正文、字段（带出处）和取用。

### 10.5 下游拿到什么

成员插件调下游专家时，A2A message 带两个 part：text 是这一步的说明；data 是 `{"type":"upstream", "items":[{step, capability, fields}]}`。`_brief` 不再把上游 JSON 贴进正文。

### 10.6 结局

没做成也用固定说法：A2A 任务状态 `completed`、`input-required`、`rejected`、`failed`，加原因码。客户资料专家把「查不到」和「不在你的数据范围」合成一句，原因码也合成一个 `not_found_or_out_of_scope`，不拆开，免得泄露别人的客户是否存在。

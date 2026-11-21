# WorkSwarm 与 openjiuwen 补丁

在线专家要和 WorkSwarm 的界面完全一致，有 4 处只能改 WorkSwarm 源码，另有 1 处在 openjiuwen（agent-core）。都做成通用扩展点，每处一个提交，用 `git am` 应用。

## jiuwenswarm（https://atomgit.com/openJiuwen/jiuwenswarm）

基线：`develop` 的 `9d18e0722d0e8e922c3fa44642a08ed25fe98370`

| 补丁 | 作用 |
|---|---|
| `0001` 第三方 provider 进专家模板 | 已安装的第三方 harness provider（如 `agentbus`）可作为专家团成员的运行时；安装、编辑、会话绑定三处放行，codex / claudecode 行为不变 |
| `0002` 成员在线点 | 前端处理 WS 事件 `team.member.presence {member_name, online, instances, machine}`，团队区成员头像右下角画在线点 |
| `0003` 头像飞入 | MCP App 卡片发 `ui/notifications/member-anchors`，成员加入时头像从卡片里的锚点飞进成员列表 |
| `0004` 插件页签 | 应用插件的前端贡献 `nav_key` 以 `agent-management:` 开头时，显示为「专家管理」里的页签，不进侧栏 |

```bash
git clone https://atomgit.com/openJiuwen/jiuwenswarm.git && cd jiuwenswarm
git switch -c expert-bus 9d18e0722d0e8e922c3fa44642a08ed25fe98370
git am /path/to/patches/jiuwenswarm/*.patch
```

## agent-core（https://gitcode.com/openJiuwen/agent-core）

基线：`develop` 的 `fbe93360f85dc761e6d9fd2141c59e4da4d28ccc`

| 补丁 | 作用 |
|---|---|
| `0001` 专家模板跑在第三方 provider 上 | `agent_teams/external/manifest.py` 允许已安装的第三方 provider，仍拒绝 sdk_paths / tools / rails / subagents / mcps；模板可用 `runtime.config.env` 传逐成员参数（如 `EXPERT_AGENT_ID`），拒绝会改变加载行为的变量名 |

```bash
git clone https://gitcode.com/openJiuwen/agent-core.git && cd agent-core
git switch -c expert-bus fbe93360f85dc761e6d9fd2141c59e4da4d28ccc
git am /path/to/patches/agent-core/*.patch
```

jiuwenswarm 的 `0001` 依赖这处改动：jiuwenswarm 锁定的 openjiuwen 版本不含它，本地运行时把 agent-core 以 editable 方式装进 WorkSwarm 的环境（`workswarm/env/common.sh` 的 `CORE_SRC`）。不要在 WorkSwarm 源码目录里跑 `uv sync` / `uv run`，它会装回锁定版本。

#!/usr/bin/env bash
# Install the expert-bus pieces into the source-run WorkSwarm (idempotent; run again after changes):
#
#   1. the `agentbus` member provider wheel as a custom agent, enabled for the team
#      (modes.team.jiuwen_team.external_cli_agents);
#   2. the expert-bus MCP server for team leaders (config.yaml mcp.servers): the local identity
#      proxy (mcp_auth_proxy.py, started by start.sh) in front of the service's /mcp;
#   3. team settings the stories rely on: scheduled dispatch (the leader assigns the
#      six station tasks, the scheduler starts them) and direct tool exposure
#      (progressive_tool_enabled: false, so the leader sees the MCP tools without tool_search);
#      no model setup guide (the model is set from models.env, and the guide covers the page);
#   4. the application plugin (在线专家 page, 专家管理 tab, presence, native 专家团 sync)
#      linked into <data>/domain/application_plugins;
#   5. the team-leader skill `expert-team` into <data>/agent/workspace/skills (the playbook,
#      for a user to attach with "/"; the leader is steered by the MCP tool descriptions and
#      the plan returned by wait_team / wait_check).
#
# Restart WorkSwarm afterwards (stop.sh && start.sh): the Gateway loads plugins at start and the
# agent server's worker imports the provider once. Config changes apply to new team sessions.
# Config edits go through WorkSwarm's own round-trip YAML helpers (comments survive).
set -euo pipefail
. "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

[ -x "$SWARM_PY" ] || { echo "no WorkSwarm venv at $SWARM_PY; run start.sh once first" >&2; exit 1; }
[ -f "$SWARM_HOME/config/config.yaml" ] || { echo "no $SWARM_HOME/config/config.yaml; run start.sh once first" >&2; exit 1; }

# 1. provider wheel (pure Python; built with the demo venv, WorkSwarm's uv venv has no pip)
PYTHON="$DEMO_DIR/.venv/bin/python" "$DEMO_DIR/workswarm/provider/build.sh" >/dev/null
wheel="$(ls "$DEMO_DIR"/workswarm/provider/dist/agentbus_harness-*.whl | tail -n 1)"

# 2-3. custom agent + config (JIUWENSWARM_DATA_DIR selects the data dir for every helper)
(cd /tmp && JIUWENSWARM_DATA_DIR="$SWARM_HOME" "$SWARM_PY" - "$wheel" "$SWARM_WEB_PORT" "$EXPERT_BUS_MCP_URL") <<'PY' | grep '^install:'
import sys
from pathlib import Path

from jiuwenswarm.common.config import update_config, update_external_cli_agents_in_config
from jiuwenswarm.common.custom_agent_runtime import install_custom_agent

wheel, web_port, mcp_url = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
agent = install_custom_agent(wheel)
print(f"install: custom agent {agent.name} {agent.version}")
update_external_cli_agents_in_config([{"cli_agent": "agentbus"}], publish_url=f"ws://127.0.0.1:{web_port}/ws")

SERVER = {"name": "expert_bus", "enabled": True, "transport": "streamable-http", "url": mcp_url, "timeout_s": 900}


def mutate(data):
    data["progressive_tool_enabled"] = False
    # the model comes from models.env (start.sh): no first-run model setup guide over the page
    data.setdefault("setup_guide", {})["enabled"] = False
    mcp = data.setdefault("mcp", {})
    servers = [s for s in (mcp.get("servers") or []) if not (isinstance(s, dict) and s.get("name") == SERVER["name"])]
    servers.append(dict(SERVER))
    mcp["servers"] = servers
    team = data["modes"]["team"]["jiuwen_team"]
    team["dispatch_mode"] = "scheduled"
    leader = team.setdefault("leader", {})
    leader["display_name"] = "团队负责人"
    leader.pop("persona", None)  # not part of the leader's prompt in this version
    # A team leader's prompt here is WorkSwarm's identity plus the team policy that build_team
    # returns; agents.agent_leader.system_prompt never reaches it. What steers the leader are
    # the MCP tool descriptions and the plan wait_team / wait_check return.
    data["agents"]["agent_leader"].pop("system_prompt", None)
    return data


update_config(mutate)
print(f"install: config agentbus enabled, mcp server {SERVER['name']} -> {mcp_url}, scheduled dispatch")
PY

# 4. application plugin (a link, so plugin edits only need a WorkSwarm restart)
plugins="$SWARM_HOME/domain/application_plugins"
mkdir -p "$plugins"
ln -sfn "$DEMO_DIR/workswarm/plugin" "$plugins/expert-bus"
echo "plugin: $plugins/expert-bus -> $DEMO_DIR/workswarm/plugin"

# 5. leader skill (copied: the skill scanner reads the directory as installed)
skills="$SWARM_HOME/agent/workspace/skills"
mkdir -p "$skills"
rm -rf "$skills/expert-team"
cp -R "$DEMO_DIR/workswarm/skills/expert-team" "$skills/expert-team"
echo "skill: $skills/expert-team"

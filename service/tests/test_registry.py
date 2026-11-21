from __future__ import annotations

import json

import pytest

from conftest import card, seed_team_market
from expertbus_service.catalog import card_digest, parse_card

pytestmark = pytest.mark.anyio


async def test_online_offline_derivation_keeps_total(services, rdc, events):
    rdc.add("chart", card("chart", "图表专家", "Team-6", [("chart", "出图", "图表")]))
    rdc.up("chart", "i-1")
    reg = services.registry
    await reg.poll_once()
    assert reg.counts("chart") == (1, 1, 0.0)
    rdc.up("chart", "i-2", machine="gpu-1")
    await reg.poll_once()
    assert reg.counts("chart")[:2] == (2, 2)
    rdc.drop("i-1")
    await reg.poll_once()
    assert reg.counts("chart")[:2] == (1, 2)  # total = ever seen, offline included
    online = [(d["instance_id"], d["online"]) for d in events.kinds("instance.online")]
    offline = [(d["instance_id"], d["online"], d["machine"]) for d in events.kinds("instance.offline")]
    assert online == [("i-1", 1), ("i-2", 2)]
    assert offline == [("i-1", 1, "mac-local")]
    view = reg.expert("chart")
    assert view["online"] == 1 and view["total"] == 2
    assert [i["online"] for i in view["instances"]] == [True, False]
    assert reg.presence() == [{"member_name": "chart", "online": True, "instances": 1, "machine": "gpu-1"}]


async def test_rdc_outage_does_not_flap_offline(services, rdc, events):
    seed_team_market(rdc)
    await services.registry.poll_once()
    rdc.down = True
    await services.registry.poll_once()
    assert services.registry.status == "unreachable"
    assert events.kinds("instance.offline") == []
    assert services.registry.counts("material")[0] == 1


async def test_seen_counts_survive_restart(services, rdc, tmp_path):
    rdc.add("writer", card("writer", "写作专家", "Team-2", [("w", "撰写", "写作")]))
    rdc.up("writer", "i-a")
    await services.registry.poll_once()
    saved = json.loads((tmp_path / "state" / "seen.json").read_text())
    assert saved == {"writer": {"i-a": "mac-local"}}


async def test_relaunch_on_a_machine_supersedes_its_offline_instance(services, rdc):
    rdc.add("chart", card("chart", "图表专家", "Team-6", [("chart", "出图", "图表")]))
    rdc.up("chart", "i-old")
    rdc.up("chart", "i-gpu", machine="gpu-1")
    reg = services.registry
    await reg.poll_once()
    rdc.drop("i-old")
    rdc.drop("i-gpu")
    await reg.poll_once()
    assert reg.counts("chart")[:2] == (0, 2)  # stopped, not forgotten: the readiness check sees 0/2
    rdc.up("chart", "i-new")  # relaunched on mac-local
    await reg.poll_once()
    assert reg.counts("chart")[:2] == (1, 2)  # i-old replaced; gpu-1's offline instance still counts
    assert {i["instance_id"] for i in reg.expert("chart")["instances"]} == {"i-new", "i-gpu"}


async def test_heartbeats_feed_series_and_instance_age(services, rdc, events):
    rdc.add("writer", card("writer", "写作专家", "Team-2", [("w", "撰写", "写作")]))
    rdc.up("writer", "i-a")
    import time
    now = time.time()
    services.registry.note_heartbeat("writer", "i-a", now - 3, "mac-local")  # before the first poll
    await services.registry.poll_once()
    inst = services.registry.instances["i-a"]
    assert inst.heartbeat_age(now) == pytest.approx(3, abs=0.2)
    series = services.registry.heartbeat_series(now)
    assert len(series) == 120 and sum(p["count"] for p in series) == 1
    assert events.kinds("instance.heartbeat")[0]["instance_id"] == "i-a"


def test_profile_and_digest():
    raw = card("fin-insight", "财务洞察专家", "Team-4", [("fin-analysis", "财务分析", "分析")], publisher="团队 B")
    p = parse_card("fin-insight", raw)
    assert (p.display_name, p.avatar, p.publisher, p.stations) == ("财务洞察专家", "Team-4", "团队 B", ["分析"])
    assert p.tasks == [{"id": "fin-analysis", "name": "财务分析", "description": "财务分析"}]
    moved = parse_card("fin-insight", card("fin-insight", "财务洞察专家", "Team-4", [("fin-analysis", "财务分析", "分析")],
                                           port=19222, publisher="团队 B"))
    assert moved.digest == p.digest  # another instance's address is not a card change
    changed = json.loads(raw)
    changed["description"] = "新职责"
    assert card_digest(changed) != p.digest
    bare = parse_card("chart", "not json")
    assert (bare.display_name, bare.stations, bare.avatar) == ("图表专家", ["图表"], "Team-5")

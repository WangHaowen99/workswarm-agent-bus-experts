"""Service settings. Secrets come from .local/bus/caller.json and never leave memory."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEMO_ROOT = Path(__file__).resolve().parents[2]  # repository root
SERVICE_ROOT = DEMO_ROOT / "service"


def iso(ts: float) -> str:
    """Epoch seconds -> ISO8601 with milliseconds (contract §4)."""
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class Settings:
    host: str = "127.0.0.1"
    port: int = 18300
    public_url: str = "http://127.0.0.1:18300"
    caller: dict[str, Any] = field(default_factory=dict)
    state_dir: Path = DEMO_ROOT / ".local" / "service"
    cards_dir: Path = SERVICE_ROOT / "cards"
    experts_dir: Path = DEMO_ROOT / "experts"
    trials_path: Path = SERVICE_ROOT / "trials.json"
    capabilities_path: Path = SERVICE_ROOT / "capabilities.json"
    recruiter_url: str = "http://127.0.0.1:18310"
    poll_interval: float = 2.0
    heartbeat_interval: float = 8.0
    node_timeout: float = 10.0
    pace: float = 1.0  # multiplies explore/check animation delays; 0 in tests
    # contracts §9.3: true = without an initiator no candidate passes the "granted" gate;
    # false = "granted" is recorded as "unknown" and passes (the old flows keep working)
    require_initiator: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        caller_path = Path(os.environ.get("EXPERT_BUS_CALLER", DEMO_ROOT / ".local/bus/caller.json"))
        caller = json.loads(caller_path.read_text(encoding="utf-8")) if caller_path.exists() else {}
        port = int(os.environ.get("EXPERT_BUS_PORT", "18300"))
        host = os.environ.get("EXPERT_BUS_HOST", "127.0.0.1")
        return cls(
            host=host, port=port, caller=caller,
            public_url=os.environ.get("EXPERT_BUS_PUBLIC_URL", f"http://127.0.0.1:{port}"),
            state_dir=Path(os.environ.get("EXPERT_BUS_STATE", DEMO_ROOT / ".local/service")),
            recruiter_url=os.environ.get("EXPERT_BUS_RECRUITER", "http://127.0.0.1:18310"),
            pace=float(os.environ.get("EXPERT_BUS_PACE", "1.0")),
            require_initiator=os.environ.get("EXPERT_BUS_REQUIRE_INITIATOR", "").strip().lower() in ("1", "true", "yes"),
        )

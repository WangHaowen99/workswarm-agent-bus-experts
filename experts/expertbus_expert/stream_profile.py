"""The expert-bus stream profile shared by experts and the WorkSwarm member provider.

Every progress event travels as an A2A TaskStatusUpdateEvent (state WORKING)
whose message carries one data part shaped like one of:

    {"type": "reasoning", "delta": str}
    {"type": "text", "delta": str}
    {"type": "tool_start", "id": str, "name": str, "args": dict}
    {"type": "tool_end", "id": str, "name": str, "ok": bool, "result": str}
    {"type": "phase", "name": str}

The final answer is an artifact named "answer" with a text part plus an
optional data part {"type": "result", ...}. Unknown types must be ignored.
"""
from __future__ import annotations

from typing import Any

from google.protobuf import json_format, struct_pb2

PROFILE = "expert-bus/stream/v1"
PROFILE_EXTENSION = "urn:expert-bus:profile:v1"
EVENT_TYPES = ("reasoning", "text", "tool_start", "tool_end", "phase")


def to_value(data: dict[str, Any]) -> struct_pb2.Value:
    value = struct_pb2.Value()
    json_format.ParseDict(data, value)
    return value


def from_part_json(part: dict[str, Any]) -> dict[str, Any] | None:
    """Return the event dict of a JSON-decoded A2A part, or None."""
    data = part.get("data")
    if isinstance(data, dict) and data.get("type"):
        return data
    return None

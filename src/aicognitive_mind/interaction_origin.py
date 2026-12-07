"""Distinguish an authenticated MCP connection from a verified human turn."""

from __future__ import annotations

from typing import Any

UNVERIFIED_MCP = "unverified_mcp"

# Events from a generic MCP client can describe operational progress, not the
# speaker, physical surroundings, identity, or a change in human conversation.
_OPERATIONAL_FIELDS = frozenset({"active_task", "pending_work", "connection_status", "capabilities"})
_OPERATIONAL_EVENTS = frozenset({"task_changed", "connection_changed", "state_refreshed"})


def unverified_interaction(experience: dict[str, Any]) -> bool:
    input_record = experience.get("input")
    if not isinstance(input_record, dict):
        return False
    source = input_record.get("source")
    if source == UNVERIFIED_MCP:
        return True
    # Before origin was recorded, the generic and Body paths used the same
    # runtime name. The Body queue always assigned its own body: trace key.
    runtime = experience.get("reasoning_runtime")
    runtime = runtime.get("source") if isinstance(runtime, dict) else None
    trace_id = experience.get("interaction_trace_id")
    return (
        source == "human"
        and runtime == "connected_mcp_host"
        and isinstance(trace_id, str)
        and bool(trace_id)
        and not trace_id.startswith("body:")
    )


def mcp_state_update(
    event: str, updates: dict[str, Any] | None,
) -> tuple[str, dict[str, Any]] | None:
    if event not in _OPERATIONAL_EVENTS:
        if event in {
            "session_started", "location_changed", "speaker_changed", "topic_changed",
            "scene_changed", "evidence_conflict",
        }:
            return None
        raise ValueError("Unsupported current-state event.")
    updates = updates or {}
    # Wrap even plain mappings: apply_event interprets a top-level "value"
    # specially and would otherwise accept a client-supplied source label.
    values = {}
    for field, item in updates.get("values", {}).items():
        if field not in _OPERATIONAL_FIELDS:
            continue
        value = item["value"] if isinstance(item, dict) and "value" in item else item
        values[field] = {"value": value, "source": UNVERIFIED_MCP}
    invalidate = [field for field in updates.get("invalidate", []) if field in _OPERATIONAL_FIELDS]
    if event == "state_refreshed" and not (values or invalidate):
        return None
    return event, {"values": values, "invalidate": invalidate}

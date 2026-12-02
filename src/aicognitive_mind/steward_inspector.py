"""Admin-facing projection of recorded Memory Steward exchanges, not model internals."""

from typing import Any

from aicognitive_mind.domain import DiagnosticObservation, JournalEntry
from aicognitive_mind.journal_payload import journal_safe_value


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _pick(value: Any, *keys: str) -> dict[str, Any]:
    data = _object(value)
    return {key: data[key] for key in keys if key in data}


_PRIVATE_FIELDS = {
    "authorization", "api_key", "apikey", "credentials", "password", "secret", "token",
    "access_token", "refresh_token", "admin_pin", "cookie", "system_prompt", "reasoning_contract",
    "host_working_context",
}


def _visible(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _visible(child)
            for key, child in value.items()
            if key.casefold().replace("-", "_") not in _PRIVATE_FIELDS
        }
    if isinstance(value, (tuple, list)):
        return [_visible(child) for child in value]
    return value


def steward_inspection(
    entry: JournalEntry, events: list[DiagnosticObservation],
) -> dict[str, Any]:
    exchange = []
    for event in events:
        phase = event.implementation.get("phase")
        payload = _object(event.implementation.get("payload"))
        if phase == "begin":
            data = _pick(payload.get("response"), "memory_assessment", "recalled_context")
        elif phase == "complete_request":
            data = _pick(payload, "proposed_memories", "current_evidence")
        elif phase == "complete_response":
            data = _pick(payload, "memory_review", "memory_decisions", "persistence_outcome")
        elif phase == "complete_error":
            data = _pick(payload, "error_type")
        else:
            continue
        exchange.append({
            "phase": phase, "at": event.observed_at.isoformat(), "recorded": data,
        })
    return journal_safe_value(_visible({
        "trace_id": entry.experience.get("interaction_trace_id"),
        "journal_review": _pick(
            entry.experience.get("memory_steward"), "assessment", "memory_decisions",
            "status", "failure_class", "memory_writes_committed",
        ),
        "exchange": exchange,
    }))

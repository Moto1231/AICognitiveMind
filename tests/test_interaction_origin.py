from aicognitive_mind.domain import JournalEntry, JournalKind
from aicognitive_mind.interaction_origin import unverified_interaction
from aicognitive_mind.memory_steward import _experience_excerpt
from aicognitive_mind.sleep import _journal_text


def test_historical_generic_mcp_record_is_unverified_without_rewriting_audit_entry():
    entry = JournalEntry(kind=JournalKind.INTERACTION, experience={
        "input": {"source": "human", "content": "Give me a morning brief."},
        "reasoning_runtime": {"source": "connected_mcp_host"},
        "interaction_trace_id": "older-generic-request",
        "interaction_speaker": {"status": "confirmed", "name": "Account Owner"},
        "expression": {"content": "Here is the brief."},
    })
    assert unverified_interaction(entry.experience)
    excerpt = _experience_excerpt(entry)
    assert "Unverified MCP exchange" in excerpt
    assert "Give me a morning brief." in excerpt
    assert "Account Owner" not in excerpt
    assert _journal_text(entry) == ""
    assert entry.experience["interaction_speaker"]["status"] == "confirmed"

    entry.experience["interaction_trace_id"] = "body:older-body-request"
    assert not unverified_interaction(entry.experience)
    assert "Give me a morning brief." in _journal_text(entry)

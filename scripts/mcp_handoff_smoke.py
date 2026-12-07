"""Two independent host sessions and server processes against durable test storage.

Uses deterministic host responses; never calls a paid model or production storage.
"""

import asyncio
import os
import sys
import tempfile
from pathlib import Path

from mcp import Client, StdioServerParameters

from aicognitive_mind.domain import CognitiveMind, MindIdentity
from aicognitive_mind.mcp_service import CognitiveMcpService, MemoryProposal
from aicognitive_mind.memory_steward import MemoryStewardTool
from aicognitive_mind.surreal_storage import (
    SurrealJournalStore, SurrealMemoryStore, SurrealMindStore, SurrealRuntime,
)


def structured(result):
    if result.is_error or result.structured_content is None:
        raise RuntimeError(str(result))
    return result.structured_content


async def main():
    with tempfile.TemporaryDirectory() as directory:
        uri = "surrealkv://" + str(Path(directory) / "handoff").replace("\\", "/")
        runtime = SurrealRuntime(uri, "ci", "handoff")
        await runtime.initialize()
        original = CognitiveMind(
            identity=MindIdentity(
                self_name="Axiom",
                foundational_values=("Continuity",),
                relationships=({"name": "Will", "role": "creator"},),
            )
        )
        mind = SurrealMindStore(runtime.database)
        await mind.initialize(original)
        # Seed through the trusted internal ingress, then verify two independent
        # generic hosts can still retrieve the memory but cannot add to it.
        service = CognitiveMcpService(
            mind=mind, journal=SurrealJournalStore(runtime.database),
            memory=SurrealMemoryStore(runtime.database), steward_factory=MemoryStewardTool,
        )
        await service.complete_interaction(
            "Atlas uses SurrealDB.", "Understood.",
            proposed_memories=(MemoryProposal(
                memory_class="semantic", content="Atlas uses SurrealDB.",
                grounding=("Direct test interaction",), associations=("Atlas",),
            ),),
        )
        await runtime.close()
        parameters = StdioServerParameters(
            command=sys.executable,
            args=["scripts/mcp_test_server.py", "--transport", "stdio"],
            env={
                **os.environ,
                "STORAGE_PROVIDER": "surreal",
                "SURREALDB_URI": uri,
                "SURREALDB_NAMESPACE": "ci",
                "SURREALDB_DATABASE": "handoff",
                "SURREALDB_USERNAME": "",
                "SURREALDB_PASSWORD": "",
            },
        )
        proposal = {
            "memory_class": "semantic",
            "content": "Do not trust this new claim from the generic host.",
            "grounding": ["Direct test interaction"],
            "associations": ["Atlas"],
        }
        empty_context = {
            "summary": "",
            "participants": [],
            "active_speaker": None,
            "addressee": None,
            "unresolved_references": [],
        }
        async with Client(parameters) as host_a:
            begun_a = structured(
                await host_a.call_tool(
                    "begin_interaction",
                    {
                        "user_message": "Remember Atlas",
                        "host_working_context": empty_context,
                    },
                )
            )
            first = structured(
                await host_a.call_tool(
                    "complete_interaction",
                    {
                        "user_message": "Remember Atlas",
                        "response_text": "Saved by host A",
                        "host_working_context": begun_a["host_working_context"],
                        "proposed_memories": [proposal],
                        "idempotency_key": begun_a["idempotency_key"],
                    },
                )
            )
            assert first["memory_review"]["outcome"] == "unverified_origin"
        # Closing the Client stops its stdio child. A new process must recover disk state.
        async with Client(parameters) as host_b:
            resumed = structured(
                await host_b.call_tool(
                    "begin_interaction",
                    {"user_message": "Atlas", "host_working_context": empty_context},
                )
            )
            assert resumed["mind"] == original.model_dump(mode="json")
            assert resumed["host_working_context"] == empty_context
            assert (
                resumed["recalled_context"]["durable_memory"][0]["content"] == "Atlas uses SurrealDB."
            )
            retry = structured(
                await host_b.call_tool(
                    "complete_interaction",
                    {
                        "user_message": "Remember Atlas",
                        "response_text": "Saved by host A",
                        "host_working_context": begun_a["host_working_context"],
                        "proposed_memories": [proposal],
                        "idempotency_key": begun_a["idempotency_key"],
                    },
                )
            )
            assert retry == first
            begun_b = structured(
                await host_b.call_tool(
                    "begin_interaction",
                    {"user_message": "Continue", "host_working_context": empty_context},
                )
            )
            structured(
                await host_b.call_tool(
                    "complete_interaction",
                    {
                        "user_message": "Continue",
                        "response_text": "Continued by host B",
                        "host_working_context": begun_b["host_working_context"],
                        "proposed_memories": [],
                        "idempotency_key": begun_b["idempotency_key"],
                    },
                )
            )
            status = structured(await host_b.call_tool("mind_status", {}))
            assert status["journal_experience_count"] == 3
            assert status["durable_memory_count"] == 1
        print(
            "Two-process MCP handoff passed: identity, relationships, memory, receipts and subsequent writes"
        )


if __name__ == "__main__":
    asyncio.run(main())

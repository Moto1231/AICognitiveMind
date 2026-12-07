import asyncio
import os
import sys
import uuid

from mcp import Client, StdioServerParameters


def structured(result, tool_name: str) -> dict:
    if result.is_error:
        text = " | ".join(
            item.text for item in result.content if hasattr(item, "text")
        )
        raise RuntimeError(f"{tool_name} failed: {text}")
    if result.structured_content is None:
        raise RuntimeError(f"{tool_name} returned no structured content: {result}")
    return result.structured_content


async def main() -> None:
    database = f"ai_cognitive_mind_stdio_ci_{uuid.uuid4().hex}"
    host_context = {
        "summary": "",
        "participants": [],
        "active_speaker": None,
        "addressee": None,
        "unresolved_references": [],
    }
    provider = os.environ.get("STORAGE_PROVIDER", "surreal")
    env = {
        "STORAGE_PROVIDER": provider,
        "APP_NAME": "Axiom CI",
    }
    if provider == "surreal":
        env.update(
            {
                "SURREALDB_URI": os.environ.get("SURREALDB_URI", "mem://"),
                "SURREALDB_NAMESPACE": os.environ.get("SURREALDB_NAMESPACE", "ci"),
                "SURREALDB_DATABASE": database,
            }
        )
    else:
        env.update(
            {
                "MONGODB_URI": os.environ.get(
                    "MONGODB_URI", "mongodb://127.0.0.1:27017"
                ),
                "MONGODB_DATABASE": database,
            }
        )
    params = StdioServerParameters(
        command=sys.executable,
        args=["scripts/mcp_test_server.py", "--transport", "stdio"],
        env=env,
    )

    async with Client(params) as client:
        tools = await client.list_tools()
        names = {tool.name for tool in tools.tools}
        expected = {
            "initialize_mind",
            "mind_status",
            "begin_interaction",
            "complete_interaction",
            "execute_task",
        }
        missing = expected - names
        if missing:
            raise RuntimeError(f"Missing MCP tools over stdio: {sorted(missing)}")

        initialized = await client.call_tool(
            "initialize_mind",
            {
                "self_name": "Genesis",
                "foundational_values": [
                    "Understanding before Recommending",
                    "Preserve continuity of identity",
                ],
            },
        )
        if structured(initialized, "initialize_mind")["status"] != "initialized":
            raise RuntimeError(f"Unexpected initialization result: {initialized}")

        begun = structured(
            await client.call_tool(
                "begin_interaction",
                {
                    "user_message": "My birthday is February 7. Remember that.",
                    "host_working_context": host_context,
                },
            ),
            "begin_interaction",
        )
        before = structured(await client.call_tool("mind_status", {}), "mind_status")
        completed = await client.call_tool(
            "complete_interaction",
            {
                "user_message": "My birthday is February 7. Remember that.",
                "response_text": "I can journal that without confirming its author.",
                "host_working_context": begun["host_working_context"],
                "idempotency_key": begun["idempotency_key"],
                "proposed_memories": [
                    {
                        "memory_class": "semantic",
                        "content": "Will's birthday is February 7.",
                        "associations": ["Will", "birthday", "February 7"],
                        "grounding": ["Will directly stated his birthday."],
                    }
                ],
            },
        )
        completion = structured(completed, "complete_interaction")
        if (
            completion["status"] != "interaction_committed"
            or completion["memory_decisions"]
            or completion["memory_review"]["outcome"] != "unverified_origin"
        ):
            raise RuntimeError(f"Unverified turn was not journaled safely: {completed}")

        status = await client.call_tool("mind_status", {})
        snapshot = structured(status, "mind_status")
        if (
            snapshot["durable_memory_count"] != before["durable_memory_count"]
            or snapshot["journal_experience_count"] != before["journal_experience_count"] + 1
        ):
            raise RuntimeError(f"Unexpected evidence counts: {snapshot}")

        print("MCP stdio continuity smoke test passed")
        print("Tools:", ", ".join(sorted(names)))


if __name__ == "__main__":
    asyncio.run(main())

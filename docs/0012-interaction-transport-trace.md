# 0012 — Per-interaction transport trace

Axiom now exposes a diagnostic trace for the ChatGPT-facing MCP surface.

Each `begin_interaction` generates an interaction trace ID (the existing idempotency key) and records the exact request and returned context. The corresponding `complete_interaction` records the exact completion request and either the committed response or an error.

Use `interaction_trace(interaction_id)` to retrieve the server-observed trace.

The trace is independent evidence of what reached Axiom. It answers:

- Did the host call `begin_interaction`?
- What exact user message and host context reached Axiom?
- What exact Mind context did Axiom return?
- Did the host call `complete_interaction` with the same interaction ID?
- What response and memory/evidence proposals did the host submit?
- Did Axiom commit the interaction or return an error?

An interaction with only a `begin` event is explicitly reported as `incomplete`.

This trace does not expose model-internal reasoning or traffic that never reaches the Axiom MCP server. That distinction is intentional: the trace proves what Axiom actually received and returned, rather than trusting a host's claim that it used Axiom.

## Who authored a turn?

An MCP credential authenticates access to a Mind, not the author of a
prompt. Generic MCP begin/complete calls therefore record the server-assigned
source `unverified_mcp`, including in the transport trace. A claimed speaker
or description in the request remains audit data, not verified human speech.

These exchanges can still read recall and be journaled once per interaction
key. They cannot change human Current State fields or become durable through
completion, Journal Review, or Sleep. The independent Body ingress is unchanged.
Generic MCP state updates may still report operational fields, under the
server-assigned unverified source.

The journal labels identifiable historical generic MCP exchanges as unverified
without rewriting their raw records. Existing stored memory is not rewritten.
The current generic MCP interface cannot tell a direct chat turn from an
automation; durable learning for verified chat turns requires a trusted
end-to-end origin signal from the host, not another model-supplied field.

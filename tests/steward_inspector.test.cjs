const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const { test } = require("node:test");
const assert = require("node:assert/strict");
const vm = require("node:vm");

const source = readFileSync(join(__dirname, "../src/aicognitive_mind/static/portal.js"), "utf8");
const inspector = source.slice(source.indexOf("async function renderStewardExchange("),
                               source.indexOf("async function openJournalInspector("));
class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.listeners = {}; }
  append(...items) { this.children.push(...items); }
  replaceChildren() { this.children = []; }
  addEventListener(event, handler) { this.listeners[event] = handler; }
}
test("Steward details load once under admin and show recorded directions", async () => {
  const entry = {kind: "interaction", occurred_at: "2026-12-02T19:00:00+00:00"};
  const container = new Element("div");
  let calls = 0;
  let copied = "";
  const context = vm.createContext({
    state: {mode: "admin", adminAuthorized: true, activeJournal: entry},
    el: {journalStructuredDetail: container},
    document: {createElement: tag => new Element(tag)},
    addJournalBlock: (label, content) => ({label, content}),
    displayLabel: value => value,
    navigator: {clipboard: {writeText: async text => { copied = text; }}},
    toast() {},
    api: async (url, options, admin) => {
      calls++;
      assert.equal(url, "/v1/portal/admin/journal/steward");
      assert.equal(admin, true);
      assert.deepEqual(JSON.parse(options.body), entry);
      return {
        trace_id: "record-123",
        journal_review: {assessment: {reason: "Nothing new."}},
        exchange: [
          {phase: "begin", recorded: {recalled_context: {summary: "<literal>"}}},
          {phase: "complete_request", recorded: {proposed_memories: []}},
        ],
      };
    },
  });
  vm.runInContext(inspector, context);
  await context.renderStewardExchange(entry);
  const panel = container.children[0];
  assert.equal(calls, 0);
  panel.open = true;
  await panel.listeners.toggle();
  await panel.listeners.toggle();
  assert.equal(calls, 1);
  const [reason, recall, request, id, button] = panel.children[1].children;
  assert.equal(reason.content, "Nothing new.");
  assert.equal(recall.children[0].textContent, "Recall · Steward → Reasoning");
  assert.match(recall.children[1].textContent, /<literal>/);
  assert.equal(request.children[0].textContent, "Save · Reasoning → Steward");
  assert.equal(id.content, "record-123");
  await button.listeners.click();
  assert.match(copied, /record-123.*Use only the recorded trace/);
});

test("Journal labels unverified MCP inputs without mislabeling Body inputs", () => {
  const context = vm.createContext({});
  vm.runInContext(source.slice(source.indexOf("function journalInputLabel("),
                               source.indexOf("function renderJournalDetail(")), context);
  const experience = {
    input: {source: "human"},
    reasoning_runtime: {source: "connected_mcp_host"},
    interaction_trace_id: "older-mcp-request",
    interaction_speaker: {name: "Account Owner", status: "confirmed"},
  };
  assert.equal(context.journalInputLabel(experience), "MCP Input (Unverified)");
  experience.interaction_trace_id = "body:older-body-request";
  assert.equal(context.journalInputLabel(experience), "Human Input");
  experience.input.source = "unverified_mcp";
  assert.equal(context.journalInputLabel(experience), "MCP Input (Unverified)");
});

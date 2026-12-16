"use strict";

const assert = require("node:assert/strict");
const Module = require("node:module");
const test = require("node:test");

const originalLoad = Module._load;
Module._load = function load(request, parent, isMain) {
  if (request === "@earendil-works/pi-tui") {
    class Container {
      constructor() { this.children = []; }
      addChild(child) { this.children.push(child); }
      render(width) { return this.children.flatMap(child => child.render(width)); }
    }
    return {
      visibleWidth: text => String(text).replace(/\x1b\[[0-9;]*m/g, "").length,
      truncateToWidth: (text, width) => String(text).slice(0, Math.max(0, width)),
      wrapTextWithAnsi(text, width) {
        const lines = [];
        for (const source of String(text).split("\n")) {
          if (!source) { lines.push(""); continue; }
          for (let offset = 0; offset < source.length; offset += Math.max(1, width)) {
            lines.push(source.slice(offset, offset + Math.max(1, width)));
          }
        }
        return lines;
      },
    };
  }
  return originalLoad(request, parent, isMain);
};
const extension = require("../src/swarm/extensions/compact-tool-calls.js");
Module._load = originalLoad;

function harness() {
  const handlers = new Map();
  const commands = new Map();
  const toolRenderers = [];
  const markdownTransformers = [];
  const entryRenderers = new Map();
  const notifications = [];
  const pi = {
    on(name, handler) { handlers.set(name, handler); },
    registerCommand(name, command) { commands.set(name, command); },
    registerToolRenderer(renderer) { toolRenderers.push(renderer); },
    registerMarkdownTransformer(transformer, options) { markdownTransformers.push({ transformer, options }); },
    registerEntryRenderer(customType, renderer) { entryRenderers.set(customType, renderer); },
  };
  const ctx = { ui: { notify(...args) { notifications.push(args); }, async select() {} } };
  extension(pi);
  return { handlers, commands, toolRenderers, markdownTransformers, entryRenderers, notifications, ctx };
}

const passiveSquareBus = require("../src/swarm/extensions/passive-square-bus.js");

const theme = {
  bg(name, text) { return `<${name}>${text}</${name}>`; },
  fg(name, text) { return name === "dim" ? `<dim>${text}</dim>` : text; },
};

function start(h, id, name, args = {}) {
  h.get("tool_execution_start")({ toolCallId: id, toolName: name, args });
}
function update(h, id, name, partialResult) {
  h.get("tool_execution_update")({ toolCallId: id, toolName: name, args: {}, partialResult });
}
function end(h, id, name, isError = false, result) {
  h.get("tool_execution_end")({
    toolCallId: id,
    toolName: name,
    result: result || { content: [{ type: "text", text: `${name} output` }] },
    isError,
  });
}

test("shows thinking in a distinct clickable square before tools", () => {
  const { handlers, toolRenderers } = harness();
  handlers.get("message_start")({ message: { role: "user" } });
  handlers.get("message_update")({
    assistantMessageEvent: { type: "thinking_start", contentIndex: 0, partial: { content: [{ type: "thinking", thinking: "" }] } },
  });
  handlers.get("message_update")({
    assistantMessageEvent: { type: "thinking_delta", contentIndex: 0, delta: "Consider options.", partial: {} },
  });
  handlers.get("message_update")({
    assistantMessageEvent: { type: "thinking_end", contentIndex: 0, content: "Consider options carefully.", partial: {} },
  });
  start(handlers, "one", "read");

  const renderers = toolRenderers[0]("read", () => ({}));
  let invalidations = 0;
  const row = renderers.renderCall({}, theme, { toolCallId: "one", invalidate() { invalidations += 1; } });
  assert.equal(
    row.render(80)[0],
    "<customMessageBg> thinking </customMessageBg> <toolPendingBg> read </toolPendingBg>",
  );
  row.handleMouse({ type: "click", button: "left", x: 2, y: 0 });
  assert.equal(invalidations, 1);
  assert.match(row.render(80).slice(1).join("\n"), /Consider options carefully\./);
});

test("hides normal thinking transcript and recovers finalized thinking into the square", () => {
  const { handlers, markdownTransformers, toolRenderers } = harness();
  assert.equal(markdownTransformers.length, 1);
  assert.deepEqual(markdownTransformers[0].options, { messageTypes: ["assistant-thinking"] });
  assert.equal(
    markdownTransformers[0].transformer("visible reasoning", { messageType: "assistant-thinking", isStreaming: true }),
    "",
  );
  assert.equal(
    markdownTransformers[0].transformer("answer", { messageType: "assistant", isStreaming: false }),
    "answer",
  );

  handlers.get("message_start")({ message: { role: "user" } });
  handlers.get("message_end")({
    message: { role: "assistant", content: [{ type: "thinking", thinking: "Finalized reasoning." }] },
  });
  start(handlers, "one", "read");
  const renderers = toolRenderers[0]("read", () => ({}));
  const row = renderers.renderCall({}, theme, { toolCallId: "one", invalidate() {} });
  assert.equal(row.render(80)[0], "<customMessageBg> thinking </customMessageBg> <toolPendingBg> read </toolPendingBg>");
  row.handleMouse({ type: "click", button: "left", x: 2, y: 0 });
  assert.match(row.render(80).slice(1).join("\n"), /Finalized reasoning\./);
});

test("wraps whole squares and supports clicking later rows", () => {
  const { handlers, toolRenderers } = harness();
  start(handlers, "one", "read");
  start(handlers, "two", "bash");
  start(handlers, "three", "write");
  end(handlers, "three", "write");

  const renderers = toolRenderers[0]("read", () => ({}));
  let invalidations = 0;
  const row = renderers.renderCall({}, theme, { toolCallId: "one", invalidate() { invalidations += 1; } });
  assert.deepEqual(row.render(13), [
    "<toolPendingBg> read </toolPendingBg> <toolPendingBg> bash </toolPendingBg>",
    "<toolSuccessBg> write </toolSuccessBg>",
  ]);
  row.handleMouse({ type: "click", button: "left", x: 2, y: 1 });
  assert.equal(invalidations, 1);
  assert.match(row.render(13).slice(2).join("\n"), /write output/);
});

test("joins passive messages onto the active compact row", async () => {
  const { handlers, toolRenderers } = harness();
  start(handlers, "one", "read");
  const renderers = toolRenderers[0]("read", () => ({}));
  let invalidations = 0;
  const row = renderers.renderCall({}, theme, { toolCallId: "one", invalidate() { invalidations += 1; } });

  assert.equal(passiveSquareBus.publishPassiveSquare({
    label: "observer running",
    text: "Observational memory: observer running on chunk",
  }), true);
  await Promise.resolve();
  assert.equal(invalidations, 1);
  assert.equal(
    row.render(80)[0],
    "<toolPendingBg> read </toolPendingBg> <customMessageBg> observer </customMessageBg>",
  );
  row.handleMouse({ type: "click", button: "left", x: 9, y: 0 });
  assert.match(row.render(80).slice(1).join("\n"), /Observational memory: observer running on chunk/);
});

test("does not append passive messages to an earlier user batch", () => {
  const { handlers } = harness();
  start(handlers, "one", "read");
  handlers.get("message_start")({ message: { role: "user" } });
  assert.equal(passiveSquareBus.publishPassiveSquare({ label: "new", text: "new batch message" }), false);
});

test("uses one row-local compact component without cross-row invalidation", () => {
  const { handlers, toolRenderers } = harness();
  start(handlers, "one", "read", { path: "a.txt" });
  start(handlers, "two", "bash", { command: "sleep 5" });
  end(handlers, "one", "read");

  let nextCalled = 0;
  const renderers = toolRenderers[0]("read", () => { nextCalled += 1; return {}; });
  let firstInvalidations = 0;
  let secondInvalidations = 0;
  const first = renderers.renderCall({}, theme, {
    toolCallId: "one",
    invalidate() { firstInvalidations += 1; },
  });
  const second = renderers.renderCall({}, theme, {
    toolCallId: "two",
    invalidate() { secondInvalidations += 1; },
  });

  assert.equal(nextCalled, 0);
  assert.equal(first.render(80)[0], "<toolSuccessBg> read </toolSuccessBg> <toolPendingBg> bash </toolPendingBg>");
  assert.deepEqual(second.render(80), []);
  assert.equal(firstInvalidations, 0);
  assert.equal(secondInvalidations, 0);

  first.handleMouse({ type: "click", button: "left", x: 2, y: 0 });
  assert.equal(firstInvalidations, 1);
  assert.equal(secondInvalidations, 0);
  const expanded = first.render(80).slice(1).join("\n");
  assert.match(expanded, /read output/);
  assert.doesNotMatch(expanded, /a\.txt/);
});

test("keeps one sequence across assistant messages and resets after a user message", () => {
  const { handlers, toolRenderers } = harness();
  start(handlers, "one", "edit");
  end(handlers, "one", "edit", true);
  const renderers = toolRenderers[0]("edit", () => ({}));
  const oldRow = renderers.renderCall({}, theme, { toolCallId: "one", invalidate() {} });
  assert.equal(oldRow.render(80)[0], "<toolErrorBg> edit </toolErrorBg>");

  handlers.get("message_start")({ message: { role: "assistant" } });
  start(handlers, "two", "write");
  assert.equal(
    renderers.renderCall({}, theme, { toolCallId: "one", invalidate() {} }).render(80)[0],
    "<toolErrorBg> edit </toolErrorBg> <toolPendingBg> write </toolPendingBg>",
  );
  assert.deepEqual(renderers.renderCall({}, theme, { toolCallId: "two", invalidate() {} }).render(80), []);

  handlers.get("message_start")({ message: { role: "user" } });
  start(handlers, "three", "bash");
  assert.equal(
    renderers.renderCall({}, theme, { toolCallId: "one", invalidate() {} }).render(80)[0],
    "<toolErrorBg> edit </toolErrorBg> <toolPendingBg> write </toolPendingBg>",
  );
  assert.equal(
    renderers.renderCall({}, theme, { toolCallId: "three", invalidate() {} }).render(80)[0],
    "<toolPendingBg> bash </toolPendingBg>",
  );
  end(handlers, "three", "bash");
  assert.equal(
    renderers.renderCall({}, theme, { toolCallId: "one", invalidate() {} }).render(80)[0],
    "<toolErrorBg> edit </toolErrorBg> <toolPendingBg> write </toolPendingBg>",
  );
});

test("shows one live sequence per Archimedes subagent then collapses each into the main row", () => {
  const { handlers, toolRenderers } = harness();
  start(handlers, "agents", "subagent");
  const renderers = toolRenderers[0]("subagent", () => ({}));
  let invalidations = 0;
  const row = renderers.renderCall({}, theme, { toolCallId: "agents", invalidate() { invalidations += 1; } });

  update(handlers, "agents", "subagent", {
    details: {
      mode: "parallel",
      results: [],
      progress: [
        {
          agent: "reviewer", task: "Review changes", status: "running", currentTool: "read",
          toolCalls: [{ name: "read", argsPreview: "src/a.js", error: false }], output: "Reviewing.",
          durationMs: 2000, tokens: 100,
        },
        {
          agent: "tester", task: "Run tests", status: "running", currentTool: "bash",
          toolCalls: [{ name: "bash", argsPreview: "npm test", error: false }], output: "Testing.",
          durationMs: 3000, tokens: 120,
        },
      ],
    },
  });
  assert.deepEqual(row.render(80), [
    "<customMessageBg> reviewer </customMessageBg> <toolPendingBg> read </toolPendingBg>",
    "<customMessageBg> tester </customMessageBg> <toolPendingBg> bash </toolPendingBg>",
  ]);

  update(handlers, "agents", "subagent", {
    details: {
      mode: "parallel",
      results: [],
      progress: [
        {
          agent: "reviewer", task: "Review changes", status: "completed", currentTool: undefined,
          toolCalls: [{ name: "read", argsPreview: "src/a.js", error: false }], output: "No issues.",
          durationMs: 4000, tokens: 180,
        },
        {
          agent: "tester", task: "Run tests", status: "running", currentTool: "bash",
          toolCalls: [{ name: "bash", argsPreview: "npm test", error: false }], output: "Testing.",
          durationMs: 5000, tokens: 220,
        },
      ],
    },
  });
  assert.deepEqual(row.render(80), [
    "<toolSuccessBg> reviewer </toolSuccessBg>",
    "<customMessageBg> tester </customMessageBg> <toolPendingBg> bash </toolPendingBg>",
  ]);

  end(handlers, "agents", "subagent", false, {
    content: [{ type: "text", text: "parallel results" }],
    details: {
      mode: "parallel",
      results: [
        { agent: "reviewer", task: "Review changes", exitCode: 0, finalOutput: "No issues.", progressSummary: { durationMs: 4000, tokens: 180 } },
        { agent: "tester", task: "Run tests", exitCode: 1, error: "Tests failed.", progressSummary: { durationMs: 6000, tokens: 250 } },
      ],
      progress: [
        { agent: "reviewer", task: "Review changes", status: "completed", output: "No issues." },
        { agent: "tester", task: "Run tests", status: "failed", error: "Tests failed." },
      ],
    },
  });
  assert.equal(
    row.render(80)[0],
    "<toolSuccessBg> reviewer </toolSuccessBg> <toolErrorBg> tester </toolErrorBg>",
  );
  row.handleMouse({ type: "click", button: "left", x: 14, y: 0 });
  assert.match(row.render(80).slice(1).join("\n"), /Tests failed\./);
  assert.ok(invalidations >= 1);
});

test("keeps completed subagent squares isolated from later user batches", () => {
  const { handlers, toolRenderers } = harness();
  start(handlers, "agents", "subagent");
  const renderers = toolRenderers[0]("subagent", () => ({}));
  const oldRow = renderers.renderCall({}, theme, { toolCallId: "agents", invalidate() {} });
  end(handlers, "agents", "subagent", false, {
    content: [],
    details: {
      mode: "single",
      results: [{ agent: "reviewer", task: "Review", exitCode: 0, finalOutput: "Done" }],
      progress: [{ agent: "reviewer", task: "Review", status: "completed", output: "Done" }],
    },
  });
  assert.equal(oldRow.render(80)[0], "<toolSuccessBg> reviewer </toolSuccessBg>");

  handlers.get("message_start")({ message: { role: "user" } });
  start(handlers, "next", "read");
  assert.equal(oldRow.render(80)[0], "<toolSuccessBg> reviewer </toolSuccessBg>");
  assert.equal(
    renderers.renderCall({}, theme, { toolCallId: "next", invalidate() {} }).render(80)[0],
    "<toolPendingBg> read </toolPendingBg>",
  );
});

test("slash command disables compact rendering and delegates new rows", async () => {
  const { commands, toolRenderers, notifications, ctx } = harness();
  const fallback = { renderShell: "default" };
  const next = () => fallback;
  assert.notEqual(toolRenderers[0]("read", next), fallback);

  await commands.get("compact-tools").handler("off", ctx);
  assert.equal(toolRenderers[0]("read", next), fallback);
  assert.match(notifications.at(-1)[0], /disabled/);

  await commands.get("compact-tools").handler("status", ctx);
  assert.match(notifications.at(-1)[0], /disabled/);

  await commands.get("compact-tools").handler("on", ctx);
  assert.notEqual(toolRenderers[0]("read", next), fallback);
  assert.match(notifications.at(-1)[0], /enabled/);
});

test("new memory entries join the active compact row without a separate entry row", async () => {
  const { handlers, toolRenderers, entryRenderers } = harness();
  start(handlers, "one", "read");
  const renderers = toolRenderers[0]("read", () => ({}));
  const row = renderers.renderCall({}, theme, { toolCallId: "one", invalidate() {} });
  const renderer = entryRenderers.get("om.observations.recorded");
  const entry = {
    id: "memory-one",
    customType: "om.observations.recorded",
    data: { observations: [{ content: "Recorded a durable memory comment." }] },
  };

  assert.equal(renderer(entry, { expanded: false }, theme), undefined);
  await Promise.resolve();
  assert.equal(
    row.render(80)[0],
    "<toolPendingBg> read </toolPendingBg> <customMessageBg> Recorded </customMessageBg>",
  );
  assert.equal(renderer(entry, { expanded: false }, theme), undefined);
});

test("restored memory entries remain standalone squares instead of mutating the latest row", () => {
  const { handlers, toolRenderers, entryRenderers } = harness();
  const entry = {
    id: "restored-memory",
    type: "custom",
    customType: "om.observations.recorded",
    data: { observations: [{ content: "Historical memory comment." }] },
  };
  handlers.get("session_start")({}, { sessionManager: { getBranch: () => [entry] } });
  start(handlers, "one", "read");
  const renderers = toolRenderers[0]("read", () => ({}));
  const row = renderers.renderCall({}, theme, { toolCallId: "one", invalidate() {} });
  const square = entryRenderers.get("om.observations.recorded")(entry, { expanded: false }, theme);

  assert.ok(square);
  assert.deepEqual(square.render(80), ["<customMessageBg><dim> Historical </dim></customMessageBg>"]);
  assert.equal(row.render(80)[0], "<toolPendingBg> read </toolPendingBg>");
});

test("renders passive custom entries as faded first-word catch-all squares", () => {
  const { entryRenderers } = harness();
  const renderer = entryRenderers.get("om.observations.recorded");
  assert.ok(renderer);

  const collapsed = renderer({
    customType: "om.observations.recorded",
    data: { observations: [{ content: "Recorded a durable observation." }] },
  }, { expanded: false }, theme);
  assert.deepEqual(collapsed.render(80), ["<customMessageBg><dim> Recorded </dim></customMessageBg>"]);

  const expanded = renderer({
    customType: "om.observations.recorded",
    data: { observations: [{ content: "Recorded a durable observation." }] },
  }, { expanded: false }, theme);
  expanded.render(80);
  assert.deepEqual(expanded.handleMouse({ type: "click", button: "left", x: 2, y: 0 }), { handled: true, render: true });
  assert.match(expanded.render(80).join("\n"), /Recorded a durable observation\./);
});

test("discovers catch-all entry types when restoring a session", () => {
  const { handlers, entryRenderers } = harness();
  handlers.get("session_start")({}, {
    sessionManager: {
      getBranch() {
        return [
          { type: "custom", customType: "swarm.thinking-context-pruner.thinking" },
          { type: "message", customType: "ignored" },
        ];
      },
    },
  });
  assert.ok(entryRenderers.has("swarm.thinking-context-pruner.thinking"));
  assert.ok(entryRenderers.has("om.observations.recorded"));
  assert.ok(entryRenderers.has("om.reflections.recorded"));
  assert.ok(entryRenderers.has("swarm.observational-memory.notification"));
  assert.equal(entryRenderers.has("ignored"), false);
});

test("details show thinking text or execution output rather than tool arguments", () => {
  assert.equal(
    extension.detailText({ kind: "thinking", thinking: "private reasoning", status: "success" }),
    "private reasoning",
  );
  assert.equal(extension.detailText({ kind: "thinking", status: "running" }), "Thinking…");
  assert.equal(extension.statusBackground({ kind: "thinking", status: "running" }), "customMessageBg");
  assert.equal(extension.statusBackground({ kind: "thinking", status: "success" }), "customMessageBg");
  assert.equal(extension.detailText({ kind: "passive", text: "passive detail", status: "success" }), "passive detail");
  assert.equal(extension.statusBackground({ kind: "passive", status: "success" }), "customMessageBg");
  assert.equal(
    extension.detailText({
      args: { command: "secret specification" },
      result: { content: [{ type: "text", text: "execution output" }] },
      status: "success",
    }),
    "execution output",
  );
  assert.equal(extension.detailText({ status: "running" }), "Tool is still running…");
  assert.equal(extension.detailText({ status: "success" }), "No execution output.");

  const text = extension.detailText({
    result: { content: [{ type: "text", text: "x".repeat(13000) }] },
    status: "success",
  });
  assert.match(text, /… truncated$/u);
  assert.ok(text.length < 12100);
});

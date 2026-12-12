"use strict";

const assert = require("node:assert/strict");
const Module = require("node:module");
const test = require("node:test");

const originalLoad = Module._load;
Module._load = function load(request, parent, isMain) {
  if (request === "@earendil-works/pi-tui") {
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
  const notifications = [];
  const pi = {
    on(name, handler) { handlers.set(name, handler); },
    registerCommand(name, command) { commands.set(name, command); },
    registerToolRenderer(renderer) { toolRenderers.push(renderer); },
  };
  const ctx = { ui: { notify(...args) { notifications.push(args); }, async select() {} } };
  extension(pi);
  return { handlers, commands, toolRenderers, notifications, ctx };
}

const theme = {
  bg(name, text) { return `<${name}>${text}</${name}>`; },
  fg(_name, text) { return text; },
};

function start(h, id, name, args = {}) {
  h.get("tool_execution_start")({ toolCallId: id, toolName: name, args });
}
function end(h, id, name, isError = false) {
  h.get("tool_execution_end")({
    toolCallId: id,
    toolName: name,
    result: { content: [{ type: "text", text: `${name} output` }] },
    isError,
  });
}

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

test("keeps completed sequence before the answer and resets at next tool batch", () => {
  const { handlers, toolRenderers } = harness();
  start(handlers, "one", "edit");
  end(handlers, "one", "edit", true);
  const renderers = toolRenderers[0]("edit", () => ({}));
  const oldRow = renderers.renderCall({}, theme, { toolCallId: "one", invalidate() {} });
  assert.equal(oldRow.render(80)[0], "<toolErrorBg> edit </toolErrorBg>");

  handlers.get("message_start")({ message: { role: "assistant" } });
  assert.equal(oldRow.render(80)[0], "<toolErrorBg> edit </toolErrorBg>");

  start(handlers, "two", "write");
  assert.deepEqual(renderers.renderCall({}, theme, { toolCallId: "one", invalidate() {} }).render(80), []);
  assert.equal(
    renderers.renderCall({}, theme, { toolCallId: "two", invalidate() {} }).render(80)[0],
    "<toolPendingBg> write </toolPendingBg>",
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

test("details show execution output rather than tool arguments", () => {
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

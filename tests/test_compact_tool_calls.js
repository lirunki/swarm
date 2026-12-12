"use strict";

const assert = require("node:assert/strict");
const Module = require("node:module");
const test = require("node:test");

const originalLoad = Module._load;
Module._load = function load(request, parent, isMain) {
  if (request === "@earendil-works/pi-tui") {
    return {
      visibleWidth: text => String(text).replace(/\x1b\[[0-9;]*m/g, "").length,
      truncateToWidth(text, width) {
        return String(text).slice(0, Math.max(0, width));
      },
      wrapTextWithAnsi(text, width) {
        const lines = [];
        for (const source of String(text).split("\n")) {
          if (!source) {
            lines.push("");
            continue;
          }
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
  const widgets = [];
  const commands = new Map();
  const toolRenderers = [];
  const pi = {
    on(name, handler) {
      handlers.set(name, handler);
    },
    registerCommand(name, command) {
      commands.set(name, command);
    },
    registerToolRenderer(renderer) {
      toolRenderers.push(renderer);
    },
  };
  const ctx = {
    mode: "tui",
    ui: {
      setWidget(...args) {
        widgets.push(args);
      },
      async select() {
        return undefined;
      },
      notify() {},
    },
  };
  extension(pi);
  return { commands, handlers, toolRenderers, widgets, ctx };
}

const theme = {
  bg(name, text) {
    return `<${name}>${text}</${name}>`;
  },
  fg(_name, text) {
    return text;
  },
};

test("replaces normal tool rows with hidden renderers", () => {
  const { toolRenderers } = harness();
  assert.equal(toolRenderers.length, 1);

  let nextCalled = false;
  const renderers = toolRenderers[0]("read", () => {
    nextCalled = true;
    return { renderShell: "default" };
  });
  assert.equal(nextCalled, false);
  assert.equal(renderers.renderShell, "self");
  assert.deepEqual(renderers.renderCall({}).render(80), []);
  assert.deepEqual(renderers.renderResult({}).render(80), []);
});

test("renders adjacent color-only boxes and expands details on click", () => {
  const { handlers, widgets, ctx } = harness();
  handlers.get("session_start")({}, ctx);
  handlers.get("tool_execution_start")(
    { toolCallId: "one", toolName: "read", args: { path: "a.txt" } },
    ctx,
  );
  handlers.get("tool_execution_start")(
    { toolCallId: "two", toolName: "bash", args: { command: "pwd" } },
    ctx,
  );
  handlers.get("tool_execution_end")(
    {
      toolCallId: "one",
      toolName: "read",
      result: { content: [{ type: "text", text: "file body" }] },
      isError: false,
    },
    ctx,
  );

  assert.equal(widgets.length, 1);
  assert.equal(widgets[0][0], "swarm.compact-tool-calls");
  assert.deepEqual(widgets[0][2], { placement: "aboveEditor" });

  let renders = 0;
  const component = widgets[0][1]({ requestRender() { renders += 1; } }, theme);
  const collapsed = component.render(80);
  assert.equal(
    collapsed[0],
    "<toolSuccessBg> read </toolSuccessBg> <toolPendingBg> bash </toolPendingBg>",
  );
  assert.doesNotMatch(collapsed[0], /[✓✗…●•]/u);
  assert.equal(collapsed.length, 1);

  assert.deepEqual(
    component.handleMouse({ type: "click", button: "left", x: 2, y: 0 }),
    { handled: true, render: true },
  );
  assert.equal(renders, 1);
  const expanded = component.render(80);
  assert.match(expanded.slice(1).join("\n"), /"path": "a\.txt"/);
  assert.match(expanded.slice(1).join("\n"), /file body/);

  component.handleMouse({ type: "click", button: "left", x: 2, y: 0 });
  assert.equal(component.render(80).length, 1);
});

test("uses error color and starts a fresh batch for a new assistant turn", () => {
  const { handlers, widgets, ctx } = harness();
  handlers.get("session_start")({}, ctx);
  handlers.get("tool_execution_start")(
    { toolCallId: "one", toolName: "edit", args: {} },
    ctx,
  );
  handlers.get("tool_execution_end")(
    { toolCallId: "one", toolName: "edit", result: { content: [] }, isError: true },
    ctx,
  );
  const component = widgets[0][1]({ requestRender() {} }, theme);
  assert.equal(component.render(80)[0], "<toolErrorBg> edit </toolErrorBg>");

  handlers.get("message_start")({ message: { role: "assistant" } }, ctx);
  handlers.get("tool_execution_start")(
    { toolCallId: "two", toolName: "write", args: {} },
    ctx,
  );
  assert.equal(component.render(80)[0], "<toolPendingBg> write </toolPendingBg>");
});

test("detail serialization is bounded and handles circular arguments", () => {
  const circular = { value: "short" };
  circular.self = circular;
  assert.match(extension.detailText({ args: circular, status: "running" }), /\[circular\]/);

  const text = extension.detailText({ args: { value: "x".repeat(13000) }, status: "running" });
  assert.match(text, /… truncated$/u);
  assert.ok(text.length < 12100);
});

"use strict";

const {
  truncateToWidth,
  visibleWidth,
  wrapTextWithAnsi,
} = require("@earendil-works/pi-tui");

class HiddenToolComponent {
  render() {
    return [];
  }

  invalidate() {}
}

const WIDGET_ID = "swarm.compact-tool-calls";
const MAX_CALLS = 24;
const MAX_DETAIL_CHARS = 12000;

function safeJson(value) {
  const seen = new WeakSet();
  try {
    const text = JSON.stringify(value, (_key, item) => {
      if (item && typeof item === "object") {
        if (seen.has(item)) return "[circular]";
        seen.add(item);
      }
      return item;
    }, 2);
    return text === undefined ? String(value) : text;
  } catch (_) {
    return String(value);
  }
}

function resultText(result) {
  if (!result) return "";
  if (Array.isArray(result.content)) {
    const text = result.content
      .filter(block => block && block.type === "text" && typeof block.text === "string")
      .map(block => block.text)
      .join("\n");
    if (text) return text;
  }
  return safeJson(result);
}

function detailText(call) {
  const sections = [];
  if (call.args !== undefined) sections.push(safeJson(call.args));
  const output = resultText(call.result || call.partialResult);
  if (output) sections.push(output);
  const text = sections.join("\n\n").trim();
  if (text.length <= MAX_DETAIL_CHARS) return text;
  return `${text.slice(0, MAX_DETAIL_CHARS)}\n… truncated`;
}

function statusBackground(call) {
  if (call.status === "running") return "toolPendingBg";
  return call.status === "error" ? "toolErrorBg" : "toolSuccessBg";
}

class CompactToolCallsComponent {
  constructor(state, tui, theme) {
    this.state = state;
    this.tui = tui;
    this.theme = theme;
    this.hitboxes = [];
  }

  invalidate() {}

  render(width) {
    const calls = this.state.calls;
    this.hitboxes = [];
    if (!calls.length || width < 3) return [];

    let line = "";
    let used = 0;
    for (let index = 0; index < calls.length; index += 1) {
      const call = calls[index];
      const gap = used ? 1 : 0;
      const remaining = width - used - gap;
      if (remaining < 3) break;
      const label = truncateToWidth(String(call.toolName || "tool"), Math.max(1, remaining - 2), "");
      const plain = ` ${label} `;
      const boxWidth = visibleWidth(plain);
      if (boxWidth > remaining) break;
      if (gap) {
        line += " ";
        used += 1;
      }
      const start = used;
      line += this.theme.bg(statusBackground(call), plain);
      used += boxWidth;
      this.hitboxes.push({ start, end: used, index });
    }

    const selected = calls[this.state.selectedIndex];
    if (!selected) return [line];
    const detail = detailText(selected);
    if (!detail) return [line];
    const detailLines = wrapTextWithAnsi(this.theme.fg("muted", detail), width);
    return [line, ...detailLines];
  }

  handleMouse(event) {
    if (event.type !== "click" || event.button !== "left" || event.y !== 0) return undefined;
    const hit = this.hitboxes.find(box => event.x >= box.start && event.x < box.end);
    if (!hit) return undefined;
    this.state.selectedIndex = this.state.selectedIndex === hit.index ? -1 : hit.index;
    this.tui.requestRender();
    return { handled: true, render: true };
  }
}

function extension(pi) {
  const state = { calls: [], selectedIndex: -1 };
  let widgetInstalled = false;

  // The compact strip replaces Pi's normal one-row-per-tool transcript rendering.
  // Without this resolver the widget merely duplicates the existing tools view.
  pi.registerToolRenderer((_toolName, _next) => ({
    renderShell: "self",
    renderCall: () => new HiddenToolComponent(),
    renderResult: () => new HiddenToolComponent(),
  }));

  function installWidget(ctx) {
    if (widgetInstalled || ctx.mode !== "tui") return;
    widgetInstalled = true;
    ctx.ui.setWidget(
      WIDGET_ID,
      (tui, theme) => {
        state.requestRender = () => tui.requestRender();
        return new CompactToolCallsComponent(state, tui, theme);
      },
      { placement: "aboveEditor" },
    );
  }

  function redraw(ctx) {
    installWidget(ctx);
    if (state.requestRender) state.requestRender();
  }

  pi.on("session_start", (_event, ctx) => installWidget(ctx));

  pi.on("message_start", (event, ctx) => {
    if (!event || !event.message || event.message.role !== "assistant") return;
    state.calls = [];
    state.selectedIndex = -1;
    redraw(ctx);
  });

  pi.on("tool_execution_start", (event, ctx) => {
    state.calls.push({
      toolCallId: event.toolCallId,
      toolName: event.toolName,
      args: event.args,
      status: "running",
    });
    if (state.calls.length > MAX_CALLS) state.calls.splice(0, state.calls.length - MAX_CALLS);
    redraw(ctx);
  });

  pi.on("tool_execution_update", (event, ctx) => {
    const call = state.calls.find(item => item.toolCallId === event.toolCallId);
    if (!call) return;
    call.args = event.args;
    call.partialResult = event.partialResult;
    redraw(ctx);
  });

  pi.on("tool_execution_end", (event, ctx) => {
    const call = state.calls.find(item => item.toolCallId === event.toolCallId);
    if (!call) return;
    call.result = event.result;
    call.partialResult = undefined;
    call.status = event.isError ? "error" : "success";
    redraw(ctx);
  });

  pi.registerCommand("tool-calls", {
    description: "Inspect the current compact tool-call batch",
    handler: async (_args, ctx) => {
      if (!state.calls.length) {
        ctx.ui.notify("No tool calls in the current assistant turn.", "info");
        return;
      }
      const labels = state.calls.map((call, index) => `${index + 1}. ${call.toolName}`);
      const selected = await ctx.ui.select("Current tool calls", labels);
      const index = labels.indexOf(selected);
      if (index < 0) return;
      const detail = detailText(state.calls[index]);
      ctx.ui.notify(detail || "No arguments or output are available for this call.", "info");
    },
  });
}

module.exports = extension;
module.exports.extension = extension;
module.exports.CompactToolCallsComponent = CompactToolCallsComponent;
module.exports.HiddenToolComponent = HiddenToolComponent;
module.exports.detailText = detailText;
module.exports.resultText = resultText;
module.exports.statusBackground = statusBackground;
module.exports.WIDGET_ID = WIDGET_ID;

"use strict";

const {
  truncateToWidth,
  visibleWidth,
  wrapTextWithAnsi,
} = require("@earendil-works/pi-tui");

class HiddenToolComponent {
  render() { return []; }
  invalidate() {}
}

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
  const output = resultText(call.result || call.partialResult).trim();
  const text = output || (call.status === "running" ? "Tool is still running…" : "No execution output.");
  if (text.length <= MAX_DETAIL_CHARS) return text;
  return `${text.slice(0, MAX_DETAIL_CHARS)}\n… truncated`;
}

function statusBackground(call) {
  if (call.status === "running") return "toolPendingBg";
  return call.status === "error" ? "toolErrorBg" : "toolSuccessBg";
}

class CompactToolCallsComponent {
  constructor(state, requestRender, theme) {
    this.state = state;
    this.requestRender = requestRender;
    this.theme = theme;
    this.hitboxes = [];
  }

  invalidate() {}

  render(width) {
    const calls = this.state.calls;
    this.hitboxes = [];
    if (!this.state.enabled || !calls.length || width < 3) return [];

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
    return [line, ...wrapTextWithAnsi(this.theme.fg("muted", detail), width)];
  }

  handleMouse(event) {
    if (!this.state.enabled || event.type !== "click" || event.button !== "left" || event.y !== 0) {
      return undefined;
    }
    const hit = this.hitboxes.find(box => event.x >= box.start && event.x < box.end);
    if (!hit) return undefined;
    this.state.selectedIndex = this.state.selectedIndex === hit.index ? -1 : hit.index;
    this.requestRender();
    return { handled: true, render: true };
  }
}

function extension(pi) {
  const state = {
    enabled: true,
    calls: [],
    selectedIndex: -1,
    firstToolCallId: undefined,
  };
  let nextToolStartsBatch = false;
  let firstRowInvalidate;
  let redrawScheduled = false;

  // Only the first tool row owns the shared component. Updates invalidate that one
  // row through a coalesced microtask; later rows never invalidate each other.
  pi.registerToolRenderer((_toolName, next) => {
    if (!state.enabled) return next();
    return {
      renderShell: "self",
      renderCall: (_args, theme, context) => {
        if (context.toolCallId !== state.firstToolCallId) return new HiddenToolComponent();
        firstRowInvalidate = () => context.invalidate();
        return new CompactToolCallsComponent(state, firstRowInvalidate, theme);
      },
      renderResult: () => new HiddenToolComponent(),
    };
  });

  function redrawFirstRow() {
    if (!firstRowInvalidate || redrawScheduled) return;
    redrawScheduled = true;
    queueMicrotask(() => {
      redrawScheduled = false;
      if (firstRowInvalidate) firstRowInvalidate();
    });
  }

  pi.on("message_start", event => {
    if (event && event.message && event.message.role === "assistant") nextToolStartsBatch = true;
  });

  pi.on("tool_execution_start", event => {
    if (!state.enabled) return;
    if (nextToolStartsBatch) {
      state.calls = [];
      state.selectedIndex = -1;
      state.firstToolCallId = undefined;
      firstRowInvalidate = undefined;
      nextToolStartsBatch = false;
    }
    if (!state.firstToolCallId) state.firstToolCallId = event.toolCallId;
    state.calls.push({
      toolCallId: event.toolCallId,
      toolName: event.toolName,
      args: event.args,
      status: "running",
    });
    if (state.calls.length > MAX_CALLS) state.calls.splice(0, state.calls.length - MAX_CALLS);
    redrawFirstRow();
  });

  pi.on("tool_execution_update", event => {
    if (!state.enabled) return;
    const call = state.calls.find(item => item.toolCallId === event.toolCallId);
    if (!call) return;
    call.args = event.args;
    call.partialResult = event.partialResult;
    redrawFirstRow();
  });

  pi.on("tool_execution_end", event => {
    if (!state.enabled) return;
    const call = state.calls.find(item => item.toolCallId === event.toolCallId);
    if (!call) return;
    call.result = event.result;
    call.partialResult = undefined;
    call.status = event.isError ? "error" : "success";
    redrawFirstRow();
  });

  pi.registerCommand("compact-tools", {
    description: "Enable, disable, toggle, or show compact tool-call rendering",
    handler: async (args, ctx) => {
      const action = String(args || "toggle").trim().toLowerCase() || "toggle";
      if (action === "status") {
        ctx.ui.notify(`Compact tools are ${state.enabled ? "enabled" : "disabled"}.`, "info");
        return;
      }
      if (!new Set(["on", "off", "toggle"]).has(action)) {
        ctx.ui.notify("Usage: /compact-tools [on|off|toggle|status]", "warning");
        return;
      }
      state.enabled = action === "toggle" ? !state.enabled : action === "on";
      state.calls = [];
      state.selectedIndex = -1;
      state.firstToolCallId = undefined;
      firstRowInvalidate = undefined;
      nextToolStartsBatch = false;
      ctx.ui.notify(
        `Compact tools ${state.enabled ? "enabled" : "disabled"}. New tool calls will use the ${state.enabled ? "compact" : "normal"} renderer.`,
        "info",
      );
    },
  });

  pi.registerCommand("tool-calls", {
    description: "Inspect the current compact tool-call batch",
    handler: async (_args, ctx) => {
      if (!state.enabled) {
        ctx.ui.notify("Compact tool rendering is disabled. Use /compact-tools on.", "info");
        return;
      }
      if (!state.calls.length) {
        ctx.ui.notify("No tool calls in the current assistant turn.", "info");
        return;
      }
      const labels = state.calls.map((call, index) => `${index + 1}. ${call.toolName}`);
      const selected = await ctx.ui.select("Current tool calls", labels);
      const index = labels.indexOf(selected);
      if (index < 0) return;
      ctx.ui.notify(detailText(state.calls[index]) || "No arguments or output are available for this call.", "info");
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

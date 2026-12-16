"use strict";

const {
  truncateToWidth,
  visibleWidth,
  wrapTextWithAnsi,
} = require("@earendil-works/pi-tui");
const { PassiveSquareComponent } = require("./passive-square.js");
const { publishPassiveSquare, setPassiveSquareSink } = require("./passive-square-bus.js");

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
  if (call.kind === "thinking" || call.kind === "passive" || call.kind === "subagent") {
    const content = String(
      (call.kind === "thinking" ? call.thinking : call.kind === "passive" ? call.text : call.detail) || "",
    ).trim();
    const fallback = call.kind === "thinking" && call.status === "running"
      ? "Thinking…"
      : call.kind === "subagent" && call.status === "running"
        ? "Subagent is still running…"
        : "No message text was available.";
    const text = content || fallback;
    if (text.length <= MAX_DETAIL_CHARS) return text;
    return `${text.slice(0, MAX_DETAIL_CHARS)}\n… truncated`;
  }
  const output = resultText(call.result || call.partialResult).trim();
  const text = output || (call.status === "running" ? "Tool is still running…" : "No execution output.");
  if (text.length <= MAX_DETAIL_CHARS) return text;
  return `${text.slice(0, MAX_DETAIL_CHARS)}\n… truncated`;
}

function statusBackground(call) {
  if (call.kind === "thinking" || call.kind === "passive") return "customMessageBg";
  if (call.status === "running") return "toolPendingBg";
  return call.status === "error" ? "toolErrorBg" : "toolSuccessBg";
}

function entryText(value) {
  if (typeof value === "string") return value.trim();
  if (!value || typeof value !== "object") return String(value || "").trim();
  for (const key of ["text", "message", "summary", "content", "title", "label"]) {
    if (typeof value[key] === "string" && value[key].trim()) return value[key].trim();
  }
  for (const key of ["observations", "reflections", "items"]) {
    if (Array.isArray(value[key])) {
      const text = value[key].map(entryText).filter(Boolean).join("\n");
      if (text) return text;
    }
  }
  return safeJson(value).trim();
}

function firstWord(text, fallback = "message") {
  const match = String(text || "").trim().match(/[\p{L}\p{N}_-]+/u);
  return match ? match[0] : fallback;
}

function subagentDetail(progress, result) {
  const lines = [];
  const agent = String((result && result.agent) || (progress && progress.agent) || "subagent");
  const task = String((result && result.task) || (progress && progress.task) || "").trim();
  lines.push(task ? `${agent}: ${task}` : agent);
  const error = String((result && result.error) || (progress && progress.error) || "").trim();
  const output = String((result && result.finalOutput) || (progress && progress.output) || "").trim();
  if (error) lines.push(error);
  else if (output) lines.push(output);
  const duration = Number((result && result.progressSummary && result.progressSummary.durationMs) || (progress && progress.durationMs));
  const tokens = Number((result && result.progressSummary && result.progressSummary.tokens) || (progress && progress.tokens));
  const stats = [];
  if (Number.isFinite(duration) && duration >= 0) stats.push(`${Math.round(duration / 1000)}s`);
  if (Number.isFinite(tokens) && tokens >= 0) stats.push(`${tokens} tokens`);
  if (stats.length) lines.push(stats.join(" · "));
  return lines.filter(Boolean).join("\n");
}

function updateSubagents(call, result) {
  if (!call || call.toolName !== "subagent" || !result || !result.details) return false;
  const details = result.details;
  const progress = Array.isArray(details.progress) ? details.progress : [];
  const results = Array.isArray(details.results) ? details.results : [];
  const count = Math.max(progress.length, results.length);
  if (!count) return false;
  if (!Array.isArray(call.subagents)) call.subagents = [];
  for (let index = 0; index < count; index += 1) {
    const itemProgress = progress[index];
    const itemResult = results[index];
    const existing = call.subagents[index] || {};
    const agent = String(
      (itemResult && itemResult.agent) || (itemProgress && itemProgress.agent) || existing.agent || `subagent ${index + 1}`,
    );
    const failed = Boolean(
      (itemResult && itemResult.error) ||
      (itemProgress && itemProgress.status === "failed"),
    );
    const completed = Boolean(
      itemResult ||
      (itemProgress && itemProgress.status && itemProgress.status !== "running"),
    );
    Object.assign(existing, {
      kind: "subagent",
      id: `${call.toolCallId}:${index}`,
      label: agent,
      agent,
      progress: itemProgress || existing.progress,
      result: itemResult || existing.result,
      status: failed ? "error" : completed ? "success" : "running",
      detail: subagentDetail(itemProgress || existing.progress, itemResult || existing.result),
    });
    call.subagents[index] = existing;
  }
  return true;
}

function subagentProgressItems(child) {
  const progress = child && child.progress;
  const items = [{ kind: "passive", label: child.agent || "subagent", text: child.detail, status: "running" }];
  const tools = progress && Array.isArray(progress.toolCalls) ? progress.toolCalls : [];
  for (let index = 0; index < tools.length; index += 1) {
    const tool = tools[index] || {};
    const running = progress.currentTool && index === tools.length - 1 && tool.name === progress.currentTool;
    items.push({
      kind: "tool",
      toolName: tool.name || "tool",
      status: running ? "running" : tool.error ? "error" : "success",
      result: { content: [{ type: "text", text: tool.argsPreview || "" }] },
    });
  }
  if (progress && progress.currentTool && !tools.length) {
    items.push({ kind: "tool", toolName: progress.currentTool, status: "running" });
  }
  if (items.length === 1) items.push({ kind: "tool", toolName: "starting", status: "running" });
  return items;
}

function catchAllEntryRenderer(entry, _options, theme) {
  const text = entryText(entry && entry.data);
  const label = firstWord(text, firstWord(entry && entry.customType, "message"));
  return new PassiveSquareComponent(label, text, theme);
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

    const mainCalls = calls.flatMap(call => {
      if (call.toolName !== "subagent" || !Array.isArray(call.subagents) || !call.subagents.length) return [call];
      return call.subagents.filter(child => child.status !== "running");
    });
    const runningSubagents = calls.flatMap(call =>
      call.toolName === "subagent" && Array.isArray(call.subagents)
        ? call.subagents.filter(child => child.status === "running")
        : [],
    );
    const lines = [];
    let line = "";
    let used = 0;
    let row = 0;
    for (let index = 0; index < mainCalls.length; index += 1) {
      const call = mainCalls[index];
      const fullLabel = String(
        call.kind === "thinking" ? "thinking" : call.kind === "passive" || call.kind === "subagent"
          ? call.label || "message"
          : call.toolName || "tool",
      );
      let label = truncateToWidth(fullLabel, Math.max(1, width - 2), "");
      let plain = ` ${label} `;
      let boxWidth = visibleWidth(plain);
      if (used && used + 1 + boxWidth > width) {
        lines.push(line);
        line = "";
        used = 0;
        row += 1;
      }
      const remaining = width - used - (used ? 1 : 0);
      if (boxWidth > remaining) {
        label = truncateToWidth(fullLabel, Math.max(1, remaining - 2), "");
        plain = ` ${label} `;
        boxWidth = visibleWidth(plain);
      }
      if (used) {
        line += " ";
        used += 1;
      }
      const start = used;
      line += this.theme.bg(statusBackground(call), plain);
      used += boxWidth;
      this.hitboxes.push({ start, end: used, row, call });
    }
    if (line) lines.push(line);

    for (const child of runningSubagents) {
      row = lines.length;
      line = "";
      used = 0;
      for (const item of subagentProgressItems(child)) {
        const fullLabel = String(item.kind === "passive" ? item.label : item.toolName || "tool");
        const label = truncateToWidth(fullLabel, Math.max(1, width - used - 2), "");
        const plain = ` ${label} `;
        const boxWidth = visibleWidth(plain);
        if (used && used + 1 + boxWidth > width) {
          lines.push(line);
          row = lines.length;
          line = "";
          used = 0;
        }
        if (used) { line += " "; used += 1; }
        const start = used;
        line += this.theme.bg(statusBackground(item), plain);
        used += boxWidth;
        this.hitboxes.push({ start, end: used, row, call: item.kind === "passive" ? child : item });
      }
      if (line) lines.push(line);
    }

    const selected = this.state.selectedCall;
    if (!selected) return lines;
    const detail = detailText(selected);
    if (!detail) return lines;
    return [...lines, ...wrapTextWithAnsi(this.theme.fg("muted", detail), width)];
  }

  handleMouse(event) {
    if (!this.state.enabled || event.type !== "click" || event.button !== "left") return undefined;
    const hit = this.hitboxes.find(box => event.y === box.row && event.x >= box.start && event.x < box.end);
    if (!hit) return undefined;
    this.state.selectedCall = this.state.selectedCall === hit.call ? undefined : hit.call;
    this.requestRender();
    return { handled: true, render: true };
  }
}

function extension(pi) {
  let state = {
    enabled: true,
    calls: [],
    selectedCall: undefined,
    firstToolCallId: undefined,
  };
  const batchesByFirstToolCallId = new Map();
  let nextToolStartsBatch = true;
  let firstRowInvalidate;
  let redrawScheduled = false;
  const catchAllEntryTypes = new Set();
  const restoredEntryIds = new Set();
  const publishedEntryIds = new Set();

  function renderCatchAllEntry(entry, options, theme) {
    const entryId = String(entry && entry.id || "").trim();
    const text = entryText(entry && entry.data);
    const label = firstWord(text, firstWord(entry && entry.customType, "message"));
    if (entryId && publishedEntryIds.has(entryId)) return undefined;
    if (entryId && !restoredEntryIds.has(entryId) && publishPassiveSquare({ label, text })) {
      publishedEntryIds.add(entryId);
      return undefined;
    }
    return catchAllEntryRenderer(entry, options, theme);
  }

  function registerCatchAllEntryType(customType) {
    const type = String(customType || "").trim();
    if (!type || catchAllEntryTypes.has(type)) return;
    catchAllEntryTypes.add(type);
    pi.registerEntryRenderer(type, renderCatchAllEntry);
  }

  // Passive transcript entries are separate from ask/select/editor interactions.
  // Pi does not expose entry_appended as an extension event, so register known producers
  // eagerly and discover additional restored text-entry types during session_start.
  for (const type of [
    "om.observations.recorded",
    "om.reflections.recorded",
    "swarm.observational-memory.notification",
    "swarm.thinking-context-pruner.thinking",
  ]) registerCatchAllEntryType(type);
  pi.on("session_start", (_event, ctx) => {
    const branch = ctx && ctx.sessionManager && typeof ctx.sessionManager.getBranch === "function"
      ? ctx.sessionManager.getBranch()
      : [];
    for (const entry of branch || []) {
      if (entry && entry.type === "custom" && entryText(entry.data)) {
        if (entry.id) restoredEntryIds.add(String(entry.id));
        registerCatchAllEntryType(entry.customType);
      }
    }
  });

  // Only the first tool row owns the shared component. Updates invalidate that one
  // row through a coalesced microtask; later rows never invalidate each other.
  pi.registerToolRenderer((_toolName, next) => {
    if (!state.enabled) return next();
    return {
      renderShell: "self",
      renderCall: (_args, theme, context) => {
        const batch = batchesByFirstToolCallId.get(context.toolCallId);
        if (!batch) return new HiddenToolComponent();
        if (batch === state) firstRowInvalidate = () => context.invalidate();
        return new CompactToolCallsComponent(batch, () => context.invalidate(), theme);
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

  function resetBatch() {
    state = {
      enabled: state.enabled,
      calls: [],
      selectedCall: undefined,
      firstToolCallId: undefined,
    };
    firstRowInvalidate = undefined;
    nextToolStartsBatch = false;
  }

  setPassiveSquareSink(message => {
    if (!state.enabled || nextToolStartsBatch || !state.firstToolCallId) return false;
    const text = String(message && message.text || "").trim();
    if (!text) return false;
    state.calls.push({
      kind: "passive",
      label: firstWord(message && message.label || text, "message"),
      text,
      status: "success",
    });
    if (state.calls.length > MAX_CALLS) state.calls.splice(0, state.calls.length - MAX_CALLS);
    redrawFirstRow();
    return true;
  });

  function ensureThinking() {
    let thinking = state.calls.find(item => item.kind === "thinking");
    if (!thinking) {
      thinking = { kind: "thinking", status: "running", thinking: "" };
      state.calls.unshift(thinking);
    }
    return thinking;
  }

  pi.on("message_start", event => {
    // Assistant messages may be emitted between concurrent/sequential tool calls.
    // Only a new user message is a reliable boundary for a new visible batch.
    if (event && event.message && event.message.role === "user") nextToolStartsBatch = true;
  });

  // Pi otherwise renders thinking as its own Markdown transcript block. The compact
  // square is the sole visible representation while this renderer is enabled.
  pi.registerMarkdownTransformer((markdown, context) => {
    if (state.enabled && context && context.messageType === "assistant-thinking") return "";
    return markdown;
  }, { messageTypes: ["assistant-thinking"] });

  pi.on("message_update", event => {
    if (!state.enabled || !event || !event.assistantMessageEvent) return;
    const update = event.assistantMessageEvent;
    if (!String(update.type || "").startsWith("thinking_")) return;
    if (nextToolStartsBatch) resetBatch();
    const thinking = ensureThinking();
    if (update.type === "thinking_start") {
      const block = update.partial && update.partial.content && update.partial.content[update.contentIndex];
      if (block && block.type === "thinking" && typeof block.thinking === "string") thinking.thinking = block.thinking;
      thinking.status = "running";
    } else if (update.type === "thinking_delta") {
      thinking.thinking += String(update.delta || "");
    } else if (update.type === "thinking_end") {
      thinking.thinking = String(update.content || thinking.thinking || "");
      thinking.status = "success";
    }
    redrawFirstRow();
  });

  pi.on("message_end", event => {
    if (!state.enabled || !event || !event.message || event.message.role !== "assistant") return;
    const blocks = Array.isArray(event.message.content) ? event.message.content : [];
    const text = blocks
      .filter(block => block && block.type === "thinking" && typeof block.thinking === "string")
      .map(block => block.thinking)
      .join("\n")
      .trim();
    if (!text) return;
    if (nextToolStartsBatch) resetBatch();
    const thinking = ensureThinking();
    thinking.thinking = text;
    thinking.status = "success";
    redrawFirstRow();
  });

  pi.on("tool_execution_start", event => {
    if (!state.enabled) return;
    if (nextToolStartsBatch) resetBatch();
    if (!state.firstToolCallId) {
      state.firstToolCallId = event.toolCallId;
      batchesByFirstToolCallId.set(event.toolCallId, state);
    }
    state.calls.push({
      kind: "tool",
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
    updateSubagents(call, event.partialResult);
    redrawFirstRow();
  });

  pi.on("tool_execution_end", event => {
    if (!state.enabled) return;
    const call = state.calls.find(item => item.toolCallId === event.toolCallId);
    if (!call) return;
    call.result = event.result;
    call.partialResult = undefined;
    updateSubagents(call, event.result);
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
      resetBatch();
      batchesByFirstToolCallId.clear();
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
module.exports.entryText = entryText;
module.exports.firstWord = firstWord;
module.exports.catchAllEntryRenderer = catchAllEntryRenderer;

"use strict";

const { publishPassiveSquare } = require("./passive-square-bus.js");

const ENTRY_TYPE = "swarm.observational-memory.notification";
const PREFIX = "Observational memory:";

function extension(pi) {
  function wrapNotify(ctx) {
    if (!ctx || !ctx.ui || typeof ctx.ui.notify !== "function") return;
    if (ctx.ui.notify.__swarmObservationalMemorySquares) return;
    const original = ctx.ui.notify.bind(ctx.ui);
    const wrapped = (message, type) => {
      const text = String(message || "").trim();
      if (type !== "warning" && type !== "error" && text.startsWith(PREFIX)) {
        if (!publishPassiveSquare({ label: text.slice(PREFIX.length).trim(), text })) {
          pi.appendEntry(ENTRY_TYPE, { text });
        }
        return;
      }
      return original(message, type);
    };
    Object.defineProperty(wrapped, "__swarmObservationalMemorySquares", { value: true });
    ctx.ui.notify = wrapped;
  }

  for (const eventName of [
    "session_start",
    "message_start",
    "message_update",
    "message_end",
    "tool_execution_start",
    "tool_execution_update",
    "tool_execution_end",
    "agent_start",
    "agent_end",
  ]) {
    pi.on(eventName, (_event, ctx) => wrapNotify(ctx));
  }
}

module.exports = extension;
module.exports.extension = extension;
module.exports.ENTRY_TYPE = ENTRY_TYPE;

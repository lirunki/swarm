const { execFile } = require("node:child_process");
const { promisify } = require("node:util");
const { Type } = require("typebox");

const execFileAsync = promisify(execFile);
const MAX_RESULT = 2 * 1024 * 1024;

module.exports = function storedProceduresExtension(pi) {
  pi.registerTool({
    name: "swarm_procedure",
    label: "Swarm Stored Procedure",
    description: "List, inspect, or execute stored procedures on local or federated Swarm backends. Transfer mode can execute a definition from one backend on another backend that explicitly permits remote procedures.",
    parameters: Type.Object({
      action: Type.Union([Type.Literal("list"), Type.Literal("show"), Type.Literal("run")]),
      backend: Type.Optional(Type.String({ maxLength: 64 })),
      query: Type.Optional(Type.String({ maxLength: 500 })),
      script: Type.Optional(Type.String({ maxLength: 110 })),
      source_backend: Type.Optional(Type.String({ maxLength: 64 })),
      mode: Type.Optional(Type.Union([Type.Literal("strict"), Type.Literal("transfer")])),
      arguments: Type.Optional(Type.Array(Type.String({ maxLength: 4096 }), { maxItems: 64 })),
      timeout_seconds: Type.Optional(Type.Integer({ minimum: 1, maximum: 300 })),
    }),
    annotations: { readOnlyHint: false, destructiveHint: true, idempotentHint: false, openWorldHint: true },
    async execute(_toolCallId, params) {
      const python = process.env.SWARM_PYTHON;
      if (!python) throw new Error("SWARM_PYTHON is unavailable; this is not a managed Swarm session");
      const args = ["-m", "swarm", "procedure", params.action];
      if (params.script) args.push(params.script);
      args.push("--backend", params.backend || "local");
      if (params.action === "list" && params.query) args.push("--query", params.query);
      if (params.action === "run") {
        if (!params.script) throw new Error("script is required for run");
        if (params.source_backend) args.push("--source-backend", params.source_backend);
        args.push("--mode", params.mode || "strict");
        args.push("--timeout", String(params.timeout_seconds || 30));
        for (const argument of params.arguments || []) args.push(`--argument=${argument}`);
      } else if (params.action === "show" && !params.script) {
        throw new Error("script is required for show");
      }
      try {
        const result = await execFileAsync(python, args, {
          cwd: process.cwd(),
          encoding: "utf8",
          timeout: ((params.timeout_seconds || 30) + 15) * 1000,
          maxBuffer: MAX_RESULT,
        });
        return { content: [{ type: "text", text: result.stdout.trim() }], details: { action: params.action, backend: params.backend || "local" } };
      } catch (error) {
        const message = (typeof error.stderr === "string" && error.stderr.trim()) || error.message || String(error);
        throw new Error(`Stored procedure request failed: ${message.slice(0, 4000)}`);
      }
    },
  });
};

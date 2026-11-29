import fs from "node:fs/promises";
import http from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  readBotStatus,
  readVoiceTelemetry,
  resolveSafeFilePath,
  saveRemoteTelemetrySnapshot,
  verifyTelemetryAuthHeader,
} from "./src/web/bot_status_helpers.mjs";
import { renderVoiceDiagnosticsPage } from "./src/web/voice_diagnostics_ui.mjs";

const PORT = Number(process.env.PORT) || 3000;
const HOST = "0.0.0.0";
const ROOT_DIR = path.dirname(fileURLToPath(import.meta.url));
const PARSER_ASSET_PATH = path.join(ROOT_DIR, "src", "web", "voice_diagnostics_parser.mjs");
const BOT_STATUS_BUNDLE_PATH = path.join(ROOT_DIR, "public", "assets", "bot_status_dashboard.js");
const MAX_TELEMETRY_BODY_BYTES = 256 * 1024;

const BOT_COMMANDS = [
  { name: "/preguntar", description: "Consulta a Gemini (y habla si está en voz)" },
  { name: "/llamar", description: "Conecta el bot al canal de voz actual (Owners)" },
  { name: "/salir", description: "Desconecta el bot del canal de voz (Owners)" },
  { name: "/escuchar", description: "Activa respuestas al micrófono en llamada (Owners)" },
  { name: "/callar", description: "Detiene la escucha de voz (Owners)" },
  { name: "/probarvoz", description: "Envía una frase corta para probar la salida de audio" },
  { name: "/ayuda", description: "Muestra la lista de comandos" },
];

function getDiagFilePath() {
  const configured = process.env.VOICE_DIAG_FILE || "data/voice_diagnostics.json";
  return path.resolve(ROOT_DIR, configured);
}

function getTelemetryFilePath() {
  return resolveSafeFilePath(
    ROOT_DIR,
    process.env.VOICE_TELEMETRY_FILE,
    "data/remote_voice_telemetry.json",
  );
}

async function readJsonBody(req, maxBytes = MAX_TELEMETRY_BODY_BYTES) {
  let totalBytes = 0;
  const chunks = [];
  for await (const chunk of req) {
    const buf = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk);
    totalBytes += buf.length;
    if (totalBytes > maxBytes) {
      const error = new Error("Payload too large");
      error.statusCode = 413;
      throw error;
    }
    chunks.push(buf);
  }
  const raw = Buffer.concat(chunks).toString("utf8").trim();
  if (!raw) {
    const error = new Error("Empty JSON body");
    error.statusCode = 400;
    throw error;
  }
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    const error = new Error("Malformed JSON body");
    error.statusCode = 400;
    throw error;
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) {
    const error = new Error("Telemetry payload must be a JSON object");
    error.statusCode = 400;
    throw error;
  }
  return parsed;
}

async function readDiagnosticSnapshot() {
  const telemetry = await readVoiceTelemetry({ rootDir: ROOT_DIR });
  if (telemetry.diagnostics && telemetry.diagnostics.available) {
    return telemetry.diagnostics;
  }
  const diagPath = getDiagFilePath();
  try {
    const raw = await fs.readFile(diagPath, "utf8");
    const parsed = JSON.parse(raw);
    const hasData =
      Boolean(parsed.decryption_status) ||
      (Array.isArray(parsed.streams) && parsed.streams.length > 0) ||
      (Array.isArray(parsed.windows) && parsed.windows.length > 0) ||
      (Array.isArray(parsed.events) && parsed.events.length > 0);
    return {
      available: hasData,
      updated_at: parsed.updated_at || null,
      decryption_status: parsed.decryption_status || null,
      streams: Array.isArray(parsed.streams) ? parsed.streams : [],
      windows: Array.isArray(parsed.windows) ? parsed.windows : [],
      events: Array.isArray(parsed.events) ? parsed.events : [],
    };
  } catch (error) {
    if (error && error.code === "ENOENT") {
      return {
        available: false,
        updated_at: null,
        decryption_status: null,
        streams: [],
        windows: [],
        events: [],
      };
    }
    throw error;
  }
}

function getEnvStatus() {
  return [
    ["DISCORD_BOT_TOKEN", Boolean(process.env.DISCORD_BOT_TOKEN)],
    ["GEMINI_API_KEY", Boolean(process.env.GEMINI_API_KEY)],
    ["GEMINI_REACTIONS_API_KEY", Boolean(process.env.GEMINI_REACTIONS_API_KEY)],
    ["VOICE_TELEMETRY_TOKEN", Boolean(process.env.VOICE_TELEMETRY_TOKEN)],
  ];
}

function getRuntimeConfig() {
  return [
    ["GEMINI_MODEL", process.env.GEMINI_MODEL || "gemini-3.1-flash-lite"],
    ["GEMINI_TTS_MODEL", process.env.GEMINI_TTS_MODEL || "gemini-3.8-flash-lite-tts"],
    ["GEMINI_TTS_VOICE", process.env.GEMINI_TTS_VOICE || "Charon"],
    [
      "GEMINI_TEXT_INTERVAL_SECONDS",
      process.env.GEMINI_TEXT_INTERVAL_SECONDS || process.env.GEMINI_MIN_INTERVAL_SECONDS || "35",
    ],
    [
      "GEMINI_TTS_INTERVAL_SECONDS",
      process.env.GEMINI_TTS_INTERVAL_SECONDS || process.env.GEMINI_MIN_INTERVAL_SECONDS || "35",
    ],
    ["GEMINI_TEXT_RPM_LIMIT", process.env.GEMINI_TEXT_RPM_LIMIT || process.env.GEMINI_RPM_LIMIT || "5"],
    ["GEMINI_TTS_RPM_LIMIT", process.env.GEMINI_TTS_RPM_LIMIT || process.env.GEMINI_RPM_LIMIT || "5"],
    ["TTS_CACHE_ENABLED", process.env.TTS_CACHE_ENABLED || "1"],
    ["VOICE_PRIORITY_PAUSE_REACTIONS", process.env.VOICE_PRIORITY_PAUSE_REACTIONS || "1"],
    ["VOICE_TELEMETRY_ENDPOINT", "/api/voice-telemetry"],
  ];
}

const server = http.createServer(async (req, res) => {
  const url = (req.url || "/").split("?")[0];

  try {
    if (req.method === "GET" && (url === "/healthz" || url === "/api/healthz")) {
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ status: "ok" }));
      return;
    }

    if (req.method === "GET" && url === "/") {
      const initialBotStatus = await readBotStatus({ rootDir: ROOT_DIR });
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      res.end(
        renderVoiceDiagnosticsPage({
          commands: BOT_COMMANDS,
          envStatus: getEnvStatus(),
          runtimeConfig: getRuntimeConfig(),
          initialBotStatus,
        }),
      );
      return;
    }

    if (req.method === "GET" && url === "/assets/voice_diagnostics_parser.mjs") {
      const source = await fs.readFile(PARSER_ASSET_PATH, "utf8");
      res.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8" });
      res.end(source);
      return;
    }

    if (req.method === "GET" && url === "/assets/bot_status_dashboard.js") {
      const bundle = await fs.readFile(BOT_STATUS_BUNDLE_PATH, "utf8");
      res.writeHead(200, { "Content-Type": "application/javascript; charset=utf-8" });
      res.end(bundle);
      return;
    }

    if (req.method === "GET" && url === "/api/bot-status") {
      const payload = await readBotStatus({ rootDir: ROOT_DIR });
      res.writeHead(200, {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
      });
      res.end(JSON.stringify(payload));
      return;
    }

    if (req.method === "GET" && url === "/api/voice-telemetry") {
      const payload = await readVoiceTelemetry({ rootDir: ROOT_DIR });
      res.writeHead(200, {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
      });
      res.end(JSON.stringify(payload));
      return;
    }

    if (req.method === "POST" && url === "/api/voice-telemetry") {
      const auth = verifyTelemetryAuthHeader(req.headers.authorization);
      if (!auth.ok) {
        res.writeHead(auth.status, { "Content-Type": "application/json; charset=utf-8" });
        res.end(JSON.stringify({ error: auth.error }));
        return;
      }
      let body;
      try {
        body = await readJsonBody(req);
      } catch (err) {
        const status = Number.isInteger(err?.statusCode) ? err.statusCode : 400;
        res.writeHead(status, { "Content-Type": "application/json; charset=utf-8" });
        res.end(JSON.stringify({ error: err?.message || "Invalid request payload" }));
        return;
      }
      const saved = await saveRemoteTelemetrySnapshot(body, { rootDir: ROOT_DIR });
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(
        JSON.stringify({
          ok: true,
          received_at: saved.received_at,
          voice_connected: saved.voice_gateway.connected,
          dave_ready: saved.dave.session_ready,
          connected_user_count: saved.connected_user_count,
        }),
      );
      return;
    }

    if (req.method === "GET" && url === "/api/voice-diagnostics") {
      const payload = await readDiagnosticSnapshot();
      res.writeHead(200, {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
      });
      res.end(JSON.stringify(payload));
      return;
    }

    if (req.method === "POST" && url === "/api/voice-diagnostics/clear") {
      for (const filePath of [getDiagFilePath(), getTelemetryFilePath()]) {
        try {
          await fs.unlink(filePath);
        } catch (error) {
          if (!error || error.code !== "ENOENT") throw error;
        }
      }
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify({ cleared: true }));
      return;
    }

    res.writeHead(404, { "Content-Type": "application/json; charset=utf-8" });
    res.end(JSON.stringify({ error: "Not found" }));
  } catch (error) {
    console.error("HTTP server error:", error);
    res.writeHead(500, { "Content-Type": "application/json; charset=utf-8" });
    res.end(JSON.stringify({ error: "Internal server error" }));
  }
});

server.listen(PORT, HOST, () => {
  console.log(`Dev server listening on http://${HOST}:${PORT}`);
});

function shutdown() {
  server.close(() => process.exit(0));
}

process.on("SIGINT", shutdown);
process.on("SIGTERM", shutdown);

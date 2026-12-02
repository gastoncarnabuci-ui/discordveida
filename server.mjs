import fs from "node:fs/promises";
import http from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { formatHistoryExport, readBotHistory } from "./src/web/bot_history_helpers.mjs";
import { readBotStatus } from "./src/web/bot_status_helpers.mjs";
import { renderVoiceDiagnosticsPage } from "./src/web/voice_diagnostics_ui.mjs";

const PORT = Number(process.env.PORT) || 3000;
const HOST = "0.0.0.0";
const ROOT_DIR = path.dirname(fileURLToPath(import.meta.url));
const PARSER_ASSET_PATH = path.join(ROOT_DIR, "src", "web", "voice_diagnostics_parser.mjs");
const BOT_STATUS_BUNDLE_PATH = path.join(ROOT_DIR, "public", "assets", "bot_status_dashboard.js");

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

async function readDiagnosticSnapshot() {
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

async function readInsultsLog() {
  const logPath = path.resolve(ROOT_DIR, "data/insults_log.json");
  try {
    const raw = await fs.readFile(logPath, "utf8");
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed.insults) ? parsed.insults : [];
  } catch (error) {
    if (error && error.code === "ENOENT") return [];
    throw error;
  }
}

function getEnvStatus() {
  const hasBackupKeys = Boolean(
    process.env.GEMINI_BACKUP_API_KEYS ||
      process.env.GEMINI_API_KEYS ||
      process.env.GEMINI_API_KEY_2 ||
      process.env.GEMINI_API_KEY_3,
  );
  return [
    ["DISCORD_BOT_TOKEN", Boolean(process.env.DISCORD_BOT_TOKEN)],
    ["GEMINI_API_KEY", Boolean(process.env.GEMINI_API_KEY)],
    ["GEMINI_BACKUP_API_KEYS / GEMINI_API_KEY_2..10", hasBackupKeys],
    ["GEMINI_TTS_API_KEY", Boolean(process.env.GEMINI_TTS_API_KEY)],
    ["GEMINI_LIVE_API_KEY", Boolean(process.env.GEMINI_LIVE_API_KEY)],
    ["GEMINI_TOOLS_API_KEY", Boolean(process.env.GEMINI_TOOLS_API_KEY)],
    ["GEMINI_TRANSCRIBE_API_KEY", Boolean(process.env.GEMINI_TRANSCRIBE_API_KEY)],
    ["GEMINI_EMBEDDING_API_KEY", Boolean(process.env.GEMINI_EMBEDDING_API_KEY)],
    ["GEMINI_DECISIONS_API_KEY", Boolean(process.env.GEMINI_DECISIONS_API_KEY)],
    ["GEMINI_REACTIONS_API_KEY", Boolean(process.env.GEMINI_REACTIONS_API_KEY)],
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
  ];
}

const server = http.createServer(async (req, res) => {
  const parsedUrl = new URL(req.url || "/", "http://127.0.0.1");
  const url = parsedUrl.pathname;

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

    if (req.method === "GET" && url === "/api/voice-diagnostics") {
      const payload = await readDiagnosticSnapshot();
      res.writeHead(200, {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
      });
      res.end(JSON.stringify(payload));
      return;
    }

    if (req.method === "GET" && url === "/api/insults-log") {
      const insults = await readInsultsLog();
      res.writeHead(200, {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
      });
      res.end(JSON.stringify({ insults }));
      return;
    }

    if (req.method === "GET" && url === "/api/bot-history") {
      const dateParam = parsedUrl.searchParams.get("date") || "";
      const payload = await readBotHistory({ rootDir: ROOT_DIR, date: dateParam });
      res.writeHead(200, {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
      });
      res.end(JSON.stringify(payload));
      return;
    }

    if (req.method === "GET" && url === "/api/history-export") {
      const dateParam = parsedUrl.searchParams.get("date") || "";
      const formatParam = parsedUrl.searchParams.get("format") || "markdown";
      const history = await readBotHistory({ rootDir: ROOT_DIR, date: dateParam });
      const exported = formatHistoryExport({ history, format: formatParam });
      const fileDate = history.diary?.selectedDate || "snapshot";
      res.writeHead(200, {
        "Content-Type": exported.contentType,
        "Content-Disposition": `attachment; filename="veida-history-${fileDate}.${exported.extension}"`,
        "Cache-Control": "no-store",
      });
      res.end(exported.body);
      return;
    }

    if (req.method === "POST" && url === "/api/voice-diagnostics/clear") {
      try {
        await fs.unlink(getDiagFilePath());
      } catch (error) {
        if (!error || error.code !== "ENOENT") throw error;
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

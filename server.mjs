import fs from "node:fs/promises";
import http from "node:http";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { renderVoiceDiagnosticsPage } from "./src/web/voice_diagnostics_ui.mjs";

const PORT = Number(process.env.PORT) || 3000;
const HOST = "0.0.0.0";
const ROOT_DIR = path.dirname(fileURLToPath(import.meta.url));
const PARSER_ASSET_PATH = path.join(ROOT_DIR, "src", "web", "voice_diagnostics_parser.mjs");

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

function getEnvStatus() {
  return [
    ["DISCORD_BOT_TOKEN", Boolean(process.env.DISCORD_BOT_TOKEN)],
    ["GEMINI_API_KEY", Boolean(process.env.GEMINI_API_KEY)],
    ["GEMINI_REACTIONS_API_KEY", Boolean(process.env.GEMINI_REACTIONS_API_KEY)],
    ["GOOGLE_LANGUAGE_API_KEY", Boolean(process.env.GOOGLE_LANGUAGE_API_KEY)],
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
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
      res.end(
        renderVoiceDiagnosticsPage({
          commands: BOT_COMMANDS,
          envStatus: getEnvStatus(),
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

    if (req.method === "GET" && url === "/api/voice-diagnostics") {
      const payload = await readDiagnosticSnapshot();
      res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
      res.end(JSON.stringify(payload));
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

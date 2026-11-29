import http from "node:http";

const PORT = Number(process.env.PORT) || 3000;
const HOST = "0.0.0.0";

const BOT_COMMANDS = [
  { name: "/preguntar", description: "Consulta a Gemini (y habla si está en voz)" },
  { name: "/llamar", description: "Conecta el bot al canal de voz actual (Owners)" },
  { name: "/salir", description: "Desconecta el bot del canal de voz (Owners)" },
  { name: "/escuchar", description: "Activa respuestas al micrófono en llamada (Owners)" },
  { name: "/callar", description: "Detiene la escucha de voz (Owners)" },
  { name: "/probarvoz", description: "Envía una frase corta para probar la salida de audio" },
  { name: "/ayuda", description: "Muestra la lista de comandos" },
];

function escapeHtml(value) {
  return String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function renderHtml() {
  const envStatus = [
    ["DISCORD_BOT_TOKEN", Boolean(process.env.DISCORD_BOT_TOKEN)],
    ["GEMINI_API_KEY", Boolean(process.env.GEMINI_API_KEY)],
  ];

  const commandsHtml = BOT_COMMANDS.map(
    (cmd) =>
      `<li><code>${escapeHtml(cmd.name)}</code> — ${escapeHtml(cmd.description)}</li>`,
  ).join("");

  const envHtml = envStatus
    .map(([key, val]) => {
      const label = val ? "configurada" : "no configurada";
      return `<li><code>${escapeHtml(key)}</code>: ${escapeHtml(label)}</li>`;
    })
    .join("");

  return `<!doctype html>
<html lang="es">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Discord Answer Bot (Beida)</title>
    <style>
      body {
        font-family: system-ui, -apple-system, sans-serif;
        max-width: 720px;
        margin: 48px auto;
        padding: 0 20px;
        line-height: 1.55;
        color: #111827;
        background: #f9fafb;
      }
      .card {
        background: #ffffff;
        border: 1px solid #e5e7eb;
        border-radius: 10px;
        padding: 24px;
        margin-bottom: 16px;
      }
      h1 {
        margin: 0 0 8px;
        font-size: 1.5rem;
      }
      h2 {
        margin: 0 0 10px;
        font-size: 1.1rem;
      }
      code {
        background: #f3f4f6;
        padding: 2px 6px;
        border-radius: 4px;
        font-size: 0.9em;
      }
      ul {
        margin: 0;
        padding-left: 20px;
      }
      li + li {
        margin-top: 6px;
      }
      p {
        margin: 0 0 10px;
        color: #374151;
      }
    </style>
  </head>
  <body>
    <div class="card">
      <h1>Discord Answer Bot (Beida)</h1>
      <p>
        El bot principal está implementado en Python (<code>src/discord_bot/</code>) para
        ejecutarse en Replit mediante <code>uv run --locked python -m discord_bot</code>.
      </p>
      <p>
        Este servidor HTTP mantiene activo el puerto ${PORT} sin abrir conexiones reales a
        Discord ni consumir cuota de Gemini.
      </p>
    </div>
    <div class="card">
      <h2>Comandos del bot</h2>
      <ul>${commandsHtml}</ul>
    </div>
    <div class="card">
      <h2>Configuración detectada</h2>
      <ul>
        ${envHtml}
      </ul>
    </div>
  </body>
</html>`;
}

const server = http.createServer((req, res) => {
  const url = (req.url || "/").split("?")[0];

  if (url === "/healthz" || url === "/api/healthz") {
    res.writeHead(200, { "Content-Type": "application/json; charset=utf-8" });
    res.end(JSON.stringify({ status: "ok" }));
    return;
  }

  if (url === "/") {
    res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
    res.end(renderHtml());
    return;
  }

  res.writeHead(404, { "Content-Type": "application/json; charset=utf-8" });
  res.end(JSON.stringify({ error: "Not found" }));
});

server.listen(PORT, HOST, () => {
  console.log(`Dev server listening on http://${HOST}:${PORT}`);
});

function shutdown() {
  server.close(() => process.exit(0));
}

process.on("SIGINT", shutdown);
process.on("SIGTERM", shutdown);

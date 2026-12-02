# Plan de Implementación - Replit (Bot + Servidor Web Concurrente)

Este plan de implementación detalla la configuración optimizada para Replit, asegurando que tanto el bot de Discord como el servidor web (`server.mjs`) corran simultáneamente, con soporte para Node.js, Python 3.11, librerías nativas (`libopus`, `ffmpeg`, `sqlite`) y versiones verificadas en `requirements.txt`.

## 1. Configuración de Replit (`.replit` y `replit.nix`)

### A. Archivo `.replit`
Para levantar simultáneamente el servidor web Node.js (`server.mjs` en puerto 3000) y el bot de Python (`python -m discord_bot`) en segundo plano sin que Replit los termine (evitando `cloudrun`), se configura un script de arranque concurrente:
```toml
run = "node server.mjs & python -m discord_bot"
language = "python"

[nix]
channel = "stable-23_11"

[unitTest]
language = "python"
runner = "unittest"
```

### B. Archivo `replit.nix`
Incluir Node.js y las librerías nativas del sistema (`libopus`, `ffmpeg`, `sqlite`, `git`, Python 3.11):
```nix
{ pkgs }: {
  deps = [
    pkgs.python311
    pkgs.python311Packages.pip
    pkgs.nodejs
    pkgs.nodePackages.npm
    pkgs.libopus
    pkgs.ffmpeg
    pkgs.git
    pkgs.sqlite
  ];
}
```

## 2. Entorno Python y Verificación de `requirements.txt`
- Instalación estándar mediante pip en Replit: `pip install -r requirements.txt`.
- Las versiones en `requirements.txt` están estrictamente pineadas para evitar conflictos de dependencias:
  - `discord-py==2.7.1`
  - `google-genai==3.6.1`
  - `davey==0.2.0`
  - `pynacl==1.6.2`
  - `audioop-lts==0.2.2`
  - `aiohttp==3.14.5`, `pydantic==2.14.4`, `httpx2`, `requests==2.34.2`, etc.
  - Paquete auxiliar de voz: `discord-ext-voice-recv-dave @ git+https://github.com/Boschaynamo/discord-ext-voice-recv-dave.git@f19aff9e5832d79dd93c192edef9e251f549ebe4`.

## 3. Persistencia Local en la Carpeta `data/`
- Almacenamiento local persistente en Replit:
  - `data/bot_history.db`: Base de datos SQLite (WAL mode).
  - `data/bot_history_snapshot.json`: Snapshot atómico de conversaciones recientes.
  - `data/diary/YYYY-MM-DD.md`: Bitácora diaria automática que registra estado de ánimo, interacciones y notas de comportamiento del bot, leída al reiniciar sin gastar cuota de API LLM.

## 4. Panel Web y Integración en Replit
- El servidor `server.mjs` expone el panel interactivo (`BotStatusDashboard.tsx`) y los endpoints `/api/bot-status`, `/api/bot-history` y `/api/history-export`.
- Al correr concurrentemente con el bot, el panel reflejará en tiempo real el estado de conexión, contadores y bitácoras del bot en Replit.

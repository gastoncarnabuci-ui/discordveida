# V.E.I.D.A · Discord Answer Bot

Bot de Discord en Python con personalidad original de supercomputadora sarcástica en español, soporte de voz con cifrado **DAVE E2EE**, herramientas optimizadas para **capa gratuita** y consola web en Node.js + React para monitorear cuotas, estado de ánimo, interlocutores, **Bitácora Diaria por fecha** e historial de Replit/Git.

## Qué hace

### Comandos e interacción en Discord
- `/preguntar`: responde consultas de texto (y las lee en voz si el bot está conectado a una llamada).
- Responde únicamente cuando lo **mencionan** o **responden** a uno de sus mensajes (sin auto-conversación libre en `#general`).
- Reacciona con emojis usando una API/clave independiente cuando no hay prioridad de voz activa.
- Voz en llamada (rol `Owners:purple_heart:` o configurable):
  - Entrada automática cuando un Owner entra a un canal de voz, o manual con `/llamar` y `/salir`.
  - `/escuchar` y `/callar`: activa o detiene la escucha del micrófono con compuerta DAVE (`SessionStatus.active`) y detector de palabra de activación (*Veida* / *Veidita*).
  - `/probarvoz`: reproduce una frase corta de prueba.
  - `/reiniciar`: reinicia el proceso del bot (solo Owners).
- Suite adicional optimizada para **APIs gratuitas**:
  - `/live` y `/traducirvoz`, `/buscar` (`google_search`), `/analizarurl` (`url_context`), `/mapa` (`google_maps`), `/pensar`, `/transcribir`, `/analizarimagen`, `/dueto`, `/dibujar`, `/musica`, `/animar`, `/mundo`, `/resolver`, `/investigar` y `/recordar` (`gemini-embedding-2`).
- `/ayuda`: muestra la lista actualizada de comandos.

### Memoria persistente, estado de ánimo y Bitácora Diaria (0 costo extra de API)
- **Bitácora Diaria por fecha (`data/diary/YYYY-MM-DD.md`)**:
  - Al iniciar, verifica si existe el archivo del día; si no existe, lo crea automáticamente heredando el estado reciente del día anterior, y si ya existe (reinicio en el mismo día), lo conserva y sigue escribiendo sin sobrescribirlo.
  - Registra interacciones relevantes, cómo respondió (`normal`, `canned`, `cached`, `backup_free`, `short`, `insult_penalty`, `ignored`), cambios de ánimo y reglas activas.
  - Al reiniciar, lee de forma acotada las notas recientes y reglas del día para recuperar el tono y decidir si aplicar cooldown extendido o ignorar temporalmente a usuarios por insultos/spam repetitivo antes de consumir cuota de API.
- **Motor determinístico de estado de ánimo**: calcula localmente el estado (`sarcastic_calm`, `engaged`, `playful`, `irritated`, `tired_quota`), energía e irritación (`0–100`) sin llamadas adicionales a LLMs.
- **SQLite + Snapshot JSON**: persiste usuarios/interlocutores (`text_count`, `voice_count`, `insult_count`, afinidad y políticas), conversaciones y eventos de ánimo en `data/bot_history.db` y publica un resumen atómico en `data/bot_history_snapshot.json`.

### Panel Web de Diagnóstico e Historial (`server.mjs`)
- **Bot Status & Quota**: estado del proceso, conexión de voz/DAVE, límites RPM, intervalos de espera y cuotas diarias restantes (`America/Los_Angeles`).
- **Mood, Daily Diary & Social Pulse**: humor actual, entradas de la bitácora del día, top interlocutores (ranking con filtro interactivo por usuario) y cuota ahorrada gracias a respuestas pregrabadas/caché.
- **Daily Diary, Conversations & Replit / Git History**: selector por fecha `YYYY-MM-DD`, búsqueda en vivo, pestañas (`All`, `Daily Diary`, `Conversations`, `Voice`, `Mood Shifts`, `Replit & Git`), lectura de `replit.md` y commits locales (o `GITHUB_REPO` público con caché `ETag` 304) y descarga portable en **Markdown** o **JSON**.
- **Voice Diagnostics**: inspección de `TEMP_VOICE_STATE`, `TEMP_VOICE_DIAG` y `TEMP_RAW_PACKET_WINDOW` (ocultos en producción salvo `DEBUG_VOICE=1`).

## Modelos y control de cuota gratuita

- **Texto / comprensión de voz**: `gemini-3.1-flash-lite` (respaldo: `gemini-4-hydrogen`).
- **Síntesis de voz (TTS)**: `gemini-3.8-flash-lite-tts` (respaldo: `gemini-3.8-flash-tts`, voz `Charon`).
- **Protección de cuota**: límites diarios configurables (`DAILY_TEXT_LIMIT=20`, `DAILY_TTS_LIMIT=10`), control por minuto (`5 RPM`), intervalos de espera (`35s`), caché TTS en disco/memoria, respuestas pregrabadas y caché semántica antes de llamar a Gemini, rotación automática de claves ante `429` y respaldo opcional gratuito con OpenRouter (`OPENROUTER_API_KEY`).

## Configuración

Guarda tus credenciales en **Secrets** (nunca en el código) tomando `.env.example` como referencia:

- **Requeridos**: `DISCORD_BOT_TOKEN`, `GEMINI_API_KEY`.
- **Opcionales recomendados**:
  - `GEMINI_BACKUP_API_KEYS` o `GEMINI_API_KEY_2..10`, `OPENROUTER_API_KEY`.
  - Claves dedicadas por función: `GEMINI_TTS_API_KEY`, `GEMINI_LIVE_API_KEY`, `GEMINI_TOOLS_API_KEY`, `GEMINI_TRANSCRIBE_API_KEY`, `GEMINI_EMBEDDING_API_KEY`, `GEMINI_DECISIONS_API_KEY`, `GEMINI_REACTIONS_API_KEY`.
  - Voz y canales: `VOICE_AUTOJOIN_ROLE_NAME`, `VOICE_AUTOJOIN_ROLE_ID`, `VOICE_ANNOUNCEMENT_CHANNEL_ID`, `DEBUG_VOICE=0`.
  - Memoria, bitácora y sincronización: `BOT_HISTORY_DB`, `BOT_HISTORY_SNAPSHOT`, `BOT_DIARY_DIR`, `BOT_DIARY_TZ`, `GITHUB_REPO`.

### Permisos de Discord requeridos
1. En Discord Developer Portal → **Bot → Privileged Gateway Intents**, activa **Message Content Intent**.
2. En **OAuth2 → URL Generator**, selecciona `bot` y `applications.commands` con permisos para ver canales, enviar mensajes, leer historial, usar comandos y conectar/hablar en canales de voz.

## Ejecutar y verificar

```bash
# Bot de Discord (Python 3.11+)
uv run python -m discord_bot

# Panel web de diagnóstico e historial (puerto 3000)
npm run dev

# Compilación y verificación completa (UI + Python + tests)
npm run build
npm run lint
```

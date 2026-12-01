# Discord Answer Bot

Bot de Discord en Python que responde en español con humor seco y sarcástico. Parte Python (el bot) y parte Node (una API y una base de datos que el bot no usa).

## Run & Operate

- `uv run --locked python -m discord_bot` — corre el bot (es lo que arranca el workflow "Discord Bot")
- Secrets requeridos: `DISCORD_BOT_TOKEN`, `GEMINI_API_KEY`
- Secrets opcionales de respaldo y rotación automática (ante 429 / cuota): `GEMINI_BACKUP_API_KEYS` (separadas por coma) o `GEMINI_API_KEY_2` .. `GEMINI_API_KEY_10`, `GEMINI_KEY_COOLDOWN_SECONDS` (default 65)
- Secrets opcionales dedicados por función (proyectos gratis separados en AI Studio): `GEMINI_LIVE_API_KEY` (`/live`, `/traducirvoz`), `GEMINI_TOOLS_API_KEY` (`/buscar`, `/analizarurl`, `/mapa`, `/pensar`), `GEMINI_TTS_API_KEY` (`/dueto`, voz TTS), `GEMINI_TRANSCRIBE_API_KEY` (`/transcribir`, `/escuchar`), `GEMINI_EMBEDDING_API_KEY` (`/recordar`, caché semántica), `GEMINI_DECISIONS_API_KEY`, `GEMINI_REACTIONS_API_KEY`
- Opcionales de voz: `VOICE_AUTOJOIN_ROLE_NAME`, `VOICE_AUTOJOIN_ROLE_ID`, `VOICE_ANNOUNCEMENT_CHANNEL_ID`
- No apretar Run más de una vez, y detener el workflow desde Replit antes de volver a probar. Cerrar la pestaña no garantiza que se apague.
- Verificar AI Studio antes de probar: si RPD está al tope, cualquier prueba da 429.
- Parte Node (no la usa el bot): `pnpm --filter @workspace/api-server run dev` (puerto 8080), `pnpm run typecheck`, `pnpm run build`, `pnpm --filter @workspace/db run push` (solo dev).

## Modelos y cuota

- Texto: `gemini-3.1-flash-lite` (fallback: `gemini-4-hydrogen`). Voz (TTS): `gemini-3.8-flash-lite-tts` (fallback: `gemini-3.8-flash-tts`).
- Plan gratuito: 5 RPM texto / 5 RPM voz (aislados); límites diarios `DAILY_TEXT_LIMIT` (default 20), `DAILY_TTS_LIMIT` (default 10).
- Intervalos de rate-pacing en capa gratuita (`.env` / `quota.py`): `GEMINI_TEXT_INTERVAL_SECONDS = 35.0` s (`DEFAULT_TEXT_INTERVAL_SECONDS`) y `GEMINI_TTS_INTERVAL_SECONDS = 35.0` s (`DEFAULT_TTS_INTERVAL_SECONDS`).
- La escucha (`/escuchar`) es la que más consume: cada frase que pasa el filtro es una llamada.
- Cupo global de escucha: 3 solicitudes por minuto (`voice_input.py`), mínimo de frase 1.5 s.
- Cuota diaria persistente (`data/gemini_quota.json`): reinicio a medianoche en `America/Los_Angeles`.
## Estado de la voz (abierto)

- La conexión de voz se completa, pero la sesión DAVE nunca llega a `ready=True`. El gateway manda `SESSION_DESCRIPTION` (versión 1), y los commits MLS (op 29) se procesan sin error, pero no llega `MLS_WELCOME` (op 30).
- Por eso todo el audio entrante se descarta antes de llamar a `decrypt()`.
- Versiones verificadas: `discord-py 2.7.1`, `davey 0.2.0`, fork `discord-ext-voice-recv-dave` en el commit `f19aff9e`. No hay incompatibilidad evidente.
- Diagnóstico temporal instalado en `.pythonlibs` (no en Git). Revertirlo antes de cualquier commit.

## Dónde están las cosas

- `src/discord_bot/__main__.py`: entrada (`python -m discord_bot`).
- `src/discord_bot/bot.py`: comandos, eventos, `#general`, roles Owners.
- `src/discord_bot/ai.py`: única parte que llama a Gemini (texto, voz de entrada, TTS). Cooldown por usuario y reintentos.
- `src/discord_bot/voice.py`: cola de salida de voz.
- `src/discord_bot/voice_input.py`: recepción de audio por usuario, cupo y mínimo de frase.
- `tests/`: unit tests. No validan DAVE; eso solo se prueba en una llamada real.

## Decisiones de arquitectura

- El cupo de voz es un `deque` a nivel de módulo: es por proceso, no por servidor. Con un solo servidor alcanza.
- La personalidad vive en `SYSTEM_PROMPT` (`ai.py`). Apagar voz o bajar llamadas no cambia el tono.
- Los errores 429 no se reintentan en `ai.py` (solo se reintentan 500, 502, 503, 504 y UNAVAILABLE).
- Hay dos cosas que no conviene mezclar: la cuota de texto y la de voz son proyectos distintos a futuro, para aislar fallos.

## Producto

- `/preguntar`: pregunta a Gemini en texto. Si el bot está en voz, también habla.
- Menciones y respuestas al bot: respuesta de texto.
- `#general`: solo responde cuando mencionan o responden al bot (auto-conversación desactivada).
- `/llamar` y `/salir`: conectar y desconectar (solo rol Owners).
- `/escuchar` y `/callar`: activar y pausar la escucha (solo Owners). El audio se procesa en memoria; no se guardan grabaciones.
- `/probarvoz`: frase corta para comprobar la salida de voz (una llamada de TTS).
- `/ayuda`: lista de comandos.
- Personalidad: sarcástica y seca, la respuesta correcta va primero. Sin insultos a rasgos personales ni a temas sensibles.

## Preferencias del usuario

- Personalidad sarcástica e irónica, que sigue priorizando respuestas correctas.
- Quiere que el bot consuma lo mínimo posible sin perder personalidad.

## Pendientes

- Resolver DAVE (ver "Estado de la voz").
- Cambios de cuota de los sábados (ver plan).
- Nombre "Beida": que responda al decirlo en la llamada (requiere detector local, no está hecho).
- Historial por usuario en base de datos (no está hecho; hoy el contexto es temporal).

## Gotchas

- Message Content Intent habilitado en el Developer Portal (para menciones).
- La cuota de Gemini es la del proyecto asociado a `GEMINI_API_KEY`.
- La voz de entrada requiere DAVE, permisos de Connect/Speak, ffmpeg y libopus (ambos están en `.replit`).
- El contexto de conversación es temporal y se borra al reiniciar.

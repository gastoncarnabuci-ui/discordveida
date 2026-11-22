# Discord Answer Bot

Bot de Discord en Python que responde en español con humor seco y sarcástico. Usa una personalidad original de supercomputadora de ciencia ficción; no imita a Ultrón ni a otro personaje.

## Qué hace

- Responde a `/preguntar`.
- También responde cuando lo mencionan o le responden en un mensaje.
- Participa de vez en cuando en `#general`, con un límite para evitar spam.
- Lee sus respuestas en voz alta si está conectado a una llamada.
- Entra automáticamente cuando alguien con el rol `Owners:purple_heart:` se conecta; `/llamar` permite llamarlo manualmente y `/salir` lo desconecta.
- `/escuchar` activa respuestas a lo que se dice en la llamada; `/callar` detiene la escucha. Solo Owners puede activar o parar esa función.
- `/probarvoz` envía una frase corta para comprobar que el bot pueda hablar en el canal.
- Publica en `#general` quién hizo que el bot entrara y a qué canal de voz se unió.
- `/ayuda` muestra los comandos y sus funciones.
- Mantiene un contexto breve separado por usuario y canal. El historial solo vive mientras el proceso está encendido.
- Prioriza respuestas correctas y admite cuando no sabe. No tiene navegación web ni puede garantizar que cada respuesta sea correcta.
- Evita pings involuntarios en las respuestas y limita la frecuencia de preguntas por usuario.
- Usa Google Gemini (`gemini-4-hydrogen`) para responder y `gemini-3.8-flash-tts` con la voz `Leda` para generar voz juvenil y brillante.

## Configuración en Replit

Los siguientes valores deben guardarse en **Secrets**, nunca en el código ni en archivos `.env`:

- `DISCORD_BOT_TOKEN`: token del bot creado en Discord Developer Portal.
- `GEMINI_API_KEY`: clave de Google Gemini. Las solicitudes están sujetas a la cuota y facturación del proyecto asociado a esa clave.

Opcional:

- `VOICE_AUTOJOIN_ROLE_NAME`: nombre del rol autorizado para activar la entrada automática; por defecto `Owners:purple_heart:`.
- `VOICE_AUTOJOIN_ROLE_ID`: opcional, ID del rol si prefieres una referencia estable al nombre.
- `VOICE_ANNOUNCEMENT_CHANNEL_ID`: opcional, ID del canal de avisos. Si no se configura, el bot busca `#general`.

## Crear e invitar el bot

1. En Discord Developer Portal, crea una aplicación y añade un usuario de bot.
2. Copia el token del bot directamente a Replit Secrets como `DISCORD_BOT_TOKEN`. No lo publiques ni lo pegues en un canal.
3. En **Bot → Privileged Gateway Intents**, habilita **Message Content Intent** para que el bot pueda leer las preguntas de los mensajes que lo mencionan.
4. En **OAuth2 → URL Generator**, selecciona los ámbitos `bot` y `applications.commands`.
5. Dale solo los permisos necesarios: ver canales, enviar mensajes, leer el historial, usar comandos de aplicación y conectarse/hablar en canales de voz. Abre el enlace generado e invita el bot a tu servidor.
6. Añade `GEMINI_API_KEY` en Replit Secrets.

El rol y el canal de voz deben existir en el servidor. El bot también necesita permiso para enviar mensajes en `#general` y permisos de conectar/hablar en voz. Al activar `/escuchar`, el audio se envía a Gemini para procesarlo; el bot no guarda grabaciones localmente. Las solicitudes usan la cuota del proyecto asociado a `GEMINI_API_KEY`.

## Ejecutar

El workflow **Discord Bot** mantiene el bot conectado. También puedes iniciarlo con:

```bash
uv run python -m discord_bot
```

Los comandos se sincronizan directamente con cada servidor al iniciar para que aparezcan enseguida. No compartas ninguno de los tokens.

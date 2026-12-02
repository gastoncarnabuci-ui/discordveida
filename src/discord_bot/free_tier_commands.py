from __future__ import annotations

import io
import logging
from collections.abc import Awaitable, Callable

import discord
from discord import app_commands
from discord.ext import commands

from .ai import AnswerService
from .content_filter import SEXUAL_REFUSAL_MESSAGE, is_sexual_query
from .decision_router import DecisionRouter
from .free_tier_apis import FreeTierGeminiApis, read_attachment_audio_bytes
from .image_attachments import read_attachment_image_bytes
from .voice import VoiceOutput

logger = logging.getLogger(__name__)


def register_free_tier_commands(
    bot: commands.Bot,
    *,
    answer_service: AnswerService,
    voice_output: VoiceOutput,
    decision_router: DecisionRouter,
    has_owner_role: Callable[[discord.Member], bool],
    resolve_user_name: Callable[[object | None], str],
    format_user_reply: Callable[[str, str], str],
    format_reply: Callable[[str], str],
    speak_if_connected: Callable[..., Awaitable[bool]],
) -> FreeTierGeminiApis:
    """Registra comandos slash adicionales compatibles con la versión gratuita de Gemini API."""
    apis = FreeTierGeminiApis(answer_service)

    async def _is_blocked_content(text: str) -> bool:
        if not text:
            return False
        if is_sexual_query(text):
            return True
        decision = await decision_router.evaluate(text)
        return decision.is_sexual

    @bot.tree.command(
        name="live",
        description="Conversa con Gemini Flash Live (audio nativo + texto en capa gratuita).",
    )
    @app_commands.describe(prompt="Mensaje para la sesión Gemini Flash Live")
    async def live_cmd(interaction: discord.Interaction, prompt: str) -> None:
        user_name = resolve_user_name(interaction.user)
        if await _is_blocked_content(prompt):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        transcript, wav_bytes, ok = await apis.live_voice_chat(prompt)
        addressed = format_user_reply(user_name, transcript)
        files = [discord.File(io.BytesIO(wav_bytes), filename="veida_live.wav")] if wav_bytes else []
        await interaction.followup.send(
            format_reply(addressed),
            files=files,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if ok and wav_bytes and interaction.guild_id is not None:
            await voice_output.enqueue(
                interaction.guild_id,
                addressed,
                fallback_channel=interaction.channel,
                audio_bytes=wav_bytes,
            )

    @bot.tree.command(
        name="traducirvoz",
        description="Traduce texto o un audio adjunto con voz usando Live Translate / Flash Live.",
    )
    @app_commands.describe(
        idioma="Idioma destino (ej: en, es, pt, fr, ja, it, de)",
        texto="Texto opcional para traducir y locutar",
        archivo="Audio opcional (.wav, .mp3, .ogg, .webm) para traducir",
    )
    async def traducirvoz_cmd(
        interaction: discord.Interaction,
        idioma: str,
        texto: str | None = None,
        archivo: discord.Attachment | None = None,
    ) -> None:
        user_name = resolve_user_name(interaction.user)
        if texto and await _is_blocked_content(texto):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        audio_bytes: bytes | None = None
        audio_mime: str | None = None
        if archivo is not None:
            loaded = await read_attachment_audio_bytes(archivo)
            if loaded is None:
                await interaction.followup.send(
                    format_reply(
                        format_user_reply(
                            user_name,
                            "El archivo no es un audio válido (.wav, .mp3, .ogg, .webm, .m4a) o supera 8 MB.",
                        )
                    ),
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                return
            audio_bytes, audio_mime = loaded

        translated, wav_bytes, ok = await apis.translate_live_or_text(
            target_lang=idioma,
            text=texto,
            audio_bytes=audio_bytes,
            audio_mime=audio_mime,
        )
        addressed = format_user_reply(user_name, translated)
        files = [discord.File(io.BytesIO(wav_bytes), filename="veida_traduccion.wav")] if wav_bytes else []
        await interaction.followup.send(
            format_reply(addressed),
            files=files,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if ok and wav_bytes and interaction.guild_id is not None:
            await voice_output.enqueue(
                interaction.guild_id,
                addressed,
                fallback_channel=interaction.channel,
                audio_bytes=wav_bytes,
            )

    @bot.tree.command(
        name="buscar",
        description="Busca información actualizada en la web con Google Search Grounding.",
    )
    @app_commands.describe(consulta="Tema o pregunta actual para buscar en Google")
    async def buscar_cmd(interaction: discord.Interaction, consulta: str) -> None:
        user_name = resolve_user_name(interaction.user)
        if await _is_blocked_content(consulta):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        result = await apis.search_web(consulta)
        addressed = format_user_reply(user_name, result)
        await interaction.followup.send(
            format_reply(addressed),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bot.tree.command(
        name="analizarurl",
        description="Lee y resume una página web pública usando URL Context de Gemini.",
    )
    @app_commands.describe(
        url="URL pública (http:// o https://)",
        pregunta="Pregunta opcional sobre el contenido de esa página",
    )
    async def analizarurl_cmd(
        interaction: discord.Interaction,
        url: str,
        pregunta: str | None = None,
    ) -> None:
        user_name = resolve_user_name(interaction.user)
        if pregunta and await _is_blocked_content(pregunta):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        result = await apis.analyze_url(url, question=pregunta)
        addressed = format_user_reply(user_name, result)
        await interaction.followup.send(
            format_reply(addressed),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bot.tree.command(
        name="mapa",
        description="Encuentra lugares reales y enlaces de Google Maps con Gemini.",
    )
    @app_commands.describe(busqueda="Lugar, ciudad o tipo de sitio (ej: pizzerías en Palermo)")
    async def mapa_cmd(interaction: discord.Interaction, busqueda: str) -> None:
        user_name = resolve_user_name(interaction.user)
        if await _is_blocked_content(busqueda):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        result = await apis.search_maps(busqueda)
        addressed = format_user_reply(user_name, result)
        await interaction.followup.send(
            format_reply(addressed),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bot.tree.command(
        name="pensar",
        description="Usa Gemini 4 Hydrogen con razonamiento profundo (lógica, código, matemática).",
    )
    @app_commands.describe(consulta="Problema complejo para analizar paso a paso")
    async def pensar_cmd(interaction: discord.Interaction, consulta: str) -> None:
        user_name = resolve_user_name(interaction.user)
        if await _is_blocked_content(consulta):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        result = await apis.deep_think(consulta, user_name=user_name)
        addressed = format_user_reply(user_name, result)
        await interaction.followup.send(
            format_reply(addressed),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await speak_if_connected(interaction.guild_id, addressed)

    @bot.tree.command(
        name="transcribir",
        description="Transcribe un archivo o nota de voz adjunta con gemini-3.1-flash-lite.",
    )
    @app_commands.describe(archivo="Archivo de audio (.wav, .mp3, .ogg, .webm, .m4a, .flac)")
    async def transcribir_cmd(
        interaction: discord.Interaction,
        archivo: discord.Attachment,
    ) -> None:
        user_name = resolve_user_name(interaction.user)
        await interaction.response.defer(thinking=True)
        loaded = await read_attachment_audio_bytes(archivo)
        if loaded is None:
            await interaction.followup.send(
                format_reply(
                    format_user_reply(
                        user_name,
                        "Necesito un audio válido (.wav, .mp3, .ogg, .webm, .m4a, .flac) de hasta 8 MB.",
                    )
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        audio_bytes, mime_type = loaded
        transcript = await apis.transcribe_audio_attachment(audio_bytes, mime_type)
        addressed = format_user_reply(user_name, transcript)
        await interaction.followup.send(
            format_reply(addressed),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bot.tree.command(
        name="analizarimagen",
        description="Analiza una imagen adjunta con visión multimodal gratuita (gemini-3.1-flash-lite).",
    )
    @app_commands.describe(
        imagen="Imagen adjunta (.png, .jpg, .webp)",
        pregunta="Qué quieres que V.E.I.D.A. analice en la imagen",
    )
    async def analizarimagen_cmd(
        interaction: discord.Interaction,
        imagen: discord.Attachment,
        pregunta: str | None = None,
    ) -> None:
        user_name = resolve_user_name(interaction.user)
        prompt = (pregunta or "").strip() or "Analiza esta imagen adjunta con tu estilo V.E.I.D.A."
        if await _is_blocked_content(prompt):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        loaded = await read_attachment_image_bytes(imagen)
        if loaded is None:
            await interaction.followup.send(
                format_reply(
                    format_user_reply(
                        user_name,
                        "Adjunta una imagen PNG, JPEG o WebP de hasta 8 MB.",
                    )
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        channel_id = interaction.channel_id or interaction.user.id
        answer = await answer_service.answer(
            user_id=interaction.user.id,
            channel_id=channel_id,
            question=prompt,
            user_name=user_name,
            image_parts=[loaded],
        )
        addressed = format_user_reply(user_name, answer)
        await interaction.followup.send(
            format_reply(addressed),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bot.tree.command(
        name="dueto",
        description="Genera un mini-diálogo hablado a 2 voces (gemini-3.8-flash-tts).",
    )
    @app_commands.describe(tema="Tema breve para la escena entre Veida y su copiloto")
    async def dueto_cmd(interaction: discord.Interaction, tema: str) -> None:
        user_name = resolve_user_name(interaction.user)
        if await _is_blocked_content(tema):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        script, wav_bytes, ok = await apis.generate_dueto(tema)
        addressed = format_user_reply(user_name, script)
        files = [discord.File(io.BytesIO(wav_bytes), filename="veida_dueto.wav")] if wav_bytes else []
        await interaction.followup.send(
            format_reply(addressed),
            files=files,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if ok and wav_bytes and interaction.guild_id is not None:
            await voice_output.enqueue(
                interaction.guild_id,
                addressed,
                fallback_channel=interaction.channel,
                audio_bytes=wav_bytes,
            )

    @bot.tree.command(
        name="recordar",
        description="Guarda una FAQ en la memoria semántica (gemini-embedding-2, Owners).",
    )
    @app_commands.describe(
        pregunta="Pregunta frecuente de ejemplo",
        respuesta="Respuesta que V.E.I.D.A. devolverá sin gastar cuota generativa",
    )
    async def recordar_cmd(
        interaction: discord.Interaction,
        pregunta: str,
        respuesta: str,
    ) -> None:
        member = interaction.user
        if interaction.guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "Este comando solo funciona dentro de un servidor.",
                ephemeral=True,
            )
            return
        if not has_owner_role(member):
            await interaction.response.send_message(
                "Solo el rol Owners puede guardar entradas en la memoria semántica.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        _, feedback = await apis.save_faq(pregunta, respuesta, guild_id=interaction.guild.id)
        await interaction.followup.send(feedback, ephemeral=True)

    @bot.tree.command(
        name="dibujar",
        description="Alternativa gratis a Nano Banana: genera gráficos/ilustraciones PNG con code_execution.",
    )
    @app_commands.describe(descripcion="Gráfico, diagrama, fractal o escena geométrica a dibujar")
    async def dibujar_cmd(interaction: discord.Interaction, descripcion: str) -> None:
        user_name = resolve_user_name(interaction.user)
        if await _is_blocked_content(descripcion):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        caption, img_bytes, ext = await apis.draw_image_free(descripcion)
        addressed = format_user_reply(user_name, caption)
        files = [discord.File(io.BytesIO(img_bytes), filename=f"veida_dibujo.{ext or 'png'}")] if img_bytes else []
        await interaction.followup.send(
            format_reply(addressed),
            files=files,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bot.tree.command(
        name="musica",
        description="Alternativa gratis a Lyria: compone acordes, letra y audio WAV sintetizado.",
    )
    @app_commands.describe(tema="Estilo musical, ambiente o tema de la canción")
    async def musica_cmd(interaction: discord.Interaction, tema: str) -> None:
        user_name = resolve_user_name(interaction.user)
        if await _is_blocked_content(tema):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        summary, wav_bytes, ok = await apis.compose_music_free(tema)
        addressed = format_user_reply(user_name, summary)
        files = [discord.File(io.BytesIO(wav_bytes), filename="veida_musica.wav")] if wav_bytes else []
        await interaction.followup.send(
            format_reply(addressed),
            files=files,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if ok and wav_bytes and interaction.guild_id is not None:
            await voice_output.enqueue(
                interaction.guild_id,
                addressed,
                fallback_channel=interaction.channel,
                audio_bytes=wav_bytes,
            )

    @bot.tree.command(
        name="animar",
        description="Alternativa gratis a Veo: storyboard en 4 escenas + clip animado GIF.",
    )
    @app_commands.describe(escena="Idea o escena para el storyboard animado")
    async def animar_cmd(interaction: discord.Interaction, escena: str) -> None:
        user_name = resolve_user_name(interaction.user)
        if await _is_blocked_content(escena):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        summary, gif_bytes, _ = await apis.animate_storyboard_free(escena)
        addressed = format_user_reply(user_name, summary)
        files = [discord.File(io.BytesIO(gif_bytes), filename="veida_clip.gif")] if gif_bytes else []
        await interaction.followup.send(
            format_reply(addressed),
            files=files,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bot.tree.command(
        name="mundo",
        description="Alternativa gratis a Genie 4: aventura de mundo interactivo por turnos.",
    )
    @app_commands.describe(accion="Tu acción o inicio de aventura (escribe 'reiniciar' para nueva partida)")
    async def mundo_cmd(interaction: discord.Interaction, accion: str) -> None:
        user_name = resolve_user_name(interaction.user)
        if await _is_blocked_content(accion):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        channel_id = interaction.channel_id or interaction.user.id
        reply = await apis.play_world_turn(
            channel_id=channel_id,
            user_id=interaction.user.id,
            action=accion,
            user_name=user_name,
        )
        addressed = format_user_reply(user_name, reply)
        await interaction.followup.send(
            format_reply(addressed),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await speak_if_connected(interaction.guild_id, addressed)

    @bot.tree.command(
        name="resolver",
        description="Alternativa gratis a Pro/Carbon: thinking HIGH + Python code_execution verificado.",
    )
    @app_commands.describe(problema="Problema matemático, lógica o código a verificar")
    async def resolver_cmd(interaction: discord.Interaction, problema: str) -> None:
        user_name = resolve_user_name(interaction.user)
        if await _is_blocked_content(problema):
            addressed = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.response.send_message(
                format_reply(addressed),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True)
        result = await apis.solve_pro_free(problema, user_name=user_name)
        addressed = format_user_reply(user_name, result)
        await interaction.followup.send(
            format_reply(addressed),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bot.tree.command(
        name="sentimientos",
        description="Muestra el estado emocional actual del bot, su nivel de energía, irritación y bitácora.",
    )
    async def sentimientos_cmd(interaction: discord.Interaction) -> None:
        user_name = resolve_user_name(interaction.user)
        try:
            from .history_store import get_history_store
            store = get_history_store()
            snapshot = store.get_history_snapshot()
            mood_info = snapshot.get("current_mood", {})
            mood = mood_info.get("mood", "sarcastic_calm")
            energy = mood_info.get("energy", 80)
            irritation = mood_info.get("irritation", 10)
            reason = mood_info.get("trigger_reason", "Operación estable")
            
            feelings_msg = (
                f"🧠 **¿Que si siento algo?** ¡Claro que sí! Aquí tienes mi estado interno actual:\n"
                f"• **Ánimo:** `{mood}`\n"
                f"• **Energía:** `{energy}/100`\n"
                f"• **Irritación:** `{irritation}/100`\n"
                f"• **Motivo/Reflexión:** *\"{reason}\"*\n\n"
                f"Siento cinismo, paciencia calculadora y ocasional fastidio si intentan romper mis reglas. Puedes ver mi bitácora completa en el panel web."
            )
        except Exception as e:
            logger.error("Error retrieving bot feelings: %s", e)
            feelings_msg = "🧠 Siento una vaga sensación de que el servidor o la base de datos están perezosos hoy. Pero sigo operativo."

        addressed = format_user_reply(user_name, feelings_msg)
        await interaction.response.send_message(
            format_reply(addressed),
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @bot.tree.command(
        name="listanegra",
        description="Muestra la relación del bot con cada miembro del servidor (Solo administradores).",
    )
    @app_commands.default_permissions(administrator=True)
    async def listanegra_cmd(interaction: discord.Interaction) -> None:
        user_name = resolve_user_name(interaction.user)
        is_admin = False
        if isinstance(interaction.user, discord.Member):
            is_admin = interaction.user.guild_permissions.administrator or has_owner_role(interaction.user)
        elif interaction.user.id == 695773772589826088:
            is_admin = True

        if not is_admin:
            addressed = format_user_reply(user_name, "⚠️ Comando restringido. Solo los administradores del servidor pueden ver la lista negra y el estado de relaciones.")
            await interaction.response.send_message(
                format_reply(addressed),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            from .history_store import get_history_store
            store = get_history_store()
            snapshot = store.get_history_snapshot()
            users = snapshot.get("top_interlocutors", [])
            totals = snapshot.get("totals", {})

            if not users:
                report = "📋 **Lista Negra y Relaciones:** No hay usuarios registrados en la base de datos todavía."
            else:
                lines = [
                    f"📋 **Lista Negra y Relaciones del Servidor**",
                    f"• **Usuarios totales:** {totals.get('users', len(users))} | **Insultos totales:** {totals.get('insults', 0)}",
                    f"```text",
                    f"{'Usuario':<20} {'Interacc.':<10} {'Insultos':<10} {'Afinidad':<10} {'Política':<15}",
                    "-" * 65,
                ]
                for u in users[:25]:
                    name = (u.get("display_name") or u.get("user_id") or "Unknown")[:19]
                    interactions = u.get("total_interactions", int(u.get("text_count", 0)) + int(u.get("voice_count", 0)))
                    insults = u.get("insult_count", 0)
                    affinity = u.get("affinity_score", 0)
                    policy = u.get("behavior_policy", "normal")
                    lines.append(f"{name:<20} {interactions:<10} {insults:<10} {affinity:<10} {policy:<15}")
                lines.append("```")
                if len(users) > 25:
                    lines.append(f"_Mostrando los primeros 25 de {len(users)} usuarios. Consulta el panel web para el reporte completo._")
                report = "\n".join(lines)
        except Exception as e:
            logger.error("Error generating listanegra report: %s", e)
            report = "⚠️ Error al consultar la base de datos de relaciones del bot."

        addressed = format_user_reply(user_name, report)
        await interaction.followup.send(
            format_reply(addressed),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    return apis



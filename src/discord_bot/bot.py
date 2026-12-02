from __future__ import annotations

import asyncio
import copy
import logging
import os
import re
import time

import discord
from discord import app_commands
from discord.ext import commands, voice_recv
from discord.http import Route

from .ai import AnswerService, UserCooldown
from .canned_responses import PreRecordedResponseManager
from .content_filter import SEXUAL_REFUSAL_MESSAGE, is_sexual_query
from .dave_voice import DaveVoiceRecvClient
from .history_store import HistoryStore, get_history_store
from .instance_lock import InstanceLock, InstanceLockError
from .insult_logger import log_insult
from .presence_audio import get_or_create_presence_audio
from .query_parser import (
    SHORT_QUERY_REPLY,
    es_consulta_muy_corta,
    extraer_consulta,
    limpiar_prefijos_consulta,
)
from .reactions import MessageReactionService
from .decision_router import DecisionRouter
from .free_tier_commands import register_free_tier_commands
from .gemini_tools import should_enable_google_search
from .image_attachments import collect_message_images
from .semantic_cache import SIMILARITY_THRESHOLD, SemanticCache, lookup_cached_response
from .voice import VoiceOutput
from .voice_input import VoiceConversationSink
from .voice_packet_diag import get_voice_packet_diagnostics
from .voice_state_monitor import log_voice_client_state, start_voice_client_monitor
from .voice_wake_detector import VoiceWakeGate

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logging.getLogger("google_genai.models").setLevel(logging.WARNING)
logger = logging.getLogger("discord_answers_bot")

MAX_REPLY_LENGTH = 1900
DEFAULT_AUTOJOIN_ROLE_NAME = "Owners:purple_heart:"
VOICE_LEAVE_GRACE_SECONDS = 10.0
APP_DESCRIPTION = (
    "V.E.I.D.A: bot sarcástico de charla. /preguntar: consulta a Gemini; /llamar: entra a voz; "
    "/salir: desconecta; /escuchar: responde al micrófono; /callar: pausa la escucha; "
    "/probarvoz: prueba el audio; /ayuda: muestra comandos. Responde mencionándolo o respondiéndole y reacciona con emojis."
)


def _ensure_opus_loaded() -> None:
    if discord.opus.is_loaded():
        return
    try:
        discord.opus.load_opus("libopus.so.0")
    except OSError as error:
        raise RuntimeError(
            "No se pudo cargar libopus; la reproducción de voz no puede funcionar."
        ) from error
    logger.info("Loaded libopus for Discord voice playback.")


def format_reply(text: str) -> str:
    """Keep generated messages below Discord's message-size limit."""
    text = text.strip()
    if len(text) <= MAX_REPLY_LENGTH:
        return text
    return text[: MAX_REPLY_LENGTH - 1].rstrip() + "…"


def resolve_user_name(user: object | None) -> str:
    """Return a clean spoken/display username for addressing a Discord user."""
    if user is None:
        return ""
    for attr in ("display_name", "global_name", "name"):
        raw = getattr(user, attr, None)
        if isinstance(raw, str) and raw.strip():
            cleaned = re.sub(r"[*_`~|<>@#]", "", raw).strip()
            candidate = cleaned or raw.strip()
            if candidate:
                return candidate[:40]
    return ""


def format_user_reply(user_name: str, answer: str) -> str:
    """Ensure every reply addresses the user by their username."""
    text = answer.strip()
    name = user_name.strip()
    if not text:
        return ""
    if not name:
        return text
    lower_text = text.casefold()
    lower_name = name.casefold()
    if (
        lower_text.startswith(f"{lower_name},")
        or lower_text.startswith(f"{lower_name}:")
        or lower_text.startswith(f"{lower_name}.")
        or lower_text.startswith(f"hola {lower_name}")
    ):
        return text
    return f"{name}, {text}"


async def _handle_insult_penalty(
    message: discord.Message,
    question: str,
    answer_service: AnswerService,
    *,
    history_store: HistoryStore | None = None,
) -> str:
    INSULT_KEYWORDS = {
        "tonto", "estupido", "estúpido", "idiota", "imbecil", "imbécil",
        "boludo", "pelotudo", "inutil", "inútil", "basura", "tarado",
        "tarada", "estupida", "estúpida", "malparido", "conchudo", "forro",
        "puto", "puta", "mierda", "estupidos", "idiotas", "imbeciles", "tarados"
    }
    words = re.findall(r'\w+', question.lower())
    if any(w in INSULT_KEYWORDS for w in words):
        log_insult(message.author.id, message.author.name, question)
        if history_store is not None:
            history_store.record_insult(
                user_id=message.author.id,
                display_name=resolve_user_name(message.author) or getattr(message.author, "name", "") or str(message.author.id),
                channel_id=getattr(getattr(message, "channel", None), "id", 0) or 0,
                insult_text=question,
            )
        logger.warning(
            "¡INSULTO DETECTADO! Usuario: %s (ID: %s) dijo: %r",
            message.author,
            message.author.id,
            question,
        )
        await asyncio.sleep(6.0)
        avatar_url = message.author.display_avatar.url if hasattr(message.author, "display_avatar") else ""
        ai_critique = await answer_service.critique_avatar(avatar_url)
        return (
            f"Analizando tu foto de perfil... {ai_critique} "
            "Me sorprende que sepas tipear. Tardé el doble en procesar tu insulto por la fatiga visual. "
        )
    return ""


async def _apply_calibrated_insult_penalty(
    message: discord.Message,
    question: str,
    answer_service: AnswerService,
    *,
    history_store: HistoryStore | None = None,
) -> str:
    """Penaliza insultos indirectos o sarcasmo hostil detectados por DecisionRouter."""
    log_insult(message.author.id, message.author.name, question)
    if history_store is not None:
        history_store.record_insult(
            user_id=message.author.id,
            display_name=resolve_user_name(message.author) or getattr(message.author, "name", "") or str(message.author.id),
            channel_id=getattr(getattr(message, "channel", None), "id", 0) or 0,
            insult_text=question,
        )
    logger.warning(
        "¡INSULTO INDIRECTO DETECTADO (gemini-decision-1)! Usuario: %s (ID: %s) dijo: %r",
        message.author,
        message.author.id,
        question,
    )
    await asyncio.sleep(6.0)
    avatar_url = message.author.display_avatar.url if hasattr(message.author, "display_avatar") else ""
    ai_critique = await answer_service.critique_avatar(avatar_url)
    return (
        f"Analizando tu foto de perfil... {ai_critique} "
        "Detecté tu hostilidad encubierta antes de gastar ciclos en responderte. "
    )


def _normalize_role_name(name: str) -> str:
    name = name.casefold().replace(":purple_heart:", "purpleheart").replace("💜", "purpleheart")
    return re.sub(r"[^a-z0-9]", "", name)


def _has_owner_role(member: discord.Member) -> bool:
    if member.id == 695773772589826088:
        return True
    configured_id = os.getenv("VOICE_AUTOJOIN_ROLE_ID")
    if configured_id:
        try:
            role_id = int(configured_id)
            if any(role.id == role_id for role in member.roles):
                return True
        except ValueError:
            logger.warning("VOICE_AUTOJOIN_ROLE_ID must be a numeric Discord role ID.")

    configured_name = os.getenv(
        "VOICE_AUTOJOIN_ROLE_NAME",
        DEFAULT_AUTOJOIN_ROLE_NAME,
    )
    expected_name = _normalize_role_name(configured_name)
    return any(_normalize_role_name(role.name) == expected_name for role in member.roles)


def _announcement_channel(guild: discord.Guild) -> discord.TextChannel | None:
    configured_id = os.getenv("VOICE_ANNOUNCEMENT_CHANNEL_ID")
    if configured_id:
        try:
            channel = guild.get_channel(int(configured_id))
        except ValueError:
            logger.warning("VOICE_ANNOUNCEMENT_CHANNEL_ID must be numeric.")
            return None
        return channel if isinstance(channel, discord.TextChannel) else None

    exact_match = next(
        (
            channel
            for channel in guild.text_channels
            if channel.name.casefold() == "general"
        ),
        None,
    )
    if exact_match is not None:
        return exact_match
    return next(
        (
            channel
            for channel in guild.text_channels
            if "general" in channel.name.casefold()
        ),
        None,
    )


async def _announce_voice_join(
    guild: discord.Guild,
    owner: discord.Member,
    voice_channel: discord.VoiceChannel | discord.StageChannel,
) -> bool:
    channel = _announcement_channel(guild)
    if channel is None:
        logger.warning("Could not announce a voice join because #general was not found.")
        return False

    owner_name = discord.utils.escape_markdown(owner.display_name)
    message = (
        f"🎙️ El bot entró a la llamada de **{owner_name}** "
        f"en {voice_channel.mention}."
    )
    try:
        await channel.send(
            message,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return True
    except discord.Forbidden:
        logger.warning("The bot cannot send the voice join announcement to #general.")
        return False
    except discord.HTTPException:
        logger.warning("Discord rejected the voice join announcement in #general.")
        return False


def build_bot(
    *,
    voice_leave_grace_seconds: float = VOICE_LEAVE_GRACE_SECONDS,
    answer_service: AnswerService | None = None,
    reaction_service: MessageReactionService | None = None,
    prerecorded_responses: PreRecordedResponseManager | None = None,
    decision_router: DecisionRouter | None = None,
    voice_wake_gate: VoiceWakeGate | None = None,
    semantic_cache: SemanticCache | None = None,
    history_store: HistoryStore | None = None,
) -> commands.Bot:
    _ensure_opus_loaded()
    intents = discord.Intents.default()
    intents.message_content = True
    intents.voice_states = True
    active_history_store = (
        history_store
        or (getattr(answer_service, "_history_store", None) if answer_service is not None else None)
        or get_history_store()
    )
    try:
        active_history_store.ensure_today_diary()
    except Exception as err:
        logger.warning("Could not initialize today's diary on startup: %s", err)
    answer_service = answer_service or AnswerService(history_store=active_history_store)
    reaction_service = reaction_service or MessageReactionService()
    prerecorded_responses = prerecorded_responses or PreRecordedResponseManager()
    decision_router = decision_router or DecisionRouter()
    voice_wake_gate = voice_wake_gate or VoiceWakeGate()
    active_semantic_cache = semantic_cache or getattr(answer_service, "_semantic_cache", None) or SemanticCache()
    extended_cooldown_last_seen: dict[int, float] = {}

    def _should_ignore_from_diary(
        user_id: int,
        user_name: str,
        channel_id: int,
        preview_text: str,
    ) -> tuple[bool, str]:
        try:
            should_ignore, policy, note = active_history_store.evaluate_user_policy(user_id)
        except Exception:
            return False, "normal"
        if should_ignore:
            try:
                active_history_store.record_interaction(
                    user_id=user_id,
                    display_name=user_name or f"User {user_id}",
                    channel_id=channel_id,
                    source="ignored",
                    response_mode="ignored",
                    user_input=preview_text,
                    bot_reply=f"(ignorado por bitácora: {note or policy})",
                )
            except Exception:
                pass
            return True, policy
        if policy == "extended_cooldown":
            now_mono = time.monotonic()
            last_seen = extended_cooldown_last_seen.get(user_id, 0.0)
            if now_mono - last_seen < 20.0:
                return True, "extended_cooldown"
            extended_cooldown_last_seen[user_id] = now_mono
        return False, policy

    async def _lookup_semantic_cache(question: str) -> str | None:
        if not active_semantic_cache.is_enabled():
            return None
        try:
            threshold = getattr(active_semantic_cache, "similarity_threshold", SIMILARITY_THRESHOLD)
            return await lookup_cached_response(
                question,
                cache=active_semantic_cache,
                threshold=threshold,
            )
        except Exception as error:
            logger.debug("Semantic cache pre-generation lookup failed: %s", error)
            return None
    guild_commands_synced: set[int] = set()
    command_templates: list[app_commands.Command] = []
    voice_sinks: dict[int, VoiceConversationSink] = {}
    listening_channels: dict[int, object] = {}
    pending_voice_disconnects: dict[int, asyncio.Task[None]] = {}
    voice_state_monitors: dict[int, asyncio.Task[None]] = {}
    reaction_tasks: set[asyncio.Task[None]] = set()

    class SarcasticBot(commands.Bot):
        async def setup_hook(self) -> None:
            command_templates.extend(
                copy.copy(command) for command in self.tree.get_commands()
            )
            self.tree.clear_commands(guild=None)
            await self.tree.sync()
            logger.info("Removed global command copies; commands are server-only.")
            try:
                await self.http.request(
                    Route("PATCH", "/applications/@me"),
                    json={"description": APP_DESCRIPTION},
                )
                logger.info("Updated the application description with the command list.")
            except discord.HTTPException as error:
                logger.warning(
                    "Could not update the application description (HTTP %s).",
                    error.status,
                )

        async def close(self) -> None:
            pending_tasks = list(pending_voice_disconnects.values())
            pending_voice_disconnects.clear()
            monitor_tasks = list(voice_state_monitors.values())
            voice_state_monitors.clear()
            active_reaction_tasks = list(reaction_tasks)
            reaction_tasks.clear()
            for task in [*pending_tasks, *monitor_tasks, *active_reaction_tasks]:
                task.cancel()
            all_tasks = [*pending_tasks, *monitor_tasks, *active_reaction_tasks]
            if all_tasks:
                await asyncio.gather(*all_tasks, return_exceptions=True)
            await voice_output.close()
            await reaction_service.close()
            await answer_service.close()
            await super().close()

    bot = SarcasticBot(command_prefix="!", intents=intents)
    voice_output = VoiceOutput(bot, answer_service)
    guild_voice_locks: dict[int, asyncio.Lock] = {}

    async def sync_guild_commands(guild: discord.Guild) -> None:
        if guild.id in guild_commands_synced:
            return
        try:
            for command in command_templates:
                bot.tree.add_command(copy.copy(command), guild=guild)
            commands_synced = await bot.tree.sync(guild=guild)
        except discord.HTTPException as error:
            logger.warning(
                "Could not sync commands to a server (HTTP %s).",
                error.status,
            )
            return
        guild_commands_synced.add(guild.id)
        logger.info(
            "Synchronized %s command(s) to a server for immediate visibility.",
            len(commands_synced),
        )

    async def announce_listening(
        guild: discord.Guild,
        owner: discord.Member,
        active: bool,
        voice_channel: discord.VoiceChannel | discord.StageChannel | None,
        fallback_channel: object | None = None,
    ) -> None:
        channel = _announcement_channel(guild)
        if channel is None and callable(getattr(fallback_channel, "send", None)):
            channel = fallback_channel  # type: ignore[assignment]
        if channel is None:
            return
        owner_name = discord.utils.escape_markdown(owner.display_name)
        if active:
            location = f" en {voice_channel.mention}" if voice_channel else ""
            text = (
                f"🎙️ **{owner_name}** activó `/escuchar`{location}. "
                "El audio se procesa con Gemini y no se guarda en el bot. "
                "Usa `/callar` para detener la escucha."
            )
        else:
            text = f"🔇 **{owner_name}** detuvo la escucha del bot."
        try:
            await channel.send(
                text,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            logger.warning("Could not announce the voice listening state in #general.")

    async def join_voice_channel(
        guild: discord.Guild,
        channel: discord.VoiceChannel | discord.StageChannel,
    ) -> tuple[voice_recv.VoiceRecvClient, bool]:
        lock = guild_voice_locks.setdefault(guild.id, asyncio.Lock())
        async with lock:
            voice_client = guild.voice_client
            if (
                isinstance(voice_client, voice_recv.VoiceRecvClient)
                and voice_client.is_connected()
            ):
                if voice_client.channel is not None and voice_client.channel.id == channel.id:
                    return voice_client, False
                await voice_client.move_to(channel)
                return voice_client, True

            if voice_client is not None:
                voice_sinks.pop(guild.id, None)
                await voice_client.disconnect(force=True)
            connected = await channel.connect(
                timeout=30.0,
                reconnect=True,
                self_deaf=False,
                cls=DaveVoiceRecvClient,
            )
            log_voice_client_state(connected, event="join_voice_channel:connected")
            previous_monitor = voice_state_monitors.pop(guild.id, None)
            if previous_monitor is not None:
                previous_monitor.cancel()
            monitor_task = start_voice_client_monitor(connected)
            if monitor_task is not None:
                voice_state_monitors[guild.id] = monitor_task
            return connected, True

    async def speak_if_connected(
        guild_id: int | None,
        text: str,
        *,
        fallback_channel: object | None = None,
    ) -> bool:
        if guild_id is not None:
            return await voice_output.enqueue(
                guild_id,
                text,
                fallback_channel=fallback_channel,
            )
        return False

    async def play_presence_announcement(
        guild_id: int | None,
        *,
        fallback_channel: object | None = None,
    ) -> bool:
        if guild_id is None:
            return False
        text, audio_bytes = get_or_create_presence_audio()
        return await voice_output.enqueue(
            guild_id,
            text,
            fallback_channel=fallback_channel,
            audio_bytes=audio_bytes,
        )

    async def _maybe_react_to_message(message: discord.Message) -> None:
        add_reaction = getattr(message, "add_reaction", None)
        if not callable(add_reaction):
            return
        channel_id = getattr(getattr(message, "channel", None), "id", None) or 0
        try:
            emoji = await reaction_service.choose_reaction(
                channel_id,
                getattr(message, "content", "") or "",
            )
            if emoji:
                await add_reaction(emoji)
                try:
                    active_history_store.record_reaction(
                        user_id=message.author.id,
                        display_name=resolve_user_name(message.author) or message.author.name,
                        channel_id=channel_id,
                    )
                except Exception:
                    pass
        except asyncio.CancelledError:
            return
        except (discord.Forbidden, discord.HTTPException):
            logger.debug("Could not add reaction to message in channel %s.", channel_id)
        except Exception as error:
            logger.debug(
                "Unexpected reaction error (%s): %s",
                type(error).__name__,
                error,
            )

    async def handle_voice_utterance(guild_id: int, user_id: int, audio_wav: bytes) -> None:
        diag = get_voice_packet_diagnostics()
        guild = bot.get_guild(guild_id)
        speaker = guild.get_member(user_id) if guild is not None else None
        if speaker is None:
            speaker = bot.get_user(user_id)
        user_name = resolve_user_name(speaker)
        ignored_by_diary, ignore_policy = _should_ignore_from_diary(
            user_id, user_name, guild_id, "[audio de voz]"
        )
        if ignored_by_diary:
            diag.record_utterance_stage(guild_id, user_id, f"diary_policy_{ignore_policy}")
            logger.info("Skipped voice utterance from user %s due to diary policy (%s).", user_id, ignore_policy)
            return
        fallback_channel = listening_channels.get(guild_id)
        if fallback_channel is None and guild is not None:
            fallback_channel = _announcement_channel(guild)
        if voice_wake_gate.is_enabled() and hasattr(answer_service, "get_transcribe_fn"):
            try:
                should_reply, wake_transcript, clean_voice_q = await voice_wake_gate.gate_utterance(
                    answer_service.get_transcribe_fn(),
                    audio_wav,
                )
            except Exception as wake_err:
                diag.record_utterance_stage(
                    guild_id,
                    user_id,
                    "wake_gate_fallback",
                    detail=type(wake_err).__name__,
                )
            else:
                if not should_reply:
                    diag.record_utterance_stage(guild_id, user_id, "wake_gate_skipped")
                    return
                transcript_lower = wake_transcript.casefold()
                if "reiniciar" in transcript_lower or "reboot" in transcript_lower or "reset" in transcript_lower:
                    if user_id == 695773772589826088 or (speaker is not None and isinstance(speaker, discord.Member) and _has_owner_role(speaker)):
                        logger.warning("Voice restart command triggered by user %s. Rebooting process...", user_id)
                        if fallback_channel is not None and callable(getattr(fallback_channel, "send", None)):
                            try:
                                await fallback_channel.send(
                                    "⚙️ Comando de voz recibido. Reiniciando V.E.I.D.A. al completo...",
                                    allowed_mentions=discord.AllowedMentions.none(),
                                )
                            except Exception:
                                pass
                        await asyncio.sleep(1.0)
                        os._exit(0)
                if is_sexual_query(wake_transcript):
                    addressed_answer = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
                    await speak_if_connected(
                        guild_id,
                        addressed_answer,
                        fallback_channel=fallback_channel,
                    )
                    return
                try:
                    answer = await answer_service.answer(
                        user_id=user_id,
                        channel_id=guild_id,
                        question=clean_voice_q or wake_transcript,
                        user_name=user_name,
                    )
                except UserCooldown:
                    diag.record_utterance_stage(guild_id, user_id, "user_cooldown_ignored")
                    logger.info("Ignored a voice question during the per-user cooldown.")
                    return
                addressed_answer = format_user_reply(user_name, answer)
                await speak_if_connected(
                    guild_id,
                    addressed_answer,
                    fallback_channel=fallback_channel,
                )
                return
        answer_ok = True
        try:
            if hasattr(answer_service, "answer_audio_result"):
                answer, answer_ok = await answer_service.answer_audio_result(
                    user_id=user_id,
                    channel_id=guild_id,
                    audio_wav=audio_wav,
                    user_name=user_name,
                )
            else:
                answer = await answer_service.answer_audio(
                    user_id=user_id,
                    channel_id=guild_id,
                    audio_wav=audio_wav,
                    user_name=user_name,
                )
        except UserCooldown:
            diag.record_utterance_stage(guild_id, user_id, "user_cooldown_ignored")
            logger.info("Ignored a voice question during the per-user cooldown.")
            return
        if not answer:
            diag.record_utterance_stage(guild_id, user_id, "ai_returned_empty")
            logger.info("Voice utterance produced no answer to speak (user=%s).", user_id)
            return
        addressed_answer = format_user_reply(user_name, answer)
        fallback_channel = listening_channels.get(guild_id)
        if fallback_channel is None and guild is not None:
            fallback_channel = _announcement_channel(guild)
        if not answer_ok:
            diag.record_utterance_stage(
                guild_id,
                user_id,
                "ai_error_text_fallback",
                detail=f"answer_chars={len(addressed_answer)}",
                level=logging.WARNING,
            )
            if fallback_channel is not None and callable(getattr(fallback_channel, "send", None)):
                try:
                    await fallback_channel.send(
                        format_reply(addressed_answer),
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                except Exception as error:
                    logger.warning("Could not send voice AI error fallback: %s", error)
            return
        queued = await speak_if_connected(
            guild_id,
            addressed_answer,
            fallback_channel=fallback_channel,
        )
        if queued:
            diag.record_utterance_stage(
                guild_id,
                user_id,
                "queued_for_tts",
                detail=f"answer_chars={len(addressed_answer)}",
            )
        else:
            diag.record_utterance_stage(
                guild_id,
                user_id,
                "tts_queue_rejected",
                detail=f"answer_chars={len(addressed_answer)}",
                level=logging.WARNING,
            )
            logger.warning(
                "Voice answer was not queued for playback in guild %s.",
                guild_id,
            )

    async def _send_alpha_announcement(guild: discord.Guild) -> None:
        channel = _announcement_channel(guild)
        if channel is None or not callable(getattr(channel, "send", None)):
            return
        announcement_text = (
            "🤖 **¡Atención humanos! V.E.I.D.A. ha inicializado su versión Alfa 1.0.** 🚀\n\n"
            "Mis circuitos de procesamiento neuronal y enrutamiento con Gemini están operativos. "
            "Pueden usar `/preguntar`, invocarme mencionándome, charlar conmigo en llamadas con `/llamar` y `/escuchar`, "
            "o probar las nuevas herramientas gratuitas como `/dibujar`, `/musica`, `/animar`, `/mundo`, `/resolver` e `/investigar`. "
            "Cualquier fallo en mis respuestas será debidamente catalogado como falta de comprensión de su parte. Disfruten."
        )
        try:
            await channel.send(
                announcement_text,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            logger.info("Announced Alpha 1.0 release in guild %s (%s).", guild.name, guild.id)
        except Exception as error:
            logger.warning("Could not send Alpha 1.0 announcement in guild %s: %s", guild.id, error)

    @bot.event
    async def on_ready() -> None:
        for guild in bot.guilds:
            await sync_guild_commands(guild)
            asyncio.create_task(_send_alpha_announcement(guild))
        preload_fn = getattr(answer_service, "preload_semantic_faqs", None)
        if callable(preload_fn):
            task = asyncio.create_task(preload_fn())
            reaction_tasks.add(task)
            task.add_done_callback(reaction_tasks.discard)
        if bot.user is not None:
            logger.info("Connected as %s (ID: %s).", bot.user.name, bot.user.id)

    @bot.event
    async def on_guild_join(guild: discord.Guild) -> None:
        await sync_guild_commands(guild)
        asyncio.create_task(_send_alpha_announcement(guild))

    @bot.tree.command(
        name="preguntar",
        description="Hazle una pregunta a la supercomputadora.",
    )
    @app_commands.describe(pregunta="Tu pregunta (máximo 1500 caracteres)")
    async def preguntar(interaction: discord.Interaction, pregunta: str) -> None:
        user_name = resolve_user_name(interaction.user)
        channel_id = interaction.channel_id or interaction.user.id
        ignored_by_diary, _ = _should_ignore_from_diary(
            interaction.user.id, user_name, channel_id, pregunta
        )
        if ignored_by_diary:
            await interaction.response.send_message(
                "Estás en pausa temporal en mi bitácora por spam o hostilidad reciente. Inténtalo más tarde.",
                ephemeral=True,
            )
            return
        if is_sexual_query(pregunta):
            addressed_answer = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            active_history_store.record_interaction(
                user_id=interaction.user.id,
                display_name=user_name or interaction.user.name,
                channel_id=channel_id,
                source="command",
                response_mode="short",
                user_input=pregunta,
                bot_reply=SEXUAL_REFUSAL_MESSAGE,
            )
            await interaction.response.send_message(
                format_reply(addressed_answer),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await speak_if_connected(interaction.guild_id, addressed_answer)
            return

        prerecorded = prerecorded_responses.match(pregunta)
        if prerecorded is not None:
            addressed_answer = format_user_reply(user_name, prerecorded)
            active_history_store.record_interaction(
                user_id=interaction.user.id,
                display_name=user_name or interaction.user.name,
                channel_id=channel_id,
                source="canned",
                response_mode="canned",
                user_input=pregunta,
                bot_reply=prerecorded,
            )
            await interaction.response.send_message(
                format_reply(addressed_answer),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await speak_if_connected(interaction.guild_id, addressed_answer)
            return

        await interaction.response.defer(thinking=True)
        decision = await decision_router.evaluate(pregunta)
        if decision.is_sexual:
            addressed_answer = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            await interaction.followup.send(
                format_reply(addressed_answer),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await speak_if_connected(interaction.guild_id, addressed_answer)
            return
        if decision.category == "charla_trivial" and not decision.should_answer:
            trivial_msg = "Interesante aporte trivial. Avísame cuando tengas una consulta digna de mis circuitos."
            addressed_answer = format_user_reply(user_name, trivial_msg)
            active_history_store.record_interaction(
                user_id=interaction.user.id,
                display_name=user_name or interaction.user.name,
                channel_id=channel_id,
                source="command",
                response_mode="short",
                user_input=pregunta,
                bot_reply=trivial_msg,
            )
            await interaction.followup.send(
                format_reply(addressed_answer),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await speak_if_connected(interaction.guild_id, addressed_answer)
            return

        cached_answer = await _lookup_semantic_cache(pregunta)
        if cached_answer is not None:
            addressed_answer = format_user_reply(user_name, cached_answer)
            active_history_store.record_interaction(
                user_id=interaction.user.id,
                display_name=user_name or interaction.user.name,
                channel_id=channel_id,
                source="cached",
                response_mode="cached",
                user_input=pregunta,
                bot_reply=cached_answer,
            )
            await interaction.followup.send(
                format_reply(addressed_answer),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            await speak_if_connected(interaction.guild_id, addressed_answer)
            return
        try:
            answer = await answer_service.answer(
                user_id=interaction.user.id,
                channel_id=channel_id,
                question=pregunta,
                user_name=user_name,
            )
        except UserCooldown:
            answer = "Un segundo. Incluso una supercomputadora merece procesar una sola pregunta a la vez."
        addressed_answer = format_user_reply(user_name, answer)
        await interaction.followup.send(
            format_reply(addressed_answer),
            allowed_mentions=discord.AllowedMentions.none(),
        )
        await speak_if_connected(interaction.guild_id, addressed_answer)

    @bot.tree.command(
        name="reiniciar",
        description="Reinicia el bot por completo (Owners).",
    )
    async def reiniciar(interaction: discord.Interaction) -> None:
        member = interaction.user
        if interaction.guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "Este comando solo funciona dentro de un servidor.",
                ephemeral=True,
            )
            return
        if not _has_owner_role(member):
            await interaction.response.send_message(
                "Solo los administradores pueden reiniciar el bot.",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "⚙️ Reiniciando V.E.I.D.A. al completo...",
            ephemeral=True,
        )
        logger.warning("Manual restart triggered via /reiniciar by %s (%s).", member, member.id)
        await asyncio.sleep(1.0)
        os._exit(0)

    @bot.tree.command(
        name="llamar",
        description="Llama al bot al canal de voz en el que estás.",
    )
    async def llamar(interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "Este comando solo funciona dentro de un servidor.",
                ephemeral=True,
            )
            return
        if not _has_owner_role(member):
            await interaction.response.send_message(
                "Solo el rol Owners puede llamar al bot.",
                ephemeral=True,
            )
            return
        if member.voice is None or member.voice.channel is None:
            await interaction.response.send_message(
                "Entra primero a un canal de voz; todavía no aprendí teletransporte.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            _, entered = await join_voice_channel(guild, member.voice.channel)
        except (discord.Forbidden, discord.ClientException, asyncio.TimeoutError):
            await interaction.followup.send(
                "No pude entrar. Revisa que tenga permiso para conectarse y hablar en ese canal.",
                ephemeral=True,
            )
            return

        if entered:
            announced = await _announce_voice_join(guild, member, member.voice.channel)
            message = f"Me conecté a {member.voice.channel.mention}."
            if not announced:
                message += " No pude publicar el aviso en #general; revisa mis permisos."
            await play_presence_announcement(
                guild.id,
                fallback_channel=interaction.channel or _announcement_channel(guild),
            )
        else:
            message = "Ya estoy en ese canal de voz."
        await interaction.followup.send(message, ephemeral=True)

    @bot.tree.command(
        name="salir",
        description="Desconecta al bot del canal de voz.",
    )
    async def salir(interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "Este comando solo funciona dentro de un servidor.",
                ephemeral=True,
            )
            return
        if not _has_owner_role(member):
            await interaction.response.send_message(
                "Solo el rol Owners puede desconectar al bot.",
                ephemeral=True,
            )
            return
        if guild.voice_client is None:
            await interaction.response.send_message(
                "No estoy conectado a ningún canal de voz.",
                ephemeral=True,
            )
            return
        if (
            isinstance(guild.voice_client, voice_recv.VoiceRecvClient)
            and guild.voice_client.is_listening()
        ):
            guild.voice_client.stop_listening()
        voice_sinks.pop(guild.id, None)
        listening_channels.pop(guild.id, None)
        pending = pending_voice_disconnects.pop(guild.id, None)
        if pending is not None:
            pending.cancel()
        monitor_task = voice_state_monitors.pop(guild.id, None)
        if monitor_task is not None:
            monitor_task.cancel()
        await guild.voice_client.disconnect(force=True)
        await interaction.response.send_message(
            "Salí de la llamada. Qué silencio tan sospechoso.",
            ephemeral=True,
        )

    @bot.tree.command(
        name="escuchar",
        description="Activa respuestas habladas a lo que se dice en la llamada.",
    )
    async def escuchar(interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "Este comando solo funciona dentro de un servidor.",
                ephemeral=True,
            )
            return
        if not _has_owner_role(member):
            await interaction.response.send_message(
                "Solo el rol Owners puede activar la escucha.",
                ephemeral=True,
            )
            return
        if member.voice is None or member.voice.channel is None:
            await interaction.response.send_message(
                "Entra primero a un canal de voz para activar la conversación.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            voice_client, entered = await join_voice_channel(
                guild,
                member.voice.channel,
            )
            if entered:
                await _announce_voice_join(guild, member, member.voice.channel)
            if voice_client.is_listening():
                await interaction.followup.send(
                    "Ya estoy escuchando. Naturalmente, la parte asombrosa era obvia.",
                    ephemeral=True,
                )
                return

            wait_ready = getattr(voice_client, "wait_until_dave_ready", None)
            if callable(wait_ready):
                await wait_ready(timeout=2.5)

            sink = VoiceConversationSink(
                bot,
                guild.id,
                lambda user_id, audio: handle_voice_utterance(
                    guild.id,
                    user_id,
                    audio,
                ),
            )
            voice_client.listen(sink)
            voice_sinks[guild.id] = sink
            listening_channels[guild.id] = interaction.channel or _announcement_channel(guild)
        except (discord.Forbidden, discord.ClientException, asyncio.TimeoutError):
            await interaction.followup.send(
                "No pude activar la escucha. Revisa permisos de voz del bot.",
                ephemeral=True,
            )
            return

        await announce_listening(
            guild,
            member,
            True,
            member.voice.channel,
            interaction.channel,
        )
        greeting_queued = False
        if answer_service.has_tts_quota():
            greeting_queued = await speak_if_connected(
                guild.id,
                "Hola. Ya te escucho.",
                fallback_channel=listening_channels[guild.id],
            )
        followup_message = (
            "Escucha activada. Habla con naturalidad; responderé en voz. "
            "Usa `/callar` para detener la escucha."
        )
        if not answer_service.has_tts_quota():
            followup_message += " Aviso: se agotó la cuota diaria de voz TTS por hoy."
        elif not greeting_queued:
            followup_message += " No pude encolar el saludo de voz inicial."
        await interaction.followup.send(
            followup_message,
            ephemeral=True,
        )

    @bot.tree.command(
        name="callar",
        description="Detiene el procesamiento de audio de la llamada.",
    )
    async def callar(interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "Este comando solo funciona dentro de un servidor.",
                ephemeral=True,
            )
            return
        if not _has_owner_role(member):
            await interaction.response.send_message(
                "Solo el rol Owners puede detener la escucha.",
                ephemeral=True,
            )
            return

        voice_client = guild.voice_client
        was_listening = (
            isinstance(voice_client, voice_recv.VoiceRecvClient)
            and voice_client.is_listening()
        )
        if was_listening:
            voice_client.stop_listening()
        voice_sinks.pop(guild.id, None)
        listening_channels.pop(guild.id, None)
        if was_listening:
            await announce_listening(
                guild,
                member,
                False,
                None,
                interaction.channel,
            )
        await interaction.response.send_message(
            "Escucha detenida. No procesaré más audio de la llamada.",
            ephemeral=True,
        )

    @bot.tree.command(
        name="probarvoz",
        description="Envía una frase corta para probar la salida de audio.",
    )
    async def probarvoz(interaction: discord.Interaction) -> None:
        guild = interaction.guild
        member = interaction.user
        if guild is None or not isinstance(member, discord.Member):
            await interaction.response.send_message(
                "Este comando solo funciona dentro de un servidor.",
                ephemeral=True,
            )
            return
        if not _has_owner_role(member):
            await interaction.response.send_message(
                "Solo el rol Owners puede probar la voz del bot.",
                ephemeral=True,
            )
            return
        if (guild.voice_client is None or not guild.voice_client.is_connected()) and (
            member.voice is None or member.voice.channel is None
        ):
            await interaction.response.send_message(
                "Entra a un canal de voz primero.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            if guild.voice_client is None or not guild.voice_client.is_connected():
                if member.voice is None or member.voice.channel is None:
                    await interaction.followup.send(
                        "Entra a un canal de voz primero.",
                        ephemeral=True,
                    )
                    return
                await join_voice_channel(guild, member.voice.channel)
            voice_client = guild.voice_client
            if voice_client is None or not voice_client.is_connected():
                await interaction.followup.send(
                    "No estoy conectado a una llamada.",
                    ephemeral=True,
                )
                return

            bot_member = guild.me
            if bot_member is not None and voice_client.channel is not None:
                if not voice_client.channel.permissions_for(bot_member).speak:
                    await interaction.followup.send(
                        "No tengo permiso para Hablar en este canal de voz.",
                        ephemeral=True,
                    )
                    return
                voice_state = bot_member.voice
                if voice_state is not None and (
                    voice_state.mute
                    or voice_state.self_mute
                    or voice_state.suppress
                ):
                    await interaction.followup.send(
                        "Discord me tiene silenciado o suprimido; quítame el mute para probar.",
                        ephemeral=True,
                    )
                    return
        except (discord.Forbidden, discord.ClientException, asyncio.TimeoutError):
            await interaction.followup.send(
                "No pude entrar a voz para hacer la prueba. Revisa mis permisos.",
                ephemeral=True,
            )
            return

        if not answer_service.has_tts_quota():
            await interaction.followup.send(
                "Se agotó la cuota diaria de voz TTS por hoy. No puedo reproducir la prueba de audio.",
                ephemeral=True,
            )
            return

        queued = await speak_if_connected(
            guild.id,
            "Prueba de audio. Si puedes escucharme, la salida de voz funciona.",
            fallback_channel=interaction.channel or _announcement_channel(guild),
        )
        await interaction.followup.send(
            (
                "Envié una frase de prueba al canal de voz."
                if queued
                else "No pude poner la prueba en la cola de audio; revisa que siga conectado."
            ),
            ephemeral=True,
        )

    @bot.tree.command(
        name="ayuda",
        description="Muestra los comandos y sus funciones.",
    )
    async def ayuda(interaction: discord.Interaction) -> None:
        commands_text = (
            "**Comandos principales**\n"
            "`/preguntar`: pregunta a Gemini en texto; si estoy en voz, también hablaré.\n"
            "`/llamar`, `/salir`: conectar y desconectar de voz (Owners).\n"
            "`/escuchar`, `/callar`: activar o pausar escucha de micrófono (Owners).\n"
            "`/probarvoz`: envía una frase corta para revisar salida de audio (Owners).\n\n"
            "**Comandos Gemini API (Capa Gratuita)**\n"
            "`/live`: habla en tiempo real con Gemini Flash Live (`gemini-3.8-live`).\n"
            "`/traducirvoz`: traduce texto o audio a otro idioma con voz (`gemini-3.5-live-translate-preview`).\n"
            "`/buscar`: búsqueda web actualizada (`google_search`).\n"
            "`/analizarurl`: lee y resume una página web (`url_context`).\n"
            "`/mapa`: busca lugares y enlaces de Google Maps (`google_maps`).\n"
            "`/pensar`: razonamiento profundo con `gemini-4-hydrogen`.\n"
            "`/transcribir`: transcribe un audio o nota de voz (`gemini-3.1-flash-lite`).\n"
            "`/analizarimagen`: analiza una imagen adjunta con visión multimodal.\n"
            "`/dueto`: mini-diálogo hablado a 2 voces (`gemini-3.8-flash-tts`).\n"
            "`/dibujar`: gráficos PNG gratis con `code_execution` (alternativa a Nano Banana).\n"
            "`/musica`: compone letra, acordes y audio WAV (alternativa gratis a Lyria).\n"
            "`/animar`: storyboard en 4 escenas + GIF animado (alternativa gratis a Veo).\n"
            "`/mundo`: aventura interactiva por turnos (alternativa gratis a Genie 4).\n"
            "`/resolver`: `gemini-4-hydrogen` + `code_execution` (alternativa gratis a Pro/Carbon).\n"
            "`/investigar`: reporte con Google Search + URL Context (alternativa gratis a Deep Research).\n"
            "`/recordar`: guarda una FAQ semántica (`gemini-embedding-2`, Owners).\n"
            "`/ayuda`: muestra esta lista.\n\n"
            "Solo respondo cuando me mencionan o responden a mis mensajes (sin auto-respuesta en `#general`), "
            "reacciono con emojis usando otra API de Google y siempre digo tu usuario al contestarte."
        )
        await interaction.response.send_message(
            commands_text,
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _disconnect_if_no_owners(guild: discord.Guild, channel_id: int) -> None:
        current_task = asyncio.current_task()
        try:
            await asyncio.sleep(voice_leave_grace_seconds)
            voice_client = guild.voice_client
            if voice_client is None or not voice_client.is_connected():
                return
            current_channel = voice_client.channel
            if current_channel is None or current_channel.id != channel_id:
                return

            has_human_owner = any(
                (not m.bot) and _has_owner_role(m)
                for m in current_channel.members
            )
            if has_human_owner:
                return

            if (
                isinstance(voice_client, voice_recv.VoiceRecvClient)
                and voice_client.is_listening()
            ):
                voice_client.stop_listening()
            voice_sinks.pop(guild.id, None)
            listening_channels.pop(guild.id, None)
            monitor_task = voice_state_monitors.pop(guild.id, None)
            if monitor_task is not None:
                monitor_task.cancel()
            await voice_client.disconnect(force=True)
            logger.info(
                "Disconnected from voice channel %s in guild %s because no Owners remain.",
                current_channel.id,
                guild.id,
            )
        except asyncio.CancelledError:
            return
        finally:
            if pending_voice_disconnects.get(guild.id) is current_task:
                pending_voice_disconnects.pop(guild.id, None)

    @bot.event
    async def on_voice_state_update(
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot or (bot.user is not None and member.id == bot.user.id):
            return
        if before.channel == after.channel:
            return
        if not _has_owner_role(member):
            return

        if after.channel is not None:
            pending = pending_voice_disconnects.pop(member.guild.id, None)
            if pending is not None:
                pending.cancel()
            try:
                _, entered = await join_voice_channel(member.guild, after.channel)
                if entered:
                    await _announce_voice_join(member.guild, member, after.channel)
                    await play_presence_announcement(
                        member.guild.id,
                        fallback_channel=_announcement_channel(member.guild),
                    )
            except (discord.Forbidden, discord.ClientException, asyncio.TimeoutError):
                logger.warning("Could not auto-join the voice channel for an Owners member.")

        if before.channel is not None:
            voice_client = member.guild.voice_client
            if (
                voice_client is not None
                and voice_client.is_connected()
                and voice_client.channel is not None
                and voice_client.channel.id == before.channel.id
            ):
                previous = pending_voice_disconnects.pop(member.guild.id, None)
                if previous is not None:
                    previous.cancel()
                pending_voice_disconnects[member.guild.id] = asyncio.create_task(
                    _disconnect_if_no_owners(member.guild, before.channel.id)
                )

    def _voice_priority_pauses_reactions() -> bool:
        if os.getenv("VOICE_PRIORITY_PAUSE_REACTIONS", "1").strip().casefold() in {
            "0",
            "false",
            "no",
            "off",
        }:
            return False
        if not reaction_service.shares_api_key_with(os.getenv("GEMINI_API_KEY")):
            return False
        if voice_sinks:
            return True
        return any(
            getattr(guild, "voice_client", None) is not None
            and getattr(guild.voice_client, "is_connected", lambda: False)()
            for guild in getattr(bot, "guilds", ())
        )

    @bot.event
    async def on_message(message: discord.Message) -> None:
        if message.author.bot or bot.user is None:
            return

        if (
            reaction_service.is_configured()
            and callable(getattr(message, "add_reaction", None))
            and not _voice_priority_pauses_reactions()
        ):
            task = asyncio.create_task(_maybe_react_to_message(message))
            reaction_tasks.add(task)
            task.add_done_callback(reaction_tasks.discard)

        is_mentioned = bot.user in message.mentions
        replied_to_bot = False
        if message.reference is not None:
            resolved = message.reference.resolved
            if isinstance(resolved, discord.Message):
                replied_to_bot = resolved.author.id == bot.user.id
            elif resolved is None and message.reference.message_id is not None:
                try:
                    referenced = await message.channel.fetch_message(
                        message.reference.message_id
                    )
                    replied_to_bot = referenced.author.id == bot.user.id
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    replied_to_bot = False

        if not is_mentioned and not replied_to_bot:
            return

        ignore_users_raw = os.getenv("IGNORE_USERS", "")
        ignore_channels_raw = os.getenv("IGNORE_CHANNELS", "")
        ignored_users = {u.strip().casefold() for u in ignore_users_raw.split(",") if u.strip()}
        ignored_channels = {c.strip().casefold() for c in ignore_channels_raw.split(",") if c.strip()}

        author_id_str = str(message.author.id)
        author_name = message.author.name.casefold()
        channel_id_str = str(message.channel.id)
        channel_name = getattr(message.channel, "name", "").casefold()

        if author_id_str in ignored_users or author_name in ignored_users:
            return
        if channel_id_str in ignored_channels or channel_name in ignored_channels:
            return

        user_name = resolve_user_name(message.author)
        raw_without_mention = re.sub(rf"<@!?{bot.user.id}>", "", message.content).strip()
        use_search = should_enable_google_search(raw_without_mention)
        if is_mentioned:
            question = extraer_consulta(message.content, bot.user.id)
            if question is None:
                if raw_without_mention:
                    return
                question = ""
        elif replied_to_bot:
            question = limpiar_prefijos_consulta(raw_without_mention)
        else:
            return

        raw_attachments = getattr(message, "attachments", None)
        image_parts = await collect_message_images(raw_attachments) if raw_attachments else []
        if not question and image_parts:
            question = "Analiza esta imagen adjunta con tu estilo V.E.I.D.A."

        if not question:
            empty_reply = format_user_reply(
                user_name,
                "Me invocaste sin una pregunta. Qué despliegue de eficiencia humana.",
            )
            await message.reply(
                format_reply(empty_reply),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        ignored_by_diary, ignore_policy = _should_ignore_from_diary(
            message.author.id, user_name, message.channel.id, question
        )
        if ignored_by_diary:
            logger.info("Message from user %s ignored by diary policy (%s).", message.author.id, ignore_policy)
            return

        decision = await decision_router.evaluate(question)
        if is_sexual_query(question) or decision.is_sexual:
            addressed_answer = format_user_reply(user_name, SEXUAL_REFUSAL_MESSAGE)
            active_history_store.record_interaction(
                user_id=message.author.id,
                display_name=user_name or message.author.name,
                channel_id=message.channel.id,
                source="text",
                response_mode="short",
                user_input=question,
                bot_reply=SEXUAL_REFUSAL_MESSAGE,
            )
            await message.reply(
                format_reply(addressed_answer),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if message.guild is not None:
                await speak_if_connected(
                    message.guild.id,
                    addressed_answer,
                    fallback_channel=message.channel,
                )
            return

        insult_roast = await _handle_insult_penalty(
            message, question, answer_service, history_store=active_history_store
        )
        if not insult_roast and decision.is_insult:
            insult_roast = await _apply_calibrated_insult_penalty(
                message, question, answer_service, history_store=active_history_store
            )

        prerecorded = None if image_parts else prerecorded_responses.match(question)
        if prerecorded is not None:
            final_prerecorded = (insult_roast + prerecorded) if insult_roast else prerecorded
            addressed_answer = format_user_reply(user_name, final_prerecorded)
            active_history_store.record_interaction(
                user_id=message.author.id,
                display_name=user_name or message.author.name,
                channel_id=message.channel.id,
                source="canned",
                response_mode="insult_penalty" if insult_roast else "canned",
                user_input=question,
                bot_reply=final_prerecorded,
            )
            await message.reply(
                format_reply(addressed_answer),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if message.guild is not None:
                await speak_if_connected(
                    message.guild.id,
                    addressed_answer,
                    fallback_channel=message.channel,
                )
            return

        if (
            decision.category == "charla_trivial"
            and not decision.should_answer
            and not image_parts
            and not insult_roast
        ):
            trivial_body = "Interesante aporte trivial. Avísame cuando tengas una consulta digna de mis circuitos."
            trivial_reply = format_user_reply(user_name, trivial_body)
            active_history_store.record_interaction(
                user_id=message.author.id,
                display_name=user_name or message.author.name,
                channel_id=message.channel.id,
                source="text",
                response_mode="short",
                user_input=question,
                bot_reply=trivial_body,
            )
            await message.reply(
                format_reply(trivial_reply),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if message.guild is not None:
                await speak_if_connected(
                    message.guild.id,
                    trivial_reply,
                    fallback_channel=message.channel,
                )
            return

        if not image_parts and es_consulta_muy_corta(question):
            short_body = (insult_roast + SHORT_QUERY_REPLY) if insult_roast else SHORT_QUERY_REPLY
            addressed_answer = format_user_reply(user_name, short_body)
            active_history_store.record_interaction(
                user_id=message.author.id,
                display_name=user_name or message.author.name,
                channel_id=message.channel.id,
                source="text",
                response_mode="insult_penalty" if insult_roast else "short",
                user_input=question,
                bot_reply=short_body,
            )
            await message.reply(
                format_reply(addressed_answer),
                mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            if message.guild is not None:
                await speak_if_connected(
                    message.guild.id,
                    addressed_answer,
                    fallback_channel=message.channel,
                )
            return

        if not image_parts and not use_search:
            cached_answer = await _lookup_semantic_cache(question)
            if cached_answer is not None:
                final_cached = (insult_roast + cached_answer) if insult_roast else cached_answer
                addressed_answer = format_user_reply(user_name, final_cached)
                active_history_store.record_interaction(
                    user_id=message.author.id,
                    display_name=user_name or message.author.name,
                    channel_id=message.channel.id,
                    source="cached",
                    response_mode="insult_penalty" if insult_roast else "cached",
                    user_input=question,
                    bot_reply=final_cached,
                )
                await message.reply(
                    format_reply(addressed_answer),
                    mention_author=False,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
                if message.guild is not None:
                    await speak_if_connected(
                        message.guild.id,
                        addressed_answer,
                        fallback_channel=message.channel,
                    )
                return

        async with message.channel.typing():
            try:
                answer_kwargs: dict[str, object] = {}
                if use_search:
                    answer_kwargs["use_search"] = True
                if image_parts:
                    answer_kwargs["image_parts"] = image_parts
                answer = await answer_service.answer(
                    user_id=message.author.id,
                    channel_id=message.channel.id,
                    question=question,
                    user_name=user_name,
                    **answer_kwargs,
                )
            except UserCooldown:
                answer = "Dame un instante antes de la siguiente pregunta. Mis circuitos no son una ventanilla de atención."

        if insult_roast:
            answer = insult_roast + answer

        addressed_answer = format_user_reply(user_name, answer)
        await message.reply(
            format_reply(addressed_answer),
            mention_author=False,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        if message.guild is not None:
            await speak_if_connected(
                message.guild.id,
                addressed_answer,
                fallback_channel=message.channel,
            )

    register_free_tier_commands(
        bot,
        answer_service=answer_service,
        voice_output=voice_output,
        decision_router=decision_router,
        has_owner_role=_has_owner_role,
        resolve_user_name=resolve_user_name,
        format_user_reply=format_user_reply,
        format_reply=format_reply,
        speak_if_connected=speak_if_connected,
    )

    return bot


def main() -> None:
    token = os.getenv("DISCORD_BOT_TOKEN")
    if not token:
        raise SystemExit("Falta el secreto DISCORD_BOT_TOKEN.")

    lock = InstanceLock(token)
    try:
        lock.acquire()
    except InstanceLockError as error:
        raise SystemExit(str(error)) from error
    lock.install_cleanup_handlers()

    try:
        bot = build_bot()
        bot.run(token, log_handler=None)
    except discord.PrivilegedIntentsRequired as error:
        raise SystemExit(
            "Discord rechazó el acceso al contenido de mensajes. "
            "Activa Message Content Intent en el Developer Portal y reinicia el bot."
        ) from error
    finally:
        lock.release()

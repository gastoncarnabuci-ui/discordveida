from __future__ import annotations

import asyncio
import io
import logging
from typing import Any

import discord
from discord.ext import commands

from .ai import AnswerService
from .quota import DailyQuotaExceeded, GlobalRateLimitExceeded

logger = logging.getLogger(__name__)
MAX_QUEUED_ANNOUNCEMENTS = 5


class VoiceOutput:
    """Queues spoken bot replies for guilds where the bot is in a voice channel."""

    def __init__(self, bot: commands.Bot, answer_service: AnswerService) -> None:
        self._bot = bot
        self._answer_service = answer_service
        self._queues: dict[int, asyncio.Queue[tuple[str, Any | None, bytes | None]]] = {}
        self._workers: dict[int, asyncio.Task[None]] = {}
        self._closing = False

    async def enqueue(
        self,
        guild_id: int,
        text: str,
        *,
        fallback_channel: Any | None = None,
        audio_bytes: bytes | None = None,
    ) -> bool:
        if self._closing:
            return False
        guild = self._bot.get_guild(guild_id)
        if guild is None or guild.voice_client is None or not guild.voice_client.is_connected():
            return False

        queue = self._queues.setdefault(guild_id, asyncio.Queue())
        if queue.qsize() >= MAX_QUEUED_ANNOUNCEMENTS:
            logger.warning("Voice speech queue is full for a guild.")
            return False

        queue.put_nowait((text, fallback_channel, audio_bytes))
        worker = self._workers.get(guild_id)
        if worker is None or worker.done():
            self._workers[guild_id] = asyncio.create_task(
                self._play_queue(guild_id, queue)
            )
        return True

    async def _send_text_fallback(
        self,
        fallback_channel: Any | None,
        text: str,
        reason: str,
    ) -> None:
        if fallback_channel is None or not callable(getattr(fallback_channel, "send", None)):
            return
        message = f"🔇 *({reason})* {text}".strip()
        if len(message) > 1900:
            message = message[:1899].rstrip() + "…"
        try:
            await fallback_channel.send(
                message,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except Exception as error:
            logger.exception("Could not send TTS text fallback: %s", error)

    async def _play_queue(
        self,
        guild_id: int,
        queue: asyncio.Queue[tuple[str, Any | None, bytes | None]],
    ) -> None:
        current_task = asyncio.current_task()
        try:
            while not queue.empty():
                item = await queue.get()
                if len(item) == 3:
                    text, fallback_channel, preloaded_audio = item
                else:
                    text, fallback_channel = item  # type: ignore[assignment]
                    preloaded_audio = None
                try:
                    guild = self._bot.get_guild(guild_id)
                    voice_client = guild.voice_client if guild is not None else None
                    if voice_client is None or not voice_client.is_connected():
                        continue
                    if guild is None:
                        continue
                    bot_member = guild.me
                    voice_channel = voice_client.channel
                    if bot_member is not None and voice_channel is not None:
                        permissions = voice_channel.permissions_for(bot_member)
                        if not permissions.speak:
                            logger.warning(
                                "Voice playback skipped: the bot lacks Speak permission."
                            )
                            await self._send_text_fallback(
                                fallback_channel,
                                text,
                                "Sin permiso de Hablar en el canal de voz",
                            )
                            continue
                        voice_state = bot_member.voice
                        if voice_state is not None and (
                            voice_state.mute
                            or voice_state.self_mute
                            or voice_state.suppress
                        ):
                            logger.warning(
                                "Voice playback skipped: the bot is muted or suppressed."
                            )
                            await self._send_text_fallback(
                                fallback_channel,
                                text,
                                "El bot está silenciado o suprimido en voz",
                            )
                            continue

                    if preloaded_audio is not None and len(preloaded_audio) >= 12 and preloaded_audio[:4] == b"RIFF":
                        logger.info("Using preloaded/pre-recorded audio (%d bytes) for voice playback.", len(preloaded_audio))
                        audio = preloaded_audio
                    else:
                        logger.info("Synthesizing TTS speech (%d chars).", len(text))
                        try:
                            audio = await self._answer_service.synthesize_speech(text)
                        except DailyQuotaExceeded as error:
                            logger.warning("TTS daily quota exhausted: %s", error)
                            await self._send_text_fallback(
                                fallback_channel,
                                text,
                                "Cuota diaria de voz TTS agotada",
                            )
                            continue
                        except GlobalRateLimitExceeded as error:
                            logger.warning("Gemini global RPM reached during TTS: %s", error)
                            await self._send_text_fallback(
                                fallback_channel,
                                text,
                                "Límite por minuto de Gemini alcanzado para voz",
                            )
                            continue

                    if not audio:
                        logger.warning("TTS synthesis returned empty audio.")
                        await self._send_text_fallback(
                            fallback_channel,
                            text,
                            "Gemini no devolvió audio TTS",
                        )
                        continue
                    if not voice_client.is_connected():
                        logger.warning("Voice playback skipped: voice client disconnected before playback.")
                        continue
                    wait_ready = getattr(voice_client, "wait_until_dave_ready", None)
                    if callable(wait_ready):
                        dave_ready = await wait_ready(timeout=2.5)
                        if not dave_ready:
                            logger.warning(
                                "Voice playback skipped: DAVE encryption did not become ready in time."
                            )
                            await self._send_text_fallback(
                                fallback_channel,
                                text,
                                "La sesión de cifrado DAVE aún no está lista para enviar voz",
                            )
                            continue
                    logger.info("Generated voice WAV audio (%s bytes).", len(audio))

                    source = discord.FFmpegPCMAudio(io.BytesIO(audio), pipe=True)
                    playback_done = asyncio.Event()
                    playback_error: Exception | None = None
                    loop = asyncio.get_running_loop()

                    def after_playback(error: Exception | None) -> None:
                        nonlocal playback_error
                        playback_error = error
                        if error is not None:
                            logger.warning(
                                "Discord voice playback failed (%s): %s",
                                type(error).__name__,
                                error,
                            )
                        else:
                            logger.info("Discord voice playback finished.")
                        loop.call_soon_threadsafe(playback_done.set)

                    voice_client.play(source, after=after_playback)
                    logger.info("Started Discord voice playback.")
                    try:
                        await asyncio.wait_for(playback_done.wait(), timeout=150.0)
                    except TimeoutError:
                        voice_client.stop()
                        logger.warning("Discord voice playback timed out.")
                        await self._send_text_fallback(
                            fallback_channel,
                            text,
                            "Tiempo de espera agotado al reproducir voz",
                        )
                    else:
                        if playback_error is not None:
                            await self._send_text_fallback(
                                fallback_channel,
                                text,
                                f"Error al reproducir voz ({type(playback_error).__name__})",
                            )
                except Exception as error:
                    logger.exception(
                        "Could not speak a response in Discord (%s): %s",
                        type(error).__name__,
                        error,
                    )
                    await self._send_text_fallback(
                        fallback_channel,
                        text,
                        "No pude reproducir la respuesta por voz",
                    )
                finally:
                    queue.task_done()
        finally:
            if self._workers.get(guild_id) is current_task:
                self._workers.pop(guild_id, None)
            if not self._closing and not queue.empty():
                self._workers[guild_id] = asyncio.create_task(
                    self._play_queue(guild_id, queue)
                )

    async def close(self) -> None:
        self._closing = True
        workers = list(self._workers.values())
        for worker in workers:
            worker.cancel()
        if workers:
            await asyncio.gather(*workers, return_exceptions=True)
        self._workers.clear()
        self._queues.clear()

from __future__ import annotations

import asyncio
import io
import logging
import time
import wave
from collections import deque
from collections.abc import Awaitable, Callable

import discord
from discord.ext import commands, voice_recv

logger = logging.getLogger(__name__)

SAMPLE_RATE = 48_000
CHANNELS = 2
SAMPLE_WIDTH = 2
SILENCE_WINDOW_SECONDS = 0.8
MIN_UTTERANCE_SECONDS = 1.5
MAX_UTTERANCE_SECONDS = 10
MAX_VOICE_REQUESTS_PER_MINUTE = 8
VOICE_REQUEST_WINDOW_SECONDS = 60
MIN_UTTERANCE_BYTES = int(
    SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH * MIN_UTTERANCE_SECONDS
)
MAX_UTTERANCE_BYTES = int(
    SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH * MAX_UTTERANCE_SECONDS
)

UtteranceHandler = Callable[[int, bytes], Awaitable[None]]
_voice_request_timestamps: deque[float] = deque()


def pcm_to_wav(pcm: bytes) -> bytes:
    """Wrap Discord's 48 kHz stereo PCM in an in-memory WAV container."""
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(CHANNELS)
        wav.setsampwidth(SAMPLE_WIDTH)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return output.getvalue()


class VoiceConversationSink(voice_recv.AudioSink):
    """Buffers short utterances in memory and forwards them after brief silence."""

    def __init__(
        self,
        bot: commands.Bot,
        guild_id: int,
        on_utterance: UtteranceHandler,
    ) -> None:
        super().__init__()
        self._bot = bot
        self._guild_id = guild_id
        self._on_utterance = on_utterance
        self._loop = asyncio.get_running_loop()
        self._buffers: dict[int, bytearray] = {}
        self._flush_tasks: dict[int, asyncio.Task[None]] = {}
        self._processing_tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    def wants_opus(self) -> bool:
        return False

    def write(self, user: discord.Member | discord.User | None, data: object) -> None:
        if user is None or user.bot:
            return
        pcm = getattr(data, "pcm", None)
        if not pcm:
            return
        try:
            self._loop.call_soon_threadsafe(self._append_audio, user.id, bytes(pcm))
        except RuntimeError:
            logger.debug("Discarded a voice frame after the event loop closed.")

    def _append_audio(self, user_id: int, pcm: bytes) -> None:
        if self._closed:
            return

        guild = self._bot.get_guild(self._guild_id)
        voice_client = guild.voice_client if guild is not None else None
        if voice_client is None:
            return
        if voice_client.is_playing():
            self._discard_buffer(user_id)
            return

        buffer = self._buffers.setdefault(user_id, bytearray())
        if len(buffer) + len(pcm) > MAX_UTTERANCE_BYTES:
            self._finish_buffer(user_id)
            buffer = self._buffers.setdefault(user_id, bytearray())

        buffer.extend(pcm)
        previous = self._flush_tasks.pop(user_id, None)
        if previous is not None:
            previous.cancel()
        task = asyncio.create_task(self._flush_after_silence(user_id))
        self._flush_tasks[user_id] = task

        if len(buffer) >= MAX_UTTERANCE_BYTES:
            self._finish_buffer(user_id)

    def _discard_buffer(self, user_id: int) -> None:
        task = self._flush_tasks.pop(user_id, None)
        if task is not None:
            task.cancel()
        self._buffers.pop(user_id, None)

    async def _flush_after_silence(self, user_id: int) -> None:
        try:
            await asyncio.sleep(SILENCE_WINDOW_SECONDS)
        except asyncio.CancelledError:
            return

        current_task = asyncio.current_task()
        if self._flush_tasks.get(user_id) is current_task:
            self._flush_tasks.pop(user_id, None)
        self._finish_buffer(user_id, cancel_timer=False)

    def _finish_buffer(self, user_id: int, *, cancel_timer: bool = True) -> None:
        if cancel_timer:
            task = self._flush_tasks.pop(user_id, None)
            if task is not None and task is not asyncio.current_task():
                task.cancel()

        pcm = bytes(self._buffers.pop(user_id, b""))
        if len(pcm) < MIN_UTTERANCE_BYTES or self._closed:
            return

        task = asyncio.create_task(self._process_utterance(user_id, pcm))
        self._processing_tasks.add(task)
        task.add_done_callback(self._processing_tasks.discard)

    async def _process_utterance(self, user_id: int, pcm: bytes) -> None:
        guild = self._bot.get_guild(self._guild_id)
        if guild is None or guild.get_member(user_id) is None:
            return
        try:
            wav = pcm_to_wav(pcm)
            now = time.monotonic()
            window_start = now - VOICE_REQUEST_WINDOW_SECONDS
            while (
                _voice_request_timestamps
                and _voice_request_timestamps[0] < window_start
            ):
                _voice_request_timestamps.popleft()
            if len(_voice_request_timestamps) >= MAX_VOICE_REQUESTS_PER_MINUTE:
                logger.info(
                    "Skipped voice request because the global per-minute quota was reached."
                )
                return
            _voice_request_timestamps.append(now)
            await self._on_utterance(user_id, wav)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning(
                "Could not process a voice utterance (%s).",
                type(error).__name__,
            )

    def cleanup(self) -> None:
        try:
            self._loop.call_soon_threadsafe(self._close_on_loop)
        except RuntimeError:
            pass

    def _close_on_loop(self) -> None:
        self._closed = True
        self._buffers.clear()
        tasks = [*self._flush_tasks.values(), *self._processing_tasks]
        self._flush_tasks.clear()
        self._processing_tasks.clear()
        for task in tasks:
            task.cancel()

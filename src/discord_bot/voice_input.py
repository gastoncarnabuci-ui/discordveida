from __future__ import annotations

import asyncio
import io
import logging
import threading
import time
import wave
from collections import deque
from collections.abc import Awaitable, Callable

import discord
from discord.ext import commands, voice_recv

from .voice_packet_diag import (
    VoicePacketDiagnostics,
    get_voice_packet_diagnostics,
    is_voice_packet_diag_enabled,
)
from .voice_state_monitor import is_dave_session_active

logger = logging.getLogger(__name__)

SAMPLE_RATE = 48_000
CHANNELS = 2
SAMPLE_WIDTH = 2
SILENCE_WINDOW_SECONDS = 0.8
MIN_UTTERANCE_SECONDS = 0.5
MAX_UTTERANCE_SECONDS = 10
MAX_VOICE_REQUESTS_PER_MINUTE = 3
VOICE_REQUEST_WINDOW_SECONDS = 60
RAW_PACKET_DIAG_WINDOW_SECONDS = 30.0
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
        *,
        diagnostics: VoicePacketDiagnostics | None = None,
        raw_packet_window_seconds: float = RAW_PACKET_DIAG_WINDOW_SECONDS,
    ) -> None:
        super().__init__()
        self._bot = bot
        self._guild_id = guild_id
        self._on_utterance = on_utterance
        self._diagnostics = diagnostics or get_voice_packet_diagnostics()
        self._raw_packet_window_seconds = raw_packet_window_seconds
        self._loop = asyncio.get_running_loop()
        self._buffers: dict[int, bytearray] = {}
        self._flush_tasks: dict[int, asyncio.Task[None]] = {}
        self._processing_tasks: set[asyncio.Task[None]] = set()
        self._closed = False
        self._raw_diag_lock = threading.Lock()
        self._raw_window_packets = 0
        self._raw_window_pcm_bytes = 0
        self._raw_window_payload_bytes = 0
        self._raw_window_user_none = 0
        self._raw_window_users: set[int] = set()
        self._raw_diag_prev_dave_decrypted = 0
        self._raw_diag_prev_dave_drops = 0
        self._raw_diag_task: asyncio.Task[None] | None = (
            asyncio.create_task(self._raw_packet_window_reporter())
            if is_voice_packet_diag_enabled() and raw_packet_window_seconds > 0
            else None
        )

    def wants_opus(self) -> bool:
        return False

    def _intercept_raw_packet(
        self,
        user: discord.Member | discord.User | None,
        data: object,
    ) -> bytes | None:
        """TEMP DIAGNOSTIC HOOK: intercept raw incoming VoiceData packets for 30s window stats."""
        pcm = getattr(data, "pcm", None)
        if not is_voice_packet_diag_enabled():
            return pcm
        raw_packet = getattr(data, "packet", None)
        decrypted_payload = getattr(raw_packet, "decrypted_data", None)
        pcm_len = len(pcm) if pcm else 0
        payload_len = len(decrypted_payload) if decrypted_payload else 0
        with self._raw_diag_lock:
            self._raw_window_packets += 1
            self._raw_window_pcm_bytes += pcm_len
            self._raw_window_payload_bytes += payload_len
            if user is None:
                self._raw_window_user_none += 1
            else:
                self._raw_window_users.add(user.id)
        return pcm

    def _flush_raw_packet_window_log(self, *, final: bool = False) -> None:
        if not is_voice_packet_diag_enabled():
            return
        with self._raw_diag_lock:
            packet_count = self._raw_window_packets
            pcm_bytes = self._raw_window_pcm_bytes
            payload_bytes = self._raw_window_payload_bytes
            user_none_count = self._raw_window_user_none
            users = sorted(self._raw_window_users)
            self._raw_window_packets = 0
            self._raw_window_pcm_bytes = 0
            self._raw_window_payload_bytes = 0
            self._raw_window_user_none = 0
            self._raw_window_users.clear()

        if final and packet_count == 0:
            return

        guild_summary = self._diagnostics.get_guild_summary(self._guild_id)
        total_dave_decrypted = int(guild_summary.get("dave_decrypted_packets", 0))
        dave_drops_map: dict[str, int] = dict(guild_summary.get("dave_dropped_packets", {}))
        total_dave_drops = sum(dave_drops_map.values())
        delta_dave_decrypted = max(0, total_dave_decrypted - self._raw_diag_prev_dave_decrypted)
        delta_dave_drops = max(0, total_dave_drops - self._raw_diag_prev_dave_drops)
        self._raw_diag_prev_dave_decrypted = total_dave_decrypted
        self._raw_diag_prev_dave_drops = total_dave_drops

        if packet_count > 0:
            verdict = "stream_reached_sink"
        elif delta_dave_drops > 0:
            verdict = "dropped_before_sink_by_dave"
        else:
            verdict = "no_incoming_packets_in_window"

        self._diagnostics.record_raw_window(
            guild_id=self._guild_id,
            window_seconds=self._raw_packet_window_seconds,
            final=final,
            sink_packets=packet_count,
            sink_pcm_bytes=pcm_bytes,
            raw_decrypted_payload_bytes=payload_bytes,
            user_none_packets=user_none_count,
            users=users,
            dave_decrypted_delta=delta_dave_decrypted,
            dave_drops_delta=delta_dave_drops,
            dave_drops_total=dave_drops_map,
            verdict=verdict,
        )
        logger.info(
            "TEMP_RAW_PACKET_WINDOW guild=%s window_s=%.1f final=%s "
            "sink_packets=%d sink_pcm_bytes=%d raw_decrypted_payload_bytes=%d "
            "user_none_packets=%d users=%s dave_decrypted_delta=%d "
            "dave_drops_delta=%d dave_drops_total=%s verdict=%s",
            self._guild_id,
            self._raw_packet_window_seconds,
            final,
            packet_count,
            pcm_bytes,
            payload_bytes,
            user_none_count,
            users,
            delta_dave_decrypted,
            delta_dave_drops,
            dave_drops_map,
            verdict,
        )

    async def _raw_packet_window_reporter(self) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(self._raw_packet_window_seconds)
                if self._closed:
                    break
                self._flush_raw_packet_window_log(final=False)
        except asyncio.CancelledError:
            return

    def _get_voice_client(self) -> object | None:
        guild = self._bot.get_guild(self._guild_id)
        if guild is not None:
            vc = getattr(guild, "voice_client", None)
            if vc is not None:
                return vc
        return getattr(self, "voice_client", None)

    def _is_dave_session_active(self, voice_client: object | None = None) -> bool:
        vc = voice_client if voice_client is not None else self._get_voice_client()
        if vc is None:
            return False
        return is_dave_session_active(vc)

    def write(self, user: discord.Member | discord.User | None, data: object) -> None:
        if self._closed or not self._is_dave_session_active():
            if user is not None and not getattr(user, "bot", False):
                try:
                    self._loop.call_soon_threadsafe(self._discard_buffer, user.id)
                except RuntimeError:
                    pass
            return
        pcm = self._intercept_raw_packet(user, data)
        if user is None:
            if pcm:
                self._diagnostics.record_sink_packet(self._guild_id, None, pcm)
            return
        if user.bot:
            return
        self._diagnostics.record_sink_packet(self._guild_id, user.id, pcm)
        if not pcm:
            return
        try:
            self._loop.call_soon_threadsafe(self._append_audio, user.id, bytes(pcm))
        except RuntimeError:
            logger.debug("Discarded a voice frame after the event loop closed.")

    def _append_audio(self, user_id: int, pcm: bytes) -> None:
        if self._closed:
            return

        voice_client = self._get_voice_client()
        if voice_client is None or not self._is_dave_session_active(voice_client):
            self._discard_buffer(user_id)
            return
        if voice_client.is_playing():
            self._diagnostics.record_sink_barge_in_drop(self._guild_id, user_id)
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
        if self._closed or not self._is_dave_session_active():
            return
        if len(pcm) < MIN_UTTERANCE_BYTES:
            if pcm:
                self._diagnostics.record_utterance_stage(
                    self._guild_id,
                    user_id,
                    "short_buffer_discarded",
                    pcm=pcm,
                    detail=f"min_bytes={MIN_UTTERANCE_BYTES}",
                    level=logging.DEBUG,
                )
                logger.debug(
                    "Discarded short voice buffer for user %s (%d bytes < %d).",
                    user_id,
                    len(pcm),
                    MIN_UTTERANCE_BYTES,
                )
            return

        task = asyncio.create_task(self._process_utterance(user_id, pcm))
        self._processing_tasks.add(task)
        task.add_done_callback(self._processing_tasks.discard)

    async def _process_utterance(self, user_id: int, pcm: bytes) -> None:
        guild = self._bot.get_guild(self._guild_id)
        if guild is None:
            return
        member = guild.get_member(user_id)
        if member is None:
            get_user = getattr(self._bot, "get_user", None)
            if not callable(get_user) or get_user(user_id) is None:
                self._diagnostics.record_utterance_stage(
                    self._guild_id,
                    user_id,
                    "uncached_user_dropped",
                    pcm=pcm,
                    level=logging.WARNING,
                )
                logger.debug(
                    "Ignored voice utterance for uncached user %s in guild %s.",
                    user_id,
                    self._guild_id,
                )
                return
        try:
            duration_s = len(pcm) / (SAMPLE_RATE * CHANNELS * SAMPLE_WIDTH)
            wav = pcm_to_wav(pcm)
            now = time.monotonic()
            window_start = now - VOICE_REQUEST_WINDOW_SECONDS
            while (
                _voice_request_timestamps
                and _voice_request_timestamps[0] < window_start
            ):
                _voice_request_timestamps.popleft()
            if len(_voice_request_timestamps) >= MAX_VOICE_REQUESTS_PER_MINUTE:
                self._diagnostics.record_utterance_stage(
                    self._guild_id,
                    user_id,
                    "voice_quota_skipped",
                    pcm=pcm,
                    level=logging.WARNING,
                )
                logger.info(
                    "Skipped voice request because the global per-minute quota was reached."
                )
                return
            _voice_request_timestamps.append(now)
            self._diagnostics.record_utterance_stage(
                self._guild_id,
                user_id,
                "forwarded_to_ai",
                pcm=pcm,
                detail=f"duration_s={duration_s:.2f} wav_bytes={len(wav)}",
            )
            logger.info(
                "Dispatching voice utterance for user %s (%.2fs, %d WAV bytes).",
                user_id,
                duration_s,
                len(wav),
            )
            await self._on_utterance(user_id, wav)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.exception(
                "Could not process a voice utterance (%s): %s",
                type(error).__name__,
                error,
            )

    def cleanup(self) -> None:
        try:
            self._loop.call_soon_threadsafe(self._close_on_loop)
        except RuntimeError:
            pass

    def _close_on_loop(self) -> None:
        self._closed = True
        self._buffers.clear()
        self._flush_raw_packet_window_log(final=True)
        tasks = [*self._flush_tasks.values(), *self._processing_tasks]
        if self._raw_diag_task is not None:
            tasks.append(self._raw_diag_task)
            self._raw_diag_task = None
        self._flush_tasks.clear()
        self._processing_tasks.clear()
        for task in tasks:
            task.cancel()

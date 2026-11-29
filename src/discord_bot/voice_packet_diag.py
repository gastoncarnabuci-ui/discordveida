from __future__ import annotations

import logging
import math
import os
import sys
import threading
import time
from array import array
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger("discord_bot.voice_packet_diag")

DEFAULT_REPORT_INTERVAL_SECONDS = 2.0


def is_voice_packet_diag_enabled() -> bool:
    raw = os.getenv("VOICE_PACKET_DIAG_ENABLED", "1").strip().casefold()
    return raw not in {"0", "false", "no", "off"}


@dataclass(frozen=True)
class PcmInspection:
    byte_len: int
    aligned_pcm16_stereo: bool
    sample_count: int
    peak_abs: int
    rms: float
    is_silence: bool
    is_valid_audio: bool


def inspect_pcm_frame(pcm: bytes | bytearray | memoryview | None) -> PcmInspection:
    """Inspect decoded 48 kHz 16-bit stereo PCM to distinguish valid audio from silence/corrupt frames."""
    if not pcm:
        return PcmInspection(
            byte_len=0,
            aligned_pcm16_stereo=False,
            sample_count=0,
            peak_abs=0,
            rms=0.0,
            is_silence=True,
            is_valid_audio=False,
        )

    byte_len = len(pcm)
    aligned = byte_len >= 4 and (byte_len % 4) == 0
    usable_len = byte_len - (byte_len % 2)
    if usable_len <= 0:
        return PcmInspection(
            byte_len=byte_len,
            aligned_pcm16_stereo=False,
            sample_count=0,
            peak_abs=0,
            rms=0.0,
            is_silence=True,
            is_valid_audio=False,
        )

    samples = array("h")
    samples.frombytes(bytes(memoryview(pcm)[:usable_len]))
    if sys.byteorder != "little":
        samples.byteswap()

    sample_count = len(samples)
    min_val = min(samples)
    max_val = max(samples)
    peak_abs = max(abs(min_val), abs(max_val))

    step = max(1, sample_count // 4800)
    sampled = samples[::step]
    mean_sq = sum(s * s for s in sampled) / len(sampled)
    rms = round(math.sqrt(mean_sq), 2)
    is_silence = peak_abs == 0

    return PcmInspection(
        byte_len=byte_len,
        aligned_pcm16_stereo=aligned,
        sample_count=sample_count,
        peak_abs=peak_abs,
        rms=rms,
        is_silence=is_silence,
        is_valid_audio=aligned and not is_silence,
    )


@dataclass
class _StreamDiagState:
    dave_decrypted_packets: int = 0
    dave_passthrough_packets: int = 0
    dave_dropped_packets: dict[str, int] = field(default_factory=dict)
    sink_packets_total: int = 0
    sink_packets_valid_audio: int = 0
    sink_packets_silent: int = 0
    sink_packets_invalid: int = 0
    sink_ignored_while_playing: int = 0
    last_peak_abs: int = 0
    last_rms: float = 0.0
    last_report_at: float = 0.0
    logged_drop_reasons: set[str] = field(default_factory=set)
    logged_silent_warning: bool = False
    logged_invalid_warning: bool = False


class VoicePacketDiagnostics:
    """Thread-safe diagnostic tracker for DAVE decryption drops and voice_input PCM frames."""

    def __init__(self, *, report_interval_seconds: float = DEFAULT_REPORT_INTERVAL_SECONDS) -> None:
        self._report_interval = report_interval_seconds
        self._lock = threading.Lock()
        self._streams: dict[tuple[int | None, int | None], _StreamDiagState] = {}

    def _get_state(self, guild_id: int | None, user_id: int | None) -> _StreamDiagState:
        key = (guild_id, user_id)
        state = self._streams.get(key)
        if state is None:
            state = _StreamDiagState()
            self._streams[key] = state
        return state

    @staticmethod
    def _format_summary(
        guild_id: int | None,
        user_id: int | None,
        state: _StreamDiagState,
        extra: str = "",
    ) -> str:
        drops = dict(state.dave_dropped_packets)
        base = (
            f"guild={guild_id} user={user_id} "
            f"dave_decrypted={state.dave_decrypted_packets} "
            f"dave_passthrough={state.dave_passthrough_packets} "
            f"dave_drops={drops} "
            f"sink_total={state.sink_packets_total} "
            f"sink_valid_audio={state.sink_packets_valid_audio} "
            f"sink_silent={state.sink_packets_silent} "
            f"sink_invalid={state.sink_packets_invalid} "
            f"sink_playing_ignored={state.sink_ignored_while_playing} "
            f"last_peak={state.last_peak_abs} last_rms={state.last_rms}"
        )
        return f"{base} {extra}".strip() if extra else base

    def _maybe_log_periodic(
        self,
        guild_id: int | None,
        user_id: int | None,
        state: _StreamDiagState,
        now: float,
        *,
        trigger: str,
    ) -> None:
        if now - state.last_report_at < self._report_interval:
            return
        state.last_report_at = now
        summary = self._format_summary(guild_id, user_id, state, f"trigger={trigger}")
        logger.info("TEMP_VOICE_DIAG %s", summary)

    def record_dave_decrypt(
        self,
        guild_id: int | None,
        user_id: int | None,
        payload_len: int,
        *,
        passthrough: bool = False,
    ) -> None:
        if not is_voice_packet_diag_enabled():
            return
        now = time.monotonic()
        with self._lock:
            state = self._get_state(guild_id, user_id)
            if passthrough:
                state.dave_passthrough_packets += 1
            else:
                state.dave_decrypted_packets += 1
            state.logged_drop_reasons.clear()
            self._maybe_log_periodic(
                guild_id,
                user_id,
                state,
                now,
                trigger=f"dave_ok(bytes={payload_len},passthrough={passthrough})",
            )

    def record_dave_drop(
        self,
        guild_id: int | None,
        user_id: int | None,
        reason: str,
        *,
        session_is_none: bool = False,
        ready: bool = False,
        protocol_version: int = 0,
    ) -> None:
        if not is_voice_packet_diag_enabled():
            return
        now = time.monotonic()
        with self._lock:
            state = self._get_state(guild_id, user_id)
            state.dave_dropped_packets[reason] = state.dave_dropped_packets.get(reason, 0) + 1
            first_seen = reason not in state.logged_drop_reasons
            if first_seen:
                state.logged_drop_reasons.add(reason)
                state.last_report_at = now
                summary = self._format_summary(
                    guild_id,
                    user_id,
                    state,
                    (
                        f"stage=dave_drop reason={reason} "
                        f"session_is_none={session_is_none} ready={ready} "
                        f"dave_v={protocol_version}"
                    ),
                )
            else:
                summary = ""
                if now - state.last_report_at >= self._report_interval:
                    state.last_report_at = now
                    summary = self._format_summary(
                        guild_id,
                        user_id,
                        state,
                        (
                            f"stage=dave_drop_summary reason={reason} "
                            f"session_is_none={session_is_none} ready={ready} "
                            f"dave_v={protocol_version}"
                        ),
                    )
        if summary:
            logger.warning("TEMP_VOICE_DIAG %s", summary)

    def record_sink_packet(
        self,
        guild_id: int | None,
        user_id: int | None,
        pcm: bytes | bytearray | memoryview | None,
    ) -> PcmInspection:
        inspection = inspect_pcm_frame(pcm)
        if not is_voice_packet_diag_enabled():
            return inspection
        now = time.monotonic()
        immediate_warning = ""
        periodic_info = ""
        with self._lock:
            state = self._get_state(guild_id, user_id)
            state.sink_packets_total += 1
            state.last_peak_abs = inspection.peak_abs
            state.last_rms = inspection.rms
            if not inspection.aligned_pcm16_stereo:
                state.sink_packets_invalid += 1
                if not state.logged_invalid_warning:
                    state.logged_invalid_warning = True
                    state.last_report_at = now
                    immediate_warning = self._format_summary(
                        guild_id,
                        user_id,
                        state,
                        f"stage=sink_invalid_pcm bytes={inspection.byte_len}",
                    )
            elif inspection.is_silence:
                state.sink_packets_silent += 1
                if not state.logged_silent_warning and state.sink_packets_valid_audio == 0:
                    state.logged_silent_warning = True
                    state.last_report_at = now
                    immediate_warning = self._format_summary(
                        guild_id,
                        user_id,
                        state,
                        f"stage=sink_silence_only bytes={inspection.byte_len}",
                    )
            else:
                state.sink_packets_valid_audio += 1
                state.logged_silent_warning = False
                state.logged_invalid_warning = False

            if not immediate_warning and now - state.last_report_at >= self._report_interval:
                state.last_report_at = now
                periodic_info = self._format_summary(
                    guild_id,
                    user_id,
                    state,
                    (
                        f"stage=sink_receive valid_audio={inspection.is_valid_audio} "
                        f"frame_bytes={inspection.byte_len}"
                    ),
                )

        if immediate_warning:
            logger.warning("TEMP_VOICE_DIAG %s", immediate_warning)
        elif periodic_info:
            logger.info("TEMP_VOICE_DIAG %s", periodic_info)
        return inspection

    def record_sink_barge_in_drop(self, guild_id: int | None, user_id: int | None) -> None:
        if not is_voice_packet_diag_enabled():
            return
        now = time.monotonic()
        with self._lock:
            state = self._get_state(guild_id, user_id)
            state.sink_ignored_while_playing += 1
            self._maybe_log_periodic(
                guild_id,
                user_id,
                state,
                now,
                trigger="sink_ignored_while_playing",
            )

    def record_utterance_stage(
        self,
        guild_id: int | None,
        user_id: int | None,
        stage: str,
        *,
        pcm: bytes | bytearray | memoryview | None = None,
        detail: str = "",
        level: int = logging.INFO,
    ) -> PcmInspection | None:
        inspection = inspect_pcm_frame(pcm) if pcm is not None else None
        if not is_voice_packet_diag_enabled():
            return inspection
        now = time.monotonic()
        with self._lock:
            state = self._get_state(guild_id, user_id)
            state.last_report_at = now
            parts = [f"stage={stage}"]
            if inspection is not None:
                state.last_peak_abs = inspection.peak_abs
                state.last_rms = inspection.rms
                parts.append(
                    f"valid_audio={inspection.is_valid_audio} "
                    f"is_silence={inspection.is_silence} "
                    f"buffer_bytes={inspection.byte_len}"
                )
            if detail:
                parts.append(detail)
            summary = self._format_summary(guild_id, user_id, state, " ".join(parts))
        logger.log(level, "TEMP_VOICE_DIAG %s", summary)
        return inspection

    def get_snapshot(self, guild_id: int | None, user_id: int | None) -> dict[str, Any]:
        with self._lock:
            state = self._streams.get((guild_id, user_id))
            if state is None:
                return {}
            return {
                "dave_decrypted_packets": state.dave_decrypted_packets,
                "dave_passthrough_packets": state.dave_passthrough_packets,
                "dave_dropped_packets": dict(state.dave_dropped_packets),
                "sink_packets_total": state.sink_packets_total,
                "sink_packets_valid_audio": state.sink_packets_valid_audio,
                "sink_packets_silent": state.sink_packets_silent,
                "sink_packets_invalid": state.sink_packets_invalid,
                "sink_ignored_while_playing": state.sink_ignored_while_playing,
                "last_peak_abs": state.last_peak_abs,
                "last_rms": state.last_rms,
            }

    def get_guild_summary(self, guild_id: int | None) -> dict[str, Any]:
        decrypted = 0
        passthrough = 0
        drops: dict[str, int] = {}
        with self._lock:
            for (gid, _uid), state in self._streams.items():
                if gid != guild_id:
                    continue
                decrypted += state.dave_decrypted_packets
                passthrough += state.dave_passthrough_packets
                for reason, count in state.dave_dropped_packets.items():
                    drops[reason] = drops.get(reason, 0) + count
        return {
            "dave_decrypted_packets": decrypted,
            "dave_passthrough_packets": passthrough,
            "dave_dropped_packets": drops,
        }


_SHARED_DIAGNOSTICS = VoicePacketDiagnostics()


def get_voice_packet_diagnostics() -> VoicePacketDiagnostics:
    return _SHARED_DIAGNOSTICS

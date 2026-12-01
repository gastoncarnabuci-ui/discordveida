from __future__ import annotations

import json
import logging
import math
import os
import sys
import tempfile
import threading
import time
from array import array
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("discord_bot.voice_packet_diag")

DEFAULT_REPORT_INTERVAL_SECONDS = 2.0
DEFAULT_DIAG_FILE = "data/voice_diagnostics.json"
DEFAULT_PERSIST_INTERVAL_SECONDS = 1.0


_DEBUG_VOICE_TRUTHY = {"1", "true", "yes", "on", "debug"}
_DEBUG_VOICE_FALSY = {"0", "false", "no", "off"}


def is_debug_voice_enabled() -> bool:
    """Return True only when verbose voice diagnostics are enabled via DEBUG_VOICE."""
    raw = os.getenv("DEBUG_VOICE", "").strip().casefold()
    if raw in _DEBUG_VOICE_TRUTHY:
        return True
    if raw in _DEBUG_VOICE_FALSY:
        return False
    return False


def is_voice_packet_diag_enabled() -> bool:
    raw_debug = os.getenv("DEBUG_VOICE", "").strip()
    if raw_debug:
        return is_debug_voice_enabled()
    raw = os.getenv("VOICE_PACKET_DIAG_ENABLED", "0").strip().casefold()
    return raw in _DEBUG_VOICE_TRUTHY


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

    def __init__(
        self,
        *,
        report_interval_seconds: float = DEFAULT_REPORT_INTERVAL_SECONDS,
        persist_path: Path | str | None = None,
        auto_persist: bool = False,
    ) -> None:
        self._report_interval = report_interval_seconds
        self._persist_path = Path(persist_path) if persist_path is not None else None
        self._auto_persist = auto_persist
        self._lock = threading.Lock()
        self._streams: dict[tuple[int | None, int | None], _StreamDiagState] = {}
        self._events: deque[dict[str, Any]] = deque(maxlen=200)
        self._raw_windows: deque[dict[str, Any]] = deque(maxlen=50)
        self._latest_dave_state: dict[str, Any] | None = None
        self._last_persist_at = 0.0

    def _get_state(self, guild_id: int | None, user_id: int | None) -> _StreamDiagState:
        key = (guild_id, user_id)
        state = self._streams.get(key)
        if state is None:
            state = _StreamDiagState()
            self._streams[key] = state
        return state

    @staticmethod
    def _utc_iso() -> str:
        return datetime.now(timezone.utc).isoformat(timespec="milliseconds")

    def _append_event_locked(
        self,
        *,
        level: str,
        category: str,
        guild_id: int | None,
        user_id: int | None,
        stage: str,
        state: _StreamDiagState | None = None,
        verdict: str | None = None,
        detail: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        entry: dict[str, Any] = {
            "timestamp": self._utc_iso(),
            "level": level,
            "category": category,
            "guild_id": str(guild_id) if guild_id is not None else None,
            "user_id": str(user_id) if user_id is not None else None,
            "stage": stage,
            "verdict": verdict,
            "detail": detail,
        }
        if state is not None:
            entry.update(
                {
                    "dave_decrypted": state.dave_decrypted_packets,
                    "dave_passthrough": state.dave_passthrough_packets,
                    "dave_drops": dict(state.dave_dropped_packets),
                    "sink_total": state.sink_packets_total,
                    "sink_valid_audio": state.sink_packets_valid_audio,
                    "sink_silent": state.sink_packets_silent,
                    "sink_invalid": state.sink_packets_invalid,
                    "last_peak": state.last_peak_abs,
                    "last_rms": state.last_rms,
                }
            )
        if extra:
            entry.update(extra)
        self._events.append(entry)

    def _resolve_persist_path(self) -> Path | None:
        if self._persist_path is not None:
            return self._persist_path
        if not self._auto_persist:
            return None
        if os.getenv("VOICE_DIAG_PERSIST", "1").strip().casefold() in {"0", "false", "no", "off"}:
            return None
        if "unittest" in sys.modules:
            return None
        return Path(os.getenv("VOICE_DIAG_FILE", DEFAULT_DIAG_FILE))

    def _maybe_persist(self, *, force: bool = False) -> None:
        target = self._resolve_persist_path()
        if target is None:
            return
        now = time.monotonic()
        if not force and (now - self._last_persist_at) < DEFAULT_PERSIST_INTERVAL_SECONDS:
            return
        self._last_persist_at = now
        payload = self.export_dashboard_payload()
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=".voice_diag_",
                suffix=".tmp",
                dir=str(target.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, indent=2)
                os.replace(tmp_name, target)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except OSError as error:
            logger.debug("Could not persist voice diagnostics snapshot: %s", error)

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
        self._append_event_locked(
            level="INFO",
            category="packet",
            guild_id=guild_id,
            user_id=user_id,
            stage="periodic_summary",
            state=state,
            detail=trigger,
        )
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
            state.logged_drop_reasons.discard("session_is_none")
            state.logged_drop_reasons.discard("session_not_ready")
            self._maybe_log_periodic(
                guild_id,
                user_id,
                state,
                now,
                trigger=f"dave_ok(bytes={payload_len},passthrough={passthrough})",
            )
        self._maybe_persist()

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
            sporadic_post_ready = (
                reason == "decrypt_failed"
                and ready
                and state.dave_decrypted_packets > 0
            )
            log_level = logging.DEBUG if sporadic_post_ready else logging.WARNING
            level_name = "DEBUG" if sporadic_post_ready else "WARNING"
            first_seen = reason not in state.logged_drop_reasons
            if first_seen:
                state.logged_drop_reasons.add(reason)
                state.last_report_at = now
                self._append_event_locked(
                    level="INFO" if sporadic_post_ready else "WARNING",
                    category="dave_drop",
                    guild_id=guild_id,
                    user_id=user_id,
                    stage="dave_drop",
                    state=state,
                    verdict="dropped_before_sink_by_dave",
                    detail=f"reason={reason} session_is_none={session_is_none} ready={ready} dave_v={protocol_version}",
                    extra={
                        "reason": reason,
                        "session_is_none": session_is_none,
                        "ready": ready,
                        "dave_protocol_version": protocol_version,
                    },
                )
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
                    self._append_event_locked(
                        level=level_name,
                        category="dave_drop",
                        guild_id=guild_id,
                        user_id=user_id,
                        stage="dave_drop_summary",
                        state=state,
                        verdict="dropped_before_sink_by_dave",
                        detail=f"reason={reason} session_is_none={session_is_none} ready={ready} dave_v={protocol_version}",
                        extra={
                            "reason": reason,
                            "session_is_none": session_is_none,
                            "ready": ready,
                            "dave_protocol_version": protocol_version,
                        },
                    )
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
            logger.log(log_level, "TEMP_VOICE_DIAG %s", summary)
        self._maybe_persist(force=first_seen and not sporadic_post_ready)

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
                    self._append_event_locked(
                        level="WARNING",
                        category="sink",
                        guild_id=guild_id,
                        user_id=user_id,
                        stage="sink_invalid_pcm",
                        state=state,
                        detail=f"bytes={inspection.byte_len}",
                    )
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
                    self._append_event_locked(
                        level="WARNING",
                        category="sink",
                        guild_id=guild_id,
                        user_id=user_id,
                        stage="sink_silence_only",
                        state=state,
                        detail=f"bytes={inspection.byte_len}",
                    )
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
                self._append_event_locked(
                    level="INFO",
                    category="sink",
                    guild_id=guild_id,
                    user_id=user_id,
                    stage="sink_receive",
                    state=state,
                    detail=f"valid_audio={inspection.is_valid_audio} frame_bytes={inspection.byte_len}",
                )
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
        self._maybe_persist()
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
        self._maybe_persist()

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
            self._append_event_locked(
                level=logging.getLevelName(level),
                category="pipeline",
                guild_id=guild_id,
                user_id=user_id,
                stage=stage,
                state=state,
                detail=" ".join(parts[1:]),
            )
            summary = self._format_summary(guild_id, user_id, state, " ".join(parts))
        logger.log(level, "TEMP_VOICE_DIAG %s", summary)
        self._maybe_persist(force=True)
        return inspection

    def record_raw_window(
        self,
        *,
        guild_id: int | None,
        window_seconds: float,
        final: bool,
        sink_packets: int,
        sink_pcm_bytes: int,
        raw_decrypted_payload_bytes: int,
        user_none_packets: int,
        users: list[int],
        dave_decrypted_delta: int,
        dave_drops_delta: int,
        dave_drops_total: dict[str, int],
        verdict: str,
    ) -> None:
        if not is_voice_packet_diag_enabled():
            return
        with self._lock:
            entry = {
                "timestamp": self._utc_iso(),
                "guild_id": str(guild_id) if guild_id is not None else None,
                "window_s": window_seconds,
                "final": final,
                "sink_packets": sink_packets,
                "sink_pcm_bytes": sink_pcm_bytes,
                "raw_decrypted_payload_bytes": raw_decrypted_payload_bytes,
                "user_none_packets": user_none_packets,
                "users": [str(u) for u in users],
                "dave_decrypted_delta": dave_decrypted_delta,
                "dave_drops_delta": dave_drops_delta,
                "dave_drops_total": dict(dave_drops_total),
                "verdict": verdict,
            }
            self._raw_windows.append(entry)
            self._append_event_locked(
                level="WARNING" if verdict == "dropped_before_sink_by_dave" else "INFO",
                category="window",
                guild_id=guild_id,
                user_id=users[0] if len(users) == 1 else None,
                stage="raw_packet_window",
                verdict=verdict,
                detail=(
                    f"window_s={window_seconds:.1f} sink_packets={sink_packets} "
                    f"sink_pcm_bytes={sink_pcm_bytes} payload_bytes={raw_decrypted_payload_bytes} "
                    f"dave_decrypted_delta={dave_decrypted_delta} dave_drops_delta={dave_drops_delta}"
                ),
                extra=entry,
            )
        self._maybe_persist(force=True)

    def record_dave_state(self, snapshot: dict[str, Any], *, event: str, level: int = logging.INFO) -> None:
        if not is_voice_packet_diag_enabled():
            return
        with self._lock:
            normalized = {
                "timestamp": self._utc_iso(),
                "event": event,
                "guild_id": str(snapshot["guild_id"]) if snapshot.get("guild_id") is not None else None,
                "channel_id": str(snapshot["channel_id"]) if snapshot.get("channel_id") is not None else None,
                "connected": bool(snapshot.get("connected", False)),
                "listening": bool(snapshot.get("listening", False)),
                "conn_state": str(snapshot.get("conn_state", "unknown")),
                "dave_protocol_version": int(snapshot.get("dave_protocol_version", 0) or 0),
                "dave_downgraded": bool(snapshot.get("dave_downgraded", False)),
                "pending_transitions": list(snapshot.get("pending_transitions", ())),
                "connected_user_count": int(snapshot.get("connected_user_count", 0) or 0),
                "channel_member_count": int(snapshot.get("channel_member_count", 0) or 0),
                "voice_latency_ms": snapshot.get("voice_latency_ms"),
                "session_is_none": bool(snapshot.get("session_is_none", True)),
                "session_ready": bool(snapshot.get("session_ready", False)),
                "session_can_encrypt": bool(snapshot.get("session_can_encrypt", False)),
                "session_status": snapshot.get("session_status"),
                "session_epoch": snapshot.get("session_epoch"),
                "has_secret_key": bool(snapshot.get("has_secret_key", False)),
                "has_ws": bool(snapshot.get("has_ws", False)),
            }
            self._latest_dave_state = normalized
            self._append_event_locked(
                level=logging.getLevelName(level),
                category="dave_state",
                guild_id=snapshot.get("guild_id"),
                user_id=None,
                stage=event,
                detail=(
                    f"conn_state={normalized['conn_state']} dave_v={normalized['dave_protocol_version']} "
                    f"session_is_none={normalized['session_is_none']} ready={normalized['session_ready']} "
                    f"can_encrypt={normalized['session_can_encrypt']} epoch={normalized['session_epoch']}"
                ),
                extra=normalized,
            )
        self._maybe_persist(force=True)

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

    def export_dashboard_payload(self) -> dict[str, Any]:
        with self._lock:
            streams = [
                {
                    "guild_id": str(gid) if gid is not None else None,
                    "user_id": str(uid) if uid is not None else None,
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
                for (gid, uid), state in self._streams.items()
            ]
            return {
                "updated_at": self._utc_iso(),
                "decryption_status": dict(self._latest_dave_state) if self._latest_dave_state else None,
                "streams": streams,
                "windows": list(self._raw_windows),
                "events": list(self._events),
            }


_SHARED_DIAGNOSTICS = VoicePacketDiagnostics(auto_persist=True)


def get_voice_packet_diagnostics() -> VoicePacketDiagnostics:
    return _SHARED_DIAGNOSTICS

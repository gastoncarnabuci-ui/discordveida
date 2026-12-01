from __future__ import annotations

import asyncio
import logging
import math
import os
import time
from dataclasses import asdict, dataclass
from typing import Any

from .voice_packet_diag import get_voice_packet_diagnostics, is_debug_voice_enabled

logger = logging.getLogger("discord_bot.voice_state_monitor")


def is_voice_monitor_enabled() -> bool:
    raw_debug = os.getenv("DEBUG_VOICE", "").strip()
    if raw_debug:
        return is_debug_voice_enabled()
    raw = os.getenv("VOICE_STATE_MONITOR_ENABLED", "0").strip().casefold()
    return raw in {"1", "true", "yes", "on", "debug"}


def is_dave_session_active(target: Any) -> bool:
    """Return True when DAVE E2EE is disabled/downgraded or SessionStatus is active.

    Accepts a VoiceClient (with ``_connection``), a VoiceConnectionState, or a
    lightweight test mock lacking ``_connection`` / ``status``.
    """
    if target is None:
        return False
    if hasattr(target, "_connection"):
        conn = getattr(target, "_connection", None)
        if conn is None:
            return False
    elif not (
        hasattr(target, "dave_session")
        or hasattr(target, "dave_protocol_version")
        or hasattr(target, "dave_downgraded")
    ):
        # Non-DAVE mock voice client (e.g., SimpleNamespace(is_playing=lambda: False))
        return True
    else:
        conn = target

    if bool(getattr(conn, "dave_downgraded", False)):
        return True
    dave_version = getattr(conn, "dave_protocol_version", None)
    if isinstance(dave_version, int) and dave_version == 0:
        return True
    if dave_version is None and not hasattr(conn, "dave_session"):
        return True

    session = getattr(conn, "dave_session", None)
    if session is None:
        return False

    raw_status = getattr(session, "status", None)
    if raw_status is not None:
        status_name = (
            (getattr(raw_status, "name", None) or str(raw_status))
            .split(".")[-1]
            .strip()
            .casefold()
        )
        return status_name == "active"

    return bool(getattr(session, "ready", False))


@dataclass(frozen=True)
class VoiceClientSnapshot:
    guild_id: int | None
    channel_id: int | None
    connected: bool
    listening: bool
    conn_state: str
    dave_protocol_version: int
    dave_downgraded: bool
    pending_transitions: tuple[tuple[int, int], ...]
    connected_user_count: int
    session_is_none: bool
    session_ready: bool
    session_can_encrypt: bool
    session_status: str | None
    session_epoch: str | None
    has_secret_key: bool
    has_ws: bool
    voice_latency_ms: float | None = None
    channel_member_count: int = 0


def _safe_call_bool(obj: Any, method_name: str) -> bool:
    fn = getattr(obj, method_name, None)
    if not callable(fn):
        return False
    try:
        return bool(fn())
    except Exception:
        return False


def _safe_latency_ms(voice_client: Any) -> float | None:
    raw = getattr(voice_client, "latency", None)
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw) and raw >= 0:
        return round(float(raw) * 1000.0, 1)
    return None


def capture_voice_client_snapshot(voice_client: Any) -> VoiceClientSnapshot:
    """Safely capture VoiceRecvClient + DAVE state without exposing any secrets."""
    guild = getattr(voice_client, "guild", None)
    channel = getattr(voice_client, "channel", None)
    conn = getattr(voice_client, "_connection", None)

    raw_state = getattr(conn, "state", None)
    conn_state = getattr(raw_state, "name", None) or (
        str(raw_state) if raw_state is not None else "unknown"
    )

    pending = getattr(conn, "dave_pending_transitions", None)
    pending_tuple = (
        tuple(sorted((int(k), int(v)) for k, v in pending.items()))
        if isinstance(pending, dict)
        else ()
    )

    connected_flag = _safe_call_bool(voice_client, "is_connected")
    channel_members = getattr(channel, "members", None)
    channel_member_count = (
        len(channel_members) if isinstance(channel_members, (set, list, tuple)) else 0
    )

    connected_users = getattr(conn, "connected_user_ids", None)
    if isinstance(connected_users, (set, list, tuple)):
        connected_user_count = len(connected_users)
    elif connected_flag and isinstance(channel_members, (set, list, tuple)):
        connected_user_count = sum(
            1 for member in channel_members if not getattr(member, "bot", False)
        )
    else:
        connected_user_count = 0

    session = getattr(conn, "dave_session", None)
    raw_status = getattr(session, "status", None) if session is not None else None
    raw_epoch = getattr(session, "epoch", None) if session is not None else None

    return VoiceClientSnapshot(
        guild_id=getattr(guild, "id", None),
        channel_id=getattr(channel, "id", None),
        connected=connected_flag,
        listening=_safe_call_bool(voice_client, "is_listening"),
        conn_state=str(conn_state),
        dave_protocol_version=int(getattr(conn, "dave_protocol_version", 0) or 0),
        dave_downgraded=bool(getattr(conn, "dave_downgraded", False)),
        pending_transitions=pending_tuple,
        connected_user_count=connected_user_count,
        session_is_none=session is None,
        session_ready=bool(getattr(session, "ready", False)) if session is not None else False,
        session_can_encrypt=bool(getattr(session, "can_encrypt", False))
        if session is not None
        else False,
        session_status=str(raw_status) if raw_status is not None else None,
        session_epoch=str(raw_epoch) if raw_epoch is not None else None,
        has_secret_key=bool(getattr(conn, "secret_key", None)),
        has_ws=getattr(conn, "ws", None) is not None
        and type(getattr(conn, "ws", None)).__name__ != "_MissingSentinel",
        voice_latency_ms=_safe_latency_ms(voice_client),
        channel_member_count=channel_member_count,
    )


def format_snapshot_diff(
    prev: VoiceClientSnapshot | None,
    curr: VoiceClientSnapshot,
) -> str:
    curr_dict = asdict(curr)
    if prev is None:
        return " ".join(f"{key}={value!r}" for key, value in curr_dict.items())

    prev_dict = asdict(prev)
    changes = [
        f"{key}:{prev_dict[key]!r}->{curr_dict[key]!r}"
        for key in curr_dict
        if prev_dict[key] != curr_dict[key]
    ]
    if not changes:
        return "(no state changes)"
    return " ".join(changes)


def log_voice_client_state(
    voice_client: Any,
    *,
    event: str,
    prev_snapshot: VoiceClientSnapshot | None = None,
    elapsed_ms: float | None = None,
    level: int = logging.INFO,
) -> VoiceClientSnapshot:
    """TEMP DIAGNOSTIC: log VoiceRecvClient and DAVE state changes safely."""
    curr = capture_voice_client_snapshot(voice_client)
    if not is_voice_monitor_enabled():
        return curr
    timing = f" +{elapsed_ms:.0f}ms" if elapsed_ms is not None else ""
    summary = (
        f"connected={curr.connected} listening={curr.listening} "
        f"conn_state={curr.conn_state} dave_v={curr.dave_protocol_version} "
        f"session_is_none={curr.session_is_none} ready={curr.session_ready} "
        f"can_encrypt={curr.session_can_encrypt} status={curr.session_status} "
        f"epoch={curr.session_epoch} pending={list(curr.pending_transitions)} "
        f"users={curr.connected_user_count} has_key={curr.has_secret_key}"
    )
    if prev_snapshot is not None:
        diff = format_snapshot_diff(prev_snapshot, curr)
        logger.log(
            level,
            "TEMP_VOICE_STATE%s event=%s diff=[%s] | %s",
            timing,
            event,
            diff,
            summary,
        )
    else:
        logger.log(
            level,
            "TEMP_VOICE_STATE%s event=%s | %s",
            timing,
            event,
            summary,
        )
    get_voice_packet_diagnostics().record_dave_state(
        asdict(curr),
        event=event,
        level=level,
    )
    return curr


async def watch_voice_client_state(
    voice_client: Any,
    *,
    interval: float = 0.2,
    duration: float = 20.0,
    stop_event: asyncio.Event | None = None,
) -> None:
    """TEMP DIAGNOSTIC: poll VoiceRecvClient and log only when state changes."""
    if not is_voice_monitor_enabled():
        return
    started = time.monotonic()
    deadline = started + duration
    seen_connected = False
    prev = log_voice_client_state(
        voice_client,
        event="monitor_start",
        elapsed_ms=0.0,
    )
    seen_connected = seen_connected or prev.connected
    try:
        while time.monotonic() < deadline:
            if stop_event is not None and stop_event.is_set():
                break
            await asyncio.sleep(interval)
            elapsed_ms = (time.monotonic() - started) * 1000.0
            curr = capture_voice_client_snapshot(voice_client)
            seen_connected = seen_connected or curr.connected
            if curr != prev:
                prev = log_voice_client_state(
                    voice_client,
                    event="poll_change",
                    prev_snapshot=prev,
                    elapsed_ms=elapsed_ms,
                )
            if seen_connected and not curr.connected:
                break
    except asyncio.CancelledError:
        return
    finally:
        elapsed_ms = (time.monotonic() - started) * 1000.0
        log_voice_client_state(
            voice_client,
            event="monitor_stop",
            prev_snapshot=prev,
            elapsed_ms=elapsed_ms,
        )


def start_voice_client_monitor(
    voice_client: Any,
    *,
    interval: float = 0.2,
    duration: float = 20.0,
) -> asyncio.Task[None] | None:
    """TEMP DIAGNOSTIC: start background task monitoring VoiceRecvClient state changes."""
    if not is_voice_monitor_enabled():
        return None
    return asyncio.create_task(
        watch_voice_client_state(
            voice_client,
            interval=interval,
            duration=duration,
        )
    )

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import math
import os
import platform
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from .voice_packet_diag import VoicePacketDiagnostics, get_voice_packet_diagnostics
from .voice_state_monitor import capture_voice_client_snapshot

logger = logging.getLogger("discord_bot.telemetry")

DEFAULT_TELEMETRY_INTERVAL_SECONDS = 5.0
DEFAULT_TELEMETRY_TIMEOUT_SECONDS = 4.0


def _parse_positive_float(raw: str | None, default: float, *, minimum: float = 1.0) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError:
        return default
    if not math.isfinite(value) or value < minimum:
        return default
    return value


def _safe_gateway_latency_ms(bot: Any) -> float | None:
    raw = getattr(bot, "latency", None)
    if (
        isinstance(raw, (int, float))
        and not isinstance(raw, bool)
        and math.isfinite(raw)
        and raw >= 0
    ):
        return round(float(raw) * 1000.0, 1)
    return None


def _select_active_voice_client(bot: Any) -> Any | None:
    guilds = getattr(bot, "guilds", None) or ()
    fallback_client: Any | None = None
    for guild in guilds:
        vc = getattr(guild, "voice_client", None)
        if vc is None:
            continue
        is_connected = getattr(vc, "is_connected", None)
        if callable(is_connected) and is_connected():
            return vc
        if fallback_client is None:
            fallback_client = vc
    return fallback_client


def build_voice_telemetry_payload(
    bot: Any,
    diagnostics: VoicePacketDiagnostics | None = None,
    quota_tracker: Any | None = None,
    *,
    started_at_mono: float | None = None,
    runtime_label: str | None = None,
) -> dict[str, Any]:
    """Assemble secret-free voice gateway, DAVE E2EE, user count, and runtime telemetry."""
    diag = diagnostics or get_voice_packet_diagnostics()
    diag_payload = diag.export_dashboard_payload()
    now_iso = datetime.now(timezone.utc).isoformat(timespec="milliseconds")

    active_vc = _select_active_voice_client(bot)
    vc_snapshot = capture_voice_client_snapshot(active_vc) if active_vc is not None else None
    stored_ds = diag_payload.get("decryption_status") if isinstance(diag_payload, dict) else None

    if vc_snapshot is not None:
        voice_gateway = {
            "connected": vc_snapshot.connected,
            "listening": vc_snapshot.listening,
            "conn_state": vc_snapshot.conn_state,
            "has_ws": vc_snapshot.has_ws,
            "has_secret_key": vc_snapshot.has_secret_key,
            "guild_id": str(vc_snapshot.guild_id) if vc_snapshot.guild_id is not None else None,
            "channel_id": str(vc_snapshot.channel_id) if vc_snapshot.channel_id is not None else None,
            "voice_latency_ms": vc_snapshot.voice_latency_ms,
            "gateway_latency_ms": _safe_gateway_latency_ms(bot),
        }
        dave = {
            "protocol_version": vc_snapshot.dave_protocol_version,
            "downgraded": vc_snapshot.dave_downgraded,
            "session_is_none": vc_snapshot.session_is_none,
            "session_ready": vc_snapshot.session_ready,
            "session_can_encrypt": vc_snapshot.session_can_encrypt,
            "session_status": vc_snapshot.session_status,
            "session_epoch": vc_snapshot.session_epoch,
            "pending_transitions": [list(item) for item in vc_snapshot.pending_transitions],
        }
        connected_user_count = vc_snapshot.connected_user_count
        channel_member_count = vc_snapshot.channel_member_count
        if not stored_ds:
            diag_payload["decryption_status"] = {
                "timestamp": now_iso,
                "event": "telemetry_poll",
                "guild_id": voice_gateway["guild_id"],
                "channel_id": voice_gateway["channel_id"],
                "connected": vc_snapshot.connected,
                "listening": vc_snapshot.listening,
                "conn_state": vc_snapshot.conn_state,
                "dave_protocol_version": vc_snapshot.dave_protocol_version,
                "dave_downgraded": vc_snapshot.dave_downgraded,
                "pending_transitions": [list(item) for item in vc_snapshot.pending_transitions],
                "connected_user_count": vc_snapshot.connected_user_count,
                "channel_member_count": vc_snapshot.channel_member_count,
                "voice_latency_ms": vc_snapshot.voice_latency_ms,
                "session_is_none": vc_snapshot.session_is_none,
                "session_ready": vc_snapshot.session_ready,
                "session_can_encrypt": vc_snapshot.session_can_encrypt,
                "session_status": vc_snapshot.session_status,
                "session_epoch": vc_snapshot.session_epoch,
                "has_secret_key": vc_snapshot.has_secret_key,
                "has_ws": vc_snapshot.has_ws,
            }
    elif isinstance(stored_ds, dict):
        voice_gateway = {
            "connected": bool(stored_ds.get("connected", False)),
            "listening": bool(stored_ds.get("listening", False)),
            "conn_state": str(stored_ds.get("conn_state", "disconnected")),
            "has_ws": bool(stored_ds.get("has_ws", False)),
            "has_secret_key": bool(stored_ds.get("has_secret_key", False)),
            "guild_id": stored_ds.get("guild_id"),
            "channel_id": stored_ds.get("channel_id"),
            "voice_latency_ms": stored_ds.get("voice_latency_ms"),
            "gateway_latency_ms": _safe_gateway_latency_ms(bot),
        }
        dave = {
            "protocol_version": int(stored_ds.get("dave_protocol_version", 0) or 0),
            "downgraded": bool(stored_ds.get("dave_downgraded", False)),
            "session_is_none": bool(stored_ds.get("session_is_none", True)),
            "session_ready": bool(stored_ds.get("session_ready", False)),
            "session_can_encrypt": bool(stored_ds.get("session_can_encrypt", False)),
            "session_status": stored_ds.get("session_status"),
            "session_epoch": stored_ds.get("session_epoch"),
            "pending_transitions": list(stored_ds.get("pending_transitions", [])),
        }
        connected_user_count = int(stored_ds.get("connected_user_count", 0) or 0)
        channel_member_count = int(stored_ds.get("channel_member_count", 0) or 0)
    else:
        voice_gateway = {
            "connected": False,
            "listening": False,
            "conn_state": "disconnected",
            "has_ws": False,
            "has_secret_key": False,
            "guild_id": None,
            "channel_id": None,
            "voice_latency_ms": None,
            "gateway_latency_ms": _safe_gateway_latency_ms(bot),
        }
        dave = {
            "protocol_version": 0,
            "downgraded": False,
            "session_is_none": True,
            "session_ready": False,
            "session_can_encrypt": False,
            "session_status": None,
            "session_epoch": None,
            "pending_transitions": [],
        }
        connected_user_count = 0
        channel_member_count = 0

    bot_user = getattr(bot, "user", None)
    is_ready_fn = getattr(bot, "is_ready", None)
    bot_ready = bool(is_ready_fn()) if callable(is_ready_fn) else bot_user is not None
    uptime_seconds = (
        round(max(0.0, time.monotonic() - started_at_mono), 1)
        if started_at_mono is not None
        else None
    )
    guilds = getattr(bot, "guilds", None) or ()
    host_label = (runtime_label or os.getenv("VOICE_TELEMETRY_HOST_LABEL") or platform.node() or "remote-bot").strip()

    quota_snapshot: dict[str, Any] | None = None
    if quota_tracker is not None and callable(getattr(quota_tracker, "snapshot", None)):
        try:
            raw_quota = quota_tracker.snapshot()
            if isinstance(raw_quota, dict):
                quota_snapshot = {
                    "date": raw_quota.get("date"),
                    "text": raw_quota.get("text", 0),
                    "tts": raw_quota.get("tts", 0),
                    "text_limit": raw_quota.get("text_limit"),
                    "tts_limit": raw_quota.get("tts_limit"),
                }
        except Exception:
            quota_snapshot = None

    return {
        "updated_at": now_iso,
        "remote_server": {
            "bot_online": bot_ready or bot_user is not None,
            "bot_user_id": str(getattr(bot_user, "id", "")) or None,
            "host": host_label[:64],
            "pid": os.getpid(),
            "uptime_seconds": uptime_seconds,
            "guilds_count": len(guilds),
        },
        "voice_gateway": voice_gateway,
        "dave": dave,
        "connected_user_count": connected_user_count,
        "channel_member_count": channel_member_count,
        "daily_quota": quota_snapshot,
        "diagnostics": diag_payload,
    }


def _validate_telemetry_push_url(raw_url: str | None) -> str | None:
    if not raw_url or not raw_url.strip():
        return None
    candidate = raw_url.strip()
    parsed = urllib.parse.urlparse(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        logger.warning("VOICE_TELEMETRY_URL must be a valid http(s) URL; telemetry push disabled.")
        return None
    return candidate


def _post_telemetry_json(
    url: str,
    payload: dict[str, Any],
    *,
    token: str | None,
    timeout: float,
) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "User-Agent": "VEIDA-Bot-Telemetry/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        response.read(256)


class VoiceTelemetryPublisher:
    """Periodically pushes remote voice gateway, DAVE, and quota telemetry to the web console."""

    def __init__(
        self,
        payload_factory: Callable[[], dict[str, Any]],
        *,
        target_url: str | None = None,
        token: str | None = None,
        interval_seconds: float | None = None,
        timeout_seconds: float = DEFAULT_TELEMETRY_TIMEOUT_SECONDS,
        sender: Callable[..., None] | None = None,
    ) -> None:
        raw_url = target_url if target_url is not None else os.getenv("VOICE_TELEMETRY_URL")
        self.target_url = _validate_telemetry_push_url(raw_url)
        raw_token = token if token is not None else os.getenv("VOICE_TELEMETRY_TOKEN")
        self.token = raw_token.strip() if raw_token and raw_token.strip() else None
        self.interval_seconds = (
            max(1.0, float(interval_seconds))
            if interval_seconds is not None
            else _parse_positive_float(
                os.getenv("VOICE_TELEMETRY_INTERVAL_SECONDS"),
                DEFAULT_TELEMETRY_INTERVAL_SECONDS,
                minimum=1.0,
            )
        )
        self.timeout_seconds = max(0.5, float(timeout_seconds))
        self._payload_factory = payload_factory
        self._sender = sender or _post_telemetry_json
        self._wake_event = asyncio.Event()
        self._stop_requested = False
        self._task: asyncio.Task[None] | None = None
        self._push_lock = asyncio.Lock()
        self._last_error_logged_at = 0.0

    @property
    def enabled(self) -> bool:
        return self.target_url is not None

    def start(self) -> asyncio.Task[None] | None:
        if not self.enabled:
            return None
        if self._task is not None and not self._task.done():
            return self._task
        self._stop_requested = False
        self._task = asyncio.create_task(self._run_loop())
        logger.info("Voice telemetry publisher started (interval=%.1fs).", self.interval_seconds)
        return self._task

    def notify_now(self) -> None:
        if self.enabled:
            self._wake_event.set()

    async def push_once(self) -> bool:
        if not self.target_url:
            return False
        async with self._push_lock:
            payload = self._payload_factory()
            try:
                await asyncio.to_thread(
                    self._sender,
                    self.target_url,
                    payload,
                    token=self.token,
                    timeout=self.timeout_seconds,
                )
                return True
            except (urllib.error.URLError, TimeoutError, OSError, ValueError) as error:
                now = time.monotonic()
                if (now - self._last_error_logged_at) >= 30.0:
                    self._last_error_logged_at = now
                    logger.warning("Could not push voice telemetry to console: %s", error)
                return False

    async def _run_loop(self) -> None:
        while not self._stop_requested:
            await self.push_once()
            self._wake_event.clear()
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                return

    async def stop(self) -> None:
        self._stop_requested = True
        self._wake_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None


class VoiceTelemetryHttpServer:
    """Optional embedded HTTP telemetry endpoint inside the bot runtime for remote pull mode."""

    def __init__(
        self,
        payload_factory: Callable[[], dict[str, Any]],
        *,
        host: str | None = None,
        port: int | None = None,
        token: str | None = None,
    ) -> None:
        resolved_port = port
        if resolved_port is None:
            raw_port = os.getenv("BOT_TELEMETRY_BIND_PORT", "").strip()
            if raw_port:
                try:
                    parsed_port = int(raw_port)
                    if 0 <= parsed_port <= 65535:
                        resolved_port = parsed_port
                except ValueError:
                    logger.warning("Invalid BOT_TELEMETRY_BIND_PORT=%r; telemetry server disabled.", raw_port)
        self.bind_port = resolved_port
        self.bind_host = (host or os.getenv("BOT_TELEMETRY_BIND_HOST") or "0.0.0.0").strip()
        raw_token = token if token is not None else os.getenv("VOICE_TELEMETRY_TOKEN")
        self.token = raw_token.strip() if raw_token and raw_token.strip() else None
        self._payload_factory = payload_factory
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        return self.bind_port is not None

    @property
    def server_port(self) -> int | None:
        if self._server is not None:
            return int(self._server.server_address[1])
        return self.bind_port

    def start(self) -> int | None:
        if not self.enabled:
            return None
        if self._server is not None:
            return self.server_port

        outer = self

        class _TelemetryHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _is_authorized(self) -> bool:
                if not outer.token:
                    return True
                header = (self.headers.get("Authorization") or "").strip()
                if not header.startswith("Bearer "):
                    return False
                supplied = header[7:].strip()
                return hmac.compare_digest(supplied.encode("utf-8"), outer.token.encode("utf-8"))

            def _write_json(self, status: int, body: dict[str, Any]) -> None:
                encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def do_GET(self) -> None:
                path = (self.path or "/").split("?", 1)[0]
                if path == "/healthz":
                    self._write_json(200, {"status": "ok"})
                    return
                if path in {"/voice-telemetry", "/api/voice-telemetry"}:
                    if not self._is_authorized():
                        self._write_json(401, {"error": "Unauthorized"})
                        return
                    self._write_json(200, outer._payload_factory())
                    return
                self._write_json(404, {"error": "Not found"})

        assert self.bind_port is not None
        self._server = ThreadingHTTPServer((self.bind_host, self.bind_port), _TelemetryHandler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            name="veida-voice-telemetry-http",
            daemon=True,
        )
        self._thread.start()
        logger.info("Bot voice telemetry endpoint listening on %s:%s", self.bind_host, self.server_port)
        return self.server_port

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
DEFAULT_DAILY_TEXT_LIMIT = 20
DEFAULT_DAILY_TTS_LIMIT = 10
DEFAULT_GLOBAL_RPM_LIMIT = 5
DEFAULT_TEXT_RPM_LIMIT = 5
DEFAULT_TTS_RPM_LIMIT = 5
DEFAULT_TEXT_INTERVAL_SECONDS = 35.0
DEFAULT_TTS_INTERVAL_SECONDS = 35.0
DEFAULT_QUOTA_FILE = "data/gemini_quota.json"


class DailyQuotaExceeded(Exception):
    """Raised when the daily Gemini quota for text or TTS is exhausted."""

    def __init__(self, kind: str, used: int, limit: int) -> None:
        self.kind = kind
        self.used = used
        self.limit = limit
        super().__init__(f"Daily Gemini {kind} quota exceeded ({used}/{limit}).")


class GlobalRateLimitExceeded(Exception):
    """Raised when the per-minute Gemini RPM budget is reached."""

    def __init__(self, limit: int) -> None:
        self.limit = limit
        super().__init__(f"Global Gemini RPM limit reached ({limit}/min).")


def _parse_positive_int(env_name: str, default: int) -> int:
    raw = os.getenv(env_name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        logger.warning("%s=%r is invalid; using default %s.", env_name, raw, default)
        return default
    if value < 0:
        logger.warning("%s=%r must be >= 0; using default %s.", env_name, raw, default)
        return default
    return value


def _parse_non_negative_float(env_names: tuple[str, ...], default: float) -> float:
    for env_name in env_names:
        raw = os.getenv(env_name)
        if raw is None or not raw.strip():
            continue
        try:
            value = float(raw.strip())
        except ValueError:
            logger.warning("%s=%r is invalid; using default %s.", env_name, raw, default)
            return default
        if value < 0:
            logger.warning("%s=%r must be >= 0; using default %s.", env_name, raw, default)
            return default
        return value
    return default


class QuotaTracker:
    """Tracks persistent daily Gemini text/TTS usage, per-model RPM, and pacing intervals."""

    def __init__(
        self,
        *,
        quota_file: str | Path | None = None,
        text_limit: int | None = None,
        tts_limit: int | None = None,
        rpm_limit: int | None = None,
        text_rpm_limit: int | None = None,
        tts_rpm_limit: int | None = None,
        text_interval_seconds: float | None = None,
        tts_interval_seconds: float | None = None,
        now_fn: Callable[[], datetime] | None = None,
        monotonic_fn: Callable[[], float] | None = None,
    ) -> None:
        resolved_path = quota_file or os.getenv("GEMINI_QUOTA_FILE") or DEFAULT_QUOTA_FILE
        self.path = Path(resolved_path)
        self.text_limit = (
            text_limit
            if text_limit is not None
            else _parse_positive_int("DAILY_TEXT_LIMIT", DEFAULT_DAILY_TEXT_LIMIT)
        )
        self.tts_limit = (
            tts_limit
            if tts_limit is not None
            else _parse_positive_int("DAILY_TTS_LIMIT", DEFAULT_DAILY_TTS_LIMIT)
        )
        self._shared_rpm_mode = (
            rpm_limit is not None
            and text_rpm_limit is None
            and tts_rpm_limit is None
        )
        env_fallback_rpm = _parse_positive_int("GEMINI_RPM_LIMIT", DEFAULT_GLOBAL_RPM_LIMIT)
        self.rpm_limit = rpm_limit if rpm_limit is not None else env_fallback_rpm
        self.text_rpm_limit = (
            text_rpm_limit
            if text_rpm_limit is not None
            else (
                self.rpm_limit
                if self._shared_rpm_mode
                else _parse_positive_int("GEMINI_TEXT_RPM_LIMIT", env_fallback_rpm)
            )
        )
        self.tts_rpm_limit = (
            tts_rpm_limit
            if tts_rpm_limit is not None
            else (
                self.rpm_limit
                if self._shared_rpm_mode
                else _parse_positive_int("GEMINI_TTS_RPM_LIMIT", env_fallback_rpm)
            )
        )
        self.text_interval_seconds = (
            max(0.0, float(text_interval_seconds))
            if text_interval_seconds is not None
            else _parse_non_negative_float(
                ("GEMINI_TEXT_INTERVAL_SECONDS", "GEMINI_MIN_INTERVAL_SECONDS", "VOICE_MIN_INTERVAL_SECONDS"),
                DEFAULT_TEXT_INTERVAL_SECONDS,
            )
        )
        self.tts_interval_seconds = (
            max(0.0, float(tts_interval_seconds))
            if tts_interval_seconds is not None
            else _parse_non_negative_float(
                ("GEMINI_TTS_INTERVAL_SECONDS", "GEMINI_MIN_INTERVAL_SECONDS", "VOICE_MIN_INTERVAL_SECONDS"),
                DEFAULT_TTS_INTERVAL_SECONDS,
            )
        )
        self._now_fn = now_fn or (lambda: datetime.now(PACIFIC_TZ))
        self._monotonic_fn = monotonic_fn or time.monotonic
        self._lock = threading.Lock()
        self._rpm_timestamps: deque[float] = deque()
        self._rpm_timestamps_by_kind: dict[str, deque[float]] = {
            "text": deque(),
            "tts": deque(),
        }
        self._last_request_by_kind: dict[str, float | None] = {
            "text": None,
            "tts": None,
        }
        self._async_locks: dict[tuple[int, str], asyncio.Lock] = {}
        self._state = self._load_or_init_locked()

    def _current_date_str(self) -> str:
        now = self._now_fn()
        if now.tzinfo is None:
            now = now.replace(tzinfo=PACIFIC_TZ)
        else:
            now = now.astimezone(PACIFIC_TZ)
        return now.date().isoformat()

    def _load_or_init_locked(self) -> dict[str, object]:
        today = self._current_date_str()
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if (
                    isinstance(loaded, dict)
                    and loaded.get("date") == today
                    and isinstance(loaded.get("text"), int)
                    and isinstance(loaded.get("tts"), int)
                ):
                    return {
                        "date": today,
                        "text": max(0, loaded["text"]),
                        "tts": max(0, loaded["tts"]),
                    }
            except (OSError, json.JSONDecodeError, ValueError) as error:
                logger.warning("Could not read quota file %s (%s); resetting.", self.path, error)

        state: dict[str, object] = {"date": today, "text": 0, "tts": 0}
        self._save_locked(state)
        return state

    def _rollover_if_needed_locked(self) -> None:
        today = self._current_date_str()
        if self._state.get("date") != today:
            self._state = {"date": today, "text": 0, "tts": 0}
            self._save_locked(self._state)

    def _save_locked(self, state: dict[str, object]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp_path, self.path)

    @staticmethod
    def _prune_window(timestamps: deque[float], now_mono: float) -> None:
        cutoff = now_mono - 60.0
        while timestamps and timestamps[0] <= cutoff:
            timestamps.popleft()

    def _rpm_bucket_for_locked(self, kind: str) -> tuple[deque[float], int]:
        if self._shared_rpm_mode:
            return self._rpm_timestamps, self.rpm_limit
        limit = self.text_rpm_limit if kind == "text" else self.tts_rpm_limit
        return self._rpm_timestamps_by_kind[kind], limit

    def _interval_for(self, kind: str) -> float:
        return self.text_interval_seconds if kind == "text" else self.tts_interval_seconds

    def _compute_wait_locked(self, kind: str, now_mono: float) -> tuple[float, int]:
        bucket, bucket_limit = self._rpm_bucket_for_locked(kind)
        self._prune_window(bucket, now_mono)

        rpm_wait = 0.0
        if bucket_limit > 0 and len(bucket) >= bucket_limit:
            oldest = bucket[0]
            rpm_wait = max(0.0, (oldest + 60.05) - now_mono)

        interval_wait = 0.0
        min_interval = self._interval_for(kind)
        last_ts = self._last_request_by_kind.get(kind)
        if min_interval > 0 and last_ts is not None:
            interval_wait = max(0.0, (last_ts + min_interval) - now_mono)

        return max(rpm_wait, interval_wait), bucket_limit

    def reserve(self, kind: str) -> None:
        if kind not in {"text", "tts"}:
            raise ValueError(f"Unsupported quota kind: {kind}")

        limit = self.text_limit if kind == "text" else self.tts_limit
        with self._lock:
            self._rollover_if_needed_locked()
            used = int(self._state[kind])  # type: ignore[arg-type]
            if used >= limit:
                raise DailyQuotaExceeded(kind, used, limit)

            now_mono = self._monotonic_fn()
            bucket, bucket_limit = self._rpm_bucket_for_locked(kind)
            self._prune_window(bucket, now_mono)
            if bucket_limit > 0 and len(bucket) >= bucket_limit:
                raise GlobalRateLimitExceeded(bucket_limit)

            self._state[kind] = used + 1
            bucket.append(now_mono)
            self._last_request_by_kind[kind] = now_mono
            self._save_locked(self._state)

    async def wait_and_reserve(
        self,
        kind: str,
        *,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> float:
        """Wait automatically for free-tier interval / RPM limits, then reserve a slot."""
        if kind not in {"text", "tts"}:
            raise ValueError(f"Unsupported quota kind: {kind}")

        loop_id = id(asyncio.get_running_loop())
        lock = self._async_locks.setdefault((loop_id, kind), asyncio.Lock())
        limit = self.text_limit if kind == "text" else self.tts_limit
        total_waited = 0.0

        async with lock:
            while True:
                with self._lock:
                    self._rollover_if_needed_locked()
                    used = int(self._state[kind])  # type: ignore[arg-type]
                    if used >= limit:
                        raise DailyQuotaExceeded(kind, used, limit)

                    now_mono = self._monotonic_fn()
                    wait_seconds, _ = self._compute_wait_locked(kind, now_mono)
                    if wait_seconds <= 0.0:
                        bucket, _ = self._rpm_bucket_for_locked(kind)
                        self._state[kind] = used + 1
                        bucket.append(now_mono)
                        self._last_request_by_kind[kind] = now_mono
                        self._save_locked(self._state)
                        return total_waited

                logger.info(
                    "Free-tier pacing (%s): waiting %.1fs to respect interval/RPM budget.",
                    kind,
                    wait_seconds,
                )
                await sleep_fn(wait_seconds)
                total_waited += wait_seconds

    def reserve_text(self) -> None:
        self.reserve("text")

    def reserve_tts(self) -> None:
        self.reserve("tts")

    async def wait_and_reserve_text(
        self,
        *,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> float:
        return await self.wait_and_reserve("text", sleep_fn=sleep_fn)

    async def wait_and_reserve_tts(
        self,
        *,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> float:
        return await self.wait_and_reserve("tts", sleep_fn=sleep_fn)

    def release(self, kind: str) -> None:
        if kind not in {"text", "tts"}:
            raise ValueError(f"Unsupported quota kind: {kind}")

        with self._lock:
            self._rollover_if_needed_locked()
            used = int(self._state[kind])  # type: ignore[arg-type]
            if used > 0:
                self._state[kind] = used - 1
                self._save_locked(self._state)

    def release_text(self) -> None:
        self.release("text")

    def release_tts(self) -> None:
        self.release("tts")

    def has_quota(self, kind: str) -> bool:
        limit = self.text_limit if kind == "text" else self.tts_limit
        with self._lock:
            self._rollover_if_needed_locked()
            return int(self._state[kind]) < limit  # type: ignore[arg-type]

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            self._rollover_if_needed_locked()
            return {
                "date": self._state["date"],
                "text": self._state["text"],
                "tts": self._state["tts"],
                "text_limit": self.text_limit,
                "tts_limit": self.tts_limit,
                "rpm_limit": self.rpm_limit,
                "text_rpm_limit": self.text_rpm_limit,
                "tts_rpm_limit": self.tts_rpm_limit,
                "text_interval_seconds": self.text_interval_seconds,
                "tts_interval_seconds": self.tts_interval_seconds,
            }

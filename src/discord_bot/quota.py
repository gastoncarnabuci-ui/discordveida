from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
DEFAULT_DAILY_TEXT_LIMIT = 20
DEFAULT_DAILY_TTS_LIMIT = 10
DEFAULT_GLOBAL_RPM_LIMIT = 5
DEFAULT_QUOTA_FILE = "data/gemini_quota.json"


class DailyQuotaExceeded(Exception):
    """Raised when the daily Gemini quota for text or TTS is exhausted."""

    def __init__(self, kind: str, used: int, limit: int) -> None:
        self.kind = kind
        self.used = used
        self.limit = limit
        super().__init__(f"Daily Gemini {kind} quota exceeded ({used}/{limit}).")


class GlobalRateLimitExceeded(Exception):
    """Raised when the shared per-minute Gemini RPM budget is reached."""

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


class QuotaTracker:
    """Tracks persistent daily Gemini text/TTS usage and shared global RPM."""

    def __init__(
        self,
        *,
        quota_file: str | Path | None = None,
        text_limit: int | None = None,
        tts_limit: int | None = None,
        rpm_limit: int | None = None,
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
        self.rpm_limit = (
            rpm_limit
            if rpm_limit is not None
            else _parse_positive_int("GEMINI_RPM_LIMIT", DEFAULT_GLOBAL_RPM_LIMIT)
        )
        self._now_fn = now_fn or (lambda: datetime.now(PACIFIC_TZ))
        self._monotonic_fn = monotonic_fn or time.monotonic
        self._lock = threading.Lock()
        self._rpm_timestamps: deque[float] = deque()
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

    def _prune_rpm_locked(self, now_mono: float) -> None:
        cutoff = now_mono - 60.0
        while self._rpm_timestamps and self._rpm_timestamps[0] <= cutoff:
            self._rpm_timestamps.popleft()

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
            self._prune_rpm_locked(now_mono)
            if self.rpm_limit > 0 and len(self._rpm_timestamps) >= self.rpm_limit:
                raise GlobalRateLimitExceeded(self.rpm_limit)

            self._state[kind] = used + 1
            self._rpm_timestamps.append(now_mono)
            self._save_locked(self._state)

    def reserve_text(self) -> None:
        self.reserve("text")

    def reserve_tts(self) -> None:
        self.reserve("tts")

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
            }

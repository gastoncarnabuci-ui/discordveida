from __future__ import annotations

import importlib.util
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

try:
    from discord_bot import instance_lock as _lock_mod
    from discord_bot.instance_lock import (
        InstanceLock,
        InstanceLockError,
        token_fingerprint,
    )
    from discord_bot.quota import (
        DailyQuotaExceeded,
        GlobalRateLimitExceeded,
        QuotaTracker,
    )
except ModuleNotFoundError:
    def _load_module(name: str, file_path: Path):
        spec = importlib.util.spec_from_file_location(name, file_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    _lock_mod = _load_module("discord_bot_instance_lock", SRC_DIR / "discord_bot" / "instance_lock.py")
    _quota_mod = _load_module("discord_bot_quota", SRC_DIR / "discord_bot" / "quota.py")
    InstanceLock = _lock_mod.InstanceLock
    InstanceLockError = _lock_mod.InstanceLockError
    token_fingerprint = _lock_mod.token_fingerprint
    DailyQuotaExceeded = _quota_mod.DailyQuotaExceeded
    GlobalRateLimitExceeded = _quota_mod.GlobalRateLimitExceeded
    QuotaTracker = _quota_mod.QuotaTracker

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


class QuotaAndLockTests(unittest.TestCase):
    def test_daily_text_and_tts_limits_and_la_midnight_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            quota_path = Path(tmp_dir) / "gemini_quota.json"
            current_dt = datetime(2026, 11, 28, 23, 59, 0, tzinfo=PACIFIC_TZ)
            mono = 100.0

            tracker = QuotaTracker(
                quota_file=quota_path,
                text_limit=2,
                tts_limit=1,
                rpm_limit=10,
                now_fn=lambda: current_dt,
                monotonic_fn=lambda: mono,
            )

            tracker.reserve_text()
            tracker.reserve_text()
            with self.assertRaises(DailyQuotaExceeded):
                tracker.reserve_text()

            tracker.reserve_tts()
            with self.assertRaises(DailyQuotaExceeded):
                tracker.reserve_tts()

            # Persisted across restarts on the same Pacific date
            reloaded = QuotaTracker(
                quota_file=quota_path,
                text_limit=2,
                tts_limit=1,
                rpm_limit=10,
                now_fn=lambda: current_dt,
                monotonic_fn=lambda: mono,
            )
            self.assertFalse(reloaded.has_quota("text"))
            self.assertFalse(reloaded.has_quota("tts"))

            # Cross midnight in America/Los_Angeles -> resets both counters
            current_dt = datetime(2026, 11, 29, 0, 0, 5, tzinfo=PACIFIC_TZ)
            self.assertTrue(reloaded.has_quota("text"))
            self.assertTrue(reloaded.has_quota("tts"))
            reloaded.reserve_text()
            reloaded.reserve_tts()
            snap = reloaded.snapshot()
            self.assertEqual(snap["date"], "2026-11-29")
            self.assertEqual(snap["text"], 1)
            self.assertEqual(snap["tts"], 1)

    def test_global_rpm_limit_shared_across_text_and_tts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            quota_path = Path(tmp_dir) / "gemini_quota.json"
            mono = 500.0
            tracker = QuotaTracker(
                quota_file=quota_path,
                text_limit=20,
                tts_limit=10,
                rpm_limit=2,
                now_fn=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=PACIFIC_TZ),
                monotonic_fn=lambda: mono,
            )
            tracker.reserve_text()
            tracker.reserve_tts()
            with self.assertRaises(GlobalRateLimitExceeded):
                tracker.reserve_text()

            # Advance 61 seconds -> window clears
            mono += 61.0
            tracker.reserve_text()

    def test_instance_lock_blocks_live_duplicate_and_replaces_orphan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            lock_path = Path(tmp_dir) / "discord_bot.lock"
            token = "super-secret-discord-token"

            # Orphan lock with dead PID -> replaced cleanly
            lock_path.write_text(
                json.dumps({"pid": 999999, "token_hash": token_fingerprint(token)}),
                encoding="utf-8",
            )
            lock = InstanceLock(token, lock_path=lock_path)
            with patch.object(_lock_mod, "is_pid_alive", return_value=False):
                lock.acquire()

            stored = json.loads(lock_path.read_text(encoding="utf-8"))
            self.assertEqual(stored["pid"], os.getpid())
            self.assertEqual(stored["token_hash"], token_fingerprint(token))
            self.assertNotIn(token, lock_path.read_text(encoding="utf-8"))

            # Simulate another live process with same token -> abort
            lock_path.write_text(
                json.dumps({"pid": os.getpid() + 100, "token_hash": token_fingerprint(token)}),
                encoding="utf-8",
            )
            second = InstanceLock(token, lock_path=lock_path)
            with patch.object(_lock_mod, "is_pid_alive", return_value=True):
                with self.assertRaises(InstanceLockError):
                    second.acquire()

            # Restore ownership and verify release removes file
            lock_path.write_text(
                json.dumps({"pid": os.getpid(), "token_hash": token_fingerprint(token)}),
                encoding="utf-8",
            )
            lock.release()
            self.assertFalse(lock_path.exists())


if __name__ == "__main__":
    unittest.main()

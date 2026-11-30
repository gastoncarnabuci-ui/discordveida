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
    from discord_bot.content_filter import (
        SEXUAL_REFUSAL_MESSAGE,
        is_sexual_query,
    )
    from discord_bot.presence_audio import (
        generate_synthetic_masculine_announcement_wav,
    )
    from discord_bot.query_parser import (
        es_consulta_muy_corta,
        extraer_consulta,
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
    _filter_mod = _load_module("discord_bot_content_filter", SRC_DIR / "discord_bot" / "content_filter.py")
    _presence_mod = _load_module("discord_bot_presence_audio", SRC_DIR / "discord_bot" / "presence_audio.py")
    _query_mod = _load_module("discord_bot_query_parser", SRC_DIR / "discord_bot" / "query_parser.py")
    InstanceLock = _lock_mod.InstanceLock
    InstanceLockError = _lock_mod.InstanceLockError
    token_fingerprint = _lock_mod.token_fingerprint
    DailyQuotaExceeded = _quota_mod.DailyQuotaExceeded
    GlobalRateLimitExceeded = _quota_mod.GlobalRateLimitExceeded
    QuotaTracker = _quota_mod.QuotaTracker
    SEXUAL_REFUSAL_MESSAGE = _filter_mod.SEXUAL_REFUSAL_MESSAGE
    is_sexual_query = _filter_mod.is_sexual_query
    generate_synthetic_masculine_announcement_wav = _presence_mod.generate_synthetic_masculine_announcement_wav
    es_consulta_muy_corta = _query_mod.es_consulta_muy_corta
    extraer_consulta = _query_mod.extraer_consulta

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

    def test_release_refunds_daily_quota_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            quota_path = Path(tmp_dir) / "gemini_quota.json"
            tracker = QuotaTracker(
                quota_file=quota_path,
                text_limit=5,
                tts_limit=2,
                rpm_limit=10,
                now_fn=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=PACIFIC_TZ),
            )
            tracker.reserve_text()
            tracker.reserve_tts()
            tracker.release_text()
            tracker.release_text()  # Never goes below 0
            tracker.release_tts()
            snap = tracker.snapshot()
            self.assertEqual(snap["text"], 0)
            self.assertEqual(snap["tts"], 0)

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

    def test_separate_per_model_rpm_and_async_free_tier_interval_pacing(self) -> None:
        import asyncio

        with tempfile.TemporaryDirectory() as tmp_dir:
            quota_path = Path(tmp_dir) / "gemini_quota.json"
            mono = 100.0
            tracker = QuotaTracker(
                quota_file=quota_path,
                text_limit=20,
                tts_limit=20,
                text_rpm_limit=5,
                tts_rpm_limit=5,
                text_interval_seconds=35.0,
                tts_interval_seconds=45.0,
                now_fn=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=PACIFIC_TZ),
                monotonic_fn=lambda: mono,
            )

            # Separate buckets: filling 5 text RPM slots does not block TTS RPM
            for _ in range(5):
                tracker.reserve_text()
            with self.assertRaises(GlobalRateLimitExceeded):
                tracker.reserve_text()
            tracker.reserve_tts()

            snap = tracker.snapshot()
            self.assertEqual(snap["text_rpm_limit"], 5)
            self.assertEqual(snap["tts_rpm_limit"], 5)
            self.assertEqual(snap["text_interval_seconds"], 35.0)
            self.assertEqual(snap["tts_interval_seconds"], 45.0)

            # Async wait_and_reserve advances past interval + 60s window cleanly
            sleeps: list[float] = []

            async def fake_sleep(seconds: float) -> None:
                nonlocal mono
                sleeps.append(seconds)
                mono += seconds

            waited_text = asyncio.run(tracker.wait_and_reserve_text(sleep_fn=fake_sleep))
            self.assertGreaterEqual(waited_text, 60.0)
            waited_tts = asyncio.run(tracker.wait_and_reserve_tts(sleep_fn=fake_sleep))
            self.assertEqual(waited_tts, 0.0)
            waited_tts_second = asyncio.run(tracker.wait_and_reserve_tts(sleep_fn=fake_sleep))
            self.assertAlmostEqual(waited_tts_second, 45.0, places=2)

    def test_sexual_content_filter(self) -> None:
        self.assertTrue(is_sexual_query("¿Qué es el sexo?"))
        self.assertTrue(is_sexual_query("Quiero hablar de cosas sexuales"))
        self.assertTrue(is_sexual_query("pasame nudes"))
        self.assertTrue(is_sexual_query("vamos a coger"))
        self.assertTrue(is_sexual_query("mira este porno"))
        self.assertFalse(is_sexual_query("Hola cómo estás"))
        self.assertFalse(is_sexual_query("¿Quién descubrió América?"))
        self.assertFalse(is_sexual_query("¿Cómo se juega al ajedrez?"))
        self.assertEqual(
            SEXUAL_REFUSAL_MESSAGE,
            "No te puedo contestar esto, está fuera de mis planteos. Yo sirvo solamente para aprender y para jugar por si quieren preguntarme cosas, pero nada de lo sexual.",
        )

    def test_extraer_consulta_and_short_query_filter(self) -> None:
        bot_id = 1571037805138812968

        # Menciones <@id> y <@!id> con prefijos
        self.assertEqual(
            extraer_consulta(f"<@{bot_id}> preguntar qué es Python", bot_id),
            "qué es Python",
        )
        self.assertEqual(
            extraer_consulta(f"<@!{bot_id}> pregunta cómo funciona esto", bot_id),
            "cómo funciona esto",
        )
        self.assertEqual(
            extraer_consulta(f"<@{bot_id}> decime qué es un átomo", bot_id),
            "un átomo",
        )
        self.assertEqual(
            extraer_consulta(f"<@!{bot_id}> decime que es la fotosíntesis", bot_id),
            "la fotosíntesis",
        )
        self.assertEqual(
            extraer_consulta(f"<@{bot_id}> ¿Qué hora es?", bot_id),
            "¿Qué hora es?",
        )

        # Mensajes vacíos o sin mención al bot
        self.assertIsNone(extraer_consulta(f"<@{bot_id}>", bot_id))
        self.assertIsNone(extraer_consulta(f"<@!{bot_id}>   ", bot_id))
        self.assertIsNone(extraer_consulta("", bot_id))
        self.assertIsNone(extraer_consulta("preguntar qué es Python", bot_id))

        # Control de frases demasiado cortas (< 2 palabras) antes de Gemini
        self.assertTrue(es_consulta_muy_corta(""))
        self.assertTrue(es_consulta_muy_corta("ok"))
        self.assertTrue(es_consulta_muy_corta("jajaja"))
        self.assertFalse(es_consulta_muy_corta("qué hora"))
        self.assertFalse(es_consulta_muy_corta("qué es Python"))

    def test_generate_synthetic_masculine_announcement_wav(self) -> None:
        import io
        import wave

        wav_bytes = generate_synthetic_masculine_announcement_wav()
        self.assertGreater(len(wav_bytes), 44)
        self.assertEqual(wav_bytes[:4], b"RIFF")
        self.assertEqual(wav_bytes[8:12], b"WAVE")

        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertEqual(wf.getsampwidth(), 2)
            self.assertEqual(wf.getframerate(), 24_000)
            self.assertGreater(wf.getnframes(), 0)


if __name__ == "__main__":
    unittest.main()

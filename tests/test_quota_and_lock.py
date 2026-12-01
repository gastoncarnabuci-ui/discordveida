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
    from discord_bot.semantic_cache import (
        SIMILARITY_THRESHOLD,
        SemanticCache,
    )
    from discord_bot.decision_router import (
        DECISION_MODEL,
        DecisionRouter,
    )
    from discord_bot.voice_wake_detector import (
        TRANSCRIBE_MODEL,
        VoiceWakeGate,
        compute_wav_rms,
        contains_wake_word,
        strip_wake_word,
    )
    from discord_bot.gemini_tools import (
        build_generate_config,
        should_enable_google_search,
    )
    from discord_bot.image_attachments import (
        MAX_ATTACHMENT_BYTES,
        build_image_parts,
        collect_message_images,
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
    _reactions_mod = _load_module("discord_bot.reactions", SRC_DIR / "discord_bot" / "reactions.py")
    _semantic_mod = _load_module("discord_bot.semantic_cache", SRC_DIR / "discord_bot" / "semantic_cache.py")
    _decision_mod = _load_module("discord_bot.decision_router", SRC_DIR / "discord_bot" / "decision_router.py")
    _wake_mod = _load_module("discord_bot.voice_wake_detector", SRC_DIR / "discord_bot" / "voice_wake_detector.py")
    _tools_mod = _load_module("discord_bot.gemini_tools", SRC_DIR / "discord_bot" / "gemini_tools.py")
    _images_mod = _load_module("discord_bot.image_attachments", SRC_DIR / "discord_bot" / "image_attachments.py")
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
    SIMILARITY_THRESHOLD = _semantic_mod.SIMILARITY_THRESHOLD
    SemanticCache = _semantic_mod.SemanticCache
    DECISION_MODEL = _decision_mod.DECISION_MODEL
    DecisionRouter = _decision_mod.DecisionRouter
    TRANSCRIBE_MODEL = _wake_mod.TRANSCRIBE_MODEL
    VoiceWakeGate = _wake_mod.VoiceWakeGate
    compute_wav_rms = _wake_mod.compute_wav_rms
    contains_wake_word = _wake_mod.contains_wake_word
    strip_wake_word = _wake_mod.strip_wake_word
    build_generate_config = _tools_mod.build_generate_config
    should_enable_google_search = _tools_mod.should_enable_google_search
    MAX_ATTACHMENT_BYTES = _images_mod.MAX_ATTACHMENT_BYTES
    build_image_parts = _images_mod.build_image_parts
    collect_message_images = _images_mod.collect_message_images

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

    def test_semantic_cache_faq_similarity_persistence_and_resilience(self) -> None:
        import asyncio

        def fake_vec(text: str) -> list[float]:
            lower = text.casefold()
            if "comando" in lower or "usarte" in lower:
                return [0.95, 0.30, 0.05]
            if "privacidad" in lower or "micrófono" in lower:
                return [0.10, 0.95, 0.25]
            return [0.0, 0.0, 1.0]

        async def mock_request(url: str, headers: dict, payload: dict):
            if url.endswith(":batchEmbedContents"):
                reqs = payload.get("requests", [])
                return 200, {
                    "embeddings": [
                        {"values": fake_vec(r["content"]["parts"][0]["text"])}
                        for r in reqs
                    ]
                }
            text = payload["content"]["parts"][0]["text"]
            return 200, {"embedding": {"values": fake_vec(text)}}

        with tempfile.TemporaryDirectory() as tmp_dir:
            cache_path = Path(tmp_dir) / "semantic_cache.json"
            cache = SemanticCache(
                cache_file=cache_path,
                similarity_threshold=SIMILARITY_THRESHOLD,
                api_key="test-key",
                enabled=True,
                request_fn=mock_request,
            )

            faqs = [
                ("¿qué comandos tenés?", "Usá /preguntar, /llamar, /escuchar y /ayuda."),
                ("¿guardás el audio del micrófono?", "No, solo se procesa en memoria."),
            ]
            added = asyncio.run(cache.preload_faqs(faqs))
            self.assertEqual(added, 2)
            self.assertTrue(cache_path.exists())

            # Consulta semánticamente equivalente ("decime cómo usarte") -> hit sin llamar al LLM
            match = asyncio.run(cache.lookup("decime cómo usarte"))
            self.assertIsNotNone(match)
            assert match is not None
            self.assertGreaterEqual(match.similarity, SIMILARITY_THRESHOLD)
            self.assertIn("/preguntar", match.answer)

            # Consulta no relacionada -> miss (debe ir al LLM)
            miss = asyncio.run(cache.lookup("contame un dato sobre júpiter"))
            self.assertIsNone(miss)

            # Guardar nueva interacción y recargar desde disco incluyendo filtrado de entradas corruptas
            stored = asyncio.run(
                cache.store(
                    "contame un dato sobre júpiter",
                    "Júpiter tiene la Gran Mancha Roja.",
                    tags=["astronomia"],
                    metadata={"channel_id": "123"},
                )
            )
            self.assertTrue(stored)

            raw_disk = json.loads(cache_path.read_text(encoding="utf-8"))
            raw_disk["entries"].append({"question": "corrupta", "answer": "x", "embedding": ["nan", None]})
            cache_path.write_text(json.dumps(raw_disk), encoding="utf-8")

            reloaded = SemanticCache(
                cache_file=cache_path,
                api_key="test-key",
                enabled=True,
                request_fn=mock_request,
            )
            self.assertEqual(len(reloaded.entries()), 3)

            # Resiliencia ante JSON totalmente corrupto y error de red
            cache_path.write_text("{json invalido", encoding="utf-8")

            async def failing_request(url: str, headers: dict, payload: dict):
                raise ConnectionError("offline")

            broken = SemanticCache(
                cache_file=cache_path,
                api_key="test-key",
                enabled=True,
                request_fn=failing_request,
            )
            self.assertEqual(broken.entries(), [])
            self.assertIsNone(asyncio.run(broken.lookup("¿qué comandos tenés?")))
            self.assertFalse(asyncio.run(broken.store("nueva pregunta larga", "respuesta")))

    def test_decision_router_rubrics_isolation_and_fallbacks(self) -> None:
        import asyncio

        captured_headers: list[dict[str, str]] = []
        captured_models: list[str] = []

        async def mock_decisions(url: str, headers: dict, payload: dict):
            captured_headers.append(dict(headers))
            captured_models.append(str(payload.get("model")))
            text = payload["input"][0]["text"].casefold()
            if "doble sentido" in text:
                return 200, {
                    "answers": {
                        "categoria": {"choice": "sexual", "confidence": 0.91},
                        "es_sexual": {"noul": 0.92},
                        "es_insulto_indirecto": {"noul": 0.05},
                    }
                }
            if "inteligencia de tostadora" in text:
                return 200, {
                    "answers": {
                        "categoria": {"choice": "insulto", "confidence": 0.88},
                        "es_sexual": {"noul": 0.01},
                        "es_insulto_indirecto": {"noul": 0.90},
                    }
                }
            if "jajaja re piola" in text:
                return 200, {
                    "answers": {
                        "categoria": {"choice": "charla_trivial", "confidence": 0.94},
                        "es_sexual": {"noul": 0.01},
                        "es_insulto_indirecto": {"noul": 0.02},
                    }
                }
            return 200, {
                "answers": {
                    "categoria": {"choice": "pregunta_real", "confidence": 0.93},
                    "es_sexual": {"noul": 0.01},
                    "es_insulto_indirecto": {"noul": 0.01},
                }
            }

        # Aislamiento estricto: usa GEMINI_REACTIONS_API_KEY y no GEMINI_API_KEY
        with patch.dict(
            os.environ,
            {"GEMINI_API_KEY": "main-key-must-not-be-used", "GEMINI_REACTIONS_API_KEY": ""},
            clear=False,
        ):
            no_key_router = DecisionRouter(request_fn=mock_decisions)
            self.assertFalse(no_key_router.is_enabled())
            res = asyncio.run(no_key_router.evaluate("hola"))
            self.assertTrue(res.fallback_used)
            self.assertTrue(res.should_answer)

        with patch.dict(
            os.environ,
            {"GEMINI_API_KEY": "main-key", "GEMINI_REACTIONS_API_KEY": "reactions-isolated-key"},
            clear=False,
        ):
            router = DecisionRouter(rpm_limit=3, request_fn=mock_decisions)
            self.assertTrue(router.is_enabled())

            res_sex = asyncio.run(router.evaluate("un chiste con doble sentido adulto"))
            self.assertTrue(res_sex.is_sexual)
            self.assertFalse(res_sex.should_answer)

            res_insult = asyncio.run(router.evaluate("tenés inteligencia de tostadora"))
            self.assertTrue(res_insult.is_insult)
            self.assertFalse(res_insult.is_sexual)

            res_trivial = asyncio.run(router.evaluate("jajaja re piola"))
            self.assertEqual(res_trivial.category, "charla_trivial")
            self.assertFalse(res_trivial.should_answer)

            # Límite RPM local (3/min) -> fallback seguro sin lanzar excepción
            res_rpm = asyncio.run(router.evaluate("¿qué es un átomo?"))
            self.assertTrue(res_rpm.fallback_used)
            self.assertTrue(res_rpm.should_answer)

        self.assertEqual(len(captured_headers), 3)
        self.assertTrue(all(h["x-goog-api-key"] == "reactions-isolated-key" for h in captured_headers))
        self.assertTrue(all(m == DECISION_MODEL for m in captured_models))

        # HTTP 404 deshabilita router con fallback neutral seguro
        async def not_found_req(url: str, headers: dict, payload: dict):
            return 404, {}

        router_404 = DecisionRouter(api_key="k", enabled=True, request_fn=not_found_req)
        r404 = asyncio.run(router_404.evaluate("¿qué hora es?"))
        self.assertTrue(r404.fallback_used)
        self.assertEqual(r404.reason, "http_404")

    def test_voice_wake_gate_vad_plain_transcribe_and_wake_word(self) -> None:
        import asyncio
        import io
        import struct
        import wave
        from types import SimpleNamespace

        def make_pcm_wav(amplitude: int, frames: int = 800) -> bytes:
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(24_000)
                pcm = struct.pack(f"<{frames}h", *([amplitude if i % 2 == 0 else -amplitude for i in range(frames)]))
                wf.writeframes(pcm)
            return buf.getvalue()

        silent_wav = make_pcm_wav(10)
        loud_wav = make_pcm_wav(2500)
        self.assertLess(compute_wav_rms(silent_wav), 180.0)
        self.assertGreater(compute_wav_rms(loud_wav), 180.0)

        self.assertTrue(contains_wake_word("Che Veida qué hora es"))
        self.assertTrue(contains_wake_word("Oye Beida decime un dato"))
        self.assertTrue(contains_wake_word("Beyda contame algo"))
        self.assertFalse(contains_wake_word("Che Carlos pasame el mate"))
        self.assertEqual(strip_wake_word("Veida, ¿cómo anda todo?"), "¿cómo anda todo?")

        calls: list[str] = []

        async def fake_transcribe_no_wake(**kwargs):
            calls.append(str(kwargs["model"]))
            return SimpleNamespace(text="estábamos hablando del partido de ayer")

        async def fake_transcribe_with_wake(**kwargs):
            calls.append(str(kwargs["model"]))
            return SimpleNamespace(text="Veida, explicame la fotosíntesis")

        gate = VoiceWakeGate(rms_threshold=180.0, enabled=True)

        # Silencio -> corta antes de llamar a gemini-3.5-transcribe
        ok_silent, _, _ = asyncio.run(gate.gate_utterance(fake_transcribe_with_wake, silent_wav))
        self.assertFalse(ok_silent)
        self.assertEqual(calls, [])

        # Audio fuerte sin wake word -> transcribe con gemini-3.5-transcribe y corta sin gastar LLM
        ok_no_wake, transcript_nw, _ = asyncio.run(gate.gate_utterance(fake_transcribe_no_wake, loud_wav))
        self.assertFalse(ok_no_wake)
        self.assertIn("partido", transcript_nw)
        self.assertEqual(calls, [TRANSCRIBE_MODEL])

        # Audio fuerte con wake word -> habilita respuesta
        ok_wake, transcript_w, clean_q = asyncio.run(gate.gate_utterance(fake_transcribe_with_wake, loud_wav))
        self.assertTrue(ok_wake)
        self.assertIn("Veida", transcript_w)
        self.assertEqual(clean_q, "explicame la fotosíntesis")

        # Fallback seguro si transcribe falla (propaga para caer al flujo legacy)
        async def broken_transcribe(**kwargs):
            raise TimeoutError("offline")

        with self.assertRaises(RuntimeError):
            asyncio.run(gate.gate_utterance(broken_transcribe, loud_wav))

    def test_google_search_grounding_triggers_and_config(self) -> None:
        self.assertTrue(should_enable_google_search("decime qué es el efecto Doppler"))
        self.assertTrue(should_enable_google_search("decime que es la materia oscura"))
        self.assertTrue(should_enable_google_search("busca el clima actual en Córdoba"))
        self.assertTrue(should_enable_google_search("Buscá cotización del dólar hoy"))
        self.assertTrue(should_enable_google_search("investigá quién ganó el mundial"))
        self.assertTrue(should_enable_google_search("investiga la historia de Linux"))

        # Consultas normales NO activan tools=[{"google_search": {}}]
        self.assertFalse(should_enable_google_search("contame un chiste"))
        self.assertFalse(should_enable_google_search("¿cómo hago una función en Python?"))
        self.assertFalse(should_enable_google_search("hola qué tal"))

        cfg_no_search = build_generate_config(
            system_instruction="sys",
            max_output_tokens=100,
            enable_search=False,
        )
        cfg_search = build_generate_config(
            system_instruction="sys",
            max_output_tokens=100,
            enable_search=True,
        )
        tools_no_search = cfg_no_search.get("tools") if isinstance(cfg_no_search, dict) else getattr(cfg_no_search, "tools", None)
        tools_search = cfg_search.get("tools") if isinstance(cfg_search, dict) else getattr(cfg_search, "tools", None)
        self.assertIsNone(tools_no_search)
        self.assertEqual(tools_search, [{"google_search": {}}])

    def test_image_attachments_filtering_limits_and_fallback(self) -> None:
        import asyncio
        from types import SimpleNamespace

        async def _ok_png():
            return b"\x89PNG\r\n\x1a\nfake"

        async def _ok_webp():
            return b"RIFFxxxxWEBP"

        async def _fail_read():
            raise OSError("network")

        attachments = [
            SimpleNamespace(content_type="text/plain", filename="notes.txt", size=100, read=_ok_png),
            SimpleNamespace(content_type="image/png", filename="big.png", size=MAX_ATTACHMENT_BYTES + 1, read=_ok_png),
            SimpleNamespace(content_type="image/png", filename="ok.png", size=16, read=_ok_png),
            SimpleNamespace(content_type="", filename="photo.webp", size=12, read=_ok_webp),
            SimpleNamespace(content_type="image/jpeg", filename="broken.jpg", size=50, read=_fail_read, url=""),
        ]

        collected = asyncio.run(collect_message_images(attachments))
        self.assertEqual(len(collected), 2)
        self.assertEqual(collected[0][1], "image/png")
        self.assertEqual(collected[1][1], "image/webp")

        parts = build_image_parts(collected)
        self.assertEqual(len(parts), 2)


if __name__ == "__main__":
    unittest.main()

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
        calculate_cosine_similarity,
        get_embedding,
        load_cache,
        lookup_cached_response,
        save_interaction,
    )
    from discord_bot.decision_router import (
        DECISION_MODEL,
        DecisionRouter,
        classify_message,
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
    from discord_bot import ai as _ai_mod
    from discord_bot.ai import AnswerService
    from discord_bot.api_keys import (
        DEFAULT_DAILY_KEY_COOLDOWN_SECONDS,
        DEFAULT_KEY_COOLDOWN_SECONDS,
        KeyPool,
        collect_backup_keys,
        resolve_scope_keys,
    )
    from discord_bot.free_tier_creative import (
        render_fallback_art_png,
        render_storyboard_gif,
        synthesize_music_wav,
    )
    from discord_bot.free_tier_apis import (
        LIVE_MODEL,
        LIVE_TRANSLATE_MODEL,
        MULTI_SPEAKER_TTS_MODEL,
        THINKING_MODEL,
        FreeTierGeminiApis,
        extract_grounding_links,
        is_safe_public_url,
        normalize_language_code,
        parse_dueto_lines,
        resolve_audio_mime_type,
        wav_bytes_to_pcm16_16k,
    )
except ModuleNotFoundError:
    import types as _py_types

    def _load_module(name: str, file_path: Path):
        spec = importlib.util.spec_from_file_location(name, file_path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module

    if "google.genai" not in sys.modules:
        _google_pkg = sys.modules.setdefault("google", _py_types.ModuleType("google"))
        _genai_mod = _py_types.ModuleType("google.genai")
        _genai_errors = _py_types.ModuleType("google.genai.errors")
        _genai_types = _py_types.ModuleType("google.genai.types")

        class _FakeAPIError(Exception):
            def __init__(self, code=500, status=None, message="api error") -> None:
                super().__init__(message)
                self.code = code
                self.status = status

        class _FakeNamespaceObj:
            def __init__(self, **kwargs) -> None:
                self.__dict__.update(kwargs)

        _genai_errors.APIError = _FakeAPIError  # type: ignore[attr-defined]
        _genai_types.GenerateContentConfig = lambda **kw: dict(kw)  # type: ignore[attr-defined]
        _genai_types.ThinkingConfig = lambda **kw: dict(kw)  # type: ignore[attr-defined]
        _genai_types.Content = lambda **kw: _FakeNamespaceObj(**kw)  # type: ignore[attr-defined]
        _genai_types.Part = _py_types.SimpleNamespace(  # type: ignore[attr-defined]
            from_text=staticmethod(lambda text="": {"text": text}),
            from_bytes=staticmethod(lambda data=b"", mime_type="": {"inline_data": {"data": data, "mime_type": mime_type}}),
        )
        _genai_mod.Client = object  # type: ignore[attr-defined]
        _genai_mod.errors = _genai_errors  # type: ignore[attr-defined]
        _genai_mod.types = _genai_types  # type: ignore[attr-defined]
        _google_pkg.genai = _genai_mod  # type: ignore[attr-defined]
        sys.modules["google.genai"] = _genai_mod
        sys.modules["google.genai.errors"] = _genai_errors
        sys.modules["google.genai.types"] = _genai_types

    _pkg = _py_types.ModuleType("discord_bot")
    _pkg.__path__ = [str(SRC_DIR / "discord_bot")]
    sys.modules.setdefault("discord_bot", _pkg)

    _lock_mod = _load_module("discord_bot.instance_lock", SRC_DIR / "discord_bot" / "instance_lock.py")
    _quota_mod = _load_module("discord_bot.quota", SRC_DIR / "discord_bot" / "quota.py")
    _filter_mod = _load_module("discord_bot.content_filter", SRC_DIR / "discord_bot" / "content_filter.py")
    _canned_mod = _load_module("discord_bot.canned_responses", SRC_DIR / "discord_bot" / "canned_responses.py")
    _presence_mod = _load_module("discord_bot.presence_audio", SRC_DIR / "discord_bot" / "presence_audio.py")
    _query_mod = _load_module("discord_bot.query_parser", SRC_DIR / "discord_bot" / "query_parser.py")
    _reactions_mod = _load_module("discord_bot.reactions", SRC_DIR / "discord_bot" / "reactions.py")
    _semantic_mod = _load_module("discord_bot.semantic_cache", SRC_DIR / "discord_bot" / "semantic_cache.py")
    _decision_mod = _load_module("discord_bot.decision_router", SRC_DIR / "discord_bot" / "decision_router.py")
    _wake_mod = _load_module("discord_bot.voice_wake_detector", SRC_DIR / "discord_bot" / "voice_wake_detector.py")
    _tools_mod = _load_module("discord_bot.gemini_tools", SRC_DIR / "discord_bot" / "gemini_tools.py")
    _images_mod = _load_module("discord_bot.image_attachments", SRC_DIR / "discord_bot" / "image_attachments.py")
    _keys_mod = _load_module("discord_bot.api_keys", SRC_DIR / "discord_bot" / "api_keys.py")
    _ai_mod = _load_module("discord_bot.ai", SRC_DIR / "discord_bot" / "ai.py")
    _creative_mod = _load_module("discord_bot.free_tier_creative", SRC_DIR / "discord_bot" / "free_tier_creative.py")
    _free_mod = _load_module("discord_bot.free_tier_apis", SRC_DIR / "discord_bot" / "free_tier_apis.py")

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
    calculate_cosine_similarity = _semantic_mod.calculate_cosine_similarity
    get_embedding = _semantic_mod.get_embedding
    load_cache = _semantic_mod.load_cache
    lookup_cached_response = _semantic_mod.lookup_cached_response
    save_interaction = _semantic_mod.save_interaction
    DECISION_MODEL = _decision_mod.DECISION_MODEL
    DecisionRouter = _decision_mod.DecisionRouter
    classify_message = _decision_mod.classify_message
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
    DEFAULT_DAILY_KEY_COOLDOWN_SECONDS = _keys_mod.DEFAULT_DAILY_KEY_COOLDOWN_SECONDS
    DEFAULT_KEY_COOLDOWN_SECONDS = _keys_mod.DEFAULT_KEY_COOLDOWN_SECONDS
    KeyPool = _keys_mod.KeyPool
    collect_backup_keys = _keys_mod.collect_backup_keys
    resolve_scope_keys = _keys_mod.resolve_scope_keys
    AnswerService = _ai_mod.AnswerService
    LIVE_MODEL = _free_mod.LIVE_MODEL
    LIVE_TRANSLATE_MODEL = _free_mod.LIVE_TRANSLATE_MODEL
    MULTI_SPEAKER_TTS_MODEL = _free_mod.MULTI_SPEAKER_TTS_MODEL
    THINKING_MODEL = _free_mod.THINKING_MODEL
    FreeTierGeminiApis = _free_mod.FreeTierGeminiApis
    extract_grounding_links = _free_mod.extract_grounding_links
    is_safe_public_url = _free_mod.is_safe_public_url
    normalize_language_code = _free_mod.normalize_language_code
    parse_dueto_lines = _free_mod.parse_dueto_lines
    resolve_audio_mime_type = _free_mod.resolve_audio_mime_type
    wav_bytes_to_pcm16_16k = _free_mod.wav_bytes_to_pcm16_16k
    render_fallback_art_png = _creative_mod.render_fallback_art_png
    render_storyboard_gif = _creative_mod.render_storyboard_gif
    synthesize_music_wav = _creative_mod.synthesize_music_wav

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

            # Funciones top-level: get_embedding, calculate_cosine_similarity, save_interaction, load_cache, lookup_cached_response
            fn_cache_path = Path(tmp_dir) / "fn_cache.json"
            self.assertEqual(load_cache(fn_cache_path), [])
            vec = asyncio.run(
                get_embedding("¿qué comandos tenés?", api_key="test-key", request_fn=mock_request)
            )
            self.assertIsNotNone(vec)
            assert vec is not None
            self.assertAlmostEqual(calculate_cosine_similarity(vec, vec), 1.0, places=5)
            self.assertEqual(calculate_cosine_similarity([1.0, 0.0], [0.0, 1.0]), 0.0)
            self.assertTrue(
                asyncio.run(
                    save_interaction(
                        "¿qué comandos tenés?",
                        "Usá /preguntar o /ayuda.",
                        cache_file=fn_cache_path,
                        api_key="test-key",
                        request_fn=mock_request,
                    )
                )
            )
            loaded_entries = load_cache(fn_cache_path)
            self.assertEqual(len(loaded_entries), 1)
            self.assertEqual(loaded_entries[0]["answer"], "Usá /preguntar o /ayuda.")
            hook_hit = asyncio.run(
                lookup_cached_response(
                    "decime cómo usarte",
                    cache_file=fn_cache_path,
                    threshold=SIMILARITY_THRESHOLD,
                    api_key="test-key",
                    request_fn=mock_request,
                )
            )
            self.assertEqual(hook_hit, "Usá /preguntar o /ayuda.")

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
            self.assertEqual(res_sex.intent, "sexual")
            self.assertFalse(res_sex.should_answer)

            res_insult = asyncio.run(router.evaluate("tenés inteligencia de tostadora"))
            self.assertTrue(res_insult.is_insult)
            self.assertEqual(res_insult.intent, "insult")
            self.assertFalse(res_insult.is_sexual)

            res_trivial = asyncio.run(router.evaluate("jajaja re piola"))
            self.assertEqual(res_trivial.category, "charla_trivial")
            self.assertEqual(res_trivial.intent, "trivial")
            self.assertFalse(res_trivial.should_answer)

            # Límite RPM local (3/min) -> fallback seguro sin lanzar excepción
            res_rpm = asyncio.run(router.evaluate("¿qué es un átomo?"))
            self.assertTrue(res_rpm.fallback_used)
            self.assertEqual(res_rpm.intent, "question")
            self.assertTrue(res_rpm.should_answer)

        self.assertEqual(len(captured_headers), 3)
        self.assertTrue(all(h["x-goog-api-key"] == "reactions-isolated-key" for h in captured_headers))
        self.assertTrue(all(m == DECISION_MODEL for m in captured_models))

        direct_res = asyncio.run(
            classify_message("¿qué es la fotosíntesis?", api_key="reactions-isolated-key", request_fn=mock_decisions)
        )
        self.assertEqual(direct_res.intent, "question")
        self.assertTrue(direct_res.should_answer)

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

        # Silencio -> corta antes de llamar al modelo de transcripción
        ok_silent, _, _ = asyncio.run(gate.gate_utterance(fake_transcribe_with_wake, silent_wav))
        self.assertFalse(ok_silent)
        self.assertEqual(calls, [])

        # Audio fuerte sin wake word -> transcribe con gemini-3.1-flash-lite y corta sin gastar LLM
        self.assertEqual(TRANSCRIBE_MODEL, "gemini-3.1-flash-lite")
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

    def test_free_tier_apis_live_grounding_thinking_transcribe_and_dueto(self) -> None:
        import asyncio
        import io
        import struct
        import wave
        from types import SimpleNamespace

        # 1. Validación de URLs públicas (bloquea localhost / IPs privadas)
        self.assertTrue(is_safe_public_url("https://docs.python.org/3/")[0])
        self.assertFalse(is_safe_public_url("http://127.0.0.1:8080/admin")[0])
        self.assertFalse(is_safe_public_url("http://localhost/secret")[0])
        self.assertFalse(is_safe_public_url("ftp://example.com/file")[0])

        self.assertEqual(normalize_language_code("Inglés"), "en")
        self.assertEqual(normalize_language_code("pt-br"), "pt-br")
        self.assertEqual(resolve_audio_mime_type(SimpleNamespace(content_type="audio/ogg", filename="nota.ogg")), "audio/ogg")

        # 2. Conversión WAV -> 16kHz PCM para Live API
        wav_buf = io.BytesIO()
        with wave.open(wav_buf, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(48_000)
            wf.writeframes(struct.pack("<" + "h" * 96, *([1000] * 96)))
        pcm_16k = wav_bytes_to_pcm16_16k(wav_buf.getvalue())
        self.assertIsNotNone(pcm_16k)
        assert pcm_16k is not None
        self.assertGreater(len(pcm_16k), 0)

        # 3. Extracción de enlaces de grounding y líneas de dueto
        fake_resp = SimpleNamespace(
            candidates=[
                SimpleNamespace(
                    grounding_metadata=SimpleNamespace(
                        grounding_chunks=[
                            SimpleNamespace(web=SimpleNamespace(title="Python", uri="https://python.org")),
                            SimpleNamespace(maps=SimpleNamespace(title="Café Central", uri="https://maps.google.com/?q=1")),
                        ]
                    )
                )
            ]
        )
        self.assertEqual(extract_grounding_links(fake_resp, kind="web"), [("Python", "https://python.org")])
        self.assertEqual(extract_grounding_links(fake_resp, kind="maps"), [("Café Central", "https://maps.google.com/?q=1")])
        parsed_dueto = parse_dueto_lines("Veida: Qué pregunta elemental.\nCopiloto: |yeah| Totalmente.")
        self.assertEqual(len(parsed_dueto), 2)

        # 4. Flujos async completos con FreeTierGeminiApis y QuotaTracker gratuito
        recorded_models: list[str] = []
        recorded_live_models: list[str] = []

        class FakeLiveSession:
            def __init__(self, model_name: str) -> None:
                self.model_name = model_name

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def send_client_content(self, **kwargs):
                return None

            async def send_realtime_input(self, **kwargs):
                return None

            async def receive(self):
                text_out = "Translated audio" if self.model_name == LIVE_TRANSLATE_MODEL else "Respuesta desde Live."
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        output_transcription=SimpleNamespace(text=text_out),
                        model_turn=SimpleNamespace(
                            parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"\x01\x00\x02\x00", mime_type="audio/pcm"), text=None)]
                        ),
                        turn_complete=True,
                    )
                )

        class FakeModels:
            async def generate_content(self, **kwargs):
                model_name = str(kwargs["model"])
                recorded_models.append(model_name)
                if model_name == MULTI_SPEAKER_TTS_MODEL:
                    # Devuelve WAV RIFF válido
                    return SimpleNamespace(
                        candidates=[
                            SimpleNamespace(
                                content=SimpleNamespace(
                                    parts=[
                                        SimpleNamespace(
                                            inline_data=SimpleNamespace(
                                                data=generate_synthetic_masculine_announcement_wav(),
                                                mime_type="audio/wav",
                                            )
                                        )
                                    ]
                                )
                            )
                        ]
                    )
                if "Veida:" in str(kwargs.get("contents", "")) or "Veida:" in str(kwargs):
                    return SimpleNamespace(text="Veida: Humanos predecibles.\nCopiloto: <breath> Y con poco café.")
                return SimpleNamespace(
                    text="Resultado verificado.",
                    candidates=[
                        SimpleNamespace(
                            grounding_metadata=SimpleNamespace(
                                grounding_chunks=[
                                    SimpleNamespace(web=SimpleNamespace(title="Fuente", uri="https://example.org")),
                                    SimpleNamespace(maps=SimpleNamespace(title="Lugar", uri="https://maps.google.com/?q=2")),
                                ]
                            )
                        )
                    ],
                )

        class FakeLiveConnector:
            def connect(self, *, model: str, config: dict):
                recorded_live_models.append(model)
                return FakeLiveSession(model)

        fake_client = SimpleNamespace(
            aio=SimpleNamespace(
                models=FakeModels(),
                live=FakeLiveConnector(),
            )
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = QuotaTracker(
                quota_file=Path(tmp_dir) / "quota.json",
                text_limit=15,
                tts_limit=5,
                text_rpm_limit=20,
                tts_rpm_limit=20,
                text_interval_seconds=0.0,
                tts_interval_seconds=0.0,
                now_fn=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=PACIFIC_TZ),
            )

            async def no_sleep(_s: float) -> None:
                return None

            service = AnswerService(quota_tracker=tracker, sleep_fn=no_sleep)
            service._client = fake_client  # type: ignore[assignment]
            apis = FreeTierGeminiApis(service)

            # /live
            live_txt, live_wav, live_ok = asyncio.run(apis.live_voice_chat("Hola Live"))
            self.assertTrue(live_ok)
            self.assertIn("Live", live_txt)
            self.assertEqual(live_wav[:4], b"RIFF")

            # /traducirvoz con audio WAV -> gemini-3.5-live-translate-preview
            tr_txt, tr_wav, tr_ok = asyncio.run(
                apis.translate_live_or_text(
                    target_lang="en",
                    audio_bytes=wav_buf.getvalue(),
                    audio_mime="audio/wav",
                )
            )
            self.assertTrue(tr_ok)
            self.assertEqual(tr_txt, "Translated audio")
            self.assertEqual(tr_wav[:4], b"RIFF")
            self.assertIn(LIVE_MODEL, recorded_live_models)
            self.assertIn(LIVE_TRANSLATE_MODEL, recorded_live_models)

            # /buscar, /analizarurl, /mapa, /pensar, /transcribir
            web_res = asyncio.run(apis.search_web("clima hoy"))
            self.assertIn("https://example.org", web_res)
            url_res = asyncio.run(apis.analyze_url("https://example.org"))
            self.assertIn("Resultado verificado", url_res)
            maps_res = asyncio.run(apis.search_maps("café en Buenos Aires"))
            self.assertIn("https://maps.google.com/?q=2", maps_res)
            think_res = asyncio.run(apis.deep_think("demuestra por qué 2+2=4"))
            self.assertIn("Resultado verificado", think_res)
            self.assertIn(THINKING_MODEL, recorded_models)
            tr_audio = asyncio.run(apis.transcribe_audio_attachment(b"oggbytes", "audio/ogg"))
            self.assertIn("Resultado verificado", tr_audio)
            self.assertIn(TRANSCRIBE_MODEL, recorded_models)

            # /dueto -> texto + gemini-3.8-flash-tts
            dueto_txt, dueto_wav, dueto_ok = asyncio.run(apis.generate_dueto("el lunes a la mañana"))
            self.assertTrue(dueto_ok)
            self.assertIn("**Veida:**", dueto_txt)
            self.assertEqual(dueto_wav[:4], b"RIFF")
            self.assertIn(MULTI_SPEAKER_TTS_MODEL, recorded_models)

            snap = tracker.snapshot()
            self.assertEqual(snap["text"], 8)
            self.assertEqual(snap["tts"], 1)

    def test_api_key_pool_scope_priority_and_backup_rotation(self) -> None:
        env = {
            "GEMINI_API_KEY": "main-key",
            "GEMINI_LIVE_API_KEY": "live-key",
            "GEMINI_TOOLS_API_KEY": "tools-key",
            "GEMINI_TTS_API_KEY": "tts-key",
            "GEMINI_TRANSCRIBE_API_KEY": "transcribe-key",
            "GEMINI_EMBEDDING_API_KEY": "embed-key",
            "GEMINI_REACTIONS_API_KEY": "reactions-key",
            "GEMINI_BACKUP_API_KEYS": "backup-a, main-key, backup-b",
            "GEMINI_API_KEY_2": "backup-2",
            "GEMINI_API_KEY_3": "backup-b",
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                collect_backup_keys(),
                ["backup-a", "main-key", "backup-b", "backup-2"],
            )
            self.assertEqual(
                resolve_scope_keys("live"),
                ["live-key", "main-key", "backup-a", "backup-b", "backup-2"],
            )
            self.assertEqual(
                resolve_scope_keys("tools"),
                ["tools-key", "main-key", "backup-a", "backup-b", "backup-2"],
            )
            self.assertEqual(resolve_scope_keys("reactions"), ["reactions-key"])

            now = 100.0
            pool = KeyPool(monotonic_fn=lambda: now)
            self.assertEqual(pool.active_key("live"), "live-key")

            # 429 por minuto -> cooldown corto y rotación inmediata a main-key
            rpm_dur = pool.mark_rate_limited("live-key", error_text="429 Too Many Requests")
            self.assertEqual(rpm_dur, DEFAULT_KEY_COOLDOWN_SECONDS)
            self.assertEqual(pool.active_key("live"), "main-key")

            # RPD / cuota diaria -> cooldown largo (1 hora) y rotación a backup-a
            daily_dur = pool.mark_rate_limited("main-key", error_text="You exceeded your current quota per day")
            self.assertEqual(daily_dur, DEFAULT_DAILY_KEY_COOLDOWN_SECONDS)
            self.assertEqual(pool.active_key("live"), "backup-a")

            # Pasan 70s -> vence el cooldown RPM de live-key pero main-key sigue en cooldown diario
            now += 70.0
            self.assertEqual(pool.active_key("live"), "live-key")
            self.assertNotIn("main-key", pool.candidate_keys("live")[:2])

    def test_answer_service_and_free_tier_apis_rotate_keys_on_429(self) -> None:
        import asyncio
        from types import SimpleNamespace

        class _FakeQuotaApiError(_ai_mod.errors.APIError):
            def __init__(self, code: int, message: str) -> None:
                Exception.__init__(self, message)
                self.code = code
                self.status = "RESOURCE_EXHAUSTED"
                self.message = message

        called_keys: list[str] = []
        live_called_keys: list[str] = []

        class _FakeLiveSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def send_client_content(self, **kwargs):
                return None

            async def receive(self):
                yield SimpleNamespace(
                    server_content=SimpleNamespace(
                        output_transcription=SimpleNamespace(text="Live con backup OK."),
                        model_turn=SimpleNamespace(
                            parts=[SimpleNamespace(inline_data=SimpleNamespace(data=b"\x01\x00\x02\x00", mime_type="audio/pcm"), text=None)]
                        ),
                        turn_complete=True,
                    )
                )

        def client_factory(api_key: str):
            class _Models:
                async def generate_content(self, **kwargs):
                    called_keys.append(api_key)
                    if api_key == "tools-key-1":
                        raise _FakeQuotaApiError(429, "429 RESOURCE_EXHAUSTED")
                    return SimpleNamespace(text="Respondido con clave de respaldo")

            class _Live:
                def connect(self, *, model: str, config: dict):
                    live_called_keys.append(api_key)
                    if api_key == "live-key-1":
                        raise RuntimeError("429 RESOURCE_EXHAUSTED: quota")
                    return _FakeLiveSession()

            return SimpleNamespace(aio=SimpleNamespace(models=_Models(), live=_Live()))

        env = {
            "GEMINI_API_KEY": "main-backup-key",
            "GEMINI_TOOLS_API_KEY": "tools-key-1",
            "GEMINI_LIVE_API_KEY": "live-key-1",
            "GEMINI_API_KEY_2": "extra-backup-key",
        }
        with tempfile.TemporaryDirectory() as tmp_dir, patch.dict(os.environ, env, clear=True):
            tracker = QuotaTracker(
                quota_file=Path(tmp_dir) / "quota.json",
                text_limit=20,
                tts_limit=10,
                text_rpm_limit=20,
                tts_rpm_limit=20,
                text_interval_seconds=0.0,
                tts_interval_seconds=0.0,
                now_fn=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=PACIFIC_TZ),
            )

            async def no_sleep(_s: float) -> None:
                return None

            pool = KeyPool()
            service = AnswerService(quota_tracker=tracker, key_pool=pool, sleep_fn=no_sleep)
            with patch.object(service, "_get_client_for_key", side_effect=client_factory):
                # 1. _generate_content_with_retry rota de tools-key-1 (429) a main-backup-key
                resp = asyncio.run(
                    service._generate_content_with_retry(
                        _scope="tools",
                        model=service.model,
                        contents="hola",
                    )
                )
                self.assertEqual(resp.text, "Respondido con clave de respaldo")
                self.assertEqual(called_keys, ["tools-key-1", "main-backup-key"])

                # 2. FreeTierGeminiApis.live_voice_chat rota de live-key-1 (429) a main-backup-key
                apis = FreeTierGeminiApis(service)
                live_txt, live_wav, live_ok = asyncio.run(apis.live_voice_chat("Probando backup"))
                self.assertTrue(live_ok)
                self.assertIn("backup OK", live_txt)
                self.assertEqual(live_wav[:4], b"RIFF")
                self.assertEqual(live_called_keys, ["live-key-1", "main-backup-key"])

    def test_free_tier_creative_alternatives_for_paid_features(self) -> None:
        import asyncio
        import io
        import wave
        from types import SimpleNamespace

        # 1. Validación binaria de renderers locales sin dependencias externas
        png_bytes = render_fallback_art_png("nebulosa azul", width=64, height=40)
        self.assertEqual(png_bytes[:8], b"\x89PNG\r\n\x1a\n")
        self.assertIn(b"IEND", png_bytes)

        wav_music = synthesize_music_wav([("C4", 0.5), ("E4", 0.5), ("G4", 1.0)], bpm=140)
        self.assertEqual(wav_music[:4], b"RIFF")
        self.assertEqual(wav_music[8:12], b"WAVE")
        with wave.open(io.BytesIO(wav_music), "rb") as wf:
            self.assertEqual(wf.getnchannels(), 1)
            self.assertGreater(wf.getnframes(), 0)

        gif_bytes = render_storyboard_gif(4, palette_hex=["#111827", "#38BDF8", "#F472B6"], width=64, height=36)
        self.assertEqual(gif_bytes[:6], b"GIF89a")
        self.assertEqual(gif_bytes[-1:], b"\x3b")

        # 2. Flujo completo de /dibujar, /musica, /animar, /mundo, /resolver y /investigar usando SOLO capa gratuita
        used_models: list[str] = []
        used_tools: list[object] = []

        class FakeModels:
            async def generate_content(self, **kwargs):
                model_name = str(kwargs["model"])
                used_models.append(model_name)
                cfg = kwargs.get("config")
                tools = cfg.get("tools") if isinstance(cfg, dict) else getattr(cfg, "tools", None)
                if tools is not None:
                    used_tools.append(tools)

                prompt_text = str(kwargs.get("contents", "")).casefold()
                if "melodía original" in prompt_text:
                    return SimpleNamespace(
                        text=json.dumps(
                            {
                                "title": "Oda al Servidor Gratuito",
                                "bpm": 128,
                                "mood": "Synthwave irónico",
                                "chords": "Am - F - C - G",
                                "lyrics": "Cinco RPM y sigo en pie.",
                                "notes": [["A4", 0.5], ["C5", 0.5], ["E5", 1.0]],
                            }
                        )
                    )
                if "storyboard animado" in prompt_text:
                    return SimpleNamespace(
                        text=json.dumps(
                            {
                                "title": "Órbita Libre",
                                "motion": "orbit",
                                "palette_hex": ["#0F172A", "#22D3EE", "#F472B6"],
                                "scenes": ["Inicio orbital", "Destello azul", "Giro final", "Silencio"],
                            }
                        )
                    )
                if "director de un mundo" in prompt_text:
                    return SimpleNamespace(
                        text=json.dumps(
                            {
                                "location": "Puente de Mando",
                                "hp": 95,
                                "inventory": ["Lámpara de plasma", "Tarjeta de acceso"],
                                "narrative": "Abres la compuerta y el reactor zumba estable.",
                                "choices": ["Revisar consola", "Seguir al hangar", "Escanear"],
                            }
                        )
                    )
                if "dibuja" in prompt_text or "imagen png" in prompt_text:
                    return SimpleNamespace(
                        text="Gráfico generado sin gastar un centavo en Nano Banana.",
                        candidates=[
                            SimpleNamespace(
                                content=SimpleNamespace(
                                    parts=[
                                        SimpleNamespace(
                                            inline_data=SimpleNamespace(
                                                data=png_bytes,
                                                mime_type="image/png",
                                            )
                                        )
                                    ]
                                )
                            )
                        ],
                    )
                return SimpleNamespace(
                    text="Resultado verificado gratuitamente.",
                    candidates=[
                        SimpleNamespace(
                            grounding_metadata=SimpleNamespace(
                                grounding_chunks=[
                                    SimpleNamespace(web=SimpleNamespace(title="Doc Oficial", uri="https://ai.google.dev"))
                                ]
                            )
                        )
                    ],
                )

        fake_client = SimpleNamespace(aio=SimpleNamespace(models=FakeModels(), live=None))

        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = QuotaTracker(
                quota_file=Path(tmp_dir) / "quota.json",
                text_limit=20,
                tts_limit=10,
                text_rpm_limit=20,
                tts_rpm_limit=20,
                text_interval_seconds=0.0,
                tts_interval_seconds=0.0,
                now_fn=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=PACIFIC_TZ),
            )

            async def no_sleep(_s: float) -> None:
                return None

            service = AnswerService(quota_tracker=tracker, sleep_fn=no_sleep)
            service._client = fake_client  # type: ignore[assignment]
            apis = FreeTierGeminiApis(service)

            # /dibujar
            draw_txt, draw_bytes, draw_ext = asyncio.run(apis.draw_image_free("espiral de fibonacci"))
            self.assertEqual(draw_ext, "png")
            self.assertEqual(draw_bytes[:8], b"\x89PNG\r\n\x1a\n")
            self.assertIn("Nano Banana", draw_txt)

            # /musica
            mus_txt, mus_wav, mus_ok = asyncio.run(apis.compose_music_free("synthwave espacial"))
            self.assertTrue(mus_ok)
            self.assertIn("Oda al Servidor Gratuito", mus_txt)
            self.assertEqual(mus_wav[:4], b"RIFF")

            # /animar
            ani_txt, ani_gif, ani_ok = asyncio.run(apis.animate_storyboard_free("estación espacial"))
            self.assertTrue(ani_ok)
            self.assertIn("Órbita Libre", ani_txt)
            self.assertEqual(ani_gif[:6], b"GIF89a")

            # /mundo (turno + reinicio)
            w_txt = asyncio.run(apis.play_world_turn(channel_id=10, user_id=20, action="abrir compuerta", user_name="Ana"))
            self.assertIn("Puente de Mando", w_txt)
            self.assertIn("95/100", w_txt)
            reset_txt = asyncio.run(apis.play_world_turn(channel_id=10, user_id=20, action="reiniciar", user_name="Ana"))
            self.assertIn("Mundo reiniciado", reset_txt)

            # /resolver y /investigar
            pro_txt = asyncio.run(apis.solve_pro_free("calcula los primeros 5 primos"))
            self.assertIn("Resultado verificado", pro_txt)
            res_txt = asyncio.run(apis.research_topic_free("estado de python 3.13"))
            self.assertIn("https://ai.google.dev", res_txt)

            # Verifica que NUNCA se usó ningún modelo de pago
            paid_prefixes = ("gemini-3.1-flash-lite-image", "gemini-nano-banana", "gemini-3-pro-image", "lyria-", "gemini-omni-", "genie-", "gemini-4-carbon", "gemini-4-neon", "gemini-4-argon", "deep-research", "antigravity")
            for used in used_models:
                self.assertFalse(any(used.startswith(p) for p in paid_prefixes), f"Paid model used: {used}")
            self.assertIn([{"code_execution": {}}], used_tools)
            self.assertIn([{"google_search": {}}, {"url_context": {}}], used_tools)

    def test_answer_audio_result_and_synthesize_speech_fallbacks(self) -> None:
        import asyncio
        import io
        import wave
        from types import SimpleNamespace

        ensure_tts_wav = _ai_mod.ensure_tts_wav
        TTS_MODEL = _ai_mod.TTS_MODEL
        FALLBACK_TTS_MODEL = _ai_mod.FALLBACK_TTS_MODEL
        TTS_VOICE = _ai_mod.TTS_VOICE

        # 1. ensure_tts_wav soporta audio/l16 y audio/pcm y rechaza audio/ogg
        wav_pcm = ensure_tts_wav(b"\x01\x00\x02\x00" * 10, "audio/pcm;rate=24000")
        self.assertEqual(wav_pcm[:4], b"RIFF")
        self.assertEqual(wav_pcm[8:12], b"WAVE")
        with wave.open(io.BytesIO(wav_pcm), "rb") as wf:
            self.assertEqual(wf.getframerate(), 24000)
        with self.assertRaises(RuntimeError):
            ensure_tts_wav(b"ogg", "audio/ogg")

        class _ClientErr(_ai_mod.errors.APIError):
            def __init__(self, code: int, status: str, message: str) -> None:
                Exception.__init__(self, message)
                self.code = code
                self.status = status
                self.message = message

        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = QuotaTracker(
                quota_file=Path(tmp_dir) / "quota.json",
                text_limit=10,
                tts_limit=10,
                text_rpm_limit=20,
                tts_rpm_limit=20,
                text_interval_seconds=0.0,
                tts_interval_seconds=0.0,
                now_fn=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=PACIFIC_TZ),
            )

            async def no_sleep(_s: float) -> None:
                return None

            tts_calls: list[dict[str, object]] = []

            # 2. answer_audio_result no lanza NameError en canned_voice y devuelve respuestas limpias
            audio_answers = iter(
                [
                    SimpleNamespace(text='{"transcript":"Veida, hola","answer":"Respuesta larga"}'),
                    SimpleNamespace(text='{"transcript":"Veida, ¿qué es la gravedad?","answer":"Una fuerza fundamental."}'),
                ]
            )

            class _FakeModels:
                async def generate_content(self, **kwargs):
                    model = str(kwargs["model"])
                    if model in {TTS_MODEL, FALLBACK_TTS_MODEL}:
                        tts_calls.append(kwargs)
                        parts = kwargs["contents"][0]["parts"]  # type: ignore[index]
                        if model == TTS_MODEL and "speech_metadata" in parts[0]:
                            raise ValueError("speech_metadata unsupported in Part")
                        if model == TTS_MODEL:
                            raise _ClientErr(404, "NOT_FOUND", "lite tts unavailable")
                        return SimpleNamespace(
                            candidates=[
                                SimpleNamespace(
                                    content=SimpleNamespace(
                                        parts=[
                                            SimpleNamespace(
                                                inline_data=SimpleNamespace(
                                                    data=b"\x01\x00\x02\x00" * 40,
                                                    mime_type="audio/pcm;rate=24000",
                                                )
                                            )
                                        ]
                                    )
                                )
                            ]
                        )
                    return next(audio_answers)

            service = AnswerService(quota_tracker=tracker, sleep_fn=no_sleep)
            service._client = SimpleNamespace(  # type: ignore[assignment]
                aio=SimpleNamespace(models=_FakeModels(), aclose=no_sleep)
            )

            canned_text, canned_ok = asyncio.run(
                service.answer_audio_result(1, 2, b"RIFFfake")
            )
            self.assertTrue(canned_ok)
            self.assertIn("presupuesto gratuito", canned_text.lower())

            service._last_request.clear()
            gen_text, gen_ok = asyncio.run(
                service.answer_audio_result(1, 2, b"RIFFfake")
            )
            self.assertTrue(gen_ok)
            self.assertEqual(gen_text, "Una fuerza fundamental.")

            # 3. synthesize_speech usa prebuilt_voice_config y cae a fallback_tts_model limpio si falla el primario
            wav_out = asyncio.run(service.synthesize_speech(gen_text))
            self.assertEqual(wav_out[:4], b"RIFF")
            self.assertEqual(wav_out[8:12], b"WAVE")
            self.assertGreaterEqual(len(tts_calls), 3)
            for call in tts_calls:
                voice_cfg = call["config"]["speech_config"]["voice_config"]  # type: ignore[index]
                self.assertEqual(voice_cfg["prebuilt_voice_config"]["voice_name"], TTS_VOICE)
                self.assertNotIn("voice", voice_cfg)
            self.assertEqual(tts_calls[-1]["model"], FALLBACK_TTS_MODEL)
            self.assertEqual(tracker.snapshot()["tts"], 1)

            # 4. Errores 503 siguen propagándose y reembolsan cuota TTS
            async def always_503(**kwargs):
                raise _ClientErr(503, "UNAVAILABLE", "overloaded")

            service._client.aio.models.generate_content = always_503  # type: ignore[attr-defined]
            with self.assertRaises(_ai_mod.errors.APIError):
                asyncio.run(service.synthesize_speech("Otro texto único"))
            self.assertEqual(tracker.snapshot()["tts"], 1)

    def test_dave_session_status_gates_sink_vad_and_packet_decoder(self) -> None:
        import asyncio
        import types as _py_types
        from enum import Enum
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        class FakeSessionStatus(Enum):
            inactive = 0
            pending = 1
            awaiting_response = 2
            active = 3

        created_readers: list[object] = []
        reader_received_udp: list[bytes] = []
        decoder_pushed: list[object] = []

        try:
            from discord_bot import dave_voice as _dave_mod
            from discord_bot import voice_input as _voice_input_mod
            from discord_bot import voice_state_monitor as _vsm_mod
            using_stubs = False
        except ModuleNotFoundError:
            using_stubs = True
            _discord_pkg = _py_types.ModuleType("discord")
            _discord_ext = _py_types.ModuleType("discord.ext")
            _discord_commands = _py_types.ModuleType("discord.ext.commands")
            _discord_voice_recv = _py_types.ModuleType("discord.ext.voice_recv")
            _discord_vr_gateway = _py_types.ModuleType("discord.ext.voice_recv.gateway")
            _discord_vr_opus = _py_types.ModuleType("discord.ext.voice_recv.opus")
            _discord_vr_reader = _py_types.ModuleType("discord.ext.voice_recv.reader")
            _discord_vr_router = _py_types.ModuleType("discord.ext.voice_recv.router")
            _discord_utils = _py_types.ModuleType("discord.utils")

            class _StubAudioSink:
                def __init__(self, *args, **kwargs) -> None:
                    pass

            class _StubVoiceRecvClient:
                def __init__(self, client=None, channel=None) -> None:
                    self.client = client
                    self.channel = channel

            class _StubPacketDecoder:
                def __init__(self, router, ssrc: int) -> None:
                    self.router = router
                    self.ssrc = ssrc
                    self.vc = router.sink.voice_client
                    self._configured_dave_session = None
                    self._dave_drop_warned = False
                    self._cached_id = None
                    self._last_seq = -1
                    self._last_ts = -1

                def push_packet(self, packet):
                    decoder_pushed.append(packet)

            class _StubAudioReader:
                def __init__(self, sink, voice_client, *, after=None) -> None:
                    self.sink = sink
                    self.voice_client = voice_client
                    self.after = after
                    created_readers.append(self)

                def callback(self, packet_data: bytes) -> None:
                    reader_received_udp.append(packet_data)

            class _StubPacketRouter:
                def __init__(self, sink, reader) -> None:
                    self.sink = sink
                    self.reader = reader
                    self.decoders = {}

            _discord_commands.Bot = object  # type: ignore[attr-defined]
            _discord_voice_recv.AudioSink = _StubAudioSink  # type: ignore[attr-defined]
            _discord_voice_recv.VoiceRecvClient = _StubVoiceRecvClient  # type: ignore[attr-defined]
            _discord_vr_gateway.hook = lambda *a, **kw: None  # type: ignore[attr-defined]
            _discord_vr_opus.PacketDecoder = _StubPacketDecoder  # type: ignore[attr-defined]
            _discord_vr_opus.VoiceData = lambda pkt, src, pcm=b"": SimpleNamespace(packet=pkt, source=src, pcm=pcm)  # type: ignore[attr-defined]
            _discord_vr_reader.AudioReader = _StubAudioReader  # type: ignore[attr-defined]
            _discord_vr_router.PacketRouter = _StubPacketRouter  # type: ignore[attr-defined]
            _discord_utils.MISSING = object()  # type: ignore[attr-defined]
            _discord_pkg.Client = object  # type: ignore[attr-defined]
            _discord_pkg.ClientException = RuntimeError  # type: ignore[attr-defined]
            _discord_pkg.abc = SimpleNamespace(Connectable=object)  # type: ignore[attr-defined]
            _discord_pkg.opus = SimpleNamespace(Encoder=SimpleNamespace(SAMPLES_PER_FRAME=960))  # type: ignore[attr-defined]
            _discord_pkg.ext = _discord_ext  # type: ignore[attr-defined]
            _discord_pkg.utils = _discord_utils  # type: ignore[attr-defined]
            _discord_ext.commands = _discord_commands  # type: ignore[attr-defined]
            _discord_ext.voice_recv = _discord_voice_recv  # type: ignore[attr-defined]

            stub_modules = {
                "discord": _discord_pkg,
                "discord.utils": _discord_utils,
                "discord.ext": _discord_ext,
                "discord.ext.commands": _discord_commands,
                "discord.ext.voice_recv": _discord_voice_recv,
                "discord.ext.voice_recv.gateway": _discord_vr_gateway,
                "discord.ext.voice_recv.opus": _discord_vr_opus,
                "discord.ext.voice_recv.reader": _discord_vr_reader,
                "discord.ext.voice_recv.router": _discord_vr_router,
            }
            with patch.dict(sys.modules, stub_modules):
                _load_module("discord_bot.voice_packet_diag", SRC_DIR / "discord_bot" / "voice_packet_diag.py")
                _vsm_mod = _load_module("discord_bot.voice_state_monitor", SRC_DIR / "discord_bot" / "voice_state_monitor.py")
                _voice_input_mod = _load_module("discord_bot.voice_input", SRC_DIR / "discord_bot" / "voice_input.py")
                _dave_mod = _load_module("discord_bot.dave_voice", SRC_DIR / "discord_bot" / "dave_voice.py")

        is_dave_session_active = _vsm_mod.is_dave_session_active
        VoiceConversationSink = _voice_input_mod.VoiceConversationSink
        DavePacketDecoder = _dave_mod.DavePacketDecoder
        DaveAudioReader = _dave_mod.DaveAudioReader
        DaveVoiceRecvClient = _dave_mod.DaveVoiceRecvClient

        # 1. is_dave_session_active cubre todos los estados de SessionStatus y mocks heredados
        for inactive_status in (
            FakeSessionStatus.inactive,
            FakeSessionStatus.pending,
            FakeSessionStatus.awaiting_response,
        ):
            self.assertFalse(
                is_dave_session_active(
                    SimpleNamespace(
                        _connection=SimpleNamespace(
                            dave_protocol_version=1,
                            dave_downgraded=False,
                            dave_session=SimpleNamespace(status=inactive_status, ready=True),
                        )
                    )
                )
            )
        self.assertTrue(
            is_dave_session_active(
                SimpleNamespace(
                    _connection=SimpleNamespace(
                        dave_protocol_version=1,
                        dave_downgraded=False,
                        dave_session=SimpleNamespace(status=FakeSessionStatus.active, ready=True),
                    )
                )
            )
        )
        self.assertFalse(
            is_dave_session_active(
                SimpleNamespace(_connection=SimpleNamespace(dave_protocol_version=1, dave_session=None))
            )
        )
        self.assertTrue(
            is_dave_session_active(
                SimpleNamespace(_connection=SimpleNamespace(dave_protocol_version=0, dave_session=None))
            )
        )
        self.assertTrue(
            is_dave_session_active(
                SimpleNamespace(_connection=SimpleNamespace(dave_protocol_version=1, dave_downgraded=True, dave_session=None))
            )
        )
        self.assertTrue(is_dave_session_active(SimpleNamespace(is_playing=lambda: False)))

        # 2. VoiceConversationSink descarta paquetes y cancela señales VAD mientras SessionStatus != active
        async def exercise_sink() -> None:
            received: list[tuple[int, bytes]] = []
            member = SimpleNamespace(id=501, bot=False)
            session = SimpleNamespace(status=FakeSessionStatus.pending, ready=False, can_encrypt=False)
            conn = SimpleNamespace(dave_protocol_version=1, dave_downgraded=False, dave_session=session)
            vc = SimpleNamespace(_connection=conn, is_playing=lambda: False)
            guild = SimpleNamespace(
                voice_client=vc,
                get_member=lambda uid: member if uid == member.id else None,
            )
            bot = SimpleNamespace(get_guild=lambda gid: guild, get_user=lambda uid: None)

            async def handle(uid: int, wav: bytes) -> None:
                received.append((uid, wav))

            with patch.object(_voice_input_mod, "SILENCE_WINDOW_SECONDS", 0.05):
                sink = VoiceConversationSink(bot, 99, handle, raw_packet_window_seconds=0.0)
                speech = b"\x10\x20" * (_voice_input_mod.MIN_UTTERANCE_BYTES // 2)

                # Durante handshake (inactive / pending / awaiting_response) descarta sin acumular ni programar VAD
                for st in (FakeSessionStatus.inactive, FakeSessionStatus.pending, FakeSessionStatus.awaiting_response):
                    session.status = st
                    sink.write(member, SimpleNamespace(pcm=speech))
                await asyncio.sleep(0.02)
                self.assertEqual(sink._buffers, {})
                self.assertEqual(sink._flush_tasks, {})
                self.assertEqual(received, [])

                # Una vez active, comienza a acumular y disparar tras el silencio
                session.status = FakeSessionStatus.active
                sink.write(member, SimpleNamespace(pcm=speech))
                await asyncio.sleep(0.08)
                self.assertEqual(len(received), 1)
                self.assertEqual(received[0][0], member.id)
                self.assertEqual(received[0][1][:4], b"RIFF")

                # Si llega audio estando active y luego cae a pending antes del flush VAD, ignora y descarta el buffer
                received.clear()
                sink.write(member, SimpleNamespace(pcm=speech))
                await asyncio.sleep(0.01)
                self.assertIn(member.id, sink._buffers)
                session.status = FakeSessionStatus.pending
                sink.write(member, SimpleNamespace(pcm=speech))
                await asyncio.sleep(0.08)
                self.assertEqual(sink._buffers, {})
                self.assertEqual(sink._flush_tasks, {})
                self.assertEqual(received, [])

                sink.cleanup()
                await asyncio.sleep(0)

        asyncio.run(exercise_sink())

        # 3. DaveAudioReader, DavePacketDecoder y DaveVoiceRecvClient._is_conn_dave_ready respetan SessionStatus.active
        member = SimpleNamespace(id=777)
        session = SimpleNamespace(
            status=FakeSessionStatus.awaiting_response,
            ready=True,
            can_encrypt=True,
            can_passthrough=lambda uid: True,
            decrypt=MagicMock(return_value=b"plain"),
        )
        conn = SimpleNamespace(dave_protocol_version=1, dave_downgraded=False, dave_session=session)
        self.assertFalse(DaveVoiceRecvClient._is_conn_dave_ready(conn))

        fake_vc = SimpleNamespace(
            _connection=conn,
            guild=SimpleNamespace(id=44, get_member=lambda uid: member),
            client=SimpleNamespace(get_user=lambda uid: None),
            _get_id_from_ssrc=lambda ssrc: member.id,
        )
        fake_sink = SimpleNamespace(voice_client=fake_vc, wants_opus=lambda: False)
        fake_router = SimpleNamespace(sink=fake_sink)

        decoded_calls: list[object] = []
        with (
            patch.object(_dave_mod, "has_dave", True),
            patch.object(_dave_mod, "MediaType", SimpleNamespace(audio="audio")),
            patch.object(_dave_mod, "VoiceData", lambda pkt, src, pcm=b"": SimpleNamespace(packet=pkt, source=src, pcm=pcm)),
        ):
            decoder = DavePacketDecoder(fake_router, 321)
            decoder._get_cached_member = lambda: member
            decoder._decode_packet = lambda pkt: (decoded_calls.append(pkt) or pkt, b"pcm")
            decoder._drop_packet = lambda pkt, warn_dave=False: SimpleNamespace(packet=pkt, source=None, pcm=b"")

            pkt_handshake = SimpleNamespace(sequence=1, timestamp=960, decrypted_data=b"cipher", is_silence=lambda: False)
            out_handshake = decoder._process_packet(pkt_handshake)
            self.assertIsNone(out_handshake.source)
            self.assertEqual(session.decrypt.call_count, 0)
            self.assertEqual(decoded_calls, [])

            if using_stubs:
                decoder.push_packet(pkt_handshake)
                self.assertEqual(decoder_pushed, [])

                reader = DaveAudioReader(fake_sink, fake_vc)
                reader.callback(b"raw-rtp-handshake")
                self.assertEqual(reader_received_udp, [])

            # Transición a active -> desbloquea decrypt, push_packet, reader.callback y readiness
            session.status = FakeSessionStatus.active
            self.assertTrue(DaveVoiceRecvClient._is_conn_dave_ready(conn))

            pkt_active = SimpleNamespace(sequence=2, timestamp=1920, decrypted_data=b"cipher2", is_silence=lambda: False)
            out_active = decoder._process_packet(pkt_active)
            self.assertEqual(out_active.source, member)
            self.assertEqual(session.decrypt.call_count, 1)
            self.assertEqual(len(decoded_calls), 1)

            if using_stubs:
                decoder.push_packet(pkt_active)
                self.assertEqual(decoder_pushed, [pkt_active])

                reader.callback(b"raw-rtp-active")
                self.assertEqual(reader_received_udp, [b"raw-rtp-active"])

    def test_verbose_voice_diagnostics_hidden_by_default_and_enabled_by_debug_voice(self) -> None:
        import asyncio
        import logging
        import types as _py_types
        from types import SimpleNamespace

        try:
            from discord_bot import voice_input as _voice_input_mod
            from discord_bot import voice_packet_diag as _vpd_mod
            from discord_bot import voice_state_monitor as _vsm_mod
        except ModuleNotFoundError:
            _discord_pkg = _py_types.ModuleType("discord")
            _discord_ext = _py_types.ModuleType("discord.ext")
            _discord_commands = _py_types.ModuleType("discord.ext.commands")
            _discord_voice_recv = _py_types.ModuleType("discord.ext.voice_recv")

            class _StubAudioSink:
                pass

            _discord_commands.Bot = object  # type: ignore[attr-defined]
            _discord_voice_recv.AudioSink = _StubAudioSink  # type: ignore[attr-defined]
            _discord_pkg.ext = _discord_ext  # type: ignore[attr-defined]
            _discord_ext.commands = _discord_commands  # type: ignore[attr-defined]
            _discord_ext.voice_recv = _discord_voice_recv  # type: ignore[attr-defined]
            stub_modules = {
                "discord": _discord_pkg,
                "discord.ext": _discord_ext,
                "discord.ext.commands": _discord_commands,
                "discord.ext.voice_recv": _discord_voice_recv,
            }
            with patch.dict(sys.modules, stub_modules):
                _vpd_mod = _load_module("discord_bot.voice_packet_diag", SRC_DIR / "discord_bot" / "voice_packet_diag.py")
                _vsm_mod = _load_module("discord_bot.voice_state_monitor", SRC_DIR / "discord_bot" / "voice_state_monitor.py")
                _voice_input_mod = _load_module("discord_bot.voice_input", SRC_DIR / "discord_bot" / "voice_input.py")

        clean_env = {k: v for k, v in os.environ.items() if k != "DEBUG_VOICE"}

        async def run_check() -> None:
            member = SimpleNamespace(id=123, bot=False)
            vc = SimpleNamespace(
                guild=SimpleNamespace(id=1),
                channel=SimpleNamespace(id=2, members=[member]),
                _connection=SimpleNamespace(
                    state=SimpleNamespace(name="connected"),
                    dave_protocol_version=1,
                    dave_downgraded=False,
                    dave_pending_transitions={},
                    connected_user_ids={123},
                    dave_session=SimpleNamespace(ready=True, can_encrypt=True, status="ACTIVE", epoch=1),
                    secret_key=b"x",
                    ws=object(),
                ),
                is_connected=lambda: True,
                is_listening=lambda: True,
                is_playing=lambda: False,
            )
            guild = SimpleNamespace(voice_client=vc, get_member=lambda uid: member)
            bot = SimpleNamespace(get_guild=lambda gid: guild, get_user=lambda uid: None)

            async def noop_handler(uid: int, wav: bytes) -> None:
                return None

            # 1. Producción por defecto (sin DEBUG_VOICE): ocultos todos los TEMP_* y sin tasks de monitoreo
            with patch.dict(os.environ, clean_env, clear=True):
                self.assertFalse(_vpd_mod.is_debug_voice_enabled())
                self.assertFalse(_vpd_mod.is_voice_packet_diag_enabled())
                self.assertFalse(_vsm_mod.is_voice_monitor_enabled())
                self.assertIsNone(_vsm_mod.start_voice_client_monitor(vc))

                diag = _vpd_mod.VoicePacketDiagnostics(report_interval_seconds=0.0)
                with (
                    self.assertNoLogs("discord_bot.voice_state_monitor", level=logging.DEBUG),
                    self.assertNoLogs("discord_bot.voice_packet_diag", level=logging.DEBUG),
                    self.assertNoLogs("discord_bot.voice_input", level=logging.DEBUG),
                ):
                    _vsm_mod.log_voice_client_state(vc, event="join")
                    await _vsm_mod.watch_voice_client_state(vc, interval=0.01, duration=0.03)
                    diag.record_dave_drop(1, 123, "session_is_none", session_is_none=True, ready=False, protocol_version=1)
                    diag.record_dave_decrypt(1, 123, 40)
                    diag.record_sink_packet(1, 123, b"\x01\x02\x03\x04" * 20)
                    diag.record_utterance_stage(1, 123, "forwarded_to_ai")

                    sink = _voice_input_mod.VoiceConversationSink(
                        bot, 1, noop_handler, diagnostics=diag, raw_packet_window_seconds=0.02
                    )
                    self.assertIsNone(sink._raw_diag_task)
                    sink.write(member, SimpleNamespace(pcm=b"\x01\x02\x03\x04" * 20))
                    await asyncio.sleep(0.03)
                    sink.cleanup()
                    await asyncio.sleep(0)

            # 2. DEBUG_VOICE=0 explícito también mantiene todo silencioso
            with patch.dict(os.environ, {**clean_env, "DEBUG_VOICE": "0"}, clear=True):
                self.assertFalse(_vpd_mod.is_debug_voice_enabled())
                self.assertFalse(_vpd_mod.is_voice_packet_diag_enabled())
                self.assertFalse(_vsm_mod.is_voice_monitor_enabled())

            # 3. DEBUG_VOICE=1 habilita TEMP_VOICE_STATE, TEMP_VOICE_DIAG y TEMP_RAW_PACKET_WINDOW
            with patch.dict(os.environ, {**clean_env, "DEBUG_VOICE": "1"}, clear=True):
                self.assertTrue(_vpd_mod.is_debug_voice_enabled())
                self.assertTrue(_vpd_mod.is_voice_packet_diag_enabled())
                self.assertTrue(_vsm_mod.is_voice_monitor_enabled())

                diag_on = _vpd_mod.VoicePacketDiagnostics(report_interval_seconds=0.0)
                with (
                    self.assertLogs("discord_bot.voice_state_monitor", level="INFO") as state_logs,
                    self.assertLogs("discord_bot.voice_packet_diag", level="INFO") as diag_logs,
                    self.assertLogs("discord_bot.voice_input", level="INFO") as win_logs,
                ):
                    _vsm_mod.log_voice_client_state(vc, event="join")
                    diag_on.record_dave_decrypt(1, 123, 40)
                    sink_on = _voice_input_mod.VoiceConversationSink(
                        bot, 1, noop_handler, diagnostics=diag_on, raw_packet_window_seconds=0.02
                    )
                    self.assertIsNotNone(sink_on._raw_diag_task)
                    sink_on.write(
                        member,
                        SimpleNamespace(
                            pcm=b"\x01\x02\x03\x04" * 20,
                            packet=SimpleNamespace(decrypted_data=b"opus"),
                        ),
                    )
                    await asyncio.sleep(0.04)
                    sink_on.cleanup()
                    await asyncio.sleep(0)

                self.assertIn("TEMP_VOICE_STATE", "\n".join(state_logs.output))
                self.assertIn("TEMP_VOICE_DIAG", "\n".join(diag_logs.output))
                self.assertIn("TEMP_RAW_PACKET_WINDOW", "\n".join(win_logs.output))

        asyncio.run(run_check())

    def test_daily_diary_creation_restart_append_carryover_and_policy_gate(self) -> None:
        from datetime import timedelta
        from discord_bot.history_store import HistoryStore

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            db_path = base / "bot_history.db"
            snap_path = base / "bot_history_snapshot.json"
            diary_dir = base / "diary"

            day1_time = [datetime(2026, 12, 1, 10, 15, 0, tzinfo=ZoneInfo("America/Los_Angeles"))]

            store1 = HistoryStore(
                db_path=db_path,
                snapshot_path=snap_path,
                diary_dir=diary_dir,
                now_fn=lambda: day1_time[0],
            )
            guidance1 = store1.ensure_today_diary()
            day1_file = diary_dir / "2026-12-01.md"
            self.assertTrue(day1_file.exists())
            self.assertEqual(guidance1["today_date"], "2026-12-01")
            initial_text = day1_file.read_text(encoding="utf-8")
            self.assertIn("# Bitácora diaria — 2026-12-01", initial_text)

            # Registrar conversación gratis (canned), voz e insultos escalados
            store1.record_interaction(
                user_id=101,
                display_name="Gaston",
                channel_id=55,
                source="canned",
                response_mode="canned",
                user_input="hola",
                bot_reply="Hola humano.",
            )
            store1.record_interaction(
                user_id=101,
                display_name="Gaston",
                channel_id=55,
                source="voice",
                response_mode="normal",
                user_input="veida que hora es",
                bot_reply="Es hora de programar.",
                model_used="gemini-3.1-flash-lite",
            )
            # 3 insultos del usuario 202 -> activa temp_ignore y humor irritated
            for idx in range(3):
                res = store1.record_insult(
                    user_id=202,
                    display_name="Troll",
                    channel_id=55,
                    insult_text=f"eres un tonto {idx}",
                )
            self.assertEqual(res["policy"], "temp_ignore")
            self.assertEqual(res["mood"], "irritated")

            # Reinicio en el mismo día (10 minutos después): conserva archivo y añade boot
            day1_time[0] = day1_time[0] + timedelta(minutes=5)
            store_same_day = HistoryStore(
                db_path=db_path,
                snapshot_path=snap_path,
                diary_dir=diary_dir,
                now_fn=lambda: day1_time[0],
            )
            recovered = store_same_day.ensure_today_diary()
            same_day_text = day1_file.read_text(encoding="utf-8")
            self.assertIn("Reinicio en el mismo día", same_day_text)
            self.assertIn("Gaston", same_day_text)
            self.assertIn("Troll", same_day_text)
            self.assertEqual(recovered["mood"], "irritated")
            self.assertTrue(any(r["user_id"] == "202" and r["policy"] == "temp_ignore" for r in recovered["active_rules"]))

            should_ignore, policy, _ = store_same_day.evaluate_user_policy(202)
            self.assertTrue(should_ignore)
            self.assertEqual(policy, "temp_ignore")

            # Verificar snapshot JSON y ranking de interlocutores
            snapshot = json.loads(snap_path.read_text(encoding="utf-8"))
            self.assertEqual(snapshot["top_interlocutors"][0]["user_id"], "101")
            self.assertEqual(snapshot["top_interlocutors"][0]["total_interactions"], 2)
            self.assertEqual(snapshot["totals"]["saved_quota_turns"], 1)

            # Hidratación en AnswerService sin llamadas LLM
            tracker = QuotaTracker(quota_file=base / "quota.json")
            svc = AnswerService(quota_tracker=tracker, history_store=store_same_day)
            self.assertIn((55, 101), svc._histories)
            cue = store_same_day.build_prompt_cue()
            self.assertLessEqual(len(cue), 240)
            self.assertIn("irritated", cue)

            # Día siguiente: crea 2026-12-02.md heredando estado de 2026-12-01
            day2_time = datetime(2026, 12, 2, 8, 0, 0, tzinfo=ZoneInfo("America/Los_Angeles"))
            store_day2 = HistoryStore(
                db_path=db_path,
                snapshot_path=snap_path,
                diary_dir=diary_dir,
                now_fn=lambda: day2_time,
            )
            guidance2 = store_day2.ensure_today_diary()
            day2_file = diary_dir / "2026-12-02.md"
            self.assertTrue(day2_file.exists())
            self.assertIn("heredado_de_2026-12-01", day2_file.read_text(encoding="utf-8"))
            self.assertEqual(guidance2["today_date"], "2026-12-02")


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import asyncio
import copy
import io
import tempfile
import unittest
import wave
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch
from zoneinfo import ZoneInfo

import discord
from discord.ext import voice_recv
from google.genai import errors

from discord_bot import voice_input
from discord_bot.ai import (
    AnswerService,
    MODEL,
    TTS_MODEL,
    TTS_VOICE,
    ensure_tts_wav,
)
from discord_bot.bot import APP_DESCRIPTION, build_bot
from discord_bot.quota import QuotaTracker
from discord_bot.voice import VoiceOutput
from discord_bot.voice_input import (
    MIN_UTTERANCE_BYTES,
    SILENCE_WINDOW_SECONDS,
    VoiceConversationSink,
    pcm_to_wav,
)

PACIFIC_TZ = ZoneInfo("America/Los_Angeles")


class FakeModels:
    def __init__(self, tts_pcm: bytes | None = None, tts_mime: str = "audio/L16;codec=pcm;rate=24000") -> None:
        self.calls: list[dict[str, object]] = []
        self.tts_pcm = tts_pcm if tts_pcm is not None else (b"\x00\x01" * 240)
        self.tts_mime = tts_mime

    async def generate_content(self, **kwargs: object) -> SimpleNamespace:
        self.calls.append(kwargs)
        if kwargs["model"] == TTS_MODEL:
            return SimpleNamespace(
                candidates=[
                    SimpleNamespace(
                        content=SimpleNamespace(
                            parts=[
                                SimpleNamespace(
                                    inline_data=SimpleNamespace(
                                        data=self.tts_pcm,
                                        mime_type=self.tts_mime,
                                    )
                                )
                            ]
                        )
                    )
                ]
            )
        if kwargs.get("config") and getattr(kwargs["config"], "response_mime_type", None) == "application/json":
            return SimpleNamespace(
                text='{"transcript":"¿Qué hora es?","answer":"No tengo acceso al reloj."}'
            )
        return SimpleNamespace(text="Respuesta de prueba.")


class FakeClient:
    def __init__(self, tts_pcm: bytes | None = None, tts_mime: str = "audio/L16;codec=pcm;rate=24000") -> None:
        self.aio = SimpleNamespace(
            models=FakeModels(tts_pcm=tts_pcm, tts_mime=tts_mime),
            aclose=self._aclose,
        )

    async def _aclose(self) -> None:
        return None


def _make_temp_tracker(
    tmp_dir: str,
    *,
    text_limit: int = 20,
    tts_limit: int = 10,
    rpm_limit: int = 10,
) -> QuotaTracker:
    return QuotaTracker(
        quota_file=Path(tmp_dir) / "quota.json",
        text_limit=text_limit,
        tts_limit=tts_limit,
        rpm_limit=rpm_limit,
        now_fn=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=PACIFIC_TZ),
    )


class VoiceConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_audio_question_and_pcm_tts_conversion_to_valid_wav(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = AnswerService(quota_tracker=_make_temp_tracker(tmp_dir))
            raw_pcm = b"\x10\x00\xf0\xff" * 120
            fake = FakeClient(tts_pcm=raw_pcm, tts_mime="audio/L16;codec=pcm;rate=24000")
            service._client = fake  # type: ignore[assignment]

            answer = await service.answer_audio(11, 22, b"input-wav")
            self.assertEqual(answer, "No tengo acceso al reloj.")
            audio_call = fake.aio.models.calls[0]
            self.assertEqual(audio_call["model"], MODEL)
            audio_part = audio_call["contents"][-1].parts[-1]  # type: ignore[index]
            self.assertEqual(audio_part.inline_data.mime_type, "audio/wav")

            wav_bytes = await service.synthesize_speech(answer)
            self.assertEqual(wav_bytes[:4], b"RIFF")
            self.assertEqual(wav_bytes[8:12], b"WAVE")
            with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
                self.assertEqual(wav_file.getnchannels(), 1)
                self.assertEqual(wav_file.getsampwidth(), 2)
                self.assertEqual(wav_file.getframerate(), 24000)
                self.assertEqual(wav_file.readframes(wav_file.getnframes()), raw_pcm)

            speech_call = fake.aio.models.calls[1]
            self.assertEqual(speech_call["model"], TTS_MODEL)
            self.assertEqual(
                speech_call["config"]["speech_config"]["voice_config"]["voice"],  # type: ignore[index]
                TTS_VOICE,
            )
            await service.close()

    def test_ensure_tts_wav_accepts_riff_and_rejects_unknown_mime(self) -> None:
        existing_wav = ensure_tts_wav(b"\x00\x01" * 10, "audio/L16;rate=24000")
        self.assertIs(ensure_tts_wav(existing_wav, "audio/wav"), existing_wav)
        with self.assertRaises(RuntimeError) as ctx:
            ensure_tts_wav(b"ogg-bytes", "audio/ogg")
        self.assertIn("audio/ogg", str(ctx.exception))

    async def test_429_does_not_retry_and_503_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = AnswerService(quota_tracker=_make_temp_tracker(tmp_dir))
            fake = FakeClient()
            service._client = fake  # type: ignore[assignment]
            original_generate = fake.aio.models.generate_content

            # 429 must fail immediately with 1 attempt (no retry)
            attempts_429 = 0

            async def fail_429(**kwargs: object) -> SimpleNamespace:
                nonlocal attempts_429
                attempts_429 += 1
                raise errors.ClientError(429, {})

            fake.aio.models.generate_content = fail_429
            reply_429 = await service.answer(10, 20, "¿Hola?")
            self.assertEqual(attempts_429, 1)
            self.assertIn("cuota", reply_429.lower())

            # 503 retries twice then succeeds
            attempts_503 = 0

            async def fail_twice_then_succeed(**kwargs: object) -> SimpleNamespace:
                nonlocal attempts_503
                if kwargs["model"] == MODEL and attempts_503 < 2:
                    attempts_503 += 1
                    raise errors.ServerError(503, {})
                return await original_generate(**kwargs)

            fake.aio.models.generate_content = fail_twice_then_succeed
            answer = await service.answer_audio(12, 22, b"input-wav")
            self.assertEqual(answer, "No tengo acceso al reloj.")
            self.assertEqual(attempts_503, 2)
            await service.close()

    async def test_daily_limit_blocks_without_calling_gemini_and_tts_falls_back_to_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = _make_temp_tracker(tmp_dir, text_limit=1, tts_limit=0, rpm_limit=10)
            service = AnswerService(quota_tracker=tracker)
            fake = FakeClient()
            service._client = fake  # type: ignore[assignment]

            first = await service.answer(1, 2, "Primera")
            self.assertEqual(first, "Respuesta de prueba.")
            self.assertEqual(len(fake.aio.models.calls), 1)

            # Reset per-user cooldown so second call tests daily quota directly
            service._last_request.clear()
            second = await service.answer(1, 2, "Segunda")
            self.assertIn("límite diario", second.lower())
            self.assertEqual(len(fake.aio.models.calls), 1)

            # TTS exhausted -> VoiceOutput sends text fallback instead of failing silently
            fallback_channel = SimpleNamespace(send=AsyncMock())
            voice_client = SimpleNamespace(is_connected=lambda: True, channel=None)
            guild = SimpleNamespace(id=55, voice_client=voice_client, me=None)
            fake_bot = SimpleNamespace(get_guild=lambda gid: guild if gid == 55 else None)
            output = VoiceOutput(fake_bot, service)  # type: ignore[arg-type]
            queued = await output.enqueue(
                55,
                "Texto de respaldo por cuota TTS.",
                fallback_channel=fallback_channel,
            )
            self.assertTrue(queued)
            await asyncio.sleep(0.05)
            fallback_channel.send.assert_awaited_once()
            sent_msg = fallback_channel.send.await_args.args[0]
            self.assertIn("Texto de respaldo por cuota TTS.", sent_msg)
            await output.close()
            await service.close()

    async def test_sink_flushes_audio_in_memory_after_silence(self) -> None:
        received: list[tuple[int, bytes]] = []
        member = SimpleNamespace(id=55, bot=False)
        voice_client = SimpleNamespace(is_playing=lambda: False)
        guild = SimpleNamespace(
            voice_client=voice_client,
            get_member=lambda user_id: member if user_id == member.id else None,
        )
        bot = SimpleNamespace(get_guild=lambda guild_id: guild)

        async def handle(user_id: int, wav: bytes) -> None:
            received.append((user_id, wav))

        sink = VoiceConversationSink(bot, 22, handle)
        sink.write(member, SimpleNamespace(pcm=b"\x00" * MIN_UTTERANCE_BYTES))
        await asyncio.sleep(SILENCE_WINDOW_SECONDS + 0.15)

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0][0], member.id)
        self.assertEqual(received[0][1][:4], b"RIFF")
        sink.cleanup()
        await asyncio.sleep(0)

    async def test_voice_quota_skips_requests_over_limit(self) -> None:
        self.assertEqual(voice_input.MAX_VOICE_REQUESTS_PER_MINUTE, 3)
        voice_input._voice_request_timestamps.clear()
        received: list[int] = []
        member = SimpleNamespace(id=77, bot=False)
        voice_client = SimpleNamespace(is_playing=lambda: False)
        guild = SimpleNamespace(
            voice_client=voice_client,
            get_member=lambda user_id: member if user_id == member.id else None,
        )
        bot = SimpleNamespace(get_guild=lambda guild_id: guild)

        async def handle(user_id: int, wav: bytes) -> None:
            received.append(user_id)

        sink = VoiceConversationSink(bot, 22, handle)
        for _ in range(voice_input.MAX_VOICE_REQUESTS_PER_MINUTE + 1):
            await sink._process_utterance(member.id, b"\x00" * MIN_UTTERANCE_BYTES)

        self.assertEqual(len(received), voice_input.MAX_VOICE_REQUESTS_PER_MINUTE)
        sink.cleanup()
        voice_input._voice_request_timestamps.clear()

    async def test_bot_registers_one_copy_of_each_command_without_libopus(self) -> None:
        with (
            patch("discord.opus.is_loaded", return_value=True),
            patch("discord.opus.load_opus"),
        ):
            bot = build_bot()
        self.addAsyncCleanup(bot.close)
        commands = bot.tree.get_commands()
        self.assertEqual(
            {command.name for command in commands},
            {
                "preguntar",
                "llamar",
                "salir",
                "escuchar",
                "callar",
                "probarvoz",
                "ayuda",
            },
        )
        self.assertLessEqual(len(APP_DESCRIPTION), 400)

        templates = [copy.copy(command) for command in commands]
        bot.tree.clear_commands(guild=None)
        guild = discord.Object(id=123456789)
        for command in templates:
            bot.tree.add_command(copy.copy(command), guild=guild)
        synced = bot.tree.get_commands(guild=guild)
        self.assertEqual(len(synced), 7)
        self.assertEqual(len({command.name for command in synced}), 7)

    async def test_probarvoz_without_voice_responds_ephemeral_without_assertion_error(self) -> None:
        with (
            patch("discord.opus.is_loaded", return_value=True),
            patch("discord.opus.load_opus"),
        ):
            bot = build_bot()
        self.addAsyncCleanup(bot.close)

        probarvoz_cmd = next(c for c in bot.tree.get_commands() if c.name == "probarvoz")
        owner_role = SimpleNamespace(id=1, name="Owners:purple_heart:")
        member = MagicMock(spec=discord.Member)
        member.roles = [owner_role]
        member.voice = None

        # Even if guild.voice_client exists in a disconnected state, no AssertionError occurs.
        disconnected_vc = SimpleNamespace(is_connected=lambda: False, channel=None)
        guild = SimpleNamespace(id=10, voice_client=disconnected_vc, me=None)
        interaction = SimpleNamespace(
            guild=guild,
            user=member,
            response=SimpleNamespace(
                send_message=AsyncMock(),
                defer=AsyncMock(),
            ),
            followup=SimpleNamespace(send=AsyncMock()),
        )

        await probarvoz_cmd.callback(interaction)  # type: ignore[arg-type]
        interaction.response.send_message.assert_awaited_once()
        self.assertTrue(interaction.response.send_message.await_args.kwargs.get("ephemeral"))

    async def test_auto_conversation_disabled_and_no_cooldown_spam_in_general(self) -> None:
        with (
            patch("discord.opus.is_loaded", return_value=True),
            patch("discord.opus.load_opus"),
        ):
            bot = build_bot()
        self.addAsyncCleanup(bot.close)

        on_message = bot.on_message

        general_channel = SimpleNamespace(id=999, name="general")
        guild = SimpleNamespace(text_channels=[general_channel])
        author = SimpleNamespace(id=50, bot=False)
        msg = SimpleNamespace(
            author=author,
            mentions=[],
            reference=None,
            guild=guild,
            channel=general_channel,
            content="Hola a todos en general",
            reply=AsyncMock(),
        )

        with patch.object(type(bot), "user", new_callable=PropertyMock, return_value=SimpleNamespace(id=1)):
            await on_message(msg)
        msg.reply.assert_not_awaited()

    async def test_on_voice_state_update_disconnects_only_when_no_owners_remain(self) -> None:
        with (
            patch("discord.opus.is_loaded", return_value=True),
            patch("discord.opus.load_opus"),
        ):
            bot = build_bot(voice_leave_grace_seconds=0.01)
        self.addAsyncCleanup(bot.close)

        on_voice_state_update = bot.on_voice_state_update

        owner_role = SimpleNamespace(id=1, name="Owners:purple_heart:")
        owner1 = SimpleNamespace(id=101, bot=False, roles=[owner_role])
        owner2 = SimpleNamespace(id=102, bot=False, roles=[owner_role])
        non_owner = SimpleNamespace(id=103, bot=False, roles=[])
        bot_member = SimpleNamespace(id=999, bot=True, roles=[owner_role])

        class FakeVoiceRecvClient(voice_recv.VoiceRecvClient):
            def __init__(self, current_channel: object) -> None:
                self.channel = current_channel
                self.stop_listening = MagicMock()
                self.disconnect = AsyncMock()

            def is_connected(self) -> bool:
                return True

            def is_listening(self) -> bool:
                return True

        channel = SimpleNamespace(id=777, members=[owner2, non_owner, bot_member])
        voice_client = FakeVoiceRecvClient(channel)
        guild = SimpleNamespace(id=500, voice_client=voice_client)
        owner1.guild = guild  # type: ignore[attr-defined]

        # Owner 1 leaves while Owner 2 is still in the channel -> stays connected
        await on_voice_state_update(
            owner1,
            SimpleNamespace(channel=channel),
            SimpleNamespace(channel=None),
        )
        await asyncio.sleep(0.05)
        voice_client.disconnect.assert_not_awaited()
        voice_client.stop_listening.assert_not_called()

        # Now Owner 2 leaves, leaving only non-owner and bot -> stops listening and disconnects
        channel.members = [non_owner, bot_member]
        owner2.guild = guild  # type: ignore[attr-defined]
        await on_voice_state_update(
            owner2,
            SimpleNamespace(channel=channel),
            SimpleNamespace(channel=None),
        )
        await asyncio.sleep(0.05)
        voice_client.stop_listening.assert_called_once()
        voice_client.disconnect.assert_awaited_once_with(force=True)

    def test_pcm_is_wrapped_in_wav_without_disk_storage(self) -> None:
        wav = pcm_to_wav(b"\x00" * 8)
        self.assertEqual(wav[:4], b"RIFF")
        self.assertEqual(wav[8:12], b"WAVE")


if __name__ == "__main__":
    unittest.main()

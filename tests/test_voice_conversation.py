from __future__ import annotations

import asyncio
import copy
import unittest
from types import SimpleNamespace

import discord
from google.genai import errors

from discord_bot import voice_input
from discord_bot.ai import AnswerService, MODEL, TTS_MODEL, TTS_VOICE
from discord_bot.bot import APP_DESCRIPTION, build_bot
from discord_bot.voice_input import (
    MIN_UTTERANCE_BYTES,
    SILENCE_WINDOW_SECONDS,
    VoiceConversationSink,
    pcm_to_wav,
)


class FakeModels:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def generate_content(self, **kwargs: object) -> SimpleNamespace:
        self.calls.append(kwargs)
        if kwargs["model"] == TTS_MODEL:
            return SimpleNamespace(
                candidates=[
                    SimpleNamespace(
                        content=SimpleNamespace(
                            parts=[
                                SimpleNamespace(
                                    inline_data=SimpleNamespace(data=b"fake-wav")
                                )
                            ]
                        )
                    )
                ]
            )
        return SimpleNamespace(
            text='{"transcript":"¿Qué hora es?","answer":"No tengo acceso al reloj."}'
        )


class FakeClient:
    def __init__(self) -> None:
        self.aio = SimpleNamespace(models=FakeModels(), aclose=self._aclose)

    async def _aclose(self) -> None:
        return None


class VoiceConversationTests(unittest.IsolatedAsyncioTestCase):
    async def test_audio_question_and_speech_output_use_expected_models(self) -> None:
        service = AnswerService()
        fake = FakeClient()
        service._client = fake  # type: ignore[assignment]

        answer = await service.answer_audio(11, 22, b"input-wav")
        self.assertEqual(answer, "No tengo acceso al reloj.")
        audio_call = fake.aio.models.calls[0]
        self.assertEqual(audio_call["model"], MODEL)
        audio_part = audio_call["contents"][-1].parts[-1]  # type: ignore[index]
        self.assertEqual(audio_part.inline_data.mime_type, "audio/wav")

        self.assertEqual(await service.synthesize_speech(answer), b"fake-wav")
        speech_call = fake.aio.models.calls[1]
        self.assertEqual(speech_call["model"], TTS_MODEL)
        self.assertEqual(
            speech_call["config"]["speech_config"]["voice_config"]["voice"],  # type: ignore[index]
            TTS_VOICE,
        )
        await service.close()

    async def test_voice_question_retries_temporary_gemini_outages(self) -> None:
        service = AnswerService()
        fake = FakeClient()
        service._client = fake  # type: ignore[assignment]
        original_generate = fake.aio.models.generate_content
        attempts = 0

        async def fail_twice_then_succeed(**kwargs: object) -> SimpleNamespace:
            nonlocal attempts
            if kwargs["model"] == MODEL and attempts < 2:
                attempts += 1
                raise errors.ServerError(503, {})
            return await original_generate(**kwargs)

        fake.aio.models.generate_content = fail_twice_then_succeed
        answer = await service.answer_audio(12, 22, b"input-wav")

        self.assertEqual(answer, "No tengo acceso al reloj.")
        self.assertEqual(attempts, 2)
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

    async def test_bot_registers_one_copy_of_each_command(self) -> None:
        bot = build_bot()
        self.addAsyncCleanup(bot.close)
        self.assertTrue(discord.opus.is_loaded())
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

    def test_pcm_is_wrapped_in_wav_without_disk_storage(self) -> None:
        wav = pcm_to_wav(b"\x00" * 8)
        self.assertEqual(wav[:4], b"RIFF")
        self.assertEqual(wav[8:12], b"WAVE")


if __name__ == "__main__":
    unittest.main()

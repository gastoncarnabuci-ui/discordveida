from __future__ import annotations

import asyncio
import copy
import io
import os
import tempfile
import unittest
import wave
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch
from zoneinfo import ZoneInfo

try:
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
except ModuleNotFoundError as exc:
    raise unittest.SkipTest(f"Optional runtime dependency missing: {exc}") from exc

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
    text_rpm_limit: int | None = None,
    tts_rpm_limit: int | None = None,
    text_interval_seconds: float = 0.0,
    tts_interval_seconds: float = 0.0,
) -> QuotaTracker:
    return QuotaTracker(
        quota_file=Path(tmp_dir) / "quota.json",
        text_limit=text_limit,
        tts_limit=tts_limit,
        rpm_limit=rpm_limit,
        text_rpm_limit=text_rpm_limit,
        tts_rpm_limit=tts_rpm_limit,
        text_interval_seconds=text_interval_seconds,
        tts_interval_seconds=tts_interval_seconds,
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
                speech_call["config"]["speech_config"]["voice_config"]["prebuilt_voice_config"]["voice_name"],  # type: ignore[index]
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
            reply_429 = await service.answer(10, 20, "¿Qué temperatura hace en Marte?")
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
                "live",
                "traducirvoz",
                "buscar",
                "analizarurl",
                "mapa",
                "pensar",
                "transcribir",
                "analizarimagen",
                "dueto",
                "recordar",
            },
        )
        self.assertLessEqual(len(APP_DESCRIPTION), 400)

        templates = [copy.copy(command) for command in commands]
        bot.tree.clear_commands(guild=None)
        guild = discord.Object(id=123456789)
        for command in templates:
            bot.tree.add_command(copy.copy(command), guild=guild)
        synced = bot.tree.get_commands(guild=guild)
        self.assertEqual(len(synced), 17)
        self.assertEqual(len({command.name for command in synced}), 17)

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

    async def test_dave_020_transitions_make_session_ready_and_decoder_decrypts(self) -> None:
        import struct
        from discord_bot import dave_voice

        class FakeDaveSession020:
            def __init__(self, version: int, user_id: int, channel_id: int) -> None:
                self.protocol_version = version
                self.user_id = user_id
                self.channel_id = channel_id
                self.ready = False
                self.can_encrypt = False
                self.passthrough_calls: list[tuple[bool, int | None]] = []
                self.prepared: list[tuple[int, int]] = []
                self.executed: list[int] = []
                self.welcome_rosters: list[list[int] | None] = []
                self.decryptors_ready = False

            def reinit(self, version: int, user_id: int, channel_id: int) -> None:
                self.protocol_version = version
                self.ready = False
                self.decryptors_ready = False

            def reset(self) -> None:
                self.ready = False
                self.decryptors_ready = False

            def get_serialized_key_package(self) -> bytes:
                return b"keypkg"

            def set_external_sender(self, data: bytes) -> None:
                return None

            def process_welcome(self, data: bytes, recognized_user_ids: list[int] | None = None) -> None:
                self.welcome_rosters.append(recognized_user_ids)

            def process_commit(self, data: bytes) -> bool:
                return data != b"ignored"

            def prepare_transition(self, transition_id: int, protocol_version: int) -> None:
                self.prepared.append((transition_id, protocol_version))
                self.ready = True
                self.decryptors_ready = True

            def execute_transition(self, transition_id: int) -> bool:
                self.executed.append(transition_id)
                self.can_encrypt = True
                return True

            def can_passthrough(self, user_id: int) -> bool:
                return self.decryptors_ready

            def set_passthrough_mode(self, enabled: bool, expiry: int | None = None) -> None:
                self.passthrough_calls.append((enabled, expiry))

            def decrypt(self, user_id: int, media_type: object, payload: bytes) -> bytes:
                return b"decrypted:" + payload

        sent_binary: list[tuple[int, bytes]] = []
        sent_ready: list[int] = []

        state = SimpleNamespace(
            dave_session=FakeDaveSession020(1, 999, 777),
            dave_protocol_version=1,
            dave_pending_transitions={},
            dave_downgraded=False,
            connected_user_ids=set(),
            user=SimpleNamespace(id=999),
            voice_client=SimpleNamespace(channel=SimpleNamespace(id=777, members=[])),
        )
        state._execute_transition = dave_voice.DaveVoiceConnectionState._execute_transition.__get__(state)
        state._recover_from_invalid_commit = AsyncMock()

        ws = SimpleNamespace(
            seq_ack=-1,
            _connection=state,
            _hook=AsyncMock(),
            send_binary=AsyncMock(side_effect=lambda op, data: sent_binary.append((op, data))),
            send_transition_ready=AsyncMock(side_effect=lambda tid: sent_ready.append(tid)),
            CLIENTS_CONNECT=11,
            CLIENT_CONNECT=12,
            CLIENT_DISCONNECT=13,
            SESSION_DESCRIPTION=4,
            DAVE_PREPARE_TRANSITION=21,
            MLS_EXTERNAL_SENDER=25,
            MLS_PROPOSALS=27,
            MLS_COMMIT_WELCOME=28,
            MLS_ANNOUNCE_COMMIT_TRANSITION=29,
            MLS_WELCOME=30,
        )

        # 1) CLIENTS_CONNECT populates connected_user_ids
        await dave_voice.DaveVoiceWebSocket.received_message(
            ws, {"op": 11, "d": {"user_ids": ["1216940894733992000"]}}
        )
        self.assertEqual(state.connected_user_ids, {1216940894733992000})

        # 2) MLS_WELCOME passes recognized_user_ids and calls prepare_transition -> ready=True
        welcome_frame = struct.pack(">HBH", 1, 30, 42) + b"welcome-bytes"
        await dave_voice.DaveVoiceWebSocket.received_binary_message(ws, welcome_frame)
        self.assertEqual(
            state.dave_session.welcome_rosters,
            [[999, 1216940894733992000]],
        )
        self.assertEqual(state.dave_session.prepared, [(42, 1)])
        self.assertTrue(state.dave_session.ready)
        self.assertEqual(sent_ready, [42])

        # 3) Execute transition
        await state._execute_transition(42)
        self.assertEqual(state.dave_session.executed, [42])
        self.assertTrue(state.dave_session.can_encrypt)

        # 4) Ignored commit returns without failing or calling _recover_from_invalid_commit
        ignored_commit = struct.pack(">HBH", 2, 29, 43) + b"ignored"
        await dave_voice.DaveVoiceWebSocket.received_binary_message(ws, ignored_commit)
        state._recover_from_invalid_commit.assert_not_awaited()

        # 5) DavePacketDecoder calls decrypt() even when can_passthrough is True and does not set passthrough
        member = SimpleNamespace(id=1216940894733992000)
        fake_vc = SimpleNamespace(
            _connection=state,
            guild=SimpleNamespace(get_member=lambda uid: member if uid == member.id else None),
            client=SimpleNamespace(get_user=lambda uid: None),
            _get_id_from_ssrc=lambda ssrc: member.id,
        )
        fake_sink = SimpleNamespace(voice_client=fake_vc, wants_opus=lambda: True)
        fake_router = SimpleNamespace(sink=fake_sink)

        with (
            patch.object(dave_voice, "has_dave", True),
            patch.object(dave_voice, "MediaType", SimpleNamespace(audio="audio")),
            patch.object(
                dave_voice,
                "VoiceData",
                lambda pkt, src, pcm=b"": SimpleNamespace(packet=pkt, source=src, pcm=pcm),
            ),
        ):
            decoder = dave_voice.DavePacketDecoder(fake_router, 1234)
            decoder._get_cached_member = lambda: member
            decoder._decode_packet = lambda pkt: (pkt, b"pcm")
            decoder._drop_packet = lambda pkt, warn_dave=False: SimpleNamespace(
                packet=pkt, source=None, pcm=b""
            )

            # _sync_dave_session must NOT inject set_passthrough_mode(True, 10)
            self.assertEqual(state.dave_session.passthrough_calls, [])

            # When ready=True & passthrough=True, decrypt() still runs!
            pkt = SimpleNamespace(
                sequence=1,
                timestamp=960,
                decrypted_data=b"cipher",
                is_silence=lambda: False,
            )
            out = decoder._process_packet(pkt)
            self.assertEqual(out.source, member)
            self.assertEqual(out.packet.decrypted_data, b"decrypted:cipher")

            # When ready=False & passthrough=False during warmup, packet drops cleanly without spam
            state.dave_session.ready = False
            state.dave_session.decryptors_ready = False
            pkt2 = SimpleNamespace(
                sequence=2,
                timestamp=1920,
                decrypted_data=b"early",
                is_silence=lambda: False,
            )
            out2 = decoder._process_packet(pkt2)
            self.assertIsNone(out2.source)
            self.assertFalse(decoder._dave_drop_warned)

    async def test_voice_state_monitor_logs_state_changes_without_secrets(self) -> None:
        from discord_bot.voice_state_monitor import (
            capture_voice_client_snapshot,
            watch_voice_client_state,
        )

        secret_sentinel = [11, 22, 33, 44]
        conn = SimpleNamespace(
            state=SimpleNamespace(name="websocket_connected"),
            dave_protocol_version=1,
            dave_downgraded=False,
            dave_pending_transitions={1: 1},
            connected_user_ids={101},
            dave_session=None,
            secret_key=secret_sentinel,
            ws=object(),
        )
        vc = SimpleNamespace(
            guild=SimpleNamespace(id=555),
            channel=SimpleNamespace(id=777),
            _connection=conn,
            is_connected=lambda: True,
            is_listening=lambda: False,
        )

        snap_before = capture_voice_client_snapshot(vc)
        self.assertTrue(snap_before.session_is_none)
        self.assertFalse(snap_before.session_ready)
        self.assertTrue(snap_before.has_secret_key)

        async def mutate_state() -> None:
            await asyncio.sleep(0.03)
            conn.state = SimpleNamespace(name="connected")
            conn.dave_session = SimpleNamespace(
                ready=True,
                can_encrypt=True,
                status="ACTIVE",
                epoch=1,
            )
            conn.dave_pending_transitions = {}
            await asyncio.sleep(0.04)

        stop_event = asyncio.Event()
        with (
            patch.dict(os.environ, {"DEBUG_VOICE": "1"}),
            self.assertLogs("discord_bot.voice_state_monitor", level="INFO") as captured,
        ):
            mutator = asyncio.create_task(mutate_state())
            monitor = asyncio.create_task(
                watch_voice_client_state(vc, interval=0.015, duration=0.3, stop_event=stop_event)
            )
            await mutator
            stop_event.set()
            await monitor

        joined = "\n".join(captured.output)
        self.assertIn("event=monitor_start", joined)
        self.assertIn("event=poll_change", joined)
        self.assertIn("session_is_none:True->False", joined)
        self.assertIn("session_ready:False->True", joined)
        self.assertNotIn("33, 44", joined)

    async def test_sink_flushes_half_second_utterance_and_uses_bot_get_user_fallback(self) -> None:
        received: list[tuple[int, bytes]] = []
        user = SimpleNamespace(id=88, bot=False)
        voice_client = SimpleNamespace(is_playing=lambda: False)
        guild = SimpleNamespace(
            voice_client=voice_client,
            get_member=lambda user_id: None,
        )
        bot = SimpleNamespace(
            get_guild=lambda guild_id: guild,
            get_user=lambda user_id: user if user_id == user.id else None,
        )

        async def handle(user_id: int, wav: bytes) -> None:
            received.append((user_id, wav))

        sink = VoiceConversationSink(bot, 22, handle)
        half_sec_plus_pcm = b"\x00" * int(voice_input.SAMPLE_RATE * voice_input.CHANNELS * voice_input.SAMPLE_WIDTH * 0.6)
        sink.write(user, SimpleNamespace(pcm=half_sec_plus_pcm))
        await asyncio.sleep(SILENCE_WINDOW_SECONDS + 0.15)

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0][0], user.id)
        sink.cleanup()
        await asyncio.sleep(0)

    async def test_empty_voice_transcript_does_not_trigger_cooldown_on_next_speech(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = AnswerService(quota_tracker=_make_temp_tracker(tmp_dir))
            fake = FakeClient()
            service._client = fake  # type: ignore[assignment]
            responses = iter(
                [
                    SimpleNamespace(text='{"transcript":"","answer":""}'),
                    SimpleNamespace(text='{"transcript":"¿Cuánto falta?","answer":"Qué tal."}'),
                ]
            )

            async def scripted_generate(**kwargs: object) -> SimpleNamespace:
                return next(responses)

            fake.aio.models.generate_content = scripted_generate

            first = await service.answer_audio(99, 10, b"silence-wav")
            self.assertEqual(first, "")
            second = await service.answer_audio(99, 10, b"speech-wav")
            self.assertEqual(second, "Qué tal.")
            await service.close()

    async def test_voice_output_sends_fallback_on_missing_speak_perm_and_playback_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = AnswerService(quota_tracker=_make_temp_tracker(tmp_dir))
            fake = FakeClient()
            service._client = fake  # type: ignore[assignment]

            fallback_channel = SimpleNamespace(send=AsyncMock())
            voice_channel = SimpleNamespace(
                permissions_for=lambda member: SimpleNamespace(speak=False),
            )
            voice_client = SimpleNamespace(
                is_connected=lambda: True,
                channel=voice_channel,
                play=MagicMock(),
                stop=MagicMock(),
            )
            bot_member = SimpleNamespace(
                voice=SimpleNamespace(mute=False, self_mute=False, suppress=False)
            )
            guild = SimpleNamespace(id=55, voice_client=voice_client, me=bot_member)
            fake_bot = SimpleNamespace(get_guild=lambda gid: guild if gid == 55 else None)
            output = VoiceOutput(fake_bot, service)  # type: ignore[arg-type]

            await output.enqueue(55, "Sin permiso", fallback_channel=fallback_channel)
            await asyncio.sleep(0.05)
            fallback_channel.send.assert_awaited_once()
            self.assertIn("Sin permiso", fallback_channel.send.await_args.args[0])

            # Now allow speak permission, but make voice_client.play trigger an error callback
            fallback_channel.send.reset_mock()
            voice_channel.permissions_for = lambda member: SimpleNamespace(speak=True)

            def fake_play(source: object, *, after: object = None) -> None:
                if callable(after):
                    after(RuntimeError("ffmpeg pipe died"))

            voice_client.play = fake_play
            with patch("discord.FFmpegPCMAudio", return_value=object()):
                await output.enqueue(55, "Error de audio", fallback_channel=fallback_channel)
                await asyncio.sleep(0.05)

            fallback_channel.send.assert_awaited_once()
            self.assertIn("Error de audio", fallback_channel.send.await_args.args[0])
            await output.close()
            await service.close()

    def test_dave_voice_client_logs_warning_when_session_cannot_encrypt(self) -> None:
        from discord_bot import dave_voice

        session = SimpleNamespace(ready=True, can_encrypt=False, epoch=1)
        conn = SimpleNamespace(
            dave_session=session,
            can_encrypt=True,
            dave_protocol_version=1,
            dave_pending_transitions={},
        )
        fake_vc = SimpleNamespace(
            _connection=conn,
            _encrypt_drop_warned=False,
        )
        with self.assertLogs("discord_bot.dave_voice", level="WARNING") as captured:
            pkt = dave_voice.DaveVoiceRecvClient._get_voice_packet(fake_vc, b"opus")  # type: ignore[arg-type]
        self.assertIsNone(pkt)
        self.assertTrue(fake_vc._encrypt_drop_warned)
        self.assertIn("DAVE encryption is not ready", "\n".join(captured.output))

    def test_voice_packet_diagnostics_distinguishes_valid_audio_silence_and_dave_drops(self) -> None:
        from discord_bot.voice_packet_diag import VoicePacketDiagnostics, inspect_pcm_frame

        valid_pcm = b"\x00\x04\x00\xfc" * 480
        silent_pcm = b"\x00\x00\x00\x00" * 480
        invalid_pcm = b"\x01\x02\x03"

        valid_info = inspect_pcm_frame(valid_pcm)
        self.assertTrue(valid_info.is_valid_audio)
        self.assertFalse(valid_info.is_silence)
        self.assertGreater(valid_info.peak_abs, 0)

        silent_info = inspect_pcm_frame(silent_pcm)
        self.assertFalse(silent_info.is_valid_audio)
        self.assertTrue(silent_info.is_silence)

        invalid_info = inspect_pcm_frame(invalid_pcm)
        self.assertFalse(invalid_info.aligned_pcm16_stereo)
        self.assertFalse(invalid_info.is_valid_audio)

        diag = VoicePacketDiagnostics(report_interval_seconds=0.0)
        with (
            patch.dict(os.environ, {"DEBUG_VOICE": "1"}),
            self.assertLogs("discord_bot.voice_packet_diag", level="INFO") as captured,
        ):
            diag.record_dave_drop(
                10,
                20,
                "session_is_none",
                session_is_none=True,
                ready=False,
                protocol_version=1,
            )
            diag.record_dave_decrypt(10, 20, 48, passthrough=False)
            diag.record_sink_packet(10, 20, silent_pcm)
            diag.record_sink_packet(10, 20, valid_pcm)
            diag.record_utterance_stage(10, 20, "forwarded_to_ai", pcm=valid_pcm, detail="wav_bytes=1964")

        snap = diag.get_snapshot(10, 20)
        self.assertEqual(snap["dave_dropped_packets"], {"session_is_none": 1})
        self.assertEqual(snap["dave_decrypted_packets"], 1)
        self.assertEqual(snap["sink_packets_silent"], 1)
        self.assertEqual(snap["sink_packets_valid_audio"], 1)
        logs = "\n".join(captured.output)
        self.assertIn("stage=dave_drop reason=session_is_none", logs)
        self.assertIn("stage=sink_silence_only", logs)
        self.assertIn("stage=forwarded_to_ai valid_audio=True", logs)

    def test_dave_voice_client_drops_unencrypted_packet_when_session_is_none(self) -> None:
        from discord_bot import dave_voice

        conn = SimpleNamespace(
            dave_session=None,
            can_encrypt=False,
            dave_protocol_version=1,
            dave_downgraded=False,
            dave_pending_transitions={},
        )
        fake_vc = SimpleNamespace(
            _connection=conn,
            _encrypt_drop_warned=False,
        )
        with self.assertLogs("discord_bot.dave_voice", level="WARNING") as captured:
            pkt = dave_voice.DaveVoiceRecvClient._get_voice_packet(fake_vc, b"opus")  # type: ignore[arg-type]
        self.assertIsNone(pkt)
        self.assertIn("session_is_none=True", "\n".join(captured.output))

    async def test_voice_output_sends_fallback_when_dave_encryption_times_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = AnswerService(quota_tracker=_make_temp_tracker(tmp_dir))
            fake = FakeClient()
            service._client = fake  # type: ignore[assignment]

            fallback_channel = SimpleNamespace(send=AsyncMock())
            voice_channel = SimpleNamespace(
                permissions_for=lambda member: SimpleNamespace(speak=True),
            )
            voice_client = SimpleNamespace(
                is_connected=lambda: True,
                channel=voice_channel,
                wait_until_dave_ready=AsyncMock(return_value=False),
                play=MagicMock(),
                stop=MagicMock(),
            )
            bot_member = SimpleNamespace(
                voice=SimpleNamespace(mute=False, self_mute=False, suppress=False)
            )
            guild = SimpleNamespace(id=55, voice_client=voice_client, me=bot_member)
            fake_bot = SimpleNamespace(get_guild=lambda gid: guild if gid == 55 else None)
            output = VoiceOutput(fake_bot, service)  # type: ignore[arg-type]

            await output.enqueue(55, "Saludo pendiente", fallback_channel=fallback_channel)
            await asyncio.sleep(0.05)

            voice_client.wait_until_dave_ready.assert_awaited_once()
            voice_client.play.assert_not_called()
            fallback_channel.send.assert_awaited_once()
            self.assertIn("DAVE", fallback_channel.send.await_args.args[0])
            await output.close()
            await service.close()

    async def test_escuchar_speaks_hola_greeting_when_activated(self) -> None:
        with (
            patch("discord.opus.is_loaded", return_value=True),
            patch("discord.opus.load_opus"),
        ):
            bot = build_bot()
        self.addAsyncCleanup(bot.close)

        escuchar_cmd = next(c for c in bot.tree.get_commands() if c.name == "escuchar")
        owner_role = SimpleNamespace(id=1, name="Owners:purple_heart:")
        text_channel = SimpleNamespace(id=300, name="general", send=AsyncMock())

        class FakeVoiceClient(voice_recv.VoiceRecvClient):
            def __init__(self, voice_ch: object) -> None:
                self.channel = voice_ch
                self.listen = MagicMock()
                self.wait_until_dave_ready = AsyncMock(return_value=True)

            def is_connected(self) -> bool:
                return True

            def is_listening(self) -> bool:
                return False

        voice_channel = SimpleNamespace(
            id=777,
            mention="<#777>",
            permissions_for=lambda m: SimpleNamespace(speak=True),
        )
        vc = FakeVoiceClient(voice_channel)
        guild = SimpleNamespace(
            id=10,
            voice_client=vc,
            me=None,
            text_channels=[text_channel],
        )
        member = MagicMock(spec=discord.Member)
        member.display_name = "Tester"
        member.roles = [owner_role]
        member.voice = SimpleNamespace(channel=voice_channel)
        interaction = SimpleNamespace(
            guild=guild,
            guild_id=guild.id,
            channel=text_channel,
            user=member,
            response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
            followup=SimpleNamespace(send=AsyncMock()),
        )

        with patch.object(VoiceOutput, "enqueue", new=AsyncMock(return_value=True)) as mock_enqueue:
            await escuchar_cmd.callback(interaction)  # type: ignore[arg-type]

        vc.wait_until_dave_ready.assert_awaited_once()
        vc.listen.assert_called_once()
        mock_enqueue.assert_awaited_once()
        self.assertEqual(mock_enqueue.await_args.args[0], guild.id)
        self.assertIn("Hola", mock_enqueue.await_args.args[1])

    async def test_tts_uses_masculine_voice_and_style(self) -> None:
        self.assertEqual(TTS_VOICE, "Charon")
        with tempfile.TemporaryDirectory() as tmp_dir:
            service = AnswerService(quota_tracker=_make_temp_tracker(tmp_dir))
            fake = FakeClient()
            service._client = fake  # type: ignore[assignment]
            await service.synthesize_speech("Hola mundo.")
            speech_call = fake.aio.models.calls[0]
            style = speech_call["contents"][0]["parts"][0]["speech_metadata"]["style"]  # type: ignore[index]
            self.assertIn("masculine", style.lower())
            self.assertNotIn("anime", style.lower())
            await service.close()

    async def test_raw_packet_window_hook_logs_packet_counts_and_dave_drops(self) -> None:
        from discord_bot.voice_packet_diag import VoicePacketDiagnostics

        self.assertEqual(voice_input.RAW_PACKET_DIAG_WINDOW_SECONDS, 30.0)
        diag = VoicePacketDiagnostics(report_interval_seconds=60.0)
        member = SimpleNamespace(id=321, bot=False)
        voice_client = SimpleNamespace(is_playing=lambda: False)
        guild = SimpleNamespace(
            voice_client=voice_client,
            get_member=lambda uid: member if uid == member.id else None,
        )
        bot = SimpleNamespace(get_guild=lambda gid: guild)

        async def handle(user_id: int, wav: bytes) -> None:
            return None

        with (
            patch.dict(os.environ, {"DEBUG_VOICE": "1"}),
            self.assertLogs("discord_bot.voice_input", level="INFO") as captured,
        ):
            sink = VoiceConversationSink(
                bot,
                42,
                handle,
                diagnostics=diag,
                raw_packet_window_seconds=0.04,
            )
            sink.write(
                member,
                SimpleNamespace(
                    pcm=b"\x01\x02\x03\x04" * 20,
                    packet=SimpleNamespace(decrypted_data=b"opus-frame"),
                ),
            )
            await asyncio.sleep(0.06)
            # Second window with 0 sink packets but a DAVE drop before sink
            diag.record_dave_drop(42, member.id, "session_is_none", session_is_none=True, ready=False, protocol_version=1)
            await asyncio.sleep(0.06)

            sink.cleanup()
            await asyncio.sleep(0)
        joined = "\n".join(captured.output)
        self.assertIn("TEMP_RAW_PACKET_WINDOW", joined)
        self.assertIn("sink_packets=1 sink_pcm_bytes=80 raw_decrypted_payload_bytes=10", joined)
        self.assertIn("verdict=stream_reached_sink", joined)
        self.assertIn("verdict=dropped_before_sink_by_dave", joined)

    def test_voice_packet_diagnostics_persists_dashboard_json(self) -> None:
        import json
        from discord_bot.voice_packet_diag import VoicePacketDiagnostics

        with tempfile.TemporaryDirectory() as tmp_dir:
            diag_file = Path(tmp_dir) / "voice_diagnostics.json"
            diag = VoicePacketDiagnostics(report_interval_seconds=0.0, persist_path=diag_file)
            diag.record_dave_state(
                {
                    "guild_id": 10,
                    "channel_id": 20,
                    "connected": True,
                    "listening": True,
                    "conn_state": "connected",
                    "dave_protocol_version": 1,
                    "dave_downgraded": False,
                    "pending_transitions": [],
                    "connected_user_count": 2,
                    "session_is_none": False,
                    "session_ready": True,
                    "session_can_encrypt": True,
                    "session_status": "ACTIVE",
                    "session_epoch": "1",
                    "has_secret_key": True,
                    "has_ws": True,
                },
                event="execute_transition:1",
            )
            diag.record_raw_window(
                guild_id=10,
                window_seconds=30.0,
                final=False,
                sink_packets=4,
                sink_pcm_bytes=15360,
                raw_decrypted_payload_bytes=200,
                user_none_packets=0,
                users=[99],
                dave_decrypted_delta=4,
                dave_drops_delta=0,
                dave_drops_total={},
                verdict="stream_reached_sink",
            )
            self.assertTrue(diag_file.exists())
            saved = json.loads(diag_file.read_text(encoding="utf-8"))
            self.assertTrue(saved["decryption_status"]["session_ready"])
            self.assertEqual(saved["windows"][0]["verdict"], "stream_reached_sink")
            self.assertGreaterEqual(len(saved["events"]), 2)

    async def test_reaction_service_uses_decisions_api_natural_language_and_flash_lite_fallback(self) -> None:
        from discord_bot.reactions import DECISIONS_ENDPOINT, NATURAL_LANGUAGE_ENDPOINT, MessageReactionService

        calls: list[tuple[str, dict[str, str], dict[str, object]]] = []
        mono = 100.0

        async def fake_request(
            url: str,
            headers: dict[str, str],
            payload: dict[str, object],
        ) -> tuple[int, dict[str, object]]:
            calls.append((url, headers, payload))
            if url == DECISIONS_ENDPOINT:
                return (
                    200,
                    {
                        "answers": {
                            "should_react": {"type": "noul", "noul": 0.91, "confidence": 0.91},
                            "reaction": {"type": "choice", "choice": "funny", "confidence": 0.82},
                        }
                    },
                )
            if url == NATURAL_LANGUAGE_ENDPOINT:
                return (200, {"documentSentiment": {"score": 0.85, "magnitude": 1.1}})
            return (200, {"candidates": [{"content": {"parts": [{"text": '{"react": true, "emoji": "🎉"}'}]}}]})

        decisions_svc = MessageReactionService(
            api_key="react-key-1",
            cooldown_seconds=5.0,
            request_fn=fake_request,
            monotonic_fn=lambda: mono,
        )
        emoji = await decisions_svc.choose_reaction(123, "Qué buen chiste tiraste recién jajaja")
        self.assertEqual(emoji, "😂")
        self.assertEqual(calls[0][0], DECISIONS_ENDPOINT)
        self.assertEqual(calls[0][1]["x-goog-api-key"], "react-key-1")

        # Cooldown blocks immediate second reaction in same channel
        self.assertIsNone(await decisions_svc.choose_reaction(123, "Otro mensaje seguido"))

        # Google Cloud Natural Language API with dedicated GOOGLE_LANGUAGE_API_KEY
        nl_svc = MessageReactionService(
            language_api_key="nl-key-2",
            cooldown_seconds=0.0,
            request_fn=fake_request,
            monotonic_fn=lambda: mono,
        )
        self.assertEqual(nl_svc.active_provider(), "natural_language")
        nl_emoji = await nl_svc.choose_reaction(456, "Me encantó cómo quedó el bot")
        self.assertEqual(nl_emoji, "💜")
        self.assertEqual(calls[1][0], NATURAL_LANGUAGE_ENDPOINT)
        self.assertEqual(calls[1][1]["x-goog-api-key"], "nl-key-2")

        # Decisions 404 gracefully falls back to gemini-3.1-flash-lite
        async def fallback_request(
            url: str,
            headers: dict[str, str],
            payload: dict[str, object],
        ) -> tuple[int, dict[str, object]]:
            if url == DECISIONS_ENDPOINT:
                return 404, {"error": {"code": 404}}
            return (
                200,
                {"candidates": [{"content": {"parts": [{"text": '{"react": true, "emoji": "🎉"}'}]}}]},
            )

        fb_svc = MessageReactionService(
            api_key="react-key-3",
            cooldown_seconds=0.0,
            request_fn=fallback_request,
            monotonic_fn=lambda: mono,
        )
        self.assertEqual(await fb_svc.choose_reaction(789, "Ganamos el torneo hoy!"), "🎉")
        self.assertEqual(fb_svc.active_provider(), "flash_lite")

        # gemini-embedding-2 embeds prototypes once and classifies messages without Cloud Language API
        from discord_bot.reactions import BATCH_EMBEDDING_ENDPOINT, _EMBEDDING_PROTOTYPES

        async def embed_request(
            url: str,
            headers: dict[str, str],
            payload: dict[str, object],
        ) -> tuple[int, dict[str, object]]:
            if url == BATCH_EMBEDDING_ENDPOINT:
                # 7 orthogonal-ish vectors; prototype index 1 is "celebrate"
                vecs = [
                    [1.0 if i == idx else 0.0 for i in range(len(_EMBEDDING_PROTOTYPES))]
                    for idx in range(len(_EMBEDDING_PROTOTYPES))
                ]
                return 200, {"embeddings": [{"values": v} for v in vecs]}
            return 200, {"embedding": {"values": [0.0, 0.99, 0.0, 0.0, 0.0, 0.0, 0.0]}}

        emb_svc = MessageReactionService(
            provider="embedding",
            api_key="embed-key-4",
            cooldown_seconds=0.0,
            request_fn=embed_request,
            monotonic_fn=lambda: mono,
        )
        self.assertEqual(await emb_svc.choose_reaction(999, "Campeones hoy!"), "🎉")

    async def test_bot_reacts_with_secondary_google_api_and_addresses_user_every_reply(self) -> None:
        from discord_bot.reactions import MessageReactionService

        async def mock_react_request(url: str, headers: dict[str, str], payload: dict[str, object]):
            return (
                200,
                {
                    "answers": {
                        "should_react": {"type": "noul", "noul": 0.9, "confidence": 0.9},
                        "reaction": {"type": "choice", "choice": "agree", "confidence": 0.8},
                    }
                },
            )

        with tempfile.TemporaryDirectory() as tmp_dir:
            answer_service = AnswerService(quota_tracker=_make_temp_tracker(tmp_dir))
            fake_client = FakeClient()
            answer_service._client = fake_client  # type: ignore[assignment]
            reaction_service = MessageReactionService(
                api_key="separate-google-key",
                cooldown_seconds=0.0,
                request_fn=mock_react_request,
            )

            with (
                patch("discord.opus.is_loaded", return_value=True),
                patch("discord.opus.load_opus"),
            ):
                bot = build_bot(
                    answer_service=answer_service,
                    reaction_service=reaction_service,
                )
            self.addAsyncCleanup(bot.close)

            bot_user = SimpleNamespace(id=1, name="VeidaBot")
            author = SimpleNamespace(id=50, bot=False, display_name="Gaston", name="gaston_ui")
            channel = SimpleNamespace(
                id=999,
                name="general",
                send=AsyncMock(),
                typing=lambda: AsyncMock(__aenter__=AsyncMock(), __aexit__=AsyncMock()),
            )
            guild = SimpleNamespace(id=77, text_channels=[channel], voice_client=None)

            # 1) Normal message in #general -> reacts with emoji via Google API without replying
            general_msg = SimpleNamespace(
                author=author,
                mentions=[],
                reference=None,
                guild=guild,
                channel=channel,
                content="Qué gran día para programar",
                reply=AsyncMock(),
                add_reaction=AsyncMock(),
            )
            with patch.object(type(bot), "user", new_callable=PropertyMock, return_value=bot_user):
                await bot.on_message(general_msg)
                await asyncio.sleep(0.05)

            general_msg.reply.assert_not_awaited()
            general_msg.add_reaction.assert_awaited_once_with("👍")

            # 2) Direct mention -> replies addressing the user's name
            mention_msg = SimpleNamespace(
                author=author,
                mentions=[bot_user],
                reference=None,
                guild=guild,
                channel=channel,
                content="<@1> ¿Cómo estás?",
                reply=AsyncMock(),
                add_reaction=AsyncMock(),
            )
            with patch.object(type(bot), "user", new_callable=PropertyMock, return_value=bot_user):
                await bot.on_message(mention_msg)
                await asyncio.sleep(0.05)

            mention_msg.reply.assert_awaited_once()
            replied_text = mention_msg.reply.await_args.args[0]
            self.assertTrue(replied_text.startswith("Gaston, "), replied_text)

            # 3) /preguntar -> replies addressing the user's name
            answer_service._last_request.clear()
            preguntar_cmd = next(c for c in bot.tree.get_commands() if c.name == "preguntar")
            interaction = SimpleNamespace(
                guild_id=None,
                channel_id=999,
                user=author,
                response=SimpleNamespace(defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await preguntar_cmd.callback(interaction, "¿Qué hora es?")  # type: ignore[arg-type]
            slash_text = interaction.followup.send.await_args.args[0]
            self.assertTrue(slash_text.startswith("Gaston, "), slash_text)

            # 4) Voice utterance via /escuchar -> queues TTS reply addressing the speaker's name
            answer_service._last_request.clear()
            escuchar_cmd = next(c for c in bot.tree.get_commands() if c.name == "escuchar")
            owner_role = SimpleNamespace(id=1, name="Owners:purple_heart:")

            class FakeVoiceClient(voice_recv.VoiceRecvClient):
                def __init__(self, voice_ch: object) -> None:
                    self.channel = voice_ch
                    self.captured_sink = None
                    self.wait_until_dave_ready = AsyncMock(return_value=True)

                def listen(self, sink: object) -> None:
                    self.captured_sink = sink

                def is_connected(self) -> bool:
                    return True

                def is_listening(self) -> bool:
                    return False

            voice_ch = SimpleNamespace(id=888, mention="<#888>")
            vc = FakeVoiceClient(voice_ch)
            voice_guild = SimpleNamespace(
                id=77,
                voice_client=vc,
                me=None,
                text_channels=[channel],
                get_member=lambda uid: author if uid == author.id else None,
            )
            owner = MagicMock(spec=discord.Member)
            owner.display_name = "Gaston"
            owner.roles = [owner_role]
            owner.voice = SimpleNamespace(channel=voice_ch)
            voice_interaction = SimpleNamespace(
                guild=voice_guild,
                guild_id=voice_guild.id,
                channel=channel,
                user=owner,
                response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            with (
                patch.object(type(bot), "get_guild", return_value=voice_guild),
                patch.object(VoiceOutput, "enqueue", new=AsyncMock(return_value=True)) as mock_enqueue,
            ):
                await escuchar_cmd.callback(voice_interaction)  # type: ignore[arg-type]
                mock_enqueue.reset_mock()
                assert vc.captured_sink is not None
                await vc.captured_sink._on_utterance(author.id, b"RIFFfakewav")
                vc.captured_sink.cleanup()
                await asyncio.sleep(0)

            mock_enqueue.assert_awaited_once()
            spoken_text = mock_enqueue.await_args.args[1]
            self.assertTrue(spoken_text.startswith("Gaston, "), spoken_text)

    async def test_503_falls_back_to_flash_lite_refunds_quota_on_total_failure_and_skips_tts(self) -> None:
        from discord_bot.ai import FALLBACK_MODEL, gemini_error_reply

        self.assertIn("saturados", gemini_error_reply(503).lower())
        self.assertNotIn("revisa la clave", gemini_error_reply(503).lower())

        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = _make_temp_tracker(tmp_dir, text_limit=5, tts_limit=2, rpm_limit=20)
            service = AnswerService(quota_tracker=tracker, sleep_fn=AsyncMock())
            fake = FakeClient()
            service._client = fake  # type: ignore[assignment]
            original_generate = fake.aio.models.generate_content
            called_models: list[str] = []

            async def model_503_then_fallback(**kwargs: object) -> SimpleNamespace:
                called_models.append(str(kwargs["model"]))
                if kwargs["model"] == MODEL:
                    raise errors.ServerError(503, {})
                return await original_generate(**kwargs)

            fake.aio.models.generate_content = model_503_then_fallback
            text, ok = await service.answer_audio_result(12, 22, b"input-wav")
            self.assertTrue(ok)
            self.assertEqual(text, "No tengo acceso al reloj.")
            self.assertEqual(called_models, [MODEL, MODEL, MODEL, FALLBACK_MODEL])
            self.assertEqual(tracker.snapshot()["text"], 1)

            # If both primary and fallback fail with 503, quota is refunded and ok=False
            async def always_503(**kwargs: object) -> SimpleNamespace:
                raise errors.ServerError(503, {})

            fake.aio.models.generate_content = always_503
            service._last_request.clear()
            err_text, err_ok = await service.answer_audio_result(12, 22, b"input-wav")
            self.assertFalse(err_ok)
            self.assertIn("503", err_text)
            self.assertEqual(tracker.snapshot()["text"], 1)

            with self.assertRaises(errors.ServerError):
                await service.synthesize_speech("Prueba fallida")
            self.assertEqual(tracker.snapshot()["tts"], 0)
            await service.close()

    async def test_voice_utterance_ai_error_sends_text_instead_of_tts_and_dave_suppresses_sporadic_drops(self) -> None:
        from discord_bot import dave_voice
        from discord_bot.voice_packet_diag import VoicePacketDiagnostics

        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = _make_temp_tracker(tmp_dir, text_limit=5, tts_limit=2, rpm_limit=20)
            answer_service = AnswerService(quota_tracker=tracker, sleep_fn=AsyncMock())
            fake = FakeClient()
            answer_service._client = fake  # type: ignore[assignment]

            async def always_503(**kwargs: object) -> SimpleNamespace:
                raise errors.ServerError(503, {})

            fake.aio.models.generate_content = always_503

            with (
                patch("discord.opus.is_loaded", return_value=True),
                patch("discord.opus.load_opus"),
            ):
                bot = build_bot(answer_service=answer_service)
            self.addAsyncCleanup(bot.close)

            escuchar_cmd = next(c for c in bot.tree.get_commands() if c.name == "escuchar")
            owner_role = SimpleNamespace(id=1, name="Owners:purple_heart:")
            text_channel = SimpleNamespace(id=300, name="general", send=AsyncMock())

            class FakeVoiceClient(voice_recv.VoiceRecvClient):
                def __init__(self, voice_ch: object) -> None:
                    self.channel = voice_ch
                    self.captured_sink = None
                    self.wait_until_dave_ready = AsyncMock(return_value=True)

                def listen(self, sink: object) -> None:
                    self.captured_sink = sink

                def is_connected(self) -> bool:
                    return True

                def is_listening(self) -> bool:
                    return False

            voice_ch = SimpleNamespace(id=888, mention="<#888>")
            vc = FakeVoiceClient(voice_ch)
            author = SimpleNamespace(id=50, bot=False, display_name="Gaston", name="gaston_ui")
            guild = SimpleNamespace(
                id=77,
                voice_client=vc,
                me=None,
                text_channels=[text_channel],
                get_member=lambda uid: author if uid == author.id else None,
            )
            owner = MagicMock(spec=discord.Member)
            owner.display_name = "Gaston"
            owner.roles = [owner_role]
            owner.voice = SimpleNamespace(channel=voice_ch)
            interaction = SimpleNamespace(
                guild=guild,
                guild_id=guild.id,
                channel=text_channel,
                user=owner,
                response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )

            with (
                patch.object(type(bot), "get_guild", return_value=guild),
                patch.object(VoiceOutput, "enqueue", new=AsyncMock(return_value=True)) as mock_enqueue,
            ):
                await escuchar_cmd.callback(interaction)  # type: ignore[arg-type]
                mock_enqueue.reset_mock()
                text_channel.send.reset_mock()
                assert vc.captured_sink is not None
                await vc.captured_sink._on_utterance(author.id, b"RIFFfakewav")
                vc.captured_sink.cleanup()
                await asyncio.sleep(0)

            mock_enqueue.assert_not_awaited()
            text_channel.send.assert_awaited_once()
            sent_fallback = text_channel.send.await_args.args[0]
            self.assertIn("Gaston,", sent_fallback)
            self.assertIn("503", sent_fallback)

        # DAVE decoder ignores unencrypted Opus silence frames and avoids WARNING spam post-ready
        diag = VoicePacketDiagnostics(report_interval_seconds=0.0)
        member = SimpleNamespace(id=12345)
        session = SimpleNamespace(
            ready=True,
            can_passthrough=lambda uid: False,
            decrypt=MagicMock(side_effect=[b"ok1", RuntimeError("dtx"), b"ok2", RuntimeError("dtx2")]),
        )
        conn = SimpleNamespace(dave_session=session, dave_protocol_version=1)
        fake_vc = SimpleNamespace(
            _connection=conn,
            guild=SimpleNamespace(id=1, get_member=lambda uid: member),
            client=SimpleNamespace(get_user=lambda uid: None),
            _get_id_from_ssrc=lambda ssrc: member.id,
        )
        fake_sink = SimpleNamespace(voice_client=fake_vc, wants_opus=lambda: True)
        fake_router = SimpleNamespace(sink=fake_sink)

        with (
            patch.object(dave_voice, "has_dave", True),
            patch.object(dave_voice, "MediaType", SimpleNamespace(audio="audio")),
            patch.object(dave_voice, "get_voice_packet_diagnostics", return_value=diag),
            patch.object(
                dave_voice,
                "VoiceData",
                lambda pkt, src, pcm=b"": SimpleNamespace(packet=pkt, source=src, pcm=pcm),
            ),
        ):
            decoder = dave_voice.DavePacketDecoder(fake_router, 111)
            decoder._get_cached_member = lambda: member
            decoder._decode_packet = lambda pkt: (pkt, b"pcm")
            decoder._drop_packet = lambda pkt, warn_dave=False: SimpleNamespace(packet=pkt, source=None, pcm=b"")

            silence_pkt = SimpleNamespace(sequence=1, timestamp=1, decrypted_data=b"\xf8\xff\xfe", is_silence=lambda: False)
            out_silence = decoder._process_packet(silence_pkt)
            self.assertEqual(out_silence.source, member)
            self.assertEqual(session.decrypt.call_count, 0)

            with (
                patch.dict(os.environ, {"DEBUG_VOICE": "1"}),
                self.assertLogs("discord_bot.voice_packet_diag", level="INFO") as diag_logs,
            ):
                for seq in range(2, 6):
                    pkt = SimpleNamespace(sequence=seq, timestamp=seq * 960, decrypted_data=b"cipher", is_silence=lambda: False)
                    decoder._process_packet(pkt)

            warnings = [line for line in diag_logs.output if "WARNING:" in line]
            self.assertEqual(warnings, [])
            snap = diag.get_snapshot(1, member.id)
            self.assertEqual(snap["dave_decrypted_packets"], 2)
            self.assertEqual(snap["dave_dropped_packets"]["decrypt_failed"], 2)

    async def test_default_free_tier_models_and_env_override(self) -> None:
        import os
        from discord_bot.ai import FALLBACK_MODEL, FALLBACK_TTS_MODEL

        self.assertEqual(MODEL, "gemini-3.1-flash-lite")
        self.assertEqual(TTS_MODEL, "gemini-3.8-flash-lite-tts")
        self.assertEqual(FALLBACK_MODEL, "gemini-4-hydrogen")
        self.assertEqual(FALLBACK_TTS_MODEL, "gemini-3.8-flash-tts")

        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch.dict(
                os.environ,
                {
                    "GEMINI_MODEL": "gemini-3.1-flash-lite",
                    "GEMINI_FALLBACK_MODEL": "gemini-4-hydrogen",
                    "GEMINI_TTS_MODEL": "gemini-3.8-flash-lite-tts",
                    "GEMINI_TTS_VOICE": "Fenrir",
                },
                clear=False,
            ):
                service = AnswerService(quota_tracker=_make_temp_tracker(tmp_dir))
                self.assertEqual(service.model, "gemini-3.1-flash-lite")
                self.assertEqual(service.fallback_model, "gemini-4-hydrogen")
                self.assertEqual(service.tts_model, "gemini-3.8-flash-lite-tts")
                self.assertEqual(service.tts_voice, "Fenrir")
                await service.close()

    async def test_canned_simple_greetings_skip_api_and_tts_cache_reuses_prerecorded_wav(self) -> None:
        from discord_bot.canned_responses import TtsAudioCache

        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = _make_temp_tracker(tmp_dir, text_limit=5, tts_limit=5)
            cache = TtsAudioCache(cache_dir=Path(tmp_dir) / "tts_cache", enabled=True)
            service = AnswerService(quota_tracker=tracker, tts_cache=cache)
            fake = FakeClient()
            service._client = fake  # type: ignore[assignment]

            greeting_reply = await service.answer(1, 2, "Hola, ¿cómo estás?")
            self.assertIn("cien por ciento", greeting_reply.lower())
            self.assertEqual(len(fake.aio.models.calls), 0)
            self.assertEqual(tracker.snapshot()["text"], 0)

            # Voice transcript matching a simple greeting normalizes to the canned reply
            async def return_greeting_json(**kwargs: object) -> SimpleNamespace:
                if kwargs["model"] == service.tts_model:
                    return await FakeModels.generate_content(fake.aio.models, **kwargs)
                fake.aio.models.calls.append(kwargs)
                return SimpleNamespace(
                    text='{"transcript":"hola, cómo estás","answer":"Respuesta larga generada"}'
                )

            fake.aio.models.generate_content = return_greeting_json
            voice_text, voice_ok = await service.answer_audio_result(9, 2, b"input-wav")
            self.assertTrue(voice_ok)
            self.assertEqual(voice_text, greeting_reply)
            self.assertEqual(tracker.snapshot()["text"], 1)

            # First synthesis generates & persists WAV; second call reuses disk/memory cache with 0 TTS calls
            wav1 = await service.synthesize_speech(voice_text)
            wav2 = await service.synthesize_speech(voice_text)
            self.assertEqual(wav1, wav2)
            self.assertEqual(wav1[:4], b"RIFF")
            self.assertEqual(tracker.snapshot()["tts"], 1)
            tts_calls = [c for c in fake.aio.models.calls if c["model"] == service.tts_model]
            self.assertEqual(len(tts_calls), 1)

            # Fresh cache instance pointing at the same directory also hits persisted WAV
            reloaded_cache = TtsAudioCache(cache_dir=Path(tmp_dir) / "tts_cache", enabled=True)
            service2 = AnswerService(
                quota_tracker=_make_temp_tracker(tmp_dir, text_limit=5, tts_limit=5),
                tts_cache=reloaded_cache,
            )
            service2._client = fake  # type: ignore[assignment]
            wav3 = await service2.synthesize_speech(voice_text)
            self.assertEqual(wav3, wav1)
            tts_calls_after = [c for c in fake.aio.models.calls if c["model"] == service.tts_model]
            self.assertEqual(len(tts_calls_after), 1)

            await service.close()
            await service2.close()

    async def test_free_tier_interval_pacing_waits_automatically_between_voice_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            mono = 1000.0
            sleeps: list[float] = []

            async def fake_sleep(seconds: float) -> None:
                nonlocal mono
                sleeps.append(seconds)
                mono += seconds

            tracker = QuotaTracker(
                quota_file=Path(tmp_dir) / "quota.json",
                text_limit=20,
                tts_limit=20,
                text_rpm_limit=5,
                tts_rpm_limit=5,
                text_interval_seconds=35.0,
                tts_interval_seconds=35.0,
                now_fn=lambda: datetime(2026, 11, 28, 12, 0, 0, tzinfo=PACIFIC_TZ),
                monotonic_fn=lambda: mono,
            )
            service = AnswerService(quota_tracker=tracker, sleep_fn=fake_sleep)
            fake = FakeClient()
            service._client = fake  # type: ignore[assignment]

            await service.answer(1, 2, "Primera pregunta técnica")
            service._last_request.clear()
            await service.answer(1, 2, "Segunda pregunta técnica")
            self.assertTrue(any(abs(s - 35.0) < 0.01 for s in sleeps), sleeps)

            sleeps.clear()
            await service.synthesize_speech("Primera frase única para voz")
            await service.synthesize_speech("Segunda frase única para voz")
            self.assertTrue(any(abs(s - 35.0) < 0.01 for s in sleeps), sleeps)
            await service.close()

    async def test_voice_priority_pauses_shared_key_reactions_during_active_call(self) -> None:
        import os
        from discord_bot.reactions import MessageReactionService

        react_calls: list[str] = []

        async def mock_react_request(url: str, headers: dict[str, str], payload: dict[str, object]):
            react_calls.append(url)
            return (
                200,
                {
                    "answers": {
                        "should_react": {"type": "noul", "noul": 0.9, "confidence": 0.9},
                        "reaction": {"type": "choice", "choice": "agree", "confidence": 0.8},
                    }
                },
            )

        with tempfile.TemporaryDirectory() as tmp_dir:
            with patch.dict(
                os.environ,
                {"GEMINI_API_KEY": "shared-key", "GEMINI_REACTIONS_API_KEY": ""},
                clear=False,
            ):
                answer_service = AnswerService(quota_tracker=_make_temp_tracker(tmp_dir))
                shared_reaction_service = MessageReactionService(
                    provider="decisions",
                    cooldown_seconds=0.0,
                    request_fn=mock_react_request,
                )
                with (
                    patch("discord.opus.is_loaded", return_value=True),
                    patch("discord.opus.load_opus"),
                ):
                    bot = build_bot(
                        answer_service=answer_service,
                        reaction_service=shared_reaction_service,
                    )
                self.addAsyncCleanup(bot.close)

                bot_user = SimpleNamespace(id=1, name="VeidaBot")
                author = SimpleNamespace(id=50, bot=False, display_name="Gaston", name="gaston_ui")
                channel = SimpleNamespace(id=999, name="general")
                active_vc = SimpleNamespace(is_connected=lambda: True)
                guild = SimpleNamespace(id=77, text_channels=[channel], voice_client=active_vc)
                msg = SimpleNamespace(
                    author=author,
                    mentions=[],
                    reference=None,
                    guild=guild,
                    channel=channel,
                    content="Qué buen mensaje mientras estamos en llamada",
                    reply=AsyncMock(),
                    add_reaction=AsyncMock(),
                )
                with (
                    patch.object(type(bot), "user", new_callable=PropertyMock, return_value=bot_user),
                    patch.object(type(bot), "guilds", new_callable=PropertyMock, return_value=[guild]),
                ):
                    await bot.on_message(msg)
                    await asyncio.sleep(0.05)

                msg.add_reaction.assert_not_awaited()
                self.assertEqual(react_calls, [])

                # Separate reaction key keeps reacting even during active voice call
                separate_reaction_service = MessageReactionService(
                    provider="decisions",
                    api_key="separate-key",
                    cooldown_seconds=0.0,
                    request_fn=mock_react_request,
                )
                with (
                    patch("discord.opus.is_loaded", return_value=True),
                    patch("discord.opus.load_opus"),
                ):
                    bot2 = build_bot(
                        answer_service=AnswerService(quota_tracker=_make_temp_tracker(tmp_dir)),
                        reaction_service=separate_reaction_service,
                    )
                self.addAsyncCleanup(bot2.close)
                with (
                    patch.object(type(bot2), "user", new_callable=PropertyMock, return_value=bot_user),
                    patch.object(type(bot2), "guilds", new_callable=PropertyMock, return_value=[guild]),
                ):
                    await bot2.on_message(msg)
                    await asyncio.sleep(0.05)

                msg.add_reaction.assert_awaited_once_with("👍")
                self.assertEqual(len(react_calls), 1)

    async def test_prerecorded_response_manager_integrates_into_on_message_without_quota_or_typing(self) -> None:
        from discord_bot.canned_responses import PreRecordedResponseManager

        with tempfile.TemporaryDirectory() as tmp_dir:
            tracker = _make_temp_tracker(tmp_dir, text_limit=1, tts_limit=1)
            answer_service = AnswerService(quota_tracker=tracker)
            answer_service.answer = AsyncMock(side_effect=AssertionError("Gemini answer() must not be called"))  # type: ignore[method-assign]

            manager = PreRecordedResponseManager()
            manager.register("estado", "Sistemas estables y cuota gratuita intacta.")
            self.assertIsNotNone(manager.match("V.E.I.D.A, hola"))
            self.assertIsNotNone(manager.match("¿Cómo estás?"))
            self.assertEqual(manager.match("estado"), "Sistemas estables y cuota gratuita intacta.")

            with (
                patch("discord.opus.is_loaded", return_value=True),
                patch("discord.opus.load_opus"),
            ):
                bot = build_bot(
                    answer_service=answer_service,
                    prerecorded_responses=manager,
                )
            self.addAsyncCleanup(bot.close)

            bot_user = SimpleNamespace(id=1, name="VeidaBot")
            author = SimpleNamespace(id=50, bot=False, display_name="Gaston", name="gaston_ui")
            typing_spy = MagicMock()
            channel = SimpleNamespace(id=999, name="general", typing=typing_spy)
            guild = SimpleNamespace(id=77, text_channels=[channel], voice_client=None)

            for content in ("<@1> hola", "<@1> ¿Cómo estás?", "<@1> estado"):
                msg = SimpleNamespace(
                    author=author,
                    mentions=[bot_user],
                    reference=None,
                    guild=guild,
                    channel=channel,
                    content=content,
                    reply=AsyncMock(),
                    add_reaction=AsyncMock(),
                )
                with patch.object(type(bot), "user", new_callable=PropertyMock, return_value=bot_user):
                    await bot.on_message(msg)
                msg.reply.assert_awaited_once()
                self.assertTrue(msg.reply.await_args.args[0].startswith("Gaston, "))

            typing_spy.assert_not_called()
            answer_service.answer.assert_not_awaited()
            self.assertEqual(tracker.snapshot()["text"], 0)

            # /preguntar also resolves custom pre-recorded phrases instantly without deferring or consuming quota
            preguntar_cmd = next(c for c in bot.tree.get_commands() if c.name == "preguntar")
            interaction = SimpleNamespace(
                guild_id=None,
                channel_id=999,
                user=author,
                response=SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            await preguntar_cmd.callback(interaction, "hola")  # type: ignore[arg-type]
            interaction.response.defer.assert_not_awaited()
            interaction.response.send_message.assert_awaited_once()
            self.assertTrue(interaction.response.send_message.await_args.args[0].startswith("Gaston, "))
            self.assertEqual(tracker.snapshot()["text"], 0)

    async def test_sink_and_dave_decoder_drop_packets_until_session_status_active(self) -> None:
        from enum import Enum
        from discord_bot import dave_voice

        class FakeSessionStatus(Enum):
            inactive = 0
            pending = 1
            awaiting_response = 2
            active = 3

        received: list[tuple[int, bytes]] = []
        member = SimpleNamespace(id=654, bot=False)
        session = SimpleNamespace(
            status=FakeSessionStatus.pending,
            ready=False,
            can_encrypt=False,
            can_passthrough=lambda uid: True,
            decrypt=MagicMock(return_value=b"decrypted-audio"),
        )
        conn = SimpleNamespace(
            dave_protocol_version=1,
            dave_downgraded=False,
            dave_session=session,
        )
        vc = SimpleNamespace(
            _connection=conn,
            guild=SimpleNamespace(id=33, get_member=lambda uid: member if uid == member.id else None),
            client=SimpleNamespace(get_user=lambda uid: None),
            _get_id_from_ssrc=lambda ssrc: member.id,
            is_playing=lambda: False,
        )
        guild = SimpleNamespace(voice_client=vc, get_member=lambda uid: member if uid == member.id else None)
        bot = SimpleNamespace(get_guild=lambda gid: guild, get_user=lambda uid: None)

        async def handle(uid: int, wav: bytes) -> None:
            received.append((uid, wav))

        with patch.object(voice_input, "SILENCE_WINDOW_SECONDS", 0.05):
            sink = VoiceConversationSink(bot, 33, handle)
            pcm = b"\x05\x06" * (MIN_UTTERANCE_BYTES // 2)
            sink.write(member, SimpleNamespace(pcm=pcm))
            await asyncio.sleep(0.08)
            self.assertEqual(received, [])

            session.status = FakeSessionStatus.active
            session.ready = True
            session.can_encrypt = True
            sink.write(member, SimpleNamespace(pcm=pcm))
            await asyncio.sleep(0.08)
            self.assertEqual(len(received), 1)
            sink.cleanup()
            await asyncio.sleep(0)

        fake_router = SimpleNamespace(sink=SimpleNamespace(voice_client=vc, wants_opus=lambda: True))
        with (
            patch.object(dave_voice, "has_dave", True),
            patch.object(dave_voice, "MediaType", SimpleNamespace(audio="audio")),
            patch.object(dave_voice, "VoiceData", lambda pkt, src, pcm=b"": SimpleNamespace(packet=pkt, source=src, pcm=pcm)),
        ):
            decoder = dave_voice.DavePacketDecoder(fake_router, 42)
            decoder._get_cached_member = lambda: member
            decoder._drop_packet = lambda pkt, warn_dave=False: SimpleNamespace(packet=pkt, source=None, pcm=b"")

            session.status = FakeSessionStatus.awaiting_response
            out_wait = decoder._process_packet(SimpleNamespace(sequence=1, timestamp=960, decrypted_data=b"cipher", is_silence=lambda: False))
            self.assertIsNone(out_wait.source)
            self.assertEqual(session.decrypt.call_count, 0)

            session.status = FakeSessionStatus.active
            out_ok = decoder._process_packet(SimpleNamespace(sequence=2, timestamp=1920, decrypted_data=b"cipher", is_silence=lambda: False))
            self.assertEqual(out_ok.source, member)
            self.assertEqual(session.decrypt.call_count, 1)


if __name__ == "__main__":
    unittest.main()

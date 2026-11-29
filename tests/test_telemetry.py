from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

try:
    from discord_bot.quota import QuotaTracker  # noqa: E402
    from discord_bot.telemetry import (  # noqa: E402
        VoiceTelemetryHttpServer,
        VoiceTelemetryPublisher,
        build_voice_telemetry_payload,
    )
    from discord_bot.voice_packet_diag import VoicePacketDiagnostics  # noqa: E402
except ModuleNotFoundError:
    import types  # noqa: E402

    pkg_dir = SRC_DIR / "discord_bot"
    pkg = types.ModuleType("discord_bot")
    pkg.__path__ = [str(pkg_dir)]  # type: ignore[attr-defined]
    sys.modules["discord_bot"] = pkg

    from discord_bot.quota import QuotaTracker  # noqa: E402
    from discord_bot.telemetry import (  # noqa: E402
        VoiceTelemetryHttpServer,
        VoiceTelemetryPublisher,
        build_voice_telemetry_payload,
    )
    from discord_bot.voice_packet_diag import VoicePacketDiagnostics  # noqa: E402


class TelemetryTests(unittest.TestCase):
    def test_build_voice_telemetry_payload_captures_gateway_dave_users_and_quota(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            quota = QuotaTracker(
                quota_file=Path(tmp_dir) / "quota.json",
                text_limit=20,
                tts_limit=10,
                rpm_limit=5,
            )
            quota.reserve_text()
            quota.reserve_tts()

            secret_key = [99, 88, 77, 66]
            conn = SimpleNamespace(
                state=SimpleNamespace(name="connected"),
                dave_protocol_version=1,
                dave_downgraded=False,
                dave_pending_transitions={},
                connected_user_ids={111, 222, 333},
                dave_session=SimpleNamespace(
                    ready=True,
                    can_encrypt=True,
                    status="ACTIVE",
                    epoch=4,
                ),
                secret_key=secret_key,
                ws=object(),
            )
            channel = SimpleNamespace(
                id=777,
                members=[
                    SimpleNamespace(id=111, bot=False),
                    SimpleNamespace(id=222, bot=False),
                    SimpleNamespace(id=333, bot=False),
                    SimpleNamespace(id=999, bot=True),
                ],
            )
            vc = SimpleNamespace(
                guild=SimpleNamespace(id=555),
                channel=channel,
                _connection=conn,
                latency=0.042,
                is_connected=lambda: True,
                is_listening=lambda: True,
            )
            guild = SimpleNamespace(id=555, voice_client=vc)
            bot = SimpleNamespace(
                user=SimpleNamespace(id=999),
                guilds=[guild],
                latency=0.031,
                is_ready=lambda: True,
            )
            diag = VoicePacketDiagnostics(auto_persist=False)

            payload = build_voice_telemetry_payload(
                bot,
                diag,
                quota,
                runtime_label="replit-node-1",
            )

            self.assertTrue(payload["remote_server"]["bot_online"])
            self.assertEqual(payload["remote_server"]["host"], "replit-node-1")
            self.assertEqual(payload["remote_server"]["guilds_count"], 1)
            self.assertTrue(payload["voice_gateway"]["connected"])
            self.assertTrue(payload["voice_gateway"]["listening"])
            self.assertEqual(payload["voice_gateway"]["conn_state"], "connected")
            self.assertTrue(payload["voice_gateway"]["has_ws"])
            self.assertTrue(payload["voice_gateway"]["has_secret_key"])
            self.assertEqual(payload["voice_gateway"]["voice_latency_ms"], 42.0)
            self.assertEqual(payload["voice_gateway"]["gateway_latency_ms"], 31.0)
            self.assertEqual(payload["dave"]["protocol_version"], 1)
            self.assertTrue(payload["dave"]["session_ready"])
            self.assertTrue(payload["dave"]["session_can_encrypt"])
            self.assertEqual(payload["dave"]["session_epoch"], "4")
            self.assertEqual(payload["connected_user_count"], 3)
            self.assertEqual(payload["channel_member_count"], 4)
            self.assertEqual(payload["daily_quota"]["text"], 1)
            self.assertEqual(payload["daily_quota"]["tts"], 1)

            serialized = json.dumps(payload)
            self.assertNotIn("99, 88, 77, 66", serialized)

    def test_voice_telemetry_http_server_enforces_bearer_token(self) -> None:
        server = VoiceTelemetryHttpServer(
            lambda: {
                "remote_server": {"bot_online": True, "host": "vps-1"},
                "voice_gateway": {"connected": True, "listening": False, "conn_state": "connected"},
                "dave": {"session_ready": True, "session_can_encrypt": True, "protocol_version": 1},
                "connected_user_count": 2,
            },
            host="127.0.0.1",
            port=0,
            token="test-telemetry-secret",
        )
        port = server.start()
        self.assertIsNotNone(port)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2.0) as resp:
                self.assertEqual(resp.status, 200)

            with self.assertRaises(urllib.error.HTTPError) as unauth:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/voice-telemetry", timeout=2.0)
            self.assertEqual(unauth.exception.code, 401)
            unauth.exception.close()

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/voice-telemetry",
                headers={"Authorization": "Bearer test-telemetry-secret"},
            )
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["voice_gateway"]["connected"])
                self.assertTrue(data["dave"]["session_ready"])
                self.assertEqual(data["connected_user_count"], 2)
        finally:
            server.stop()

    def test_voice_telemetry_publisher_pushes_with_token(self) -> None:
        sent: list[tuple[str, dict[str, object], str | None]] = []

        def fake_sender(url: str, payload: dict[str, object], *, token: str | None, timeout: float) -> None:
            sent.append((url, payload, token))

        async def run_test() -> None:
            publisher = VoiceTelemetryPublisher(
                lambda: {"voice_gateway": {"connected": True}, "connected_user_count": 4},
                target_url="https://console.example.com/api/voice-telemetry",
                token="push-secret-token",
                interval_seconds=10.0,
                sender=fake_sender,
            )
            ok = await publisher.push_once()
            self.assertTrue(ok)
            await publisher.stop()

        asyncio.run(run_test())
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][0], "https://console.example.com/api/voice-telemetry")
        self.assertEqual(sent[0][1]["connected_user_count"], 4)
        self.assertEqual(sent[0][2], "push-secret-token")


if __name__ == "__main__":
    unittest.main()

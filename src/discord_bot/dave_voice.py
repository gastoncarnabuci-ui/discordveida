from __future__ import annotations

import asyncio
import logging
import struct
import time
from typing import Any

import discord
from discord.ext import voice_recv
from discord.utils import MISSING

from .voice_packet_diag import get_voice_packet_diagnostics
from .voice_state_monitor import is_dave_session_active, log_voice_client_state

try:
    import davey
    from davey import MediaType

    has_dave = True
except ImportError:  # pragma: no cover - optional in lightweight test shims
    davey = None  # type: ignore[assignment]
    MediaType = None  # type: ignore[assignment]
    has_dave = False

try:
    from discord.gateway import DiscordVoiceWebSocket
    from discord.voice_state import ConnectionFlowState, VoiceConnectionState
except ImportError:  # pragma: no cover - lightweight unit test shims
    DiscordVoiceWebSocket = object  # type: ignore[assignment,misc]
    ConnectionFlowState = None  # type: ignore[assignment]
    VoiceConnectionState = object  # type: ignore[assignment,misc]

try:
    from discord.ext.voice_recv.gateway import hook as voice_recv_hook
    from discord.ext.voice_recv.opus import PacketDecoder, VoiceData
    from discord.ext.voice_recv.reader import AudioReader
    from discord.ext.voice_recv.router import PacketRouter
except ImportError:  # pragma: no cover - lightweight unit test shims
    voice_recv_hook = None  # type: ignore[assignment]
    PacketDecoder = object  # type: ignore[assignment,misc]
    VoiceData = None  # type: ignore[assignment]
    AudioReader = object  # type: ignore[assignment,misc]
    PacketRouter = object  # type: ignore[assignment,misc]

logger = logging.getLogger(__name__)

DAVE_HANDSHAKE_GRACE_SECONDS = 2.5


def _set_passthrough_mode(
    session: Any,
    enabled: bool,
    transition_expiry: int | None = None,
) -> None:
    setter = getattr(session, "set_passthrough_mode", None)
    if not callable(setter):
        return
    try:
        if transition_expiry is None:
            setter(enabled)
        else:
            setter(enabled, transition_expiry)
    except TypeError:
        setter(enabled, 10 if transition_expiry is None else transition_expiry)


def _recognized_user_ids(state: Any) -> list[int]:
    user_ids: set[int] = set(getattr(state, "connected_user_ids", set()))
    voice_client = getattr(state, "voice_client", None)
    channel = getattr(voice_client, "channel", None)
    for member in getattr(channel, "members", ()):
        member_id = getattr(member, "id", None)
        if member_id is not None:
            user_ids.add(int(member_id))
    self_user = getattr(state, "user", None)
    if self_user is not None and getattr(self_user, "id", None) is not None:
        user_ids.add(int(self_user.id))
    return sorted(user_ids)


class DaveVoiceWebSocket(DiscordVoiceWebSocket):
    """Voice websocket patched for davey >= 0.2.0 transition and roster handling."""

    async def received_message(self, msg: dict[str, Any]) -> None:
        op = msg["op"]
        data = msg["d"]
        self.seq_ack = msg.get("seq", self.seq_ack)
        state = self._connection

        if op == self.SESSION_DESCRIPTION:
            dave_version = data.get("dave_protocol_version", 0)
            state.dave_downgraded = dave_version == 0
            await super().received_message(msg)
            if dave_version == 0 and state.dave_session is not None:
                await state.reinit_dave_session()
            log_voice_client_state(
                getattr(state, "voice_client", None),
                event=f"ws_session_description:v{dave_version}",
            )
            return

        if op == self.CLIENTS_CONNECT:
            connected = getattr(state, "connected_user_ids", None)
            if isinstance(connected, set):
                connected.update(int(uid) for uid in data.get("user_ids", ()))
            await self._hook(self, msg)
            return

        if op == self.CLIENT_CONNECT and "user_id" in data:
            connected = getattr(state, "connected_user_ids", None)
            if isinstance(connected, set):
                connected.add(int(data["user_id"]))
            await self._hook(self, msg)
            return

        if op == self.CLIENT_DISCONNECT:
            connected = getattr(state, "connected_user_ids", None)
            if isinstance(connected, set) and "user_id" in data:
                connected.discard(int(data["user_id"]))
            await self._hook(self, msg)
            return

        if op == self.DAVE_PREPARE_TRANSITION and state.dave_session is not None:
            transition_id = int(data["transition_id"])
            protocol_version = int(data["protocol_version"])
            logger.debug(
                "Preparing for DAVE transition id %d for protocol version %d",
                transition_id,
                protocol_version,
            )
            state.dave_pending_transitions[transition_id] = protocol_version
            prepare_transition = getattr(state.dave_session, "prepare_transition", None)
            if callable(prepare_transition):
                try:
                    prepare_transition(transition_id, protocol_version)
                except Exception:
                    logger.exception(
                        "Failed to prepare DAVE transition id %d",
                        transition_id,
                    )

            if protocol_version == 0:
                _set_passthrough_mode(state.dave_session, True)

            if transition_id == 0:
                await state._execute_transition(transition_id)
            else:
                await self.send_transition_ready(transition_id)
            log_voice_client_state(
                getattr(state, "voice_client", None),
                event=f"ws_prepare_transition:{transition_id}:v{protocol_version}",
            )
            await self._hook(self, msg)
            return

        await super().received_message(msg)
        if op == getattr(self, "DAVE_PREPARE_EPOCH", 24):
            log_voice_client_state(
                getattr(state, "voice_client", None),
                event=f"ws_prepare_epoch:{data.get('epoch')}",
            )

    async def received_binary_message(self, msg: bytes) -> None:
        self.seq_ack = struct.unpack_from(">H", msg, 0)[0]
        op = msg[2]
        state = self._connection
        logger.debug(
            "Voice websocket binary frame received: %d bytes; seq=%s op=%s",
            len(msg),
            self.seq_ack,
            op,
        )

        if state.dave_session is None:
            log_voice_client_state(
                getattr(state, "voice_client", None),
                event=f"ws_binary_without_session:op={op}",
                level=logging.WARNING,
            )
            return

        if op == self.MLS_EXTERNAL_SENDER:
            state.dave_session.set_external_sender(msg[3:])
            log_voice_client_state(
                getattr(state, "voice_client", None),
                event="ws_mls_external_sender",
            )
            return

        if op == self.MLS_PROPOSALS:
            if davey is None:
                return
            optype = msg[3]
            op_enum = (
                davey.ProposalsOperationType.append
                if optype == 0
                else davey.ProposalsOperationType.revoke
            )
            roster = _recognized_user_ids(state)
            try:
                result = state.dave_session.process_proposals(op_enum, msg[4:], roster)
            except TypeError:
                result = state.dave_session.process_proposals(op_enum, msg[4:])
            if davey is not None and isinstance(result, davey.CommitWelcome):
                payload = (
                    result.commit + result.welcome
                    if result.welcome
                    else result.commit
                )
                await self.send_binary(self.MLS_COMMIT_WELCOME, payload)
            return

        if op == self.MLS_ANNOUNCE_COMMIT_TRANSITION:
            transition_id = struct.unpack_from(">H", msg, 3)[0]
            try:
                committed = state.dave_session.process_commit(msg[5:])
                if committed is False:
                    logger.debug(
                        "MLS commit ignored for transition id %d",
                        transition_id,
                    )
                    return
                prepare_transition = getattr(
                    state.dave_session, "prepare_transition", None
                )
                if callable(prepare_transition):
                    protocol_version = getattr(
                        state.dave_session,
                        "protocol_version",
                        state.dave_protocol_version,
                    )
                    prepare_transition(transition_id, protocol_version)
                if transition_id != 0:
                    state.dave_pending_transitions[transition_id] = (
                        state.dave_protocol_version
                    )
                    await self.send_transition_ready(transition_id)
                log_voice_client_state(
                    getattr(state, "voice_client", None),
                    event=f"ws_mls_commit:{transition_id}",
                )
            except Exception:
                logger.exception(
                    "Failed to process MLS commit for transition id %d",
                    transition_id,
                )
                await state._recover_from_invalid_commit(transition_id)
            return

        if op == self.MLS_WELCOME:
            transition_id = struct.unpack_from(">H", msg, 3)[0]
            try:
                roster = _recognized_user_ids(state)
                try:
                    state.dave_session.process_welcome(msg[5:], roster)
                except TypeError:
                    state.dave_session.process_welcome(msg[5:])
                prepare_transition = getattr(
                    state.dave_session, "prepare_transition", None
                )
                if callable(prepare_transition):
                    protocol_version = getattr(
                        state.dave_session,
                        "protocol_version",
                        state.dave_protocol_version,
                    )
                    prepare_transition(transition_id, protocol_version)
                if transition_id != 0:
                    state.dave_pending_transitions[transition_id] = (
                        state.dave_protocol_version
                    )
                    await self.send_transition_ready(transition_id)
                log_voice_client_state(
                    getattr(state, "voice_client", None),
                    event=f"ws_mls_welcome:{transition_id}",
                )
            except Exception:
                logger.exception(
                    "Failed to process MLS welcome for transition id %d",
                    transition_id,
                )
                await state._recover_from_invalid_commit(transition_id)


class DaveVoiceConnectionState(VoiceConnectionState):
    """VoiceConnectionState compatible with davey >= 0.2.0 transitions."""

    def __init__(self, voice_client: Any, *, hook: Any = None) -> None:
        super().__init__(voice_client, hook=hook)
        self.connected_user_ids: set[int] = set()

    @property
    def can_encrypt(self) -> bool:
        return (
            self.dave_protocol_version != 0
            and not self.dave_downgraded
            and self.dave_session is not None
            and bool(getattr(self.dave_session, "ready", False))
        )

    async def reinit_dave_session(self) -> None:
        log_voice_client_state(
            getattr(self, "voice_client", None),
            event=f"reinit_dave_session:before:v{self.dave_protocol_version}",
        )
        self.dave_pending_transitions.clear()
        if self.dave_protocol_version > 0:
            if not has_dave or davey is None:
                raise RuntimeError("davey library needed in order to use E2EE voice")
            session = self.dave_session
            if session is not None:
                session.reinit(
                    self.dave_protocol_version,
                    self.user.id,
                    self.voice_client.channel.id,
                )
            else:
                session = davey.DaveSession(
                    self.dave_protocol_version,
                    self.user.id,
                    self.voice_client.channel.id,
                )
                self.dave_session = session

            if self.dave_downgraded:
                _set_passthrough_mode(session, True)

            await self.voice_client.ws.send_binary(
                DaveVoiceWebSocket.MLS_KEY_PACKAGE,
                session.get_serialized_key_package(),
            )
        elif self.dave_session is not None:
            self.dave_session.reset()
            _set_passthrough_mode(self.dave_session, True)
        log_voice_client_state(
            getattr(self, "voice_client", None),
            event=f"reinit_dave_session:after:v{self.dave_protocol_version}",
        )

    async def _recover_from_invalid_commit(self, transition_id: int) -> None:
        log_voice_client_state(
            getattr(self, "voice_client", None),
            event=f"recover_from_invalid_commit:{transition_id}",
            level=logging.WARNING,
        )
        await super()._recover_from_invalid_commit(transition_id)

    async def _execute_transition(self, transition_id: int) -> None:
        if transition_id not in self.dave_pending_transitions:
            logger.warning(
                "Received execute transition, but no pending transition exists for id %d",
                transition_id,
            )
            return

        if self.dave_session is not None and transition_id != 0:
            execute_transition = getattr(
                self.dave_session, "execute_transition", None
            )
            if callable(execute_transition):
                try:
                    if execute_transition(transition_id) is False:
                        self.dave_pending_transitions.pop(transition_id, None)
                        logger.warning(
                            "Failed to execute DAVE transition id %d: davey declined it",
                            transition_id,
                        )
                        return
                except Exception:
                    self.dave_pending_transitions.pop(transition_id, None)
                    logger.exception(
                        "Failed to execute DAVE transition id %d",
                        transition_id,
                    )
                    return

        old_version = self.dave_protocol_version
        self.dave_protocol_version = self.dave_pending_transitions.pop(transition_id)

        if old_version != self.dave_protocol_version and self.dave_protocol_version == 0:
            self.dave_downgraded = True
            logger.debug("DAVE Session downgraded")
        elif transition_id > 0 and self.dave_downgraded:
            self.dave_downgraded = False
            if self.dave_session is not None:
                _set_passthrough_mode(self.dave_session, False, 10)
            logger.debug("DAVE Session upgraded")
        log_voice_client_state(
            getattr(self, "voice_client", None),
            event=f"execute_transition:{transition_id}",
        )

    async def _connect_websocket(self, resume: bool) -> DaveVoiceWebSocket:
        seq_ack = -1
        if self.ws is not MISSING:
            seq_ack = self.ws.seq_ack
        if not resume:
            self.connected_user_ids.clear()
        ws = await DaveVoiceWebSocket.from_connection_state(
            self,
            resume=resume,
            hook=self.hook,
            seq_ack=seq_ack,
        )
        if ConnectionFlowState is not None:
            self.state = ConnectionFlowState.websocket_connected
        return ws


class DavePacketDecoder(PacketDecoder):
    """PacketDecoder that avoids premature passthrough and handles DAVE warmup cleanly."""

    def __init__(self, router: Any, ssrc: int) -> None:
        self._dave_wait_started_at: float | None = None
        self._logged_drop_reason: str | None = None
        self._has_decrypted_packet = False
        if PacketDecoder is not object:
            super().__init__(router, ssrc)
        else:
            self.router = router
            self.ssrc = ssrc
            self.vc = router.sink.voice_client
            self._configured_dave_session = None
            self._dave_drop_warned = False
            self._cached_id = None
            self._last_seq = -1
            self._last_ts = -1

    @property
    def sink(self) -> Any:
        return self.router.sink

    def _sync_dave_session(self) -> Any:
        session = getattr(self.vc._connection, "dave_session", None)
        if session is not self._configured_dave_session:
            self._configured_dave_session = session
            self._dave_drop_warned = False
            self._dave_wait_started_at = None
            self._logged_drop_reason = None
            self._has_decrypted_packet = False
        return session

    def _drop_dave_warmup_packet(
        self,
        packet: Any,
        *,
        reason: str,
        session_ready: bool = False,
    ) -> Any:
        now = time.monotonic()
        if self._dave_wait_started_at is None:
            self._dave_wait_started_at = now
        sporadic_post_ready = (
            reason == "decrypt_failed"
            and session_ready
            and self._has_decrypted_packet
        )
        if self._logged_drop_reason != reason:
            self._logged_drop_reason = reason
            log_voice_client_state(
                self.vc,
                event=f"decoder_drop:{reason}:member={self._cached_id}",
                level=logging.DEBUG if sporadic_post_ready else logging.WARNING,
            )
        elapsed = now - self._dave_wait_started_at
        if sporadic_post_ready or elapsed < DAVE_HANDSHAKE_GRACE_SECONDS:
            self._last_seq = packet.sequence
            self._last_ts = packet.timestamp
            return VoiceData(packet, None, pcm=b"")
        if not self._dave_drop_warned:
            session = getattr(self.vc._connection, "dave_session", None)
            logger.warning(
                "Dropped DAVE audio packet (%s) for member=%s after %.2fs "
                "(session_is_none=%s, ready=%s, protocol_version=%s).",
                reason,
                self._cached_id,
                elapsed,
                session is None,
                bool(getattr(session, "ready", False)) if session is not None else False,
                getattr(self.vc._connection, "dave_protocol_version", 0),
            )
            self._dave_drop_warned = True
        self._last_seq = packet.sequence
        self._last_ts = packet.timestamp
        return VoiceData(packet, None, pcm=b"")

    def push_packet(self, packet: Any) -> Any:
        conn = getattr(getattr(self, "vc", None), "_connection", None)
        if not is_dave_session_active(conn):
            seq = getattr(packet, "sequence", None)
            ts = getattr(packet, "timestamp", None)
            if seq is not None:
                self._last_seq = seq
            if ts is not None:
                self._last_ts = ts
            return None
        parent_push = getattr(super(), "push_packet", None)
        if callable(parent_push):
            return parent_push(packet)
        return None

    def _process_packet(self, packet: Any) -> Any:
        pcm = None
        diag = get_voice_packet_diagnostics()
        guild_id = getattr(getattr(self.vc, "guild", None), "id", None)
        member = self._get_cached_member()
        if member is None:
            self._cached_id = self.sink.voice_client._get_id_from_ssrc(self.ssrc)
            member = self._get_cached_member()

        if member is None:
            diag.record_dave_drop(guild_id, self._cached_id, "member_unknown")
            return self._drop_packet(packet)

        conn = self.vc._connection
        session = self._sync_dave_session()
        dave_version = getattr(conn, "dave_protocol_version", 0)
        downgraded = bool(getattr(conn, "dave_downgraded", False))
        raw_status = getattr(session, "status", None) if session is not None else None
        is_silence = packet.is_silence()
        payload = getattr(packet, "decrypted_data", None)

        if dave_version > 0 and not downgraded:
            if session is None:
                diag.record_dave_drop(
                    guild_id,
                    member.id,
                    "session_is_none",
                    session_is_none=True,
                    ready=False,
                    protocol_version=dave_version,
                )
                return self._drop_dave_warmup_packet(packet, reason="session_is_none")
            if raw_status is not None and not is_dave_session_active(conn):
                is_ready = bool(getattr(session, "ready", False))
                diag.record_dave_drop(
                    guild_id,
                    member.id,
                    "session_not_active",
                    session_is_none=False,
                    ready=is_ready,
                    protocol_version=dave_version,
                )
                return self._drop_dave_warmup_packet(
                    packet,
                    reason="session_not_active",
                    session_ready=is_ready,
                )

        if not is_silence and payload and bytes(payload) != b"\xf8\xff\xfe":
            if session is None:
                if dave_version > 0:
                    diag.record_dave_drop(
                        guild_id,
                        member.id,
                        "session_is_none",
                        session_is_none=True,
                        ready=False,
                        protocol_version=dave_version,
                    )
                    return self._drop_dave_warmup_packet(packet, reason="session_is_none")
            else:
                if not has_dave or MediaType is None:
                    diag.record_dave_drop(
                        guild_id,
                        member.id,
                        "missing_dave",
                        session_is_none=False,
                        ready=bool(getattr(session, "ready", False)),
                        protocol_version=dave_version,
                    )
                    return self._drop_packet(packet, warn_dave=True)

                can_passthrough = getattr(session, "can_passthrough", None)
                try:
                    passthrough = callable(can_passthrough) and bool(
                        can_passthrough(member.id)
                    )
                except Exception:
                    passthrough = False

                is_ready = bool(getattr(session, "ready", False))
                decrypt = getattr(session, "decrypt", None)

                if is_ready and callable(decrypt):
                    try:
                        packet.decrypted_data = decrypt(
                            member.id,
                            MediaType.audio,
                            bytes(payload),
                        )
                        self._has_decrypted_packet = True
                        self._dave_drop_warned = False
                        self._dave_wait_started_at = None
                        if self._logged_drop_reason != "decrypt_failed":
                            self._logged_drop_reason = None
                        diag.record_dave_decrypt(
                            guild_id,
                            member.id,
                            len(packet.decrypted_data),
                            passthrough=False,
                        )
                    except Exception:
                        if not passthrough:
                            diag.record_dave_drop(
                                guild_id,
                                member.id,
                                "decrypt_failed",
                                session_is_none=False,
                                ready=is_ready,
                                protocol_version=dave_version,
                            )
                            return self._drop_dave_warmup_packet(
                                packet,
                                reason="decrypt_failed",
                                session_ready=is_ready,
                            )
                        diag.record_dave_decrypt(
                            guild_id,
                            member.id,
                            len(payload),
                            passthrough=True,
                        )
                elif passthrough:
                    self._has_decrypted_packet = True
                    self._dave_drop_warned = False
                    self._dave_wait_started_at = None
                    if self._logged_drop_reason != "decrypt_failed":
                        self._logged_drop_reason = None
                    diag.record_dave_decrypt(
                        guild_id,
                        member.id,
                        len(payload),
                        passthrough=True,
                    )
                else:
                    diag.record_dave_drop(
                        guild_id,
                        member.id,
                        "session_not_ready",
                        session_is_none=False,
                        ready=is_ready,
                        protocol_version=dave_version,
                    )
                    return self._drop_dave_warmup_packet(
                        packet,
                        reason="session_not_ready",
                        session_ready=is_ready,
                    )

        if not self.sink.wants_opus():
            packet, pcm = self._decode_packet(packet)
            if not is_silence and not pcm:
                diag.record_dave_drop(
                    guild_id,
                    member.id,
                    "opus_decode_empty",
                    session_is_none=session is None,
                    ready=bool(getattr(session, "ready", False)) if session is not None else False,
                    protocol_version=dave_version,
                )

        data = VoiceData(packet, member, pcm=pcm)
        self._last_seq = packet.sequence
        self._last_ts = packet.timestamp
        return data


class DavePacketRouter(PacketRouter):
    def get_decoder(self, ssrc: int) -> DavePacketDecoder:
        with self._lock:
            decoder = self.decoders.get(ssrc)
            if decoder is None:
                decoder = self.decoders[ssrc] = DavePacketDecoder(self, ssrc)
            return decoder  # type: ignore[return-value]


class DaveAudioReader(AudioReader):
    def __init__(self, sink: Any, voice_client: Any, *, after: Any = None) -> None:
        super().__init__(sink, voice_client, after=after)
        self.packet_router = DavePacketRouter(sink, self)

    def callback(self, packet_data: bytes) -> None:
        conn = getattr(getattr(self, "voice_client", None), "_connection", None)
        if not is_dave_session_active(conn):
            return
        parent_callback = getattr(super(), "callback", None)
        if callable(parent_callback):
            parent_callback(packet_data)


class DaveVoiceRecvClient(voice_recv.VoiceRecvClient):
    """VoiceRecvClient with davey >= 0.2.0 handshake and packet decryption fixes."""

    def __init__(self, client: discord.Client, channel: discord.abc.Connectable) -> None:
        super().__init__(client, channel)
        self._encrypt_drop_warned = False

    def create_connection_state(self) -> VoiceConnectionState:
        return DaveVoiceConnectionState(self, hook=voice_recv_hook)

    def _get_voice_packet(self, data: bytes) -> bytes | None:
        packet = data
        conn = self._connection
        session = getattr(conn, "dave_session", None)
        dave_version = getattr(conn, "dave_protocol_version", 0)
        downgraded = bool(getattr(conn, "dave_downgraded", False))

        if dave_version > 0 and not downgraded:
            if (
                session is None
                or not getattr(conn, "can_encrypt", False)
                or not getattr(session, "can_encrypt", True)
            ):
                if not self._encrypt_drop_warned:
                    self._encrypt_drop_warned = True
                    logger.warning(
                        "Dropped outgoing voice packet because DAVE encryption is not ready "
                        "(session_is_none=%s, conn_can_encrypt=%s, session_ready=%s, "
                        "session_can_encrypt=%s, protocol_version=%s, epoch=%s, pending=%s).",
                        session is None,
                        bool(getattr(conn, "can_encrypt", False)),
                        bool(getattr(session, "ready", False)) if session is not None else False,
                        bool(getattr(session, "can_encrypt", False)) if session is not None else False,
                        dave_version,
                        getattr(session, "epoch", None) if session is not None else None,
                        dict(getattr(conn, "dave_pending_transitions", {})),
                    )
                return None
            self._encrypt_drop_warned = False
            packet = session.encrypt_opus(data)

        header = bytearray(12)
        header[0] = 0x80
        header[1] = 0x78
        struct.pack_into(">H", header, 2, self.sequence)
        struct.pack_into(">I", header, 4, self.timestamp)
        struct.pack_into(">I", header, 8, self.ssrc)
        encrypt_packet = getattr(self, "_encrypt_" + self.mode)
        return encrypt_packet(header, packet)

    def send_audio_packet(self, data: bytes, *, encode: bool = True) -> None:
        self.checked_add("sequence", 1, 65535)
        if encode:
            encoded_data = self.encoder.encode(data, self.encoder.SAMPLES_PER_FRAME)
        else:
            encoded_data = data
        packet = self._get_voice_packet(encoded_data)
        if packet is not None:
            try:
                self._connection.send_packet(packet)
            except OSError:
                logger.debug(
                    "Dropped outgoing audio packet (seq: %s, timestamp: %s).",
                    self.sequence,
                    self.timestamp,
                )
        self.checked_add(
            "timestamp",
            discord.opus.Encoder.SAMPLES_PER_FRAME,
            4294967295,
        )

    def listen(self, sink: voice_recv.AudioSink, *, after: Any = None) -> None:
        if not self.is_connected():
            raise discord.ClientException("Not connected to voice.")
        if not isinstance(sink, voice_recv.AudioSink):
            raise TypeError(
                f"sink must be an AudioSink not {sink.__class__.__name__}"
            )
        if self.is_listening():
            raise discord.ClientException("Already receiving audio.")
        self._reader = DaveAudioReader(sink, self, after=after)
        self._reader.start()
        log_voice_client_state(self, event="listen_start")

    def stop_listening(self) -> None:
        super().stop_listening()
        log_voice_client_state(self, event="listen_stop")

    @staticmethod
    def _is_conn_dave_ready(conn: Any) -> bool:
        if getattr(conn, "dave_protocol_version", 0) == 0 or getattr(conn, "dave_downgraded", False):
            return True
        session = getattr(conn, "dave_session", None)
        return bool(
            session is not None
            and is_dave_session_active(conn)
            and getattr(session, "can_encrypt", True)
        )

    async def wait_until_dave_ready(self, timeout: float = 2.5) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.is_connected():
                return False
            if self._is_conn_dave_ready(self._connection):
                return True
            await asyncio.sleep(0.05)
        return self._is_conn_dave_ready(self._connection)

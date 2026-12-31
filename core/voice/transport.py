import asyncio
import contextlib
import select
import threading
import davey
import discord
from discord.enums import SpeakingState
from discord.voice.packets.core import OPUS_SILENCE
from discord.voice.receive.reader import PacketDecryptor
from discord.voice.state import SocketEventReader
from core.logger import get_logger

_log = get_logger("DAVE")


class ThreadSafeSocketEventReader(SocketEventReader):
    """Dispatches sync UDP callbacks inline and async callbacks safely onto the event loop."""

    def _do_run(self):
        while not self._end.is_set():
            if not self._running.is_set():
                if not self._warned_wait:
                    _log.warning(
                        "Socket reader %s is waiting to be set as running", self.name
                    )
                    self._warned_wait = True
                self._running.wait()
                continue

            if self._warned_wait:
                _log.info("Socket reader %s resumed", self.name)
                self._warned_wait = False

            try:
                readable, _, _ = select.select([self.state.socket], [], [], 0.5)
            except (ValueError, TypeError, OSError):
                # Back off briefly so an invalid or closed socket cannot busy-spin a CPU core.
                self._end.wait(0.05)
                continue

            if not readable:
                continue

            try:
                data = self.state.socket.recv(self.buffer_size)
            except OSError:
                self._end.wait(0.05)
                continue

            for cb in list(self._callbacks):
                try:
                    if asyncio.iscoroutinefunction(cb):
                        self.state.loop.call_soon_threadsafe(
                            self.state.loop.create_task, cb(data)
                        )
                    else:
                        cb(data)
                except Exception as exc:
                    _log.error("Error in socket callback %s: %s", cb, exc)


def install_threadsafe_socket_reader(vc):
    """Replace py-cord 2.8.1's thread-unsafe SocketEventReader before recording starts."""
    state = getattr(vc, "_connection", None)
    if state is None:
        return
    old_reader = getattr(state, "_socket_reader", None)
    if isinstance(old_reader, ThreadSafeSocketEventReader):
        return
    callbacks = list(getattr(old_reader, "_callbacks", ()) or ())
    if old_reader is not None:
        with contextlib.suppress(Exception):
            old_reader.stop()
    new_reader = ThreadSafeSocketEventReader(state, start_paused=False)
    for cb in callbacks:
        new_reader.register(cb)
    state._socket_reader = new_reader
    new_reader.start()


async def prime_voice_receive(vc):
    """Send a brief burst of Opus silence frames so Discord opens inbound voice routing."""
    if vc is None or not vc.is_connected():
        return
    with contextlib.suppress(Exception):
        await vc.ws.speak(SpeakingState.voice)
        for _ in range(5):
            vc.send_audio_packet(OPUS_SILENCE, encode=False)
            await asyncio.sleep(0.02)
        await vc.ws.speak(SpeakingState.none)


class SafeDAVEPacketDecryptor(PacketDecryptor):
    """Fixes extension header offset, double-strip, RTP padding, and unencrypted silence frames."""

    def __init__(self, mode, secret_key, client):
        super().__init__(mode, secret_key, client)
        self._logged_decrypt_err = False
        self._logged_passthrough = False

    def _decrypt_rtp_aead_xchacha20_poly1305_rtpsize(self, packet):
        packet.adjust_rtpsize()
        nonce = packet.nonce + b"\x00" * 20
        result = self.box.decrypt(
            packet.decrypted_data or packet.data,
            bytes(packet.header),
            nonce,
        )
        if packet.extended:
            offset = packet.update_extended_header(result)
            result = result[offset:]
        return result

    def decrypt_rtp(self, packet):
        state = self.client._connection
        dave = state.dave_session
        payload = self._decryptor_rtp(packet)

        # Strip RFC 3550 padding bytes before passing Opus/DAVE payload onward.
        if packet.padding and payload:
            pad_len = payload[-1]
            if 1 <= pad_len <= len(payload):
                payload = payload[:-pad_len]

        # Discord DAVE leaves Opus silence frames unencrypted by protocol design.
        if not payload or payload == OPUS_SILENCE:
            packet.decrypted_data = OPUS_SILENCE
            return packet.decrypted_data

        if dave is not None and dave.ready:
            uid = state.ssrc_user_map.get(packet.ssrc) or self.client._ssrc_to_id.get(
                packet.ssrc
            )
            if not uid:
                packet.decrypted_data = OPUS_SILENCE
                return packet.decrypted_data
            try:
                decrypted = dave.decrypt(uid, davey.MediaType.audio, payload)
                packet.decrypted_data = decrypted
            except Exception as exc:
                err_str = str(exc)
                if "UnencryptedWhenPassthroughDisabled" in err_str:
                    # During DAVE epoch transitions, brief unencrypted Opus packets can arrive.
                    if not self._logged_passthrough:
                        self._logged_passthrough = True
                        _log.debug(
                            "Received unencrypted Opus packet during DAVE transition (user=%s); passing through.",
                            uid,
                        )
                    packet.decrypted_data = payload
                else:
                    if not self._logged_decrypt_err:
                        self._logged_decrypt_err = True
                        _log.warning("DAVE decrypt failed for user %s: %s", uid, exc)
                    packet.decrypted_data = OPUS_SILENCE
        else:
            packet.decrypted_data = payload

        return packet.decrypted_data


class LiveVoiceSink(discord.sinks.Sink):
    """Receives DAVE-decrypted Opus packets and decodes per-user PCM locally.

    Returns True from is_opus() to bypass py-cord 2.8.1's buggy _decode_packet(),
    which attempts to DAVE-decrypt PCM after Opus decoding.
    """

    # Required by py-cord 2.8.1 SinkEventRouter._register_listeners.
    __sink_listeners__ = []

    def __init__(self, session, bot_user_id, vc=None):
        super().__init__()
        self.session = session
        self.bot_user_id = int(bot_user_id) if bot_user_id else None
        self.vc = vc
        self._decoders = {}
        self._decoder_lock = threading.Lock()

    def walk_children(self):
        return ()

    def is_opus(self):
        return True

    def write(self, data, user):
        user_id = getattr(user, "id", user)
        if not user_id:
            return
        try:
            uid = int(user_id)
        except (TypeError, ValueError):
            return
        if self.bot_user_id and uid == self.bot_user_id:
            return

        opus_bytes = getattr(data, "opus", None)
        if opus_bytes is None:
            packet = getattr(data, "packet", None)
            opus_bytes = getattr(packet, "decrypted_data", None)
        if (
            not isinstance(opus_bytes, (bytes, bytearray))
            or not opus_bytes
            or opus_bytes == OPUS_SILENCE
        ):
            return

        with self._decoder_lock:
            decoder = self._decoders.get(uid)
            if decoder is None:
                decoder = discord.opus.Decoder()
                self._decoders[uid] = decoder
            try:
                pcm_bytes = decoder.decode(bytes(opus_bytes), fec=False)
            except (discord.opus.OpusError, Exception):
                return

        if pcm_bytes:
            self.session.on_pcm_frame(uid, pcm_bytes)

    def cleanup(self):
        with self._decoder_lock:
            self._decoders.clear()

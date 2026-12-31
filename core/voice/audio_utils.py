import contextlib
import os
import threading
import wave
import discord
import numpy as np
from config import settings

FRAME_SIZE_48K_STEREO = 3840  # 20ms of 48kHz stereo 16-bit PCM
CHUNK_SIZE_16K_100MS = 3200  # 100ms of 16kHz mono 16-bit PCM
SILENCE_FRAME = b"\x00" * FRAME_SIZE_48K_STEREO
SILENCE_CHUNK_16K_100MS = b"\x00" * CHUNK_SIZE_16K_100MS


def save_debug_wav(pcm_16k_bytes):
    """Save the latest captured 16kHz mono PCM utterance when debug mode is enabled."""
    if not settings.VC_DEBUG_SAVE_AUDIO or not pcm_16k_bytes:
        return
    with contextlib.suppress(Exception):
        out_dir = os.path.join("data", "audio_dump")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, "last_vc_capture.wav")
        with wave.open(out_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(pcm_16k_bytes)


def pcm_48k_stereo_to_16k_mono(pcm_bytes):
    """Convert 48kHz stereo int16 PCM bytes into 16kHz mono int16 PCM bytes."""
    if not pcm_bytes:
        return b""
    usable = len(pcm_bytes) - (len(pcm_bytes) % 4)
    if usable <= 0:
        return b""
    samples = np.frombuffer(pcm_bytes[:usable], dtype=np.int16).reshape(-1, 2)
    mono = samples.astype(np.float32).mean(axis=1)
    trim = (len(mono) // 3) * 3
    if trim <= 0:
        return b""
    down = mono[:trim].reshape(-1, 3).mean(axis=1)
    return np.clip(down, -32768, 32767).astype(np.int16).tobytes()


def pcm_24k_mono_to_48k_stereo(pcm_bytes):
    """Convert 24kHz mono int16 PCM bytes into 48kHz stereo int16 PCM bytes."""
    if not pcm_bytes:
        return b""
    if len(pcm_bytes) <= 4 and all(b == 0 for b in pcm_bytes):
        return b""
    usable = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if usable <= 0:
        return b""
    mono = np.frombuffer(pcm_bytes[:usable], dtype=np.int16)
    n = len(mono)
    if n == 0:
        return b""
    up = np.empty(n * 2, dtype=np.int16)
    up[0::2] = mono
    if n > 1:
        up[1:-1:2] = (
            (mono[:-1].astype(np.int32) + mono[1:].astype(np.int32)) // 2
        ).astype(np.int16)
    up[-1] = mono[-1]
    stereo = np.column_stack((up, up)).ravel()
    return stereo.tobytes()


def compute_rms(pcm_16k_mono):
    """Compute RMS loudness of 16-bit mono PCM audio."""
    if not pcm_16k_mono:
        return 0.0
    usable = len(pcm_16k_mono) - (len(pcm_16k_mono) % 2)
    if usable <= 0:
        return 0.0
    arr = np.frombuffer(pcm_16k_mono[:usable], dtype=np.int16).astype(np.float32)
    return float(np.sqrt(np.mean(arr * arr)))


class StreamingPCMAudioSource(discord.AudioSource):
    """Continuous 48kHz stereo PCM AudioSource supporting instant barge-in clear."""

    def __init__(self):
        self._buf = bytearray()
        self._lock = threading.Lock()
        self._closed = False

    def write_24k_mono(self, pcm_24k):
        converted = pcm_24k_mono_to_48k_stereo(pcm_24k)
        if not converted:
            return
        with self._lock:
            if not self._closed:
                self._buf.extend(converted)

    def clear(self):
        """Flush buffered output immediately for barge-in interruption."""
        with self._lock:
            self._buf.clear()

    def has_audio(self):
        with self._lock:
            return len(self._buf) >= FRAME_SIZE_48K_STEREO

    def read(self):
        with self._lock:
            if self._closed:
                return b""
            if len(self._buf) >= FRAME_SIZE_48K_STEREO:
                frame = bytes(self._buf[:FRAME_SIZE_48K_STEREO])
                del self._buf[:FRAME_SIZE_48K_STEREO]
                return frame
            return SILENCE_FRAME

    def is_opus(self):
        return False

    def close(self):
        with self._lock:
            self._closed = True
            self._buf.clear()

    def cleanup(self):
        self.close()


def stop_player_only(vc):
    """Stop active audio playback without destroying py-cord's voice receiver."""
    if vc is None:
        return
    player = getattr(vc, "_player", None)
    if player is not None:
        with contextlib.suppress(Exception):
            player.stop()
    future = getattr(vc, "_player_future", None)
    if future is not None and not future.done():
        loop = getattr(vc, "loop", None)
        setter = getattr(vc, "_set_future_result_if_pending", None)
        if loop is not None and callable(setter):
            with contextlib.suppress(Exception):
                loop.call_soon_threadsafe(setter, future, None)
    vc._player = None
    vc._player_future = None

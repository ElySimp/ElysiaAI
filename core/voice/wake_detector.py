from concurrent.futures import ThreadPoolExecutor
import threading
import time
import numpy as np
from config import settings
from core.logger import fmt_ms, get_logger
from core.voice import command_parser
from core.voice.audio_utils import save_debug_wav

_log = get_logger("WHISPER")


class WakeWordDetector:
    """Local faster-whisper STT engine with serialized CPU worker and background preloading."""

    def __init__(self, model_name=None):
        self.model_name = model_name or settings.WHISPER_WAKE_MODEL
        self._model = None
        self._lock = threading.Lock()
        # Serialize Whisper inference onto one worker to prevent CPU thrashing when multiple users speak.
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="whisper-stt")

    def _ensure_model(self):
        if self._model is not None:
            return self._model
        with self._lock:
            if self._model is None:
                from faster_whisper import WhisperModel

                t0 = time.perf_counter()
                _log.info(
                    "Loading local faster-whisper model '%s' (cpu/int8, threads=%d)...",
                    self.model_name,
                    settings.WHISPER_CPU_THREADS,
                )
                self._model = WhisperModel(
                    self.model_name,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=max(1, int(settings.WHISPER_CPU_THREADS)),
                )
                _log.ok(
                    "Loaded faster-whisper '%s' in %s",
                    self.model_name,
                    fmt_ms(time.perf_counter() - t0),
                )
        return self._model

    def preload(self):
        """Warm up the local Whisper model in the background so the first command has no cold start."""
        if self._model is not None:
            return
        self.executor.submit(self._ensure_model)

    @staticmethod
    def is_wake_phrase(transcript, anchored=True):
        return command_parser.is_wake_phrase(transcript, anchored=anchored)

    @staticmethod
    def strip_wake_prefix(transcript):
        return command_parser.strip_wake_prefix(transcript)

    @staticmethod
    def parse_voice_music_command(command_text):
        return command_parser.parse_voice_music_command(command_text)

    @staticmethod
    def is_sleep_phrase(transcript):
        return command_parser.is_sleep_phrase(transcript)

    @staticmethod
    def is_wrong_song_phrase(transcript):
        return command_parser.is_wrong_song_phrase(transcript)

    @staticmethod
    def extract_song_number(transcript, allow_bare=False):
        return command_parser.extract_song_number(transcript, allow_bare=allow_bare)

    def _pick_allowed_language(self, model, audio):
        """Restrict language detection strictly to allowed languages (default: ID/EN)."""
        allowed = settings.WHISPER_ALLOWED_LANGUAGES or ("id", "en")
        primary = settings.WHISPER_PRIMARY_LANGUAGE or "id"
        if len(allowed) == 1:
            return allowed[0]
        try:
            _, _, all_probs = model.detect_language(audio=audio)
            probs = {
                lang: prob for lang, prob in (all_probs or []) if lang in allowed
            }
            if probs:
                if "id" in probs and "en" in probs:
                    return "en" if probs["en"] > probs["id"] * 1.15 else "id"
                return max(probs, key=probs.get)
        except Exception:
            pass
        return primary if primary in allowed else allowed[0]

    def transcribe(self, pcm_16k_bytes):
        """Transcribe a short 16kHz mono int16 PCM utterance locally on CPU (ID/EN only)."""
        if not pcm_16k_bytes:
            return ""
        usable = len(pcm_16k_bytes) - (len(pcm_16k_bytes) % 2)
        if usable <= 0:
            return ""
        save_debug_wav(pcm_16k_bytes[:usable])
        model = self._ensure_model()
        audio = (
            np.frombuffer(pcm_16k_bytes[:usable], dtype=np.int16).astype(np.float32)
            / 32768.0
        )
        if settings.WHISPER_FAST_ID_MODE:
            chosen_lang = settings.WHISPER_PRIMARY_LANGUAGE or "id"
            beam_size = 1
        else:
            chosen_lang = self._pick_allowed_language(model, audio)
            beam_size = 2

        # Frames are already VAD-segmented by GuildLiveSession; skip redundant Silero VAD for speed.
        transcribe_kwargs = {
            "language": chosen_lang,
            "beam_size": beam_size,
            "vad_filter": False,
            "condition_on_previous_text": False,
            "no_speech_threshold": 0.6,
            "initial_prompt": command_parser.STT_INITIAL_PROMPT,
        }
        segments, _ = model.transcribe(audio, **transcribe_kwargs)
        segments = list(segments)

        kept = []
        for seg in segments:
            text = (getattr(seg, "text", "") or "").strip()
            if not text:
                continue
            no_speech = getattr(seg, "no_speech_prob", 0.0) or 0.0
            avg_logprob = getattr(seg, "avg_logprob", 0.0) or 0.0
            if no_speech > 0.72 or avg_logprob < -1.25:
                continue
            kept.append(text)
        return " ".join(kept).strip()

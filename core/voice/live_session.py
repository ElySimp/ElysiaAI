import asyncio
import base64
from collections import deque
import contextlib
import threading
import time
import warnings
from google import genai
from google.genai import types
from config import settings
from core.logger import fmt_ms, get_logger
from core.tools import get_discord_tool_declarations, get_live_tool_declarations
from core.voice.audio_utils import (
    CHUNK_SIZE_16K_100MS,
    SILENCE_CHUNK_16K_100MS,
    StreamingPCMAudioSource,
    compute_rms,
    pcm_48k_stereo_to_16k_mono,
    stop_player_only,
)
from core.voice.transport import (
    LiveVoiceSink,
    SafeDAVEPacketDecryptor,
    install_threadsafe_socket_reader,
    prime_voice_receive,
)
from core.voice.wake_detector import WakeWordDetector

_log = get_logger("VOICE")
_vad_log = get_logger("VAD")
_stt_log = get_logger("WHISPER")
_lock_log = get_logger("LOCK")
_music_log = get_logger("MUSIC")

_TRAILING_SILENCE_CHUNKS = 10  # 1.0s of zero-PCM to commit server auto-VAD on DTX silence
_WAKE_MODE_FLUSH_SEC = 0.45
_WAKE_MODE_MAX_UTTERANCE_SEC = 8.0
_MAX_LIVE_RECONNECTS = 5
_FATAL_LIVE_ERROR_CODES = frozenset(
    {
        "quota_exceeded",
        "rate_limit_exceeded",
        "authentication",
        "permission_denied",
        "payment_required",
        "invalid_request",
    }
)


def _is_session_closed(session):
    """Return True if a Live Interactions WebSocket session is detached or terminal."""
    return bool(
        getattr(session, "_detached", False) or getattr(session, "_terminal", False)
    )


def _event_to_dict(event):
    """Convert a Live Interactions SDK event (Pydantic model or dict) into a plain dict."""
    if isinstance(event, dict):
        return event
    model_dump = getattr(event, "model_dump", None)
    if callable(model_dump):
        try:
            dumped = model_dump(by_alias=True, exclude_none=False)
            if isinstance(dumped, dict):
                return dumped
        except Exception:
            pass
    raw = {}
    for attr in (
        "event_type",
        "data",
        "call_id",
        "id",
        "name",
        "arguments",
        "text",
        "source",
        "transcription_type",
        "status",
        "error",
    ):
        if hasattr(event, attr):
            raw[attr] = getattr(event, attr)
    return raw


def _build_bidi_tools():
    tools = []
    if settings.LIVE_ENABLE_GOOGLE_SEARCH:
        tools.append(types.Tool(google_search=types.GoogleSearch()))
    tools.append(
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name="tag_user",
                    description="Ping/mention a Discord server member by name with an optional message.",
                    parameters={
                        "type": "OBJECT",
                        "properties": {
                            "target_name": {"type": "STRING"},
                            "message": {"type": "STRING"},
                        },
                        "required": ["target_name"],
                    },
                ),
                types.FunctionDeclaration(
                    name="play_music",
                    description="Search and play a song in the Discord voice channel.",
                    parameters={
                        "type": "OBJECT",
                        "properties": {"query": {"type": "STRING"}},
                        "required": ["query"],
                    },
                ),
                types.FunctionDeclaration(
                    name="control_music",
                    description="Control Discord music playback (skip, pause, resume, stop, queue, nowplaying, shuffle, clear, volume, loop).",
                    parameters={
                        "type": "OBJECT",
                        "properties": {
                            "action": {"type": "STRING"},
                            "value": {"type": "STRING"},
                        },
                        "required": ["action"],
                    },
                ),
                types.FunctionDeclaration(
                    name="show_alternative_songs",
                    description="Called when the user says the current song is wrong. Stops it and posts up to 15 similar songs in the voice channel chat.",
                    parameters={"type": "OBJECT", "properties": {}},
                ),
                types.FunctionDeclaration(
                    name="select_search_song",
                    description="Play a song by 1-based number from the shown song list in voice channel chat.",
                    parameters={
                        "type": "OBJECT",
                        "properties": {"index": {"type": "INTEGER"}},
                        "required": ["index"],
                    },
                ),
                types.FunctionDeclaration(
                    name="set_reminder",
                    description="Schedule a Discord reminder in delay_minutes.",
                    parameters={
                        "type": "OBJECT",
                        "properties": {
                            "delay_minutes": {"type": "NUMBER"},
                            "note": {"type": "STRING"},
                            "target_name": {"type": "STRING"},
                        },
                        "required": ["delay_minutes", "note"],
                    },
                ),
                types.FunctionDeclaration(
                    name="remember_fact",
                    description="Save an important fact or preference into Elysia's long-term memory.",
                    parameters={
                        "type": "OBJECT",
                        "properties": {
                            "fact": {"type": "STRING"},
                            "is_global": {"type": "BOOLEAN"},
                        },
                        "required": ["fact"],
                    },
                ),
                types.FunctionDeclaration(
                    name="return_to_standby",
                    description="Return Elysia to wake-word standby mode when the user says thanks, goodbye, or stop listening.",
                    parameters={"type": "OBJECT", "properties": {}},
                ),
            ]
        )
    )
    return tools


class GuildLiveSession:
    """Hybrid VC voice session: local Whisper music trigger (Mode 1), wake AI, or Live always mode."""

    def __init__(self, manager, guild_id, text_channel_id=None, mode="music"):
        self.manager = manager
        self.guild_id = int(guild_id)
        self.text_channel_id = text_channel_id
        self.mode = mode  # 'music' | 'wake' | 'always'
        self.state = "standby"
        self._running = False
        self._live_running = False
        self._live_task = None
        self._speaker_buffers = {}
        self._speaker_lock = threading.Lock()
        self._logged_rx_users = set()
        self._wake_flush_task = None
        self._active_speaker_id = None
        self._audio_in_queue = None
        self._audio_source = None
        self._last_activity = 0.0
        self._last_speech_sent_ts = 0.0
        self._live_consecutive_errors = 0
        self._sleep_after_turn = False
        self._pending_wake_check = set()
        self._tts_speaking = False
        self._followup_until = 0.0
        self._followup_speaker_id = None
        self._music_reject_until = 0.0
        self._music_reject_speaker_id = None
        self._song_pick_until = 0.0
        self._song_pick_speaker_id = None
        # Mode 1 short follow-up window when user pauses after saying only the wake word.
        self._music_followup_until = 0.0
        self._music_followup_speaker_id = None
        self._last_rec_check_ts = 0.0
        # Mode 1 speaker floor lock prevents other VC users from overwriting an active command.
        self._command_owner_id = None
        self._command_owner_until = 0.0
        self._command_in_flight = False
        self._wake_turn_lock = asyncio.Lock()
        self._wake_tools = (
            get_discord_tool_declarations(
                include_google_search=False, include_voice_music_tools=True
            )
            if manager.enable_ai_voice
            else []
        )

    @property
    def loop(self):
        return self.manager.bot.loop

    def _get_vc(self):
        guild = self.manager.bot.get_guild(self.guild_id)
        return guild.voice_client if guild else None

    def _format_user(self, user_id):
        guild = self.manager.bot.get_guild(self.guild_id)
        member = guild.get_member(int(user_id)) if guild else None
        if member is not None:
            return f"{member.display_name} ({user_id})"
        return str(user_id)

    def _get_speaker_state(self, user_id):
        buf = self._speaker_buffers.get(user_id)
        if buf is None:
            buf = {
                "preroll": deque(maxlen=15),  # ~300ms of 20ms frames
                "utterance": bytearray(),
                "speaking": False,
                "silence_sec": 0.0,
                "speech_sec": 0.0,
                "peak_rms": 0.0,
                "last_frame_ts": 0.0,
                "noise_floor": float(settings.LIVE_VAD_RMS_THRESHOLD) * 0.5,
            }
            self._speaker_buffers[user_id] = buf
        return buf

    def _get_vad_params(self):
        """Return (silence_flush_sec, max_utterance_bytes) tuned for the active mode."""
        if self.mode == "music":
            flush_sec = max(0.20, float(settings.VOICE_MUSIC_SILENCE_FLUSH_SEC))
            max_sec = max(2.0, float(settings.VOICE_MUSIC_MAX_UTTERANCE_SEC))
            return flush_sec, int(32000 * max_sec)
        return _WAKE_MODE_FLUSH_SEC, int(32000 * _WAKE_MODE_MAX_UTTERANCE_SEC)

    def _is_blocked_by_owner_lock(self, user_id):
        """Return True if another user currently owns the active Mode 1 command floor."""
        if self.mode != "music" or self._command_owner_id is None:
            return False
        if int(user_id) == self._command_owner_id:
            return False
        if self._command_in_flight:
            return True
        if time.monotonic() < self._command_owner_until:
            return True
        self._command_owner_id = None
        self._command_owner_until = 0.0
        return False

    def _claim_command_owner(self, user_id, ttl=None):
        """Pin the command floor to the triggering speaker."""
        lock_sec = (
            float(ttl)
            if ttl is not None
            else float(settings.VOICE_COMMAND_OWNER_LOCK_SEC)
        )
        uid = int(user_id)
        if self._command_owner_id != uid:
            _lock_log.info("Command floor locked to %s (ttl=%.1fs)", self._format_user(uid), lock_sec)
        self._command_owner_id = uid
        self._command_owner_until = time.monotonic() + max(0.5, lock_sec)

    def set_tts_speaking(self, active):
        self._tts_speaking = bool(active)
        if active:
            with self._speaker_lock:
                self._speaker_buffers.clear()

    def open_music_reject_window(self, user_id=None, duration=45.0):
        self._music_reject_until = time.monotonic() + float(duration)
        self._music_reject_speaker_id = int(user_id) if user_id else None

    def open_song_pick_window(self, user_id=None, duration=60.0):
        self._song_pick_until = time.monotonic() + float(duration)
        self._song_pick_speaker_id = int(user_id) if user_id else None

    def clear_song_pick_window(self):
        self._song_pick_until = 0.0
        self._song_pick_speaker_id = None

    async def _ensure_recording(self, vc):
        """Attach thread-safe reader, sink, DAVE decryptor, and prime inbound voice."""
        install_threadsafe_socket_reader(vc)
        if not vc.is_recording():
            sink = LiveVoiceSink(self, getattr(self.manager.bot.user, "id", None), vc=vc)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                vc.start_recording(sink)

        if getattr(vc, "_reader", None) is not None and not isinstance(
            vc._reader.decryptor, SafeDAVEPacketDecryptor
        ):
            vc._reader.decryptor = SafeDAVEPacketDecryptor(
                vc.mode, bytes(vc.secret_key), vc
            )

        await prime_voice_receive(vc)

    async def start(self):
        vc = self._get_vc()
        if vc is None or not vc.is_connected():
            raise RuntimeError("Bot is not connected to a voice channel.")

        if self.mode in ("music", "wake"):
            self.manager.wake_detector.preload()

        if self._running:
            if not vc.is_recording():
                await self._ensure_recording(vc)
            if self._wake_flush_task is None or self._wake_flush_task.done():
                self._wake_flush_task = self.loop.create_task(self._wake_flush_loop())
            if self.mode == "always" and not self._live_running:
                self.state = "active"
                self._start_live_session(None, b"", "always-on")
            elif self.mode == "music":
                if self._live_running:
                    await self._stop_live_session()
                self.state = "standby"
                _log.info(
                    "Guild %s listening for voice music triggers (0 voice tokens).",
                    self.guild_id,
                )
            elif self.mode == "wake":
                if self._live_running:
                    await self._stop_live_session()
                self.state = "standby"
                _log.info("Guild %s switched to wake mode.", self.guild_id)
            return

        self._running = True
        self._logged_rx_users.clear()
        await self._ensure_recording(vc)
        self._wake_flush_task = self.loop.create_task(self._wake_flush_loop())

        if self.mode == "always":
            self.state = "active"
            self._start_live_session(None, b"", "always-on")
        elif self.mode == "music":
            self.state = "standby"
            _log.info(
                "Guild %s listening for voice music triggers (0 voice tokens).",
                self.guild_id,
            )
        else:
            self.state = "standby"
            _log.info("Guild %s listening in wake mode.", self.guild_id)

    async def stop(self):
        self._running = False
        if self._wake_flush_task and not self._wake_flush_task.done():
            self._wake_flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._wake_flush_task
        self._wake_flush_task = None
        await self._stop_live_session()
        with self._speaker_lock:
            self._speaker_buffers.clear()
            self._pending_wake_check.clear()
        self._logged_rx_users.clear()
        self._tts_speaking = False
        self._followup_until = 0.0
        self._music_reject_until = 0.0
        self._music_followup_until = 0.0
        self._music_followup_speaker_id = None
        self._command_owner_id = None
        self._command_owner_until = 0.0
        self._command_in_flight = False
        self.clear_song_pick_window()
        vc = self._get_vc()
        if vc is not None and hasattr(vc, "is_recording") and vc.is_recording():
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                try:
                    vc.stop_recording()
                except Exception:
                    pass
        _log.info("Guild %s voice session stopped.", self.guild_id)

    async def pause_always_output(self):
        """Yield Discord VC playback when music or TTS plays without disabling wake mode."""
        if self._audio_source is not None:
            self._audio_source.close()
            self._audio_source = None
        if self._live_running:
            await self._stop_live_session()

    async def pause_output_for_music(self):
        await self.pause_always_output()

    def on_pcm_frame(self, user_id, pcm_48k_stereo):
        """Called from py-cord's receive thread with 20ms of decoded 48kHz stereo PCM."""
        if not self._running:
            return

        pcm_16k = pcm_48k_stereo_to_16k_mono(pcm_48k_stereo)
        if not pcm_16k:
            return

        uid = int(user_id)
        if uid not in self._logged_rx_users:
            self._logged_rx_users.add(uid)
            _log.ok("Receiving VC audio from %s", self._format_user(uid))

        now = time.monotonic()
        if self.mode == "always" and self.state == "active":
            if compute_rms(pcm_16k) >= settings.LIVE_VAD_RMS_THRESHOLD:
                self._last_activity = now
            q = self._audio_in_queue
            if q is not None:
                self.loop.call_soon_threadsafe(self._enqueue_audio, q, pcm_16k)
            return

        if self._tts_speaking:
            return

        # Drop non-owner audio immediately while another user owns the Mode 1 command floor.
        if self._is_blocked_by_owner_lock(uid):
            return

        rms = compute_rms(pcm_16k)
        frame_sec = len(pcm_16k) / 32000.0
        flush_sec, max_bytes = self._get_vad_params()
        captured = None
        speech_sec = 0.0
        peak_rms = 0.0
        flush_reason = ""
        used_threshold = float(settings.LIVE_VAD_RMS_THRESHOLD)

        with self._speaker_lock:
            sp = self._get_speaker_state(uid)
            sp["last_frame_ts"] = now

            # Adaptive threshold prevents ambient fan/music bleed from holding the buffer open.
            base_threshold = float(settings.LIVE_VAD_RMS_THRESHOLD)
            speech_threshold = max(base_threshold, sp["noise_floor"] * 2.2)
            used_threshold = speech_threshold

            if not sp["speaking"]:
                sp["preroll"].append(pcm_16k)
                if rms >= speech_threshold:
                    sp["speaking"] = True
                    sp["utterance"] = bytearray(b"".join(sp["preroll"]))
                    sp["speech_sec"] = frame_sec
                    sp["silence_sec"] = 0.0
                    sp["peak_rms"] = rms
                else:
                    # Slowly track ambient noise floor while idle.
                    sp["noise_floor"] = min(
                        base_threshold * 1.5,
                        sp["noise_floor"] * 0.95 + rms * 0.05,
                    )
                return

            sp["utterance"].extend(pcm_16k)
            if rms > sp["peak_rms"]:
                sp["peak_rms"] = rms
            # Slightly lower continuation threshold (hysteresis) so natural pauses don't chop words.
            continue_threshold = max(base_threshold * 0.85, sp["noise_floor"] * 1.8)
            if rms >= continue_threshold:
                sp["speech_sec"] += frame_sec
                sp["silence_sec"] = 0.0
            else:
                sp["silence_sec"] += frame_sec

            if sp["silence_sec"] >= flush_sec or len(sp["utterance"]) >= max_bytes:
                flush_reason = "max_cap" if len(sp["utterance"]) >= max_bytes else "silence"
                captured = bytes(sp["utterance"])
                speech_sec = sp["speech_sec"]
                peak_rms = sp["peak_rms"]
                sp["utterance"].clear()
                sp["preroll"].clear()
                sp["speaking"] = False
                sp["silence_sec"] = 0.0
                sp["speech_sec"] = 0.0
                sp["peak_rms"] = 0.0

        if captured and speech_sec >= 0.30:
            should_dispatch = False
            with self._speaker_lock:
                if uid not in self._pending_wake_check:
                    self._pending_wake_check.add(uid)
                    should_dispatch = True
            if should_dispatch:
                audio_sec = len(captured) / 32000.0
                _vad_log.info(
                    "Flushed %s | reason=%s audio=%.2fs speech=%.2fs peak_rms=%.0f thr=%.0f",
                    self._format_user(uid),
                    flush_reason,
                    audio_sec,
                    speech_sec,
                    peak_rms,
                    used_threshold,
                )
                asyncio.run_coroutine_threadsafe(
                    self._check_wake_word(uid, captured, now), self.loop
                )

    async def _wake_flush_loop(self):
        """Flush buffered wake/music utterances when Discord DTX stops sending packets."""
        while self._running:
            await asyncio.sleep(0.08)
            now = time.monotonic()
            # Periodically verify the voice receive sink is still active and self-heal if dropped.
            if (now - self._last_rec_check_ts) >= 5.0:
                self._last_rec_check_ts = now
                vc = self._get_vc()
                if vc is not None and vc.is_connected() and not vc.is_recording():
                    _log.warning(
                        "Voice receive sink stopped in guild %s; restarting recording...",
                        self.guild_id,
                    )
                    try:
                        await self._ensure_recording(vc)
                    except Exception as exc:
                        _log.warning("Failed to restart voice receive sink: %s", exc)

            if self.mode not in ("wake", "music") or self._tts_speaking:
                continue
            flush_sec, _ = self._get_vad_params()
            ready = []
            with self._speaker_lock:
                for uid, sp in self._speaker_buffers.items():
                    if not sp["speaking"] or not sp["last_frame_ts"]:
                        continue
                    if (now - sp["last_frame_ts"]) >= flush_sec:
                        captured = bytes(sp["utterance"])
                        speech_sec = sp["speech_sec"]
                        peak_rms = sp["peak_rms"]
                        thr = max(float(settings.LIVE_VAD_RMS_THRESHOLD), sp["noise_floor"] * 2.2)
                        sp["utterance"].clear()
                        sp["preroll"].clear()
                        sp["speaking"] = False
                        sp["silence_sec"] = 0.0
                        sp["speech_sec"] = 0.0
                        sp["peak_rms"] = 0.0
                        if speech_sec >= 0.30:
                            ready.append((uid, captured, speech_sec, peak_rms, thr))

            for uid, captured, speech_sec, peak_rms, thr in ready:
                if self._is_blocked_by_owner_lock(uid):
                    _lock_log.info(
                        "Ignored DTX utterance from %s (floor locked to %s)",
                        self._format_user(uid),
                        self._format_user(self._command_owner_id),
                    )
                    continue
                should_dispatch = False
                with self._speaker_lock:
                    if uid not in self._pending_wake_check:
                        self._pending_wake_check.add(uid)
                        should_dispatch = True
                if should_dispatch:
                    audio_sec = len(captured) / 32000.0
                    _vad_log.info(
                        "Flushed %s | reason=dtx audio=%.2fs speech=%.2fs peak_rms=%.0f thr=%.0f",
                        self._format_user(uid),
                        audio_sec,
                        speech_sec,
                        peak_rms,
                        thr,
                    )
                    self.loop.create_task(self._check_wake_word(uid, captured, now))

    @staticmethod
    def _enqueue_audio(queue, data):
        if queue.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                queue.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            queue.put_nowait(data)

    def _window_matches(self, until_ts, speaker_id, user_id):
        if time.monotonic() > until_ts:
            return False
        return speaker_id is None or speaker_id == int(user_id)

    async def _speak_wake_reply(self, text):
        guild = self.manager.bot.get_guild(self.guild_id)
        if guild is None or not text:
            return
        await self.manager.bot.speak_in_vc(guild, text)

    async def _send_vc_notice(self, text, delete_after=8.0):
        guild = self.manager.bot.get_guild(self.guild_id)
        if guild is None or not text:
            return
        channel = self.manager.bot._resolve_vc_chat_channel(guild)
        if channel is None:
            return
        with contextlib.suppress(Exception):
            await channel.send(text, delete_after=delete_after)

    async def _check_wake_word(self, user_id, pcm_16k, captured_ts=None):
        try:
            if not self._running or self.mode not in ("wake", "music") or self._tts_speaking:
                return
            if self._is_blocked_by_owner_lock(user_id):
                _lock_log.info(
                    "Dropped utterance from %s before STT (locked to %s)",
                    self._format_user(user_id),
                    self._format_user(self._command_owner_id),
                )
                return
            t_start = time.monotonic()
            queue_wait = (t_start - captured_ts) if captured_ts is not None else 0.0
            if captured_ts is not None and queue_wait > float(settings.VOICE_STALE_UTTERANCE_SEC):
                _lock_log.warning(
                    "Dropped stale utterance from %s (age=%s > %.1fs)",
                    self._format_user(user_id),
                    fmt_ms(queue_wait),
                    float(settings.VOICE_STALE_UTTERANCE_SEC),
                )
                return

            detector = self.manager.wake_detector
            stt_t0 = time.perf_counter()
            try:
                transcript = await asyncio.wait_for(
                    self.loop.run_in_executor(
                        detector.executor, detector.transcribe, pcm_16k
                    ),
                    timeout=12.0,
                )
            except asyncio.TimeoutError:
                _stt_log.warning(
                    "Whisper STT timed out (>12s) for %s; releasing speaker slot.",
                    self._format_user(user_id),
                )
                return
            stt_elapsed = time.perf_counter() - stt_t0
            if not transcript:
                _stt_log.info(
                    "%s: <empty> (queue=%s, stt=%s)",
                    self._format_user(user_id),
                    fmt_ms(queue_wait),
                    fmt_ms(stt_elapsed),
                )
                return
            if self._is_blocked_by_owner_lock(user_id):
                _lock_log.info(
                    "Ignored transcript from %s after STT (locked to %s): '%s'",
                    self._format_user(user_id),
                    self._format_user(self._command_owner_id),
                    transcript,
                )
                return

            _stt_log.info(
                "%s: '%s' (queue=%s, stt=%s)",
                self._format_user(user_id),
                transcript,
                fmt_ms(queue_wait),
                fmt_ms(stt_elapsed),
            )

            # Mode 1 requires wake words at the start of the utterance to avoid chatter false positives.
            has_wake = detector.is_wake_phrase(
                transcript, anchored=(self.mode == "music")
            )
            in_pick_window = self._window_matches(
                self._song_pick_until, self._song_pick_speaker_id, user_id
            )
            in_reject_window = self._window_matches(
                self._music_reject_until, self._music_reject_speaker_id, user_id
            )
            in_followup = self._window_matches(
                self._followup_until, self._followup_speaker_id, user_id
            )
            in_music_followup = self._window_matches(
                self._music_followup_until, self._music_followup_speaker_id, user_id
            )

            # 1. Direct spoken number selection while alternative/search list is open (0 LLM tokens).
            if in_pick_window and self.manager.bot.has_active_voice_song_choices(
                self.guild_id
            ):
                picked_idx = detector.extract_song_number(transcript, allow_bare=True)
                if picked_idx is not None:
                    self._claim_command_owner(user_id)
                    self.clear_song_pick_window()
                    self._music_followup_until = 0.0
                    self._music_followup_speaker_id = None
                    exec_t0 = time.perf_counter()
                    _music_log.info(
                        "Trigger %s -> select_search_song(%d)",
                        self._format_user(user_id),
                        picked_idx,
                    )
                    result = await self._run_owned_tool(
                        user_id, "select_search_song", {"index": picked_idx}
                    )
                    exec_elapsed = time.perf_counter() - exec_t0
                    total_elapsed = (
                        (time.monotonic() - captured_ts) if captured_ts is not None else exec_elapsed
                    )
                    _music_log.ok(
                        "Done select_search_song(%d) | exec=%s total_e2e=%s",
                        picked_idx,
                        fmt_ms(exec_elapsed),
                        fmt_ms(total_elapsed),
                    )
                    if (
                        self.mode == "wake"
                        and str(result).lower().startswith(("invalid", "no ", "could not"))
                    ):
                        await self._speak_wake_reply(str(result))
                    return

            # 2. Wrong-song rejection right after playing or with wake phrase (0 LLM tokens).
            if (in_reject_window or has_wake) and detector.is_wrong_song_phrase(
                transcript
            ):
                if self.manager.bot.can_show_alternative_songs(self.guild_id):
                    self._claim_command_owner(user_id)
                    self._music_reject_until = 0.0
                    self._music_followup_until = 0.0
                    self._music_followup_speaker_id = None
                    _music_log.info(
                        "Trigger %s -> show_alternative_songs()",
                        self._format_user(user_id),
                    )
                    await self._run_owned_tool(user_id, "show_alternative_songs", {})
                    self.open_song_pick_window(user_id, duration=60.0)
                    if self.mode == "wake":
                        await self._speak_wake_reply(
                            "Coba kamu liat deh di chat voice channel ini, aku udah kasih list lagu yang serupa. "
                            "Kamu tinggal sebut aja nomornya ya!"
                        )
                    return

            # 3. Wake phrase + song number selection when list is available.
            if has_wake and self.manager.bot.has_active_voice_song_choices(
                self.guild_id
            ):
                picked_idx = detector.extract_song_number(transcript, allow_bare=False)
                if picked_idx is not None:
                    self._claim_command_owner(user_id)
                    self.clear_song_pick_window()
                    self._music_followup_until = 0.0
                    self._music_followup_speaker_id = None
                    exec_t0 = time.perf_counter()
                    _music_log.info(
                        "Trigger %s -> select_search_song(%d)",
                        self._format_user(user_id),
                        picked_idx,
                    )
                    result = await self._run_owned_tool(
                        user_id, "select_search_song", {"index": picked_idx}
                    )
                    exec_elapsed = time.perf_counter() - exec_t0
                    total_elapsed = (
                        (time.monotonic() - captured_ts) if captured_ts is not None else exec_elapsed
                    )
                    _music_log.ok(
                        "Done select_search_song(%d) | exec=%s total_e2e=%s",
                        picked_idx,
                        fmt_ms(exec_elapsed),
                        fmt_ms(total_elapsed),
                    )
                    if (
                        self.mode == "wake"
                        and str(result).lower().startswith(("invalid", "no ", "could not"))
                    ):
                        await self._speak_wake_reply(str(result))
                    return

            # 4. Local-only voice music trigger mode (0 LLM calls, 0 TTS, 0 tokens).
            if self.mode == "music":
                if not (has_wake or in_music_followup):
                    return
                if has_wake:
                    command_text = detector.strip_wake_prefix(transcript)
                    if not command_text:
                        # User paused right after saying the wake word; accept their next utterance.
                        self._music_followup_speaker_id = int(user_id)
                        self._music_followup_until = time.monotonic() + 5.0
                        _music_log.info(
                            "Wake heard from %s — listening 5s for follow-up command...",
                            self._format_user(user_id),
                        )
                        return
                else:
                    command_text = transcript.strip()
                    if not command_text:
                        return

                parsed = detector.parse_voice_music_command(command_text)
                if not parsed:
                    self._music_followup_until = 0.0
                    self._music_followup_speaker_id = None
                    _music_log.warning(
                        "Wake matched for %s, but no music command parsed from: '%s'",
                        self._format_user(user_id),
                        command_text,
                    )
                    await self._send_vc_notice(
                        f"Perintah suara tidak terdengar jelas (`{command_text}`). Coba ulangi lagi ya!",
                        delete_after=8.0,
                    )
                    return
                self._music_followup_until = 0.0
                self._music_followup_speaker_id = None
                action, value = parsed
                exec_t0 = time.perf_counter()
                _music_log.info(
                    "Trigger %s -> %s(%r)",
                    self._format_user(user_id),
                    action,
                    value,
                )
                await self._execute_voice_music_action(user_id, action, value)
                exec_elapsed = time.perf_counter() - exec_t0
                total_elapsed = (
                    (time.monotonic() - captured_ts) if captured_ts is not None else exec_elapsed
                )
                _music_log.ok(
                    "Done %s(%r) | exec=%s total_e2e=%s",
                    action,
                    value,
                    fmt_ms(exec_elapsed),
                    fmt_ms(total_elapsed),
                )
                return

            if not (has_wake or in_followup):
                return

            if has_wake:
                command_text = detector.strip_wake_prefix(transcript)
                if not command_text:
                    self._followup_speaker_id = int(user_id)
                    self._followup_until = (
                        time.monotonic() + settings.VOICE_WAKE_FOLLOWUP_SEC
                    )
                    await self._speak_wake_reply("Iya, ada apa?")
                    return
            else:
                command_text = transcript.strip()
                if not command_text:
                    return

            if detector.is_sleep_phrase(command_text):
                self._followup_until = 0.0
                self._followup_speaker_id = None
                await self._speak_wake_reply("Oke, panggil aku lagi kalau butuh ya.")
                return

            await self._handle_wake_gemma_turn(user_id, command_text)
        except Exception as exc:
            _log.warning("Wake-word handler failed: %s", exc)
        finally:
            with self._speaker_lock:
                self._pending_wake_check.discard(user_id)

    async def _run_owned_tool(self, user_id, tool_name, tool_args):
        """Execute a voice tool while holding the active speaker lock."""
        self._claim_command_owner(user_id)
        self._command_in_flight = True
        try:
            return await self.manager.bot.execute_live_voice_tool(
                self.guild_id,
                self.text_channel_id,
                user_id,
                tool_name,
                tool_args,
            )
        finally:
            self._command_in_flight = False
            self._claim_command_owner(user_id, ttl=2.0)

    async def _execute_voice_music_action(self, user_id, action, value):
        """Dispatch a parsed bilingual voice music command directly with zero LLM/TTS usage."""
        self._claim_command_owner(user_id)
        async with self._wake_turn_lock:
            self._command_in_flight = True
            try:
                if action == "play":
                    tool_name, tool_args = "play_music", {"query": value}
                elif action == "search":
                    tool_name, tool_args = "search_music", {"query": value}
                elif action == "wrong_song":
                    if not self.manager.bot.can_show_alternative_songs(self.guild_id):
                        return
                    tool_name, tool_args = "show_alternative_songs", {}
                elif action == "leave":
                    tool_name, tool_args = "voice_control", {"action": "leave"}
                else:
                    tool_name, tool_args = "control_music", {"action": action, "value": value}

                await self.manager.bot.execute_live_voice_tool(
                    self.guild_id,
                    self.text_channel_id,
                    user_id,
                    tool_name,
                    tool_args,
                )
                if action == "wrong_song":
                    self.open_song_pick_window(user_id, duration=60.0)
            finally:
                self._command_in_flight = False
                # Keep a short post-command lock so overlapping chatter cannot immediately overwrite it.
                self._claim_command_owner(user_id, ttl=2.0)

    async def _handle_wake_gemma_turn(self, user_id, command_text):
        async with self._wake_turn_lock:
            guild = self.manager.bot.get_guild(self.guild_id)
            member = guild.get_member(user_id) if guild else None
            display_name = (
                member.display_name if member else settings.DEFAULT_USER_NAME
            )
            room_id = f"discord_vc:{self.guild_id}"

            music_started = {"flag": False}
            alternatives_shown = {"flag": False}

            def sync_tool_executor(tool_name, tool_args):
                if tool_name in ("play_music", "select_search_song"):
                    music_started["flag"] = True
                elif tool_name == "show_alternative_songs":
                    alternatives_shown["flag"] = True
                future = asyncio.run_coroutine_threadsafe(
                    self.manager.bot.execute_live_voice_tool(
                        self.guild_id,
                        self.text_channel_id,
                        user_id,
                        tool_name,
                        tool_args,
                    ),
                    self.loop,
                )
                return future.result(timeout=25)

            reply = await self.loop.run_in_executor(
                None,
                self.manager.brain.think_rich,
                command_text,
                str(user_id),
                "discord_vc",
                display_name,
                room_id,
                "voice",
                self._wake_tools,
                sync_tool_executor,
                settings.VOICE_WAKE_LLM_MODEL,
                settings.VOICE_WAKE_FALLBACK_MODEL,
            )

            if alternatives_shown["flag"]:
                self.open_song_pick_window(user_id, duration=60.0)

            self._followup_speaker_id = int(user_id)
            self._followup_until = time.monotonic() + settings.VOICE_WAKE_FOLLOWUP_SEC

            if music_started["flag"]:
                return

            spoken = (reply.spoken_text or "").strip()
            if spoken:
                await self._speak_wake_reply(spoken)

    # --- Mode 2 Persistent Live Interactions ('/live always') ---

    def _start_live_session(self, speaker_user_id, initial_pcm_16k, trigger_text):
        if self._live_running or not self._running:
            return
        self.state = "active"
        self._active_speaker_id = speaker_user_id
        self._live_running = True
        self._sleep_after_turn = False
        self._last_activity = time.monotonic()
        self._last_speech_sent_ts = 0.0
        self._audio_in_queue = asyncio.Queue(maxsize=150)
        self._live_task = self.loop.create_task(
            self._run_live_loop(speaker_user_id, initial_pcm_16k, trigger_text)
        )

    async def _stop_live_session(self):
        self._live_running = False
        if self._live_task and not self._live_task.done():
            self._live_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._live_task
        self._live_task = None
        if self._audio_source is not None:
            self._audio_source.close()
            self._audio_source = None
        self._audio_in_queue = None
        self._active_speaker_id = None
        if self._running and self.mode == "wake":
            self.state = "standby"

    def _attach_audio_source(self, vc):
        music_state = self.manager.bot.music.get_state(self.guild_id)
        if music_state.is_music_active and (vc.is_playing() or vc.is_paused()):
            return None
        source = StreamingPCMAudioSource()
        if vc.is_playing() or vc.is_paused():
            stop_player_only(vc)
        vc.play(source)
        return source

    async def _run_live_loop(self, speaker_user_id, initial_pcm_16k, trigger_text):
        del trigger_text
        models_to_try = [settings.GEMINI_LIVE_MODEL]
        if (
            settings.GEMINI_LIVE_FALLBACK_MODEL
            and settings.GEMINI_LIVE_FALLBACK_MODEL != settings.GEMINI_LIVE_MODEL
        ):
            models_to_try.append(settings.GEMINI_LIVE_FALLBACK_MODEL)

        for model_name in models_to_try:
            if not self._live_running:
                break
            if str(model_name).lower().startswith("gemini-live-"):
                ok = await self._run_interactions_live_loop(
                    model_name, speaker_user_id
                )
            else:
                ok = await self._run_bidi_live_loop(
                    model_name, speaker_user_id, initial_pcm_16k
                )
            if ok:
                break

        if self._audio_source is not None:
            self._audio_source.close()
            self._audio_source = None
        self._audio_in_queue = None
        self._active_speaker_id = None
        self._live_running = False
        if self._running and self.mode == "wake":
            self.state = "standby"

    async def _create_live_interaction(self, model_name, system_instruction):
        live_tools = get_live_tool_declarations(
            has_discord_bridge=True,
            include_google_search=settings.LIVE_ENABLE_GOOGLE_SEARCH,
        )
        voice_name = settings.GEMINI_VOICE or "Fola"
        kwargs = {
            "model": model_name,
            "store": False,
            "system_instruction": system_instruction,
            "tools": live_tools,
            "generation_config": {
                "thinking_level": "minimal",
                "speech_config": [{"voice": voice_name}],
                "audio_config": {
                    "input_stream": "audio/pcm;rate=16000",
                    "vad_mode": "auto",
                    "silence_duration_ms": 600,
                },
            },
            "api_version": "v1beta",
        }
        try:
            return await self.manager.live_client.aio.interactions.create(**kwargs)
        except Exception as exc:
            err_lower = str(exc).lower()
            if "audio_config" in err_lower or "silence_duration" in err_lower:
                kwargs["generation_config"].pop("audio_config", None)
                try:
                    return await self.manager.live_client.aio.interactions.create(
                        **kwargs
                    )
                except Exception as retry_exc:
                    exc = retry_exc
                    err_lower = str(retry_exc).lower()
            if "google_search" in err_lower and settings.LIVE_ENABLE_GOOGLE_SEARCH:
                kwargs["tools"] = [
                    t for t in live_tools if t.get("type") != "google_search"
                ]
                try:
                    return await self.manager.live_client.aio.interactions.create(
                        **kwargs
                    )
                except Exception as retry_exc:
                    exc = retry_exc
                    err_lower = str(retry_exc).lower()
            if "voice" in err_lower or "speech_config" in err_lower:
                kwargs["generation_config"]["speech_config"] = [{"voice": "Fola"}]
                return await self.manager.live_client.aio.interactions.create(**kwargs)
            raise exc

    async def _run_interactions_live_loop(self, model_name, speaker_user_id):
        vc = self._get_vc()
        if vc is None or not vc.is_connected():
            return False

        uid_str = str(speaker_user_id) if speaker_user_id else "local_user"
        guild = self.manager.bot.get_guild(self.guild_id)
        member = (
            guild.get_member(speaker_user_id) if (guild and speaker_user_id) else None
        )
        default_name = member.display_name if member else settings.DEFAULT_USER_NAME
        system_instruction = self.manager.brain.build_voice_system_instruction(
            user_id=uid_str, default_name=default_name
        )

        try:
            interaction = await self._create_live_interaction(
                model_name, system_instruction
            )
            interaction_id = getattr(interaction, "id", None)
            if not interaction_id:
                raise RuntimeError("Live Interactions create() returned no interaction id.")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning("Live Interactions '%s' failed: %s", model_name, exc)
            return False

        self._live_consecutive_errors = 0
        reconnect_same_id = True
        while self._live_running and reconnect_same_id:
            reconnect_same_id = False
            try:
                async with self.manager.live_client.aio.interactions.connect(
                    interaction_id, api_version="v1beta"
                ) as session:
                    self._audio_source = self._attach_audio_source(vc)
                    sender = asyncio.create_task(
                        self._interactions_sender_task(session)
                    )
                    receiver = asyncio.create_task(
                        self._interactions_receiver_task(session, speaker_user_id)
                    )
                    done, pending = await asyncio.wait(
                        [sender, receiver],
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for task in pending:
                        task.cancel()
                        with contextlib.suppress(
                            asyncio.CancelledError, RuntimeError, Exception
                        ):
                            await task

                    receiver_result = None
                    transient_exc = None
                    for task in done:
                        exc = task.exception()
                        if exc is not None:
                            if isinstance(exc, asyncio.CancelledError):
                                continue
                            transient_exc = exc
                            continue
                        if task is receiver:
                            receiver_result = task.result()

                    if not self._live_running:
                        with contextlib.suppress(Exception):
                            await session.complete()
                        break

                    if receiver_result in ("fatal_error", "stop"):
                        break

                    if receiver_result == "reconnect":
                        with contextlib.suppress(Exception):
                            await session.detach()
                        reconnect_same_id = True
                        backoff = 0.5
                    elif (
                        transient_exc is not None
                        or receiver_result in ("transient_error", "done", None)
                    ):
                        self._live_consecutive_errors += 1
                        if self._live_consecutive_errors <= _MAX_LIVE_RECONNECTS:
                            reconnect_same_id = True
                            backoff = min(1.0 * self._live_consecutive_errors, 4.0)
                        else:
                            _log.warning(
                                "Live Interactions exceeded %s reconnect attempts (%s).",
                                _MAX_LIVE_RECONNECTS,
                                model_name,
                            )
                            break

                if reconnect_same_id and self._live_running:
                    await asyncio.sleep(backoff)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if not self._live_running:
                    break
                self._live_consecutive_errors += 1
                if self._live_consecutive_errors <= _MAX_LIVE_RECONNECTS:
                    backoff = min(1.0 * self._live_consecutive_errors, 4.0)
                    reconnect_same_id = True
                    await asyncio.sleep(backoff)
                else:
                    _log.warning("Live Interactions stream error (%s): %s", model_name, exc)
                    return True

        return True

    async def _send_audio_b64(self, session, pcm_16k_100ms):
        if not self._live_running or _is_session_closed(session):
            return False
        payload = base64.b64encode(pcm_16k_100ms).decode("ascii")
        try:
            await session.send({"event_type": "input.audio.append", "data": payload})
            return True
        except RuntimeError as exc:
            err_msg = str(exc).lower()
            if "detached" in err_msg or "terminal" in err_msg:
                return False
            raise

    async def _send_audio_stop(self, session):
        if not self._live_running or _is_session_closed(session):
            return False
        try:
            await session.send({"event_type": "input.audio.stop"})
            return True
        except RuntimeError as exc:
            err_msg = str(exc).lower()
            if "detached" in err_msg or "terminal" in err_msg:
                return False
            raise

    async def _interactions_sender_task(self, session):
        buf = bytearray()
        preroll = deque(maxlen=3)
        in_speech = False
        silence_chunks_sent = 0

        while (
            self._live_running
            and self._audio_in_queue is not None
            and not _is_session_closed(session)
        ):
            try:
                chunk = await asyncio.wait_for(self._audio_in_queue.get(), timeout=0.1)
            except asyncio.TimeoutError:
                if _is_session_closed(session):
                    return
                if in_speech:
                    if buf:
                        padded = bytes(buf) + b"\x00" * (
                            CHUNK_SIZE_16K_100MS - (len(buf) % CHUNK_SIZE_16K_100MS)
                        )
                        buf.clear()
                        for idx in range(0, len(padded), CHUNK_SIZE_16K_100MS):
                            if not await self._send_audio_b64(
                                session, padded[idx : idx + CHUNK_SIZE_16K_100MS]
                            ):
                                return
                            silence_chunks_sent += 1
                    else:
                        if not await self._send_audio_b64(
                            session, SILENCE_CHUNK_16K_100MS
                        ):
                            return
                        silence_chunks_sent += 1
                    if silence_chunks_sent >= _TRAILING_SILENCE_CHUNKS:
                        if not await self._send_audio_stop(session):
                            return
                        in_speech = False
                        silence_chunks_sent = 0
                continue

            buf.extend(chunk)
            while len(buf) >= CHUNK_SIZE_16K_100MS:
                send_chunk = bytes(buf[:CHUNK_SIZE_16K_100MS])
                del buf[:CHUNK_SIZE_16K_100MS]
                is_loud = compute_rms(send_chunk) >= settings.LIVE_VAD_RMS_THRESHOLD

                if is_loud:
                    if not in_speech:
                        for pre in preroll:
                            if not await self._send_audio_b64(session, pre):
                                return
                        preroll.clear()
                        in_speech = True
                    silence_chunks_sent = 0
                    self._last_speech_sent_ts = time.monotonic()
                    if not await self._send_audio_b64(session, send_chunk):
                        return
                elif in_speech:
                    if not await self._send_audio_b64(session, send_chunk):
                        return
                    silence_chunks_sent += 1
                    if silence_chunks_sent >= _TRAILING_SILENCE_CHUNKS:
                        if not await self._send_audio_stop(session):
                            return
                        in_speech = False
                        silence_chunks_sent = 0
                else:
                    preroll.append(send_chunk)

    async def _interactions_receiver_task(self, session, speaker_user_id):
        async for raw_event in session.receive():
            if not self._live_running:
                return "stop"
            ev = _event_to_dict(raw_event)
            ev_type = ev.get("event_type")

            if ev_type == "interaction.connected":
                self._live_consecutive_errors = 0

            elif ev_type == "output.audio.append":
                data = ev.get("data")
                if data:
                    self._live_consecutive_errors = 0
                    pcm_bytes = (
                        base64.b64decode(data) if isinstance(data, str) else bytes(data)
                    )
                    self._last_activity = time.monotonic()
                    if self._audio_source is not None:
                        self._audio_source.write_24k_mono(pcm_bytes)

            elif ev_type == "output.interrupted":
                if self._audio_source is not None:
                    self._audio_source.clear()

            elif ev_type == "function_call":
                self._last_activity = time.monotonic()
                call_id = ev.get("call_id") or ev.get("id") or ""
                name = ev.get("name") or ""
                args = ev.get("arguments")
                if not isinstance(args, dict):
                    args = {}

                is_error = False
                if name in ("play_music", "select_search_song"):
                    if self._audio_source is not None:
                        self._audio_source.close()
                        self._audio_source = None
                try:
                    result = await self.manager.bot.execute_live_voice_tool(
                        self.guild_id,
                        self.text_channel_id,
                        speaker_user_id,
                        name,
                        args,
                    )
                    if name == "show_alternative_songs":
                        self.open_song_pick_window(speaker_user_id, duration=60.0)
                except Exception as exc:
                    result = f"Tool error: {exc}"
                    is_error = True

                await session.send(
                    {
                        "event_type": "function_result",
                        "call_id": call_id,
                        "name": name,
                        "is_error": is_error,
                        "result": str(result),
                    }
                )

            elif ev_type == "interaction.requires_reconnection":
                return "reconnect"

            elif ev_type in ("interaction.completed", "interaction.cancelled"):
                return "done"

            elif ev_type == "error":
                err = ev.get("error") or {}
                code = ""
                if isinstance(err, dict):
                    code = str(err.get("code") or "").strip().lower()
                    _log.warning(
                        "Live Interaction error (%s): %s",
                        err.get("code"),
                        err.get("message"),
                    )
                else:
                    _log.warning("Live Interaction error: %s", err)
                if code in _FATAL_LIVE_ERROR_CODES:
                    return "fatal_error"
                return "transient_error"

        return "done"

    async def _run_bidi_live_loop(self, model_name, speaker_user_id, initial_pcm_16k):
        vc = self._get_vc()
        if vc is None or not vc.is_connected():
            return False

        uid_str = str(speaker_user_id) if speaker_user_id else "local_user"
        guild = self.manager.bot.get_guild(self.guild_id)
        member = (
            guild.get_member(speaker_user_id) if (guild and speaker_user_id) else None
        )
        default_name = member.display_name if member else settings.DEFAULT_USER_NAME
        system_instruction = self.manager.brain.build_voice_system_instruction(
            user_id=uid_str, default_name=default_name
        )

        config = types.LiveConnectConfig(
            response_modalities=[types.Modality.AUDIO],
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            thinking_config=types.ThinkingConfig(thinking_level="MINIMAL"),
            speech_config=types.SpeechConfig(
                voice_config=types.VoiceConfig(
                    prebuilt_voice_config=types.PrebuiltVoiceConfig(
                        voice_name=settings.GEMINI_VOICE
                    )
                )
            ),
            system_instruction=system_instruction,
            tools=_build_bidi_tools(),
        )

        connected = False
        try:
            async with self.manager.live_client.aio.live.connect(
                model=model_name, config=config
            ) as session:
                connected = True
                self._audio_source = self._attach_audio_source(vc)

                if initial_pcm_16k:
                    for idx in range(0, len(initial_pcm_16k), CHUNK_SIZE_16K_100MS):
                        chunk = initial_pcm_16k[idx : idx + CHUNK_SIZE_16K_100MS]
                        await session.send_realtime_input(
                            audio=types.Blob(
                                data=chunk, mime_type="audio/pcm;rate=16000"
                            )
                        )

                sender = asyncio.create_task(self._audio_sender_task(session))
                receiver = asyncio.create_task(
                    self._audio_receiver_task(session, speaker_user_id)
                )
                done, pending = await asyncio.wait(
                    [sender, receiver],
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                for task in done:
                    exc = task.exception()
                    if exc and not isinstance(exc, asyncio.CancelledError):
                        raise exc
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning("Bidi Live '%s' failed: %s", model_name, exc)
            return connected

    async def _audio_sender_task(self, session):
        buf = bytearray()
        while self._live_running and self._audio_in_queue is not None:
            try:
                chunk = await asyncio.wait_for(self._audio_in_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            buf.extend(chunk)
            while len(buf) >= CHUNK_SIZE_16K_100MS:
                send_chunk = bytes(buf[:CHUNK_SIZE_16K_100MS])
                del buf[:CHUNK_SIZE_16K_100MS]
                await session.send_realtime_input(
                    audio=types.Blob(
                        data=send_chunk, mime_type="audio/pcm;rate=16000"
                    )
                )

    async def _audio_receiver_task(self, session, speaker_user_id):
        while self._live_running:
            async for response in session.receive():
                sc = response.server_content
                if sc:
                    if sc.interrupted and self._audio_source is not None:
                        self._audio_source.clear()

                    if sc.model_turn:
                        for part in sc.model_turn.parts or []:
                            inline = getattr(part, "inline_data", None)
                            if inline and getattr(inline, "data", None):
                                self._last_activity = time.monotonic()
                                if self._audio_source is not None:
                                    self._audio_source.write_24k_mono(inline.data)

                    if sc.input_transcription and sc.input_transcription.text:
                        self._last_activity = time.monotonic()

                    if sc.output_transcription and sc.output_transcription.text:
                        self._last_activity = time.monotonic()

                if response.tool_call and response.tool_call.function_calls:
                    self._last_activity = time.monotonic()
                    responses = []
                    for call in response.tool_call.function_calls:
                        args = dict(call.args) if getattr(call, "args", None) else {}
                        if call.name in ("play_music", "select_search_song"):
                            if self._audio_source is not None:
                                self._audio_source.close()
                                self._audio_source = None
                        try:
                            result = await self.manager.bot.execute_live_voice_tool(
                                self.guild_id,
                                self.text_channel_id,
                                speaker_user_id,
                                call.name,
                                args,
                            )
                        except Exception as exc:
                            result = f"Tool error: {exc}"
                        responses.append(
                            types.FunctionResponse(
                                id=call.id,
                                name=call.name,
                                response={"result": str(result)},
                            )
                        )
                    await session.send_tool_response(function_responses=responses)


class DiscordLiveVoiceManager:
    """Coordinates per-guild Discord VC voice sessions."""

    def __init__(self, brain, bot, enable_ai_voice=True):
        self.brain = brain
        self.bot = bot
        self.enable_ai_voice = bool(enable_ai_voice)
        self.wake_detector = WakeWordDetector()
        self.live_client = (
            genai.Client(
                api_key=settings.get_api_key(),
                http_options={"api_version": "v1beta"},
            )
            if self.enable_ai_voice
            else None
        )
        self._sessions = {}

    def get_session(self, guild_id):
        return self._sessions.get(int(guild_id))

    async def start_guild(self, guild_id, text_channel_id=None, mode="music"):
        if not self.enable_ai_voice and mode != "music":
            raise RuntimeError(
                "AI voice chat is disabled in Mode 1 (Text AI + Voice Music mode)."
            )
        key = int(guild_id)
        existing = self._sessions.get(key)
        if existing is not None:
            existing.mode = mode
            if text_channel_id:
                existing.text_channel_id = text_channel_id
            await existing.start()
            return existing

        session = GuildLiveSession(
            self, guild_id=key, text_channel_id=text_channel_id, mode=mode
        )
        self._sessions[key] = session
        await session.start()
        return session

    async def stop_guild(self, guild_id):
        session = self._sessions.pop(int(guild_id), None)
        if session is not None:
            await session.stop()

    def set_tts_speaking(self, guild_id, active):
        session = self._sessions.get(int(guild_id))
        if session is not None:
            session.set_tts_speaking(active)

    def open_music_reject_window(self, guild_id, user_id=None, duration=45.0):
        session = self._sessions.get(int(guild_id))
        if session is not None:
            session.open_music_reject_window(user_id=user_id, duration=duration)

    def open_song_pick_window(self, guild_id, user_id=None, duration=60.0):
        session = self._sessions.get(int(guild_id))
        if session is not None:
            session.open_song_pick_window(user_id=user_id, duration=duration)

    def clear_song_pick_window(self, guild_id):
        session = self._sessions.get(int(guild_id))
        if session is not None:
            session.clear_song_pick_window()

    async def pause_always_output(self, guild_id):
        session = self._sessions.get(int(guild_id))
        if session is not None:
            await session.pause_always_output()

    async def pause_output_for_music(self, guild_id):
        await self.pause_always_output(guild_id)

    async def stop_all(self):
        for guild_id in list(self._sessions.keys()):
            await self.stop_guild(guild_id)

import asyncio
import contextlib
import ctypes.util
import datetime
import os
import re
import signal
import sys
import threading
import time
import discord
from config import settings
from core.human_chat import HumanChatController
from core.logger import fmt_ms, get_logger, setup_logging
from core.music import MusicManager, MusicSearcher
from core.tools import get_discord_tool_declarations
from core.voice import DiscordLiveVoiceManager, stop_player_only
from interfaces.discord.music_controller import DiscordMusicMixin
from interfaces.discord.slash_commands import register_slash_commands
from interfaces.discord.voice_tools import DiscordVoiceToolsMixin

_log = get_logger("DISCORD")
_dave_log = get_logger("DAVE")

_WAKE_PHRASE_RE = re.compile(
    r"^(?:ok(?:e|ay|ey)?|hey|hei|hai|hi|halo)\s+(?:elysia|elisia|alicia|ailicia|alisia|ellie|elly|ely|syna)\b[,:\s]*(.*)$"
    r"|^(?:elysia|elisia|alicia|ailicia|alisia|ellie|elly|ely|syna)\s+(?:tolong|bantu|please|pls)\b[,:\s]*(.*)$",
    re.IGNORECASE | re.DOTALL,
)

_MUSIC_CMDS = {
    "play",
    "p",
    "search",
    "skip",
    "s",
    "pause",
    "resume",
    "queue",
    "q",
    "np",
    "nowplaying",
    "volume",
    "vol",
    "loop",
    "shuffle",
    "clear",
    "radio",
}


class DiscordBot(DiscordMusicMixin, DiscordVoiceToolsMixin, discord.Bot):
    """Discord-native Elysia: text-to-text assistant, VC voice music triggers or full AI voice, and music."""

    def __init__(self, brain, mouth, persona, voice_mode="music"):
        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True
        intents.members = True
        super().__init__(intents=intents, auto_sync_commands=False)

        self.brain = brain
        self.mouth = mouth
        self.persona = persona
        self.voice_mode = "full" if str(voice_mode).lower() == "full" else "music"
        self.default_vc_mode = "music" if self.voice_mode == "music" else "wake"
        self.ai_name = persona.get("name", settings.ASSISTANT_NAME)
        self.command_prefix = settings.DISCORD_COMMAND_PREFIX
        self.ffmpeg_exec = settings.resolve_ffmpeg_executable()
        self.music = MusicManager()
        self.searcher = MusicSearcher()
        self.human_chat = HumanChatController()
        self.live_voice = DiscordLiveVoiceManager(
            brain=self.brain,
            bot=self,
            enable_ai_voice=(self.voice_mode == "full"),
        )
        self._channel_modes = {}
        self._guild_locks = {}
        self._reminder_tasks = set()
        self._last_play_query = {}
        self._last_play_candidates = {}
        self._voice_song_choices = {}
        self._voice_song_messages = {}
        self._active_player_views = {}
        self._discord_tools = get_discord_tool_declarations(include_google_search=True)
        self._commands_synced = False
        self._closing = False

        if not self.ffmpeg_exec:
            _log.warning(
                "FFmpeg not found (configured: '%s'). Set FFMPEG_PATH in .env or add FFmpeg to PATH.",
                settings.get_ffmpeg_path(),
            )

        if self.mouth is not None:
            self.mouth.cleanup_stale_files()

        register_slash_commands(self)

    def _get_guild_lock(self, guild_id):
        key = int(guild_id)
        lock = self._guild_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._guild_locks[key] = lock
        return lock

    async def _delete_file_with_retry(self, file_path, attempts=3, delay=0.3):
        for attempt in range(attempts):
            try:
                if os.path.exists(file_path):
                    os.remove(file_path)
                return
            except OSError:
                if attempt < attempts - 1:
                    await asyncio.sleep(delay)

    def _load_opus(self):
        if discord.opus.is_loaded():
            return True

        # Try system-installed libopus first (Linux/macOS VPS).
        sys_candidates = []
        found_opus = ctypes.util.find_library("opus")
        if found_opus:
            sys_candidates.append(found_opus)
        sys_candidates.extend(["libopus.so.0", "libopus.so", "libopus.dylib"])
        for lib_name in sys_candidates:
            try:
                discord.opus.load_opus(lib_name)
                _log.info("Loaded system Opus library: %s", lib_name)
                return True
            except Exception:
                pass

        # Fall back to bundled Windows DLLs.
        opus_candidates = [
            "libopus-0.x64.dll",
            "libopus-0.dll",
            os.path.join("data", "libopus-0.dll"),
            os.path.join("data", "libopus-0.x64.dll"),
        ]
        for opus_file in opus_candidates:
            opus_path = os.path.abspath(opus_file)
            if not os.path.exists(opus_path):
                continue
            try:
                discord.opus.load_opus(opus_path)
                _log.info("Loaded Opus library from: %s", opus_path)
                return True
            except Exception as exc:
                _log.warning("Failed to load Opus from %s: %s", opus_path, exc)
        return discord.opus.is_loaded()

    async def on_ready(self):
        ready_t0 = time.perf_counter()
        _log.ok("Connected as %s (ID: %s) | py-cord %s", self.user, self.user.id, discord.__version__)
        _log.info(
            "Assistant: %s | Text LLM: %s (fallback: %s)",
            self.ai_name,
            settings.DEFAULT_LLM_MODEL,
            settings.FALLBACK_LLM_MODEL,
        )
        if self.voice_mode == "full":
            _log.info("Voice Mode: Mode 2 (Full Mode — Wake: %s, Live: %s)", settings.VOICE_WAKE_LLM_MODEL, settings.GEMINI_LIVE_MODEL)
        else:
            _log.info(
                "Voice Mode: Mode 1 (Voice Music Trigger — whisper='%s', vad_rms=%.0f, flush=%.2fs, max=%.1fs)",
                settings.WHISPER_WAKE_MODEL,
                settings.LIVE_VAD_RMS_THRESHOLD,
                settings.VOICE_MUSIC_SILENCE_FLUSH_SEC,
                settings.VOICE_MUSIC_MAX_UTTERANCE_SEC,
            )

        if self._load_opus():
            _log.ok("Opus audio library: LOADED")
        else:
            _log.warning("Opus audio library NOT LOADED (voice may fail).")

        try:
            import davey

            davey_ver = str(getattr(davey, "__version__", "installed"))
            _dave_log.ok("DAVE E2EE library (davey): LOADED (%s)", davey_ver)
            if davey_ver.startswith("0.2.") or davey_ver.startswith("0.3."):
                _dave_log.warning(
                    "py-cord 2.8.x requires davey 0.1.x (<0.2.0). Audio encryption may stay inactive on davey >= 0.2.0."
                )
        except ImportError:
            _dave_log.warning("'davey' is not installed. Discord voice channels require DAVE E2EE.")

        if self.ffmpeg_exec:
            _log.ok("FFmpeg executable: %s", self.ffmpeg_exec)
        else:
            _log.warning("FFmpeg executable NOT FOUND.")

        # Sync slash commands once on startup and remove stale global/guild commands.
        if not self._commands_synced:
            try:
                sync_t0 = time.perf_counter()
                guild_ids = [g.id for g in self.guilds]
                await self.sync_commands(check_guilds=guild_ids, delete_existing=True)
                self._commands_synced = True
                _log.ok(
                    "Synced %d slash commands across %d server(s) in %s",
                    len(self.pending_application_commands),
                    len(guild_ids),
                    fmt_ms(time.perf_counter() - sync_t0),
                )
            except Exception as exc:
                _log.warning(
                    "Failed to sync slash commands (%s). Ensure the bot invite includes 'applications.commands'.",
                    exc,
                )
        _log.ok("Bot ready in %s", fmt_ms(time.perf_counter() - ready_t0))

    async def on_disconnect(self):
        _log.warning("Disconnected from Discord Gateway.")

    async def close(self):
        if self._closing:
            return
        self._closing = True
        print(f"Shutting down {self.ai_name} Discord bot...")
        self.human_chat.cancel_all()

        for task in list(self._reminder_tasks):
            if not task.done():
                task.cancel()
        self._reminder_tasks.clear()

        with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
            await asyncio.wait_for(self.live_voice.stop_all(), timeout=2.0)

        for vc in list(self.voice_clients):
            try:
                if vc.guild:
                    self.music.clear(vc.guild.id, reset_current=True)
                stop_player_only(vc)
                reader = getattr(vc, "_reader", None)
                if reader is not None:
                    with contextlib.suppress(Exception):
                        reader.stop()
                sock_reader = getattr(getattr(vc, "_connection", None), "_socket_reader", None)
                if sock_reader is not None:
                    with contextlib.suppress(Exception):
                        sock_reader.stop()
                if vc.is_connected():
                    with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
                        await asyncio.wait_for(vc.disconnect(force=True), timeout=2.0)
            except Exception as exc:
                _log.warning("Error closing voice client: %s", exc)

        with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError, Exception):
            await asyncio.wait_for(super().close(), timeout=3.0)

    # --- Voice connection helpers ---

    def _log_dave_state(self, vc, channel_name, elapsed_sec=None):
        suffix = f" in {fmt_ms(elapsed_sec)}" if elapsed_sec is not None else ""
        dave_session = getattr(getattr(vc, "_connection", None), "dave_session", None)
        if dave_session is None:
            _dave_log.info("Connected to '%s'%s (DAVE session: None)", channel_name, suffix)
            return
        ready = getattr(dave_session, "ready", None)
        can_encrypt = getattr(dave_session, "can_encrypt", None)
        proto = getattr(dave_session, "protocol_version", None)
        _dave_log.ok(
            "Connected to '%s'%s (DAVE proto=%s, ready=%s, can_encrypt=%s)",
            channel_name,
            suffix,
            proto,
            ready,
            can_encrypt,
        )

    async def join_voice(self, message, reply_on_success=True, auto_live=False):
        """Join the message author's voice channel with permission and DAVE checks."""
        if not message.guild:
            await message.reply("Voice channels are only available in servers.")
            return None

        voice_state = getattr(message.author, "voice", None)
        if not voice_state or not voice_state.channel:
            await message.reply("You need to join a voice channel first.")
            return None

        channel = voice_state.channel
        me = message.guild.me
        if me is not None:
            perms = channel.permissions_for(me)
            missing = []
            if not perms.connect:
                missing.append("Connect")
            if not perms.speak:
                missing.append("Speak")
            if missing:
                await message.reply(
                    f"Missing required permissions in **{channel.name}**: {', '.join(missing)}."
                )
                return None

        join_t0 = time.perf_counter()
        _log.info("Joining voice channel '%s'...", channel.name)
        try:
            vc = message.guild.voice_client
            if vc and not vc.is_connected():
                with contextlib.suppress(Exception):
                    await vc.disconnect(force=True)
                vc = None

            if vc:
                if vc.channel.id != channel.id:
                    await vc.move_to(channel)
            else:
                vc = await channel.connect(timeout=30, reconnect=True)

            for _ in range(20):
                if vc and vc.is_connected():
                    break
                await asyncio.sleep(0.5)

            if not vc or not vc.is_connected():
                if vc:
                    with contextlib.suppress(Exception):
                        await vc.disconnect(force=True)
                await message.reply(
                    f"Could not complete voice connection to **{channel.name}**. Please try again."
                )
                return None

            for _ in range(6):
                dave_session = getattr(getattr(vc, "_connection", None), "dave_session", None)
                if dave_session is None or getattr(dave_session, "can_encrypt", False):
                    break
                await asyncio.sleep(0.25)

            self._log_dave_state(vc, channel.name, elapsed_sec=(time.perf_counter() - join_t0))

            live_note = ""
            if auto_live:
                try:
                    await self.live_voice.start_guild(
                        message.guild.id,
                        text_channel_id=message.channel.id,
                        mode=self.default_vc_mode,
                    )
                    if self.default_vc_mode == "music":
                        live_note = (
                            "\nListening for voice music triggers "
                            '(**"Elysia / Alicia / Ellie + putar / play / skip / pause / stop ..."**,'
                            " `/live off` to disable)."
                        )
                    else:
                        live_note = (
                            '\nListening for **"Ok Elysia"** in VC '
                            "(`/live always` for continuous mode, `/live music` for music-only triggers, `/live off` to disable)."
                        )
                except Exception as exc:
                    _log.warning("Could not auto-start live voice: %s", exc)

            if reply_on_success:
                await message.reply(f"Joined voice channel: **{channel.name}**{live_note}")
            return vc

        except asyncio.TimeoutError:
            await message.reply("Voice connection timed out.")
            return None
        except Exception as exc:
            _log.error("Error joining voice channel '%s': %s", channel.name, exc)
            await message.reply(f"Failed to join voice channel: {exc}")
            return None

    async def leave_voice(self, message):
        if not message.guild:
            await message.reply("Voice channels are only available in servers.")
            return

        await self.live_voice.stop_guild(message.guild.id)
        vc = message.guild.voice_client
        self.music.set_radio(message.guild.id, False)
        self.music.clear(message.guild.id, reset_current=True)
        await self._expire_player_view(message.guild.id)
        if not vc:
            await message.reply("I am not in a voice channel.")
            return

        try:
            if vc.is_playing() or vc.is_paused():
                vc.stop()
                await asyncio.sleep(0.3)
            await vc.disconnect(force=False)
            await message.reply("Left voice channel.")
        except Exception as exc:
            _log.warning("Error leaving voice channel: %s", exc)
            with contextlib.suppress(Exception):
                await vc.disconnect(force=True)

    async def on_voice_state_update(self, member, before, after):
        """Auto-stop playback and Radio when all human listeners leave the voice channel."""
        if member.bot:
            return
        guild = member.guild
        if guild is None:
            return
        vc = guild.voice_client
        if vc is None or not vc.is_connected() or vc.channel is None:
            return
        # Only react when someone leaves or moves out of the bot's current channel.
        if before.channel != vc.channel or after.channel == vc.channel:
            return
        if self._has_human_listeners(guild):
            return
        state = self.music.get_state(guild.id)
        if not (vc.is_playing() or vc.is_paused() or state.radio_mode or state.is_music_active):
            return
        self.music.snapshot_stopped(guild.id)
        if vc.is_playing() or vc.is_paused():
            stop_player_only(vc)
        await self._expire_player_view(guild.id)
        await self._send_channel_message(
            guild, content="Voice channel is empty — stopped playback & Radio."
        )

    # --- Explicit TTS voice output (!say only; normal text chat stays text-only) ---

    async def speak_in_vc(self, guild, text):
        if self.mouth is None:
            return False

        vc = guild.voice_client
        if vc is None or not vc.is_connected():
            return False

        state = self.music.get_state(guild.id)
        if state.is_music_active and (vc.is_playing() or vc.is_paused()):
            return False

        if not self.ffmpeg_exec:
            _log.error("FFmpeg executable not found; cannot play TTS in Discord VC.")
            return False

        await self.live_voice.pause_always_output(guild.id)
        self.live_voice.set_tts_speaking(guild.id, True)
        loop = asyncio.get_running_loop()
        file_path = await loop.run_in_executor(None, self.mouth.say_to_file, text)
        if not file_path or not os.path.exists(file_path):
            self.live_voice.set_tts_speaking(guild.id, False)
            return False

        if vc.is_playing():
            stop_player_only(vc)

        try:
            source = discord.FFmpegPCMAudio(
                executable=self.ffmpeg_exec,
                source=file_path,
                options="-vn -loglevel warning",
            )

            def after_tts(error):
                self.live_voice.set_tts_speaking(guild.id, False)
                if error:
                    _log.warning("TTS playback error: %s", error)
                asyncio.run_coroutine_threadsafe(self._delete_file_with_retry(file_path), loop)

            vc.play(source, after=after_tts)
            return True
        except Exception as exc:
            self.live_voice.set_tts_speaking(guild.id, False)
            _log.error("Error playing TTS in VC: %s", exc)
            await self._delete_file_with_retry(file_path)
            return False

    # --- Chat processing (Text-to-Text Multi-Bubble) ---

    def _log_chat(self, author, user_text, ai_response):
        try:
            log_path = os.path.join("data", "logs", "chat_log.txt")
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(f"[{timestamp}] [DISCORD] {author}: {user_text}\n")
                f.write(f"[{timestamp}] [DISCORD] {self.ai_name}: {ai_response}\n")
        except OSError as exc:
            _log.warning("Failed to save chat log: %s", exc)

    async def _process_batched_chat(self, message, combined_text, mode):
        is_dm = isinstance(message.channel, discord.DMChannel)
        room_id = f"dm:{message.author.id}" if is_dm else f"discord:{message.channel.id}"
        platform = "discord_dm" if is_dm else "discord"

        def sync_tool_executor(tool_name, tool_args):
            future = asyncio.run_coroutine_threadsafe(
                self._run_tool_async(message, tool_name, tool_args), self.loop
            )
            return future.result(timeout=25)

        async with message.channel.typing():
            loop = asyncio.get_running_loop()
            reply = await loop.run_in_executor(
                None,
                self.brain.think_rich,
                combined_text,
                str(message.author.id),
                platform,
                message.author.display_name,
                room_id,
                mode,
                self._discord_tools,
                sync_tool_executor,
            )

        self._log_chat(message.author, combined_text, reply.spoken_text)
        await self.human_chat.send_bubbles(
            message.channel, reply, reference_message=message, use_reply_on_first=True
        )

    def _build_help_embed(self):
        p = self.command_prefix
        embed = discord.Embed(
            title=f"{self.ai_name} Commands",
            description=(
                f"Use `/` slash commands, `{p}<command>`, mention `@{self.ai_name}`, "
                f"or say `ok elysia ...`."
            ),
            color=discord.Color.teal(),
        )
        if self.voice_mode == "music":
            voice_value = (
                f"`/join` or `{p}join` — join VC for voice music triggers (0 voice tokens)\n"
                f"Wake names: `Elysia` / `Alicia` / `Ellie` / `Ely` + "
                f"`putar/play <song>`, `cari/search <song>`, `skip/lewati`, `pause/jeda`, "
                f"`resume/lanjut`, `stop/berhenti`, `volume <0-100>`, `kencengin/pelanin`, "
                f"`loop/ulang`, `shuffle/acak`, `queue/antrian`, `keluar/leave`\n"
                f"After play/search: `bukan yang ini` / `wrong song`, `nomor <n>` / `number <n>`\n"
                f"`/live music` · `/live off` · `/live status` · `/leave`"
            )
        else:
            voice_value = (
                f'`/join` or `{p}join` — join VC & listen for "Ok Elysia"\n'
                f"Voice music triggers: `Elysia` / `Alicia` / `Ellie` + `putar/play`, `cari/search`, "
                f"`skip`, `pause`, `resume`, `stop`, `volume`, `loop`, `shuffle`, `queue`, `bukan yang ini`, `nomor <n>`\n"
                f"`/live music` — music triggers only (0 voice tokens)\n"
                f"`/live on` — wake-word voice chat\n"
                f"`/live always` — continuous voice conversation\n"
                f"`/live off` · `/live status` · `/leave`"
            )
        embed.add_field(name="Voice Channel Assistant", value=voice_value, inline=False)
        embed.add_field(
            name="Text Assistant & Chat",
            value=(
                f"`{p}chat on|off` `{p}mode chat|assistant` `{p}remember <fact>` "
                f"`{p}reset` `{p}say <text>`"
            ),
            inline=False,
        )
        embed.add_field(
            name="Music",
            value=(
                f"`{p}play <query|url>` (Yes/No confirm) `{p}search <query>` `{p}skip` `{p}pause` `{p}resume`\n"
                f"`{p}queue` `{p}np` `{p}volume <0-100>` `{p}loop <off|track|queue>` "
                f"`{p}shuffle` `{p}clear` `{p}stop`"
            ),
            inline=False,
        )
        return embed

    async def on_message(self, message):
        if message.author.bot or message.author == self.user:
            return

        is_dm = isinstance(message.channel, discord.DMChannel)
        is_mentioned = self.user in message.mentions
        raw_content = (message.content or "").strip()
        is_prefixed = raw_content.startswith(self.command_prefix) and len(raw_content) > len(
            self.command_prefix
        )
        is_active_channel = self.human_chat.is_active(message.channel.id)

        cleaned_mention = (
            raw_content.replace(f"<@{self.user.id}>", "")
            .replace(f"<@!{self.user.id}>", "")
            .strip()
            if is_mentioned
            else raw_content
        )

        wake_match = _WAKE_PHRASE_RE.match(cleaned_mention)
        is_wake = wake_match is not None

        if not (is_dm or is_mentioned or is_prefixed or is_wake or is_active_channel):
            return

        if is_prefixed:
            user_text = raw_content[len(self.command_prefix) :].strip()
        elif is_wake:
            user_text = (wake_match.group(1) or wake_match.group(2) or "").strip()
            if not user_text:
                await message.reply("Iya, kenapa?", mention_author=False)
                return
        else:
            user_text = cleaned_mention

        if not user_text:
            return

        parts = user_text.split(maxsplit=1)
        cmd = parts[0].lower()
        args = parts[1].strip() if len(parts) > 1 else ""
        msg_lower = user_text.lower()

        if cmd == "help" and (is_prefixed or is_mentioned or is_dm):
            await message.reply(embed=self._build_help_embed())
            return

        if cmd == "live" and is_prefixed:
            if not message.guild:
                await message.reply("Voice listener is only available in server voice channels.")
                return
            sub = args.lower() or self.default_vc_mode
            if sub == "off":
                await self.live_voice.stop_guild(message.guild.id)
                await message.reply("Voice listener turned **OFF**.")
                return
            if sub == "status":
                sess = self.live_voice.get_session(message.guild.id)
                if not sess:
                    await message.reply("Voice listener is **OFF**.")
                else:
                    await message.reply(
                        f"Voice listener mode: **{sess.mode}** | state: **{sess.state}**"
                    )
                return
            if sub in ("music", "on", "wake", "always"):
                if self.voice_mode == "music":
                    if sub == "always":
                        await message.reply(
                            "Bot is running in Mode 1 (Text AI + Voice Music Trigger, 0 voice tokens). "
                            "Restart and select Mode 2 (Full Mode) for AI voice chat."
                        )
                        return
                    mode = "music"
                else:
                    if sub == "music":
                        mode = "music"
                    elif sub == "always":
                        mode = "always"
                    else:
                        mode = "wake"
                vc = message.guild.voice_client
                if vc is None or not vc.is_connected():
                    vc = await self.join_voice(message, reply_on_success=False, auto_live=False)
                    if vc is None:
                        return
                try:
                    await self.live_voice.start_guild(
                        message.guild.id, text_channel_id=message.channel.id, mode=mode
                    )
                    if mode == "always":
                        await message.reply(
                            f"Live voice **ALWAYS ON** in **{vc.channel.name}**. Speak freely!"
                        )
                    elif mode == "music":
                        await message.reply(
                            f"Voice music triggers **ON** in **{vc.channel.name}** (0 voice tokens). "
                            'Say **"Elysia / Alicia / Ellie + putar / play / skip / pause / stop ..."**.'
                        )
                    else:
                        await message.reply(
                            f'Live voice **ON** in **{vc.channel.name}**. Say **"Ok Elysia"** to talk.'
                        )
                except Exception as exc:
                    await message.reply(f"Failed to start voice listener: {exc}")
                return
            await message.reply(
                f"Usage: `{self.command_prefix}live music|on|always|off|status`"
            )
            return

        if cmd == "chat" and is_prefixed:
            sub = args.lower()
            if sub == "on":
                self.human_chat.enable_channel(message.channel.id)
                await message.reply(
                    f"Active chat enabled here. I'll reply without needing mentions "
                    f"(`{self.command_prefix}chat off` to turn off)."
                )
            elif sub == "off":
                self.human_chat.disable_channel(message.channel.id)
                await message.reply("Active chat disabled for this channel.")
            else:
                state_lbl = "ON" if is_active_channel else "OFF"
                await message.reply(
                    f"Active chat is **{state_lbl}**. Use `{self.command_prefix}chat on` or `off`."
                )
            return

        if cmd == "mode" and is_prefixed:
            sub = args.lower()
            if sub in ("chat", "assistant"):
                self._channel_modes[message.channel.id] = sub
                await message.reply(f"Channel mode set to **{sub}**.")
            else:
                current_mode = self._channel_modes.get(message.channel.id, "chat")
                await message.reply(
                    f"Current mode: **{current_mode}**. Use `{self.command_prefix}mode chat` or `assistant`."
                )
            return

        if cmd == "say" and is_prefixed:
            if not message.guild:
                await message.reply("Voice playback is only available in servers.")
                return
            if self.mouth is None:
                await message.reply(
                    "TTS is disabled in Mode 1 (Text AI + Voice Music mode). "
                    "Restart in Mode 2 (Full Mode) to use TTS."
                )
                return
            if not args:
                await message.reply(f"Usage: `{self.command_prefix}say <text>`")
                return
            vc = message.guild.voice_client
            if vc is None or not vc.is_connected():
                vc = await self.join_voice(message, reply_on_success=False, auto_live=False)
                if vc is None:
                    return
            spoken = await self.speak_in_vc(message.guild, args)
            if not spoken:
                await message.reply("Could not speak right now (music may be playing or TTS failed).")
            return

        if (is_prefixed or is_mentioned or is_dm or is_wake) and msg_lower in (
            "join",
            "join vc",
            "come here",
            "masuk vc",
        ):
            await self.join_voice(message, auto_live=True)
            return

        if (is_prefixed or is_mentioned or is_dm or is_wake) and msg_lower in (
            "leave",
            "leave vc",
            "keluar vc",
            "disconnect",
        ):
            await self.leave_voice(message)
            return

        if (is_prefixed or is_mentioned or is_dm or is_wake) and msg_lower in (
            "shh",
            "shut up",
            "stop",
            "diam",
            "berhenti",
        ):
            if not message.guild:
                await message.reply("Voice playback is only available in servers.")
                return
            await self.stop_playback(message.guild, reply_message=message)
            return

        if (is_prefixed or is_mentioned) and cmd in _MUSIC_CMDS:
            await self._handle_music_command(message, cmd, args)
            return

        room_id = f"dm:{message.author.id}" if is_dm else f"discord:{message.channel.id}"
        if cmd == "reset" and not args and (is_prefixed or is_mentioned or is_dm):
            self.brain.reset_room(room_id)
            await message.reply("Cleared conversation history for this chat.")
            return

        if cmd == "remember" and is_prefixed:
            if not args:
                await message.reply(f"Usage: `{self.command_prefix}remember <fact>`")
                return
            saved = self.brain.remember_fact(str(message.author.id), args)
            if saved:
                await message.reply(f"Got it, I'll remember: **{saved}**")
            else:
                await message.reply("That fact was too short to save.")
            return

        if is_prefixed and not (is_dm or is_mentioned or is_wake):
            return

        mode = "assistant" if is_wake else self._channel_modes.get(message.channel.id, "chat")
        delay_override = 0.25 if is_wake else None
        self.human_chat.queue_message(
            message,
            user_text,
            mode,
            self._process_batched_chat,
            delay_override=delay_override,
        )


def _is_console_quit_command(line):
    return (line or "").strip().lower() in ("q", "quit", "exit", "stop")


def run_discord(brain, mouth, persona, enable_console_quit=True, voice_mode="music"):
    token = settings.get_discord_token()
    if not token:
        print("Error: cannot start Discord bot because DISCORD_BOT_TOKEN is missing.")
        return

    ai_name = persona.get("name", settings.ASSISTANT_NAME)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    stop_event = asyncio.Event()
    interrupt_count = {"n": 0}
    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = (
        signal.getsignal(signal.SIGTERM) if hasattr(signal, "SIGTERM") else None
    )

    def _handle_sigint(signum, frame):
        del signum, frame
        interrupt_count["n"] += 1
        if interrupt_count["n"] == 1:
            print(
                f"\nShutting down {ai_name} cleanly... (press Ctrl+C again to force exit)"
            )
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(stop_event.set)
        else:
            print("\nForce exiting...")
            os._exit(0)

    signal.signal(signal.SIGINT, _handle_sigint)
    if prev_sigterm is not None:
        signal.signal(signal.SIGTERM, _handle_sigint)

    if enable_console_quit:
        print(
            f"Tip: type 'q' or 'stop' + Enter (or press Ctrl+C) to shut down {ai_name} cleanly."
        )

        def _watch_console_quit():
            with contextlib.suppress(EOFError, OSError, RuntimeError):
                while not stop_event.is_set():
                    line = sys.stdin.readline()
                    if not line:
                        break
                    if _is_console_quit_command(line):
                        print(f"Shutting down {ai_name} cleanly...")
                        with contextlib.suppress(RuntimeError):
                            loop.call_soon_threadsafe(stop_event.set)
                        break

        threading.Thread(
            target=_watch_console_quit,
            name="discord-console-quit",
            daemon=True,
        ).start()

    async def runner():
        async def _sigint_wakeup():
            # Keep Windows ProactorEventLoop waking periodically so Ctrl+C is delivered promptly.
            while not stop_event.is_set():
                await asyncio.sleep(0.5)

        client = DiscordBot(brain, mouth, persona, voice_mode=voice_mode)
        wakeup_task = asyncio.create_task(_sigint_wakeup())
        start_task = asyncio.create_task(client.start(token))
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            done, pending = await asyncio.wait(
                [start_task, stop_task],
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_task in done:
                await client.close()
                start_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await start_task
            else:
                for task in pending:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                exc = start_task.exception()
                if exc and not isinstance(exc, asyncio.CancelledError) and not stop_event.is_set():
                    raise exc
        finally:
            wakeup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await wakeup_task
            if not client.is_closed() and not client._closing:
                await client.close()

    try:
        loop.run_until_complete(runner())
    except KeyboardInterrupt:
        pass
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        if prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        for task in pending:
            task.cancel()
        if pending:
            with contextlib.suppress(Exception):
                loop.run_until_complete(asyncio.wait(pending, timeout=1.0))
        with contextlib.suppress(Exception):
            loop.close()
        print(f"{ai_name} shut down cleanly.")
        sys.stdout.flush()
        sys.stderr.flush()
        if stop_event.is_set():
            os._exit(0)

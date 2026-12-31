import asyncio
import os
import random
import time
import discord
from core.logger import fmt_ms, get_logger
from core.music import MusicSearcher
from core.voice import stop_player_only
from interfaces.discord.views import (
    NowPlayingView,
    PausedPlaybackView,
    PlayConfirmView,
    SearchSelectView,
    StoppedPlaybackView,
)

_log = get_logger("MUSIC")

_COLOR_PLAYING = discord.Color(0xFA243C)
_COLOR_MUTED = discord.Color(0x2B2D31)
_COLOR_CONFIRM = discord.Color(0xF59E0B)


class _PrewarmedAudioSource(discord.AudioSource):
    """Wraps an AudioSource with its first frame pre-read to avoid startup 2x catch-up bursts."""

    def __init__(self, inner, first_frame):
        self._inner = inner
        self._first_frame = first_frame

    def is_opus(self):
        return self._inner.is_opus()

    def read(self):
        if self._first_frame is not None:
            frame = self._first_frame
            self._first_frame = None
            return frame
        return self._inner.read()

    def cleanup(self):
        self._first_frame = None
        self._inner.cleanup()


class DiscordMusicMixin:
    """Music playback, queue management, and command handlers for DiscordBot."""

    def log_music_event(self, guild, detail):
        name = guild.name if guild else "?"
        _log.info("[%s] %s", name, detail)

    @staticmethod
    def _track_prefetch_key(track):
        if track is None:
            return ""
        return track.lazy_query or track.webpage_url or ""

    @staticmethod
    def _get_fade_sec():
        try:
            val = float(os.getenv("MUSIC_FADE_SEC", "0") or "0")
        except ValueError:
            return 0.0
        return max(0.0, min(10.0, val))

    def _cancel_prefetch(self, guild_id):
        tasks = getattr(self, "_prefetch_tasks", None)
        if not tasks:
            return
        task = tasks.pop(int(guild_id), None)
        if task is not None and not task.done():
            task.cancel()

    async def _fetch_radio_batch(self, loop, guild, state):
        """Fetch a randomized Radio batch anchored to the user's seed track with light drift."""
        anchor = state.radio_anchor
        recent = state.current or state.last_track
        if anchor is not None and recent is not None and anchor is not recent:
            primary_seed = anchor if random.random() < 0.75 else recent
            fallback_seed = recent if primary_seed is anchor else anchor
        else:
            primary_seed = anchor or recent
            fallback_seed = None

        if primary_seed is None:
            return [], None

        tracks = await loop.run_in_executor(
            None,
            self.searcher.get_radio_tracks,
            primary_seed,
            list(state.played_ids),
            5,
        )
        if tracks:
            return tracks, primary_seed
        if fallback_seed is not None:
            tracks = await loop.run_in_executor(
                None,
                self.searcher.get_radio_tracks,
                fallback_seed,
                list(state.played_ids),
                5,
            )
            if tracks:
                self.music.set_radio_anchor(guild.id, fallback_seed)
                return tracks, fallback_seed
        return [], primary_seed

    def _schedule_prefetch(self, guild):
        """Pre-fill Radio if needed and resolve the next track's stream in the background."""
        if guild is None:
            return
        if not hasattr(self, "_prefetch_tasks"):
            self._prefetch_tasks = {}
        self._cancel_prefetch(guild.id)

        async def _worker():
            try:
                await asyncio.sleep(1.5)
                loop = asyncio.get_running_loop()
                state = self.music.get_state(guild.id)
                vc = guild.voice_client
                if vc is None or not vc.is_connected() or not state.is_music_active:
                    return
                if not state.queue and state.radio_mode and state.loop_mode == "off":
                    if not self._has_human_listeners(guild):
                        return
                    radio_tracks, used_seed = await self._fetch_radio_batch(loop, guild, state)
                    if radio_tracks:
                        self.music.add_tracks(guild.id, radio_tracks)
                        _log.info(
                            "[%s] Radio pre-queued %d track(s) (seed: '%s')",
                            guild.name,
                            len(radio_tracks),
                            used_seed.title if used_seed else "?",
                        )
                if not state.queue:
                    return
                nxt = state.queue[0]
                key = self._track_prefetch_key(nxt)
                if not key:
                    return
                if state.prefetched_key == key and state.prefetched_stream_url:
                    return
                t0 = time.perf_counter()
                stream_url, updated = await loop.run_in_executor(
                    None, self.searcher.resolve_stream, nxt
                )
                # Only store if the same track is still next in queue.
                if state.queue and self._track_prefetch_key(state.queue[0]) == key:
                    self.music.set_prefetch(guild.id, key, stream_url, updated, time.time())
                    _log.info(
                        "[%s] Pre-fetched next: '%s' in %s",
                        guild.name,
                        updated.title,
                        fmt_ms(time.perf_counter() - t0),
                    )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                _log.warning("[%s] Prefetch skipped: %s", guild.name, exc)

        self._prefetch_tasks[int(guild.id)] = asyncio.create_task(_worker())

    async def _build_and_prewarm_source(self, loop, stream_url, updated_track, state):
        """Create FFmpeg AudioSource (Opus copy or optional fade PCM) and pre-read 1 frame."""
        before_options = MusicSearcher.build_ffmpeg_before_options(updated_track.http_headers)
        fade_sec = self._get_fade_sec()
        use_fade = fade_sec > 0 and updated_track.duration >= (fade_sec + 4)

        source = None
        if use_fade:
            fade_in = min(1.5, fade_sec)
            fade_out_start = max(0.0, float(updated_track.duration) - fade_sec)
            fade_opts = (
                f"{MusicSearcher.FFMPEG_OPTIONS} "
                f"-af afade=t=in:st=0:d={fade_in:.2f},"
                f"afade=t=out:st={fade_out_start:.2f}:d={fade_sec:.2f}"
            )
            raw_source = discord.FFmpegPCMAudio(
                stream_url,
                executable=self.ffmpeg_exec,
                before_options=before_options,
                options=fade_opts,
            )
            source = discord.PCMVolumeTransformer(raw_source, volume=state.volume)
        else:
            is_opus_stream = (
                "mime=audio%2Fwebm" in stream_url
                or "mime=audio/webm" in stream_url
                or "itag=251" in stream_url
            )
            if is_opus_stream:
                try:
                    source = discord.FFmpegOpusAudio(
                        stream_url,
                        executable=self.ffmpeg_exec,
                        codec="copy",
                        before_options=before_options,
                        options=MusicSearcher.FFMPEG_OPTIONS,
                    )
                except Exception as exc:
                    _log.warning(
                        "FFmpegOpusAudio passthrough failed for '%s' (%s); falling back to PCM.",
                        updated_track.title,
                        exc,
                    )
            if source is None:
                raw_source = discord.FFmpegPCMAudio(
                    stream_url,
                    executable=self.ffmpeg_exec,
                    before_options=before_options,
                    options=MusicSearcher.FFMPEG_OPTIONS,
                )
                source = discord.PCMVolumeTransformer(raw_source, volume=state.volume)

        try:
            first_frame = await loop.run_in_executor(None, source.read)
            if first_frame:
                return _PrewarmedAudioSource(source, first_frame)
        except Exception as exc:
            _log.warning("Pre-warm read failed for '%s': %s", updated_track.title, exc)
        return source

    def _resolve_vc_chat_channel(self, guild, fallback_channel=None):
        """Prefer the connected VoiceChannel's built-in text chat when permitted."""
        if guild is not None:
            vc = guild.voice_client
            if vc is not None and vc.is_connected() and vc.channel is not None:
                me = guild.me
                if me is None or vc.channel.permissions_for(me).send_messages:
                    return vc.channel
        if fallback_channel is not None:
            return fallback_channel
        if guild is not None:
            state = self.music.get_state(guild.id)
            if state.text_channel_id:
                return guild.get_channel(state.text_channel_id)
        return None

    def has_active_voice_song_choices(self, guild_id):
        return bool(self._voice_song_choices.get(int(guild_id)))

    def can_show_alternative_songs(self, guild_id):
        key = int(guild_id)
        return bool(
            self._last_play_candidates.get(key) or self._last_play_query.get(key)
        )

    async def _expire_player_view(self, guild_id):
        """Disable buttons on the previous music player embed for this guild."""
        prev = self._active_player_views.pop(int(guild_id), None)
        if prev is not None:
            await prev.expire()

    async def _register_player_view(self, guild_id, view, expire_previous=True):
        key = int(guild_id)
        if expire_previous:
            prev = self._active_player_views.get(key)
            if prev is not None and prev is not view:
                await prev.expire()
        self._active_player_views[key] = view

    @staticmethod
    def _has_human_listeners(guild):
        vc = guild.voice_client if guild else None
        if vc is None or not vc.is_connected() or vc.channel is None:
            return False
        return any(not member.bot for member in vc.channel.members)

    def build_now_playing_embed(self, guild, track=None):
        """Build a clean Apple Music / Mochy style Now Playing embed."""
        state = self.music.get_state(guild.id)
        t = track or state.current
        vc = guild.voice_client
        is_paused = bool(vc and vc.is_paused())

        if is_paused:
            status_label = "Paused"
            color = _COLOR_MUTED
        elif state.radio_mode:
            status_label = "Now Playing  •  Radio"
            color = _COLOR_PLAYING
        else:
            status_label = "Now Playing"
            color = _COLOR_PLAYING

        artist_line = t.artist if t and t.artist else "Unknown Artist"
        meta_parts = [f"`{t.duration_str}`", t.source, f"Vol {int(state.volume * 100)}%"]
        if state.loop_mode != "off":
            meta_parts.append(f"Loop: {state.loop_mode.title()}")

        desc_lines = [
            f"**[{t.title}]({t.webpage_url})**",
            artist_line,
            "",
            "  •  ".join(meta_parts),
        ]
        if state.queue:
            nxt = state.queue[0]
            desc_lines.append(f"Up Next: *{nxt.display_title}* (`{nxt.duration_str}`)")
        elif state.radio_mode:
            desc_lines.append("Up Next: *Auto-Radio (similar tracks)*")

        embed = discord.Embed(description="\n".join(desc_lines), color=color)
        embed.set_author(name=status_label)
        if t.thumbnail:
            embed.set_thumbnail(url=t.thumbnail)

        footer_parts = []
        if t.requester:
            footer_parts.append(f"Requested by {t.requester}")
        footer_parts.append(f"{self.command_prefix}play • /radio • \"Elysia putar <lagu>\"")
        embed.set_footer(text="  •  ".join(footer_parts))
        return embed

    def build_stopped_embed(self, last_track=None, saved_queue_count=0):
        """Build a clean Stopped Playback embed with Resume / Radio guidance."""
        lines = []
        if last_track is not None:
            lines.append(f"Last track: **[{last_track.title}]({last_track.webpage_url})**")
            if last_track.artist:
                lines.append(last_track.artist)
            lines.append("")
            if saved_queue_count > 0:
                lines.append(
                    f"Saved **{saved_queue_count}** queued track(s) — click **Resume** to continue."
                )
            else:
                lines.append("Click **Resume** to play again or **Start Radio** for similar songs.")
        else:
            lines.append("Playback stopped.")

        embed = discord.Embed(description="\n".join(lines), color=_COLOR_MUTED)
        embed.set_author(name="Stopped Playback")
        if last_track and last_track.thumbnail:
            embed.set_thumbnail(url=last_track.thumbnail)
        embed.set_footer(
            text=f"Tips: {self.command_prefix}play <song> • /radio • \"Elysia putar <lagu>\""
        )
        return embed

    def build_paused_embed(self, track):
        """Build a clean Paused Playback embed."""
        lines = [
            f"**[{track.title}]({track.webpage_url})**",
            track.artist or "Unknown Artist",
            "",
            "Click **Resume** below or use `/resume` to continue.",
        ]
        embed = discord.Embed(description="\n".join(lines), color=_COLOR_MUTED)
        embed.set_author(name="Paused")
        if track.thumbnail:
            embed.set_thumbnail(url=track.thumbnail)
        return embed

    async def stop_playback(self, guild, reply_target=None, reply_message=None):
        """Stop current playback, snapshot state for Resume, and show StoppedPlaybackView."""
        state = self.music.get_state(guild.id)
        vc = guild.voice_client
        was_active = bool(
            (vc and (vc.is_playing() or vc.is_paused()))
            or state.is_music_active
            or state.radio_mode
            or state.current is not None
        )
        self._cancel_prefetch(guild.id)
        last_track, saved_count = self.music.snapshot_stopped(guild.id)
        if vc and (vc.is_playing() or vc.is_paused()):
            stop_player_only(vc)
        _log.info("[%s] Stopped playback.", guild.name)

        await self._expire_player_view(guild.id)

        if not was_active and last_track is None:
            if reply_message is not None:
                await reply_message.reply("Nothing is playing right now.")
            elif reply_target is not None:
                await reply_target.send("Nothing is playing right now.")
            return False

        embed = self.build_stopped_embed(last_track=last_track, saved_queue_count=saved_count)
        view = StoppedPlaybackView(self, guild.id, has_track=(last_track is not None))
        if reply_message is not None:
            sent = await reply_message.reply(embed=embed, view=view)
        elif reply_target is not None:
            sent = await reply_target.send(embed=embed, view=view)
        else:
            sent = await self._send_channel_message(guild, embed=embed, view=view)
        if sent is not None:
            view.message = sent
            await self._register_player_view(guild.id, view, expire_previous=False)
        return True

    async def resume_stopped_playback(self, guild, message_adapter, start_radio=False):
        """Restore the last stopped track/queue and start playback (optionally in Radio mode)."""
        track, queued = self.music.consume_stopped_snapshot(guild.id)
        if track is None:
            return False
        await self._expire_player_view(guild.id)
        if start_radio:
            self.music.set_radio(guild.id, True)
        tracks_to_play = [track] if start_radio else [track] + queued
        await self._enqueue_and_play(
            message_adapter, tracks_to_play, reply_target=message_adapter.channel
        )
        return True

    async def _send_channel_message(self, guild, content=None, embed=None, view=None):
        state = self.music.get_state(guild.id)
        if not state.text_channel_id:
            return None
        channel = guild.get_channel(state.text_channel_id)
        if channel is None:
            try:
                channel = await self.fetch_channel(state.text_channel_id)
            except discord.HTTPException:
                return None
        kwargs = {}
        if content is not None:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if view is not None:
            kwargs["view"] = view
        try:
            return await channel.send(**kwargs)
        except discord.HTTPException:
            return None

    async def _on_track_end(self, guild, error):
        if error:
            _log.warning("Music playback error in guild %s: %s", guild.id, error)

        state = self.music.get_state(guild.id)
        if not state.is_music_active:
            return

        skip_track_loop = getattr(state, "_skip_requested", False)
        if skip_track_loop:
            state._skip_requested = False

        await self._play_next(guild, skip_track_loop=skip_track_loop)

    async def _play_next(self, guild, skip_track_loop=False):
        lock = self._get_guild_lock(guild.id)
        async with lock:
            vc = guild.voice_client
            if vc is None or not vc.is_connected():
                self.music.clear(guild.id, reset_current=True)
                await self._expire_player_view(guild.id)
                return

            if not self.ffmpeg_exec:
                state = self.music.get_state(guild.id)
                state.current = None
                state.is_music_active = False
                await self._expire_player_view(guild.id)
                await self._send_channel_message(
                    guild, content="Cannot play music because FFmpeg is not found."
                )
                return

            await self.live_voice.pause_always_output(guild.id)

            loop = asyncio.get_running_loop()
            while True:
                state = self.music.get_state(guild.id)
                seed_track = state.radio_anchor or state.current or state.last_track
                track = self.music.pop_next(guild.id, skip_track_loop=skip_track_loop)
                skip_track_loop = False
                if track is None:
                    if state.radio_mode and state.loop_mode == "off" and seed_track is not None:
                        if not self._has_human_listeners(guild):
                            self.music.set_radio(guild.id, False)
                            await self._expire_player_view(guild.id)
                            _log.info("[%s] Voice channel empty — stopped Radio.", guild.name)
                            await self._send_channel_message(
                                guild, content="Voice channel is empty — stopped Radio."
                            )
                            return
                        radio_tracks, used_seed = await self._fetch_radio_batch(loop, guild, state)
                        if radio_tracks:
                            self.music.add_tracks(guild.id, radio_tracks)
                            _log.info(
                                "[%s] Radio queued %d track(s) (seed: '%s')",
                                guild.name,
                                len(radio_tracks),
                                used_seed.title if used_seed else "?",
                            )
                            continue
                        self.music.set_radio(guild.id, False)
                        await self._expire_player_view(guild.id)
                        await self._send_channel_message(
                            guild, content="Radio ended — could not load more similar tracks."
                        )
                        return
                    await self._expire_player_view(guild.id)
                    return

                t0 = time.perf_counter()
                prefetch_key = self._track_prefetch_key(track)
                cached = self.music.pop_prefetch(guild.id, prefetch_key, time.time())
                if cached is not None:
                    stream_url, updated_track = cached
                    resolve_note = "prefetched"
                else:
                    try:
                        stream_url, updated_track = await loop.run_in_executor(
                            None, self.searcher.resolve_stream, track
                        )
                        resolve_note = f"resolved in {fmt_ms(time.perf_counter() - t0)}"
                    except Exception as exc:
                        _log.warning("[%s] Failed to resolve '%s': %s", guild.name, track.title, exc)
                        await self._send_channel_message(
                            guild, content=f"Skipped **{track.title}** (could not load audio stream)."
                        )
                        continue

                state = self.music.get_state(guild.id)
                state.current = updated_track
                state.is_music_active = True
                self.music.record_played(guild.id, updated_track)

                source = await self._build_and_prewarm_source(
                    loop, stream_url, updated_track, state
                )

                def after_track(err):
                    asyncio.run_coroutine_threadsafe(self._on_track_end(guild, err), loop)

                vc.play(source, after=after_track)
                _log.ok(
                    "[%s] Playing: '%s' — %s [%s] | %s | Req: %s (%s)",
                    guild.name,
                    updated_track.title,
                    updated_track.artist or "Unknown",
                    updated_track.duration_str,
                    updated_track.source,
                    updated_track.requester or "-",
                    resolve_note,
                )

                await self._expire_player_view(guild.id)
                embed = self.build_now_playing_embed(guild, updated_track)
                view = NowPlayingView(self, guild.id)
                sent = await self._send_channel_message(guild, embed=embed, view=view)
                if sent is not None:
                    view.message = sent
                    await self._register_player_view(guild.id, view, expire_previous=False)

                self._schedule_prefetch(guild)
                return

    async def _enqueue_and_play(self, message, tracks, reply_target=None):
        if not message.guild:
            await message.reply("Music commands are only available in servers.")
            return

        if not tracks:
            await message.reply("No matching tracks found.")
            return

        vc = message.guild.voice_client
        if vc is None or not vc.is_connected():
            vc = await self.join_voice(message, reply_on_success=False, auto_live=False)
            if vc is None:
                return

        state = self.music.get_state(message.guild.id)
        state.text_channel_id = message.channel.id
        if tracks[0].requester != "Radio":
            self.music.set_radio_anchor(message.guild.id, tracks[0])
        self.music.add_tracks(message.guild.id, tracks)

        dest = reply_target or message.channel
        if state.is_music_active and (vc.is_playing() or vc.is_paused()):
            self._schedule_prefetch(message.guild)
            if len(tracks) == 1:
                await dest.send(
                    f"Queued: **{tracks[0].display_title}** ({tracks[0].duration_str})"
                )
            else:
                await dest.send(f"Queued **{len(tracks)}** tracks.")
            return

        await self.live_voice.pause_always_output(message.guild.id)
        if vc.is_playing():
            stop_player_only(vc)
            await asyncio.sleep(0.15)

        if len(tracks) > 1:
            await dest.send(f"Loaded **{len(tracks)}** tracks into the queue.")
        await self._play_next(message.guild)

    async def _handle_music_command(self, message, cmd, args):
        guild = message.guild
        if not guild:
            await message.reply("Music commands are only available in servers.")
            return

        if cmd in ("play", "p"):
            if not args:
                await message.reply(f"Usage: `{self.command_prefix}play <song name or URL>`")
                return
            async with message.channel.typing():
                loop = asyncio.get_running_loop()
                tracks = await loop.run_in_executor(
                    None, self.searcher.search, args, 15, message.author.display_name
                )
            if not tracks:
                await message.reply(f"No tracks found for: **{args}**")
                return
            self._last_play_query[guild.id] = args
            self._last_play_candidates[guild.id] = tracks[:15]
            is_playlist = self.searcher.is_url(args) and len(tracks) > 1
            if is_playlist:
                first = tracks[0]
                embed = discord.Embed(
                    title="Confirm Playlist",
                    description=(
                        f"First track: [{first.display_title}]({first.webpage_url})\n"
                        f"Total tracks: **{len(tracks)}**"
                    ),
                    color=discord.Color.gold(),
                )
                if first.thumbnail:
                    embed.set_thumbnail(url=first.thumbnail)
            else:
                top = tracks[0]
                embed = discord.Embed(
                    title="Confirm Track",
                    description=f"[{top.display_title}]({top.webpage_url})",
                    color=discord.Color.gold(),
                )
                embed.add_field(name="Artist", value=top.artist or "Unknown Artist", inline=True)
                embed.add_field(name="Duration", value=top.duration_str, inline=True)
                embed.add_field(name="Source", value=top.source, inline=True)
                if top.thumbnail:
                    embed.set_thumbnail(url=top.thumbnail)
            view = PlayConfirmView(
                self, message, tracks, is_playlist, message.author.id
            )
            sent = await message.reply(
                content="Is this the right track?", embed=embed, view=view
            )
            view.message = sent
            return

        if cmd == "search":
            if not args:
                await message.reply(f"Usage: `{self.command_prefix}search <song name>`")
                return
            async with message.channel.typing():
                loop = asyncio.get_running_loop()
                tracks = await loop.run_in_executor(
                    None, self.searcher.search, args, 5, message.author.display_name
                )
            if not tracks:
                await message.reply(f"No results found for: **{args}**")
                return

            lines = [
                f"**{idx + 1}.** [{t.display_title}]({t.webpage_url}) `{t.duration_str}` ({t.source})"
                for idx, t in enumerate(tracks)
            ]
            embed = discord.Embed(
                title=f"Search results for: {args}",
                description="\n".join(lines),
                color=discord.Color.green(),
            )
            view = SearchSelectView(self, message, tracks, message.author.id)
            sent = await message.reply(embed=embed, view=view)
            view.message = sent
            return

        vc = guild.voice_client
        state = self.music.get_state(guild.id)

        if cmd in ("skip", "s"):
            if not vc or not (vc.is_playing() or vc.is_paused()) or not state.is_music_active:
                await message.reply("Nothing is playing right now.")
                return
            state._skip_requested = True
            stop_player_only(vc)
            await message.reply("Skipped current track.")
            return

        if cmd == "pause":
            if vc and vc.is_playing() and state.is_music_active:
                vc.pause()
                await self._expire_player_view(guild.id)
                if state.current:
                    embed = self.build_paused_embed(state.current)
                    view = PausedPlaybackView(self, guild.id)
                    sent = await message.reply(embed=embed, view=view)
                    view.message = sent
                    await self._register_player_view(guild.id, view, expire_previous=False)
                else:
                    await message.reply("Paused playback.")
            else:
                await message.reply("Nothing is playing to pause.")
            return

        if cmd == "resume":
            if vc and vc.is_paused():
                vc.resume()
                await self._expire_player_view(guild.id)
                if state.current:
                    embed = self.build_now_playing_embed(guild, state.current)
                    view = NowPlayingView(self, guild.id)
                    sent = await message.reply(embed=embed, view=view)
                    view.message = sent
                    await self._register_player_view(guild.id, view, expire_previous=False)
                else:
                    await message.reply("Resumed playback.")
            elif state.last_stopped_track is not None:
                await self.resume_stopped_playback(guild, message, start_radio=False)
            else:
                await message.reply("Playback is not paused.")
            return

        if cmd in ("queue", "q"):
            if not state.current and not state.queue:
                await message.reply("The music queue is empty.")
                return
            lines = []
            if state.current:
                lines.append(
                    f"**Now Playing:** [{state.current.display_title}]({state.current.webpage_url}) "
                    f"`{state.current.duration_str}`"
                )
            if state.queue:
                lines.append("\n**Up Next:**")
                for idx, track in enumerate(list(state.queue)[:10]):
                    lines.append(f"`{idx + 1}.` {track.display_title} `{track.duration_str}`")
                remaining = len(state.queue) - 10
                if remaining > 0:
                    lines.append(f"...and {remaining} more track(s).")
            elif state.radio_mode:
                lines.append("\n**Up Next:** *Auto-Radio will queue similar tracks automatically.*")

            embed = discord.Embed(
                description="\n".join(lines),
                color=_COLOR_MUTED,
            )
            embed.set_author(name="Music Queue")
            radio_lbl = "ON" if state.radio_mode else "OFF"
            embed.set_footer(
                text=f"Loop: {state.loop_mode}  •  Radio: {radio_lbl}  •  Vol {int(state.volume * 100)}%"
            )
            await message.reply(embed=embed)
            return

        if cmd in ("np", "nowplaying"):
            if not state.current:
                await message.reply("Nothing is playing right now.")
                return
            await self._expire_player_view(guild.id)
            embed = self.build_now_playing_embed(guild, state.current)
            view = NowPlayingView(self, guild.id)
            sent = await message.reply(embed=embed, view=view)
            view.message = sent
            await self._register_player_view(guild.id, view, expire_previous=False)
            return

        if cmd == "radio":
            arg_lower = (args or "").strip().lower()
            if arg_lower in ("off", "stop", "disable", "mati", "matikan"):
                self.music.set_radio(guild.id, False)
                await message.reply("Radio mode turned **OFF**.")
                return
            if arg_lower in ("", "on", "start", "enable", "nyala", "nyalakan"):
                target_state = (not state.radio_mode) if arg_lower == "" else True
                self.music.set_radio(guild.id, target_state)
                if target_state:
                    seed = state.current or state.last_track or state.last_stopped_track
                    if state.is_music_active and vc and (vc.is_playing() or vc.is_paused()):
                        await message.reply(
                            "Radio mode turned **ON** — similar tracks will play automatically after the queue."
                        )
                    elif seed is not None:
                        await message.reply(f"Starting Radio from **{seed.display_title}**...")
                        await self._enqueue_and_play(message, [seed], reply_target=message.channel)
                    else:
                        await message.reply(
                            f"Radio mode turned **ON**. Play a song first (`{self.command_prefix}play <song>` or `/radio <song>`)."
                        )
                else:
                    await message.reply("Radio mode turned **OFF**.")
                return

            # User passed a song query directly: /radio <song> or !radio <song>
            async with message.channel.typing():
                loop = asyncio.get_running_loop()
                tracks = await loop.run_in_executor(
                    None, self.searcher.search, args, 1, message.author.display_name
                )
            if not tracks:
                await message.reply(f"No tracks found for: **{args}**")
                return
            self.music.set_radio(guild.id, True)
            await self._enqueue_and_play(message, [tracks[0]], reply_target=message.channel)
            return

        if cmd in ("volume", "vol"):
            if not args:
                await message.reply(f"Current volume: **{int(state.volume * 100)}%**")
                return
            try:
                percent = int(args.replace("%", "").strip())
            except ValueError:
                await message.reply("Volume must be a number between 0 and 100.")
                return
            percent = max(0, min(100, percent))
            new_vol = self.music.set_volume(guild.id, percent / 100.0)
            if vc and isinstance(vc.source, discord.PCMVolumeTransformer):
                vc.source.volume = new_vol
            await message.reply(f"Volume set to **{percent}%**.")
            return

        if cmd == "loop":
            mode = (args or "").strip().lower()
            if not mode:
                next_modes = {"off": "track", "track": "queue", "queue": "off"}
                mode = next_modes.get(state.loop_mode, "off")
            try:
                updated = self.music.set_loop(guild.id, mode)
                await message.reply(f"Loop mode set to **{updated}**.")
            except ValueError as exc:
                await message.reply(str(exc))
            return

        if cmd == "shuffle":
            count = self.music.shuffle(guild.id)
            if count == 0:
                await message.reply("The queue is empty.")
            else:
                await message.reply(f"Shuffled **{count}** queued track(s).")
            return

        if cmd == "clear":
            self.music.clear(guild.id, reset_current=False)
            await message.reply("Cleared the upcoming queue.")
            return

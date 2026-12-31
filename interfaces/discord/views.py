import discord
from core.voice import stop_player_only


class PlayConfirmView(discord.ui.View):
    """Yes/No confirmation prompt before queuing or playing a !play / /play match."""

    def __init__(self, bot, message, tracks, is_playlist, requester_id, timeout=45):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.source_message = message
        self.tracks = list(tracks)
        self.is_playlist = bool(is_playlist)
        self.requester_id = requester_id
        self.decision_made = False

    async def _check_requester(self, interaction):
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Only the person who requested this track can confirm.", ephemeral=True
            )
            return False
        return True

    def _disable_all(self):
        for item in self.children:
            item.disabled = True

    @discord.ui.button(label="Yes", style=discord.ButtonStyle.success)
    async def yes_button(self, button, interaction):
        del button
        if not await self._check_requester(interaction):
            return
        self.decision_made = True
        self._disable_all()
        target_tracks = self.tracks if self.is_playlist else [self.tracks[0]]
        if self.is_playlist:
            summary = f"Confirmed playlist (**{len(target_tracks)}** tracks)."
        else:
            t = target_tracks[0]
            summary = f"Confirmed: **{t.display_title}** ({t.duration_str})"
        await interaction.response.edit_message(content=summary, embed=None, view=self)
        if self.source_message.guild:
            self.bot._last_play_candidates[self.source_message.guild.id] = self.tracks[:15]
        await self.bot._enqueue_and_play(
            self.source_message, target_tracks, reply_target=interaction.channel
        )

    @discord.ui.button(label="No", style=discord.ButtonStyle.danger)
    async def no_button(self, button, interaction):
        del button
        if not await self._check_requester(interaction):
            return
        self.decision_made = True
        self._disable_all()
        await interaction.response.edit_message(
            content="Cancelled. Try `/search <song name>` to pick from a list.",
            embed=None,
            view=self,
        )

    async def on_timeout(self):
        if not self.decision_made and getattr(self, "message", None):
            self._disable_all()
            try:
                await self.message.edit(content="Song confirmation timed out.", view=self)
            except discord.HTTPException:
                pass


class SearchSelectView(discord.ui.View):
    """Interactive dropdown picker for music search results (up to 15 items)."""

    def __init__(
        self,
        bot,
        message,
        tracks,
        requester_id,
        timeout=45,
        guild_id=None,
        clear_voice_choices=False,
    ):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.source_message = message
        self.tracks = tracks[:15]
        self.requester_id = requester_id
        self.guild_id = guild_id
        self.clear_voice_choices = clear_voice_choices
        self.selection_made = False

        options = []
        for idx, track in enumerate(self.tracks):
            label = f"{idx + 1}. {track.title}"[:100]
            desc = f"{track.artist} • {track.duration_str} • {track.source}"[:100]
            options.append(discord.SelectOption(label=label, description=desc, value=str(idx)))

        select = discord.ui.Select(
            placeholder="Pick a track to play...",
            min_values=1,
            max_values=1,
            options=options,
        )
        select.callback = self._on_select
        self.add_item(select)

    async def _check_requester(self, interaction):
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Only the person who ran the search can pick a track.", ephemeral=True
            )
            return False
        return True

    async def _on_select(self, interaction):
        if not await self._check_requester(interaction):
            return

        selected_idx = int(interaction.data["values"][0])
        chosen = self.tracks[selected_idx]
        self.selection_made = True
        self._disable_all()
        if self.clear_voice_choices and self.guild_id is not None:
            self.bot._voice_song_choices.pop(self.guild_id, None)
            self.bot._voice_song_messages.pop(self.guild_id, None)
            self.bot.live_voice.clear_song_pick_window(self.guild_id)
            state = self.bot.music.get_state(self.guild_id)
            state.is_music_active = False
            vc = interaction.guild.voice_client if interaction.guild else None
            if vc and (vc.is_playing() or vc.is_paused()):
                stop_player_only(vc)
        await interaction.response.edit_message(
            content=f"Selected: **{chosen.display_title}** ({chosen.duration_str})",
            embed=None,
            view=self,
        )
        await self.bot._enqueue_and_play(
            self.source_message, [chosen], reply_target=interaction.channel
        )

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(self, button, interaction):
        del button
        if not await self._check_requester(interaction):
            return
        self.selection_made = True
        self._disable_all()
        if self.clear_voice_choices and self.guild_id is not None:
            self.bot._voice_song_choices.pop(self.guild_id, None)
            self.bot._voice_song_messages.pop(self.guild_id, None)
            self.bot.live_voice.clear_song_pick_window(self.guild_id)
        await interaction.response.edit_message(content="Search cancelled.", embed=None, view=self)

    def _disable_all(self):
        for item in self.children:
            item.disabled = True

    async def on_timeout(self):
        if not self.selection_made and getattr(self, "message", None):
            self._disable_all()
            try:
                await self.message.edit(content="Search menu timed out.", view=self)
            except discord.HTTPException:
                pass


class SlashMessageAdapter:
    """Adapts a discord.ApplicationContext so existing message helpers can be reused."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.guild = ctx.guild
        self.channel = ctx.channel
        self.author = ctx.author
        self.id = getattr(ctx.interaction, "id", 0)
        self.replied = False

    async def reply(
        self,
        content=None,
        *,
        embed=None,
        view=None,
        mention_author=False,
        allowed_mentions=None,
    ):
        del mention_author
        kwargs = {}
        if content is not None:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if view is not None:
            kwargs["view"] = view
        if allowed_mentions is not None:
            kwargs["allowed_mentions"] = allowed_mentions

        self.replied = True
        if self.ctx.interaction.response.is_done():
            return await self.ctx.followup.send(**kwargs)
        return await self.ctx.respond(**kwargs)


class _InteractionMessageAdapter:
    """Minimal message adapter for button interactions that trigger playback."""

    def __init__(self, interaction):
        self.guild = interaction.guild
        self.channel = interaction.channel
        self.author = interaction.user
        self.id = interaction.id

    async def reply(self, content=None, *, embed=None, view=None, **kwargs):
        del kwargs
        send_kwargs = {}
        if content is not None:
            send_kwargs["content"] = content
        if embed is not None:
            send_kwargs["embed"] = embed
        if view is not None:
            send_kwargs["view"] = view
        return await self.channel.send(**send_kwargs)


async def _ensure_vc_access(interaction, require_bot_connected=True):
    """Verify the clicking user is in a voice channel (and same VC as bot if connected)."""
    guild = interaction.guild
    if not guild:
        await interaction.response.send_message(
            "Player controls are only available in servers.", ephemeral=True
        )
        return False

    user_vc = getattr(getattr(interaction.user, "voice", None), "channel", None)
    bot_vc = guild.voice_client
    if require_bot_connected and (bot_vc is None or not bot_vc.is_connected()):
        await interaction.response.send_message(
            "I'm not connected to a voice channel right now.", ephemeral=True
        )
        return False

    if bot_vc and bot_vc.is_connected():
        if user_vc is None or user_vc.id != bot_vc.channel.id:
            await interaction.response.send_message(
                f"Join **{bot_vc.channel.name}** first to control playback.", ephemeral=True
            )
            return False
    elif user_vc is None:
        await interaction.response.send_message(
            "Join a voice channel first to resume playback.", ephemeral=True
        )
        return False
    return True


class _ExpirablePlayerView(discord.ui.View):
    """Base view for music player cards that auto-expire when a newer player embed appears."""

    def __init__(self, bot, guild_id, timeout=1800):
        super().__init__(timeout=timeout)
        self.bot = bot
        self.guild_id = int(guild_id)
        self.message = None
        self.expired = False

    def _disable_all(self):
        for item in self.children:
            item.disabled = True

    async def expire(self):
        if self.expired:
            return
        self.expired = True
        self._disable_all()
        self.stop()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass

    async def on_timeout(self):
        await self.expire()


class NowPlayingView(_ExpirablePlayerView):
    """Apple Music / Mochy style interactive controls under Now Playing embeds."""

    def __init__(self, bot, guild_id, timeout=1800):
        super().__init__(bot, guild_id, timeout=timeout)
        self._shuffle_btn = None
        self._queue_btn = None
        self._sync_playlist_row()
        self.sync_buttons()

    def _sync_playlist_row(self):
        """Show Shuffle & Queue buttons on row 1 only when >= 2 tracks are queued."""
        state = self.bot.music.get_state(self.guild_id)
        show_row = len(state.queue) >= 2
        if show_row and self._shuffle_btn is None:
            self._shuffle_btn = discord.ui.Button(
                label=f"Shuffle ({len(state.queue)})",
                emoji="🔀",
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            self._shuffle_btn.callback = self._on_shuffle
            self._queue_btn = discord.ui.Button(
                label="Queue",
                emoji="📋",
                style=discord.ButtonStyle.secondary,
                row=1,
            )
            self._queue_btn.callback = self._on_queue
            self.add_item(self._shuffle_btn)
            self.add_item(self._queue_btn)
        elif show_row and self._shuffle_btn is not None:
            self._shuffle_btn.label = f"Shuffle ({len(state.queue)})"
        elif not show_row and self._shuffle_btn is not None:
            self.remove_item(self._shuffle_btn)
            self.remove_item(self._queue_btn)
            self._shuffle_btn = None
            self._queue_btn = None

    def sync_buttons(self):
        guild = self.bot.get_guild(self.guild_id)
        vc = guild.voice_client if guild else None
        state = self.bot.music.get_state(self.guild_id)
        is_paused = bool(vc and vc.is_paused())

        if is_paused:
            self.pause_resume_button.label = "Resume"
            self.pause_resume_button.emoji = "▶"
            self.pause_resume_button.style = discord.ButtonStyle.success
        else:
            self.pause_resume_button.label = "Pause"
            self.pause_resume_button.emoji = "⏸"
            self.pause_resume_button.style = discord.ButtonStyle.secondary

        if state.loop_mode == "track":
            self.loop_button.label = "Loop: Track"
            self.loop_button.emoji = "🔂"
            self.loop_button.style = discord.ButtonStyle.primary
        elif state.loop_mode == "queue":
            self.loop_button.label = "Loop: Queue"
            self.loop_button.emoji = "🔁"
            self.loop_button.style = discord.ButtonStyle.primary
        else:
            self.loop_button.label = "Loop"
            self.loop_button.emoji = "🔁"
            self.loop_button.style = discord.ButtonStyle.secondary

        if state.radio_mode:
            self.radio_button.label = "Radio: ON"
            self.radio_button.style = discord.ButtonStyle.success
        else:
            self.radio_button.label = "Radio"
            self.radio_button.style = discord.ButtonStyle.secondary

        self._sync_playlist_row()

    @discord.ui.button(label="Pause", emoji="⏸", style=discord.ButtonStyle.secondary, row=0)
    async def pause_resume_button(self, button, interaction):
        del button
        if not await _ensure_vc_access(interaction, require_bot_connected=True):
            return
        guild = interaction.guild
        vc = guild.voice_client
        state = self.bot.music.get_state(guild.id)
        if not state.is_music_active:
            await self.expire()
            try:
                await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
            except discord.HTTPException:
                pass
            return

        if vc.is_paused():
            vc.resume()
            self.bot.log_music_event(guild, f"Resumed by {interaction.user.display_name}")
        elif vc.is_playing():
            vc.pause()
            self.bot.log_music_event(guild, f"Paused by {interaction.user.display_name}")
        else:
            try:
                await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
            except discord.HTTPException:
                pass
            return

        self.sync_buttons()
        embed = self.bot.build_now_playing_embed(guild)
        try:
            await interaction.response.edit_message(embed=embed, view=self)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Skip", emoji="⏭", style=discord.ButtonStyle.secondary, row=0)
    async def skip_button(self, button, interaction):
        del button
        if not await _ensure_vc_access(interaction, require_bot_connected=True):
            return
        guild = interaction.guild
        vc = guild.voice_client
        state = self.bot.music.get_state(guild.id)
        if not (vc.is_playing() or vc.is_paused()) or not state.is_music_active:
            await self.expire()
            try:
                await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
            except discord.HTTPException:
                pass
            return

        state._skip_requested = True
        self.bot.log_music_event(guild, f"Skipped by {interaction.user.display_name}")
        self.expired = True
        self._disable_all()
        self.stop()
        try:
            await interaction.response.edit_message(view=self)
        except discord.HTTPException:
            pass
        stop_player_only(vc)

    @discord.ui.button(label="Loop", emoji="🔁", style=discord.ButtonStyle.secondary, row=0)
    async def loop_button(self, button, interaction):
        del button
        if not await _ensure_vc_access(interaction, require_bot_connected=True):
            return
        guild = interaction.guild
        state = self.bot.music.get_state(guild.id)
        next_modes = {"off": "track", "track": "queue", "queue": "off"}
        new_mode = self.bot.music.set_loop(guild.id, next_modes.get(state.loop_mode, "off"))
        self.bot.log_music_event(guild, f"Loop set to {new_mode} by {interaction.user.display_name}")
        self.sync_buttons()
        embed = self.bot.build_now_playing_embed(guild)
        try:
            await interaction.response.edit_message(embed=embed, view=self)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Radio", emoji="📻", style=discord.ButtonStyle.secondary, row=0)
    async def radio_button(self, button, interaction):
        del button
        if not await _ensure_vc_access(interaction, require_bot_connected=True):
            return
        guild = interaction.guild
        state = self.bot.music.get_state(guild.id)
        enabled = self.bot.music.set_radio(guild.id, not state.radio_mode)
        self.bot.log_music_event(
            guild, f"Radio {'ON' if enabled else 'OFF'} by {interaction.user.display_name}"
        )
        if enabled:
            self.bot._schedule_radio_topup(guild, seed_track=state.current or state.last_track)
        self.sync_buttons()
        embed = self.bot.build_now_playing_embed(guild)
        try:
            await interaction.response.edit_message(embed=embed, view=self)
        except discord.HTTPException:
            pass

    @discord.ui.button(label="Stop", emoji="⏹", style=discord.ButtonStyle.danger, row=0)
    async def stop_button(self, button, interaction):
        del button
        if not await _ensure_vc_access(interaction, require_bot_connected=True):
            return
        try:
            await interaction.response.defer()
        except discord.HTTPException:
            pass
        await self.bot.stop_playback(interaction.guild, reply_target=interaction.channel)

    async def _on_shuffle(self, interaction):
        if not await _ensure_vc_access(interaction, require_bot_connected=True):
            return
        guild = interaction.guild
        count = self.bot.music.shuffle(guild.id)
        self.bot.log_music_event(
            guild, f"Shuffled {count} queued track(s) by {interaction.user.display_name}"
        )
        self.sync_buttons()
        embed = self.bot.build_now_playing_embed(guild)
        try:
            await interaction.response.edit_message(embed=embed, view=self)
        except discord.HTTPException:
            pass

    async def _on_queue(self, interaction):
        guild = interaction.guild
        if not guild:
            return
        state = self.bot.music.get_state(guild.id)
        if not state.queue:
            try:
                await interaction.response.send_message("The upcoming queue is empty.", ephemeral=True)
            except discord.HTTPException:
                pass
            return
        lines = []
        for idx, track in enumerate(list(state.queue)[:10]):
            lines.append(f"`{idx + 1}.` {track.display_title} `{track.duration_str}`")
        remaining = len(state.queue) - 10
        if remaining > 0:
            lines.append(f"...and **{remaining}** more track(s).")
        embed = discord.Embed(description="\n".join(lines), color=discord.Color(0x2B2D31))
        embed.set_author(name=f"Up Next ({len(state.queue)} tracks)")
        try:
            await interaction.response.send_message(embed=embed, ephemeral=True)
        except discord.HTTPException:
            pass


class StoppedPlaybackView(_ExpirablePlayerView):
    """Controls shown after playback is stopped, allowing quick Resume or Radio."""

    def __init__(self, bot, guild_id, has_track=True, timeout=1800):
        super().__init__(bot, guild_id, timeout=timeout)
        if not has_track:
            self._disable_all()

    @discord.ui.button(label="Resume", emoji="▶", style=discord.ButtonStyle.success, row=0)
    async def resume_button(self, button, interaction):
        del button
        if not await _ensure_vc_access(interaction, require_bot_connected=False):
            return
        await interaction.response.defer()
        adapter = _InteractionMessageAdapter(interaction)
        ok = await self.bot.resume_stopped_playback(
            interaction.guild, adapter, start_radio=False
        )
        if not ok:
            await interaction.followup.send("No previous track available to resume.", ephemeral=True)

    @discord.ui.button(label="Start Radio", emoji="📻", style=discord.ButtonStyle.primary, row=0)
    async def radio_button(self, button, interaction):
        del button
        if not await _ensure_vc_access(interaction, require_bot_connected=False):
            return
        await interaction.response.defer()
        adapter = _InteractionMessageAdapter(interaction)
        ok = await self.bot.resume_stopped_playback(
            interaction.guild, adapter, start_radio=True
        )
        if not ok:
            await interaction.followup.send("No previous track available for Radio.", ephemeral=True)


class PausedPlaybackView(_ExpirablePlayerView):
    """Controls shown after !pause / /pause so users can resume with one click."""

    def __init__(self, bot, guild_id, timeout=1800):
        super().__init__(bot, guild_id, timeout=timeout)

    @discord.ui.button(label="Resume", emoji="▶", style=discord.ButtonStyle.success, row=0)
    async def resume_button(self, button, interaction):
        del button
        if not await _ensure_vc_access(interaction, require_bot_connected=True):
            return
        guild = interaction.guild
        vc = guild.voice_client
        if vc and vc.is_paused():
            vc.resume()
            await self.expire()
            embed = self.bot.build_now_playing_embed(guild)
            view = NowPlayingView(self.bot, guild.id)
            sent = await interaction.channel.send(embed=embed, view=view)
            view.message = sent
            await self.bot._register_player_view(guild.id, view, expire_previous=False)
            await interaction.response.defer()
        else:
            await self.expire()
            await interaction.response.send_message("Playback is not paused.", ephemeral=True)

    @discord.ui.button(label="Skip", emoji="⏭", style=discord.ButtonStyle.secondary, row=0)
    async def skip_button(self, button, interaction):
        del button
        if not await _ensure_vc_access(interaction, require_bot_connected=True):
            return
        guild = interaction.guild
        vc = guild.voice_client
        state = self.bot.music.get_state(guild.id)
        if vc and (vc.is_playing() or vc.is_paused()) and state.is_music_active:
            state._skip_requested = True
            await self.expire()
            await interaction.response.defer()
            stop_player_only(vc)
        else:
            await self.expire()
            await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)

    @discord.ui.button(label="Stop", emoji="⏹", style=discord.ButtonStyle.danger, row=0)
    async def stop_button(self, button, interaction):
        del button
        if not await _ensure_vc_access(interaction, require_bot_connected=True):
            return
        await interaction.response.defer()
        await self.bot.stop_playback(interaction.guild, reply_target=interaction.channel)

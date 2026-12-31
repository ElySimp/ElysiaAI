import asyncio
import contextlib
import time
import discord
from core.logger import fmt_ms, get_logger
from core.tools import find_matching_member
from core.voice import stop_player_only
from interfaces.discord.views import SearchSelectView

_music_log = get_logger("MUSIC")


class DiscordVoiceToolsMixin:
    """Assistant and voice-trigger tool execution bridge for DiscordBot."""

    def _schedule_reminder(self, channel, mention_target, delay_minutes, note):
        delay_sec = max(1.0, min(float(delay_minutes), 1440.0) * 60.0)
        allowed = discord.AllowedMentions(everyone=False, roles=False, users=True)

        async def fire():
            try:
                await asyncio.sleep(delay_sec)
                await channel.send(
                    f"{mention_target} Reminder: {note}", allowed_mentions=allowed
                )
            except asyncio.CancelledError:
                return
            except discord.HTTPException:
                pass

        task = self.loop.create_task(fire())
        self._reminder_tasks.add(task)
        task.add_done_callback(self._reminder_tasks.discard)

    async def _run_tool_async(self, message, name, args):
        guild = message.guild
        allowed = discord.AllowedMentions(everyone=False, roles=False, users=True)

        if name == "remember_fact":
            fact = (args.get("fact") or "").strip()
            is_global = bool(args.get("is_global", False))
            saved = self.brain.remember_fact(
                str(message.author.id), fact, is_global=is_global
            )
            return f"Saved fact: {saved}" if saved else "Fact was too short to save."

        if name == "tag_user":
            if not guild:
                return "Cannot tag server members inside DMs."
            target_name = (args.get("target_name") or "").strip()
            member = find_matching_member(guild, target_name)
            if member is None:
                return f"Could not find a server member matching '{target_name}'."
            note = (args.get("message") or "").strip()
            ping_text = f"{member.mention} {note}".strip()
            await message.channel.send(ping_text, allowed_mentions=allowed)
            return f"Tagged {member.display_name}."

        if name == "play_music":
            if not guild:
                return "Music is only available in servers."
            query = (args.get("query") or "").strip()
            if not query:
                return "Missing song query."

            # Immediate feedback so the speaker knows the voice command was recognized.
            status_msg = None
            with contextlib.suppress(discord.HTTPException):
                status_msg = await message.reply(f"Searching for **{query}**...")

            search_t0 = time.perf_counter()
            tracks = await self.loop.run_in_executor(
                None, self.searcher.search, query, 5, message.author.display_name
            )
            search_elapsed = time.perf_counter() - search_t0
            if status_msg is not None:
                with contextlib.suppress(discord.HTTPException):
                    await status_msg.delete()

            if not tracks:
                _music_log.warning("No tracks found for '%s' (search=%s)", query, fmt_ms(search_elapsed))
                await message.reply(f"No tracks found for: **{query}**")
                return f"No tracks found for '{query}'."
            _music_log.info(
                "Matched '%s' -> '%s' (search=%s, candidates=%d)",
                query,
                tracks[0].display_title,
                fmt_ms(search_elapsed),
                len(tracks),
            )
            self._last_play_query[guild.id] = query
            self._last_play_candidates[guild.id] = tracks[:15]
            self.live_voice.open_music_reject_window(guild.id, message.author.id)
            if self.searcher.is_url(query) and len(tracks) > 1:
                await self._enqueue_and_play(message, tracks)
                return f"Queued {len(tracks)} tracks from URL."
            await self._enqueue_and_play(message, [tracks[0]])
            return f"Started or queued '{tracks[0].display_title}' ({tracks[0].duration_str})."

        if name == "show_alternative_songs":
            if not guild:
                return "Music is only available in servers."
            vc = guild.voice_client
            state = self.music.get_state(guild.id)
            if vc and (vc.is_playing() or vc.is_paused()):
                stop_player_only(vc)
            state.current = None
            state.is_music_active = False

            query = self._last_play_query.get(guild.id, "").strip()
            candidates = list(self._last_play_candidates.get(guild.id) or [])
            if len(candidates) < 10 and query:
                candidates = await self.loop.run_in_executor(
                    None, self.searcher.search, query, 15, message.author.display_name
                )
                self._last_play_candidates[guild.id] = candidates[:15]
            candidates = candidates[:15]
            if not candidates:
                return "No similar songs found to show."

            lines = []
            total_len = 0
            for idx, track in enumerate(candidates):
                line = (
                    f"**{idx + 1}.** [{track.display_title}]({track.webpage_url}) "
                    f"`{track.duration_str}`"
                )
                if total_len + len(line) + 1 > 3800:
                    break
                lines.append(line)
                total_len += len(line) + 1

            embed = discord.Embed(
                title=f"Similar songs for: {query or 'your request'}",
                description="\n".join(lines),
                color=discord.Color.green(),
            )
            embed.set_footer(
                text="Say the track number (e.g. 'nomor 14') or pick from the menu below."
            )
            view = SearchSelectView(
                self,
                message,
                candidates,
                message.author.id,
                timeout=90,
                guild_id=guild.id,
                clear_voice_choices=True,
            )
            dest = self._resolve_vc_chat_channel(guild, message.channel)
            notice = (
                "Stopped the wrong track — pick a song below or say its number "
                "(e.g. 'nomor 3' / 'number 3'):"
            )
            try:
                sent = await dest.send(content=notice, embed=embed, view=view)
            except discord.HTTPException:
                sent = await message.channel.send(content=notice, embed=embed, view=view)
            view.message = sent
            self._voice_song_choices[guild.id] = candidates
            self._voice_song_messages[guild.id] = sent
            self.live_voice.open_song_pick_window(guild.id, message.author.id, duration=60.0)
            return (
                f"Stopped the wrong track and posted {len(candidates)} similar songs "
                "in the voice channel text chat. Tell the user casually to check the list and say the track number."
            )

        if name == "select_search_song":
            if not guild:
                return "Music is only available in servers."
            try:
                index = int(args.get("index", 0))
            except (TypeError, ValueError):
                return "Invalid song number."
            candidates = (
                self._voice_song_choices.get(guild.id)
                or self._last_play_candidates.get(guild.id)
                or []
            )
            if not candidates:
                return "No song list is active right now."
            if index < 1 or index > len(candidates):
                return f"Invalid track number {index}. Please pick between 1 and {len(candidates)}."

            chosen = candidates[index - 1]
            self._voice_song_choices.pop(guild.id, None)
            picker_msg = self._voice_song_messages.pop(guild.id, None)
            self.live_voice.clear_song_pick_window(guild.id)
            if picker_msg is not None:
                with contextlib.suppress(discord.HTTPException):
                    await picker_msg.edit(
                        content=f"Selected #{index}: **{chosen.display_title}** ({chosen.duration_str})",
                        embed=None,
                        view=None,
                    )

            state = self.music.get_state(guild.id)
            state.is_music_active = False
            vc = guild.voice_client
            if vc and (vc.is_playing() or vc.is_paused()):
                stop_player_only(vc)
            dest = self._resolve_vc_chat_channel(guild, message.channel)
            await self._enqueue_and_play(message, [chosen], reply_target=dest)
            return f"Now playing #{index}: {chosen.display_title} ({chosen.duration_str})."

        if name == "search_music":
            if not guild:
                return "Music is only available in servers."
            query = (args.get("query") or "").strip()
            if not query:
                return "Missing search query."
            tracks = await self.loop.run_in_executor(
                None, self.searcher.search, query, 10, message.author.display_name
            )
            if not tracks:
                await message.reply(f"No results found for: **{query}**")
                return f"No results found for '{query}'."

            self._last_play_query[guild.id] = query
            self._last_play_candidates[guild.id] = tracks[:10]
            self._voice_song_choices[guild.id] = tracks[:10]
            lines = [
                f"**{idx + 1}.** [{t.display_title}]({t.webpage_url}) `{t.duration_str}` ({t.source})"
                for idx, t in enumerate(tracks[:10])
            ]
            embed = discord.Embed(
                title=f"Search results for: {query}",
                description="\n".join(lines),
                color=discord.Color.green(),
            )
            embed.set_footer(
                text="Say the track number (e.g. 'nomor 3' / 'number 3') or pick from the menu below."
            )
            view = SearchSelectView(
                self,
                message,
                tracks[:10],
                message.author.id,
                timeout=90,
                guild_id=guild.id,
                clear_voice_choices=True,
            )
            dest = self._resolve_vc_chat_channel(guild, message.channel)
            try:
                sent = await dest.send(embed=embed, view=view)
            except discord.HTTPException:
                sent = await message.channel.send(embed=embed, view=view)
            view.message = sent
            self._voice_song_messages[guild.id] = sent
            self.live_voice.open_song_pick_window(guild.id, message.author.id, duration=60.0)
            return f"Displayed interactive music search results for '{query}'."

        if name == "control_music":
            if not guild:
                return "Music is only available in servers."
            action = (args.get("action") or "").strip().lower()
            value = (args.get("value") or "").strip()
            if action == "stop":
                await self.stop_playback(guild, reply_message=message)
                return "Stopped music playback and cleared queue."
            if action in ("volume_up", "volume_down"):
                state = self.music.get_state(guild.id)
                current_pct = int(round(state.volume * 100))
                delta = 15 if action == "volume_up" else -15
                new_pct = max(0, min(100, current_pct + delta))
                await self._handle_music_command(message, "volume", str(new_pct))
                return f"Volume adjusted to {new_pct}%."
            await self._handle_music_command(message, action, value)
            return f"Executed music action '{action}'."

        if name == "voice_control":
            if not guild:
                return "Voice channels are only available in servers."
            action = (args.get("action") or "").strip().lower()
            if action == "join":
                vc = await self.join_voice(message, reply_on_success=False, auto_live=True)
                return f"Joined {vc.channel.name}." if vc else "Failed to join voice channel."
            if action == "leave":
                await self.leave_voice(message)
                return "Left voice channel."
            if action == "stop":
                self.music.clear(guild.id, reset_current=True)
                vc = guild.voice_client
                if vc and (vc.is_playing() or vc.is_paused()):
                    stop_player_only(vc)
                return "Stopped playback."
            return f"Unknown voice action '{action}'."

        if name == "set_reminder":
            try:
                delay_minutes = float(args.get("delay_minutes", 0))
            except (TypeError, ValueError):
                return "Invalid reminder duration."
            note = (args.get("note") or "").strip()
            if delay_minutes <= 0 or not note:
                return "Reminder needs a positive delay in minutes and a note."

            target_mention = message.author.mention
            target_name = (args.get("target_name") or "").strip()
            if target_name and guild:
                member = find_matching_member(guild, target_name)
                if member:
                    target_mention = member.mention

            self._schedule_reminder(message.channel, target_mention, delay_minutes, note)
            return f"Reminder scheduled in {delay_minutes:g} minute(s): {note}"

        if name == "summarize_chat":
            try:
                limit = int(args.get("limit", 20))
            except (TypeError, ValueError):
                limit = 20
            limit = max(5, min(limit, 50))
            lines = []
            async for hist_msg in message.channel.history(limit=limit):
                content = (hist_msg.clean_content or "").strip()
                if not content:
                    continue
                lines.append(f"{hist_msg.author.display_name}: {content[:200]}")
            lines.reverse()
            if not lines:
                return "No recent messages found to summarize."
            return "\n".join(lines)

        return f"Unknown tool '{name}'."

    async def execute_live_voice_tool(
        self, guild_id, text_channel_id, speaker_user_id, name, args
    ):
        """Bridge VC voice trigger / live tool calls into Discord actions."""
        guild = self.get_guild(int(guild_id))
        if guild is None:
            return "Guild not found."
        fallback = guild.get_channel(int(text_channel_id)) if text_channel_id else None
        channel = self._resolve_vc_chat_channel(guild, fallback)
        if channel is None:
            return "No text channel bound to this voice session."
        author = guild.get_member(int(speaker_user_id)) if speaker_user_id else guild.me
        if author is None:
            author = guild.me

        class _ShimMessage:
            def __init__(self, g, ch, auth):
                self.guild = g
                self.channel = ch
                self.author = auth

            async def reply(self, content=None, embed=None, view=None):
                return await self.channel.send(content=content, embed=embed, view=view)

        return await self._run_tool_async(_ShimMessage(guild, channel, author), name, args)

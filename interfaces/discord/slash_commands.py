import discord
from core.voice import stop_player_only
from interfaces.discord.views import SlashMessageAdapter


def register_slash_commands(bot):
    """Register all Elysia slash commands on the DiscordBot instance."""

    @bot.slash_command(
        name="join",
        description="Join your voice channel for voice commands & music",
    )
    async def slash_join(ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("Voice channels are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        adapter = SlashMessageAdapter(ctx)
        await bot.join_voice(adapter, auto_live=True)
        if not adapter.replied:
            await ctx.followup.send("Ready in voice channel.")

    @bot.slash_command(name="leave", description="Leave the voice channel and stop playback")
    async def slash_leave(ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("Voice channels are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        adapter = SlashMessageAdapter(ctx)
        await bot.leave_voice(adapter)
        if not adapter.replied:
            await ctx.followup.send("Left voice channel.")

    @bot.slash_command(
        name="live",
        description="Control voice listener mode in VC",
    )
    async def slash_live(
        ctx: discord.ApplicationContext,
        mode: discord.Option(
            str,
            "Choose voice listener mode",
            choices=["music", "on", "always", "off", "status"],
            default=bot.default_vc_mode if bot.default_vc_mode == "music" else "on",
        ),
    ):
        if not ctx.guild:
            await ctx.respond(
                "Voice listener is only available in server voice channels.", ephemeral=True
            )
            return
        await ctx.defer()
        adapter = SlashMessageAdapter(ctx)
        sub = mode.lower()
        if sub == "off":
            await bot.live_voice.stop_guild(ctx.guild.id)
            await adapter.reply("Voice listener turned **OFF**.")
            return
        if sub == "status":
            sess = bot.live_voice.get_session(ctx.guild.id)
            if not sess:
                await adapter.reply("Voice listener is **OFF**.")
            else:
                await adapter.reply(
                    f"Voice listener mode: **{sess.mode}** | state: **{sess.state}**"
                )
            return
        if bot.voice_mode == "music":
            if sub == "always":
                await adapter.reply(
                    "Bot is running in Mode 1 (Text AI + Voice Music Trigger, 0 voice tokens). "
                    "Restart and select Mode 2 (Full Mode) for AI voice chat."
                )
                return
            target_mode = "music"
        else:
            if sub == "music":
                target_mode = "music"
            elif sub == "always":
                target_mode = "always"
            else:
                target_mode = "wake"

        vc = ctx.guild.voice_client
        if vc is None or not vc.is_connected():
            vc = await bot.join_voice(adapter, reply_on_success=False, auto_live=False)
            if vc is None:
                return
        try:
            await bot.live_voice.start_guild(
                ctx.guild.id, text_channel_id=ctx.channel.id, mode=target_mode
            )
            if target_mode == "always":
                await adapter.reply(
                    f"Live voice **ALWAYS ON** in **{vc.channel.name}**. Speak freely!"
                )
            elif target_mode == "music":
                await adapter.reply(
                    f"Voice music triggers **ON** in **{vc.channel.name}** (0 voice tokens). "
                    'Say **"Elysia / Alicia / Ellie + putar / play / skip / pause / stop ..."**.'
                )
            else:
                await adapter.reply(
                    f'Live voice **ON** in **{vc.channel.name}**. Say **"Ok Elysia"** to talk.'
                )
        except Exception as exc:
            await adapter.reply(f"Failed to start voice listener: {exc}")

    @bot.slash_command(name="play", description="Play a song or URL in your voice channel")
    async def slash_play(
        ctx: discord.ApplicationContext,
        query: discord.Option(
            str, "Song name, YouTube/SoundCloud URL, or Spotify track link"
        ),
    ):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        adapter = SlashMessageAdapter(ctx)
        await bot._handle_music_command(adapter, "play", query.strip())
        if not adapter.replied:
            await ctx.followup.send(f"Processed play request for: **{query.strip()}**")

    @bot.slash_command(
        name="search", description="Search tracks and pick from an interactive menu"
    )
    async def slash_search(
        ctx: discord.ApplicationContext,
        query: discord.Option(str, "Song name or artist to search"),
    ):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        adapter = SlashMessageAdapter(ctx)
        await bot._handle_music_command(adapter, "search", query.strip())

    @bot.slash_command(name="skip", description="Skip the current track")
    async def slash_skip(ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        await bot._handle_music_command(SlashMessageAdapter(ctx), "skip", "")

    @bot.slash_command(name="pause", description="Pause music playback")
    async def slash_pause(ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        await bot._handle_music_command(SlashMessageAdapter(ctx), "pause", "")

    @bot.slash_command(name="resume", description="Resume paused music playback")
    async def slash_resume(ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        await bot._handle_music_command(SlashMessageAdapter(ctx), "resume", "")

    @bot.slash_command(name="queue", description="Show the current music queue")
    async def slash_queue(ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        await bot._handle_music_command(SlashMessageAdapter(ctx), "queue", "")

    @bot.slash_command(name="np", description="Show the currently playing track")
    async def slash_np(ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        await bot._handle_music_command(SlashMessageAdapter(ctx), "np", "")

    @bot.slash_command(name="volume", description="View or set music volume (0-100)")
    async def slash_volume(
        ctx: discord.ApplicationContext,
        percent: discord.Option(
            int,
            "Volume percentage (0-100)",
            min_value=0,
            max_value=100,
            required=False,
            default=None,
        ),
    ):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        arg = "" if percent is None else str(percent)
        await bot._handle_music_command(SlashMessageAdapter(ctx), "volume", arg)

    @bot.slash_command(name="loop", description="Cycle or set music loop mode")
    async def slash_loop(
        ctx: discord.ApplicationContext,
        mode: discord.Option(
            str,
            "Loop mode",
            choices=["off", "track", "queue"],
            required=False,
            default=None,
        ),
    ):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        await bot._handle_music_command(SlashMessageAdapter(ctx), "loop", mode or "")

    @bot.slash_command(name="shuffle", description="Shuffle the upcoming music queue")
    async def slash_shuffle(ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        await bot._handle_music_command(SlashMessageAdapter(ctx), "shuffle", "")

    @bot.slash_command(name="clear", description="Clear upcoming tracks from the queue")
    async def slash_clear(ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        await bot._handle_music_command(SlashMessageAdapter(ctx), "clear", "")

    @bot.slash_command(
        name="radio",
        description="Toggle unlimited autoplay of similar tracks, or start radio from a song",
    )
    async def slash_radio(
        ctx: discord.ApplicationContext,
        query: discord.Option(
            str,
            "Optional: 'on', 'off', or a song name to start Radio from",
            required=False,
            default="",
        ),
    ):
        if not ctx.guild:
            await ctx.respond("Music commands are only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        adapter = SlashMessageAdapter(ctx)
        await bot._handle_music_command(adapter, "radio", (query or "").strip())
        if not adapter.replied:
            await ctx.followup.send("Updated Radio mode.")

    @bot.slash_command(name="stop", description="Stop audio playback and clear the queue")
    async def slash_stop(ctx: discord.ApplicationContext):
        if not ctx.guild:
            await ctx.respond("Voice playback is only available in servers.", ephemeral=True)
            return
        await ctx.defer()
        adapter = SlashMessageAdapter(ctx)
        await bot.stop_playback(ctx.guild, reply_message=adapter)

    @bot.slash_command(
        name="chat", description="Toggle active chat mode in this channel (no mention needed)"
    )
    async def slash_chat(
        ctx: discord.ApplicationContext,
        state: discord.Option(
            str,
            "Turn active chat on, off, or check status",
            choices=["on", "off", "status"],
            default="status",
        ),
    ):
        sub = state.lower()
        if sub == "on":
            bot.human_chat.enable_channel(ctx.channel.id)
            await ctx.respond(
                f"Active chat enabled here. I'll reply without needing mentions "
                f"(`{bot.command_prefix}chat off` or `/chat off` to disable)."
            )
        elif sub == "off":
            bot.human_chat.disable_channel(ctx.channel.id)
            await ctx.respond("Active chat disabled for this channel.")
        else:
            state_lbl = "ON" if bot.human_chat.is_active(ctx.channel.id) else "OFF"
            await ctx.respond(f"Active chat is **{state_lbl}**.")

    @bot.slash_command(name="mode", description="Set Elysia's text reply mode in this channel")
    async def slash_mode(
        ctx: discord.ApplicationContext,
        mode: discord.Option(str, "Choose chat or assistant mode", choices=["chat", "assistant"]),
    ):
        bot._channel_modes[ctx.channel.id] = mode.lower()
        await ctx.respond(f"Channel mode set to **{mode.lower()}**.")

    @bot.slash_command(name="remember", description="Save a fact to Elysia's long-term memory")
    async def slash_remember(
        ctx: discord.ApplicationContext,
        fact: discord.Option(str, "Fact for Elysia to remember"),
    ):
        saved = bot.brain.remember_fact(str(ctx.author.id), fact)
        if saved:
            await ctx.respond(f"Got it, I'll remember: **{saved}**")
        else:
            await ctx.respond("That fact was too short to save.", ephemeral=True)

    @bot.slash_command(name="reset", description="Clear conversation history for this chat")
    async def slash_reset(ctx: discord.ApplicationContext):
        is_dm = isinstance(ctx.channel, discord.DMChannel)
        room_id = f"dm:{ctx.author.id}" if is_dm else f"discord:{ctx.channel.id}"
        bot.brain.reset_room(room_id)
        await ctx.respond("Cleared conversation history for this chat.")

    @bot.slash_command(name="say", description="Make Elysia speak text manually in VC (TTS)")
    async def slash_say(
        ctx: discord.ApplicationContext,
        text: discord.Option(str, "Text for Elysia to speak in VC"),
    ):
        if not ctx.guild:
            await ctx.respond("Voice playback is only available in servers.", ephemeral=True)
            return
        if bot.mouth is None:
            await ctx.respond(
                "TTS is disabled in Mode 1 (Text AI + Voice Music mode). "
                "Restart in Mode 2 (Full Mode) to use TTS.",
                ephemeral=True,
            )
            return
        await ctx.defer()
        adapter = SlashMessageAdapter(ctx)
        vc = ctx.guild.voice_client
        if vc is None or not vc.is_connected():
            vc = await bot.join_voice(adapter, reply_on_success=False, auto_live=False)
            if vc is None:
                return
        spoken = await bot.speak_in_vc(ctx.guild, text)
        if spoken:
            await ctx.followup.send(f"Speaking in VC: {text[:120]}")
        else:
            await ctx.followup.send(
                "Could not speak right now (music may be playing or TTS failed)."
            )

    @bot.slash_command(name="help", description="Show Elysia commands")
    async def slash_help(ctx: discord.ApplicationContext):
        await ctx.respond(embed=bot._build_help_embed())

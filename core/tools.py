import difflib


def get_discord_tool_declarations(
    include_google_search=True, include_voice_music_tools=False
):
    """Return Interactions API tool declarations available to Elysia on Discord."""
    tools = [
        {
            "type": "function",
            "name": "tag_user",
            "description": (
                "Mention/ping a specific Discord server member by name or nickname "
                "with an optional short message. Never pings @everyone or @here."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target_name": {
                        "type": "string",
                        "description": "Name, nickname, or username of the member to tag.",
                    },
                    "message": {
                        "type": "string",
                        "description": "Optional short message to send alongside the mention.",
                    },
                },
                "required": ["target_name"],
            },
        },
        {
            "type": "function",
            "name": "play_music",
            "description": "Search and play a song or URL in the user's Discord voice channel.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Song title, artist, YouTube/SoundCloud URL, or Spotify track link.",
                    }
                },
                "required": ["query"],
            },
        },
        {
            "type": "function",
            "name": "search_music",
            "description": "Show an interactive top-5 music search menu in Discord so the user can choose.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Song title or artist to search for.",
                    }
                },
                "required": ["query"],
            },
        },
        {
            "type": "function",
            "name": "control_music",
            "description": "Control Discord music playback (skip, pause, resume, stop, queue, nowplaying, shuffle, clear, volume, loop).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "skip",
                            "pause",
                            "resume",
                            "stop",
                            "queue",
                            "nowplaying",
                            "shuffle",
                            "clear",
                            "volume",
                            "loop",
                        ],
                        "description": "Playback control action to run.",
                    },
                    "value": {
                        "type": "string",
                        "description": "Optional value (e.g. '50' for volume or 'track'/'queue'/'off' for loop).",
                    },
                },
                "required": ["action"],
            },
        },
        {
            "type": "function",
            "name": "voice_control",
            "description": "Make Elysia join, leave, or stop playback in the user's Discord voice channel.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["join", "leave", "stop"],
                        "description": "Voice channel action.",
                    }
                },
                "required": ["action"],
            },
        },
        {
            "type": "function",
            "name": "set_reminder",
            "description": "Set an asynchronous reminder in the current Discord channel after delay_minutes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "delay_minutes": {
                        "type": "number",
                        "description": "Minutes until the reminder fires (greater than 0, max 1440).",
                    },
                    "note": {
                        "type": "string",
                        "description": "What to remind the user about.",
                    },
                    "target_name": {
                        "type": "string",
                        "description": "Optional server member name to tag when the reminder fires.",
                    },
                },
                "required": ["delay_minutes", "note"],
            },
        },
        {
            "type": "function",
            "name": "summarize_chat",
            "description": "Fetch and summarize recent messages from the current Discord channel.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Number of recent messages to read (5 to 50, default 20).",
                    }
                },
            },
        },
        {
            "type": "function",
            "name": "remember_fact",
            "description": "Save an important fact or preference into long-term memory.",
            "parameters": {
                "type": "object",
                "properties": {
                    "fact": {
                        "type": "string",
                        "description": "The fact to remember.",
                    },
                    "is_global": {
                        "type": "boolean",
                        "description": "True if the fact applies globally, false for speaker-specific memory.",
                    },
                },
                "required": ["fact"],
            },
        },
    ]

    if include_voice_music_tools:
        tools.extend(
            [
                {
                    "type": "function",
                    "name": "show_alternative_songs",
                    "description": (
                        "Called when the user says the currently playing song is wrong "
                        "(e.g. 'bukan yang ini', 'salah lagu', 'not this song'). "
                        "Stops the wrong track and posts a numbered list of up to 15 similar songs "
                        "in the voice channel text chat so the user can pick by number or click."
                    ),
                    "parameters": {"type": "object", "properties": {}},
                },
                {
                    "type": "function",
                    "name": "select_search_song",
                    "description": (
                        "Play a song by its 1-based list number (e.g. 1 to 15) from the numbered "
                        "song list just shown in chat when the user says e.g. 'oh nomor 14 harusnya lagunya' "
                        "or 'pilih nomor 3'."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "index": {
                                "type": "integer",
                                "description": "1-based track number from the shown song list (1-15).",
                            }
                        },
                        "required": ["index"],
                    },
                },
            ]
        )

    if include_google_search:
        tools.append({"type": "google_search"})
    return tools


def get_live_tool_declarations(has_discord_bridge=False, include_google_search=False):
    """Return tool declarations for Path 2 Gemini Live Voice sessions."""
    tools = []
    if include_google_search:
        tools.append({"type": "google_search"})
    tools.extend(
        [
            {
                "type": "function",
                "name": "remember_fact",
                "description": "Save an important user preference or fact into Elysia's long-term memory.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "fact": {
                            "type": "string",
                            "description": "The concise fact to remember.",
                        },
                        "is_global": {
                            "type": "boolean",
                            "description": "Set true only for shared facts relevant to everyone.",
                        },
                    },
                    "required": ["fact"],
                },
            },
            {
                "type": "function",
                "name": "get_current_time",
                "description": "Get the current local date and time on the user's machine.",
                "parameters": {"type": "object", "properties": {}},
            },
        ]
    )

    if has_discord_bridge:
        tools.extend(
            [
                {
                    "type": "function",
                    "name": "tag_user",
                    "description": "Tag/ping a member in the active Discord server channel.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "target_name": {"type": "string"},
                            "message": {"type": "string"},
                        },
                        "required": ["target_name"],
                    },
                },
                {
                    "type": "function",
                    "name": "play_music",
                    "description": "Play a song in the active Discord voice channel.",
                    "parameters": {
                        "type": "object",
                        "properties": {"query": {"type": "string"}},
                        "required": ["query"],
                    },
                },
                {
                    "type": "function",
                    "name": "control_music",
                    "description": "Control music playing in the active Discord voice channel.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": [
                                    "skip",
                                    "pause",
                                    "resume",
                                    "stop",
                                    "queue",
                                    "nowplaying",
                                    "shuffle",
                                    "clear",
                                    "volume",
                                    "loop",
                                ],
                            },
                            "value": {"type": "string"},
                        },
                        "required": ["action"],
                    },
                },
                {
                    "type": "function",
                    "name": "set_reminder",
                    "description": "Set a reminder that posts in the active Discord channel.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "delay_minutes": {"type": "number"},
                            "note": {"type": "string"},
                            "target_name": {"type": "string"},
                        },
                        "required": ["delay_minutes", "note"],
                    },
                },
                {
                    "type": "function",
                    "name": "show_alternative_songs",
                    "description": (
                        "Called when the user says the currently playing song is wrong "
                        "(e.g. 'bukan yang ini', 'salah lagu', 'not this song'). "
                        "Stops the wrong track and posts a numbered list of up to 15 similar songs "
                        "in the voice channel text chat so the user can pick by number or click."
                    ),
                    "parameters": {"type": "object", "properties": {}},
                },
                {
                    "type": "function",
                    "name": "select_search_song",
                    "description": (
                        "Play a song by its 1-based list number (e.g. 1 to 15) from the numbered "
                        "song list just shown in chat when the user says e.g. 'oh nomor 14 harusnya lagunya' "
                        "or 'pilih nomor 3'."
                    ),
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "index": {
                                "type": "integer",
                                "description": "1-based track number from the shown song list (1-15).",
                            }
                        },
                        "required": ["index"],
                    },
                },
            ]
        )

    return tools


def find_matching_member(guild, query):
    """Fuzzy-match a single Discord guild member while blocking @everyone/@here."""
    if guild is None or not query:
        return None

    target = query.strip().lstrip("@").strip().lower()
    if not target or target in ("everyone", "here", "all", "semua"):
        return None

    members = list(getattr(guild, "members", None) or [])
    if not members:
        return None

    # Build candidate tuples preferring non-bot members during ties.
    candidates = []
    for member in members:
        names = [
            getattr(member, "display_name", None),
            getattr(member, "nick", None),
            getattr(member, "global_name", None),
            getattr(member, "name", None),
        ]
        cleaned = [n.strip().lower() for n in names if isinstance(n, str) and n.strip()]
        if cleaned:
            candidates.append((bool(getattr(member, "bot", False)), member, cleaned))

    candidates.sort(key=lambda item: item[0])

    # 1. Exact match
    for _, member, names in candidates:
        if target in names:
            return member

    # 2. Prefix match
    for _, member, names in candidates:
        if any(name.startswith(target) for name in names):
            return member

    # 3. Substring match
    for _, member, names in candidates:
        if any(target in name for name in names):
            return member

    # 4. Fuzzy close match
    name_to_member = {}
    for _, member, names in candidates:
        for name in names:
            name_to_member.setdefault(name, member)

    matches = difflib.get_close_matches(target, list(name_to_member.keys()), n=1, cutoff=0.55)
    if matches:
        return name_to_member[matches[0]]
    return None

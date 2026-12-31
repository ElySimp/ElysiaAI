"""Backwards-compatible facade for Discord VC voice modules in core.voice."""

from core.voice import (
    DiscordLiveVoiceManager,
    GuildLiveSession,
    StreamingPCMAudioSource,
    WakeWordDetector,
    compute_rms,
    pcm_24k_mono_to_48k_stereo,
    pcm_48k_stereo_to_16k_mono,
    stop_player_only,
)

__all__ = [
    "DiscordLiveVoiceManager",
    "GuildLiveSession",
    "StreamingPCMAudioSource",
    "WakeWordDetector",
    "compute_rms",
    "pcm_24k_mono_to_48k_stereo",
    "pcm_48k_stereo_to_16k_mono",
    "stop_player_only",
]

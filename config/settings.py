import os
import shutil
import yaml
from dotenv import load_dotenv

# Load environment variables from .env
load_dotenv()

# Identity & persona constants
ASSISTANT_NAME = os.getenv("ASSISTANT_NAME", "Elysia").strip() or "Elysia"
CONFIG_PATH = os.path.join("config", "persona.yaml")
DEFAULT_USER_NAME = os.getenv("DEFAULT_USER_NAME", "Wanderer")

# Path 1: Discord text-to-text chat & assistant model routing
DEFAULT_LLM_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite")
FALLBACK_LLM_MODEL = os.getenv("GEMINI_FALLBACK_MODEL", "gemini-3.5-flash-lite")
MAX_HISTORY_TURNS = int(os.getenv("MAX_HISTORY_TURNS", "20"))
HUMAN_DEBOUNCE_SEC = float(os.getenv("HUMAN_DEBOUNCE_SEC", "1.8"))
DISCORD_COMMAND_PREFIX = os.getenv("DISCORD_COMMAND_PREFIX", "!").strip() or "!"

# Path 2A: Discord Voice Channel wake-word assistant ('Ok Elysia')
VOICE_WAKE_LLM_MODEL = os.getenv("VOICE_WAKE_LLM_MODEL", "gemma-4-26b-a4b-it")
VOICE_WAKE_FALLBACK_MODEL = os.getenv("VOICE_WAKE_FALLBACK_MODEL", "gemma-4-31b-it")
VOICE_WAKE_FOLLOWUP_SEC = float(os.getenv("VOICE_WAKE_FOLLOWUP_SEC", "12"))

# Path 2B: Discord Voice Channel real-time Live Interactions ('/live always')
GEMINI_LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-live-1")
GEMINI_LIVE_FALLBACK_MODEL = os.getenv("GEMINI_LIVE_FALLBACK_MODEL", "").strip()
GEMINI_VOICE = os.getenv("GEMINI_VOICE", "Sulafat")
LIVE_ENABLE_GOOGLE_SEARCH = os.getenv("LIVE_ENABLE_GOOGLE_SEARCH", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
WHISPER_WAKE_MODEL = os.getenv("WHISPER_WAKE_MODEL", "base")
_raw_allowed_langs = os.getenv("WHISPER_ALLOWED_LANGUAGES", "id,en")
WHISPER_ALLOWED_LANGUAGES = tuple(
    lang.strip().lower() for lang in _raw_allowed_langs.split(",") if lang.strip()
) or ("id", "en")
WHISPER_PRIMARY_LANGUAGE = os.getenv("WHISPER_PRIMARY_LANGUAGE", "id").strip().lower() or "id"
WHISPER_FAST_ID_MODE = os.getenv("WHISPER_FAST_ID_MODE", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
VC_DEBUG_SAVE_AUDIO = os.getenv("VC_DEBUG_SAVE_AUDIO", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
LIVE_IDLE_STANDBY_SEC = float(os.getenv("LIVE_IDLE_STANDBY_SEC", "20"))
LIVE_VAD_RMS_THRESHOLD = float(os.getenv("LIVE_VAD_RMS_THRESHOLD", "500"))
VOICE_MUSIC_SILENCE_FLUSH_SEC = float(os.getenv("VOICE_MUSIC_SILENCE_FLUSH_SEC", "0.55"))
VOICE_MUSIC_MAX_UTTERANCE_SEC = float(os.getenv("VOICE_MUSIC_MAX_UTTERANCE_SEC", "4.5"))
VOICE_COMMAND_OWNER_LOCK_SEC = float(os.getenv("VOICE_COMMAND_OWNER_LOCK_SEC", "5.0"))
VOICE_STALE_UTTERANCE_SEC = float(os.getenv("VOICE_STALE_UTTERANCE_SEC", "3.0"))
WHISPER_CPU_THREADS = int(os.getenv("WHISPER_CPU_THREADS", "2"))

# TTS settings for Terminal mode & explicit !say command
GEMINI_TTS_MODEL = os.getenv("GEMINI_TTS_MODEL", "gemini-3.8-flash-lite-tts")
TTS_ENGINE = os.getenv("TTS_ENGINE", "gemini").strip().lower()
ELEVENLABS_VOICE_ID = os.getenv("ELEVENLABS_VOICE_ID", "jqcCZkN6Knx8BJ5TBdYR")
EDGE_VOICE_EN = os.getenv("EDGE_VOICE_EN", "en-US-AvaNeural")
EDGE_VOICE_ID = os.getenv("EDGE_VOICE_ID", "id-ID-GadisNeural")


def get_api_key():
    """Return the Gemini API key from GEMINI_API_KEY (or legacy AI_API)."""
    api_key = os.getenv("GEMINI_API_KEY") or os.getenv("AI_API")
    if not api_key:
        raise ValueError(
            "Gemini API key not found. Set GEMINI_API_KEY (or AI_API) in your .env file."
        )
    return api_key


def get_elevenlabs_key():
    """Return the ElevenLabs API key, or None so TTS can fall back cleanly."""
    key = os.getenv("ELEVEN_LABS_API_KEY")
    if not key:
        print("Warning: ELEVEN_LABS_API_KEY not found in .env. Falling back to EdgeTTS.")
        return None
    return key


def get_discord_token():
    """Return the Discord bot token, or None if not configured."""
    token = os.getenv("DISCORD_BOT_TOKEN")
    if not token:
        print("Warning: DISCORD_BOT_TOKEN not found in .env. Discord mode will not work.")
        return None
    return token


def get_ffmpeg_path():
    """Return the configured FFmpeg path (normalized) or 'ffmpeg' if unset."""
    raw = os.getenv("FFMPEG_PATH")
    if not raw:
        return "ffmpeg"
    path = raw.strip().strip('"').strip("'")
    if not path:
        return "ffmpeg"
    if os.path.isdir(path):
        binary = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
        return os.path.join(path, binary)
    return path


def resolve_ffmpeg_executable():
    """Resolve FFmpeg to an absolute executable path, or None if unavailable."""
    candidate = get_ffmpeg_path()
    if os.path.isfile(candidate):
        return os.path.abspath(candidate)
    found = shutil.which(candidate)
    if found:
        return found
    # Fall back to system PATH ffmpeg if a Windows-only FFMPEG_PATH was copied to Linux.
    if candidate != "ffmpeg":
        return shutil.which("ffmpeg")
    return None


def load_persona():
    """Load persona configuration from YAML file."""
    if not os.path.exists(CONFIG_PATH):
        if os.path.exists("syna.yaml"):
            with open("syna.yaml", "r", encoding="utf-8") as file:
                return yaml.safe_load(file)
        raise FileNotFoundError(f"Persona configuration file '{CONFIG_PATH}' not found.")

    with open(CONFIG_PATH, "r", encoding="utf-8") as file:
        return yaml.safe_load(file)

import ctypes
import datetime
import logging
from logging.handlers import TimedRotatingFileHandler
import os
import sys

OK_LEVEL = 25
logging.addLevelName(OK_LEVEL, "OK")

_RESET = "\033[0m"
_DIM = "\033[2m"
_BOLD = "\033[1m"

_LEVEL_COLORS = {
    logging.DEBUG: "\033[90m",
    logging.INFO: "\033[36m",
    OK_LEVEL: "\033[92m",
    logging.WARNING: "\033[93m",
    logging.ERROR: "\033[91m",
    logging.CRITICAL: "\033[1;91m",
}

_TAG_COLORS = {
    "STARTUP": "\033[95m",
    "DISCORD": "\033[94m",
    "DAVE": "\033[34m",
    "VAD": "\033[36m",
    "WHISPER": "\033[96m",
    "LOCK": "\033[33m",
    "MUSIC": "\033[92m",
    "VOICE": "\033[35m",
}

_INITIALIZED = False
_USE_COLOR = True


def _enable_windows_ansi():
    """Enable ANSI escape processing on Windows consoles when available."""
    if os.name != "nt":
        return True
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
            kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING)
            return True
    except Exception:
        pass
    return bool(os.environ.get("WT_SESSION") or os.environ.get("TERM_PROGRAM") == "vscode")


def fmt_ms(elapsed_sec):
    """Format an elapsed duration in seconds cleanly as ms or seconds."""
    ms = max(0.0, float(elapsed_sec) * 1000.0)
    if ms < 1000.0:
        return f"{ms:.0f}ms"
    return f"{elapsed_sec:.2f}s"


class _ColorFormatter(logging.Formatter):
    def __init__(self, use_color=True):
        super().__init__()
        self.use_color = use_color

    def format(self, record):
        ts = datetime.datetime.fromtimestamp(record.created).strftime("%H:%M:%S.%f")[:-3]
        level_name = f"{record.levelname:<5}"
        tag = getattr(record, "tag", "APP")
        tag_label = f"{tag:<7}"
        msg = record.getMessage()

        if record.exc_info:
            msg = f"{msg}\n{self.formatException(record.exc_info)}"

        if not self.use_color:
            return f"[{ts}] [{level_name}] [{tag_label}] {msg}"

        lvl_color = _LEVEL_COLORS.get(record.levelno, "")
        tag_color = _TAG_COLORS.get(tag, "\033[37m")
        return (
            f"{_DIM}[{ts}]{_RESET} "
            f"{lvl_color}{_BOLD}[{level_name}]{_RESET} "
            f"{tag_color}[{tag_label}]{_RESET} "
            f"{msg}"
        )


def setup_logging(level=None):
    """Configure colored timestamped console logging for SynaAI."""
    global _INITIALIZED, _USE_COLOR
    if _INITIALIZED:
        return

    env_level = (os.getenv("LOG_LEVEL", "INFO") or "INFO").strip().upper()
    resolved_level = level if level is not None else getattr(logging, env_level, logging.INFO)
    _USE_COLOR = _enable_windows_ansi()

    root_syna = logging.getLogger("syna")
    root_syna.setLevel(resolved_level)
    root_syna.handlers.clear()
    root_syna.propagate = False

    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(resolved_level)
    handler.setFormatter(_ColorFormatter(use_color=_USE_COLOR))
    root_syna.addHandler(handler)

    # Rotating plain-text console log (rotates every 12h, keeps 7 days) inside logs/.
    try:
        os.makedirs("logs", exist_ok=True)
        file_handler = TimedRotatingFileHandler(
            os.path.join("logs", "latest.log"),
            when="H",
            interval=12,
            backupCount=14,
            encoding="utf-8",
        )
        file_handler.setLevel(resolved_level)
        file_handler.setFormatter(_ColorFormatter(use_color=False))
        root_syna.addHandler(file_handler)
    except OSError:
        pass

    # Keep noisy third-party libraries at WARNING so terminal output stays readable.
    for noisy in (
        "discord",
        "discord.gateway",
        "discord.voice",
        "discord.client",
        "faster_whisper",
        "urllib3",
        "httpx",
        "httpcore",
        "google",
        "yt_dlp",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _INITIALIZED = True


class TaggedLogger:
    """Thin wrapper around logging.Logger with fixed tag and .ok() convenience method."""

    def __init__(self, tag):
        self.tag = str(tag).upper()
        self._logger = logging.getLogger(f"syna.{self.tag.lower()}")

    def _emit(self, level, msg, *args, **kwargs):
        if not _INITIALIZED:
            setup_logging()
        extra = kwargs.pop("extra", None) or {}
        extra["tag"] = self.tag
        self._logger.log(level, msg, *args, extra=extra, **kwargs)

    def debug(self, msg, *args, **kwargs):
        self._emit(logging.DEBUG, msg, *args, **kwargs)

    def info(self, msg, *args, **kwargs):
        self._emit(logging.INFO, msg, *args, **kwargs)

    def ok(self, msg, *args, **kwargs):
        self._emit(OK_LEVEL, msg, *args, **kwargs)

    def warning(self, msg, *args, **kwargs):
        self._emit(logging.WARNING, msg, *args, **kwargs)

    def error(self, msg, *args, **kwargs):
        self._emit(logging.ERROR, msg, *args, **kwargs)


def get_logger(tag):
    """Return a color-tagged logger for a subsystem (e.g. STARTUP, VAD, WHISPER, MUSIC)."""
    if not _INITIALIZED:
        setup_logging()
    return TaggedLogger(tag)

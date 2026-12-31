import argparse
import os
import sys
import threading
import time
from config import settings
from core.brain import Brain
from core.logger import fmt_ms, get_logger, setup_logging
from interfaces import discord_bot

# Default TTS engine for Terminal mode & explicit !say ('gemini', 'edge', or 'elevenlabs')
PREFERRED_ENGINE = settings.TTS_ENGINE


def _parse_args():
    parser = argparse.ArgumentParser(description="SynaAI Discord & Voice Assistant")
    parser.add_argument(
        "--mode",
        choices=("1", "2", "3", "4"),
        default=os.getenv("BOT_MODE", "").strip() or None,
        help="Startup mode (1=Discord Music Trigger, 2=Discord Full, 3=Terminal, 4=Both). "
        "Can also be set via BOT_MODE env var for headless/systemd deployments.",
    )
    return parser.parse_args()


def main():
    setup_logging()
    log = get_logger("STARTUP")
    boot_t0 = time.perf_counter()
    args = _parse_args()

    try:
        t0 = time.perf_counter()
        persona = settings.load_persona()
        log.ok(
            "Loaded persona '%s' in %s",
            persona.get("name", settings.ASSISTANT_NAME),
            fmt_ms(time.perf_counter() - t0),
        )
    except Exception as exc:
        log.error("Critical Configuration Error: %s", exc)
        return

    ai_name = persona.get("name", settings.ASSISTANT_NAME)

    if args.mode:
        choice = args.mode
        log.info("Starting in non-interactive mode %s (--mode / BOT_MODE).", choice)
    elif not sys.stdin.isatty():
        choice = "1"
        log.info("Non-interactive stdin detected; defaulting to Mode 1 (Discord Voice Music Trigger).")
    else:
        print(f"\n{'=' * 56}")
        print(f"   {ai_name} AI Interface Selector")
        print(f"{'=' * 56}")
        print("1. Discord Bot - Text AI + Voice Music Trigger (0 Voice Tokens)")
        print("2. Discord Bot - Full Mode (Text AI + Voice AI Chat + Music)")
        print("3. Terminal Voice (Local Mic STT + TTS)")
        print("4. BOTH (Discord Full + Terminal)")
        print("=" * 56)

        choice = input("Select mode (1-4): ").strip()
        if choice not in ("1", "2", "3", "4"):
            log.warning("Invalid selection '%s'. Exiting.", choice)
            return

    log.info("Initializing core components for mode %s...", choice)
    try:
        t0 = time.perf_counter()
        brain = Brain()
        log.ok("Brain initialized in %s", fmt_ms(time.perf_counter() - t0))

        if choice == "1":
            mouth = None
            log.info("Mouth TTS skipped (Mode 1 uses 0 voice tokens).")
        else:
            from core.mouth import Mouth

            t0 = time.perf_counter()
            mouth = Mouth(engine_type=PREFERRED_ENGINE)
            log.ok("Mouth (%s) initialized in %s", PREFERRED_ENGINE, fmt_ms(time.perf_counter() - t0))
    except Exception as exc:
        log.error("Critical Initialization Error: %s", exc)
        return

    log.info("Core bootstrap finished in %s. Launching interface...", fmt_ms(time.perf_counter() - boot_t0))
    is_tty = bool(sys.stdin.isatty())

    if choice == "1":
        discord_bot.run_discord(
            brain, mouth, persona, enable_console_quit=is_tty, voice_mode="music"
        )
    elif choice == "2":
        discord_bot.run_discord(
            brain, mouth, persona, enable_console_quit=is_tty, voice_mode="full"
        )
    elif choice == "3":
        from core.ear import Ear
        from interfaces import terminal

        ear = Ear()
        terminal.run_terminal(brain, mouth, ear, persona)
    elif choice == "4":
        from core.ear import Ear
        from interfaces import terminal

        log.info("Starting BOTH Discord Full and Terminal interfaces...")
        ear = Ear()
        terminal_thread = threading.Thread(
            target=terminal.run_terminal,
            args=(brain, mouth, ear, persona),
            daemon=True,
        )
        terminal_thread.start()

        try:
            discord_bot.run_discord(
                brain, mouth, persona, enable_console_quit=False, voice_mode="full"
            )
        except KeyboardInterrupt:
            log.info("Stopping %s...", ai_name)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nExited cleanly.")

import datetime
import os
from config import settings


def run_terminal(brain, mouth, ear, persona):
    ai_name = persona.get("name", settings.ASSISTANT_NAME)
    greeting = persona.get("greeting", f"Hey! {ai_name} here.")
    room_id = "terminal"

    print("\n" + "=" * 30)
    print(f"{ai_name} (Terminal Mode) is ready!")
    print("=" * 30)

    print(f"{ai_name}: {greeting}")
    mouth.speak(greeting)

    print("\nListening... (Say 'bye' to exit, or 'reset' to clear history)")

    try:
        while True:
            user_text = ear.listen()
            if not user_text:
                continue

            print(f"\nUser: {user_text}")
            normalized = user_text.lower().strip().strip(".").strip("!")

            if normalized in ("bye", "exit", "goodbye", "quit", "stop"):
                goodbye_msg = "Goodbye! Have a great day."
                print(f"{ai_name}: {goodbye_msg}")
                mouth.speak_blocking(goodbye_msg)
                break

            if normalized == "reset":
                brain.reset_room(room_id)
                reset_msg = "Okay, I cleared our conversation history."
                print(f"{ai_name}: {reset_msg}")
                mouth.speak(reset_msg)
                continue

            ai_response = brain.think(
                user_text,
                user_id="local_user",
                user_platform="terminal",
                default_name=settings.DEFAULT_USER_NAME,
                room_id=room_id,
            )
            print(f"{ai_name}: {ai_response}")

            try:
                log_path = os.path.join("data", "logs", "chat_log.txt")
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                with open(log_path, "a", encoding="utf-8") as f:
                    f.write(f"[{timestamp}] [TERMINAL] User: {user_text}\n")
                    f.write(f"[{timestamp}] [TERMINAL] {ai_name}: {ai_response}\n")
            except OSError as exc:
                print(f"Warning: failed to save chat log: {exc}")

            mouth.speak(ai_response)

    except KeyboardInterrupt:
        print("\nExiting Terminal Mode...")
    except Exception as exc:
        print(f"Terminal Error: {exc}")
    finally:
        # Always shut down RealtimeSTT cleanly to avoid orphaned background workers.
        if ear is not None:
            try:
                ear.shutdown()
            except Exception as exc:
                print(f"Warning: failed to shut down STT cleanly: {exc}")

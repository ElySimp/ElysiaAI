from RealtimeSTT import AudioToTextRecorder
from config import settings

_TERMINAL_INITIAL_PROMPT = (
    "Halo Elysia, Ok Elysia, tolong bantu, putar lagu, reset, bye, terima kasih."
)


class Ear:
    """Local microphone STT wrapper supporting Indonesian and English."""

    def __init__(self, model=None, language=None):
        self.model = (model or settings.WHISPER_WAKE_MODEL or "small").strip()
        self.language = (language or settings.WHISPER_PRIMARY_LANGUAGE or "id").strip()
        print(
            f"Initializing STT (RealtimeSTT - model={self.model}, language={self.language})..."
        )
        kwargs = {
            "model": self.model,
            "language": self.language,
            "spinner": False,
            "beam_size": 2,
            "initial_prompt": _TERMINAL_INITIAL_PROMPT,
        }
        try:
            self.recorder = AudioToTextRecorder(**kwargs)
        except TypeError:
            # Retry with minimal arguments if installed RealtimeSTT lacks optional kwargs.
            kwargs.pop("beam_size", None)
            kwargs.pop("initial_prompt", None)
            try:
                self.recorder = AudioToTextRecorder(**kwargs)
            except Exception as exc:
                print(f"Error initializing STT: {exc}")
                raise
        except Exception as exc:
            print(f"Error initializing STT: {exc}")
            raise

    def listen(self):
        """Listen for speech and return the transcribed text."""
        return self.recorder.text()

    def shutdown(self):
        self.recorder.shutdown()

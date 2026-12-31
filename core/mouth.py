import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import os
import re
import shutil
import subprocess
import uuid
import edge_tts
from elevenlabs.client import ElevenLabs
from google import genai
from config import settings

_INDONESIAN_MARKERS = {
    "aku",
    "kamu",
    "gue",
    "gw",
    "lo",
    "lu",
    "yang",
    "gak",
    "ga",
    "enggak",
    "engga",
    "nggak",
    "udah",
    "sudah",
    "lagi",
    "banget",
    "sih",
    "dong",
    "nih",
    "aja",
    "bisa",
    "mau",
    "sama",
    "dari",
    "untuk",
    "buat",
    "kalau",
    "kalo",
    "tapi",
    "juga",
    "apa",
    "kenapa",
    "gimana",
    "siapa",
    "dimana",
    "makasih",
    "terima",
    "tolong",
    "bantu",
    "ingetin",
    "ngapain",
    "tidur",
    "makan",
    "lagu",
    "halo",
    "hai",
    "ini",
    "itu",
    "tes",
    "suara",
    "iya",
    "yuk",
    "deh",
    "kok",
    "nah",
    "kan",
    "nya",
}


class Mouth:
    """Text-to-speech engine supporting Gemini TTS, ElevenLabs, and bilingual EdgeTTS."""

    def __init__(self, engine_type=None):
        requested_engine = (engine_type or settings.TTS_ENGINE or "gemini").lower()
        print(f"Initializing Mouth (Primary: {requested_engine.upper()})...")

        self.primary_engine = requested_engine
        self.current_process = None
        self.elevenlabs_client = None
        self.gemini_client = None
        self.voice_id = settings.ELEVENLABS_VOICE_ID
        self.model_id = "eleven_flash_v2"
        self.gemini_tts_model = settings.GEMINI_TTS_MODEL
        self.gemini_voice = settings.GEMINI_VOICE
        self.edge_voice_en = settings.EDGE_VOICE_EN
        self.edge_voice_id = settings.EDGE_VOICE_ID

        if self.primary_engine == "gemini":
            try:
                api_key = settings.get_api_key()
                self.gemini_client = genai.Client(
                    api_key=api_key, http_options={"api_version": "v1beta"}
                )
            except Exception as exc:
                print(
                    f"Warning: Gemini TTS initialization failed ({exc}). Falling back to EdgeTTS."
                )
                self.gemini_client = None
                self.primary_engine = "edge"

        elif self.primary_engine == "elevenlabs":
            api_key = settings.get_elevenlabs_key()
            if not api_key:
                self.primary_engine = "edge"
            else:
                try:
                    self.elevenlabs_client = ElevenLabs(api_key=api_key)
                except Exception as exc:
                    print(
                        f"Warning: ElevenLabs initialization failed ({exc}). Falling back to EdgeTTS."
                    )
                    self.elevenlabs_client = None
                    self.primary_engine = "edge"

        self.output_dir = os.path.join("data", "audio_dump")
        os.makedirs(self.output_dir, exist_ok=True)

    @staticmethod
    def _detect_language(text):
        """Detect whether text is primarily Indonesian ('id') or English ('en')."""
        tokens = re.findall(r"[a-zA-Z]+", (text or "").lower())
        if not tokens:
            return "en"
        matches = sum(1 for tok in tokens if tok in _INDONESIAN_MARKERS)
        if matches >= 2:
            return "id"
        if matches >= 1 and len(tokens) <= 6:
            return "id"
        return "en"

    def cleanup_stale_files(self):
        """Remove leftover temporary speech_*.mp3/wav files from previous sessions."""
        if not os.path.isdir(self.output_dir):
            return
        for entry in os.listdir(self.output_dir):
            if entry.startswith("speech_") and entry.endswith((".mp3", ".wav")):
                try:
                    os.remove(os.path.join(self.output_dir, entry))
                except OSError:
                    pass

    def _play_file(self, filename):
        """Play an audio file locally using MPV and remove it afterward."""
        if not shutil.which("mpv"):
            print("Error: MPV not found on PATH. Install MPV for local terminal playback.")
            return

        if not os.path.exists(filename):
            print("Error: Audio file was not found.")
            return

        if os.path.getsize(filename) == 0:
            print("Error: Generated audio file is empty (0 bytes).")
            return

        cmd = ["mpv", "--no-terminal", "--volume=100", filename]
        try:
            process = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            self.current_process = process
            process.wait()
        except Exception as exc:
            print(f"Error playing audio via MPV: {exc}")
        finally:
            self.current_process = None
            if os.path.exists(filename):
                try:
                    os.remove(filename)
                except OSError:
                    pass

    def _generate_gemini_tts(self, text):
        filename = f"speech_{uuid.uuid4().hex}.wav"
        temp_file = os.path.join(self.output_dir, filename)
        try:
            interaction = self.gemini_client.interactions.create(
                model=self.gemini_tts_model,
                input=[
                    {
                        "type": "user_input",
                        "content": [
                            {
                                "type": "text",
                                "text": text,
                                "annotations": [
                                    {
                                        "type": "speech_metadata",
                                        "style": "warm, smooth, calm, natural conversational voice",
                                    }
                                ],
                            }
                        ],
                    }
                ],
                response_format={
                    "type": "audio",
                    "mime_type": "audio/wav",
                    "sample_rate": 24000,
                },
                generation_config={
                    "speech_config": [{"voice": self.gemini_voice}],
                },
                store=False,
                api_version="v1beta",
            )
            audio = getattr(interaction, "output_audio", None)
            audio_data = getattr(audio, "data", None) if audio else None
            if not audio_data:
                raise RuntimeError("Gemini TTS returned no audio data.")

            raw_bytes = base64.b64decode(audio_data)
            if not raw_bytes:
                raise RuntimeError("Gemini TTS decoded audio is empty.")

            with open(temp_file, "wb") as f:
                f.write(raw_bytes)
            return temp_file
        except Exception as exc:
            print(f"Warning: Gemini TTS failed ({exc}).")
            if os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except OSError:
                    pass
            return None

    def _generate_elevenlabs(self, text):
        filename = f"speech_{uuid.uuid4().hex}.mp3"
        temp_file = os.path.join(self.output_dir, filename)
        try:
            audio_generator = self.elevenlabs_client.text_to_speech.convert(
                text=text,
                voice_id=self.voice_id,
                model_id=self.model_id,
                output_format="mp3_44100_128",
            )
            with open(temp_file, "wb") as f:
                for chunk in audio_generator:
                    if chunk:
                        f.write(chunk)
            if os.path.getsize(temp_file) == 0:
                raise RuntimeError("ElevenLabs returned empty audio.")
            return temp_file
        except Exception as exc:
            print(f"Warning: ElevenLabs generation failed: {exc}")
            if os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except OSError:
                    pass
            return None

    def _generate_edge(self, text):
        filename = f"speech_{uuid.uuid4().hex}.mp3"
        temp_file = os.path.join(self.output_dir, filename)
        lang = self._detect_language(text)
        voice = self.edge_voice_id if lang == "id" else self.edge_voice_en

        async def run_edge():
            communicate = edge_tts.Communicate(text, voice)
            await communicate.save(temp_file)

        try:
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                asyncio.run(run_edge())
            else:
                # Run in a dedicated worker thread when an event loop is already active.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pool.submit(asyncio.run, run_edge()).result()

            if os.path.getsize(temp_file) == 0:
                raise RuntimeError("EdgeTTS returned empty audio.")
            return temp_file
        except Exception as exc:
            print(f"Error: EdgeTTS generation failed ({voice}): {exc}")
            if os.path.exists(temp_file):
                try:
                    os.remove(temp_file)
                except OSError:
                    pass
            return None

    def _clean_text(self, text):
        """Strip URLs, emoji shortcodes, and markdown characters for natural speech."""
        text = re.sub(r"https?://\S+", "", text)
        text = re.sub(r":[a-zA-Z0-9_]+:", "", text)
        text = re.sub(r"\|\|\|", " ", text)
        text = re.sub(r"[*_`~]", "", text)
        text = re.sub(r"\s+", " ", text)
        return text.strip()

    def say_to_file(self, text):
        """Generate a WAV/MP3 file for the given text and return its path, or None."""
        if not text:
            return None
        clean_text = self._clean_text(text)
        if not clean_text:
            return None

        if self.primary_engine == "gemini" and self.gemini_client is not None:
            file_path = self._generate_gemini_tts(clean_text)
            if file_path:
                return file_path
            print("Switching to EdgeTTS fallback...")

        elif self.primary_engine == "elevenlabs" and self.elevenlabs_client is not None:
            file_path = self._generate_elevenlabs(clean_text)
            if file_path:
                return file_path
            print("Switching to EdgeTTS fallback...")

        return self._generate_edge(clean_text)

    def speak(self, text):
        self.speak_blocking(text)

    def speak_blocking(self, text):
        if not text:
            return
        file_path = self.say_to_file(text)
        if file_path:
            self._play_file(file_path)

    def stop(self):
        if self.current_process:
            try:
                self.current_process.terminate()
            except OSError:
                pass

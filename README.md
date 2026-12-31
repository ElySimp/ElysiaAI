# SynaAI (Elysia)

A personal Discord assistant and music bot with bilingual (Indonesian / English) voice-channel triggers and AI-powered text chat.

## Modes (`python main.py`)

| Mode | Description | Voice API Cost |
| :--- | :--- | :--- |
| **1. Discord — Text AI + Voice Music Trigger** *(recommended)* | Local `faster-whisper` voice music commands in VC + Gemini text chat in text channels | 0 voice tokens |
| **2. Discord — Full Mode** | Text AI + Voice AI Chat (`Ok Elysia` wake mode / `/live always`) + Music | Uses Voice LLM / Live API |
| **3. Terminal Voice** | Local microphone STT + TTS in terminal | Text / TTS API |
| **4. Both** | Discord Full Mode + Terminal Voice | Combined |

## Project Structure

```text
SynaAI/
├── main.py                      # Interactive mode selector entrypoint
├── config/
│   ├── settings.py              # Environment-driven configuration
│   └── persona.yaml             # Assistant persona definition
├── core/
│   ├── brain.py                 # LLM reasoning & tool orchestration
│   ├── memory.py                # Long-term memory persistence
│   ├── music.py                 # YouTube Music + yt-dlp search & queue
│   ├── human_chat.py            # Multi-bubble Discord text chat controller
│   ├── tools.py                 # Discord & Live API tool schemas
│   ├── discord_live_voice.py    # Backwards-compatible shim -> core.voice
│   └── voice/
│       ├── audio_utils.py       # PCM resampling, RMS VAD, streaming source
│       ├── transport.py         # py-cord DAVE decryptor & per-user Opus sink
│       ├── command_parser.py    # Bilingual wake-word & music command parser
│       ├── wake_detector.py     # Serialized CPU faster-whisper engine
│       └── live_session.py      # Speaker-locked VC session & Live manager
└── interfaces/
    ├── terminal.py              # Terminal voice interface
    ├── discord_bot.py           # Backwards-compatible shim -> interfaces.discord
    └── discord/
        ├── bot.py               # Core DiscordBot lifecycle & message routing
        ├── slash_commands.py    # All / slash command definitions
        ├── music_controller.py  # Playback, queue, and music commands
        ├── voice_tools.py       # Voice & assistant tool execution bridge
        └── views.py             # Interactive Confirm & SearchSelect UI views
```

## Quick Start

1. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and set `DISCORD_BOT_TOKEN` and `GEMINI_API_KEY` (and `FFMPEG_PATH` if FFmpeg is not on `PATH`).
3. Run the bot:
   ```bash
   python main.py
   ```
   Select **1** for Text AI + Voice Music Trigger mode.

### Useful Mode 1 `.env` Tuning Variables

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `WHISPER_WAKE_MODEL` | `base` | Local `faster-whisper` model (`tiny`, `base`, `small`) |
| `LIVE_VAD_RMS_THRESHOLD` | `500` | Mic loudness threshold (raise if fan/music bleed triggers VAD; lower for quiet mics) |
| `VOICE_MUSIC_SILENCE_FLUSH_SEC` | `0.35` | Seconds of silence before flushing a spoken command |
| `VOICE_MUSIC_MAX_UTTERANCE_SEC` | `4.5` | Maximum utterance duration in Mode 1 |
| `VOICE_COMMAND_OWNER_LOCK_SEC` | `5.0` | Speaker floor lock window while a command runs |
| `VOICE_STALE_UTTERANCE_SEC` | `3.0` | Drop queued utterances older than this many seconds |

---

## Command Reference

### Voice Channel & Listener Commands

| Slash Command | Prefix (`!`) / Text Alias | Description |
| :--- | :--- | :--- |
| `/join` | `!join`, `join vc`, `come here`, `masuk vc` | Join your voice channel and start the default voice listener |
| `/leave` | `!leave`, `leave vc`, `keluar vc`, `disconnect` | Leave the voice channel and stop playback |
| `/live [mode]` | `!live music\|on\|wake\|always\|off\|status` | Switch VC listener mode (`music`, `on`/`wake`, `always`, `off`, `status`) |
| `/say <text>` | `!say <text>` | Speak text in VC via TTS (Mode 2+ only) |

### Music Commands

| Slash Command | Prefix (`!`) / Alias | Description |
| :--- | :--- | :--- |
| `/play <query>` | `!play <query>`, `!p <query>` | Play a song, YouTube/SoundCloud URL, or Spotify track link (with Yes/No confirmation) |
| `/search <query>` | `!search <query>` | Search tracks and pick from an interactive dropdown |
| `/skip` | `!skip`, `!s` | Skip the current track |
| `/pause` | `!pause` | Pause playback |
| `/resume` | `!resume` | Resume paused playback |
| `/stop` | `!stop`, `shh`, `shut up`, `diam`, `berhenti` | Stop playback and clear the queue |
| `/queue` | `!queue`, `!q` | Show the current music queue |
| `/np` | `!np`, `!nowplaying` | Show the currently playing track |
| `/volume [0-100]` | `!volume [0-100]`, `!vol [0-100]` | View or set music volume |
| `/loop [mode]` | `!loop [off\|track\|queue]` | Cycle or set loop mode |
| `/shuffle` | `!shuffle` | Shuffle upcoming tracks in the queue |
| `/clear` | `!clear` | Clear upcoming tracks from the queue |

### Text Chat, Memory & Utility Commands

| Slash Command | Prefix (`!`) | Description |
| :--- | :--- | :--- |
| `/chat [state]` | `!chat on\|off\|status` | Toggle active chat mode (reply without mentions in this channel) |
| `/mode <mode>` | `!mode chat\|assistant` | Switch Elysia's text reply style in this channel |
| `/remember <fact>` | `!remember <fact>` | Save a fact to long-term memory |
| `/reset` | `!reset` | Clear conversation history for the current channel or DM |
| `/help` | `!help` | Show the in-Discord command embed |

You can also chat via **DM**, **`@Elysia` mention**, or starting a message with `ok/hey/halo elysia/alicia/ellie ...` or `elysia tolong/please ...`.

### Spoken Voice Channel Commands (Bilingual EN / ID)

Start your sentence with a wake name (`Elysia`, `Alicia`, `Ellie`, `Ely`, optionally preceded by `Ok / Hey / Halo`) followed by:

- **Play:** `play / putar / setel / mainkan / nyalain [lagu/music] <song>`
- **Search:** `search / find / cari / cariin [lagu/song] <song>`
- **Skip:** `skip / next / lewati / ganti lagu / lagu selanjutnya`
- **Pause / Resume:** `pause / jeda / tahan` · `resume / unpause / continue / lanjut / putar lagi`
- **Stop / Leave:** `stop / berhenti / matikan musik / diam` · `leave / disconnect / keluar / cabut / bye`
- **Volume:** `volume <0-100>`, `volume up / louder / kencengin / besarin / naikin`, `volume down / quieter / kecilin / pelanin / turunin`, `mute / bisu / senyap`
- **Queue & Playback:** `loop / repeat / ulang [off | track / lagu ini | queue / semua]`, `shuffle / acak`, `clear / hapus antrian`, `queue / antrian`, `now playing / lagu apa ini`
- **Wrong Song & Track Picker** *(no wake word needed while window is open)*: `wrong song / not this one / bukan yang ini / salah lagu` → `number <1-25> / nomor <1-25>`
- **Return to Standby** *(Mode 2 `wake` mode)*: `thanks/makasih <name>`, `<name> standby/stop/diam/tidur/bye/cukup`, `stop listening`

---

## Linux VPS Deployment (GCP `e2-micro` / 1 GB RAM)

Mode 1 runs headless on a 1 GB RAM Linux VPS without PyTorch or `RealtimeSTT`.

1. **Add a 2 GB swapfile** (prevents OOM during `pip install` or Whisper loading):
   ```bash
   sudo fallocate -l 2G /swapfile
   sudo chmod 600 /swapfile
   sudo mkswap /swapfile
   sudo swapon /swapfile
   echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
   ```

2. **Install system packages & Python dependencies**:
   ```bash
   sudo apt update && sudo apt install -y ffmpeg libopus0 python3-venv
   python3 -m venv .venv
   source .venv/bin/activate
   pip install --upgrade pip
   pip install -r requirements-vps.txt
   ```

3. **Recommended `.env` tuning for 1 GB RAM**:
   ```env
   BOT_MODE=1
   WHISPER_WAKE_MODEL=tiny
   WHISPER_CPU_THREADS=1
   LIVE_VAD_RMS_THRESHOLD=450
   VOICE_MUSIC_SILENCE_FLUSH_SEC=0.55
   ```

4. **Run headless (no interactive menu)**:
   ```bash
   python main.py --mode 1
   ```

5. **Run as a `systemd` service** (`/etc/systemd/system/synaai.service`):
   ```ini
   [Unit]
   Description=SynaAI Discord Bot (Mode 1)
   After=network-online.target
   Wants=network-online.target

   [Service]
   Type=simple
   User=ubuntu
   WorkingDirectory=/home/ubuntu/SynaAI
   ExecStart=/home/ubuntu/SynaAI/.venv/bin/python main.py --mode 1
   Restart=on-failure
   RestartSec=5

   [Install]
   WantedBy=multi-user.target
   ```
   ```bash
   sudo systemctl daemon-reload
   sudo systemctl enable --now synaai
   journalctl -u synaai -f
   ```


# Nova Cabin Assistant

An in-car voice assistant with a live digital-human avatar, running on a Raspberry Pi 5 (or x86-64 Linux). Audio enhancement, voice activity detection, speech recognition, speech synthesis, biometric gating, and 3D map rendering run on the device, coordinated with cloud reasoning and tool execution.

![Nova Cabin home screen](assets/screenshots/laptop_sim.png)

## Architecture & Pipeline

Nova Cabin uses a three-layer edge-cloud cockpit architecture:

1. **On-Device Audio Spine & Voice Pipeline (Pipecat)**
   - **Mic Capture & AEC:** ReSpeaker XVF3800 USB array (hardware AEC, direction-of-arrival driver beam selection via `MIC_CHANNEL=auto`) or WM8960 HAT (software AEC with delay estimation).
   - **Enhancement, VAD & Speaker Gate:** `ai-coustics` Quail Voice Focus single-speaker enhancement and VAD (`VAD_ENGINE=auto` with Silero VAD + Smart Turn v3.2 fallback), plus driver voice embedding verification (`SPEAKER_TAG`, `SPEAKER_GATE`) and ambient noise-risk context.
   - **Speech-to-Text & Synthesis:** Parakeet C++ / Nemotron streaming STT (`STT_PROVIDER=auto`) and Phonon / Kokoro on-device TTS, driving real-time avatar lip sync and barge-in handling.
2. **Runtime Orchestration Layer**
   - **AutoToolset Routing & Gateway Tools:** Intent-aware tool filtering, unified background task lifecycle controls (`agent_task_status`, `agent_task_update`, `agent_task_cancel`), and an internal event bus.
   - **Non-Interrupting Delivery & Unified HITL:** Coalesced spoken announcements wait for idle audio and open UI cards; a single confirmation gate resolves both touch buttons and spoken `"yes"`/`"no"` answers without interrupting active tool calls, enforcing one-time (`ALLOW_ONCE`) permissions.
   - **Prompt & Phishing Firewall:** Local deterministic classifier + optional TypeSafe scoring fences untrusted inbox, Docs, and web content.
3. **Specialist Controller Planes & Cockpit UI**
   - **Native C/EGL 3D Map (`libnova_map.so`):** OpenGL ES 3 MapLibre renderer (no WebEngine/HTML) with 3D extruded buildings, traffic-colored route geometry, turn maneuver arrows, corridor POI pins, scroll-wheel and `+`/`−` zoom, North compass calibration (`0°`), and a 5-second top-level route overview that smoothly returns to 3D follow view.
   - **Persistent Deep Coordinator & Research:** Background multi-search synthesis with live QML progress, steering, and HTML/Markdown brief export to Google Drive or Gmail drafts.
   - **Google Workspace MCP & Home Day Brief:** Per-app OAuth connectors in `Driver -> Apps` for Gmail (inbox read draft creation), Calendar, Drive, Docs, Tasks, and Contacts.
   - **DriveAuth Payments & Presence:** Biometric checkout (Voice ID, RealSense F455 Face ID, SMS OTP) backed by an encrypted local card wallet.

![Cards and wallet](assets/screenshots/fixg_cards.png)

## Prerequisites

- **Target hardware:** Raspberry Pi 5 (8 GB) on 64-bit Raspberry Pi OS (Bookworm+) with a Wayland desktop and optional AI HAT+ 2 (HailoRT 5.3), or an x86-64 Linux desktop (Debian/Ubuntu/Arch).
- **Audio & peripherals:** ReSpeaker XVF3800 USB mic array (recommended) or WM8960 codec HAT; optional Intel RealSense F455 for Face ID and a serial/USB GPS receiver via `gpsd`.
- **System dependencies:** Python 3.12+, `cmake`, `build-essential`, `libegl1`, `libgl1`, `libportaudio2`, `libsndfile1`, `espeak-ng`, `libspeexdsp1`, `gpsd`, `gpsd-clients` (installed automatically by `./setup.sh`).
- **Native 3D map binary (`libnova_map.so`):** `./setup.sh` compiles `mapservice/build/libnova_map.so` when the DriveOS MapLibre Native C package is present; without it the app starts normally using static map previews.

## Install

```bash
git clone https://github.com/Senthi1Kumar/nova-cabin.git
cd nova-cabin && ./setup.sh
cp .env.example .env && chmod 600 .env && nano .env
```

`./setup.sh` asks before using `sudo`, creates `.venv`, installs dependencies (including `driveos` and the bundled DriveAuth wheel), downloads checksum-verified models in `models.lock`, configures audio, and runs the doctor. Check the environment at any time with:

```bash
./setup.sh --check
```

Detailed per-hardware setup instructions (XVF3800 udev rules, WM8960 PipeWire routing, CUDA laptop acceleration, F455 firmware) are in [INSTALL.md](INSTALL.md).

## Run

```bash
./run.sh                                  # full screen on the Pi
.venv/bin/python main.py --fullscreen     # manual launch
.venv/bin/python main.py --sim            # offline simulation, no API keys needed
```

## API Keys & Environment Configuration (`.env`)

Put configuration and keys in `.env` (copied from `.env.example`, mode `0600`). Secrets are never printed or logged.

### Necessary (Core Live Mode)

| Key | Purpose |
|---|---|
| `OPENROUTER_API_KEY` | Primary LLM reasoning and tool-calling gateway (required for live assistant turns) |
| `MAPBOX_ACCESS_TOKEN` | Public (`pk.*`) Mapbox token for 3D vector tiles, geocoding, live-traffic routes, and corridor POIs |

### Recommended & Optional Keys

| Key | Purpose |
|---|---|
| `AIC_SDK_LICENSE` | `ai-coustics` Quail Voice Focus enhancement & VAD license (recommended for noisy cabins) |
| `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` | Per-app Google Workspace MCP authorization (Gmail, Calendar, Drive, Docs, Tasks, Contacts) |
| `EXA_API_KEY`, `TAVILY_API_KEY`, `SERPER_API_KEY`, `BRAVE_SEARCH_API_KEY` | Web search and background deep-research providers |
| `OPENWEATHER_API_KEY` | Current weather and 5-day forecast (optional; falls back to Open-Meteo) |
| `STRIPE_SECRET_KEY` | Test-mode card checkout (`sk_test_` or `rk_test_` only; live keys are refused) |
| `TWILIO_ACCOUNT_SID`, `TWILIO_VERIFY_SERVICE_SID`, `DRIVER_PHONE` | SMS one-time passcodes at checkout |
| `TWILIO_API_KEY_SID`, `TWILIO_API_KEY_SECRET` | Revocable Twilio API credentials (preferred over `TWILIO_AUTH_TOKEN`) |
| `TYPESAFE_API_KEY` | Optional AI moderation/ranking for Day Brief and prompt firewall |
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | Optional remote WebRTC voice session room |
| `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `ANTHROPIC_API_KEY`, `XAI_API_KEY` | Optional direct LLM / STT / TTS provider credentials |

### Key Non-Secret Pipeline Settings (`.env`)

| Variable | Recommended Default | Role |
|---|---|---|
| `LISTEN_MODE` / `WAKE_WORD` | `handsfree` / blank | Always-on voice turn start (`""` disables wake-word gating) |
| `MIC_CHANNEL` | `auto` | Picks clean beam channel `1` automatically on ReSpeaker XVF3800 |
| `VAD_ENGINE` | `auto` | Prefers `ai-coustics` VAD when licensed; falls back cleanly to Silero + Smart Turn |
| `VAD_MIN_VOLUME` / `VAD_SENSITIVITY` / `VAD_START_MS` | `0.35` / `0.45` / `260` | Tuned to reject fan/TV bleed while catching quiet close-field speech |
| `AIC_ENHANCEMENT_LEVEL` | `1.0` | Full single-speaker Quail Voice Focus noise suppression strength |
| `SPEAKER_TAG` / `SPEAKER_GATE` | `on` / `on` | Suppresses background speakers using enrolled driver voice profile |
| `MAP_3D` / `MAP_HEADING_UP` | `on` / `off` | Tilted 3D buildings & follow view; North-up (`0°`) default with compass toggle |
| `AGENT_HARNESS` | `deep` | Enables persistent multi-step coordinator harness with confirmation gating |

### Encrypted Key Vault (`.env.vault`)

Move all plaintext secrets out of `.env` into an encrypted local vault (`~/.config/nova-cabin/vault.key`, mode `0600`):

```bash
.venv/bin/python -m cabin.vault seal      # encrypts secrets from .env into .env.vault and strips plaintext values
.venv/bin/python -m cabin.vault check     # verifies decryption with the local vault key
.venv/bin/python -m cabin.vault list      # lists key names only (never prints secret values)
.venv/bin/python -m cabin.vault set NAME  # add or rotate one key via hidden prompt or stdin
```

The vault is decrypted strictly in memory on startup; no plaintext secret file is written back to disk. Always back up `~/.config/nova-cabin/vault.key` off the device, and never commit `.env`, `.env.vault`, or `vault.key`.

## Demo Flow

1. **"Find a coffee shop nearby."** — Native 3D map previews numbered POIs with distances and ratings.
2. **"Navigate there."** — Opens 3D turn-by-turn guidance with live traffic coloring, `+`/`−` or scroll zoom, North compass calibration, and a 5-second route overview button.
3. **"Check my unread emails and draft a reply."** — Reads Gmail threads through the security firewall, resolves from Google Contacts, and confirms draft creation with spoken `"yes"`/`"no"` or tap buttons.
4. **"Research ... and save it to Drive."** — Runs background deep research, opens the brief sheet, and saves a formatted HTML Google Doc after one-time voice confirmation.
5. **Voice Checkout & Cabin Controls** — Order items and approve payment via Voice ID, Face ID, or OTP; adjust cabin temperature or seat heat at any time.

## Troubleshooting

Run the diagnostic check first:

```bash
.venv/bin/python scripts/doctor.py
```

- **No audio or wrong mic beam:** Check `wpctl status`, `arecord -l`, and `MIC_CHANNEL=auto` / `AUDIO_INPUT_DEVICE` in `.env`.
- **Assistant hears background speakers:** Ensure `AIC_SDK_LICENSE` is set in `.env.vault`, `AIC_ENHANCEMENT_LEVEL=1.0`, `SPEAKER_TAG=on`, and a driver Voice ID template is enrolled in the Profile sheet.
- **Black window over SSH:** Export `XDG_RUNTIME_DIR=/run/user/$(id -u)` and `WAYLAND_DISPLAY=wayland-0` before running `./run.sh`.

## Licence

Licensed for evaluation. For licensing enquiries, contact Elevatics AI: info@elevatics.com

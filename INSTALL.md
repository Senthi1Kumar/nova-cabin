# Install & Setup Guide

Targeted at Raspberry Pi 5 (64-bit Raspberry Pi OS Bookworm+, 8 GB RAM, Wayland desktop, optional AI HAT+ 2 with HailoRT 5.3) and x86-64 Linux desktops (Debian, Ubuntu, Arch). About 6 GB of free disk space is required.

## 1. Prerequisites

- **OS & Python:** 64-bit Linux with Wayland/EGL graphics and Python 3.12+.
- **System packages:** `git`, `cmake`, `build-essential`, `libegl1`, `libgl1`, `libxkbcommon0`, `libfontconfig1`, `libportaudio2`, `libsndfile1`, `espeak-ng`, `libspeexdsp1`, `gpsd`, `gpsd-clients` (installed automatically by `./setup.sh`).
- **Audio hardware:** ReSpeaker XVF3800 USB mic array (recommended) or WM8960 audio codec HAT.
- **Optional hardware:** Intel RealSense F455 depth/RGB camera for Face ID, USB/serial NMEA GPS receiver.

## 2. Clone and Run Setup

```bash
sudo apt-get update && sudo apt-get install -y git
git clone https://github.com/Senthi1Kumar/nova-cabin.git
cd nova-cabin
./setup.sh
```

`./setup.sh` installs `uv` (if absent), creates `.venv`, syncs locked dependencies from `pyproject.toml` and `uv.lock` (`uv sync --extra pi` on Pi) plus the vendored DriveAuth package (`packaging/vendor/driveauth_edge-*.whl`), downloads checksum-verified models listed in `models.lock` (Silero VAD, Smart Turn v3.2, Parakeet / Nemotron STT, Phonon TTS), configures PipeWire audio, attempts to build `mapservice/build/libnova_map.so` if DriveOS headers/libraries are present, installs the `nova` CLI, and finishes by running `nova doctor`.

| Command | Effect |
|---|---|
| `./setup.sh --yes` | Non-interactive install |
| `./setup.sh --no-apt` | Skip system package installation |
| `./setup.sh --check` | Run diagnostics (`scripts/doctor.py`) only |
| `SETUP_DRY_RUN=1 ./setup.sh` | Print every step without executing |

## 3. Configure `.env` (API Keys & Pipeline Settings)

```bash
cp .env.example .env
chmod 600 .env
nano .env
```

### Core & Optional Keys

- **Required for live conversations & 3D navigation:**
  - `OPENROUTER_API_KEY`: LLM API key (also supports `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `ANTHROPIC_API_KEY`, `XAI_API_KEY` via `LLM_PROVIDER`).
  - `MAPBOX_ACCESS_TOKEN`: Mapbox public token (`pk.*`) for 3D buildings, live traffic routes, geocoding, and corridor POIs.
- **Recommended for noisy cabin voice isolation:**
  - `AIC_SDK_LICENSE`: License key for `ai-coustics` Quail Voice Focus speech enhancement and VAD (`VAD_ENGINE=auto`, `AIC_ENHANCEMENT_LEVEL=1.0`).
- **Optional integrations:**
  - Google Workspace MCP: `GOOGLE_OAUTH_CLIENT_ID` and `GOOGLE_OAUTH_CLIENT_SECRET` (connect Gmail, Calendar, Drive, Docs, Tasks, and Contacts individually from `Driver -> Apps`).
  - Web & Deep Research: `EXA_API_KEY`, `TAVILY_API_KEY`, `SERPER_API_KEY`, or `BRAVE_SEARCH_API_KEY`.
  - Weather: `OPENWEATHER_API_KEY` (optional; Open-Meteo is used automatically if unset).
  - Payments (test mode only): `STRIPE_SECRET_KEY` (`sk_test_` / `rk_test_`) and Twilio OTP keys (`TWILIO_ACCOUNT_SID`, `TWILIO_VERIFY_SERVICE_SID`, `TWILIO_API_KEY_SID`, `TWILIO_API_KEY_SECRET`, `DRIVER_PHONE`).
  - Prompt Firewall / Ranking: `TYPESAFE_API_KEY` (falls back cleanly to local deterministic rules when unset).

### Recommended Non-Secret `.env` Settings

```ini
LISTEN_MODE=handsfree
WAKE_WORD=
MIC_CHANNEL=auto
VAD_ENGINE=auto
VAD_MIN_VOLUME=0.35
VAD_SENSITIVITY=0.45
VAD_START_MS=260
AIC_ENHANCEMENT_LEVEL=1.0
SPEAKER_TAG=on
SPEAKER_GATE=on
SPEAKER_TAG_DRIVER_MIN=0.45
SPEAKER_TAG_PASSENGER_MAX=0.28
MAP_3D=on
MAP_HEADING_UP=off
AGENT_HARNESS=deep
```

## 4. Encrypt Secrets into `.env.vault`

After saving keys into `.env`, seal them into `.env.vault` so no plaintext API keys remain on disk:

```bash
.venv/bin/python -m cabin.vault seal      # encrypts secrets to .env.vault and strips plaintext values from .env
.venv/bin/python -m cabin.vault check     # verifies decryption works cleanly
.venv/bin/python -m cabin.vault list      # inspects stored key names (never prints values)
```

To add or rotate a single key later without re-entering plaintext in `.env`:

```bash
.venv/bin/python -m cabin.vault set AIC_SDK_LICENSE
```

Vault encryption uses a `0600` local key at `~/.config/nova-cabin/vault.key` (override path with `NOVA_VAULT_KEY`). Back this key file up securely off the device. Never commit `.env`, `.env.vault`, or `vault.key`.

## 5. Audio Hardware Setup

Nova Cabin captures audio and plays TTS through PipeWire (`16 kHz` mono input pipeline).

### ReSpeaker XVF3800 USB Array (Recommended)

1. Connect via USB and confirm enumeration: `arecord -l` and `lsusb`.
2. Set in `.env`:
   ```ini
   AUDIO_INPUT_DEVICE=XVF3800
   MIC_CHANNEL=auto
   DRIVER_GATE=auto
   DRIVER_BEARING_DEG=0
   ```
   With `MIC_CHANNEL=auto`, the app automatically extracts channel 1 (hardware AEC-cleaned ASR beam) from the stereo XVF3800 stream before passing audio into `ai-coustics` Voice Focus and speaker gating.
3. Grant non-root USB access for Direction-of-Arrival (DOA) queries:
   ```bash
   echo 'SUBSYSTEM=="usb", ATTR{idVendor}=="2886", MODE="0666"' | sudo tee /etc/udev/rules.d/99-xvf3800.rules
   sudo udevadm control --reload-rules && sudo udevadm trigger
   ```

### WM8960 Audio HAT

1. Enable the codec overlay in `/boot/firmware/config.txt`, remove any stale `/etc/asound.conf`, and reboot.
2. Confirm PipeWire sees the device (`wpctl status`, `arecord -l`).
3. Keep software echo defaults in `.env`:
   ```ini
   AEC=auto
   AEC_FALLBACK=half_duplex
   ```

## 6. Optional Hardware & Native 3D Map

- **GPS (`gpsd`):** Install `gpsd` and point it at your receiver (e.g., `/dev/ttyUSB0`). Serial access requires group membership:
  - Debian/Ubuntu/Pi OS: `sudo usermod -aG dialout $USER`
  - Arch Linux: `sudo usermod -aG uucp $USER`
- **Face ID (RealSense F455):** When connected, `./setup.sh` offers to build RealSense ID `v3.6.1` into `~/repos/RealSenseID` (`RSID_REPO` overrides path).
- **Native 3D Map Library (`libnova_map.so`):** When rebuilding after changes to `mapservice/nova_map.c`, run:
  ```bash
  cmake -S mapservice -B mapservice/build -DCMAKE_BUILD_TYPE=Release
  cmake --build mapservice/build -j4
  ```

## 7. Run and Verify

```bash
./setup.sh --check
NOVA_AUDIO_MUTE=1 .venv/bin/python -m pytest tests -q -p no:cacheprovider
./run.sh
```

For headless SSH testing on a Pi with an active desktop session:

```bash
export XDG_RUNTIME_DIR=/run/user/$(id -u)
export WAYLAND_DISPLAY=wayland-0
./run.sh
```

## 8. x86-64 Linux Laptop & CUDA

The same `./setup.sh` supports Debian/Ubuntu (`apt`) and Arch (`pacman`). On an NVIDIA laptop with `nvidia-smi`, `nvcc`, and `patchelf` installed, build CUDA speech support with:

```bash
./setup.sh --cuda
```

- `NEMOTRON_QUANT` selects `q8_0` (default CPU), `f16` (default `--cuda`), or `f32`.
- Models and CUDA libraries install into `${XDG_DATA_HOME:-~/.local/share}/nova-cabin/models`.
- Existing `.env` entries are preserved on re-run; only missing defaults are appended.

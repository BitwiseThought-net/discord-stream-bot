[![Secret scan](https://github.com/BitwiseThought-net/discord-stream-bot/actions/workflows/secret-scan.yml/badge.svg)](https://github.com/BitwiseThought-net/discord-stream-bot/actions/workflows/secret-scan.yml)
[![Tests](https://github.com/BitwiseThought-net/discord-stream-bot/actions/workflows/tests-python.yml/badge.svg)](https://github.com/BitwiseThought-net/discord-stream-bot/actions/workflows/tests-python.yml)
[![Coverage](https://raw.githubusercontent.com/BitwiseThought-net/discord-stream-bot/refs/heads/main/badges/coverage-badge.svg)](https://github.com/BitwiseThought-net/discord-stream-bot/actions/workflows/tests-python.yml)
[![Tests Passing](https://raw.githubusercontent.com/BitwiseThought-net/discord-stream-bot/refs/heads/main/badges/tests-badge.svg)](https://github.com/BitwiseThought-net/discord-stream-bot/actions/workflows/tests-python.yml)

# Discord Stream Bot

A lightweight, containerized Discord bot built for Linux environments (including compact single-board systems like the Raspberry Pi). This bot captures a continuous, live hardware audio feed from your computer's line-in or microphone interface and streams it directly into a Discord voice channel with minimal latency using modern native slash commands.

---

## Key Features
* 🐳 **Fully Containerized:** Uses Docker and Docker Compose for a clean, zero-pollution setup on your host OS.
* 🔄 **Auto-Start on Boot:** Configured to instantly spin up and reconnect if the host environment restarts or loses power.
* 🛠️ **Zero Manual Coding Configuration:** Configuration settings are handled completely through environment variables.
* 📜 **Automated Installer:** Includes a cross-distro bash setup script that configures required dependencies automatically across Debian/Ubuntu, Fedora/RHEL, and Arch Linux ecosystems.
* 🚀 **Custom Dynamic Slash Commands:** The root name of the slash command group can be parameterized right in your environment configuration (e.g., `/stream on` vs `/radio on`).
* 🔍 **Automated Hardware Discovery:** The bot scans hardware capabilities on startup to automatically determine correct ALSA card assignments and mono/stereo channel capability mappings.
* 🎵 **On-the-Fly Volume Control:** Allows users to slide audio volume constraints smoothly between 0% and 100% at runtime natively in Discord.
* 💤 **Sleep & Wake Timers:** Features flexible absolute (e.g., `3:34pm`) and relative (e.g., `45m`, `1.5h`) duration arguments to handle automated connection and disconnection rules.
* 📈 **Metrics & Dashboards:** Exposes Prometheus metrics (audio health, voice/DAVE state, watchdog restarts, command timings) and ships an optional Prometheus + Grafana stack with a ready-made dashboard and alert rules.
* 💾 **Persistent Crash Recovery Engine:** Tracks streaming coordinates securely via a read-write volume mounting layer so the bot can automatically resume its previous voice broadcast channel location on boot.

---

## Hardware Warning: Audio Input Constraints
⚠️ **Crucial Hardware Note:** Certain compact host systems or single-board computers (such as standard Raspberry Pi hardware) feature 3.5mm onboard audio jacks that are strictly **output-only** (Stereo sound out + Composite video out). They lack internal design architecture to parse a microphone line-in signal natively. 

If you are deploying on a machine lacking integrated audio capture interfaces, you **must use an external USB Sound Card or an Audio HAT** providing a Dedicated Line-In/Microphone input matrix to feed audio from your sound source into the host OS.

---

## File Structure
Place all of your project files in a single, dedicated directory:
```text
discord-stream-bot/
├── .env
├── docker-compose.yml
├── Dockerfile
├── bot.py
├── audio_source.py
├── metrics.py
├── monitoring/          # optional Prometheus + Grafana stack
└── setup.sh
```

### Writing a source plugin
Every file in `sources/` is an audio source. Two styles are supported, and both are turned into the same `AudioSource` interface (see `audio_source.py`) by `SourceFactory`:

* **Module style** (what the bundled sources use): a flat file defining `SOURCE_TYPE`, `DESCRIPTION`, `discover()` and `build_command()`, plus optional `probe_signal()`, `REQUIRED_PACKAGES`, `SUPPORTED_ACTIONS` and `SCAN_*` constants.
* **Class style**: subclass `AudioSource`, override only what you need (at minimum `SOURCE_TYPE`, `discover()` and `build_command()`), and expose it with `SOURCE_CLASS = MySource`. Anything you don't override uses the defaults.

Either way, `bot.py` launches the pipeline itself, so every source gets the same stderr capture (`capture.log`), watchdog and teardown.

---

## Step 1: Discord Developer Portal Requirements & Invite Link
Because this framework uses slash commands, you **do not need** to turn on the "Message Content Intent" toggle. Follow these steps to configure application scopes and create your server invite link:

1. Open the [Discord Developer Portal](https://discord.com/developers/home) and select your application dashboard.
2. Navigate to the **OAuth2** tab in the left sidebar, then click on **URL Generator**.
3. Under the **Scopes** section, check the following two boxes:
   * [x] `bot`
   * [x] `applications.commands` *(This allows your bot to inject custom subcommands directly into Discord's interface)*
4. Scroll down to the **Bot Permissions** section that appears below and select:
   * **Text Permissions:** `Send Messages`
   * **Voice Permissions:** `Connect` and `Speak`
5. Copy the generated URL string at the bottom of the page. Open this link in a browser tab to authorize and add the bot to your chosen Discord server.

---

## Step 2: Installation & Deployment

You can deploy the entire setup automatically using the `setup.sh` script. This script automatically detects your Linux base, updates native package mirrors, configures Docker and Docker Compose layers if missing, provisions configuration files, and analyzes your audio device cards.

1. Give the setup script permissions to execute:
   ```bash
   chmod +x setup.sh
   ```
2. Execute the setup script as a normal user (**do not** execute using `sudo` explicitly):
   ```bash
   ./setup.sh
   ```
3. Open the newly generated `.env` file and insert your real Discord Token and desired structural configurations:
   ```env
   DISCORD_TOKEN=your_actual_discord_bot_token_here
   COMMAND_BASE=stream
   RECOVERY_MODE=resume
   ```

### RECOVERY_MODE Options
The `RECOVERY_MODE` variable manages how the bot responds when the container engine restarts or reboots:
* `resume` – Automatically checks the persistent storage layer for previous broadcast sessions. If a crash or restart occurs mid-stream, the bot immediately rejoins the last active voice channel and resumes the audio feed.
* `stay_disconnected` – Wipes any historical streaming footprints on startup. The bot stays completely disconnected and idle until a user manually issues a start command in chat.

4. Finalize the setup by compiling your container infrastructure to load your updated token parameters:
   ```bash
   docker compose up -d --build
   ```

---

## Useful Runtime Commands

* **View Active Stream Logs (Troubleshooting):**
  ```bash
  docker compose logs -f
  ```
* **Shutdown the Bot Service:**
  ```bash
  docker compose down
  ```
* **Restart the Bot Container Manually:**
  ```bash
  docker compose restart
  ```

---

## Monitoring (Prometheus & Grafana)

The bot exposes Prometheus metrics at `http://127.0.0.1:9108/metrics` (read-only, localhost-only by default; see `METRICS_*` in `.env.example`). A ready-made Prometheus + Grafana stack is included but **optional**: a normal `docker compose up -d --build` does not start it.

```bash
docker compose --profile monitoring up -d
```

Then open Grafana at <http://127.0.0.1:3000> (login `admin` / `admin` unless you set `GRAFANA_ADMIN_PASSWORD` in `.env` before the first start; change it in the Grafana UI afterwards, since Grafana only reads that variable when it first creates its database). The **Stream Bot** dashboard is already provisioned. Prometheus itself is at <http://127.0.0.1:9090>, where the alert rules show up under *Alerts*. To start the stack with every `docker compose up`, put `COMPOSE_PROFILES=monitoring` in `.env`.

Everything binds to localhost. To view Grafana from another machine set `GRAFANA_BIND=0.0.0.0` **and** a real `GRAFANA_ADMIN_PASSWORD`, or use an SSH tunnel (`ssh -L 3000:127.0.0.1:3000 you@host`).

### What you can see
| Dashboard section | Answers |
|---|---|
| Right now | Is the bot up, on air, and is the pipeline healthy? Which source, volume and frequency? |
| Audio health | Is real audio reaching Discord, or is the source delivering silence? (frames/s by kind, silence ratio, continuous silence) |
| Voice connection | Voice and gateway latency, voice state per server, and DAVE E2EE readiness (a DAVE session that never becomes ready means listeners hear nothing) |
| Pipeline reliability | Spawns, unexpected exits, watchdog restarts/give-ups, fallback-tone events, FIFO underruns |
| Commands | Slash command rate, errors and p95 latency |
| Process | CPU, memory, open file descriptors |

### Metric reference
All bot metrics are prefixed `streambot_`; standard `process_*` and `python_*` metrics are included too.

| Metric | Type | Meaning |
|---|---|---|
| `pipeline_expected_running`, `pipeline_alive` | gauge | Whether a pipeline should be running / is actually alive |
| `active_source_info{source_type,device}` | gauge | The streaming source (only present while streaming) |
| `volume_ratio`, `tuned_frequency_hertz` | gauge | Current volume (1.0 = 100%) and tuned channel |
| `fifo_frames_total{kind}` | counter | 20ms frames sent: `audio`, `padded` (partly silence), `silence` |
| `fifo_silence_seconds`, `fifo_underrun_frames` | gauge | How long the source has been continuously silent |
| `voice_connected/playing/paused{guild_id,guild}` | gauge | Per-server voice state |
| `voice_latency_seconds`, `gateway_latency_seconds` | gauge | Discord latencies |
| `voice_dave_protocol_version`, `voice_dave_can_encrypt` | gauge | DAVE E2EE state per server |
| `pipeline_spawns_total`, `pipeline_unexpected_exits_total` | counter | Pipeline launches and crashes, by `source_type` |
| `pipeline_fallback_total{reason}` | counter | Built-in tone used because a source failed (`source_unavailable`, `build_failed`, `empty_command`) |
| `watchdog_restarts_total`, `watchdog_giveups_total`, `watchdog_restart_streak` | counter / gauge | Watchdog activity |
| `commands_total{command,outcome}`, `command_duration_seconds{command}` | counter / histogram | Slash command results and timing |
| `sources_available{source_type}`, `source_discoveries_total` | gauge / counter | Last hardware scan |
| `sleep_timers_active`, `wake_timers_active` | gauge | Pending timers |

### Alerts
`monitoring/prometheus/alerts.yml` defines rules for the bot being down, a dead pipeline, prolonged silence, DAVE not encrypting, voice connected but not playing, watchdog restart loops/give-up, and fallback-tone use. They are **visibility only**: no Alertmanager is bundled, so nothing is sent anywhere. Check the rules with `promtool test rules monitoring/prometheus/alerts.test.yml`.

### Notes
* Metrics are optional and can never stop the bot: if `prometheus-client` is missing or the port is taken, the bot logs a warning and carries on. Set `METRICS_ENABLED=0` to turn the endpoint off.
* Prometheus keeps 30 days of data by default (`PROMETHEUS_RETENTION`). Data lives in the `discord_bot_prometheus_data` and `discord_bot_grafana_data` volumes; `docker compose down` keeps them, `docker compose down -v` deletes them.
* If you change `METRICS_PORT`, update the target in `monitoring/prometheus/prometheus.yml`.

---

## Commands
*Assuming `COMMAND_BASE=stream` inside your `.env` configuration file (type these instructions into any text channel visible to the bot inside your authorized server):*

* `/stream on` - Directs the bot to join your active voice channel, auto-detect hardware variables, and begin piping your live PC audio stream.
* `/stream off` - Terminates the active FFmpeg session, flushes current crash recovery data states, and safely disconnects the bot from voice.
* `/stream volume <0-100>` - Dynamically modifies stream playback amplitude parameters on the fly via a native integer slider inside Discord.
* `/stream sleep <time>` - Configures a sleep timer to automatically disconnect after a set time. Accepts relative intervals (e.g., `45s`, `15m`, `1.5h`) or absolute timeline positions (e.g., `11:45pm`, `14:30`).
* `/stream wake <time>` - Configures a wake timer based on the user's active channel position. When the absolute or relative duration value hits zero, the bot automatically wakes up, joins that voice slot, and resumes encoding live audio.

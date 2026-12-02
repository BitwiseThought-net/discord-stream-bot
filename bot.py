import os
import sys
import json
import asyncio
import re
import signal
import shutil
import subprocess
import importlib.util
import select
import threading
import time
import uuid
import logging
from typing import Optional
from datetime import datetime, timedelta
from audio_source import AudioSource, SourceFactory
import metrics
import discord
from discord import app_commands
from discord.ext import commands

# =========================================================================
# SOURCE PLUGIN CONTRACT
# =========================================================================
# Every audio source lives as one self-contained .py file inside SOURCES_DIR.
# Dropping a correctly-implemented file in enables that source; deleting the
# file removes it -- bot.py itself never mentions a specific source by name,
# imports nothing from sources/ at import-time, and never assumes any
# particular source is present. A source file that fails to load, or whose
# functions raise, only takes that one source offline; it can't affect any
# other source or crash the bot, because every call into a source module is
# wrapped in try/except at the boundary below.
#
# A source module must define:
#
#   SOURCE_TYPE: str
#       Unique identifier for this source (should be stable across restarts;
#       it's persisted to disk so the bot can restore the last-selected
#       source on reboot).
#
#   DESCRIPTION: str
#       Human readable default label.
#
#   discover() -> list[dict]
#       Returns one dict per concrete, currently-available instance of this
#       source (e.g. one per USB sound card actually plugged in). Return []
#       if nothing is currently available. Must not raise; if it does, the
#       source is treated as unavailable for that scan. Each dict may set:
#         "device"      -- str, unique-enough id for this instance
#         "channels"    -- str, e.g. "1" or "2" (default "2")
#         "description" -- str, human label shown to users
#
#   build_command(instance: dict, frequency: str, fifo_pipe: str) -> str
#       Returns a shell pipeline (may use `|`) that writes raw
#       signed-16-bit-little-endian, 48kHz, stereo PCM into fifo_pipe.
#       `instance` is one of the dicts discover() returned; `frequency` is
#       the bot's currently tuned channel string (e.g. "94.9M").
#
# A source module may optionally define:
#
#   probe_signal(instance: dict) -> tuple[str, str]
#       Live "is this instance actually receiving something" check, used by
#       `/stream input` (listing) and `/stream auto`. Returns
#       (status, detail) where status is one of "signal" / "silent" /
#       "error". Sources that can't meaningfully be probed (e.g. there's
#       only ever one instance, so there's nothing to disambiguate) should
#       simply not define this function.
#
#   REQUIRED_PACKAGES: list[str]
#       Debian/apt package names (matching this project's Docker base image)
#       that this source's discover()/build_command()/probe_signal() shell
#       out to (e.g. ["ffmpeg", "alsa-utils"]). This is purely a declaration
#       of names -- listing a package here never runs anything and never
#       gives the source any ability to execute its own install commands.
#       bot.py is the only thing that ever installs a package, and only for
#       names that already appear in the admin-maintained allowlist file;
#       anything else is just logged and optionally reported to a webhook
#       for an admin to review. See "DEPENDENCY WHITELISTING & AUTO-INSTALL"
#       below for details.
#
# CLASS-STYLE SOURCES (alternative to the module-level functions above)
#   Instead of module-level functions, a file may define a subclass of
#   audio_source.AudioSource and expose it as `SOURCE_CLASS = MySource`.
#   It sets SOURCE_TYPE / DESCRIPTION and overrides only what it needs
#   (discover(), build_command(), probe_signal(), ...); the rest comes from
#   AudioSource's defaults. bot.py never inspects a plugin directly:
#   audio_source.SourceFactory converts either style into an AudioSource,
#   and bot.py only ever talks to that interface.
# =========================================================================

# =========================================================================
# 1. ENVIRONMENT CONFIGURATION & DATA INSTANTIATIONS
# =========================================================================
DISCORD_TOKEN = os.getenv('DISCORD_TOKEN')
COMMAND_NAME = os.getenv('COMMAND_BASE', 'stream')
RECOVERY_MODE = os.getenv('RECOVERY_MODE', 'resume')

DATA_DIR = os.getenv('DATA_DIR', '/data')
STATE_FILE = os.getenv('STATE_FILE', os.path.join(DATA_DIR, 'state.json'))
SOURCES_CACHE_FILE = os.getenv('SOURCES_CACHE_FILE', os.path.join(DATA_DIR, 'sources_cache.json'))
FIFO_PIPE = os.getenv('FIFO_PIPE', os.path.join(DATA_DIR, 'audio_pipe'))      # Continuous shared audio stream buffer
SOURCES_DIR = os.getenv('SOURCES_DIR', '/sources')            # Directory of pluggable, self-contained source .py files

# Dependency whitelisting/auto-install -- see "DEPENDENCY WHITELISTING &
# AUTO-INSTALL" section below for what these do.
PACKAGE_ALLOWLIST_FILE = os.getenv('PACKAGE_ALLOWLIST_FILE', os.path.join(DATA_DIR, 'package_allowlist.json'))
# Checked-in starter list (edit this before first boot to pre-approve extra
# packages) that seeds PACKAGE_ALLOWLIST_FILE on first run. See
# package_allowlist.example.json at the repo root.
PACKAGE_ALLOWLIST_TEMPLATE = os.getenv(
    'PACKAGE_ALLOWLIST_TEMPLATE',
    os.path.join(os.path.dirname(os.path.abspath(__file__)), 'package_allowlist.example.json')
)
DEPENDENCY_WEBHOOK_URL = os.getenv('DEPENDENCY_WEBHOOK_URL')   # optional; e.g. a private Discord webhook for admin review
PACKAGE_MANAGER_UPDATE_CMD = os.getenv('PACKAGE_MANAGER_UPDATE_CMD', 'apt-get update').split()
PACKAGE_MANAGER_INSTALL_CMD = os.getenv('PACKAGE_MANAGER_INSTALL_CMD', 'apt-get install -y').split()
PACKAGE_MANAGER_CHECK_CMD = os.getenv('PACKAGE_MANAGER_CHECK_CMD', 'dpkg -s').split()

# Packages this project's own Dockerfile already bakes into the image --
# used to seed a brand-new allowlist file so day-one deployments aren't
# reporting their own built-in sources as "unknown" the moment they boot.
DEFAULT_PACKAGE_ALLOWLIST = [
    "ffmpeg", "alsa-utils", "usbutils", "sox", "libsox-fmt-all", "rtl-sdr", "librtlsdr-dev"
]

CAPTURE_LOG_FILE = os.getenv('CAPTURE_LOG_FILE', os.path.join(DATA_DIR, 'capture.log'))  # stderr of the capture pipeline
WATCHDOG_INTERVAL = float(os.getenv('WATCHDOG_INTERVAL', '5'))          # seconds between pipeline/voice health checks
WATCHDOG_MAX_RESTARTS = int(os.getenv('WATCHDOG_MAX_RESTARTS', '5'))    # consecutive auto-restarts before giving up
UNDERRUN_WARN_SECONDS = float(os.getenv('UNDERRUN_WARN_SECONDS', '5'))  # log if the FIFO yields only silence this long
DAVE_AUTO_REINIT = os.getenv('DAVE_AUTO_REINIT', '0') == '1'  # experimental; reinit can discard a valid session
DAVE_STUCK_SECONDS = float(os.getenv('DAVE_STUCK_SECONDS', '15'))
# Prometheus metrics endpoint (see metrics.py). Bound to localhost by default; the
# bundled Prometheus container runs on the host network and scrapes it there.
METRICS_ENABLED = os.getenv('METRICS_ENABLED', '1') == '1'
METRICS_ADDR = os.getenv('METRICS_ADDR', '127.0.0.1')
METRICS_PORT = int(os.getenv('METRICS_PORT', '9108'))
log = logging.getLogger("streambot")

CURRENT_TUNED_CHANNEL = "94.9M"
CURRENT_VOLUME_LEVEL = 1.0          # Global persistent tracking memory register for volume level

if not DISCORD_TOKEN:
    print("❌ Critical Error: DISCORD_TOKEN environment variable is missing.")
    sys.exit(1)

# Ensure core operational folders and the Named Pipe exist immediately
os.makedirs(SOURCES_DIR, exist_ok=True)
if not os.path.exists(FIFO_PIPE):
    try:
        os.makedirs(os.path.dirname(FIFO_PIPE), exist_ok=True)
        os.mkfifo(FIFO_PIPE)
    except Exception as e:
        print(f"❌ Failed to construct native FIFO audio stream buffer: {e}")

# Open a permanent, global Read/Write file descriptor to prevent EOF stream closures
try:
    GLOBAL_FIFO_FD = os.open(FIFO_PIPE, os.O_RDWR | os.O_NONBLOCK)
    PIPE_WRITE_HANDLE = os.fdopen(GLOBAL_FIFO_FD, "wb")
except Exception as e:
    print(f"❌ Failed to secure persistent global pipe handles: {e}")
    sys.exit(1)

def _check_davey_compat():
    """discord.py 2.7.x predates davey 0.2's API (prepare_transition/execute_transition),
    so with davey>=0.2 the DAVE session never becomes ready and voice is silent."""
    try:
        import importlib.metadata as md
        ver = md.version("davey")
        if tuple(int(x) for x in ver.split(".")[:2]) >= (0, 2):
            log.error("davey %s installed: incompatible with this discord.py (DAVE session will never "
                      "become ready, audio is sent unencrypted and dropped). Install davey<0.2 "
                      "(e.g. 0.1.7) or upgrade discord.py to a release that supports davey 0.2.", ver)
    except Exception:
        pass


class StreamBotClient(discord.Client):
    def __init__(self):
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)
        self.sleep_tasks = {}  # guild_id -> active sleep worker task
        self.wake_tasks = {}   # guild_id -> active wake worker task
        self.hardware_process = None
        self.sox_process = None
        self.ffmpeg_process = None
        self.expected_pipeline_running = False  # True while a capture pipeline SHOULD be alive (watchdog)
        self.watchdog_task = None
        self.last_active_source = None
        self.watchdog_restarts = 0
        self.dave_not_ready_since = {}
        self.dave_reinit_tried = set()
        self.fifo_reader = None  # currently-open read handle on FIFO_PIPE, see close_fifo_reader()

    async def setup_hook(self):
        _check_davey_compat()
        _install_metrics()
        self.tree.add_command(radio_group)
        await self.tree.sync()
        self.watchdog_task = asyncio.create_task(pipeline_watchdog())

bot = StreamBotClient()
radio_group = app_commands.Group(name=COMMAND_NAME, description="Audio hardware and SDR streaming matrix controls")

# =========================================================================
# METRICS GLUE (see metrics.py)
# =========================================================================
def _metrics_command_name(command) -> str:
    """'stream on' -> 'on' (the group prefix is the same for every command,
    and COMMAND_BASE is configurable, so it's noise as a label)."""
    name = getattr(command, "qualified_name", None) or "unknown"
    prefix = COMMAND_NAME + " "
    return name[len(prefix):] if name.startswith(prefix) else name

def _metrics_voice_snapshot(vc) -> dict:
    guild = getattr(vc, "guild", None)
    conn = getattr(vc, "_connection", None)
    latency = getattr(vc, "latency", None)
    can_encrypt = getattr(conn, "can_encrypt", None)
    return {
        "guild_id": getattr(guild, "id", ""),
        "guild": getattr(guild, "name", ""),
        "connected": 1 if vc.is_connected() else 0,
        "playing": 1 if vc.is_playing() else 0,
        "paused": 1 if vc.is_paused() else 0,
        "latency": latency if isinstance(latency, (int, float)) else None,
        "dave_version": getattr(conn, "dave_protocol_version", None),
        "dave_can_encrypt": None if can_encrypt is None else (1 if can_encrypt else 0),
    }

def _metrics_snapshot() -> dict:
    """Point-in-time view of the bot for the scrape-time gauges. Runs on the
    metrics HTTP thread, so it only reads simple attributes -- no awaiting, no
    locks, no side effects."""
    proc = bot.hardware_process
    reader = bot.fifo_reader
    src = bot.last_active_source if bot.expected_pipeline_running else None
    voice = []
    for vc in list(bot.voice_clients):
        try:
            voice.append(_metrics_voice_snapshot(vc))
        except Exception:
            continue
    return {
        "command_base": COMMAND_NAME,
        "ready": bot.is_ready(),
        "guilds": len(bot.guilds),
        "gateway_latency": bot.latency if bot.is_ready() else None,
        "volume": CURRENT_VOLUME_LEVEL,
        "tuned_hz": metrics.parse_frequency_hz(CURRENT_TUNED_CHANNEL),
        "expected_running": bot.expected_pipeline_running,
        "pipeline_alive": bool(proc is not None and proc.poll() is None),
        "watchdog_restart_streak": bot.watchdog_restarts,
        "sleep_timers": len(bot.sleep_tasks),
        "wake_timers": len(bot.wake_tasks),
        "active_source": {"source_type": src.get("type", ""), "device": src.get("device", "")} if src else None,
        "fifo": {
            "open": bool(reader is not None and not reader.closed),
            "underrun_frames": getattr(reader, "underrun_frames", None) if reader is not None else None,
        },
        "voice": voice,
    }

async def _metrics_interaction_check(interaction: discord.Interaction) -> bool:
    interaction.extras["metrics_started"] = time.monotonic()
    return True

def _metrics_elapsed(interaction):
    started = interaction.extras.get("metrics_started")
    return None if started is None else time.monotonic() - started

@bot.event
async def on_app_command_completion(interaction: discord.Interaction, command):
    metrics.command_finished(_metrics_command_name(command), "success", _metrics_elapsed(interaction))

_default_tree_on_error = bot.tree.on_error

async def _metrics_tree_on_error(interaction: discord.Interaction, error):
    metrics.command_finished(_metrics_command_name(interaction.command), "error", _metrics_elapsed(interaction))
    await _default_tree_on_error(interaction, error)

bot.tree.interaction_check = _metrics_interaction_check
bot.tree.on_error = _metrics_tree_on_error

def _install_metrics():
    """Registers the state collector and starts the /metrics endpoint. Safe to
    call when disabled or when prometheus_client / the port is unavailable."""
    if not METRICS_ENABLED:
        log.info("Metrics endpoint disabled (METRICS_ENABLED=0)")
        return
    metrics.install(_metrics_snapshot)
    metrics.start_server(METRICS_PORT, METRICS_ADDR)

# =========================================================================
# 2. PERSISTENT LOCAL FILE STATE WRAPPERS
# =========================================================================
def save_stream_state(guild_id: int, channel_id: int, selected_source: str = "test_signal",
                       selected_device: str = None, is_active: bool = True):
    """Serializes absolute tracking boundaries using explicit string tokens instead of indices.

    NOTE: `selected_source` (the profile "type", e.g. "usb_mic") is NOT unique when a
    single profile fans out into multiple discovered hardware entries (e.g. 4 USB mics
    all share type "usb_mic" but differ by `device`, e.g. plughw:0,0 vs plughw:3,0).
    We must also persist `selected_device` so the exact hardware entry the user picked
    can be recovered later, instead of always resolving to the first entry with a
    matching type.
    """
    global CURRENT_TUNED_CHANNEL, CURRENT_VOLUME_LEVEL
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        payload = {
            "guild_id": guild_id,
            "channel_id": channel_id,
            "selected_source": selected_source,
            "selected_device": selected_device,
            "tuned_frequency": CURRENT_TUNED_CHANNEL,
            "volume_level": CURRENT_VOLUME_LEVEL,
            "is_active": is_active
        }
        with open(STATE_FILE, 'w') as f:
            json.dump(payload, f)
    except Exception as e:
        print(f"⚠️ [State Storage] Failed writing configuration payload: {e}")

def clear_stream_state():
    """Toggles active connection tracking keys to false instead of dropping the file layout."""
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, 'r') as f:
                data = json.load(f)
            data["is_active"] = False
            with open(STATE_FILE, 'w') as f:
                json.dump(data, f)
    except Exception as e:
        print(f"⚠️ [State Storage] Failed updating connection state parameters: {e}")
# =========================================================================
# 3. PLUGGABLE SOURCE LOADING & HARDWARE DISCOVERY
# =========================================================================
# This is the *only* generic, hardcoded audio source in bot.py. It exists
# purely as an emergency safety net for the case where SOURCES_DIR is empty
# or every source file in it fails to load -- it depends on nothing from
# sources/ and knows nothing about any pluggable source's hardware, so it
# can never be broken by removing or breaking a source .py file.
BUILTIN_FALLBACK_TYPE = "builtin_silence_guard"
BUILTIN_FALLBACK_SOURCE = {
    "type": BUILTIN_FALLBACK_TYPE,
    "device": "builtin",
    "channels": "2",
    "description": "⚙️ Built-in Fallback Tone (no source plugins available)",
}


def _builtin_fallback_command(fifo_pipe: str) -> str:
    return (
        'ffmpeg -y -f lavfi -i "sine=frequency=440:sample_rate=48000" '
        f'-f s16le -ar 48k -ac 2 pipe:1 >> {fifo_pipe}'
    )


def load_source_modules():
    """Dynamically imports every .py file in SOURCES_DIR and returns a dict of
    SOURCE_TYPE -> module for every file that implements the plugin contract
    (see the "SOURCE PLUGIN CONTRACT" note near the top of this file).

    Loaded fresh from disk every call (rather than relying on Python's module
    cache) so that dropping a new or updated file into SOURCES_DIR takes
    effect immediately, and deleting a file makes it disappear immediately --
    no restart required either way.

    A file that fails to import, or that doesn't expose the required names,
    is skipped with a warning; it cannot affect any other file or crash the
    bot.
    """
    modules = {}
    try:
        filenames = sorted(os.listdir(SOURCES_DIR))
    except Exception as e:
        print(f"⚠️ [Source Loader] Failed listing {SOURCES_DIR}: {e}")
        return modules

    for filename in filenames:
        if not filename.endswith(".py") or filename.startswith("_"):
            continue
        file_path = os.path.join(SOURCES_DIR, filename)
        module_name = f"discord_stream_bot_source_{filename[:-3]}_{uuid.uuid4().hex}"
        try:
            spec = importlib.util.spec_from_file_location(module_name, file_path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)

            source_class = SourceFactory.source_class(module)
            if getattr(module, "SOURCE_CLASS", None) is not None and source_class is None:
                print(f"⚠️ [Source Loader] {filename} has a SOURCE_CLASS that isn't an AudioSource subclass, skipping.")
                continue

            if source_class is not None:
                # Class-style plugin: SOURCE_TYPE comes from the class, and the
                # base class supplies every default, so there is nothing else
                # to check at load time.
                source_type = source_class.SOURCE_TYPE
                if not isinstance(source_type, str) or not source_type:
                    print(f"⚠️ [Source Loader] {filename} has no valid SOURCE_TYPE, skipping.")
                    continue
            else:
                source_type = getattr(module, "SOURCE_TYPE", None)
                discover_fn = getattr(module, "discover", None)
                build_command_fn = getattr(module, "build_command", None)
                if not isinstance(source_type, str) or not source_type:
                    print(f"⚠️ [Source Loader] {filename} has no valid SOURCE_TYPE, skipping.")
                    continue
                if not callable(discover_fn) or not callable(build_command_fn):
                    print(f"⚠️ [Source Loader] {filename} is missing discover()/build_command(), skipping.")
                    continue

            if source_type in modules:
                print(f"⚠️ [Source Loader] Duplicate SOURCE_TYPE '{source_type}' in {filename}, keeping the first one loaded.")
                continue

            modules[source_type] = module
        except Exception as e:
            print(f"⚠️ [Source Loader] Failed loading {filename}, that source will be unavailable: {e}")

    return modules


def discover_hardware_profile(modules=None):
    """Asks every loaded source module what's currently available and
    flattens the results into a single catalog list, caching it to disk for
    the other commands that resolve against it.

    Each source module is only ever asked about itself -- a module raising
    from discover() only removes that one source from the catalog for this
    scan; it can't take down discovery for any other source.

    Accepts an already-loaded `modules` dict (source_type -> module) so
    callers that also need it for something else in the same operation
    (e.g. scan_sources_for_signal() right after this) don't force a second
    full reload-from-disk of every source file. Loads its own if omitted.
    """
    available_sources = []
    if modules is None:
        modules = load_source_modules()

    for source_type, module in modules.items():
        source = SourceFactory.wrap(module, source_type)
        try:
            instances = source.discover() or []
        except Exception as e:
            print(f"⚠️ [Discovery] Source '{source_type}' raised while discovering, skipping it: {e}")
            continue

        for instance in instances:
            entry = dict(instance)
            entry["type"] = source_type
            entry.setdefault("channels", "2")
            entry.setdefault("description", source.description)
            available_sources.append(entry)

    if not available_sources:
        available_sources.append(dict(BUILTIN_FALLBACK_SOURCE))

    per_type = {}
    for entry in available_sources:
        per_type[entry["type"]] = per_type.get(entry["type"], 0) + 1
    metrics.sources_discovered(per_type)

    try:
        os.makedirs(os.path.dirname(SOURCES_CACHE_FILE), exist_ok=True)
        with open(SOURCES_CACHE_FILE, 'w') as f:
            json.dump(available_sources, f, indent=4)
    except Exception as e:
        print(f"⚠️ Failed writing data cache map layout properties: {e}")

    return available_sources


def scan_sources_for_signal(sources, modules=None):
    """Probes every source instance whose module implements probe_signal()
    and returns a dict of device -> (status, detail). Sources that don't
    define probe_signal() (nothing to disambiguate) are left out of the map
    entirely, and a probing module that raises only drops that one entry."""
    if modules is None:
        modules = load_source_modules()

    signal_map = {}
    for src in sources:
        module = modules.get(src.get("type"))
        source = SourceFactory.wrap(module, src.get("type")) if module else None
        if source is None or not source.has_probe():
            continue
        device = src.get("device", "")
        try:
            signal_map[device] = source.probe_signal(src)
        except Exception as e:
            signal_map[device] = ("error", f"probe_signal raised: {e}")
    return signal_map

# =========================================================================
# 3B. DEPENDENCY WHITELISTING & AUTO-INSTALL
# =========================================================================
# Sources only ever *declare* the apt packages they need via
# REQUIRED_PACKAGES (see the SOURCE PLUGIN CONTRACT above) -- they never run
# an install command themselves. bot.py is the sole thing that ever invokes
# the package manager, and only for names that already appear in the
# admin-maintained PACKAGE_ALLOWLIST_FILE. A declared package that ISN'T on
# the allowlist is never installed automatically; it's only logged and,
# if DEPENDENCY_WEBHOOK_URL is configured, POSTed there for an admin to
# review and (if appropriate) add to the allowlist. This keeps the "drop a
# .py file into sources/" workflow from ever silently escalating into
# "run arbitrary commands as root in a privileged container".
#
# This assumes the Debian/apt tooling already baked into this project's own
# Dockerfile (python:3.11-slim); PACKAGE_MANAGER_*_CMD can be overridden via
# environment variables for a different base image, but this integration
# has only been validated against apt/dpkg.
PACKAGE_NAME_PATTERN = re.compile(r'^[a-zA-Z0-9][a-zA-Z0-9+.\-]*$')


def load_package_allowlist():
    """Reads the admin-maintained JSON allowlist of package names bot.py is
    permitted to auto-install on a source's behalf. If it doesn't exist yet
    (first boot, or a fresh data volume), seeds it from the checked-in
    package_allowlist.example.json template so editing that file before
    first boot actually takes effect; falls back to the small hardcoded
    DEFAULT_PACKAGE_ALLOWLIST (this project's own Dockerfile packages) if
    the template is missing or unreadable, purely so a fresh deployment
    isn't reporting its own built-in sources as "unknown" on first boot."""
    if not os.path.exists(PACKAGE_ALLOWLIST_FILE):
        seed = DEFAULT_PACKAGE_ALLOWLIST
        if os.path.exists(PACKAGE_ALLOWLIST_TEMPLATE):
            try:
                with open(PACKAGE_ALLOWLIST_TEMPLATE, 'r') as f:
                    template_data = json.load(f)
                if isinstance(template_data, list) and all(isinstance(p, str) for p in template_data):
                    seed = template_data
                else:
                    print(f"⚠️ [Dependency Guard] {PACKAGE_ALLOWLIST_TEMPLATE} isn't a JSON list of strings, using the built-in default instead.")
            except Exception as e:
                print(f"⚠️ [Dependency Guard] Failed reading {PACKAGE_ALLOWLIST_TEMPLATE}, using the built-in default instead: {e}")
        try:
            os.makedirs(os.path.dirname(PACKAGE_ALLOWLIST_FILE), exist_ok=True)
            with open(PACKAGE_ALLOWLIST_FILE, 'w') as f:
                json.dump(seed, f, indent=4)
            print(f"📁 [Dependency Guard] Seeded a new package allowlist at {PACKAGE_ALLOWLIST_FILE}.")
        except Exception as e:
            print(f"⚠️ [Dependency Guard] Failed to seed package allowlist, using it in-memory only for this run: {e}")
            return {pkg for pkg in seed if isinstance(pkg, str) and PACKAGE_NAME_PATTERN.match(pkg)}

    try:
        with open(PACKAGE_ALLOWLIST_FILE, 'r') as f:
            data = json.load(f)
        return {pkg for pkg in data if isinstance(pkg, str) and PACKAGE_NAME_PATTERN.match(pkg)}
    except Exception as e:
        print(f"⚠️ [Dependency Guard] Failed reading package allowlist, treating it as empty: {e}")
        return set()


def collect_required_packages(modules):
    """Gathers every loaded source module's declared REQUIRED_PACKAGES.
    Purely reads a plain list-of-strings attribute -- nothing here executes
    anything on behalf of a source. Returns {package_name: {source_type, ...}}
    so callers can report which source(s) asked for a given package. A
    malformed declaration only drops that one source's request; it doesn't
    affect any other source."""
    requested = {}
    for source_type, module in modules.items():
        declared = SourceFactory.wrap(module, source_type).required_packages
        if not isinstance(declared, (list, tuple)):
            print(f"⚠️ [Dependency Guard] Source '{source_type}' has a malformed REQUIRED_PACKAGES (not a list), ignoring it.")
            continue
        for pkg in declared:
            if not isinstance(pkg, str) or not PACKAGE_NAME_PATTERN.match(pkg):
                print(f"⚠️ [Dependency Guard] Source '{source_type}' declared an invalid package name {pkg!r}, ignoring it.")
                continue
            requested.setdefault(pkg, set()).add(source_type)
    return requested


def is_package_installed(package: str) -> bool:
    """Cheap local check so a repeat boot doesn't re-run apt-get for
    packages that are already present."""
    try:
        result = subprocess.run(PACKAGE_MANAGER_CHECK_CMD + [package], capture_output=True, timeout=10)
        return result.returncode == 0
    except Exception:
        return False


def install_package(package: str) -> bool:
    """Installs a single already-whitelisted package. Returns True on
    success. A failure here only affects the source(s) that need this
    particular package -- it's caught and reported, never raised."""
    try:
        subprocess.run(PACKAGE_MANAGER_UPDATE_CMD, capture_output=True, timeout=120)
        result = subprocess.run(PACKAGE_MANAGER_INSTALL_CMD + [package], capture_output=True, timeout=300)
        if result.returncode != 0:
            stderr_text = result.stderr.decode(errors="ignore").strip()
            last_line = stderr_text.splitlines()[-1] if stderr_text else f"exit code {result.returncode}"
            print(f"❌ [Dependency Guard] Failed installing '{package}': {last_line}")
            return False
        print(f"✅ [Dependency Guard] Installed '{package}'.")
        return True
    except Exception as e:
        print(f"❌ [Dependency Guard] Exception installing '{package}': {e}")
        return False


def report_missing_dependency(package: str, source_types):
    """Logs, and if DEPENDENCY_WEBHOOK_URL is configured, POSTs a notice
    about a package that some loaded source wants but that isn't on the
    allowlist yet -- for an admin to review and decide whether to add it."""
    sources_list = ", ".join(sorted(source_types))
    message = (
        f"⚠️ Unwhitelisted package requested: `{package}` "
        f"(needed by source(s): {sources_list}). "
        f"Add it to `{os.path.basename(PACKAGE_ALLOWLIST_FILE)}` to allow auto-install."
    )
    print(f"⚠️ [Dependency Guard] {message}")

    if not DEPENDENCY_WEBHOOK_URL:
        return

    try:
        import urllib.request
        payload = json.dumps({"content": message}).encode("utf-8")
        req = urllib.request.Request(
            DEPENDENCY_WEBHOOK_URL, data=payload,
            headers={"Content-Type": "application/json"}, method="POST"
        )
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        print(f"⚠️ [Dependency Guard] Failed posting to the dependency webhook: {e}")


def ensure_source_dependencies_installed(modules=None):
    """Cross-checks every loaded source's declared REQUIRED_PACKAGES against
    the admin-maintained allowlist. Whitelisted-and-missing packages are
    installed; anything not on the allowlist is only logged and (if
    configured) reported to DEPENDENCY_WEBHOOK_URL -- it is never installed
    automatically. One package failing to install, or one source declaring
    a bad package list, only affects that package/source; every other
    package is still processed."""
    if modules is None:
        modules = load_source_modules()

    requested = collect_required_packages(modules)
    if not requested:
        return

    allowlist = load_package_allowlist()

    for package, source_types in requested.items():
        if is_package_installed(package):
            continue

        if package in allowlist:
            print(f"📦 [Dependency Guard] '{package}' is whitelisted and missing, installing for source(s): {', '.join(sorted(source_types))}...")
            install_package(package)
        else:
            report_missing_dependency(package, source_types)

# =========================================================================
# 4. BROADCAST CORE PIPELINE HANDLERS
# =========================================================================
class FifoPCMReader:
    """File-like FIFO reader whose read() and close() can never block for long.

    Why this exists: the previous implementation was a plain
    ``open(FIFO_PIPE, "rb")`` (a BufferedReader). discord.py's AudioPlayer
    thread calls ``.read(3840)`` on it every 20ms, and a BufferedReader holds
    an internal lock for the whole duration of a read. If the capture pipeline
    has been killed (``/stream off``, ``/stream restart``, a source swap, or a
    crashed rtl_fm/ffmpeg), the FIFO is empty but never hits EOF (because
    PIPE_WRITE_HANDLE is a permanent writer), so that read blocks forever
    *holding the lock*. Calling ``.close()`` from the asyncio event-loop thread
    then needs that same lock and deadlocks the loop -- which is exactly the
    "voice heartbeat blocked for more than N seconds" traceback ending in
    close_fifo_reader().

    This class opens the FIFO O_NONBLOCK and waits in short select() slices,
    re-checking a closed flag each time, so:
      * read() always returns within ~POLL_INTERVAL of close() being called, and
      * close() only has to wait that long (and normally doesn't wait at all).
    On underrun (no data yet) read() returns zero-filled silence instead of a
    short read, because PCMAudio treats any short read as end-of-stream.
    """
    POLL_INTERVAL = 0.02

    def __init__(self, path: str):
        self._fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        self._closed = False
        self._lock = threading.Lock()  # guards the fd against close-during-read
        self.underrun_frames = 0       # consecutive frames that were 100% padding (no real data)
        self.underrun_warned = False

    @property
    def closed(self) -> bool:
        return self._closed

    def read(self, n: int = -1) -> bytes:
        if n is None or n < 0:
            n = 3840  # one 20ms s16le/48kHz/stereo frame
        buf = bytearray()
        deadline = time.monotonic() + self.POLL_INTERVAL
        while len(buf) < n and not self._closed:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            with self._lock:
                if self._closed:
                    break
                try:
                    ready, _, _ = select.select([self._fd], [], [], min(remaining, self.POLL_INTERVAL))
                    if not ready:
                        continue
                    chunk = os.read(self._fd, n - len(buf))
                except (BlockingIOError, InterruptedError):
                    continue
                except OSError:
                    break
            if chunk:
                buf.extend(chunk)
        if self._closed and not buf:
            return b""  # real end-of-stream: tells PCMAudio/AudioPlayer to stop
        metrics.fifo_frame("silence" if not buf else ("audio" if len(buf) >= n else "padded"))
        if not buf:
            self.underrun_frames += 1
            if (not self.underrun_warned
                    and self.underrun_frames * 0.02 >= UNDERRUN_WARN_SECONDS):
                self.underrun_warned = True
                metrics.fifo_underrun_warning()
                log.warning("FIFO has produced only silence for %.0fs - the capture pipeline "
                            "is not writing audio (see %s)", UNDERRUN_WARN_SECONDS, CAPTURE_LOG_FILE)
        else:
            if self.underrun_warned:
                log.info("FIFO audio resumed after underrun")
            self.underrun_frames = 0
            self.underrun_warned = False
        if len(buf) < n:
            buf.extend(b"\x00" * (n - len(buf)))  # underrun -> silence, keeps the player alive
        return bytes(buf)

    def close(self) -> None:
        self._closed = True
        with self._lock:  # waits at most one POLL_INTERVAL for an in-flight read
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None

def close_fifo_reader():
    """Explicitly, synchronously closes the current FIFO read handle (if any).

    discord.PCMAudio doesn't close the stream you hand it on cleanup() --
    reasonably, since callers might want to reuse/manage it themselves -- so
    without this, the old file handle only goes away once CPython's
    refcounting GC gets around to collecting the torn-down AudioPlayer
    thread and its whole source chain (PCMVolumeTransformer -> PCMAudio ->
    file object). That's not just an eventual-fd-leak risk: vc.stop() only
    *signals* the AudioPlayer thread to end (self._end.set()) and returns
    immediately -- the thread's own teardown (which is what would drop that
    last reference) happens asynchronously in the background. If
    execute_stream_pipeline() immediately opens a *new* reader and calls
    vc.play() again (exactly what /stream restart does), there's a real
    window where two readers are attached to the same FIFO at once, and
    POSIX doesn't guarantee a FIFO's bytes go to any particular reader when
    there's more than one -- audio could get split between the old and new
    reader instead of the new one getting a clean stream. Closing the old
    handle deterministically, synchronously, before opening a new one closes
    that window entirely.
    """
    if bot.fifo_reader is not None:
        try:
            bot.fifo_reader.close()
        except Exception:
            pass
        bot.fifo_reader = None

def stop_active_hardware_process():
    """Explicitly terminates all running hardware pipeline process layers completely.

    NOTE: our pipeline_templates are shell strings joined with `|` (e.g.
    "rtl_fm ... | ffmpeg ... >> {fifo_pipe}"). Because they're launched with
    shell=True, the Popen object we hold is a handle to the *shell*, not to
    rtl_fm/sox/ffmpeg themselves. Since there's a pipe involved, the shell
    can't exec() directly into one command -- it forks children for each
    stage and waits on them. Calling proc.terminate()/kill() only signals
    that shell wrapper; the forked children get orphaned and keep running,
    continuing to write audio into the shared FIFO. That's what caused the
    "previous station still playing" / interlaced-audio bug when swapping
    sources or frequencies.

    Fix: spawn_hardware_capture_stream() starts the shell in its own process
    group (start_new_session=True). Here we signal the whole group with
    os.killpg(), which reaches the shell AND every child it forked.
    """
    bot.expected_pipeline_running = False  # deliberate stop: watchdog must not "recover" it
    for proc_attr in ['ffmpeg_process', 'sox_process', 'hardware_process']:
        proc = getattr(bot, proc_attr)
        if proc is not None:
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGTERM)
                proc.wait(timeout=1.0)
            except Exception:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    proc.wait(timeout=1.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            setattr(bot, proc_attr, None)

def spawn_hardware_capture_stream(active_source):
    """Asks the source module that owns this instance's type for the shell
    pipeline to run, then spawns it. bot.py never constructs a pipeline
    itself -- it only ever forwards to build_command() on the relevant
    source module, so it has no knowledge of any particular source's
    hardware or tooling.

    If the resolved source is the built-in emergency fallback (no source
    module owns it), or the owning module can't be loaded / raises while
    building the command, we fall back to the same tiny built-in tone so a
    broken or removed source degrades gracefully instead of leaving the
    pipeline silently dead.
    """
    global CURRENT_TUNED_CHANNEL
    s_type = active_source["type"]
    bot.last_active_source = active_source

    stop_active_hardware_process()

    compiled_pipeline = None
    fallback_reason = None
    if s_type != BUILTIN_FALLBACK_TYPE:
        modules = load_source_modules()
        module = modules.get(s_type)
        if module is None:
            fallback_reason = "source_unavailable"
            print(f"⚠️ [Pipeline Lock] Source '{s_type}' is no longer available (file removed or failed to load). Falling back to the built-in tone.")
        else:
            try:
                compiled_pipeline = SourceFactory.wrap(module, s_type).build_command(
                    active_source, frequency=CURRENT_TUNED_CHANNEL, fifo_pipe=FIFO_PIPE
                )
            except Exception as e:
                fallback_reason = "build_failed"
                print(f"⚠️ [Pipeline Lock] Source '{s_type}' raised while building its pipeline, falling back to the built-in tone: {e}")

    if not compiled_pipeline:
        compiled_pipeline = _builtin_fallback_command(FIFO_PIPE)
        if s_type != BUILTIN_FALLBACK_TYPE:
            metrics.pipeline_fallback(fallback_reason or "empty_command")

    # stderr goes to CAPTURE_LOG_FILE instead of DEVNULL: a dead rtl_fm/sox/
    # ffmpeg stage used to be completely invisible, because the FIFO reader
    # pads an empty pipe with silence and the player keeps "playing".
    try:
        os.makedirs(os.path.dirname(CAPTURE_LOG_FILE), exist_ok=True)
        err_target = open(CAPTURE_LOG_FILE, "ab")
        err_target.write(f"\n--- {datetime.now().isoformat()} spawn {s_type}: {compiled_pipeline}\n".encode())
        err_target.flush()
    except Exception:
        err_target = subprocess.DEVNULL
    log.info("Spawning capture pipeline for %s: %s", s_type, compiled_pipeline)
    bot.hardware_process = subprocess.Popen(
        compiled_pipeline,
        shell=True,
        stdout=subprocess.DEVNULL,
        stderr=err_target,
        start_new_session=True,  # own process group, so stop_active_hardware_process() can killpg() every stage of the shell pipeline
    )
    if err_target is not subprocess.DEVNULL:
        err_target.close()  # child has its own dup of the fd
    bot.expected_pipeline_running = True
    metrics.pipeline_spawned(s_type)


def _capture_log_tail(lines: int = 15) -> str:
    try:
        with open(CAPTURE_LOG_FILE, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 4096))
            return "\n".join(f.read().decode(errors="replace").splitlines()[-lines:])
    except Exception:
        return "(capture log unavailable)"

async def pipeline_watchdog():
    """Surfaces the silent-failure modes: (1) capture pipeline exited while it
    should be running -> log exit code + stderr tail and auto-restart with a
    cap; (2) voice client connected but nothing playing -> log it."""
    await bot.wait_until_ready()
    while not bot.is_closed():
        await asyncio.sleep(WATCHDOG_INTERVAL)
        try:
            proc = bot.hardware_process
            if bot.expected_pipeline_running and proc is not None and proc.poll() is not None:
                log.error("Capture pipeline exited unexpectedly (code %s). Last stderr:\n%s",
                          proc.returncode, _capture_log_tail())
                metrics.pipeline_unexpected_exit((bot.last_active_source or {}).get("type"))
                if bot.last_active_source and bot.watchdog_restarts < WATCHDOG_MAX_RESTARTS:
                    bot.watchdog_restarts += 1
                    metrics.watchdog_restart()
                    log.warning("Watchdog restarting pipeline (attempt %d/%d)",
                                bot.watchdog_restarts, WATCHDOG_MAX_RESTARTS)
                    await asyncio.to_thread(spawn_hardware_capture_stream, bot.last_active_source)
                else:
                    bot.expected_pipeline_running = False
                    metrics.watchdog_giveup()
                    log.error("Watchdog giving up on capture pipeline.")
            elif bot.expected_pipeline_running and proc is not None:
                bot.watchdog_restarts = 0
            for vc in list(bot.voice_clients):
                conn = getattr(vc, "_connection", None)
                if conn is not None and vc.is_connected() and getattr(conn, "dave_protocol_version", 0) \
                        and not getattr(conn, "can_encrypt", True):
                    since = bot.dave_not_ready_since.setdefault(vc.guild.id, time.monotonic())
                    if time.monotonic() - since >= DAVE_STUCK_SECONDS and vc.guild.id not in bot.dave_reinit_tried:
                        log.error("DAVE stuck; session state: %s", _dave_session_diag(conn))
                        bot.dave_reinit_tried.add(vc.guild.id)
                        metrics.dave_stuck()
                        log.error("DAVE E2EE session not ready %.0fs after connect (protocol v%s): audio is being "
                                  "sent UNENCRYPTED and Discord clients will drop it. Re-initializing the DAVE "
                                  "session once if DAVE_AUTO_REINIT=1. Set LOG_LEVEL=DEBUG for MLS details; consider changing the "
                                  "davey/discord.py versions.", DAVE_STUCK_SECONDS, conn.dave_protocol_version)
                        try:
                            if DAVE_AUTO_REINIT:
                                await conn.reinit_dave_session()
                        except Exception as e:
                            log.error("DAVE re-init failed: %r", e)
                else:
                    bot.dave_not_ready_since.pop(vc.guild.id, None)
                    bot.dave_reinit_tried.discard(vc.guild.id)
                if bot.expected_pipeline_running and vc.is_connected() and not vc.is_playing() and not vc.is_paused():
                    log.error("Voice client connected to %s but not playing; use /%s restart",
                              getattr(vc.channel, "name", "?"), COMMAND_NAME)
        except Exception as e:
            log.exception("Watchdog iteration failed: %r", e)

def resolve_active_source(detected_sources, target_source_type, target_device=None):
    """Resolves a specific hardware entry from the cache.

    A source `type` (e.g. "alsa") can fan out into several distinct hardware
    entries that only differ by `device` (e.g. plughw:0,0 vs plughw:3,0). Matching
    on `type` alone always returns the *first* entry with that type, silently
    collapsing every USB microphone selection onto mic 0. We match on the
    (type, device) pair first, and only fall back to a type-only match when no
    device was specified (or the previously-selected device is no longer present).
    """
    active_source = None
    if target_device is not None:
        active_source = next(
            (s for s in detected_sources
             if s["type"] == target_source_type and s.get("device") == target_device),
            None
        )
    if active_source is None:
        active_source = next((s for s in detected_sources if s["type"] == target_source_type), None)
    if active_source is None:
        active_source = detected_sources[0] if detected_sources else dict(BUILTIN_FALLBACK_SOURCE)
    return active_source

async def wait_for_pipeline_ready(timeout: float = 0.4) -> bool:
    """Waits for the freshly spawned capture pipeline to have its first bytes
    sitting in the FIFO, instead of blindly sleeping a fixed duration
    regardless of how fast (or slow) that particular source actually is to
    start producing audio. Returns as soon as data is available, or after
    `timeout` seconds if the pipeline is still slow to start -- playback
    will pick up audio whenever it actually arrives either way, so this is
    a latency optimization, not a correctness gate.

    Checks GLOBAL_FIFO_FD (the permanently-open keep-alive descriptor) via
    select() rather than opening a new fd -- select() only asks the kernel
    "is there unconsumed data queued", it never reads/consumes any bytes
    itself, so this doesn't race with or steal data from the real reader
    that vc.play() attaches moments later.
    """
    try:
        readable, _, _ = await asyncio.to_thread(select.select, [GLOBAL_FIFO_FD], [], [], timeout)
        return bool(readable)
    except Exception:
        return False

async def execute_stream_pipeline(interaction: discord.Interaction, channel: discord.VoiceChannel,
                                   force_source_type: str = None, force_device: str = None):
    """Binds the voice client loop to our continuous filesystem FIFO stream handle, using string keys."""
    global CURRENT_TUNED_CHANNEL, CURRENT_VOLUME_LEVEL
    target_source_type = "test_signal"
    target_device = None

    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, 'r') as f:
                saved_data = json.load(f)
            if "selected_source" in saved_data:
                target_source_type = saved_data["selected_source"]
            target_device = saved_data.get("selected_device")
            if "tuned_frequency" in saved_data:
                CURRENT_TUNED_CHANNEL = saved_data["tuned_frequency"]
            if "volume_level" in saved_data:
                CURRENT_VOLUME_LEVEL = saved_data["volume_level"]
        except Exception:
            pass

    if force_source_type is not None:
        target_source_type = force_source_type
        target_device = force_device

    if not os.path.exists(SOURCES_CACHE_FILE):
        await asyncio.to_thread(discover_hardware_profile)

    try:
        with open(SOURCES_CACHE_FILE, 'r') as f:
            detected_sources = json.load(f)

        active_source = resolve_active_source(detected_sources, target_source_type, target_device)
    except Exception:
        await interaction.followup.send("❌ Data engine error. Rebuild profiles using `/stream input` with no index.")
        return

    try:
        vc = interaction.guild.voice_client or await channel.connect()

        # spawn_hardware_capture_stream() calls stop_active_hardware_process()
        # internally, which can block for up to ~2s (SIGTERM wait, then
        # SIGKILL wait) per already-running process it has to tear down.
        # Run the whole thing off the event loop so a slow teardown doesn't
        # stall the Discord gateway heartbeat / every other guild's commands
        # for that long -- see memory/02-blocking-subprocess-calls-in-event-loop.md.
        await asyncio.to_thread(spawn_hardware_capture_stream, active_source)
        await wait_for_pipeline_ready(timeout=0.4)

        if not vc.is_playing():
            # Every source's build_command() already writes raw s16le/48kHz/
            # stereo PCM into FIFO_PIPE (that's the plugin contract) -- so
            # there's no format conversion left to do here at all. Reading
            # it with discord.PCMAudio (a plain buffered file read) lets
            # discord.py's own libopus bindings encode it directly, instead
            # of spawning a second ffmpeg process whose only job would be
            # relaying identical-format PCM back out unchanged. A plain
            # open(..., "rb") is a BufferedReader, whose .read(n) blocks
            # until it actually has n bytes (or hits real EOF) rather than
            # returning short reads -- and real EOF never happens here since
            # PIPE_WRITE_HANDLE keeps a permanent writer on the FIFO.
            #
            # close_fifo_reader() first: vc.stop() (e.g. from /stream restart)
            # only signals the old AudioPlayer thread to end and returns
            # immediately, it doesn't wait for that thread to actually tear
            # down and drop its reference to the old reader. Without an
            # explicit close here, both the old and new reader could briefly
            # be attached to the FIFO at once, and POSIX doesn't guarantee
            # which reader gets which bytes when more than one is attached.
            close_fifo_reader()
            fifo_reader = FifoPCMReader(FIFO_PIPE)
            bot.fifo_reader = fifo_reader
            audio_stream = discord.PCMAudio(fifo_reader)
            transformer = discord.PCMVolumeTransformer(audio_stream, volume=CURRENT_VOLUME_LEVEL)
            def _on_playback_end(error):
                if error:
                    log.error("Voice playback ended with error: %r", error)
                else:
                    log.warning("Voice playback ended (no error)")
            vc.play(transformer, after=_on_playback_end)

        save_stream_state(interaction.guild.id, channel.id, active_source["type"],
                           selected_device=active_source.get("device"), is_active=True)
        await interaction.followup.send(f"🎙️ Connected! Stream type: **{active_source['description']}**.")
    except Exception as e:
        await interaction.followup.send(f"❌ Failed initializing device link pipeline: {e}")

@radio_group.command(name="on", description="Initialize the active hardware pipeline stream loop")
async def start(interaction: discord.Interaction):
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message("You must be in a voice channel to start streaming!", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    await execute_stream_pipeline(interaction, interaction.user.voice.channel)
@radio_group.command(name="off", description="Terminate audio capture channels and disconnect voice maps")
async def stop(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if not vc:
        await interaction.response.send_message("I am not currently connected to a voice channel.", ephemeral=True)
        return

    guild_id = interaction.guild.id
    if guild_id in bot.sleep_tasks:
        bot.sleep_tasks[guild_id].cancel()
        del bot.sleep_tasks[guild_id]

    # See memory/02-blocking-subprocess-calls-in-event-loop.md -- this can
    # block for up to ~2s tearing down processes; run it off the event loop.
    await asyncio.to_thread(stop_active_hardware_process)
    if vc.is_playing() or vc.is_paused():
        vc.stop()
    # Belt and braces: never let a close touch the event loop thread.
    await asyncio.to_thread(close_fifo_reader)
    clear_stream_state()

    await vc.disconnect()
    await interaction.response.send_message("🛑 Audio pipeline disconnected and device loops flushed.")

@radio_group.command(name="restart", description="Power-cycle the active hardware pipeline without leaving the voice channel")
async def restart(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if not vc or not vc.is_connected():
        await interaction.response.send_message("I'm not currently connected to a voice channel. Use `/stream on` instead.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    # Kill the underlying capture pipeline (ffmpeg/rtl_fm/sox and any orphaned
    # children via killpg -- see stop_active_hardware_process) but deliberately
    # leave the voice connection itself alone, so listeners aren't kicked out
    # of the channel for what's meant to be a quick pipeline bounce.
    # See memory/02-blocking-subprocess-calls-in-event-loop.md -- this can
    # block for up to ~2s tearing down processes; run it off the event loop.
    await asyncio.to_thread(stop_active_hardware_process)
    if vc.is_playing() or vc.is_paused():
        vc.stop()

    # execute_stream_pipeline re-reads the last saved source/device/frequency
    # from STATE_FILE and re-spawns the hardware process against the voice
    # client we already hold, so this resumes the same station rather than
    # falling back to the test signal.
    await execute_stream_pipeline(interaction, vc.channel)

@radio_group.command(name="volume", description="Scale the volume parameters of the live stream transformer")
async def volume(interaction: discord.Interaction, percentage: int):
    global CURRENT_VOLUME_LEVEL
    vc = interaction.guild.voice_client
    if not vc or not vc.is_connected():
        await interaction.response.send_message("The bot is not currently streaming!", ephemeral=True)
        return

    if not vc.source or not hasattr(vc.source, "volume"):
        await interaction.response.send_message("Volume control wrapper not ready on this stream layout.", ephemeral=True)
        return

    target_volume = max(0.0, min(float(percentage) / 100.0, 2.0))
    vc.source.volume = target_volume
    CURRENT_VOLUME_LEVEL = target_volume

    current_source_type = "test_signal"
    current_device = None
    try:
        if os.path.exists(STATE_FILE):
            with open(STATE_FILE, 'r') as f:
                saved_data = json.load(f)
            current_source_type = saved_data.get("selected_source", "test_signal")
            current_device = saved_data.get("selected_device")
    except Exception: pass

    save_stream_state(interaction.guild.id, vc.channel.id, current_source_type,
                       selected_device=current_device, is_active=True)
    await interaction.response.send_message(f"🔊 Dynamic playback volume adjusted and saved to **{percentage}%**.")


def _dave_session_diag(conn) -> dict:
    """Raw davey session internals (discord.py's can_encrypt is just ready+version)."""
    out = {}
    sess = getattr(conn, "dave_session", None)
    if sess is None:
        return {"dave_session": None}
    def grab(name, fn):
        try:
            out[name] = fn()
        except Exception as e:
            out[name] = f"err:{e!r}"
    grab("dave_status", lambda: str(sess.status))
    grab("dave_ready", lambda: sess.ready)
    grab("dave_session_can_encrypt", lambda: sess.can_encrypt)
    grab("dave_epoch", lambda: sess.epoch)
    grab("dave_user_ids", lambda: list(sess.get_user_ids()))
    grab("dave_own_leaf", lambda: sess.own_leaf_index)
    grab("dave_enc_stats", lambda: str(sess.get_encryption_stats()))
    grab("dave_pending_transitions", lambda: dict(conn.dave_pending_transitions))
    return out

def _voice_diag_sync_snapshot(vc) -> dict:
    conn = getattr(vc, "_connection", None)
    src = getattr(vc, "source", None)
    r = bot.fifo_reader
    return {
        "connected": vc.is_connected(), "playing": vc.is_playing(), "paused": vc.is_paused(),
        "sequence": getattr(vc, "sequence", None), "timestamp": getattr(vc, "timestamp", None),
        "latency_ms": round(vc.latency * 1000, 1) if vc.latency != float("inf") else None,
        "endpoint": getattr(vc, "endpoint", None),
        "dave_version": getattr(conn, "dave_protocol_version", None),
        "dave_can_encrypt": getattr(conn, "can_encrypt", None),
        "dave_downgraded": getattr(conn, "dave_downgraded", None),
        **_dave_session_diag(conn),
        "source": type(src).__name__ if src else None,
        "volume": getattr(src, "volume", None),
        "reader_open": bool(r and not r.closed),
        "underrun_frames": getattr(r, "underrun_frames", None),
        "pipeline_alive": bool(bot.hardware_process and bot.hardware_process.poll() is None),
    }

@radio_group.command(name="diag", description="Voice/pipeline diagnostics: is audio actually being sent?")
async def diag(interaction: discord.Interaction):
    vc = interaction.guild.voice_client
    if not vc:
        await interaction.response.send_message("Not connected to a voice channel.", ephemeral=True)
        return
    await interaction.response.defer(ephemeral=True)
    a = _voice_diag_sync_snapshot(vc)
    await asyncio.sleep(2.0)
    b = _voice_diag_sync_snapshot(vc)
    pkts = None
    if a["sequence"] is not None and b["sequence"] is not None:
        pkts = (b["sequence"] - a["sequence"]) % 65536
    b["packets_sent_in_2s"] = pkts
    b["expected_packets_in_2s"] = 100
    log.warning("DIAG %s", b)
    await interaction.followup.send("```\n" + "\n".join(f"{k}: {v}" for k, v in b.items()) + "\n```")

# =========================================================================
# 5. DEVICE CATALOG SELECTION & DYNAMIC TUNING COMMANDS
# =========================================================================
def _scan_and_probe_sources_sync():
    """Blocking helper: loads source modules exactly once, then runs both
    discovery and live-signal probing against that same load. Wrapped in a
    single asyncio.to_thread() call by callers so neither the (re)import of
    every sources/*.py file nor the per-card arecord probes ever block the
    event loop."""
    modules = load_source_modules()
    sources = discover_hardware_profile(modules=modules)
    signal_map = scan_sources_for_signal(sources, modules=modules)
    return sources, signal_map

@radio_group.command(name="input", description="List available sources (no index), or switch the active capture interface by catalog index")
@app_commands.describe(index="Catalog index to switch to. Omit this to re-scan and list all available sources instead.")
async def set_input(interaction: discord.Interaction, index: Optional[int] = None):
    if index is None:
        # ---- LIST MODE: re-scan hardware and display the catalog (formerly /stream list) ----
        await interaction.response.defer(ephemeral=False)
        sources, signal_map = await asyncio.to_thread(_scan_and_probe_sources_sync)

        response = "📡 **Available Hardware Capture Interfaces:**\n"
        visible_count = 0
        error_count = 0

        for idx, src in enumerate(sources):
            visible_count += 1
            device = src.get("device", "")
            line = f"`{idx}` : {src['description']}"
            if device in signal_map:
                status, detail = signal_map[device]
                if status == "signal":
                    line += f": 🟢 signal detected ({detail})"
                elif status == "silent":
                    line += f": ⚪ no signal ({detail})"
                elif status == "error":
                    line += f": 🟡 probe error: {detail}"
                    error_count += 1
            response += line + "\n"

        if visible_count == 0:
            response += "⚠️ *No physical audio hardware interfaces detected on this station. Falling back to internal system loops.*\n"
        elif error_count > 0:
            response += f"\n⚠️ *{error_count} probe(s) failed to get a real reading, treat those as unknown, not confirmed silent. See the error detail per line.*"
        response += "\n*Run `/stream input <index>` to switch to one of these sources.*"
        await interaction.followup.send(response)
        return

    # ---- SWITCH MODE: an index was supplied, so pick that source (formerly /stream input <index>) ----
    if not os.path.exists(SOURCES_CACHE_FILE):
        await interaction.response.send_message("❌ Error: Device catalog not initialized. Run `/stream input` with no index to scan first.", ephemeral=True)
        return

    try:
        with open(SOURCES_CACHE_FILE, 'r') as f:
            sources = json.load(f)
    except Exception:
        await interaction.response.send_message("❌ Error: Failed to evaluate source registry mapping rules on disk.", ephemeral=True)
        return

    if index < 0 or index >= len(sources):
        await interaction.response.send_message(f"❌ Error: Index must be a valid target between `0` and `{len(sources) - 1}`.", ephemeral=True)
        return

    target_source_type = sources[index]["type"]
    target_device = sources[index].get("device")
    vc = interaction.guild.voice_client
    guild_id = interaction.guild.id if vc else 0
    channel_id = vc.channel.id if vc else 0

    save_stream_state(guild_id, channel_id, target_source_type,
                       selected_device=target_device, is_active=(vc is not None))

    if vc and vc.is_connected():
        await interaction.response.defer(ephemeral=True)
        await execute_stream_pipeline(interaction, vc.channel, force_source_type=target_source_type,
                                       force_device=target_device)
    else:
        await interaction.response.send_message(f"✅ Target capture source locked to configuration file token: **{sources[index]['description']}**.")

@radio_group.command(name="deps", description="Re-check every loaded source's declared package dependencies against the allowlist")
async def check_deps(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    modules = load_source_modules()
    requested = collect_required_packages(modules)
    if not requested:
        await interaction.followup.send("📦 No loaded source currently declares any package dependencies.")
        return

    allowlist = await asyncio.to_thread(load_package_allowlist)
    lines = []
    for package, source_types in sorted(requested.items()):
        needed_by = ", ".join(sorted(source_types))
        already_installed = await asyncio.to_thread(is_package_installed, package)
        if already_installed:
            lines.append(f"✅ `{package}` already installed (needed by {needed_by})")
            continue

        if package in allowlist:
            installed_ok = await asyncio.to_thread(install_package, package)
            lines.append(f"{'✅ installed' if installed_ok else '❌ install failed'} `{package}` (needed by {needed_by})")
        else:
            await asyncio.to_thread(report_missing_dependency, package, source_types)
            lines.append(f"🚫 `{package}` not on the allowlist -- reported for review (needed by {needed_by})")

    await interaction.followup.send("📦 **Dependency check complete:**\n" + "\n".join(lines))

def _discover_probeable_sources_sync():
    """Blocking helper for auto_input(): one load_source_modules() call
    shared by both discovery and the probeable-sources filter below, instead
    of discover_hardware_profile() and this function each loading every
    source file from disk separately."""
    modules = load_source_modules()
    sources = discover_hardware_profile(modules=modules)
    probeable_sources = [
        s for s in sources
        if modules.get(s.get("type")) is not None
        and SourceFactory.wrap(modules[s["type"]], s.get("type")).has_probe()
    ]
    return modules, probeable_sources

def _find_live_source_sync(probeable_sources, modules):
    """Blocking helper for auto_input(): runs probe_signal() against each
    candidate in turn (stopping at the first live one) off the event loop --
    each probe is itself a blocking subprocess call (e.g. arecord)."""
    live_source = None
    probe_errors = []
    for src in probeable_sources:
        try:
            status, detail = SourceFactory.wrap(modules[src["type"]], src["type"]).probe_signal(src)
        except Exception as e:
            status, detail = ("error", f"probe_signal raised: {e}")
        if status == "signal":
            live_source = src
            break
        if status == "error":
            probe_errors.append(f"{src['device']}: {detail}")
    return live_source, probe_errors

@radio_group.command(name="auto", description="Auto-detect and connect to whichever USB microphone is receiving live signal")
async def auto_input(interaction: discord.Interaction):
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message("You must be in a voice channel to auto-detect and start streaming!", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=False)

    modules, probeable_sources = await asyncio.to_thread(_discover_probeable_sources_sync)

    if not probeable_sources:
        await interaction.followup.send("⚠️ No probeable input interfaces detected to scan.")
        return

    await interaction.followup.send(f"🔎 Probing {len(probeable_sources)} interface(s) for live signal...")

    live_source, probe_errors = await asyncio.to_thread(_find_live_source_sync, probeable_sources, modules)

    if live_source is None:
        msg = "⚪ No live signal detected on any USB microphone. Leaving current source unchanged."
        if probe_errors:
            msg += "\n⚠️ Some probes couldn't get a real reading (treat as unknown, not silent):\n" + "\n".join(probe_errors)
        await interaction.followup.send(msg)
        return

    channel = interaction.user.voice.channel
    fake_followup = interaction.followup

    class AutoInteractionProxy:
        """Reuses execute_stream_pipeline's followup.send without deferring twice."""
        def __init__(self, guild, followup):
            self.guild = guild
            self.followup = followup

    proxy = AutoInteractionProxy(interaction.guild, fake_followup)
    await execute_stream_pipeline(proxy, channel, force_source_type=live_source["type"],
                                   force_device=live_source["device"])

@radio_group.command(name="channel", description="Tune the receiver, or scan a band for clear channels ('scan' or 'scan <start>-<end>' in MHz)")
async def tune_channel(interaction: discord.Interaction, frequency: str):
    global CURRENT_TUNED_CHANNEL

    # Just a lightweight "does this look like a scan request at all" check --
    # the actual parsing (which needs the active source's own MHz defaults)
    # happens inside handle_channel_scan_request, after we know whether the
    # active source even supports scanning.
    if re.match(r'^\s*scan(\s|$)', frequency.strip().lower()):
        await handle_channel_scan_request(interaction, frequency)
        return

    clean_freq = frequency.strip().upper()

    if clean_freq.isdigit() or re.match(r'^\d+\.\d+$', clean_freq):
        clean_freq += "M"

    if not re.match(r'^\d+(\.\d+)?[MK]?$', clean_freq):
        await interaction.response.send_message("⚠️ Invalid format syntax profile. Try layout parameters like `94.9M`, `118.1M`, or `162.4M`.", ephemeral=True)
        return

    CURRENT_TUNED_CHANNEL = clean_freq
    vc = interaction.guild.voice_client

    if vc and vc.is_connected():
        await interaction.response.defer(ephemeral=True)

        current_source_type = "test_signal"
        current_device = None
        try:
            if os.path.exists(STATE_FILE):
                with open(STATE_FILE, 'r') as f:
                    saved_data = json.load(f)
                current_source_type = saved_data.get("selected_source", "test_signal")
                current_device = saved_data.get("selected_device")
        except Exception:
            pass

        save_stream_state(interaction.guild.id, vc.channel.id, current_source_type,
                           selected_device=current_device, is_active=True)
        await execute_stream_pipeline(interaction, vc.channel, force_source_type=current_source_type,
                                       force_device=current_device)
    else:
        current_source_type = "test_signal"
        current_device = None
        if os.path.exists(STATE_FILE):
            try:
                with open(STATE_FILE, 'r') as f:
                    saved_data = json.load(f)
                current_source_type = saved_data.get("selected_source", "test_signal")
                current_device = saved_data.get("selected_device")
            except Exception: pass
        save_stream_state(0, 0, current_source_type, selected_device=current_device, is_active=False)
        await interaction.response.send_message(f"📡 Tuner frequency baseline channel set to **{clean_freq}** for next SDR stream run.")
# =========================================================================
# 6. TIMED OPERATION SCHEDULERS (SLEEP / WAKE ENGINE)
# =========================================================================
def parse_duration_to_seconds(duration_str: str) -> int:
    """Parses relative time codes or clean absolute AM/PM positional strings."""
    clean_str = duration_str.strip().lower()

    rel_match = re.match(r'^([\d.]+)\s*([smh])$', clean_str)
    if rel_match:
        val = float(rel_match.group(1))
        unit = rel_match.group(2)
        if unit == 's': return int(val)
        if unit == 'm': return int(val * 60)
        if unit == 'h': return int(val * 3600)

    abs_match = re.match(r'^(\d{1,2}):(\d{2})\s*(am|pm)?$', clean_str)
    if abs_match:
        target_hr = int(abs_match.group(1))
        target_mn = int(abs_match.group(2))
        period = abs_match.group(3)

        if period == 'pm' and target_hr < 12: target_hr += 12
        elif period == 'am' and target_hr == 12: target_hr = 0

        now = datetime.now()
        target_time = now.replace(hour=target_hr, minute=target_mn, second=0, microsecond=0)
        if target_time <= now:
            target_time += timedelta(days=1)
        return int((target_time - now).total_seconds())

    raise ValueError("Invalid time match profile formatting.")

async def sleep_timer_worker(guild_id: int, delay: int):
    await asyncio.sleep(delay)
    guild = bot.get_guild(guild_id)
    if guild and guild.voice_client:
        # See memory/02-blocking-subprocess-calls-in-event-loop.md -- this
        # can block for up to ~2s tearing down processes; run it off the
        # event loop (matters here too: sleep timers fire on a shared
        # background task, same event loop as everything else).
        await asyncio.to_thread(stop_active_hardware_process)
        clear_stream_state()
        await guild.voice_client.disconnect()
    if guild_id in bot.sleep_tasks:
        del bot.sleep_tasks[guild_id]

@radio_group.command(name="sleep", description="Establish an absolute timer target to step down device capture runs")
async def sleep(interaction: discord.Interaction, duration: str):
    vc = interaction.guild.voice_client
    if not vc:
        await interaction.response.send_message("The bot must be connected to a voice channel to set a sleep timer!", ephemeral=True)
        return

    try:
        seconds = parse_duration_to_seconds(duration)
    except ValueError:
        if any(char in duration.lower() for char in ['x', 'z', 'y']):
            await interaction.response.send_message("⚠️ Unrecognized duration unit. Please use seconds, minutes, or hours.", ephemeral=True)
        else:
            await interaction.response.send_message("⚠️ Invalid time string format. Try inputs like `30m`, `1.5h`, or `11:45pm`.", ephemeral=True)
        return

    guild_id = interaction.guild.id
    if guild_id in bot.sleep_tasks:
        bot.sleep_tasks[guild_id].cancel()

    task = asyncio.create_task(sleep_timer_worker(guild_id, seconds))
    bot.sleep_tasks[guild_id] = task
    await interaction.response.send_message(f"🌙 Sleep timer locked. Audio feeds drop out in **{duration}**.")

async def wake_timer_worker(guild_id: int, channel_id: int, delay: int):
    await asyncio.sleep(delay)
    channel = bot.get_channel(channel_id)
    if channel and isinstance(channel, discord.VoiceChannel):
        class WakeInteractionObject:
            def __init__(self, g, ch):
                self.guild = g
                self.user = discord.Object(id=0)
                self.user.voice = discord.Object(id=0)
                self.user.voice.channel = ch
                self.response = discord.Object(id=0)
            async def defer(self, ephemeral=True): pass
            class followup:
                @staticmethod
                async def send(content): print(f"📢 [Wake Scheduler] {content}")

        fake_interaction = WakeInteractionObject(channel.guild, channel)
        await execute_stream_pipeline(fake_interaction, channel)
    if guild_id in bot.wake_tasks:
        del bot.wake_tasks[guild_id]

@radio_group.command(name="wake", description="Automatically boot and run streams when tracking clocks hit boundaries")
async def wake(interaction: discord.Interaction, duration: str):
    if not interaction.user.voice or not interaction.user.voice.channel:
        await interaction.response.send_message("⚠️ You must be inside a voice channel when running this command so the bot knows where to connect!", ephemeral=True)
        return

    try:
        seconds = parse_duration_to_seconds(duration)
    except ValueError:
        await interaction.response.send_message("⚠️ Unrecognized wake duration unit. Use seconds, minutes, or hours.", ephemeral=True)
        return

    guild_id = interaction.guild.id
    channel_id = interaction.user.voice.channel.id

    if guild_id in bot.wake_tasks:
        bot.wake_tasks[guild_id].cancel()

    task = asyncio.create_task(wake_timer_worker(guild_id, channel_id, seconds))
    bot.wake_tasks[guild_id] = task
    await interaction.response.send_message(f"⏰ Wake timer initialized. Broadcasting starts automatically in **{duration}**.")

# =========================================================================
# 7. CRASH RECOVERY LIFECYCLES & STARTUP HOOKS
# =========================================================================
@bot.event
async def on_ready():
    global CURRENT_TUNED_CHANNEL, CURRENT_VOLUME_LEVEL
    print(f"🤖 Automated profile online. Logged in as: {bot.user.name}")

    if RECOVERY_MODE == "stay_disconnected":
        print("🔄 [Recovery] Stay disconnected policy enforced. Skipping historical trace loops.")
        return

    if not os.path.exists(STATE_FILE):
        print("🔄 [Recovery] Clean boot pipeline detected. No data traces saved to disk.")
        return

    try:
        with open(STATE_FILE, 'r') as f:
            data = json.load(f)

        if "tuned_frequency" in data:
            CURRENT_TUNED_CHANNEL = data["tuned_frequency"]
        if "volume_level" in data:
            CURRENT_VOLUME_LEVEL = data["volume_level"]

        current_source_type = data.get("selected_source", "test_signal")
        current_device = data.get("selected_device")

        if not data.get("is_active", True):
            print(f"🔄 [Recovery] Found dormant profile configuration parameters. Caching source token {current_source_type}, baseline {CURRENT_TUNED_CHANNEL} without auto-connecting.")
            return

        guild_id = data.get("guild_id")
        channel_id = data.get("channel_id")

        channel = bot.get_channel(channel_id)
        if not channel or not isinstance(channel, discord.VoiceChannel):
            print("🔄 [Recovery] Saved channel context is invalid or deleted. Wiping trace file mappings.")
            clear_stream_state()
            return

        print(f"🔄 [Recovery] Resuming broadcast on target channel map: {channel.name} using engine token: {current_source_type}")

        class SynthesizedInteraction:
            def __init__(self, g, ch):
                self.guild = g
                self.user = discord.Object(id=0)
                self.user.voice = discord.Object(id=0)
                self.user.voice.channel = ch
                self.response = discord.Object(id=0)
            async def defer(self, ephemeral=True): pass
            class followup:
                @staticmethod
                async def send(content): print(f"📢 [Recovery Notice] {content}")

        fake_interaction = SynthesizedInteraction(channel.guild, channel)
        await execute_stream_pipeline(fake_interaction, channel, force_source_type=current_source_type,
                                       force_device=current_device)
        print("🔄 [Recovery] State resume completed successfully.")
    except Exception as e:
        print(f"❌ [Recovery] Internal failure processing recovery routine payload: {e}")
        clear_stream_state()

# =========================================================================
# 8. GENERIC ACTION DISPATCH ("/stream channel scan")
# =========================================================================
# bot.py has no idea what a "scan" IS -- it only knows how to ask whichever
# source is currently active whether it advertises "scan_range" in its
# SUPPORTED_ACTIONS list (same shape as REQUIRED_PACKAGES), and if so, call
# its scan_range(start_hz, end_hz) function. The actual RF/FFT mechanics
# live in actions/scan_range.py, and any band-specific policy (which MHz
# range "scan" with no arguments defaults to, channel spacing, etc.) lives
# on the source module itself (see sources/sdr_radio.py). This keeps the
# "SOURCE PLUGIN CONTRACT" promise that bot.py never mentions a specific
# source by name.

def get_current_source_type():
    """Reads the currently selected source type out of STATE_FILE, the same
    way the tuning/streaming code paths above do. Defaults to "test_signal"
    if nothing has been selected yet or the file can't be read."""
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, 'r') as f:
                saved_data = json.load(f)
            return saved_data.get("selected_source", "test_signal")
        except Exception:
            pass
    return "test_signal"


def parse_scan_range(frequency_arg: str, default_start_mhz: float,
                      default_end_mhz: float, max_span_mhz: float):
    """Parses a '/stream channel' argument of 'scan' or 'scan <start>-<end>' (MHz)
    into a (start_hz, end_hz) tuple. Returns None if the argument isn't a scan
    request at all, so the caller falls through to normal single-frequency tuning.
    Raises ValueError on a malformed or out-of-bounds range.

    default_start_mhz/default_end_mhz/max_span_mhz are supplied by the
    caller (normally read off the active source module's own
    SCAN_DEFAULT_START_MHZ/SCAN_DEFAULT_END_MHZ/SCAN_MAX_SPAN_MHZ) since
    what counts as a sensible default band is source-specific policy, not
    something bot.py should hardcode."""
    clean = frequency_arg.strip().lower()
    match = re.match(r'^scan(?:\s+(\d+(?:\.\d+)?)\s*-\s*(\d+(?:\.\d+)?)\s*m?)?$', clean)
    if not match:
        return None

    if match.group(1) and match.group(2):
        start_mhz = float(match.group(1))
        end_mhz = float(match.group(2))
    else:
        start_mhz = default_start_mhz
        end_mhz = default_end_mhz

    if end_mhz <= start_mhz:
        raise ValueError("scan end frequency must be greater than the start frequency, e.g. `scan 88-108`")
    if (end_mhz - start_mhz) > max_span_mhz:
        raise ValueError(f"scan span is capped at {max_span_mhz:.0f}MHz per run, try narrowing the range")

    return (start_mhz * 1_000_000, end_mhz * 1_000_000)


async def handle_channel_scan_request(interaction: discord.Interaction, frequency_arg: str):
    """Entry point for a '/stream channel scan[...]' argument. Looks up
    whichever source is currently active, confirms it actually supports the
    "scan_range" action, and only then parses the argument/runs the scan --
    a source that doesn't support scanning gets a clear message instead of
    bot.py silently assuming RTL-SDR hardware is present."""
    current_source_type = get_current_source_type()
    modules = load_source_modules()
    active_module = modules.get(current_source_type)
    active_source = SourceFactory.wrap(active_module, current_source_type) if active_module else None

    scan_fn = active_source.get_action("scan_range") if active_source else None
    active_description = active_source.description if active_source else current_source_type
    if scan_fn is None:
        await interaction.response.send_message(
            f"❌ The active source (**{active_description}**) doesn't support frequency scanning. "
            f"Switch to an SDR source with `/stream input` first.",
            ephemeral=True
        )
        return

    try:
        policy = active_source.scan_policy()
        scan_range_hz = parse_scan_range(
            frequency_arg,
            default_start_mhz=policy.start_mhz,
            default_end_mhz=policy.end_mhz,
            max_span_mhz=policy.max_span_mhz,
        )
    except ValueError as e:
        await interaction.response.send_message(f"⚠️ {e}", ephemeral=True)
        return

    await execute_channel_scan(interaction, scan_range_hz, scan_fn, active_description=active_description)


async def execute_channel_scan(interaction: discord.Interaction, scan_range, scan_fn, active_description: str):
    """Command-facing wrapper: frees the hardware from any active pipeline,
    runs the active source's scan_fn off-thread, and posts the resulting
    channel catalog back to the channel. Has no idea what kind of hardware
    scan_fn actually talks to -- that's entirely the active source's
    business (and, in turn, whatever shared action module it delegates to)."""
    start_hz, end_hz = scan_range
    start_mhz = start_hz / 1_000_000
    end_mhz = end_hz / 1_000_000

    await interaction.response.defer(ephemeral=False)

    # Scanning needs exclusive access to the hardware. If a pipeline is
    # currently streaming from it, free it first rather than letting the
    # scan fail to claim the device partway through.
    was_streaming = bot.hardware_process is not None
    if was_streaming:
        # See memory/02-blocking-subprocess-calls-in-event-loop.md -- this
        # can block for up to ~2s tearing down processes; run it off the
        # event loop.
        await asyncio.to_thread(stop_active_hardware_process)
        await interaction.followup.send(f"⏸️ Pausing the active pipeline to free {active_description} for scanning...")

    await interaction.followup.send(
        f"🔎 Scanning **{start_mhz:.1f}MHz - {end_mhz:.1f}MHz** for clear channels "
        f"(this can take a little while)..."
    )

    try:
        catalog = await asyncio.to_thread(scan_fn, start_hz, end_hz)
    except Exception as e:
        await interaction.followup.send(f"❌ Scan failed: {e}")
        return

    if not catalog:
        response = f"📻 No channels above the noise floor detected between **{start_mhz:.1f}MHz** and **{end_mhz:.1f}MHz**.\n"
    else:
        response = f"📻 **Clear Channels Found ({start_mhz:.1f}MHz - {end_mhz:.1f}MHz):**\n"
        for entry in catalog:
            response += f"`{entry['frequency']}` : {entry['power_db']} dB\n"
        response += "\n*Run `/stream channel <frequency>` to tune to one of these.*\n"

    if was_streaming:
        response += "⚠️ *The pipeline that was running before this scan is now stopped. Use `/stream restart` or `/stream on` to resume it.*"

    # Discord caps messages at 2000 characters; split long catalogs across multiple sends.
    for chunk_start in range(0, len(response), 1900):
        await interaction.followup.send(response[chunk_start: chunk_start + 1900])

if __name__ == "__main__":
    # One-time, synchronous dependency pass before the bot connects: install
    # anything a loaded source needs that's already on the allowlist, and
    # report anything else for admin review. This runs before the event loop
    # starts (unlike discovery scans, which happen continuously while the
    # bot is live), so blocking here on apt-get is fine. Sources that pick
    # up a *new* dependency later (e.g. an admin drops in an updated file)
    # can be re-checked on demand with `/stream deps`.
    ensure_source_dependencies_installed()
    bot.run(DISCORD_TOKEN, log_level=getattr(logging, os.getenv('LOG_LEVEL', 'INFO').upper(), logging.INFO))

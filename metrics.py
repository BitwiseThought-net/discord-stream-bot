"""Prometheus metrics for the stream bot.

Design rules this module follows:

* **Metrics must never break the bot.** If ``prometheus_client`` isn't
  installed every function here is a silent no-op, and the HTTP server
  failing to bind (port already taken on the host network, say) is logged
  and ignored.
* **Two kinds of metric.**
    - *Event* metrics (counters/histograms) are incremented by small calls
      at the point something happens: a pipeline spawn, a watchdog restart,
      a FIFO frame, a finished slash command.
    - *State* metrics (is the pipeline alive? is voice connected? what's the
      volume?) are computed at scrape time by :class:`BotStateCollector`
      from a snapshot dict that bot.py supplies. Nothing has to remember to
      update them, so they can't drift out of sync with reality.
* **Bounded label cardinality.** Labels are only ever things from a small
  fixed set: command names, source types, guild ids/names, fallback reasons.
  Nothing user-supplied or unbounded (no usernames, no frequencies, no
  error text) is used as a label value.
"""

import logging
import math
import re
import time

log = logging.getLogger("streambot")

try:  # pragma: no cover - exercised by whichever environment runs the tests
    from prometheus_client import (
        CollectorRegistry, Counter, Gauge, Histogram, start_http_server,
        ProcessCollector, PlatformCollector, GCCollector,
    )
    from prometheus_client.core import GaugeMetricFamily
    AVAILABLE = True
except ImportError:  # pragma: no cover
    AVAILABLE = False

NAMESPACE = "streambot"
START_TIME = time.time()

COMMAND_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)
FIFO_FRAME_KINDS = ("audio", "padded", "silence")
FALLBACK_REASONS = ("source_unavailable", "build_failed", "empty_command")

_server_started = False


def parse_frequency_hz(text):
    """'94.9M' -> 94_900_000.0, '162.4K' -> 162_400.0, a bare number is
    taken as MHz (matching how /channel treats it). Returns None if it
    doesn't look like a frequency."""
    if not isinstance(text, str):
        return None
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([MmKk])?\s*$", text)
    if not m:
        return None
    value = float(m.group(1))
    unit = (m.group(2) or "M").upper()
    return value * (1_000_000 if unit == "M" else 1_000)


if AVAILABLE:
    REGISTRY = CollectorRegistry()
    # Standard process_* / python_* / gc metrics (CPU, RSS, open fds, start time).
    ProcessCollector(registry=REGISTRY)
    PlatformCollector(registry=REGISTRY)
    GCCollector(registry=REGISTRY)

    COMMANDS = Counter(
        f"{NAMESPACE}_commands_total", "Slash commands handled, by command and outcome.",
        ["command", "outcome"], registry=REGISTRY)
    COMMAND_DURATION = Histogram(
        f"{NAMESPACE}_command_duration_seconds", "Slash command handling time.",
        ["command"], buckets=COMMAND_BUCKETS, registry=REGISTRY)
    PIPELINE_SPAWNS = Counter(
        f"{NAMESPACE}_pipeline_spawns_total", "Capture pipelines launched, by source type.",
        ["source_type"], registry=REGISTRY)
    PIPELINE_FALLBACKS = Counter(
        f"{NAMESPACE}_pipeline_fallback_total",
        "Times the built-in fallback tone was used because the chosen source couldn't supply a pipeline.",
        ["reason"], registry=REGISTRY)
    PIPELINE_EXITS = Counter(
        f"{NAMESPACE}_pipeline_unexpected_exits_total",
        "Capture pipeline exited while it was supposed to be running.",
        ["source_type"], registry=REGISTRY)
    WATCHDOG_RESTARTS = Counter(
        f"{NAMESPACE}_watchdog_restarts_total", "Automatic pipeline restarts by the watchdog.",
        registry=REGISTRY)
    WATCHDOG_GIVEUPS = Counter(
        f"{NAMESPACE}_watchdog_giveups_total",
        "Times the watchdog stopped retrying a dead pipeline.", registry=REGISTRY)
    DAVE_STUCK = Counter(
        f"{NAMESPACE}_dave_stuck_total",
        "Times a voice connection's DAVE E2EE session stayed not-ready past the threshold.",
        registry=REGISTRY)
    FIFO_FRAMES = Counter(
        f"{NAMESPACE}_fifo_frames_total",
        "20ms audio frames handed to Discord, by kind: audio=full frame of real data, "
        "padded=partly real data topped up with silence, silence=no data at all.",
        ["kind"], registry=REGISTRY)
    FIFO_UNDERRUN_WARNINGS = Counter(
        f"{NAMESPACE}_fifo_underrun_warnings_total",
        "Times the FIFO stayed silent long enough to trigger the underrun warning.",
        registry=REGISTRY)
    SOURCE_DISCOVERIES = Counter(
        f"{NAMESPACE}_source_discoveries_total", "Hardware/source discovery scans run.",
        registry=REGISTRY)
    SOURCES_AVAILABLE = Gauge(
        f"{NAMESPACE}_sources_available", "Instances found per source type by the last discovery scan.",
        ["source_type"], registry=REGISTRY)
    START_TIME_GAUGE = Gauge(
        f"{NAMESPACE}_start_time_seconds", "Unix time the bot process started.", registry=REGISTRY)
    START_TIME_GAUGE.set(START_TIME)

    # Pre-resolve children so the 50-frames/second FIFO hot path is one dict hit + one inc().
    _FIFO_CHILDREN = {k: FIFO_FRAMES.labels(k) for k in FIFO_FRAME_KINDS}
    for _kind in FIFO_FRAME_KINDS:
        _FIFO_CHILDREN[_kind].inc(0)
    for _reason in FALLBACK_REASONS:
        PIPELINE_FALLBACKS.labels(_reason).inc(0)


# -------------------------------------------------------------------------
# Event helpers (all no-ops without prometheus_client; never raise)
# -------------------------------------------------------------------------
def _safe(fn):
    def wrapper(*args, **kwargs):
        if not AVAILABLE:
            return None
        try:
            return fn(*args, **kwargs)
        except Exception as e:  # metrics must never take the bot down
            log.debug("metrics call %s failed: %r", fn.__name__, e)
            return None
    wrapper.__name__ = fn.__name__
    wrapper.__doc__ = fn.__doc__
    return wrapper


@_safe
def command_finished(command: str, outcome: str, duration=None):
    COMMANDS.labels(command, outcome).inc()
    if duration is not None:
        COMMAND_DURATION.labels(command).observe(max(0.0, duration))


@_safe
def pipeline_spawned(source_type: str):
    PIPELINE_SPAWNS.labels(source_type).inc()


@_safe
def pipeline_fallback(reason: str):
    PIPELINE_FALLBACKS.labels(reason).inc()


@_safe
def pipeline_unexpected_exit(source_type: str):
    PIPELINE_EXITS.labels(source_type or "unknown").inc()


@_safe
def watchdog_restart():
    WATCHDOG_RESTARTS.inc()


@_safe
def watchdog_giveup():
    WATCHDOG_GIVEUPS.inc()


@_safe
def dave_stuck():
    DAVE_STUCK.inc()


def fifo_frame(kind: str):
    """Hot path (called ~50x/second): deliberately minimal."""
    if AVAILABLE:
        child = _FIFO_CHILDREN.get(kind)
        if child is not None:
            child.inc()


@_safe
def fifo_underrun_warning():
    FIFO_UNDERRUN_WARNINGS.inc()


@_safe
def sources_discovered(per_type: dict):
    """per_type: {source_type: instance_count} from one discovery scan."""
    SOURCE_DISCOVERIES.inc()
    SOURCES_AVAILABLE.clear()  # drop types that disappeared since the last scan
    for source_type, count in per_type.items():
        SOURCES_AVAILABLE.labels(source_type).set(count)


# -------------------------------------------------------------------------
# Scrape-time state
# -------------------------------------------------------------------------
if AVAILABLE:
    class BotStateCollector:
        """Builds the state gauges from bot.py's snapshot at scrape time.

        `snapshot_fn` returns a dict (see bot._metrics_snapshot). Any key may
        be missing/None and is then simply not emitted. If the snapshot
        itself raises, the scrape still succeeds (without these gauges) and
        `streambot_snapshot_error` is 1 so the failure is visible.
        """

        def __init__(self, snapshot_fn):
            self._snapshot_fn = snapshot_fn

        def describe(self):  # unchecked collector: metric set varies by state
            return []

        def collect(self):
            def gauge(name, doc, labels=()):
                return GaugeMetricFamily(f"{NAMESPACE}_{name}", doc, labels=list(labels))

            err = gauge("snapshot_error", "1 if building the bot state snapshot failed for this scrape.")
            try:
                s = self._snapshot_fn() or {}
                err.add_metric([], 0)
            except Exception as e:
                log.warning("metrics snapshot failed: %r", e)
                err.add_metric([], 1)
                yield err
                return
            yield err

            def scalar(key, name, doc, conv=float):
                v = s.get(key)
                if v is None:
                    return
                try:
                    v = conv(v)
                except (TypeError, ValueError):
                    return
                if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                    return
                g = gauge(name, doc)
                g.add_metric([], v)
                yield g

            info = gauge("info", "Static bot info (value is always 1).", ["command_base"])
            info.add_metric([str(s.get("command_base", ""))], 1)
            yield info

            yield from scalar("ready", "ready", "1 once the Discord gateway session is ready.", lambda v: 1.0 if v else 0.0)
            yield from scalar("guilds", "guilds", "Guilds the bot is a member of.")
            yield from scalar("gateway_latency", "gateway_latency_seconds", "Discord gateway heartbeat latency.")
            yield from scalar("volume", "volume_ratio", "Playback volume (1.0 = 100%).")
            yield from scalar("tuned_hz", "tuned_frequency_hertz", "Currently tuned channel frequency.")
            yield from scalar("expected_running", "pipeline_expected_running",
                              "1 while a capture pipeline is supposed to be running.", lambda v: 1.0 if v else 0.0)
            yield from scalar("pipeline_alive", "pipeline_alive",
                              "1 if the capture pipeline process is actually alive.", lambda v: 1.0 if v else 0.0)
            yield from scalar("watchdog_restart_streak", "watchdog_restart_streak",
                              "Consecutive watchdog restarts so far (resets once the pipeline is stable).")
            yield from scalar("sleep_timers", "sleep_timers_active", "Active sleep timers.")
            yield from scalar("wake_timers", "wake_timers_active", "Active wake timers.")

            src = s.get("active_source")
            if src:
                g = gauge("active_source_info", "The source currently streaming (value is always 1).",
                          ["source_type", "device"])
                g.add_metric([str(src.get("source_type", "")), str(src.get("device", ""))], 1)
                yield g

            fifo = s.get("fifo") or {}
            yield from self._fifo(fifo, gauge)
            yield from self._voice(s.get("voice") or [], gauge)

        @staticmethod
        def _fifo(fifo, gauge):
            if "open" in fifo:
                g = gauge("fifo_reader_open", "1 if the Discord-side FIFO reader is open.")
                g.add_metric([], 1.0 if fifo["open"] else 0.0)
                yield g
            if fifo.get("underrun_frames") is not None:
                frames = float(fifo["underrun_frames"])
                g = gauge("fifo_underrun_frames", "Consecutive frames with no real audio right now.")
                g.add_metric([], frames)
                yield g
                g = gauge("fifo_silence_seconds", "How long the FIFO has been continuously silent (0 when audio is flowing).")
                g.add_metric([], frames * 0.02)
                yield g

        @staticmethod
        def _voice(voice, gauge):
            labels = ["guild_id", "guild"]
            fams = {
                "connected": gauge("voice_connected", "1 if connected to a voice channel in this guild.", labels),
                "playing": gauge("voice_playing", "1 if audio is currently playing in this guild.", labels),
                "paused": gauge("voice_paused", "1 if playback is paused in this guild.", labels),
                "latency": gauge("voice_latency_seconds", "Voice websocket latency.", labels),
                "dave_version": gauge("voice_dave_protocol_version", "Negotiated DAVE protocol version (0 = none).", labels),
                "dave_can_encrypt": gauge("voice_dave_can_encrypt",
                                          "1 if the DAVE E2EE session is ready to encrypt. 0 while DAVE is "
                                          "negotiated means audio is dropped by Discord clients.", labels),
            }
            for vc in voice:
                lv = [str(vc.get("guild_id", "")), str(vc.get("guild", ""))]
                for key, fam in fams.items():
                    v = vc.get(key)
                    if v is None:
                        continue
                    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                        continue
                    fam.add_metric(lv, float(v))
            yield from fams.values()


    def install(snapshot_fn):
        """Registers the scrape-time state collector (idempotent)."""
        global _state_collector
        if _state_collector is not None:
            REGISTRY.unregister(_state_collector)
        _state_collector = BotStateCollector(snapshot_fn)
        REGISTRY.register(_state_collector)

    _state_collector = None
else:  # pragma: no cover
    def install(snapshot_fn):
        return None


def start_server(port: int, addr: str = "127.0.0.1") -> bool:
    """Starts the /metrics HTTP endpoint in a daemon thread. Returns True if
    it's serving, False if prometheus_client is missing or the port couldn't
    be bound (logged, never raised)."""
    global _server_started
    if not AVAILABLE:
        log.warning("prometheus_client not installed; metrics endpoint disabled")
        return False
    if _server_started:
        return True
    try:
        start_http_server(port, addr=addr, registry=REGISTRY)
    except Exception as e:
        log.warning("Could not start metrics endpoint on %s:%s: %r", addr, port, e)
        return False
    _server_started = True
    log.info("Prometheus metrics endpoint listening on http://%s:%s/metrics", addr, port)
    return True

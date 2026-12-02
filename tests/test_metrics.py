"""Tests for metrics.py and the metrics instrumentation in bot.py."""
import asyncio
import os
import socket
import urllib.request
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest

pytest.importorskip("prometheus_client")
from prometheus_client import generate_latest

import bot as botmod
import metrics


def val(name, **labels):
    """Current value of a sample (0.0 if it has never been written)."""
    return metrics.REGISTRY.get_sample_value(name, labels) or 0.0


def render() -> str:
    return generate_latest(metrics.REGISTRY).decode()


def bot_series() -> list:
    """Only streambot_* samples (process_* values like RSS legitimately change between renders)."""
    return [l for l in render().splitlines() if l.startswith("streambot_")]


def run(coro):
    return asyncio.run(coro)


# -------------------------------------------------------------------------
# metrics.py on its own
# -------------------------------------------------------------------------
@pytest.mark.parametrize("text,expected", [
    ("94.9M", 94_900_000.0), ("118.1m", 118_100_000.0), ("162.4K", 162_400.0),
    ("100", 100_000_000.0), (" 7.5 M ", 7_500_000.0),
    ("abc", None), ("", None), (None, None), (94.9, None), ("94.9X", None),
])
def test_parse_frequency_hz(text, expected):
    assert metrics.parse_frequency_hz(text) == expected


def test_command_finished_counts_and_times():
    before = val("streambot_commands_total", command="t_cmd", outcome="success")
    metrics.command_finished("t_cmd", "success", 0.2)
    metrics.command_finished("t_cmd", "success", -5)  # negative durations are clamped, not rejected
    metrics.command_finished("t_cmd", "error")         # no duration -> counted, not timed
    assert val("streambot_commands_total", command="t_cmd", outcome="success") == before + 2
    assert val("streambot_commands_total", command="t_cmd", outcome="error") == 1
    assert val("streambot_command_duration_seconds_count", command="t_cmd") == 2


def test_event_helpers_increment():
    spawns = val("streambot_pipeline_spawns_total", source_type="t_src")
    exits = val("streambot_pipeline_unexpected_exits_total", source_type="unknown")
    metrics.pipeline_spawned("t_src")
    metrics.pipeline_unexpected_exit(None)  # falsy type is labelled "unknown"
    assert val("streambot_pipeline_spawns_total", source_type="t_src") == spawns + 1
    assert val("streambot_pipeline_unexpected_exits_total", source_type="unknown") == exits + 1


def test_unknown_fifo_frame_kind_is_ignored():
    metrics.fifo_frame("bogus")  # must not raise or create a series
    assert 'kind="bogus"' not in render()


def test_helpers_are_noops_when_prometheus_missing():
    before = bot_series()
    with patch.object(metrics, "AVAILABLE", False):
        assert metrics.command_finished("x", "success", 1) is None
        assert metrics.pipeline_spawned("x") is None
        assert metrics.watchdog_restart() is None
        assert metrics.fifo_frame("audio") is None
        assert metrics.start_server(0) is False
    assert bot_series() == before


def test_helpers_never_raise_even_if_the_metric_breaks():
    broken = MagicMock()
    broken.labels.side_effect = RuntimeError("boom")
    with patch.object(metrics, "COMMANDS", broken):
        assert metrics.command_finished("x", "success", 1) is None  # swallowed


def test_sources_discovered_replaces_stale_types():
    metrics.sources_discovered({"alsa": 2, "sdr_radio": 1})
    assert val("streambot_sources_available", source_type="alsa") == 2
    metrics.sources_discovered({"sdr_radio": 1})
    assert 'source_type="alsa"' not in render()
    assert val("streambot_sources_available", source_type="sdr_radio") == 1


@pytest.fixture
def snapshot_collector():
    """Installs a collector whose snapshot the test controls; restores the real one after."""
    holder = {"snap": {}}
    metrics.install(lambda: holder["snap"])
    yield holder
    metrics.install(lambda: {})


def test_state_collector_emits_expected_series(snapshot_collector):
    snapshot_collector["snap"] = {
        "command_base": "stream", "ready": True, "guilds": 2, "gateway_latency": 0.05,
        "volume": 0.75, "tuned_hz": 94_900_000.0, "expected_running": True, "pipeline_alive": False,
        "watchdog_restart_streak": 3, "sleep_timers": 1, "wake_timers": 0,
        "active_source": {"source_type": "sdr_radio", "device": "rtl0"},
        "fifo": {"open": True, "underrun_frames": 250},
        "voice": [{"guild_id": 7, "guild": "My Server", "connected": 1, "playing": 1, "paused": 0,
                   "latency": 0.04, "dave_version": 1, "dave_can_encrypt": 0}],
    }
    assert val("streambot_snapshot_error") == 0
    assert val("streambot_info", command_base="stream") == 1
    assert val("streambot_ready") == 1
    assert val("streambot_guilds") == 2
    assert val("streambot_volume_ratio") == 0.75
    assert val("streambot_tuned_frequency_hertz") == 94_900_000.0
    assert val("streambot_pipeline_expected_running") == 1
    assert val("streambot_pipeline_alive") == 0
    assert val("streambot_watchdog_restart_streak") == 3
    assert val("streambot_active_source_info", source_type="sdr_radio", device="rtl0") == 1
    assert val("streambot_fifo_reader_open") == 1
    assert val("streambot_fifo_underrun_frames") == 250
    assert val("streambot_fifo_silence_seconds") == pytest.approx(5.0)
    lv = {"guild_id": "7", "guild": "My Server"}
    assert val("streambot_voice_connected", **lv) == 1
    assert val("streambot_voice_playing", **lv) == 1
    assert val("streambot_voice_latency_seconds", **lv) == 0.04
    assert val("streambot_voice_dave_protocol_version", **lv) == 1
    assert val("streambot_voice_dave_can_encrypt", **lv) == 0


def test_state_collector_skips_missing_and_non_finite(snapshot_collector):
    snapshot_collector["snap"] = {
        "gateway_latency": float("nan"), "volume": "not-a-number", "guilds": None,
        "active_source": None, "fifo": {}, "voice": [{"guild_id": 1, "guild": "g", "latency": float("inf")}],
    }
    render()  # must not raise on odd values
    assert metrics.REGISTRY.get_sample_value("streambot_gateway_latency_seconds") is None
    assert metrics.REGISTRY.get_sample_value("streambot_volume_ratio") is None
    assert metrics.REGISTRY.get_sample_value("streambot_guilds") is None
    assert metrics.REGISTRY.get_sample_value("streambot_active_source_info", {"source_type": "", "device": ""}) is None
    assert metrics.REGISTRY.get_sample_value("streambot_voice_latency_seconds", {"guild_id": "1", "guild": "g"}) is None
    assert val("streambot_snapshot_error") == 0


def test_state_collector_survives_a_failing_snapshot():
    def boom():
        raise RuntimeError("snapshot exploded")
    metrics.install(boom)
    try:
        render()  # the scrape itself must not fail
        assert val("streambot_snapshot_error") == 1
        assert metrics.REGISTRY.get_sample_value("streambot_pipeline_alive") is None
    finally:
        metrics.install(lambda: {})


def test_install_is_idempotent_and_replaces_collector():
    metrics.install(lambda: {"guilds": 1})
    metrics.install(lambda: {"guilds": 5})
    assert val("streambot_guilds") == 5
    metrics.install(lambda: {})


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_server_serves_metrics_over_http(monkeypatch):
    monkeypatch.setattr(metrics, "_server_started", False)
    port = _free_port()
    metrics.install(lambda: {"guilds": 3, "command_base": "stream"})
    try:
        assert metrics.start_server(port, "127.0.0.1") is True
        assert metrics.start_server(port, "127.0.0.1") is True  # idempotent: no second bind
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read().decode()
        assert "streambot_guilds 3.0" in body
        assert "process_cpu_seconds_total" in body  # standard process collector is included
        assert "streambot_start_time_seconds" in body
    finally:
        metrics.install(lambda: {})


def test_server_bind_failure_is_logged_not_raised(monkeypatch, caplog):
    monkeypatch.setattr(metrics, "_server_started", False)
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        port = blocker.getsockname()[1]
        with caplog.at_level("WARNING", logger="streambot"):
            assert metrics.start_server(port, "127.0.0.1") is False
    assert any("Could not start metrics endpoint" in m for m in caplog.messages)


# -------------------------------------------------------------------------
# bot.py glue
# -------------------------------------------------------------------------
def test_command_name_normalisation():
    assert botmod._metrics_command_name(SimpleNamespace(qualified_name=f"{botmod.COMMAND_NAME} on")) == "on"
    assert botmod._metrics_command_name(SimpleNamespace(qualified_name=f"{botmod.COMMAND_NAME} channel")) == "channel"
    assert botmod._metrics_command_name(SimpleNamespace(qualified_name="other thing")) == "other thing"
    assert botmod._metrics_command_name(None) == "unknown"


def test_interaction_hooks_record_success_and_error():
    interaction = SimpleNamespace(extras={}, command=SimpleNamespace(qualified_name=f"{botmod.COMMAND_NAME} hook_ok"))
    assert run(botmod._metrics_interaction_check(interaction)) is True
    assert "metrics_started" in interaction.extras

    run(botmod.on_app_command_completion(interaction, interaction.command))
    assert val("streambot_commands_total", command="hook_ok", outcome="success") == 1
    assert val("streambot_command_duration_seconds_count", command="hook_ok") == 1

    err_interaction = SimpleNamespace(extras={}, command=SimpleNamespace(qualified_name=f"{botmod.COMMAND_NAME} hook_bad"))
    run(botmod._metrics_interaction_check(err_interaction))
    default_handler = AsyncMock()
    with patch.object(botmod, "_default_tree_on_error", default_handler):
        run(botmod._metrics_tree_on_error(err_interaction, RuntimeError("x")))
    assert val("streambot_commands_total", command="hook_bad", outcome="error") == 1
    default_handler.assert_awaited_once()  # the library's normal error logging still runs


def test_error_hook_without_a_resolved_command_and_without_start_time():
    interaction = SimpleNamespace(extras={}, command=None)
    before = val("streambot_commands_total", command="unknown", outcome="error")
    with patch.object(botmod, "_default_tree_on_error", AsyncMock()):
        run(botmod._metrics_tree_on_error(interaction, RuntimeError("x")))
    assert val("streambot_commands_total", command="unknown", outcome="error") == before + 1
    assert botmod._metrics_elapsed(interaction) is None


def _fake_vc(guild_id=7, name="Srv", can_encrypt=True, latency=0.03, playing=True):
    vc = MagicMock()
    vc.guild.id, vc.guild.name = guild_id, name
    vc.is_connected.return_value, vc.is_playing.return_value, vc.is_paused.return_value = True, playing, False
    vc.latency = latency
    vc._connection.can_encrypt = can_encrypt
    vc._connection.dave_protocol_version = 1
    return vc


def _snapshot(vcs=(), ready=True, expected=True, proc=None, source=None, reader=None):
    b = botmod.bot
    b.hardware_process, b.expected_pipeline_running = proc, expected
    b.last_active_source, b.fifo_reader = source, reader
    try:
        with patch.object(type(b), "voice_clients", new_callable=PropertyMock, return_value=list(vcs)), \
             patch.object(type(b), "guilds", new_callable=PropertyMock, return_value=[1, 2]), \
             patch.object(type(b), "latency", new_callable=PropertyMock, return_value=0.07), \
             patch.object(b, "is_ready", return_value=ready):
            return botmod._metrics_snapshot()
    finally:
        b.hardware_process, b.expected_pipeline_running = None, False
        b.last_active_source, b.fifo_reader = None, None


def test_snapshot_reports_live_state():
    alive = MagicMock()
    alive.poll.return_value = None
    reader = SimpleNamespace(closed=False, underrun_frames=12)
    with patch.object(botmod, "CURRENT_VOLUME_LEVEL", 0.5), patch.object(botmod, "CURRENT_TUNED_CHANNEL", "101.1M"):
        s = _snapshot(vcs=[_fake_vc()], proc=alive, source={"type": "alsa", "device": "hw:1"}, reader=reader)
    assert s["ready"] and s["guilds"] == 2 and s["gateway_latency"] == 0.07
    assert s["volume"] == 0.5 and s["tuned_hz"] == 101_100_000.0
    assert s["expected_running"] and s["pipeline_alive"]
    assert s["active_source"] == {"source_type": "alsa", "device": "hw:1"}
    assert s["fifo"] == {"open": True, "underrun_frames": 12}
    assert s["voice"][0]["guild"] == "Srv" and s["voice"][0]["dave_can_encrypt"] == 1


def test_snapshot_when_idle_and_not_ready():
    s = _snapshot(ready=False, expected=False, proc=None, source={"type": "alsa", "device": "x"})
    assert s["gateway_latency"] is None          # not ready -> no bogus latency
    assert s["active_source"] is None            # not streaming -> no "active" source
    assert s["pipeline_alive"] is False
    assert s["fifo"] == {"open": False, "underrun_frames": None}
    assert s["voice"] == []


def test_snapshot_skips_a_voice_client_that_raises_and_closed_reader():
    bad = MagicMock()
    bad.is_connected.side_effect = RuntimeError("kaboom")
    s = _snapshot(vcs=[bad, _fake_vc(guild_id=9)], reader=SimpleNamespace(closed=True, underrun_frames=0))
    assert [v["guild_id"] for v in s["voice"]] == [9]
    assert s["fifo"]["open"] is False


def test_voice_snapshot_handles_missing_dave_and_bad_latency():
    vc = _fake_vc(latency="n/a")
    vc._connection = None
    snap = botmod._metrics_voice_snapshot(vc)
    assert snap["latency"] is None and snap["dave_can_encrypt"] is None


def test_real_snapshot_renders_through_the_collector():
    metrics.install(botmod._metrics_snapshot)
    try:
        out = render()
        assert f'streambot_info{{command_base="{botmod.COMMAND_NAME}"}} 1.0' in out
        assert val("streambot_snapshot_error") == 0
    finally:
        metrics.install(lambda: {})


@pytest.mark.parametrize("enabled", [True, False])
def test_install_metrics_respects_the_enable_flag(enabled):
    with patch.object(botmod, "METRICS_ENABLED", enabled), \
         patch.object(botmod.metrics, "install") as install, \
         patch.object(botmod.metrics, "start_server") as start:
        botmod._install_metrics()
    assert install.called is enabled and start.called is enabled
    if enabled:
        install.assert_called_once_with(botmod._metrics_snapshot)
        start.assert_called_once_with(botmod.METRICS_PORT, botmod.METRICS_ADDR)


def test_setup_hook_installs_metrics():
    with patch.object(botmod, "_install_metrics") as install, \
         patch.object(botmod, "_check_davey_compat"), \
         patch.object(botmod.bot.tree, "add_command"), \
         patch.object(botmod.bot.tree, "sync", new=AsyncMock()), \
         patch.object(botmod, "pipeline_watchdog", new=MagicMock(return_value=asyncio.sleep(0))):
        async def go():
            await botmod.bot.setup_hook()
            t = botmod.bot.watchdog_task
            if t:
                await t
        run(go())
    install.assert_called_once()


# ---- pipeline spawn / fallback accounting --------------------------------
def _spawn(source, modules, tmp_path):
    with patch.object(botmod, "load_source_modules", return_value=modules), \
         patch.object(botmod, "stop_active_hardware_process"), \
         patch("bot.subprocess.Popen", return_value=MagicMock()), \
         patch.object(botmod, "CAPTURE_LOG_FILE", str(tmp_path / "cap.log")):
        botmod.spawn_hardware_capture_stream(source)


def test_spawn_counts_spawns_and_each_fallback_reason(tmp_path):
    def fb(reason):
        return val("streambot_pipeline_fallback_total", reason=reason)

    base = {r: fb(r) for r in metrics.FALLBACK_REASONS}  # counters are process-global; assert on deltas
    spawns = val("streambot_pipeline_spawns_total", source_type="m_src")
    ok = MagicMock()
    ok.build_command.return_value = "echo hi"
    _spawn({"type": "m_src"}, {"m_src": ok}, tmp_path)
    assert val("streambot_pipeline_spawns_total", source_type="m_src") == spawns + 1
    assert {r: fb(r) for r in metrics.FALLBACK_REASONS} == base  # healthy spawn: no fallback

    _spawn({"type": "gone"}, {}, tmp_path)
    assert fb("source_unavailable") == base["source_unavailable"] + 1

    broken = MagicMock()
    broken.build_command.side_effect = RuntimeError("no hardware")
    _spawn({"type": "broken"}, {"broken": broken}, tmp_path)
    assert fb("build_failed") == base["build_failed"] + 1

    empty = MagicMock()
    empty.build_command.return_value = ""
    _spawn({"type": "empty"}, {"empty": empty}, tmp_path)
    assert fb("empty_command") == base["empty_command"] + 1


def test_choosing_the_builtin_source_is_not_counted_as_a_fallback(tmp_path):
    before = sum(val("streambot_pipeline_fallback_total", reason=r) for r in metrics.FALLBACK_REASONS)
    _spawn(dict(botmod.BUILTIN_FALLBACK_SOURCE), {}, tmp_path)
    after = sum(val("streambot_pipeline_fallback_total", reason=r) for r in metrics.FALLBACK_REASONS)
    assert after == before


# ---- watchdog accounting ---------------------------------------------------
def _watchdog_once(vcs=(), proc=None, source=None, restarts=0):
    b = botmod.bot
    b.hardware_process, b.expected_pipeline_running = proc, True
    b.last_active_source, b.watchdog_restarts = source, restarts
    b.dave_not_ready_since, b.dave_reinit_tried = {}, set()

    async def go():
        with patch.object(botmod, "WATCHDOG_INTERVAL", 0.005), \
             patch.object(b, "wait_until_ready", new=AsyncMock()), \
             patch.object(type(b), "voice_clients", new_callable=PropertyMock, return_value=list(vcs)), \
             patch.object(botmod, "spawn_hardware_capture_stream"):
            t = asyncio.create_task(botmod.pipeline_watchdog())
            await asyncio.sleep(0.05)
            t.cancel()
    run(go())
    b.hardware_process, b.expected_pipeline_running = None, False


def _dead():
    p = MagicMock()
    p.poll.return_value, p.returncode = 1, 1
    return p


def test_watchdog_counts_exit_and_restart():
    exits = val("streambot_pipeline_unexpected_exits_total", source_type="w_src")
    restarts = val("streambot_watchdog_restarts_total")
    _watchdog_once(proc=_dead(), source={"type": "w_src"}, restarts=0)
    assert val("streambot_pipeline_unexpected_exits_total", source_type="w_src") > exits
    assert val("streambot_watchdog_restarts_total") > restarts


def test_watchdog_counts_giveup():
    giveups = val("streambot_watchdog_giveups_total")
    _watchdog_once(proc=_dead(), source={"type": "w_src"}, restarts=botmod.WATCHDOG_MAX_RESTARTS)
    assert val("streambot_watchdog_giveups_total") == giveups + 1


def test_watchdog_counts_stuck_dave_once():
    vc = _fake_vc(can_encrypt=False)
    vc._connection.reinit_dave_session = AsyncMock()
    vc._connection.dave_session = None
    before = val("streambot_dave_stuck_total")
    with patch.object(botmod, "DAVE_STUCK_SECONDS", 0.0):
        _watchdog_once(vcs=[vc])
    assert val("streambot_dave_stuck_total") == before + 1  # latched per guild: many iterations, one count


# ---- FIFO frame accounting -------------------------------------------------
def test_fifo_frame_kinds_and_underrun_warning(tmp_path):
    fifo = str(tmp_path / "p")
    os.mkfifo(fifo)
    keep = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    r = botmod.FifoPCMReader(fifo)
    base = {k: val("streambot_fifo_frames_total", kind=k) for k in metrics.FIFO_FRAME_KINDS}
    warns = val("streambot_fifo_underrun_warnings_total")
    try:
        os.write(keep, b"\x01" * 3840)
        r.read(3840)                       # full frame of real data
        os.write(keep, b"\x01" * 100)
        r.read(3840)                       # partial: topped up with silence
        with patch.object(botmod, "UNDERRUN_WARN_SECONDS", 0.04):
            for _ in range(5):
                r.read(3840)               # nothing queued: pure silence
    finally:
        r.close()
        os.close(keep)
    assert val("streambot_fifo_frames_total", kind="audio") == base["audio"] + 1
    assert val("streambot_fifo_frames_total", kind="padded") == base["padded"] + 1
    assert val("streambot_fifo_frames_total", kind="silence") == base["silence"] + 5
    assert val("streambot_fifo_underrun_warnings_total") == warns + 1  # warns once per underrun episode


def test_closing_the_reader_does_not_count_a_frame(tmp_path):
    fifo = str(tmp_path / "p")
    os.mkfifo(fifo)
    keep = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    r = botmod.FifoPCMReader(fifo)
    r.close()
    before = sum(val("streambot_fifo_frames_total", kind=k) for k in metrics.FIFO_FRAME_KINDS)
    assert r.read(3840) == b""
    os.close(keep)
    assert sum(val("streambot_fifo_frames_total", kind=k) for k in metrics.FIFO_FRAME_KINDS) == before


# ---- discovery -------------------------------------------------------------
def test_discovery_publishes_instances_per_source_type(tmp_path):
    mod = SimpleNamespace(SOURCE_TYPE="mic", DESCRIPTION="Mic", build_command=lambda *a, **k: "x",
                          discover=lambda: [{"device": "a"}, {"device": "b"}])
    scans = val("streambot_source_discoveries_total")
    with patch.object(botmod, "SOURCES_CACHE_FILE", str(tmp_path / "cache.json")):
        botmod.discover_hardware_profile({"mic": mod})
    assert val("streambot_source_discoveries_total") == scans + 1
    assert val("streambot_sources_available", source_type="mic") == 2


def test_discovery_with_nothing_found_reports_the_builtin_fallback(tmp_path):
    with patch.object(botmod, "SOURCES_CACHE_FILE", str(tmp_path / "cache.json")):
        botmod.discover_hardware_profile({})
    assert val("streambot_sources_available", source_type=botmod.BUILTIN_FALLBACK_TYPE) == 1

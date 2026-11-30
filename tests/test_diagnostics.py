import asyncio
import os
import subprocess
import time
from unittest.mock import MagicMock, patch

import pytest

import bot as botmod


def test_fifo_reader_reads_data_and_pads_silence(tmp_path):
    fifo = str(tmp_path / "p")
    os.mkfifo(fifo)
    keep = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    r = botmod.FifoPCMReader(fifo)
    try:
        os.write(keep, b"\x01" * 3840)
        assert r.read(3840) == b"\x01" * 3840
        out = r.read(3840)  # nothing queued -> all-zero frame, not b""
        assert out == b"\x00" * 3840
        assert r.underrun_frames == 1
    finally:
        r.close()
        os.close(keep)
    assert r.read(3840) == b""  # closed -> real EOF


def test_fifo_reader_warns_once_on_long_underrun(tmp_path, caplog):
    fifo = str(tmp_path / "p")
    os.mkfifo(fifo)
    keep = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
    r = botmod.FifoPCMReader(fifo)
    try:
        with patch.object(botmod, "UNDERRUN_WARN_SECONDS", 0.04):
            with caplog.at_level("WARNING", logger="streambot"):
                for _ in range(6):
                    r.read(3840)
        assert sum("only silence" in m for m in caplog.messages) == 1
    finally:
        r.close()
        os.close(keep)


def test_capture_log_tail(tmp_path):
    p = tmp_path / "cap.log"
    p.write_text("\n".join(f"line{i}" for i in range(40)))
    with patch.object(botmod, "CAPTURE_LOG_FILE", str(p)):
        tail = botmod._capture_log_tail(3)
    assert tail.splitlines() == ["line37", "line38", "line39"]


def test_spawn_routes_stderr_to_capture_log(tmp_path):
    log_file = tmp_path / "cap.log"
    src = {"type": botmod.BUILTIN_FALLBACK_TYPE, "device": "builtin", "description": "x"}
    with patch.object(botmod, "CAPTURE_LOG_FILE", str(log_file)), \
         patch.object(botmod, "_builtin_fallback_command", return_value="echo boom >&2; exit 3"):
        botmod.spawn_hardware_capture_stream(src)
        botmod.bot.hardware_process.wait(timeout=5)
    assert "boom" in log_file.read_text()
    assert botmod.bot.hardware_process.returncode == 3
    botmod.stop_active_hardware_process()
    assert botmod.bot.expected_pipeline_running is False


def test_watchdog_restarts_dead_pipeline():
    dead = MagicMock()
    dead.poll.return_value = 1
    dead.returncode = 1
    b = botmod.bot
    b.hardware_process, b.expected_pipeline_running = dead, True
    b.last_active_source, b.watchdog_restarts = {"type": "x"}, 0
    calls = []

    async def run():
        with patch.object(botmod, "WATCHDOG_INTERVAL", 0.01), \
             patch.object(b, "wait_until_ready", new=MagicMock(side_effect=lambda: asyncio.sleep(0))), \
             patch.object(botmod, "spawn_hardware_capture_stream", side_effect=lambda s: calls.append(s)):
            t = asyncio.create_task(botmod.pipeline_watchdog())
            await asyncio.sleep(0.1)
            t.cancel()
    asyncio.run(run())
    assert calls and b.watchdog_restarts >= 1
    b.hardware_process, b.expected_pipeline_running = None, False


# --------------------------------------------------------------------------- #
#  Extra coverage: reader edge cases, davey guard, watchdog branches, diag    #
# --------------------------------------------------------------------------- #
import logging
from unittest.mock import AsyncMock, PropertyMock


def _run(coro):
    return asyncio.run(coro)


def _fifo(tmp_path):
    path = str(tmp_path / "p")
    os.mkfifo(path)
    keep = os.open(path, os.O_RDWR | os.O_NONBLOCK)
    return path, keep


def test_reader_default_n_and_resume_logs(tmp_path, caplog):
    path, keep = _fifo(tmp_path)
    r = botmod.FifoPCMReader(path)
    try:
        r.underrun_warned = True  # pretend we already warned
        os.write(keep, b"\x02" * 3840)
        with caplog.at_level("INFO", logger="streambot"):
            out = r.read()  # n=-1 -> one 3840-byte frame
        assert out == b"\x02" * 3840
        assert any("resumed" in m for m in caplog.messages)
        assert r.underrun_warned is False and r.underrun_frames == 0
    finally:
        r.close()
        os.close(keep)


def test_reader_partial_chunk_is_padded(tmp_path):
    path, keep = _fifo(tmp_path)
    r = botmod.FifoPCMReader(path)
    try:
        os.write(keep, b"\x03" * 100)
        out = r.read(3840)
        assert len(out) == 3840 and out[:100] == b"\x03" * 100 and out[100:] == b"\x00" * 3740
    finally:
        r.close()
        os.close(keep)


@pytest.mark.parametrize("exc", [BlockingIOError, OSError])
def test_reader_survives_read_errors(tmp_path, exc):
    path, keep = _fifo(tmp_path)
    r = botmod.FifoPCMReader(path)
    try:
        with patch.object(botmod.select, "select", side_effect=exc):
            out = r.read(3840)
        assert out == b"\x00" * 3840
    finally:
        r.close()
        os.close(keep)


def test_reader_closed_while_waiting(tmp_path):
    path, keep = _fifo(tmp_path)
    r = botmod.FifoPCMReader(path)
    os.close(keep)

    def closing_select(*a, **k):
        r._closed = True
        return ([], [], [])
    with patch.object(botmod.select, "select", side_effect=closing_select):
        assert r.read(3840) == b""
    r.close()


def test_check_davey_compat(caplog):
    with caplog.at_level("ERROR", logger="streambot"):
        with patch("importlib.metadata.version", return_value="0.2.0"):
            botmod._check_davey_compat()
        assert any("incompatible" in m for m in caplog.messages)
    caplog.clear()
    with caplog.at_level("ERROR", logger="streambot"):
        with patch("importlib.metadata.version", return_value="0.1.7"):
            botmod._check_davey_compat()
        assert not caplog.messages
        with patch("importlib.metadata.version", side_effect=RuntimeError):
            botmod._check_davey_compat()  # swallowed


def test_spawn_falls_back_to_devnull_when_log_unwritable(tmp_path):
    src = {"type": botmod.BUILTIN_FALLBACK_TYPE, "device": "builtin", "description": "x"}
    with patch.object(botmod, "CAPTURE_LOG_FILE", "/proc/nope/cap.log"), \
         patch.object(botmod, "_builtin_fallback_command", return_value="true"):
        botmod.spawn_hardware_capture_stream(src)
        botmod.bot.hardware_process.wait(timeout=5)
    assert botmod.bot.hardware_process.returncode == 0
    botmod.stop_active_hardware_process()


def test_capture_log_tail_missing_file(tmp_path):
    with patch.object(botmod, "CAPTURE_LOG_FILE", str(tmp_path / "none.log")):
        assert botmod._capture_log_tail() == "(capture log unavailable)"


def _watchdog_once(vcs=(), proc=None, expected=True, source=None, restarts=0, spawn=None):
    b = botmod.bot
    b.hardware_process, b.expected_pipeline_running = proc, expected
    b.last_active_source, b.watchdog_restarts = source, restarts
    b.dave_not_ready_since, b.dave_reinit_tried = {}, set()

    async def run():
        with patch.object(botmod, "WATCHDOG_INTERVAL", 0.005), \
             patch.object(b, "wait_until_ready", new=AsyncMock()), \
             patch.object(type(b), "voice_clients", new_callable=PropertyMock, return_value=list(vcs)), \
             patch.object(botmod, "spawn_hardware_capture_stream", side_effect=spawn or (lambda s: None)):
            t = asyncio.create_task(botmod.pipeline_watchdog())
            await asyncio.sleep(0.08)
            t.cancel()
    _run(run())
    b.hardware_process, b.expected_pipeline_running = None, False


def _dead_proc():
    p = MagicMock()
    p.poll.return_value = 1
    p.returncode = 1
    return p


def test_watchdog_gives_up_after_max_restarts(caplog):
    with caplog.at_level("ERROR", logger="streambot"):
        _watchdog_once(proc=_dead_proc(), source={"type": "x"}, restarts=botmod.WATCHDOG_MAX_RESTARTS)
    assert any("giving up" in m for m in caplog.messages)


def test_watchdog_alive_pipeline_resets_restart_counter():
    alive = MagicMock()
    alive.poll.return_value = None
    _watchdog_once(proc=alive, source={"type": "x"}, restarts=3)
    assert botmod.bot.watchdog_restarts == 0


def _vc(can_encrypt=False, dave_version=1, playing=True, connected=True, guild_id=7):
    vc = MagicMock()
    vc.guild.id = guild_id
    vc.is_connected.return_value = connected
    vc.is_playing.return_value = playing
    vc.is_paused.return_value = False
    vc._connection.can_encrypt = can_encrypt
    vc._connection.dave_protocol_version = dave_version
    vc._connection.reinit_dave_session = AsyncMock()
    vc._connection.dave_session = None
    return vc


@pytest.mark.parametrize("auto,raises", [(False, False), (True, False), (True, True)])
def test_watchdog_detects_stuck_dave(caplog, auto, raises):
    vc = _vc()
    if raises:
        vc._connection.reinit_dave_session = AsyncMock(side_effect=RuntimeError("boom"))
    with patch.object(botmod, "DAVE_STUCK_SECONDS", 0.0), patch.object(botmod, "DAVE_AUTO_REINIT", auto), \
         caplog.at_level("ERROR", logger="streambot"):
        _watchdog_once(vcs=[vc])
    assert any("DAVE E2EE session not ready" in m for m in caplog.messages)
    assert vc._connection.reinit_dave_session.await_count == (1 if auto else 0)
    if raises:
        assert any("re-init failed" in m for m in caplog.messages)


def test_watchdog_ready_dave_clears_state_and_flags_not_playing(caplog):
    vc = _vc(can_encrypt=True, playing=False)
    with caplog.at_level("ERROR", logger="streambot"):
        _watchdog_once(vcs=[vc])
    assert any("not playing" in m for m in caplog.messages)


def test_watchdog_survives_exceptions(caplog):
    vc = MagicMock()
    vc.is_connected.side_effect = RuntimeError("kaboom")
    with caplog.at_level("ERROR", logger="streambot"):
        _watchdog_once(vcs=[vc])
    assert any("Watchdog iteration failed" in m for m in caplog.messages)


def test_dave_session_diag_variants():
    assert botmod._dave_session_diag(MagicMock(dave_session=None)) == {"dave_session": None}
    sess = MagicMock()
    sess.status, sess.ready, sess.can_encrypt, sess.epoch, sess.own_leaf_index = "active", True, True, 5, 1
    sess.get_user_ids.return_value = [1, 2]
    sess.get_encryption_stats.return_value = "stats"
    conn = MagicMock(dave_session=sess, dave_pending_transitions={3: 1})
    out = botmod._dave_session_diag(conn)
    assert out["dave_ready"] is True and out["dave_user_ids"] == [1, 2] and out["dave_pending_transitions"] == {3: 1}
    sess.get_user_ids.side_effect = ValueError("bad")
    assert botmod._dave_session_diag(conn)["dave_user_ids"].startswith("err:")


def test_voice_snapshot_and_diag_command():
    vc = _vc(can_encrypt=True)
    vc.latency = 0.0054
    vc.sequence, vc.timestamp, vc.endpoint = 10, 960, "ep:1"
    vc.source = MagicMock(volume=1.0)
    snap = botmod._voice_diag_sync_snapshot(vc)
    assert snap["latency_ms"] == 5.4 and snap["dave_can_encrypt"] is True and snap["volume"] == 1.0
    vc.latency = float("inf")
    assert botmod._voice_diag_sync_snapshot(vc)["latency_ms"] is None

    seqs = iter([100, 200])

    def snap_stub(_vc):
        return {"sequence": next(seqs)}
    interaction = MagicMock()
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.guild.voice_client = vc
    with patch.object(botmod, "_voice_diag_sync_snapshot", side_effect=snap_stub), \
         patch.object(botmod.asyncio, "sleep", new=AsyncMock()):
        _run(botmod.diag.callback(interaction))
    assert "packets_sent_in_2s: 100" in str(interaction.followup.send.call_args)

    interaction.guild.voice_client = None
    interaction.response.send_message.reset_mock()
    _run(botmod.diag.callback(interaction))
    assert "Not connected" in str(interaction.response.send_message.call_args)


def test_wait_for_pipeline_ready_handles_errors():
    with patch.object(botmod.select, "select", side_effect=OSError):
        assert _run(botmod.wait_for_pipeline_ready(0.01)) is False


def test_wait_for_pipeline_ready_true_when_data_queued(tmp_path):
    with patch.object(botmod.select, "select", return_value=([1], [], [])):
        assert _run(botmod.wait_for_pipeline_ready(0.01)) is True


def test_reader_closed_flag_exits_loop_before_select(tmp_path):
    path, keep = _fifo(tmp_path)
    r = botmod.FifoPCMReader(path)
    try:
        r._lock = MagicMock()
        class L:
            def __enter__(s):
                r._closed = True  # closed between loop check and lock acquisition
            def __exit__(s, *a): return False
        r._lock = L()
        assert r.read(3840) == b""
    finally:
        r._fd and os.close(r._fd)
        os.close(keep)


def test_playback_end_callback_logs(tmp_path, caplog):
    cache_file = str(tmp_path / "cache.json")
    with open(cache_file, "w") as f:
        import json
        json.dump([{"type": "test_signal", "device": "virtual", "description": "T"}], f)
    interaction = MagicMock()
    interaction.followup.send = AsyncMock()
    interaction.guild.id = 42
    channel = MagicMock()
    vc = MagicMock(is_playing=MagicMock(return_value=False))
    channel.connect = AsyncMock(return_value=vc)
    interaction.guild.voice_client = None
    with patch("bot.STATE_FILE", str(tmp_path / "s.json")), patch("bot.SOURCES_CACHE_FILE", cache_file), \
         patch.object(botmod, "spawn_hardware_capture_stream"), patch.object(botmod, "save_stream_state"), \
         patch("bot.discord.PCMAudio", return_value=MagicMock()), \
         patch("bot.discord.PCMVolumeTransformer", return_value=MagicMock()), \
         patch.object(botmod, "wait_for_pipeline_ready", new=AsyncMock(return_value=True)):
        _run(botmod.execute_stream_pipeline(interaction, channel))
    after = vc.play.call_args.kwargs["after"]
    with caplog.at_level("WARNING", logger="streambot"):
        after(None)
        after(RuntimeError("x"))
    assert any("ended (no error)" in m for m in caplog.messages)
    assert any("ended with error" in m for m in caplog.messages)


def test_reader_close_swallows_oserror(tmp_path):
    path, keep = _fifo(tmp_path)
    r = botmod.FifoPCMReader(path)
    real_fd = r._fd
    with patch.object(botmod.os, "close", side_effect=OSError):
        r.close()
    assert r.closed and r._fd is None
    os.close(real_fd)
    os.close(keep)

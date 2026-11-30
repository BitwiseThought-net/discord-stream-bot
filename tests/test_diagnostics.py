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

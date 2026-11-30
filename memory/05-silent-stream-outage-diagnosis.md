---
status: PARTIAL (diagnostics + watchdog shipped; root cause on the live host NOT yet confirmed)
reported: "bot no longer streams to the Discord channel; container logs show no errors"
verified_against: bot.py (this checkout), tests/ (267 passing)
---

# 5. Bot stopped streaming, no errors in logs

## Important: memory was out of sync with code
Files 01/STATUS describe `open(FIFO_PIPE, "rb")` + `discord.PCMAudio`. The
checkout actually contains a custom `FifoPCMReader` class (O_NONBLOCK +
select, 20ms poll, **zero-pads on underrun**, returns b"" only after
close()). Someone changed this after file 01 was written and it was not
logged. `FifoPCMReader.read` had NO test coverage (coverage lines 544-570).
Do not trust file 01's "BufferedReader blocks until n bytes" reasoning any
more - it no longer describes the code.

## What was checked (no live Discord/RTL-SDR available in this sandbox)
- 262 existing tests passed before changes.
- `FifoPCMReader` + `discord.PCMAudio` against a real FIFO fed by an ffmpeg
  tone, paced at 20ms/frame: 250 frames, only startup frames silent, no
  b"" returns. Reader logic itself is sound.
- discord.py 2.7.1 / davey 0.2.0 / PyNaCl 1.6.2 install fine here.

## Why the failure was invisible (the real design flaw)
1. Capture pipeline stderr/stdout were `subprocess.DEVNULL`. A dead
   rtl_fm/sox/ffmpeg stage printed nothing anywhere.
2. `FifoPCMReader` pads an empty FIFO with silence, so the voice player
   keeps "playing" silence forever. `vc.is_playing()` stays True. Nothing
   ever errors.
3. Nothing monitored the `Popen` handle; a pipeline exit was never noticed.
4. `vc.play()` had no `after=` callback, so a player-thread end was silent.

## Ranked hypotheses for the actual outage (check in this order)
1. Capture pipeline dead/failing (device busy, rtl_fm cannot claim dongle,
   sox/ffmpeg arg error, USB passthrough lost). Now visible in
   `/data/capture.log` and in docker logs via watchdog.
2. Voice link broken after Discord/network event (DAVE/E2EE, 4006/4017 close
   codes). Dockerfile installs UNPINNED `discord.py PyNaCl davey`; a rebuild
   (`build.sh` uses `--no-cache`) can pull a newer discord.py. Check
   `pip list` inside the container and discord's own log lines.
3. Recovery gave up: `on_ready` recovery failure calls
   `clear_stream_state()` (sets is_active False), so it never retries after
   one failed boot-time resume. `on_ready` also re-fires on gateway
   re-identify and re-spawns the pipeline each time.
4. Sox merge from file 03 (`remix 1 1`) never ran against real hardware;
   still the standing unverified item.

## Changes made (bot.py)
- `CAPTURE_LOG_FILE` (default `$DATA_DIR/capture.log`): pipeline stderr is
  appended there, preceded by a `--- <ts> spawn <type>: <cmd>` header.
- `log = logging.getLogger("streambot")`; `bot.run()` already installs a root
  handler so these show in `docker compose logs`.
- `FifoPCMReader`: tracks `underrun_frames`; logs one WARNING after
  `UNDERRUN_WARN_SECONDS` (default 5) of pure silence, INFO on resume.
- `pipeline_watchdog()` (started in `setup_hook`): every `WATCHDOG_INTERVAL`
  (5s) checks `hardware_process.poll()`. If it died while
  `bot.expected_pipeline_running`, logs exit code + capture-log tail and
  respawns `bot.last_active_source`, up to `WATCHDOG_MAX_RESTARTS` (5). Also
  logs ERROR when a voice client is connected but not playing.
- `vc.play(..., after=_on_playback_end)` logs error/non-error end.
- `stop_active_hardware_process()` clears `expected_pipeline_running` so
  deliberate stops (`/stream off`, scan, sleep) are not "recovered".
- Dockerfile: fixed `PYTHONTONTWRITEBYTECODE` typo (file 04 item).
- New `tests/test_diagnostics.py` (5 tests, incl. first coverage of
  `FifoPCMReader`). Suite: 267 passing, 95.6% coverage.

## Next steps for whoever picks this up (needs the live host)
1. `docker compose logs --tail 200 discord-bot` and `docker compose exec
   discord-bot tail -n 50 /data/capture.log` - the answer should now be there.
2. `docker compose exec discord-bot pip list | grep -i -E "discord|nacl|davey"`;
   consider pinning versions in the Dockerfile.
3. Make `on_ready` recovery retry (with backoff) instead of wiping state on
   first failure; guard against re-running recovery when already connected.
4. Consider reattaching playback automatically when the watchdog sees a
   connected-but-not-playing voice client (needs a non-interaction entry
   point into `execute_stream_pipeline`).
5. Add `CAPTURE_LOG_FILE`, `WATCHDOG_INTERVAL`, `WATCHDOG_MAX_RESTARTS`,
   `UNDERRUN_WARN_SECONDS` to `.env.example`/README (not done yet).
6. capture.log grows unbounded (append only); add rotation if it matters.

---

## UPDATE (session 2, live-host findings from the user)
Observed on the host (aarch64, Debian trixie ffmpeg 7.1.5, discord.py 2.7.1,
davey 0.2.0, PyNaCl 1.6.2):
- Test tone ALSO silent -> not SDR/mic related.
- Spawned cmd is correct; ffmpeg alive; FIFO floods (287MB in 2s via cat,
  ffmpeg has no -re); bot's FifoPCMReader is attached (fd 11 ro + fd 3 rw).
- Voice handshake completes, no "playback ended" after the latest connect,
  state.json volume_level = 1.0 (volume hypothesis REJECTED).
- No dave/mls log lines at INFO (discord.py logs DAVE at DEBUG only).
- Watchdog logged exit codes 0 and 251 around manual restarts; likely
  races with deliberate restarts (possible false positives), unconfirmed.
- Zombie [ffmpeg] <defunct> accumulate: bot is PID 1 and never reaps.
  Fixed by `init: true` in docker-compose.yml.
=> Bot-side path looks healthy; suspects now: DAVE/E2EE not ready (audio
   encrypted/unsendable), UDP packets not being sent/received, or
   Discord-side client mute/volume on the bot.
Added: `/stream diag` (samples vc.sequence over 2s: expect ~100 packets;
reports dave_can_encrypt, dave_version, playing, reader state) and
LOG_LEVEL env (set DEBUG to see discord.py DAVE/voice debug logs).
Next: run `/stream diag` while the tone plays, and LOG_LEVEL=DEBUG logs.

---

## UPDATE 2 - ROOT CAUSE LOCATED (strong evidence)
`/stream diag` on the host: playing True, packets_sent_in_2s=100 (== expected),
reader healthy, volume 1.0, BUT `dave_version: 1` and `dave_can_encrypt: False`.
discord.py 2.7.1 `VoiceClient._get_voice_packet` sends the raw opus frame
UNENCRYPTED when `dave_session` is not `ready`. Channel requires DAVE E2EE so
listeners drop it: silent output, zero errors (DAVE is logged at DEBUG only).
So the outage is the DAVE/MLS handshake never completing, NOT capture/FIFO/volume.
Versions on host: discord.py 2.7.1, davey 0.2.0, PyNaCl 1.6.2, aarch64.
Code added: watchdog detects "dave protocol != 0 and not can_encrypt for
DAVE_STUCK_SECONDS (15)", logs ERROR and tries `reinit_dave_session()` once.
Open / next: run with LOG_LEVEL=DEBUG and look for "MLS ... processed",
"Set MLS external sender", `_recover_from_invalid_commit`; try pinning davey
(0.1.7 etc.) or discord.py (2.7.0) in Dockerfile; test clean (re)connect.

---

## UPDATE 3 - DEBUG logs from host: handshake LOOKS successful but ready stays False
LOG_LEVEL=DEBUG showed a clean sequence: op4 (dave_protocol_version 1) ->
"Set MLS external sender" -> "MLS welcome processed for transition id N" ->
transition executed. No invalid-commit/exception. Yet discord.py's
`can_encrypt` (= protocol!=0 and dave_session.ready) was still False 15s
later, so raw packets go out unencrypted. No proposals line seen (server
sent a Welcome directly). Unexplained: why davey `ready` stays False after a
successful process_welcome (davey 0.2.0, aarch64, discord.py 2.7.1).
Changed: auto `reinit_dave_session()` is now OPT-IN (DAVE_AUTO_REINIT=1)
since it may discard a valid session; `/stream diag` and the watchdog now
dump davey internals (status, ready, can_encrypt, epoch, user_ids,
own_leaf_index, encryption stats, pending transitions).
Next: run `/stream diag` right after a fresh `/stream on`; compare
davey 0.1.7 vs 0.2.0 (pin in Dockerfile); check if other members are in the
channel (user_ids) - a lone bot may never get an active group.

---

## UPDATE 4 - ROOT CAUSE CONFIRMED (by source reading + host diag): davey 0.2.0 incompatibility
Host diag: dave_status=active, epoch 22, 3 users, own_leaf=1, BUT ready=False,
can_encrypt=False. davey 0.2.0 CHANGELOG (released 2026-11-01) - BREAKING:
`process_commit()`/`process_welcome()` no longer update keys; caller must call
`prepare_transition(id, protocol_version)` and then `execute_transition(id)`.
discord.py 2.7.1 (gateway.py) only calls process_proposals/process_commit/
process_welcome and never prepare/execute_transition (it tracks its own
`dave_pending_transitions` dict), so `is_ready` is never set True, discord.py's
`can_encrypt` stays False, `_get_voice_packet` sends UNENCRYPTED opus, Discord
clients drop it. Silent, no errors. "Stopped working" = Dockerfile installed
unpinned `davey`; a rebuild after 2026-11-01 pulled 0.2.0.
FIX: Dockerfile pins `davey>=0.1.7,<0.2` (0.1.7 has `ready`, no transition API,
process_welcome readies the session). bot.py logs an ERROR at startup
(`_check_davey_compat`) if davey>=0.2 is installed.
Verify after rebuild: `/stream diag` -> dave_ready True, dave_can_encrypt True.
Long-term: upgrade discord.py once a release supports davey 0.2 (check its
release notes), then drop the pin. Lesson: pin all pip deps in the Dockerfile.
Earlier hypotheses (capture pipeline, FIFO, volume, watchdog false-positives)
were rejected by host evidence; the diagnostics/watchdog stay as useful tooling.

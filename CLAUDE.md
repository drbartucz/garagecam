# CLAUDE.md

Garage monitor for a Raspberry Pi 4B: temperature alarm with Twilio text, voice-call and siren escalation, motion clips, daily noon check text, live MJPEG view through a Cloudflare Tunnel. The README covers hardware, wiring and setup.

## Commands

```bash
pip install -r requirements-dev.txt && pip install -e . --no-deps   # dev setup on a PC
pytest                                    # all tests; no hardware needed
python -m garagecam                       # run (reads ./.env); SIMULATE=true fakes hardware
python -m garagecam --check-config        # validate .env and try each part (OK/FAIL per part)
python -m garagecam --test-text           # send one real text with a picture (no email)
python -m garagecam --test-email          # send one real email with the picture attached (no text)
python -m garagecam --read-sensors [--watch]  # print temp/humidity and PIR readings, save a picture
python -m garagecam --text "message"      # text exactly this, no picture
python -m garagecam --daily-check         # send the daily check now (via the running service if up)
```

On the Pi: `bash scripts/install.sh` once, then `sudo systemctl restart garagecam` and `journalctl -u garagecam -f`.

## Map of src/garagecam

- `config.py` – every setting, from env vars. Add new settings here, in `.env.example`, and in the README "Settings (.env)" tables. Blank (`NAME=`) always means the default (use `choice()` for text settings, never `g(name, default)` alone, which returns ""). Blank settings are collected in `Config.blank_defaults` (plus `NETWATCH_*`/`AUTODEPLOY_*`), and `GarageCam._warn_blank_defaults` emails that list at start, again only when it changes (`DATA_DIR/blank_defaults_warned.txt`).
- `temperature.py` – sensors (BME280, SHT31, Sim) and `TempMonitor`, the pure alert logic (high, rapid rise, low, sensor failure).
- `camera.py` – picamera2 pipeline (H.264 on main into `CircularOutput2` for pre-motion clips, MJPEG on lores for the live view), `SimCamera`, `MotionDetector`.
- `overlay.py` – date and time (12-hour, AM/PM, `TIMEZONE`) burned into every frame of main and lores by a picamera2 `pre_callback`, so live view, clips and snapshots carry it; `motion_frame` blanks its box.
- `alarm.py` – `AlarmManager`: text, siren, call rounds until acknowledged; remote siren on/off (`sound_siren`, `silence`).
- `notify.py` – Twilio texts/calls, TwiML, HMAC-signed expiring picture/clip links. `Notifier.alert(body, picture, level)` sends motion/temperature alerts by `MOTION_ALERT_LEVEL`/`TEMP_ALERT_LEVEL` (0 none, 1 text, 2 email, 3 both; `config.alert_channels`). `Notifier.text()` also emails every other text (via `mailer.py`) unless `email=False` (the daily check is emailed only when Twilio doesn't accept it: `GarageCam.deliver_daily`); `Notifier.email()` sends email only.
- `clipjoin.py` – joins a motion alert's clip parts (first + rest) into one MP4 by PyAV remux, no re-encode.
- `mailer.py` – SMTP email backup (`Mailer`, `build_message`): picture attached up to `EMAIL_MAX_ATTACH_MB`, links in the body.
- `gpio.py` – siren relay (auto-off timer), PIR, and the optional siren/12 V adapter feedback wires (`SirenPower`, `SupplyPower`) via gpiozero.
- `storage.py` – file layout under DATA_DIR, event/temperature logs, state.json, retention cleanup.
- `backup.py` – off-site backup to Cloudflare R2 (`R2_*` settings; blank `R2_ACCOUNT_ID` = off). `Backup` worker thread uploads finished files under `clips/` and `snapshots/` (stdlib SigV4 `PUT`, no boto3): `done(path)` first (the app calls it for each picture, a motion alert's `_first` part at the split, the joined full clip, and clips outside an alert), then a scan every 60 s, newest first, skipping the clip being recorded (`GarageCam._recording`), files changed in the last 20 s, `.joining` files and `_rest` parts under 10 min old. Uploaded files listed in `DATA_DIR/backup_uploaded.txt` (path, size). Failures back off 30 s to 10 min; health part "backup" fails after `BACKUP_ALERT_MIN`. R2 deletes after 30 days by the bucket's lifecycle rule; the Pi never deletes in R2.
- `health.py` – `Health`: per-part working/not-working status and the fail/fix texts; `explain()` turns hardware errors into plain reasons.
- `checks.py` – command line options (`--check-config`, `--read-sensors`, `--test-text`, `--test-email`, `--text`, `--daily-check`), without building the whole app.
- `netwatch.py` – network watchdog, its own root systemd unit (`deploy/garagecam-netwatch.service`, system python3, stdlib only: don't import other garagecam modules). Pings router + `NETWATCH_HOSTS` over eth0; `Watch` is the pure switch logic (WiFi radio on after `NETWATCH_FAILS` misses, off after `NETWATCH_RECOVER_SEC` working). Writes `/run/garagecam-net/state.json`; the app reads it as the "network" part (`GarageCam._check_network`, off with `SIMULATE`).
- `autodeploy.py` – auto-deploy, run once a minute by `deploy/garagecam-deploy.timer` (root oneshot, system python3, stdlib only: don't import other garagecam modules). `git ls-remote`; on a new commit: wait if alarm/siren (app's `/api/status`), refuse on edited tracked files or Pi-only commits, fast-forward, pip if `requirements.txt`/`pyproject.toml` changed, rewrite installed units if `deploy/` changed, smoke test (imports + `Config.from_env()`), restart enabled `garagecam`/`garagecam-netwatch`, check still up after `AUTODEPLOY_SETTLE_SEC`. Texts via `python -m garagecam --text` by `AUTODEPLOY_TEXT_LEVEL` (0 none, 1 failures, 2 both; default 2). On failure: roll back (`AUTODEPLOY_ROLLBACK`), remember the failed commit in `/var/lib/garagecam-deploy/state.json`. git/pip run as the repo owner (child process switches user via `subprocess` `user=`, not runuser, so no PAM log lines each minute).
- `app.py` – `GarageCam` wires it all and runs the temperature, motion and schedule threads. Each hardware part is opened in `_open_*`, retried from the schedule loop, and reported through `self.health`.
- `web.py` – Flask routes. `/m/*` and `/twilio/*` are public (public destination overrides in the one Cloudflare Access app) and must stay protected by signature checks; everything else sits behind Cloudflare Access.

## Rules

- Hardware libraries (`picamera2`, `libcamera`, `gpiozero`, `board`, `adafruit_*`) are imported inside the classes that need them, so the package imports and tests run on Windows/Linux without them. Keep it that way, and give any new hardware a Sim stand-in.
- On the Pi, numpy, Pillow, picamera2 and gpiozero come from apt into a `--system-site-packages` venv. Don't add them to `requirements.txt`.
- Never commit `.env` or anything under `data/`. Phone numbers, email addresses, Twilio credentials and the SMTP password/token live only in `.env`.
- A missing or broken part must never stop the service: open hardware in a try, mark it in `GarageCam.health` with a plain reason, give it a retry, and keep the rest running.
- Safety-critical paths: the siren must always have an auto-off, alarm calls must have a round limit, and failures in one notification must not stop the others.
- Twilio validates the public URL it called: rebuild it from `PUBLIC_BASE_URL` + request path, not from the local request URL.
- Times shown to the user are America/Chicago. The Pi's system time zone is set to it by install.sh.
- Line endings are LF (`.gitattributes`); the repo is edited on Windows but runs on Linux.

## Current status

Code work only; hands-on setup steps live in John's Todoist, not here. Update this section when something gets verified on the Pi.

**Verified (off the Pi only, 2026-12-05):** `pytest` passes (24 tests: alert logic, config, signed links, TwiML, alarm escalation and ack, retention, daily-check timing, a simulated end-to-end run, remote siren by text reply and web button). `SIMULATE=true` runs the web page, MJPEG stream and dry-run texts on a PC. 2026-12-13: 39 tests, adding part health (missing sensor at start, sensor dying and coming back, busy siren pin, unusable DATA_DIR, motion source fallback, `--check-config` per part, `--test-text` without a camera, `--read-sensors`, `--text`, `--daily-check` with and without the service running). 2026-12-13 (code review fixes): 64 tests, adding siren starts before a stuck camera or Twilio send, Acknowledge during a stuck text keeps the siren off with no new call rounds, relay failure still texts and calls, siren cap not extended by repeats or the test button, rejected settings (`DAILY_CHECK_TIME=25:00`, zero or nan timings, bad time zone), daily check retries only missing numbers (3 tries, 10 min apart) and survives a restart, heartbeat keeps running when state.json can't be written, `--daily-check` reports queued/not accepted and doesn't resend after a timeout. Re-review fixes: 69 tests (65 pass and 4 skip without NumPy), adding acknowledge can't silence a newer alarm, refused OFF shows the siren as uncertain and retries OFF every 5 s, a hung camera gives a text without a picture (10 s for app snapshots, 15 s for alarm pictures), DATA_DIR under /mnt or /media must be a mounted drive. Second re-review: 72 tests, adding the voice reply to pressing 1 says the siren may still be sounding when OFF was refused, and an ON while a refused OFF is being retried is refused and doesn't cancel the retry or move the shutoff. Email backup (2026-12-13): 91 tests, adding email settings, picture attached or skipped over the size cap, STARTTLS sign-in, a mail server failure marks Email not working without raising, every text is emailed (not reply-only texts or daily-check retries), the clip-link email after an alerted clip ends (none in the cooldown or with no clip file), and signed /m/clips/ links. Then 95: `--test-text` sends no email, `--test-email` sends no text, `--test-email` with email off, the daily check is emailed only when a text isn't accepted (and not again on retries). Three-stage motion alerts: 116 tests (alert, first-clip link after FIRST_CLIP_SEC, full clip after the parts are joined; short motion skips stage 2; cooldown clips send nothing; 5-min cap says still going; join failure sends the second part; camera down sends only the alert; PyAV join keeps frames evenly spaced). Siren feedback wires (2026-12-13): 107 tests, adding ON with no power, power while off (stuck relay), short mismatches ignored, no verdict while a refused OFF is retried, a "no power" fault kept until the siren gets power, adapter unplugged and back, pin clashes in settings, `--check-config` catching a stuck relay or missing adapter, and the app texting both. Alert levels (2026-12-15): 126 tests, adding defaults (motion 1, temperature 3) and rejected values, text/email routing per level, motion at 0 saving clips with no messages, motion email-only without the SIREN hint, and a temperature alarm at 2 or 0 still sounding the siren and calling (level 2 emails, says Acknowledge on the live view page instead of reply OK). Timestamp overlay (2026-12-16): 138 tests, adding the 12-hour Central stamp text (CST/CDT, midnight and noon), drawing on colour, grey and padded YUV420 frames in all four corners, a fixed-size box, motion detection ignoring the ticking clock, the stamp in simulated snapshots, and TIMESTAMP_* settings checks.

WiFi backup (2026-12-16): 157 tests, adding the switch logic (3 misses in a row, a success resets, 2 minutes working before switching back, WiFi left on by a reboot or turned off mid-outage), .env parsing and refused settings (a host or interface starting with `-`), router-or-internet probing over eth0 with the last router remembered, the service switching with fake `ip`/`ping`/`nmcli` and writing the state file, reconnect requests when WiFi isn't joined or eth0 has no address, the app's one text each way, missing or stale watchdog, the daily check's network line, and `--check-config`. Then 159: a part health text that couldn't be sent (no network yet) is retried every minute with the reasons as they are then, and no "Working again: Twilio texts" after it gets through.

Blank settings (2026-12-16): 194 tests pass (1 skipped), adding blank `NAME=` meaning the default for every setting (it used to stop the app for CAMERA, TEMP_SENSOR, MOTION_SOURCE, TIMEZONE, DAILY_CHECK_TIME), `.env.example` loading with all its blanks, and the warning email listing blank settings sent once per change and retried after a failed send. Not yet verified on the Pi.

Auto-deploy (2026-12-16): 180 tests, adding (with real git against a local "GitHub") nothing new does only ls-remote, a new commit pulled and both services restarted, netwatch not installed, pip only when requirements change, units rewritten only if installed, code that won't load rolled back before any restart, a crash loop after restart rolled back, rollback off, rollback that also fails, failed commit not retried (or texted) until a newer push or `--retry`, waiting during an alarm or siren, edits and Pi-only commits never overwritten, `.env` untouched, GitHub unreachable is quiet, settings.

Off-site backup (2026-12-16): 212 tests pass (1 skipped), adding SigV4 signing against the AWS documented example and botocore, the R2 PUT request and an R2 refusal, which files a scan picks (newest first; not the clip being recorded, unsettled files, `.joining`, empty, or `_rest` parts under 10 min), `done()` files first, the uploaded list surviving a restart and a changed size uploading again, list cleanup after retention, retry back-off and recovery, a file deleted before upload, R2 settings checks, the `--check-config` line, the app marking the first part, the full clip and a cooldown clip, the health part failing only after `BACKUP_ALERT_MIN`, and the daily check's "files waiting" line. Not yet run against real R2 or on the Pi.

**Verified on the Pi (2026-12-16):** auto-deploy: the timer found bdae666 on GitHub (`git ls-remote` with no password), pulled it as jbartucz, restarted garagecam and garagecam-netwatch, and they stayed up ("Deployed bdae666").

**Verified on the Pi (2026-12-13):** test email through smtp.protonmail.ch, motion email and clip-link email, and three-stage motion alerts with working links.

**Not yet run on real hardware:**
- WiFi backup (`garagecam-netwatch`): switch to WiFi on unplug verified 2026-12-16 (joined SSJB); still to check: health text retry, switch back, `ping -I eth0` while WiFi is the default route, nmcli radio on/off joining the saved WiFi, eth0 coming back on its own after the bridge returns, unplug/replug test.
- Siren feedback wires (`SIREN_FEEDBACK_GPIO=22`, `SIREN_SUPPLY_GPIO=23`, 10k/3.3k dividers): readings on gpiozero, the 1 s settle time with the real relay, Test siren clearing a "no power" fault.
- Part health with real failures: SHT31 unplugged at start and mid-run (Blinka error text, reopen after reconnect), service running while `--check-config` / `--test-text` run, camera reopen after a failure.
- Timestamp overlay (`overlay.py`, picamera2 `pre_callback` + `MappedArray` on main and lores): shows on live view, clips and snapshots; CPU cost at 15 fps; `fonts-dejavu-core` present.
- picamera2 pipeline: H.264 on main + MJPEG on lores at the same time, `CircularOutput2`/`PyavOutput` clips, snapshots from `RGB888` main (colour order), Camera Module 3 autofocus. Most likely to need fixes.
- Motion tuning (`MOTION_PIXEL_THRESHOLD`, `MOTION_AREA_PCT`) with the IR light at night, and PIR + camera agreement timing (2 s window).
- SHT31/BME280 reads through Blinka; siren relay and PIR through gpiozero on Bookworm/Trixie.
- Live Twilio: MMS picture fetch through the tunnel and Access bypass, call TwiML and the `/twilio/ack` signature check behind Cloudflare, `/twilio/sms` replies (OK, SIREN, OFF) and the TwiML `<Message>` help replies.
- Auto-deploy on the Pi: `subprocess` `user=` switch (replaced runuser after the first test), rollback and the failure text with real services.
- `scripts/install.sh` and the systemd unit on a fresh Pi OS (the unit no longer waits for /mnt/ssd; data is in `~/garagecam-data`).

**Known gaps / ideas:**
- No check of the `Cf-Access-Jwt-Assertion` header; the app relies on binding to 127.0.0.1 and Cloudflare Access. Web POSTs are refused when `Origin` is another site (CSRF guard).
- If the service starts after noon and today's check hasn't gone out, it sends the daily check right away.

# CLAUDE.md

Garage monitor for a Raspberry Pi 4B: temperature alarm with Twilio text, voice-call and siren escalation, motion clips, daily noon check text, live MJPEG view through a Cloudflare Tunnel. The README covers hardware, wiring and setup.

## Commands

```bash
pip install -r requirements-dev.txt && pip install -e . --no-deps   # dev setup on a PC
pytest                                    # all tests; no hardware needed
python -m garagecam                       # run (reads ./.env); SIMULATE=true fakes hardware
python -m garagecam --check-config        # validate .env
python -m garagecam --test-text           # send one real text with a picture
```

On the Pi: `bash scripts/install.sh` once, then `sudo systemctl restart garagecam` and `journalctl -u garagecam -f`.

## Map of src/garagecam

- `config.py` – every setting, from env vars. Add new settings here, in `.env.example`, and in the README if user-facing.
- `temperature.py` – sensors (BME280, SHT31, Sim) and `TempMonitor`, the pure alert logic (high, rapid rise, low, sensor failure).
- `camera.py` – picamera2 pipeline (H.264 on main into `CircularOutput2` for pre-motion clips, MJPEG on lores for the live view), `SimCamera`, `MotionDetector`.
- `alarm.py` – `AlarmManager`: text, siren, call rounds until acknowledged; remote siren on/off (`sound_siren`, `silence`).
- `notify.py` – Twilio texts/calls, TwiML, HMAC-signed expiring picture links.
- `gpio.py` – siren relay (auto-off timer) and PIR via gpiozero.
- `storage.py` – file layout under DATA_DIR, event/temperature logs, state.json, retention cleanup.
- `app.py` – `GarageCam` wires it all and runs the temperature, motion and schedule threads.
- `web.py` – Flask routes. `/m/` and `/twilio/` are public (Cloudflare Access bypass) and must stay protected by signature checks; everything else sits behind Cloudflare Access.

## Rules

- Hardware libraries (`picamera2`, `libcamera`, `gpiozero`, `board`, `adafruit_*`) are imported inside the classes that need them, so the package imports and tests run on Windows/Linux without them. Keep it that way, and give any new hardware a Sim stand-in.
- On the Pi, numpy, Pillow, picamera2 and gpiozero come from apt into a `--system-site-packages` venv. Don't add them to `requirements.txt`.
- Never commit `.env` or anything under `data/`. Phone numbers and Twilio credentials live only in `.env`.
- Safety-critical paths: the siren must always have an auto-off, alarm calls must have a round limit, and failures in one notification must not stop the others.
- Twilio validates the public URL it called: rebuild it from `PUBLIC_BASE_URL` + request path, not from the local request URL.
- Times shown to the user are America/Chicago. The Pi's system time zone is set to it by install.sh.
- Line endings are LF (`.gitattributes`); the repo is edited on Windows but runs on Linux.

## Current status

Code work only; hands-on setup steps live in John's Todoist, not here. Update this section when something gets verified on the Pi.

**Verified (off the Pi only, 2026-12-05):** `pytest` passes (24 tests: alert logic, config, signed links, TwiML, alarm escalation and ack, retention, daily-check timing, a simulated end-to-end run, remote siren by text reply and web button). `SIMULATE=true` runs the web page, MJPEG stream and dry-run texts on a PC.

**Not yet run on real hardware:**
- picamera2 pipeline: H.264 on main + MJPEG on lores at the same time, `CircularOutput2`/`PyavOutput` clips, snapshots from `RGB888` main (colour order), Camera Module 3 autofocus. Most likely to need fixes.
- Motion tuning (`MOTION_PIXEL_THRESHOLD`, `MOTION_AREA_PCT`) with the IR light at night, and PIR + camera agreement timing (2 s window).
- SHT31/BME280 reads through Blinka; siren relay and PIR through gpiozero on Bookworm/Trixie.
- Live Twilio: MMS picture fetch through the tunnel and Access bypass, call TwiML and the `/twilio/ack` signature check behind Cloudflare, `/twilio/sms` replies (OK, SIREN, OFF) and the TwiML `<Message>` help replies.
- `scripts/install.sh` and the systemd unit on a fresh Pi OS.

**Known gaps / ideas:**
- No check of the `Cf-Access-Jwt-Assertion` header; the app relies on binding to 127.0.0.1 and Cloudflare Access. Web POSTs are refused when `Origin` is another site (CSRF guard).
- If the service starts after noon and today's check hasn't gone out, it sends the daily check right away.

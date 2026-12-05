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
- `alarm.py` – `AlarmManager`: text, siren, call rounds until acknowledged.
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

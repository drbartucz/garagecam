# garagecam

Monitor the temperature and camera in a detached garage with a Raspberry Pi 4B.

- **Fire and heat alarm.** Above **150°F**, or a rise of **15°F per minute or faster**, it texts everyone a picture, sounds a siren in the garage, and **phones everyone every 3 minutes until someone presses 1**. You can also silence it by replying `OK` to the text or from the web page.
- **Motion.** A motion alert comes in three texts: right away with a picture and the live cam link; about 10 seconds later a link to the first 10 seconds of video; and when the motion has stopped for 30 seconds (or after 5 minutes) a link to the full clip, which starts 5 seconds before the motion. At most one alert every 10 minutes; clips are always saved.
- **Alert levels.** In `.env`, `MOTION_ALERT_LEVEL` and `TEMP_ALERT_LEVEL` choose how motion and temperature alerts reach you: `0` no alerts, `1` text only, `2` email only, `3` text and email. Defaults: motion `1` (text only), temperature `3` (both). They don't change the siren or the phone calls (`SIREN_ENABLED`, `CALLS_ENABLED`). With motion at `0`, clips are still saved.
- **Remote siren.** If a motion picture shows someone who shouldn't be there, reply `SIREN` to any garage text, or press **Sound siren** on the live view page. Reply `OFF` (or press **Stop siren**) to silence it; it shuts off by itself 5 minutes after it started (`SIREN_MAX_SEC`); more SIREN replies don't make it run longer, and the 3-second **Test siren** button does nothing while the siren is sounding. Everyone on the alert list gets a text saying who turned it on or off.
- **Email backup.** Alerts go by email as their alert level says (temperature by default; motion only at level 2 or 3), and every other text except the daily check, such as siren and part health, is also emailed (picture attached) through any SMTP account, Proton Mail by default. Email is a status like the other parts: if the mail server stops taking emails you get a text.
- **Daily check.** At **12:00 noon Central** every day you get a text with a picture, the temperature, the 24-hour low and high, motion count, disk space, WiFi signal and Pi health. If Twilio doesn't accept it for a number, it tries that number again up to 3 times, 10 minutes apart; numbers that already got it aren't texted twice. It is emailed only if Twilio doesn't accept the first try for some number.
- **WiFi backup.** The Pi runs on Ethernet through the UniFi bridge with its WiFi off. A small watchdog service pings the router and the internet over Ethernet every 30 seconds; after 3 misses in a row it turns the Pi's WiFi on, and once Ethernet has worked again for 2 minutes it turns WiFi off. You get one text when it moves to WiFi and one when it's back on wired, and the noon check says which it's on.
- **Offline alert.** The Pi checks in with [Healthchecks.io](https://healthchecks.io) every 5 minutes. If power or WiFi goes out, Healthchecks.io alerts you, because the Pi can't.
- **Live view.** A live camera page at `https://garagecam.bartucz.com`, behind a Cloudflare login, through a Cloudflare Tunnel. No router ports are opened.
- **30 days** of clips, pictures, temperature logs and events are kept on the Pi's USB boot drive, in `~/garagecam-data`.

All thresholds and timings are settings in `.env` (see [.env.example](.env.example)).

## Parts list

Prices are rough and change often.

| Part | Notes | Approx. |
|---|---|---|
| Raspberry Pi 4B (2 GB or more) | | $45–55 |
| Official 5.1 V 3 A USB-C power supply | Under-voltage causes odd failures. | $8 |
| Raspberry Pi Camera Module 3 **NoIR** (wide is nice for a garage) | Pi 4 needs the standard 15-pin cable that comes with it. | $25–35 |
| 850 nm IR illuminator with built-in light sensor (12 V) | Night vision for the NoIR camera. Has its own power. | $15–25 |
| Temperature sensor: **SHT31** breakout (or BME280) | SHT31 is rated to 257°F, BME280 to 185°F. Both are fine for a 150°F alarm. | $10–15 |
| PIR motion sensor (HC-SR501 or Adafruit PIR) | Motion counts only when the camera and the PIR agree (`MOTION_SOURCE=both`, the default), which cuts false alarms from bugs, shadows and headlights. | $5–10 |
| 1-channel 5 V relay module, **active-high** trigger | Switches the siren. See the wiring note. | $5–8 |
| 12 V piezo siren, 110–120 dB, plus 12 V 2 A power supply | | $15–25 |
| 128 GB or larger USB 3 flash drive (or SSD) to boot from | Holds the OS and 30 days of clips; no microSD card. SD cards wear out under constant writes. | $20–30 |
| Case with ventilation, mounted away from heat sources | The Pi itself should stay under ~120°F air temperature in normal use. | $10–15 |
| **Network: 2× Ubiquiti NanoStation 5AC Loco** (or similar point-to-point bridge pair) | For 150 ft line of sight this is far more reliable than a WiFi dongle through a window. One at the house plugged into your router, one at the garage plugged into the Pi's Ethernet port. | ~$100 pair |
| Alternative: USB WiFi adapter with external antenna (Alfa AWUS036ACM) | Cheaper, works if the house WiFi reaches the garage window. | $35–45 |

## Wiring

Pin numbers are the physical pins on the 40-pin header.

```
Temperature sensor (I2C)          PIR sensor                Siren relay module
  VIN  -> pin 1  (3.3 V)            VCC -> pin 2  (5 V)       VCC -> pin 4  (5 V)
  GND  -> pin 6                     GND -> pin 9              GND -> pin 14
  SDA  -> pin 3  (GPIO2)            OUT -> pin 11 (GPIO17)    IN  -> pin 13 (GPIO27)
  SCL  -> pin 5  (GPIO3)
                                                              Relay COM/NO switches +12 V to the siren.
```

- Put the temperature sensor 1–2 m from the Pi on a cable, near the ceiling where heat collects, so the Pi's own warmth doesn't skew it.
- Use an **active-high** relay module, or set `SIREN_ACTIVE_HIGH=false` for an active-low one. GPIO27 is pulled low at boot, so an active-low relay would sound the siren every time the Pi boots until the service starts.
- Never run the siren's 12 V through the Pi. The relay only switches the separate 12 V supply.
- The HC-SR501 output is 3.3 V, so it connects straight to the Pi.
- The IR illuminator runs on its own 12 V supply and turns itself on in the dark.

### Siren feedback wires (optional, recommended)

The Pi only switches the relay's input pin, so on its own it can't tell whether the siren really gets power. Two resistor dividers let it read the 12 V side safely: each one turns 12 V into about 2.8 V on a GPIO pin.

```
12 V adapter +  ──┬──────────── relay COM                relay NO ──┬──────── siren red (+)
                  │                                                  │
                10 kΩ                                              10 kΩ
                  ├──── pin 16 (GPIO23) "supply"                     ├──── pin 15 (GPIO22) "siren"
                3.3 kΩ                                             3.3 kΩ
                  │                                                  │
12 V adapter − ───┴───────── pin 20 (GND) ───────────────────────────┴──────── siren black (−)
```

- The 12 V adapter's minus must be tied to a Pi ground pin (pin 20), or the Pi reads nothing.
- Put the 10 kΩ on the 12 V side and the 3.3 kΩ on the ground side. Swapped, the pin would get about 9 V and could be damaged. If you have a multimeter, check each middle point reads 2.7 to 3.1 V with the siren on before connecting it to the Pi.
- 22 kΩ over 6.8 kΩ works too. Keep the pin under 3.3 V even if the adapter runs at 13 V.
- Then set `SIREN_FEEDBACK_GPIO=22` and `SIREN_SUPPLY_GPIO=23` in `.env` and restart.

What it reports, as a part-health text (once when it fails, once when it's fixed):

- **Siren power (feedback wire):** the siren was switched ON but got no 12 V (relay didn't close, adapter unplugged, or a loose wire), or the siren has power while it should be off (relay stuck ON: unplug the adapter to silence it). A "no power" fault clears the next time the siren gets power, for example from the **Test siren** button.
- **Siren 12 V adapter:** the adapter is unplugged or dead, noticed within a second or two at any time.

`--check-config` reads both wires with the relay off: it catches a stuck relay and a missing adapter. Only **Test siren** on the web page proves the siren wire itself, since a loose siren wire and a silent siren read the same. After pressing it, reload the page: the part list shows whether the siren got power.

## Setup

### 1. Raspberry Pi

1. Flash **Raspberry Pi OS Lite (64-bit)** onto the USB flash drive with Raspberry Pi Imager. In its settings set the hostname (`garagecam`), your user, WiFi (or skip it if you use the bridge's Ethernet), and turn on SSH.
2. Boot the Pi from the USB drive, with no microSD card in it. If it won't boot from USB, its bootloader only tries the SD card: in Imager choose **Misc utility images > Bootloader > USB Boot**, write that to a spare microSD card, boot the Pi from it once (the green light blinks steadily when done), then remove the card. Clips and logs go to `~/garagecam-data` on the same drive (`DATA_DIR`), so there is nothing to mount.
3. Get the code and install:
   ```bash
   sudo apt install -y git
   git clone https://github.com/drbartucz/garagecam.git && cd garagecam
   bash scripts/install.sh
   ```
4. Check the hardware: `rpicam-hello --list-cameras` should list the camera, and `i2cdetect -y 1` should show `44` (SHT31) or `76`/`77` (BME280). Then `.venv/bin/python -m garagecam --check-config` tries each part (storage, temperature sensor, camera, PIR, siren relay, wired network, Twilio) and prints OK or FAIL with the reason for each. Stop the service first (`sudo systemctl stop garagecam`), since it holds the camera and the GPIO pins.

### 2. Email backup (optional)

1. Proton Mail (paid plan, custom domain): in Proton open **Settings > All settings > IMAP/SMTP > SMTP tokens**, press **Generate token**, name it `garagecam`, and pick the sending address (for example `garagecam@bartucz.com`). Copy the token: it is shown once.
2. In `.env` set `SMTP_HOST=smtp.protonmail.ch`, `SMTP_PORT=587`, `SMTP_USER=` that address, `SMTP_PASSWORD=` the token, and `ALERT_EMAILS=` who gets the emails (comma separated). Other providers work the same way with their own server and port (465 means SSL).
3. `--check-config` signs in to the mail server without sending; `--test-email` sends only a test email (picture attached), and `--test-text` only a test text.

### 3. Twilio

1. In `.env`, set `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_FROM_NUMBER`, and `ALERT_PHONE_NUMBERS` (comma separated, like `+16125551234,+16125555678`).
2. For text replies (`SIREN`, `OFF`, `OK`): in the Twilio console open your number (or its Messaging Service), and under "A message comes in" set **Webhook, HTTP POST** to `https://garagecam.bartucz.com/twilio/sms`. Only replies from `ALERT_PHONE_NUMBERS` with a valid Twilio signature are acted on. Don't use `STOP`: Twilio treats it as unsubscribing from all texts (reply `START` to undo that). If the number already uses a webhook for something else, the remote siren still works from the web page.
3. Calls need no Twilio setup. The Pi passes the call script to Twilio directly, and Twilio reports the keypress to `https://garagecam.bartucz.com/twilio/ack`.
4. Test: `.venv/bin/python -m garagecam --test-text`. It works while the service runs, but then the text comes without a picture because the service holds the camera.

Texts with pictures (MMS) are only sent to US and Canadian numbers by Twilio.

### Command line tools

Run these from the garagecam folder on the Pi:

| Command | What it does |
|---|---|
| `.venv/bin/python -m garagecam --check-config` | Checks `.env` and tries each part, printing OK or FAIL with the reason. Stop the service first. |
| `.venv/bin/python -m garagecam --read-sensors` | Prints the temperature, humidity and PIR state, and saves a camera picture. Add `--watch` for a new line every 2 seconds until Ctrl+C. Stop the service first. |
| `.venv/bin/python -m garagecam --text "Hello"` | Texts exactly that message, with no picture, to `ALERT_PHONE_NUMBERS`. |
| `.venv/bin/python -m garagecam --test-text` | Sends a test text with a picture (no email). |
| `.venv/bin/python -m garagecam --test-email` | Sends a test email with the picture attached (no text). |
| `.venv/bin/python -m garagecam --daily-check` | Sends the daily check now. If the service is running it sends its own, with the 24 h range and a picture. Otherwise the check is built from one fresh reading and the saved logs. |

### 4. Cloudflare Tunnel and login

1. In the Cloudflare dashboard go to **Zero Trust → Networks → Tunnels → Create a tunnel** (type *Cloudflared*), name it `garagecam`, choose Debian / arm64, and run the install command it shows on the Pi. That installs `cloudflared` as a service.
2. In the tunnel's **Public hostname** tab add `garagecam.bartucz.com` → service **HTTP** `localhost:8080`.
3. In **Zero Trust → Access → Applications**, add a **Self-hosted** application for `garagecam.bartucz.com` with an **Allow** policy for your email address(es). This is the login in front of the live view.
4. Add a second **Self-hosted** application for the same domain with **paths** `m/` and `twilio/`, with a **Bypass** policy for *Everyone*. Twilio must reach these without logging in. They are still protected: `/m/` links (pictures and clips) are signed and expire, and `/twilio/` requests must carry Twilio's signature.
5. Open `https://garagecam.bartucz.com`, log in, and you should see the live view.

### 5. Offline alert (Healthchecks.io)

1. Create a free account and a check with **period 5 minutes** and **grace 10 minutes**.
2. Put its ping URL in `HEALTHCHECK_URL`.
3. Add the notification methods you want (email, phone app, SMS). The Pi also reports "fail" while any part is not working or an alarm is active.

### 6. Start it

```bash
sudo systemctl start garagecam
journalctl -u garagecam -f
```

Then test it from the web page (Test siren, Send test text, Send daily check now). To test the heat alarm, warm the sensor with a hair dryer: the 15°F per minute rule should trip in about a minute.

### 7. WiFi backup

`install.sh` also installs and starts `garagecam-netwatch`. It needs the house WiFi saved on the Pi (Imager's WiFi setting saves it as `preconfigured`); check with `nmcli -f NAME,TYPE,AUTOCONNECT connection show`. If you have more than one saved WiFi, put the one to use in `NETWATCH_WIFI_CONNECTION`.

```bash
systemctl status garagecam-netwatch
journalctl -u garagecam-netwatch -f
python3 -m garagecam.netwatch --status --state-file /run/garagecam-net/state.json   # from ~/garagecam/src
```

To test it, unplug the Ethernet cable at the Pi: within about 90 seconds WiFi comes on and you get a text. Plug it back in: about 2 minutes later WiFi turns off and you get a "working again" text. If you turn WiFi on by hand while Ethernet works, the watchdog turns it off again after 2 minutes; stop it first (`sudo systemctl stop garagecam-netwatch`). While the Pi is on the WiFi backup, the Healthchecks.io ping reports "fail" like any other part that isn't working.

### 8. Automatic updates from GitHub

`install.sh` also turns on `garagecam-deploy.timer`. Once a minute it asks GitHub which commit `main` is on (one small request). After you `git push` from your PC, within about a minute the Pi pulls the new commit, runs `pip install` if `requirements.txt` or `pyproject.toml` changed, updates the installed systemd units if `deploy/` changed, checks that the new code loads and the `.env` is valid, and restarts `garagecam` and `garagecam-netwatch`. If they aren't still running 30 seconds later (or anything before that fails), it goes back to the version that was running, restarts that, and texts you the commit and the reason. A working update also sends a text ("updated to abc1234 ..."); set `AUTODEPLOY_TEXT_LEVEL` to 1 for failures only or 0 for none. A commit that failed isn't tried again until you push a newer one.

It waits while an alarm is active or the siren is on. It never overwrites changes made on the Pi: if a tracked file was edited there, or the Pi has commits that aren't on GitHub, it texts you and does nothing. The `.env` and `.venv` aren't tracked, so they're never touched.

`git ls-remote origin main` must work on the Pi as your user without asking for a password (true for a public repo; a private one needs a deploy key or saved token). Settings are `AUTODEPLOY_*` in the `.env`.

```bash
systemctl list-timers garagecam-deploy.timer        # when it last ran and runs next
journalctl -u garagecam-deploy --since today          # what it did
sudo python3 -m garagecam.autodeploy --repo ~/garagecam --status   # last result (from ~/garagecam/src)
sudo systemctl disable --now garagecam-deploy.timer   # turn it off
```

## Trying it on a PC

```bash
pip install -r requirements-dev.txt
pip install -e . --no-deps
pytest
```

To run it with a fake sensor and camera, make a `.env` with `SIMULATE=true` and `ALERT_PHONE_NUMBERS=+16125551234`, then run `python -m garagecam` and open http://127.0.0.1:8080. Texts and calls are only logged. Write `155` into `data/sim_temp_f` to set off the alarm.

## How it decides

- **High temperature:** two readings in a row at or above `HIGH_TEMP_F`. It re-arms once the temperature drops 10°F below the limit.
- **Rapid rise:** the best-fit slope of the last 60 seconds of readings (taken every 2 seconds, with a 3-reading median to ignore a single bad read) is at or above `RISE_RATE_F_PER_MIN`.
- **Both escalate:** text with picture, siren (shuts off by itself after 5 minutes), and calls to everyone every 3 minutes for up to 20 rounds until acknowledged.
- **Sensor failure:** 15 failed reads in a row (30 seconds) counts as not working, since a fire can also melt the sensor wire (see below).
- **Parts that aren't working:** the service never stops because a part is missing or broken. The temperature sensor, camera, PIR, siren relay, storage, Twilio texts and email (when set up) each have a status. One that can't start or stops working is logged in plain words, retried every minute (camera every 5 minutes), and you get one text when it fails and one when it works again (at most one per part per `HEALTH_TEXT_GAP_MIN`, 15 minutes). The noon check and the web page list what isn't working. With `MOTION_SOURCE=both` or `either`, if the camera or the PIR is down the other one is used alone. If `DATA_DIR` can't be used, files go to a temporary folder until it's fixed and the service is restarted.
- **WiFi backup:** wired counts as working when the router *or* an internet host (`NETWATCH_HOSTS`) answers a ping sent over `eth0` only. If the router answers but the internet doesn't, that's an internet outage that WiFi (through the same router) can't fix, so it stays on wired. NetworkManager gives WiFi a lower priority than Ethernet, so traffic moves back to Ethernet as soon as it works, even before WiFi is turned off.
- **Motion:** the camera compares each frame to the one before. More than 1% of the picture changing counts, and whole-picture changes such as lights switching on are ignored. By default the PIR sensor must also see motion within the same 2 seconds. Set `MOTION_SOURCE=camera` to run without a PIR.
- **Date and time on the picture:** the live view, saved clips and every picture (including the ones sent by text and the noon check) show the date and time in 12-hour form with AM/PM, in `TIMEZONE` (Central by default), for example `Wed Dec 16, 2026  11:24:49 PM CST`. It sits in the top-left corner on a black box; motion detection ignores that box. Change it with `TIMESTAMP_POSITION`, `TIMESTAMP_SCALE` or turn it off with `TIMESTAMP_OVERLAY=false`.

## Files

```
src/garagecam/   the service (see CLAUDE.md for a map)
tests/           pytest tests, no hardware needed
deploy/          systemd units (garagecam, garagecam-netwatch, garagecam-deploy + timer)
scripts/         install.sh for the Pi
.env.example     every setting, with defaults
```

## License

MIT, see [LICENSE](LICENSE).

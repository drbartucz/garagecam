"""Run with:  python -m garagecam   (reads .env from the current folder)."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import threading

from dotenv import load_dotenv
from werkzeug.serving import make_server

from .app import GarageCam
from .checks import check_parts, read_sensors, send_daily_check, send_plain_text, send_test_email, send_test_text
from .config import Config, ConfigError
from .web import create_app


def main() -> int:
    parser = argparse.ArgumentParser(prog="garagecam")
    parser.add_argument("--env", default=os.environ.get("GARAGECAM_ENV_FILE", ".env"), help="settings file")
    parser.add_argument("--check-config", action="store_true",
                        help="validate settings, try each part (sensor, camera, PIR, siren relay, storage, Twilio) and exit")
    parser.add_argument("--test-text", action="store_true", help="send one test text with a picture (no email) and exit")
    parser.add_argument("--test-email", action="store_true",
                        help="send one test email with the picture attached (no text) to ALERT_EMAILS and exit")
    parser.add_argument("--read-sensors", action="store_true",
                        help="print a reading from the temperature sensor and PIR, save a camera picture, and exit")
    parser.add_argument("--watch", action="store_true",
                        help="with --read-sensors: print a new line every 2 seconds until Ctrl+C")
    parser.add_argument("--text", metavar="MESSAGE", help="text exactly MESSAGE (no picture) to ALERT_PHONE_NUMBERS and exit")
    parser.add_argument("--daily-check", action="store_true", help="send the daily check text now and exit")
    args = parser.parse_args()

    load_dotenv(args.env)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Twilio's HTTP client logs every request and its headers (with the Account SID)
    # at INFO. Keep only its warnings and errors.
    logging.getLogger("twilio.http_client").setLevel(logging.WARNING)
    try:
        cfg = Config.from_env()
    except ConfigError as err:
        logging.error("Settings problem: %s", err)
        return 2
    if args.check_config:
        print("Settings OK. Alert numbers:", ", ".join(cfg.alert_numbers) or "(none)")
        return check_parts(cfg)
    if args.test_text:
        return send_test_text(cfg)
    if args.test_email:
        return send_test_email(cfg)
    if args.read_sensors:
        return read_sensors(cfg, watch=args.watch)
    if args.text is not None:
        if not args.text.strip():
            logging.error("--text needs a message, e.g. --text \"Hello from the garage\"")
            return 2
        return send_plain_text(cfg, args.text)
    if args.daily_check:
        return send_daily_check(cfg)

    gc = GarageCam(cfg)

    gc.start()
    server = make_server(cfg.web_host, cfg.web_port, create_app(gc), threaded=True)

    def shutdown(*_):
        logging.info("Shutting down")
        gc.stop()
        # shutdown() waits for serve_forever(), which runs in this same thread.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)
    logging.info("Web server on http://%s:%d", cfg.web_host, cfg.web_port)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())

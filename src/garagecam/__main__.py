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
from .checks import check_parts, send_test_text
from .config import Config, ConfigError
from .web import create_app


def main() -> int:
    parser = argparse.ArgumentParser(prog="garagecam")
    parser.add_argument("--env", default=os.environ.get("GARAGECAM_ENV_FILE", ".env"), help="settings file")
    parser.add_argument("--check-config", action="store_true",
                        help="validate settings, try each part (sensor, camera, PIR, siren relay, storage, Twilio) and exit")
    parser.add_argument("--test-text", action="store_true", help="send one test text and exit")
    args = parser.parse_args()

    load_dotenv(args.env)
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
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
